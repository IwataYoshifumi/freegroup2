"""予定の表示用のテンプレートタグ。"""

import datetime

from django.template import Library
from django.utils import timezone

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
