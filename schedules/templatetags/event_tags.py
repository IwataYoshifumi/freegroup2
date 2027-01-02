"""予定の表示用のテンプレートタグ。"""

import datetime
import re

from django.template import Library
from django.utils import timezone
from django.utils.html import conditional_escape, format_html
from django.utils.safestring import mark_safe

from common.list_colors import FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR
from permissions.templatetags.list_pref_tags import list_badge

register = Library()

WEEKDAYS = "月火水木金土日"
ONE_DAY = datetime.timedelta(days=1)
# 「2/6（土）」「2027/2/6（土）」「2027-02-06（土）」
DATE_PATTERN = re.compile(r"(?:\d{4}[-/])?\d{1,2}[-/]\d{1,2}（[月火水木金土日]）")


@register.filter
def keep_dates(text):
    """文の中の日付を、途中で折り返さないように囲む。

    [性質] 純関数
    """
    return mark_safe(
        DATE_PATTERN.sub(r'<span class="app-nowrap">\g<0></span>', str(conditional_escape(text)))
    )


def _date_text(value) -> str:
    return f"{value:%Y-%m-%d}（{WEEKDAYS[value.weekday()]}）"


@register.filter
def event_period(event) -> str:
    """予定の日時を画面の文字にする。終日の予定は、時刻を出さず、最終日を出す（§6.2）。"""
    start = timezone.localtime(event.start_at)
    end = timezone.localtime(event.end_at)
    if event.is_all_day:
        last = end.date() - datetime.timedelta(days=1)
        if last <= start.date():
            return f"{_date_text(start)} 終日"
        return f"{_date_text(start)} 〜 {_date_text(last)} 終日"
    if start.date() == end.date():
        return f"{_date_text(start)} {start:%H:%M} 〜 {end:%H:%M}"
    return f"{_date_text(start)} {start:%H:%M} 〜 {_date_text(end)} {end:%H:%M}"


@register.filter
def conflict_groups(conflicts) -> list:
    """重なりを回ごとにまとめる。回の日時は見出しに1回だけ出し、相手の予約は違う分だけを書く。

    [性質] 純関数
    [入力] facilities の find_series_conflicts の結果（回の開始の順）
    [出力] [{"period", "rows": [{"facility", "who", "time"}]}]
    """
    groups, shown, previous = [], set(), None
    for row in conflicts or []:
        period, reserved = row["period"], row["reserved"]
        key = (period.start_at, period.end_at)
        if not groups or groups[-1]["key"] != key:
            groups.append({"key": key, "period": period, "rows": []})
            previous = None
        full = event_period(reserved)
        day = timezone.localtime(period.start_at).date()
        start = timezone.localtime(reserved.start_at)
        end = timezone.localtime(reserved.end_at)
        if full == event_period(period):
            time = "同じ時間"
        elif start.date() == day and reserved.is_all_day and end.date() - start.date() <= ONE_DAY:
            time = "終日"
        elif start.date() == day and not reserved.is_all_day and end.date() == day:
            time = f"{start:%H:%M} 〜 {end:%H:%M}"
        else:
            # 日をまたぐ長い予約は、いくつもの回に重なる。期間は最初の1回だけ書く
            time = "上と同じ期間" if full in shown else full
            shown.add(full)
        if time == previous and time not in ("同じ時間", "上と同じ期間"):
            text = "上と同じ時間"
        else:
            text = time
        previous = time
        if text != "同じ時間":  # ずれて重なる相手の時間
            text = f"予約済み {text}"
        groups[-1]["rows"].append({"facility": row["facility"], "who": row["who"], "time": text})
    return groups


@register.simple_tag
def calendar_badge(calendar, pref_map):
    """予定のカレンダー名の札。利用者の表示名と色で出す。

    閲覧できないカレンダー（参加者として予定が見えるだけのもの）は、元の名前を灰色で出す（§4.1.1）。
    """
    pref = pref_map.get(calendar.pk)
    if pref is not None:
        return list_badge(calendar, pref_map, pref["label"])
    return format_html(
        '<span class="app-list-badge" style="background-color: {}; color: {};">{}</span>',
        FALLBACK_BACKGROUND_COLOR,
        FALLBACK_TEXT_COLOR,
        calendar.name,
    )


@register.simple_tag
def calendar_original_name(calendar, pref_map) -> str:
    """表示名が元の名前と違うときだけ、元の名前を返す（§4.1.2）。"""
    pref = pref_map.get(calendar.pk)
    if pref is not None and pref["label"] != calendar.name:
        return calendar.name
    return ""
