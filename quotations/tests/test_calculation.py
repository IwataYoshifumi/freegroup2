"""金額計算・端数処理・税区分・通貨小数桁・原価集計の単体テスト（仕様書 §5.6 / §5.7 / §7.1 / §7.3）。"""

from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from companies.models import Company
from permissions.test_helpers import create_test_invoice, create_test_quotation
from quotations.currencies import (
    get_currency_decimal_places,
    validate_decimal_precision_for_currency,
)
from quotations.models import (
    DocumentItemType,
    Invoice,
    InvoiceItem,
    Quotation,
    QuotationItem,
    RoundingMethod,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    apply_rounding,
    calc_cost_amount,
    calc_item_amount,
    calculate_document_totals,
)


class CurrencyAndRoundingTests(TestCase):
    def test_currency_decimal_places(self):
        self.assertEqual(get_currency_decimal_places("JPY"), 0)
        self.assertEqual(get_currency_decimal_places("USD"), 2)
        self.assertTrue(validate_decimal_precision_for_currency(Decimal("100"), "JPY"))
        self.assertFalse(validate_decimal_precision_for_currency(Decimal("100.5"), "JPY"))
        self.assertTrue(validate_decimal_precision_for_currency(Decimal("100.55"), "USD"))

    def test_rounding_methods_jpy_and_usd(self):
        # JPY (0桁)
        self.assertEqual(
            apply_rounding(Decimal("100.9"), RoundingMethod.FLOOR, "JPY"),
            Decimal("100"),
        )
        self.assertEqual(
            apply_rounding(Decimal("100.5"), RoundingMethod.ROUND_HALF_UP, "JPY"),
            Decimal("101"),
        )
        self.assertEqual(
            apply_rounding(Decimal("100.1"), RoundingMethod.CEIL, "JPY"),
            Decimal("101"),
        )
        # USD (2桁)
        self.assertEqual(
            apply_rounding(Decimal("10.129"), RoundingMethod.FLOOR, "USD"),
            Decimal("10.12"),
        )
        self.assertEqual(
            apply_rounding(Decimal("10.125"), RoundingMethod.ROUND_HALF_UP, "USD"),
            Decimal("10.13"),
        )
        self.assertEqual(
            apply_rounding(Decimal("10.121"), RoundingMethod.CEIL, "USD"),
            Decimal("10.13"),
        )
        # 負の金額の切捨ては 0 の方向へ切り捨てる（−50.5円 → −50円）
        self.assertEqual(
            apply_rounding(Decimal("-50.5"), RoundingMethod.FLOOR, "JPY"),
            Decimal("-50"),
        )
        self.assertEqual(
            apply_rounding(Decimal("-50.9"), RoundingMethod.FLOOR, "JPY"),
            Decimal("-50"),
        )
        self.assertEqual(
            apply_rounding(Decimal("-10.129"), RoundingMethod.FLOOR, "USD"),
            Decimal("-10.12"),
        )
        self.assertEqual(
            calc_item_amount(Decimal("1"), Decimal("-50.5"), RoundingMethod.FLOOR, "JPY"),
            Decimal("-50"),
        )

    def test_overflow_raises_validation_error(self):
        with self.assertRaises(ValidationError):
            calc_item_amount(
                Decimal("10000000000000"),
                Decimal("10"),
                RoundingMethod.FLOOR,
                "JPY",
            )


class DocumentCalculationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.company = Company.objects.create(organization="株式会社計算テスト")
        cls.tax_10 = TaxCategory.objects.filter(is_default=True).first()
        cls.tax_10_alt = TaxCategory.objects.create(
            name="標準税率10%（別区分）",
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("10.00"),
            print_label="10%",
            is_default=False,
            is_reduced=False,
            sort_order=10,
            is_active=True,
        )
        cls.tax_8 = TaxCategory.objects.filter(is_reduced=True).first()
        cls.tax_non = TaxCategory.objects.filter(kind=TaxCategoryKind.NON_TAXABLE).first()
        cls.tax_exempt = TaxCategory.objects.filter(kind=TaxCategoryKind.EXEMPT).first()

    def test_tax_rounded_once_per_tax_rate_across_distinct_categories(self):
        """同じ10%の異なる税区分が2行あっても、税率ごとに合算してから1回だけ消費税を丸める（§5.6）。"""
        q = create_test_quotation(
            number="Q-2026-9001",
            branch_no=1,
            company=self.company,
            title="税率合算テスト",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            amount_rounding=RoundingMethod.FLOOR,
            tax_rounding=RoundingMethod.FLOOR,
        )
        # 105 * 10% = 10.5 (行別切捨てなら 10+10=20 だが、合算 210 * 10% = 21 になること)
        QuotationItem.objects.create(
            quotation=q,
            sort_order=1,
            item_type=DocumentItemType.DETAIL,
            name="明細A",
            quantity=Decimal("1"),
            unit_price=Decimal("105"),
            amount=Decimal("105"),
            tax_category=self.tax_10,
            tax_rate=self.tax_10.rate,
        )
        QuotationItem.objects.create(
            quotation=q,
            sort_order=2,
            item_type=DocumentItemType.DETAIL,
            name="明細B",
            quantity=Decimal("1"),
            unit_price=Decimal("105"),
            amount=Decimal("105"),
            tax_category=self.tax_10_alt,
            tax_rate=self.tax_10_alt.rate,
        )
        totals = q.calculate_totals()
        self.assertEqual(totals.subtotal, Decimal("210"))
        self.assertEqual(totals.tax_amount, Decimal("21"))
        self.assertEqual(totals.total, Decimal("231"))
        self.assertEqual(len(totals.tax_breakdown), 1)
        self.assertEqual(
            totals.tax_breakdown[0],
            {
                "kind": "taxable",
                "rate": "10.00",
                "label": "10%",
                "taxable_amount": "210.00",
                "tax_amount": "21.00",
            },
        )

    def test_mixed_tax_rates_discount_heading_note_and_cost_summary(self):
        q = create_test_quotation(
            number="Q-2026-9002",
            branch_no=1,
            company=self.company,
            title="混合税率・値引き・原価集計テスト",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            amount_rounding=RoundingMethod.FLOOR,
            tax_rounding=RoundingMethod.FLOOR,
        )
        heading = QuotationItem.objects.create(
            quotation=q,
            sort_order=1,
            item_type=DocumentItemType.HEADING,
            name="見出し1",
        )
        QuotationItem.objects.create(
            quotation=q,
            parent=heading,
            sort_order=1,
            item_type=DocumentItemType.NOTE,
            name="補足メモ（金額に含めない）",
        )
        detail1 = QuotationItem.objects.create(
            quotation=q,
            parent=heading,
            sort_order=2,
            item_type=DocumentItemType.DETAIL,
            name="商品1",
            quantity=Decimal("1.5"),
            unit_price=Decimal("1003"),  # 1.5 * 1003 = 1504.5 -> floor 1504
            cost_unit_price=Decimal("501"),  # 1.5 * 501 = 751.5 -> floor 751
            tax_category=self.tax_10,
            tax_rate=Decimal("10.00"),
        )
        QuotationItem.objects.create(
            quotation=q,
            parent=heading,
            sort_order=3,
            item_type=DocumentItemType.DISCOUNT,
            name="値引き",
            amount=Decimal("-504"),
            tax_category=self.tax_10,
            tax_rate=Decimal("10.00"),
        )
        QuotationItem.objects.create(
            quotation=q,
            sort_order=2,
            item_type=DocumentItemType.DETAIL,
            name="諸経費",
            quantity=Decimal("1"),
            unit_price=Decimal("500"),
            tax_category=self.tax_8,
            tax_rate=Decimal("8.00"),
            is_overhead=True,  # 原価未入力だが missing_cost_count に数えない
        )
        QuotationItem.objects.create(
            quotation=q,
            sort_order=3,
            item_type=DocumentItemType.DETAIL,
            name="非課税品目（原価未入力）",
            quantity=Decimal("1"),
            unit_price=Decimal("200"),
            tax_category=self.tax_non,
            tax_rate=None,
        )
        QuotationItem.objects.create(
            quotation=q,
            sort_order=4,
            item_type=DocumentItemType.DETAIL,
            name="免税品目（原価未入力）",
            quantity=Decimal("1"),
            unit_price=Decimal("300"),
            cost_unit_price=Decimal("100"),
            tax_category=self.tax_exempt,
            tax_rate=None,
        )

        self.assertEqual(calc_cost_amount(detail1, RoundingMethod.FLOOR), Decimal("751"))

        totals = calculate_document_totals(q)
        # 10%対象: 1504 - 504 = 1000 -> 税 100
        # 8%対象: 500 -> 税 40
        # 非課税: 200 -> 税 0
        # 免税: 300 -> 税 0
        # subtotal = 2000, tax = 140, total = 2140
        self.assertEqual(totals.subtotal, Decimal("2000"))
        self.assertEqual(totals.tax_amount, Decimal("140"))
        self.assertEqual(totals.total, Decimal("2140"))
        self.assertEqual(len(totals.tax_breakdown), 4)
        self.assertEqual(totals.tax_breakdown[2]["rate"], None)
        self.assertEqual(totals.tax_breakdown[2]["tax_amount"], "0.00")

        cost = q.cost_summary()
        # cost_total = 751 + 100 = 851
        # gross_profit = 2000 - 851 = 1149 (値引き行を反映した税抜合計ベース)
        # missing_cost_count = 1 (非課税品目のみ。諸経費行は除外)
        self.assertEqual(cost.cost_total, Decimal("851"))
        self.assertEqual(cost.gross_profit, Decimal("1149"))
        self.assertEqual(cost.missing_cost_count, 1)

    def test_usd_invoice_calculation(self):
        inv = create_test_invoice(
            number="INV-2026-9001",
            company=self.company,
            title="USD Invoice",
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            currency="USD",
            amount_rounding=RoundingMethod.ROUND_HALF_UP,
            tax_rounding=RoundingMethod.ROUND_HALF_UP,
        )
        InvoiceItem.objects.create(
            invoice=inv,
            sort_order=1,
            item_type=DocumentItemType.DETAIL,
            name="Service",
            quantity=Decimal("1.5"),
            unit_price=Decimal("10.05"),  # 1.5 * 10.05 = 15.075 -> 15.08
            tax_category=self.tax_10,
            tax_rate=Decimal("10.00"),
        )
        totals = inv.calculate_totals()
        self.assertEqual(totals.subtotal, Decimal("15.08"))
        # 15.08 * 0.10 = 1.508 -> 1.51
        self.assertEqual(totals.tax_amount, Decimal("1.51"))
        self.assertEqual(totals.total, Decimal("16.59"))
