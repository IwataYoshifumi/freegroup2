"""月・週・日の画面と、帯を押したときの詳細（スケジュール・タスク仕様書 §13.1・§13.3）。"""

import datetime
from urllib.parse import urlencode

from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache

from back_navigator.back_navigator import BackNavigator
from common.list_colors import (
    FALLBACK_BACKGROUND_COLOR,
    FALLBACK_TEXT_COLOR,
    calc_effective_list_colors,
)
from permissions.list_pref_services import sanitize_hex_color
from permissions.services import AccessListService
from persons.models import Person
from schedules import board, display_services, notifications, ordering, services
from schedules.permissions import (
    can_create_event,
    get_editable_event_ids,
)
from schedules.views import (
    _get_viewable_event,
    _parse_date,
    _parse_uuids,
    event_detail_context,
    render_window,
)
from tasks.permissions import can_create_task
from tasks.views import build_task_list_choices

FILTER_KEYS = ["date", "f", "user", "person", "task_status"]


# 表示の切り替えや順番・色を変えたあとの「戻る」で、変える前の古い画面が出ないようにする
@method_decorator(never_cache, name="dispatch")
class CalendarBoardView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """月・週・日の共通部分（絞り込みの条件・サイドバーのカレンダー・期間の移動）。"""

    permission_required = "schedules.view_event"
    mode = ""
    title = ""
    template_name = ""

    # ---- 期間（画面ごと） ----
    def get_period(self, anchor):
        """(最初の日, 最後の日, 期間の表示, 前の基準日, 次の基準日)"""
        raise NotImplementedError

    def build_board(self, items, user_ids, anchor, today, days_context):
        raise NotImplementedError

    # ---- 条件 ----
    def _anchor(self, today):
        anchor = _parse_date(self.request.GET.get("date"))
        if anchor is None or not board.MIN_YEAR <= anchor.year <= board.MAX_YEAR:
            return today
        return anchor

    def _conditions(self, pref_map):
        """URL の条件。指定がなければ、自分だけ。

        カレンダーは URL で選ばない。非表示の設定（サイドバーのチェック）だけで決める。
        """
        params = self.request.GET
        available = {pk for pk, pref in pref_map.items() if not pref["is_hidden"]}
        if params.get("f") != "1":
            return {
                "explicit": False,
                "calendar_ids": available,
                "user_ids": [self.request.user.pk],
                "person_ids": [],
                "task_status": "all",
                "notices": [],
            }
        user_ids, notices = board.get_selected_user_ids(params.getlist("user"))
        user_ids = self._drop_hidden_users(user_ids, notices)
        task_status = params.get("task_status", "all")
        return {
            "explicit": True,
            "calendar_ids": available,
            "user_ids": user_ids,
            "person_ids": _parse_uuids(params.getlist("person")),
            "task_status": (
                task_status if task_status in dict(board.TASK_STATUS_CHOICES) else "all"
            ),
            "notices": notices,
        }

    def _drop_hidden_users(self, user_ids, notices) -> list:
        """非表示にした社員・部署の社員を、指定から外す（注意書きを足す）。"""
        visible = {
            user.pk
            for user in ordering.calc_visible_users(
                board.find_staff_users(user_ids), self.request.user, self.display_prefs
            )
        }
        if len(visible) != len(user_ids):
            notices.append("非表示にしている社員は、表示していません。")
        return [pk for pk in user_ids if pk in visible]

    def _query(self, conditions, date):
        pairs = []
        if conditions["explicit"]:
            pairs.append(("f", "1"))
            pairs += [("user", str(pk)) for pk in conditions["user_ids"]]
            pairs += [("person", str(pk)) for pk in conditions["person_ids"]]
            if conditions["task_status"] != "all":
                pairs.append(("task_status", conditions["task_status"]))
        pairs.append(("date", date.isoformat()))
        return urlencode(pairs)

    @staticmethod
    def _with_query(url, query) -> str:
        return f"{url}{'&' if '?' in url else '?'}{query}"

    def day_url(self, conditions, date):
        """日の画面の URL。「戻る」の戻り先（月・週の画面）を一緒に運ぶ。"""
        # 戻り先は query の前に付ける（append_url は、同じ名前の値が複数ある query を 1 つにする）
        url = self.day_back.append_url(reverse("schedules:day"))
        return self._with_query(url, self._query(conditions, date))

    def _calendar_choices(self, pref_map):
        """サイドバーのカレンダー。非表示のものも、チェックを外した状態で出し続ける。"""
        def default_colors(pref):
            """利用者の色がないときに効く色（リストの既定の色、なければ灰色）。"""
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
                "text_color": sanitize_hex_color(pref["effective_text_color"])
                or FALLBACK_TEXT_COLOR,
                "checked": not pref["is_hidden"],
                # 色・表示名の設定ダイアログの初期値と保存先（保存は、リスト表示設定と同じ）
                "display_name": pref["display_name"],
                "own_background_color": pref["background_color"],
                "own_text_color": pref["text_color"],
                "default_background_color": default_colors(pref)[0],
                "default_text_color": default_colors(pref)[1],
                "save_url": reverse(
                    "permissions:calendar_list_pref_colors", kwargs={"list_pk": pk}
                ),
            }
            for pk, pref in pref_map.items()
        ]
        choices.sort(
            key=lambda c: ordering.calc_calendar_sort_key(c["pk"], pref_map, c["label"])
        )
        return choices

    def get(self, request):
        user = request.user
        today = timezone.localdate()
        anchor = self._anchor(today)
        pref_map = AccessListService.get_calendar_list_pref_map(user)
        self.display_prefs = display_services.get_display_preferences(user)
        conditions = self._conditions(pref_map)
        first_day, last_day, period_label, previous, following = self.get_period(anchor)

        back = BackNavigator(request)
        back.push_current(title=self.title, keys=FILTER_KEYS)
        # 日の画面へ行く URL に載せる戻り先。月・週からは、この画面へ戻る。
        # 日の画面の中の移動（前後の日など）は、来たときの戻り先だけを引き継ぐ
        # （日の画面を積むと、前に見ていた日へ戻ってしまう）。
        self.day_back = BackNavigator(request) if self.mode == "day" else back

        items = board.find_board_items(
            user,
            first_day=first_day,
            last_day=last_day,
            pref_map=pref_map,
            calendar_ids=conditions["calendar_ids"],
            person_ids=conditions["person_ids"],
        )
        # 日の画面は一覧表なので、ドラッグはない
        movable_ids = (
            get_editable_event_ids(user, [item.event for item in items])
            if self.mode != "day"
            else set()
        )
        # 変更できない施設の予約がある予定は、日付を動かせない（§13.5）
        facility_services = services.get_facility_services()
        locked_ids = (
            facility_services.get_locked_event_ids(user, movable_ids)
            if facility_services is not None
            else set()
        )
        movable_ids = movable_ids - locked_ids
        # ドラッグの確認に出す「N人にメールを送ります」の人数
        mailable = notifications.get_mailable_user_ids(user) if movable_ids else set()
        for item in items:
            if item.event.pk in locked_ids:
                item.lock_note = "施設の予約があるため、日付は動かせません"
            if item.event.pk in movable_ids:
                item.move_url = reverse("schedules:event_move", kwargs={"pk": item.event.pk})
                item.mail_count = len(mailable & item.participant_ids)
            item.preview_url = back.append_url(
                reverse("schedules:event_fragment", kwargs={"pk": item.event.pk})
            )
            item.menu_url = back.append_url(
                reverse("schedules:event_menu", kwargs={"pk": item.event.pk})
            )

        # タスクは、見る権限のある人にだけ足す（ドラッグはない）
        show_tasks = user.has_perm("tasks.view_task")
        task_pref_map = AccessListService.get_task_list_pref_map(user) if show_tasks else {}
        if show_tasks:
            task_items = board.find_board_tasks(
                user,
                first_day=first_day,
                last_day=last_day,
                pref_map=task_pref_map,
                status=conditions["task_status"],
                person_ids=conditions["person_ids"],
            )
            for item in task_items:
                kwargs = {"pk": item.task.pk}
                item.preview_url = back.append_url(reverse("tasks:task_detail", kwargs=kwargs))
                item.menu_url = back.append_url(reverse("tasks:task_menu", kwargs=kwargs))
            items += task_items

        # この画面の中の移動先。日の画面は、戻り先を引き継ぐ
        page_url = request.path
        if self.mode == "day":
            page_url = self.day_back.append_url(page_url)
        context = self.build_board(items, conditions, anchor, today)
        shown_items = context.pop("shown_items")

        calendar_choices = self._calendar_choices(pref_map)
        selected_users = set(conditions["user_ids"])
        staff_groups = [
            (department, [(u, u.pk in selected_users) for u in members])
            for department, members in ordering.calc_grouped_users(
                ordering.calc_visible_users(board.find_staff_users(), user, self.display_prefs),
                self.display_prefs,
            )
        ]
        selected_persons = (
            list(
                Person.objects.visible_for(user)
                .filter(pk__in=conditions["person_ids"])
                .select_related("primary_contact__company")
            )
            if conditions["person_ids"]
            else []
        )
        can_create = can_create_event(user)
        task_create_url = (
            reverse("tasks:task_create") if show_tasks and can_create_task(user) else ""
        )
        context.update(
            {
                "back": back,
                "mode": self.mode,
                "period_label": period_label,
                "anchor": anchor,
                "previous_url": self._with_query(page_url, self._query(conditions, previous)),
                "next_url": self._with_query(page_url, self._query(conditions, following)),
                "today_url": self._with_query(page_url, self._query(conditions, today)),
                "day_back": self.day_back,
                "month_url": f"{reverse('schedules:month')}?{self._query(conditions, anchor)}",
                "week_url": f"{reverse('schedules:week')}?{self._query(conditions, anchor)}",
                "day_view_url": self.day_url(conditions, anchor),
                "create_url": (
                    f"{reverse('schedules:event_create')}?date={anchor.isoformat()}"
                    if can_create
                    else ""
                ),
                "calendar_choices": calendar_choices,
                "show_tasks": show_tasks,
                "task_list_choices": build_task_list_choices(task_pref_map),
                "task_status": conditions["task_status"],
                "task_status_choices": board.TASK_STATUS_CHOICES,
                "task_create_url": (
                    f"{task_create_url}?date={anchor.isoformat()}" if task_create_url else ""
                ),
                # 空いている所の右クリックの「新規タスク」。日付と社員は画面の側で足す
                "task_quick_url": task_create_url,
                "show_participant_only_task_legend": any(
                    item.is_task and item.task.root.task_list_id not in task_pref_map
                    for item in shown_items
                ),
                # 完了にした知らせの「元に戻す」の戻り先
                "return_to": request.get_full_path(),
                # 登録できるカレンダーがなければ、登録のダイアログは開かない
                "quick_create_url": (
                    back.append_url(reverse("schedules:event_quick_create"))
                    if can_create
                    else ""
                ),
                "show_calendar_sidebar": True,
                "show_participant_only_legend": any(
                    not item.is_task and item.event.calendar_id not in pref_map
                    for item in shown_items
                ),
                # 初期の条件（自分だけ・相手先なし）と違うか。絞り込みを閉じていても文字で知らせる
                "filter_changed": conditions["explicit"]
                and (
                    selected_users != {user.pk}
                    or bool(conditions["person_ids"])
                    or conditions["task_status"] != "all"
                ),
                "staff_groups": staff_groups,
                "max_users": board.MAX_SELECTED_USERS,
                "selected_persons": selected_persons,
                "notices": conditions["notices"],
                "reset_url": self._with_query(page_url, f"date={anchor.isoformat()}"),
                "active_menu": f"schedules:{self.mode}",
            }
        )
        return render(request, self.template_name, context)


def _visible_on_board(items, user_ids) -> list:
    """月の画面に出す予定：選んだ社員が参加者のものと、参加者のいないもの。"""
    selected = set(user_ids)
    return [
        item
        for item in items
        if not item.participant_ids or item.participant_ids & selected
    ]


def _grid_rows(row_count: int) -> str:
    """日付などの行と帯の段は中身の高さ、最後の行で残りの高さを埋める。"""
    return " ".join(["auto"] * row_count + ["1fr"])


class MonthView(CalendarBoardView):
    mode = "month"
    title = "スケジュール（月）"
    template_name = "schedules/calendar_month.html"

    def get_period(self, anchor):
        weeks = board.calc_month_weeks(anchor)
        today = timezone.localdate()

        def shifted(months):
            first = board.calc_shifted_month(anchor, months)
            if (first.year, first.month) == (today.year, today.month):
                return today
            return first

        return (
            weeks[0],
            weeks[-1] + datetime.timedelta(days=6),
            f"{anchor.year}年{anchor.month}月",
            shifted(-1),
            shifted(1),
        )

    def build_board(self, items, conditions, anchor, today):
        shown = _visible_on_board(items, conditions["user_ids"])
        weeks = []
        for week_start in board.calc_month_weeks(anchor):
            # 帯は全部出す。マスに入る数は画面の高さで決まるので、画面の側で数える
            bands = board.calc_week_bands(shown, week_start)
            lane_rows = max((band.lane + 1 for band in bands), default=0)
            days = []
            for index in range(7):
                date = week_start + datetime.timedelta(days=index)
                days.append(
                    {
                        "date": date,
                        "col": index + 1,
                        "is_today": date == today,
                        "is_other_month": date.month != anchor.month,
                        "url": self.day_url(conditions, date),
                    }
                )
            row_count = 1 + lane_rows
            weeks.append(
                {
                    "days": days,
                    "bands": bands,
                    "background_span": row_count + 1,
                    "grid_rows": _grid_rows(row_count),
                }
            )
        return {
            "weeks": weeks,
            "weekdays": list(board.WEEKDAYS),
            "shown_items": shown,
        }


class WeekView(CalendarBoardView):
    mode = "week"
    title = "スケジュール（週）"
    template_name = "schedules/calendar_week.html"

    def get_period(self, anchor):
        start = board.calc_week_start(anchor)
        end = start + datetime.timedelta(days=6)
        label = (
            f"{start.isoformat()}（{board.calc_weekday_text(start)}）〜 "
            f"{end.isoformat()}（{board.calc_weekday_text(end)}）"
        )
        week = datetime.timedelta(days=7)
        return start, end, label, anchor - week, anchor + week

    def build_board(self, items, conditions, anchor, today):
        start = board.calc_week_start(anchor)
        days = []
        for index in range(7):
            date = start + datetime.timedelta(days=index)
            days.append(
                {
                    "date": date,
                    "col": index + 1,
                    "weekday": board.calc_weekday_text(date),
                    "is_today": date == today,
                    "url": self.day_url(conditions, date),
                }
            )

        def row(row_items, *, user=None, department=None):
            bands = board.calc_week_bands(row_items, start)
            lane_rows = max((band.lane + 1 for band in bands), default=0)
            return {
                "user": user,
                "department": department,
                "bands": bands,
                # 1 行目は上の余白。帯は月の画面と同じく 2 行目から
                "background_span": lane_rows + 2,
                "grid_rows": _grid_rows(lane_rows + 1),
            }

        # 「参加者なし」の行は、その週に該当の予定があるときだけ出す（日の画面と同じ）
        shown = [i for i in items if not i.participant_ids]
        rows = [row(shown)] if shown else []
        shown = list(shown)
        users = board.find_staff_users(conditions["user_ids"])
        for department, members in ordering.calc_grouped_users(users, self.display_prefs):
            for member in members:
                row_items = [i for i in items if member.pk in i.participant_ids]
                shown += row_items
                rows.append(row(row_items, user=member, department=department))
        return {"days": days, "rows": rows, "shown_items": shown}


class DayView(CalendarBoardView):
    mode = "day"
    title = "スケジュール（日）"
    template_name = "schedules/calendar_day.html"

    def get_period(self, anchor):
        label = f"{anchor.isoformat()}（{board.calc_weekday_text(anchor)}）"
        day = datetime.timedelta(days=1)
        return anchor, anchor, label, anchor - day, anchor + day

    def build_board(self, items, conditions, anchor, today):
        items = sorted(items, key=board.calc_day_sort_key)
        nobody = [i for i in items if not i.participant_ids]
        shown = list(nobody)
        departments = []
        users = board.find_staff_users(conditions["user_ids"])
        for department, members in ordering.calc_grouped_users(users, self.display_prefs):
            rows = []
            for member in members:
                row_items = [i for i in items if member.pk in i.participant_ids]
                shown += row_items
                rows.append({"user": member, "items": row_items})
            departments.append({"department": department, "rows": rows})
        return {
            "nobody_items": nobody,
            "departments": departments,
            "has_events": bool(shown),
            "shown_items": shown,
        }


class EventFragmentView(LoginRequiredMixin, View):
    """帯を押したときのウインドウの中身。内容・操作・権限の判定は、詳細画面と同じ。"""

    def get(self, request, pk):
        event = _get_viewable_event(request, pk)
        context = event_detail_context(request, event, BackNavigator(request))
        # 添付の操作のあとは、このウインドウの中身を取り直す
        context.update({"in_window": True, "attachment_next": request.get_full_path()})
        return render_window(request, "schedules/_event_window.html", context)
