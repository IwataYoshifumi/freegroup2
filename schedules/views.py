"""予定の画面（スケジュール・タスク仕様書 §5・§6・§13.3）。"""

import datetime
import uuid
from types import SimpleNamespace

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
from schedules import notifications, ordering, recurrence, services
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
    can_delete_events,
    can_edit_event,
    can_edit_events,
    can_view_event,
    can_view_event_deal,
    visible_events_for,
)
from schedules.templatetags.event_tags import WEEKDAYS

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
    "facility",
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


def _report_mail(request, result) -> None:
    """通知メールの結果を、画面に出す知らせにする。result が None は、変更がなく送らなかった。

    [性質] 副作用あり（メッセージの追加）
    """
    if result is None:
        messages.info(request, "変更がないので、メールは送りませんでした。")
        return
    if result.sent:
        messages.success(request, f"{result.sent}人にメールを送りました。")
    if result.failed:
        messages.warning(request, f"メールを送れませんでした（{result.failed}人）。")
    if not result.sent and not result.failed:
        messages.info(request, "メールを送る相手はいませんでした。")


def _count_mail_recipients(user, participant_ids) -> int:
    """[性質] 準関数（DB読み取り）"""
    return len(notifications.get_mailable_user_ids(user) & set(participant_ids))


def _post_values(request, *skip):
    """確認の画面から送り直す、入力の内容。"""
    skip = {"csrfmiddlewaretoken", "return_to_form", BackNavigator.PARAM_NAME, *skip}
    return [
        (name, value)
        for name, values in request.POST.lists()
        if name not in skip
        for value in values
    ]


def search_visible_persons(user, q: str) -> list:
    """相手の検索結果。user が見られる有効なパーソンだけ（予定とタスクで同じ）。

    [性質] 準関数（DB読み取り）
    [出力] [{id, name, company}]
    """
    q = q.strip()
    if not q:
        return []
    persons = (
        Person.objects.visible_for(user)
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
    return [
        {"id": str(person.pk), "name": person.display_name, "company": person.effective_company_name}
        for person in persons
        if can_view_person(user, person)
    ]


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
            "facility_ids": _parse_uuids(params.getlist("facility")),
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
        facility_services = services.get_facility_services()
        if filters["facility_ids"] and facility_services is not None:
            qs = facility_services.filter_events_by_facility(user, qs, filters["facility_ids"])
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

        facility_services = services.get_facility_services()
        facility_choices = (
            facility_services.find_event_filter_facilities(user)
            if facility_services is not None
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
                "facility_choices": facility_choices,
                "selected_facility_ids": set(filters["facility_ids"]),
                "current_q": filters["q"],
                "date_from": filters["date_from"],
                "date_to": filters["date_to"],
                "per_page": self.get_paginate_by(None),
                "per_page_choices": PER_PAGE_CHOICES,
                "detail_open": bool(
                    filters["participant_ids"]
                    or filters["deal_ids"]
                    or filters["person_ids"]
                    or filters["facility_ids"]
                    or "per_page" in self.request.GET
                    and self.get_paginate_by(None) != PER_PAGE_CHOICES[0]
                ),
                "query_params": query_params.urlencode(),
                "can_create": can_create_event(user),
                "active_menu": "schedules:event_list",
            }
        )
        return context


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
    # 繰り返しは、新しく登録するときだけ選べる（複製では出さない）
    allow_repeat = True

    def _form(self, *args, **kwargs):
        return EventForm(
            *args,
            user=self.request.user,
            allow_files=True,
            allow_repeat=self.allow_repeat,
            **kwargs,
        )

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

    def _no_calendar(self, request):
        message = "予定を登録できるカレンダーがありません。カレンダーの編集者以上の権限が必要です。"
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
        form = self._form(initial=self.get_initial(source))
        return self._render(request, form, source)

    def post(self, request, *args, **kwargs):
        source = self.get_source()
        if not can_create_event(request.user):
            return self._no_calendar(request)
        # 登録ダイアログの「詳しく入力」：保存せず、入力した内容を入れた登録画面を出す
        if request.POST.get("from_quick"):
            initial = _initial_from_quick(request)
            form = self._form(initial=initial)
            return self._render(request, form, source)
        form = self._form(request.POST, request.FILES)
        # 繰り返しの確認の画面から、入力に戻る
        if request.POST.get("return_to_form"):
            return self._render(request, form, source)
        if form.is_valid() and form.cleaned_data.get("repeat_periods"):
            return self._post_series(request, form, source)
        event = _create_event_from_form(request, form)
        if event is not None:
            messages.success(request, "予定を登録しました。")
            if form.cleaned_data["notify"]:
                _report_mail(
                    request,
                    notifications.send_event_created(
                        request.user, services.build_event_snapshot(event)
                    ),
                )
            return self._created_response(request, event)
        return self._render(request, form, source)

    def _created_response(self, request, event):
        if _in_window(request):
            return _saved_response(request, event)
        return _redirect_with_back(request, _detail_url(event))

    def _post_series(self, request, form, source):
        """繰り返しの登録。1回目は作る件数の確認を出し、確認のあとで作る（§6.1 ④）。"""
        periods = form.cleaned_data["repeat_periods"]
        repeat_text = recurrence.calc_repeat_text(
            form.cleaned_data["repeat_type"], form.cleaned_data["repeat_interval"]
        )
        if request.POST.get("confirm_repeat") != str(len(periods)):
            return self._render_repeat_confirm(request, form, periods, repeat_text)

        values = form.event_values()
        del values["start_at"], values["end_at"]
        values["facility_ids"] = values["facility_ids"] or ()
        try:
            events = services.create_event_series(
                operator=request.user, periods=periods, **values
            )
        except ValidationError as exc:
            conflicts = getattr(exc, "conflicts", None)
            if conflicts:
                # 確認のあとで、他の人が予約した。空いていない回を出し直す
                return self._render_repeat_confirm(
                    request, form, periods, repeat_text, conflicts
                )
            form.add_error(None, format_validation_error(exc))
            return self._render(request, form, source)
        messages.success(request, f"予定を{len(events)}件登録しました。")
        if form.cleaned_data["notify"]:
            _report_mail(
                request,
                notifications.send_series_created(
                    request.user,
                    services.build_event_snapshot(events[0]),
                    services.build_event_snapshot(events[-1]),
                    len(events),
                    repeat_text,
                ),
            )
        return self._created_response(request, events[0])

    def _render_repeat_confirm(self, request, form, periods, repeat_text, conflicts=None):
        facility_ids = form.event_values()["facility_ids"] or []
        facility_services = services.get_facility_services()
        if conflicts is None and facility_ids:
            conflicts = facility_services.find_series_conflicts(
                request.user,
                [
                    (start_at, end_at, form.cleaned_data["is_all_day"], set(facility_ids), set())
                    for start_at, end_at in periods
                ],
            )

        def preview(period):
            return Event(
                start_at=period[0],
                end_at=period[1],
                is_all_day=form.cleaned_data["is_all_day"],
            )

        mail_count = None
        if form.cleaned_data["notify"]:
            mail_count = _count_mail_recipients(
                request.user, [u.pk for u in form.cleaned_data["participants"]]
            )
        respond, template_name = render, "schedules/event_repeat_confirm.html"
        if _in_window(request):
            respond, template_name = render_window, "schedules/_event_repeat_confirm_window.html"
        return respond(
            request,
            template_name,
            {
                "event_title": form.cleaned_data["title"],
                "repeat_text": repeat_text,
                "repeat_count": len(periods),
                "first_event": preview(periods[0]),
                "last_event": preview(periods[-1]),
                "facility_names": [
                    f.name for f in getattr(form, "facility_options", []) if f.pk in facility_ids
                ],
                "conflicts": conflicts,
                "mail_count": mail_count,
                "hidden_values": _post_values(request, "confirm_repeat"),
                "action_url": request.path,
                "back": BackNavigator(request),
                "active_menu": "schedules:event_list",
            },
        )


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
        if can_delete_event(user, event) and not _facility_detail_context(user, event).get(
            "facility_locked_message"
        ):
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

        notify = bool(request.POST.get("notify"))
        try:
            event = _get_viewable_event(request, pk)
            before = services.build_event_snapshot(event) if notify else None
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
            if notify:
                _report_mail(
                    request,
                    notifications.send_event_updated(
                        request.user, before, services.build_event_snapshot(event)
                    ),
                )
        return JsonResponse({"ok": True})


class EventDuplicateView(EventCreateView):
    """予定の複製（保存するまで、予定は作られない）。"""

    heading = "予定の複製"
    allow_repeat = False

    def get_source(self):
        return _get_viewable_event(self.request, self.kwargs["pk"])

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


def _delete_dialog_context(user, event, participants) -> dict:
    """削除の確認のダイアログで使う内容（人数と、繰り返しの「これ以降」の件数）。

    [性質] 準関数（DB読み取り）
    """
    mailable = notifications.get_mailable_user_ids(user)
    context = {"mail_count": len(mailable & {participant.pk for participant in participants})}
    facility_services = services.get_facility_services()
    if facility_services is not None:
        context["reserved_facility_names"] = facility_services.calc_reserved_facility_names(
            user, [event]
        )
    if event.repeat_group is None:
        return context
    series = services.find_series_events_from(event)
    series_participants = set(
        EventUser.objects.filter(event__in=series).values_list("user_id", flat=True)
    )
    facility_locked = bool(
        facility_services is not None
        and facility_services.find_locked_reservations(user, series)
    )
    context["series"] = {
        "count": len(series),
        "first": series[0],
        "last": series[-1],
        "facility_locked": facility_locked,
        "deletable": can_delete_events(user, series) and not facility_locked,
        "mail_count": len(mailable & series_participants),
        "reserved_facility_names": (
            facility_services.calc_reserved_facility_names(user, series)
            if facility_services is not None
            else []
        ),
    }
    return context


def _facility_detail_context(user, event) -> dict:
    """詳細の「施設」の欄と、施設の予約のために削除できないときの理由。

    [性質] 準関数（DB読み取り）
    """
    facility_services = services.get_facility_services()
    if facility_services is None:
        return {}
    rows = facility_services.get_event_facility_rows(user, event)
    locked = bool(facility_services.find_locked_reservations(user, [event]))
    return {
        "show_facilities": bool(rows) or user.has_perm("facilities.view_facility"),
        "facility_rows": rows,
        "facility_locked_message": facility_services.LOCKED_MESSAGE if locked else "",
    }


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
    can_delete = can_delete_event(user, event)
    participants = [
        row.user
        for row in event.event_users.select_related(
            "user__department", "user__person__primary_contact"
        )
    ]
    delete_context = _delete_dialog_context(user, event, participants) if can_delete else {}
    return {
        **delete_context,
        **_facility_detail_context(user, event),
        "event": event,
        "back": back,
        "calendar_pref_map": AccessListService.get_calendar_list_pref_map(user),
        "can_view_related_deal": can_view_event_deal(user, event),
        "participants": participants,
        "persons": persons,
        "attachments": attachments,
        "can_edit": can_edit,
        "can_upload": can_edit and user.has_perm("attachments.add_attachment"),
        "can_edit_memo": can_edit and user.has_perm("attachments.change_attachment"),
        "can_delete": can_delete,
        "can_duplicate": can_create_event(user),
        "report_url": (
            f"{reverse('activities:activity_create')}?from_event={event.pk}"
            if user.has_perm("activities.add_activity")
            else ""
        ),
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

    def _series_context(self, request, event, scope):
        """繰り返しの予定で、「これ以降の予定もまとめて変更」を選ぶ欄の内容。"""
        if event.repeat_group is None:
            return None
        available = can_edit_events(request.user, services.find_series_events_from(event))
        start_date, end_date = services.calc_form_dates(
            event.start_at, event.end_at, event.is_all_day
        )
        return {
            "available": available,
            "from_here": available and scope == "from_here",
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            # 送り直すときは、画面を開いたときの値のまま
            "updated_at": request.POST.get("base_updated_at") or event.updated_at.isoformat(),
        }

    def _render(self, request, event, form, scope=None):
        respond, template_name = render, self.template_name
        if _in_window(request):
            respond, template_name = render_window, "schedules/_event_form_window.html"
        return respond(
            request,
            template_name,
            {
                "form": form,
                "event": event,
                "series": self._series_context(
                    request, event, scope or request.POST.get("scope")
                ),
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
        mail_count = None
        if form.cleaned_data["notify"]:
            mail_count = _count_mail_recipients(
                request.user, [u.pk for u in form.cleaned_data["participants"]]
            )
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
                "hidden_values": _post_values(request, "confirm_calendar_change"),
                "mail_count": mail_count,
                "action_url": request.path,
                "back": BackNavigator(request),
                "active_menu": "schedules:event_list",
            },
        )

    def _series_changes(self, plan, pref_map):
        """上書きする項目ごとの「変更前 → 変更後」。回によって変更前が違えば、内容ごとに分ける。"""
        rows = [current for _, current in plan.currents] + [plan.after]

        def ids(key):
            if key not in plan.changed:
                return set()
            return set().union(*(row[key] for row in rows))

        facility_ids = ids("facilities")
        facility_names = (
            services.get_facility_services().get_facility_names(facility_ids)
            if facility_ids
            else {}
        )
        users = {
            u.pk: u.display_name or u.username
            for u in get_user_model().objects.filter(pk__in=ids("participants"))
        }
        persons = {p.pk: p.display_name for p in Person.objects.filter(pk__in=ids("persons"))}
        calendars, deals = {}, {}
        if "calendar" in plan.changed:
            calendars = {
                c.pk: _calendar_label(c, pref_map)
                for c in Calendar.objects.filter(pk__in=[row["calendar"] for row in rows])
            }
        if "deal" in plan.changed:
            deals = {
                d.pk: deal_label(d)
                for d in Deal.objects.filter(
                    pk__in=[row["deal"] for row in rows if row["deal"]]
                ).select_related("company")
            }

        def names(values, table):
            return "、".join(sorted(table[pk] for pk in values if pk in table)) or "（なし）"

        def text(key, value):
            if key == "time":
                return "終日" if value[0] else f"{value[1]}〜{value[2]}"
            if key == "facilities":
                return "、".join(n for pk, n in facility_names.items() if pk in value) or "（なし）"
            if key == "calendar":
                return calendars[value]
            if key == "participants":
                return names(value, users)
            if key == "persons":
                return names(value, persons)
            if key == "deal":
                return deals.get(value, "（なし）")
            return value or "（なし）"

        days = [timezone.localtime(target.start_at).date() for target, _ in plan.currents]
        with_year = len({d.year for d in days}) > 1

        def day_list(items):
            shown = [
                f"{f'{d.year}/' if with_year else ''}{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）"
                for d in items[:5]
            ]
            rest = len(items) - len(shown)
            return "、".join(shown) + (f" ほか{rest}件" if rest else "")

        changes = []
        for key in plan.changed:
            groups = {}
            for day, (_, current) in zip(days, plan.currents):
                groups.setdefault(current[key], []).append(day)
            after = plan.after[key]
            changes.append(
                {
                    "label": services.SERIES_ITEM_LABELS[key],
                    "after": "（空にします）"
                    if key in ("place", "memo") and not after
                    else text(key, after),
                    "before": [
                        {
                            "value": text(key, value),
                            "count": len(items),
                            "days": day_list(items),
                            "same": value == after,
                        }
                        for value, items in groups.items()
                    ],
                    "varies": len(groups) > 1,
                    "differing": plan.differing[key],
                }
            )
        return changes

    def _render_series_confirm(self, request, event, form, plan, conflicts=None):
        """まとめて変更の確認。件数と初日・最終日、上書きする項目を出す。"""
        values = form.event_values()
        pref_map = AccessListService.get_calendar_list_pref_map(request.user)

        def preview(period):
            return SimpleNamespace(start_at=period[0], end_at=period[1], is_all_day=period[2])

        mail_count = None
        if form.cleaned_data["notify"]:
            mail_count = _count_mail_recipients(request.user, plan.participant_ids)
        diff = None
        if "calendar" in plan.changed:
            diff = services.compute_series_calendar_diff(plan, values["calendar"])
        respond, template_name = render, "schedules/event_series_confirm.html"
        if _in_window(request):
            respond, template_name = render_window, "schedules/_event_series_confirm_window.html"
        return respond(
            request,
            template_name,
            {
                "event": event,
                "event_title": values["title"],
                "series_count": len(plan.targets),
                "first_event": preview(plan.periods[0]),
                "last_event": preview(plan.periods[-1]),
                "items": self._series_changes(plan, pref_map),
                "diff": diff,
                "conflicts": plan.conflicts if conflicts is None else conflicts,
                "facility_changed": "facilities" in plan.changed,
                "reservation_changes": plan.reservation_changes,
                "mail_count": mail_count,
                "series_token": plan.token,
                "hidden_values": _post_values(request, "confirm_series"),
                "action_url": request.path,
                "back": BackNavigator(request),
                "active_menu": "schedules:event_list",
            },
        )

    def _post_series(self, request, event, form):
        """「これ以降の予定もまとめて変更」。確認の画面を通してから保存する。"""
        try:
            opened_at = parse_datetime(request.POST.get("base_updated_at", ""))
        except ValueError:
            opened_at = None
        values = form.event_values()
        try:
            plan = services.plan_series_update(
                request.user, event, values=values, expected_updated_at=opened_at
            )
            if request.POST.get("confirm_series") != plan.token or plan.conflicts:
                return self._render_series_confirm(request, event, form, plan)
            opened_plan = plan
            plan, snapshots = services.update_events_from(
                event.pk,
                operator=request.user,
                values=values,
                expected_updated_at=opened_at,
                expected_token=plan.token,
            )
        except services.SeriesDateChangedError:
            form.add_error(
                None,
                "日付を変えた場合は、この予定だけを変更します。「この予定だけ」にしました。"
                "内容を確かめて、もう一度保存してください。",
            )
            return self._render(request, event, form, scope="one")
        except (PermissionDenied, services.EventConflictError) as exc:
            form.add_error(None, str(exc))
            return self._render(request, event, form)
        except ValidationError as exc:
            conflicts = getattr(exc, "conflicts", None)
            if conflicts:
                # 確認のあとで、他の人が予約した。空いていない回を出し直す
                return self._render_series_confirm(
                    request, event, form, opened_plan, conflicts
                )
            form.add_error(None, format_validation_error(exc))
            return self._render(request, event, form)
        messages.success(request, f"{len(plan.targets)}件の予定を更新しました。")
        if form.cleaned_data["notify"]:
            _report_mail(
                request,
                notifications.send_series_updated(request.user, snapshots, plan.changed),
            )
        if _in_window(request):
            return _saved_response(request, event)
        back = BackNavigator(request)
        return redirect(back.redirect_to_detail(_detail_url(event)))

    def get(self, request, pk):
        event = self._get_event(request, pk)
        form = EventForm(user=request.user, event=event, initial=self._initial(request, event))
        return self._render(request, event, form)

    def post(self, request, pk):
        event = self._get_event(request, pk)
        form = EventForm(request.POST, user=request.user, event=event)
        if not form.is_valid() or request.POST.get("return_to_form"):
            return self._render(request, event, form)
        if event.repeat_group and request.POST.get("scope") == "from_here":
            return self._post_series(request, event, form)

        calendar = form.cleaned_data["calendar"]
        try:
            if calendar.pk != event.calendar_id:
                services.validate_event_calendar_move(request.user, event, calendar)
                if request.POST.get("confirm_calendar_change") != str(calendar.pk):
                    return self._render_confirm(request, event, form)
            notify = form.cleaned_data["notify"]
            before = services.build_event_snapshot(event) if notify else None
            updated = services.update_event(
                event.pk, operator=request.user, **form.event_values()
            )
        except ValidationError as exc:
            form.add_error(None, format_validation_error(exc))
            return self._render(request, event, form)
        messages.success(request, "予定を更新しました。")
        if notify:
            _report_mail(
                request,
                notifications.send_event_updated(
                    request.user, before, services.build_event_snapshot(updated)
                ),
            )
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
        notify = bool(request.POST.get("notify"))
        if request.POST.get("scope") == "from_here":
            try:
                snapshots = services.delete_events_from(event.pk, operator=request.user)
            except (PermissionDenied, ValidationError) as exc:
                message = (
                    format_validation_error(exc)
                    if isinstance(exc, ValidationError)
                    else str(exc)
                )
                if _in_window(request):
                    return JsonResponse({"ok": False, "message": message})
                messages.error(request, message)
                return _redirect_with_back(request, detail_url)
            messages.success(request, f"予定「{title}」を{len(snapshots)}件削除しました。")
            if notify:
                _report_mail(
                    request,
                    notifications.send_series_deleted(request.user, snapshots),
                )
        else:
            try:
                snapshot = services.delete_event(event.pk, operator=request.user)
            except ValidationError as exc:
                message = format_validation_error(exc)
                if _in_window(request):
                    return JsonResponse({"ok": False, "message": message})
                messages.error(request, message)
                return _redirect_with_back(request, detail_url)
            messages.success(request, f"予定「{title}」を削除しました。")
            if notify:
                _report_mail(
                    request, notifications.send_event_deleted(request.user, snapshot)
                )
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
        return JsonResponse(
            {"results": search_visible_persons(request.user, request.GET.get("q", ""))}
        )
