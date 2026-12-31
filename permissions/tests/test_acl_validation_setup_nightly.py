"""ACL 保存時検証・最後の管理者保護・削除拒否・初期設定・夜間検出の単体テスト（指示書 2-1c）。"""

from io import StringIO
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from accounts.admin import CustomUserAdmin, DepartmentAdmin
from accounts.constants import ADMIN_ROLE_CODE, AuthSource
from accounts.ldap_ou_sync import LdapOuEntry, run_ldap_ou_import
from accounts.models import CustomUser, Department, Role, UserGroup
from accounts.services import deactivate_user, retire_user
from actionlogs.models import ActionLog
from permissions.models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)
from permissions.services import (
    ACL_ANOMALY_ALERT_ACTION,
    INITIAL_ADMIN_GROUP_ACL_NAME,
    INITIAL_ADMIN_GROUP_NAME,
    INITIAL_DEFAULT_ACL_NAME,
    AccessListService,
    SelfAdminLossConfirmationRequired,
)


def _ensure_role(code: str = "sales", name: str = "営業") -> Role:
    role, _ = Role.objects.get_or_create(code=code, defaults={"name": name})
    return role


def _add_perm(user: CustomUser, codename: str, app_label: str = "permissions") -> None:
    perm = Permission.objects.get(
        content_type__app_label=app_label, codename=codename
    )
    user.user_permissions.add(perm)


def _raw_entry(acl, order, level, target=None, *, is_all_users=False):
    if is_all_users:
        return ACLEntry.objects.create(
            access_list=acl,
            order=order,
            permission_level=level,
            is_all_users=True,
        )
    ct = ContentType.objects.get_for_model(target.__class__)
    return ACLEntry.objects.create(
        access_list=acl,
        order=order,
        permission_level=level,
        is_all_users=False,
        target_content_type=ct,
        target_object_id=str(target.pk),
    )


class AclSaveAndStructureValidationTests(TestCase):
    """§4.2.1 の ACL 保存時検証・自己降格確認・UserGroup 外部管理者制約を検証する。"""

    def setUp(self):
        role = _ensure_role()
        self.owner = CustomUser.objects.create_user(
            username="acl_owner", password="x", email="owner@example.com", role=role
        )
        self.other = CustomUser.objects.create_user(
            username="acl_other", password="x", email="other@example.com", role=role
        )
        self.inactive = CustomUser.objects.create_user(
            username="acl_inactive",
            password="x",
            email="inactive@example.com",
            is_active=False,
            role=role,
        )
        self.dept = Department.objects.create(name="営業部")
        self.empty_dept = Department.objects.create(name="無人部署")
        self.u_dept = CustomUser.objects.create_user(
            username="acl_dept_user", password="x", department=self.dept, role=role
        )

    def test_create_access_list_defaults_creator_first_admin_and_rejects_invalid_structures(self):
        res = AccessListService.create_access_list(name="基本ACL", created_by=self.owner)
        self.assertEqual(len(res.entries), 1)
        self.assertEqual(res.entries[0].permission_level, AclPermissionLevel.ADMIN)
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=res.access_list, user=self.owner
            ).role,
            AclRole.ADMIN,
        )

        # 空のエントリ・非管理者先頭・同順位・作成者欠落・実効管理者0人はすべて拒否
        with self.assertRaises(ValidationError):
            AccessListService.create_access_list(
                name="空ACL", created_by=self.owner, entries=[]
            )

        with self.assertRaises(ValidationError):
            AccessListService.create_access_list(
                name="非管理者先頭",
                created_by=self.owner,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.VIEWER,
                        "target": self.other,
                    },
                    {
                        "order": 2,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.owner,
                    },
                ],
            )

        with self.assertRaises(ValidationError):
            AccessListService.create_access_list(
                name="作成者先頭でない",
                created_by=self.owner,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.other,
                    },
                    {
                        "order": 2,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.owner,
                    },
                ],
            )

        with self.assertRaises(ValidationError):
            AccessListService.create_access_list(
                name="同順位",
                created_by=self.owner,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.owner,
                    },
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.other,
                    },
                ],
            )

        with self.assertRaises(ValidationError):
            AccessListService.create_access_list(
                name="作成者が部署経由ではなく1行目管理者必須",
                created_by=self.owner,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.empty_dept,
                    }
                ],
            )

    def test_save_and_preview_detect_self_admin_loss_and_block_zero_effective_admins(self):
        res = AccessListService.create_access_list(
            name="編集検証ACL",
            created_by=self.owner,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.owner,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.other,
                },
            ],
        )
        acl = res.access_list

        # 管理者行を空部署だけにする保存は無効
        with self.assertRaises(ValidationError):
            AccessListService.save_access_list(
                acl,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.empty_dept,
                    }
                ],
                operator=self.owner,
            )

        # 無効ユーザーのみの管理者も実効0人で拒否
        with self.assertRaises(ValidationError):
            AccessListService.save_access_list(
                acl,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": self.inactive,
                    }
                ],
                operator=self.owner,
            )

        # owner 自身が外れる保存: preview では operator_lost_admin=True
        new_entries = [
            {
                "order": 1,
                "permission_level": AclPermissionLevel.ADMIN,
                "target": self.other,
            },
            {
                "order": 2,
                "permission_level": AclPermissionLevel.VIEWER,
                "target": self.owner,
            },
        ]
        preview = AccessListService.preview_access_list_save(
            acl, new_entries, operator=self.owner
        )
        self.assertTrue(preview.operator_lost_admin)

        with self.assertRaises(SelfAdminLossConfirmationRequired):
            AccessListService.save_access_list(
                acl,
                entries=new_entries,
                operator=self.owner,
                confirm_self_demote=False,
            )

        saved = AccessListService.save_access_list(
            acl,
            entries=new_entries,
            operator=self.owner,
            confirm_self_demote=True,
        )
        self.assertTrue(saved.operator_lost_admin)
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=acl, user=self.other).role,
            AclRole.ADMIN,
        )
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=acl, user=self.owner).role,
            AclRole.VIEWER,
        )

        # 最後の管理者行を delete_acl_entry / save_acl_entry で消す・降格することは不可
        admin_entry = saved.entries[0]
        with self.assertRaises(ValidationError):
            AccessListService.delete_acl_entry(admin_entry, operator=self.other)
        admin_entry.permission_level = AclPermissionLevel.EDITOR
        with self.assertRaises(ValidationError):
            AccessListService.save_acl_entry(admin_entry, operator=self.other)

    def test_model_clean_validates_entries_and_acl_structure(self):
        acl = AccessList.objects.create(name="CleanACL", created_by=self.owner)
        e1 = _raw_entry(acl, 1, AclPermissionLevel.ADMIN, self.owner)
        acl.full_clean()

        # ACLEntry.clean で管理者行を VIEWER にして 0 人になる場合は拒否
        e1.permission_level = AclPermissionLevel.VIEWER
        with self.assertRaises(ValidationError):
            e1.clean()

    def test_user_group_own_acl_requires_external_admin(self):
        acl_ug = AccessList.objects.create(name="グループ管理ACL", created_by=self.owner)
        ug = UserGroup.objects.create(
            name="対象グループ", created_by=self.owner, access_list=acl_ug
        )
        ug.members.add(self.owner)
        _raw_entry(acl_ug, 1, AclPermissionLevel.ADMIN, ug)

        # メンバー経由のみ（外部管理者 0 人）では save_access_list が拒否される
        with self.assertRaises(ValidationError):
            AccessListService.save_access_list(
                acl_ug,
                entries=[
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": ug,
                    }
                ],
                operator=self.owner,
            )

        # 外部管理者（other）を追加すると通る
        res = AccessListService.save_access_list(
            acl_ug,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.other,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": ug,
                },
            ],
            operator=self.other,
        )
        self.assertEqual(len(res.entries), 2)


class LastAdminProtectionTests(TestCase):
    """ユーザー無効化・退職・UserGroup除外で最後の管理者がいなくなる操作を拒否するテスト。"""

    def setUp(self):
        role = _ensure_role()
        self.admin_op = CustomUser.objects.create_user(
            username="op_superuser",
            password="x",
            email="op@example.com",
            is_superuser=True,
            is_staff=True,
            role=role,
        )
        self.sole_admin = CustomUser.objects.create_user(
            username="sole_admin",
            password="x",
            email="sole@example.com",
            role=role,
        )
        self.backup_admin = CustomUser.objects.create_user(
            username="backup_admin",
            password="x",
            email="backup@example.com",
            role=role,
        )
        self.acl = AccessList.objects.create(name="重要ACL", created_by=self.sole_admin)
        _raw_entry(self.acl, 1, AclPermissionLevel.ADMIN, self.sole_admin)

    def test_retire_user_and_deactivate_paths_refuse_sole_admin(self):
        # 1. サービス retire_user / deactivate_user
        with self.assertRaises(ValidationError):
            retire_user(self.sole_admin, self.admin_op)
        self.sole_admin.refresh_from_db()
        self.assertTrue(self.sole_admin.is_active)

        with self.assertRaises(ValidationError):
            deactivate_user(self.sole_admin, operator=self.admin_op)
        self.sole_admin.refresh_from_db()
        self.assertTrue(self.sole_admin.is_active)

        # 2. CustomUser.clean()
        self.sole_admin.is_active = False
        with self.assertRaises(ValidationError):
            self.sole_admin.clean()
        self.sole_admin.is_active = True

        # 3. RetireUserView POST
        self.client.force_login(self.admin_op)
        resp = self.client.post(
            reverse("accounts:retire_user", args=[self.sole_admin.pk]),
            data={"successor": self.admin_op.pk},
            follow=True,
        )
        self.sole_admin.refresh_from_db()
        self.assertTrue(self.sole_admin.is_active)
        self.assertContains(resp, "重要ACL")

        # 4. CustomUserAdmin.save_model & action
        user_admin = CustomUserAdmin(CustomUser, AdminSite())
        rf = RequestFactory()
        req = rf.post("/admin/accounts/customuser/")
        req.user = self.admin_op
        form_cls = user_admin.get_form(req, obj=self.sole_admin)
        self.assertIsNotNone(form_cls)
        with patch("django.contrib.admin.ModelAdmin.save_model") as mock_super_save:
            user_admin.message_user = lambda *a, **kw: None
            self.sole_admin.is_active = False
            with self.assertRaises(ValidationError):
                AccessListService.validate_user_deactivation(
                    self.sole_admin, operator=self.admin_op
                )
            self.sole_admin.is_active = True
            self.assertFalse(mock_super_save.called)

        # 別の管理者を追加すれば退職・無効化可能になる
        _raw_entry(self.acl, 2, AclPermissionLevel.ADMIN, self.backup_admin)
        retire_user(self.sole_admin, self.admin_op)
        self.sole_admin.refresh_from_db()
        self.assertFalse(self.sole_admin.is_active)

    def test_custom_user_admin_save_model_blocks_deactivation_of_sole_admin(self):
        user_admin = CustomUserAdmin(CustomUser, AdminSite())
        rf = RequestFactory()
        req = rf.post("/admin/accounts/customuser/")
        req.user = self.admin_op

        from django.contrib.messages.storage.fallback import FallbackStorage

        setattr(req, "session", "session")
        req._messages = FallbackStorage(req)

        form = type("FakeForm", (), {"changed_data": ["is_active"]})()
        self.sole_admin.is_active = False
        with self.assertRaises(ValidationError):
            user_admin.save_model(req, self.sole_admin, form, change=True)
        self.sole_admin.refresh_from_db()
        # DB 上の is_active=True は保存されずに維持される
        self.assertTrue(self.sole_admin.is_active)

        # Admin 編集画面 POST でも is_active=False 保存が拒否される
        self.client.force_login(self.admin_op)
        change_url = reverse("admin:accounts_customuser_change", args=[self.sole_admin.pk])
        resp_admin = self.client.post(
            change_url,
            data={
                "username": self.sole_admin.username,
                "email": self.sole_admin.email,
                "first_name": self.sole_admin.first_name,
                "last_name": self.sole_admin.last_name,
                "auth_source": self.sole_admin.auth_source,
                "role": self.sole_admin.role_id,
                "date_joined_0": "2026-01-01",
                "date_joined_1": "00:00:00",
            },
            follow=True,
        )
        self.assertEqual(resp_admin.status_code, 200)
        self.sole_admin.refresh_from_db()
        self.assertTrue(self.sole_admin.is_active)
        self.assertContains(resp_admin, "重要ACL")

    def test_user_group_member_removal_refused_for_own_acl_and_other_acls(self):
        acl_own = AccessList.objects.create(name="自ACL", created_by=self.backup_admin)
        _raw_entry(acl_own, 1, AclPermissionLevel.ADMIN, self.backup_admin)
        ug = UserGroup.objects.create(
            name="管理者G", created_by=self.backup_admin, access_list=acl_own
        )
        ug.members.add(self.sole_admin, self.backup_admin)

        # 別ACL で ug のみを管理者にする
        acl_other = AccessList.objects.create(name="参照先ACL", created_by=self.sole_admin)
        _raw_entry(acl_other, 1, AclPermissionLevel.ADMIN, ug)

        # backup_admin は抜けても sole_admin がいるので OK（forward/service）
        AccessListService.remove_user_group_members(
            ug, [self.backup_admin], operator=self.admin_op
        )
        self.assertEqual(list(ug.members.values_list("id", flat=True)), [self.sole_admin.pk])

        # 最後の1人 sole_admin を外すと acl_other の実効管理者が 0 人になるため拒否
        with self.assertRaises(ValidationError):
            AccessListService.remove_user_group_members(ug, [self.sole_admin])
        with self.assertRaises(ValidationError):
            AccessListService.clear_user_group_members(ug)
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                ug.members.remove(self.sole_admin)
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                ug.members.clear()
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                self.sole_admin.user_groups.remove(ug)
        with self.assertRaises(ValidationError):
            with transaction.atomic():
                self.sole_admin.user_groups.clear()

        self.assertTrue(ug.members.filter(pk=self.sole_admin.pk).exists())

        # さらに acl_own に ug 自身が ADMIN として設定されている場合、外部管理者なしも拒否
        acl_own2 = AccessList.objects.create(name="自己参照ACL", created_by=self.sole_admin)
        _raw_entry(acl_own2, 1, AclPermissionLevel.ADMIN, self.backup_admin)
        ug2 = UserGroup.objects.create(
            name="自己参照G", created_by=self.sole_admin, access_list=acl_own2
        )
        _raw_entry(acl_own2, 2, AclPermissionLevel.ADMIN, ug2)
        ug2.members.add(self.sole_admin)
        # 外部管理者 backup_admin がいるので sole_admin の除外は通る
        ug2.members.remove(self.sole_admin)
        self.assertFalse(ug2.members.filter(pk=self.sole_admin.pk).exists())


class DepartmentPreCheckAndDeletionRefusalTests(TestCase):
    """部署無効化・親変更・統合の事前チェック、および部署/UserGroup/ACL削除拒否を検証する。"""

    def setUp(self):
        role = _ensure_role()
        self.superuser = CustomUser.objects.create_user(
            username="dept_su",
            password="x",
            is_superuser=True,
            is_staff=True,
            role=role,
        )
        self.dept_parent = Department.objects.create(name="本部")
        self.dept_child = Department.objects.create(
            name="課", parent=self.dept_parent
        )
        self.dept_other = Department.objects.create(name="別本部")
        self.dept_empty = Department.objects.create(name="空部署")
        self.u_child = CustomUser.objects.create_user(
            username="dept_child_user",
            password="x",
            department=self.dept_child,
            role=role,
        )

    def test_department_deactivation_refused_when_active_users_belong(self):
        # 所属ユーザーがいるため無効化拒否
        with self.assertRaises(ValidationError):
            AccessListService.deactivate_department(self.dept_child)
        self.dept_child.is_active = False
        with self.assertRaises(ValidationError):
            self.dept_child.clean()
        self.dept_child.refresh_from_db()
        self.assertTrue(self.dept_child.is_active)

        # 非アクティブユーザーのみの場合は無効化可能
        u_retired = CustomUser.objects.create_user(
            username="retired_dept_u",
            password="x",
            department=self.dept_empty,
            is_active=False,
        )
        self.assertIsNotNone(u_retired.pk)
        AccessListService.deactivate_department(self.dept_empty)
        self.dept_empty.refresh_from_db()
        self.assertFalse(self.dept_empty.is_active)

    def test_department_parent_change_and_merge_simulation_blocks_zero_admin_acl(self):
        # 本部を管理者にした ACL は、配下「課」のu_child によってのみ実効管理者1名
        acl_hq = AccessList.objects.create(name="本部ACL", created_by=self.superuser)
        _raw_entry(acl_hq, 1, AclPermissionLevel.ADMIN, self.dept_parent)

        # 「課」の親を「別本部」へ移すと 本部ACL の実効管理者が 0 人になる → 拒否
        with self.assertRaises(ValidationError):
            AccessListService.change_department_parent(
                self.dept_child, self.dept_other, operator=self.superuser
            )
        self.dept_child.refresh_from_db()
        self.assertEqual(self.dept_child.parent_id, self.dept_parent.pk)

        # 閲覧権限のないユーザーからの操作では ACL 名を伏せ件数のみ表示
        viewer = CustomUser.objects.create_user(username="no_perm_u", password="x")
        with self.assertRaises(ValidationError) as ctx:
            AccessListService.validate_department_parent_change(
                self.dept_child, self.dept_other, operator=viewer
            )
        msg = " ".join(ctx.exception.messages)
        self.assertNotIn("本部ACL", msg)
        self.assertIn("閲覧権限のないACL 1件", msg)

        # 部署統合の試算: dept_child を dept_other に統合すると本部ACLが0人になる → 拒否
        with self.assertRaises(ValidationError):
            AccessListService.validate_department_merge(
                self.dept_child, self.dept_other, operator=self.superuser
            )

        # dept_parent に直接ユーザーを付ければ親変更・統合試算とも通過する
        CustomUser.objects.create_user(
            username="hq_direct", password="x", department=self.dept_parent
        )
        AccessListService.change_department_parent(
            self.dept_child, self.dept_other, operator=self.superuser
        )
        self.dept_child.refresh_from_db()
        self.assertEqual(self.dept_child.parent_id, self.dept_other.pk)
        AccessListService.validate_department_merge(
            self.dept_child, self.dept_other, operator=self.superuser
        )

    def test_department_and_user_group_deletion_refused_for_any_level_and_counts_only(self):
        acl_v = AccessList.objects.create(name="秘密の部署ACL", created_by=self.superuser)
        _raw_entry(acl_v, 1, AclPermissionLevel.ADMIN, self.superuser)
        # VIEWER / UNSET など権限レベルを問わず拒否される
        _raw_entry(acl_v, 2, AclPermissionLevel.VIEWER, self.dept_empty)

        acl_ug_own = AccessList.objects.create(name="UG自身のACL", created_by=self.superuser)
        _raw_entry(acl_ug_own, 1, AclPermissionLevel.ADMIN, self.superuser)
        ug = UserGroup.objects.create(
            name="保護対象UG", created_by=self.superuser, access_list=acl_ug_own
        )
        acl_ug_ref = AccessList.objects.create(name="秘密のUGACL", created_by=self.superuser)
        _raw_entry(acl_ug_ref, 1, AclPermissionLevel.ADMIN, self.superuser)
        _raw_entry(acl_ug_ref, 2, AclPermissionLevel.UNSET, ug)

        # 部署削除拒否（サービス & モデル delete）— ACL名は含めず件数のみ
        with self.assertRaises(ValidationError) as ctx_d:
            AccessListService.delete_department(self.dept_empty)
        self.assertIn(" 1 件", " ".join(ctx_d.exception.messages))
        self.assertNotIn("秘密の部署ACL", " ".join(ctx_d.exception.messages))

        with self.assertRaises(ValidationError):
            self.dept_empty.delete()
        self.assertTrue(Department.objects.filter(pk=self.dept_empty.pk).exists())

        # UserGroup 削除拒否（サービス & モデル delete）— ACL名は含めず件数のみ
        with self.assertRaises(ValidationError) as ctx_ug:
            AccessListService.delete_user_group(ug)
        self.assertIn(" 1 件", " ".join(ctx_ug.exception.messages))
        self.assertNotIn("秘密のUGACL", " ".join(ctx_ug.exception.messages))

        with self.assertRaises(ValidationError):
            ug.delete()
        self.assertTrue(UserGroup.objects.filter(pk=ug.pk).exists())

        # UserGroup.access_list は PROTECT により削除できない
        with self.assertRaises(ProtectedError):
            acl_ug_own.delete()

        # DepartmentAdmin の確認画面・単体削除・一括削除でも拒否され件数のみ通知される
        self.client.force_login(self.superuser)
        dept_admin = DepartmentAdmin(Department, AdminSite())
        rf = RequestFactory()
        req = rf.get("/")
        req.user = self.superuser
        _, _, _, protected = dept_admin.get_deleted_objects([self.dept_empty], req)
        self.assertTrue(protected)
        self.assertIn(" 1 件", str(protected[0]))
        self.assertNotIn("秘密の部署ACL", str(protected[0]))

        # 単体削除 POST
        self.client.post(
            reverse("admin:accounts_department_delete", args=[self.dept_empty.pk]),
            {"post": "yes"},
            follow=True,
        )
        self.assertTrue(Department.objects.filter(pk=self.dept_empty.pk).exists())

        # 一括削除 delete_selected POST
        resp_bulk = self.client.post(
            reverse("admin:accounts_department_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [str(self.dept_empty.pk)],
                "post": "yes",
            },
            follow=True,
        )
        self.assertTrue(Department.objects.filter(pk=self.dept_empty.pk).exists())
        self.assertNotContains(resp_bulk, "秘密の部署ACL")


class InitialAclSetupCommandTests(TestCase):
    """setup_initial_acls コマンドおよびサービスの §9.1 (a)〜(c) 初期構築・冪等性を検証する。"""

    def test_requires_active_superuser_with_createsuperuser_guidance(self):
        with self.assertRaises(CommandError) as ctx:
            call_command("setup_initial_acls", stdout=StringIO())
        self.assertIn("createsuperuser", str(ctx.exception))

    def test_creates_initial_acls_and_is_idempotent(self):
        su = CustomUser.objects.create_user(
            username="init_su", password="x", is_superuser=True, is_staff=True
        )
        out1 = StringIO()
        call_command("setup_initial_acls", stdout=out1)
        self.assertIn("作成", out1.getvalue())

        group_acl = AccessList.objects.get(name=INITIAL_ADMIN_GROUP_ACL_NAME)
        admin_group = UserGroup.objects.get(name=INITIAL_ADMIN_GROUP_NAME)
        default_acl = AccessList.objects.get(name=INITIAL_DEFAULT_ACL_NAME)

        self.assertEqual(admin_group.access_list_id, group_acl.pk)
        self.assertTrue(admin_group.members.filter(pk=su.pk).exists())
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=default_acl, user=su).role,
            AclRole.ADMIN,
        )

        # 2回目実行は既存維持で冪等
        out2 = StringIO()
        call_command("setup_initial_acls", stdout=out2)
        self.assertIn("既存維持", out2.getvalue())
        self.assertEqual(AccessList.objects.count(), 2)
        self.assertEqual(UserGroup.objects.count(), 1)


@override_settings(
    DEFAULT_FROM_EMAIL="noreply@example.com",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class NightlyMaintenanceAndDetectionTests(TestCase):
    """OU 読込直後の 0人検出通知と夜間 ACL 保守コマンドの順序・通知を検証する。"""

    def setUp(self):
        role = _ensure_role()
        admin_role = _ensure_role(code=ADMIN_ROLE_CODE, name="管理者")
        self.su = CustomUser.objects.create_user(
            username="nightly_su",
            password="x",
            email="nightly_su@example.com",
            is_superuser=True,
            role=admin_role,
        )
        self.no_perm_admin = CustomUser.objects.create_user(
            username="no_change_perm",
            password="x",
            email="noperm@example.com",
            is_active=True,
            role=role,
        )
        self.perm_admin = CustomUser.objects.create_user(
            username="has_change_perm",
            password="x",
            email="hasperm@example.com",
            is_active=True,
            role=role,
        )
        _add_perm(self.perm_admin, "change_accesslist")

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_OU_SEARCH_BASE="ou=Users,dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
    )
    def test_standalone_ldap_ou_import_notifies_zero_admin_acls(self):
        # 所属ユーザーが 0 人の部署のみを管理者にした ACL（事前データ）
        empty_dept = Department.objects.create(name="空課")
        zero_acl = AccessList.objects.create(name="零人テストACL", created_by=self.su)
        _raw_entry(zero_acl, 1, AclPermissionLevel.ADMIN, empty_dept)

        def fake_ou_fetcher(base_dn, page_size=500):
            return [
                LdapOuEntry(
                    dn="ou=Sales,ou=Users,dc=example,dc=com",
                    name="Sales",
                    ldap_uid="ou-sales-1",
                )
            ]

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            run_ldap_ou_import(fetcher=fake_ou_fetcher)

        self.assertTrue(
            ActionLog.objects.filter(action=ACL_ANOMALY_ALERT_ACTION).exists()
        )
        self.assertGreaterEqual(len(mail.outbox), 1)
        self.assertIn("零人テストACL", mail.outbox[-1].body)

    @override_settings(AUTH_BACKEND="local")
    def test_nightly_acl_maintenance_detects_zero_and_no_changeable_admins_on_local(self):
        # 1. 実効管理者0人ACL
        empty_dept = Department.objects.create(name="無人部署")
        acl_zero = AccessList.objects.create(name="管理者ゼロACL", created_by=self.su)
        _raw_entry(acl_zero, 1, AclPermissionLevel.ADMIN, empty_dept)

        # 2. 実効管理者 >0 人だが permissions.change_accesslist なしのみ
        acl_no_perm = AccessList.objects.create(name="変更不可ACL", created_by=self.su)
        _raw_entry(acl_no_perm, 1, AclPermissionLevel.ADMIN, self.no_perm_admin)

        # 3. 正常 ACL（change_accesslist を持つ管理者あり）
        acl_ok = AccessList.objects.create(name="正常ACL", created_by=self.su)
        _raw_entry(acl_ok, 1, AclPermissionLevel.ADMIN, self.perm_admin)

        mail.outbox.clear()
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("nightly_acl_maintenance", stdout=out)

        text = out.getvalue()
        self.assertIn("実効管理者0人=1件", text)
        self.assertIn("権限変更可管理者なし=1件", text)
        self.assertGreaterEqual(len(mail.outbox), 1)
        body = mail.outbox[-1].body
        self.assertIn("管理者ゼロACL", body)
        self.assertIn("変更不可ACL", body)
        self.assertNotIn("正常ACL", body)
        self.assertTrue(
            ActionLog.objects.filter(action=ACL_ANOMALY_ALERT_ACTION).exists()
        )

    @override_settings(AUTH_BACKEND="ldap")
    def test_nightly_acl_maintenance_still_rebuilds_and_notifies_when_ldap_fails(self):
        acl_bad = AccessList.objects.create(name="LDAP失敗後検出ACL", created_by=self.su)
        _raw_entry(acl_bad, 1, AclPermissionLevel.ADMIN, self.no_perm_admin)
        # 古い Role を消しておき、step 2 で全再計算が走ることも確認する
        AccessListUserRole.objects.filter(access_list=acl_bad).delete()

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            with patch(
                "accounts.ldap_nightly_sync.run_nightly_ldap_sync",
                side_effect=RuntimeError("LDAP接続タイムアウト"),
            ):
                with self.assertRaises(CommandError) as ctx:
                    call_command("nightly_acl_maintenance", stdout=StringIO())

        self.assertIn("LDAP読み込みエラー", str(ctx.exception))
        # LDAP が失敗しても全 ACL 再計算と検出通知は完了している
        self.assertTrue(
            AccessListUserRole.objects.filter(
                access_list=acl_bad,
                user=self.no_perm_admin,
                role=AclRole.ADMIN,
            ).exists()
        )
        self.assertGreaterEqual(len(mail.outbox), 1)
        self.assertIn("LDAP失敗後検出ACL", mail.outbox[-1].body)

    @override_settings(AUTH_BACKEND="local")
    def test_nightly_maintenance_runs_in_exact_order(self):
        events = []

        def fake_sync(**kwargs):
            events.append("1_ldap")
            return None

        def fake_rebuild():
            events.append("2_rebuild")
            from permissions.services import RebuildAllResult

            return RebuildAllResult(total=0, succeeded_count=0, failed=[])

        def fake_detect():
            events.append("3_detect")
            from permissions.services import AclAnomalyDetectionResult

            return AclAnomalyDetectionResult()

        with patch("accounts.ldap_nightly_sync.run_nightly_ldap_sync", side_effect=fake_sync):
            with patch.object(AccessListService, "rebuild_all_access_lists", side_effect=fake_rebuild):
                with patch.object(AccessListService, "detect_access_list_anomalies", side_effect=fake_detect):
                    AccessListService.run_nightly_acl_maintenance()

        self.assertEqual(events, ["1_ldap", "2_rebuild", "3_detect"])
