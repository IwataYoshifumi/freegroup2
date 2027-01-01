"""非表示のカレンダーは、新しい予定の登録と複製で選べない（変更では残る）。"""

from django.urls import reverse

from schedules.models import CalendarPreference, Event
from schedules.tests.base import ScheduleTestBase, at
from schedules.views import ALL_CALENDARS_HIDDEN_MESSAGE, WINDOW_HEADER


class HiddenCalendarChoiceTests(ScheduleTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.first = cls.make_calendar("あ営業カレンダー", cls.acl)
        cls.second = cls.make_calendar("い工事カレンダー", cls.acl)

    def setUp(self):
        self.client.force_login(self.editor)

    def hide(self, *calendars, user=None):
        for calendar in calendars:
            CalendarPreference.objects.create(
                user=user or self.editor, calendar=calendar, is_hidden=True
            )

    def hide_all(self):
        self.hide(self.calendar, self.first, self.second)

    def open(self, name, event=None, *, window=False, **params):
        kwargs = {"pk": event.pk} if event else None
        headers = {WINDOW_HEADER: "1"} if window else {}
        return self.client.get(
            reverse(f"schedules:{name}", kwargs=kwargs), params, headers=headers
        )

    def choices(self, response):
        return [pk for pk, _label in response.context["form"].fields["calendar"].choices if pk]

    def selected(self, response):
        return response.context["form"]["calendar"].value()

    def post_data(self, calendar):
        return {
            "calendar": calendar.pk,
            "title": "打ち合わせ",
            "start_date": "2027-01-10",
            "start_time": "09:00",
            "end_date": "2027-01-10",
            "end_time": "10:00",
        }

    def test_hidden_calendar_is_not_offered_for_new_events(self):
        self.hide(self.first)
        # 新規予定のウインドウ・画面で開く入力画面・ダブルクリックの登録ダイアログ
        for response in (
            self.open("event_create"),
            self.open("event_create", window=True),
            self.open("event_quick_create", date="2027-01-10"),
        ):
            self.assertEqual(self.choices(response), [self.second.pk, self.calendar.pk])
            self.assertIsNone(self.selected(response))

    def test_other_users_setting_does_not_matter(self):
        self.hide(self.first, user=self.editor2)
        self.assertIn(self.first.pk, self.choices(self.open("event_create")))

    def test_edit_keeps_the_hidden_calendar(self):
        event = self.make_event(calendar=self.first)
        self.hide(self.first)
        response = self.open("event_update", event)
        self.assertIn(self.first.pk, self.choices(response))
        self.assertEqual(self.selected(response), self.first.pk)

    def test_duplicate_of_hidden_calendar_selects_the_first_visible_one(self):
        event = self.make_event(calendar=self.calendar)
        self.hide(self.calendar, self.first)
        response = self.open("event_duplicate", event)
        self.assertEqual(self.choices(response), [self.second.pk])
        self.assertEqual(self.selected(response), self.second.pk)
        self.assertContains(response, f'<option value="{self.second.pk}" selected>')

    def test_duplicate_of_visible_calendar_keeps_it(self):
        event = self.make_event(calendar=self.calendar)
        self.hide(self.first)
        self.assertEqual(self.selected(self.open("event_duplicate", event)), self.calendar.pk)

    def test_message_when_every_calendar_is_hidden(self):
        event = self.make_event(start_at=at(10, 9), end_at=at(10, 10))
        self.hide_all()
        for response in (
            self.open("event_quick_create", date="2027-01-10"),
            self.open("event_create", window=True),
            self.open("event_duplicate", event, window=True),
        ):
            self.assertContains(response, ALL_CALENDARS_HIDDEN_MESSAGE)
            self.assertNotContains(response, 'name="title"')
        response = self.client.get(reverse("schedules:event_create"), follow=True)
        self.assertContains(response, ALL_CALENDARS_HIDDEN_MESSAGE)

    def test_saving_is_not_changed(self):
        # 開いたあとで非表示にしても、保存の検証と権限は変わらない
        self.hide_all()
        response = self.client.post(
            reverse("schedules:event_create"), self.post_data(self.first)
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Event.objects.get().calendar, self.first)
