"""見積項目（明細・階層・粗利率・諸経費・品目コピー・単価更新）の単体テスト（仕様書 §7 / §17）。"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase

from companies.models import Company
from permissions.test_helpers import get_or_create_test_quotation_list
from quotations.models import (
    DocumentItemType,
    Item,
    TaxCategory,
)
from quotations.services import (
    add_overhead_item,
    add_quotation_item,
    add_quotation_item_from_catalog,
    build_quotation_item_tree_rows,
    bulk_update_margin_rate,
    create_quotation,
    delete_quotation_item,
    finalize_quotation,
    get_previous_detail_margin_rate,
    has_item_price_changed,
    refresh_quotation_item_price,
    reorder_quotation_items,
    update_quotation_item,
)

User = get_user_model()


class QuotationItemServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="q_item_user", password="pw")
        cls.user.groups.add(Group.objects.get(name="document_editor"))
        cls.company = Company.objects.create(organization="株式会社明細テスト")
        cls.tax_10 = TaxCategory.objects.get(is_default=True)
        cls.tax_8 = TaxCategory.objects.get(is_reduced=True)

    def _new_draft(self):
        return create_quotation(
            self.user,
            title="明細テスト",
            company=self.company,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )

    def test_hierarchy_tree_subtotals_delete_descendants_and_reorder(self):
        q = self._new_draft()
        h1 = add_quotation_item(q, self.user, item_type=DocumentItemType.HEADING, name="大見出し1")
        h2 = add_quotation_item(q, self.user, parent=h1, item_type=DocumentItemType.HEADING, name="中見出し2")
        h3 = add_quotation_item(q, self.user, parent=h2, item_type=DocumentItemType.HEADING, name="小見出し3")
        h4 = add_quotation_item(q, self.user, parent=h3, item_type=DocumentItemType.HEADING, name="細目見出し4")
        d5 = add_quotation_item(
            q,
            self.user,
            parent=h4,
            item_type=DocumentItemType.DETAIL,
            name="5段目明細",
            quantity=Decimal("2"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        add_quotation_item(
            q,
            self.user,
            parent=h1,
            item_type=DocumentItemType.DISCOUNT,
            name="値引",
            amount=Decimal("-300"),
            tax_category=self.tax_10,
        )

        # 見出し小計確認（大見出し=2000-300=1700、中〜細目見出し=2000）
        tree = build_quotation_item_tree_rows(q)
        sub_map = {row.item.id: (row.depth, row.subtotal) for row in tree}
        self.assertEqual(sub_map[h1.id], (1, Decimal("1700")))
        self.assertEqual(sub_map[h4.id], (4, Decimal("2000")))
        self.assertEqual(sub_map[d5.id], (5, None))

        # 5段目の下（6段目）には追加不可
        with self.assertRaises(ValidationError):
            h5 = add_quotation_item(q, self.user, parent=h4, item_type=DocumentItemType.HEADING, name="見出し5")
            add_quotation_item(
                q,
                self.user,
                parent=h5,
                item_type=DocumentItemType.DETAIL,
                name="6段目NG",
                quantity=Decimal("1"),
                unit_price=Decimal("100"),
                tax_category=self.tax_10,
            )

        # 並び替え・親変更の失敗時は全行ロールバック（循環や上限超過でどれも変わらない）
        orig_parent = d5.parent_id
        with self.assertRaises(ValidationError):
            reorder_quotation_items(
                q,
                self.user,
                [
                    {"id": h1.id, "parent_id": h4.id, "sort_order": 99},  # 循環!
                    {"id": d5.id, "parent_id": h1.id, "sort_order": 99},
                ],
            )
        h1.refresh_from_db()
        d5.refresh_from_db()
        self.assertIsNone(h1.parent_id)
        self.assertEqual(d5.parent_id, orig_parent)

        # 子孫含めて削除（h4 + d5 = 2件）
        deleted = delete_quotation_item(h4, self.user)
        self.assertGreaterEqual(deleted, 2)
        self.assertFalse(q.items.filter(pk=d5.id).exists())

    def test_heading_cost_subtotal_gross_profit_margin_and_missing_flag(self):
        """見出しごとの仕入れ小計・粗利額・粗利率（入れ子・原価未入力・諸経費除外）を検証。"""
        q = self._new_draft()
        h1 = add_quotation_item(q, self.user, item_type=DocumentItemType.HEADING, name="親見出し")
        h2 = add_quotation_item(q, self.user, parent=h1, item_type=DocumentItemType.HEADING, name="子見出し")

        # 親直下: 売価 100,000 / 仕入 60,000
        add_quotation_item(
            q,
            self.user,
            parent=h1,
            item_type=DocumentItemType.DETAIL,
            name="親直下明細",
            quantity=Decimal("2"),
            unit_price=Decimal("50000"),
            cost_unit_price=Decimal("30000"),
            tax_category=self.tax_10,
        )
        # 親直下の諸経費（仕入未入力だが has_missing_cost には含めない）
        add_quotation_item(
            q,
            self.user,
            parent=h1,
            item_type=DocumentItemType.DETAIL,
            name="諸経費",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax_10,
            is_overhead=True,
        )
        # 子見出し配下: 売価 50,000 / 仕入未入力（0扱い + has_missing_cost=True）
        add_quotation_item(
            q,
            self.user,
            parent=h2,
            item_type=DocumentItemType.DETAIL,
            name="子未入力明細",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax_10,
        )

        by_id = {r.item.id: r for r in build_quotation_item_tree_rows(q)}

        # 子見出し: 売 50,000 / 仕 0 / 粗利 50,000 / 粗利率 100.00% / 未入力あり
        r_h2 = by_id[h2.id]
        self.assertEqual(r_h2.subtotal, Decimal("50000"))
        self.assertEqual(r_h2.cost_subtotal, Decimal("0"))
        self.assertEqual(r_h2.gross_profit, Decimal("50000"))
        self.assertEqual(r_h2.gross_margin_rate, Decimal("100.00"))
        self.assertTrue(r_h2.has_missing_cost)

        # 親見出し（子見出し＋諸経費含む）: 売 160,000 / 仕 60,000 / 粗利 100,000 / 粗利率 62.50% / 未入力あり
        r_h1 = by_id[h1.id]
        self.assertEqual(r_h1.subtotal, Decimal("160000"))
        self.assertEqual(r_h1.cost_subtotal, Decimal("60000"))
        self.assertEqual(r_h1.gross_profit, Decimal("100000"))
        self.assertEqual(r_h1.gross_margin_rate, Decimal("62.50"))
        self.assertTrue(r_h1.has_missing_cost)

    def test_locked_after_finalize(self):
        q = self._new_draft()
        row = add_quotation_item(
            q,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="確定後ロック",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax_10,
        )
        q = finalize_quotation(q, self.user)
        with self.assertRaises(ValidationError):
            add_quotation_item(
                q,
                self.user,
                item_type=DocumentItemType.DETAIL,
                name="追加NG",
                quantity=Decimal("1"),
                unit_price=Decimal("100"),
                tax_category=self.tax_10,
            )
        with self.assertRaises(ValidationError):
            update_quotation_item(row, self.user, name="更新NG")
        with self.assertRaises(ValidationError):
            delete_quotation_item(row, self.user)

    def test_margin_rate_forward_reverse_edge_cases_and_bulk_update(self):
        q = self._new_draft()
        # 粗利率 20%、仕入れ 8000 → 単価 8000 / 0.8 = 10000
        r1 = add_quotation_item(
            q,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="商品1",
            quantity=Decimal("2"),
            cost_unit_price=Decimal("8000"),
            margin_rate=Decimal("20"),
            tax_category=self.tax_10,
        )
        self.assertEqual(r1.unit_price, Decimal("10000"))
        self.assertEqual(r1.amount, Decimal("20000"))
        self.assertEqual(r1.margin_rate, Decimal("20.00"))
        self.assertEqual(get_previous_detail_margin_rate(q), Decimal("20.00"))

        # 単価を 5000 に書き換えると逆ざや粗利率（(5000-8000)/5000 = -60%）が保存される
        r1 = update_quotation_item(r1, self.user, unit_price=Decimal("5000"))
        self.assertEqual(r1.margin_rate, Decimal("-60.00"))

        # 単価 0 → 粗利率 None（0除算しない）
        r1 = update_quotation_item(r1, self.user, unit_price=Decimal("0"))
        self.assertIsNone(r1.margin_rate)

        # 入力粗利率 100% 以上は拒否
        with self.assertRaises(ValidationError):
            add_quotation_item(
                q,
                self.user,
                item_type=DocumentItemType.DETAIL,
                name="100%NG",
                quantity=Decimal("1"),
                cost_unit_price=Decimal("1000"),
                margin_rate=Decimal("100"),
                tax_category=self.tax_10,
            )

        # 一括粗利率変更：仕入れ未入力の行が混ざっていたら全ロールバック
        r2 = add_quotation_item(
            q,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="原価なし",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        with self.assertRaises(ValidationError):
            bulk_update_margin_rate(q, self.user, [r1.id, r2.id], Decimal("25"))
        r1.refresh_from_db()
        self.assertEqual(r1.unit_price, Decimal("0"))

        # 原価ありの行だけ一括変更 → 成功
        r1 = update_quotation_item(r1, self.user, cost_unit_price=Decimal("7500"), unit_price=Decimal("8000"))
        bulk_update_margin_rate(q, self.user, [r1.id], Decimal("25"))
        r1.refresh_from_db()
        self.assertEqual(r1.unit_price, Decimal("10000"))
        self.assertEqual(r1.margin_rate, Decimal("25.00"))

    def test_overhead_calculation_targets_all_descendants_and_excludes_existing_overheads(self):
        q = self._new_draft()
        h1 = add_quotation_item(q, self.user, item_type=DocumentItemType.HEADING, name="親見出し")
        h2 = add_quotation_item(q, self.user, parent=h1, item_type=DocumentItemType.HEADING, name="子見出し")
        add_quotation_item(
            q,
            self.user,
            parent=h2,
            item_type=DocumentItemType.DETAIL,
            name="孫明細",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax_10,
        )
        add_quotation_item(
            q,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="外部明細",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax_10,
        )

        # h1 配下へ 10% 諸経費 → 孫明細 10,000 の 10% = 1,000
        ov1 = add_overhead_item(q, self.user, rate_percent=Decimal("10"), parent=h1)
        self.assertTrue(ov1.is_overhead)
        self.assertEqual(ov1.parent_id, h1.id)
        self.assertEqual(ov1.quantity, Decimal("1"))
        self.assertEqual(ov1.unit, "式")
        self.assertEqual(ov1.amount, Decimal("1000"))
        self.assertEqual(
            ov1.overhead_meta,
            {"rate_percent": "10", "parent_id": str(h1.id), "base_amount": "10000"},
        )

        # 全体へ 10% 諸経費 → 既存諸経費 ov1 は除き 10,000 + 20,000 = 30,000 の 10% = 3,000
        ov2 = add_overhead_item(q, self.user, rate_percent=Decimal("10"), parent=None)
        self.assertIsNone(ov2.parent_id)
        self.assertEqual(ov2.amount, Decimal("3000"))
        self.assertEqual(
            ov2.overhead_meta,
            {"rate_percent": "10", "parent_id": "", "base_amount": "30000"},
        )

        # 同一範囲（h1）への再適用は新規作成せず既存行を更新し、変更した品名も保持する
        update_quotation_item(ov1, self.user, name="管理諸経費")
        ov1_updated = add_overhead_item(q, self.user, rate_percent=Decimal("20"), parent=h1)
        self.assertEqual(ov1_updated.pk, ov1.pk)
        self.assertEqual(ov1_updated.name, "管理諸経費")
        self.assertEqual(ov1_updated.amount, Decimal("2000"))
        self.assertEqual(
            ov1_updated.overhead_meta,
            {"rate_percent": "20", "parent_id": str(h1.id), "base_amount": "10000"},
        )
        self.assertEqual(
            q.items.filter(is_overhead=True, parent=h1).count(), 1
        )
        self.assertEqual(
            q.items.filter(is_overhead=True, parent__isnull=True).count(), 1
        )

        # 子明細の単価変更後、料率を省略して再計算すると保存済み料率（20%）を参照して更新する
        grand_child = q.items.get(parent=h2, name="孫明細")
        update_quotation_item(grand_child, self.user, unit_price=Decimal("15000"))
        ov1_recalc = add_overhead_item(q, self.user, parent=h1)
        self.assertEqual(ov1_recalc.pk, ov1.pk)
        self.assertEqual(ov1_recalc.name, "管理諸経費")
        self.assertEqual(ov1_recalc.amount, Decimal("3000"))
        self.assertEqual(
            ov1_recalc.overhead_meta,
            {"rate_percent": "20", "parent_id": str(h1.id), "base_amount": "15000"},
        )

        # 既存の諸経費行が存在しない範囲で料率を省略した場合はエラーになる
        with self.assertRaises(ValidationError):
            add_overhead_item(q, self.user, parent=h2)

    def test_catalog_copy_and_price_refresh(self):
        q = self._new_draft()
        item_active = Item.objects.create(
            name="L3スイッチ",
            model_number="SW-100",
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("50000"),
            standard_cost_unit_price=Decimal("30000"),
            default_tax_category=self.tax_8,
            is_active=True,
        )
        item_inactive = Item.objects.create(
            name="廃止品目",
            currency="JPY",
            is_active=False,
        )
        item_usd = Item.objects.create(
            name="USD品目",
            currency="USD",
            is_active=True,
        )

        with self.assertRaises(ValidationError):
            add_quotation_item_from_catalog(q, self.user, item_inactive)
        with self.assertRaises(ValidationError):
            add_quotation_item_from_catalog(q, self.user, item_usd)

        row = add_quotation_item_from_catalog(q, self.user, item_active)
        self.assertEqual(row.name, "L3スイッチ SW-100")
        self.assertEqual(row.unit, "台")
        self.assertEqual(row.unit_price, Decimal("50000"))
        self.assertEqual(row.cost_unit_price, Decimal("30000"))
        self.assertEqual(row.item_unit_price, Decimal("50000"))
        self.assertEqual(row.item_cost_unit_price, Decimal("30000"))
        self.assertEqual(row.tax_category_id, self.tax_8.id)
        self.assertEqual(row.margin_rate, Decimal("40.00"))
        self.assertFalse(has_item_price_changed(row))

        # 手で単価を変えても品目自体が変わっていなければ「変更あり」にならない（§7.7）
        row = update_quotation_item(row, self.user, unit_price=Decimal("45000"))
        self.assertFalse(has_item_price_changed(row))

        # 品目側を改定（無効化しても単価更新は使える §7.7）
        item_active.standard_unit_price = Decimal("60000")
        item_active.standard_cost_unit_price = None  # 空になった方は上書きしない（v0.6.10）
        item_active.is_active = False
        item_active.save()
        row.refresh_from_db()
        self.assertTrue(has_item_price_changed(row))

        row = refresh_quotation_item_price(row, self.user)
        self.assertEqual(row.unit_price, Decimal("60000"))
        self.assertEqual(row.item_unit_price, Decimal("60000"))
        self.assertEqual(row.cost_unit_price, Decimal("30000"))  # 空の仕入れ単価で上書きされない
        self.assertEqual(row.item_cost_unit_price, Decimal("30000"))
        self.assertEqual(row.margin_rate, Decimal("50.00"))
        self.assertFalse(has_item_price_changed(row))
