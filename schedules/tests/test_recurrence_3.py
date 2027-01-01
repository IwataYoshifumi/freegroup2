"""繰り返し（簡易型。仕様書 §7・§16、段階 3）。"""

import datetime
import uuid

from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.utils import timezone

from actionlogs.models import ActionLog
from schedules import recurrence, services
from schedules.models import Event, EventPerson, EventUser
from schedules.tests.base import at
from schedules.tests.test_views_2a import EventViewTestBase, url

D = datetime.date
WINDOW = {"HTTP_X_APP_WINDOW": "1"}


def local(value):
    return timezone.localtime(value)


def texts(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


class CalcRepeatTests(SimpleTestCase):
    def test_day_and_week_include_the_last_day(self):
        self.assertEqual(
            recurrence.calc_repeat_dates(D(2027, 1, 10), "day", 2, D(2027, 1, 14)),
            [D(2027, 1, 10), D(2027, 1, 12), D(2027, 1, 14)],
        )
        self.assertEqual(
            recurrence.calc_repeat_dates(D(2027, 1, 10), "week", 1, D(2027, 1, 30)),
            [D(2027, 1, 10), D(2027, 1, 17), D(2027, 1, 24)],
        )

    def test_month_is_counted_from_the_start_day(self):
        self.assertEqual(
            recurrence.calc_repeat_dates(D(2027, 1, 31), "month", 1, D(2027, 4, 30)),
            [D(2027, 1, 31), D(2027, 2, 28), D(2027, 3, 31), D(2027, 4, 30)],
        )

    def test_leap_year(self):
        self.assertEqual(recurrence.calc_added_months(D(2028, 1, 31), 1), D(2028, 2, 29))
        self.assertEqual(recurrence.calc_added_months(D(2028, 2, 29), 12), D(2029, 2, 28))
        self.assertEqual(recurrence.calc_added_months(D(2028, 2, 29), 48), D(2032, 2, 29))

    def test_stops_just_over_the_limit_and_at_the_calendar_end(self):
        dates = recurrence.calc_repeat_dates(D(2027, 1, 1), "day", 1, D(2030, 1, 1))
        self.assertEqual(len(dates), recurrence.REPEAT_LIMIT + 1)
        self.assertEqual(
            recurrence.calc_repeat_dates(D(9999, 12, 31), "month", 999, D(9999, 12, 31)),
            [D(9999, 12, 31)],
        )

    def test_text(self):
        self.assertEqual(recurrence.calc_repeat_text("day", 1), "毎日")
        self.assertEqual(recurrence.calc_repeat_text("week", 2), "2週ごと")
        self.assertEqual(recurrence.calc_repeat_text("month", 3), "3か月ごと")


class SeriesCreateTests(EventViewTestBase):
    def repeat_data(self, **kwargs):
        data = {"repeat_type": "week", "repeat_interval": "1", "repeat_until": "2027-01-31"}
        data.update(kwargs)
        return self.post_data(**data)

    def create(self, data, **headers):
        self.client.force_login(self.editor)
        return self.client.post(url("event_create"), data, **headers)

    def test_only_the_new_event_screen_offers_repeat(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_create"))
        self.assertContains(response, 'name="repeat_type"')
        self.assertContains(response, "繰り返さない")
        self.assertIsNone(response.context["form"]["repeat_type"].value())

        event = self.make_event()
        for address in (
            url("event_duplicate", event),
            url("event_update", event),
            url("event_quick_create"),
        ):
            with self.subTest(address=address):
                response = self.client.get(address)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'name="repeat_type"')

    def test_confirms_the_count_before_saving(self):
        response = self.create(self.repeat_data())
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "schedules/event_repeat_confirm.html")
        self.assertEqual(response.context["repeat_count"], 4)
        self.assertContains(response, "4件を登録する")
        self.assertContains(response, "2027-01-10")
        self.assertContains(response, "2027-01-31")
        self.assertFalse(Event.objects.exists())
        self.assertFalse(ActionLog.objects.exists())

        # 確認の画面の内容を送り直すと、作られる
        data = self.repeat_data(confirm_repeat="4")
        response = self.create(data)
        events = list(Event.objects.order_by("start_at"))
        self.assertRedirects(response, url("event_detail", events[0]))
        self.assertEqual(
            [local(event.start_at) for event in events],
            [at(10, 9), at(17, 9), at(24, 9), at(31, 9)],
        )
        self.assertEqual(local(events[-1].end_at), at(31, 10))
        self.assertEqual(len({event.repeat_group for event in events}), 1)
        self.assertIsNotNone(events[0].repeat_group)
        self.assertEqual(EventUser.objects.filter(user=self.editor).count(), 4)
        self.assertEqual(texts(response), ["予定を4件登録しました。"])
        log = ActionLog.objects.get(action="event_series_created")
        self.assertEqual(log.data["count"], 4)
        self.assertFalse(ActionLog.objects.filter(action="event_created").exists())

    def test_persons_and_memo_are_copied(self):
        person = self.make_person("相手 太郎")
        self.create(self.repeat_data(persons=[str(person.pk)], memo="持ち物", confirm_repeat="4"))
        self.assertEqual(EventPerson.objects.filter(person=person).count(), 4)
        self.assertEqual(Event.objects.filter(memo="持ち物").count(), 4)

    def test_going_back_keeps_the_input(self):
        response = self.create(self.repeat_data(return_to_form="1", confirm_repeat="4"))
        self.assertTemplateUsed(response, "schedules/event_form.html")
        self.assertEqual(response.context["form"]["repeat_until"].value(), "2027-01-31")
        self.assertEqual(response.context["form"]["title"].value(), "訪問")
        self.assertFalse(Event.objects.exists())

    def test_window(self):
        response = self.create(self.repeat_data(), **WINDOW)
        self.assertTemplateUsed(response, "schedules/_event_repeat_confirm_window.html")
        self.assertContains(response, 'data-window-input="create"')
        response = self.create(self.repeat_data(confirm_repeat="4"), **WINDOW)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(Event.objects.count(), 4)

    def test_monthly_all_day_keeps_the_length(self):
        data = self.repeat_data(
            is_all_day="on",
            start_date="2027-01-31",
            end_date="2027-02-01",
            repeat_type="month",
            repeat_until="2027-03-31",
            confirm_repeat="3",
        )
        self.create(data)
        periods = [
            (local(e.start_at).date(), local(e.end_at).date())
            for e in Event.objects.order_by("start_at")
        ]
        self.assertEqual(
            periods,
            [
                (D(2027, 1, 31), D(2027, 2, 2)),
                (D(2027, 2, 28), D(2027, 3, 2)),
                (D(2027, 3, 31), D(2027, 4, 2)),
            ],
        )

    def test_invalid_input(self):
        cases = {
            "366件を超える": ({"repeat_type": "day", "repeat_until": "2028-01-11"}, "366件を超える"),
            "終了日なし": ({"repeat_until": ""}, "繰り返しの終了日を入力してください。"),
            "間隔なし": ({"repeat_interval": ""}, "繰り返しの間隔を入力してください。"),
            "開始より前": ({"repeat_until": "2027-01-09"}, "開始日と同じか後の日"),
        }
        for name, (changes, message) in cases.items():
            with self.subTest(name):
                response = self.create(self.repeat_data(**changes))
                self.assertContains(response, message)
        self.assertFalse(Event.objects.exists())

    def test_limit_itself_can_be_created(self):
        data = self.repeat_data(repeat_type="day", repeat_until="2028-01-10")
        response = self.create(data)
        self.assertEqual(response.context["repeat_count"], 366)

    def test_attachments_cannot_be_added(self):
        data = self.repeat_data(confirm_repeat="4")
        data["files"] = SimpleUploadedFile("map.txt", b"data")
        response = self.create(data)
        self.assertContains(response, "繰り返しの予定には、添付ファイルを付けられません。")
        self.assertFalse(Event.objects.exists())

    def test_hidden_repeat_fields_are_ignored(self):
        response = self.create(
            self.post_data(repeat_type="", repeat_interval="0", repeat_until="x")
        )
        event = Event.objects.get()
        self.assertRedirects(response, url("event_detail", event))
        self.assertIsNone(event.repeat_group)

    def test_needs_the_right_to_create(self):
        with self.assertRaises(PermissionDenied):
            services.create_event_series(
                operator=self.viewer,
                periods=[(at(10, 9), at(10, 10))],
                calendar=self.calendar,
                title="x",
            )
        self.assertFalse(Event.objects.exists())


class SeriesAfterCreateTests(EventViewTestBase):
    def setUp(self):
        self.group = uuid.uuid4()
        self.events = [
            self.make_event(
                repeat_group=self.group,
                participants=[self.editor],
                start_at=at(day, 9),
                end_at=at(day, 10),
            )
            for day in (3, 10, 17, 24)
        ]
        self.single = self.make_event(title="単独")

    def delete(self, event, scope, user=None, **headers):
        self.client.force_login(user or self.editor)
        data = {"scope": scope} if scope else {}
        return self.client.post(url("event_delete", event), data, **headers)

    def days(self):
        return [
            local(e.start_at).day
            for e in Event.objects.filter(repeat_group=self.group).order_by("start_at")
        ]

    def test_edit_changes_only_one_and_keeps_the_group(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_update", self.events[1]))
        # 初期値は「この予定だけ」（scope を送らなくても、この1件だけが変わる）
        self.assertContains(response, 'name="scope" value="one" checked')
        self.client.post(
            url("event_update", self.events[1]), self.post_data(title="変えた")
        )
        self.assertEqual(Event.objects.filter(title="変えた").count(), 1)
        self.assertEqual(Event.objects.get(title="変えた").repeat_group, self.group)

    def test_duplicate_is_a_single_event(self):
        self.client.force_login(self.editor)
        self.client.post(
            url("event_duplicate", self.events[0]), self.post_data(title="複製した")
        )
        self.assertIsNone(Event.objects.get(title="複製した").repeat_group)

    def test_delete_one(self):
        self.delete(self.events[1], "one")
        self.assertEqual(self.days(), [3, 17, 24])

    def test_delete_from_here(self):
        response = self.delete(self.events[1], "from_here")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.days(), [3])
        self.assertTrue(Event.objects.filter(pk=self.single.pk).exists())
        self.assertEqual(texts(response), ["予定「打ち合わせ」を3件削除しました。"])
        log = ActionLog.objects.get(action="event_series_deleted_from")
        self.assertEqual(log.data["count"], 3)

    def test_from_here_uses_the_current_start(self):
        # 2件目を後ろへ移すと、3件目は「これ以降」に入らなくなる
        services.move_event(
            self.events[1].pk,
            operator=self.editor,
            days=10,
            expected_updated_at=self.events[1].updated_at,
        )
        self.delete(self.events[1], "from_here")
        self.assertEqual(self.days(), [3, 10 + 7])

    def test_one_undeletable_event_stops_all(self):
        other = self.make_calendar(
            "よそ", self.make_acl("よそACL", admins=[self.superuser])
        )
        Event.objects.filter(pk=self.events[3].pk).update(calendar=other)

        response = self.delete(self.events[1], "from_here", **WINDOW)
        self.assertEqual(response.json()["ok"], False)
        self.assertIn("まとめて削除できません", response.json()["message"])
        self.assertEqual(self.days(), [3, 10, 17, 24])

        response = self.delete(self.events[1], "from_here")
        self.assertRedirects(response, url("event_detail", self.events[1]))
        self.assertEqual(self.days(), [3, 10, 17, 24])
        self.assertFalse(ActionLog.objects.exists())

        # ダイアログでは選べず、理由を出す
        response = self.client.get(url("event_detail", self.events[1]))
        self.assertFalse(response.context["series"]["deletable"])
        self.assertContains(response, "削除できない予定が含まれるため")
        # 見られない予定が混ざることがあるので、件数と期間は出さない
        self.assertNotContains(response, "3件：")

    def test_viewer_cannot_delete(self):
        self.assertEqual(
            self.delete(self.events[1], "from_here", user=self.viewer).status_code, 403
        )
        self.assertEqual(self.days(), [3, 10, 17, 24])

    def test_from_here_on_a_single_event_deletes_nothing(self):
        self.delete(self.single, "from_here")
        self.assertTrue(Event.objects.filter(pk=self.single.pk).exists())

    def test_dialog_shows_the_count(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_detail", self.events[1]))
        series = response.context["series"]
        self.assertEqual((series["count"], series["deletable"]), (3, True))
        self.assertContains(response, 'value="from_here"')
        self.assertContains(response, "繰り返しの予定")
        response = self.client.get(url("event_detail", self.single))
        self.assertNotContains(response, 'value="from_here"')
        self.assertNotContains(response, "繰り返しの予定")
