"""施設と単独の予約の画面。詳細・入力は、画面とウインドウで同じ中身を使う。"""

from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View

from back_navigator.back_navigator import BackNavigator
from common.archive import format_validation_error
from facilities import board, services
from facilities.forms import FacilityForm, ReservationForm
from facilities.models import Facility, FacilityList
from facilities.permissions import (
    can_add_facility,
    can_cancel_reservation,
    can_change_facility,
    can_change_reservation,
    can_delete_facility,
    get_admin_list_ids,
    reservable_facilities_for,
    visible_facilities_for,
    visible_reservations_for,
)
from permissions.services import AccessListService
from schedules.forms import DEFAULT_END_TIME, DEFAULT_START_TIME, to_form_period
from schedules.permissions import can_view_event
from schedules.views import _in_window, _parse_date, _parse_uuids, render_window


def _respond(request, *, heading, body, context, window_input="", detail_url=""):
    """同じ中身を、ウインドウの中身か、1つの画面として返す。

    [性質] 準関数（テンプレートの描画）
    """
    context = {
        **context,
        "heading": heading,
        "body_template": body,
        "window_input": window_input,
        "window_detail_url": detail_url,
        "in_window": _in_window(request),
        "back": context.get("back") or BackNavigator(request),
        "active_menu": context.get("active_menu", "facilities:reservation_board"),
    }
    if context["in_window"]:
        return render_window(request, "facilities/window.html", context)
    return render(request, "facilities/page.html", context)


def _ok_or_redirect(request, url, **data):
    """保存できたときの応答。ウインドウには JSON、画面には行き先への移動。"""
    if _in_window(request):
        return JsonResponse({"ok": True, **data})
    return redirect(url)


# ---- 予約 ----


def _get_reservation(user, pk):
    return get_object_or_404(
        visible_reservations_for(user).select_related(
            "facility__facility_list", "owner", "event"
        ),
        pk=pk,
    )


def _board_url(reservation):
    date = timezone.localtime(reservation.start_at).date()
    return f"{reverse('facilities:reservation_week')}?date={date.isoformat()}"


def _reservation_detail_context(request, reservation, back) -> dict:
    user = request.user
    event_visible = bool(reservation.event_id) and can_view_event(user, reservation.event)
    title_hidden = bool(reservation.event_id) and not event_visible
    can_change = can_change_reservation(user, reservation)
    # 日時の書き方は予定と同じ（event_period フィルタに渡す形）
    period = SimpleNamespace(
        start_at=reservation.start_at,
        end_at=reservation.end_at,
        is_all_day=board.calc_is_all_day(reservation.start_at, reservation.end_at),
    )
    # 予定名のリンク。ウインドウでは中身を予定の詳細に入れ替え、画面では予定の詳細画面へ移る
    event_url = ""
    event_window_url = ""
    if event_visible:
        kwargs = {"pk": reservation.event_id}
        event_url = back.append_url(reverse("schedules:event_detail", kwargs=kwargs))
        event_window_url = back.append_url(
            reverse("schedules:event_fragment", kwargs=kwargs)
        )
    return {
        "reservation": reservation,
        "period": period,
        "title_hidden": title_hidden,
        "display_title": board.HIDDEN_TITLE if title_hidden else reservation.title,
        "event_url": event_url,
        "event_window_url": event_window_url,
        "can_change": can_change,
        "can_cancel": can_cancel_reservation(user, reservation),
        "can_change_owner": can_change,
        "owner_candidates": (
            services.get_reservation_owner_candidates(reservation) if can_change else []
        ),
        "back": back,
        "actions_template": "facilities/_reservation_actions.html",
        "modals_template": "facilities/_reservation_modals.html",
    }


class ReservationDetailView(LoginRequiredMixin, View):
    """予約の詳細（画面と、帯を押したときのウインドウ）。"""

    def get(self, request, pk):
        reservation = _get_reservation(request.user, pk)
        back = BackNavigator(request)
        if not _in_window(request):
            back.push_current(title="予約の詳細", keys=["page"])
        return _respond(
            request,
            heading="予約の詳細",
            body="facilities/_reservation_detail.html",
            context=_reservation_detail_context(request, reservation, back),
            detail_url=request.get_full_path(),
        )


class ReservationFragmentView(ReservationDetailView):
    """帯を押したときのウインドウの中身。"""

    def get(self, request, pk):
        reservation = _get_reservation(request.user, pk)
        context = _reservation_detail_context(request, reservation, BackNavigator(request))
        context.update(
            {
                "heading": "予約の詳細",
                "body_template": "facilities/_reservation_detail.html",
                "window_detail_url": request.get_full_path(),
                "in_window": True,
            }
        )
        return render_window(request, "facilities/window.html", context)


class ReservationMenuView(LoginRequiredMixin, View):
    """帯の右クリックメニューの項目。権限のある操作だけを返す。"""

    def get(self, request, pk):
        reservation = _get_reservation(request.user, pk)
        back = BackNavigator(request)

        def url(name):
            return back.append_url(reverse(f"facilities:{name}", kwargs={"pk": pk}))

        items = [
            {
                "label": "詳細",
                "url": url("reservation_detail"),
                "window": url("reservation_fragment"),
            }
        ]
        if can_change_reservation(request.user, reservation):
            items.append(
                {
                    "label": "編集",
                    "url": url("reservation_update"),
                    "window": url("reservation_update"),
                }
            )
        if can_cancel_reservation(request.user, reservation):
            items.append(
                {
                    "label": "削除",
                    "url": url("reservation_detail") + "#delete",
                    "window": url("reservation_fragment"),
                    "then": "delete",
                }
            )
        return JsonResponse({"items": items})


def _initial_reservation(request) -> dict:
    date = _parse_date(request.GET.get("date")) or timezone.localdate()
    initial = {
        "start_date": date,
        "end_date": date,
        "start_time": DEFAULT_START_TIME,
        "end_time": DEFAULT_END_TIME,
    }
    ids = _parse_uuids([request.GET.get("facility", "")])
    if ids:
        initial["facility"] = reservable_facilities_for(request.user).filter(pk=ids[0]).first()
    return initial


def _save_new_reservation(request, form):
    """作れなければ、フォームにエラーを足して None を返す。"""
    if not form.is_valid():
        return None
    try:
        return services.create_reservation(operator=request.user, **form.reservation_values())
    except ValidationError as exc:
        form.add_error(None, format_validation_error(exc))
        return None


class ReservationCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    permission_required = "facilities.add_reservation"

    def _render(self, request, form):
        return _respond(
            request,
            heading="予約の登録",
            body="facilities/_reservation_form.html",
            context={
                "form": form,
                "action_url": request.path,
                "submit_label": "登録する",
                "submit_class": "app-btn--primary",
                "cancel_url": reverse("facilities:reservation_week"),
            },
            window_input="create",
        )

    def get(self, request):
        if not reservable_facilities_for(request.user).exists():
            raise PermissionDenied
        return self._render(
            request, ReservationForm(user=request.user, initial=_initial_reservation(request))
        )

    def post(self, request):
        if request.POST.get("from_quick"):
            # 小さな登録ダイアログの「詳しく入力」。入力した内容を引き継ぐだけで、保存しない
            initial = _initial_reservation(request)
            names = ("facility", "title", "start_date", "start_time", "end_date", "end_time")
            initial.update(
                {name: request.POST[name] for name in names if request.POST.get(name)}
            )
            initial["is_all_day"] = bool(request.POST.get("is_all_day"))
            return self._render(request, ReservationForm(user=request.user, initial=initial))
        form = ReservationForm(request.POST, user=request.user)
        reservation = _save_new_reservation(request, form)
        if reservation is None:
            return self._render(request, form)
        messages.success(request, f"予約「{reservation.title}」を登録しました。")
        return _ok_or_redirect(request, _board_url(reservation))


class ReservationQuickCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """予約表の空いている所をダブルクリックしたときの、小さな登録ダイアログ。"""

    permission_required = "facilities.add_reservation"

    def _render(self, request, form):
        return render(
            request,
            "facilities/_quick_reservation_form.html",
            {"form": form, "back": BackNavigator(request), "action_url": request.get_full_path()},
        )

    def get(self, request):
        return self._render(
            request,
            ReservationForm(
                user=request.user, auto_id="quick_%s", initial=_initial_reservation(request)
            ),
        )

    def post(self, request):
        form = ReservationForm(request.POST, user=request.user, auto_id="quick_%s")
        reservation = _save_new_reservation(request, form)
        if reservation is None:
            return self._render(request, form)
        messages.success(request, f"予約「{reservation.title}」を登録しました。")
        return JsonResponse({"ok": True})


class ReservationUpdateView(LoginRequiredMixin, View):
    def _get(self, request, pk):
        reservation = _get_reservation(request.user, pk)
        if not can_change_reservation(request.user, reservation):
            raise PermissionDenied
        return reservation

    def _render(self, request, reservation, form):
        return _respond(
            request,
            heading="予約の変更",
            body="facilities/_reservation_form.html",
            context={
                "form": form,
                "action_url": request.path,
                "submit_label": "保存する",
                "submit_class": "app-btn--success",
                "cancel_url": reverse(
                    "facilities:reservation_detail", kwargs={"pk": reservation.pk}
                ),
            },
            window_input="edit",
        )

    def get(self, request, pk):
        reservation = self._get(request, pk)
        initial = {"facility": reservation.facility, "title": reservation.title}
        is_all_day = board.calc_is_all_day(reservation.start_at, reservation.end_at)
        initial["is_all_day"] = is_all_day
        initial.update(to_form_period(reservation.start_at, reservation.end_at, is_all_day))
        form = ReservationForm(user=request.user, reservation=reservation, initial=initial)
        return self._render(request, reservation, form)

    def post(self, request, pk):
        reservation = self._get(request, pk)
        form = ReservationForm(request.POST, user=request.user, reservation=reservation)
        if form.is_valid():
            try:
                services.update_reservation(
                    reservation.pk, operator=request.user, **form.reservation_values()
                )
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            else:
                messages.success(request, "予約を更新しました。")
                kwargs = {"pk": reservation.pk}
                return _ok_or_redirect(
                    request,
                    reverse("facilities:reservation_detail", kwargs=kwargs),
                    fragment_url=BackNavigator(request).append_url(
                        reverse("facilities:reservation_fragment", kwargs=kwargs)
                    ),
                )
        return self._render(request, reservation, form)


class ReservationDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        reservation = _get_reservation(request.user, pk)
        if not can_cancel_reservation(request.user, reservation):
            raise PermissionDenied
        url = _board_url(reservation)
        title = reservation.title
        try:
            services.cancel_reservation(reservation.pk, operator=request.user)
        except ValidationError as exc:
            message = format_validation_error(exc)
            if _in_window(request):
                return JsonResponse({"ok": False, "message": message})
            messages.error(request, message)
            return redirect(url)
        messages.success(request, f"予約「{title}」を削除しました。")
        return _ok_or_redirect(request, url)


class ReservationChangeOwnerView(LoginRequiredMixin, View):
    def post(self, request, pk):
        reservation = _get_reservation(request.user, pk)
        if not can_change_reservation(request.user, reservation):
            raise PermissionDenied
        raw = request.POST.get("new_owner", "")
        new_owner = (
            get_user_model().objects.filter(pk=int(raw)).first() if raw.isdigit() else None
        )
        try:
            services.change_reservation_owner(
                reservation.pk, operator=request.user, new_owner=new_owner
            )
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
        else:
            messages.success(request, "予約者を変えました。")
        back = BackNavigator(request)
        name = "reservation_fragment" if _in_window(request) else "reservation_detail"
        return redirect(back.append_url(reverse(f"facilities:{name}", kwargs={"pk": pk})))


# ---- 施設 ----

FACILITY_MENU = "facilities:facility_list"


def _get_facility(user, pk):
    return get_object_or_404(
        visible_facilities_for(user).select_related("facility_list"), pk=pk
    )


class FacilityListView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """施設の一覧（見られる施設リストの施設を、リストごとにまとめる。§10.3）。"""

    permission_required = "facilities.view_facility"

    def get(self, request):
        user = request.user
        back = BackNavigator(request)
        back.push_current(title="施設の一覧", keys=["page"])
        facilities = list(
            visible_facilities_for(user).order_by("name", "id")
        )
        groups = [
            {
                "facility_list": facility_list,
                "facilities": [f for f in facilities if f.facility_list_id == facility_list.pk],
            }
            for facility_list in FacilityList.objects.filter(
                pk__in=AccessListService.accessible_facility_list_ids(user)
            ).order_by("name")
        ]
        return render(
            request,
            "facilities/facility_list.html",
            {
                "back": back,
                "groups": groups,
                "can_add": can_add_facility(user),
                "active_menu": FACILITY_MENU,
            },
        )


def _facility_detail_context(request, facility, back) -> dict:
    user = request.user
    return {
        "facility": facility,
        "can_change": can_change_facility(user, facility),
        "can_delete": can_delete_facility(user, facility),
        "has_reservations": facility.reservations.exists(),
        "back": back,
        "active_menu": FACILITY_MENU,
        "actions_template": "facilities/_facility_actions.html",
        "modals_template": "facilities/_facility_modals.html",
    }


class FacilityDetailView(LoginRequiredMixin, View):
    def get(self, request, pk):
        facility = _get_facility(request.user, pk)
        back = BackNavigator(request)
        if not _in_window(request):
            back.push_current(title=f"施設: {facility.name}", keys=["page"])
        return _respond(
            request,
            heading="施設の詳細",
            body="facilities/_facility_detail.html",
            context=_facility_detail_context(request, facility, back),
            detail_url=request.get_full_path(),
        )


def _render_facility_form(request, form, *, heading, create):
    return _respond(
        request,
        heading=heading,
        body="facilities/_facility_form.html",
        context={
            "form": form,
            "action_url": request.path,
            "submit_label": "登録する" if create else "保存する",
            "submit_class": "app-btn--primary" if create else "app-btn--success",
            "cancel_url": reverse("facilities:facility_list"),
            "active_menu": FACILITY_MENU,
        },
        window_input="create" if create else "edit",
    )


class FacilityCreateView(LoginRequiredMixin, View):
    def _check(self, request):
        if not can_add_facility(request.user):
            raise PermissionDenied

    def get(self, request):
        self._check(request)
        return _render_facility_form(
            request, FacilityForm(user=request.user), heading="施設の登録", create=True
        )

    def post(self, request):
        self._check(request)
        form = FacilityForm(request.POST, user=request.user)
        if form.is_valid():
            try:
                facility = services.create_facility(operator=request.user, **form.cleaned_data)
            except ValidationError as exc:
                form.add_error(None, format_validation_error(exc))
            else:
                messages.success(request, f"施設「{facility.name}」を登録しました。")
                return _ok_or_redirect(request, reverse("facilities:facility_list"))
        return _render_facility_form(request, form, heading="施設の登録", create=True)


class FacilityUpdateView(LoginRequiredMixin, View):
    """施設の変更。施設リストを付け替えるときは、見られる人の変化を確認してもらう。"""

    def _get(self, request, pk):
        facility = _get_facility(request.user, pk)
        if not can_change_facility(request.user, facility):
            raise PermissionDenied
        return facility

    def get(self, request, pk):
        facility = self._get(request, pk)
        initial = {
            "facility_list": facility.facility_list,
            "name": facility.name,
            "description": facility.description,
            "is_active": facility.is_active,
        }
        form = FacilityForm(user=request.user, facility=facility, initial=initial)
        return _render_facility_form(request, form, heading="施設の変更", create=False)

    def post(self, request, pk):
        facility = self._get(request, pk)
        form = FacilityForm(request.POST, user=request.user, facility=facility)
        if not form.is_valid() or request.POST.get("return_to_form"):
            return _render_facility_form(request, form, heading="施設の変更", create=False)
        target = form.cleaned_data["facility_list"]
        if target.pk != facility.facility_list_id:
            if target.pk not in get_admin_list_ids(request.user, include_disabled=False):
                raise PermissionDenied
            if request.POST.get("confirm_list_change") != str(target.pk):
                return self._confirm(request, facility, target)
        try:
            services.update_facility(facility.pk, operator=request.user, **form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, format_validation_error(exc))
            return _render_facility_form(request, form, heading="施設の変更", create=False)
        messages.success(request, "施設を更新しました。")
        return _ok_or_redirect(
            request, reverse("facilities:facility_detail", kwargs={"pk": facility.pk})
        )

    def _confirm(self, request, facility, target):
        skip = {"csrfmiddlewaretoken", BackNavigator.PARAM_NAME, "confirm_list_change"}
        return _respond(
            request,
            heading="施設リストの付け替えの確認",
            body="facilities/_facility_list_confirm.html",
            context={
                "facility": facility,
                "target_list": target,
                "diff": services.compute_facility_list_diff(facility, target),
                "hidden_values": [
                    (name, value)
                    for name, values in request.POST.lists()
                    if name not in skip
                    for value in values
                ],
                "action_url": request.path,
                "active_menu": FACILITY_MENU,
            },
            window_input="edit",
        )


class FacilityDeleteView(LoginRequiredMixin, View):
    def post(self, request, pk):
        facility = _get_facility(request.user, pk)
        if not can_delete_facility(request.user, facility):
            raise PermissionDenied
        name = facility.name
        try:
            services.delete_facility(facility.pk, operator=request.user)
        except ValidationError as exc:
            message = format_validation_error(exc)
            if _in_window(request):
                return JsonResponse({"ok": False, "message": message})
            messages.error(request, message)
            return redirect("facilities:facility_detail", pk=pk)
        messages.success(request, f"施設「{name}」を削除しました。")
        return _ok_or_redirect(request, reverse("facilities:facility_list"))
