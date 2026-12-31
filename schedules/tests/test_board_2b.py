"""月・週・日の画面の並びと帯の段（仕様書 §13.1・§16）。"""

import datetime

from django.test import SimpleTestCase

from schedules import board, ordering
from schedules.models import Event
from schedules.tests.base import at


def date(month, day, year=2027):
    return datetime.date(year, month, day)


def item(title, first, last=None, *, all_day=False, hour=9, participants=()):
    """DB に保存しない予定で、帯 1 本の材料を作る（first・last は 2027 年 1 月の日）。"""
    last = last or first
    if all_day:
        start_at, end_at = at(first), at(last + 1)
    else:
        start_at, end_at = at(first, hour), at(last, hour + 1)
    event = Event(title=title, start_at=start_at, end_at=end_at, is_all_day=all_day)
    first_day, last_day = board.calc_day_span(start_at, end_at)
    return board.BoardItem(
        event=event,
        first_day=first_day,
        last_day=last_day,
        participant_ids=frozenset(participants),
    )


class PeriodTests(SimpleTestCase):
    def test_week_starts_on_sunday(self):
        self.assertEqual(board.calc_week_start(date(1, 10)), date(1, 10))
        self.assertEqual(board.calc_week_start(date(1, 9)), date(1, 3))
        self.assertEqual(board.calc_weekday_text(date(1, 10)), "日")
        self.assertEqual(board.calc_weekday_text(date(1, 9)), "土")

    def test_month_has_four_to_six_weeks(self):
        self.assertEqual(len(board.calc_month_weeks(date(2, 15, 2026))), 4)
        self.assertEqual(len(board.calc_month_weeks(date(2, 15))), 5)
        weeks = board.calc_month_weeks(date(1, 20))
        self.assertEqual((len(weeks), weeks[0], weeks[-1]), (6, date(12, 27, 2026), date(1, 31)))

    def test_shifted_month_crosses_the_year(self):
        self.assertEqual(board.calc_shifted_month(date(1, 31), -1), date(12, 1, 2026))
        self.assertEqual(board.calc_shifted_month(date(12, 31, 2026), 1), date(1, 1))

    def test_day_span_excludes_the_end(self):
        self.assertEqual(board.calc_day_span(at(10), at(11)), (date(1, 10), date(1, 10)))
        self.assertEqual(board.calc_day_span(at(10, 22), at(11)), (date(1, 10), date(1, 10)))
        self.assertEqual(board.calc_day_span(at(10, 22), at(11, 1)), (date(1, 10), date(1, 11)))


class BandTests(SimpleTestCase):
    def test_order_is_multi_day_then_all_day_then_timed(self):
        items = [
            item("時刻あり", 11, hour=8),
            item("終日", 11, all_day=True),
            item("複数日", 11, 12, all_day=True),
        ]
        bands = board.calc_week_bands(items, date(1, 10))
        self.assertEqual(
            [(b.item.event.title, b.col, b.span, b.lane) for b in bands],
            [("複数日", 2, 2, 0), ("終日", 2, 1, 1), ("時刻あり", 2, 1, 2)],
        )
        self.assertEqual([b.time_text for b in bands], ["終日", "終日", "8:00"])

    def test_multi_day_band_is_cut_at_saturday(self):
        items = [item("出張", 15, 19)]
        first = board.calc_week_bands(items, date(1, 10))[0]
        second = board.calc_week_bands(items, date(1, 17))[0]
        self.assertEqual((first.col, first.span, first.starts_here), (6, 2, True))
        self.assertEqual((second.col, second.span, second.starts_here), (1, 3, False))
        self.assertEqual(first.time_text, "9:00")
        self.assertEqual(second.time_text, "")

    def test_month_limit_counts_multi_day_bands(self):
        items = [item("長期", 10, 12, all_day=True)]
        items += [item(f"予定{n}", 11, hour=8 + n) for n in range(6)]
        shown, hidden = board.calc_limited_bands(board.calc_week_bands(items, date(1, 10)))
        self.assertEqual(len([b for b in shown if b.col == 2]), 4)
        self.assertEqual(hidden, [0, 2, 0, 0, 0, 0, 0])

    def test_day_texts(self):
        self.assertEqual(item("a", 10).day_text, "9:00〜10:00")
        self.assertEqual(item("b", 10, all_day=True).day_text, "終日")
        self.assertEqual(item("c", 10, 12, all_day=True).day_text, "1/10〜1/12")


class OrderingTests(SimpleTestCase):
    def test_departments_follow_sort_order_and_no_department_is_last(self):
        from accounts.models import CustomUser, Department

        second = Department(pk=1, name="営業", sort_order=2)
        first = Department(pk=2, name="総務", sort_order=1)
        users = [
            CustomUser(pk=1, username="c"),
            CustomUser(pk=2, username="b", department=second),
            CustomUser(pk=3, username="a", department=first),
            CustomUser(pk=4, username="a2", department=second),
        ]
        groups = ordering.calc_grouped_users(users)
        self.assertEqual(
            [(d.name if d else None, [u.username for u in members]) for d, members in groups],
            [("総務", ["a"]), ("営業", ["a2", "b"]), (None, ["c"])],
        )
