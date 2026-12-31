"""予定の表示用のテンプレートタグ。"""

import datetime

from django.template import Library
from django.utils import timezone
from django.utils.html import format_html

from common.list_colors import FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR
from permissions.templatetags.list_pref_tags import list_badge

register = Library()

WEEKDAYS = "月火水木金土日"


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
