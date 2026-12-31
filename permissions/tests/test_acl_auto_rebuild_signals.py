"""ACL 権限自動再計算（シグナル・LDAPまとめ再計算・失敗時ハンドリング）の単体テスト（指示書 2-1b）。"""

from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from django.contrib.auth.models import update_last_login
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.constants import ADMIN_ROLE_CODE, AuthSource
from accounts.ldap_nightly_sync import LdapUserRecord, run_nightly_ldap_sync
from accounts.ldap_ou_sync import LDAP_OU_IMPORTED_ACTION, LdapOuEntry, run_ldap_ou_import
from accounts.ldap_sync import sync_ldap_user
from accounts.models import CustomUser, Department, Role, UserGroup
from accounts.services import retire_user
from actionlogs.models import ActionLog
from permissions.models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)
from permissions.services import ACL_REBUILD_FAILED_ACTION, AccessListService


def _entry_for(acl, order, level, target_obj, *, entry_id=None):
    ct = ContentType.objects.get_for_model(target_obj.__class__)
    kwargs = {
        "access_list": acl,
        "order": order,
        "permission_level": level,
        "is_all_users": False,
        "target_content_type": ct,
        "target_object_id": str(target_obj.pk),
    }
    if entry_id is not None:
        kwargs["id"] = entry_id
    return ACLEntry.objects.create(**kwargs)


def _all_users_entry(acl, order, level):
    return ACLEntry.objects.create(
        access_list=acl,
        order=order,
        permission_level=level,
        is_all_users=True,
        target_content_type=None,
        target_object_id="",
    )


def _role_map(acl):
    return dict(
        AccessListUserRole.objects.filter(access_list=acl).values_list("user_id", "role")
    )


class AclAutoRebuildSignalsTests(TestCase):
    """§6.1 / §6.2 のイベント駆動自動再計算（増える側・消える側・重複排除・順序）の検証。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.owner = CustomUser.objects.create_user(
            username="sig_owner", password="x", is_active=True, role=viewer_role
        )
        self.dept_hq = Department.objects.create(name="本社")
        self.dept_a = Department.objects.create(name="営業部A", parent=self.dept_hq)
        self.dept_a_sub = Department.objects.create(name="営業一課", parent=self.dept_a)
        self.dept_b = Department.objects.create(name="開発部B", parent=self.dept_hq)

        self.u1 = CustomUser.objects.create_user(
            username="sig_u1", password="x", department=self.dept_a_sub, is_active=True
        )
        self.u2 = CustomUser.objects.create_user(
            username="sig_u2", password="x", department=self.dept_b, is_active=True
        )
        self.u_no_dept = CustomUser.objects.create_user(
            username="sig_nodept", password="x", department=None, is_active=True
        )

    def test_acl_and_entry_create_update_delete_recalculates(self):
        """AccessList と ACLEntry の作成・更新・削除で自動再計算されること。"""
        acl = AccessList.objects.create(name="エントリ連動ACL", created_by=self.owner)
        self.assertEqual(_role_map(acl), {})

        # 作成 → 増える
        e1 = _entry_for(acl, 1, AclPermissionLevel.VIEWER, self.u1)
        self.assertEqual(_role_map(acl), {self.u1.pk: AclRole.VIEWER})

        # 変更 → 権限レベル変更（昇格・降格）
        e1.permission_level = AclPermissionLevel.ADMIN
        e1.save()
        self.assertEqual(_role_map(acl), {self.u1.pk: AclRole.ADMIN})

        # 別 ACL へ移動 → 元の ACL から消えて新しい ACL に増える
        acl2 = AccessList.objects.create(name="移動先ACL", created_by=self.owner)
        e1.access_list = acl2
        e1.save()
        self.assertEqual(_role_map(acl), {})
        self.assertEqual(_role_map(acl2), {self.u1.pk: AclRole.ADMIN})

        # 削除 → 消える
        e1.delete()
        self.assertEqual(_role_map(acl2), {})

        # AccessList 更新・削除もエラーなく動作
        acl2.name = "更新後ACL"
        acl2.save()
        acl2.delete()

    def test_user_creation_transfer_retire_reinstate_and_last_login_guard(self):
        """ユーザー作成・異動（前後両方）・退職・復職の即時反映と last_login 更新時非発火を検証。"""
        acl_low = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000010"),
            name="A部ACL",
            created_by=self.owner,
        )
        acl_mid = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000020"),
            name="B部ACL",
            created_by=self.owner,
        )
        acl_all = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000030"),
            name="全社ACL",
            created_by=self.owner,
        )
        acl_user = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000040"),
            name="個人ACL",
            created_by=self.owner,
        )

        _entry_for(acl_low, 1, AclPermissionLevel.EDITOR, self.dept_a)
        _entry_for(acl_mid, 1, AclPermissionLevel.VIEWER, self.dept_b)
        _all_users_entry(acl_all, 1, AclPermissionLevel.VIEWER)

        # 1. 新規ユーザー作成（dept_a 所属 + 全ユーザー）→ 両方へ即時反映
        u_new = CustomUser.objects.create_user(
            username="sig_unew", password="x", department=self.dept_a, is_active=True
        )
        self.assertEqual(_role_map(acl_low)[u_new.pk], AclRole.EDITOR)
        self.assertEqual(_role_map(acl_all)[u_new.pk], AclRole.VIEWER)
        self.assertNotIn(u_new.pk, _role_map(acl_mid))

        # 2. 部署異動（dept_a -> dept_b）：前後の両方が ID 昇順・重複なしで 1 回ずつ再計算される
        called_ids = []
        real_rebuild = AccessListService.rebuild_for_access_list_id

        def tracking_rebuild(acl_id, *, dept_tree=None):
            called_ids.append(acl_id)
            return real_rebuild(acl_id, dept_tree=dept_tree)

        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=tracking_rebuild,
        ):
            u_new.department = self.dept_b
            u_new.save()

        self.assertEqual(called_ids, [acl_low.pk, acl_mid.pk])
        self.assertNotIn(u_new.pk, _role_map(acl_low))
        self.assertEqual(_role_map(acl_mid)[u_new.pk], AclRole.VIEWER)

        # 3. 個人ACL と UserGroup にも追加してから退職（retire_user / is_active=False）
        #    ※ 2-1c により最後の管理者は退職拒否されるため、別管理者を1名残して検証する
        _entry_for(acl_user, 1, AclPermissionLevel.ADMIN, u_new)
        _entry_for(acl_user, 2, AclPermissionLevel.ADMIN, self.owner)
        ug = UserGroup.objects.create(name="G1", created_by=self.owner, access_list=acl_mid)
        ug.members.add(u_new)
        self.assertEqual(_role_map(acl_user)[u_new.pk], AclRole.ADMIN)
        self.assertEqual(_role_map(acl_mid)[u_new.pk], AclRole.VIEWER)

        retire_user(u_new, self.owner)
        self.assertNotIn(u_new.pk, _role_map(acl_mid))
        self.assertNotIn(u_new.pk, _role_map(acl_all))
        self.assertNotIn(u_new.pk, _role_map(acl_user))

        # 4. 復職（is_active=False -> True）→ 全対象 ACL に権限が戻る
        u_new.is_active = True
        u_new.save()
        self.assertEqual(_role_map(acl_mid)[u_new.pk], AclRole.VIEWER)
        self.assertEqual(_role_map(acl_all)[u_new.pk], AclRole.VIEWER)
        self.assertEqual(_role_map(acl_user)[u_new.pk], AclRole.ADMIN)

        # 5. last_login 更新や無関係フィールド更新では再計算が発火しないこと
        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=AssertionError("last_login update must not trigger ACL rebuild"),
        ):
            update_last_login(None, u_new)
            u_new.last_login = timezone.now()
            u_new.save(update_fields=["last_login"])
            u_new.first_name = "太郎"
            u_new.save()

    def test_user_group_members_both_directions_add_remove_clear_and_delete(self):
        """UserGroup メンバー変更（順・逆方向、追加・除外・全解除）および UserGroup 削除で追従すること。"""
        acl_1 = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
            name="UG_ACL_1",
            created_by=self.owner,
        )
        acl_2 = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
            name="UG_ACL_2",
            created_by=self.owner,
        )
        ug1 = UserGroup.objects.create(name="UG1", created_by=self.owner, access_list=acl_1)
        ug2 = UserGroup.objects.create(name="UG2", created_by=self.owner, access_list=acl_2)
        _entry_for(acl_1, 1, AclPermissionLevel.EDITOR, ug1)
        _entry_for(acl_2, 1, AclPermissionLevel.VIEWER, ug2)

        # 順方向: add / remove / clear
        ug1.members.add(self.u1, self.u2)
        self.assertEqual(
            _role_map(acl_1),
            {self.u1.pk: AclRole.EDITOR, self.u2.pk: AclRole.EDITOR},
        )
        ug1.members.remove(self.u1)
        self.assertEqual(_role_map(acl_1), {self.u2.pk: AclRole.EDITOR})
        ug1.members.clear()
        self.assertEqual(_role_map(acl_1), {})

        # 逆方向: user.user_groups.add / remove / clear
        self.u1.user_groups.add(ug1, ug2)
        self.assertEqual(_role_map(acl_1), {self.u1.pk: AclRole.EDITOR})
        self.assertEqual(_role_map(acl_2), {self.u1.pk: AclRole.VIEWER})

        self.u1.user_groups.remove(ug1)
        self.assertEqual(_role_map(acl_1), {})
        self.assertEqual(_role_map(acl_2), {self.u1.pk: AclRole.VIEWER})

        self.u1.user_groups.add(ug1)
        called_ids = []
        real_rebuild = AccessListService.rebuild_for_access_list_id

        def track(acl_id, *, dept_tree=None):
            called_ids.append(acl_id)
            return real_rebuild(acl_id, dept_tree=dept_tree)

        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=track,
        ):
            self.u1.user_groups.clear()

        self.assertEqual(called_ids, [acl_1.pk, acl_2.pk])
        self.assertEqual(_role_map(acl_1), {})
        self.assertEqual(_role_map(acl_2), {})

        # UserGroup 削除（検証を迂回したフォールバック経路）→ ACLEntry が消えて再計算される
        ug1.members.add(self.u2)
        self.assertEqual(_role_map(acl_1), {self.u2.pk: AclRole.EDITOR})
        with patch.object(AccessListService, "validate_user_group_deletion", return_value=None):
            ug1.delete()
        self.assertFalse(ACLEntry.objects.filter(target_object_id=str(ug1.pk)).exists())
        self.assertEqual(_role_map(acl_1), {})

    def test_department_parent_change_deactivation_and_deletion(self):
        """部署の親変更（祖先チェーン前後両方）・無効化・削除（所属空ユーザーの権限消滅＋行削除）を検証。"""
        dept_div_old = Department.objects.create(name="旧本部", parent=self.dept_hq)
        dept_div_new = Department.objects.create(name="新本部", parent=self.dept_hq)
        dept_team = Department.objects.create(name="直属課", parent=dept_div_old)
        dept_leaf = Department.objects.create(name="配下係", parent=dept_team)
        u_leaf = CustomUser.objects.create_user(
            username="u_leaf", password="x", department=dept_leaf, is_active=True
        )

        acl_hq = AccessList.objects.create(name="本社ACL", created_by=self.owner)
        acl_old = AccessList.objects.create(name="旧本部ACL", created_by=self.owner)
        acl_new = AccessList.objects.create(name="新本部ACL", created_by=self.owner)
        acl_team = AccessList.objects.create(name="直属課ACL", created_by=self.owner)

        _entry_for(acl_hq, 1, AclPermissionLevel.VIEWER, self.dept_hq)
        _entry_for(acl_old, 1, AclPermissionLevel.EDITOR, dept_div_old)
        _entry_for(acl_new, 1, AclPermissionLevel.ADMIN, dept_div_new)
        _entry_for(acl_team, 1, AclPermissionLevel.EDITOR, dept_team)

        self.assertEqual(_role_map(acl_old)[u_leaf.pk], AclRole.EDITOR)
        self.assertNotIn(u_leaf.pk, _role_map(acl_new))
        self.assertEqual(_role_map(acl_hq)[u_leaf.pk], AclRole.VIEWER)

        # 1. dept_team の親を dept_div_old -> dept_div_new に変更
        dept_team.parent = dept_div_new
        dept_team.save()
        self.assertNotIn(u_leaf.pk, _role_map(acl_old))
        self.assertEqual(_role_map(acl_new)[u_leaf.pk], AclRole.ADMIN)
        self.assertEqual(_role_map(acl_hq)[u_leaf.pk], AclRole.VIEWER)

        # 2. 部署無効化（is_active=False）でその部署・祖先チェーンの ACL 再計算が走ること
        recalculated = []
        real_rebuild = AccessListService.rebuild_for_access_list_id

        def track_deactivate(acl_id, *, dept_tree=None):
            recalculated.append(acl_id)
            return real_rebuild(acl_id, dept_tree=dept_tree)

        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=track_deactivate,
        ):
            dept_leaf.is_active = False
            dept_leaf.save()
        self.assertEqual(set(recalculated), {acl_hq.pk, acl_new.pk, acl_team.pk})

        # 3. 直接対象でなく親に権限がある部署 dept_leaf を削除（検証を迂回したフォールバック経路）→ 所属が空になる u_leaf の権限が残らない
        dept_leaf_id = dept_leaf.pk
        with patch.object(AccessListService, "validate_department_deletion", return_value=None):
            dept_leaf.delete()
        u_leaf.refresh_from_db()
        self.assertIsNone(u_leaf.department)
        self.assertNotIn(u_leaf.pk, _role_map(acl_team))
        self.assertNotIn(u_leaf.pk, _role_map(acl_new))
        self.assertNotIn(u_leaf.pk, _role_map(acl_hq))

        # 4. 直接 ACL 行に指定されている dept_team を削除（検証を迂回したフォールバック経路）→ 対象 ACLEntry も消えて再計算
        u_direct = CustomUser.objects.create_user(
            username="u_direct_dept", password="x", department=dept_team, is_active=True
        )
        self.assertEqual(_role_map(acl_team)[u_direct.pk], AclRole.EDITOR)
        with patch.object(AccessListService, "validate_department_deletion", return_value=None):
            dept_team.delete()
        u_direct.refresh_from_db()
        self.assertIsNone(u_direct.department)
        self.assertFalse(
            ACLEntry.objects.filter(
                target_content_type=ContentType.objects.get_for_model(Department),
                target_object_id=str(dept_team.pk),
            ).exists()
        )
        self.assertNotIn(u_direct.pk, _role_map(acl_team))
        self.assertEqual(_role_map(acl_new), {})

    def test_user_deletion_removes_targeting_entries_and_recalculates(self):
        """CustomUser 削除時に対象の ACLEntry を消し、該当 ACL が再計算されること。"""
        acl = AccessList.objects.create(name="削除ユーザーACL", created_by=self.owner)
        temp_user = CustomUser.objects.create_user(
            username="temp_del_user", password="x", is_active=True
        )
        _entry_for(acl, 1, AclPermissionLevel.ADMIN, temp_user)
        _entry_for(acl, 2, AclPermissionLevel.VIEWER, self.u1)
        self.assertEqual(
            _role_map(acl),
            {temp_user.pk: AclRole.ADMIN, self.u1.pk: AclRole.VIEWER},
        )

        temp_pk_str = str(temp_user.pk)
        temp_user.delete()

        self.assertFalse(
            ACLEntry.objects.filter(
                target_content_type=ContentType.objects.get_for_model(CustomUser),
                target_object_id=temp_pk_str,
            ).exists()
        )
        self.assertEqual(_role_map(acl), {self.u1.pk: AclRole.VIEWER})


class LdapBatchRebuildAndFailureTests(TestCase):
    """LDAP まとめ再計算（1-2・1-3b）、dry-run、および失敗時の取り消し/継続・通知の検証。"""

    def setUp(self):
        mail.outbox.clear()
        self.admin_role, _ = Role.objects.get_or_create(
            code=ADMIN_ROLE_CODE, defaults={"name": "管理者"}
        )
        self.admin = CustomUser.objects.create_user(
            username="acl_fail_admin",
            password="x",
            email="admin@example.com",
            role=self.admin_role,
            is_active=True,
        )
        self.owner = CustomUser.objects.create_user(
            username="ldap_acl_owner", password="x", is_active=True
        )

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_ou_import_defers_rebuild_to_once_per_acl_and_skips_on_dry_run(self):
        """1-2 部署読み込み中は都度再計算せず、終わりに ID 昇順で 1 回ずつ・dry-run ではゼロ回であること。"""
        dept_hq = Department.objects.create(
            name="本社",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=本社,dc=example,dc=com",
            ldap_uid="uid-hq",
        )
        dept_div = Department.objects.create(
            name="旧事業部",
            parent=None,
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=旧事業部,dc=example,dc=com",
            ldap_uid="uid-div",
        )
        dept_sec = Department.objects.create(
            name="営業一課",
            parent=None,
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=営業一課,ou=旧事業部,dc=example,dc=com",
            ldap_uid="uid-sec",
        )
        u_sec = CustomUser.objects.create_user(
            username="ou_u_sec", password="x", department=dept_sec, is_active=True
        )

        acl1 = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000101"),
            name="本社ACL",
            created_by=self.owner,
        )
        acl2 = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000102"),
            name="事業部ACL",
            created_by=self.owner,
        )
        _entry_for(acl1, 1, AclPermissionLevel.VIEWER, dept_hq)
        _entry_for(acl2, 1, AclPermissionLevel.EDITOR, dept_div)

        ous = [
            LdapOuEntry(dn="ou=本社,dc=example,dc=com", name="本社", ldap_uid="uid-hq"),
            LdapOuEntry(dn="ou=旧事業部,ou=本社,dc=example,dc=com", name="旧事業部", ldap_uid="uid-div"),
            LdapOuEntry(dn="ou=営業一課,ou=旧事業部,ou=本社,dc=example,dc=com", name="営業一課", ldap_uid="uid-sec"),
        ]

        # 1. dry-run では再計算が 0 回
        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=AssertionError("dry-run must not rebuild ACLs"),
        ):
            res_dry = run_ldap_ou_import(dry_run=True, fetcher=lambda *a, **k: ous)
        self.assertTrue(res_dry.dry_run)

        # 2. 本実行では Pass 2 で 2 部署の親が変わっても各 ACL は最後に 1 回ずつ ID 昇順で再計算される
        called_ids = []
        real_rebuild = AccessListService.rebuild_for_access_list_id

        def track(acl_id, *, dept_tree=None):
            called_ids.append(acl_id)
            return real_rebuild(acl_id, dept_tree=dept_tree)

        with patch.object(AccessListService, "rebuild_for_access_list_id", side_effect=track):
            run_ldap_ou_import(dry_run=False, fetcher=lambda *a, **k: ous)

        self.assertEqual(called_ids, [acl1.pk, acl2.pk])
        self.assertEqual(_role_map(acl1)[u_sec.pk], AclRole.VIEWER)
        self.assertEqual(_role_map(acl2)[u_sec.pk], AclRole.EDITOR)

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="ou",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_nightly_sync_combines_ou_and_user_rebuilds_into_single_end_batch(self):
        """1-3b（部署読み込み＋ユーザー所属確認）の間は再計算を止め、終わりにまとめて 1 回ずつ再計算。"""
        dept_hq = Department.objects.create(
            name="本社",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=本社,dc=example,dc=com",
            ldap_uid="uid-hq",
        )
        dept_old = Department.objects.create(
            name="旧部",
            parent=None,
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=旧部,dc=example,dc=com",
            ldap_uid="uid-old",
        )
        dept_new = Department.objects.create(
            name="新部",
            parent=None,
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=新部,dc=example,dc=com",
            ldap_uid="uid-new",
        )
        u_target = CustomUser.objects.create_user(
            username="nightly_acl_u",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="user-uid-1",
            department=dept_old,
            is_active=True,
        )

        acl_hq = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000201"),
            name="本社ACL",
            created_by=self.owner,
        )
        acl_old = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000202"),
            name="旧部ACL",
            created_by=self.owner,
        )
        acl_new = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000203"),
            name="新部ACL",
            created_by=self.owner,
        )
        _entry_for(acl_hq, 1, AclPermissionLevel.VIEWER, dept_hq)
        _entry_for(acl_old, 1, AclPermissionLevel.EDITOR, dept_old)
        _entry_for(acl_new, 1, AclPermissionLevel.ADMIN, dept_new)

        # 初回確認用に一度再計算された状態にする
        AccessListService.rebuild_all_access_lists()
        self.assertEqual(_role_map(acl_old)[u_target.pk], AclRole.EDITOR)
        self.assertNotIn(u_target.pk, _role_map(acl_hq))

        ous = [
            LdapOuEntry(dn="ou=本社,dc=example,dc=com", name="本社", ldap_uid="uid-hq"),
            LdapOuEntry(dn="ou=旧部,ou=本社,dc=example,dc=com", name="旧部", ldap_uid="uid-old"),
            LdapOuEntry(dn="ou=新部,ou=本社,dc=example,dc=com", name="新部", ldap_uid="uid-new"),
        ]
        user_records = [
            LdapUserRecord(
                dn="uid=nightly_acl_u,ou=新部,ou=本社,dc=example,dc=com",
                username="nightly_acl_u",
                ldap_uid="user-uid-1",
                attrs={},
            )
        ]

        # dry-run では再計算しない
        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=AssertionError("dry-run must not rebuild ACLs"),
        ):
            run_nightly_ldap_sync(
                dry_run=True,
                ou_fetcher=lambda *a, **k: ous,
                user_fetcher=lambda *a, **k: user_records,
            )

        # 本実行：ou 読み込みで acl_hq/acl_old/acl_new に影響し、ユーザー所属変更でも acl_old/acl_new に影響するが
        # 途中の run_ldap_ou_import 終了時点では再計算せず、sync_ldap 終わりに各 1 回ずつ ID 昇順で実行
        call_log = []
        real_rebuild = AccessListService.rebuild_for_access_list_id

        def track(acl_id, *, dept_tree=None):
            call_log.append(acl_id)
            return real_rebuild(acl_id, dept_tree=dept_tree)

        with self.captureOnCommitCallbacks(execute=True):
            with patch.object(AccessListService, "rebuild_for_access_list_id", side_effect=track):
                run_nightly_ldap_sync(
                    dry_run=False,
                    ou_fetcher=lambda *a, **k: ous,
                    user_fetcher=lambda *a, **k: user_records,
                )

        self.assertEqual(call_log, [acl_hq.pk, acl_old.pk, acl_new.pk])
        self.assertEqual(_role_map(acl_hq)[u_target.pk], AclRole.VIEWER)
        self.assertNotIn(u_target.pk, _role_map(acl_old))
        self.assertEqual(_role_map(acl_new)[u_target.pk], AclRole.ADMIN)

    def test_ui_operation_failure_rolls_back_whole_atomic_operation(self):
        """画面・管理画面相当（atomic内）で再計算に失敗した場合、操作ごと取り消されること。"""
        acl = AccessList.objects.create(name="失敗ロールバックACL", created_by=self.owner)
        ug = UserGroup.objects.create(name="ロールバックG", created_by=self.owner, access_list=acl)
        u_target = CustomUser.objects.create_user(username="rb_u", password="x", is_active=True)
        _entry_for(acl, 1, AclPermissionLevel.EDITOR, ug)

        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=RuntimeError("強制再計算エラー"),
        ):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    ug.members.add(u_target)

        # メンバー追加自体がロールバックされていること
        self.assertFalse(ug.members.filter(pk=u_target.pk).exists())
        self.assertEqual(_role_map(acl), {})

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="attribute",
        LDAP_OU_SEARCH_BASE="",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_ldap_login_sync_and_nightly_continue_on_rebuild_failure_log_and_notify(self):
        """LDAP 読み込み・夜間確認・ログインで再計算失敗しても処理が止まらず、ActionLog と管理者通知が残ること。"""
        dept_a = Department.objects.create(name="第1営業部", auth_source=AuthSource.LDAP)
        acl_fail = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000301"),
            name="失敗ACL",
            created_by=self.owner,
        )
        acl_ok = AccessList.objects.create(
            id=uuid.UUID("00000000-0000-0000-0000-000000000302"),
            name="成功ACL",
            created_by=self.owner,
        )
        _entry_for(acl_fail, 1, AclPermissionLevel.EDITOR, dept_a)
        _entry_for(acl_ok, 1, AclPermissionLevel.VIEWER, dept_a)

        real_rebuild = AccessListService.rebuild_for_access_list_id

        def fail_first_only(acl_id, *, dept_tree=None):
            if acl_id == acl_fail.pk:
                raise RuntimeError("ACL301 テスト障害")
            return real_rebuild(acl_id, dept_tree=dept_tree)

        # 1. LDAP ログイン（初回ログインによる新規作成含む）で失敗してもログイン同期は止まらない
        u_login = CustomUser(username="ldap_login_fail_acl")
        with self.captureOnCommitCallbacks(execute=True):
            with patch.object(
                AccessListService,
                "rebuild_for_access_list_id",
                side_effect=fail_first_only,
            ):
                sync_ldap_user(
                    u_login,
                    SimpleNamespace(
                        dn="uid=ldap_login_fail_acl,dc=example,dc=com",
                        attrs={"department": ["第1営業部"], "mail": ["l@example.com"]},
                    ),
                )

        # ユーザー作成・所属設定は確定し、acl_ok は更新されている
        u_saved = CustomUser.objects.get(username="ldap_login_fail_acl")
        self.assertEqual(u_saved.department, dept_a)
        self.assertEqual(_role_map(acl_ok)[u_saved.pk], AclRole.VIEWER)
        self.assertEqual(_role_map(acl_fail), {})

        # 失敗ログと管理者通知がロールバック外で確定している
        fail_logs = ActionLog.objects.filter(action=ACL_REBUILD_FAILED_ACTION)
        self.assertEqual(fail_logs.count(), 1)
        self.assertEqual(fail_logs.first().data["access_list_id"], str(acl_fail.pk))
        self.assertEqual(fail_logs.first().data["source"], "ldap_login")
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("失敗ACL", mail.outbox[0].body)
        self.assertIn("admin@example.com", mail.outbox[0].bcc)

        mail.outbox.clear()
        ActionLog.objects.filter(action=ACL_REBUILD_FAILED_ACTION).delete()

        # 2. 夜間確認（1-3b）でも処理が止まらず、別の ACL は再計算され、ActionLog + 管理者通知が出ること
        dept_b = Department.objects.create(name="第2営業部", auth_source=AuthSource.LDAP)
        _entry_for(acl_fail, 2, AclPermissionLevel.ADMIN, dept_b)
        _entry_for(acl_ok, 2, AclPermissionLevel.EDITOR, dept_b)

        user_records = [
            LdapUserRecord(
                dn="uid=ldap_login_fail_acl,dc=example,dc=com",
                username="ldap_login_fail_acl",
                ldap_uid="uid-lfa",
                attrs={"department": ["第2営業部"]},
            )
        ]
        with self.captureOnCommitCallbacks(execute=True):
            with patch.object(
                AccessListService,
                "rebuild_for_access_list_id",
                side_effect=fail_first_only,
            ):
                res = run_nightly_ldap_sync(
                    dry_run=False,
                    user_fetcher=lambda *a, **k: user_records,
                )

        self.assertEqual(res.status, "success")
        u_saved.refresh_from_db()
        self.assertEqual(u_saved.department, dept_b)
        self.assertEqual(_role_map(acl_ok)[u_saved.pk], AclRole.EDITOR)
        fail_logs2 = ActionLog.objects.filter(action=ACL_REBUILD_FAILED_ACTION)
        self.assertEqual(fail_logs2.count(), 1)
        self.assertEqual(fail_logs2.first().data["source"], "ldap_nightly_sync")
        # 同期結果サマリーメール 1 通 + ACL 再計算失敗通知メール 1 通
        self.assertTrue(any("アクセスリスト権限再計算失敗通知" in m.subject for m in mail.outbox))

        # 3. 1-2 部署読み込み単体（run_ldap_ou_import）で再計算失敗しても処理は止まらず ActionLog・通知が残ること
        mail.outbox.clear()
        ActionLog.objects.filter(action=ACL_REBUILD_FAILED_ACTION).delete()
        dept_root = Department.objects.create(
            name="ルート本社",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=ルート本社,dc=example,dc=com",
            ldap_uid="uid-root-hq",
        )
        dept_child = Department.objects.create(
            name="子部署",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=子部署,dc=example,dc=com",
            ldap_uid="uid-child-d",
        )
        _entry_for(acl_fail, 3, AclPermissionLevel.VIEWER, dept_root)
        _entry_for(acl_ok, 3, AclPermissionLevel.VIEWER, dept_root)

        ous = [
            LdapOuEntry(dn="ou=ルート本社,dc=example,dc=com", name="ルート本社", ldap_uid="uid-root-hq"),
            LdapOuEntry(dn="ou=子部署,ou=ルート本社,dc=example,dc=com", name="子部署", ldap_uid="uid-child-d"),
        ]
        with override_settings(LDAP_OU_SEARCH_BASE="dc=example,dc=com", LDAP_EXCLUDED_OU_DNS=[]):
            with self.captureOnCommitCallbacks(execute=True):
                with patch.object(
                    AccessListService,
                    "rebuild_for_access_list_id",
                    side_effect=fail_first_only,
                ):
                    ou_res = run_ldap_ou_import(dry_run=False, fetcher=lambda *a, **k: ous)

        self.assertEqual(len(ou_res.moved), 1)
        dept_child.refresh_from_db()
        self.assertEqual(dept_child.parent, dept_root)
        fail_logs3 = ActionLog.objects.filter(action=ACL_REBUILD_FAILED_ACTION)
        self.assertEqual(fail_logs3.count(), 1)
        self.assertEqual(fail_logs3.first().data["source"], "ldap_ou_import")
        self.assertTrue(any("アクセスリスト権限再計算失敗通知" in m.subject for m in mail.outbox))

        # 差出人未設定（DEFAULT_FROM_EMAIL=""）でも失敗せず処理継続すること
        mail.outbox.clear()
        with override_settings(DEFAULT_FROM_EMAIL="", LDAP_OU_SEARCH_BASE="dc=example,dc=com"):
            with self.captureOnCommitCallbacks(execute=True):
                with patch.object(
                    AccessListService,
                    "rebuild_for_access_list_id",
                    side_effect=fail_first_only,
                ):
                    u_saved.department = dept_root
                    sync_ldap_user(
                        u_saved,
                        SimpleNamespace(
                            dn="uid=ldap_login_fail_acl,dc=example,dc=com",
                            attrs={"department": ["第1営業部"]},
                        ),
                    )
        self.assertEqual(mail.outbox, [])
