"""権限グループ・閲覧範囲・原価表示権限の単体テスト（仕様書 §13 / §17）。"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.test import TestCase

from accounts.models import Role
from companies.models import Company
from deals.models import Deal, DealUser, Stage
from quotations.models import (
    DocumentItemType,
    Invoice,
    Quotation,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import (
    can_edit_invoice,
    can_edit_quotation,
    can_finalize_quotation,
    can_manage_company_profile,
    can_manage_item,
    can_view_cost,
    can_view_deal_cost,
    can_view_invoice,
    can_view_item_cost,
    can_view_quotation,
    is_document_admin,
    visible_invoices_for,
    visible_quotations_for,
)
from quotations.services import (
    add_quotation_item,
    create_quotation,
    finalize_quotation,
)
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_quotation_list,
    create_test_deal,
)

User = get_user_model()


class QuotationGroupsAndPermissionsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_role = Role.objects.get(code="admin")
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.doc_admin = User.objects.create_user(username="doc_admin_u", password="pw")
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.sales_a = User.objects.create_user(
            username="sales_a", password="pw", role=cls.sales_role
        )
        cls.sales_a.groups.add(*cls.sales_role.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="sales_b", password="pw", role=cls.sales_role
        )
        cls.sales_b.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="viewer_u", password="pw", role=cls.viewer_role
        )
        cls.viewer_u.groups.add(*cls.viewer_role.default_groups.all())

        cls.superuser = User.objects.create_superuser(username="su_perm", password="pw")

        cls.company = Company.objects.create(organization="株式会社権限テスト")
        cls.deal_a = create_test_deal(
            name="Aの案件",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.INITIAL_MEETING,
            deal_list=create_restricted_deal_list(cls.sales_a),
        )
        # viewer_u には deal_a を閲覧のみ許可
        DealUser.objects.create(deal=cls.deal_a, user=cls.viewer_u, can_edit=False)

        cls.tax_10 = TaxCategory.objects.get(is_default=True)

        cls.quotation_list = create_restricted_quotation_list(cls.sales_a)
        cls.q_deal_a = Quotation.objects.create(
            deal=cls.deal_a,
            number="Q-2026-8001",
            branch_no=1,
            company=cls.company,
            title="A案件の見積",
            issued_on=date(2026, 12, 13),
            owner=cls.sales_a,
            created_by=cls.sales_a,
        )
        cls.q_no_deal_a = Quotation.objects.create(
            deal=None,
            quotation_list=cls.quotation_list,
            number="Q-2026-8002",
            branch_no=1,
            company=cls.company,
            title="A案件なし見積",
            issued_on=date(2026, 12, 13),
            owner=cls.sales_a,
            created_by=cls.sales_a,
        )
        cls.inv_deal_a = Invoice.objects.create(
            deal=cls.deal_a,
            number="INV-2026-8001",
            company=cls.company,
            title="A案件の請求",
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            owner=cls.sales_a,
            created_by=cls.sales_a,
        )
        cls.inv_no_deal_a = Invoice.objects.create(
            deal=None,
            quotation_list=cls.quotation_list,
            number="INV-2026-8002",
            company=cls.company,
            title="A案件なし請求",
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            owner=cls.sales_a,
            created_by=cls.sales_a,
        )

    def test_migration_0021_groups_and_role_defaults(self):
        self.assertTrue(self.admin_role.default_groups.filter(name="document_admin").exists())
        self.assertTrue(self.sales_role.default_groups.filter(name="document_editor").exists())
        self.assertTrue(self.viewer_role.default_groups.filter(name="document_viewer").exists())

        doc_admin_grp = Group.objects.get(name="document_admin")
        doc_editor_grp = Group.objects.get(name="document_editor")
        doc_viewer_grp = Group.objects.get(name="document_viewer")

        self.assertTrue(doc_admin_grp.permissions.filter(codename="manage_company_profile").exists())
        self.assertTrue(doc_admin_grp.permissions.filter(codename="manage_item").exists())
        self.assertTrue(doc_editor_grp.permissions.filter(codename="manage_item").exists())
        self.assertFalse(doc_editor_grp.permissions.filter(codename="manage_company_profile").exists())
        self.assertTrue(doc_viewer_grp.permissions.filter(codename="view_quotation").exists())
        self.assertFalse(doc_viewer_grp.permissions.filter(codename="change_quotation").exists())

        self.assertTrue(can_manage_company_profile(self.doc_admin))
        self.assertFalse(can_manage_company_profile(self.sales_a))
        self.assertTrue(can_manage_item(self.sales_a))
        self.assertFalse(can_manage_item(self.viewer_u))
        self.assertTrue(can_view_item_cost(self.viewer_u))

    def test_visibility_and_edit_scopes_for_deal_and_no_deal(self):
        # sales_a: 自身の案件あり・案件なし両方閲覧・編集可
        self.assertTrue(can_view_quotation(self.sales_a, self.q_deal_a))
        self.assertTrue(can_edit_quotation(self.sales_a, self.q_deal_a))
        self.assertTrue(can_view_quotation(self.sales_a, self.q_no_deal_a))
        self.assertTrue(can_edit_quotation(self.sales_a, self.q_no_deal_a))
        self.assertEqual(set(visible_quotations_for(self.sales_a)), {self.q_deal_a, self.q_no_deal_a})

        # sales_b: 他人の案件・案件なし見積どちらも閲覧・編集不可
        self.assertFalse(can_view_quotation(self.sales_b, self.q_deal_a))
        self.assertFalse(can_edit_quotation(self.sales_b, self.q_deal_a))
        self.assertFalse(can_view_quotation(self.sales_b, self.q_no_deal_a))
        self.assertFalse(can_edit_quotation(self.sales_b, self.q_no_deal_a))
        self.assertEqual(visible_quotations_for(self.sales_b).count(), 0)
        self.assertEqual(visible_invoices_for(self.sales_b).count(), 0)

        # viewer_u (閲覧のみ): deal_a は閲覧可・編集不可・原価は閲覧可（§13.1）
        self.assertTrue(can_view_quotation(self.viewer_u, self.q_deal_a))
        self.assertFalse(can_edit_quotation(self.viewer_u, self.q_deal_a))
        self.assertFalse(can_finalize_quotation(self.viewer_u, self.q_deal_a))
        self.assertTrue(can_view_cost(self.viewer_u, self.q_deal_a))
        self.assertTrue(can_view_deal_cost(self.viewer_u, self.deal_a))
        self.assertFalse(can_view_quotation(self.viewer_u, self.q_no_deal_a))
        self.assertEqual(set(visible_quotations_for(self.viewer_u)), {self.q_deal_a})
        self.assertEqual(set(visible_invoices_for(self.viewer_u)), {self.inv_deal_a})

    def test_document_admin_without_acl_cannot_bypass_and_superuser_can(self):
        """4-2：帳票管理者（document_admin）の全件バイパスは廃止され、特権バイパスはスーパーユーザーのみ。"""
        self.assertTrue(is_document_admin(self.doc_admin))
        self.assertTrue(is_document_admin(self.superuser))

        self.assertFalse(can_view_quotation(self.doc_admin, self.q_deal_a))
        self.assertFalse(can_edit_quotation(self.doc_admin, self.q_deal_a))
        self.assertFalse(can_finalize_quotation(self.doc_admin, self.q_deal_a))
        self.assertFalse(can_view_quotation(self.doc_admin, self.q_no_deal_a))
        self.assertFalse(can_edit_quotation(self.doc_admin, self.q_no_deal_a))
        self.assertFalse(can_view_invoice(self.doc_admin, self.inv_deal_a))
        self.assertFalse(can_edit_invoice(self.doc_admin, self.inv_no_deal_a))
        self.assertFalse(can_view_cost(self.doc_admin, self.q_deal_a))
        self.assertFalse(can_view_deal_cost(self.doc_admin, self.deal_a))

        self.assertTrue(can_view_quotation(self.superuser, self.q_deal_a))
        self.assertTrue(can_edit_quotation(self.superuser, self.q_deal_a))
        self.assertTrue(can_view_quotation(self.superuser, self.q_no_deal_a))
        self.assertTrue(can_edit_invoice(self.superuser, self.inv_no_deal_a))
        self.assertTrue(can_view_deal_cost(self.superuser, self.deal_a))

    def test_permission_functions_ignore_status_and_services_enforce_permissions(self):
        add_quotation_item(
            self.q_deal_a,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        q_finalized = finalize_quotation(self.q_deal_a, self.sales_a)
        self.assertEqual(q_finalized.status, QuotationStatus.FINALIZED)

        # 確定状態でも判定関数は状態を見ないため can_edit_quotation は権限のみ返す
        self.assertTrue(can_edit_quotation(self.sales_a, q_finalized))

        # サービス層では sales_b / viewer_u は PermissionDenied で拒否される
        with self.assertRaises(PermissionDenied):
            create_quotation(self.viewer_u, title="閲覧者NG", company=self.company)
        with self.assertRaises(PermissionDenied):
            create_quotation(self.sales_b, title="見れない案件NG", company=self.company, deal=self.deal_a)
        with self.assertRaises(PermissionDenied):
            add_quotation_item(
                self.q_no_deal_a,
                self.sales_b,
                item_type=DocumentItemType.DETAIL,
                name="他人NG",
                quantity=Decimal("1"),
                unit_price=Decimal("100"),
                tax_category=self.tax_10,
            )
