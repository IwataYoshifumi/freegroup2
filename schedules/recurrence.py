"""繰り返し（簡易型）の日付の計算（スケジュール・タスク仕様書 §7）。

毎回、開始日から数えて計算する（開始日＋間隔×n回目）。その月にない日は、月末にする。
"""

from __future__ import annotations

import calendar
import datetime

REPEAT_DAY = "day"
REPEAT_WEEK = "week"
REPEAT_MONTH = "month"

REPEAT_CHOICES = [
    ("", "繰り返さない"),
    (REPEAT_DAY, "日で繰り返す"),
    (REPEAT_WEEK, "週で繰り返す"),
    (REPEAT_MONTH, "月で繰り返す"),
]

# 一度に作れる件数の上限（§7）
REPEAT_LIMIT = 366


def calc_added_months(date: datetime.date, months: int) -> datetime.date:
    """date の months か月後の同じ日。その月にない日は、月末にする。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    total = date.year * 12 + (date.month - 1) + months
    year, month = total // 12, total % 12 + 1
    return datetime.date(year, month, min(date.day, calendar.monthrange(year, month)[1]))


def calc_repeat_dates(start_date, repeat_type, interval: int, until) -> list:
    """繰り返しで作る予定の開始日（until まで）。

    上限を超えるかどうかが分かるように、REPEAT_LIMIT + 1 件で打ち切る。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] start_date, until: date / repeat_type: "day" | "week" | "month" / interval: 1 以上
    [出力] list[date]
    """
    dates = []
    while len(dates) <= REPEAT_LIMIT:
        step = interval * len(dates)
        try:
            if repeat_type == REPEAT_DAY:
                date = start_date + datetime.timedelta(days=step)
            elif repeat_type == REPEAT_WEEK:
                date = start_date + datetime.timedelta(weeks=step)
            else:
                date = calc_added_months(start_date, step)
        except (OverflowError, ValueError):
            break
        if date > until:
            break
        dates.append(date)
    return dates


def calc_repeat_text(repeat_type, interval: int) -> str:
    """繰り返しの間隔を表す言葉（毎日・2週ごと など）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    every, unit = {
        REPEAT_DAY: ("毎日", "日"),
        REPEAT_WEEK: ("毎週", "週"),
        REPEAT_MONTH: ("毎月", "か月"),
    }[repeat_type]
    return every if interval == 1 else f"{interval}{unit}ごと"
