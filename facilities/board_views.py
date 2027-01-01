"""予約表（月・週・日）の画面。画面の作りは、スケジュールの月・週・日にそろえる。"""

import dataclasses
import datetime

from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from back_navigator.back_navigator import BackNavigator
from common.list_colors import FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR
from facilities import board
from facilities.models import FacilityList
from facilities.permissions import reservable_facilities_for
from permissions.list_pref_services import accessible_list_ids_for_kind, set_list_visibility
from schedules import board as calendar_board
from schedules import calendar_views
from schedules.views import _parse_date


class FacilityListVisibilityView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """サイドバーの施設リストのチェックの保存。「リスト表示設定」の表示・非表示と同じ設定を書く。

    施設ごとの表示・非表示は、ブラウザに覚えるので、ここでは扱わない。
    """

    permission_required = "facilities.view_facility"

    def post(self, request):
        shown = request.POST.get("shown")
        if shown not in ("0", "1"):
            return JsonResponse({"ok": False}, status=400)
        ids = accessible_list_ids_for_kind(request.user, "facility_list")
        wanted = request.POST.get("facility_list", "")
        target = next(
            (row for row in FacilityList.objects.filter(pk__in=ids) if str(row.pk) == wanted),
            None,
        )
        if target is None:
            return JsonResponse({"ok": False}, status=404)
        set_list_visibility(
            user=request.user, kind="facility_list", target_list=target, is_hidden=shown == "0"
        )
        return JsonResponse({"ok": True})


# 表示の切り替えや色を変えたあとの「戻る」で、変える前の古い画面が出ないようにする
@method_decorator(never_cache, name="dispatch")
class ReservationBoardView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """月・週・日の共通部分（期間の移動と、帯の行き先）。"""

    permission_required = "facilities.view_facility"
    mode = ""
    title = ""
    template_name = ""

    def build_board(self, items, facilities, anchor, today):
        raise NotImplementedError

    def _anchor(self, today):
        anchor = _parse_date(self.request.GET.get("date"))
        if anchor is None or not calendar_board.MIN_YEAR <= anchor.year <= calendar_board.MAX_YEAR:
            return today
        return anchor

    def day_url(self, date):
        url = self.day_back.append_url(reverse("facilities:reservation_day"))
        return f"{url}{'&' if '?' in url else '?'}date={date.isoformat()}"

    def get(self, request):
        user = request.user
        today = timezone.localdate()
        anchor = self._anchor(today)
        first_day, last_day, period_label, previous, following = self.get_period(anchor)

        back = BackNavigator(request)
        back.push_current(title=self.title, keys=["date"])
        self.day_back = BackNavigator(request) if self.mode == "day" else back

        pref_map = board.get_facility_list_pref_map(user)
        cookie_name = board.calc_hidden_cookie_name(user)
        hidden_ids = board.calc_hidden_facility_ids(request.COOKIES.get(cookie_name))
        facilities = board.find_board_facilities(user, pref_map, hidden_ids)
        items = board.find_reservation_items(
            user, facilities, pref_map, first_day=first_day, last_day=last_day
        )
        # 受付を止めた施設は、この期間に予約があるときだけ出す
        reserved = {item.facility_id for item in items}
        facilities = [f for f in facilities if f.is_active or f.pk in reserved]
        for item in items:
            pk = {"pk": item.reservation.pk}
            item.preview_url = back.append_url(
                reverse("facilities:reservation_fragment", kwargs=pk)
            )
            item.menu_url = back.append_url(reverse("facilities:reservation_menu", kwargs=pk))

        page_url = request.path
        if self.mode == "day":
            page_url = self.day_back.append_url(page_url)

        def here(date):
            return f"{page_url}{'&' if '?' in page_url else '?'}date={date.isoformat()}"

        can_reserve = reservable_facilities_for(user).exists()
        context = self.build_board(items, facilities, anchor, today)
        context.update(
            {
                "back": back,
                "day_back": self.day_back,
                "mode": self.mode,
                "anchor": anchor,
                "period_label": period_label,
                "previous_url": here(previous),
                "next_url": here(following),
                "today_url": here(today),
                "month_url": f"{reverse('facilities:reservation_month')}?date={anchor.isoformat()}",
                "week_url": f"{reverse('facilities:reservation_week')}?date={anchor.isoformat()}",
                "day_view_url": self.day_url(anchor),
                "create_url": (
                    f"{reverse('facilities:reservation_create')}?date={anchor.isoformat()}"
                    if can_reserve
                    else ""
                ),
                "quick_create_url": (
                    back.append_url(reverse("facilities:reservation_quick_create"))
                    if can_reserve
                    else ""
                ),
                "has_facilities": bool(facilities),
                "facility_sidebar": board.find_sidebar_groups(user, pref_map, hidden_ids),
                "facility_cookie": cookie_name,
                "default_background_color": FALLBACK_BACKGROUND_COLOR,
                "default_text_color": FALLBACK_TEXT_COLOR,
                "active_menu": "facilities:reservation_board",
            }
        )
        return render(request, self.template_name, context)


def _lane_rows(bands) -> int:
    return max((band.lane + 1 for band in bands), default=0)


class ReservationMonthView(ReservationBoardView):
    mode = "month"
    title = "施設予約（月）"
    template_name = "facilities/reservation_month.html"
    get_period = calendar_views.MonthView.get_period

    def build_board(self, items, facilities, anchor, today):
        # 月の表はどの施設か分からないので、帯の件名の前に施設の名前を付ける
        for item in items:
            item.event.title = f"{item.reservation.facility.name}：{item.event.title}"
        weeks = []
        for week_start in calendar_board.calc_month_weeks(anchor):
            bands = calendar_board.calc_week_bands(items, week_start)
            days = []
            for index in range(7):
                date = week_start + datetime.timedelta(days=index)
                days.append(
                    {
                        "date": date,
                        "col": index + 1,
                        "is_today": date == today,
                        "is_other_month": date.month != anchor.month,
                        "url": self.day_url(date),
                    }
                )
            row_count = 1 + _lane_rows(bands)
            weeks.append(
                {
                    "days": days,
                    "bands": bands,
                    "background_span": row_count + 1,
                    "grid_rows": calendar_views._grid_rows(row_count),
                }
            )
        return {"weeks": weeks, "weekdays": list(calendar_board.WEEKDAYS)}


class ReservationWeekView(ReservationBoardView):
    """行＝施設、列＝日（§10.3 の予約表）。"""

    mode = "week"
    title = "施設予約（週）"
    template_name = "facilities/reservation_week.html"
    get_period = calendar_views.WeekView.get_period

    def build_board(self, items, facilities, anchor, today):
        start = calendar_board.calc_week_start(anchor)
        days = []
        for index in range(7):
            date = start + datetime.timedelta(days=index)
            days.append(
                {
                    "date": date,
                    "col": index + 1,
                    "weekday": calendar_board.calc_weekday_text(date),
                    "is_today": date == today,
                    "url": self.day_url(date),
                }
            )
        rows = []
        for facility in facilities:
            bands = calendar_board.calc_week_bands(
                [i for i in items if i.facility_id == facility.pk], start
            )
            for band in bands:
                band.range_parts = board.calc_range_parts(band.item, band.starts_here)
            lane_rows = _lane_rows(bands)
            rows.append(
                {
                    "facility": facility,
                    "bands": bands,
                    "background_span": lane_rows + 2,
                    "grid_rows": calendar_views._grid_rows(lane_rows + 1),
                }
            )
        return {"days": days, "rows": rows}


class ReservationDayView(ReservationBoardView):
    mode = "day"
    title = "施設予約（日）"
    template_name = "facilities/reservation_day.html"
    get_period = calendar_views.DayView.get_period

    def build_board(self, items, facilities, anchor, today):
        items = sorted(items, key=calendar_board.calc_item_sort_key)
        groups = []
        for facility in facilities:
            if not groups or groups[-1]["facility_list"].pk != facility.facility_list_id:
                groups.append({"facility_list": facility.facility_list, "rows": []})
            groups[-1]["rows"].append(
                {
                    "facility": facility,
                    "items": [i for i in items if i.facility_id == facility.pk],
                }
            )
        return {"groups": groups}
