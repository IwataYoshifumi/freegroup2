"""施設リストを schedules から facilities へ移す（仕様書 §3.3・§17 段階1d）。"""

from importlib import import_module
from io import StringIO
from types import SimpleNamespace

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from actionlogs.models import ActionLog
from facilities.models import FacilityList, FacilityListPreference
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_acl,
    get_or_create_test_facility_list,
)

User = get_user_model()

migration = import_module("facilities.migrations.0001_initial")

CODENAMES = ("add_facilitylist", "change_facilitylist", "delete_facilitylist")
TABLES = ("facilities_facilitylist", "facilities_facilitylistpreference")
OLD_TABLES = ("schedules_facilitylist", "schedules_facilitylistpreference")


def _perms(queryset):
    return set(queryset.values_list("content_type__app_label", "codename"))


def _facility_perms(queryset):
    return {p for p in _perms(queryset) if "facilitylist" in p[1]}


def _table_names():
    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor))


class FreshDatabaseTests(TestCase):
    """まっさらなDB（テスト用DB）に移行をすべて当てた状態。"""

    def test_models_and_tables_are_in_facilities(self):
        self.assertEqual(
            (FacilityList._meta.db_table, FacilityListPreference._meta.db_table), TABLES
        )
        names = _table_names()
        self.assertTrue(set(TABLES) <= names)
        self.assertFalse(set(OLD_TABLES) & names)
        with self.assertRaises(LookupError):
            django_apps.get_model("schedules", "FacilityList")

    def test_list_admin_holds_the_facility_permissions_under_facilities(self):
        permissions = Group.objects.get(name="list_admin").permissions
        self.assertEqual(
            _facility_perms(permissions),
            {("facilities", codename) for codename in CODENAMES},
        )
        self.assertEqual(permissions.count(), 24)

    def test_no_facility_permission_is_left_under_schedules(self):
        self.assertFalse(
            ContentType.objects.filter(
                app_label="schedules", model__startswith="facility"
            ).exists()
        )
        self.assertFalse(
            Permission.objects.filter(
                content_type__app_label="schedules", codename__contains="facility"
            ).exists()
        )
        self.assertEqual(
            ContentType.objects.filter(
                app_label="facilities",
                model__in=("facilitylist", "facilitylistpreference"),
            ).count(),
            2,
        )

    def test_there_are_no_pending_model_changes(self):
        # ずれがあると SystemExit になる
        call_command(
            "makemigrations",
            "schedules",
            "facilities",
            check=True,
            dry_run=True,
            stdout=StringIO(),
        )

    def test_only_one_default_facility_list_is_allowed(self):
        first = get_or_create_test_facility_list(name="1つ目")
        FacilityList.objects.filter(pk=first.pk).update(is_default=True)
        second = get_or_create_test_facility_list(name="2つ目")
        with self.assertRaises(IntegrityError), transaction.atomic():
            FacilityList.objects.filter(pk=second.pk).update(is_default=True)

    def test_facility_menu_is_shown(self):
        # 段階5aで、上のメニューに「施設予約」を足した
        user = User.objects.create_superuser(
            username="menu_su", email="menu_su@example.jp", password="pw"
        )
        self.client.force_login(user)
        response = self.client.get(reverse("schedules:month"))
        self.assertContains(response, ">施設予約</a>")
        self.assertContains(response, ">スケジュール・タスク</a>")


class DuplicateContentTypeTests(TestCase):
    """facilities 側に同じコンテントタイプがすでにある環境（migrate を途中で止めた場合）。"""

    def setUp(self):
        ContentType.objects.clear_cache()
        self.addCleanup(ContentType.objects.clear_cache)
        # テスト用DBにある facilities 側を「重複」、ここで作る schedules 側を「移す前の分」にする
        self.new = ContentType.objects.get(app_label="facilities", model="facilitylist")
        self.old = ContentType.objects.create(
            app_label="schedules", model="facilitylist"
        )
        self.old_perms = [
            Permission.objects.create(
                content_type=self.old, codename=codename, name=codename
            )
            for codename in CODENAMES
        ]
        self.list_admin = Group.objects.get(name="list_admin")
        self.legacy = Group.objects.create(name="legacy_group")
        self.user = User.objects.create_user(username="direct", password="x")

    def _unassign_new(self):
        new_perms = Permission.objects.filter(content_type=self.new)
        self.list_admin.permissions.remove(*new_perms)

    def _run(self):
        migration.move_content_types(django_apps, SimpleNamespace(connection=connection))

    def _remaining(self):
        return ContentType.objects.get(
            model="facilitylist", app_label__in=("schedules", "facilities")
        )

    def test_keeps_the_old_one_when_only_it_is_assigned(self):
        self._unassign_new()
        self.legacy.permissions.add(*self.old_perms)
        self.user.user_permissions.add(self.old_perms[0])

        self._run()

        kept = self._remaining()
        self.assertEqual((kept.pk, kept.app_label), (self.old.pk, "facilities"))
        self.assertEqual(
            set(self.legacy.permissions.all()), set(self.old_perms)
        )
        self.assertEqual(
            _perms(self.user.user_permissions),
            {("facilities", "add_facilitylist")},
        )

    def test_keeps_the_new_one_when_only_it_is_assigned(self):
        before = set(self.list_admin.permissions.filter(content_type=self.new))

        self._run()

        self.assertEqual(self._remaining().pk, self.new.pk)
        self.assertEqual(
            set(self.list_admin.permissions.filter(content_type=self.new)), before
        )

    def test_merges_when_both_are_assigned(self):
        self.legacy.permissions.add(*self.old_perms)
        log = ActionLog.objects.create(action="probe", content_type=self.new)

        self._run()

        kept = self._remaining()
        self.assertEqual((kept.pk, kept.app_label), (self.old.pk, "facilities"))
        expected = {("facilities", codename) for codename in CODENAMES}
        self.assertEqual(_facility_perms(self.legacy.permissions), expected)
        self.assertEqual(_facility_perms(self.list_admin.permissions), expected)
        # 消したコンテントタイプを指すログは、残す方へ付け替わる
        log.refresh_from_db()
        self.assertEqual(log.content_type_id, kept.pk)


class UpgradeFromStage1bTests(TransactionTestCase):
    """段階1bまで入れたDBに行と権限を入れてから、最新まで移行する。"""

    STAGE_1B = [
        ("facilities", None),
        ("schedules", "0001_initial"),
        ("accounts", "0030_remove_legacy_campaign_activity_all_perms"),
    ]

    def _migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        ContentType.objects.clear_cache()
        executor = MigrationExecutor(connection)
        return executor._create_project_state(with_applied_migrations=True).apps

    def _migrate_to_latest(self):
        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())

    def test_rows_and_permissions_survive_the_move(self):
        su = User.objects.create_superuser(
            username="up_su", email="up_su@example.jp", password="pw"
        )
        member = User.objects.create_user(username="up_member", password="x")
        outsider = User.objects.create_user(username="up_outsider", password="x")
        acl = create_restricted_acl(su, name="移す前のACL", extra_viewers=[member])

        self.addCleanup(self._migrate_to_latest)
        old_apps = self._migrate(self.STAGE_1B)
        names = _table_names()
        self.assertTrue(set(OLD_TABLES) <= names)
        self.assertFalse(set(TABLES) & names)

        OldList = old_apps.get_model("schedules", "FacilityList")
        OldPref = old_apps.get_model("schedules", "FacilityListPreference")
        shown = OldList.objects.create(
            name="移す前の会議室", access_list_id=acl.pk, created_by_id=su.pk
        )
        hidden = OldList.objects.create(
            name="移す前の社用車", access_list_id=acl.pk, created_by_id=su.pk
        )
        pref = OldPref.objects.create(
            user_id=su.pk, facility_list_id=hidden.pk, is_hidden=True
        )

        content_type, _ = ContentType.objects.get_or_create(
            app_label="schedules", model="facilitylist"
        )
        permissions = [
            Permission.objects.get_or_create(
                content_type=content_type,
                codename=codename,
                defaults={"name": codename},
            )[0]
            for codename in CODENAMES
        ]
        group = Group.objects.create(name="upgrade_group")
        group.permissions.add(*permissions)
        member.user_permissions.add(permissions[0])

        self._migrate_to_latest()

        names = _table_names()
        self.assertTrue(set(TABLES) <= names)
        self.assertFalse(set(OLD_TABLES) & names)
        # 行がそのまま残る
        self.assertEqual(
            set(FacilityList.objects.values_list("pk", "name", "access_list_id")),
            {
                (shown.pk, "移す前の会議室", acl.pk),
                (hidden.pk, "移す前の社用車", acl.pk),
            },
        )
        moved = FacilityListPreference.objects.get(pk=pref.pk)
        self.assertEqual(
            (moved.user_id, moved.facility_list_id, moved.is_hidden),
            (su.pk, hidden.pk, True),
        )
        # 権限は作り直さず、同じ行が facilities になる
        self.assertEqual(
            {p.pk for p in group.permissions.all()}, {p.pk for p in permissions}
        )
        self.assertEqual(
            _perms(group.permissions),
            {("facilities", codename) for codename in CODENAMES},
        )
        self.assertEqual(
            _perms(member.user_permissions),
            {("facilities", "add_facilitylist")},
        )
        self.assertEqual(
            _facility_perms(Group.objects.get(name="list_admin").permissions),
            {("facilities", codename) for codename in CODENAMES},
        )
        # ACL の判定も変わらない
        self.assertEqual(
            set(AccessListService.accessible_facility_list_ids(member)),
            {shown.pk, hidden.pk},
        )
        self.assertFalse(AccessListService.accessible_facility_list_ids(outsider))
        # 画面で見える（非表示の設定も効く）
        self.client.force_login(su)
        url = reverse(LIST_SPEC_BY_KEY["facility_list"].list_url_name)
        page = self.client.get(url).content.decode()
        self.assertIn("移す前の会議室", page)
        self.assertNotIn("移す前の社用車", page)
        self.assertIn(
            "移す前の社用車",
            self.client.get(url, {"include_hidden": "1"}).content.decode(),
        )
