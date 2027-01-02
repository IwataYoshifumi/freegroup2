"""タスクのテンプレートの画面（仕様書 §11.5・§13.2）。

タスクの画面と同じく、詳細と入力はウインドウで開く（ウインドウからの要求には、中身だけを返す）。
"""

import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from back_navigator.back_navigator import BackNavigator
from common.archive import format_validation_error
from permissions.services import AccessListService
from schedules.forms import deal_label
from schedules.views import _in_window, _report_mail, render_window
from tasks import notifications, template_services
from tasks.models import TaskTemplate, TaskTemplateItem
from tasks.permissions import (
    can_create_template,
    can_delete_template,
    can_edit_template,
    editable_task_list_ids,
    visible_templates_for,
)
from tasks.template_forms import ItemForm, TemplateForm, UseTemplateForm

PER_PAGE = 50
NO_LIST_MESSAGE = "タスクを作れるタスクリストがありません。タスクリストの編集者以上の権限が必要です。"


def _detail_url(template_id) -> str:
    return reverse("tasks:template_detail", kwargs={"pk": template_id})


def _parse_uuid(value):
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def _get_visible_template(request, pk) -> TaskTemplate:
    """見られるテンプレートを返す。見られないものは、あることも知らせない（404）。"""
    template = (
        visible_templates_for(request.user)
        .select_related("task_list", "created_by", "updated_by")
        .filter(pk=pk)
        .first()
    )
    if template is None:
        raise Http404
    return template


def _get_editable_item(request, pk) -> tuple[TaskTemplate, object, TaskTemplateItem]:
    template_id = TaskTemplateItem.objects.filter(pk=pk).values_list("template_id", flat=True).first()
    if template_id is None:
        raise Http404
    template = _get_visible_template(request, template_id)
    if not can_edit_template(request.user, template):
        raise PermissionDenied
    tree = template_services.load_item_tree(template.pk)
    return template, tree, tree.by_id[pk]


def _use_block(user, tree) -> str:
    """「タスクを作る」を押せない理由（押せるときは空）。"""
    if not len(tree):
        return template_services.NO_ITEMS_MESSAGE
    if not editable_task_list_ids(user).exists():
        return NO_LIST_MESSAGE
    return ""


def _can_use(user) -> bool:
    return user.has_perm("tasks.view_task") and user.has_perm("tasks.add_task")


def _input_response(request, template_name, context):
    """入力の画面。ウインドウには、同じ中身を返す。"""
    context.setdefault("active_menu", "tasks:template_list")
    context["body_template"] = template_name
    if _in_window(request):
        context["in_window"] = True
        return render_window(request, "tasks/_template_input_window.html", context)
    return render(request, "tasks/template_input.html", context)


def _to_detail(request, template_id):
    """項目の操作のあと。ウインドウには詳細の中身を返し直し、画面は詳細へ戻る。"""
    back = BackNavigator(request)
    url = _detail_url(template_id)
    if _in_window(request):
        return redirect(back.append_url(url))
    return redirect(back.redirect_to_detail(url))


@method_decorator(never_cache, name="dispatch")
class TemplateListView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "tasks.view_tasktemplate"

    def get(self, request):
        user = request.user
        back = BackNavigator(request)
        back.push_current(title="タスクテンプレート一覧", keys=["page"])
        templates = (
            visible_templates_for(user)
            .select_related("task_list")
            .annotate(item_count=Count("items"))
            .order_by("name", "created_at", "id")
        )
        page = Paginator(templates, PER_PAGE).get_page(request.GET.get("page"))
        pref_map = AccessListService.get_task_list_pref_map(user)
        editable = set(editable_task_list_ids(user))
        can_use = _can_use(user)
        rows = [
            {
                "template": template,
                "list_label": pref_map.get(template.task_list_id, {}).get("label")
                or template.task_list.name,
                "use_block": ""
                if template.item_count and editable
                else (
                    NO_LIST_MESSAGE
                    if template.item_count
                    else template_services.NO_ITEMS_MESSAGE
                ),
            }
            for template in page.object_list
        ]
        return render(
            request,
            "tasks/template_list.html",
            {
                "back": back,
                "rows": rows,
                "page_obj": page,
                "task_pref_map": pref_map,
                "can_use": can_use,
                "can_create": can_create_template(user),
                "create_url": BackNavigator(request).append_url(
                    reverse("tasks:template_create")
                ),
                "active_menu": "tasks:template_list",
            },
        )


def template_detail_context(request, template, back) -> dict:
    """詳細画面とウインドウで使う内容。

    [性質] 準関数（DB読み取り）
    """
    user = request.user
    tree = template_services.load_item_tree(template.pk)
    can_edit = can_edit_template(user, template)
    rows = []
    for item, depth in tree.walk():
        siblings = tree.siblings(item)
        index = siblings.index(item)
        rows.append(
            {
                "item": item,
                "level": depth - 1,
                "number": tree.number(item),
                "add_block": tree.add_child_block(item),
                "child_url": reverse("tasks:template_item_create", kwargs={"pk": template.pk})
                + f"?parent={item.pk}",
                "up": index > 0,
                "down": index < len(siblings) - 1,
                "descendant_count": len(tree.descendants(item)),
            }
        )
    pref_map = AccessListService.get_task_list_pref_map(user)
    return {
        "template": template,
        "back": back,
        "rows": rows,
        "task_pref_map": pref_map,
        "task_list_label": pref_map.get(template.task_list_id, {}).get("label")
        or template.task_list.name,
        "can_edit": can_edit,
        "can_delete": can_delete_template(user, template),
        "can_use": _can_use(user),
        "use_block": _use_block(user, tree),
    }


@method_decorator(never_cache, name="dispatch")
class TemplateDetailView(LoginRequiredMixin, View):
    def get(self, request, pk):
        template = _get_visible_template(request, pk)
        back = BackNavigator(request)
        in_window = _in_window(request)
        if not in_window:
            back.push_current(title=f"タスクテンプレート: {template.name}", keys=["page"])
        context = template_detail_context(request, template, back)
        context.update(
            {
                "in_window": in_window,
                "detail_url": request.get_full_path(),
                "active_menu": "tasks:template_list",
            }
        )
        if in_window:
            return render_window(request, "tasks/_template_window.html", context)
        return render(request, "tasks/template_detail.html", context)


class TemplateCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "tasks.view_tasktemplate"

    def _render(self, request, form):
        return _input_response(
            request,
            "tasks/_template_form.html",
            {
                "form": form,
                "heading": "タスクテンプレートの登録",
                "is_create": True,
                "action_url": request.get_full_path(),
                "back": BackNavigator(request),
                "cancel_url": reverse("tasks:template_list"),
            },
        )

    def get(self, request):
        if not can_create_template(request.user):
            raise PermissionDenied
        return self._render(request, TemplateForm(user=request.user))

    def post(self, request):
        if not can_create_template(request.user):
            raise PermissionDenied
        form = TemplateForm(request.POST, user=request.user)
        if form.is_valid():
            data = form.cleaned_data
            try:
                template = template_services.create_template(
                    operator=request.user,
                    name=data["title"],
                    task_list=data["task_list"],
                    description=data["description"],
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            else:
                messages.success(
                    request,
                    f"タスクテンプレート「{template.name}」を登録しました。項目を足してください。",
                )
                return _to_detail(request, template.pk)
        return self._render(request, form)


class TemplateUpdateView(LoginRequiredMixin, View):
    def _get(self, request, pk):
        template = _get_visible_template(request, pk)
        if not can_edit_template(request.user, template):
            raise PermissionDenied
        return template

    def _render(self, request, template, form):
        return _input_response(
            request,
            "tasks/_template_form.html",
            {
                "form": form,
                "template": template,
                "heading": "タスクテンプレートの変更",
                "is_create": False,
                "action_url": request.get_full_path(),
                "back": BackNavigator(request),
                "cancel_url": _detail_url(template.pk),
            },
        )

    def get(self, request, pk):
        template = self._get(request, pk)
        form = TemplateForm(
            user=request.user,
            template=template,
            initial={
                "title": template.name,
                "task_list": template.task_list_id,
                "description": template.description,
            },
        )
        return self._render(request, template, form)

    def post(self, request, pk):
        template = self._get(request, pk)
        form = TemplateForm(request.POST, user=request.user, template=template)
        if form.is_valid():
            data = form.cleaned_data
            try:
                saved = template_services.update_template(
                    template.pk,
                    operator=request.user,
                    name=data["title"],
                    task_list=data["task_list"],
                    description=data["description"],
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            except TaskTemplate.DoesNotExist:
                raise Http404
            else:
                messages.success(request, f"タスクテンプレート「{saved.name}」を保存しました。")
                back = BackNavigator(request)
                url = _detail_url(saved.pk)
                if _in_window(request):
                    return JsonResponse({"ok": True, "fragment_url": back.append_url(url)})
                return redirect(back.redirect_to_detail(url))
        return self._render(request, template, form)


class TemplateDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        template = _get_visible_template(request, pk)
        if not can_delete_template(request.user, template):
            raise PermissionDenied
        try:
            name, _count = template_services.delete_template(template.pk, operator=request.user)
        except TaskTemplate.DoesNotExist:
            raise Http404
        messages.success(request, f"タスクテンプレート「{name}」を削除しました。")
        if _in_window(request):
            return JsonResponse({"ok": True})
        back = BackNavigator(request)
        return redirect(
            back.redirect_after_delete(_detail_url(pk), reverse("tasks:template_list"))
        )


def _item_values(form) -> dict:
    data = form.cleaned_data
    return {
        "title": data["title"],
        "parent_id": form.parent_id(),
        "memo": data["memo"],
        "is_sequential": data["is_sequential"],
        "assignee": data["assignee"],
        "due_offset_days": data["due_offset_days"],
    }


def _item_form_response(request, template, form, *, heading, is_create):
    return _input_response(
        request,
        "tasks/_template_item_form.html",
        {
            "form": form,
            "template": template,
            "heading": heading,
            "is_create": is_create,
            "action_url": request.get_full_path(),
            "back": BackNavigator(request),
            "cancel_url": _detail_url(template.pk),
        },
    )


class ItemCreateView(LoginRequiredMixin, View):
    """項目の登録。?parent= があれば、その下に足す。"""

    def _get(self, request, pk):
        template = _get_visible_template(request, pk)
        if not can_edit_template(request.user, template):
            raise PermissionDenied
        return template, template_services.load_item_tree(template.pk)

    def get(self, request, pk):
        template, tree = self._get(request, pk)
        initial = {}
        parent_id = _parse_uuid(request.GET.get("parent"))
        if parent_id in tree.by_id:
            initial["parent"] = str(parent_id)
        form = ItemForm(tree=tree, initial=initial)
        return _item_form_response(
            request, template, form, heading="項目の登録", is_create=True
        )

    def post(self, request, pk):
        template, tree = self._get(request, pk)
        form = ItemForm(request.POST, tree=tree)
        if form.is_valid():
            try:
                item = template_services.add_item(
                    template.pk, operator=request.user, **_item_values(form)
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            except TaskTemplate.DoesNotExist:
                raise Http404
            else:
                messages.success(request, f"項目「{item.title}」を登録しました。")
                return _to_detail(request, template.pk)
        return _item_form_response(
            request, template, form, heading="項目の登録", is_create=True
        )


class ItemUpdateView(LoginRequiredMixin, View):
    def get(self, request, pk):
        template, tree, item = _get_editable_item(request, pk)
        form = ItemForm(
            tree=tree,
            item=item,
            initial={
                "title": item.title,
                "parent": str(item.parent_id or ""),
                "due_offset_days": item.due_offset_days,
                "assignee": item.assignee_id,
                "is_sequential": item.is_sequential,
                "memo": item.memo,
            },
        )
        return _item_form_response(
            request, template, form, heading="項目の変更", is_create=False
        )

    def post(self, request, pk):
        template, tree, item = _get_editable_item(request, pk)
        form = ItemForm(request.POST, tree=tree, item=item)
        if form.is_valid():
            try:
                saved = template_services.update_item(
                    item.pk, operator=request.user, **_item_values(form)
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            except (TaskTemplate.DoesNotExist, TaskTemplateItem.DoesNotExist):
                raise Http404
            else:
                messages.success(request, f"項目「{saved.title}」を保存しました。")
                return _to_detail(request, template.pk)
        return _item_form_response(
            request, template, form, heading="項目の変更", is_create=False
        )


class ItemDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        template, _tree, item = _get_editable_item(request, pk)
        try:
            _template, title, count = template_services.delete_item(
                item.pk, operator=request.user
            )
        except (TaskTemplate.DoesNotExist, TaskTemplateItem.DoesNotExist):
            raise Http404
        suffix = f"（下の項目{count}件も削除しました）" if count else ""
        messages.success(request, f"項目「{title}」を削除しました。{suffix}")
        return _to_detail(request, template.pk)


class ItemReorderView(LoginRequiredMixin, View):
    def post(self, request, pk):
        template, _tree, item = _get_editable_item(request, pk)
        try:
            template_services.reorder_item(
                item.pk, operator=request.user, direction=request.POST.get("direction", "")
            )
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
        except (TaskTemplate.DoesNotExist, TaskTemplateItem.DoesNotExist):
            raise Http404
        return _to_detail(request, template.pk)


@method_decorator(never_cache, name="dispatch")
class TemplateUseView(LoginRequiredMixin, View):
    """テンプレートからタスクを作る。入力 → 作る一覧の確認 → 一括で作成。"""

    def _get(self, request, pk):
        template = _get_visible_template(request, pk)
        if not _can_use(request.user):
            raise PermissionDenied
        return template, template_services.load_item_tree(template.pk)

    def _base(self, request, template) -> dict:
        return {
            "template": template,
            "heading": "タスクテンプレートからタスクを作る",
            "action_url": request.get_full_path(),
            "back": BackNavigator(request),
            "cancel_url": _detail_url(template.pk),
        }

    def _form(self, request, template, tree, form):
        context = self._base(request, template)
        context.update(
            {
                "form": form,
                "is_create": True,
                "mail_count": form.mail_count(tree),
                "use_block": _use_block(request.user, tree),
            }
        )
        return _input_response(request, "tasks/_template_use_form.html", context)

    def _confirm(self, request, template, form, plan, *, notice=""):
        data = form.cleaned_data
        recipients = notifications.find_recipients(
            request.user, template_services.get_plan_assignee_ids(plan)
        )
        pref_map = AccessListService.get_task_list_pref_map(request.user)
        skipped = sorted(
            {
                row.skipped.display_name or row.skipped.username
                for row in plan.rows
                if row.skipped is not None
            }
        )
        context = self._base(request, template)
        context.update(
            {
                "heading": "作るタスクの確認",
                "is_create": True,
                "wide": True,
                # 作った人が最上位のタスクの担当者になり、子のタスクも同じ担当者を使う
                "owner_name": request.user.display_name or request.user.username,
                "form": form,
                "plan": plan,
                "token": uuid.uuid4(),
                "start_date": data["start_date"],
                "task_list": data["task_list"],
                "deal": data["deal"],
                "deal_name": deal_label(data["deal"]) if data["deal"] else "",
                "task_list_label": pref_map.get(data["task_list"].pk, {}).get("label")
                or data["task_list"].name,
                "notify": data["notify"],
                "mail_count": len(recipients),
                "skipped": skipped,
                "notice": notice,
            }
        )
        return _input_response(request, "tasks/_template_use_confirm.html", context)

    def get(self, request, pk):
        template, tree = self._get(request, pk)
        form = UseTemplateForm(user=request.user, template=template)
        return self._form(request, template, tree, form)

    def post(self, request, pk):
        template, tree = self._get(request, pk)
        form = UseTemplateForm(request.POST, user=request.user, template=template)
        if not form.is_valid() or request.POST.get("back"):
            return self._form(request, template, tree, form)
        data = form.cleaned_data
        try:
            if request.POST.get("confirm") != "1":
                plan = template_services.build_plan(
                    template, data["task_list"], data["start_date"]
                )
                if not plan.rows:
                    raise ValidationError(template_services.NO_ITEMS_MESSAGE)
                return self._confirm(request, template, form, plan)
            token = _parse_uuid(request.POST.get("token"))
            if token is None:
                raise ValidationError("確認画面の内容が正しくありません。やり直してください。")
            _template, plan, tasks = template_services.create_tasks_from_template(
                template.pk,
                operator=request.user,
                task_list=data["task_list"],
                start_date=data["start_date"],
                deal=data["deal"],
                token=token,
                version=request.POST.get("version", ""),
            )
        except template_services.PlanChanged as exc:
            plan = template_services.build_plan(template, data["task_list"], data["start_date"])
            if not plan.rows:
                form.add_error(None, template_services.NO_ITEMS_MESSAGE)
                return self._form(request, template, tree, form)
            return self._confirm(
                request, template, form, plan, notice=format_validation_error(exc)
            )
        except ValidationError as exc:
            form.add_error(None, format_validation_error(exc))
            return self._form(request, template, tree, form)
        except TaskTemplate.DoesNotExist:
            raise Http404
        return self._created(request, template, data, plan, tasks)

    def _created(self, request, template, data, plan, tasks):
        messages.success(
            request,
            f"タスクテンプレート「{template.name}」から、{len(tasks)}件のタスクを作りました。",
        )
        if data["notify"]:
            _report_mail(
                request,
                notifications.send_template_used(
                    request.user,
                    template.name,
                    [
                        (row.assignee.pk, task.pk, task.title, task.due_date)
                        for row, task in zip(plan.rows, tasks)
                        if row.assignee is not None
                    ],
                ),
            )
        list_url = f"{reverse('tasks:task_list')}?task_list={data['task_list'].pk}"
        if not _in_window(request):
            return redirect(list_url)
        back = BackNavigator(request)
        return render_window(
            request,
            "tasks/_template_used_window.html",
            {
                "roots": [
                    {
                        "task": task,
                        "url": back.append_url(
                            reverse("tasks:task_detail", kwargs={"pk": task.pk})
                        ),
                    }
                    for task in tasks
                    if task.parent_id is None
                ],
                "list_url": list_url,
                "back": back,
            },
        )
