"""予定（段階2a）の権限・サービス・フォーム（仕様書 §5・§6・§16）。"""

import datetime

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from actionlogs.models import ActionLog
from permissions.test_helpers import create_restricted_deal_list, create_test_deal
from schedules import services
from schedules.forms import EventForm, to_form_period, to_period
from schedules.models import Event, EventPerson, EventUser
from schedules.permissions import (
    can_change_event_owner,
    can_create_event,
    can_delete_event,
    can_edit_event,
    can_view_event,
    can_view_event_deal,
    visible_events_for,
)
from schedules.tests.base import ScheduleTestBase, at


class EventPermissionTests(ScheduleTestBase):
    def _matrix(self, event, user):
        return (
            can_view_event(user, event),
            can_edit_event(user, event),
            can_delete_event(user, event),
        )

    def test_matrix_by_access_level(self):
        event = self.make_event()
        expected = {
            "admin_user": (True, True, True),
            "editor": (True, True, True),  # 担当者
            "editor2": (True, True, False),
            "viewer": (True, False, False),
            "outsider": (False, False, False),
            "roleless": (False, False, False),
            "superuser": (True, True, True),
        }
        for name, result in expected.items():
            with self.subTest(user=name):
                user = getattr(self, name)
                self.assertEqual(self._matrix(event, user), result)
                self.assertEqual(
                    visible_events_for(user).filter(pk=event.pk).exists(), result[0]
                )

    def test_participant_outside_acl_can_only_view(self):
        event = self.make_event(participants=[self.outsider])
        self.assertEqual(self._matrix(event, self.outsider), (True, False, False))
        self.assertFalse(can_change_event_owner(self.outsider, event))
        self.assertEqual(list(visible_events_for(self.outsider)), [event])

    def test_participant_without_function_permission_sees_nothing(self):
        roleless = self.make_user("s_roleless2", role=None)
        event = self.make_event(participants=[roleless])
        self.assertFalse(can_view_event(roleless, event))
        self.assertEqual(list(visible_events_for(roleless)), [])

    def test_viewer_owner_cannot_edit_or_delete(self):
        event = self.make_event(owner=self.viewer)
        self.assertEqual(self._matrix(event, self.viewer), (True, False, False))

    def test_creator_only_calendar(self):
        calendar = self.make_calendar("担当者だけ", self.acl, edit_scope="creator_only")
        event = self.make_event(calendar=calendar)
        self.assertTrue(can_edit_event(self.editor, event))
        self.assertFalse(can_edit_event(self.editor2, event))
        self.assertTrue(can_edit_event(self.admin_user, event))
        self.assertTrue(can_view_event(self.editor2, event))

    def test_can_create_needs_an_editable_calendar(self):
        self.assertTrue(can_create_event(self.editor))
        self.assertFalse(can_create_event(self.viewer))
        self.assertFalse(can_create_event(self.outsider))
        self.assertFalse(can_create_event(self.roleless))


class CreateEventTests(ScheduleTestBase):
    def _create(self, operator=None, **kwargs):
        values = {
            "calendar": self.calendar,
            "title": "訪問",
            "start_at": at(10, 13),
            "end_at": at(10, 14),
        }
        values.update(kwargs)
        return services.create_event(operator=operator or self.editor, **values)

    def test_creator_becomes_owner_and_log_is_written(self):
        person = self.make_person("山田 太郎")
        event = self._create(participants=[self.editor, self.outsider], persons=[person])
        self.assertEqual(event.owner, self.editor)
        self.assertEqual(event.created_by, self.editor)
        self.assertEqual(
            set(event.event_users.values_list("user_id", flat=True)),
            {self.editor.pk, self.outsider.pk},
        )
        self.assertEqual(list(event.event_persons.values_list("person_id", flat=True)), [person.pk])
        log = ActionLog.objects.get(action="event_created", object_id=str(event.pk))
        self.assertEqual(log.data["participant_count"], 2)
        self.assertEqual(log.data["person_count"], 1)

    def test_viewer_and_outsider_cannot_create(self):
        for user in (self.viewer, self.outsider, self.roleless):
            with self.subTest(user=user.username), self.assertRaises(PermissionDenied):
                self._create(operator=user)
        self.assertFalse(Event.objects.exists())

    def test_disabled_calendar_rejects_new_events(self):
        calendar = self.make_calendar("停止中", self.acl, is_disabled=True)
        with self.assertRaises(PermissionDenied):
            self._create(calendar=calendar)

    def test_end_must_be_after_start(self):
        with self.assertRaises(ValidationError):
            self._create(end_at=at(10, 13))
        self.assertFalse(Event.objects.exists())

    def test_all_day_event_must_be_at_midnight(self):
        with self.assertRaises(ValidationError):
            self._create(is_all_day=True)
        event = self._create(is_all_day=True, start_at=at(10), end_at=at(11))
        self.assertTrue(event.is_all_day)

    def test_database_rejects_end_before_start(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_event(start_at=at(10, 10), end_at=at(10, 9))

    def test_invisible_person_and_deal_cannot_be_attached(self):
        hidden = self.make_hidden_person("秘密 花子")
        with self.assertRaises(ValidationError):
            self._create(persons=[hidden])
        deal_list = create_restricted_deal_list(self.superuser, name="秘密の案件リスト")
        deal = create_test_deal(name="秘密案件", owner=self.superuser, deal_list=deal_list)
        with self.assertRaises(ValidationError):
            self._create(deal=deal)
        self.assertFalse(Event.objects.exists())

    def test_archived_deal_and_inactive_participant_are_rejected(self):
        deal = create_test_deal(name="終わった案件", owner=self.editor, is_archived=True)
        with self.assertRaises(ValidationError):
            self._create(deal=deal)
        inactive = self.make_user("s_inactive")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            self._create(participants=[inactive])
        self.assertFalse(Event.objects.exists())

    def test_same_person_twice_is_rejected_by_database(self):
        person = self.make_person("山田 太郎")
        event = self.make_event(persons=[person])
        with self.assertRaises(IntegrityError), transaction.atomic():
            EventPerson.objects.create(event=event, person=person)


class UpdateEventTests(ScheduleTestBase):
    def _values(self, event, **kwargs):
        values = {
            "calendar": event.calendar,
            "title": event.title,
            "start_at": event.start_at,
            "end_at": event.end_at,
            "is_all_day": event.is_all_day,
            "place": event.place,
            "memo": event.memo,
            "deal": event.deal,
            "participants": [row.user for row in event.event_users.all()],
            "persons": services.get_visible_event_persons(self.editor, event),
        }
        values.update(kwargs)
        return values

    def test_update_writes_changed_fields(self):
        event = self.make_event(participants=[self.editor])
        services.update_event(
            event.pk,
            operator=self.editor,
            **self._values(event, title="新しい件名", participants=[self.viewer]),
        )
        event.refresh_from_db()
        self.assertEqual(event.title, "新しい件名")
        self.assertEqual(event.updated_by, self.editor)
        data = ActionLog.objects.get(action="event_updated").data
        self.assertEqual(data["changed_fields"], ["title"])
        self.assertEqual(data["participants_added"], [self.viewer.pk])
        self.assertEqual(data["participants_removed"], [self.editor.pk])

    def test_viewer_and_participant_cannot_update(self):
        event = self.make_event(participants=[self.outsider])
        for user in (self.viewer, self.outsider):
            with self.subTest(user=user.username), self.assertRaises(PermissionDenied):
                services.update_event(
                    event.pk, operator=user, **self._values(event, title="x")
                )

    def test_invisible_person_and_deal_are_kept(self):
        hidden = self.make_hidden_person("秘密 花子")
        shown = self.make_person("山田 太郎")
        deal_list = create_restricted_deal_list(self.superuser, name="秘密の案件リスト")
        deal = create_test_deal(name="秘密案件", owner=self.superuser, deal_list=deal_list)
        event = self.make_event(persons=[hidden, shown], deal=deal)
        self.assertEqual(services.get_visible_event_persons(self.editor, event), [shown])
        self.assertFalse(can_view_event_deal(self.editor, event))

        services.update_event(
            event.pk, operator=self.editor, **self._values(event, deal=None, persons=[])
        )
        event.refresh_from_db()
        self.assertEqual(event.deal, deal)
        self.assertEqual(
            list(event.event_persons.values_list("person_id", flat=True)), [hidden.pk]
        )

    def test_calendar_move_rules(self):
        event = self.make_event()
        only_editor = self.make_calendar(
            "移せる先",
            self.make_acl("移せる先ACL", admins=[self.admin_user], editors=[self.editor]),
        )
        owner_missing = self.make_calendar(
            "担当者がいない先",
            self.make_acl("担当者なしACL", admins=[self.editor2], editors=[self.admin_user]),
        )
        view_only = self.make_calendar(
            "見るだけの先",
            self.make_acl("閲覧ACL", admins=[self.admin_user], viewers=[self.editor]),
        )
        for calendar in (owner_missing, view_only):
            with self.subTest(calendar=calendar.name), self.assertRaises(ValidationError):
                services.validate_event_calendar_move(self.editor, event, calendar)
        with self.assertRaises(ValidationError):
            # 操作者は編集者でも、今の担当者が編集者でなければ移せない
            services.validate_event_calendar_move(self.editor2, event, owner_missing)

        services.update_event(
            event.pk, operator=self.editor, **self._values(event, calendar=only_editor)
        )
        event.refresh_from_db()
        self.assertEqual(event.calendar, only_editor)
        data = ActionLog.objects.get(action="event_calendar_changed").data
        self.assertEqual(data["before"]["name"], self.calendar.name)
        self.assertEqual(data["after"]["name"], only_editor.name)

    def test_event_in_disabled_calendar_can_be_edited_but_not_moved_in(self):
        disabled = self.make_calendar("停止中", self.acl, is_disabled=True)
        event = self.make_event(calendar=disabled)
        services.update_event(
            event.pk, operator=self.editor, **self._values(event, title="直した")
        )
        other = self.make_event()
        with self.assertRaises(ValidationError):
            services.validate_event_calendar_move(self.editor, other, disabled)

    def test_calendar_diff_counts_acl_and_participants(self):
        event = self.make_event(participants=[self.outsider])
        narrow = self.make_calendar(
            "狭い先",
            self.make_acl("狭いACL", admins=[self.admin_user], editors=[self.editor]),
        )
        diff = services.compute_event_calendar_diff(
            event, target_calendar=narrow, target_participants=[]
        )
        lost = {row.user.pk for row in diff.lost_viewers}
        self.assertIn(self.viewer.pk, lost)
        self.assertIn(self.outsider.pk, lost)
        self.assertNotIn(self.editor.pk, lost)


class DeleteAndOwnerTests(ScheduleTestBase):
    def test_delete_removes_children_and_logs(self):
        person = self.make_person("山田 太郎")
        event = self.make_event(participants=[self.viewer], persons=[person])
        services.delete_event(event.pk, operator=self.editor)
        self.assertFalse(Event.objects.exists())
        self.assertFalse(EventUser.objects.exists())
        self.assertFalse(EventPerson.objects.exists())
        data = ActionLog.objects.get(action="event_deleted").data
        self.assertEqual((data["participant_count"], data["person_count"]), (1, 1))

    def test_delete_rules(self):
        event = self.make_event()
        for user in (self.editor2, self.viewer, self.outsider):
            with self.subTest(user=user.username), self.assertRaises(PermissionDenied):
                services.delete_event(event.pk, operator=user)
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())

    def test_owner_candidates_are_editors_or_above(self):
        event = self.make_event()
        self.assertEqual(
            set(services.get_event_owner_candidates(event)),
            {self.editor2, self.admin_user, self.superuser},
        )

    def test_change_owner(self):
        event = self.make_event()
        with self.assertRaises(PermissionDenied):
            services.change_event_owner(
                event.pk, operator=self.editor2, new_owner=self.editor2
            )
        for bad in (self.viewer, self.outsider, self.editor, None):
            with self.subTest(new_owner=bad), self.assertRaises(ValidationError):
                services.change_event_owner(event.pk, operator=self.editor, new_owner=bad)
        services.change_event_owner(event.pk, operator=self.editor, new_owner=self.editor2)
        event.refresh_from_db()
        self.assertEqual(event.owner, self.editor2)
        data = ActionLog.objects.get(action="owner_changed").data
        self.assertEqual(data["before"]["id"], self.editor.pk)
        self.assertEqual(data["after"]["id"], self.editor2.pk)


class DuplicateInitialTests(ScheduleTestBase):
    def test_copies_only_what_the_operator_may_see(self):
        hidden = self.make_hidden_person("秘密 花子")
        shown = self.make_person("山田 太郎")
        deal = create_test_deal(name="終わった案件", owner=self.editor, is_archived=True)
        event = self.make_event(
            participants=[self.viewer], persons=[hidden, shown], deal=deal, place="本社"
        )
        data = services.get_event_duplicate_initial(self.editor, event)
        self.assertEqual(data["persons"], [shown])
        self.assertEqual(data["participants"], [self.viewer])
        self.assertIsNone(data["deal"])
        self.assertEqual(data["place"], "本社")
        self.assertEqual(data["calendar"], self.calendar)
        self.assertNotIn("repeat_group", data)
        self.assertNotIn("attachments", data)

    def test_calendar_is_blank_when_not_editable(self):
        event = self.make_event(participants=[self.outsider])
        data = services.get_event_duplicate_initial(self.outsider, event)
        self.assertIsNone(data["calendar"])


class EventFormTests(ScheduleTestBase):
    def _data(self, **kwargs):
        data = {
            "calendar": str(self.calendar.pk),
            "title": "訪問",
            "start_date": "2027-01-10",
            "start_time": "09:00",
            "end_date": "2027-01-10",
            "end_time": "10:00",
        }
        data.update(kwargs)
        return data

    def test_all_day_end_is_the_next_midnight(self):
        form = EventForm(
            self._data(is_all_day="on", start_time="", end_time="", end_date="2027-01-12"),
            user=self.editor,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["start_at"], at(10))
        self.assertEqual(form.cleaned_data["end_at"], at(13))
        shown = to_form_period(at(10), at(13), True)
        self.assertEqual(shown["end_date"], datetime.date(2027, 1, 12))

    def test_timed_period_round_trip(self):
        start_at, end_at = to_period(
            False,
            datetime.date(2027, 1, 10),
            datetime.time(23, 0),
            datetime.date(2027, 1, 11),
            datetime.time(1, 0),
        )
        shown = to_form_period(start_at, end_at, False)
        self.assertEqual(shown["start_time"], datetime.time(23, 0))
        self.assertEqual(shown["end_date"], datetime.date(2027, 1, 11))

    def test_end_before_start_and_missing_time(self):
        form = EventForm(self._data(end_time="09:00"), user=self.editor)
        self.assertIn("end_date", form.errors)
        form = EventForm(self._data(start_time=""), user=self.editor)
        self.assertIn("start_time", form.errors)
        form = EventForm(self._data(end_date="9999-12-31", is_all_day="on"), user=self.editor)
        self.assertIn("end_date", form.errors)

    def test_choices_follow_permissions(self):
        other = self.make_calendar(
            "よそのカレンダー",
            self.make_acl("よそACL", admins=[self.superuser]),
        )
        hidden = self.make_hidden_person("秘密 花子")
        shown = self.make_person("山田 太郎")
        form = EventForm(user=self.editor)
        calendars = set(form.fields["calendar"].queryset)
        self.assertIn(self.calendar, calendars)
        self.assertNotIn(other, calendars)
        persons = set(form.fields["persons"].queryset)
        self.assertIn(shown, persons)
        self.assertNotIn(hidden, persons)

    def test_invisible_deal_field_is_removed(self):
        deal_list = create_restricted_deal_list(self.superuser, name="秘密の案件リスト")
        deal = create_test_deal(name="秘密案件", owner=self.superuser, deal_list=deal_list)
        event = self.make_event(deal=deal)
        form = EventForm(user=self.editor, event=event)
        self.assertNotIn("deal", form.fields)
        self.assertTrue(form.deal_locked)
