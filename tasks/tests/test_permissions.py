"""閲覧・編集・完了・担当者の権限（仕様書 §5.2・§5.7・§16）。"""

from django.core.exceptions import PermissionDenied, ValidationError

from actionlogs.models import ActionLog
from tasks import permissions, services
from tasks.models import TaskList
from tasks.tests.base import TaskTestBase


class ViewAndEditTests(TaskTestBase):
    def setUp(self):
        self.root = self.make_task("根")
        self.child = self.make_task("子", parent=self.root, participants=[self.outsider])
        self.sibling = self.make_task("兄弟", parent=self.root)

    def test_participant_sees_the_whole_tree_but_cannot_edit(self):
        for task in (self.root, self.child, self.sibling):
            self.assertTrue(permissions.can_view_task(self.outsider, task))
            self.assertFalse(permissions.can_edit_task(self.outsider, task))
            self.assertFalse(permissions.can_delete_task(self.outsider, task))
        with self.assertRaises(PermissionDenied):
            self.save(self.child, operator=self.outsider, title="変更")
        with self.assertRaises(PermissionDenied):
            self.make_task("足す", parent=self.child, operator=self.outsider)
        # 完了にできるのは、自分が参加しているタスクだけ
        self.assertTrue(services.complete_task(self.child.pk, operator=self.outsider))
        self.assertTrue(services.reopen_task(self.child.pk, operator=self.outsider))
        with self.assertRaises(PermissionDenied):
            services.complete_task(self.sibling.pk, operator=self.outsider)

    def test_viewer_reads_only_and_roleless_sees_nothing(self):
        self.assertTrue(permissions.can_view_task(self.viewer, self.child))
        self.assertFalse(permissions.can_edit_task(self.viewer, self.child))
        self.assertFalse(permissions.can_complete_task(self.viewer, self.child))
        self.assertFalse(permissions.can_view_task(self.roleless, self.child))

    def test_visible_tasks_matches_can_view(self):
        tasks = [self.root, self.child, self.sibling]
        for user in (self.editor, self.viewer, self.outsider, self.roleless, self.superuser):
            expected = {t.pk for t in tasks if permissions.can_view_task(user, t)}
            self.assertEqual(
                set(permissions.visible_tasks_for(user).values_list("pk", flat=True)),
                expected,
                user.username,
            )

    def test_creator_only_list(self):
        self.task_list.edit_scope = TaskList.EditScope.CREATOR_ONLY
        self.task_list.save(update_fields=["edit_scope"])
        self.assertTrue(permissions.can_edit_task(self.editor, self.child))
        self.assertFalse(permissions.can_edit_task(self.editor2, self.child))
        self.assertTrue(permissions.can_edit_task(self.admin_user, self.child))


class OwnerChangeTests(TaskTestBase):
    def test_owner_changes_on_the_root_only(self):
        root = self.make_task("根")
        child = self.make_task("子", parent=root)
        candidates = set(services.get_task_owner_candidates(root))
        self.assertIn(self.editor2, candidates)
        self.assertNotIn(self.viewer, candidates)
        self.assertNotIn(self.editor, candidates)
        with self.assertRaises(ValidationError):
            services.change_task_owner(root.pk, operator=self.editor, new_owner=self.viewer)
        with self.assertRaises(PermissionDenied):
            services.change_task_owner(child.pk, operator=self.editor, new_owner=self.editor2)
        with self.assertRaises(PermissionDenied):
            services.change_task_owner(root.pk, operator=self.editor2, new_owner=self.editor2)
        services.change_task_owner(root.pk, operator=self.editor, new_owner=self.editor2)
        self.assertEqual(self.fresh(root).owner_id, self.editor2.pk)
        self.assertEqual(ActionLog.objects.filter(action="owner_changed").count(), 1)
