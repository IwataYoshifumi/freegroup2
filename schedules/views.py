"""予定の画面（スケジュール・タスク仕様書 §5・§6・§13.3）。"""

import datetime
import uuid

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, Exists, IntegerField, OuterRef, Q, Value, When
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views import View
from django.views.generic import ListView

from attachments.permissions import can_delete_attachment
from back_navigator.back_navigator import BackNavigator
from common.archive import format_validation_error
from contacts.services.permissions import can_view_person
from deals.models import Deal
from deals.permissions import visible_deals_for
from permissions.services import AccessListService
from persons.models import Person
from schedules import ordering, services
from schedules.forms import (
    DEFAULT_END_TIME,
    DEFAULT_START_TIME,
    EventForm,
    deal_label,
    get_selectable_deals,
    to_form_period,
    to_period,
)
from schedules.models import Calendar, Event, EventPerson, EventUser
from schedules.permissions import (
    can_change_event_owner,
    can_create_event,
    can_delete_event,
    can_edit_event,
    can_view_event,
    can_view_event_deal,
    visible_events_for,
)

# 月・週・日の画面のウインドウからの要求。画面全体ではなく、中身だけを返す
WINDOW_HEADER = "X-App-Window"
PER_PAGE_CHOICES = [20, 50, 100]
PERSON_SEARCH_LIMIT = 30
DEAL_SEARCH_LIMIT = 20
LIST_FILTER_KEYS = [
    "date_from",
    "date_to",
    "q",
    "calendar",
    "participant",
    "deal",
    "person",
    "per_page",
    "page",
]


def _parse_date(value):
    try:
        return datetime.date.fromisoformat((value or "").strip())
    except ValueError:
        return None


def _parse_uuids(values) -> list[uuid.UUID]:
    result = []
    for value in values:
        try:
            result.append(uuid.UUID(str(value)))
        except ValueError:
            continue
    return result


def _parse_ints(values) -> list[int]:
    return [int(value) for value in values if str(value).isdigit()]


def _calendar_label(calendar, pref_map) -> str:
    return pref_map.get(calendar.pk, {}).get("label") or calendar.name


def _start_of_day(date):
    return timezone.make_aware(datetime.datetime.combine(date, datetime.time(0, 0)))


def _redirect_with_back(request, url):
    back = BackNavigator(request)
    return redirect(back.append_url(url) if back.back_exist else url)


def _detail_url(event):
    return reverse("schedules:event_detail", kwargs={"pk": event.pk})


def _in_window(request) -> bool:
    return request.headers.get(WINDOW_HEADER) == "1"


def _saved_response(request, event) -> JsonResponse:
    """
    [性質] 準関数（ウインドウで保存できたときの応答。保存した予定の詳細の取得先を添える）
    """
    url = reverse("schedules:event_fragment", kwargs={"pk": event.pk})
    return JsonResponse({"ok": True, "fragment_url": BackNavigator(request).append_url(url)})


def render_window(request, template_name, context):
    """ウインドウの中身を返す。ヘッダーで、画面全体ではないことを伝える。

    [性質] 準関数（テンプレートの描画）
    [入力] request, template_name, context
    [出力] HttpResponse
    """
    response = render(request, template_name, context)
    response[WINDOW_HEADER] = "1"
    return response


def _get_viewable_event(request, pk) -> Event:
    event = get_object_or_404(
        Event.objects.select_related(
            "calendar", "deal", "deal__company", "owner", "created_by", "updated_by"
        ),
        pk=pk,
    )
    if not can_view_event(request.user, event):
        raise PermissionDenied
    return event


class EventListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """予定の一覧・検索。非表示にしたカレンダーの予定も出す（§4.1）。"""

    permission_required = "schedules.view_event"
    template_name = "schedules/event_list.html"
    context_object_name = "events"

    def get_paginate_by(self, queryset):
        per_page = self.request.GET.get("per_page", "")
        if per_page.isdigit() and int(per_page) in PER_PAGE_CHOICES:
            return int(per_page)
        return PER_PAGE_CHOICES[0]

    def _filters(self):
        params = self.request.GET
        return {
            "date_from": _parse_date(params.get("date_from")),
            "date_to": _parse_date(params.get("date_to")),
            "q": (params.get("q") or "").strip(),
            "calendar_ids": _parse_uuids(params.getlist("calendar")),
            "participant_ids": _parse_ints(params.getlist("participant")),
            "deal_ids": _parse_uuids(params.getlist("deal")),
            "person_ids": _parse_uuids(params.getlist("person")),
        }

    def get_queryset(self):
        user = self.request.user
        filters = self._filters()
        self.filters = filters
        qs = visible_events_for(user)

        if filters["date_from"]:
            qs = qs.filter(end_at__gt=_start_of_day(filters["date_from"]))
        if filters["date_to"] and filters["date_to"] < datetime.date.max:
            qs = qs.filter(
                start_at__lt=_start_of_day(filters["date_to"] + datetime.timedelta(days=1))
            )
        q = filters["q"]
        if q:
            participant_match = EventUser.objects.filter(event_id=OuterRef("pk")).filter(
                Q(user__username__icontains=q)
                | Q(user__last_name__icontains=q)
                | Q(user__first_name__icontains=q)
                | Q(user__person__primary_contact__last_name__icontains=q)
                | Q(user__person__primary_contact__first_name__icontains=q)
                | Q(user__person__primary_contact__full_name__icontains=q)
            )
            qs = qs.filter(
                Q(title__icontains=q)
                | Q(place__icontains=q)
                | Q(memo__icontains=q)
                | Q(Exists(participant_match))
            )
        if filters["calendar_ids"]:
            qs = qs.filter(calendar_id__in=filters["calendar_ids"])
        if filters["participant_ids"]:
            qs = qs.filter(
                Exists(
                    EventUser.objects.filter(
                        event_id=OuterRef("pk"), user_id__in=filters["participant_ids"]
                    )
                )
            )
        # 見えない案件・相手で絞り込めると、結びつきが分かってしまうので、見えるものだけで絞る
        if filters["deal_ids"]:
            qs = qs.filter(
                deal_id__in=visible_deals_for(user)
                .filter(pk__in=filters["deal_ids"])
                .values("pk")
            )
        if filters["person_ids"]:
            qs = qs.filter(
                Exists(
                    EventPerson.objects.filter(
                        event_id=OuterRef("pk"),
                        person_id__in=Person.objects.visible_for(user)
                        .filter(pk__in=filters["person_ids"])
                        .values("pk"),
                    )
                )
            )
        return (
            qs.select_related("calendar", "deal")
            .prefetch_related("event_users__user__person__primary_contact")
            .order_by("-start_at", "-end_at", "id")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        filters = self.filters
        back = BackNavigator(self.request)
        back.push_current("予定一覧", LIST_FILTER_KEYS)

        pref_map = AccessListService.get_calendar_list_pref_map(user)
        visible = visible_events_for(user)
        calendars = list(
            Calendar.objects.filter(
                Q(pk__in=AccessListService.accessible_calendar_list_ids(user))
                | Q(pk__in=visible.values("calendar_id"))
            )
        )
        for calendar in calendars:
            calendar.label = pref_map.get(calendar.pk, {}).get("label") or calendar.name
        calendars.sort(key=lambda c: ordering.calc_calendar_sort_key(c.pk, pref_map, c.label))

        visible_deal_ids = set(
            visible_deals_for(user)
            .filter(pk__in=visible.values("deal_id"))
            .values_list("pk", flat=True)
        )
        for event in context["events"]:
            event.can_view_related_deal = event.deal_id in visible_deal_ids

        selected_participants = set(filters["participant_ids"])
        participant_choices = [
            (u, u.pk in selected_participants)
            for u in get_user_model()
            .objects.filter(Q(is_active=True) | Q(pk__in=selected_participants))
            .select_related("department", "person__primary_contact")
            .order_by("username")
        ]
        selected_persons = (
            list(
                Person.objects.visible_for(user)
                .filter(pk__in=filters["person_ids"])
                .select_related("primary_contact__company")
            )
            if filters["person_ids"]
            else []
        )

        query_params = self.request.GET.copy()
        query_params.pop("page", None)
        context.update(
            {
                "back": back,
                "calendar_choices": calendars,
                "selected_calendar_ids": set(filters["calendar_ids"]),
                "calendar_pref_map": pref_map,
                "deal_choices": Deal.objects.filter(pk__in=visible_deal_ids).order_by("name"),
                "selected_deal_ids": set(filters["deal_ids"]),
                "participant_choices": participant_choices,
                "selected_persons": selected_persons,
                "current_q": filters["q"],
                "date_from": filters["date_from"],
                "date_to": filters["date_to"],
                "per_page": self.get_paginate_by(None),
                "per_page_choices": PER_PAGE_CHOICES,
                "detail_open": bool(
                    filters["participant_ids"]
                    or filters["deal_ids"]
                    or filters["person_ids"]
                    or "per_page" in self.request.GET
                    and self.get_paginate_by(None) != PER_PAGE_CHOICES[0]
                ),
                "query_params": query_params.urlencode(),
                "can_create": can_create_event(user),
                "active_menu": "schedules:event_list",
            }
        )
        return context


ALL_CALENDARS_HIDDEN_MESSAGE = (
    "登録できるカレンダーが、すべて非表示になっています。月・週・日の画面で、"
    "「カレンダー」の見出しの右の並び替えアイコン（カレンダーの並び順と表示）を開き、"
    "登録するカレンダーを表示に戻してください。"
)


def _create_event_from_form(request, form):
    """登録のフォームの内容で予定を作る。作れなければ、フォームにエラーを足して None を返す。

    予定の登録画面と、月・週・日の画面の登録ダイアログが、同じ処理を通る。

    [性質] 副作用あり（DB書き込み・ファイル保存・ActionLog）
    """
    if not form.is_valid():
        return None
    try:
        event = services.create_event(
            operator=request.user,
            files=form.uploads,
            file_memo=form.cleaned_data.get("attachment_memo", ""),
            **form.event_values(),
        )
    except ValidationError as exc:
        form.add_error(None, format_validation_error(exc))
        return None
    return event


class EventCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """予定の登録画面。"""

    permission_required = "schedules.add_event"
    template_name = "schedules/event_form.html"
    heading = "予定の登録"

    def get_source(self):
        """複製元の予定（登録のときはない）。"""
        return None

    def get_initial(self, source):
        date = _parse_date(self.request.GET.get("date")) or timezone.localdate()
        start_at, end_at = to_period(
            False, date, DEFAULT_START_TIME, date, DEFAULT_END_TIME
        )
        initial = {"participants": [self.request.user]}
        initial.update(to_form_period(start_at, end_at, False))
        # 案件の詳細の「この案件で予定を作る」から来たとき
        deal_ids = _parse_uuids([self.request.GET.get("deal", "")])
        if deal_ids:
            initial["deal"] = (
                visible_deals_for(self.request.user)
                .filter(pk__in=deal_ids, is_archived=False)
                .first()
            )
        return initial

    def _render(self, request, form, source):
        action_url = request.path
        respond, template_name = render, self.template_name
        if _in_window(request):
            respond, template_name = render_window, "schedules/_event_form_window.html"
        return respond(
            request,
            template_name,
            {
                "form": form,
                "heading": self.heading,
                "is_create": True,
                "action_url": action_url,
                "source_event": source,
                "back": BackNavigator(request),
                "cancel_url": _detail_url(source) if source else reverse("schedules:event_list"),
                "active_menu": "schedules:event_list",
            },
        )

    def adjust_initial(self, form, source):
        """選択欄ができてから直す初期値（複製で使う）。"""

    def _no_calendar(
        self,
        request,
        message="予定を登録できるカレンダーがありません。カレンダーの編集者以上の権限が必要です。",
    ):
        if _in_window(request):
            return render_window(
                request,
                "schedules/_window_message.html",
                {"heading": self.heading, "message": message},
            )
        messages.error(request, message)
        return redirect("schedules:event_list")

    def get(self, request, *args, **kwargs):
        source = self.get_source()
        if not can_create_event(request.user):
            return self._no_calendar(request)
        form = EventForm(
            user=request.user, allow_files=True, initial=self.get_initial(source)
        )
        if not form.calendar_choice_ids:
            return self._no_calendar(request, ALL_CALENDARS_HIDDEN_MESSAGE)
        self.adjust_initial(form, source)
        return self._render(request, form, source)

    def post(self, request, *args, **kwargs):
        source = self.get_source()
        if not can_create_event(request.user):
            return self._no_calendar(request)
        # 登録ダイアログの「詳しく入力」：保存せず、入力した内容を入れた登録画面を出す
        if request.POST.get("from_quick"):
            initial = _initial_from_quick(request)
            form = EventForm(user=request.user, allow_files=True, initial=initial)
            return self._render(request, form, source)
        form = EventForm(request.POST, request.FILES, user=request.user, allow_files=True)
        event = _create_event_from_form(request, form)
        if event is not None:
            messages.success(request, "予定を登録しました。")
            if _in_window(request):
                return _saved_response(request, event)
            return _redirect_with_back(request, _detail_url(event))
        return self._render(request, form, source)


def _initial_from_quick(request) -> dict:
    """登録ダイアログの入力を、登録画面の初期値にする（検証は、登録のときに行う）。"""
    data = request.POST
    initial = {
        name: data.get(name, "")
        for name in ("calendar", "title", "start_date", "start_time", "end_date", "end_time")
    }
    initial["is_all_day"] = bool(data.get("is_all_day"))
    initial["participants"] = _parse_ints(data.getlist("participants"))
    return initial


class EventQuickCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """月・週・日の画面の、小さな登録ダイアログの中身。GET で入力欄、POST で登録。"""

    permission_required = "schedules.add_event"
    template_name = "schedules/_quick_event_form.html"

    def _render(self, request, form):
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "participant_names": [
                    user.display_name or user.username
                    for user, checked in form.participant_choices()
                    if checked
                ],
                "back": back,
                "action_url": request.get_full_path(),
                "full_url": back.append_url(reverse("schedules:event_create")),
            },
        )

    def get(self, request):
        if not can_create_event(request.user):
            raise PermissionDenied
        date = _parse_date(request.GET.get("date")) or timezone.localdate()
        # user がなければ自分（月の画面）。空なら参加者なし。あれば、その行の社員。
        if "user" not in request.GET:
            participants = [request.user.pk]
        else:
            participants = _parse_ints([request.GET["user"]])
        form = EventForm(
            user=request.user,
            auto_id="quick_%s",
            initial={
                "participants": participants,
                "start_date": date,
                "end_date": date,
                "start_time": DEFAULT_START_TIME,
                "end_time": DEFAULT_END_TIME,
            },
        )
        if not form.calendar_choice_ids:
            return render(
                request,
                "schedules/_window_message.html",
                {"heading": "予定の登録", "message": ALL_CALENDARS_HIDDEN_MESSAGE},
            )
        return self._render(request, form)

    def post(self, request):
        if not can_create_event(request.user):
            raise PermissionDenied
        form = EventForm(request.POST, user=request.user, auto_id="quick_%s")
        event = _create_event_from_form(request, form)
        if event is None:
            return self._render(request, form)
        messages.success(request, f"予定「{event.title}」を登録しました。")
        return JsonResponse({"ok": True})


class EventMenuView(LoginRequiredMixin, View):
    """帯の右クリックメニューの項目。権限のある操作だけを返す。"""

    def get(self, request, pk):
        event = _get_viewable_event(request, pk)
        user = request.user
        back = BackNavigator(request)

        def url(name):
            return back.append_url(reverse(f"schedules:{name}", kwargs={"pk": event.pk}))

        # window はウインドウで開く中身の URL。url は、画面として開くときの行き先
        items = [{"label": "詳細", "url": url("event_detail"), "window": url("event_fragment")}]
        if can_edit_event(user, event):
            items.append(
                {"label": "編集", "url": url("event_update"), "window": url("event_update")}
            )
        if can_create_event(user):
            items.append(
                {"label": "複製", "url": url("event_duplicate"), "window": url("event_duplicate")}
            )
        if can_delete_event(user, event):
            # 削除の確認は、詳細のダイアログ（画面では #delete で開く）
            items.append(
                {
                    "label": "削除",
                    "url": url("event_detail") + "#delete",
                    "window": url("event_fragment"),
                    "then": "delete",
                }
            )
        return JsonResponse({"items": items})


class EventMoveView(LoginRequiredMixin, View):
    """月・週の画面で帯をドラッグして、予定の日を動かす（§13.5。POST のみ、JSON を返す）。"""

    http_method_names = ["post"]

    def post(self, request, pk):
        def refused(message, status):
            return JsonResponse({"ok": False, "error": message}, status=status)

        try:
            days = int(request.POST.get("days", ""))
            updated_at = parse_datetime(request.POST.get("updated_at", ""))
        except ValueError:
            return refused("移す日を確認してください。", 400)
        if updated_at is None or timezone.is_naive(updated_at):
            return refused("移す日を確認してください。", 400)

        try:
            event = _get_viewable_event(request, pk)
            event = services.move_event(
                event.pk, operator=request.user, days=days, expected_updated_at=updated_at
            )
        except (Http404, Event.DoesNotExist):
            return refused("予定が見つかりません。画面を更新してください。", 404)
        except PermissionDenied:
            return refused("この予定を編集する権限がありません。", 403)
        except services.EventConflictError as exc:
            return refused(str(exc), 409)
        except ValidationError as exc:
            return refused(format_validation_error(exc), 400)

        if days:
            date = timezone.localtime(event.start_at).date()
            messages.success(
                request,
                f"予定「{event.title}」を{date.month}月{date.day}日へ移しました。",
            )
        return JsonResponse({"ok": True})


class EventDuplicateView(EventCreateView):
    """予定の複製（保存するまで、予定は作られない）。"""

    heading = "予定の複製"

    def get_source(self):
        return _get_viewable_event(self.request, self.kwargs["pk"])

    def adjust_initial(self, form, source):
        # 複製元が非表示のカレンダーのときは、表示中の先頭を選んでおく
        if source.calendar_id in form.hidden_calendar_ids:
            form.initial["calendar"] = form.calendar_choice_ids[0]

    def get_initial(self, source):
        data = services.get_event_duplicate_initial(self.request.user, source)
        initial = {
            key: data[key]
            for key in (
                "calendar",
                "title",
                "is_all_day",
                "place",
                "memo",
                "deal",
                "participants",
                "persons",
            )
        }
        initial.update(
            to_form_period(data["start_at"], data["end_at"], data["is_all_day"])
        )
        return initial


def event_detail_context(request, event, back) -> dict:
    """詳細画面と、帯を押したときのウインドウで使う内容。権限の判定も、ここで揃える。

    [性質] 準関数（DB読み取り）
    [入力] request, event: 見られることを確かめた予定, back: BackNavigator
    [出力] dict（テンプレートの context）
    """
    user = request.user
    persons = services.get_visible_event_persons(user, event)
    can_edit = can_edit_event(user, event)
    attachments = []
    if user.has_perm("attachments.view_attachment"):
        attachments = list(event.attachments.select_related("uploaded_by"))
    for attachment in attachments:
        attachment.can_delete = can_delete_attachment(user, attachment)
    can_change_owner = can_change_event_owner(user, event)
    return {
        "event": event,
        "back": back,
        "calendar_pref_map": AccessListService.get_calendar_list_pref_map(user),
        "can_view_related_deal": can_view_event_deal(user, event),
        "participants": [
            row.user
            for row in event.event_users.select_related(
                "user__department", "user__person__primary_contact"
            )
        ],
        "persons": persons,
        "attachments": attachments,
        "can_edit": can_edit,
        "can_upload": can_edit and user.has_perm("attachments.add_attachment"),
        "can_edit_memo": can_edit and user.has_perm("attachments.change_attachment"),
        "can_delete": can_delete_event(user, event),
        "can_duplicate": can_create_event(user),
        "can_change_owner": can_change_owner,
        "owner_candidates": (
            services.get_event_owner_candidates(event) if can_change_owner else []
        ),
    }


class EventDetailView(LoginRequiredMixin, View):
    """予定の詳細画面。"""

    def get(self, request, pk):
        event = _get_viewable_event(request, pk)
        back = BackNavigator(request)
        back.push_current(title=f"予定: {event.title}", keys=["page"])
        context = event_detail_context(request, event, back)
        context.update(
            {
                # 添付の操作のあとは、添付の欄へ戻る
                "attachment_next": f"{request.get_full_path()}#attachments",
                "active_menu": "schedules:event_list",
            }
        )
        return render(request, "schedules/event_detail.html", context)


class EventUpdateView(LoginRequiredMixin, View):
    """予定の変更画面。カレンダーを移すときは、確認画面を通す。"""

    template_name = "schedules/event_form.html"

    def _get_event(self, request, pk):
        event = _get_viewable_event(request, pk)
        if not can_edit_event(request.user, event):
            raise PermissionDenied
        return event

    def _initial(self, request, event):
        initial = {
            "calendar": event.calendar,
            "title": event.title,
            "is_all_day": event.is_all_day,
            "place": event.place,
            "memo": event.memo,
            "deal": event.deal,
            "participants": [row.user for row in event.event_users.select_related("user")],
            "persons": services.get_visible_event_persons(request.user, event),
        }
        initial.update(to_form_period(event.start_at, event.end_at, event.is_all_day))
        return initial

    def _render(self, request, event, form):
        respond, template_name = render, self.template_name
        if _in_window(request):
            respond, template_name = render_window, "schedules/_event_form_window.html"
        return respond(
            request,
            template_name,
            {
                "form": form,
                "event": event,
                "heading": "予定の変更",
                "is_create": False,
                "action_url": request.path,
                "back": BackNavigator(request),
                "cancel_url": _detail_url(event),
                "active_menu": "schedules:event_list",
            },
        )

    def _render_confirm(self, request, event, form):
        calendar = form.cleaned_data["calendar"]
        diff = services.compute_event_calendar_diff(
            event,
            target_calendar=calendar,
            target_participants=form.cleaned_data["participants"],
        )
        skip = {"csrfmiddlewaretoken", "confirm_calendar_change", "return_to_form"}
        hidden_values = [
            (name, value)
            for name, values in request.POST.lists()
            if name not in skip and name != BackNavigator.PARAM_NAME
            for value in values
        ]
        pref_map = AccessListService.get_calendar_list_pref_map(request.user)
        respond, template_name = render, "schedules/event_calendar_confirm.html"
        if _in_window(request):
            respond, template_name = render_window, "schedules/_event_confirm_window.html"
        return respond(
            request,
            template_name,
            {
                "event": event,
                "target_calendar": calendar,
                "diff": diff,
                "before_label": _calendar_label(event.calendar, pref_map),
                "after_label": _calendar_label(calendar, pref_map),
                "hidden_values": hidden_values,
                "action_url": request.path,
                "back": BackNavigator(request),
                "active_menu": "schedules:event_list",
            },
        )

    def get(self, request, pk):
        event = self._get_event(request, pk)
        form = EventForm(user=request.user, event=event, initial=self._initial(request, event))
        return self._render(request, event, form)

    def post(self, request, pk):
        event = self._get_event(request, pk)
        form = EventForm(request.POST, user=request.user, event=event)
        if not form.is_valid() or request.POST.get("return_to_form"):
            return self._render(request, event, form)

        calendar = form.cleaned_data["calendar"]
        try:
            if calendar.pk != event.calendar_id:
                services.validate_event_calendar_move(request.user, event, calendar)
                if request.POST.get("confirm_calendar_change") != str(calendar.pk):
                    return self._render_confirm(request, event, form)
            services.update_event(event.pk, operator=request.user, **form.event_values())
        except ValidationError as exc:
            form.add_error(None, format_validation_error(exc))
            return self._render(request, event, form)
        messages.success(request, "予定を更新しました。")
        if _in_window(request):
            return _saved_response(request, event)
        back = BackNavigator(request)
        return redirect(back.redirect_to_detail(_detail_url(event)))


class EventDeleteView(LoginRequiredMixin, View):
    """予定の削除（POST）。確認は、詳細画面のダイアログで行う。"""

    def post(self, request, pk):
        event = _get_viewable_event(request, pk)
        if not can_delete_event(request.user, event):
            raise PermissionDenied
        detail_url = _detail_url(event)
        title = event.title
        services.delete_event(event.pk, operator=request.user)
        messages.success(request, f"予定「{title}」を削除しました。")
        if _in_window(request):
            return JsonResponse({"ok": True})
        back = BackNavigator(request)
        return redirect(
            back.redirect_after_delete(detail_url, reverse("schedules:event_list"))
        )


class EventChangeOwnerView(LoginRequiredMixin, View):
    """予定の担当者の変更（POST、§5.7）。"""

    def post(self, request, pk):
        event = _get_viewable_event(request, pk)
        if not can_change_event_owner(request.user, event):
            raise PermissionDenied
        raw = request.POST.get("new_owner", "")
        new_owner = (
            get_user_model().objects.filter(pk=int(raw)).first() if raw.isdigit() else None
        )
        try:
            services.change_event_owner(event.pk, operator=request.user, new_owner=new_owner)
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
        else:
            messages.success(request, "担当者を変えました。")
        if _in_window(request):
            # ウインドウには、知らせを含めた中身を返し直す
            return _redirect_with_back(
                request, reverse("schedules:event_fragment", kwargs={"pk": event.pk})
            )
        back = BackNavigator(request)
        return redirect(back.redirect_to_detail(_detail_url(event)))


class EventDealSearchView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """案件の検索。予定の入力欄の検証と同じ範囲の案件を返す。

    相手（person）の会社の案件を先に、その中では更新の新しい順に並べる。
    event を渡すと、その予定に今付いている案件（アーカイブ済みを含む）も候補にする。
    """

    permission_required = "schedules.view_event"

    def get(self, request):
        user = request.user
        deals = get_selectable_deals(user, self._current_deal_ids(user))
        for word in request.GET.get("q", "").split():
            deals = deals.filter(
                Q(name__icontains=word) | Q(company__organization__icontains=word)
            )
        company_ids = list(
            Person.objects.visible_for(user)
            .filter(
                pk__in=_parse_uuids(request.GET.getlist("person")),
                primary_contact__company__isnull=False,
            )
            .values_list("primary_contact__company_id", flat=True)
        )
        rows = list(
            deals.annotate(
                other_company=Case(
                    When(company_id__in=company_ids, then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            )
            .select_related("company", "owner__person__primary_contact")
            .order_by("other_company", "-updated_at", "pk")[: DEAL_SEARCH_LIMIT + 1]
        )
        results = [
            {
                "id": str(deal.pk),
                "name": deal.name,
                "label": deal_label(deal),
                "company": deal.company.organization if deal.company_id else "",
                "stage": deal.get_stage_display(),
                "owner": (deal.owner.display_name or deal.owner.username) if deal.owner else "",
            }
            for deal in rows[:DEAL_SEARCH_LIMIT]
        ]
        return JsonResponse({"results": results, "more": len(rows) > DEAL_SEARCH_LIMIT})

    def _current_deal_ids(self, user) -> list:
        """変更する予定に今付いている案件（見られるときだけ）。"""
        event_ids = _parse_uuids([self.request.GET.get("event", "")])
        if not event_ids:
            return []
        deal_id = (
            visible_events_for(user)
            .filter(pk=event_ids[0])
            .values_list("deal_id", flat=True)
            .first()
        )
        if deal_id is None or not visible_deals_for(user).filter(pk=deal_id).exists():
            return []
        return [deal_id]


class EventPersonSearchView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """相手（パーソン）の検索。見られる有効なパーソンだけを返す。"""

    permission_required = "schedules.view_event"

    def get(self, request):
        q = request.GET.get("q", "").strip()
        results = []
        if q:
            persons = (
                Person.objects.visible_for(request.user)
                .filter(status=Person.Status.ACTIVE)
                .filter(
                    Q(primary_contact__full_name__icontains=q)
                    | Q(primary_contact__first_name__icontains=q)
                    | Q(primary_contact__last_name__icontains=q)
                    | Q(primary_contact__company__organization__icontains=q)
                    | Q(primary_contact__organization__icontains=q)
                    | Q(primary_contact__email__icontains=q)
                )
                .select_related("primary_contact__company")
                .order_by("primary_contact__last_name", "pk")[:PERSON_SEARCH_LIMIT]
            )
            results = [
                {
                    "id": str(person.pk),
                    "name": person.display_name,
                    "company": person.effective_company_name,
                }
                for person in persons
                if can_view_person(request.user, person)
            ]
        return JsonResponse({"results": results})
