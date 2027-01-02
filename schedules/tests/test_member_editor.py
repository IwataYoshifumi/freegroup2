"""予定の詳細の「参加者」「関係者（社外）」の小窓：保存・権限・通知・繰り返し。"""

from unittest import mock

from django.core import mail
from django.urls import reverse

from actionlogs.models import ActionLog
from facilities.models import Reservation
from facilities.tests.test_reservations_5a import FacilitySetupMixin
from schedules.models import Event, EventPerson, EventUser
from schedules.tests.base import ScheduleTestBase

WINDOW = {"HTTP_X_APP_WINDOW": "1"}


def member_url(event, kind, search=False):
    name = f"event_{kind}_modal" + ("_search" if search else "")
    return reverse(f"schedules:{name}", args=[event.pk])


def payload(*, add=(), remove=(), rows=(), notify=False):
    """小窓が送るのと同じ形。rows は②に出ていた行、remove はそのうち外す行。"""
    data = {
        "row": [str(row.pk) for row in (*rows, *remove)],
        "remove": [str(row.pk) for row in remove],
        "add": [str(target.pk) for target in add],
    }
    if notify:
        data["notify"] = "1"
    return data


class _EventEditorBase(ScheduleTestBase):
    def setUp(self):
        self.member = self.make_user("s_member")
        self.guest = self.make_user("s_guest")
        for user in (self.editor, self.editor2, self.member, self.guest):
            user.email = f"{user.username}@example.com"
            user.save(update_fields=["email"])
        self.partner = self.make_person("相手方太郎")
        self.event = self.make_event(
            participants=[self.member], persons=[self.partner], place="会議室", memo="持ち物"
        )
        self.client.force_login(self.editor)

    def participants(self, event=None):
        return set((event or self.event).event_users.values_list("user_id", flat=True))

    def persons(self, event=None):
        return set((event or self.event).event_persons.values_list("person_id", flat=True))

    def user_row(self, user, event=None):
        return EventUser.objects.get(event=event or self.event, user=user)

    def person_row(self, person, event=None):
        return EventPerson.objects.get(event=event or self.event, person=person)

    def save_users(self, event=None, **kwargs):
        return self.client.post(member_url(event or self.event, "users"), payload(**kwargs))

    def save_persons(self, event=None, **kwargs):
        return self.client.post(member_url(event or self.event, "persons"), payload(**kwargs))


class EventMemberModalTests(_EventEditorBase):
    def test_modal_contents(self):
        users = self.client.get(member_url(self.event, "users"))
        self.assertContains(users, 'data-title="参加者"')
        self.assertContains(users, "このカレンダーを見られない人でも")
        self.assertContains(users, "参加者にメールで知らせる")
        self.assertNotContains(users, "checked")
        self.assertNotContains(users, "この予定だけ")
        self.assertNotContains(users, "app-picker__role")

        persons = self.client.get(member_url(self.event, "persons"))
        self.assertContains(persons, 'data-title="関係者（社外）"')
        self.assertContains(persons, "相手方太郎")
        self.assertContains(persons, 'data-count="1"')  # 参加者のうち、メールを送れる人数
        self.assertNotContains(persons, "主担当にする")

    def test_add_and_remove_participants(self):
        response = self.save_users(add=[self.guest], remove=[self.user_row(self.member)])
        self.assertEqual(
            response.json(), {"ok": True, "refresh": True, "message": "予定を更新しました。"}
        )
        self.assertEqual(self.participants(), {self.guest.pk})
        self.assertEqual(self.persons(), {self.partner.pk})
        event = Event.objects.get(pk=self.event.pk)
        self.assertEqual((event.place, event.memo, event.title), ("会議室", "持ち物", "打ち合わせ"))
        log = ActionLog.objects.get(action="event_updated")
        self.assertEqual(log.data["participants_added"], [self.guest.pk])
        self.assertEqual(log.data["participants_removed"], [self.member.pk])
        self.assertEqual(log.data["changed_fields"], [])
        self.assertEqual(mail.outbox, [])

    def test_save_without_change_writes_nothing(self):
        before = Event.objects.get(pk=self.event.pk).updated_at
        self.assertTrue(self.save_users(rows=[self.user_row(self.member)]).json()["ok"])
        self.assertEqual(Event.objects.get(pk=self.event.pk).updated_at, before)
        self.assertFalse(ActionLog.objects.filter(action="event_updated").exists())

    def test_candidates_are_all_active_users(self):
        """入力欄と同じく、ロールのない人も参加者にできる。無効な人はできない。"""
        url = member_url(self.event, "users", search=True)
        found = self.client.get(url, {"q": "s_roleless"}).json()["results"]
        self.assertEqual([row["id"] for row in found], [str(self.roleless.pk)])
        self.assertTrue(self.save_users(add=[self.roleless]).json()["ok"])
        self.assertIn(self.roleless.pk, self.participants())

        self.guest.is_active = False
        self.guest.save(update_fields=["is_active"])
        self.assertEqual(self.client.get(url, {"q": "s_guest"}).json()["results"], [])
        refused = self.save_users(add=[self.guest])
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json()["errors"], ["無効なユーザーは参加者に追加できません。"])
        self.assertNotIn(self.guest.pk, self.participants())

    def test_inactive_participant_can_be_kept_and_removed(self):
        self.member.is_active = False
        self.member.save(update_fields=["is_active"])
        self.assertTrue(self.save_users(add=[self.guest]).json()["ok"])
        self.assertEqual(self.participants(), {self.member.pk, self.guest.pk})
        self.assertTrue(self.save_users(remove=[self.user_row(self.member)]).json()["ok"])
        self.assertEqual(self.participants(), {self.guest.pk})

    def test_add_and_remove_persons_keeps_hidden_ones(self):
        hidden = self.make_hidden_person("秘密次郎")
        EventPerson.objects.create(event=self.event, person=hidden)
        another = self.make_person("追加花子")

        modal = self.client.get(member_url(self.event, "persons"))
        self.assertNotContains(modal, "秘密次郎")
        self.assertTrue(
            self.save_persons(add=[another], remove=[self.person_row(self.partner)]).json()["ok"]
        )
        self.assertEqual(self.persons(), {another.pk, hidden.pk})
        self.assertEqual(self.participants(), {self.member.pk})

    def test_hidden_person_cannot_be_added(self):
        hidden = self.make_hidden_person("秘密次郎")
        response = self.save_persons(add=[hidden])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["errors"], ["関係者に追加できないパーソンが含まれています。"])
        self.assertEqual(self.persons(), {self.partner.pk})

    def test_removing_a_row_twice_is_a_conflict(self):
        row = self.user_row(self.member)
        data = payload(remove=[row], add=[self.guest])
        EventUser.objects.filter(pk=row.pk).delete()
        response = self.client.post(member_url(self.event, "users"), data)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.participants(), set())  # 追加も保存していない

    def test_only_editors_can_open_search_and_save(self):
        for user in (self.viewer, self.member, self.outsider):
            self.client.force_login(user)
            for kind in ("users", "persons"):
                with self.subTest(user=user.username, kind=kind):
                    self.assertEqual(self.client.get(member_url(self.event, kind)).status_code, 403)
                    self.assertEqual(
                        self.client.get(member_url(self.event, kind, search=True), {"q": "s"}).status_code,
                        403,
                    )
                    self.assertEqual(
                        self.client.post(member_url(self.event, kind), payload()).status_code, 403
                    )
        # ロールのない人は、共通の決まりで、開く前にほかの画面へ移る
        self.client.force_login(self.roleless)
        self.assertEqual(self.client.post(member_url(self.event, "users"), payload()).status_code, 302)
        self.assertEqual(self.participants(), {self.member.pk})

    def test_recurring_event_changes_only_that_event(self):
        group = self.event.pk
        Event.objects.filter(pk=self.event.pk).update(repeat_group=group)
        later = self.make_event(participants=[self.member], repeat_group=group)
        Event.objects.filter(pk=later.pk).update(
            start_at=self.event.start_at.replace(day=17), end_at=self.event.end_at.replace(day=17)
        )
        self.assertContains(self.client.get(member_url(self.event, "users")), "この予定だけ")
        self.assertContains(self.client.get(member_url(self.event, "persons")), "この予定だけ")
        self.assertTrue(self.save_users(add=[self.guest]).json()["ok"])
        self.assertEqual(self.participants(), {self.member.pk, self.guest.pk})
        self.assertEqual(self.participants(later), {self.member.pk})


class EventMemberNameSearchTests(_EventEditorBase):
    """社外の関係者の検索は、姓と名を続けて入れても見つかる（案件・活動・予定・タスクの小窓で共通）。"""

    def search(self, q):
        url = member_url(self.event, "persons", search=True)
        return [row["id"] for row in self.client.get(url, {"q": q}).json()["results"]]

    def make_named(self, last, first, **kwargs):
        person = self.make_person("", **kwargs)
        contact = person.primary_contact
        contact.last_name, contact.first_name = last, first
        contact.full_name = f"{last} {first}"
        contact.save()
        return person

    def test_full_name_with_and_without_spaces(self):
        target = self.make_named("山田", "太郎")
        self.make_named("山田", "花子")
        self.make_named("田中", "太郎")
        self.assertEqual(target.primary_contact.full_name, "山田 太郎")
        for q in ("山田太郎", "山田 太郎", "山田\u3000太郎", " 山田 太郎 ", "田太"):
            with self.subTest(q=q):
                self.assertEqual(self.search(q), [str(target.pk)])
        self.assertEqual(len(self.search("山田")), 2)
        self.assertEqual(self.search("太郎山田"), [])

    def test_name_held_only_in_one_field(self):
        full_only = self.make_person("佐藤　次郎")  # 氏名の欄だけ（全角の空白）
        parts_only = self.make_named("鈴木", "三郎")
        type(parts_only.primary_contact).objects.filter(pk=parts_only.primary_contact.pk).update(
            full_name=""
        )
        self.assertEqual(self.search("佐藤次郎"), [str(full_only.pk)])
        self.assertEqual(self.search("鈴木 三郎"), [str(parts_only.pk)])

    def test_scope_and_status_are_unchanged(self):
        hidden = self.make_hidden_person("秘密 次郎")
        inactive = self.make_named("無効", "四郎")
        type(inactive).objects.filter(pk=inactive.pk).update(status=type(inactive).Status.MERGED)
        self.assertEqual(self.search("秘密次郎"), [])
        self.assertEqual(self.search("無効四郎"), [])
        self.assertEqual(self.search("\u3000"), [])
        self.client.force_login(self.superuser)
        self.assertEqual(self.search("秘密次郎"), [str(hidden.pk)])


class InputFieldNameSearchTests(EventMemberNameSearchTests):
    """予定の登録・編集の入力欄の検索も、小窓と同じように見つかる。範囲と候補の条件は同じ。"""

    def search(self, q):
        response = self.client.get(reverse("schedules:person_search"), {"q": q})
        return [row["id"] for row in response.json()["results"]]


class EventMemberMailTests(_EventEditorBase):
    def test_participant_change_mails_those_after_saving(self):
        response = self.save_users(
            add=[self.guest], remove=[self.user_row(self.member)], notify=True
        )
        self.assertEqual(response.json()["message"], "予定を更新しました。1人にメールを送りました。")
        self.assertEqual([m.to for m in mail.outbox], [["s_guest@example.com"]])
        self.assertIn("・参加者が変わりました", mail.outbox[0].body)

    def test_person_change_mails_participants(self):
        response = self.save_persons(remove=[self.person_row(self.partner)], notify=True)
        self.assertTrue(response.json()["ok"])
        self.assertEqual([m.to for m in mail.outbox], [["s_member@example.com"]])
        self.assertIn("・そのほかの項目が変わりました", mail.outbox[0].body)
        self.assertNotIn("相手方太郎", mail.outbox[0].body)

    def test_no_change_sends_nothing(self):
        response = self.save_users(notify=True)
        self.assertEqual(
            response.json()["message"], "予定を更新しました。変更がないので、メールは送りませんでした。"
        )
        self.assertEqual(mail.outbox, [])

    def test_failure_stays_on_the_screen(self):
        with mock.patch("schedules.notifications.send_mail_safely", return_value=False):
            response = self.save_users(add=[self.guest], notify=True)
        self.assertIn("メールを送れませんでした（2人）。", response.json()["message"])
        self.assertEqual(self.participants(), {self.member.pk, self.guest.pk})
        detail = self.client.get(reverse("schedules:event_detail", args=[self.event.pk]))
        self.assertContains(detail, "メールを送れませんでした（2人）。")


class EventMemberScreenTests(_EventEditorBase):
    def screens(self):
        return (
            self.client.get(reverse("schedules:event_detail", args=[self.event.pk])),
            self.client.get(reverse("schedules:event_fragment", args=[self.event.pk]), **WINDOW),
        )

    def test_editor_has_pencils(self):
        for response in self.screens():
            for kind in ("users", "persons"):
                self.assertContains(response, f'data-picker="{member_url(self.event, kind)}"')
        detail = self.screens()[0]
        self.assertContains(detail, "data-page-body")
        self.assertContains(detail, 'id="pickerModal"', count=1)

    def test_viewer_has_no_pencils(self):
        self.client.force_login(self.viewer)
        for response in self.screens():
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "data-picker=")
        self.assertNotContains(self.screens()[0], 'id="pickerModal"')

    def test_pages_that_open_windows_have_one_modal(self):
        for name in ("schedules:month", "schedules:week", "schedules:day"):
            with self.subTest(name=name):
                self.assertContains(self.client.get(reverse(name)), 'id="pickerModal"', count=1)


class EventMemberFacilityTests(FacilitySetupMixin, ScheduleTestBase):
    def test_locked_reservation_does_not_block_participants(self):
        """操作者が変えられない施設の予約があっても、参加者は変えられる（予約はそのまま）。"""
        event = self.book_event(operator=self.editor2, facilities=[self.limited])
        before = list(Reservation.objects.values_list("pk", "start_at", "title", "updated_at"))
        self.client.force_login(self.editor)
        response = self.client.post(member_url(event, "users"), payload(add=[self.editor2]))
        self.assertTrue(response.json()["ok"], response.content)
        self.assertEqual(
            list(Reservation.objects.values_list("pk", "start_at", "title", "updated_at")), before
        )
