"""月・週・日の画面から使うタスクの操作（右クリック・新規の初期値・並べ替え。段階8b）。"""

import datetime

from tasks.models import TaskListPreference
from tasks.tests.base import WINDOW, TaskTestBase, url


class MenuTests(TaskTestBase):
    def menu(self, task, user=None):
        self.client.force_login(user or self.editor)
        response = self.client.get(url("task_menu", pk=task.pk))
        self.assertEqual(response.status_code, 200)
        return {item["label"]: item for item in response.json()["items"]}

    def test_editor_gets_every_action(self):
        task = self.make_task()
        items = self.menu(task)
        self.assertEqual(list(items), ["詳細", "編集", "完了にする", "削除"])
        self.assertIn(url("task_complete", pk=task.pk), items["完了にする"]["post"])
        self.assertEqual(items["削除"]["then"], "delete")

    def test_participant_can_only_complete(self):
        task = self.make_task(participants=[self.outsider])
        self.assertEqual(list(self.menu(task, self.outsider)), ["詳細", "完了にする"])

    def test_viewer_gets_only_the_detail(self):
        self.assertEqual(list(self.menu(self.make_task(), self.viewer)), ["詳細"])

    def test_reason_instead_of_the_action(self):
        parent = self.make_task("親")
        self.make_task("子", parent=parent)
        item = self.menu(parent)["完了にする"]
        self.assertEqual(item["disabled"], "子のタスク1件が未完です")
        self.assertNotIn("post", item)

    def test_completed_task_offers_reopen(self):
        task = self.make_task()
        self.client.force_login(self.editor)
        self.client.post(url("task_complete", pk=task.pk))
        items = self.menu(task)
        self.assertIn(url("task_reopen", pk=task.pk), items["完了を取り消す"]["post"])

    def test_unviewable_task_is_refused(self):
        task = self.make_task()
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url("task_menu", pk=task.pk)).status_code, 403)

    def test_completing_returns_to_the_calendar(self):
        task = self.make_task()
        self.client.force_login(self.editor)
        response = self.client.post(
            url("task_complete", pk=task.pk), {"return_to": "/schedules/week/?date=2027-01-11"}
        )
        self.assertEqual(response.url, "/schedules/week/?date=2027-01-11")
        self.assertTrue(self.fresh(task).is_completed)


class CreateInitialTests(TaskTestBase):
    def initial(self, params):
        self.client.force_login(self.editor)
        response = self.client.get(url("task_create"), params, **WINDOW)
        self.assertEqual(response.status_code, 200)
        return response.context["form"].initial

    def test_date_and_row_user(self):
        initial = self.initial({"date": "2027-01-11", "user": self.editor2.pk})
        self.assertEqual(initial["due_date"], datetime.date(2027, 1, 11))
        self.assertEqual(initial["participants"], [self.editor2])

    def test_empty_user_means_no_participants(self):
        self.assertEqual(self.initial({"user": ""})["participants"], [])

    def test_without_params_keeps_the_old_initial(self):
        initial = self.initial({})
        self.assertNotIn("due_date", initial)
        self.assertEqual(initial["participants"], [self.editor])

    def test_bad_date_is_ignored(self):
        self.assertNotIn("due_date", self.initial({"date": "x"}))


class OrderTests(TaskTestBase):
    def setUp(self):
        self.second = self.make_task_list("あとのリスト", self.acl)

    def post(self, ids, user=None):
        self.client.force_login(user or self.editor)
        return self.client.post(url("sidebar_order"), {"order": [str(i) for i in ids]})

    def numbers(self, user):
        return dict(
            TaskListPreference.objects.filter(user=user).values_list("task_list_id", "sort_order")
        )

    def test_order_is_saved_for_me_only_and_keeps_other_settings(self):
        TaskListPreference.objects.create(
            user=self.editor, task_list=self.task_list, is_hidden=True, display_name="自分の名"
        )
        self.assertEqual(self.post([self.second.pk, self.task_list.pk]).json(), {"ok": True})
        numbers = self.numbers(self.editor)
        self.assertEqual((numbers[self.second.pk], numbers[self.task_list.pk]), (1, 2))
        pref = TaskListPreference.objects.get(user=self.editor, task_list=self.task_list)
        self.assertEqual((pref.is_hidden, pref.display_name), (True, "自分の名"))
        self.assertEqual(self.numbers(self.editor2), {})

    def test_unviewable_list_is_ignored(self):
        other = self.make_task_list(
            "よそ", self.make_acl("よそACL", admins=[self.superuser])
        )
        self.post([other.pk, self.second.pk])
        self.assertNotIn(other.pk, self.numbers(self.editor))

    def test_get_is_not_allowed(self):
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(url("sidebar_order")).status_code, 405)

    def test_task_screen_sidebar_is_sortable_and_follows_the_order(self):
        self.post([self.second.pk, self.task_list.pk])
        response = self.client.get(url("task_list"))
        self.assertContains(response, url("sidebar_order"))
        self.assertEqual(
            [item["pk"] for item in response.context["task_list_choices"]],
            [self.second.pk, self.task_list.pk],
        )
