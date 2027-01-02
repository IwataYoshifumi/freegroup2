"""予定から「活動報告を書く」（仕様書 §12.3）。"""

import datetime

from django.urls import reverse
from django.utils import timezone

from activities.models import Activity, ActivityType, Direction
from deals.models import DealPerson, PersonRole, UserRole
from permissions.test_helpers import (
    create_restricted_activity_list,
    create_restricted_deal_list,
    create_test_deal,
)
from schedules.tests.base import ScheduleTestBase


CREATE_URL = reverse("activities:activity_create")


def detail_url(name, event):
    return reverse(f"schedules:{name}", kwargs={"pk": event.pk})


class ReportTestBase(ScheduleTestBase):
    def setUp(self):
        start = (timezone.localtime() - datetime.timedelta(days=1)).replace(
            hour=14, minute=30, second=0, microsecond=0
        )
        self.start = start
        self.activity_list = create_restricted_activity_list(
            self.editor, extra_viewers=[self.editor2]
        )

    def past_event(self, **kwargs):
        kwargs.setdefault("start_at", self.start)
        kwargs.setdefault("end_at", self.start + datetime.timedelta(hours=1))
        kwargs.setdefault("title", "定例の打合せ")
        return self.make_event(**kwargs)

    def open_form(self, event, user=None):
        self.client.force_login(user or self.editor)
        return self.client.get(CREATE_URL, {"from_event": str(event.pk)})

    def submit(self, event, user=None, **data):
        self.client.force_login(user or self.editor)
        values = {
            "from_event": str(event.pk),
            "title": event.title,
            "activity_type": ActivityType.values[0],
            "direction": Direction.values[0],
            "occurred_at": self.start.strftime("%Y-%m-%dT%H:%M"),
            "place": event.place,
            "memo": event.memo,
            "deal": "",
            "campaign": "",
            "activity_list": str(self.activity_list.pk),
        }
        values.update(data)
        return self.client.post(f"{CREATE_URL}?from_event={event.pk}", values, follow=True)

    @staticmethod
    def users_of(activity):
        return {row.user: row.role for row in activity.activity_users.all()}

    @staticmethod
    def persons_of(activity):
        return {row.person: row.role for row in activity.activity_persons.all()}

    @staticmethod
    def warnings_of(response):
        return " ".join(str(message) for message in response.context["messages"])


class ReportButtonTests(ReportTestBase):
    def test_detail_and_window_have_the_button(self):
        event = self.past_event()
        self.client.force_login(self.editor)
        for name in ("event_detail", "event_fragment"):
            with self.subTest(name=name):
                response = self.client.get(detail_url(name, event))
                self.assertContains(response, "活動報告を書く")
                self.assertContains(response, f"{CREATE_URL}?from_event={event.pk}")

    def test_no_button_without_add_activity(self):
        event = self.past_event()
        self.client.force_login(self.viewer)
        self.assertNotContains(
            self.client.get(detail_url("event_detail", event)), "活動報告を書く"
        )
        self.assertEqual(self.open_form(event, self.viewer).status_code, 403)


class ReportFormTests(ReportTestBase):
    def test_initial_values_come_from_the_event(self):
        deal = create_test_deal(name="新工場の案件", owner=self.editor)
        event = self.past_event(place="第1会議室", memo="議題は見積", deal=deal)
        response = self.open_form(event)
        initial = response.context["form"].initial
        self.assertEqual(initial["title"], "定例の打合せ")
        self.assertEqual(initial["place"], "第1会議室")
        self.assertEqual(initial["memo"], "議題は見積")
        self.assertEqual(initial["occurred_at"], self.start.strftime("%Y-%m-%dT%H:%M"))
        self.assertEqual(initial["deal"], deal.pk)
        self.assertContains(response, f'name="from_event" value="{event.pk}"')
        self.assertFalse(Activity.objects.exists())

    def test_uneditable_deal_is_left_out_with_a_reason(self):
        deal_list = create_restricted_deal_list(self.superuser)
        deal = create_test_deal(name="秘密の案件", owner=self.superuser, deal_list=deal_list)
        response = self.open_form(self.past_event(deal=deal))
        self.assertNotIn("deal", response.context["form"].initial)
        self.assertContains(response, "案件は編集できないため、案件は入れていません")
        self.assertNotContains(response, "秘密の案件")

    def test_archived_deal_is_left_out_with_a_reason(self):
        deal = create_test_deal(name="終了した案件", owner=self.editor, is_archived=True)
        response = self.open_form(self.past_event(deal=deal))
        self.assertNotIn("deal", response.context["form"].initial)
        self.assertContains(response, "アーカイブ済みのため、案件は入れていません")

    def test_future_event_shows_a_note(self):
        start = timezone.now() + datetime.timedelta(days=3)
        event = self.past_event(start_at=start, end_at=start + datetime.timedelta(hours=1))
        self.assertContains(self.open_form(event), "予定の開始がまだ先です")

    def test_unviewable_missing_or_broken_event(self):
        acl = self.make_acl("秘密のカレンダーACL", admins=[self.superuser])
        calendar = self.make_calendar("秘密のカレンダー", acl)
        event = self.past_event(calendar=calendar, owner=self.superuser)
        self.assertEqual(self.open_form(event).status_code, 403)
        self.assertEqual(self.submit(event).status_code, 403)
        self.assertFalse(Activity.objects.exists())
        self.client.force_login(self.editor)
        for value in ("not-a-uuid", "00000000-0000-0000-0000-000000000000"):
            with self.subTest(value=value):
                response = self.client.get(CREATE_URL, {"from_event": value})
                self.assertEqual(response.status_code, 404)


class ReportSaveTests(ReportTestBase):
    def test_persons_and_participants_are_registered_without_the_reporter(self):
        person = self.make_person("山田 太郎")
        event = self.past_event(participants=[self.editor, self.editor2], persons=[person])
        response = self.submit(event)
        activity = Activity.objects.get()
        self.assertEqual(self.persons_of(activity), {person: PersonRole.ATTENDEE})
        self.assertEqual(self.users_of(activity), {self.editor2: UserRole.SUPPORT})
        self.assertEqual(activity.user, self.editor)
        self.assertNotIn("入れていません", self.warnings_of(response))

    def test_deal_inheritance_runs_first_and_keeps_its_roles(self):
        person = self.make_person("山田 太郎")
        deal = create_test_deal(name="新工場の案件", owner=self.editor)
        DealPerson.objects.create(deal=deal, person=person, role=PersonRole.DECISION_MAKER)
        event = self.past_event(
            deal=deal, participants=[self.editor, self.editor2], persons=[person]
        )
        self.submit(event, deal=str(deal.pk), activity_list="")
        activity = Activity.objects.get()
        self.assertEqual(self.persons_of(activity), {person: PersonRole.DECISION_MAKER})
        # 案件の担当者は、本人でも今までどおり同席者に入る
        users = self.users_of(activity)
        self.assertEqual(users[self.editor], UserRole.PRIMARY)
        self.assertIn(self.editor2, users)

    def test_unviewable_persons_and_users_are_left_out_with_reasons(self):
        hidden = self.make_hidden_person("秘密 花子")
        event = self.past_event(participants=[self.outsider], persons=[hidden])
        response = self.submit(event)
        activity = Activity.objects.get()
        self.assertEqual(self.persons_of(activity), {})
        self.assertEqual(self.users_of(activity), {})
        warnings = self.warnings_of(response)
        self.assertIn("予定の関係者のうち1名は", warnings)
        self.assertIn(self.outsider.username, warnings)
        self.assertNotIn("秘密 花子", warnings)

    def test_form_errors_keep_the_event(self):
        event = self.past_event(participants=[self.editor2])
        response = self.submit(event, activity_type="")
        self.assertContains(response, f'name="from_event" value="{event.pk}"')
        self.assertFalse(Activity.objects.exists())
