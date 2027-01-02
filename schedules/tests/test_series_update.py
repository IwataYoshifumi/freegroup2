"""繰り返しの予定の「これ以降の予定もまとめて変更」（仕様書 §7）。

テストの中のメールは、外へ送られない（django.core.mail.outbox に入る）。
"""

import datetime

from django.core import mail
from django.utils import timezone

from actionlogs.models import ActionLog
from deals.models import Deal
from permissions.test_helpers import create_restricted_deal_list
from schedules import services
from schedules.models import Event, EventPerson
from schedules.tests.base import at
from schedules.tests.test_views_2a import EventViewTestBase, url

WINDOW = {"HTTP_X_APP_WINDOW": "1"}
BLOCKED = "変更できない予定が含まれるため、まとめて変更はできません。"


def local(value):
    return timezone.localtime(value).strftime("%m/%d %H:%M")


def period(event):
    event.refresh_from_db()
    return f"{local(event.start_at)}-{local(event.end_at)}"


class SeriesUpdateTestBase(EventViewTestBase):
    """1/10・17・24・31 の毎週の予定。2回目を開いて変更する。"""

    def setUp(self):
        self.client.force_login(self.editor)
        self.events = self.make_series()
        self.first, self.second, self.third, self.fourth = self.events

    def make_series(self, **kwargs):
        values = {
            "operator": self.editor,
            "calendar": self.calendar,
            "title": "訪問",
            "participants": [self.editor],
            "periods": [(at(day, 9), at(day, 10)) for day in (10, 17, 24, 31)],
        }
        values.update(kwargs)
        return services.create_event_series(**values)

    def data(self, event=None, **kwargs):
        """event の編集画面を、そのまま送るときの内容。"""
        event = event or self.second
        event.refresh_from_db()
        day = timezone.localtime(event.start_at).date().isoformat()
        data = self.post_data(
            title=event.title,
            start_date=day,
            end_date=day,
            place=event.place,
            memo=event.memo,
            participants=[str(pk) for pk in event.event_users.values_list("user_id", flat=True)],
            persons=[str(pk) for pk in event.event_persons.values_list("person_id", flat=True)],
            scope="from_here",
            base_updated_at=event.updated_at.isoformat(),
        )
        data.update(kwargs)
        return data

    def post(self, data, event=None, **headers):
        return self.client.post(url("event_update", event or self.second), data, **headers)

    def save(self, data, event=None, **headers):
        """確認の画面を通して保存する。"""
        confirm = self.post(data, event, **headers)
        self.assertIn("series_token", confirm.context, confirm.context.get("form") and confirm.context["form"].errors)
        return self.post(dict(data, confirm_series=confirm.context["series_token"]), event, **headers)

    def titles(self):
        return list(Event.objects.order_by("start_at").values_list("title", flat=True))

    def assert_not_saved(self, response, message):
        self.assertContains(response, message)
        self.assertEqual(self.titles(), ["訪問"] * 4)


class ScopeChoiceTests(SeriesUpdateTestBase):
    def test_edit_screen_offers_the_choice_and_one_is_selected(self):
        response = self.client.get(url("event_update", self.second))
        self.assertContains(response, "これ以降の予定もまとめて変更")
        self.assertContains(response, 'name="scope" value="one" checked')
        self.assertContains(response, 'data-start-date="2027-01-17"')
        single = self.make_event(title="単発")
        self.assertNotContains(self.client.get(url("event_update", single)), "js-series-scope")

    def test_one_changes_only_this_event(self):
        self.post(self.data(title="再訪問", scope="one"))
        self.assertEqual(self.titles(), ["訪問", "再訪問", "訪問", "訪問"])


class SeriesSaveTests(SeriesUpdateTestBase):
    def test_confirm_shows_count_and_dates_without_saving(self):
        response = self.post(self.data(title="再訪問"))
        self.assertContains(response, "3件（この回と、それより後の回）")
        self.assertContains(response, "2027-01-17")
        self.assertContains(response, "2027-01-31")
        self.assertContains(response, "3件を変更する")
        self.assertEqual(self.titles(), ["訪問"] * 4)

    def test_only_changed_items_are_applied_to_this_and_later(self):
        Event.objects.filter(pk=self.first.pk).update(place="1回目の場所")
        Event.objects.filter(pk=self.third.pk).update(
            place="3回目の場所", memo="3回目のメモ", start_at=at(24, 13), end_at=at(24, 14)
        )
        self.save(self.data(title="再訪問"))
        self.assertEqual(self.titles(), ["訪問", "再訪問", "再訪問", "再訪問"])
        self.third.refresh_from_db()
        self.assertEqual((self.third.place, self.third.memo), ("3回目の場所", "3回目のメモ"))
        self.assertEqual(period(self.third), "01/24 13:00-01/24 14:00")
        log = ActionLog.objects.get(action="event_series_updated")
        self.assertEqual(log.data["changed_items"], ["title"])
        self.assertEqual(log.data["count"], 3)
        self.assertEqual(ActionLog.objects.filter(action="event_updated").count(), 3)

    def test_confirm_tells_that_individual_values_are_overwritten(self):
        Event.objects.filter(pk=self.third.pk).update(title="3回目だけの件名", place="別の場所")
        response = self.post(self.data(title="再訪問"))
        self.assertContains(response, "この回と内容が違う1件も上書きします")
        self.assertContains(response, "変更前（回によって違います）")
        self.assertEqual([item["label"] for item in response.context["items"]], ["件名"])
        item = response.context["items"][0]
        self.assertEqual(item["after"], "再訪問")
        self.assertEqual(
            [(g["value"], g["count"], g["days"]) for g in item["before"]],
            [("訪問", 2, "1/17（日）、1/31（日）"), ("3回目だけの件名", 1, "1/24（日）")],
        )
        self.save(self.data(title="再訪問"))
        self.assertEqual(self.titles(), ["訪問", "再訪問", "再訪問", "再訪問"])

    def test_confirm_shows_before_and_after_of_each_item(self):
        Event.objects.filter(pk=self.third.pk).update(place="応接")
        data = self.data(
            title="再訪問", start_time="13:00", end_time="14:00", place="応接", memo="持ち物"
        )
        items = self.post(data).context["items"]
        shown = {
            item["label"]: ([g["value"] for g in item["before"]], item["after"]) for item in items
        }
        self.assertEqual(shown["件名"], (["訪問"], "再訪問"))
        self.assertEqual(shown["時刻・終日"], (["09:00〜10:00"], "13:00〜14:00"))
        self.assertEqual(shown["メモ"], (["（なし）"], "持ち物"))
        # 元から変更後と同じ回は、「変わりません」と分かる
        self.assertEqual(shown["場所"], (["（なし）", "応接"], "応接"))
        place = next(item for item in items if item["label"] == "場所")
        self.assertEqual([g["same"] for g in place["before"]], [False, True])

    def test_time_is_applied_and_each_date_stays(self):
        # 3回目は深夜に直した回（0時に終わる）。時刻は上書きするが、翌日には延びない
        Event.objects.filter(pk=self.third.pk).update(start_at=at(24, 22), end_at=at(25))
        self.save(self.data(start_time="09:30", end_time="11:00"))
        self.assertEqual(period(self.first), "01/10 09:00-01/10 10:00")
        self.assertEqual(period(self.third), "01/24 09:30-01/24 11:00")
        self.assertEqual(period(self.fourth), "01/31 09:30-01/31 11:00")

    def test_all_day_on_and_off(self):
        self.save(self.data(is_all_day="on"))
        self.assertEqual(period(self.third), "01/24 00:00-01/25 00:00")
        self.assertTrue(self.third.is_all_day)
        self.assertEqual(period(self.first), "01/10 09:00-01/10 10:00")
        self.save(self.data(start_time="13:00", end_time="14:00"))
        self.assertEqual(period(self.fourth), "01/31 13:00-01/31 14:00")
        self.assertFalse(self.fourth.is_all_day)

    def test_participants_persons_place_and_memo(self):
        kept = self.make_person("残る 相手")
        added = self.make_person("足す 相手")
        secret = self.make_hidden_person("秘密 相手")
        EventPerson.objects.create(event=self.third, person=kept)
        EventPerson.objects.create(event=self.fourth, person=secret)
        self.third.event_users.create(user=self.viewer)

        # 参加者は変えない：3回目だけの参加者は残る。相手は変える
        self.save(self.data(place="本社", memo="持ち物\r\n名刺", persons=[str(added.pk)]))
        self.assertTrue(self.third.event_users.filter(user=self.viewer).exists())
        self.assertEqual([r.person for r in self.third.event_persons.all()], [added])
        # 見られない相手は、残したまま
        self.assertEqual(
            {r.person for r in self.fourth.event_persons.all()}, {added, secret}
        )
        self.fourth.refresh_from_db()
        self.assertEqual((self.fourth.place, self.fourth.memo), ("本社", "持ち物\r\n名刺"))

        self.save(
            self.data(
                persons=[str(added.pk)],
                participants=[str(self.editor.pk), str(self.editor2.pk)],
            )
        )
        for event in (self.second, self.third, self.fourth):
            self.assertEqual(
                set(event.event_users.values_list("user_id", flat=True)),
                {self.editor.pk, self.editor2.pk},
            )
        self.assertEqual(self.first.event_users.count(), 1)

    def test_deal_is_applied_unless_one_cannot_be_seen(self):
        visible = create_restricted_deal_list(self.editor, name="自分の案件リスト")
        deal = Deal.objects.create(
            name="見える案件", deal_list=visible, owner=self.editor, created_by=self.editor
        )
        hidden = create_restricted_deal_list(self.superuser, name="秘密の案件リスト")
        secret = Deal.objects.create(
            name="秘密の案件", deal_list=hidden, owner=self.superuser, created_by=self.superuser
        )
        Event.objects.filter(pk=self.fourth.pk).update(deal=secret)
        response = self.post(self.data(deal=str(deal.pk)))
        self.assertContains(response, "変更できない予定が含まれるため")
        self.assertFalse(Event.objects.filter(deal=deal).exists())

        Event.objects.filter(pk=self.fourth.pk).update(deal=None)
        self.save(self.data(deal=str(deal.pk)))
        self.assertEqual(Event.objects.filter(deal=deal).count(), 3)

    def test_return_to_form_keeps_the_choice(self):
        response = self.post(self.data(title="再訪問", return_to_form="1"))
        self.assertContains(response, 'name="scope" value="from_here" checked')
        self.assertEqual(self.titles(), ["訪問"] * 4)

    def test_window_confirms_then_saves(self):
        data = self.data(title="再訪問")
        confirm = self.post(data, **WINDOW)
        self.assertContains(confirm, 'data-window-input="edit"')
        self.assertNotContains(confirm, "<html")
        response = self.post(dict(data, confirm_series=confirm.context["series_token"]), **WINDOW)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(self.titles(), ["訪問", "再訪問", "再訪問", "再訪問"])


class SeriesStopTests(SeriesUpdateTestBase):
    def test_date_change_is_for_one_event_only(self):
        response = self.post(
            self.data(title="再訪問", start_date="2027-01-18", end_date="2027-01-18")
        )
        self.assert_not_saved(response, "日付を変えた場合は、この予定だけを変更します。")
        self.assertContains(response, 'name="scope" value="one" checked')

    def test_nothing_changed(self):
        self.assert_not_saved(self.post(self.data()), "まとめて反映する項目がありません。")

    def test_changed_by_someone_after_opening(self):
        data = self.data(title="再訪問")
        Event.objects.filter(pk=self.second.pk).update(updated_at=timezone.now())
        self.assert_not_saved(self.post(data), "画面を開いたあとに変更されています。")

    def test_confirms_again_when_a_target_changed_after_the_confirm(self):
        data = self.data(title="再訪問")
        token = self.post(data).context["series_token"]
        Event.objects.filter(pk=self.fourth.pk).update(updated_at=timezone.now())
        response = self.post(dict(data, confirm_series=token))
        self.assertNotEqual(response.context["series_token"], token)
        self.assertEqual(self.titles(), ["訪問"] * 4)

    def test_one_event_without_permission_stops_all(self):
        other = self.make_calendar(
            "よそのカレンダー", self.make_acl("よそACL", admins=[self.superuser])
        )
        Event.objects.filter(pk=self.fourth.pk).update(calendar=other, owner=self.superuser)
        screen = self.client.get(url("event_update", self.second))
        self.assertContains(screen, BLOCKED)
        self.assertContains(screen, "disabled data-blocked")
        self.assertNotContains(screen, "2027-01-31")

        response = self.post(self.data(title="再訪問"))
        self.assert_not_saved(response, "変更できない予定が含まれるため、まとめて変更できません。")
        self.assertNotContains(response, "2027-01-31")
        self.assertNotContains(response, "series_token")
        # 確認を飛ばして送っても、変わらない
        self.assert_not_saved(
            self.post(self.data(title="再訪問", confirm_series="x")), "まとめて変更できません。"
        )

    def test_a_failure_in_the_middle_rolls_back_everything(self):
        # 最後の予定が保存の確認を通らない（終日なのに0時でない）と、先の予定も保存されない
        Event.objects.filter(pk=self.fourth.pk).update(is_all_day=True)
        response = self.post(self.data(place="本社"))
        token = response.context["series_token"]
        response = self.post(self.data(place="本社", confirm_series=token))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Event.objects.filter(place="本社").exists())


class SeriesCalendarTests(SeriesUpdateTestBase):
    def setUp(self):
        super().setUp()
        self.acl2 = self.make_acl(
            "移す先ACL", admins=[self.admin_user], editors=[self.editor, self.outsider]
        )
        self.target = self.make_calendar("移す先", self.acl2)

    def test_confirm_lists_viewers_and_moves_all(self):
        data = self.data(calendar=str(self.target.pk))
        response = self.post(data)
        self.assertContains(response, "見られなくなる予定がある人")
        self.assertIn(
            self.viewer.username, [row.username for row in response.context["diff"].lost_viewers]
        )
        self.assertIn(
            self.outsider.username,
            [row.username for row in response.context["diff"].gained_viewers],
        )
        self.save(data)
        self.assertEqual(Event.objects.filter(calendar=self.target).count(), 3)
        self.assertEqual(ActionLog.objects.filter(action="event_calendar_changed").count(), 3)

    def test_one_event_that_cannot_move_stops_all(self):
        # 3回目の担当者は、移す先の編集者ではない
        Event.objects.filter(pk=self.third.pk).update(owner=self.editor2)
        response = self.post(self.data(calendar=str(self.target.pk), title="再訪問"))
        self.assertContains(response, "現在の担当者がこのカレンダーの編集者以上ではないため")
        self.assertNotContains(response, "series_token")
        self.assertEqual(Event.objects.filter(calendar=self.target).count(), 0)
        self.assertEqual(self.titles(), ["訪問"] * 4)


class SeriesMailTests(SeriesUpdateTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        for user in (cls.editor, cls.editor2, cls.viewer):
            user.email = f"{user.username}@example.com"
            user.save(update_fields=["email"])

    def make_series(self, **kwargs):
        events = super().make_series(participants=[self.editor, self.editor2])
        events[3].event_users.create(user=self.viewer)
        return events

    def test_one_mail_each_with_only_their_own_events(self):
        data = self.data(title="再訪問", notify="on")
        confirm = self.post(data)
        self.assertContains(confirm, "2人にメールを送ります（1人1通）")
        self.assertEqual(mail.outbox, [])
        self.save(data)
        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox),
            ["s_editor2@example.com", "s_viewer@example.com"],
        )
        bodies = {m.to[0]: m.body for m in mail.outbox}
        self.assertIn("変更した件数：3件", bodies["s_editor2@example.com"])
        self.assertIn("初日：2027-01-17", bodies["s_editor2@example.com"])
        self.assertIn("・件名：再訪問", bodies["s_editor2@example.com"])
        # 4回目だけの参加者には、その回の日付だけを知らせる
        self.assertIn("変更した件数：1件", bodies["s_viewer@example.com"])
        self.assertNotIn("2027-01-17", bodies["s_viewer@example.com"])

    def test_removed_participants_are_not_told(self):
        self.save(
            self.data(participants=[str(self.editor.pk), str(self.viewer.pk)], notify="on")
        )
        self.assertEqual([m.to for m in mail.outbox], [["s_viewer@example.com"]])
        self.assertIn("変更した件数：3件", mail.outbox[0].body)
        self.assertIn("・参加者が変わりました", mail.outbox[0].body)

    def test_no_mail_without_the_check(self):
        self.save(self.data(title="再訪問"))
        self.assertEqual(mail.outbox, [])
