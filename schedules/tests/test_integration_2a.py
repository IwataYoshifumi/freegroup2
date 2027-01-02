"""予定と、今の処理（マージ・退職・削除・担当者の移行）とのつながり（仕様書 §14・§16）。"""

import uuid

from django.core.exceptions import ValidationError
from django.urls import reverse

from accounts.services import retire_user
from actionlogs.models import ActionLog
from duplicates.forms import MergeForm, MergeUndoForm
from duplicates.models import DuplicateCandidate, PersonMergeLog
from duplicates.services.merge_executor import Execute_Merge_Only, Execute_Merge_Undo
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.list_services import delete_entity_list
from permissions.owner_migration_services import (
    execute_bulk_reassign,
    get_problematic_owner_counts,
    list_problematic_owner_items,
)
from schedules import services
from schedules.models import Calendar, Event, EventPerson
from schedules.tests.base import ScheduleTestBase


class PersonMergeTests(ScheduleTestBase):
    def _merge(self, surviving, merged):
        person_a, person_b = sorted([surviving, merged], key=lambda p: p.pk)
        candidate = DuplicateCandidate.objects.create(
            person_a=person_a,
            person_b=person_b,
            score=120,
            rank=DuplicateCandidate.Rank.POSSIBLE_MID,
            review_status=DuplicateCandidate.ReviewStatus.PENDING,
            group_id=uuid.uuid4(),
            review_result=[],
        )
        form = MergeForm(
            candidate=candidate,
            surviving_person=surviving,
            merged_person=merged,
            data={
                "review_decision": "merged",
                "review_result": ["same_card"],
                "surviving_person_choice": "person_a" if person_a == surviving else "person_b",
                "note": "",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        Execute_Merge_Only(candidate, surviving, merged, form, self.superuser)
        return PersonMergeLog.objects.get(surviving_person=surviving, merged_person=merged)

    def _rows(self, event):
        return sorted(
            event.event_persons.values_list("person_id", "previous_person_id"),
            key=str,
        )

    def test_merge_moves_persons_and_undo_restores_them(self):
        surviving = self.make_person("統合 先")
        merged = self.make_person("統合 元")
        only_merged = self.make_event(persons=[merged])
        both = self.make_event(persons=[surviving, merged])

        log = self._merge(surviving, merged)
        self.assertEqual(self._rows(only_merged), [(surviving.pk, merged.pk)])
        # 同じ人が 2 行並んでも、画面では 1 人
        self.assertEqual(both.event_persons.count(), 2)
        self.assertEqual(services.get_visible_event_persons(self.superuser, both), [surviving])
        self.assertEqual(log.get_undo_preview()["event_persons_to_restore_count"], 2)

        self.client.force_login(self.superuser)
        response = self.client.get(reverse("duplicates:merge_log_confirm_undo", args=[log.pk]))
        self.assertContains(response, "予定の関係者")

        form = MergeUndoForm(data={"confirmed": "True", "note": ""})
        self.assertTrue(form.is_valid(), form.errors)
        result = Execute_Merge_Undo(log, form, self.superuser)
        self.assertEqual(result["event_persons_restored_count"], 2)
        self.assertEqual(self._rows(only_merged), [(merged.pk, None)])
        self.assertEqual(
            self._rows(both), sorted([(surviving.pk, None), (merged.pk, None)], key=str)
        )


class UserLifecycleTests(ScheduleTestBase):
    def test_retire_reassigns_owned_events_only(self):
        event = self.make_event(participants=[self.editor])
        retire_user(self.editor, self.editor2, operator=self.superuser)
        event.refresh_from_db()
        self.assertEqual(event.owner, self.editor2)
        self.assertEqual(event.created_by, self.editor)
        self.assertEqual(event.event_users.get().user, self.editor)
        log = ActionLog.objects.get(action="retire_user")
        self.assertEqual(log.data["handover_counts"]["events_owned"], 1)

    def test_admin_cannot_delete_an_event_owner(self):
        self.make_event()
        self.client.force_login(self.superuser)
        delete = reverse("admin:accounts_customuser_delete", args=[self.editor.pk])
        self.assertEqual(self.client.get(delete).status_code, 200)
        response = self.client.post(delete, {"post": "yes"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(type(self.editor).objects.filter(pk=self.editor.pk).exists())

    def test_owner_migration_reassigns_events(self):
        event = self.make_event()
        self.editor.is_active = False
        self.editor.save(update_fields=["is_active"])

        items = [i for i in list_problematic_owner_items(self.admin_user) if i.kind == "event"]
        self.assertEqual([i.pk for i in items], [str(event.pk)])
        self.assertEqual(get_problematic_owner_counts()["event"], 1)
        self.assertEqual(
            [i for i in list_problematic_owner_items(self.outsider) if i.kind == "event"], []
        )

        execute_bulk_reassign(
            operator=self.admin_user, tokens=[items[0].token], new_owner=self.editor2
        )
        event.refresh_from_db()
        self.assertEqual(event.owner, self.editor2)


class CalendarDeleteTests(ScheduleTestBase):
    def test_calendar_with_events_cannot_be_deleted(self):
        self.make_event()
        with self.assertRaises(ValidationError) as caught:
            delete_entity_list(
                LIST_SPEC_BY_KEY["calendar_list"], self.calendar, operator=self.superuser
            )
        self.assertIn("1 件の予定", caught.exception.messages[0])
        self.assertTrue(Calendar.objects.filter(pk=self.calendar.pk).exists())
        self.assertTrue(Event.objects.exists())

    def test_person_deletion_removes_the_row_only(self):
        person = self.make_person("山田 太郎")
        event = self.make_event(persons=[person])
        person.primary_contact = None
        person.save(update_fields=["primary_contact", "updated_at"])
        person.contact_set.all().delete()
        person.delete()
        self.assertTrue(Event.objects.filter(pk=event.pk).exists())
        self.assertFalse(EventPerson.objects.exists())
