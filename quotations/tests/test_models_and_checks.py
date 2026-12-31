"""モデル制約・初期データ・起動時チェック・階層の単体テスト（仕様書 §5 / §6 / §10 / §14）。"""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import checks
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from companies.models import Company
from permissions.test_helpers import create_test_quotation, get_or_create_test_quotation_list
from quotations.models import (
    BankAccount,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    Item,
    ItemCategory,
    Quotation,
    QuotationItem,
    QuotationStatus,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import switch_default_tax_category

User = get_user_model()


class StartupChecksTests(TestCase):
    def test_valid_depth_boundaries(self):
        for val in (1, 5, 10):
            with override_settings(DOCUMENT_ITEM_MAX_DEPTH=val, ENABLED_CURRENCIES=["JPY"]):
                errs = checks.run_checks()
                q_errs = [e for e in errs if e.id.startswith("quotations.")]
                self.assertEqual(q_errs, [])

    def test_invalid_depths_emit_errors(self):
        for bad in (0, -1, 11, "abc", True):
            with override_settings(DOCUMENT_ITEM_MAX_DEPTH=bad, ENABLED_CURRENCIES=["JPY"]):
                errs = [e for e in checks.run_checks() if e.id == "quotations.E001"]
                self.assertEqual(len(errs), 1, msg=f"bad depth={bad!r}")

    def test_invalid_currencies_emit_errors(self):
        with override_settings(DOCUMENT_ITEM_MAX_DEPTH=5, ENABLED_CURRENCIES=[]):
            errs = [e for e in checks.run_checks() if e.id == "quotations.E002"]
            self.assertEqual(len(errs), 1)
        with override_settings(DOCUMENT_ITEM_MAX_DEPTH=5, ENABLED_CURRENCIES=["JPY", "XXX"]):
            errs = [e for e in checks.run_checks() if e.id == "quotations.E003"]
            self.assertEqual(len(errs), 1)


class InitialSeedAndMasterModelTests(TestCase):
    def test_initial_data_seeded(self):
        self.assertEqual(CompanyProfile.objects.count(), 1)
        profile = CompanyProfile.load()
        self.assertEqual(profile.id, 1)
        self.assertEqual(profile.quotation_prefix, "Q")
        self.assertEqual(profile.invoice_prefix, "INV")

        self.assertEqual(TaxCategory.objects.count(), 4)
        self.assertEqual(TaxCategory.objects.filter(is_default=True).count(), 1)
        self.assertEqual(TaxCategory.objects.filter(is_reduced=True).count(), 1)
        self.assertEqual(ItemCategory.objects.count(), 0)

    def test_company_profile_validation_and_singleton(self):
        p = CompanyProfile.load()
        p.registration_number = "T12345"
        with self.assertRaises(ValidationError):
            p.full_clean()

        p.registration_number = "T1234567890123"
        p.full_clean()
        p.save()
        self.assertEqual(CompanyProfile.objects.count(), 1)

    def test_tax_category_used_immutability_and_default_switch(self):
        user = User.objects.create_user(username="tax_admin", password="pw")
        default_10 = TaxCategory.objects.get(is_default=True)
        reduced_8 = TaxCategory.objects.get(is_reduced=True)
        non_tax = TaxCategory.objects.get(kind=TaxCategoryKind.NON_TAXABLE)

        # 非課税を既定にするのは不可
        with self.assertRaises(ValidationError):
            switch_default_tax_category(non_tax, user)

        # 使用済みの税区分は種類・税率・軽減税率を変更できない
        Item.objects.create(name="テスト品目", default_tax_category=reduced_8)
        self.assertTrue(reduced_8.is_used())
        reduced_8.rate = Decimal("5.00")
        with self.assertRaises(ValidationError):
            reduced_8.full_clean()

        # 既定の切り替え
        new_12 = TaxCategory.objects.create(
            name="新税率12%",
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("12.00"),
            print_label="12%",
            sort_order=10,
            is_active=True,
        )
        switch_default_tax_category(new_12, user)
        default_10.refresh_from_db()
        new_12.refresh_from_db()
        self.assertFalse(default_10.is_default)
        self.assertTrue(new_12.is_default)

    def test_item_model_number_partial_unique_and_currency_precision(self):
        Item.objects.create(name="型番空1", model_number="")
        Item.objects.create(name="型番空2", model_number="")
        Item.objects.create(name="型番あり1", model_number="ABC-100")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Item.objects.create(name="型番あり重複", model_number="ABC-100")

        # JPY で小数単価は拒否
        bad_item = Item(
            name="小数エラー",
            currency="JPY",
            standard_unit_price=Decimal("100.50"),
        )
        with self.assertRaises(ValidationError):
            bad_item.full_clean()


class QuotationInvoiceAndHierarchyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(organization="株式会社階層テスト")
        cls.tax_10 = TaxCategory.objects.get(is_default=True)

    def test_quotation_and_invoice_require_company_or_person_constraint(self):
        ql = get_or_create_test_quotation_list()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Quotation.objects.create(
                    number="Q-2026-0100",
                    branch_no=1,
                    title="宛先なし",
                    issued_on=date(2026, 12, 13),
                    quotation_list=ql,
                    owner=ql.created_by,
                )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Invoice.objects.create(
                    number="INV-2026-0100",
                    title="宛先なし",
                    issued_on=date(2026, 12, 13),
                    transaction_on=date(2026, 12, 13),
                    due_on=date(2027, 1, 31),
                    quotation_list=ql,
                    owner=ql.created_by,
                )

    def test_quotation_helper_properties(self):
        today = timezone.localdate()
        q = create_test_quotation(
            number="Q-2026-0200",
            branch_no=2,
            company=self.company,
            title="改訂版",
            issued_on=today - timedelta(days=10),
            valid_until=today - timedelta(days=1),
            status=QuotationStatus.FINALIZED,
        )
        self.assertEqual(q.display_number, "Q-2026-0200-2")
        self.assertTrue(q.is_expired)
        self.assertFalse(q.can_be_ordered)
        self.assertTrue(q.can_be_revised)  # 失効していても改訂可

    def test_five_level_hierarchy_allowed_and_sixth_rejected(self):
        q = create_test_quotation(
            number="Q-2026-0300",
            branch_no=1,
            company=self.company,
            title="5段階層テスト",
            issued_on=date(2026, 12, 13),
        )
        h1 = QuotationItem.objects.create(
            quotation=q, item_type=DocumentItemType.HEADING, name="1段目", sort_order=1
        )
        h2 = QuotationItem.objects.create(
            quotation=q, parent=h1, item_type=DocumentItemType.HEADING, name="2段目", sort_order=1
        )
        h3 = QuotationItem.objects.create(
            quotation=q, parent=h2, item_type=DocumentItemType.HEADING, name="3段目", sort_order=1
        )
        h4 = QuotationItem.objects.create(
            quotation=q, parent=h3, item_type=DocumentItemType.HEADING, name="4段目", sort_order=1
        )
        d5 = QuotationItem(
            quotation=q,
            parent=h4,
            item_type=DocumentItemType.DETAIL,
            name="5段目明細",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        d5.full_clean()
        d5.save()
        self.assertEqual(d5.get_depth(), 5)

        h5 = QuotationItem.objects.create(
            quotation=q, parent=h4, item_type=DocumentItemType.HEADING, name="5段目見出し", sort_order=2
        )
        d6 = QuotationItem(
            quotation=q,
            parent=h5,
            item_type=DocumentItemType.DETAIL,
            name="6段目明細（上限超過）",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        with self.assertRaises(ValidationError):
            d6.full_clean()

        # 明細行の下に子は置けない
        bad_child = QuotationItem(
            quotation=q,
            parent=d5,
            item_type=DocumentItemType.NOTE,
            name="明細の下のメモ",
        )
        with self.assertRaises(ValidationError):
            bad_child.full_clean()

    def test_bank_account_allows_multiple_defaults(self):
        b1 = BankAccount.objects.create(
            bank_name="A銀行",
            branch_name="本店",
            account_number="1234567",
            account_holder="カ）テスト",
            is_default=True,
            is_active=True,
        )
        b2 = BankAccount.objects.create(
            bank_name="B銀行",
            branch_name="支店",
            account_number="7654321",
            account_holder="カ）テスト",
            is_default=True,
            is_active=True,
        )
        self.assertTrue(b1.is_default)
        self.assertTrue(b2.is_default)
