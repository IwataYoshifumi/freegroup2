"""ドラッグで予定を動かす（§13.5）と、サイドバーからの色・表示名の設定。"""

import datetime
import uuid

from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from deals.models import Deal
from schedules import services
from schedules.models import CalendarPreference, Event
from schedules.permissions import get_editable_event_ids
from schedules.tests.base import ScheduleTestBase, at


def move_url(event):
    return reverse("schedules:event_move", kwargs={"pk": event.pk})


def local(value):
    return timezone.localtime(value)


class MoveServiceTests(ScheduleTestBase):
    def move(self, event, days, operator=None, updated_at=None):
        return services.move_event(
            event.pk,
            operator=operator or self.editor,
            days=days,
            expected_updated_at=updated_at or event.updated_at,
        )

    def test_only_the_date_changes(self):
        person = self.make_person("相手 太郎")
        hidden = self.make_hidden_person("秘密 花子")
        event = self.make_event(
            participants=[self.editor, self.viewer], persons=[person, hidden],
            place="会議室", memo="持ち物", start_at=at(10, 9, 30), end_at=at(10, 11),
        )
        self.move(event, 3)
        event.refresh_from_db()
        self.assertEqual(local(event.start_at), at(13, 9, 30))
        self.assertEqual(local(event.end_at), at(13, 11))
        self.assertEqual((event.title, event.place, event.memo), ("打ち合わせ", "会議室", "持ち物"))
        self.assertEqual(event.calendar_id, self.calendar.pk)
        self.assertEqual(
            {row.user_id for row in event.event_users.all()}, {self.editor.pk, self.viewer.pk}
        )
        # operator に見えない相手も残る
        self.assertEqual({row.person_id for row in event.event_persons.all()}, {person.pk, hidden.pk})
        log = ActionLog.objects.get(action="event_moved")
        self.assertEqual(
            log.data,
            {
                "before": {"start_date": "2027-01-10", "end_date": "2027-01-10"},
                "after": {"start_date": "2027-01-13", "end_date": "2027-01-13"},
                "days": 3,
            },
        )
        # 保存は編集画面と同じ関数を通る
        self.assertEqual(
            ActionLog.objects.get(action="event_updated").data["changed_fields"],
            ["start_at", "end_at"],
        )

    def test_multi_day_and_all_day_keep_their_length(self):
        event = self.make_event(is_all_day=True, start_at=at(10), end_at=at(13))
        self.move(event, -12)
        event.refresh_from_db()
        self.assertTrue(event.is_all_day)
        self.assertEqual(local(event.start_at).date(), datetime.date(2026, 12, 29))
        self.assertEqual(event.end_at - event.start_at, datetime.timedelta(days=3))
        self.assertEqual(local(event.start_at).hour, 0)

    def test_deal_the_operator_may_not_see_is_kept(self):
        from permissions.test_helpers import create_restricted_deal_list

        deal_list = create_restricted_deal_list(self.superuser, name="秘密の案件リスト")
        deal = Deal.objects.create(
            name="秘密の案件", deal_list=deal_list, owner=self.superuser, created_by=self.superuser
        )
        event = self.make_event(deal=deal)
        self.move(event, 1)
        event.refresh_from_db()
        self.assertEqual(event.deal_id, deal.pk)

    def test_only_one_of_a_repeat_group_moves(self):
        group = uuid.uuid4()
        first = self.make_event(repeat_group=group)
        second = self.make_event(repeat_group=group, start_at=at(17, 9), end_at=at(17, 10))
        self.move(first, 1)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.repeat_group, group)
        self.assertEqual(local(second.start_at), at(17, 9))

    def test_only_editors_can_move(self):
        from django.core.exceptions import PermissionDenied

        event = self.make_event(participants=[self.viewer])
        for user in (self.viewer, self.outsider, self.roleless):
            with self.assertRaises(PermissionDenied):
                self.move(event, 1, operator=user)
        calendar = self.make_calendar("本人だけ", self.acl, edit_scope="creator_only")
        others = self.make_event(calendar=calendar, participants=[self.editor2])
        with self.assertRaises(PermissionDenied):
            self.move(others, 1, operator=self.editor2)
        self.assertEqual(Event.objects.filter(start_at=at(10, 9)).count(), 2)

    def test_conflict_does_not_overwrite(self):
        event = self.make_event()
        stale = event.updated_at
        event.title = "他の人が直した"
        event.save()
        with self.assertRaises(services.EventConflictError):
            self.move(event, 1, updated_at=stale)
        event.refresh_from_db()
        self.assertEqual((event.title, local(event.start_at)), ("他の人が直した", at(10, 9)))
        self.assertFalse(ActionLog.objects.filter(action="event_moved").exists())

    def test_limits(self):
        from django.core.exceptions import ValidationError

        event = self.make_event()
        for days in (401, -401):
            with self.assertRaises(ValidationError):
                self.move(event, days)
        late = self.make_event(
            start_at=timezone.make_aware(datetime.datetime(2100, 12, 30, 9)),
            end_at=timezone.make_aware(datetime.datetime(2100, 12, 30, 10)),
        )
        with self.assertRaises(ValidationError):
            self.move(late, 2)
        self.move(late, 1)

    def test_zero_days_changes_nothing(self):
        event = self.make_event()
        before = event.updated_at
        self.move(event, 0)
        event.refresh_from_db()
        self.assertEqual(event.updated_at, before)
        self.assertFalse(ActionLog.objects.exists())

    def test_no_mail_is_sent(self):
        from django.core import mail

        self.move(self.make_event(participants=[self.editor2]), 1)
        self.assertEqual(mail.outbox, [])

    def test_editable_ids_do_not_query_per_event(self):
        def count():
            events = list(Event.objects.select_related("calendar"))
            user = type(self.editor).objects.get(pk=self.editor.pk)
            with CaptureQueriesContext(connection) as queries:
                ids = get_editable_event_ids(user, events)
            self.assertEqual(len(ids), len(events))
            return len(queries)

        self.make_event()
        one = count()
        for _ in range(5):
            self.make_event()
        self.assertEqual(count(), one)


class MoveViewTests(ScheduleTestBase):
    def post(self, event, user=None, **data):
        self.client.force_login(user or self.editor)
        data.setdefault("days", "2")
        data.setdefault("updated_at", event.updated_at.isoformat())
        return self.client.post(move_url(event), data)

    def test_moves_and_tells_the_date(self):
        event = self.make_event(title="定例")
        response = self.post(event)
        self.assertEqual((response.status_code, response.json()), (200, {"ok": True}))
        event.refresh_from_db()
        self.assertEqual(local(event.start_at), at(12, 9))
        page = self.client.get(reverse("schedules:month"), {"date": "2027-01-12"})
        self.assertContains(page, "予定「定例」を1月12日へ移しました。")

    def test_refusals_are_json_with_a_message(self):
        event = self.make_event()
        response = self.post(event, updated_at=(event.updated_at - datetime.timedelta(microseconds=1)).isoformat())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "他の人が先に変更しました。画面を更新してください。")
        response = self.post(event, user=self.viewer)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.json()["ok"])
        response = self.post(event, user=self.outsider)
        self.assertEqual(response.status_code, 403)
        for bad in (
            {"days": "abc"},
            {"days": "9999"},
            {"updated_at": ""},
            {"updated_at": "2027-01-01T00:00:00"},
            {"updated_at": "2027-13-01T00:00:00+09:00"},
        ):
            self.assertEqual(self.post(event, **bad).status_code, 400, bad)
        event.refresh_from_db()
        self.assertEqual(local(event.start_at), at(10, 9))

    def test_missing_event(self):
        event = self.make_event()
        url = move_url(event)
        event.delete()
        self.client.force_login(self.editor)
        response = self.client.post(url, {"days": "1", "updated_at": timezone.now().isoformat()})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json()["ok"])

    def test_post_only_with_csrf(self):
        event = self.make_event()
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(move_url(event)).status_code, 405)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.editor)
        response = client.post(
            move_url(event),
            {"days": "1", "updated_at": event.updated_at.isoformat()},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 403)
        event.refresh_from_db()
        self.assertEqual(local(event.start_at), at(10, 9))


class MoveScreenTests(ScheduleTestBase):
    def board(self, name, user=None):
        self.client.force_login(user or self.editor)
        response = self.client.get(reverse(f"schedules:{name}"), {"date": "2027-01-11"})
        self.assertEqual(response.status_code, 200)
        return response

    def test_only_editable_bars_can_be_dragged(self):
        event = self.make_event(participants=[self.editor, self.viewer])
        calendar = self.make_calendar("本人だけ", self.acl, edit_scope="creator_only")
        others = self.make_event(
            title="他人の予定", owner=self.editor2, calendar=calendar, participants=[self.editor]
        )
        for name in ("month", "week"):
            response = self.board(name)
            self.assertContains(response, f'data-move-url="{move_url(event)}"')
            self.assertContains(response, f'data-updated-at="{event.updated_at.isoformat()}"')
            self.assertNotContains(response, move_url(others))
            self.assertContains(response, 'id="moveEventModal"')
        self.assertNotContains(self.board("month", self.viewer), "data-move-url")

    def test_day_screen_has_no_drag(self):
        self.make_event(participants=[self.editor])
        response = self.board("day")
        self.assertNotContains(response, "data-move-url")
        self.assertNotContains(response, 'id="moveEventModal"')


class SidebarColorSettingTests(ScheduleTestBase):
    def month(self):
        self.client.force_login(self.editor)
        return self.client.get(reverse("schedules:month"), {"date": "2027-01-11"})

    def save(self, **data):
        url = reverse(
            "permissions:calendar_list_pref_colors", kwargs={"list_pk": self.calendar.pk}
        )
        return self.client.post(url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def test_name_is_painted_and_has_a_setting_button(self):
        self.calendar.default_background_color = "#dbeafe"
        self.calendar.default_text_color = "#1e3a8a"
        self.calendar.save()
        response = self.month()
        self.assertContains(
            response,
            f'<span class="app-list-badge" data-calendar-label="{self.calendar.pk}" '
            'style="background-color: #dbeafe; color: #1e3a8a;">予定テストカレンダー</span>',
        )
        self.assertContains(response, f'data-calendar-id="{self.calendar.pk}"')
        self.assertContains(response, 'data-default-bg="#dbeafe" data-default-fg="#1e3a8a"')
        self.assertContains(response, 'data-bg="" data-fg=""')
        self.assertContains(response, 'id="calendarPrefModal"')
        self.assertContains(response, 'id="colorPalette-calendarPrefBg"')
        self.assertNotContains(response, "app-calendar__swatch")
        self.assertNotContains(response, ">色・表示名の設定</a>")

    def test_saved_colors_and_name_are_on_the_board(self):
        self.make_event(participants=[self.editor])
        self.client.force_login(self.editor)
        response = self.save(
            display_name="私の予定", background_color="#FEE2E2", text_color="#991b1b"
        )
        self.assertTrue(response.json()["ok"])
        page = self.month()
        self.assertContains(page, ">私の予定</span>")
        self.assertContains(page, 'data-bg="#fee2e2" data-fg="#991b1b"')
        self.assertContains(page, "background-color: #fee2e2; color: #991b1b;")
        # 「既定に戻す」は、色を空にして保存する
        self.assertTrue(
            self.save(display_name="私の予定", background_color="", text_color="").json()["ok"]
        )
        self.assertContains(self.month(), 'data-bg="" data-fg=""')

    def test_same_validation_as_the_preference_screen(self):
        self.client.force_login(self.editor)
        response = self.save(display_name="", background_color="red", text_color="#000000")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])
        self.assertFalse(CalendarPreference.objects.exists())
