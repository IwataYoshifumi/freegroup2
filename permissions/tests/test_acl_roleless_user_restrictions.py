"""ロール未設定の有効一般ユーザー（スーパーユーザー除く）を選択・割り当て対象から除外するテスト。"""

from __future__ import annotations

from datetime import date

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.admin import CustomUserAdmin
from accounts.models import Role
from accounts.services import retire_user
from activities.admin import ActivityAdmin, ActivityUserAdmin
from activities.forms import ActivityUserForm
from activities.models import Activity, ActivityType, ActivityUser
from activities.services import add_activity_user
from cards.admin import OriginalImageAdmin
from cards.forms import OriginalReassignOwnerForm
from cards.models import OriginalImage
from cards.services_owner import reassign_original_image_owner
from companies.models import Company
from deals.admin import DealAdmin, DealUserAdmin
from deals.forms import DealCreateForm, DealForm, DealReassignOwnerForm, DealUserForm
from deals.models import Deal, DealUser, Stage, UserRole
from deals.services import reassign_deal_owner
from permissions.models import AccessList, AccessListUserRole, AclPermissionLevel, AclRole
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_test_activity,
    create_test_deal,
    get_or_create_test_acl,
    get_or_create_test_activity_list,
    get_or_create_test_deal_list,
    get_or_create_test_quotation_list,
)
from quotations.admin.documents import InvoiceAdmin, QuotationAdmin
from quotations.models import Invoice, Quotation

User = get_user_model()


def _grant(user, *perm_strings: str):
    for p in perm_strings:
        app_label, codename = p.split(".", 1)
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        user.user_permissions.add(perm)
    return user


class RolelessUserRestrictionsTests(TestCase):
    """担当者・後継者・参加者・同席者・Admin におけるロールなし有効ユーザー除外と既存保持。"""

    def setUp(self):
        self.role_sales, _ = Role.objects.get_or_create(
            code="sales", defaults={"name": "営業"}
        )
        self.su = User.objects.create_superuser(
            username="rl_su", email="su@example.com", password="p"
        )
        self.su_no_role = User.objects.create_superuser(
            username="rl_su_norole", email="sunr@example.com", password="p"
        )
        self.operator = _grant(
            User.objects.create_user(
                username="rl_operator",
                password="p",
                role=self.role_sales,
                last_name="操作者",
            ),
            "deals.view_deal",
            "deals.add_deal",
            "deals.change_deal",
            "deals.delete_deal",
            "activities.view_activity",
            "activities.add_activity",
            "activities.change_activity",
            "cards.view_originalimage",
            "accounts.retire_user",
            "accounts.view_customuser",
        )
        self.eligible_user = _grant(
            User.objects.create_user(
                username="rl_eligible",
                password="p",
                role=self.role_sales,
                last_name="適格者",
            ),
            "deals.view_deal",
            "deals.change_deal",
            "activities.view_activity",
            "activities.change_activity",
        )
        self.roleless_user = _grant(
            User.objects.create_user(
                username="rl_roleless",
                password="p",
                role=None,
                last_name="ロールなしA",
            ),
            "deals.view_deal",
            "deals.change_deal",
            "activities.view_activity",
            "activities.change_activity",
        )
        self.roleless_user_2 = User.objects.create_user(
            username="rl_roleless2",
            password="p",
            role=None,
            last_name="ロールなしB",
        )

        self.acl = AccessListService.create_access_list(
            name="ロール制限テストACL",
            created_by=self.su,
            entries=[
                {
                    "order": 1,
                    "permission_level": AclPermissionLevel.ADMIN,
                    "target": self.su,
                },
                {
                    "order": 2,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.operator,
                },
                {
                    "order": 3,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.eligible_user,
                },
                {
                    "order": 4,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.roleless_user,
                },
                {
                    "order": 5,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": self.roleless_user_2,
                },
            ],
            enforce_permissions=False,
        ).access_list

        self.deal_list = get_or_create_test_deal_list(
            name="ロール制限テスト案件リスト",
            access_list=self.acl,
            created_by=self.su,
        )
        self.activity_list = get_or_create_test_activity_list(
            name="ロール制限テスト活動リスト",
            access_list=self.acl,
            created_by=self.su,
        )
        self.quotation_list = get_or_create_test_quotation_list(
            name="ロール制限テスト見積リスト",
            access_list=self.acl,
            created_by=self.su,
        )
        self.company = Company.objects.create(organization="ロール制限検証株式会社")

    # ------------------------------------------------------------------
    # 1. Deal 作成フォーム・詳細更新・担当者付け替え
    # ------------------------------------------------------------------
    def test_deal_create_and_reassign_owner_excludes_roleless(self):
        create_form = DealCreateForm(user=self.operator)
        owner_pks = set(create_form.fields["owner"].queryset.values_list("pk", flat=True))
        self.assertIn(self.eligible_user.pk, owner_pks)
        self.assertIn(self.su_no_role.pk, owner_pks)
        self.assertNotIn(self.roleless_user.pk, owner_pks)

        # DealCreateView への直接 POST でロールなし owner を指定しても拒否
        client = Client()
        client.force_login(self.operator)
        res = client.post(
            reverse("deals:deal_create"),
            data={
                "name": "直接POST不正担当案件",
                "deal_list": str(self.deal_list.pk),
                "company": str(self.company.pk),
                "owner": str(self.roleless_user.pk),
                "stage": Stage.INITIAL_MEETING,
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Deal.objects.filter(name="直接POST不正担当案件").exists())

        # 既存案件の担当者付け替え
        deal = create_test_deal(
            name="付け替え検証案件",
            deal_list=self.deal_list,
            company=self.company,
            owner=self.operator,
            created_by=self.operator,
        )
        reassign_form = DealReassignOwnerForm(deal=deal)
        reassign_pks = set(reassign_form.fields["new_owner"].queryset.values_list("pk", flat=True))
        self.assertIn(self.eligible_user.pk, reassign_pks)
        self.assertIn(self.su_no_role.pk, reassign_pks)
        self.assertNotIn(self.roleless_user.pk, reassign_pks)

        # GET 検索候補からも除外されること
        search_res = client.get(
            reverse("deals:deal_reassign_owner_modal_search", kwargs={"pk": deal.pk}) + "?q=rl_"
        )
        self.assertEqual(search_res.status_code, 200)
        cand_pks = {int(row["id"]) for row in search_res.json()["results"]}
        self.assertIn(self.eligible_user.pk, cand_pks)
        self.assertIn(self.su_no_role.pk, cand_pks)
        self.assertNotIn(self.roleless_user.pk, cand_pks)

        # 直接 POST / サービスも拒否
        post_res = client.post(
            reverse("deals:deal_reassign_owner_modal", kwargs={"pk": deal.pk}),
            data={"new_owner": str(self.roleless_user.pk)},
        )
        self.assertEqual(post_res.status_code, 400)
        deal.refresh_from_db()
        self.assertEqual(deal.owner_id, self.operator.pk)

        with self.assertRaises(ValidationError):
            reassign_deal_owner(deal, self.roleless_user, user=self.operator)

        # スーパーユーザー（ロールなし）は指定できること
        reassigned = reassign_deal_owner(deal, self.su_no_role, user=self.operator)
        self.assertEqual(reassigned.owner_id, self.su_no_role.pk)

    def test_existing_roleless_deal_owner_preserved_when_saving_other_fields(self):
        deal = create_test_deal(
            name="既存ロールなし担当案件",
            deal_list=self.deal_list,
            company=self.company,
            owner=self.roleless_user,
            created_by=self.operator,
        )
        # DealForm に既存 instance を渡すと既存 owner は選択肢に残り、他ロールなしは入らない
        form = DealForm(instance=deal, user=self.operator)
        owner_pks = set(form.fields["owner"].queryset.values_list("pk", flat=True))
        self.assertIn(self.roleless_user.pk, owner_pks)
        self.assertNotIn(self.roleless_user_2.pk, owner_pks)

        # DealUpdateView で他項目を編集して保存しても失敗しないこと
        client = Client()
        client.force_login(self.operator)
        res = client.post(
            reverse("deals:deal_update", kwargs={"pk": deal.pk}),
            data={
                "name": "既存ロールなし担当案件_更新後",
                "company": str(self.company.pk),
                "stage": Stage.INITIAL_MEETING,
                "memo": "他項目保存OK",
            },
        )
        self.assertEqual(res.status_code, 302)
        deal.refresh_from_db()
        self.assertEqual(deal.name, "既存ロールなし担当案件_更新後")
        self.assertEqual(deal.owner_id, self.roleless_user.pk)

        # 案件オーナー変更の小窓では既存担当者がそのまま表示されること
        su_client = Client()
        su_client.force_login(self.su)
        get_reassign = su_client.get(
            reverse("deals:deal_reassign_owner_modal", kwargs={"pk": deal.pk})
        )
        self.assertContains(get_reassign, self.roleless_user.username)

    # ------------------------------------------------------------------
    # 2. Deal 参加者・Activity 同席者
    # ------------------------------------------------------------------
    def test_deal_participant_excludes_roleless_and_preserves_existing(self):
        deal = create_test_deal(
            name="参加者制限案件",
            deal_list=self.deal_list,
            company=self.company,
            owner=self.operator,
            created_by=self.operator,
        )
        self.assertFalse(AccessListService.can_add_deal_participant(deal, self.roleless_user))
        self.assertTrue(AccessListService.can_add_deal_participant(deal, self.eligible_user))
        self.assertTrue(AccessListService.can_add_deal_participant(deal, self.su_no_role))

        user_form = DealUserForm()
        form_pks = set(user_form.fields["user"].queryset.values_list("pk", flat=True))
        self.assertIn(self.eligible_user.pk, form_pks)
        self.assertIn(self.su_no_role.pk, form_pks)
        self.assertNotIn(self.roleless_user.pk, form_pks)

        client = Client()
        client.force_login(self.operator)
        manage_url = reverse("deals:deal_users_manage", kwargs={"pk": deal.pk})
        search_res = client.get(manage_url + "?q=rl_")
        self.assertEqual(search_res.status_code, 200)
        cand_pks = {u.pk for u in search_res.context["candidate_users"]}
        self.assertIn(self.eligible_user.pk, cand_pks)
        self.assertIn(self.su_no_role.pk, cand_pks)
        self.assertNotIn(self.roleless_user.pk, cand_pks)

        # 直接 POST 拒否
        add_res = client.post(
            reverse("deals:deal_add_user", kwargs={"pk": deal.pk}),
            data={"user": str(self.roleless_user.pk), "role": UserRole.SUPPORT},
        )
        self.assertEqual(add_res.status_code, 302)
        self.assertFalse(DealUser.objects.filter(deal=deal, user=self.roleless_user).exists())

        # 既存 DealUser にロールなしが設定されていても表示・他項目保存が可能
        existing_du = DealUser.objects.create(
            deal=deal, user=self.roleless_user, role=UserRole.SUPPORT, can_edit=False
        )
        get_res = client.get(manage_url)
        self.assertContains(get_res, self.roleless_user.username)
        post_update = client.post(
            manage_url,
            data={
                f"user_{existing_du.id}_exists": "1",
                f"user_{existing_du.id}_role": UserRole.APPROVER,
                f"user_{existing_du.id}_can_edit": "on",
                f"user_{existing_du.id}_memo": "既存保持更新",
            },
        )
        self.assertEqual(post_update.status_code, 302)
        existing_du.refresh_from_db()
        self.assertEqual(existing_du.role, UserRole.APPROVER)
        self.assertEqual(existing_du.memo, "既存保持更新")

    def test_activity_participant_excludes_roleless_and_preserves_existing(self):
        activity = create_test_activity(
            title="同席者制限活動",
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            activity_list=self.activity_list,
            user=self.operator,
            owner=self.operator,
            created_by=self.operator,
        )
        self.assertFalse(
            AccessListService.can_add_activity_participant(activity, self.roleless_user)
        )
        self.assertTrue(
            AccessListService.can_add_activity_participant(activity, self.eligible_user)
        )
        self.assertTrue(
            AccessListService.can_add_activity_participant(activity, self.su_no_role)
        )

        act_form = ActivityUserForm()
        form_pks = set(act_form.fields["user"].queryset.values_list("pk", flat=True))
        self.assertIn(self.eligible_user.pk, form_pks)
        self.assertIn(self.su_no_role.pk, form_pks)
        self.assertNotIn(self.roleless_user.pk, form_pks)

        with self.assertRaises(ValidationError):
            add_activity_user(activity, self.roleless_user, role=UserRole.SUPPORT)

        client = Client()
        client.force_login(self.operator)
        manage_url = reverse("activities:activity_users_manage", kwargs={"pk": activity.pk}) + "?wizard=1"
        search_res = client.get(manage_url + "&q=rl_")
        self.assertEqual(search_res.status_code, 200)
        cand_pks = {u.pk for u in search_res.context["candidate_users"]}
        self.assertIn(self.eligible_user.pk, cand_pks)
        self.assertIn(self.su_no_role.pk, cand_pks)
        self.assertNotIn(self.roleless_user.pk, cand_pks)

        add_res = client.post(
            reverse("activities:activity_add_user", kwargs={"pk": activity.pk}),
            data={"user": str(self.roleless_user.pk), "role": UserRole.SUPPORT},
        )
        self.assertEqual(add_res.status_code, 302)
        self.assertFalse(
            ActivityUser.objects.filter(activity=activity, user=self.roleless_user).exists()
        )

        # 既存 ActivityUser の表示と他項目更新
        existing_au = ActivityUser.objects.create(
            activity=activity, user=self.roleless_user, role=UserRole.SUPPORT
        )
        get_res = client.get(manage_url)
        self.assertContains(get_res, self.roleless_user.username)
        post_update = client.post(
            manage_url,
            data={
                f"user_{existing_au.id}_exists": "1",
                f"user_{existing_au.id}_role": UserRole.APPROVER,
                f"user_{existing_au.id}_memo": "同席者更新OK",
            },
        )
        self.assertEqual(post_update.status_code, 302)
        existing_au.refresh_from_db()
        self.assertEqual(existing_au.role, UserRole.APPROVER)
        self.assertEqual(existing_au.memo, "同席者更新OK")

    # ------------------------------------------------------------------
    # 3. 元画像担当者変更
    # ------------------------------------------------------------------
    def test_original_image_owner_reassign_excludes_roleless(self):
        original = OriginalImage.objects.create(
            user=self.operator,
            owner=self.operator,
            image_file="originals/test_rl.png",
        )
        form = OriginalReassignOwnerForm(original=original)
        cand_pks = set(form.fields["new_owner"].queryset.values_list("pk", flat=True))
        self.assertIn(self.eligible_user.pk, cand_pks)
        self.assertIn(self.su_no_role.pk, cand_pks)
        self.assertNotIn(self.roleless_user.pk, cand_pks)

        client = Client()
        client.force_login(self.operator)
        res = client.post(
            reverse("originals:original_reassign_owner", kwargs={"pk": original.pk}),
            data={"new_owner": str(self.roleless_user.pk)},
        )
        self.assertEqual(res.status_code, 200)
        original.refresh_from_db()
        self.assertEqual(original.owner_id, self.operator.pk)

        with self.assertRaises(ValidationError):
            reassign_original_image_owner(original, self.roleless_user, self.operator)

        updated = reassign_original_image_owner(original, self.su_no_role, self.operator)
        self.assertEqual(updated.owner_id, self.su_no_role.pk)

    # ------------------------------------------------------------------
    # 4. 退職処理の後継者（View / Service / Admin Action）
    # ------------------------------------------------------------------
    def test_retire_user_successor_excludes_roleless(self):
        target = User.objects.create_user(
            username="rl_retiring", password="p", role=self.role_sales
        )
        client = Client()
        client.force_login(self.operator)

        retire_url = reverse("accounts:retire_user", kwargs={"user_id": target.pk})
        get_res = client.get(retire_url)
        self.assertEqual(get_res.status_code, 200)
        choice_pks = {u.pk for u in get_res.context["successor_choices"]}
        self.assertIn(self.eligible_user.pk, choice_pks)
        self.assertIn(self.su_no_role.pk, choice_pks)
        self.assertNotIn(self.roleless_user.pk, choice_pks)

        post_res = client.post(retire_url, data={"successor": str(self.roleless_user.pk)})
        self.assertEqual(post_res.status_code, 302)
        target.refresh_from_db()
        self.assertTrue(target.is_active)

        with self.assertRaises(ValidationError):
            retire_user(user=target, successor=self.roleless_user, operator=self.operator)

        # Admin action の中間画面でも候補から除外され、apply 送信も拒否されること
        client.force_login(self.su)
        changelist_url = reverse("admin:accounts_customuser_changelist")
        admin_get = client.post(
            changelist_url,
            data={"action": "retire_user_action", "_selected_action": [str(target.pk)]},
        )
        self.assertEqual(admin_get.status_code, 200)
        admin_pks = {u.pk for u in admin_get.context["successor_choices"]}
        self.assertIn(self.eligible_user.pk, admin_pks)
        self.assertIn(self.su_no_role.pk, admin_pks)
        self.assertNotIn(self.roleless_user.pk, admin_pks)

        client.post(
            changelist_url,
            data={
                "action": "retire_user_action",
                "apply": "1",
                "_selected_action": [str(target.pk)],
                "successor": str(self.roleless_user.pk),
            },
        )
        target.refresh_from_db()
        self.assertTrue(target.is_active)

        # スーパーユーザー（ロールなし）なら後継者として退職処理できること
        retire_user(user=target, successor=self.su_no_role, operator=self.operator)
        target.refresh_from_db()
        self.assertFalse(target.is_active)

    # ------------------------------------------------------------------
    # 5. Django Admin（Autocomplete・Form・既存レコードの他項目保存）
    # ------------------------------------------------------------------
    def test_admin_autocomplete_and_forms_exclude_roleless_and_preserve_existing(self):
        client = Client()
        client.force_login(self.su)
        ac_url = reverse("admin:autocomplete")

        target_cases = [
            ("deals", "deal", "owner"),
            ("deals", "dealuser", "user"),
            ("activities", "activity", "owner"),
            ("activities", "activity", "user"),
            ("activities", "activityuser", "user"),
            ("quotations", "quotation", "owner"),
            ("quotations", "invoice", "owner"),
            ("cards", "originalimage", "owner"),
        ]
        for app_label, model_name, field_name in target_cases:
            res = client.get(
                ac_url,
                {
                    "app_label": app_label,
                    "model_name": model_name,
                    "field_name": field_name,
                    "term": "rl_",
                },
            )
            self.assertEqual(res.status_code, 200)
            result_ids = {int(item["id"]) for item in res.json()["results"]}
            self.assertIn(self.eligible_user.pk, result_ids, (app_label, model_name, field_name))
            self.assertIn(self.su_no_role.pk, result_ids, (app_label, model_name, field_name))
            self.assertNotIn(
                self.roleless_user.pk, result_ids, (app_label, model_name, field_name)
            )

        # 作成者(created_by)等の監査フィールド用 autocomplete や User 一覧には残ること
        audit_res = client.get(
            ac_url,
            {
                "app_label": "deals",
                "model_name": "deal",
                "field_name": "created_by",
                "term": "rl_roleless",
            },
        )
        self.assertEqual(audit_res.status_code, 200)
        self.assertIn(
            self.roleless_user.pk,
            {int(item["id"]) for item in audit_res.json()["results"]},
        )

        # OriginalImageAdmin: 既存ロールなし owner を保持しつつ他項目保存 OK、変更は拒否
        factory = RequestFactory()
        site = AdminSite()
        orig = OriginalImage.objects.create(
            user=self.operator,
            owner=self.roleless_user,
            image_file="originals/admin_orig.png",
        )
        orig_admin = OriginalImageAdmin(OriginalImage, site)
        req = factory.get("/admin/cards/originalimage/")
        req.user = self.su

        add_form_cls = orig_admin.get_form(req, obj=None)
        add_owner_pks = set(
            add_form_cls.base_fields["owner"].queryset.values_list("pk", flat=True)
        )
        self.assertNotIn(self.roleless_user.pk, add_owner_pks)
        self.assertIn(self.eligible_user.pk, add_owner_pks)

        chg_form_cls = orig_admin.get_form(req, obj=orig)
        chg_owner_pks = set(
            chg_form_cls.base_fields["owner"].queryset.values_list("pk", flat=True)
        )
        self.assertIn(self.roleless_user.pk, chg_owner_pks)
        self.assertNotIn(self.roleless_user_2.pk, chg_owner_pks)

        # owner を変えずに他項目を保存 -> OK
        orig.error_message = "他項目メモ"
        orig_admin.save_model(req, orig, chg_form_cls(instance=orig), change=True)
        # owner を別ロールなしユーザーへ変更して save_model -> PermissionDenied
        orig.owner = self.roleless_user_2
        with self.assertRaises(PermissionDenied):
            orig_admin.save_model(req, orig, chg_form_cls(instance=orig), change=True)

        # DealAdmin / DealUserAdmin
        deal = create_test_deal(
            name="Admin検証案件",
            deal_list=self.deal_list,
            company=self.company,
            owner=self.roleless_user,
            created_by=self.operator,
        )
        deal_admin = DealAdmin(Deal, site)
        deal_add_form = deal_admin.get_form(req, obj=None)
        self.assertNotIn(
            self.roleless_user.pk,
            set(deal_add_form.base_fields["owner"].queryset.values_list("pk", flat=True)),
        )
        deal_new = Deal(
            name="Admin拒否案件",
            deal_list=self.deal_list,
            company=self.company,
            owner=self.roleless_user,
        )
        with self.assertRaises(PermissionDenied):
            deal_admin.save_model(req, deal_new, deal_add_form(), change=False)
        deal.memo = "Admin他項目保存"
        deal_admin.save_model(req, deal, deal_admin.get_form(req, obj=deal)(), change=True)

        du = DealUser.objects.create(
            deal=deal, user=self.roleless_user, role=UserRole.SUPPORT
        )
        du_admin = DealUserAdmin(DealUser, site)
        self.assertNotIn(
            self.roleless_user.pk,
            set(du_admin.get_form(req, obj=None).base_fields["user"].queryset.values_list("pk", flat=True)),
        )
        du_chg_form = du_admin.get_form(req, obj=du)
        du_chg_pks = set(du_chg_form.base_fields["user"].queryset.values_list("pk", flat=True))
        self.assertIn(self.roleless_user.pk, du_chg_pks)
        self.assertNotIn(self.roleless_user_2.pk, du_chg_pks)
        du.memo = "既存DealUserメモ変更"
        du_admin.save_model(req, du, du_chg_form(), change=True)
        du.user = self.roleless_user_2
        with self.assertRaises(PermissionDenied):
            du_admin.save_model(req, du, du_chg_form(), change=True)

        # ActivityAdmin / ActivityUserAdmin
        act = create_test_activity(
            title="Admin検証活動",
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            activity_list=self.activity_list,
            user=self.roleless_user,
            owner=self.roleless_user,
            created_by=self.operator,
        )
        act_admin = ActivityAdmin(Activity, site)
        act_add_form = act_admin.get_form(req, obj=None)
        self.assertNotIn(
            self.roleless_user.pk,
            set(act_add_form.base_fields["user"].queryset.values_list("pk", flat=True)),
        )
        act_chg_form = act_admin.get_form(req, obj=act)
        act_chg_user_pks = set(
            act_chg_form.base_fields["user"].queryset.values_list("pk", flat=True)
        )
        self.assertIn(self.roleless_user.pk, act_chg_user_pks)
        self.assertNotIn(self.roleless_user_2.pk, act_chg_user_pks)
        act.memo = "既存Activityメモ変更"
        act_admin.save_model(req, act, act_chg_form(), change=True)
        act.user = self.roleless_user_2
        with self.assertRaises(PermissionDenied):
            act_admin.save_model(req, act, act_chg_form(), change=True)

        au = ActivityUser.objects.create(
            activity=act, user=self.roleless_user, role=UserRole.SUPPORT
        )
        au_admin = ActivityUserAdmin(ActivityUser, site)
        self.assertNotIn(
            self.roleless_user.pk,
            set(au_admin.get_form(req, obj=None).base_fields["user"].queryset.values_list("pk", flat=True)),
        )
        au_chg_form = au_admin.get_form(req, obj=au)
        self.assertIn(
            self.roleless_user.pk,
            set(au_chg_form.base_fields["user"].queryset.values_list("pk", flat=True)),
        )
        au.memo = "既存AUメモ"
        au_admin.save_model(req, au, au_chg_form(), change=True)
        au.user = self.roleless_user_2
        with self.assertRaises(PermissionDenied):
            au_admin.save_model(req, au, au_chg_form(), change=True)

        # QuotationAdmin / InvoiceAdmin
        q_admin = QuotationAdmin(Quotation, site)
        inv_admin = InvoiceAdmin(Invoice, site)
        self.assertNotIn(
            self.roleless_user.pk,
            set(q_admin.get_form(req, obj=None).base_fields["owner"].queryset.values_list("pk", flat=True)),
        )
        self.assertNotIn(
            self.roleless_user.pk,
            set(inv_admin.get_form(req, obj=None).base_fields["owner"].queryset.values_list("pk", flat=True)),
        )
        q_bad = Quotation(
            title="Admin拒否見積",
            quotation_list=self.quotation_list,
            owner=self.roleless_user,
        )
        with self.assertRaises(PermissionDenied):
            q_admin.save_model(req, q_bad, q_admin.get_form(req, obj=None)(), change=False)
        inv_bad = Invoice(
            title="Admin拒否請求",
            quotation_list=self.quotation_list,
            owner=self.roleless_user,
            issued_on=date.today(),
            due_on=date.today(),
        )
        with self.assertRaises(PermissionDenied):
            inv_admin.save_model(req, inv_bad, inv_admin.get_form(req, obj=None)(), change=False)
