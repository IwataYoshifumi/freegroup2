"""閲覧・編集・完了・担当者の権限（仕様書 §5.2・§5.7・§16）。"""

from django.core.exceptions import PermissionDenied, ValidationError

from actionlogs.models import ActionLog
from tasks import permissions, services
from tasks.models import Task, TaskList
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


class ChangeListTests(TaskTestBase):
    """タスクリストの付け替え。担当者と操作者が、移した先でも編集できるときだけ移せる。"""

    def setUp(self):
        self.root = self.make_task("根")
        self.child = self.make_task("子", parent=self.root, participants=[self.outsider])

    def target(self, name, *, editors=(), viewers=(), **fields):
        acl = self.make_acl(
            f"{name}ACL", admins=[self.admin_user], editors=editors, viewers=viewers
        )
        return self.make_task_list(name, acl, **fields)

    def move(self, target, operator=None):
        return services.change_task_list(
            self.root.pk, operator=operator or self.editor2, task_list=target
        )

    def assert_refused(self, target, message, operator=None):
        with self.assertRaises(ValidationError) as caught:
            self.move(target, operator)
        self.assertIn(message, caught.exception.messages[0])
        self.assertEqual(self.fresh(self.root).task_list_id, self.task_list.pk)
        self.assertFalse(ActionLog.objects.filter(action="task_list_changed").exists())

    def test_owner_outside_the_target_list_is_refused(self):
        self.assert_refused(
            self.target("担当者がいない", editors=[self.editor2]), "現在の担当者"
        )

    def test_owner_who_is_only_a_viewer_of_the_target_is_refused(self):
        self.assert_refused(
            self.target("担当者は閲覧", editors=[self.editor2], viewers=[self.editor]),
            "現在の担当者",
        )

    def test_superuser_operator_cannot_skip_the_owner_check(self):
        self.assert_refused(
            self.target("担当者がいない"), "現在の担当者", operator=self.superuser
        )

    def test_moves_after_the_owner_is_changed(self):
        target = self.target("担当者を変える", editors=[self.editor2])
        services.change_task_owner(self.root.pk, operator=self.editor, new_owner=self.editor2)
        self.move(target)
        self.assertEqual(self.fresh(self.root).task_list_id, target.pk)

    def test_superuser_owner_can_be_moved(self):
        Task.objects.filter(pk=self.root.pk).update(owner=self.superuser)
        target = self.target("全権の担当者", editors=[self.editor2])
        self.move(target)
        self.assertEqual(self.fresh(self.root).task_list_id, target.pk)

    def test_operator_who_would_lose_editing_is_refused(self):
        target = self.target(
            "作成者のみ",
            editors=[self.editor, self.editor2],
            edit_scope=TaskList.EditScope.CREATOR_ONLY,
        )
        self.assert_refused(target, "ご自身が編集できなくなる")
        # 担当者本人と ACL 管理者は、移した先でも編集できる
        self.move(target, operator=self.editor)
        self.assertEqual(self.fresh(self.root).task_list_id, target.pk)

    def test_acl_admin_of_the_target_can_move_into_creator_only(self):
        acl = self.make_acl("管理ACL", admins=[self.editor2], editors=[self.editor])
        target = self.make_task_list(
            "作成者のみ", acl, edit_scope=TaskList.EditScope.CREATOR_ONLY
        )
        self.move(target)
        self.assertEqual(self.fresh(self.root).task_list_id, target.pk)

    def test_children_have_no_owner_and_their_participants_are_not_checked(self):
        # 子の参加者（outsider）は移し先に入っていなくても、移せる
        target = self.target("参加者はいない", editors=[self.editor, self.editor2])
        self.assertIsNone(self.fresh(self.child).owner_id)
        self.move(target)
        self.assertEqual(self.fresh(self.child).root.task_list_id, target.pk)
