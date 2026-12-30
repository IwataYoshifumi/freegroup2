"""ACL 4-1（Quotation / Invoice への quotation_list・owner 追加、移行、作成、引継、案件解除、Admin、削除拒否）テスト。"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
import io

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from companies.models import Company
from deals.models import Deal, DealList, Stage
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.list_services import delete_entity_list
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_quotation_list,
    create_test_deal,
    get_or_create_test_acl,
    get_or_create_test_quotation_list,
)
from quotations.admin import InvoiceAdmin, QuotationAdmin
from quotations.models import (
    BankAccount,
    BankAccountType,
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationList,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import (
    accessible_quotation_list_ids,
    editable_quotation_list_ids,
)
from quotations.services import (
    add_invoice_item,
    add_quotation_item,
    copy_quotation,
    create_invoice,
    create_invoice_from_quotation,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    link_invoice_to_deal,
    link_quotation_to_deal,
    mark_invoice_issued,
    reassign_invoice_deal,
    reassign_quotation_deal,
    register_internal_quotation_order,
    reissue_invoice,
    revise_quotation,
)

User = get_user_model()


def _create_acl_with_roles(
    *,
    name: str,
    admin_user,
    editors=(),
    viewers=(),
) -> AccessList:
    entries = [
        {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": admin_user}
    ]
    order = 2
    for u in editors:
        entries.append(
            {"order": order, "permission_level": AclPermissionLevel.EDITOR, "target": u}
        )
        order += 1
    for u in viewers:
        entries.append(
            {"order": order, "permission_level": AclPermissionLevel.VIEWER, "target": u}
        )
        order += 1
    return AccessListService.create_access_list(
        name=name,
        created_by=admin_user,
        entries=entries,
        enforce_permissions=False,
    ).access_list


class AclFourOneMigrationTests(TransactionTestCase):
    """4-1 の3段階マイグレーション（0009〜0011）検証。"""

    def test_empty_db_migrates_without_creating_default_quotation_list(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([("quotations", "0008_quotationlist")])
            MigrationExecutor(connection).migrate(all_leaves)
            self.assertEqual(QuotationList.objects.filter(is_default=True).count(), 0)
        finally:
            MigrationExecutor(connection).migrate(all_leaves)

    def test_existing_null_creator_requires_active_superuser(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        try:
            targets = [
                ("deals", "0011_deal_deal_list_required"),
                ("quotations", "0009_quotation_invoice_list_owner_nullable"),
            ]
            executor.migrate(targets)
            st = MigrationExecutor(connection).loader.project_state(targets)
            Comp = st.apps.get_model("companies", "Company")
            OldQuotation = st.apps.get_model("quotations", "Quotation")
            comp = Comp.objects.create(organization="移行テスト社")
            OldQuotation.objects.create(
                number="Q-MIG-ERR",
                branch_no=1,
                company=comp,
                title="作成者空",
                issued_on=date(2026, 12, 1),
                created_by=None,
            )
            with self.assertRaises(ValidationError) as ctx:
                MigrationExecutor(connection).migrate(
                    [("quotations", "0010_populate_quotation_invoice_list_owner")]
                )
            self.assertIn("createsuperuser", " ".join(ctx.exception.messages))
        finally:
            st_cur = MigrationExecutor(connection).loader.project_state(
                [("quotations", "0009_quotation_invoice_list_owner_nullable")]
            )
            st_cur.apps.get_model("quotations", "Quotation").objects.all().delete()
            st_cur.apps.get_model("companies", "Company").objects.all().delete()
            MigrationExecutor(connection).migrate(all_leaves)

    def test_backfill_owner_and_dealless_default_quotation_list(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        try:
            targets = [
                ("deals", "0011_deal_deal_list_required"),
                ("quotations", "0009_quotation_invoice_list_owner_nullable"),
            ]
            executor.migrate(targets)
            st = MigrationExecutor(connection).loader.project_state(targets)
            CustomUser = st.apps.get_model("accounts", "CustomUser")
            Comp = st.apps.get_model("companies", "Company")
            OldDeal = st.apps.get_model("deals", "Deal")
            OldDealList = st.apps.get_model("deals", "DealList")
            OldAcl = st.apps.get_model("permissions", "AccessList")
            OldQuotation = st.apps.get_model("quotations", "Quotation")
            OldInvoice = st.apps.get_model("quotations", "Invoice")

            su = CustomUser.objects.create_superuser(
                username="mig41_su", email="", password="pw"
            )
            creator = CustomUser.objects.create_user(
                username="mig41_creator", email="", password="pw"
            )
            comp = Comp.objects.create(organization="移行確認会社")
            acl = OldAcl.objects.create(name="移行用ACL", created_by=su)
            dl = OldDealList.objects.create(
                name="移行案件リスト", access_list=acl, created_by=su
            )
            deal = OldDeal.objects.create(name="移行案件", deal_list=dl, company=comp)

            q_no_deal_arch = OldQuotation.objects.create(
                deal=None,
                number="Q-MIG-1",
                branch_no=1,
                company=comp,
                title="案件なしアーカイブ見積",
                issued_on=date(2026, 12, 1),
                status="cancelled",
                is_archived=True,
                created_by=creator,
            )
            q_with_deal = OldQuotation.objects.create(
                deal=deal,
                number="Q-MIG-2",
                branch_no=1,
                company=comp,
                title="案件あり見積",
                issued_on=date(2026, 12, 1),
                status="draft",
                created_by=None,
            )
            inv_no_deal = OldInvoice.objects.create(
                deal=None,
                number="INV-MIG-1",
                company=comp,
                title="案件なし発行済請求",
                issued_on=date(2026, 12, 1),
                transaction_on=date(2026, 12, 1),
                status="issued",
                is_archived=True,
                created_by=None,
            )
            inv_with_deal = OldInvoice.objects.create(
                deal=deal,
                number="INV-MIG-2",
                company=comp,
                title="案件あり請求",
                issued_on=date(2026, 12, 1),
                transaction_on=date(2026, 12, 1),
                status="draft",
                created_by=creator,
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                MigrationExecutor(connection).migrate(all_leaves)

            self.assertIn("見積書 1 件, 請求書 1 件", buf.getvalue())
            default_ql = QuotationList.objects.get(is_default=True)

            q1 = Quotation.objects.get(pk=q_no_deal_arch.pk)
            q2 = Quotation.objects.get(pk=q_with_deal.pk)
            i1 = Invoice.objects.get(pk=inv_no_deal.pk)
            i2 = Invoice.objects.get(pk=inv_with_deal.pk)

            self.assertEqual(q1.owner_id, creator.pk)
            self.assertEqual(q1.quotation_list_id, default_ql.pk)
            self.assertEqual(q2.owner_id, su.pk)
            self.assertIsNone(q2.quotation_list_id)

            self.assertEqual(i1.owner_id, su.pk)
            self.assertEqual(i1.quotation_list_id, default_ql.pk)
            self.assertEqual(i2.owner_id, creator.pk)
            self.assertIsNone(i2.quotation_list_id)
        finally:
            MigrationExecutor(connection).migrate(all_leaves)


class AclFourOneRulesAndViewsTests(TestCase):
    """4-1 の制約・ヘルパー・作成・引継・案件解除・Admin・削除拒否テスト。"""

    @classmethod
    def setUpTestData(cls):
        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        cls.superuser = User.objects.create_superuser(
            username="acl41_su", email="", password="pw"
        )
        cls.user_a = User.objects.create_user(
            username="acl41_a", password="pw", role=sales_role
        )
        cls.user_a.groups.set(sales_role.default_groups.all())
        cls.user_b = User.objects.create_user(
            username="acl41_b", password="pw", role=sales_role
        )
        cls.user_b.groups.set(sales_role.default_groups.all())
        cls.no_list_user = User.objects.create_user(
            username="acl41_nolist", password="pw", role=sales_role
        )
        cls.no_list_user.groups.set(sales_role.default_groups.all())
        cls.staff_admin_user = User.objects.create_user(
            username="acl41_staff", password="pw", role=viewer_role, is_staff=True
        )
        cls.staff_admin_user.groups.add(
            Group.objects.get(name="document_admin"),
            Group.objects.get(name="deal_editor"),
        )
        for codename in (
            "view_quotation",
            "change_quotation",
            "add_quotation",
            "view_invoice",
            "change_invoice",
            "add_invoice",
        ):
            cls.staff_admin_user.user_permissions.add(
                Permission.objects.get(content_type__app_label="quotations", codename=codename)
            )

        cls.company = Company.objects.create(organization="4-1検証株式会社")
        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.bank = BankAccount.objects.create(
            bank_name="みずほテスト銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="1234567",
            account_holder="カ）ヨンテングループ",
            is_default=True,
            is_active=True,
        )

        # ACL・見積リスト（Aが編集可、Aが閲覧のみ、Bのみ、無効化済み）
        cls.acl_a_edit = _create_acl_with_roles(
            name="ACL41_A編集",
            admin_user=cls.user_a,
            editors=[cls.staff_admin_user],
        )
        cls.acl_a_edit_2 = _create_acl_with_roles(
            name="ACL41_A編集2",
            admin_user=cls.user_a,
        )
        cls.acl_a_view = _create_acl_with_roles(
            name="ACL41_A閲覧のみ",
            admin_user=cls.user_b,
            viewers=[cls.user_a],
        )
        cls.acl_b_only = _create_acl_with_roles(
            name="ACL41_B専用",
            admin_user=cls.user_b,
        )

        cls.ql_a1 = QuotationList.objects.create(
            name="A営業見積リスト1",
            access_list=cls.acl_a_edit,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_a,
        )
        cls.ql_a2 = QuotationList.objects.create(
            name="A営業見積リスト2",
            access_list=cls.acl_a_edit_2,
            edit_scope=QuotationList.EditScope.CREATOR_ONLY,
            is_disabled=False,
            created_by=cls.user_a,
        )
        cls.ql_a_view_only = QuotationList.objects.create(
            name="A閲覧専用見積リスト",
            access_list=cls.acl_a_view,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_b,
        )
        cls.ql_b_only = QuotationList.objects.create(
            name="B専用見積リスト",
            access_list=cls.acl_b_only,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_b,
        )
        cls.ql_disabled = QuotationList.objects.create(
            name="無効見積リスト",
            access_list=cls.acl_a_edit,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            is_disabled=True,
            created_by=cls.user_a,
        )

        # no_list_user にだけ案件リスト経由で閲覧・編集できる案件を用意（見積リストは0件）
        acl_deal_shared = _create_acl_with_roles(
            name="ACL41_共有案件",
            admin_user=cls.user_a,
            editors=[cls.no_list_user, cls.user_b],
        )
        cls.deal_list = DealList.objects.create(
            name="共有案件リスト41",
            access_list=acl_deal_shared,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=cls.user_a,
        )
        cls.deal_a = create_test_deal(
            name="4-1検証案件",
            company=cls.company,
            owner=cls.user_a,
            deal_list=cls.deal_list,
            stage=Stage.INITIAL_MEETING,
        )

    def test_db_check_constraint_and_model_clean_and_access_helpers(self):
        # deal=None & quotation_list=None -> clean() と DB CheckConstraint の両方で拒否
        bad_q = Quotation(
            deal=None,
            quotation_list=None,
            number="Q-41-BAD",
            company=self.company,
            title="制約違反見積",
            issued_on=date(2026, 12, 13),
            owner=self.user_a,
            created_by=self.user_a,
        )
        with self.assertRaises(ValidationError) as ctx_q:
            bad_q.clean()
        self.assertIn("quotation_list", ctx_q.exception.message_dict)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_q.save()

        bad_inv = Invoice(
            deal=None,
            quotation_list=None,
            number="INV-41-BAD",
            company=self.company,
            title="制約違反請求",
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            owner=self.user_a,
            created_by=self.user_a,
        )
        with self.assertRaises(ValidationError) as ctx_i:
            bad_inv.clean()
        self.assertIn("quotation_list", ctx_i.exception.message_dict)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                bad_inv.save()

        # accessible_quotation_list_ids / editable_quotation_list_ids
        self.assertEqual(set(accessible_quotation_list_ids(None)), set())
        self.assertEqual(set(editable_quotation_list_ids(None)), set())

        self.assertEqual(
            set(accessible_quotation_list_ids(self.user_a)),
            {self.ql_a1.pk, self.ql_a2.pk, self.ql_a_view_only.pk, self.ql_disabled.pk},
        )
        self.assertEqual(
            set(editable_quotation_list_ids(self.user_a)),
            {self.ql_a1.pk, self.ql_a2.pk},
        )
        self.assertEqual(set(editable_quotation_list_ids(self.no_list_user)), set())
        self.assertIn(self.ql_disabled.pk, set(accessible_quotation_list_ids(self.superuser)))
        self.assertNotIn(self.ql_disabled.pk, set(editable_quotation_list_ids(self.superuser)))

        # effective_access_list と access_right_display
        q_linked = create_quotation(
            self.user_a, deal=self.deal_a, company=self.company, title="連動"
        )
        q_list = create_quotation(
            self.user_a,
            deal=None,
            quotation_list=self.ql_a1,
            company=self.company,
            title="リスト指定",
        )
        self.assertEqual(q_linked.effective_access_list, self.deal_list.access_list)
        self.assertEqual(q_linked.access_right_display, "案件に連動")
        self.assertEqual(q_list.effective_access_list, self.ql_a1.access_list)
        self.assertEqual(q_list.access_right_display, self.ql_a1.name)

    def _start_dealless_quotation_step3(self, user):
        self.client.force_login(user)
        sess = self.client.session
        sess["quotation_create_wizard"] = {
            "company_id": str(self.company.pk),
            "person_id": "",
            "deal_id": "",
            "locked_from_deal": False,
            "content_saved": False,
            "quotation_list": "",
        }
        sess.save()
        return reverse("quotations:quotation_create_step3")

    def test_quotation_and_invoice_creation_dealless_required_zero_lists_and_deal_linked(self):
        # 1. 見積作成（案件なし）: 選択肢は編集者以上の有効リストのみ、初期値なし、未選択・無効・権限外は拒否
        step3_url = self._start_dealless_quotation_step3(self.user_a)
        res_get = self.client.get(step3_url)
        self.assertEqual(res_get.status_code, 200)
        form = res_get.context["form"]
        self.assertEqual(set(form.fields["quotation_list"].queryset.values_list("pk", flat=True)), {self.ql_a1.pk, self.ql_a2.pk})
        self.assertIsNone(form.initial.get("quotation_list"))

        # 未選択 POST はエラー
        res_missing = self.client.post(
            step3_url,
            {
                "wizard_action": "create",
                "title": "リスト未選択",
                "issued_on": "2026-12-13",
                "currency": "JPY",
            },
        )
        self.assertEqual(res_missing.status_code, 200)
        self.assertTrue(res_missing.context["form"].errors.get("quotation_list"))

        # 権限外・無効リストはサービス・POST とも拒否
        with self.assertRaises(ValidationError):
            create_quotation(
                self.user_a, title="無効", company=self.company, quotation_list=self.ql_disabled
            )
        with self.assertRaises(PermissionDenied):
            create_quotation(
                self.user_a, title="閲覧のみ", company=self.company, quotation_list=self.ql_a_view_only
            )
        res_forbid = self.client.post(
            step3_url,
            {
                "wizard_action": "create",
                "quotation_list": str(self.ql_b_only.pk),
                "title": "他人のリスト",
                "issued_on": "2026-12-13",
                "currency": "JPY",
            },
        )
        self.assertEqual(res_forbid.status_code, 200)
        self.assertTrue(res_forbid.context["form"].errors.get("quotation_list"))

        # 正常作成 → 詳細に「アクセス権: A営業見積リスト1」が出て owner や一覧列は出ない
        res_ok = self.client.post(
            step3_url,
            {
                "wizard_action": "create",
                "quotation_list": str(self.ql_a1.pk),
                "title": "正常案件なし見積",
                "issued_on": "2026-12-13",
                "currency": "JPY",
            },
        )
        self.assertEqual(res_ok.status_code, 302)
        created_q = Quotation.objects.get(title="正常案件なし見積")
        self.assertEqual(created_q.quotation_list_id, self.ql_a1.pk)
        self.assertEqual(created_q.owner_id, self.user_a.pk)
        det = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": created_q.pk}))
        self.assertContains(det, "アクセス権")
        self.assertContains(det, self.ql_a1.name)

        # 2. 編集可能リストが 0 件のユーザー: 案内を出して案件なし見積/請求は作成不可、案件ありは作成可
        step3_zero = self._start_dealless_quotation_step3(self.no_list_user)
        res_zero = self.client.get(step3_zero)
        self.assertEqual(res_zero.status_code, 200)
        self.assertContains(res_zero, "選択可能な見積リストがありません")
        self.assertContains(res_zero, "disabled")

        with self.assertRaises(ValidationError):
            create_invoice(self.no_list_user, title="不可請求", company=self.company, quotation_list=None)

        # 案件ありは「案件に連動」で作れる（4-3 では見積リスト欄があり、初期値は「案件と同じアクセス権（案件に連動）」で必須ではない）
        self.client.force_login(self.no_list_user)
        self.client.get(reverse("quotations:quotation_create"), {"deal_id": str(self.deal_a.pk)})
        res_deal_step3 = self.client.get(reverse("quotations:quotation_create_step3"))
        self.assertIn("quotation_list", res_deal_step3.context["form"].fields)
        self.assertFalse(res_deal_step3.context["form"].fields["quotation_list"].required)
        res_deal_post = self.client.post(
            reverse("quotations:quotation_create_step3"),
            {
                "wizard_action": "create",
                "title": "0件ユーザー案件あり見積",
                "issued_on": "2026-12-13",
                "currency": "JPY",
            },
        )
        self.assertEqual(res_deal_post.status_code, 302)
        q_linked = Quotation.objects.get(title="0件ユーザー案件あり見積")
        self.assertIsNone(q_linked.quotation_list)
        det_linked = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": q_linked.pk}))
        self.assertContains(det_linked, "案件に連動")

    def test_inheritance_invoice_from_quotation_copy_revise_and_reissue(self):
        # 1. 案件なし見積（ql_a1）を受注 → 請求書作成画面（step2）で ql_a1 が初期値で入り、ql_a2 へ変更も可
        q_no_deal = create_quotation(
            self.user_a,
            deal=None,
            quotation_list=self.ql_a1,
            company=self.company,
            title="受注案件なし",
        )
        add_quotation_item(
            q_no_deal,
            self.user_a,
            item_type=DocumentItemType.DETAIL,
            name="P1",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q_no_deal = finalize_quotation(q_no_deal, self.user_a)
        q_no_deal = register_internal_quotation_order(
            q_no_deal, self.user_a, order_channel="email"
        ).quotation

        self.client.force_login(self.user_a)
        self.client.get(reverse("quotations:invoice_create"), {"quotation_id": str(q_no_deal.pk)})
        res_step2 = self.client.get(reverse("quotations:invoice_create_step2"))
        self.assertEqual(res_step2.status_code, 200)
        self.assertEqual(res_step2.context["form"].initial.get("quotation_list"), self.ql_a1.pk)

        res_inv_post = self.client.post(
            reverse("quotations:invoice_create_step2"),
            {
                "quotation_list": str(self.ql_a2.pk),
                "copy_mode": "all",
                "title": "請求へ引継変更",
                "issued_on": "2026-12-13",
                "transaction_on": "2026-12-13",
                "due_on": "2027-01-31",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
                "wizard_action": "create",
            },
        )
        self.assertEqual(res_inv_post.status_code, 302)
        inv_from_q = Invoice.objects.get(title="請求へ引継変更")
        self.assertEqual(inv_from_q.quotation_list_id, self.ql_a2.pk)
        inv_det = self.client.get(reverse("quotations:invoice_detail", kwargs={"pk": inv_from_q.pk}))
        self.assertContains(inv_det, self.ql_a2.name)

        # サービス直接呼び出し時は元の見積リストを引き継ぐ
        inv_inherit = create_invoice_from_quotation(
            q_no_deal, self.user_a, due_on=date(2027, 1, 31)
        )
        self.assertEqual(inv_inherit.quotation_list_id, self.ql_a1.pk)

        # 案件あり（個別リスト付き）のサービス引継は元の値をコピーする（4-1画面に選択欄は出さない）
        q_deal_with_list = create_quotation(
            self.user_a,
            deal=self.deal_a,
            quotation_list=self.ql_a1,
            company=self.company,
            title="案件あり個別リスト見積",
        )
        add_quotation_item(
            q_deal_with_list,
            self.user_a,
            item_type=DocumentItemType.DETAIL,
            name="P1",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )
        q_deal_with_list = finalize_quotation(q_deal_with_list, self.user_a)
        q_deal_with_list = register_internal_quotation_order(
            q_deal_with_list, self.user_a, order_channel="email"
        ).quotation
        inv_deal_copied = create_invoice_from_quotation(
            q_deal_with_list, self.user_a, due_on=date(2027, 1, 31)
        )
        self.assertEqual(inv_deal_copied.quotation_list_id, self.ql_a1.pk)

        # 2. 複製（QuotationCopyView / copy_quotation）
        # 案件あり見積を「案件なし」へ複製 → 初期値なし・選択必須
        q_deal_src = create_quotation(
            self.user_a, deal=self.deal_a, company=self.company, title="複製元案件あり"
        )
        copy_url = reverse("quotations:quotation_copy", kwargs={"pk": q_deal_src.pk})
        res_copy_clear = self.client.get(copy_url, {"clear": "1"})
        self.assertIsNone(res_copy_clear.context["form"].initial.get("quotation_list"))
        res_copy_err = self.client.post(copy_url, {"target_deal": "", "quotation_list": ""})
        self.assertEqual(res_copy_err.status_code, 200)
        self.assertTrue(res_copy_err.context["form"].errors.get("quotation_list"))

        with self.assertRaises(ValidationError):
            copy_quotation(q_deal_src, self.user_a, target_deal=None)

        # 案件なし見積からの複製 → 元のリストを初期値に設定
        copy_nodeal_url = reverse("quotations:quotation_copy", kwargs={"pk": q_no_deal.pk})
        res_copy_nd = self.client.get(copy_nodeal_url)
        self.assertEqual(res_copy_nd.context["form"].initial.get("quotation_list"), self.ql_a1.pk)
        copied_nd = copy_quotation(
            q_no_deal, self.user_a, target_deal=None, quotation_list=self.ql_a2
        )
        self.assertEqual(copied_nd.quotation_list_id, self.ql_a2.pk)

        # 3. 改訂（revise_quotation）と訂正再発行（reissue_invoice）は元のリストを引き継ぐ
        rev = revise_quotation(copied_nd, self.user_a)
        self.assertEqual(rev.quotation_list_id, self.ql_a2.pk)
        self.assertEqual(rev.owner_id, self.user_a.pk)

        inv_inherit = finalize_invoice(inv_inherit, self.user_a)
        inv_inherit = mark_invoice_issued(inv_inherit, self.user_a)
        reissued = reissue_invoice(inv_inherit, self.user_a)
        self.assertEqual(reissued.quotation_list_id, self.ql_a1.pk)
        self.assertEqual(reissued.owner_id, self.user_a.pk)

    def test_detach_deal_requires_quotation_list_and_link_keeps_existing_list(self):
        # 1. 見積書の「案件なしにする」（画面・サービス）
        q = create_quotation(
            self.user_a, deal=self.deal_a, company=self.company, title="解除対象見積"
        )
        reassign_url = reverse("quotations:quotation_reassign_deal", kwargs={"pk": q.pk})
        self.client.force_login(self.user_a)
        res_get = self.client.get(reassign_url)
        self.assertIsNone(res_get.context["form"].initial.get("quotation_list"))

        res_missing = self.client.post(reassign_url, {"new_deal": "", "quotation_list": ""})
        self.assertEqual(res_missing.status_code, 200)
        self.assertTrue(res_missing.context["form"].errors.get("quotation_list"))

        res_ok = self.client.post(
            reassign_url,
            {"new_deal": "", "quotation_list": str(self.ql_a1.pk)},
        )
        self.assertEqual(res_ok.status_code, 302)
        q.refresh_from_db()
        self.assertIsNone(q.deal_id)
        self.assertEqual(q.quotation_list_id, self.ql_a1.pk)

        # keep_quotation_list=True のときは元の見積リストを保ち、既定では「案件に連動」（None）になる（4-3）
        link_quotation_to_deal(q, self.user_a, deal=self.deal_a, keep_quotation_list=True)
        q.refresh_from_db()
        self.assertEqual(q.deal_id, self.deal_a.pk)
        self.assertEqual(q.quotation_list_id, self.ql_a1.pk)

        # 2. 請求書の「案件なしにする」と「案件の紐づけ」
        inv = create_invoice(
            self.user_a, deal=self.deal_a, company=self.company, title="解除対象請求"
        )
        inv_reassign_url = reverse("quotations:invoice_reassign_deal", kwargs={"pk": inv.pk})
        res_inv_missing = self.client.post(
            inv_reassign_url, {"new_deal": "", "quotation_list": ""}
        )
        self.assertEqual(res_inv_missing.status_code, 200)
        self.assertTrue(res_inv_missing.context["form"].errors.get("quotation_list"))

        res_inv_ok = self.client.post(
            inv_reassign_url,
            {"new_deal": "", "quotation_list": str(self.ql_a2.pk)},
        )
        self.assertEqual(res_inv_ok.status_code, 302)
        inv.refresh_from_db()
        self.assertIsNone(inv.deal_id)
        self.assertEqual(inv.quotation_list_id, self.ql_a2.pk)

        link_invoice_to_deal(inv, self.user_a, deal=self.deal_a, keep_quotation_list=True)
        inv.refresh_from_db()
        self.assertEqual(inv.deal_id, self.deal_a.pk)
        self.assertEqual(inv.quotation_list_id, self.ql_a2.pk)

    def test_quotation_list_delete_blocked_when_used_and_shown_in_usage_list(self):
        q = create_quotation(
            self.user_a,
            deal=None,
            quotation_list=self.ql_a1,
            company=self.company,
            title="削除保護見積",
        )
        inv = create_invoice(
            self.user_a,
            deal=None,
            quotation_list=self.ql_a1,
            company=self.company,
            title="削除保護請求",
        )
        with self.assertRaises(ProtectedError):
            self.ql_a1.delete()

        # サービス・削除確認画面とも見積書・請求書の両方の件数を含めて拒否する
        spec = LIST_SPEC_BY_KEY["quotation_list"]
        with self.assertRaises(ValidationError) as ctx:
            delete_entity_list(spec, self.ql_a1, operator=self.superuser, enforce_permissions=True)
        err_msg = " ".join(ctx.exception.messages)
        self.assertIn("1 件の見積書", err_msg)
        self.assertIn("1 件の請求書", err_msg)

        self.client.force_login(self.superuser)
        del_url = reverse(spec.delete_url_name, args=[self.ql_a1.pk])
        del_get = self.client.get(del_url)
        self.assertFalse(del_get.context["can_execute"])
        self.assertIn("1 件の見積書", del_get.context["error_message"])
        self.assertIn("1 件の請求書", del_get.context["error_message"])

        # AccessList 詳細の「使用先一覧」に表示される
        acl_detail = self.client.get(
            reverse("permissions:access_list_detail", args=[self.acl_a_edit.pk])
        )
        self.assertContains(acl_detail, "使用先一覧")
        self.assertContains(acl_detail, self.ql_a1.name)

    def test_admin_quotation_list_protection_and_readonly_fields(self):
        rf = RequestFactory()
        site = AdminSite()
        q_admin = QuotationAdmin(Quotation, site)
        inv_admin = InvoiceAdmin(Invoice, site)

        q = create_quotation(
            self.user_a,
            deal=None,
            quotation_list=self.ql_a1,
            company=self.company,
            title="Adminテスト見積",
        )
        inv = create_invoice(
            self.user_a,
            deal=None,
            quotation_list=self.ql_a1,
            company=self.company,
            title="Adminテスト請求",
        )

        # staff_admin_user は acl_a_edit の編集者だが管理者ではなく change_quotationlist もない → quotation_list と owner が readonly
        req_staff = rf.get("/admin/quotations/quotation/")
        req_staff.user = self.staff_admin_user
        ro_q = q_admin.get_readonly_fields(req_staff, obj=q)
        ro_inv = inv_admin.get_readonly_fields(req_staff, obj=inv)
        self.assertIn("owner", ro_q)
        self.assertIn("quotation_list", ro_q)
        self.assertIn("owner", ro_inv)
        self.assertIn("quotation_list", ro_inv)

        # formfield_for_foreignkey は編集可能・有効リストのみに絞られる
        ff_q = q_admin.formfield_for_foreignkey(
            Quotation._meta.get_field("quotation_list"), req_staff
        )
        self.assertEqual(set(ff_q.queryset.values_list("pk", flat=True)), {self.ql_a1.pk})

        # save_model 直接呼び出しでの不正な付け替えも PermissionDenied
        req_post = rf.post("/admin/quotations/quotation/")
        req_post.user = self.staff_admin_user
        q.quotation_list = self.ql_a2
        with self.assertRaises(PermissionDenied):
            q_admin.save_model(req_post, q, form=None, change=True)
        inv.quotation_list = self.ql_a2
        with self.assertRaises(PermissionDenied):
            inv_admin.save_model(req_post, inv, form=None, change=True)

        # スーパーユーザーなら変更可・owner のみ readonly
        req_su = rf.post("/admin/quotations/quotation/")
        req_su.user = self.superuser
        self.assertNotIn("quotation_list", q_admin.get_readonly_fields(req_su, obj=q))
        self.assertIn("owner", q_admin.get_readonly_fields(req_su, obj=q))
        q_admin.save_model(req_su, q, form=None, change=True)
        q.refresh_from_db()
        self.assertEqual(q.quotation_list_id, self.ql_a2.pk)
