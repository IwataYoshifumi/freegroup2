"""タスクの画面（仕様書 §13.2・§13.3）。

一覧の行と「新規タスク」「子を足す」は、予定の画面と同じウインドウで開く
（ウインドウからの要求には、画面全体ではなく中身だけを返す）。
"""

import calendar
import datetime
import uuid

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Exists, OuterRef
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from attachments.permissions import can_delete_attachment
from back_navigator.back_navigator import BackNavigator
from common.archive import format_validation_error
from common.list_colors import (
    FALLBACK_BACKGROUND_COLOR,
    FALLBACK_TEXT_COLOR,
    calc_effective_list_colors,
)
from common.urls import resolve_safe_next_url
from deals.models import Deal
from deals.permissions import can_view_deal, visible_deals_for
from permissions.list_pref_services import sanitize_hex_color, set_list_visibility
from permissions.services import AccessListService
from schedules import display_services, ordering
from schedules.views import (
    EventDealSearchView,
    _in_window,
    _parse_date,
    _report_mail,
    render_window,
    search_visible_persons,
)
from tasks import notifications, services
from tasks.forms import TaskForm, sorted_task_lists
from tasks.models import Task, TaskList, TaskUser
from tasks.permissions import (
    can_change_task_owner,
    can_create_task,
    can_delete_task,
    can_edit_task,
    can_view_task,
    editable_task_list_ids,
    is_task_participant,
    visible_tasks_for,
)

PER_PAGE_CHOICES = [20, 50, 100]  # 1ページに出す木の数
STATUS_CHOICES = [("open", "未完"), ("done", "完了"), ("all", "すべて")]
DUE_CHOICES = [
    ("", "指定なし"),
    ("overdue", "期限切れ"),
    ("today", "今日まで"),
    ("week", "今週まで"),
    ("month", "今月まで"),
    ("none", "期限なし"),
]
LIST_FILTER_KEYS = ["mine", "status", "due", "task_list", "deal", "per_page", "page"]


def _parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _name(user) -> str:
    return user.display_name or user.username


def _detail_url(task_id) -> str:
    return reverse("tasks:task_detail", kwargs={"pk": task_id})


def _is_overdue(task, today) -> bool:
    return task.due_date is not None and task.due_date < today and not task.is_completed


def _get_viewable_task(request, pk) -> Task:
    task = get_object_or_404(
        Task.objects.select_related(
            "task_list", "owner", "created_by", "updated_by", "completed_by"
        ),
        pk=pk,
    )
    if not can_view_task(request.user, task):
        raise PermissionDenied
    return task


def _participant_names(task) -> list:
    """参加者の名前（task_users__user を読み込み済みのタスク）。"""
    return [_name(row.user) for row in task.task_users.all()]


def _due_limit(due, today):
    """「○○まで」の最後の日。週は日曜始まり（土曜まで）。"""
    if due == "today":
        return today
    if due == "week":
        return today + datetime.timedelta(days=(5 - today.weekday()) % 7)
    return today.replace(day=calendar.monthrange(today.year, today.month)[1])


def build_task_list_choices(pref_map) -> list:
    """サイドバーのタスクリスト（タスクの画面と、予定の月・週・日の画面で使う）。

    非表示のものも、チェックを外した状態で出し続ける。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] pref_map: get_task_list_pref_map の結果
    [出力] list[dict]（利用者の順番どおり）
    """

    def default_colors(pref):
        return calc_effective_list_colors(
            "",
            "",
            sanitize_hex_color(pref["default_background_color"]),
            sanitize_hex_color(pref["default_text_color"]),
        )

    choices = [
        {
            "pk": pk,
            "label": pref["label"],
            "name": pref["name"],
            "is_disabled": pref["is_disabled"],
            "background_color": sanitize_hex_color(pref["effective_background_color"])
            or FALLBACK_BACKGROUND_COLOR,
            "text_color": sanitize_hex_color(pref["effective_text_color"]) or FALLBACK_TEXT_COLOR,
            "checked": not pref["is_hidden"],
            "display_name": pref["display_name"],
            "own_background_color": pref["background_color"],
            "own_text_color": pref["text_color"],
            "default_background_color": default_colors(pref)[0],
            "default_text_color": default_colors(pref)[1],
            "save_url": reverse("permissions:task_list_pref_colors", kwargs={"list_pk": pk}),
        }
        for pk, pref in pref_map.items()
    ]
    choices.sort(key=lambda c: ordering.calc_calendar_sort_key(c["pk"], pref_map, c["label"]))
    return choices


@method_decorator(never_cache, name="dispatch")
class TaskListView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """タスクの一覧。木の形（字下げ）で出す。ページは、木（最上位のタスク）の単位で分ける。"""

    permission_required = "tasks.view_task"
    template_name = "tasks/task_list.html"

    def _conditions(self) -> dict:
        params = self.request.GET
        status = params.get("status", "open")
        due = params.get("due", "")
        per_page = params.get("per_page", "")
        return {
            "mine": params.get("mine") == "1",
            "status": status if status in dict(STATUS_CHOICES) else "open",
            "due": due if due in dict(DUE_CHOICES) else "",
            "task_list": _parse_uuid(params.get("task_list")),
            "deal": _parse_uuid(params.get("deal")),
            "per_page": (
                int(per_page)
                if per_page.isdigit() and int(per_page) in PER_PAGE_CHOICES
                else PER_PAGE_CHOICES[0]
            ),
        }

    def _matched(self, conditions, pref_map, today):
        """条件に合うタスク。サイドバーでチェックを外したリストは出さない（リストを選んだときを除く）。"""
        user = self.request.user
        tasks = visible_tasks_for(user)
        if conditions["task_list"]:
            tasks = tasks.filter(root__task_list_id=conditions["task_list"])
        elif not conditions["deal"]:
            hidden = [pk for pk, pref in pref_map.items() if pref["is_hidden"]]
            tasks = tasks.exclude(root__task_list_id__in=hidden)
        if conditions["deal"]:
            # 見えない案件で絞り込めると、結びつきが分かってしまうので、見えるものだけで絞る
            tasks = tasks.filter(
                deal_id__in=visible_deals_for(user).filter(pk=conditions["deal"]).values("pk")
            )
        if conditions["mine"]:
            tasks = tasks.filter(
                Exists(TaskUser.objects.filter(task_id=OuterRef("pk"), user_id=user.pk))
            )
        if conditions["status"] == "open":
            tasks = tasks.filter(completed_at__isnull=True)
        elif conditions["status"] == "done":
            tasks = tasks.filter(completed_at__isnull=False)
        due = conditions["due"]
        if due == "overdue":
            tasks = tasks.filter(due_date__lt=today, completed_at__isnull=True)
        elif due == "none":
            tasks = tasks.filter(due_date__isnull=True)
        elif due:
            tasks = tasks.filter(due_date__lte=_due_limit(due, today))
        return tasks

    def _ordered_roots(self, tasks):
        """木の並び：条件に合うタスクの期限が早い木から。期限のない木は後ろで、古い順。

        返り値は (ルートの ID の並び, 条件に合うタスクの ID)。
        """
        matched, keys = set(), {}
        for pk, root_id, due, created in tasks.values_list(
            "pk", "root_id", "due_date", "root__created_at"
        ):
            matched.add(pk)
            key = (due is None, due or datetime.date.max, created, str(root_id))
            if root_id not in keys or key < keys[root_id]:
                keys[root_id] = key
        return sorted(keys, key=keys.get), matched

    def _rows(self, root_ids, matched, pref_map, today):
        """画面の行。条件に合うタスクと、その親の並び（薄い字で出す）。"""
        user = self.request.user
        loaded = Task.objects.filter(root_id__in=root_ids).select_related(
            "task_list", "completed_by"
        ).prefetch_related("task_users__user")
        by_root = {}
        for task in loaded:
            by_root.setdefault(task.root_id, []).append(task)
        rows = []
        for root_id in root_ids:
            tree = services.TaskTree(by_root.get(root_id, []))
            if tree.root is None:
                continue
            shown = set()
            for pk in matched & set(tree.by_id):
                shown.add(pk)
                shown.update(node.pk for node in tree.ancestors(tree.by_id[pk]))
            can_edit = can_edit_task(user, tree.root)
            task_list = tree.root.task_list
            list_label = pref_map.get(task_list.pk, {}).get("label") or task_list.name
            for task, depth in tree.walk():
                if task.pk not in shown:
                    continue
                joined = any(row.user_id == user.pk for row in task.task_users.all())
                rows.append(
                    {
                        "task": task,
                        "depth": depth,
                        "level": depth - 1,
                        "is_context": task.pk not in matched,
                        "number": tree.number(task),
                        "overdue": _is_overdue(task, today),
                        "participants": _participant_names(task),
                        "task_list": task_list,
                        "list_label": list_label,
                        "can_complete": can_edit or joined,
                        "blocked_reason": (
                            tree.reopen_block(task)
                            if task.is_completed
                            else tree.complete_block(task)
                        ),
                        "can_add_child": can_edit,
                        "add_block": tree.add_child_block(task),
                    }
                )
        return rows

    def get(self, request):
        user = request.user
        today = timezone.localdate()
        pref_map = AccessListService.get_task_list_pref_map(user)
        conditions = self._conditions()
        back = BackNavigator(request)
        back.push_current(title="タスク一覧", keys=LIST_FILTER_KEYS)
        root_ids, matched = self._ordered_roots(self._matched(conditions, pref_map, today))
        page = Paginator(root_ids, conditions["per_page"]).get_page(request.GET.get("page"))
        query = request.GET.copy()
        query.pop("page", None)
        query.pop(BackNavigator.PARAM_NAME, None)
        can_create = can_create_task(user)
        choices = build_task_list_choices(pref_map)
        deal_choices = Deal.objects.filter(
            pk__in=visible_deals_for(user)
            .filter(pk__in=visible_tasks_for(user).values("deal_id"))
            .values("pk")
        ).order_by("name", "pk")
        return render(
            request,
            self.template_name,
            {
                **conditions,
                "back": back,
                "rows": self._rows(list(page.object_list), matched, pref_map, today),
                "page_obj": page,
                "query_params": query.urlencode(),
                "task_list_choices": choices,
                "deal_choices": deal_choices,
                "show_task_sidebar": True,
                "task_pref_map": pref_map,
                "status_choices": STATUS_CHOICES,
                "due_choices": DUE_CHOICES,
                "per_page_choices": PER_PAGE_CHOICES,
                "can_create": can_create,
                "create_url": BackNavigator(request).append_url(reverse("tasks:task_create")),
                "return_to": request.get_full_path(),
                "active_menu": "tasks:task_list",
            },
        )


def task_detail_context(request, task, back) -> dict:
    """詳細画面とウインドウで使う内容。権限の判定も、ここで揃える。

    [性質] 準関数（DB読み取り）
    [入力] request, task: 見られることを確かめたタスク, back: BackNavigator
    [出力] dict（テンプレートの context）
    """
    user = request.user
    today = timezone.localdate()
    tree = services.load_tree(task.root_id)
    node = tree.by_id[task.pk]
    root = tree.root
    can_edit = can_edit_task(user, root)
    can_delete = can_delete_task(user, root)
    pref_map = AccessListService.get_task_list_pref_map(user)
    participants = [
        row.user
        for row in node.task_users.select_related(
            "user__department", "user__person__primary_contact"
        )
    ]
    attachments = []
    if user.has_perm("attachments.view_attachment"):
        attachments = list(node.attachments.select_related("uploaded_by"))
    for attachment in attachments:
        attachment.can_delete = can_delete_attachment(user, attachment)

    reorder_block = tree.reorder_block(node)
    siblings = tree.children(node)
    children = [
        {
            "task": child,
            "number": tree.number(child),
            "overdue": _is_overdue(child, today),
            "participants": [
                _name(row.user) for row in child.task_users.select_related("user")
            ],
            "up": index > 0,
            "down": index < len(siblings) - 1,
        }
        for index, child in enumerate(siblings)
    ]

    can_change_owner = can_change_task_owner(user, node)
    list_candidates = []
    if node.parent_id is None and can_edit:
        editable = TaskList.objects.filter(pk__in=editable_task_list_ids(user)).exclude(
            pk=node.task_list_id
        )
        list_candidates = [
            {"pk": item.pk, "label": label}
            for item, label in sorted_task_lists(editable, pref_map)
        ]
    list_name = pref_map.get(root.task_list_id, {}).get("label") or root.task_list.name
    mail_count = 0
    if can_delete:
        mail_count = len(
            notifications.find_recipients(user, [u.pk for u in participants])
        )
    return {
        "task": node,
        "back": back,
        "ancestors": tree.ancestors(node),
        "overdue": _is_overdue(node, today),
        "children": children,
        "participants": participants,
        "persons": services.get_visible_task_persons(user, node),
        "attachments": attachments,
        "root_task": root,
        "can_view_related_deal": node.deal_id is not None and can_view_deal(user, node.deal),
        "task_list": root.task_list,
        "task_list_label": list_name,
        "task_pref_map": pref_map,
        "can_edit": can_edit,
        "can_complete": can_edit or is_task_participant(user, node),
        "blocked_reason": tree.reopen_block(node) if node.is_completed else tree.complete_block(node),
        "add_block": tree.add_child_block(node),
        "reorder_block": reorder_block if can_edit else "",
        "can_reorder": can_edit and len(siblings) > 1 and not reorder_block,
        "can_delete": can_delete,
        "descendant_count": len(tree.descendants(node)),
        "mail_count": mail_count,
        "can_upload": can_edit and user.has_perm("attachments.add_attachment"),
        "can_edit_memo": can_edit and user.has_perm("attachments.change_attachment"),
        "can_change_owner": can_change_owner,
        "owner_candidates": (
            services.get_task_owner_candidates(node) if can_change_owner else []
        ),
        "list_candidates": list_candidates,
    }


@method_decorator(never_cache, name="dispatch")
class TaskDetailView(LoginRequiredMixin, View):
    """タスクの詳細。ウインドウからは中身だけを返す。"""

    def get(self, request, pk):
        task = _get_viewable_task(request, pk)
        back = BackNavigator(request)
        in_window = _in_window(request)
        if not in_window:
            back.push_current(title=f"タスク: {task.title}", keys=["page"])
        context = task_detail_context(request, task, back)
        context.update(
            {
                "in_window": in_window,
                "return_to": request.get_full_path(),
                # 添付の操作のあとは、添付の欄へ戻る
                "attachment_next": f"{request.get_full_path()}#attachments",
                "active_menu": "tasks:task_list",
            }
        )
        if in_window:
            return render_window(request, "tasks/_task_window.html", context)
        return render(request, "tasks/task_detail.html", context)


def _form_response(request, context):
    if _in_window(request):
        return render_window(request, "tasks/_task_form_window.html", context)
    return render(request, "tasks/task_form.html", context)


def _message_response(request, heading, message, fallback):
    if _in_window(request):
        return render_window(
            request,
            "schedules/_window_message.html",
            {"heading": heading, "message": message},
        )
    messages.error(request, message)
    return redirect(fallback)


def _saved_response(request, task_id):
    """保存できたときの応答。ウインドウには、保存したタスクの詳細の取得先を返す。"""
    back = BackNavigator(request)
    if _in_window(request):
        return JsonResponse({"ok": True, "fragment_url": back.append_url(_detail_url(task_id))})
    return redirect(back.redirect_to_detail(_detail_url(task_id)))


class TaskCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """タスクの登録。?parent= があれば子、なければ最上位。"""

    permission_required = "tasks.view_task"

    def _parent_rows(self, request):
        """子を足すときの、親の選択の内容。返り値は (rows, 親) 。親の指定がなければ (None, None)。"""
        raw = request.GET.get("parent")
        if not raw:
            return None, None
        parent_id = _parse_uuid(raw)
        if parent_id is None:
            raise Http404
        parent = _get_viewable_task(request, parent_id)
        if not can_edit_task(request.user, parent):
            raise PermissionDenied
        tree = services.load_tree(parent.root_id)
        rows = [
            (node, depth, tree.add_child_block(node)) for node, depth in tree.walk()
        ]
        return rows, tree.by_id[parent.pk]

    def _render(self, request, form, parent):
        cancel_url = _detail_url(parent.pk) if parent else reverse("tasks:task_list")
        return _form_response(
            request,
            {
                "form": form,
                "heading": "子のタスクの登録" if parent else "タスクの登録",
                "is_create": True,
                "action_url": request.get_full_path(),
                "back": BackNavigator(request),
                "cancel_url": cancel_url,
                "active_menu": "tasks:task_list",
            },
        )

    def _blocked(self, request, parent, rows):
        """登録できない理由があるときの応答（なければ None）。"""
        fallback = reverse("tasks:task_list")
        if parent is None:
            if not can_create_task(request.user):
                return _message_response(
                    request,
                    "タスクの登録",
                    "タスクを登録できるタスクリストがありません。タスクリストの編集者以上の権限が必要です。",
                    fallback,
                )
            return None
        reason = next(reason for node, _depth, reason in rows if node.pk == parent.pk)
        if reason:
            return _message_response(
                request, "子のタスクの登録", reason, _detail_url(parent.pk)
            )
        return None

    def get(self, request):
        rows, parent = self._parent_rows(request)
        blocked = self._blocked(request, parent, rows)
        if blocked is not None:
            return blocked
        initial = {"participants": [request.user]}
        if parent is not None:
            initial["parent"] = str(parent.pk)
        # 月・週・日の画面から来たとき：日付は期限の初期値。週・日の行から来たら、その行の社員
        due_date = _parse_date(request.GET.get("date"))
        if due_date:
            initial["due_date"] = due_date
        if "user" in request.GET:
            raw = request.GET["user"]
            initial["participants"] = (
                list(get_user_model().objects.filter(pk=int(raw), is_active=True))
                if raw.isdigit() and len(raw) <= 18
                else []
            )
        # 案件の詳細の「この案件でタスクを作る」から来たとき
        deal_id = _parse_uuid(request.GET.get("deal"))
        if deal_id:
            initial["deal"] = (
                visible_deals_for(request.user).filter(pk=deal_id, is_archived=False).first()
            )
        form = TaskForm(user=request.user, parent_rows=rows, allow_files=True, initial=initial)
        return self._render(request, form, parent)

    def post(self, request):
        rows, parent = self._parent_rows(request)
        if parent is None and not can_create_task(request.user):
            return self._blocked(request, parent, rows)
        form = TaskForm(
            request.POST, request.FILES, user=request.user, parent_rows=rows, allow_files=True
        )
        if form.is_valid():
            data = form.cleaned_data
            try:
                task = services.create_task(
                    operator=request.user,
                    title=data["title"],
                    task_list=data.get("task_list"),
                    parent_id=form.parent_id() if parent is not None else None,
                    memo=data["memo"],
                    due_date=data["due_date"],
                    is_sequential=data["is_sequential"],
                    participants=data["participants"],
                    persons=data["persons"],
                    deal=data.get("deal"),
                    files=form.uploads,
                    attachment_memo=data["attachment_memo"],
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            except Task.DoesNotExist:
                raise Http404
            else:
                messages.success(request, f"タスク「{task.title}」を登録しました。")
                if data["notify"]:
                    _report_mail(
                        request,
                        notifications.send_task_created(
                            request.user, services.build_task_snapshot(task)
                        ),
                    )
                return _saved_response(request, task.pk)
        return self._render(request, form, parent)


class TaskUpdateView(LoginRequiredMixin, View):
    """タスクの変更。子・孫は、ここで親を付け替える。"""

    def _get_task(self, request, pk):
        task = _get_viewable_task(request, pk)
        if not can_edit_task(request.user, task):
            raise PermissionDenied
        tree = services.load_tree(task.root_id)
        node = tree.by_id[task.pk]
        rows = tree.parent_candidates(node) if node.parent_id else None
        return node, rows

    def _initial(self, request, task):
        initial = {
            "title": task.title,
            "due_date": task.due_date,
            "is_sequential": task.is_sequential,
            "memo": task.memo,
            "participants": [row.user for row in task.task_users.select_related("user")],
            "persons": services.get_visible_task_persons(request.user, task),
            "deal": task.deal,
        }
        if task.parent_id:
            initial["parent"] = str(task.parent_id)
        return initial

    def _render(self, request, task, form):
        return _form_response(
            request,
            {
                "form": form,
                "task": task,
                "heading": "タスクの変更",
                "is_create": False,
                "action_url": request.path,
                "back": BackNavigator(request),
                "cancel_url": _detail_url(task.pk),
                "active_menu": "tasks:task_list",
            },
        )

    def get(self, request, pk):
        task, rows = self._get_task(request, pk)
        form = TaskForm(
            user=request.user,
            task=task,
            parent_rows=rows,
            allow_files=True,
            initial=self._initial(request, task),
        )
        return self._render(request, task, form)

    def post(self, request, pk):
        task, rows = self._get_task(request, pk)
        form = TaskForm(
            request.POST,
            request.FILES,
            user=request.user,
            task=task,
            parent_rows=rows,
            allow_files=True,
        )
        if form.is_valid():
            data = form.cleaned_data
            before = services.build_task_snapshot(task)
            try:
                saved = services.update_task(
                    task.pk,
                    operator=request.user,
                    title=data["title"],
                    memo=data["memo"],
                    due_date=data["due_date"],
                    is_sequential=data["is_sequential"],
                    participants=data["participants"],
                    persons=data["persons"],
                    parent_id=form.parent_id() if rows is not None else None,
                    deal=data["deal"] if "deal" in form.fields else services.KEEP_DEAL,
                    files=form.uploads,
                    attachment_memo=data["attachment_memo"],
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            except Task.DoesNotExist:
                raise Http404
            else:
                messages.success(request, f"タスク「{saved.title}」を保存しました。")
                if data["notify"]:
                    result = notifications.send_task_updated(
                        request.user, before, services.build_task_snapshot(saved)
                    )
                    if result is None and form.uploads:
                        messages.info(
                            request, "添付ファイルの追加だけなので、メールは送りませんでした。"
                        )
                    else:
                        _report_mail(request, result)
                return _saved_response(request, saved.pk)
        return self._render(request, task, form)


class TaskDeleteView(LoginRequiredMixin, View):
    """タスクの削除（POST）。確認は、詳細のダイアログで行う。"""

    def post(self, request, pk):
        task = _get_viewable_task(request, pk)
        if not can_delete_task(request.user, task):
            raise PermissionDenied
        try:
            snapshot, count = services.delete_task(task.pk, operator=request.user)
        except Task.DoesNotExist:
            raise Http404
        suffix = f"（下のタスク{count}件も削除しました）" if count else ""
        messages.success(request, f"タスク「{snapshot.title}」を削除しました。{suffix}")
        if request.POST.get("notify"):
            _report_mail(
                request, notifications.send_task_deleted(request.user, snapshot, count)
            )
        if _in_window(request):
            return JsonResponse({"ok": True})
        back = BackNavigator(request)
        return redirect(
            back.redirect_after_delete(_detail_url(task.pk), reverse("tasks:task_list"))
        )


class _TaskActionView(LoginRequiredMixin, View):
    """詳細と一覧の行から押す操作（POST）。終わったら、押した画面へ戻る。

    ウインドウからは詳細の中身を返し直す（知らせも、その中に出る）。
    """

    def act(self, request, task):
        raise NotImplementedError

    def post(self, request, pk):
        task = _get_viewable_task(request, pk)
        try:
            self.act(request, task)
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
        except Task.DoesNotExist:
            raise Http404
        back = BackNavigator(request)
        if _in_window(request):
            return redirect(back.append_url(_detail_url(task.pk)))
        fallback = back.redirect_to_detail(_detail_url(task.pk))
        url = resolve_safe_next_url(
            request, fallback, raw_next=request.POST.get("return_to", "")
        )
        anchor = request.POST.get("anchor", "")
        return redirect(f"{url}#{anchor}" if anchor == f"task-{task.pk}" else url)


class TaskMenuView(LoginRequiredMixin, View):
    """月・週・日の画面の、タスクの帯の右クリックメニュー。権限のある操作だけを返す。

    完了できる条件と、順番・子の未完でできない理由は、詳細の画面と同じ。
    """

    def get(self, request, pk):
        task = _get_viewable_task(request, pk)
        user = request.user
        back = BackNavigator(request)
        tree = services.load_tree(task.root_id)
        node = tree.by_id[task.pk]
        can_edit = can_edit_task(user, tree.root)

        def url(name):
            return back.append_url(reverse(f"tasks:{name}", kwargs={"pk": task.pk}))

        detail = url("task_detail")
        items = [{"label": "詳細", "url": detail, "window": detail}]
        if can_edit:
            edit = url("task_update")
            items.append({"label": "編集", "url": edit, "window": edit})
        if can_edit or is_task_participant(user, node):
            done = node.is_completed
            item = {"label": "完了を取り消す" if done else "完了にする"}
            reason = tree.reopen_block(node) if done else tree.complete_block(node)
            if reason:
                item["disabled"] = reason
            else:
                item["post"] = url("task_reopen" if done else "task_complete")
            items.append(item)
        if can_delete_task(user, tree.root):
            # 削除の確認は、詳細のダイアログ
            items.append({"label": "削除", "url": detail, "window": detail, "then": "delete"})
        return JsonResponse({"items": items})


class TaskCompleteView(_TaskActionView):
    def act(self, request, task):
        if services.complete_task(task.pk, operator=request.user):
            # 知らせに「元に戻す」を出すための目印（tasks/_messages.html）
            messages.success(
                request,
                f"タスク「{task.title}」を完了にしました。",
                extra_tags=f"task-undo:{task.pk}",
            )
        else:
            messages.info(request, f"タスク「{task.title}」は、すでに完了しています。")


class TaskReopenView(_TaskActionView):
    def act(self, request, task):
        if services.reopen_task(task.pk, operator=request.user):
            messages.success(request, f"タスク「{task.title}」の完了を取り消しました。")
        else:
            messages.info(request, f"タスク「{task.title}」は、未完です。")


class TaskReorderView(_TaskActionView):
    """子を1つ上か下へ動かす。URL は動かす子。終わったら親の詳細へ戻る。"""

    def post(self, request, pk):
        task = _get_viewable_task(request, pk)
        if task.parent_id is None:
            raise Http404
        try:
            services.reorder_task(
                task.pk, operator=request.user, direction=request.POST.get("direction", "")
            )
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
        except Task.DoesNotExist:
            raise Http404
        back = BackNavigator(request)
        url = _detail_url(task.parent_id)
        if _in_window(request):
            return redirect(back.append_url(url))
        return redirect(back.redirect_to_detail(url))


class TaskChangeListView(_TaskActionView):
    def act(self, request, task):
        list_id = _parse_uuid(request.POST.get("task_list"))
        task_list = TaskList.objects.filter(pk=list_id).first() if list_id else None
        if task_list is None:
            raise ValidationError("タスクリストを選んでください。")
        services.change_task_list(task.pk, operator=request.user, task_list=task_list)
        messages.success(request, "タスクリストを変えました。")


class TaskChangeOwnerView(_TaskActionView):
    def act(self, request, task):
        if not can_change_task_owner(request.user, task):
            raise PermissionDenied
        raw = request.POST.get("new_owner", "")
        new_owner = (
            get_user_model().objects.filter(pk=int(raw)).first() if raw.isdigit() else None
        )
        services.change_task_owner(task.pk, operator=request.user, new_owner=new_owner)
        messages.success(request, "担当者を変えました。")


class TaskDealSearchView(EventDealSearchView):
    """案件の検索。予定の欄と同じ範囲・並び。task を渡すと、今付いている案件も候補にする。"""

    permission_required = "tasks.view_task"

    def _current_deal_ids(self, user) -> list:
        task_id = _parse_uuid(self.request.GET.get("task"))
        if task_id is None:
            return []
        deal_id = (
            visible_tasks_for(user).filter(pk=task_id).values_list("deal_id", flat=True).first()
        )
        if deal_id is None or not visible_deals_for(user).filter(pk=deal_id).exists():
            return []
        return [deal_id]


class TaskPersonSearchView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """相手（パーソン）の検索。見られる有効なパーソンだけを返す。"""

    permission_required = "tasks.view_task"

    def get(self, request):
        return JsonResponse(
            {"results": search_visible_persons(request.user, request.GET.get("q", ""))}
        )


class TaskListOrderView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """サイドバーのタスクリストの順番の保存（ドラッグ・Alt+上下キー）。"""

    permission_required = "tasks.view_task"

    def post(self, request):
        display_services.update_task_list_order(request.user, request.POST.getlist("order"))
        return JsonResponse({"ok": True})


class TaskListVisibilityView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """サイドバーのチェックの保存。「リスト表示設定」の表示・非表示と同じ設定を書く。"""

    permission_required = "tasks.view_task"

    def post(self, request):
        shown = request.POST.get("shown")
        if shown not in ("0", "1"):
            return JsonResponse({"ok": False}, status=400)
        list_id = _parse_uuid(request.POST.get("task_list"))
        task_list = None
        if list_id:
            task_list = TaskList.objects.filter(
                pk=list_id,
                pk__in=AccessListService.accessible_task_list_ids(request.user),
            ).first()
        if task_list is None:
            return JsonResponse({"ok": False}, status=404)
        set_list_visibility(
            user=request.user, kind="task_list", target_list=task_list, is_hidden=shown == "0"
        )
        return JsonResponse({"ok": True})
