"""親子タスク・順番どおり・完了の記録（仕様書 §5.2・§11・§16）。"""

from django.core.exceptions import PermissionDenied, ValidationError

from actionlogs.models import ActionLog
from tasks import services, tree
from tasks.models import Task, TaskPerson, TaskUser
from tasks.tests.base import TaskTestBase


class CreateTests(TaskTestBase):
    def test_root_points_to_itself_and_child_has_no_list_or_owner(self):
        root = self.make_task("根")
        child = self.make_task("子", parent=root, operator=self.editor2)
        self.assertEqual(root.root_id, root.pk)
        self.assertEqual(root.task_list_id, self.task_list.pk)
        self.assertEqual(root.owner_id, self.editor.pk)
        self.assertEqual(child.root_id, root.pk)
        self.assertIsNone(child.task_list_id)
        self.assertIsNone(child.owner_id)
        self.assertEqual(child.created_by_id, self.editor2.pk)
        self.assertEqual(ActionLog.objects.filter(action="task_created").count(), 2)

    def test_five_levels_are_allowed_and_sixth_is_rejected(self):
        node = self.make_task("1段目")
        for level in range(2, Task.MAX_DEPTH + 1):
            node = self.make_task(f"{level}段目", parent=node)
        with self.assertRaisesMessage(ValidationError, tree.DEPTH_MESSAGE):
            self.make_task("6段目", parent=node)

    def test_viewer_cannot_create(self):
        with self.assertRaises(PermissionDenied):
            self.make_task(operator=self.viewer)
        root = self.make_task()
        with self.assertRaises(PermissionDenied):
            self.make_task("子", parent=root, operator=self.viewer)


class CompletionTests(TaskTestBase):
    def test_parent_needs_all_children_done_and_record_is_kept(self):
        root = self.make_task("根")
        child = self.make_task("子", parent=root)
        with self.assertRaisesMessage(ValidationError, "子のタスク1件が未完です"):
            services.complete_task(root.pk, operator=self.editor)
        self.assertTrue(services.complete_task(child.pk, operator=self.editor))
        self.assertTrue(services.complete_task(root.pk, operator=self.editor2))
        first = self.fresh(root)
        self.assertEqual(first.completed_by_id, self.editor2.pk)
        self.assertIsNotNone(first.completed_at)
        # 2回目は何もしない（先に押した人の記録を残す）
        self.assertFalse(services.complete_task(root.pk, operator=self.editor))
        self.assertEqual(self.fresh(root).completed_by_id, self.editor2.pk)
        self.assertEqual(ActionLog.objects.filter(action="task_completed").count(), 2)

    def test_reopen_and_add_child_are_blocked_under_a_done_parent(self):
        root = self.make_task("根")
        child = self.make_task("子", parent=root)
        services.complete_task(child.pk, operator=self.editor)
        services.complete_task(root.pk, operator=self.editor)
        with self.assertRaisesMessage(ValidationError, tree.PARENT_DONE_REOPEN_MESSAGE):
            services.reopen_task(child.pk, operator=self.editor)
        with self.assertRaisesMessage(ValidationError, tree.PARENT_COMPLETED_MESSAGE):
            self.make_task("あとから", parent=root)
        self.assertTrue(services.reopen_task(root.pk, operator=self.editor))
        self.assertTrue(services.reopen_task(child.pk, operator=self.editor))
        reopened = self.fresh(child)
        self.assertIsNone(reopened.completed_at)
        self.assertIsNone(reopened.completed_by_id)


class SequentialTests(TaskTestBase):
    def setUp(self):
        self.root = self.make_task("根", is_sequential=True)
        self.first = self.make_task("一", parent=self.root)
        self.second = self.make_task("二", parent=self.root)

    def test_order_of_completion(self):
        with self.assertRaisesMessage(ValidationError, tree.PREVIOUS_INCOMPLETE_MESSAGE):
            services.complete_task(self.second.pk, operator=self.editor)
        services.complete_task(self.first.pk, operator=self.editor)
        services.complete_task(self.second.pk, operator=self.editor)
        with self.assertRaisesMessage(ValidationError, tree.LATER_DONE_REOPEN_MESSAGE):
            services.reopen_task(self.first.pk, operator=self.editor)

    def test_task_without_children_also_waits_for_the_previous_one(self):
        child = self.make_task("二の子", parent=self.second)
        # 順番は兄弟の間だけ。「二」の下は、順番どおりではない
        self.assertTrue(services.complete_task(child.pk, operator=self.editor))
        with self.assertRaisesMessage(ValidationError, tree.PREVIOUS_INCOMPLETE_MESSAGE):
            services.complete_task(self.second.pk, operator=self.editor)

    def test_reorder_is_blocked_while_a_child_is_done(self):
        self.assertTrue(services.reorder_task(self.second.pk, operator=self.editor, direction="up"))
        titles = [t.title for t, _d in services.load_tree(self.root.pk).walk()]
        self.assertEqual(titles, ["根", "二", "一"])
        self.assertFalse(services.reorder_task(self.second.pk, operator=self.editor, direction="up"))
        services.complete_task(self.second.pk, operator=self.editor)
        with self.assertRaisesMessage(ValidationError, tree.REORDER_BLOCKED_MESSAGE):
            services.reorder_task(self.first.pk, operator=self.editor, direction="up")

    def test_cannot_turn_on_when_a_later_child_is_already_done(self):
        self.save(self.root, is_sequential=False)
        services.complete_task(self.second.pk, operator=self.editor)
        with self.assertRaisesMessage(ValidationError, tree.SEQUENTIAL_BLOCKED_MESSAGE):
            self.save(self.root, is_sequential=True)


class ReparentTests(TaskTestBase):
    def setUp(self):
        self.root = self.make_task("根")
        self.a = self.make_task("A", parent=self.root)
        self.b = self.make_task("B", parent=self.root)
        self.a1 = self.make_task("A1", parent=self.a)

    def test_moves_with_descendants(self):
        self.save(self.a, parent_id=self.b.pk)
        walked = [(t.title, depth) for t, depth in services.load_tree(self.root.pk).walk()]
        self.assertEqual(walked, [("根", 1), ("B", 2), ("A", 3), ("A1", 4)])

    def test_rejects_own_descendant_other_tree_and_too_deep(self):
        with self.assertRaises(ValidationError):
            self.save(self.a, parent_id=self.a1.pk)
        with self.assertRaises(ValidationError):
            self.save(self.a, parent_id=self.make_task("別の木").pk)
        node = self.b
        for level in range(3, Task.MAX_DEPTH + 1):
            node = self.make_task(f"{level}段目", parent=node)
        with self.assertRaisesMessage(ValidationError, tree.DEPTH_MESSAGE):
            self.save(self.a, parent_id=node.pk)
        self.assertEqual(self.fresh(self.a).parent_id, self.root.pk)


class DeleteAndListTests(TaskTestBase):
    def test_delete_removes_the_subtree(self):
        root = self.make_task("根")
        person = self.make_person("相手 一郎")
        child = self.make_task("子", parent=root, participants=[self.editor2], persons=[person])
        grandchild = self.make_task("孫", parent=child, participants=[self.editor2])
        _snapshot, count = services.delete_task(child.pk, operator=self.editor)
        self.assertEqual(count, 1)
        self.assertEqual(list(Task.objects.all()), [root])
        self.assertFalse(TaskUser.objects.filter(task_id__in=[child.pk, grandchild.pk]).exists())
        self.assertFalse(TaskPerson.objects.exists())
        services.delete_task(root.pk, operator=self.editor)
        self.assertFalse(Task.objects.exists())

    def test_only_owner_or_acl_admin_can_delete(self):
        root = self.make_task("根")
        child = self.make_task("子", parent=root)
        with self.assertRaises(PermissionDenied):
            services.delete_task(child.pk, operator=self.editor2)
        services.delete_task(child.pk, operator=self.admin_user)
        services.delete_task(root.pk, operator=self.editor)

    def test_changing_the_list_moves_the_whole_tree(self):
        other_acl = self.make_acl("別ACL", admins=[self.admin_user], editors=[self.editor])
        other = self.make_task_list("別のリスト", other_acl)
        root = self.make_task("根")
        child = self.make_task("子", parent=root)
        self.assertTrue(services.can_view_task(self.viewer, child))
        services.change_task_list(root.pk, operator=self.editor, task_list=other)
        child = self.fresh(child)
        self.assertIsNone(child.task_list_id)
        self.assertFalse(services.can_view_task(self.viewer, child))
        with self.assertRaises(ValidationError):
            services.change_task_list(child.pk, operator=self.editor, task_list=self.task_list)
