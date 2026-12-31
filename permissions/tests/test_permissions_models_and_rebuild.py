"""AccessList / ACLEntry / AccessListUserRole / UserGroup と権限計算サービスの単体テスト（指示書 2-1a）。"""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch
import uuid

from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase
from django.utils import timezone

from accounts.models import CustomUser, Department, LdapGroup, UserGroup
from permissions.models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)
from permissions.services import AccessListService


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


class AclModelConstraintTests(TestCase):
    """§4.1〜§4.4 の DB 制約・clean()・PROTECT 削除保護・別名分離の検証。"""

    def setUp(self):
        self.owner = CustomUser.objects.create_user(username="acl_owner", password="x")
        self.u1 = CustomUser.objects.create_user(username="acl_u1", password="x")
        self.dept = Department.objects.create(name="営業部")
        self.acl = AccessList.objects.create(name="テストACL", created_by=self.owner)
        self.ug = UserGroup.objects.create(
            name="横断G",
            created_by=self.owner,
            access_list=self.acl,
        )

    def test_user_group_protects_access_list_and_stays_separate_from_auth_and_ldap_groups(self):
        auth_group = Group.objects.create(name="django_grp")
        ldap_group = LdapGroup.objects.create(name="ldap_grp")
        self.u1.groups.add(auth_group)
        self.u1.ldap_groups.add(ldap_group)
        self.ug.members.add(self.u1)

        # auth.Group / LdapGroup とは完全に別モデル・別関連
        self.assertEqual(list(self.u1.user_groups.all()), [self.ug])
        self.assertEqual(list(self.u1.groups.all()), [auth_group])
        self.assertEqual(list(self.u1.ldap_groups.all()), [ldap_group])

        # UserGroup が参照する AccessList は削除できない（PROTECT）
        with self.assertRaises(ProtectedError):
            self.acl.delete()

    def test_all_users_entry_cannot_have_target_and_other_cannot_be_blank(self):
        user_ct = ContentType.objects.get_for_model(CustomUser)

        # is_all_users=True に target を入れると DB 制約 & clean() で拒否
        bad_all = ACLEntry(
            access_list=self.acl,
            order=1,
            permission_level=AclPermissionLevel.VIEWER,
            is_all_users=True,
            target_content_type=user_ct,
            target_object_id=str(self.u1.pk),
        )
        with self.assertRaises(ValidationError):
            bad_all.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_all.save()

        # is_all_users=False で target が空でも DB 制約 & clean() で拒否
        bad_specific = ACLEntry(
            access_list=self.acl,
            order=2,
            permission_level=AclPermissionLevel.VIEWER,
            is_all_users=False,
            target_content_type=None,
            target_object_id="",
        )
        with self.assertRaises(ValidationError):
            bad_specific.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_specific.save()

    def test_all_users_entry_forbids_admin_level_and_duplicate_per_acl(self):
        # 全ユーザー行に管理者は不可
        bad_admin = ACLEntry(
            access_list=self.acl,
            order=1,
            permission_level=AclPermissionLevel.ADMIN,
            is_all_users=True,
        )
        with self.assertRaises(ValidationError):
            bad_admin.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_admin.save()

        # 全ユーザー行は 1 ACL に 1 行まで
        _all_users_entry(self.acl, 1, AclPermissionLevel.VIEWER)
        dup_all = ACLEntry(
            access_list=self.acl,
            order=2,
            permission_level=AclPermissionLevel.EDITOR,
            is_all_users=True,
        )
        with self.assertRaises(ValidationError):
            dup_all.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                dup_all.save()

    def test_duplicate_target_entry_and_disallowed_content_type_rejected(self):
        # 同一 ACL 内の同一ターゲット重複行は拒否（clean / DB 部分一意制約）
        _entry_for(self.acl, 1, AclPermissionLevel.VIEWER, self.dept)
        dept_ct = ContentType.objects.get_for_model(Department)
        dup_target = ACLEntry(
            access_list=self.acl,
            order=2,
            permission_level=AclPermissionLevel.EDITOR,
            is_all_users=False,
            target_content_type=dept_ct,
            target_object_id=str(self.dept.pk),
        )
        with self.assertRaises(ValidationError):
            dup_target.full_clean()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                dup_target.save()

        # 4種類以外（auth.Group 等）は clean() で拒否
        grp = Group.objects.create(name="not_allowed_target")
        grp_ct = ContentType.objects.get_for_model(Group)
        disallowed = ACLEntry(
            access_list=self.acl,
            order=3,
            permission_level=AclPermissionLevel.VIEWER,
            is_all_users=False,
            target_content_type=grp_ct,
            target_object_id=str(grp.pk),
        )
        with self.assertRaises(ValidationError):
            disallowed.full_clean()

    def test_access_list_user_role_unique_constraint(self):
        AccessListUserRole.objects.create(
            access_list=self.acl,
            user=self.u1,
            role=AclRole.VIEWER,
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                AccessListUserRole.objects.create(
                    access_list=self.acl,
                    user=self.u1,
                    role=AclRole.EDITOR,
                )


class AclRebuildCalculationTests(TestCase):
    """第5章・第6.2節・第7.3節の権限展開・検索・再構築の検証。"""

    def setUp(self):
        self.owner = CustomUser.objects.create_user(
            username="calc_owner", password="x", is_active=True
        )
        self.dept_hq = Department.objects.create(name="本社")
        self.dept_sales = Department.objects.create(name="営業部", parent=self.dept_hq)
        self.dept_sec1 = Department.objects.create(name="第一課", parent=self.dept_sales)
        self.dept_other = Department.objects.create(name="管理部", parent=self.dept_hq)

        self.u_hq = CustomUser.objects.create_user(
            username="u_hq", password="x", department=self.dept_hq, is_active=True
        )
        self.u_sales = CustomUser.objects.create_user(
            username="u_sales", password="x", department=self.dept_sales, is_active=True
        )
        self.u_sec1 = CustomUser.objects.create_user(
            username="u_sec1", password="x", department=self.dept_sec1, is_active=True
        )
        self.u_other = CustomUser.objects.create_user(
            username="u_other", password="x", department=self.dept_other, is_active=True
        )
        self.u_no_dept = CustomUser.objects.create_user(
            username="u_no_dept", password="x", department=None, is_active=True
        )
        self.u_inactive = CustomUser.objects.create_user(
            username="u_inactive", password="x", department=self.dept_sec1, is_active=False
        )

    def test_first_match_wins_and_tiebreak_order_created_at_id(self):
        """並び順の先勝ちと、同順位時の (created_at, id) タイブレークを検証。"""
        acl = AccessList.objects.create(name="先勝ちACL", created_by=self.owner)
        # u_sec1 が order=1 で VIEWER、order=2（親部署経由）で ADMIN -> 先勝ちで VIEWER
        _entry_for(acl, 1, AclPermissionLevel.VIEWER, self.u_sec1)
        _entry_for(acl, 2, AclPermissionLevel.ADMIN, self.dept_hq)

        AccessListService.rebuild_for_access_list(acl)
        roles = _role_map(acl)
        self.assertEqual(roles[self.u_sec1.pk], AclRole.VIEWER)
        self.assertEqual(roles[self.u_sales.pk], AclRole.ADMIN)
        self.assertEqual(roles[self.u_hq.pk], AclRole.ADMIN)
        self.assertEqual(roles[self.u_other.pk], AclRole.ADMIN)
        self.assertNotIn(self.u_inactive.pk, roles)

        # 同 order で created_at の早い方が勝つ検証
        acl_tie_time = AccessList.objects.create(name="同順位時刻ACL", created_by=self.owner)
        e_later = _entry_for(acl_tie_time, 10, AclPermissionLevel.EDITOR, self.u_sales)
        e_earlier = _entry_for(acl_tie_time, 10, AclPermissionLevel.VIEWER, self.dept_sales)
        now = timezone.now()
        ACLEntry.objects.filter(pk=e_earlier.pk).update(created_at=now - timedelta(seconds=10))
        ACLEntry.objects.filter(pk=e_later.pk).update(created_at=now)

        AccessListService.rebuild_for_access_list(acl_tie_time)
        self.assertEqual(_role_map(acl_tie_time)[self.u_sales.pk], AclRole.VIEWER)

        # 同 order かつ同 created_at のとき id 昇順で小さい方が勝つ検証
        acl_tie_id = AccessList.objects.create(name="同順位ID ACL", created_by=self.owner)
        low_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        high_id = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
        e_high = _entry_for(
            acl_tie_id, 10, AclPermissionLevel.ADMIN, self.u_sales, entry_id=high_id
        )
        e_low = _entry_for(
            acl_tie_id, 10, AclPermissionLevel.VIEWER, self.dept_sales, entry_id=low_id
        )
        same_ts = timezone.now()
        ACLEntry.objects.filter(pk__in=[e_high.pk, e_low.pk]).update(created_at=same_ts)

        AccessListService.rebuild_for_access_list(acl_tie_id)
        self.assertEqual(_role_map(acl_tie_id)[self.u_sales.pk], AclRole.VIEWER)

    def test_department_inheritance_unset_override_and_no_descendants_call(self):
        """部署継承と、上位 order の「未設定」による打ち消し（行を作らない）および descendants() 不使用を検証。"""
        acl = AccessList.objects.create(name="継承打ち消しACL", created_by=self.owner)
        ug_exclude = UserGroup.objects.create(
            name="例外除外G", created_by=self.owner, access_list=acl
        )
        ug_exclude.members.add(self.u_sec1)

        # order=1 で例外Gを「未設定」、order=2 で本社を「編集者」
        _entry_for(acl, 1, AclPermissionLevel.UNSET, ug_exclude)
        _entry_for(acl, 2, AclPermissionLevel.EDITOR, self.dept_hq)

        with patch.object(
            Department,
            "descendants",
            side_effect=AssertionError("Department.descendants() must not be called"),
        ):
            AccessListService.rebuild_for_access_list(acl)

        roles = _role_map(acl)
        self.assertEqual(roles[self.u_hq.pk], AclRole.EDITOR)
        self.assertEqual(roles[self.u_sales.pk], AclRole.EDITOR)
        self.assertEqual(roles[self.u_other.pk], AclRole.EDITOR)
        # 「未設定」の u_sec1 は AccessListUserRole にレコードが作られない
        self.assertNotIn(self.u_sec1.pk, roles)
        # 所属していない u_no_dept や無効ユーザーも作られない
        self.assertNotIn(self.u_no_dept.pk, roles)
        self.assertNotIn(self.u_inactive.pk, roles)

    def test_all_users_includes_no_department_excludes_inactive_and_idempotent(self):
        """全ユーザー行は部署なし有効ユーザーを含み無効ユーザーを含まないこと・2回再計算しても同じこと。"""
        acl = AccessList.objects.create(name="全社ACL", created_by=self.owner)
        _entry_for(acl, 1, AclPermissionLevel.ADMIN, self.owner)
        _all_users_entry(acl, 99, AclPermissionLevel.VIEWER)

        AccessListService.rebuild_for_access_list(acl)
        first_roles = _role_map(acl)

        self.assertEqual(first_roles[self.owner.pk], AclRole.ADMIN)
        self.assertEqual(first_roles[self.u_no_dept.pk], AclRole.VIEWER)
        self.assertEqual(first_roles[self.u_hq.pk], AclRole.VIEWER)
        self.assertNotIn(self.u_inactive.pk, first_roles)

        # 2回目実行でも結果が完全一致
        AccessListService.rebuild_for_access_list(acl)
        self.assertEqual(_role_map(acl), first_roles)

    def test_deleted_target_and_invalid_ids_in_entries_do_not_crash(self):
        """対象が消えた行（削除済みユーザー・部署・UserGroup・不正文字列ID）があっても落ちないこと。"""
        acl = AccessList.objects.create(name="欠損許容ACL", created_by=self.owner)
        vanished_user = CustomUser.objects.create_user(username="vanished_u", password="x")
        vanished_dept = Department.objects.create(name="消滅部署")
        acl_other = AccessList.objects.create(name="別ACL", created_by=self.owner)
        vanished_ug = UserGroup.objects.create(
            name="消滅G", created_by=self.owner, access_list=acl_other
        )

        dept_ct = ContentType.objects.get_for_model(Department)
        ug_ct = ContentType.objects.get_for_model(UserGroup)
        user_pk = vanished_user.pk
        dept_pk = vanished_dept.pk
        ug_pk = vanished_ug.pk

        # 先に対象を削除してから孤児 ACLEntry を作成し、参照切れ・不正文字列IDの双方で落ちないことを検証
        vanished_user.delete()
        vanished_dept.delete()
        vanished_ug.delete()

        e_u = ACLEntry.objects.create(
            access_list=acl,
            order=1,
            permission_level=AclPermissionLevel.EDITOR,
            is_all_users=False,
            target_content_type=ContentType.objects.get_for_model(CustomUser),
            target_object_id=str(user_pk),
        )
        e_d = ACLEntry.objects.create(
            access_list=acl,
            order=2,
            permission_level=AclPermissionLevel.VIEWER,
            is_all_users=False,
            target_content_type=dept_ct,
            target_object_id=str(dept_pk),
        )
        e_ug = ACLEntry.objects.create(
            access_list=acl,
            order=3,
            permission_level=AclPermissionLevel.EDITOR,
            is_all_users=False,
            target_content_type=ug_ct,
            target_object_id=str(ug_pk),
        )
        _entry_for(acl, 4, AclPermissionLevel.ADMIN, self.owner)

        AccessListService.rebuild_for_access_list(acl)
        self.assertEqual(_role_map(acl), {self.owner.pk: AclRole.ADMIN})

        # さらに非数値・不正UUID・欠番の target_object_id に更新しても安全に無視されること
        ACLEntry.objects.filter(pk=e_u.pk).update(target_object_id="not-an-int")
        ACLEntry.objects.filter(pk=e_d.pk).update(target_object_id="99999999")
        ACLEntry.objects.filter(pk=e_ug.pk).update(target_object_id="not-a-uuid")

        AccessListService.rebuild_for_access_list(acl)
        self.assertEqual(_role_map(acl), {self.owner.pk: AclRole.ADMIN})

    def test_user_group_member_change_updates_roles_after_rebuild(self):
        """UserGroup メンバー変更後に再計算すると権限が入れ替わること。"""
        acl = AccessList.objects.create(name="UG検証ACL", created_by=self.owner)
        ug = UserGroup.objects.create(name="プロジェクトA", created_by=self.owner, access_list=acl)
        ug.members.add(self.u_hq, self.u_inactive)
        _entry_for(acl, 1, AclPermissionLevel.EDITOR, ug)

        AccessListService.rebuild_for_access_list(acl)
        self.assertEqual(_role_map(acl), {self.u_hq.pk: AclRole.EDITOR})

        ug.members.remove(self.u_hq)
        ug.members.add(self.u_sales)
        AccessListService.rebuild_for_access_list(acl)
        self.assertEqual(_role_map(acl), {self.u_sales.pk: AclRole.EDITOR})

    def test_affected_acl_lookup_helpers(self):
        """ユーザー・部署（自身＋祖先）・UserGroup・全ユーザーからの影響 ACL 特定を検証。"""
        acl_user = AccessList.objects.create(name="個人ACL", created_by=self.owner)
        acl_hq = AccessList.objects.create(name="本社ACL", created_by=self.owner)
        acl_sec = AccessList.objects.create(name="課ACL", created_by=self.owner)
        acl_ug = AccessList.objects.create(name="グループACL", created_by=self.owner)
        acl_all = AccessList.objects.create(name="全体ACL", created_by=self.owner)

        ug = UserGroup.objects.create(name="検索用G", created_by=self.owner, access_list=acl_ug)
        ug.members.add(self.u_sec1)

        _entry_for(acl_user, 1, AclPermissionLevel.ADMIN, self.u_sec1)
        _entry_for(acl_hq, 1, AclPermissionLevel.VIEWER, self.dept_hq)
        _entry_for(acl_sec, 1, AclPermissionLevel.EDITOR, self.dept_sec1)
        _entry_for(acl_ug, 1, AclPermissionLevel.EDITOR, ug)
        _all_users_entry(acl_all, 1, AclPermissionLevel.VIEWER)

        self.assertEqual(AccessListService.get_acl_ids_for_user(self.u_sec1), {acl_user.pk})
        # dept_sec1 の祖先 dept_hq を使う acl_hq と、自分自身 dept_sec1 を使う acl_sec の両方が取れる
        self.assertEqual(
            AccessListService.get_acl_ids_for_department(self.dept_sec1),
            {acl_hq.pk, acl_sec.pk},
        )
        # dept_hq 自身には acl_hq だけ
        self.assertEqual(
            AccessListService.get_acl_ids_for_department(self.dept_hq),
            {acl_hq.pk},
        )
        self.assertEqual(AccessListService.get_acl_ids_for_user_group(ug), {acl_ug.pk})
        self.assertEqual(AccessListService.get_acl_ids_for_all_users(), {acl_all.pk})
        self.assertEqual(
            AccessListService.get_acl_ids_for_user_status_change(self.u_sec1),
            {acl_user.pk, acl_hq.pk, acl_sec.pk, acl_ug.pk, acl_all.pk},
        )

    def test_rebuild_all_access_lists_command_and_continues_on_failure(self):
        """rebuild_all_access_lists コマンドが全件再構築し、1件失敗しても残りを処理すること。"""
        acl1 = AccessList.objects.create(name="ACL1", created_by=self.owner)
        acl2 = AccessList.objects.create(name="ACL2", created_by=self.owner)
        acl3 = AccessList.objects.create(name="ACL3", created_by=self.owner)
        _entry_for(acl1, 1, AclPermissionLevel.ADMIN, self.u_hq)
        _entry_for(acl2, 1, AclPermissionLevel.EDITOR, self.u_sales)
        _entry_for(acl3, 1, AclPermissionLevel.VIEWER, self.u_no_dept)

        out = StringIO()
        call_command("rebuild_all_access_lists", stdout=out)
        self.assertIn("対象=3件, 成功=3件, 失敗=0件", out.getvalue())
        self.assertEqual(_role_map(acl1), {self.u_hq.pk: AclRole.ADMIN})
        self.assertEqual(_role_map(acl2), {self.u_sales.pk: AclRole.EDITOR})
        self.assertEqual(_role_map(acl3), {self.u_no_dept.pk: AclRole.VIEWER})

        # acl2 だけ例外を発生させても acl1 と acl3 は再計算される
        AccessListUserRole.objects.all().delete()
        real_rebuild = AccessListService.rebuild_for_access_list_id

        def fail_acl2(access_list_id, *, dept_tree=None):
            if str(access_list_id) == str(acl2.pk):
                raise RuntimeError("ACL2 テスト用失敗")
            return real_rebuild(access_list_id, dept_tree=dept_tree)

        out_err = StringIO()
        err_stream = StringIO()
        with patch.object(
            AccessListService,
            "rebuild_for_access_list_id",
            side_effect=fail_acl2,
        ):
            with self.assertRaises(CommandError):
                call_command("rebuild_all_access_lists", stdout=out_err, stderr=err_stream)

        self.assertIn("成功=2件, 失敗=1件", out_err.getvalue())
        self.assertIn("ACL2", err_stream.getvalue())
        self.assertIn(str(acl2.pk), err_stream.getvalue())
        self.assertEqual(_role_map(acl1), {self.u_hq.pk: AclRole.ADMIN})
        self.assertEqual(_role_map(acl2), {})
        self.assertEqual(_role_map(acl3), {self.u_no_dept.pk: AclRole.VIEWER})
