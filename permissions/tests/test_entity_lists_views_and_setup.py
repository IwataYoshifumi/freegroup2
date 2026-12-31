"""5つのアクセス範囲リスト（モデル・権限・管理画面・/admin/・初期設定・使用先一覧）のテスト。"""

from __future__ import annotations

import json
import uuid
from io import StringIO

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase
from django.urls import reverse

from accounts.models import CustomUser, Role
from actionlogs.models import ActionLog
from deals.admin import DealListAdmin
from deals.models import DealList
from permissions.list_registry import LIST_SPEC_BY_KEY, LIST_SPECS
from permissions.list_services import (
    create_entity_list,
    delete_entity_list,
    disable_entity_list,
)
from permissions.models import AclPermissionLevel, AclRole
from permissions.services import AccessListService


def _role(code: str = "sales") -> Role:
    return Role.objects.get(code=code)


def _perm(codename: str, app_label: str) -> Permission:
    return Permission.objects.get(
        content_type__app_label=app_label, codename=codename
    )


class EntityListTests(TestCase):
    """5リストの権限・デフォルト保護・ACL削除拒否・初期設定・使用先伏せ字の検証。"""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = CustomUser.objects.create_superuser(
            username="list_su", email="list_su@example.com", password="x"
        )
        self.acl_admin = CustomUser.objects.create_user(
            username="list_acl_admin",
            last_name="鈴木",
            first_name="一郎",
            password="x",
            role=_role("sales"),
            is_staff=True,
        )
        self.sub_admin = CustomUser.objects.create_user(
            username="list_sub_admin",
            last_name="高橋",
            first_name="花子",
            password="x",
            role=_role("sales"),
        )
        self.acl_editor = CustomUser.objects.create_user(
            username="list_acl_editor",
            last_name="佐藤",
            first_name="次郎",
            password="x",
            role=_role("sales"),
        )
        self.acl_viewer = CustomUser.objects.create_user(
            username="list_acl_viewer",
            last_name="田中",
            first_name="三郎",
            password="x",
            role=_role("sales"),
        )
        self.outsider = CustomUser.objects.create_user(
            username="list_outsider",
            last_name="山本",
            first_name="四郎",
            password="x",
            role=_role("sales"),
        )

        # acl_a: acl_admin が管理者、sub_admin も管理者、acl_editor が編集者、acl_viewer が閲覧者
        res_a = AccessListService.create_access_list(
            name="営業部ACL",
            created_by=self.acl_admin,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.acl_admin,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.sub_admin,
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
            enforce_permissions=False,
        )
        self.acl_a = res_a.access_list

        # acl_b: superuser のみが管理者、acl_editor は編集者、acl_admin は非所属
        res_b = AccessListService.create_access_list(
            name="管理本部ACL",
            created_by=self.superuser,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.superuser,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.acl_editor,
                },
            ],
            enforce_permissions=False,
        )
        self.acl_b = res_b.access_list

    def test_list_admin_group_migration_and_admin_role(self):
        group = Group.objects.get(name="list_admin")
        # カレンダー・施設リスト・タスクリストの9権限は、段階1c で list_admin に足す
        expected_codenames = {
            f"{action}_{spec.perm_model_codename}"
            for spec in LIST_SPECS
            if spec.key not in ("calendar_list", "facility_list", "task_list")
            for action in ("add", "change", "delete")
        }
        self.assertEqual(len(expected_codenames), 15)
        actual = set(group.permissions.values_list("codename", flat=True))
        self.assertEqual(actual, expected_codenames)

        admin_role = _role("admin")
        self.assertTrue(admin_role.default_groups.filter(pk=group.pk).exists())

    def test_edit_scope_choices_per_model_spec(self):
        self.assertEqual(
            [c[0] for c in DealList._meta.get_field("edit_scope").choices],
            ["creator_only", "creator_and_participants", "all_editors"],
        )
        self.assertEqual(
            [c[0] for c in LIST_SPEC_BY_KEY["activity_list"].get_model()._meta.get_field("edit_scope").choices],
            ["creator_only", "creator_and_participants", "all_editors"],
        )
        for key in ("person_list", "quotation_list", "campaign_list"):
            choices = [
                c[0]
                for c in LIST_SPEC_BY_KEY[key].get_model()._meta.get_field("edit_scope").choices
            ]
            self.assertEqual(choices, ["creator_only", "all_editors"])

    def test_permissions_matrix_and_sidebar_gating_for_all_five_lists(self):
        # 1. 無権限ユーザーは 5 リストすべての一覧・作成が 403、ホームにも入口なし
        self.client.force_login(self.outsider)
        home_resp = self.client.get(reverse("home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertNotContains(home_resp, "データアクセス範囲設定")

        for spec in LIST_SPECS:
            self.assertEqual(
                self.client.get(reverse(spec.list_url_name)).status_code, 403
            )
            self.assertEqual(
                self.client.get(reverse(spec.create_url_name)).status_code, 403
            )

    def test_permissions_create_edit_disable_enable_delete_and_acl_admin_requirement(self):
        # viewer_only ユーザー（view_deallist + acl_a の VIEWER、acl_b には非所属）
        deal_spec = LIST_SPEC_BY_KEY["deal_list"]
        from django.contrib.contenttypes.models import ContentType
        from permissions.models import ACLEntry

        viewer_only = CustomUser.objects.create_user(
            username="dl_view_only", password="x", role=_role("sales")
        )
        viewer_only.user_permissions.add(_perm("view_deallist", "deals"))
        AccessListService.save_acl_entry(
            ACLEntry(
                access_list=self.acl_a,
                target_content_type=ContentType.objects.get_for_model(CustomUser),
                target_object_id=str(viewer_only.pk),
                permission_level=AclPermissionLevel.VIEWER,
                order=10,
            ),
            operator=self.superuser,
            enforce_permissions=False,
        )

        visible_dl = create_entity_list(
            deal_spec,
            name="営業部公開案件",
            access_list=self.acl_a,
            edit_scope="all_editors",
            operator=self.acl_admin,
            enforce_permissions=False,
        )
        hidden_dl = create_entity_list(
            deal_spec,
            name="管理本部限定案件",
            access_list=self.acl_b,
            edit_scope="all_editors",
            operator=self.superuser,
            enforce_permissions=False,
        )

        self.client.force_login(viewer_only)
        resp_index = self.client.get(reverse(deal_spec.list_url_name))
        self.assertEqual(resp_index.status_code, 200)
        self.assertContains(resp_index, "営業部公開案件")
        self.assertNotContains(resp_index, "管理本部限定案件")
        self.assertContains(resp_index, "<span>データアクセス範囲設定</span>")
        self.assertContains(resp_index, f'href="{reverse(deal_spec.list_url_name)}"')
        self.assertNotContains(resp_index, reverse("permissions:person_list_list"))

        # add_deallist のみ（ACL 所属なし）のユーザーでは、サイドバーに「アクセスリスト」は出ず「案件リスト」のみ出る
        add_only_user = CustomUser.objects.create_user(
            username="dl_add_only_no_acl", password="x", role=_role("sales")
        )
        add_only_user.user_permissions.add(_perm("add_deallist", "deals"))
        self.client.force_login(add_only_user)
        resp_add_only = self.client.get(reverse(deal_spec.list_url_name))
        self.assertEqual(resp_add_only.status_code, 200)
        self.assertContains(resp_add_only, "<span>データアクセス範囲設定</span>")
        self.assertContains(resp_add_only, f'href="{reverse(deal_spec.list_url_name)}"')
        self.assertNotContains(
            resp_add_only, f'href="{reverse("permissions:access_list_list")}"'
        )
        self.client.force_login(viewer_only)
        self.assertEqual(
            self.client.get(reverse(deal_spec.create_url_name)).status_code, 403
        )
        self.assertEqual(
            self.client.get(
                reverse(deal_spec.update_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                reverse(deal_spec.delete_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )

        # 3. list_admin 権限を持っていても、対象 ACL の EDITOR（ADMIN ではない）なら変更・削除は 403
        list_admin_group = Group.objects.get(name="list_admin")
        self.acl_editor.groups.add(list_admin_group)
        self.client.force_login(self.acl_editor)
        self.assertEqual(
            self.client.get(
                reverse(deal_spec.update_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse(deal_spec.disable_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse(deal_spec.delete_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )

        # 作成画面の ACL 選択肢には、自分が ADMIN の ACL が無いので acl_a/acl_b どちらも出ない
        resp_create_editor = self.client.get(reverse(deal_spec.create_url_name))
        self.assertEqual(resp_create_editor.status_code, 200)
        self.assertNotContains(resp_create_editor, "営業部ACL")
        self.assertNotContains(resp_create_editor, "管理本部ACL")

        # POST で管理権限のない acl_b を送りつけても拒否される
        resp_bad_post = self.client.post(
            reverse(deal_spec.create_url_name),
            data={
                "name": "不正作成",
                "description": "",
                "access_list": str(self.acl_b.pk),
                "edit_scope": "all_editors",
            },
        )
        self.assertEqual(resp_bad_post.status_code, 200)
        self.assertFalse(DealList.objects.filter(name="不正作成").exists())

        # 4. acl_admin に list_admin を付与すると、自分が管理者の acl_a でのみ作成・変更・無効化・有効化・削除できる
        self.acl_admin.groups.add(list_admin_group)
        self.client.force_login(self.acl_admin)

        resp_create_form = self.client.get(reverse(deal_spec.create_url_name))
        self.assertEqual(resp_create_form.status_code, 200)
        self.assertContains(resp_create_form, "営業部ACL")
        self.assertNotContains(resp_create_form, "管理本部ACL")

        resp_created = self.client.post(
            reverse(deal_spec.create_url_name),
            data={
                "name": "新規案件リストX",
                "description": "確認用説明",
                "access_list": str(self.acl_a.pk),
                "edit_scope": "creator_only",
            },
        )
        self.assertEqual(resp_created.status_code, 302)
        created_obj = DealList.objects.get(name="新規案件リストX")
        self.assertTrue(
            ActionLog.objects.filter(
                action="deal_list_created", object_repr="新規案件リストX"
            ).exists()
        )

        # acl_b 側のリストは変更も削除も 403
        self.assertEqual(
            self.client.get(
                reverse(deal_spec.update_url_name, args=[hidden_dl.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse(deal_spec.delete_url_name, args=[hidden_dl.pk])
            ).status_code,
            403,
        )

        # 変更
        resp_upd = self.client.post(
            reverse(deal_spec.update_url_name, args=[created_obj.pk]),
            data={
                "name": "新規案件リストY",
                "description": "更新説明",
                "access_list": str(self.acl_a.pk),
                "edit_scope": "all_editors",
            },
        )
        self.assertEqual(resp_upd.status_code, 302)
        created_obj.refresh_from_db()
        self.assertEqual(created_obj.name, "新規案件リストY")
        self.assertTrue(
            ActionLog.objects.filter(
                action="deal_list_updated", object_repr="新規案件リストY"
            ).exists()
        )

        # 無効化 → フラッシュメッセージ消費後、既定の一覧では非表示、「無効も含める」で表示（札付き） → 有効化
        resp_dis = self.client.post(
            reverse(deal_spec.disable_url_name, args=[created_obj.pk])
        )
        self.assertEqual(resp_dis.status_code, 302)
        created_obj.refresh_from_db()
        self.assertTrue(created_obj.is_disabled)

        resp_list_first = self.client.get(reverse(deal_spec.list_url_name))
        self.assertContains(resp_list_first, "を無効化しました")
        resp_list_default = self.client.get(reverse(deal_spec.list_url_name))
        self.assertNotContains(resp_list_default, "新規案件リストY")

        resp_list_inc = self.client.get(
            reverse(deal_spec.list_url_name) + "?include_disabled=1"
        )
        self.assertContains(resp_list_inc, "新規案件リストY")
        self.assertContains(resp_list_inc, "無効")

        resp_ena = self.client.post(
            reverse(deal_spec.enable_url_name, args=[created_obj.pk])
        )
        self.assertEqual(resp_ena.status_code, 302)
        created_obj.refresh_from_db()
        self.assertFalse(created_obj.is_disabled)

        # 削除（非デフォルト）
        resp_del = self.client.post(
            reverse(deal_spec.delete_url_name, args=[created_obj.pk])
        )
        self.assertEqual(resp_del.status_code, 302)
        self.assertFalse(DealList.objects.filter(pk=created_obj.pk).exists())
        self.assertTrue(
            ActionLog.objects.filter(
                action="deal_list_deleted", object_repr="新規案件リストY"
            ).exists()
        )

        # ACL 管理者であっても、機能権限が無ければ（sub_admin は権限なし）変更も削除も 403
        self.client.force_login(self.sub_admin)
        self.assertEqual(
            self.client.get(
                reverse(deal_spec.update_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                reverse(deal_spec.delete_url_name, args=[visible_dl.pk])
            ).status_code,
            403,
        )

    def test_default_list_protection_in_ui_service_model_and_django_admin(self):
        result = AccessListService.setup_initial_acls(superuser=self.superuser)
        default_dl = result.default_lists["deal_list"]["object"]
        deal_spec = LIST_SPEC_BY_KEY["deal_list"]

        # 1. モデル単体での保護
        default_dl.is_disabled = True
        with self.assertRaises(ValidationError):
            default_dl.full_clean()
        default_dl.is_disabled = False

        with self.assertRaises(ValidationError):
            default_dl.delete()

        # 2. サービス層の拒否＋ActionLog 記録
        with self.assertRaises(ValidationError):
            disable_entity_list(
                deal_spec, default_dl, operator=self.superuser, enforce_permissions=True
            )
        with self.assertRaises(ValidationError):
            delete_entity_list(
                deal_spec, default_dl, operator=self.superuser, enforce_permissions=True
            )
        self.assertGreaterEqual(
            ActionLog.objects.filter(
                action="list_default_action_rejected"
            ).count(),
            2,
        )

        # 3. UI（画面 GET / POST 両方で無効化・削除拒否、デフォルト札あり）
        self.client.force_login(self.superuser)
        list_resp = self.client.get(reverse(deal_spec.list_url_name))
        self.assertContains(list_resp, default_dl.name)
        self.assertContains(list_resp, "デフォルト")

        dis_get = self.client.get(
            reverse(deal_spec.disable_url_name, args=[default_dl.pk])
        )
        self.assertEqual(dis_get.status_code, 200)
        self.assertContains(dis_get, "デフォルトのリストは無効化できません。")

        dis_post = self.client.post(
            reverse(deal_spec.disable_url_name, args=[default_dl.pk])
        )
        self.assertEqual(dis_post.status_code, 400)
        self.assertContains(
            dis_post, "デフォルトのリストは無効化できません。", status_code=400
        )

        del_get = self.client.get(
            reverse(deal_spec.delete_url_name, args=[default_dl.pk])
        )
        self.assertEqual(del_get.status_code, 200)
        self.assertContains(del_get, "デフォルトのリストは削除できません。")

        del_post = self.client.post(
            reverse(deal_spec.delete_url_name, args=[default_dl.pk])
        )
        self.assertEqual(del_post.status_code, 400)
        self.assertContains(
            del_post, "デフォルトのリストは削除できません。", status_code=400
        )
        self.assertTrue(DealList.objects.filter(pk=default_dl.pk).exists())

        # 4. /admin/ での保護（個別削除403・一括削除拒否・change画面でis_disabled保護）
        admin_del_url = reverse("admin:deals_deallist_delete", args=[default_dl.pk])
        self.assertEqual(self.client.get(admin_del_url).status_code, 403)
        self.assertEqual(self.client.post(admin_del_url).status_code, 403)

        changelist_url = reverse("admin:deals_deallist_changelist")
        bulk_resp = self.client.post(
            changelist_url,
            data={
                "action": "delete_selected",
                "select_across": "0",
                "index": "0",
                "_selected_action": [str(default_dl.pk)],
            },
        )
        self.assertEqual(bulk_resp.status_code, 200)
        self.assertContains(bulk_resp, "案件リスト が削除できません")
        self.assertTrue(DealList.objects.filter(pk=default_dl.pk).exists())

        # /admin/ change 画面から is_disabled を改ざん送信しても readonly のため無効化されない
        change_url = reverse("admin:deals_deallist_change", args=[default_dl.pk])
        admin_save_resp = self.client.post(
            change_url,
            data={
                "name": default_dl.name,
                "description": default_dl.description,
                "access_list": str(default_dl.access_list_id),
                "edit_scope": default_dl.edit_scope,
                "is_disabled": "on",
            },
        )
        self.assertEqual(admin_save_resp.status_code, 302)
        default_dl.refresh_from_db()
        self.assertFalse(default_dl.is_disabled)

        # ModelAdmin メソッド直接呼び出しでの保存/削除も拒否される
        ma = DealListAdmin(DealList, AdminSite())
        req = self.factory.post("/admin/")
        req.user = self.superuser
        default_dl.is_disabled = True
        with self.assertRaises(ValidationError):
            ma.save_model(req, default_dl, None, change=True)
        default_dl.is_disabled = False
        with self.assertRaises(ValidationError):
            ma.delete_model(req, default_dl)
        with self.assertRaises(ValidationError):
            ma.delete_queryset(req, DealList.objects.filter(pk=default_dl.pk))

    def test_referenced_access_list_cannot_be_deleted(self):
        # 5リストのうちいずれかに使われている AccessList は削除拒否される
        res = AccessListService.create_access_list(
            name="引用テストACL", created_by=self.superuser
        )
        acl = res.access_list
        person_spec = LIST_SPEC_BY_KEY["person_list"]
        pl = create_entity_list(
            person_spec,
            name="参照中のパーソンリスト",
            access_list=acl,
            edit_scope="all_editors",
            operator=self.superuser,
            enforce_permissions=True,
        )

        # Service 拒否 + DB PROTECT
        with self.assertRaises(ValidationError) as ctx:
            AccessListService.delete_access_list(acl, operator=self.superuser)
        self.assertIn("リストから参照されている", " ".join(ctx.exception.messages))
        with self.assertRaises(ProtectedError):
            acl.delete()

        # 画面確認・POST拒否
        self.client.force_login(self.superuser)
        acl_del_url = reverse("permissions:access_list_delete", args=[acl.pk])
        get_resp = self.client.get(acl_del_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "使用中リスト数")
        self.assertContains(get_resp, "1 件")
        self.assertContains(get_resp, "参照中のパーソンリスト")
        self.assertFalse(get_resp.context["can_execute"])

        post_resp = self.client.post(acl_del_url)
        self.assertEqual(post_resp.status_code, 200)
        self.assertContains(post_resp, "リストから参照されている")
        self.assertTrue(type(acl).objects.filter(pk=acl.pk).exists())

        # リストを削除すると AccessList の削除が通る
        delete_entity_list(person_spec, pl, operator=self.superuser, enforce_permissions=True)
        post_ok = self.client.post(acl_del_url)
        self.assertEqual(post_ok.status_code, 302)
        self.assertFalse(type(acl).objects.filter(pk=acl.pk).exists())

    def test_setup_initial_acls_command_idempotency_for_five_default_lists(self):
        out1 = StringIO()
        call_command("setup_initial_acls", stdout=out1)
        out1_text = out1.getvalue()
        self.assertIn("作成", out1_text)

        first_ids = {}
        for spec in LIST_SPECS:
            model_cls = spec.get_model()
            defaults = list(model_cls.objects.filter(is_default=True))
            self.assertEqual(len(defaults), 1, msg=f"{spec.key} default count mismatch")
            obj = defaults[0]
            self.assertEqual(obj.name, spec.default_name)
            if spec.has_edit_scope:
                self.assertEqual(obj.edit_scope, spec.default_edit_scope)
            self.assertFalse(obj.is_disabled)
            first_ids[spec.key] = obj.pk

        # 再実行しても増えず、同じレコード・同じ PK のまま
        out2 = StringIO()
        call_command("setup_initial_acls", stdout=out2)
        self.assertIn("既存維持", out2.getvalue())

        for spec in LIST_SPECS:
            model_cls = spec.get_model()
            self.assertEqual(model_cls.objects.filter(is_default=True).count(), 1)
            self.assertEqual(model_cls.objects.get(is_default=True).pk, first_ids[spec.key])

    def test_acl_usage_list_and_confirmation_hiding_for_inaccessible_viewer(self):
        q_spec = LIST_SPEC_BY_KEY["quotation_list"]
        c_spec = LIST_SPEC_BY_KEY["campaign_list"]
        ql = create_entity_list(
            q_spec,
            name="極秘見積リスト",
            access_list=self.acl_a,
            edit_scope="creator_only",
            operator=self.acl_admin,
            enforce_permissions=False,
        )
        cl = create_entity_list(
            c_spec,
            name="営業キャンペーンリスト",
            access_list=self.acl_a,
            edit_scope="creator_only",
            operator=self.acl_admin,
            enforce_permissions=False,
        )

        # 1. ACL にアクセスできる管理者には詳細・行削除確認・並び替えプレビューで使用先リスト名が出る
        self.client.force_login(self.acl_admin)
        detail_resp = self.client.get(
            reverse("permissions:access_list_detail", args=[self.acl_a.pk])
        )
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "使用先一覧（2 件）")
        self.assertContains(detail_resp, "極秘見積リスト")
        self.assertContains(detail_resp, "営業キャンペーンリスト")
        # acl_admin は list_admin 権限あり + acl_a 管理者なので編集リンクも付く
        self.acl_admin.groups.add(Group.objects.get(name="list_admin"))
        detail_with_link = self.client.get(
            reverse("permissions:access_list_detail", args=[self.acl_a.pk])
        )
        self.assertContains(
            detail_with_link, reverse(q_spec.update_url_name, args=[ql.pk])
        )

        # 行の削除確認画面に使用先リスト名が出る（change_accesslist + ACL 管理者が必要）
        self.acl_admin.user_permissions.add(_perm("change_accesslist", "permissions"))
        sub_entry = (
            self.acl_a.entries.filter(permission_level=AclPermissionLevel.ADMIN)
            .exclude(order=1)
            .first()
        )
        entry_del_resp = self.client.get(
            reverse(
                "permissions:acl_entry_delete",
                args=[self.acl_a.pk, sub_entry.pk],
            )
        )
        self.assertEqual(entry_del_resp.status_code, 200)
        self.assertContains(entry_del_resp, "極秘見積リスト")
        self.assertContains(entry_del_resp, "営業キャンペーンリスト")

        # 自分の行を編集（閲覧者に降格）→ 保存確認画面にも使用先リスト名が出る
        own_entry = self.acl_a.entries.get(order=1)
        self_demote_resp = self.client.post(
            reverse(
                "permissions:acl_entry_update",
                args=[self.acl_a.pk, own_entry.pk],
            ),
            data={
                "target_type": "user",
                "target_user": str(self.acl_admin.pk),
                "permission_level": AclPermissionLevel.VIEWER,
                "order": "1",
            },
        )
        self.assertEqual(self_demote_resp.status_code, 200)
        self.assertContains(self_demote_resp, "極秘見積リスト")
        self.assertContains(self_demote_resp, "営業キャンペーンリスト")

        # 行の並び替え確認（HTML と JSON）にも使用先リスト名が出る（管理者を先頭のまま順序入れ替え）
        all_entry_ids = [
            str(eid)
            for eid in self.acl_a.entries.order_by("order").values_list("pk", flat=True)
        ]
        reordered = [all_entry_ids[0], all_entry_ids[1], all_entry_ids[3], all_entry_ids[2]]
        reorder_html = self.client.post(
            reverse("permissions:acl_entry_reorder", args=[self.acl_a.pk]),
            data={"entry_ids": reordered},
        )
        self.assertEqual(reorder_html.status_code, 200)
        self.assertContains(reorder_html, "極秘見積リスト")
        self.assertContains(reorder_html, "営業キャンペーンリスト")

        reorder_json = self.client.post(
            reverse("permissions:acl_entry_reorder", args=[self.acl_a.pk]),
            data=json.dumps({"entry_ids": reordered}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(reorder_json.status_code, 200)
        payload = reorder_json.json()
        self.assertEqual(payload["acl_usage"]["total_count"], 2)
        self.assertEqual(payload["acl_usage"]["hidden_count"], 0)
        self.assertEqual(
            {item["name"] for item in payload["acl_usage"]["visible_items"]},
            {"極秘見積リスト", "営業キャンペーンリスト"},
        )

        # 2. アクセス権限（accessible_access_list_ids）が無い閲覧者には名前を伏せて件数だけ返す
        usage_hidden = AccessListService.get_access_list_usage(
            self.acl_a, viewer=self.outsider
        )
        self.assertEqual(usage_hidden["total_count"], 2)
        self.assertEqual(usage_hidden["visible_items"], [])
        self.assertEqual(usage_hidden["hidden_count"], 2)

        # 同じ構造を confirm_action.html / access_list_detail.html に渡した場合も名前を伏せて件数だけ出す
        from django.template.loader import render_to_string
        from back_navigator.back_navigator import BackNavigator

        req = self.factory.get("/")
        req.user = self.outsider
        req.session = {}
        confirm_html = render_to_string(
            "permissions/confirm_action.html",
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "back": BackNavigator(req),
                "page_title": "確認",
                "heading": "確認",
                "prompt_message": "確認しますか？",
                "acl_usage": usage_hidden,
                "can_execute": True,
                "submit_label": "実行",
                "submit_btn_class": "app-btn app-btn--primary",
                "hidden_pairs": [],
            },
            request=req,
        )
        self.assertIn("閲覧権限のないリスト 2 件", confirm_html)
        self.assertNotIn("極秘見積リスト", confirm_html)
        self.assertNotIn("営業キャンペーンリスト", confirm_html)
