"""ACL 管理画面・ひな形作成・展開結果・権限・確認画面・手動再計算・migration のテスト（指示書 2-2a）。"""

from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse

from accounts.constants import ADMIN_ROLE_CODE
from accounts.models import CustomUser, Department, Role, UserGroup
from actionlogs.models import ActionLog
from permissions.models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)
from permissions.services import AccessListService


def _role(code: str = "sales", name: str = "営業") -> Role:
    role, _ = Role.objects.get_or_create(code=code, defaults={"name": name})
    return role


def _perm(codename: str, app_label: str = "permissions") -> Permission:
    return Permission.objects.get(
        content_type__app_label=app_label, codename=codename
    )


class UserAdminMigrationTests(TestCase):
    """0002_grant_accesslist_perms_to_user_admin マイグレーションの結果を検証する。"""

    def test_user_admin_group_has_add_and_change_accesslist_only(self):
        group = Group.objects.get(name="user_admin")
        codenames = set(
            group.permissions.filter(content_type__app_label="permissions").values_list(
                "codename", flat=True
            )
        )
        self.assertIn("add_accesslist", codenames)
        self.assertIn("change_accesslist", codenames)
        # delete_accesslist は使わないため配布しない（§3.4）
        self.assertNotIn("delete_accesslist", codenames)

        admin_role = Role.objects.get(code=ADMIN_ROLE_CODE)
        self.assertTrue(admin_role.default_groups.filter(pk=group.pk).exists())


class AccessListMenuAndPermissionTests(TestCase):
    """メニュー入口出し分け、閲覧/編集/削除/再計算の権限境界（UI・サービス両面）を検証する。"""

    def setUp(self):
        sales_role = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="acl_ui_su", password="x", email="su@example.com"
        )
        self.acl_admin_with_perm = CustomUser.objects.create_user(
            username="acl_admin_perm",
            password="x",
            email="admin_perm@example.com",
            role=sales_role,
        )
        self.acl_admin_with_perm.user_permissions.add(
            _perm("add_accesslist"), _perm("change_accesslist")
        )

        self.acl_admin_no_perm = CustomUser.objects.create_user(
            username="acl_admin_noperm",
            password="x",
            email="admin_noperm@example.com",
            role=sales_role,
        )
        self.acl_viewer = CustomUser.objects.create_user(
            username="acl_viewer_u", password="x", role=sales_role
        )
        self.acl_editor = CustomUser.objects.create_user(
            username="acl_editor_u", password="x", role=sales_role
        )
        self.change_perm_outsider = CustomUser.objects.create_user(
            username="change_outsider", password="x", role=sales_role
        )
        self.change_perm_outsider.user_permissions.add(_perm("change_accesslist"))
        self.no_access_user = CustomUser.objects.create_user(
            username="no_access_u", password="x", role=sales_role
        )

        res = AccessListService.create_access_list(
            name="対象ACL",
            description="権限確認用",
            created_by=self.acl_admin_with_perm,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.acl_admin_with_perm,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.acl_admin_no_perm,
                },
                {
                    "order": 3,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.acl_editor,
                },
                {
                    "order": 4,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": self.acl_viewer,
                },
            ],
            enforce_permissions=True,
        )
        self.acl = res.access_list

    def test_menu_visibility_depends_on_acl_usability(self):
        acl_list_url = reverse("permissions:access_list_list")
        # 権限も ACL 所属もないユーザーには上の「ユーザ管理」を出さない
        self.client.force_login(self.no_access_user)
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "ユーザ管理")
        self.assertNotContains(resp, "アクセス管理")
        self.assertNotContains(resp, acl_list_url)

        # ACL 閲覧者（ユーザ管理権限なし）には「ユーザ管理」が出て、ACL画面（または使える最初の画面）へ移る
        self.client.force_login(self.acl_viewer)
        resp_v = self.client.get(reverse("home"))
        self.assertContains(resp_v, "ユーザ管理", count=2)
        self.assertNotContains(resp_v, "アクセス管理")
        self.assertContains(resp_v, acl_list_url, count=2)

        # add_accesslist のみ所持者（ユーザ管理権限・UserGroup権限なし）には「ユーザ管理」がアクセスリストへ直行する
        creator_only = CustomUser.objects.create_user(
            username="only_creator_perm", password="x", role=_role()
        )
        creator_only.user_permissions.add(_perm("add_accesslist"))
        self.client.force_login(creator_only)
        resp_c = self.client.get(reverse("home"))
        self.assertContains(resp_c, "ユーザ管理", count=2)
        self.assertContains(resp_c, f'href="{acl_list_url}"', count=2)

        # アクセスリスト画面では統合サイドバー（ユーザ管理メニュー）が出て、空見出しは出ず「ユーザ管理」が選択中
        resp_acl = self.client.get(acl_list_url)
        self.assertContains(resp_acl, 'aria-label="ユーザ管理メニュー"', count=2)
        self.assertContains(resp_acl, "<span>データアクセス範囲設定</span>")
        self.assertNotContains(resp_acl, "<span>ユーザ管理</span>")
        self.assertNotContains(resp_acl, "<span>権限設定</span>")
        self.assertNotContains(resp_acl, "<span>セキュリティ</span>")
        self.assertRegex(
            resp_acl.content.decode("utf-8"),
            r'<a href="[^"]*" class="is-active active">ユーザ管理</a>',
        )

    def test_view_edit_delete_rebuild_permissions_matrix(self):
        list_url = reverse("permissions:access_list_list")
        create_url = reverse("permissions:access_list_create")
        detail_url = reverse("permissions:access_list_detail", args=[self.acl.pk])
        update_url = reverse("permissions:access_list_update", args=[self.acl.pk])
        delete_url = reverse("permissions:access_list_delete", args=[self.acl.pk])
        entry_create_url = reverse("permissions:acl_entry_create", args=[self.acl.pk])
        entry_first = ACLEntry.objects.filter(access_list=self.acl).order_by("order").first()
        entry_update_url = reverse(
            "permissions:acl_entry_update", args=[self.acl.pk, entry_first.pk]
        )
        entry_delete_url = reverse(
            "permissions:acl_entry_delete", args=[self.acl.pk, entry_first.pk]
        )
        reorder_url = reverse("permissions:acl_entry_reorder", args=[self.acl.pk])
        rebuild_url = reverse("permissions:access_list_rebuild", args=[self.acl.pk])
        rebuild_all_url = reverse("permissions:access_list_rebuild_all")

        # 1. 無権限ユーザーは一覧含めすべて 403
        self.client.force_login(self.no_access_user)
        for url in (
            list_url,
            create_url,
            detail_url,
            update_url,
            delete_url,
            entry_create_url,
            entry_update_url,
            entry_delete_url,
        ):
            self.assertEqual(self.client.get(url).status_code, 403)
        for url in (reorder_url, rebuild_url, rebuild_all_url):
            self.assertEqual(self.client.post(url).status_code, 403)

        # 2. change_accesslist だけを持ち ACL に権限がない人は詳細も編集も削除も 403（§2.3.1.1(1)）
        self.client.force_login(self.change_perm_outsider)
        self.assertEqual(self.client.get(list_url).status_code, 200)
        self.assertNotContains(self.client.get(list_url), "対象ACL")
        self.assertEqual(self.client.get(detail_url).status_code, 403)
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(self.client.get(delete_url).status_code, 403)
        self.assertEqual(self.client.post(rebuild_url).status_code, 403)

        # 3. 閲覧者・編集者（ACL内）は詳細・展開結果を見られるが変更・削除・再計算は 403
        for user in (self.acl_viewer, self.acl_editor):
            self.client.force_login(user)
            resp_list = self.client.get(list_url)
            self.assertEqual(resp_list.status_code, 200)
            self.assertContains(resp_list, "対象ACL")
            resp_det = self.client.get(detail_url)
            self.assertEqual(resp_det.status_code, 200)
            self.assertContains(resp_det, "ユーザーの権限リスト（展開結果）")
            self.assertNotContains(resp_det, "行を追加")
            self.assertNotContains(resp_det, "権限を再計算")
            for url in (update_url, delete_url, entry_create_url, entry_update_url, entry_delete_url):
                self.assertEqual(self.client.get(url).status_code, 403)
            for url in (reorder_url, rebuild_url, rebuild_all_url):
                self.assertEqual(self.client.post(url).status_code, 403)

        # 4. ACL 管理者だが change_accesslist なし: 閲覧と単一手動再計算は可、変更・削除・全件再計算は 403
        self.client.force_login(self.acl_admin_no_perm)
        resp_det_np = self.client.get(detail_url)
        self.assertEqual(resp_det_np.status_code, 200)
        self.assertContains(resp_det_np, "権限を再計算")
        self.assertNotContains(resp_det_np, "行を追加")
        # change_accesslist 未所持者が管理者に入っている注意も詳細画面に出る
        self.assertContains(resp_det_np, self.acl_admin_no_perm.username)
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(self.client.get(delete_url).status_code, 403)
        self.assertEqual(self.client.post(rebuild_all_url).status_code, 403)
        self.assertEqual(self.client.post(rebuild_url).status_code, 302)

        # 5. サービス層側も権限判定を行う
        with self.assertRaises(PermissionDenied):
            AccessListService.update_access_list_metadata(
                self.acl,
                name="勝手変更",
                description="",
                operator=self.acl_admin_no_perm,
                enforce_permissions=True,
            )
        with self.assertRaises(PermissionDenied):
            AccessListService.delete_access_list(
                self.acl, operator=self.acl_editor, enforce_permissions=True
            )
        with self.assertRaises(PermissionDenied):
            AccessListService.manual_rebuild_all_access_lists(
                operator=self.acl_admin_with_perm, enforce_permissions=True
            )


class AccessListCreationTemplateTests(TestCase):
    """ACL 作成画面のひな形 §5.4 (a)(b)(c) および全社グループ指定を検証する。"""

    def setUp(self):
        role = _role("sales", "営業")
        self.dept = Department.objects.create(name="第一営業部")
        self.other_dept = Department.objects.create(name="開発部")
        self.creator = CustomUser.objects.create_user(
            username="tpl_creator",
            password="x",
            department=self.dept,
            role=role,
        )
        self.creator.user_permissions.add(
            _perm("add_accesslist"), _perm("change_accesslist")
        )
        self.u_dept = CustomUser.objects.create_user(
            username="tpl_dept_u", password="x", department=self.dept, role=role
        )
        self.u_other = CustomUser.objects.create_user(
            username="tpl_other_u", password="x", department=self.other_dept, role=role
        )
        self.su = CustomUser.objects.create_superuser(
            username="tpl_su", password="x", email="tpl_su@example.com"
        )
        ug_acl = AccessList.objects.create(name="グループ用ACL", created_by=self.su)
        self.ug_edit = UserGroup.objects.create(
            name="全社編集G", created_by=self.su, access_list=ug_acl
        )
        self.ug_view = UserGroup.objects.create(
            name="全社閲覧G", created_by=self.su, access_list=ug_acl
        )

    def test_template_a_with_company_groups_order_and_roles(self):
        self.client.force_login(self.creator)
        resp = self.client.post(
            reverse("permissions:access_list_create"),
            data={
                "name": "営業部公開ACL",
                "description": "ひな形aテスト",
                "template": "a",
                "department": self.dept.pk,
                "company_edit_group": self.ug_edit.pk,
                "company_view_group": self.ug_view.pk,
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        acl = AccessList.objects.get(name="営業部公開ACL")
        entries = list(ACLEntry.objects.filter(access_list=acl).order_by("order"))
        # 1: creator=ADMIN, 2: edit_ug=EDITOR, 3: dept=EDITOR, 4: view_ug=VIEWER, 5: all_users=VIEWER
        self.assertEqual(len(entries), 5)
        self.assertEqual(
            [e.permission_level for e in entries],
            [
                AclPermissionLevel.ADMIN,
                AclPermissionLevel.EDITOR,
                AclPermissionLevel.EDITOR,
                AclPermissionLevel.VIEWER,
                AclPermissionLevel.VIEWER,
            ],
        )
        self.assertTrue(entries[-1].is_all_users)

        # 展開結果の確認: u_dept は EDITOR, u_other は VIEWER
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=acl, user=self.u_dept).role,
            AclRole.EDITOR,
        )
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=acl, user=self.u_other).role,
            AclRole.VIEWER,
        )
        # ActionLog 記録（第4.9節の直書き文字列）
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.creator,
                action="access_list_created",
                object_repr="営業部公開ACL",
            ).exists()
        )

    def test_template_b_and_c_and_validation_errors(self):
        self.client.force_login(self.creator)

        # (b) 全社は編集
        self.client.post(
            reverse("permissions:access_list_create"),
            data={"name": "全社編集ACL", "template": "b"},
        )
        acl_b = AccessList.objects.get(name="全社編集ACL")
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=acl_b, user=self.u_other).role,
            AclRole.EDITOR,
        )

        # (c) 本人のみ管理者 + 自部署は閲覧
        self.client.post(
            reverse("permissions:access_list_create"),
            data={
                "name": "自部署閲覧ACL",
                "template": "c",
                "department": self.dept.pk,
            },
        )
        acl_c = AccessList.objects.get(name="自部署閲覧ACL")
        self.assertEqual(
            AccessListUserRole.objects.get(access_list=acl_c, user=self.u_dept).role,
            AclRole.VIEWER,
        )
        self.assertFalse(
            AccessListUserRole.objects.filter(
                access_list=acl_c, user=self.u_other
            ).exists()
        )

        # 自部署未指定で (a) はエラー（保存されない）
        resp_missing_dept = self.client.post(
            reverse("permissions:access_list_create"),
            data={"name": "失敗ACL", "template": "a", "department": ""},
        )
        self.assertEqual(resp_missing_dept.status_code, 200)
        self.assertFalse(AccessList.objects.filter(name="失敗ACL").exists())

        # 全社編集と全社閲覧に同じ UserGroup はエラー
        resp_dup_ug = self.client.post(
            reverse("permissions:access_list_create"),
            data={
                "name": "重複グループACL",
                "template": "b",
                "company_edit_group": self.ug_edit.pk,
                "company_view_group": self.ug_edit.pk,
            },
        )
        self.assertEqual(resp_dup_ug.status_code, 200)
        self.assertFalse(AccessList.objects.filter(name="重複グループACL").exists())


class AccessListOperationsAndDetailTests(TestCase):
    """詳細画面展開結果、行CRUD、確認フロー、並び替え、削除、手動再計算を検証する。"""

    def setUp(self):
        role = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="op_su", password="x", email="op_su@example.com"
        )
        self.admin_u = CustomUser.objects.create_user(
            username="op_admin",
            password="x",
            first_name="太郎",
            last_name="管理",
            email="admin@example.com",
            role=role,
        )
        self.admin_u.user_permissions.add(
            _perm("add_accesslist"), _perm("change_accesslist")
        )
        self.second_admin = CustomUser.objects.create_user(
            username="second_admin",
            password="x",
            first_name="花子",
            last_name="副管理",
            role=role,
        )
        self.second_admin.user_permissions.add(_perm("change_accesslist"))
        self.lacking_admin = CustomUser.objects.create_user(
            username="no_change_admin",
            password="x",
            first_name="次郎",
            last_name="権限なし",
            role=role,
        )
        self.dept = Department.objects.create(name="テスト課")
        self.editors = [
            CustomUser.objects.create_user(
                username=f"ed_user_{i:02d}",
                password="x",
                first_name=f"名{i:02d}",
                last_name="山田",
                department=self.dept,
                role=role,
            )
            for i in range(25)
        ]

        res = AccessListService.create_access_list(
            name="運用ACL",
            description="詳細と操作の検証用",
            created_by=self.admin_u,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.admin_u,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.second_admin,
                },
                {
                    "order": 3,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.dept,
                },
            ],
            enforce_permissions=True,
        )
        self.acl = res.access_list

    def test_detail_expanded_roles_search_filter_pagination_and_no_rebuild_on_get(self):
        self.client.force_login(self.admin_u)
        detail_url = reverse("permissions:access_list_detail", args=[self.acl.pk])

        # GET 表示中に権限再計算は行わない（§2.3.1.1(1)）
        with patch.object(
            AccessListService, "rebuild_for_access_list_id"
        ) as mock_rebuild, patch.object(
            AccessListService, "rebuild_for_access_list"
        ) as mock_rebuild_obj:
            resp = self.client.get(detail_url)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(mock_rebuild.called)
            self.assertFalse(mock_rebuild_obj.called)

        # 展開結果（27名: admin 2 + dept 25）がページネーション（20名/ページ）される
        self.assertContains(resp, "全 27 名")
        self.assertEqual(len(resp.context["page_obj"].object_list), 20)
        resp_p2 = self.client.get(detail_url, {"page": 2})
        self.assertEqual(len(resp_p2.context["page_obj"].object_list), 7)

        # 権限レベル絞り込み（管理者のみ → 2名）
        resp_admin = self.client.get(detail_url, {"role": "admin"})
        self.assertEqual(resp_admin.context["filtered_role_count"], 2)

        # 氏名・ユーザー名検索
        resp_q = self.client.get(detail_url, {"q": "ed_user_24"})
        self.assertEqual(resp_q.context["filtered_role_count"], 1)
        self.assertContains(resp_q, "ed_user_24")

    def test_entry_add_self_demote_confirmation_and_missing_change_perm_warning(self):
        self.client.force_login(self.admin_u)

        # change_accesslist を持たない lacking_admin を管理者追加すると画面に注意が出る
        resp_add = self.client.post(
            reverse("permissions:acl_entry_create", args=[self.acl.pk]),
            data={
                "target_type": "user",
                "target_user": self.lacking_admin.pk,
                "permission_level": AclPermissionLevel.ADMIN,
                "order": 3,
            },
            follow=True,
        )
        # duplicate order=3 (self.dept と同じ 3) はサービス検証で弾かれること
        self.assertEqual(resp_add.status_code, 200)
        self.assertContains(resp_add, "重複")

        # admin 先頭ルールの範囲 order=2 を空けて order=3 に dept をずらしてから order=3 か、既存末尾 order=4 は不可(非管理者の後ろ)→ order=3 を編集せず、既存の order=4 ではなく一旦 admin_u の行を編集または order 調整で確認
        # order=1: admin_u(ADMIN), order=2: second_admin(ADMIN), order=3: dept(EDITOR) → order=3 を削除して lacking_admin を order=3 ADMIN へ
        dept_entry = ACLEntry.objects.get(access_list=self.acl, order=3)
        resp_del_dept_get = self.client.get(
            reverse("permissions:acl_entry_delete", args=[self.acl.pk, dept_entry.pk])
        )
        self.assertContains(resp_del_dept_get, "app-btn--danger")
        self.client.post(
            reverse("permissions:acl_entry_delete", args=[self.acl.pk, dept_entry.pk])
        )
        resp_add_lacking = self.client.post(
            reverse("permissions:acl_entry_create", args=[self.acl.pk]),
            data={
                "target_type": "user",
                "target_user": self.lacking_admin.pk,
                "permission_level": AclPermissionLevel.ADMIN,
                "order": 3,
            },
            follow=True,
        )
        self.assertEqual(resp_add_lacking.status_code, 200)
        self.assertContains(resp_add_lacking, "change_accesslist")
        self.assertContains(resp_add_lacking, self.lacking_admin.username)

        # admin_u 自身を編集者に降格すると、保存前に確認画面が出る
        admin_entry = ACLEntry.objects.get(access_list=self.acl, order=1)
        resp_demote_1 = self.client.post(
            reverse("permissions:acl_entry_update", args=[self.acl.pk, admin_entry.pk]),
            data={
                "target_type": "user",
                "target_user": self.admin_u.pk,
                "permission_level": AclPermissionLevel.EDITOR,
                "order": 4,
            },
        )
        self.assertEqual(resp_demote_1.status_code, 200)
        self.assertContains(resp_demote_1, "管理者権限変更の確認")
        # この時点ではまだ ADMIN のまま
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=self.acl, user=self.admin_u
            ).role,
            AclRole.ADMIN,
        )

        # confirm_self_demote=1 で確定保存される
        resp_demote_2 = self.client.post(
            reverse("permissions:acl_entry_update", args=[self.acl.pk, admin_entry.pk]),
            data={
                "target_type": "user",
                "target_user": self.admin_u.pk,
                "permission_level": AclPermissionLevel.EDITOR,
                "order": 4,
                "confirm_self_demote": "1",
            },
            follow=True,
        )
        self.assertEqual(resp_demote_2.status_code, 200)
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=self.acl, user=self.admin_u
            ).role,
            AclRole.EDITOR,
        )

    def test_reorder_requires_confirmation_and_enforces_first_match_rules(self):
        self.client.force_login(self.admin_u)
        entries = list(ACLEntry.objects.filter(access_list=self.acl).order_by("order"))
        e1, e2, e3 = entries
        reorder_url = reverse("permissions:acl_entry_reorder", args=[self.acl.pk])

        # 非管理者(e3)を管理者より先頭へ移動しようとする並び替えは 400 で拒否
        bad_resp = self.client.post(
            reorder_url,
            data={"entry_ids": [str(e3.pk), str(e1.pk), str(e2.pk)], "confirmed": True},
            content_type="application/json",
        )
        self.assertEqual(bad_resp.status_code, 400)

        # e2 と e1 を入れ替える（両方 ADMIN）：まず confirmed=False で確認レスポンス、DB未変更
        preview_resp = self.client.post(
            reorder_url,
            data={"entry_ids": [str(e2.pk), str(e1.pk), str(e3.pk)], "confirmed": False},
            content_type="application/json",
        )
        self.assertEqual(preview_resp.status_code, 200)
        payload = preview_resp.json()
        self.assertTrue(payload["needs_confirmation"])
        e1.refresh_from_db()
        self.assertEqual(e1.order, 1)

        # confirmed=True で保存され ActionLog に記録される
        commit_resp = self.client.post(
            reorder_url,
            data={"entry_ids": [str(e2.pk), str(e1.pk), str(e3.pk)], "confirmed": True},
            content_type="application/json",
        )
        self.assertEqual(commit_resp.status_code, 200)
        e1.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual((e2.order, e1.order), (1, 2))
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.admin_u,
                action="access_list_updated",
                content_type__model="accesslist",
            ).exists()
        )

        # 基本情報編集画面（AccessListUpdateView）も正常更新＆ActionLog記録される
        resp_upd = self.client.post(
            reverse("permissions:access_list_update", args=[self.acl.pk]),
            data={"name": "運用ACL改", "description": "更新後説明"},
            follow=True,
        )
        self.assertEqual(resp_upd.status_code, 200)
        self.acl.refresh_from_db()
        self.assertEqual(self.acl.name, "運用ACL改")

    def test_delete_confirm_flow_protects_user_group_and_deletes_unreferenced_acl(self):
        self.client.force_login(self.admin_u)
        delete_url = reverse("permissions:access_list_delete", args=[self.acl.pk])

        # UserGroup 参照ありのときは GET 確認画面でも削除不可メッセージ、POST も拒否
        ug = UserGroup.objects.create(
            name="参照グループ", created_by=self.su, access_list=self.acl
        )
        resp_blocked_get = self.client.get(delete_url)
        self.assertEqual(resp_blocked_get.status_code, 200)
        self.assertContains(resp_blocked_get, "ユーザーグループから参照されている")
        self.assertNotContains(resp_blocked_get, ">削除する<")

        resp_blocked_post = self.client.post(delete_url)
        self.assertEqual(resp_blocked_post.status_code, 200)
        self.assertTrue(AccessList.objects.filter(pk=self.acl.pk).exists())

        # UserGroup を消せば確認画面(GET, app-btn--danger)経由で削除でき ActionLog に記録される
        ug.delete()
        resp_get = self.client.get(delete_url)
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "この操作は元に戻せません")
        self.assertContains(resp_get, "app-btn--danger")

        resp_post = self.client.post(delete_url, follow=True)
        self.assertEqual(resp_post.status_code, 200)
        self.assertFalse(AccessList.objects.filter(pk=self.acl.pk).exists())
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.admin_u,
                action="access_list_deleted",
                object_repr="運用ACL",
            ).exists()
        )

    def test_manual_rebuild_single_and_all_record_action_logs(self):
        # 単一再計算（ACL 管理者）
        self.client.force_login(self.lacking_admin)
        # lacking_admin をまだ管理者にしていないため second_admin（管理者）でテスト
        self.client.force_login(self.second_admin)
        resp_single = self.client.post(
            reverse("permissions:access_list_rebuild", args=[self.acl.pk]),
            follow=True,
        )
        self.assertEqual(resp_single.status_code, 200)
        self.assertContains(resp_single, "権限を再計算しました")
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.second_admin,
                action="acl_manual_rebuild",
                data__scope="single",
                data__status="success",
            ).exists()
        )

        # 全件再計算（スーパーユーザーのみ）
        self.client.force_login(self.su)
        resp_all = self.client.post(
            reverse("permissions:access_list_rebuild_all"),
            follow=True,
        )
        self.assertEqual(resp_all.status_code, 200)
        self.assertContains(resp_all, "全アクセスリスト")
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.su,
                action="acl_manual_rebuild",
                data__scope="all",
                data__status="success",
            ).exists()
        )
