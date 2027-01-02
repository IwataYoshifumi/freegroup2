"""施設予約（仕様書 §4.3・§5.3・§5.6・§5.7・§10・§16。段階5a）。"""

import threading

from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.services import retire_user
from actionlogs.models import ActionLog
from facilities import services
from facilities.models import Facility, Reservation
from permissions.owner_migration_services import (
    execute_bulk_reassign,
    get_problematic_owner_counts,
    list_problematic_owner_items,
)
from permissions.test_helpers import get_or_create_test_facility_list
from schedules import services as schedule_services
from schedules.models import Event
from schedules.tests.base import ScheduleTestBase, User, at
from schedules.tests.test_views_2a import EventViewTestBase, url

WINDOW = {"HTTP_X_APP_WINDOW": "1"}


def furl(name, obj=None):
    return reverse(f"facilities:{name}", kwargs={"pk": obj.pk} if obj else None)


class FacilitySetupMixin:
    """room・car は editor が予約できる施設リスト、limited は editor が見るだけの施設リスト。"""

    def setUp(self):
        self.list_acl = self.make_acl(
            "施設テストACL",
            admins=[self.admin_user],
            editors=[self.editor, self.editor2],
            viewers=[self.viewer],
        )
        self.facility_list = get_or_create_test_facility_list(
            name="会議室", created_by=self.admin_user, access_list=self.list_acl
        )
        self.limited_acl = self.make_acl(
            "役員室ACL", admins=[self.admin_user], editors=[self.editor2], viewers=[self.editor]
        )
        self.limited_list = get_or_create_test_facility_list(
            name="役員室", created_by=self.admin_user, access_list=self.limited_acl
        )
        self.room = Facility.objects.create(facility_list=self.facility_list, name="第1会議室")
        self.car = Facility.objects.create(facility_list=self.facility_list, name="社用車")
        self.limited = Facility.objects.create(facility_list=self.limited_list, name="応接室")

    def reserve(self, facility=None, *, owner=None, start=None, end=None, title="面談"):
        return services.create_reservation(
            operator=owner or self.editor,
            facility_id=(facility or self.room).pk,
            title=title,
            start_at=start or at(10, 9),
            end_at=end or at(10, 10),
        )

    def book_event(self, *, facilities=None, operator=None, calendar=None, title="打ち合わせ"):
        return schedule_services.create_event(
            operator=operator or self.editor,
            calendar=calendar or self.calendar,
            title=title,
            start_at=at(10, 9),
            end_at=at(10, 10),
            facility_ids=[f.pk for f in (facilities if facilities is not None else [self.room])],
        )

    def change_event(self, event, *, operator=None, **changes):
        values = {
            "calendar": event.calendar,
            "title": event.title,
            "start_at": event.start_at,
            "end_at": event.end_at,
            "is_all_day": event.is_all_day,
            "place": event.place,
            "memo": event.memo,
            "deal": event.deal,
            "participants": [],
            "persons": [],
        }
        values.update(changes)
        return schedule_services.update_event(event.pk, operator=operator or self.editor, **values)

    def booked(self, event):
        return sorted(r.facility.name for r in Reservation.objects.filter(event=event))


class ReservationServiceTests(FacilitySetupMixin, ScheduleTestBase):
    def test_overlap_is_refused_and_touching_times_are_allowed(self):
        self.reserve(title="朝会")
        with self.assertRaisesMessage(ValidationError, "s_editorさん（朝会）が予約しています"):
            self.reserve(owner=self.editor2, start=at(10, 9, 30), end=at(10, 11))
        self.reserve(start=at(10, 10), end=at(10, 11))
        self.reserve(start=at(10, 8), end=at(10, 9))
        self.reserve(self.car)
        self.assertEqual(Reservation.objects.count(), 4)
        self.assertEqual(ActionLog.objects.filter(action="reservation_created").count(), 4)

    def test_only_editors_can_reserve_and_only_admins_register(self):
        for user in (self.viewer, self.outsider, self.roleless):
            with self.subTest(user=user.username), self.assertRaises((PermissionDenied, ValidationError)):
                self.reserve(owner=user)
        with self.assertRaises((PermissionDenied, ValidationError)):
            self.reserve(self.limited)
        values = {"facility_list": self.facility_list, "name": "第2会議室"}
        with self.assertRaises(PermissionDenied):
            services.create_facility(operator=self.editor, **values)
        services.create_facility(operator=self.admin_user, **values)

    def test_change_and_cancel(self):
        reservation = self.reserve()
        with self.assertRaises(PermissionDenied):
            services.cancel_reservation(reservation.pk, operator=self.editor2)
        services.update_reservation(
            reservation.pk,
            operator=self.editor,
            facility_id=self.room.pk,
            title="面談（延長）",
            start_at=at(10, 9),
            end_at=at(10, 11),  # 自分の予約とは重ならない扱い
        )
        services.cancel_reservation(reservation.pk, operator=self.admin_user)
        self.assertFalse(Reservation.objects.exists())

    def test_closed_facility_keeps_existing_reservations(self):
        reservation = self.reserve()
        event = self.book_event(facilities=[self.car])
        self.facility_list.is_disabled = True
        self.facility_list.save(update_fields=["is_disabled"])
        with self.assertRaises(ValidationError):
            self.reserve(start=at(11, 9), end=at(11, 10))
        self.change_event(event, title="件名だけ")
        with self.assertRaisesMessage(ValidationError, "予約を受け付けていない"):
            self.change_event(event, start_at=at(12, 9), end_at=at(12, 10))
        self.change_event(event, facility_ids=[])
        services.cancel_reservation(reservation.pk, operator=self.editor)
        self.assertFalse(Reservation.objects.exists())

    def test_inactive_facility_refuses_new_reservations(self):
        self.room.is_active = False
        self.room.save(update_fields=["is_active"])
        with self.assertRaisesMessage(ValidationError, "この施設は予約できません。"):
            self.reserve()
        with self.assertRaisesMessage(ValidationError, "この施設は予約できません。"):
            self.book_event()
        self.assertFalse(Event.objects.exists())

    def test_facility_name_and_delete_rules(self):
        with self.assertRaises(ValidationError):
            services.create_facility(
                operator=self.admin_user, facility_list=self.facility_list, name="第1会議室"
            )
        services.create_facility(
            operator=self.admin_user, facility_list=self.limited_list, name="第1会議室"
        )
        self.reserve()
        with self.assertRaisesMessage(ValidationError, "無効にしてください"):
            services.delete_facility(self.room.pk, operator=self.admin_user)
        services.delete_facility(self.car.pk, operator=self.admin_user)
        self.assertFalse(Facility.objects.filter(pk=self.car.pk).exists())

    def test_change_owner(self):
        reservation = self.reserve()
        with self.assertRaises(ValidationError):
            services.change_reservation_owner(
                reservation.pk, operator=self.editor, new_owner=self.viewer
            )
        services.change_reservation_owner(
            reservation.pk, operator=self.editor, new_owner=self.editor2
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.owner, self.editor2)
        self.assertTrue(ActionLog.objects.filter(action="owner_changed").exists())


class EventReservationTests(FacilitySetupMixin, ScheduleTestBase):
    def test_reservations_follow_the_event(self):
        event = self.book_event(facilities=[self.room, self.car])
        self.assertEqual(self.booked(event), ["社用車", "第1会議室"])
        self.change_event(event, start_at=at(11, 13), end_at=at(11, 14))
        self.assertEqual(
            {(r.start_at, r.end_at) for r in Reservation.objects.all()}, {(at(11, 13), at(11, 14))}
        )
        schedule_services.change_event_owner(event.pk, operator=self.editor, new_owner=self.editor2)
        self.assertEqual({r.owner for r in Reservation.objects.all()}, {self.editor2})
        schedule_services.delete_event(event.pk, operator=self.editor2)
        self.assertFalse(Reservation.objects.exists())

    def test_reservation_titles_follow_the_event_title(self):
        single = self.reserve(self.car, title="車の点検", start=at(11, 9), end=at(11, 10))
        other = self.book_event(facilities=[self.car], title="別の予定")
        event = self.book_event(facilities=[self.room])
        # editor が予約できない施設リストの予約も、件名は合わせる
        self.change_event(
            event, operator=self.editor2, facility_ids=[self.room.pk, self.limited.pk]
        )

        def titles(target):
            return sorted(r.title for r in Reservation.objects.filter(event=target))

        # 件名を変えない保存では、ずれている予約の件名を書き換えない
        Reservation.objects.filter(event=event).update(title="以前の件名")
        self.change_event(event, memo="持ち物")
        self.assertEqual(titles(event), ["以前の件名", "以前の件名"])

        self.change_event(event, title="変更後")
        self.assertEqual(titles(event), ["変更後", "変更後"])
        self.assertEqual(titles(other), ["別の予定"])
        single.refresh_from_db()
        self.assertEqual(single.title, "車の点検")

    def test_series_title_change_reaches_each_reservation(self):
        events = schedule_services.create_event_series(
            operator=self.editor,
            periods=[(at(day, 9), at(day, 10)) for day in (10, 17, 24)],
            calendar=self.calendar,
            title="定例",
        )
        for event, facility in zip(events, (self.room, self.car, self.room)):
            self.change_event(event, facility_ids=[facility.pk])

        base = Event.objects.get(pk=events[1].pk)
        values = {
            "calendar": base.calendar,
            "title": "朝会",
            "start_at": base.start_at,
            "end_at": base.end_at,
            "is_all_day": False,
            "place": "",
            "memo": "",
            "deal": None,
            "participants": [],
            "persons": [],
        }
        opened = {"values": values, "expected_updated_at": base.updated_at}
        plan = schedule_services.plan_series_update(self.editor, base, **opened)
        schedule_services.update_events_from(
            base.pk, operator=self.editor, expected_token=plan.token, **opened
        )
        # この予定より前の回は変えない
        self.assertEqual(
            [Reservation.objects.get(event_id=e.pk).title for e in events],
            ["定例", "朝会", "朝会"],
        )

    def test_overlap_cancels_the_whole_save(self):
        self.reserve(self.car)
        with self.assertRaises(ValidationError):
            self.book_event(facilities=[self.room, self.car])
        self.assertFalse(Event.objects.exists())
        self.assertEqual(Reservation.objects.count(), 1)

        event = self.book_event(facilities=[self.room])
        self.reserve(self.room, start=at(11, 9), end=at(11, 10))
        with self.assertRaises(ValidationError):
            self.change_event(event, start_at=at(11, 9), end_at=at(11, 10))
        event.refresh_from_db()
        self.assertEqual(event.start_at, at(10, 9))
        self.assertEqual(Reservation.objects.get(event=event).start_at, at(10, 9))

    def test_difference_rule(self):
        event = self.book_event(facilities=[])  # 担当者は editor（予定は削除できる）
        self.change_event(event, operator=self.editor2, facility_ids=[self.limited.pk])
        # 件名の変更と、自分が予約できる施設を足すことはできる
        self.change_event(event, title="件名の変更")
        self.change_event(event, facility_ids=[self.limited.pk, self.room.pk])
        self.assertEqual(self.booked(event), ["応接室", "第1会議室"])
        for changes in (
            {"start_at": at(12, 9), "end_at": at(12, 10)},
            {"facility_ids": [self.room.pk]},
        ):
            with self.subTest(changes=changes), self.assertRaises(services.FacilityLockedError):
                self.change_event(event, **changes)
        with self.assertRaises(services.FacilityLockedError):
            schedule_services.delete_event(event.pk, operator=self.editor)
        self.change_event(event, facility_ids=[self.limited.pk])  # 自分の分は外せる
        schedule_services.delete_event(event.pk, operator=self.superuser)
        self.assertFalse(Reservation.objects.exists())

    def test_series_delete_is_refused_if_any_reservation_is_locked(self):
        events = schedule_services.create_event_series(
            operator=self.editor,
            periods=[(at(10, 9), at(10, 10)), (at(17, 9), at(17, 10))],
            calendar=self.calendar,
            title="定例",
        )
        self.change_event(
            events[1], operator=self.editor2, facility_ids=[self.limited.pk]
        )
        with self.assertRaises(services.FacilityLockedError):
            schedule_services.delete_events_from(events[0].pk, operator=self.editor)
        self.assertEqual(Event.objects.count(), 2)

    def test_series_update_moves_each_reservation_or_nothing(self):
        events = schedule_services.create_event_series(
            operator=self.editor,
            periods=[(at(10, 9), at(10, 10)), (at(17, 9), at(17, 10))],
            calendar=self.calendar,
            title="定例",
        )
        for event, facility in zip(events, (self.room, self.car)):
            self.change_event(event, facility_ids=[facility.pk])
        blocker = self.reserve(self.car, start=at(17, 13), end=at(17, 14))

        def update_all():
            base = Event.objects.get(pk=events[0].pk)
            values = {
                "calendar": base.calendar,
                "title": base.title,
                "start_at": at(10, 13),
                "end_at": at(10, 14),
                "is_all_day": False,
                "place": "",
                "memo": "",
                "deal": None,
                "participants": [],
                "persons": [],
            }
            opened = {"values": values, "expected_updated_at": base.updated_at}
            plan = schedule_services.plan_series_update(self.editor, base, **opened)
            schedule_services.update_events_from(
                base.pk, operator=self.editor, expected_token=plan.token, **opened
            )

        def starts():
            rows = Reservation.objects.filter(event__isnull=False).order_by("start_at")
            return [(r.facility.name, r.start_at) for r in rows]

        with self.assertRaisesMessage(ValidationError, "が予約しています"):
            update_all()
        self.assertEqual(starts(), [("第1会議室", at(10, 9)), ("社用車", at(17, 9))])
        blocker.delete()
        update_all()
        self.assertEqual(starts(), [("第1会議室", at(10, 13)), ("社用車", at(17, 13))])

    def test_message_hides_title_of_an_invisible_event(self):
        private = self.make_calendar(
            "非公開", self.make_acl("非公開ACL", admins=[self.superuser])
        )
        self.book_event(operator=self.superuser, calendar=private, title="秘密の件名")
        with self.assertRaises(ValidationError) as caught:
            self.reserve()
        message = " ".join(caught.exception.messages)
        self.assertIn("その時間は予約済みです（s_superさん）", message)
        self.assertNotIn("秘密の件名", message)

    def test_retire_and_owner_migration(self):
        reservation = self.reserve()
        retire_user(self.editor, self.editor2)
        reservation.refresh_from_db()
        self.assertEqual(reservation.owner, self.editor2)

        User.objects.filter(pk=self.editor2.pk).update(is_active=False)
        self.assertEqual(get_problematic_owner_counts()["reservation"], 1)
        items = list_problematic_owner_items(self.superuser, kind_filter="reservation")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].detail_url, furl("reservation_detail", reservation))
        execute_bulk_reassign(
            operator=self.superuser,
            tokens=[f"reservation:{reservation.pk}"],
            new_owner=self.admin_user,
        )
        reservation.refresh_from_db()
        self.assertEqual(reservation.owner, self.admin_user)


class ReservationScreenTests(FacilitySetupMixin, EventViewTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.editor)

    def form_data(self, **kwargs):
        data = {
            "facility": str(self.room.pk),
            "title": "面談",
            "start_date": "2027-01-10",
            "start_time": "09:00",
            "end_date": "2027-01-10",
            "end_time": "10:00",
        }
        data.update(kwargs)
        return data

    def test_boards_show_reservations_and_hide_titles(self):
        private = self.make_calendar(
            "非公開", self.make_acl("非公開ACL", admins=[self.superuser])
        )
        self.book_event(operator=self.superuser, calendar=private, title="秘密の件名")
        self.reserve(self.car, title="車の予約")
        for name in ("reservation_week", "reservation_month", "reservation_day"):
            with self.subTest(board=name):
                response = self.client.get(furl(name), {"date": "2027-01-10"})
                self.assertContains(response, "車の予約（s_editor）")
                self.assertContains(response, "予約済み（s_super）")
                self.assertNotContains(response, "秘密の件名")
                self.assertContains(response, "新規予約")
        reservation = Reservation.objects.get(event__isnull=False)
        for name in ("reservation_detail", "reservation_fragment"):
            response = self.client.get(furl(name, reservation))
            self.assertContains(response, "予約済み")
            self.assertNotContains(response, "秘密の件名")

        self.client.force_login(self.outsider)
        response = self.client.get(furl("reservation_week"), {"date": "2027-01-10"})
        self.assertNotContains(response, "第1会議室")
        self.assertNotContains(response, "js-open-window")
        self.assertContains(response, 'data-quick-url=""')
        self.assertEqual(self.client.get(furl("reservation_detail", reservation)).status_code, 404)

    def test_hidden_facility_list_is_not_on_the_board(self):
        from facilities.models import FacilityListPreference

        FacilityListPreference.objects.create(
            user=self.editor, facility_list=self.facility_list, is_hidden=True
        )
        response = self.client.get(furl("reservation_week"), {"date": "2027-01-10"})
        # サイドバーには、戻せるようにチェックを外した状態で出る。表には出さない
        self.assertEqual(
            [row["facility"].name for row in response.context["rows"]], ["応接室"]
        )

    def test_create_update_delete(self):
        response = self.client.get(
            furl("reservation_create"), {"date": "2027-01-10", "facility": str(self.room.pk)}
        )
        self.assertContains(response, "予約の登録")
        response = self.client.post(furl("reservation_create"), self.form_data(), **WINDOW)
        self.assertEqual(response.json(), {"ok": True})
        reservation = Reservation.objects.get()

        response = self.client.post(furl("reservation_create"), self.form_data(), **WINDOW)
        self.assertContains(response, "が予約しています")
        self.assertEqual(Reservation.objects.count(), 1)

        response = self.client.post(
            furl("reservation_update", reservation), self.form_data(end_time="11:00"), **WINDOW
        )
        self.assertTrue(response.json()["ok"])
        self.assertIn(furl("reservation_fragment", reservation), response.json()["fragment_url"])

        menu = self.client.get(furl("reservation_menu", reservation)).json()["items"]
        self.assertEqual([item["label"] for item in menu], ["詳細", "編集", "削除"])

        response = self.client.post(furl("reservation_delete", reservation), **WINDOW)
        self.assertEqual(response.json(), {"ok": True})
        self.assertFalse(Reservation.objects.exists())
        board_page = self.client.get(furl("reservation_week"))
        self.assertContains(board_page, "予約「面談」を削除しました。")
        self.assertNotContains(board_page, "取り消し")

    def test_quick_create_and_full_form(self):
        response = self.client.get(
            furl("reservation_quick_create"), {"date": "2027-01-10", "facility": str(self.room.pk)}
        )
        self.assertContains(response, "js-quick-form")
        response = self.client.post(
            furl("reservation_create"), self.form_data(title="引き継ぎ", from_quick="1"), **WINDOW
        )
        self.assertContains(response, 'value="引き継ぎ"')
        self.assertFalse(Reservation.objects.exists())
        response = self.client.post(furl("reservation_quick_create"), self.form_data())
        self.assertEqual(response.json(), {"ok": True})

    def test_viewer_cannot_change(self):
        reservation = self.reserve()
        self.client.force_login(self.viewer)
        menu = self.client.get(furl("reservation_menu", reservation)).json()["items"]
        self.assertEqual([item["label"] for item in menu], ["詳細"])
        for name in ("reservation_update", "reservation_delete", "reservation_change_owner"):
            with self.subTest(name=name):
                response = self.client.post(furl(name, reservation), self.form_data())
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(furl("reservation_create")).status_code, 403)

    def test_change_owner_screen(self):
        reservation = self.reserve()
        response = self.client.post(
            furl("reservation_change_owner", reservation),
            {"new_owner": self.editor2.pk},
            follow=True,
            **WINDOW,
        )
        self.assertContains(response, "予約者を変えました。")

    def test_facility_screens(self):
        response = self.client.get(furl("facility_list"))
        self.assertContains(response, "第1会議室")
        self.assertNotContains(response, "新規施設")
        self.assertEqual(self.client.get(furl("facility_create")).status_code, 403)

        self.client.force_login(self.admin_user)
        self.assertContains(self.client.get(furl("facility_list")), "新規施設")
        data = {"facility_list": str(self.facility_list.pk), "name": "第3会議室", "is_active": "on"}
        response = self.client.post(furl("facility_create"), data, **WINDOW)
        self.assertEqual(response.json(), {"ok": True})
        facility = Facility.objects.get(name="第3会議室")
        self.assertContains(self.client.get(furl("facility_detail", facility), **WINDOW), "第3会議室")

        # 付け替えは、確認してから
        data["facility_list"] = str(self.limited_list.pk)
        response = self.client.post(furl("facility_update", facility), data)
        self.assertContains(response, "この施設を見られなくなる人")
        facility.refresh_from_db()
        self.assertEqual(facility.facility_list, self.facility_list)
        data["confirm_list_change"] = str(self.limited_list.pk)
        self.client.post(furl("facility_update", facility), data)
        facility.refresh_from_db()
        self.assertEqual(facility.facility_list, self.limited_list)
        self.assertTrue(ActionLog.objects.filter(action="facility_list_changed").exists())

        self.client.post(furl("facility_delete", facility))
        self.assertFalse(Facility.objects.filter(pk=facility.pk).exists())

    def test_top_menu_link(self):
        response = self.client.get(furl("facility_list"))
        self.assertContains(response, f'href="{furl("reservation_week")}"')
        no_facility = self.make_user("s_nofacility")
        no_facility.groups.clear()
        no_facility.user_permissions.add(Permission.objects.get(codename="view_event"))
        self.client.force_login(no_facility)
        response = self.client.get(url("event_list"))
        self.assertNotContains(response, furl("reservation_week"))
        self.assertEqual(self.client.get(furl("reservation_week")).status_code, 403)

    def test_event_form_and_detail(self):
        response = self.client.get(url("event_create"))
        self.assertContains(response, 'name="facilities"')
        self.assertNotContains(response, 'data-name="応接室"')

        response = self.client.post(
            url("event_create"), self.post_data(facilities=[str(self.room.pk)])
        )
        self.assertEqual(response.status_code, 302)
        event = Event.objects.get()
        self.assertEqual(self.booked(event), ["第1会議室"])
        self.assertContains(self.client.get(url("event_detail", event)), "第1会議室")

        response = self.client.post(
            url("event_create"), self.post_data(facilities=[str(self.room.pk)])
        )
        self.assertContains(response, "が予約しています")
        self.assertEqual(Event.objects.count(), 1)

        # 複製は、予約を引き継がない
        response = self.client.get(url("event_duplicate", event))
        self.assertEqual(response.context["form"].initial.get("facilities") or [], [])

        listed = self.client.get(url("event_list"), {"facility": str(self.car.pk)})
        self.assertEqual(list(listed.context["events"]), [])
        listed = self.client.get(url("event_list"), {"facility": str(self.room.pk)})
        self.assertEqual(list(listed.context["events"]), [event])

    def test_repeat_keeps_the_selection_and_books_it(self):
        data = self.post_data(
            facilities=[str(self.room.pk)],
            repeat_type="week",
            repeat_interval="1",
            repeat_until="2027-01-17",
        )
        confirm = self.client.post(url("event_create"), data)
        self.assertContains(confirm, "2件")
        self.assertIn(("facilities", str(self.room.pk)), confirm.context["hidden_values"])

        # 「入力に戻る」と、選んだ施設は残っている
        back = self.client.post(url("event_create"), {**data, "return_to_form": "1"})
        self.assertEqual(
            [f.name for f, checked in back.context["form"].facility_choices() if checked],
            ["第1会議室"],
        )

        response = self.client.post(url("event_create"), {**data, "confirm_repeat": "2"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual([self.booked(e) for e in Event.objects.all()], [["第1会議室"]] * 2)

    def test_delete_confirmation_names_the_reserved_facilities(self):
        event = self.book_event(facilities=[self.room, self.car])
        response = self.client.get(url("event_detail", event))
        self.assertContains(response, "この予定の施設の予約（社用車、第1会議室）も削除されます。")

        plain = self.book_event(facilities=[], title="予約なし")
        response = self.client.get(url("event_detail", plain))
        self.assertNotContains(response, "の予約（")

    def test_delete_confirmation_of_a_series(self):
        events = schedule_services.create_event_series(
            operator=self.editor,
            periods=[(at(10, 9), at(10, 10)), (at(17, 9), at(17, 10))],
            calendar=self.calendar,
            title="定例",
        )
        self.change_event(events[1], facility_ids=[self.car.pk])
        response = self.client.get(url("event_detail", events[0]))
        # この予定には予約がなく、まとめて削除する範囲にだけある
        self.assertEqual(response.context["reserved_facility_names"], [])
        self.assertEqual(response.context["series"]["reserved_facility_names"], ["社用車"])
        self.assertContains(response, "施設の予約（社用車）も削除されます。", count=1)

    def test_event_name_on_a_reservation_is_a_link(self):
        event = self.book_event(title="来客対応")
        reservation = Reservation.objects.get(event=event)
        response = self.client.get(furl("reservation_detail", reservation))
        self.assertContains(response, f'href="{url("event_detail", event)}?back_stack=')
        self.assertContains(response, ">来客対応</a>")
        # ウインドウでは、同じウインドウに予定の詳細を出すための取得先を持つ
        response = self.client.get(furl("reservation_fragment", reservation), **WINDOW)
        self.assertContains(response, "js-event-window-link")
        self.assertContains(response, f'data-window-url="{url("event_fragment", event)}')
        # 予約表の画面は、ウインドウの中で予定を編集できるように、欄の動きを読み込む
        board_page = self.client.get(furl("reservation_week"), {"date": "2027-01-10"})
        self.assertContains(board_page, "window.initEventPickers = init;", count=1)

        private = self.make_calendar(
            "非公開", self.make_acl("非公開ACL", admins=[self.superuser])
        )
        secret = self.book_event(
            operator=self.superuser, calendar=private, title="秘密の件名", facilities=[self.car]
        )
        response = self.client.get(
            furl("reservation_detail", Reservation.objects.get(event=secret))
        )
        self.assertNotContains(response, "app-text-link")
        self.assertNotContains(response, url("event_detail", secret))
        self.assertNotContains(response, url("event_fragment", secret))
        self.assertNotContains(response, "秘密の件名")

    def test_week_bars_show_the_end_time(self):
        self.reserve(title="打合せ", start=at(11, 13), end=at(11, 14, 30))
        self.reserve(self.car, title="出張", start=at(9, 8), end=at(11, 18))
        self.reserve(self.limited, owner=self.editor2, title="棚卸し", start=at(12, 22), end=at(13, 0))
        response = self.client.get(furl("reservation_week"), {"date": "2027-01-10"})
        parts = sorted(
            band.range_parts
            for row in response.context["rows"]
            for band in row["bands"]
        )
        self.assertEqual(
            parts,
            sorted([["13:00〜", "14:30"], ["〜1/11 18:00"], ["22:00〜", "24:00"]]),
        )
        self.assertContains(response, "<span>13:00〜</span><span>14:30</span>")
        # 週の始まりをまたぐ前の週には、開始と、日付を付けた終了が出る
        response = self.client.get(furl("reservation_week"), {"date": "2027-01-09"})
        self.assertContains(response, "<span>8:00〜</span><span>1/11 18:00</span>")

    def test_event_with_locked_facility(self):
        event = self.book_event(facilities=[self.limited], operator=self.editor2)
        response = self.client.get(url("event_detail", event))
        self.assertContains(response, "日時の変更・削除はできません")
        self.assertNotContains(response, 'data-target="eventDeleteModal"')

        response = self.client.get(url("event_update", event))
        self.assertTrue(response.context["form"].fields["start_date"].disabled)
        response = self.client.post(url("event_update", event), self.post_data(title="件名だけ"))
        self.assertEqual(response.status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.title, "件名だけ")
        self.assertEqual(self.booked(event), ["応接室"])

        self.client.post(url("event_delete", event))
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())


class RecurringReservationTests(FacilitySetupMixin, EventViewTestBase):
    """繰り返しの予定の施設予約（§7。段階5b）。1/10・17・24 の毎週の予定。"""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.editor)

    def series_data(self, **kwargs):
        data = self.post_data(
            facilities=[str(self.room.pk)],
            repeat_type="week",
            repeat_interval="1",
            repeat_until="2027-01-24",
        )
        data.update(kwargs)
        return data

    def make_series(self, facilities=()):
        return schedule_services.create_event_series(
            operator=self.editor,
            periods=[(at(day, 9), at(day, 10)) for day in (10, 17, 24)],
            calendar=self.calendar,
            title="定例",
            participants=[self.editor],
            facility_ids=[f.pk for f in facilities],
        )

    def lock_third(self, event):
        """editor が外せない施設の予約を、editor2 が足す。"""
        self.change_event(
            event,
            operator=self.editor2,
            participants=[self.editor],
            facility_ids=[self.room.pk, self.limited.pk],
        )

    def edit_data(self, event, **kwargs):
        event.refresh_from_db()
        day = timezone.localtime(event.start_at).date().isoformat()
        facilities = Reservation.objects.filter(event=event, facility__in=[self.room, self.car])
        data = self.post_data(
            title=event.title,
            start_date=day,
            end_date=day,
            facilities=[str(r.facility_id) for r in facilities],
            scope="from_here",
            base_updated_at=event.updated_at.isoformat(),
        )
        data.update(kwargs)
        return data

    def open_confirm(self, event, data):
        return self.client.post(url("event_update", event), data, **WINDOW)

    def confirm_and_save(self, event, data):
        confirm = self.open_confirm(event, data)
        response = self.client.post(
            url("event_update", event),
            {**data, "confirm_series": confirm.context["series_token"]},
            **WINDOW,
        )
        return confirm, response

    def reserved(self, events):
        return [self.booked(event) for event in events]

    def starts(self):
        rows = Reservation.objects.filter(event__isnull=False).order_by("start_at")
        return [r.start_at for r in rows]

    def test_every_occurrence_is_booked(self):
        data = self.series_data(facilities=[str(self.room.pk), str(self.car.pk)])
        confirm = self.client.post(url("event_create"), data)
        self.assertContains(confirm, "全部の回を予約します")
        self.assertNotContains(confirm, "空いていない回")
        self.assertFalse(Reservation.objects.exists())
        self.client.post(url("event_create"), {**data, "confirm_repeat": "3"})
        events = list(Event.objects.order_by("start_at"))
        self.assertEqual(self.reserved(events), [["社用車", "第1会議室"]] * 3)
        log = ActionLog.objects.get(action="event_series_created")
        self.assertEqual(len(log.data["facility_ids"]), 2)

    def test_busy_dates_are_listed_and_nothing_is_saved(self):
        self.reserve(title="来客", start=at(17, 9, 30), end=at(17, 11))
        private = self.make_calendar(
            "非公開", self.make_acl("非公開ACL", admins=[self.superuser])
        )
        schedule_services.create_event(
            operator=self.superuser,
            calendar=private,
            title="秘密の件名",
            start_at=at(24, 8),
            end_at=at(24, 12),
            facility_ids=[self.room.pk],
        )
        data = self.series_data()
        confirm = self.client.post(url("event_create"), data, **WINDOW)
        self.assertContains(confirm, "重なり（2件）")
        self.assertContains(confirm, "来客（s_editor）")
        self.assertContains(confirm, "予約済み（s_super）")
        self.assertNotContains(confirm, "秘密の件名")
        self.assertContains(confirm, 'disabled title="施設が空いていない回があります"')
        # 確認のボタンを押せなくても、直接送れば同じ確認が出て、1件も保存しない
        response = self.client.post(url("event_create"), {**data, "confirm_repeat": "3"})
        self.assertContains(response, "重なり（2件）")
        self.assertFalse(Event.objects.filter(title="訪問").exists())
        self.assertEqual(Reservation.objects.count(), 2)

    def test_occurrences_overlapping_each_other_are_refused(self):
        with self.assertRaises(services.ReservationConflictError) as caught:
            schedule_services.create_event_series(
                operator=self.editor,
                periods=[(at(10, 22), at(12, 2)), (at(11, 22), at(13, 2))],
                calendar=self.calendar,
                title="夜間",
                facility_ids=[self.room.pk],
            )
        self.assertIn("この繰り返しの1/10（日）の回と重なります", caught.exception.messages[0])
        self.assertFalse(Event.objects.exists())
        self.assertFalse(Reservation.objects.exists())

    def test_only_reservable_facilities_are_accepted(self):
        with self.assertRaisesMessage(ValidationError, services.NOT_RESERVABLE_MESSAGE):
            self.make_series([self.limited])
        self.assertFalse(Event.objects.exists())
        response = self.client.post(
            url("event_create"), self.series_data(facilities=[str(self.limited.pk)])
        )
        self.assertContains(response, "この施設は予約できません。")

    def test_change_of_facilities_reaches_this_and_later(self):
        events = self.make_series([self.room])
        self.lock_third(events[2])
        data = self.edit_data(events[1], facilities=[str(self.car.pk)])
        confirm, response = self.confirm_and_save(events[1], data)
        self.assertContains(confirm, "2件を作り、2件を削除します")
        self.assertContains(confirm, "各回にそのまま残ります")
        item = confirm.context["items"][0]
        self.assertFalse(item["varies"])
        self.assertEqual((item["before"][0]["value"], item["after"]), ("第1会議室", "社用車"))
        self.assertTrue(response.json()["ok"])
        # 前の回は変えない。外せない施設の予約は残る
        self.assertEqual(
            self.reserved(events), [["第1会議室"], ["社用車"], ["応接室", "社用車"]]
        )

    def test_confirm_shows_facilities_that_differ_between_occurrences(self):
        events = self.make_series([self.room])
        self.change_event(events[2], participants=[self.editor], facility_ids=[self.car.pk])
        data = self.edit_data(
            events[0], facilities=[str(self.room.pk), str(self.car.pk)]
        )
        confirm = self.open_confirm(events[0], data)
        self.assertContains(confirm, "変更前（回によって違います）")
        item = confirm.context["items"][0]
        self.assertEqual(item["after"], "社用車、第1会議室")
        self.assertEqual(
            [(g["value"], g["days"]) for g in item["before"]],
            [("第1会議室", "1/10（日）、1/17（日）"), ("社用車", "1/24（日）")],
        )

    def test_busy_list_writes_each_date_once(self):
        self.reserve(title="来客", start=at(17, 9, 30), end=at(17, 11))
        self.reserve(self.car, title="点検", start=at(17, 9, 30), end=at(17, 11))
        data = self.series_data(facilities=[str(self.room.pk), str(self.car.pk)])
        confirm = self.client.post(url("event_create"), data, **WINDOW)
        self.assertContains(confirm, "重なり（2件）")
        self.assertContains(confirm, "2027-01-17", count=1)
        self.assertContains(confirm, "第1会議室：来客（s_editor）")
        self.assertContains(confirm, "社用車：点検（s_editor）")
        self.assertContains(confirm, "09:30 〜 11:00", count=1)
        self.assertContains(confirm, "上と同じ時間", count=1)

    def test_change_of_time_lists_busy_dates(self):
        events = self.make_series([self.room])
        self.reserve(title="先約1", start=at(17, 13), end=at(17, 14))
        self.reserve(title="先約2", start=at(24, 13), end=at(24, 14))
        data = self.edit_data(events[0], start_time="13:00", end_time="14:00")
        confirm, response = self.confirm_and_save(events[0], data)
        for page in (confirm, response):
            self.assertContains(page, "重なり（2件）")
            self.assertContains(page, "先約2（s_editor）")
            self.assertContains(page, "disabled title=")
        self.assertEqual(self.starts(), [at(day, 9) for day in (10, 17, 24)])

        data = self.edit_data(events[0], start_time="15:00", end_time="16:00")
        confirm, response = self.confirm_and_save(events[0], data)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(self.starts(), [at(day, 15) for day in (10, 17, 24)])

    def test_change_of_time_stops_at_a_locked_reservation(self):
        events = self.make_series([self.room])
        self.lock_third(events[2])
        data = self.edit_data(events[0], start_time="15:00", end_time="16:00")
        response = self.open_confirm(events[0], data)
        self.assertContains(response, services.LOCKED_MESSAGE)
        self.assertContains(response, "1/24（日）の回")
        self.assertNotIn("series_token", response.context)
        self.assertEqual({timezone.localtime(s).hour for s in self.starts()}, {9})

    def test_one_occurrence_and_delete_from_here(self):
        events = self.make_series([self.room])
        self.change_event(events[1], participants=[self.editor], facility_ids=[self.car.pk])
        self.assertEqual(self.reserved(events), [["第1会議室"], ["社用車"], ["第1会議室"]])
        schedule_services.delete_events_from(events[1].pk, operator=self.editor)
        self.assertEqual(
            [(r.event_id, r.facility.name) for r in Reservation.objects.all()],
            [(events[0].pk, "第1会議室")],
        )


class ReservationAdminTests(FacilitySetupMixin, ScheduleTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.superuser)

    def admin_url(self, name, *args):
        return reverse(f"admin:{name}", args=args)

    def test_event_reservations_are_read_only(self):
        event = self.book_event()
        reservation = Reservation.objects.get(event=event)
        page = self.client.get(
            self.admin_url("facilities_reservation_change", reservation.pk)
        )
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context["has_change_permission"])
        response = self.client.post(
            self.admin_url("facilities_reservation_delete", reservation.pk), {"post": "yes"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Reservation.objects.filter(pk=reservation.pk).exists())

    def test_superuser_can_delete_an_event_with_reservations(self):
        event = self.book_event()
        response = self.client.post(
            self.admin_url("schedules_event_delete", event.pk), {"post": "yes"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Event.objects.exists())
        self.assertFalse(Reservation.objects.exists())

    def test_admin_change_checks_overlap(self):
        reservation = self.reserve()
        self.reserve(start=at(11, 9), end=at(11, 10))
        response = self.client.post(
            self.admin_url("facilities_reservation_change", reservation.pk),
            {
                "facility": str(self.room.pk),
                "title": "移動",
                "start_at_0": "2027-01-11",
                "start_at_1": "09:00:00",
                "end_at_0": "2027-01-11",
                "end_at_1": "10:00:00",
            },
            follow=True,
        )
        self.assertContains(response, "が予約しています")
        reservation.refresh_from_db()
        self.assertEqual(reservation.start_at, at(10, 9))


class ConcurrentReservationTests(TransactionTestCase):
    """同時に操作しても二重予約にならないこと（PostgreSQL の行ロックで確かめる）。"""

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("行ロックの確認は PostgreSQL で行う")
        self.admin_user = User.objects.create_superuser(username="c_admin", email="", password="x")
        self.editor = User.objects.create_user(username="c_editor", password="x")
        self.editor.user_permissions.set(
            Permission.objects.filter(
                codename__in=["view_event", "change_event", "view_facility", "add_reservation"]
            )
        )
        acl = ScheduleTestBase.make_acl("同時ACL", admins=[self.admin_user], editors=[self.editor])
        limited = ScheduleTestBase.make_acl("限定ACL", admins=[self.admin_user], viewers=[self.editor])
        self.calendar = ScheduleTestBase.make_calendar("同時カレンダー", acl)
        self.room = Facility.objects.create(
            facility_list=get_or_create_test_facility_list(
                name="同時の施設", created_by=self.admin_user, access_list=acl
            ),
            name="部屋",
        )
        self.limited_room = Facility.objects.create(
            facility_list=get_or_create_test_facility_list(
                name="限定の施設", created_by=self.admin_user, access_list=limited
            ),
            name="限定の部屋",
        )

    def race(self, first, second):
        """first を transaction の中で実行し、確定する前に second を始める。

        second が first の確定を待っていたかと、second の例外を返す。
        """
        first_done = threading.Event()
        second_done = threading.Event()
        errors = []
        result = {}

        def run_first():
            try:
                with transaction.atomic():
                    first()
                    first_done.set()
                    result["waited"] = not second_done.wait(1.5)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                first_done.set()
            finally:
                connection.close()

        def run_second():
            try:
                first_done.wait(10)
                second()
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                second_done.set()
                connection.close()

        threads = [threading.Thread(target=run_first), threading.Thread(target=run_second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        return result.get("waited"), result.get("error")

    def reserve(self, title):
        return services.create_reservation(
            operator=self.admin_user,
            facility_id=self.room.pk,
            title=title,
            start_at=at(10, 9),
            end_at=at(10, 10),
        )

    def book_event(self, facilities):
        return schedule_services.create_event(
            operator=self.admin_user,
            calendar=self.calendar,
            title="予定",
            start_at=at(10, 9),
            end_at=at(10, 10),
            facility_ids=[f.pk for f in facilities],
        )

    def book_series(self, facilities, *, hour=9):
        return schedule_services.create_event_series(
            operator=self.admin_user,
            calendar=self.calendar,
            title="定例",
            periods=[(at(day, hour), at(day, hour + 1)) for day in (3, 10, 17)],
            facility_ids=[f.pk for f in facilities],
        )

    def test_series_then_single_reservation(self):
        waited, error = self.race(
            lambda: self.book_series([self.room]), lambda: self.reserve("後")
        )
        self.assertTrue(waited)
        self.assertIsInstance(error, ValidationError)
        self.assertEqual(Reservation.objects.count(), 3)

    def test_single_reservation_then_series(self):
        waited, error = self.race(
            lambda: self.reserve("先"), lambda: self.book_series([self.room])
        )
        self.assertTrue(waited)
        self.assertIsInstance(error, services.ReservationConflictError)
        self.assertFalse(Event.objects.exists())
        self.assertEqual(Reservation.objects.count(), 1)

    def test_two_series_with_facilities_in_reverse_order(self):
        waited, error = self.race(
            lambda: self.book_series([self.room, self.limited_room]),
            lambda: self.book_series([self.limited_room, self.room]),
        )
        self.assertTrue(waited)
        self.assertIsInstance(error, services.ReservationConflictError)
        self.assertEqual(Event.objects.count(), 3)
        self.assertEqual(Reservation.objects.count(), 6)

    def test_single_reservation_then_series_time_change(self):
        events = self.book_series([self.room], hour=13)
        values = {
            "calendar": self.calendar,
            "title": "定例",
            "start_at": at(3, 9),
            "end_at": at(3, 10),
            "is_all_day": False,
            "place": "",
            "memo": "",
            "deal": None,
            "participants": [],
            "persons": [],
        }

        def move():
            base = Event.objects.get(pk=events[0].pk)
            opened = {"values": values, "expected_updated_at": base.updated_at}
            plan = schedule_services.plan_series_update(self.admin_user, base, **opened)
            schedule_services.update_events_from(
                base.pk, operator=self.admin_user, expected_token=plan.token, **opened
            )

        waited, error = self.race(lambda: self.reserve("先"), move)
        self.assertTrue(waited)
        self.assertIsInstance(error, services.ReservationConflictError)
        self.assertEqual(
            [r.start_at for r in Reservation.objects.filter(event__isnull=False).order_by("start_at")],
            [at(day, 13) for day in (3, 10, 17)],
        )

    def test_two_reservations(self):
        waited, error = self.race(lambda: self.reserve("先"), lambda: self.reserve("後"))
        self.assertTrue(waited)
        self.assertIsInstance(error, ValidationError)
        self.assertEqual(list(Reservation.objects.values_list("title", flat=True)), ["先"])

    def test_event_and_single_reservation(self):
        waited, error = self.race(
            lambda: self.book_event([self.room]), lambda: self.reserve("後")
        )
        self.assertTrue(waited)
        self.assertIsInstance(error, ValidationError)
        self.assertEqual(Reservation.objects.count(), 1)

    def test_two_events_with_facilities_in_reverse_order(self):
        waited, error = self.race(
            lambda: self.book_event([self.room, self.limited_room]),
            lambda: self.book_event([self.limited_room, self.room]),
        )
        self.assertTrue(waited)
        self.assertIsInstance(error, ValidationError)
        self.assertEqual(Event.objects.count(), 1)
        self.assertEqual(Reservation.objects.count(), 2)

    def test_facility_added_while_the_time_is_being_changed(self):
        event = self.book_event([])
        values = {
            "calendar": self.calendar,
            "title": "予定",
            "is_all_day": False,
            "place": "",
            "memo": "",
            "deal": None,
            "participants": [],
            "persons": [],
        }
        waited, error = self.race(
            lambda: schedule_services.update_event(
                event.pk,
                operator=self.admin_user,
                start_at=at(10, 9),
                end_at=at(10, 10),
                facility_ids=[self.limited_room.pk],
                **values,
            ),
            lambda: schedule_services.update_event(
                event.pk, operator=self.editor, start_at=at(11, 9), end_at=at(11, 10), **values
            ),
        )
        self.assertTrue(waited)
        self.assertIsInstance(error, services.FacilityLockedError)
        self.assertEqual(Reservation.objects.get().start_at, at(10, 9))
