"""ユーザ所属部署変更 UI・権限・LDAP制限・ACL再計算のテスト。"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.test import Client, TestCase
from django.urls import reverse

from accounts.constants import AuthSource
from accounts.models import Department, Role
from actionlogs.models import ActionLog
from permissions.models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)

User = get_user_model()


class UserDepartmentChangeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.role_admin = Role.objects.get(code="admin")
        cls.role_sales = Role.objects.get(code="sales")
        cls.role_viewer = Role.objects.get(code="viewer")
        cls.user_admin_group = Group.objects.get(name="user_admin")

        cls.dept_hq = Department.objects.create(
            name="営業本部",
            auth_source=AuthSource.LOCAL,
            sort_order=1,
            is_active=True,
        )
        cls.dept_sales1 = Department.objects.create(
            name="営業1課",
            parent=cls.dept_hq,
            auth_source=AuthSource.LOCAL,
            sort_order=2,
            is_active=True,
        )
        cls.dept_tech = Department.objects.create(
            name="技術部",
            auth_source=AuthSource.LOCAL,
            sort_order=3,
            is_active=True,
        )
        cls.dept_inactive = Department.objects.create(
            name="廃止部署",
            auth_source=AuthSource.LOCAL,
            sort_order=4,
            is_active=False,
        )

    def setUp(self):
        self.user_admin = User.objects.create_user(
            "dept_op_admin",
            password="x",
            role=self.role_sales,
            department=self.dept_tech,
        )
        self.user_admin.groups.add(self.user_admin_group)
        self.user_admin = User.objects.get(pk=self.user_admin.pk)

        self.superuser = User.objects.create_superuser(
            "dept_su",
            email="su@example.com",
            password="x",
            role=self.role_admin,
            department=self.dept_tech,
        )

        self.no_perm_user = User.objects.create_user(
            "dept_no_perm",
            password="x",
            role=self.role_viewer,
            department=self.dept_tech,
        )

        self.target_local = User.objects.create_user(
            "dept_target_local",
            password="x",
            role=self.role_sales,
            department=self.dept_sales1,
        )
        self.target_admin_role = User.objects.create_user(
            "dept_target_admin",
            password="x",
            role=self.role_admin,
            department=self.dept_sales1,
        )
        self.target_ldap = User.objects.create_user(
            "dept_target_ldap",
            password="x",
            role=self.role_sales,
            auth_source=AuthSource.LDAP,
            department=self.dept_sales1,
        )
        self.target_retired = User.objects.create_user(
            "dept_target_retired",
            password="x",
            role=self.role_viewer,
            department=self.dept_sales1,
            is_active=False,
        )

        self.client = Client()

    def _url(self, user):
        return reverse("accounts:change_user_department", kwargs={"user_id": user.pk})

    # ---- 権限テスト ----

    def test_user_admin_can_change_other_user_and_admin_role_user_department(self):
        self.client.force_login(self.user_admin)

        # 一覧・詳細画面に対象ユーザーの「部署変更」リンクが出る
        list_resp = self.client.get(reverse("accounts:user_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, self._url(self.target_local))
        self.assertContains(list_resp, self._url(self.target_admin_role))

        detail_resp = self.client.get(
            reverse("accounts:user_detail", kwargs={"user_id": self.target_admin_role.pk})
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, self._url(self.target_admin_role))
        # 管理者ロールのロール変更禁止は維持される
        self.assertNotContains(
            detail_resp,
            reverse("accounts:assign_role", kwargs={"user_id": self.target_admin_role.pk}),
        )

        # 有効部署のみ選択肢に出て、無効部署は出ない
        form_resp = self.client.get(self._url(self.target_local))
        self.assertEqual(form_resp.status_code, 200)
        self.assertContains(form_resp, "未設定")
        self.assertContains(form_resp, "営業1課")
        self.assertNotContains(form_resp, "廃止部署")

        # 管理者ロールのユーザーの部署を変更 + ActionLog 確認
        post_resp = self.client.post(
            self._url(self.target_admin_role),
            {"department": self.dept_tech.pk},
        )
        self.assertEqual(post_resp.status_code, 302)
        self.target_admin_role.refresh_from_db()
        self.assertEqual(self.target_admin_role.department_id, self.dept_tech.pk)

        log = ActionLog.objects.filter(
            action="user_department_changed",
            object_id=str(self.target_admin_role.pk),
        ).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.user_id, self.user_admin.pk)

        # 未設定への変更
        unset_resp = self.client.post(
            self._url(self.target_local),
            {"department": ""},
        )
        self.assertEqual(unset_resp.status_code, 302)
        self.target_local.refresh_from_db()
        self.assertIsNone(self.target_local.department_id)

        # 管理者ロールに対する AssignRoleView の拒否は変わらない
        perm_assign = Permission.objects.get(
            codename="assign_role_to_user", content_type__app_label="accounts"
        )
        self.user_admin.user_permissions.add(perm_assign)
        assign_resp = self.client.post(
            reverse("accounts:assign_role", kwargs={"user_id": self.target_admin_role.pk}),
            {"role": self.role_sales.pk},
        )
        self.assertEqual(assign_resp.status_code, 302)
        self.target_admin_role.refresh_from_db()
        self.assertEqual(self.target_admin_role.role_id, self.role_admin.pk)

    def test_no_permission_user_forbidden(self):
        self.client.force_login(self.no_perm_user)
        get_resp = self.client.get(self._url(self.target_local))
        self.assertEqual(get_resp.status_code, 403)
        post_resp = self.client.post(
            self._url(self.target_local),
            {"department": self.dept_tech.pk},
        )
        self.assertEqual(post_resp.status_code, 403)
        self.target_local.refresh_from_db()
        self.assertEqual(self.target_local.department_id, self.dept_sales1.pk)

    def test_self_department_change_forbidden_for_non_superuser_and_allowed_for_superuser(self):
        # 非スーパーユーザーのユーザー管理者は自分自身を変更できない（UI導線なし + 403）
        self.client.force_login(self.user_admin)
        self_detail = self.client.get(
            reverse("accounts:user_detail", kwargs={"user_id": self.user_admin.pk})
        )
        self.assertEqual(self_detail.status_code, 200)
        self.assertNotContains(self_detail, self._url(self.user_admin))

        get_self = self.client.get(self._url(self.user_admin))
        self.assertEqual(get_self.status_code, 403)
        post_self = self.client.post(
            self._url(self.user_admin),
            {"department": self.dept_hq.pk},
        )
        self.assertEqual(post_self.status_code, 403)
        self.user_admin.refresh_from_db()
        self.assertEqual(self.user_admin.department_id, self.dept_tech.pk)

        # スーパーユーザーは自分自身の部署を変更できる
        self.client.force_login(self.superuser)
        su_detail = self.client.get(
            reverse("accounts:user_detail", kwargs={"user_id": self.superuser.pk})
        )
        self.assertEqual(su_detail.status_code, 200)
        self.assertContains(su_detail, self._url(self.superuser))

        su_post = self.client.post(
            self._url(self.superuser),
            {"department": self.dept_hq.pk},
        )
        self.assertEqual(su_post.status_code, 302)
        self.superuser.refresh_from_db()
        self.assertEqual(self.superuser.department_id, self.dept_hq.pk)

    # ---- LDAP / 退職者 制限テスト ----

    def test_ldap_and_retired_users_cannot_change_department(self):
        self.client.force_login(self.superuser)

        # LDAP ユーザー: 詳細画面に理由が出て変更ボタンは出ない + 直打ち 403
        ldap_detail = self.client.get(
            reverse("accounts:user_detail", kwargs={"user_id": self.target_ldap.pk})
        )
        self.assertEqual(ldap_detail.status_code, 200)
        self.assertNotContains(ldap_detail, self._url(self.target_ldap))
        self.assertContains(
            ldap_detail, "LDAP連携ユーザーのため、この画面から部署を変更できません。"
        )
        self.assertEqual(self.client.get(self._url(self.target_ldap)).status_code, 403)
        self.assertEqual(
            self.client.post(
                self._url(self.target_ldap), {"department": self.dept_tech.pk}
            ).status_code,
            403,
        )

        # 退職者: 変更ボタンは出ず + 直打ち 403
        retired_detail = self.client.get(
            reverse("accounts:user_detail", kwargs={"user_id": self.target_retired.pk})
        )
        self.assertEqual(retired_detail.status_code, 200)
        self.assertNotContains(retired_detail, self._url(self.target_retired))
        self.assertEqual(self.client.get(self._url(self.target_retired)).status_code, 403)
        self.assertEqual(
            self.client.post(
                self._url(self.target_retired), {"department": self.dept_tech.pk}
            ).status_code,
            403,
        )

    # ---- ACL 権限再計算テスト ----

    def test_department_change_recalculates_acl_and_rejects_zero_admin(self):
        dept_ct = ContentType.objects.get_for_model(Department)
        user_ct = ContentType.objects.get_for_model(User)

        # ACL1: superuser が管理者、営業本部が閲覧者（営業1課も継承）、技術部が編集者
        acl_dept = AccessList.objects.create(
            name="部署別ACL", created_by=self.superuser
        )
        ACLEntry.objects.create(
            access_list=acl_dept,
            order=1,
            permission_level=AclPermissionLevel.ADMIN,
            target_content_type=user_ct,
            target_object_id=str(self.superuser.pk),
        )
        ACLEntry.objects.create(
            access_list=acl_dept,
            order=2,
            permission_level=AclPermissionLevel.EDITOR,
            target_content_type=dept_ct,
            target_object_id=str(self.dept_tech.pk),
        )
        ACLEntry.objects.create(
            access_list=acl_dept,
            order=3,
            permission_level=AclPermissionLevel.VIEWER,
            target_content_type=dept_ct,
            target_object_id=str(self.dept_hq.pk),
        )

        # ACL2: 技術部のみが管理者（技術部に所属する唯一の別ユーザー sole_admin 用）
        sole_admin = User.objects.create_user(
            "sole_dept_admin",
            password="x",
            role=self.role_sales,
            department=self.dept_hq,
        )
        dept_sole = Department.objects.create(
            name="監査室",
            auth_source=AuthSource.LOCAL,
            sort_order=5,
            is_active=True,
        )
        sole_admin.department = dept_sole
        sole_admin.save(update_fields=["department"])

        acl_sole = AccessList.objects.create(
            name="監査室専用ACL", created_by=self.superuser
        )
        ACLEntry.objects.create(
            access_list=acl_sole,
            order=1,
            permission_level=AclPermissionLevel.ADMIN,
            target_content_type=dept_ct,
            target_object_id=str(dept_sole.pk),
        )

        # 変更前: target_local (営業1課 ⊂ 営業本部) は acl_dept で viewer
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=acl_dept, user=self.target_local
            ).role,
            AclRole.VIEWER,
        )

        # ユーザー管理者が target_local を 技術部 へ異動 → acl_dept が editor に再計算される
        self.client.force_login(self.user_admin)
        resp = self.client.post(
            self._url(self.target_local),
            {"department": self.dept_tech.pk},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=acl_dept, user=self.target_local
            ).role,
            AclRole.EDITOR,
        )

        # さらに 未設定 へ異動 → acl_dept の権限が消える
        resp_unset = self.client.post(
            self._url(self.target_local),
            {"department": ""},
        )
        self.assertEqual(resp_unset.status_code, 302)
        self.assertFalse(
            AccessListUserRole.objects.filter(
                access_list=acl_dept, user=self.target_local
            ).exists()
        )

        # sole_admin を監査室から異動させると acl_sole の管理者が0人になるため拒否される
        resp_zero = self.client.post(
            self._url(sole_admin),
            {"department": self.dept_tech.pk},
        )
        self.assertEqual(resp_zero.status_code, 200)
        sole_admin.refresh_from_db()
        self.assertEqual(sole_admin.department_id, dept_sole.pk)
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=acl_sole, user=sole_admin
            ).role,
            AclRole.ADMIN,
        )
