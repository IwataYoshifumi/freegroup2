"""月・週・日の画面のタスク（仕様書 §13.1。段階8b）。"""

import datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.urls import reverse

from schedules.tests.base import at
from tasks.models import TaskList, TaskListPreference
from tasks.tests.base import TaskTestBase

DAY = datetime.date(2027, 1, 11)  # 月曜


class BoardTaskBase(TaskTestBase):
    def board(self, name, params=None, user=None):
        self.client.force_login(user or self.editor)
        response = self.client.get(
            reverse(f"schedules:{name}"), {"date": DAY.isoformat(), **(params or {})}
        )
        self.assertEqual(response.status_code, 200)
        return response

    def task(self, title, **fields):
        fields.setdefault("due_date", DAY)
        fields.setdefault("participants", [self.editor])
        return self.make_task(title, **fields)

    def month_bands(self, response):
        return [band for week in response.context["weeks"] for band in week["bands"]]

    def month_titles(self, response):
        return sorted(band.item.title for band in self.month_bands(response))

    def week_rows(self, response):
        """{行の名前: [件名]}。"""
        return {
            (row["user"].username if row["user"] else "参加者なし"): [
                band.item.title for band in row["bands"]
            ]
            for row in response.context["rows"]
        }


class ConditionTests(BoardTaskBase):
    def setUp(self):
        self.mine = self.task("自分のタスク")
        self.others = self.task("別の人のタスク", participants=[self.editor2])
        self.nobody = self.task("参加者なしのタスク", participants=[])
        self.no_due = self.task("期限なし", due_date=None)

    def test_default_is_my_tasks_and_tasks_without_participants(self):
        self.assertEqual(
            self.month_titles(self.board("month")), ["参加者なしのタスク", "自分のタスク"]
        )

    def test_week_rows_follow_participants(self):
        response = self.board("week", {"f": "1", "user": [self.editor.pk, self.editor2.pk]})
        rows = self.week_rows(response)
        self.assertEqual(rows["参加者なし"], ["参加者なしのタスク"])
        self.assertEqual(rows["s_editor"], ["自分のタスク"])
        self.assertEqual(rows["s_editor2"], ["別の人のタスク"])

    def test_nobody_row_ignores_only_the_staff_condition(self):
        response = self.board("week", {"f": "1"})
        self.assertEqual(self.week_rows(response), {"参加者なし": ["参加者なしのタスク"]})

    def test_status_filter_and_links_keep_it(self):
        self.client.force_login(self.editor)
        done = self.task("終わったタスク")
        self.client.post(reverse("tasks:task_complete", args=[done.pk]))
        all_titles = self.month_titles(self.board("month"))
        self.assertIn("終わったタスク", all_titles)
        response = self.board("month", {"f": "1", "user": self.editor.pk, "task_status": "open"})
        self.assertNotIn("終わったタスク", self.month_titles(response))
        self.assertTrue(response.context["filter_changed"])
        self.assertIn("task_status=open", response.context["next_url"])
        self.assertIn("task_status=open", response.context["week_url"])
        response = self.board("month", {"f": "1", "user": self.editor.pk, "task_status": "done"})
        self.assertEqual(self.month_titles(response), ["終わったタスク"])

    def test_unknown_status_means_all(self):
        response = self.board("month", {"f": "1", "user": self.editor.pk, "task_status": "x"})
        self.assertEqual(response.context["task_status"], "all")

    def test_person_filter_applies_to_tasks(self):
        person = self.make_person("相手 太郎")
        self.task("相手のあるタスク", persons=[person])
        response = self.board("month", {"f": "1", "user": self.editor.pk, "person": str(person.pk)})
        self.assertEqual(self.month_titles(response), ["相手のあるタスク"])

    def test_hidden_task_list_is_not_shown(self):
        TaskListPreference.objects.create(
            user=self.editor, task_list=self.task_list, is_hidden=True
        )
        response = self.board("month")
        self.assertEqual(self.month_titles(response), [])
        self.assertContains(response, "テストタスクリスト")  # チェックを外して残す
        self.assertNotContains(response, "app-calendar__bar--task")


class PermissionTests(BoardTaskBase):
    def test_unviewable_task_is_not_shown(self):
        hidden_list = self.make_task_list(
            "よそのリスト", self.make_acl("よそACL", admins=[self.superuser])
        )
        self.task("見えない", task_list=hidden_list, operator=self.superuser, participants=[])
        response = self.board("month")
        self.assertEqual(self.month_titles(response), [])
        self.assertNotContains(response, "よそのリスト")

    def test_participant_sees_task_of_unviewable_list_in_gray(self):
        hidden_list = self.make_task_list(
            "よそのリスト", self.make_acl("よそACL2", admins=[self.superuser])
        )
        self.task("呼ばれたタスク", task_list=hidden_list, operator=self.superuser)
        response = self.board("month")
        band = self.month_bands(response)[0]
        self.assertEqual(band.item.background_color, "#e5e7eb")
        self.assertContains(response, "参加しているタスク（タスクリストの閲覧権限なし）")

    def test_without_task_permission_no_task_parts(self):
        self.task("自分のタスク")
        permission = Permission.objects.get(
            content_type__app_label="tasks", codename="view_task"
        )
        for group in self.editor.groups.all():
            group.permissions.remove(permission)
        self.editor.user_permissions.remove(permission)
        user = get_user_model().objects.get(pk=self.editor.pk)
        self.assertFalse(user.has_perm("tasks.view_task"))
        response = self.board("month", user=user)
        self.assertFalse(response.context["show_tasks"])
        self.assertEqual(self.month_titles(response), [])
        self.assertNotContains(response, "新規タスク")
        self.assertNotContains(response, "タスクの状態")


class BarAndOrderTests(BoardTaskBase):
    def test_order_is_events_then_tasks_but_tasks_first_on_the_day_screen(self):
        self.task("タスク")
        self.make_event(
            title="時刻の予定", start_at=at(11, 9), end_at=at(11, 10), participants=[self.editor]
        )
        self.make_event(
            title="複数日",
            start_at=at(11),
            end_at=at(13),
            is_all_day=True,
            participants=[self.editor],
        )
        bands = sorted(self.month_bands(self.board("month")), key=lambda b: b.lane)
        self.assertEqual([b.item.title for b in bands], ["複数日", "時刻の予定", "タスク"])
        response = self.board("day")
        items = response.context["departments"][0]["rows"][0]["items"]
        self.assertEqual([i.title for i in items], ["タスク", "複数日", "時刻の予定"])

    def test_bar_marks_state_and_opens_the_task(self):
        task = self.task("帯のタスク")
        response = self.board("month")
        self.assertContains(response, "app-calendar__bar--task")
        self.assertContains(response, "bi-circle-fill")
        self.assertNotContains(response, "app-calendar__bar--done")
        self.assertContains(response, reverse("tasks:task_detail", args=[task.pk]))
        self.assertContains(response, reverse("tasks:task_menu", args=[task.pk]))
        self.assertNotContains(response, "data-move-url")
        self.client.post(reverse("tasks:task_complete", args=[task.pk]))
        response = self.board("month")
        self.assertContains(response, "app-calendar__bar--done")
        self.assertContains(response, "bi-check-circle-fill")
        # 完了にした知らせと「元に戻す」は、戻ってきた画面に出る
        self.assertContains(response, reverse("tasks:task_reopen", args=[task.pk]))

    def test_day_screen_shows_the_task_row(self):
        self.task("日のタスク", memo="タスクのメモ")
        response = self.board("day")
        self.assertContains(response, "予定・タスク")
        self.assertContains(response, "日のタスク")
        self.assertContains(response, "タスクのメモ")
        self.assertContains(response, '<td data-label="日時" class="app-calendar-day__time">期限</td>')

    def test_sidebar_lists_task_lists_without_sorting(self):
        response = self.board("month")
        self.assertContains(response, 'data-field="task_list"')
        self.assertNotContains(response, reverse("tasks:sidebar_order"))


class NewTaskButtonTests(BoardTaskBase):
    def test_button_carries_the_date_on_each_screen(self):
        for name in ("month", "week", "day"):
            response = self.board(name)
            self.assertIn(f"date={DAY.isoformat()}", response.context["task_create_url"])
            self.assertContains(response, "新規タスク")

    def test_no_button_without_a_list_to_write(self):
        response = self.board("month", user=self.viewer)
        self.assertEqual(response.context["task_create_url"], "")
        self.assertNotContains(response, "新規タスク")
        self.assertNotContains(response, "data-task-url")

    def test_task_list_exists_for_the_writer(self):
        self.assertTrue(TaskList.objects.filter(pk=self.task_list.pk).exists())
        self.assertContains(self.board("month"), "data-task-url")
