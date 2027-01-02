"""月・週・日の画面の組み立て（スケジュール・タスク仕様書 §13.1）。

予定と、期限のあるタスクを、同じ帯として扱う。週は日曜始まり。帯の段の割り当ては calc_week_bands() の 1 か所にする（§17.1-5）。
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from common.list_colors import FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR
from permissions.list_pref_services import sanitize_hex_color
from persons.models import Person
from schedules import ordering
from schedules.models import EventPerson
from schedules.permissions import visible_events_for
from tasks.models import TaskPerson
from tasks.permissions import visible_tasks_for

WEEKDAYS = "日月火水木金土"
MAX_SELECTED_USERS = 20
MIN_YEAR = 1900
MAX_YEAR = 2999

GROUP_MULTI_DAY = 0
GROUP_ALL_DAY = 1
GROUP_TIMED = 2
GROUP_TASK = 3

# タスクの状態の絞り込み（完了・未完／未完のみ／完了のみ）
TASK_STATUS_CHOICES = [("all", "完了・未完"), ("open", "未完のみ"), ("done", "完了のみ")]


def calc_weekday_text(date: datetime.date) -> str:
    """[性質] 純関数（DB操作なし・副作用なし）"""
    return WEEKDAYS[(date.weekday() + 1) % 7]


def calc_week_start(date: datetime.date) -> datetime.date:
    """date を含む週の日曜日。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return date - datetime.timedelta(days=(date.weekday() + 1) % 7)


def calc_month_weeks(date: datetime.date) -> list[datetime.date]:
    """date の月を表示する週（4〜6 週）の、日曜日の一覧。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    first = date.replace(day=1)
    next_first = calc_shifted_month(first, 1)
    week = calc_week_start(first)
    weeks = []
    while week < next_first:
        weeks.append(week)
        week += datetime.timedelta(days=7)
    return weeks


def calc_shifted_month(date: datetime.date, months: int) -> datetime.date:
    """date の月から months か月ずらした月の 1 日。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    index = date.year * 12 + (date.month - 1) + months
    return datetime.date(index // 12, index % 12 + 1, 1)


def calc_day_span(start_at, end_at) -> tuple[datetime.date, datetime.date]:
    """予定がかかる最初の日と最後の日。終了（終日は翌日 0 時）は含まない。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    first = timezone.localtime(start_at).date()
    last = timezone.localtime(end_at - datetime.timedelta(microseconds=1)).date()
    return first, max(first, last)


@dataclass
class BoardItem:
    """画面に出す予定 1 件。"""

    event: object
    first_day: datetime.date
    last_day: datetime.date
    participant_ids: frozenset
    calendar_name: str = ""
    # 利用者のカレンダーの順番（0 から。閲覧できないカレンダーは最後）
    calendar_rank: int = 0
    background_color: str = FALLBACK_BACKGROUND_COLOR
    text_color: str = FALLBACK_TEXT_COLOR
    # ドラッグで動かせる予定だけに入る（画面側で指定する）
    move_url: str = ""
    # 動かしたときにメールで知らせる相手の人数（move_url があるときだけ）
    mail_count: int = 0
    # 編集できるのに動かせないときの理由（帯のキャプションに添える）
    lock_note: str = ""

    is_task = False

    @property
    def title(self) -> str:
        return self.event.title

    @property
    def sort_id(self) -> str:
        return str(self.event.pk)

    @property
    def sort_start(self):
        return self.event.start_at

    @property
    def is_all_day(self) -> bool:
        return self.event.is_all_day

    @property
    def updated_at_text(self) -> str:
        """ドラッグで保存するときの競合の確認に使う（マイクロ秒まで）。"""
        return self.event.updated_at.isoformat()

    @property
    def is_multi_day(self) -> bool:
        return self.first_day != self.last_day

    @property
    def group(self) -> int:
        """1 日の中の並び（複数日 → 終日・単日 → 時刻。§13.1）。"""
        if self.is_multi_day:
            return GROUP_MULTI_DAY
        return GROUP_ALL_DAY if self.event.is_all_day else GROUP_TIMED

    @property
    def start_text(self) -> str:
        """帯に出す時刻（開始の時刻。終日は「終日」）。"""
        if self.event.is_all_day:
            return "終日"
        start = timezone.localtime(self.event.start_at)
        return f"{start.hour}:{start.minute:02d}"

    @property
    def day_text(self) -> str:
        """日の画面の「日時」の文字。"""
        if self.is_multi_day:
            return (
                f"{self.first_day.month}/{self.first_day.day}〜"
                f"{self.last_day.month}/{self.last_day.day}"
            )
        if self.event.is_all_day:
            return "終日"
        end = timezone.localtime(self.event.end_at)
        end_hour = end.hour
        if end.date() > self.first_day:
            end_hour = 24
        return f"{self.start_text}〜{end_hour}:{end.minute:02d}"

    @property
    def aria_text(self) -> str:
        days = f"{self.first_day.month}月{self.first_day.day}日"
        if self.is_multi_day:
            days += f"から{self.last_day.month}月{self.last_day.day}日"
        return f"{self.event.title}、{days}、{self.start_text}"


@dataclass
class TaskBoardItem:
    """画面に出すタスク 1 件（期限の日に出す）。ドラッグでは動かさない。"""

    task: object
    first_day: datetime.date
    last_day: datetime.date
    participant_ids: frozenset
    list_name: str = ""
    # 利用者のタスクリストの順番（0 から。閲覧できないリストは最後）
    calendar_rank: int = 0
    background_color: str = FALLBACK_BACKGROUND_COLOR
    text_color: str = FALLBACK_TEXT_COLOR
    preview_url: str = ""
    menu_url: str = ""

    is_task = True
    is_multi_day = False
    is_all_day = False
    group = GROUP_TASK
    start_text = ""  # 帯に時刻は出さない
    day_text = "期限"

    @property
    def title(self) -> str:
        return self.task.title

    @property
    def sort_id(self) -> str:
        return str(self.task.pk)

    @property
    def sort_start(self):
        return self.first_day

    @property
    def state_text(self) -> str:
        return "完了" if self.task.is_completed else "未完"

    @property
    def aria_text(self) -> str:
        return (
            f"タスク（{self.state_text}）{self.task.title}、"
            f"期限 {self.first_day.month}月{self.first_day.day}日"
        )


def calc_item_sort_key(item) -> tuple:
    """月・週の 1 日の中の並びのキー（複数日 → 終日・単日 → 時刻 → タスク）。

    時刻で決まらないところ（終日・複数日・同じ開始時刻・タスク）は、カレンダー（タスクリスト）の順。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return (
        item.group,
        item.first_day,
        -(item.last_day - item.first_day).days,
        item.sort_start,
        item.calendar_rank,
        item.title,
        item.sort_id,
    )


def calc_day_sort_key(item) -> tuple:
    """日の画面の並びのキー（タスク → 複数日 → 終日 → 時刻）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return (not item.is_task, *calc_item_sort_key(item))


@dataclass
class Band:
    """1 週の中の帯 1 本。col は 1（日曜）〜7（土曜）。"""

    item: BoardItem | TaskBoardItem
    col: int
    span: int
    lane: int
    starts_here: bool

    @property
    def row(self) -> int:
        """1 行目は日付なので、帯は 2 行目から。"""
        return self.lane + 2

    @property
    def time_text(self) -> str:
        """続きの帯には、時刻を出さない（終日は「終日」を出す）。"""
        if self.starts_here or self.item.is_all_day:
            return self.item.start_text
        return ""


def calc_week_bands(items, week_start: datetime.date) -> list[Band]:
    """1 週ぶんの帯の段を決める。

    各日の中で、複数日 → 終日・単日 → 時刻 → タスクの順に、上から積む。
    複数日の帯は、週の終わりの土曜で切る。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] items: BoardItem・TaskBoardItem の並び, week_start: 日曜日
    [出力] Band の一覧（日の順・段の順）
    """
    week_end = week_start + datetime.timedelta(days=6)
    targets = [i for i in items if i.first_day <= week_end and i.last_day >= week_start]
    used = [set() for _ in range(7)]
    floor = [0] * 7
    bands = []
    for group in (GROUP_MULTI_DAY, GROUP_ALL_DAY, GROUP_TIMED, GROUP_TASK):
        for item in sorted((i for i in targets if i.group == group), key=calc_item_sort_key):
            first = max(item.first_day, week_start)
            last = min(item.last_day, week_end)
            columns = range((first - week_start).days, (last - week_start).days + 1)
            lane = max(floor[c] for c in columns)
            while any(lane in used[c] for c in columns):
                lane += 1
            for c in columns:
                used[c].add(lane)
            bands.append(
                Band(
                    item=item,
                    col=columns[0] + 1,
                    span=len(columns),
                    lane=lane,
                    starts_here=item.first_day >= week_start,
                )
            )
        floor = [max(used[c]) + 1 if used[c] else 0 for c in range(7)]
    return sorted(bands, key=lambda b: (b.col, b.lane))


def find_board_items(
    user,
    *,
    first_day: datetime.date,
    last_day: datetime.date,
    pref_map: dict,
    calendar_ids: set,
    person_ids=(),
) -> list[BoardItem]:
    """期間にかかる予定のうち、月・週・日の画面に出すものを返す。

    社員の条件はここでは絞らない（行ごとに当てる）。非表示のカレンダーは出さない。
    閲覧できないカレンダーの予定（参加者として見えるもの）は、カレンダーの条件に関係なく、
    灰色で出す。

    [性質] 準関数（DB読み取り）
    [入力] user, 期間, pref_map: get_calendar_list_pref_map の結果, calendar_ids: 選んだカレンダー,
           person_ids: 相手先の条件（見えるパーソンだけが効く）
    [出力] list[BoardItem]
    """
    start = timezone.make_aware(datetime.datetime.combine(first_day, datetime.time(0, 0)))
    end = timezone.make_aware(
        datetime.datetime.combine(last_day + datetime.timedelta(days=1), datetime.time(0, 0))
    )
    viewable_ids = set(pref_map)
    hidden_ids = {pk for pk, pref in pref_map.items() if pref["is_hidden"]}
    queryset = (
        visible_events_for(user)
        .filter(start_at__lt=end, end_at__gt=start)
        .exclude(calendar_id__in=hidden_ids)
        .filter(Q(calendar_id__in=calendar_ids) | ~Q(calendar_id__in=viewable_ids))
    )
    if person_ids:
        queryset = queryset.filter(
            Exists(
                EventPerson.objects.filter(
                    event_id=OuterRef("pk"),
                    person_id__in=Person.objects.visible_for(user)
                    .filter(pk__in=person_ids)
                    .values("pk"),
                )
            )
        )
    ranks = {
        pk: rank
        for rank, pk in enumerate(
            sorted(
                pref_map,
                key=lambda pk: ordering.calc_calendar_sort_key(pk, pref_map, pref_map[pk]["label"]),
            )
        )
    }
    items = []
    for event in queryset.select_related("calendar").prefetch_related("event_users"):
        first, last = calc_day_span(event.start_at, event.end_at)
        item = BoardItem(
            event=event,
            first_day=first,
            last_day=last,
            participant_ids=frozenset(row.user_id for row in event.event_users.all()),
            calendar_name=event.calendar.name,
            calendar_rank=ranks.get(event.calendar_id, len(ranks)),
        )
        pref = pref_map.get(event.calendar_id)
        if pref is not None:
            item.calendar_name = pref["label"]
            item.background_color = (
                sanitize_hex_color(pref["effective_background_color"])
                or FALLBACK_BACKGROUND_COLOR
            )
            item.text_color = (
                sanitize_hex_color(pref["effective_text_color"]) or FALLBACK_TEXT_COLOR
            )
        items.append(item)
    return items


def find_board_tasks(
    user,
    *,
    first_day: datetime.date,
    last_day: datetime.date,
    pref_map: dict,
    status: str = "all",
    person_ids=(),
) -> list[TaskBoardItem]:
    """期間に期限があるタスクのうち、月・週・日の画面に出すものを返す。

    社員の条件はここでは絞らない（行ごとに当てる）。非表示のタスクリストは出さない。
    閲覧できないタスクリストのタスク（木の参加者として見えるもの）は、灰色で出す。

    [性質] 準関数（DB読み取り）
    [入力] user, 期間, pref_map: get_task_list_pref_map の結果, status: all/open/done,
           person_ids: 相手先の条件（見えるパーソンだけが効く）
    [出力] list[TaskBoardItem]
    """
    hidden_ids = {pk for pk, pref in pref_map.items() if pref["is_hidden"]}
    queryset = (
        visible_tasks_for(user)
        .filter(due_date__range=(first_day, last_day))
        .exclude(root__task_list_id__in=hidden_ids)
    )
    if status == "open":
        queryset = queryset.filter(completed_at__isnull=True)
    elif status == "done":
        queryset = queryset.filter(completed_at__isnull=False)
    if person_ids:
        queryset = queryset.filter(
            Exists(
                TaskPerson.objects.filter(
                    task_id=OuterRef("pk"),
                    person_id__in=Person.objects.visible_for(user)
                    .filter(pk__in=person_ids)
                    .values("pk"),
                )
            )
        )
    ranks = {
        pk: rank
        for rank, pk in enumerate(
            sorted(
                pref_map,
                key=lambda pk: ordering.calc_calendar_sort_key(pk, pref_map, pref_map[pk]["label"]),
            )
        )
    }
    items = []
    for task in queryset.select_related("root__task_list").prefetch_related("task_users"):
        list_id = task.root.task_list_id
        item = TaskBoardItem(
            task=task,
            first_day=task.due_date,
            last_day=task.due_date,
            participant_ids=frozenset(row.user_id for row in task.task_users.all()),
            list_name=task.root.task_list.name,
            calendar_rank=ranks.get(list_id, len(ranks)),
        )
        pref = pref_map.get(list_id)
        if pref is not None:
            item.list_name = pref["label"]
            item.background_color = (
                sanitize_hex_color(pref["effective_background_color"])
                or FALLBACK_BACKGROUND_COLOR
            )
            item.text_color = (
                sanitize_hex_color(pref["effective_text_color"]) or FALLBACK_TEXT_COLOR
            )
        items.append(item)
    return items


def find_staff_users(user_ids=None):
    """社員を選ぶ画面・週と日の行に出す、有効なユーザー。

    [性質] 準関数（DB読み取り）
    """
    queryset = get_user_model().objects.filter(is_active=True)
    if user_ids is not None:
        queryset = queryset.filter(pk__in=user_ids)
    return queryset.select_related("department", "person__primary_contact")


def get_selected_user_ids(raw_values) -> tuple[list[int], list[str]]:
    """URL の社員の指定を確かめる（20 人まで。無効・存在しない ID は除く）。

    [性質] 準関数（DB読み取り）
    [入力] raw_values: URL の user の値の一覧
    [出力] (ユーザー ID の一覧, 注意書きの一覧)
    """
    notices = []
    requested = []
    for value in raw_values:
        if value not in requested:
            requested.append(value)
    if len(requested) > MAX_SELECTED_USERS:
        notices.append(f"社員は{MAX_SELECTED_USERS}人までです。先頭の{MAX_SELECTED_USERS}人を表示しています。")
        requested = requested[:MAX_SELECTED_USERS]
    numbers = [int(v) for v in requested if v.isdigit() and len(v) <= 18]
    active = set(find_staff_users(numbers).values_list("pk", flat=True))
    selected = [pk for pk in numbers if pk in active]
    if len(selected) != len(requested):
        notices.append("無効なユーザー、または存在しないユーザーは、表示していません。")
    return selected, notices
