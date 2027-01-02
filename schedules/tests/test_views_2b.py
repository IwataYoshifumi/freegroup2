"""月・週・日の画面、帯の詳細、案件の欄、2a の画面の直し（仕様書 §12.1・§13.1・§16）。"""

import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from actionlogs.models import ActionLog
from permissions.test_helpers import create_restricted_deal_list, create_test_deal
from schedules.models import CalendarPreference, Event
from schedules.tests.base import ScheduleTestBase, at

_MEDIA = tempfile.mkdtemp(prefix="fg2-board-test-")


def tearDownModule():
    shutil.rmtree(_MEDIA, ignore_errors=True)


def url(name, event=None):
    return reverse(f"schedules:{name}", kwargs={"pk": event.pk} if event else None)


class BoardTestBase(ScheduleTestBase):
    def get(self, name, params=None, user=None):
        self.client.force_login(user or self.editor)
        response = self.client.get(url(name), {"date": "2027-01-11", **(params or {})})
        self.assertEqual(response.status_code, 200)
        return response

    def month_titles(self, response):
        return sorted(
            {band.item.event.title for week in response.context["weeks"] for band in week["bands"]}
        )

    def month_band(self, response, title):
        for week in response.context["weeks"]:
            for band in week["bands"]:
                if band.item.event.title == title:
                    return band
        self.fail(f"帯がありません: {title}")

    def make_hidden_calendar_event(self, title, participants):
        """editor に閲覧権限のないカレンダーの予定。"""
        calendar = self.make_calendar(
            "よそのカレンダー", self.make_acl(f"よそACL{title}", admins=[self.superuser])
        )
        return self.make_event(
            title=title, calendar=calendar, owner=self.superuser, participants=participants
        )

    def set_pref(self, user=None, **fields):
        CalendarPreference.objects.create(
            user=user or self.editor, calendar=self.calendar, **fields
        )


class DefaultAndFilterTests(BoardTestBase):
    def setUp(self):
        self.mine = self.make_event(title="自分の予定", participants=[self.editor])
        self.others = self.make_event(title="別の人の予定", participants=[self.editor2])
        self.nobody = self.make_event(title="参加者なしの予定")

    def test_default_is_only_myself_plus_events_without_participants(self):
        response = self.get("month")
        self.assertEqual(self.month_titles(response), ["参加者なしの予定", "自分の予定"])

    def test_selected_staff(self):
        response = self.get("month", {"f": "1", "calendar": self.calendar.pk, "user": self.editor2.pk})
        self.assertEqual(self.month_titles(response), ["別の人の予定", "参加者なしの予定"])

    def test_no_calendar_checked(self):
        self.set_pref(is_hidden=True)
        response = self.get("month", {"f": "1", "user": self.editor.pk})
        self.assertEqual(self.month_titles(response), [])

    def test_more_than_twenty_and_invalid_users_are_dropped_with_notice(self):
        response = self.get(
            "week",
            {"f": "1", "calendar": self.calendar.pk, "user": [str(self.editor.pk), "999999", "abc"]},
        )
        self.assertContains(response, "無効なユーザー、または存在しないユーザーは、表示していません。")
        self.assertEqual(
            [row["user"] for row in response.context["rows"]], [None, self.editor]
        )

        many = [str(self.editor.pk)] + [str(1000 + n) for n in range(19)] + [str(self.editor2.pk)]
        response = self.get("week", {"f": "1", "calendar": self.calendar.pk, "user": many})
        self.assertContains(response, "社員は20人までです。")
        self.assertEqual(
            [row["user"] for row in response.context["rows"]], [None, self.editor]
        )

    def test_person_filter(self):
        person = self.make_person("山田 太郎")
        self.make_event(title="訪問", participants=[self.editor], persons=[person])
        response = self.get(
            "month",
            {"f": "1", "calendar": self.calendar.pk, "user": self.editor.pk, "person": person.pk},
        )
        self.assertEqual(self.month_titles(response), ["訪問"])

    def test_links_keep_the_filters(self):
        params = {"f": "1", "calendar": self.calendar.pk, "user": [self.editor.pk, self.editor2.pk]}
        response = self.get("month", params)
        next_url = response.context["next_url"]
        self.assertIn(f"user={self.editor.pk}&user={self.editor2.pk}", next_url)
        self.assertIn("date=2027-02-01", next_url)
        self.assertNotIn("back_stack", next_url)

    def test_bad_date_falls_back_to_today(self):
        for value in ("x", "0001-01-01", "9999-12-31"):
            self.client.force_login(self.editor)
            for name in ("month", "week", "day"):
                self.assertEqual(self.client.get(url(name), {"date": value}).status_code, 200)

    def test_requires_permission(self):
        for name in ("month", "week", "day"):
            self.client.force_login(self.roleless)
            self.assertNotEqual(self.client.get(url(name)).status_code, 200)


class CalendarPreferenceTests(BoardTestBase):
    def test_hidden_calendar_is_not_shown(self):
        self.make_event(title="定例", participants=[self.editor])
        self.set_pref(is_hidden=True)
        for name in ("month", "week", "day"):
            self.assertNotContains(self.get(name), "定例")

    def test_display_name_on_board_and_legend(self):
        event = self.make_event(title="定例", participants=[self.editor])
        self.set_pref(display_name="私の呼び名")
        response = self.get("month")
        self.assertEqual(self.month_band(response, "定例").item.calendar_name, "私の呼び名")
        self.assertContains(response, "私の呼び名")
        # 元の名前は、設定ダイアログ用の値にだけ入る（画面の文字には出ない）
        self.assertNotContains(response, ">予定テストカレンダー<")
        self.assertContains(response, 'data-name="予定テストカレンダー"', count=2)

        fragment = self.client.get(url("event_fragment", event))
        self.assertContains(fragment, "私の呼び名")
        self.assertContains(fragment, "元の名前：予定テストカレンダー")

    def test_event_of_unviewable_calendar_is_gray_even_when_unchecked(self):
        self.make_hidden_calendar_event("招かれた会議", [self.editor])
        response = self.get("month", {"f": "1", "user": self.editor.pk})
        band = self.month_band(response, "招かれた会議")
        self.assertEqual(band.item.background_color, "#e5e7eb")
        self.assertContains(response, "参加している予定（カレンダーの閲覧権限なし）")

    def test_event_of_unviewable_calendar_without_me_is_not_shown(self):
        self.make_hidden_calendar_event("秘密の会議", [self.superuser])
        response = self.get("month", {"f": "1", "user": self.superuser.pk})
        self.assertNotContains(response, "秘密の会議")


class SidebarAndBarTests(BoardTestBase):
    def checkbox(self, checked):
        return (
            f'class="js-calendar-toggle" value="{self.calendar.pk}" autocomplete="off" '
            'aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown" '
            + ("checked disabled>" if checked else " disabled>")  # JavaScript が押せるようにする
        )

    def test_calendar_list_is_in_the_sidebar(self):
        self.make_event(title="定例", participants=[self.editor])
        for name in ("month", "week", "day"):
            response = self.get(name)
            self.assertContains(response, self.checkbox(True))
            # カレンダーの表示は利用者の設定なので、URL の条件には入れない
            self.assertNotContains(response, f'name="calendar" value="{self.calendar.pk}"')
            self.assertNotContains(response, "app-calendar__legend")

    def test_unchecked_calendar_stays_in_the_list(self):
        self.set_pref(is_hidden=True)
        response = self.get("month")
        self.assertContains(response, self.checkbox(False))

    def test_board_is_not_cached(self):
        """「戻る」で、チェックを切り替える前の画面をブラウザに使わせない。"""
        for name in ("month", "week", "day"):
            self.assertIn("no-store", self.get(name)["Cache-Control"], name)

    def test_list_screen_has_no_calendar_toggle(self):
        self.assertNotContains(self.get("event_list"), "js-calendar-toggle")

    def test_start_time_comes_before_the_title(self):
        self.make_event(title="出張", participants=[self.editor], start_at=at(11, 9), end_at=at(13, 17))
        response = self.get("month")
        self.assertContains(
            response,
            '<span class="app-calendar__bar-time">9:00</span> <span class="app-calendar__bar-title">出張</span>',
        )


class MonthViewTests(BoardTestBase):
    def test_month_gives_every_bar_and_a_place_for_the_rest(self):
        for n in range(7):
            self.make_event(title=f"予定{n}", participants=[self.editor], start_at=at(11, 8 + n), end_at=at(11, 9 + n))
        response = self.get("month")
        week = response.context["weeks"][2]
        monday = week["days"][1]
        # 帯は全部出す。画面の高さに入らない分を「その他 N 件」にするのは、画面の JavaScript
        self.assertEqual([band.lane for band in week["bands"]], list(range(7)))
        self.assertContains(response, 'data-col="2" data-span="1" data-lane="6"')
        self.assertIn("date=2027-01-11", monday["url"])
        self.assertContains(response, 'data-date-label="1月11日" hidden></a>')
        self.assertContains(response, "is-month-board")
        self.assertContains(response, "2027年1月")

    def test_bar_opens_the_fragment_with_back_stack(self):
        event = self.make_event(title="定例", participants=[self.editor])
        response = self.get("month")
        preview_url = self.month_band(response, "定例").item.preview_url
        self.assertIn(url("event_fragment", event), preview_url)
        self.assertIn("back_stack=", preview_url)
        self.assertContains(response, 'data-action="open-event-window"')

        fragment = self.client.get(preview_url)
        self.assertContains(fragment, url("event_update", event) + "?back_stack=")

    def test_create_button_only_for_those_who_can_create(self):
        self.assertContains(self.get("month"), f'{url("event_create")}?date=2027-01-11')
        self.assertNotContains(self.get("month", user=self.viewer), url("event_create"))


class WeekAndDayViewTests(BoardTestBase):
    def test_week_rows(self):
        self.make_event(title="自分の予定", participants=[self.editor])
        response = self.get("week")
        rows = response.context["rows"]
        # 参加者のいない予定がない週は、「参加者なし」の行を出さない
        self.assertEqual([row["user"] for row in rows], [self.editor])
        self.assertEqual([b.item.event.title for b in rows[0]["bands"]], ["自分の予定"])
        self.assertContains(response, "2027-01-10（日）〜 2027-01-16（土）")
        self.assertNotContains(response, "参加者なし")

    def test_week_nobody_row_only_in_the_week_with_such_events(self):
        self.make_event(title="誰もいない予定", start_at=at(13, 9), end_at=at(13, 10))
        response = self.get("week")
        rows = response.context["rows"]
        self.assertEqual([row["user"] for row in rows], [None, self.editor])
        self.assertEqual([b.item.event.title for b in rows[0]["bands"]], ["誰もいない予定"])
        self.assertContains(response, "参加者なし")
        following = self.get("week", {"date": "2027-01-18"})
        self.assertEqual([row["user"] for row in following.context["rows"]], [self.editor])
        self.assertNotContains(following, "参加者なし")

    def test_week_without_any_row_says_so(self):
        response = self.get("week", {"f": "1"})
        self.assertEqual(response.context["rows"], [])
        self.assertContains(response, "表示する予定・タスクはありません。")

    def test_day_without_events_says_so_only_once(self):
        # 社員の行があるときは、行の表示だけ
        response = self.get("day")
        self.assertContains(response, "予定・タスクはありません。", count=1)
        self.assertNotContains(response, "表示する予定・タスクはありません。")
        # 行が1つもないときは、表の文を出す
        response = self.get("day", {"f": "1"})
        self.assertContains(response, "表示する予定・タスクはありません。", count=1)
        # 「参加者なし」の行だけがあるときは、出さない
        self.make_event(title="誰もいない予定", start_at=at(11, 13), end_at=at(11, 14))
        response = self.get("day", {"f": "1"})
        self.assertNotContains(response, "予定・タスクはありません。")

    def test_day_rows(self):
        self.make_event(title="自分の予定", participants=[self.editor], start_at=at(11, 9), end_at=at(11, 10, 30))
        self.make_event(title="誰もいない予定", start_at=at(11, 13), end_at=at(11, 14))
        response = self.get("day")
        self.assertContains(response, "2027-01-11（月）")
        self.assertContains(response, "所属なし")
        self.assertContains(response, "9:00〜10:30")
        self.assertEqual(
            [i.event.title for i in response.context["nobody_items"]], ["誰もいない予定"]
        )
        rows = response.context["departments"][0]["rows"]
        self.assertEqual([i.event.title for i in rows[0]["items"]], ["自分の予定"])


@override_settings(MEDIA_ROOT=_MEDIA, PROTECTED_MEDIA_ROOT=_MEDIA)
class FragmentTests(BoardTestBase):
    def test_same_permission_as_detail(self):
        event = self.make_event(title="定例")
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url("event_fragment", event)).status_code, 403)

    def test_hides_persons_and_deal_the_viewer_may_not_see(self):
        hidden = self.make_hidden_person("秘密 花子")
        deal_list = create_restricted_deal_list(self.superuser)
        deal = create_test_deal(name="秘密の案件", owner=self.superuser, deal_list=deal_list)
        event = self.make_event(title="定例", persons=[hidden], deal=deal)
        self.client.force_login(self.editor)
        response = self.client.get(url("event_fragment", event))
        self.assertNotContains(response, "秘密 花子")
        self.assertNotContains(response, "秘密の案件")

    def test_edit_link_only_for_editors(self):
        event = self.make_event(title="定例")
        self.client.force_login(self.viewer)
        self.assertNotContains(
            self.client.get(url("event_fragment", event)), url("event_update", event)
        )
        self.client.force_login(self.editor)
        self.assertContains(
            self.client.get(url("event_fragment", event)), url("event_update", event)
        )


class DealCardTests(BoardTestBase):
    def setUp(self):
        self.deal = create_test_deal(name="新工場の案件", owner=self.editor)
        self.future = self.make_event(
            title="打合せ予定", deal=self.deal, start_at=at(10, 9), end_at=at(10, 10)
        )

    def detail(self, user=None, deal=None):
        self.client.force_login(user or self.editor)
        deal = deal or self.deal
        return self.client.get(reverse("deals:deal_detail", kwargs={"pk": deal.pk}))

    def create_url(self):
        return f'{url("event_create")}?deal={self.deal.pk}'

    def test_shows_upcoming_events_and_create_button(self):
        self.set_pref(display_name="私の呼び名")
        response = self.detail()
        self.assertContains(response, "予定・タスク")
        self.assertContains(response, "打合せ予定")
        self.assertContains(response, "私の呼び名")
        self.assertContains(response, self.create_url())

    def test_past_and_unviewable_events_are_not_shown(self):
        from django.utils import timezone

        past = timezone.now() - timezone.timedelta(days=3)
        self.make_event(
            title="終わった予定", deal=self.deal, start_at=past, end_at=past + timezone.timedelta(hours=1)
        )
        event = self.make_hidden_calendar_event("見えない予定", [])
        event.deal = self.deal
        event.save(update_fields=["deal"])
        response = self.detail()
        self.assertNotContains(response, "終わった予定")
        self.assertNotContains(response, "見えない予定")

    def test_archived_deal_has_no_create_button(self):
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])
        self.assertNotContains(self.detail(), self.create_url())

    def test_create_form_takes_the_deal(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_create"), {"deal": str(self.deal.pk)})
        self.assertEqual(response.context["form"].initial["deal"], self.deal)

    def test_create_form_ignores_unviewable_deal(self):
        deal_list = create_restricted_deal_list(self.superuser)
        deal = create_test_deal(name="秘密の案件", owner=self.superuser, deal_list=deal_list)
        self.client.force_login(self.editor)
        for value in (str(deal.pk), "x"):
            response = self.client.get(url("event_create"), {"deal": value})
            self.assertIsNone(response.context["form"].initial.get("deal"))
            self.assertNotContains(response, "秘密の案件")


@override_settings(MEDIA_ROOT=_MEDIA, PROTECTED_MEDIA_ROOT=_MEDIA)
class ScreenFixTests(BoardTestBase):
    """2a の画面の直し。"""

    def setUp(self):
        self.event = self.make_event(title="定例")
        self.set_pref(display_name="私の呼び名")

    def test_list_table_uses_display_name(self):
        response = self.get("event_list")
        self.assertContains(response, "私の呼び名</span></td>")

    def test_detail_shows_display_name_and_original_name(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_detail", self.event))
        self.assertContains(response, "私の呼び名")
        self.assertContains(response, "元の名前：予定テストカレンダー")

    def test_calendar_move_confirm_uses_display_names(self):
        target = self.make_calendar("移し先", self.acl)
        CalendarPreference.objects.create(
            user=self.editor, calendar=target, display_name="移し先の呼び名"
        )
        self.client.force_login(self.editor)
        response = self.client.post(
            url("event_update", self.event),
            {
                "calendar": str(target.pk),
                "title": "定例",
                "start_date": "2027-01-10",
                "start_time": "09:00",
                "end_date": "2027-01-10",
                "end_time": "10:00",
            },
        )
        self.assertEqual(response.context["before_label"], "私の呼び名")
        self.assertEqual(response.context["after_label"], "移し先の呼び名")
        self.assertContains(response, "移し先の呼び名")

    def test_upload_returns_to_the_attachment_section(self):
        self.client.force_login(self.editor)
        detail = url("event_detail", self.event)
        self.assertContains(self.client.get(detail), f'name="next" value="{detail}#attachments"')
        response = self.client.post(
            reverse("attachments:attachment_upload"),
            {
                "event_id": str(self.event.pk),
                "next": f"{detail}#attachments",
                "files": SimpleUploadedFile("memo.txt", b"x"),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f"{detail}#attachments")


class QuickCreateTests(BoardTestBase):
    """空いている所のダブルクリック・右クリックから開く、登録ダイアログ。"""

    def open(self, login_as=None, **params):
        self.client.force_login(login_as or self.editor)
        return self.client.get(url("event_quick_create"), {"date": "2027-01-11", **params})

    def data(self, **kwargs):
        data = {
            "calendar": str(self.calendar.pk),
            "title": "ダイアログから",
            "start_date": "2027-01-11",
            "end_date": "2027-01-11",
            "start_time": "13:00",
            "end_time": "14:00",
            "participants": [str(self.editor.pk)],
        }
        data.update(kwargs)
        return data

    def post(self, data, user=None):
        self.client.force_login(user or self.editor)
        return self.client.post(url("event_quick_create"), data)

    def test_participant_follows_the_row(self):
        cases = (
            ({}, [self.editor.pk]),
            ({"user": str(self.editor2.pk)}, [self.editor2.pk]),
            ({"user": ""}, []),
        )
        for params, expected in cases:
            form = self.open(**params).context["form"]
            self.assertEqual(form.initial["participants"], expected)
        response = self.open(user=str(self.editor2.pk))
        self.assertContains(response, f'name="participants" value="{self.editor2.pk}"')
        self.assertContains(response, 'value="2027-01-11"')

    def test_only_for_those_who_can_create(self):
        for user in (self.viewer, self.outsider):
            self.assertEqual(self.open(login_as=user).status_code, 403)
            self.assertEqual(self.post(self.data(), user=user).status_code, 403)
        self.assertFalse(Event.objects.exists())

    def test_dates_are_inputs_with_the_clicked_day(self):
        response = self.open()
        for name in ("start_date", "end_date"):
            self.assertContains(response, f'type="date" name="{name}" value="2027-01-11"')
        self.assertNotContains(response, f'type="hidden" name="start_date"')

    def test_changed_dates_are_saved(self):
        self.post(self.data(start_date="2027-01-20", end_date="2027-01-21"))
        event = Event.objects.get()
        self.assertEqual((event.start_at, event.end_at), (at(20, 13), at(21, 14)))

    def test_end_before_start_is_not_saved(self):
        response = self.post(self.data(start_date="2027-01-12", end_date="2027-01-11"))
        self.assertContains(response, "終了日：終了は、開始より後にしてください。")
        self.assertFalse(Event.objects.exists())

    def test_full_form_takes_the_changed_dates(self):
        self.client.force_login(self.editor)
        response = self.client.post(
            url("event_create"),
            self.data(start_date="2027-01-20", end_date="2027-01-22", from_quick="1"),
        )
        self.assertContains(response, 'name="start_date" value="2027-01-20"')
        self.assertContains(response, 'name="end_date" value="2027-01-22"')

    def test_participants_persons_and_deal_are_always_shown(self):
        self.client.force_login(self.editor)
        # 引き継ぐものがない「詳しく入力」と、「新規予定」から開いた登録画面
        for response in (
            self.client.post(url("event_create"), self.data(participants=[], from_quick="1")),
            self.client.get(url("event_create")),
        ):
            for heading in ("参加者（社内）", "関係者（社外）", "案件", "添付ファイル"):
                self.assertContains(response, heading)
            self.assertNotContains(response, "app-collapsible-body")

    def test_creates_the_event(self):
        response = self.post(self.data(participants=[str(self.editor2.pk)]))
        self.assertEqual(response.json(), {"ok": True})
        event = Event.objects.get()
        self.assertEqual((event.title, event.owner), ("ダイアログから", self.editor))
        self.assertEqual((event.start_at, event.end_at), (at(11, 13), at(11, 14)))
        self.assertEqual([row.user for row in event.event_users.all()], [self.editor2])
        self.assertTrue(ActionLog.objects.filter(action="event_created").exists())

    def test_creates_all_day_event(self):
        self.assertEqual(self.post(self.data(is_all_day="on")).json(), {"ok": True})
        event = Event.objects.get()
        self.assertEqual((event.is_all_day, event.start_at, event.end_at), (True, at(11), at(12)))

    def test_shows_errors_without_saving(self):
        response = self.post(self.data(title="", end_time="12:00"))
        self.assertContains(response, "件名：")
        self.assertContains(response, "終了は、開始より後にしてください。")
        self.assertFalse(Event.objects.exists())

    def test_calendar_without_edit_permission_is_refused(self):
        other = self.make_calendar(
            "よそ", self.make_acl("よそACL", admins=[self.superuser], viewers=[self.editor])
        )
        response = self.post(self.data(calendar=str(other.pk)))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Event.objects.exists())

    def test_full_form_takes_over_the_input_without_saving(self):
        self.client.force_login(self.editor)
        response = self.client.post(
            url("event_create"),
            self.data(from_quick="1", title="引き継ぐ件名", participants=[str(self.editor2.pk)]),
        )
        form = response.context["form"]
        self.assertFalse(form.is_bound)
        self.assertContains(response, 'value="引き継ぐ件名"')
        self.assertContains(response, 'value="13:00"')
        self.assertContains(response, f'<option value="{self.calendar.pk}" selected>')
        self.assertEqual(form.selected_values("participants"), {str(self.editor2.pk)})
        self.assertFalse(Event.objects.exists())


class CalendarActionTests(BoardTestBase):
    def labels(self, event, user):
        self.client.force_login(user)
        response = self.client.get(url("event_menu", event))
        self.assertEqual(response.status_code, 200)
        return [item["label"] for item in response.json()["items"]]

    def test_menu_shows_only_permitted_actions(self):
        event = self.make_event(title="定例", owner=self.editor)
        self.assertEqual(self.labels(event, self.editor), ["詳細", "編集", "複製", "削除"])
        self.assertEqual(self.labels(event, self.editor2), ["詳細", "編集", "複製"])
        self.assertEqual(self.labels(event, self.viewer), ["詳細"])
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url("event_menu", event)).status_code, 403)

    def test_menu_urls_keep_the_back_stack(self):
        event = self.make_event(title="定例", participants=[self.editor])
        menu_url = self.month_band(self.get("month"), "定例").item.menu_url
        items = self.client.get(menu_url).json()["items"]
        self.assertIn(url("event_detail", event) + "?back_stack=", items[0]["url"])
        self.assertTrue(items[-1]["url"].endswith("#delete"))
        self.assertIn("?back_stack=", items[-1]["url"])

    def test_empty_places_know_the_date_and_the_row(self):
        self.make_event(title="定例", participants=[self.editor])
        self.assertContains(self.get("month"), 'data-date="2027-01-11"')
        week = self.get("week")
        self.assertContains(week, f'data-date="2027-01-11" data-day-url=')
        self.assertContains(week, f'data-user="{self.editor.pk}"')
        day = self.get("day")
        self.assertContains(day, f'<tr data-date="2027-01-11" data-user="{self.editor.pk}">')
        # 「参加者なし」の行は、該当の予定があるときだけ
        self.assertNotContains(week, 'data-user=""')
        self.assertNotContains(day, 'data-user=""')
        self.make_event(title="誰もいない予定", start_at=at(11, 13), end_at=at(11, 14))
        self.assertContains(self.get("week"), 'data-user=""')
        self.assertContains(self.get("day"), '<tr data-date="2027-01-11" data-user="">')

    def test_dialog_opens_only_for_those_who_can_create(self):
        response = self.get("month")
        self.assertIn(url("event_quick_create"), response.context["quick_create_url"])
        self.assertContains(response, "js/schedules_calendar.js")
        self.assertContains(self.get("month", user=self.viewer), 'data-quick-url=""')

    def test_detail_screen_can_open_the_delete_confirmation(self):
        event = self.make_event(title="定例")
        self.client.force_login(self.editor)
        response = self.client.get(url("event_detail", event))
        self.assertContains(response, "js/schedules_calendar.js")
        self.assertContains(response, 'data-target="eventDeleteModal"')
