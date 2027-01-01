"""予定の通知メール（仕様書 §8・§13.5・§16、段階 3）。

テストの中のメールは、外へ送られない（django.core.mail.outbox に入る）。
"""

import uuid
from unittest import mock

from django.contrib.messages import get_messages
from django.core import mail
from django.core.mail import EmailMessage

from actionlogs.models import ActionLog
from schedules.models import CalendarPreference, Event
from schedules.tests.base import at
from schedules.tests.test_views_2a import EventViewTestBase, url

WINDOW = {"HTTP_X_APP_WINDOW": "1"}


def texts(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


def sent_to():
    assert all(len(message.to) == 1 and not message.bcc and not message.cc for message in mail.outbox)
    return sorted(message.to[0] for message in mail.outbox)


class MailTestBase(EventViewTestBase):
    """editor（操作する人）・editor2・viewer はアドレスあり。admin_user はなし。outsider は無効。"""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for user, active in (
            (cls.editor, True),
            (cls.editor2, True),
            (cls.viewer, True),
            (cls.outsider, False),
        ):
            user.email = f"{user.username}@example.com"
            user.is_active = active
            user.save(update_fields=["email", "is_active"])

    TWO = ["s_editor2@example.com", "s_viewer@example.com"]

    def setUp(self):
        self.client.force_login(self.editor)

    def everyone(self):
        return [self.editor, self.editor2, self.viewer, self.admin_user, self.outsider]

    def everyone_ids(self):
        # 無効な人は、画面からは新しく選べないので入れない
        return [str(u.pk) for u in (self.editor, self.editor2, self.viewer, self.admin_user)]


class CreateMailTests(MailTestBase):
    def create(self, **kwargs):
        return self.client.post(
            url("event_create"), self.post_data(participants=self.everyone_ids(), **kwargs)
        )

    def test_off_by_default(self):
        response = self.client.get(url("event_create"))
        self.assertFalse(response.context["form"]["notify"].value())
        self.create()
        self.assertEqual(mail.outbox, [])

    def test_one_mail_per_internal_participant(self):
        person = self.make_person("相手 太郎")
        person.primary_contact.email = "outside@example.com"
        person.primary_contact.save()
        CalendarPreference.objects.create(
            user=self.editor, calendar=self.calendar, display_name="自分だけの呼び名"
        )
        response = self.create(notify="on", place="本社", persons=[str(person.pk)])
        self.assertEqual(sent_to(), self.TWO)
        event = Event.objects.get()
        message = mail.outbox[0]
        self.assertEqual(message.subject, "【予定の登録】訪問")
        for text in ("日時：2027-01-10", "場所：本社", "登録者：s_editor", f"/schedules/{event.pk}/"):
            self.assertIn(text, message.body)
        for text in ("相手 太郎", "自分だけの呼び名", self.calendar.name):
            self.assertNotIn(text, message.body)
        self.assertIn("2人にメールを送りました。", texts(response))
        log = ActionLog.objects.get(action="event_mail_sent")
        self.assertEqual((log.data["sent"], log.data["failed"]), (2, 0))
        self.assertNotIn("@", str(log.data))

    def test_one_failure_does_not_stop_the_others_or_the_save(self):
        original = EmailMessage.send

        def send(message, fail_silently=False):
            if message.to == ["s_editor2@example.com"]:
                raise OSError("down")
            return original(message, fail_silently)

        with mock.patch.object(EmailMessage, "send", send), self.assertLogs("common.mail", "ERROR"):
            response = self.create(notify="on")
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(sent_to(), ["s_viewer@example.com"])
        self.assertIn("メールを送れませんでした（1人）。", texts(response))
        data = ActionLog.objects.get(action="event_mail_sent").data
        self.assertEqual((data["sent"], data["failed"]), (1, 1))

    def test_nobody_to_send_to(self):
        response = self.client.post(url("event_create"), self.post_data(notify="on"))
        self.assertEqual(mail.outbox, [])
        self.assertIn("メールを送る相手はいませんでした。", texts(response))

    def test_series_is_one_mail(self):
        data = {
            "notify": "on",
            "repeat_type": "week",
            "repeat_interval": "1",
            "repeat_until": "2027-01-31",
        }
        response = self.create(**data)
        self.assertEqual(response.context["mail_count"], 2)
        self.assertContains(response, "2人にメールを送ります（全部まとめて1通）")
        self.assertEqual(mail.outbox, [])

        self.create(confirm_repeat="4", **data)
        self.assertEqual(sent_to(), self.TWO)
        body = mail.outbox[0].body
        for text in ("繰り返し：毎週（4件）", "初日：2027-01-10", "最終日：2027-01-31"):
            self.assertIn(text, body)
        self.assertNotIn("2027-01-17", body)
        first = Event.objects.order_by("start_at").first()
        self.assertIn(f"/schedules/{first.pk}/", body)


class UpdateMailTests(MailTestBase):
    def setUp(self):
        super().setUp()
        self.event = self.make_event(
            title="訪問",
            participants=[self.editor, self.editor2, self.viewer],
            memo="持ち物は名刺\r\nと資料",
            start_at=at(10, 9),
            end_at=at(10, 10),
        )

    def update(self, **kwargs):
        data = self.post_data(
            participants=[str(u.pk) for u in (self.editor, self.editor2, self.viewer)],
            memo="持ち物は名刺\r\nと資料",
        )
        data.update(kwargs)
        return self.client.post(url("event_update", self.event), data)

    def test_tells_before_and_after(self):
        self.update(notify="on", title="再訪問", start_date="2027-01-12", end_date="2027-01-12")
        self.assertEqual(sent_to(), self.TWO)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "【予定の変更】再訪問")
        self.assertIn("・件名：訪問 → 再訪問", message.body)
        self.assertIn(
            "・日時：2027-01-10（日） 09:00 〜 10:00 → 2027-01-12（火） 09:00 〜 10:00",
            message.body,
        )
        self.assertNotIn("持ち物", message.body)
        self.assertNotIn("メモが変わりました", message.body)

    def test_memo_is_not_copied_into_the_mail(self):
        self.update(notify="on", memo="社外秘の内容")
        body = mail.outbox[0].body
        self.assertIn("・メモが変わりました", body)
        self.assertNotIn("社外秘の内容", body)
        self.assertNotIn("・日時", body)

    def test_not_sent_when_unchecked_or_nothing_changed(self):
        self.update(title="再訪問")
        self.assertEqual(mail.outbox, [])
        response = self.update(title="再訪問", notify="on")
        self.assertEqual(mail.outbox, [])
        self.assertIn("変更がないので、メールは送りませんでした。", texts(response))

    def test_calendar_change_confirm_shows_the_count(self):
        other = self.make_calendar("移す先", self.acl)
        response = self.update(notify="on", calendar=str(other.pk))
        self.assertContains(response, "2人にメールを送ります")
        self.assertEqual(mail.outbox, [])
        self.update(notify="on", calendar=str(other.pk), confirm_calendar_change=str(other.pk))
        self.assertIn("・カレンダーが変わりました", mail.outbox[0].body)

    def move(self, **data):
        self.event.refresh_from_db()
        return self.client.post(
            url("event_move", self.event),
            {"days": "2", "updated_at": self.event.updated_at.isoformat(), **data},
        )

    def test_drag_sends_only_when_checked(self):
        self.assertTrue(self.move().json()["ok"])
        self.assertEqual(mail.outbox, [])
        self.assertTrue(self.move(notify="1").json()["ok"])
        self.assertEqual(sent_to(), self.TWO)
        self.assertIn("・日時：2027-01-12", mail.outbox[0].body)
        self.assertIn("→ 2027-01-14", mail.outbox[0].body)

    def test_refused_drag_sends_nothing(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.move(notify="1").status_code, 403)
        self.assertEqual(mail.outbox, [])

    def test_counts_for_the_screens(self):
        response = self.client.get(url("month"), {"date": "2027-01-10"})
        self.assertContains(response, 'data-mail-count="2"')
        response = self.client.get(url("event_update", self.event))
        mailable = response.context["form"].mailable_ids_text().split(",")
        self.assertIn(str(self.viewer.pk), mailable)
        for user in (self.editor, self.admin_user, self.outsider):
            self.assertNotIn(str(user.pk), mailable)
        response = self.client.get(url("event_detail", self.event))
        self.assertEqual(response.context["mail_count"], 2)
        self.assertContains(response, 'data-count="2"')


class DeleteMailTests(MailTestBase):
    def delete(self, event, **data):
        return self.client.post(url("event_delete", event), data)

    def test_delete_one(self):
        event = self.make_event(title="訪問", place="本社", participants=self.everyone())
        self.delete(event, notify="1")
        self.assertEqual(sent_to(), self.TWO)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "【予定の削除】訪問")
        self.assertIn("削除した人：s_editor", message.body)
        self.assertIn("場所：本社", message.body)
        self.assertNotIn("/schedules/", message.body)

    def test_not_sent_when_unchecked(self):
        self.delete(self.make_event(participants=self.everyone()))
        self.assertEqual(mail.outbox, [])

    def test_series_is_one_mail_to_everyone_involved(self):
        group = uuid.uuid4()
        events = [
            self.make_event(
                repeat_group=group,
                participants=[self.editor, participant],
                start_at=at(day, 9),
                end_at=at(day, 10),
            )
            for day, participant in ((3, self.admin_user), (10, self.editor2), (17, self.viewer))
        ]
        self.delete(events[1], scope="from_here", notify="1")
        self.assertEqual(sent_to(), self.TWO)
        body = mail.outbox[0].body
        for text in ("削除した件数：2件", "最初に削除した予定：2027-01-10", "最後に削除した予定：2027-01-17"):
            self.assertIn(text, body)
        self.assertEqual(ActionLog.objects.get(action="event_mail_sent").data["sent"], 2)
