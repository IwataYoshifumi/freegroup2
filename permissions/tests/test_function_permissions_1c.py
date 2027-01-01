"""スケジュールとタスクの機能権限と初期設定（仕様書 §5.5・§17 段階1c）。"""

from importlib import import_module
from types import SimpleNamespace

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role
from accounts.services import apply_role
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.models import AccessList

User = get_user_model()

migration = import_module("accounts.migrations.0031_add_schedule_task_groups")

NEW_LIST_KEYS = ("calendar_list", "facility_list", "task_list")
NEW_GROUPS = ("schedule_editor", "schedule_viewer", "task_editor", "task_viewer")


def _group_perms(name):
    group = Group.objects.get(name=name)
    return set(
        group.permissions.values_list("content_type__app_label", "codename")
    )


def _groups_of_role(code):
    return set(
        Role.objects.get(code=code).default_groups.values_list("name", flat=True)
    )


def _run_migration_forward():
    migration.forward(django_apps, SimpleNamespace(connection=connection))


class GroupTests(TestCase):
    def test_new_groups_have_attachment_and_event_permissions(self):
        """添付の権限（段階1c）に加えて、予定の権限（段階2a）、施設・予約の権限（段階5a）、
        タスクの権限（段階6）、テンプレートの権限（段階7）を持つ。

        仕様書 §5.5。閲覧のみの Group は view だけ。
        """
        editor = {
            ("attachments", f"{action}_attachment")
            for action in ("view", "add", "change", "delete")
        }
        viewer = {("attachments", "view_attachment")}
        event_editor = {
            ("schedules", f"{action}_event")
            for action in ("view", "add", "change", "delete")
        }
        facility_editor = {
            ("facilities", f"{action}_{model}")
            for model in ("facility", "reservation")
            for action in ("view", "add", "change", "delete")
        }
        facility_viewer = {
            ("facilities", "view_facility"),
            ("facilities", "view_reservation"),
        }
        task_editor = {
            ("tasks", f"{action}_task")
            for action in ("view", "add", "change", "delete")
        } | {
            ("tasks", f"{action}_tasktemplate")
            for action in ("view", "add", "change", "delete")
        }
        self.assertEqual(
            _group_perms("schedule_editor"), editor | event_editor | facility_editor
        )
        self.assertEqual(
            _group_perms("schedule_viewer"),
            viewer | {("schedules", "view_event")} | facility_viewer,
        )
        self.assertEqual(_group_perms("task_editor"), editor | task_editor)
        self.assertEqual(
            _group_perms("task_viewer"),
            viewer | {("tasks", "view_task"), ("tasks", "view_tasktemplate")},
        )

    def test_roles_get_the_groups_of_their_level(self):
        new = set(NEW_GROUPS)
        self.assertEqual(
            _groups_of_role("admin") & new, {"schedule_editor", "task_editor"}
        )
        self.assertEqual(
            _groups_of_role("sales") & new, {"schedule_editor", "task_editor"}
        )
        self.assertEqual(
            _groups_of_role("viewer") & new, {"schedule_viewer", "task_viewer"}
        )

    def test_list_permissions_are_only_in_list_admin(self):
        codenames = [codename for _, codename in migration.LIST_ADMIN_PERMISSIONS]
        self.assertEqual(len(codenames), 9)
        holders = set(
            Group.objects.filter(
                permissions__content_type__app_label__in=("schedules", "facilities", "tasks"),
                permissions__codename__in=codenames,
            ).values_list("name", flat=True)
        )
        self.assertEqual(holders, {"list_admin"})


class ExistingUserTests(TestCase):
    """移行は、今いるユーザーに今回のグループだけを足す。"""

    def test_only_the_new_groups_are_added_to_existing_users(self):
        role = Role.objects.get(code="sales")
        user = User.objects.create_user(username="existing_sales", password="x")
        apply_role(user, role)
        removed = Group.objects.get(name="deal_editor")
        user.groups.remove(removed)
        user.groups.remove(*Group.objects.filter(name__in=NEW_GROUPS))
        manual = Group.objects.create(name="manual_group")
        user.groups.add(manual)
        roleless = User.objects.create_user(username="roleless", password="x")
        before = set(user.groups.values_list("name", flat=True))

        _run_migration_forward()
        _run_migration_forward()

        after = set(user.groups.values_list("name", flat=True))
        self.assertEqual(after, before | {"schedule_editor", "task_editor"})
        self.assertFalse(roleless.groups.exists())


class ScreenPermissionTests(TestCase):
    """ロールを付けただけで、管理者はリストの画面を開け、ほかのロールは開けない。"""

    def _status_codes(self, role_code):
        user = User.objects.create_user(username=f"u_{role_code}", password="x")
        apply_role(user, Role.objects.get(code=role_code))
        self.client.force_login(user)
        return {
            self.client.get(reverse(url_name)).status_code
            for key in NEW_LIST_KEYS
            for url_name in (
                LIST_SPEC_BY_KEY[key].list_url_name,
                LIST_SPEC_BY_KEY[key].create_url_name,
            )
        }

    def test_admin_role_can_open_the_screens(self):
        self.assertEqual(self._status_codes("admin"), {200})

    def test_sales_role_is_refused(self):
        self.assertEqual(self._status_codes("sales"), {403})

    def test_viewer_role_is_refused(self):
        self.assertEqual(self._status_codes("viewer"), {403})

    def test_new_database_has_no_lists(self):
        # 利用者のいない環境では、移行だけで既定のリストやACLは作られない
        self.assertFalse(AccessList.objects.exists())
        for key in NEW_LIST_KEYS:
            self.assertFalse(
                LIST_SPEC_BY_KEY[key].get_model().objects.exists(), key
            )
