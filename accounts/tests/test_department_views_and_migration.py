"""部署（Department）管理画面・権限・LDAP制限・親指定・拒否・migration のテスト（指示書 2-2c）。"""

from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.urls import reverse

from accounts.constants import ADMIN_ROLE_CODE, AuthSource
from accounts.models import CustomUser, Department, Role
from actionlogs.models import ActionLog
from permissions.models import AccessList, ACLEntry, AclPermissionLevel
from permissions.services import AccessListService


def _role(code: str = "sales", name: str = "営業") -> Role:
    role, _ = Role.objects.get_or_create(code=code, defaults={"name": name})
    return role


def _perm(codename: str, app_label: str = "accounts") -> Permission:
    return Permission.objects.get(
        content_type__app_label=app_label, codename=codename
    )


def _create_acl_with_entry(owner, name: str, target, level: str) -> AccessList:
    acl = AccessList.objects.create(name=name, created_by=owner)
    ACLEntry.objects.create(
        access_list=acl,
        order=1,
        permission_level=level,
        target=target,
    )
    if level != AclPermissionLevel.ADMIN:
        ACLEntry.objects.create(
            access_list=acl,
            order=0,
            permission_level=AclPermissionLevel.ADMIN,
            target=owner,
        )
    AccessListService.rebuild_for_access_list(acl)
    return acl


class DepartmentMigrationTests(TestCase):
    """0027_grant_department_permissions_to_user_admin マイグレーションの検証。"""

    def test_user_admin_group_has_department_crud_permissions(self):
        group = Group.objects.get(name="user_admin")
        codenames = set(
            group.permissions.filter(content_type__app_label="accounts").values_list(
                "codename", flat=True
            )
        )
        self.assertTrue(
            {"add_department", "change_department", "delete_department"}.issubset(
                codenames
            )
        )
        admin_role = Role.objects.get(code=ADMIN_ROLE_CODE)
        self.assertTrue(admin_role.default_groups.filter(pk=group.pk).exists())

        admin_user = CustomUser.objects.create_user(
            username="dept_mig_admin", password="x", role=admin_role
        )
        from accounts.services import apply_role

        apply_role(admin_user, admin_role)
        admin_user = CustomUser.objects.get(pk=admin_user.pk)
        self.assertTrue(admin_user.has_perm("accounts.add_department"))
        self.assertTrue(admin_user.has_perm("accounts.change_department"))
        self.assertTrue(admin_user.has_perm("accounts.delete_department"))


class DepartmentPermissionAndMenuTests(TestCase):
    """部署画面の権限（スーパーユーザー／個別権限／無権限）とメニュー入口の検証。"""

    def setUp(self):
        sales = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="d_su", password="x", email="d_su@example.com"
        )
        self.no_perm = CustomUser.objects.create_user(
            username="d_noperm", password="x", role=sales
        )
        self.viewer = CustomUser.objects.create_user(
            username="d_viewer", password="x", role=sales
        )
        self.viewer.user_permissions.add(_perm("view_department"))

        self.adder = CustomUser.objects.create_user(
            username="d_adder", password="x", role=sales
        )
        self.adder.user_permissions.add(_perm("add_department"))

        self.changer = CustomUser.objects.create_user(
            username="d_changer", password="x", role=sales
        )
        self.changer.user_permissions.add(_perm("change_department"))

        self.deleter = CustomUser.objects.create_user(
            username="d_deleter", password="x", role=sales
        )
        self.deleter.user_permissions.add(_perm("delete_department"))

        self.dept = Department.objects.create(name="テスト本部", code="HQ")

    def test_menu_visibility_and_permission_matrix(self):
        list_url = reverse("accounts:department_list")
        create_url = reverse("accounts:department_create")
        detail_url = reverse("accounts:department_detail", kwargs={"pk": self.dept.pk})
        update_url = reverse("accounts:department_update", kwargs={"pk": self.dept.pk})
        change_parent_url = reverse(
            "accounts:department_change_parent", kwargs={"pk": self.dept.pk}
        )
        move_url = reverse("accounts:department_move", kwargs={"pk": self.dept.pk})
        reorder_url = reverse("accounts:department_reorder")
        disable_url = reverse("accounts:department_disable", kwargs={"pk": self.dept.pk})
        enable_url = reverse("accounts:department_enable", kwargs={"pk": self.dept.pk})
        delete_url = reverse("accounts:department_delete", kwargs={"pk": self.dept.pk})

        # 権限なし → 入口非表示・全エンドポイント 403
        self.client.force_login(self.no_perm)
        resp_home = self.client.get(reverse("home"))
        self.assertNotContains(resp_home, "ユーザ管理")
        for url in (
            list_url,
            create_url,
            detail_url,
            update_url,
            change_parent_url,
            disable_url,
            enable_url,
            delete_url,
        ):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        for url in (
            create_url,
            update_url,
            change_parent_url,
            move_url,
            disable_url,
            enable_url,
            delete_url,
        ):
            self.assertEqual(self.client.post(url, {}).status_code, 403, url)
        self.assertEqual(
            self.client.post(
                reorder_url,
                {"parent_id": None, "ordered_ids": [self.dept.pk]},
                content_type="application/json",
            ).status_code,
            403,
        )

        # view_department のみ → 一覧/詳細のみ 200（⋮メニューやドラッグなし）、変更系は 403
        self.client.force_login(self.viewer)
        resp_home_v = self.client.get(reverse("home"))
        self.assertContains(resp_home_v, "ユーザ管理", count=2)
        self.assertContains(resp_home_v, f'href="{list_url}"', count=2)
        resp_list_v = self.client.get(list_url)
        self.assertEqual(resp_list_v.status_code, 200)
        self.assertContains(resp_list_v, ">部署</a>")
        self.assertNotContains(resp_list_v, "qt-row-menu")
        self.assertNotContains(resp_list_v, 'class="js-drag-handle')
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        for url in (
            create_url,
            update_url,
            change_parent_url,
            disable_url,
            enable_url,
            delete_url,
        ):
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(self.client.post(move_url, {"direction": "up"}).status_code, 403)
        self.assertEqual(
            self.client.post(
                reorder_url,
                {"parent_id": None, "ordered_ids": [self.dept.pk]},
                content_type="application/json",
            ).status_code,
            403,
        )

        # add_department のみ → 作成 200、メニューに「下に部署を追加」のみ、編集/削除は 403
        self.client.force_login(self.adder)
        self.assertEqual(self.client.get(create_url).status_code, 200)
        resp_list_add = self.client.get(list_url)
        self.assertContains(resp_list_add, "下に部署を追加")
        self.assertNotContains(resp_list_add, "親部署を変える")
        self.assertNotContains(resp_list_add, ">削除<")
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(self.client.get(change_parent_url).status_code, 403)
        self.assertEqual(self.client.get(delete_url).status_code, 403)

        # change_department のみ → 編集/親変更/無効化 200、作成/削除は 403
        self.client.force_login(self.changer)
        self.assertEqual(self.client.get(update_url).status_code, 200)
        self.assertEqual(self.client.get(change_parent_url).status_code, 200)
        self.assertEqual(self.client.get(disable_url).status_code, 200)
        self.assertEqual(self.client.get(create_url).status_code, 403)
        self.assertEqual(self.client.get(delete_url).status_code, 403)

        # delete_department のみ → 削除確認 200、作成/編集は 403
        self.client.force_login(self.deleter)
        self.assertEqual(self.client.get(delete_url).status_code, 200)
        self.assertEqual(self.client.get(create_url).status_code, 403)
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(self.client.get(change_parent_url).status_code, 403)

        # スーパーユーザー → すべて 200
        self.client.force_login(self.su)
        for url in (
            list_url,
            create_url,
            detail_url,
            update_url,
            change_parent_url,
            disable_url,
            delete_url,
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class DepartmentHierarchyAndCrudTests(TestCase):
    """ツリー字下げ表示・詳細情報・作成/編集・親指定制限・ActionLog を検証する。"""

    def setUp(self):
        admin_role = _role(ADMIN_ROLE_CODE, "管理者")
        self.operator = CustomUser.objects.create_user(
            username="dept_admin_op", password="x", role=admin_role
        )
        from accounts.services import apply_role

        apply_role(self.operator, admin_role)
        self.su = CustomUser.objects.create_superuser(
            username="dept_crud_su", password="x", email="dcs@example.com"
        )
        self.root = Department.objects.create(name="営業本部", code="SALES-HQ", sort_order=1)
        self.child = Department.objects.create(
            name="第一営業部", code="SALES-1", parent=self.root, sort_order=1
        )
        self.grandchild = Department.objects.create(
            name="第一課", parent=self.child, sort_order=1
        )
        self.inactive_dept = Department.objects.create(
            name="旧事業部", is_active=False, sort_order=2
        )
        self.member_user = CustomUser.objects.create_user(
            username="member1", password="x", department=self.root, is_active=True
        )
        self.retired_user = CustomUser.objects.create_user(
            username="member_retired", password="x", department=self.root, is_active=False
        )

    def test_list_tree_indentation_and_inactive_distinction(self):
        self.client.force_login(self.operator)
        resp = self.client.get(reverse("accounts:department_list"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # 親 → 子 → 孫の順に並び、段ごとに字下げ幅が増える
        self.assertIn('data-depth="0"', html)
        self.assertIn('data-indent-px="0"', html)
        self.assertIn("padding-left: 20px;", html)
        self.assertIn('data-indent-px="20"', html)
        self.assertIn("padding-left: 40px;", html)
        self.assertIn('data-indent-px="40"', html)
        self.assertLess(html.index("営業本部"), html.index("第一営業部"))
        self.assertLess(html.index("第一営業部"), html.index("第一課"))

        # 無効部署が視覚的・クラス的に区別でき、折りたたみ・一括開閉ボタンが出ること
        self.assertIn("app-row--inactive", html)
        self.assertIn(">無効</span>", html)
        self.assertIn("js-dept-collapse-btn", html)
        self.assertIn("deptExpandAllBtn", html)
        self.assertIn("deptCollapseAllBtn", html)
        # 一覧に表示順の数字・見出しは出ない
        self.assertNotIn("<th>表示順</th>", html)

    def test_detail_shows_users_children_hierarchy_and_acl_count_without_membership_controls(self):
        _create_acl_with_entry(
            self.su, "非公開ACL名", self.root, AclPermissionLevel.VIEWER
        )
        self.client.force_login(self.operator)
        resp = self.client.get(
            reverse("accounts:department_detail", kwargs={"pk": self.root.pk})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "<h1>部署詳細</h1>")
        self.assertContains(resp, "第一営業部")
        self.assertContains(resp, "member1")
        self.assertContains(resp, "member_retired")
        self.assertContains(resp, "1 件")
        # 表示順の行を出さない・ACL名は漏らさない・所属変更欄を出さない
        self.assertNotContains(resp, "表示順")
        self.assertNotContains(resp, "非公開ACL名")
        self.assertNotContains(resp, "メンバーを追加")

        # 孫部署の詳細では「営業本部 ＞ 第一営業部 ＞ 第一課」と上の部署リンクが出る
        resp_gc = self.client.get(
            reverse("accounts:department_detail", kwargs={"pk": self.grandchild.pk})
        )
        self.assertEqual(resp_gc.status_code, 200)
        gc_html = resp_gc.content.decode("utf-8")
        self.assertIn("app-dept-breadcrumb", gc_html)
        self.assertIn("営業本部", gc_html)
        self.assertIn("第一営業部", gc_html)
        self.assertIn("第一課", gc_html)
        self.assertIn(
            reverse("accounts:department_detail", kwargs={"pk": self.root.pk}), gc_html
        )
        self.assertIn(
            reverse("accounts:department_detail", kwargs={"pk": self.child.pk}), gc_html
        )

    def test_create_update_and_parent_change_self_descendant_exclusion(self):
        self.client.force_login(self.operator)

        # 作成画面には「表示順」を出さず、同じ親の一番下に入る
        resp_create_get = self.client.get(reverse("accounts:department_create"))
        self.assertEqual(resp_create_get.status_code, 200)
        self.assertNotContains(resp_create_get, "表示順")

        # 作成（コード空でも複数作成でき、ActionLog に記録される）
        resp_c1 = self.client.post(
            reverse("accounts:department_create"),
            {"name": "あいう部", "code": "", "parent": ""},
        )
        self.assertEqual(resp_c1.status_code, 302)
        created = Department.objects.get(name="あいう部")
        self.assertIsNone(created.code)
        self.assertEqual(created.auth_source, AuthSource.LOCAL)
        # 既存の最上位（営業本部 sort=1, 旧事業部 sort=2）より下になる
        self.assertGreater(created.sort_order, self.inactive_dept.sort_order)
        self.assertTrue(
            ActionLog.objects.filter(
                action="department_created", object_repr="あいう部"
            ).exists()
        )

        # 「下に部署を追加」の ?parent= 指定で親が初期選択される
        resp_add_child_get = self.client.get(
            reverse("accounts:department_create") + f"?parent={created.pk}"
        )
        self.assertEqual(resp_add_child_get.status_code, 200)
        self.assertEqual(resp_add_child_get.context["form"].initial.get("parent"), created.pk)

        resp_c2 = self.client.post(
            reverse("accounts:department_create"),
            {"name": "企画部", "code": "", "parent": str(created.pk)},
        )
        self.assertEqual(resp_c2.status_code, 302)

        # 編集画面では名前・コードのみ（親部署・表示順は出さない）
        update_url = reverse("accounts:department_update", kwargs={"pk": self.root.pk})
        resp_edit_get = self.client.get(update_url)
        self.assertEqual(resp_edit_get.status_code, 200)
        self.assertNotContains(resp_edit_get, "表示順")
        self.assertNotIn("parent", resp_edit_get.context["form"].fields)

        resp_edit_ok = self.client.post(
            update_url,
            {"name": "営業本部（改）", "code": "SALES-HQ-2"},
        )
        self.assertEqual(resp_edit_ok.status_code, 302)
        self.root.refresh_from_db()
        self.assertEqual(self.root.name, "営業本部（改）")
        self.assertEqual(self.root.code, "SALES-HQ-2")
        self.assertIsNone(self.root.parent_id)
        self.assertTrue(
            ActionLog.objects.filter(
                action="department_updated", object_repr="営業本部（改）"
            ).exists()
        )

        # 親部署変更画面では自分自身と下の部署（第一営業部・第一課）を選べない
        cp_url = reverse("accounts:department_change_parent", kwargs={"pk": self.root.pk})
        resp_cp_get = self.client.get(cp_url)
        self.assertEqual(resp_cp_get.status_code, 200)
        parent_field = resp_cp_get.context["form"].fields["parent"]
        parent_pks = set(parent_field.queryset.values_list("pk", flat=True))
        self.assertNotIn(self.root.pk, parent_pks)
        self.assertNotIn(self.child.pk, parent_pks)
        self.assertNotIn(self.grandchild.pk, parent_pks)
        self.assertIn(created.pk, parent_pks)

        # 直 POST でも自分自身・下の部署は親にできない（confirm=1 バイパスも不可）
        for invalid_parent_pk in (self.root.pk, self.child.pk, self.grandchild.pk):
            for extra in ({}, {"confirm": "1"}):
                resp_bad = self.client.post(
                    cp_url, {"parent": str(invalid_parent_pk), **extra}
                )
                self.assertEqual(resp_bad.status_code, 200)
                self.root.refresh_from_db()
                self.assertIsNone(self.root.parent_id)

        # 親変更 Step 1 → 確認画面 → Step 2 (confirm=1) で親変更確定・ActionLog 記録
        resp_preview = self.client.post(cp_url, {"parent": str(created.pk)})
        self.assertEqual(resp_preview.status_code, 200)
        self.assertContains(resp_preview, "親部署の変更")
        self.assertContains(resp_preview, "変更する")
        self.root.refresh_from_db()
        self.assertIsNone(self.root.parent_id)

        resp_confirm = self.client.post(
            cp_url, {"parent": str(created.pk), "confirm": "1"}
        )
        self.assertEqual(resp_confirm.status_code, 302)
        self.root.refresh_from_db()
        self.assertEqual(self.root.parent_id, created.pk)
        self.assertTrue(
            ActionLog.objects.filter(
                action="department_parent_changed", object_repr="営業本部（改）"
            ).exists()
        )


class DepartmentLdapRestrictionTests(TestCase):
    """LDAP から読み込んだ部署の制限・無効化・削除（確認警告つき）のテスト。"""

    def setUp(self):
        self.su = CustomUser.objects.create_superuser(
            username="d_ldap_su", password="x", email="dl@example.com"
        )
        self.ldap_dept = Department.objects.create(
            name="LDAP開発部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=Dev,dc=example,dc=com",
            ldap_uid="uid-dev-001",
            is_active=True,
        )

    def test_ldap_department_cannot_be_edited_but_can_be_disabled_and_deleted(self):
        self.client.force_login(self.su)

        # 一覧・詳細に編集・親変更・子追加導線を出さない
        resp_list = self.client.get(reverse("accounts:department_list"))
        update_url = reverse(
            "accounts:department_update", kwargs={"pk": self.ldap_dept.pk}
        )
        cp_url = reverse(
            "accounts:department_change_parent", kwargs={"pk": self.ldap_dept.pk}
        )
        self.assertNotContains(resp_list, update_url)
        self.assertNotContains(resp_list, cp_url)
        self.assertNotContains(resp_list, "下に部署を追加")
        self.assertContains(resp_list, "無効化")
        self.assertContains(resp_list, "削除")
        resp_detail = self.client.get(
            reverse("accounts:department_detail", kwargs={"pk": self.ldap_dept.pk})
        )
        self.assertNotContains(resp_detail, update_url)
        self.assertNotContains(resp_detail, cp_url)
        self.assertContains(resp_detail, "LDAPから読み込まれた部署")

        # URL 直打ち GET/POST は 403 拒否
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(
            self.client.post(update_url, {"name": "改ざん"}).status_code, 403
        )
        self.assertEqual(self.client.get(cp_url).status_code, 403)
        self.assertEqual(
            self.client.post(cp_url, {"parent": "", "confirm": "1"}).status_code, 403
        )
        self.ldap_dept.refresh_from_db()
        self.assertEqual(self.ldap_dept.name, "LDAP開発部")

        # 無効化 → 有効化は実行できる
        disable_url = reverse(
            "accounts:department_disable", kwargs={"pk": self.ldap_dept.pk}
        )
        self.assertEqual(self.client.get(disable_url).status_code, 200)
        self.assertEqual(self.client.post(disable_url, {}).status_code, 302)
        self.ldap_dept.refresh_from_db()
        self.assertFalse(self.ldap_dept.is_active)

        enable_url = reverse(
            "accounts:department_enable", kwargs={"pk": self.ldap_dept.pk}
        )
        self.assertEqual(self.client.post(enable_url, {}).status_code, 302)
        self.ldap_dept.refresh_from_db()
        self.assertTrue(self.ldap_dept.is_active)

        # 削除確認画面に「LDAPに残っている部署は次のLDAP読み込みで作り直される」旨を出し、削除できる
        delete_url = reverse(
            "accounts:department_delete", kwargs={"pk": self.ldap_dept.pk}
        )
        resp_del_get = self.client.get(delete_url)
        self.assertEqual(resp_del_get.status_code, 200)
        self.assertContains(resp_del_get, "次のLDAP読み込みで作り直されます")
        self.assertContains(resp_del_get, "app-btn app-btn--danger")

        resp_del_post = self.client.post(delete_url, {})
        self.assertEqual(resp_del_post.status_code, 302)
        self.assertFalse(Department.objects.filter(pk=self.ldap_dept.pk).exists())
        self.assertTrue(
            ActionLog.objects.filter(
                action="department_deleted", object_repr="LDAP開発部"
            ).exists()
        )


class DepartmentRefusalAndZeroAdminTests(TestCase):
    """無効化拒否・親変更による管理者0人拒否・ACL使用/子部署削除拒否・ActionLog のテスト。"""

    def setUp(self):
        admin_role = _role(ADMIN_ROLE_CODE, "管理者")
        sales_role = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="d_ref_su", password="x", email="dr@example.com"
        )
        self.dept_op = CustomUser.objects.create_user(
            username="d_ref_op", password="x", role=sales_role
        )
        self.dept_op.user_permissions.add(
            _perm("change_department"), _perm("delete_department")
        )

        self.hq = Department.objects.create(name="本社")
        self.branch = Department.objects.create(name="関東支社", parent=self.hq)
        self.other_hq = Department.objects.create(name="関西本部")
        self.empty_dept = Department.objects.create(name="無人課")
        self.retired_only_dept = Department.objects.create(name="退職者のみ課")

        self.u_branch = CustomUser.objects.create_user(
            username="branch_u", password="x", department=self.branch, is_active=True
        )
        CustomUser.objects.create_user(
            username="retired_u",
            password="x",
            department=self.retired_only_dept,
            is_active=False,
        )

    def test_disable_blocked_when_active_users_belong_and_allowed_for_retired_only(self):
        self.client.force_login(self.dept_op)

        # 有効なユーザーがいる部署は無効化できない
        disable_branch_url = reverse(
            "accounts:department_disable", kwargs={"pk": self.branch.pk}
        )
        resp_get = self.client.get(disable_branch_url)
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "有効なユーザーが所属しているため、無効化できません。")
        self.assertFalse(resp_get.context["can_execute"])

        resp_post = self.client.post(disable_branch_url, {})
        self.assertEqual(resp_post.status_code, 200)
        self.branch.refresh_from_db()
        self.assertTrue(self.branch.is_active)

        # 退職者（無効ユーザー）のみの場合は無効化・有効化できる（ActionLog 記録）
        disable_ret_url = reverse(
            "accounts:department_disable", kwargs={"pk": self.retired_only_dept.pk}
        )
        self.assertEqual(self.client.post(disable_ret_url, {}).status_code, 302)
        self.retired_only_dept.refresh_from_db()
        self.assertFalse(self.retired_only_dept.is_active)
        self.assertTrue(
            ActionLog.objects.filter(
                action="department_disabled", object_repr="退職者のみ課"
            ).exists()
        )

        enable_ret_url = reverse(
            "accounts:department_enable", kwargs={"pk": self.retired_only_dept.pk}
        )
        self.assertEqual(self.client.post(enable_ret_url, {}).status_code, 302)
        self.retired_only_dept.refresh_from_db()
        self.assertTrue(self.retired_only_dept.is_active)
        self.assertTrue(
            ActionLog.objects.filter(
                action="department_enabled", object_repr="退職者のみ課"
            ).exists()
        )

    def test_parent_change_blocked_when_acl_becomes_zero_admins(self):
        # 本社のみが管理者の ACL → 唯一の管理者ユーザー u_branch が関東支社にいる
        _create_acl_with_entry(
            self.su, "秘密の本社ACL", self.hq, AclPermissionLevel.ADMIN
        )

        cp_branch_url = reverse(
            "accounts:department_change_parent", kwargs={"pk": self.branch.pk}
        )

        # ACL閲覧権限のない操作者 → 確認表示・確定POSTとも拒否かつ ACL 名を伏せる
        self.client.force_login(self.dept_op)
        resp_block_op = self.client.post(
            cp_branch_url, {"parent": str(self.other_hq.pk)}
        )
        self.assertEqual(resp_block_op.status_code, 200)
        self.assertContains(resp_block_op, "閲覧権限のないACL 1件")
        self.assertNotContains(resp_block_op, "秘密の本社ACL")
        self.assertFalse(resp_block_op.context["can_execute"])

        resp_block_op_confirm = self.client.post(
            cp_branch_url, {"parent": str(self.other_hq.pk), "confirm": "1"}
        )
        self.assertEqual(resp_block_op_confirm.status_code, 200)
        self.branch.refresh_from_db()
        self.assertEqual(self.branch.parent_id, self.hq.pk)

        # スーパーユーザー → 拒否かつ ACL 名を出す
        self.client.force_login(self.su)
        resp_block_su = self.client.post(
            cp_branch_url, {"parent": str(self.other_hq.pk), "confirm": "1"}
        )
        self.assertEqual(resp_block_su.status_code, 200)
        self.assertContains(resp_block_su, "秘密の本社ACL")
        self.branch.refresh_from_db()
        self.assertEqual(self.branch.parent_id, self.hq.pk)

    def test_delete_blocked_when_children_exist_or_used_in_acl(self):
        _create_acl_with_entry(
            self.su, "秘密の参照ACL", self.empty_dept, AclPermissionLevel.VIEWER
        )
        self.client.force_login(self.su)

        # 下の部署がある部署は削除できない
        del_hq_url = reverse("accounts:department_delete", kwargs={"pk": self.hq.pk})
        resp_hq_get = self.client.get(del_hq_url)
        self.assertEqual(resp_hq_get.status_code, 200)
        self.assertContains(resp_hq_get, "下の部署が存在するため、削除できません")
        self.assertFalse(resp_hq_get.context["can_execute"])
        self.assertNotContains(resp_hq_get, "削除する")
        resp_hq_post = self.client.post(del_hq_url, {})
        self.assertEqual(resp_hq_post.status_code, 200)
        self.assertTrue(Department.objects.filter(pk=self.hq.pk).exists())

        # ACL で使われている部署は閲覧者レベルでも削除できない（件数のみ表示）
        del_empty_url = reverse(
            "accounts:department_delete", kwargs={"pk": self.empty_dept.pk}
        )
        resp_acl_get = self.client.get(del_empty_url)
        self.assertEqual(resp_acl_get.status_code, 200)
        self.assertContains(resp_acl_get, "1 件のACLで使われているため、削除できません")
        self.assertNotContains(resp_acl_get, "秘密の参照ACL")
        self.assertFalse(resp_acl_get.context["can_execute"])
        self.assertNotContains(resp_acl_get, "削除する")
        resp_acl_post = self.client.post(del_empty_url, {})
        self.assertEqual(resp_acl_post.status_code, 200)
        self.assertTrue(Department.objects.filter(pk=self.empty_dept.pk).exists())


class DepartmentReorderAndMenuTests(TestCase):
    """同じ親の中での並べ替え（ドラッグ・上下）・越境拒否・権限制御を検証する。"""

    def setUp(self):
        sales_role = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="d_ord_su", password="x", email="do@example.com"
        )
        self.no_perm = CustomUser.objects.create_user(
            username="d_ord_noperm", password="x", role=sales_role
        )
        self.changer = CustomUser.objects.create_user(
            username="d_ord_changer", password="x", role=sales_role
        )
        self.changer.user_permissions.add(_perm("change_department"))

        self.root_a = Department.objects.create(name="営業本部", sort_order=0)
        self.root_b = Department.objects.create(
            name="技術部", auth_source=AuthSource.LDAP, sort_order=1
        )
        self.child_a1 = Department.objects.create(
            name="営業1課", parent=self.root_a, sort_order=0
        )
        self.child_a2 = Department.objects.create(
            name="営業2課", parent=self.root_a, sort_order=1
        )
        self.child_b1 = Department.objects.create(
            name="開発1課", parent=self.root_b, sort_order=0
        )

    def test_reorder_within_same_parent_and_reject_cross_parent_or_unauthorized(self):
        reorder_url = reverse("accounts:department_reorder")

        # 権限のないユーザーは拒否（403）され順序も変わらない
        self.client.force_login(self.no_perm)
        resp_forbid = self.client.post(
            reorder_url,
            {"parent_id": None, "ordered_ids": [self.root_b.pk, self.root_a.pk]},
            content_type="application/json",
        )
        self.assertEqual(resp_forbid.status_code, 403)

        self.client.force_login(self.changer)

        # 別親の子部署を混ぜた並べ替え・親子をまたぐ指定は 400 で拒否
        resp_cross = self.client.post(
            reorder_url,
            {
                "parent_id": None,
                "ordered_ids": [self.root_b.pk, self.child_a1.pk],
            },
            content_type="application/json",
        )
        self.assertEqual(resp_cross.status_code, 400)
        resp_wrong_parent = self.client.post(
            reorder_url,
            {
                "parent_id": self.root_a.pk,
                "ordered_ids": [self.child_a2.pk, self.child_b1.pk],
            },
            content_type="application/json",
        )
        self.assertEqual(resp_wrong_parent.status_code, 400)

        # 同じ親（最上位）内で並べ替え → 親子関係と配下は壊れず、一覧では配下も一緒に移動して表示される
        resp_ok = self.client.post(
            reorder_url,
            {"parent_id": None, "ordered_ids": [self.root_b.pk, self.root_a.pk]},
            content_type="application/json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.root_a.refresh_from_db()
        self.root_b.refresh_from_db()
        self.child_a1.refresh_from_db()
        self.child_b1.refresh_from_db()
        self.assertLess(self.root_b.sort_order, self.root_a.sort_order)
        self.assertEqual(self.child_a1.parent_id, self.root_a.pk)
        self.assertEqual(self.child_b1.parent_id, self.root_b.pk)

        resp_list = self.client.get(reverse("accounts:department_list"))
        html = resp_list.content.decode("utf-8")
        self.assertLess(html.index("技術部"), html.index("開発1課"))
        self.assertLess(html.index("開発1課"), html.index("営業本部"))
        self.assertLess(html.index("営業本部"), html.index("営業1課"))

        # 同じ親（営業本部）配下の並べ替え（上下移動 POST も含む）
        move_url = reverse(
            "accounts:department_move", kwargs={"pk": self.child_a2.pk}
        )
        resp_move = self.client.post(move_url, {"direction": "up"})
        self.assertEqual(resp_move.status_code, 302)
        self.child_a1.refresh_from_db()
        self.child_a2.refresh_from_db()
        self.assertLess(self.child_a2.sort_order, self.child_a1.sort_order)
        self.assertEqual(self.child_a1.parent_id, self.root_a.pk)
        self.assertEqual(self.child_a2.parent_id, self.root_a.pk)
        self.assertTrue(ActionLog.objects.filter(action="department_reordered").exists())
