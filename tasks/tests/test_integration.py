"""タスクと、今の処理（マージ・退職・担当者の移行・Admin・購読URL・通知）とのつながり。"""

import datetime
import uuid

from django.contrib import admin
from django.core import mail
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from accounts.services import retire_user
from actionlogs.models import ActionLog
from duplicates.forms import MergeForm, MergeUndoForm
from duplicates.models import DuplicateCandidate, PersonMergeLog
from duplicates.services.merge_executor import Execute_Merge_Only, Execute_Merge_Undo
from permissions.admin import AccessScopedAdminMixin
from permissions.owner_migration_services import (
    execute_bulk_reassign,
    get_problematic_owner_counts,
    list_problematic_owner_items,
)
from schedules import feed_services
from tasks import services
from tasks.models import Task, TaskListPreference
from tasks.tests.base import TaskTestBase, url


class PersonMergeTests(TaskTestBase):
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

    def _rows(self, task):
        return list(task.task_persons.values_list("person_id", "previous_person_id"))

    def test_merge_moves_persons_and_undo_restores_them(self):
        surviving = self.make_person("統合 先")
        merged = self.make_person("統合 元")
        only_merged = self.make_task("片方", persons=[merged])
        both = self.make_task("両方", persons=[surviving, merged])

        log = self._merge(surviving, merged)
        self.assertEqual(self._rows(only_merged), [(surviving.pk, merged.pk)])
        # 同じ人が 2 行並んでも、画面では 1 人
        self.assertEqual(both.task_persons.count(), 2)
        self.assertEqual(services.get_visible_task_persons(self.superuser, both), [surviving])
        self.assertEqual(log.get_undo_preview()["task_persons_to_restore_count"], 2)

        self.client.force_login(self.superuser)
        response = self.client.get(reverse("duplicates:merge_log_confirm_undo", args=[log.pk]))
        self.assertContains(response, "タスクの関係者")

        form = MergeUndoForm(data={"confirmed": "True", "note": ""})
        self.assertTrue(form.is_valid(), form.errors)
        result = Execute_Merge_Undo(log, form, self.superuser)
        self.assertEqual(result["task_persons_restored_count"], 2)
        self.assertEqual(self._rows(only_merged), [(merged.pk, None)])

    def test_screen_says_nothing_about_tasks_when_there_are_none(self):
        log = self._merge(self.make_person("統合 先"), self.make_person("統合 元"))
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("duplicates:merge_log_confirm_undo", args=[log.pk]))
        self.assertNotContains(response, "タスクの関係者")


class OwnerTests(TaskTestBase):
    def setUp(self):
        self.root = self.make_task("引き継ぐタスク")
        self.child = self.make_task("子", parent=self.root, participants=[self.editor])

    def deactivate(self):
        self.editor.is_active = False
        self.editor.save(update_fields=["is_active"])

    def test_retire_moves_the_root_owner_only(self):
        retire_user(self.editor, self.editor2, operator=self.superuser)
        root, child = self.fresh(self.root), self.fresh(self.child)
        self.assertEqual(root.owner_id, self.editor2.pk)
        self.assertEqual(root.created_by_id, self.editor.pk)
        self.assertIsNone(child.owner_id)
        self.assertEqual(
            list(child.task_users.values_list("user_id", flat=True)), [self.editor.pk]
        )
        log = ActionLog.objects.get(action="retire_user")
        self.assertEqual(log.data["handover_counts"]["tasks_owned"], 1)

    def test_owner_migration_lists_and_reassigns(self):
        screen = reverse("permissions:owner_migration_list")
        self.client.force_login(self.superuser)
        response = self.client.get(screen)
        self.assertNotIn("task", dict(response.context["kind_choices"]))

        self.deactivate()
        self.assertEqual(get_problematic_owner_counts()["task"], 1)
        items = [i for i in list_problematic_owner_items(self.admin_user) if i.kind == "task"]
        self.assertEqual([i.pk for i in items], [str(self.root.pk)])
        self.assertEqual(
            [i for i in list_problematic_owner_items(self.editor2) if i.kind == "task"], []
        )
        response = self.client.get(screen)
        self.assertIn("task", dict(response.context["kind_choices"]))
        self.assertContains(response, "引き継ぐタスク")

        result = execute_bulk_reassign(
            operator=self.admin_user, tokens=[items[0].token], new_owner=self.editor2
        )
        self.assertEqual(result.counts_by_kind, {"task": 1})
        self.assertEqual(self.fresh(self.root).owner_id, self.editor2.pk)

    def test_admin_cannot_delete_a_task_owner(self):
        self.client.force_login(self.superuser)
        delete = reverse("admin:accounts_customuser_delete", args=[self.editor.pk])
        self.assertEqual(self.client.get(delete).status_code, 200)
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 200)
        self.assertTrue(type(self.editor).objects.filter(pk=self.editor.pk).exists())


class TaskAdminTests(TaskTestBase):
    def setUp(self):
        self.task = self.make_task("根")
        self.child = self.make_task("子", parent=self.task)
        for user in (self.editor, self.outsider):
            user.is_staff = True
            user.save(update_fields=["is_staff"])
        self.model_admin = admin.site._registry[Task]

    def request(self, user):
        request = RequestFactory().get("/admin/")
        request.user = user
        return request

    def test_scope_and_permissions(self):
        self.assertIsInstance(self.model_admin, AccessScopedAdminMixin)
        editor, outsider = self.request(self.editor), self.request(self.outsider)
        self.assertEqual(
            set(self.model_admin.get_queryset(editor)), {self.task, self.child}
        )
        self.assertEqual(list(self.model_admin.get_queryset(outsider)), [])
        self.assertTrue(self.model_admin.has_change_permission(editor, self.child))
        self.assertFalse(self.model_admin.has_change_permission(outsider, self.child))
        self.assertFalse(self.model_admin.has_add_permission(self.request(self.superuser)))
        self.assertFalse(self.model_admin.has_delete_permission(editor, self.task))
        self.assertTrue(
            self.model_admin.has_delete_permission(self.request(self.superuser), self.task)
        )
        for name in ("owner", "parent", "root", "task_list", "completed_at"):
            self.assertIn(name, self.model_admin.get_readonly_fields(editor, self.task))

    def test_change_and_delete_go_through_the_service(self):
        self.client.force_login(self.superuser)
        change = reverse("admin:tasks_task_change", args=[self.task.pk])
        self.assertEqual(self.client.get(change).status_code, 200)
        delete = reverse("admin:tasks_task_delete", args=[self.task.pk])
        self.assertEqual(self.client.post(delete, {"post": "yes"}).status_code, 302)
        self.assertFalse(Task.objects.exists())
        self.assertTrue(ActionLog.objects.filter(action="task_deleted").exists())


class FeedTests(TaskTestBase):
    def text(self, user):
        return feed_services.get_feed_text(user, base_url="https://fg2.example.jp").replace(
            "\r\n ", ""
        )

    def test_my_incomplete_tasks_with_a_due_date(self):
        today = timezone.localdate()
        person = self.make_person("社外 太郎")
        shown = self.make_task(
            "出る", due_date=today, memo="メモ本文", participants=[self.editor2], persons=[person]
        )
        self.make_task("期限なし", participants=[self.editor2])
        self.make_task("参加していない", due_date=today)
        done = self.make_task("済み", due_date=today, participants=[self.editor2])
        services.complete_task(done.pk, operator=self.editor)

        text = self.text(self.editor2)
        self.assertEqual(text.count("BEGIN:VEVENT"), 1)
        self.assertIn("SUMMARY:[タスク]出る", text)
        self.assertIn(f"UID:task-{shown.pk}@fg2.example.jp", text)
        self.assertIn(f"DTSTART;VALUE=DATE:{today:%Y%m%d}", text)
        tomorrow = today + datetime.timedelta(days=1)
        self.assertIn(f"DTEND;VALUE=DATE:{tomorrow:%Y%m%d}", text)
        self.assertIn("メモ本文", text)
        self.assertIn(url("task_detail", shown.pk), text)
        self.assertNotIn("社外 太郎", text)
        self.assertNotIn(self.editor2.username, text)

    def test_hidden_list_and_roleless_user(self):
        self.make_task(
            "出ない", due_date=timezone.localdate(), participants=[self.editor2, self.roleless]
        )
        self.assertNotIn("出ない", self.text(self.roleless))
        TaskListPreference.objects.create(
            user=self.editor2, task_list=self.task_list, is_hidden=True
        )
        self.assertNotIn("出ない", self.text(self.editor2))


class MailTests(TaskTestBase):
    def setUp(self):
        for user in (self.editor, self.editor2, self.viewer):
            user.email = f"{user.username}@example.com"
            user.save(update_fields=["email"])
        self.client.force_login(self.editor)

    def data(self, **changes):
        data = {
            "title": "知らせる",
            "due_date": "",
            "memo": "",
            "attachment_memo": "",
            "participants": [str(u.pk) for u in (self.editor, self.editor2, self.viewer)],
        }
        data.update(changes)
        return data

    def sent_to(self):
        self.assertTrue(all(len(m.to) == 1 and not m.cc and not m.bcc for m in mail.outbox))
        return sorted(m.to[0] for m in mail.outbox)

    TWO = ["s_editor2@example.com", "s_viewer@example.com"]

    def test_created_updated_deleted(self):
        self.client.post(
            url("task_create"), self.data(task_list=str(self.task_list.pk), notify="on")
        )
        self.assertEqual(self.sent_to(), self.TWO)
        self.assertIn("【タスクの登録】知らせる", mail.outbox[0].subject)
        task = Task.objects.get()
        self.assertIn(url("task_detail", task.pk), mail.outbox[0].body)
        mail.outbox.clear()

        # 知らせるをチェックしなければ送らない。変わった項目がなくても送らない
        self.client.post(url("task_update", task.pk), self.data(title="変更1"))
        self.client.post(url("task_update", task.pk), self.data(title="変更1", notify="on"))
        self.assertEqual(mail.outbox, [])
        self.client.post(url("task_update", task.pk), self.data(title="変更2", notify="on"))
        self.assertEqual(self.sent_to(), self.TWO)
        self.assertIn("件名：変更1 → 変更2", mail.outbox[0].body)
        mail.outbox.clear()

        self.client.post(url("task_delete", task.pk), {"notify": "on"})
        self.assertEqual(self.sent_to(), self.TWO)
        log = ActionLog.objects.filter(action="task_mail_sent").first()
        self.assertNotIn("example.com", str(log.data))
