"""UserGroup 管理画面・権限・ACL差し替え・メンバー追加除外・削除拒否・migration のテスト（指示書 2-2b）。"""

from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse

from accounts.constants import ADMIN_ROLE_CODE
from accounts.models import CustomUser, Role, UserGroup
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


def _perm(codename: str, app_label: str = "accounts") -> Permission:
    return Permission.objects.get(
        content_type__app_label=app_label, codename=codename
    )


class UserGroupMigrationTests(TestCase):
    """0026_grant_add_usergroup_to_user_admin マイグレーションの検証。"""

    def test_user_admin_group_has_add_usergroup_only(self):
        group = Group.objects.get(name="user_admin")
        codenames = set(
            group.permissions.filter(content_type__app_label="accounts").values_list(
                "codename", flat=True
            )
        )
        self.assertIn("add_usergroup", codenames)
        # change_usergroup / delete_usergroup は使わないため配布しない（§3.4 / §4.4）
        self.assertNotIn("change_usergroup", codenames)
        self.assertNotIn("delete_usergroup", codenames)

        admin_role = Role.objects.get(code=ADMIN_ROLE_CODE)
        self.assertTrue(admin_role.default_groups.filter(pk=group.pk).exists())


class UserGroupMenuCreateAndPermissionTests(TestCase):
    """メニュー入口・ACL画面からのリンク・作成（専用ACL同時作成）・機能権限不要の編集認可を検証する。"""

    def setUp(self):
        sales = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="ug_su", password="x", email="ug_su@example.com"
        )
        self.creator_with_both = CustomUser.objects.create_user(
            username="ug_creator_both", password="x", role=sales
        )
        self.creator_with_both.user_permissions.add(
            _perm("add_usergroup", "accounts"),
            _perm("add_accesslist", "permissions"),
            _perm("change_accesslist", "permissions"),
        )
        self.creator_ug_only = CustomUser.objects.create_user(
            username="ug_creator_only", password="x", role=sales
        )
        self.creator_ug_only.user_permissions.add(_perm("add_usergroup", "accounts"))

        # 機能権限ゼロの一般社員だが、グループ自身の ACL では ADMIN
        self.plain_acl_admin = CustomUser.objects.create_user(
            username="ug_plain_admin", password="x", role=sales
        )
        self.plain_acl_viewer = CustomUser.objects.create_user(
            username="ug_plain_viewer", password="x", role=sales
        )
        self.outsider = CustomUser.objects.create_user(
            username="ug_outsider", password="x", role=sales
        )

        self.acl_group = AccessListService.create_access_list(
            name="グループ管理ACL",
            created_by=self.creator_with_both,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.creator_with_both,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.plain_acl_admin,
                },
                {
                    "order": 3,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": self.plain_acl_viewer,
                },
            ],
            enforce_permissions=True,
        ).access_list

        self.acl_other = AccessListService.create_access_list(
            name="別ACL",
            created_by=self.su,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.su,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.plain_acl_admin,
                },
            ],
            enforce_permissions=True,
        ).access_list

        self.ug = AccessListService.create_user_group(
            name="既存グループ",
            description="検証用",
            created_by=self.creator_with_both,
            access_list=self.acl_group,
            enforce_permissions=True,
        )

    def test_menu_visibility_and_links_from_acl_detail_and_entry(self):
        ug_list_url = reverse("user_groups:user_group_list")
        # 権限ゼロかつグループACLに無関係な人には「ユーザ管理」を出さない
        self.client.force_login(self.outsider)
        resp_out = self.client.get(reverse("home"))
        self.assertNotContains(resp_out, "ユーザ管理")
        self.assertNotContains(resp_out, "ユーザーグループ")
        self.assertEqual(self.client.get(ug_list_url).status_code, 403)

        # add_usergroup のみのユーザー（ユーザ管理権限・ACL権限なし）には「ユーザ管理」がユーザーグループ画面へ向く
        self.client.force_login(self.creator_ug_only)
        resp_ug_only = self.client.get(reverse("home"))
        self.assertContains(resp_ug_only, "ユーザ管理", count=2)
        self.assertContains(resp_ug_only, f'href="{ug_list_url}"', count=2)
        self.assertNotContains(resp_ug_only, "アクセス管理")

        # ユーザーグループ画面では統合サイドバーが出て、ユーザ管理区分のみ表示・上メニュー「ユーザ管理」が選択中
        resp_ug_page = self.client.get(ug_list_url)
        self.assertContains(resp_ug_page, 'aria-label="ユーザ管理メニュー"', count=2)
        self.assertContains(resp_ug_page, "<span>ユーザ管理</span>")
        self.assertNotContains(resp_ug_page, "<span>データアクセス範囲設定</span>")
        self.assertRegex(
            resp_ug_page.content.decode("utf-8"),
            r'<a href="[^"]*" class="is-active active">ユーザ管理</a>',
        )

        # ACL の閲覧者にも「ユーザ管理」が出る
        self.client.force_login(self.plain_acl_viewer)
        self.assertContains(self.client.get(reverse("home")), "ユーザ管理", count=2)

        # ACL の行に self.ug を入れたとき、ACL詳細画面と行編集画面から UserGroup 詳細へ遷移できるリンクが出る
        entry = AccessListService.save_acl_entry(
            ACLEntry(
                access_list=self.acl_group,
                order=4,
                permission_level=AclPermissionLevel.VIEWER,
                target=self.ug,
            ),
            operator=self.creator_with_both,
            enforce_permissions=True,
        ).entries[-1]

        self.client.force_login(self.creator_with_both)
        ug_detail_url = reverse("user_groups:user_group_detail", args=[self.ug.pk])
        resp_acl_det = self.client.get(
            reverse("permissions:access_list_detail", args=[self.acl_group.pk])
        )
        self.assertContains(resp_acl_det, ug_detail_url)

        resp_entry_edit = self.client.get(
            reverse(
                "permissions:acl_entry_update",
                args=[self.acl_group.pk, entry.pk],
            )
        )
        self.assertContains(resp_entry_edit, ug_detail_url)

    def test_create_with_simultaneous_acl_requires_add_accesslist(self):
        create_url = reverse("user_groups:user_group_create")

        # add_usergroup のみ: 画面は開けるが、専用 ACL 同時作成は不可（POST も 403 / ValidationError）
        self.client.force_login(self.creator_ug_only)
        resp_form = self.client.get(create_url)
        self.assertEqual(resp_form.status_code, 200)
        self.assertNotContains(resp_form, "新しい専用アクセスリストを同時に作成")

        resp_bad_mode = self.client.post(
            create_url,
            data={"name": "無権限同時ACL", "acl_mode": "create_new"},
        )
        self.assertEqual(resp_bad_mode.status_code, 200)
        self.assertFalse(UserGroup.objects.filter(name="無権限同時ACL").exists())

        with self.assertRaises(PermissionDenied):
            AccessListService.create_user_group(
                name="直接拒否",
                created_by=self.creator_ug_only,
                create_new_acl=True,
                enforce_permissions=True,
            )

        # add_usergroup かつ add_accesslist: 専用 ACL を同時作成できる
        self.client.force_login(self.creator_with_both)
        resp_ok = self.client.post(
            create_url,
            data={
                "name": "監査グループ",
                "description": "専用ACL付き",
                "acl_mode": "create_new",
                "new_acl_name": "監査グループ専用ACL",
            },
            follow=True,
        )
        self.assertEqual(resp_ok.status_code, 200)
        new_ug = UserGroup.objects.get(name="監査グループ")
        self.assertEqual(new_ug.access_list.name, "監査グループ専用ACL")
        self.assertEqual(
            AccessListUserRole.objects.get(
                access_list=new_ug.access_list, user=self.creator_with_both
            ).role,
            AclRole.ADMIN,
        )
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.creator_with_both,
                action="user_group_created",
                object_repr="監査グループ",
            ).exists()
        )

    def test_permissions_matrix_for_detail_edit_delete_members_without_func_perm(self):
        list_url = reverse("user_groups:user_group_list")
        create_url = reverse("user_groups:user_group_create")
        detail_url = reverse("user_groups:user_group_detail", args=[self.ug.pk])
        update_url = reverse("user_groups:user_group_update", args=[self.ug.pk])
        delete_url = reverse("user_groups:user_group_delete", args=[self.ug.pk])
        add_url = reverse("user_groups:user_group_add_member", args=[self.ug.pk])
        remove_url = reverse("user_groups:user_group_remove_member", args=[self.ug.pk])

        # ACL に全く入っていない add_usergroup 保持者は作成可だが既存グループの閲覧・編集不可
        self.client.force_login(self.creator_ug_only)
        self.assertNotContains(self.client.get(list_url), "既存グループ")
        self.assertEqual(self.client.get(detail_url).status_code, 403)
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(self.client.get(delete_url).status_code, 403)
        self.assertEqual(self.client.post(add_url, {"user": self.outsider.pk}).status_code, 403)
        self.assertEqual(self.client.post(remove_url, {"user_id": self.outsider.pk}).status_code, 403)

        # グループ ACL の閲覧者は詳細（メンバー）のみ見られ、警告や編集・追加・削除は不可
        # 先に他 ACL で ug を使って警告有無を確認する
        acl_secret = AccessListService.create_access_list(
            name="閲覧不可参照ACL",
            created_by=self.su,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.su,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": self.ug,
                },
            ],
            enforce_permissions=True,
        ).access_list
        self.assertIsNotNone(acl_secret.pk)

        self.client.force_login(self.plain_acl_viewer)
        resp_v_list = self.client.get(list_url)
        self.assertContains(resp_v_list, "既存グループ")
        resp_v_det = self.client.get(detail_url)
        self.assertEqual(resp_v_det.status_code, 200)
        self.assertNotContains(resp_v_det, "件のACLで使われています")
        self.assertNotContains(resp_v_det, "メンバーを追加")
        self.assertEqual(self.client.get(create_url).status_code, 403)
        self.assertEqual(self.client.get(update_url).status_code, 403)
        self.assertEqual(self.client.get(delete_url).status_code, 403)

        # グループ ACL の管理者（機能権限なし plain_acl_admin）は編集・ACL差し替え・メンバー追加が可能
        self.client.force_login(self.plain_acl_admin)
        resp_a_det = self.client.get(detail_url)
        self.assertEqual(resp_a_det.status_code, 200)
        self.assertContains(resp_a_det, "1 件のACLで使われています")
        # 閲覧権限のない acl_secret は名前を出さず件数のみ（§4.4）
        self.assertContains(resp_a_det, "閲覧権限のないACL 1 件")
        self.assertNotContains(resp_a_det, "閲覧不可参照ACL")

        resp_upd_get = self.client.get(update_url)
        self.assertEqual(resp_upd_get.status_code, 200)
        self.assertContains(resp_upd_get, "部署（Department）の異動と自動では連動しません")
        self.assertContains(resp_upd_get, "閲覧権限のないACL 1 件")
        self.assertNotContains(resp_upd_get, "閲覧不可参照ACL")

        # 差し替え先に acl_other（自分が管理者）のみ指定できる
        resp_upd_post = self.client.post(
            update_url,
            data={
                "name": "既存グループ改",
                "description": "差し替え後",
                "access_list": self.acl_other.pk,
            },
            follow=True,
        )
        self.assertEqual(resp_upd_post.status_code, 200)
        self.ug.refresh_from_db()
        self.assertEqual(self.ug.access_list_id, self.acl_other.pk)
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.plain_acl_admin,
                action="user_group_updated",
                data__acl_changed=True,
            ).exists()
        )


class UserGroupMemberChangeAndDeletionTests(TestCase):
    """メンバー追加/除外の確認・警告・最後の管理者拒否・自己管理者喪失確認・削除拒否を検証する。"""

    def setUp(self):
        sales = _role("sales", "営業")
        self.su = CustomUser.objects.create_superuser(
            username="ugm_su", password="x", email="ugm_su@example.com"
        )
        self.admin_u = CustomUser.objects.create_user(
            username="ugm_admin", password="x", role=sales
        )
        self.ext_admin = CustomUser.objects.create_user(
            username="ugm_ext_admin", password="x", role=sales
        )
        self.member_u = CustomUser.objects.create_user(
            username="ugm_member", password="x", role=sales
        )
        self.candidate_u = CustomUser.objects.create_user(
            username="ugm_candidate", password="x", role=sales
        )

        # ug 自身の ACL: ext_admin が外部管理者、admin_u は直接個人ではなく ug 経由で ADMIN にもなるケースを作る
        self.acl_own = AccessListService.create_access_list(
            name="グループ管理用ACL",
            created_by=self.ext_admin,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.ext_admin,
                }
            ],
            enforce_permissions=False,
        ).access_list
        self.ug = AccessListService.create_user_group(
            name="横断G",
            created_by=self.su,
            access_list=self.acl_own,
            enforce_permissions=True,
        )
        # self.acl_own に ug も管理者として追加 → ug 内の admin_u も acl_own 管理者（かつ ext_admin が外部に1名残る）
        AccessListService.save_acl_entry(
            ACLEntry(
                access_list=self.acl_own,
                order=2,
                permission_level=AclPermissionLevel.ADMIN,
                target=self.ug,
            ),
            operator=self.su,
            enforce_permissions=True,
        )
        self.ug.members.add(self.admin_u, self.member_u)

        # 別ACL 1: ug を ADMIN として使用（admin_u は閲覧不可）
        self.acl_used_admin = AccessListService.create_access_list(
            name="秘密管理者ACL",
            created_by=self.su,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.su,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.ug,
                },
            ],
            enforce_permissions=True,
        ).access_list

        # 別ACL 2: ug を UNSET として使用（admin_u も閲覧可）
        self.acl_used_unset = AccessListService.create_access_list(
            name="除外設定ACL",
            created_by=self.admin_u,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.admin_u,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.UNSET,
                    "target": self.ug,
                },
                {
                    "order": 3,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "is_all_users": True,
                },
            ],
            enforce_permissions=False,
        ).access_list

    def test_add_member_shows_confirmation_when_used_as_admin_and_logs_action(self):
        # 秘密管理者ACL には admin_u も ug メンバーとして閲覧可だが、ug 未所属の ext_admin からは閲覧不可
        self.client.force_login(self.ext_admin)
        add_url = reverse("user_groups:user_group_add_member", args=[self.ug.pk])

        # confirmed なし: 管理者の行で使われているため確認画面を返し、まだ追加されない
        resp_confirm = self.client.post(add_url, data={"user": self.candidate_u.pk})
        self.assertEqual(resp_confirm.status_code, 200)
        self.assertContains(resp_confirm, "管理者権限で使われているため")
        self.assertContains(resp_confirm, "閲覧権限のないACL")
        self.assertNotContains(resp_confirm, "秘密管理者ACL")
        self.assertFalse(self.ug.members.filter(pk=self.candidate_u.pk).exists())

        # confirmed=1 で確定追加され ActionLog に used_acls 込みで記録される
        resp_exec = self.client.post(
            add_url,
            data={"user_ids": self.candidate_u.pk, "confirmed": "1"},
            follow=True,
        )
        self.assertEqual(resp_exec.status_code, 200)
        self.assertTrue(self.ug.members.filter(pk=self.candidate_u.pk).exists())
        log = ActionLog.objects.filter(
            user=self.ext_admin,
            action="user_group_member_changed",
            data__operation="add",
        ).latest("created_at")
        self.assertTrue(log.data["was_warning_target"])
        self.assertGreaterEqual(len(log.data["used_acls"]), 2)

    def test_remove_member_warnings_self_demote_and_last_admin_refusal(self):
        # admin_u を UNSET で打ち消した閲覧不可 ACL（秘密閲覧ACL）も作成
        AccessListService.create_access_list(
            name="秘密閲覧ACL",
            created_by=self.su,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.su,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.UNSET,
                    "target": self.admin_u,
                },
                {
                    "order": 3,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": self.ug,
                },
            ],
            enforce_permissions=True,
        )
        self.client.force_login(self.admin_u)
        remove_url = reverse("user_groups:user_group_remove_member", args=[self.ug.pk])

        # 1. member_u を外す GET 確認画面: UNSET 注意文と使用先 ACL 警告（秘密閲覧名は隠蔽）が出る
        resp_get = self.client.get(remove_url, {"user_id": self.member_u.pk})
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "除外設定ACL")
        self.assertContains(resp_get, "閲覧権限のないACL 1 件")
        self.assertNotContains(resp_get, "秘密閲覧ACL")
        self.assertContains(resp_get, "見られるようになる場合があります")

        # confirmed=1 で member_u を外せる
        self.client.post(
            remove_url,
            data={"user_ids": self.member_u.pk, "confirmed": "1"},
        )
        self.assertFalse(self.ug.members.filter(pk=self.member_u.pk).exists())

        # 2. admin_u 自身を外す操作（ext_admin は残るので最後の管理者にはならないが、自分が管理者から外れる）
        resp_self_get = self.client.get(remove_url, {"user_id": self.admin_u.pk})
        self.assertEqual(resp_self_get.status_code, 200)
        self.assertContains(resp_self_get, "あなた自身がこのグループの管理者でなくなります")

        # confirmed=1, confirm_self_demote=0 の場合は確認画面が再度止める
        resp_self_unconfirmed = self.client.post(
            remove_url,
            data={
                "user_ids": self.admin_u.pk,
                "confirmed": "0",
                "confirm_self_demote": "0",
            },
        )
        self.assertEqual(resp_self_unconfirmed.status_code, 200)
        self.assertTrue(self.ug.members.filter(pk=self.admin_u.pk).exists())

        # 確定後は admin_u が外れ、一覧へ戻る（自分が閲覧権も失うため）
        resp_self_ok = self.client.post(
            remove_url,
            data={
                "user_ids": self.admin_u.pk,
                "confirmed": "1",
                "confirm_self_demote": "1",
            },
            follow=True,
        )
        self.assertEqual(resp_self_ok.status_code, 200)
        self.assertFalse(self.ug.members.filter(pk=self.admin_u.pk).exists())

        # 3. 別 ACL で ug のみが唯一の管理者になっているメンバーは除外が拒否される（2-1c 検証再利用）
        solo_u = CustomUser.objects.create_user(
            username="ugm_solo", password="x", role=_role()
        )
        self.ug.members.add(solo_u)
        acl_only_ug = AccessListService.create_access_list(
            name="UGのみ管理者ACL",
            created_by=self.su,
            enforce_permissions=True,
        ).access_list
        AccessListService.save_access_list(
            acl_only_ug,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.ug,
                }
            ],
            operator=self.su,
            confirm_self_demote=True,
            enforce_permissions=True,
        )
        AccessListService.rebuild_for_access_list(acl_only_ug)
        self.client.force_login(self.ext_admin)
        resp_last_block = self.client.post(
            remove_url,
            data={"user_ids": solo_u.pk, "confirmed": "1"},
        )
        self.assertEqual(resp_last_block.status_code, 200)
        self.assertContains(resp_last_block, "実効管理者が 0 人になります")
        self.assertTrue(self.ug.members.filter(pk=solo_u.pk).exists())

    def test_delete_refused_when_used_in_acl_and_succeeds_after_unreferenced(self):
        self.client.force_login(self.admin_u)
        delete_url = reverse("user_groups:user_group_delete", args=[self.ug.pk])

        # ACL で使われている間は GET / POST とも件数のみ出して拒否（ACL 名は出さない）
        resp_get_blocked = self.client.get(delete_url)
        self.assertEqual(resp_get_blocked.status_code, 200)
        self.assertContains(resp_get_blocked, "件のACLで使われているため、削除できません")
        self.assertNotContains(resp_get_blocked, "秘密管理者ACL")
        self.assertNotContains(resp_get_blocked, "除外設定ACL")
        self.assertNotContains(resp_get_blocked, ">削除する<")

        self.client.post(delete_url)
        self.assertTrue(UserGroup.objects.filter(pk=self.ug.pk).exists())

        # 全 ACL からの参照を消した新しいグループは確認画面経由（app-btn--danger）で削除できる
        clean_ug = AccessListService.create_user_group(
            name="削除可能G",
            created_by=self.su,
            access_list=self.acl_own,
            enforce_permissions=True,
        )
        clean_del_url = reverse("user_groups:user_group_delete", args=[clean_ug.pk])
        resp_get_ok = self.client.get(clean_del_url)
        self.assertEqual(resp_get_ok.status_code, 200)
        self.assertContains(resp_get_ok, "app-btn--danger")

        resp_post_ok = self.client.post(clean_del_url, follow=True)
        self.assertEqual(resp_post_ok.status_code, 200)
        self.assertFalse(UserGroup.objects.filter(pk=clean_ug.pk).exists())
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.admin_u,
                action="user_group_deleted",
                object_repr="削除可能G",
            ).exists()
        )
