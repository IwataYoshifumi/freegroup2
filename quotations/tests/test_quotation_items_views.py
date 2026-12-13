"""見積明細の Misoca 風直接編集画面（自動保存・権限・逆ざや・階層上限）のテスト（Step 3b Phase 1）。"""

import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Role
from attachments.models import Attachment
from companies.models import Company
from deals.models import Deal, DealUser, Stage
from quotations.currencies import format_currency_amount
from quotations.models import (
    DocumentItemType,
    Item,
    ItemCategory,
    QuotationItem,
    QuotationStatus,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    add_overhead_item,
    add_quotation_item,
    copy_quotation,
    create_quotation,
    finalize_quotation,
    lose_quotation,
    mark_quotation_submitted,
    revise_quotation,
)

User = get_user_model()


class QuotationItemsScreenTests(TestCase):
    """Misoca 風明細直接編集・自動保存 POST・権限・階層上限・原価出し分け・添付確認テスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.sales_a = User.objects.create_user(
            username="qitem_sales_a", password="pw", role=cls.sales_role
        )
        cls.sales_a.groups.add(*cls.sales_role.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="qitem_sales_b", password="pw", role=cls.sales_role
        )
        cls.sales_b.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="qitem_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_u.groups.add(*cls.viewer_role.default_groups.all())

        cls.doc_admin = User.objects.create_user(
            username="qitem_doc_admin", password="pw"
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(organization="明細画面テスト株式会社")
        cls.deal_a = Deal.objects.create(
            name="明細テスト案件A", company=cls.company, owner=cls.sales_a, stage=Stage.QUOTATION
        )
        DealUser.objects.create(deal=cls.deal_a, user=cls.viewer_u, can_edit=False)

        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.tax_inactive = TaxCategory.objects.create(
            name="廃止旧税率5%",
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("5.00"),
            print_label="5%",
            is_default=False,
            is_active=False,
            sort_order=99,
        )

    def _create_draft(self, title="明細テスト見積"):
        return create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            title=title,
        )

    def _post_json(self, url: str, payload: dict):
        return self.client.post(
            url,
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    @override_settings(DEBUG=True)
    def test_misoca_screen_permissions_header_sticky_bar_and_finalized_readonly(self):
        """権限・上部ヘッダとヘッダ編集リンク・下部固定バー・確定後表示のみ・DEBUG=True動作。"""
        q = self._create_draft()
        item = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="基本項目",
            quantity=Decimal("2"),
            unit="式",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("6000"),
        )
        items_url = reverse("quotations:quotation_items", kwargs={"pk": q.pk})
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})

        # 1. 閲覧のみユーザーは 403
        self.client.force_login(self.viewer_u)
        self.assertEqual(self.client.get(items_url).status_code, 403)
        self.assertEqual(
            self._post_json(
                reverse("quotations:quotation_item_edit", kwargs={"pk": q.pk, "item_pk": item.pk}),
                {"item_type": "detail", "name": "不正変更", "quantity": "1", "unit_price": "1", "tax_category": str(self.tax10.pk)},
            ).status_code,
            403,
        )
        res_viewer_detail = self.client.get(detail_url)
        self.assertNotContains(res_viewer_detail, "明細を編集")

        # 2. 他担当の営業も 403
        self.client.force_login(self.sales_b)
        self.assertEqual(self.client.get(items_url).status_code, 403)

        # 3. 帳票管理者は閲覧・編集可
        self.client.force_login(self.doc_admin)
        self.assertEqual(self.client.get(items_url).status_code, 200)

        # 4. 営業A（DEBUG=True）：ヘッダ情報・ヘッダ編集リンク・セル内直接編集・下部固定バー・原価スイッチ
        self.client.force_login(self.sales_a)
        res_edit = self.client.get(items_url)
        self.assertEqual(res_edit.status_code, 200)
        self.assertContains(res_edit, "明細テスト見積")
        self.assertContains(res_edit, "明細画面テスト株式会社")
        self.assertContains(res_edit, "ヘッダ編集")
        self.assertContains(res_edit, reverse("quotations:quotation_edit", kwargs={"pk": q.pk}))
        self.assertContains(res_edit, "＋ 行の追加")
        self.assertContains(res_edit, "原価を表示")
        self.assertContains(res_edit, "misoca-bottom-bar")
        self.assertContains(res_edit, "日本円 (JPY)")
        self.assertContains(res_edit, "¥20,000")
        self.assertContains(res_edit, "¥2,000")
        self.assertContains(res_edit, "¥22,000")
        self.assertNotContains(res_edit, "廃止旧税率5%")

        # 5. 確定後は入力欄・追加ボタンが出ず、fetch POST も 400 で拒否
        finalize_quotation(q, self.sales_a)
        res_after = self.client.get(items_url)
        self.assertEqual(res_after.status_code, 200)
        self.assertContains(res_after, "明細は表示のみです")
        self.assertNotContains(res_after, "＋ 行の追加")
        self.assertNotContains(res_after, "ヘッダ編集")
        self.assertNotContains(res_after, 'class="misoca-cell-input')
        self.assertNotContains(res_after, 'data-field="name"')

        res_fin_edit = self._post_json(
            reverse("quotations:quotation_item_edit", kwargs={"pk": q.pk, "item_pk": item.pk}),
            {
                "item_type": "detail",
                "name": "確定後書換",
                "quantity": "1",
                "unit_price": "999",
                "tax_category": str(self.tax10.pk),
            },
        )
        self.assertEqual(res_fin_edit.status_code, 400)
        self.assertFalse(res_fin_edit.json()["ok"])
        item.refresh_from_db()
        self.assertEqual(item.name, "基本項目")

    def test_autosave_fetch_changes_unchanged_errors_and_totals_updates(self):
        """自動保存 fetch POST（変更あり・なし・エラー時・見出し小計と下部合計の更新・粗利率逆算）。"""
        q = self._create_draft()
        h1 = add_quotation_item(q, self.sales_a, item_type=DocumentItemType.HEADING, name="第1章")
        d1 = add_quotation_item(
            q,
            self.sales_a,
            parent=h1,
            item_type=DocumentItemType.DETAIL,
            name="機器A",
            quantity=Decimal("2"),
            unit="台",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("6000"),
        )
        self.client.force_login(self.sales_a)
        edit_url = reverse("quotations:quotation_item_edit", kwargs={"pk": q.pk, "item_pk": d1.pk})
        add_url = reverse("quotations:quotation_item_add", kwargs={"pk": q.pk})

        # 1. 変更なしの自動保存 → unchanged=True
        res_same = self._post_json(
            edit_url,
            {
                "item_type": "detail",
                "parent": str(h1.pk),
                "name": "機器A",
                "quantity": "2",
                "unit": "台",
                "unit_price": "10000",
                "tax_category": str(self.tax10.pk),
                "cost_unit_price": "6000",
                "margin_rate": "40.00",
                "note": "",
                "edited_field": "name",
            },
        )
        self.assertEqual(res_same.status_code, 200)
        self.assertTrue(res_same.json()["unchanged"])

        # 2. 単価を変更して自動保存 → 行金額・見出し小計・下部合計・粗利率が更新される
        res_upd = self._post_json(
            edit_url,
            {
                "item_type": "detail",
                "parent": str(h1.pk),
                "name": "機器A改",
                "quantity": "3",
                "unit": "台",
                "unit_price": "12000",
                "tax_category": str(self.tax10.pk),
                "cost_unit_price": "6000",
                "margin_rate": "40.00",
                "note": "改定",
                "edited_field": "unit_price",
            },
        )
        self.assertEqual(res_upd.status_code, 200)
        body = res_upd.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["message"], "保存しました")
        self.assertEqual(body["row"]["amount_display"], "¥36,000")
        self.assertEqual(body["row"]["margin_rate"], "50.00")
        self.assertEqual(body["heading_subtotals"][str(h1.pk)], "¥36,000")
        self.assertEqual(body["totals"]["subtotal_display"], "¥36,000")
        self.assertEqual(body["totals"]["tax_display"], "¥3,600")
        self.assertEqual(body["totals"]["total_display"], "¥39,600")
        self.assertEqual(body["cost_info"]["total_cost_display"], "¥18,000")

        # 3. 粗利率を直接変更（edited_field="margin_rate"）すると単価が再計算される（6000 / 0.75 = 8000）
        res_margin = self._post_json(
            edit_url,
            {
                "item_type": "detail",
                "parent": str(h1.pk),
                "name": "機器A改",
                "quantity": "3",
                "unit": "台",
                "unit_price": "12000",
                "tax_category": str(self.tax10.pk),
                "cost_unit_price": "6000",
                "margin_rate": "25.00",
                "note": "改定",
                "edited_field": "margin_rate",
            },
        )
        self.assertEqual(res_margin.status_code, 200)
        self.assertEqual(res_margin.json()["row"]["unit_price"], "8000")
        self.assertEqual(res_margin.json()["row"]["amount_display"], "¥24,000")

        # 4. 不正な数量（0以下）は 400 でエラーを返す
        res_err = self._post_json(
            edit_url,
            {
                "item_type": "detail",
                "parent": str(h1.pk),
                "name": "機器A改",
                "quantity": "0",
                "unit": "台",
                "unit_price": "8000",
                "tax_category": str(self.tax10.pk),
                "edited_field": "quantity",
            },
        )
        self.assertEqual(res_err.status_code, 400)
        self.assertFalse(res_err.json()["ok"])
        self.assertIn("0 より大きい値", res_err.json()["error"])

        # 5. fetch JSON での 1 行追加（下に追加・子として追加）
        res_add = self._post_json(
            add_url,
            {
                "add_after_id": str(d1.pk),
                "item_type": "detail",
                "name": "直下追加品目",
                "quantity": "1",
                "unit": "式",
                "unit_price": "1000",
                "tax_category": str(self.tax10.pk),
            },
        )
        self.assertEqual(res_add.status_code, 200)
        self.assertTrue(res_add.json()["ok"])
        self.assertEqual(res_add.json()["totals"]["subtotal_display"], "¥25,000")

    def test_move_change_type_max_depth_and_cost_switch_negative_margin(self):
        """上下移動・行種別変更・階層上限エラー・原価スイッチ出し分け・逆ざや警告。"""
        q = self._create_draft()
        self.client.force_login(self.sales_a)
        items_url = reverse("quotations:quotation_items", kwargs={"pk": q.pk})

        h1 = add_quotation_item(q, self.sales_a, item_type=DocumentItemType.HEADING, name="1段")
        h2 = add_quotation_item(q, self.sales_a, parent=h1, item_type=DocumentItemType.HEADING, name="2段")
        h3 = add_quotation_item(q, self.sales_a, parent=h2, item_type=DocumentItemType.HEADING, name="3段")
        h4 = add_quotation_item(q, self.sales_a, parent=h3, item_type=DocumentItemType.HEADING, name="4段")
        h5 = add_quotation_item(q, self.sales_a, parent=h4, item_type=DocumentItemType.HEADING, name="5段")

        # 階層上限超過（fetch JSON）
        res_depth = self._post_json(
            reverse("quotations:quotation_item_add", kwargs={"pk": q.pk}),
            {
                "add_child_id": str(h5.pk),
                "item_type": "detail",
                "name": "6段目不可",
                "quantity": "1",
                "unit_price": "1000",
                "tax_category": str(self.tax10.pk),
            },
        )
        self.assertEqual(res_depth.status_code, 400)
        self.assertIn("最大 5 段まで", res_depth.json()["error"])

        # 逆ざや行追加で赤字警告・原価スイッチ表示、can_view_cost=False 時は隠れる
        d_loss = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="赤字商品",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("5000"),
        )
        d_other = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="通常商品",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )
        add_overhead_item(q, self.sales_a, rate_percent=Decimal("10"))

        res_ok = self.client.get(items_url)
        self.assertContains(res_ok, "原価を表示")
        self.assertContains(res_ok, "-400.00")
        self.assertContains(res_ok, "逆ざや")
        # 諸経費行は is_overhead バッジ付き・読み取り専用
        self.assertContains(res_ok, 'data-is-overhead="1"')

        with patch("quotations.views.quotation_item_views.can_view_cost", return_value=False):
            res_no_cost = self.client.get(items_url)
            self.assertNotContains(res_no_cost, "原価を表示")
            self.assertNotContains(res_no_cost, "仕入れ単価")
            self.assertNotContains(res_no_cost, "-400.00")

            res_json_no_cost = self._post_json(
                reverse("quotations:quotation_item_edit", kwargs={"pk": q.pk, "item_pk": d_other.pk}),
                {
                    "item_type": "detail",
                    "name": "通常商品改",
                    "quantity": "1",
                    "unit_price": "6000",
                    "tax_category": str(self.tax10.pk),
                },
            )
            self.assertEqual(res_json_no_cost.status_code, 200)
            self.assertNotIn("cost_info", res_json_no_cost.json())

        # 上下移動
        self.client.post(
            reverse("quotations:quotation_item_move", kwargs={"pk": q.pk, "item_pk": d_other.pk}),
            {"direction": "up"},
        )
        self.client.post(
            reverse("quotations:quotation_item_change_type", kwargs={"pk": q.pk, "item_pk": d_loss.pk}),
            {"item_type": DocumentItemType.NOTE, "name": "メモ化", "note": ""},
        )
        d_loss.refresh_from_db()
        self.assertEqual(d_loss.item_type, DocumentItemType.NOTE)

    def test_attachment_confirmation_for_delete_and_change_type(self):
        """添付付き行の削除・種別変更の確認画面。"""
        q = self._create_draft()
        heading = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.HEADING,
            name="添付付き見出し",
        )
        Attachment.objects.create(
            quotation_item=heading,
            file=SimpleUploadedFile("spec.txt", b"hello"),
            original_filename="spec.txt",
            uploaded_by=self.sales_a,
        )

        self.client.force_login(self.sales_a)
        del_url = reverse(
            "quotations:quotation_item_delete",
            kwargs={"pk": q.pk, "item_pk": heading.pk},
        )
        ct_url = reverse(
            "quotations:quotation_item_change_type",
            kwargs={"pk": q.pk, "item_pk": heading.pk},
        )

        res_ct_get = self.client.get(ct_url, {"item_type": DocumentItemType.NOTE})
        self.assertContains(res_ct_get, "添付 1 件も削除されます")
        self.client.post(
            ct_url,
            {"item_type": DocumentItemType.NOTE, "name": "メモへ変更", "note": ""},
        )
        heading.refresh_from_db()
        self.assertEqual(heading.item_type, DocumentItemType.NOTE)

        # 削除確認（念のため新添付を付けて削除確認も検証）
        heading2 = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.HEADING,
            name="削除用添付見出し",
        )
        Attachment.objects.create(
            quotation_item=heading2,
            file=SimpleUploadedFile("del.txt", b"bye"),
            original_filename="del.txt",
            uploaded_by=self.sales_a,
        )
        del_url2 = reverse(
            "quotations:quotation_item_delete",
            kwargs={"pk": q.pk, "item_pk": heading2.pk},
        )
        res_del_get = self.client.get(del_url2)
        self.assertContains(res_del_get, "添付 1 件も削除されます")
        self.client.post(del_url2)
        self.assertFalse(QuotationItem.objects.filter(pk=heading2.pk).exists())

    def test_overhead_calculation_modal_endpoint_and_readonly_row(self):
        """諸経費計算の画面・モーダル実行・対象範囲・諸経費行の直接編集禁止。"""
        q = self._create_draft()
        h1 = add_quotation_item(q, self.sales_a, item_type=DocumentItemType.HEADING, name="第1章")
        add_quotation_item(
            q,
            self.sales_a,
            parent=h1,
            item_type=DocumentItemType.DETAIL,
            name="第1章作業",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="全体作業",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        overhead_url = reverse("quotations:quotation_item_overhead", kwargs={"pk": q.pk})

        # 閲覧のみユーザーは 403
        self.client.force_login(self.viewer_u)
        self.assertEqual(self.client.get(overhead_url).status_code, 403)

        self.client.force_login(self.sales_a)
        res_get = self.client.get(overhead_url)
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, "諸経費計算")

        # 見出し h1 配下のみに 10% の諸経費（2,000円）を追加
        res_post = self.client.post(
            overhead_url,
            {"rate_percent": "10", "parent": str(h1.pk), "name": "章諸経費"},
        )
        self.assertEqual(res_post.status_code, 302)
        ov = QuotationItem.objects.get(quotation=q, name="章諸経費")
        self.assertTrue(ov.is_overhead)
        self.assertEqual(ov.parent, h1)
        self.assertEqual(ov.amount, Decimal("2000.00"))

        # 画面では諸経費行の直接編集（fetch edit）が拒否される
        res_direct_edit = self._post_json(
            reverse("quotations:quotation_item_edit", kwargs={"pk": q.pk, "item_pk": ov.pk}),
            {
                "item_type": "detail",
                "parent": str(h1.pk),
                "name": "書き換え試行",
                "quantity": "1",
                "unit_price": "9999",
                "tax_category": str(self.tax10.pk),
            },
        )
        self.assertEqual(res_direct_edit.status_code, 400)
        ov.refresh_from_db()
        self.assertEqual(ov.name, "章諸経費")

    @override_settings(DEBUG=True)
    def test_item_search_and_pick_catalog_filters_active_and_currency(self):
        """品目から選ぶ検索（品名・メーカー・型番・カテゴリー、有効＋同通貨のみ）と 1 件追加。"""
        q = self._create_draft()
        cat_net = ItemCategory.objects.create(name="ネットワーク機器")
        item_jpy = Item.objects.create(
            name="VPNルータ",
            maker_name="ヤマハ",
            model_number="RTX1300",
            category=cat_net,
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("120000"),
            standard_cost_unit_price=Decimal("80000"),
            default_tax_category=self.tax10,
            is_active=True,
        )
        item_inactive = Item.objects.create(
            name="廃番ルータ",
            model_number="OLD-1",
            currency="JPY",
            standard_unit_price=Decimal("1000"),
            is_active=False,
        )
        item_usd = Item.objects.create(
            name="USDソフト",
            model_number="SW-USD",
            currency="USD",
            standard_unit_price=Decimal("100.00"),
            is_active=True,
        )

        self.client.force_login(self.sales_a)
        search_url = reverse("quotations:item_search")
        res_search = self.client.get(
            search_url,
            {"quotation_id": str(q.pk), "q": "ネットワーク"},
        )
        self.assertEqual(res_search.status_code, 200)
        self.assertContains(res_search, "VPNルータ")
        self.assertContains(res_search, "日本円 (JPY)")
        self.assertNotContains(res_search, "廃番ルータ")
        self.assertNotContains(res_search, "USDソフト")

        # 1件選んで追加
        pick_url = reverse("quotations:quotation_item_pick", kwargs={"pk": q.pk})
        res_pick = self.client.post(pick_url, {"catalog_item_id": str(item_jpy.pk)})
        self.assertEqual(res_pick.status_code, 302)
        picked_row = QuotationItem.objects.get(quotation=q, item=item_jpy)
        self.assertEqual(picked_row.name, "VPNルータ RTX1300")
        self.assertEqual(picked_row.unit_price, Decimal("120000.00"))
        self.assertEqual(picked_row.cost_unit_price, Decimal("80000.00"))
        self.assertEqual(picked_row.item_unit_price, Decimal("120000.00"))
        self.assertEqual(picked_row.item_cost_unit_price, Decimal("80000.00"))

        # 無効・通貨違い品目の直接 POST はサービス層で拒否
        self.client.post(pick_url, {"catalog_item_id": str(item_inactive.pk)})
        self.client.post(pick_url, {"catalog_item_id": str(item_usd.pk)})
        self.assertEqual(q.items.count(), 1)

    def test_item_price_refresh_display_conditions_confirm_and_execute(self):
        """品目単価変更通知の表示条件（下書き・同通貨）・確認画面・更新実行・確定後非表示。"""
        q = self._create_draft()
        cat_item = Item.objects.create(
            name="監視サーバ",
            model_number="MON-1",
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("50000"),
            standard_cost_unit_price=Decimal("30000"),
            default_tax_category=self.tax10,
            is_active=True,
        )
        self.client.force_login(self.sales_a)
        pick_url = reverse("quotations:quotation_item_pick", kwargs={"pk": q.pk})
        self.client.post(pick_url, {"catalog_item_id": str(cat_item.pk)})
        row = QuotationItem.objects.get(quotation=q, item=cat_item)

        items_url = reverse("quotations:quotation_items", kwargs={"pk": q.pk})
        refresh_url = reverse(
            "quotations:quotation_item_refresh_price",
            kwargs={"pk": q.pk, "item_pk": row.pk},
        )

        # 価格改定前は表示されない
        self.assertNotContains(self.client.get(items_url), "品目の単価が変わっています")

        # 品目の標準単価・仕入れ単価を変更 → 表示される
        cat_item.standard_unit_price = Decimal("60000")
        cat_item.standard_cost_unit_price = Decimal("36000")
        cat_item.save()

        res_changed = self.client.get(items_url)
        self.assertContains(res_changed, "品目の単価が変わっています")
        self.assertContains(res_changed, refresh_url)

        # 通貨が異なれば非表示
        cat_item.currency = "USD"
        cat_item.save()
        self.assertNotContains(self.client.get(items_url), "品目の単価が変わっています")

        cat_item.currency = "JPY"
        cat_item.save()

        # 確認画面 GET に注意文と新旧単価が出る
        res_conf = self.client.get(refresh_url)
        self.assertEqual(res_conf.status_code, 200)
        self.assertContains(res_conf, "手で直した単価が品目の値で上書きされます")
        self.assertContains(res_conf, "¥50,000")
        self.assertContains(res_conf, "¥60,000")

        # 実行 POST で行の単価・仕入れ単価・写しが更新される
        res_exec = self.client.post(refresh_url)
        self.assertEqual(res_exec.status_code, 302)
        row.refresh_from_db()
        self.assertEqual(row.unit_price, Decimal("60000.00"))
        self.assertEqual(row.cost_unit_price, Decimal("36000.00"))
        self.assertEqual(row.item_unit_price, Decimal("60000.00"))
        self.assertEqual(row.item_cost_unit_price, Decimal("36000.00"))
        self.assertNotContains(self.client.get(items_url), "品目の単価が変わっています")

        # さらに価格変更しても確定後は出ず、POST も拒否
        cat_item.standard_unit_price = Decimal("70000")
        cat_item.save()
        finalize_quotation(q, self.sales_a)
        self.assertNotContains(self.client.get(items_url), "品目の単価が変わっています")
        self.client.post(refresh_url)
        row.refresh_from_db()
        self.assertEqual(row.unit_price, Decimal("60000.00"))

    def test_bulk_margin_update_success_and_atomic_rollback(self):
        """粗利率の一括変更（全行成功・1行失敗時に全行ロールバック）。"""
        q = self._create_draft()
        d1 = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="原価あり1",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("6000"),
        )
        d2 = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="原価あり2",
            quantity=Decimal("2"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("7500"),
        )
        d_nocost = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="原価なし",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )

        self.client.force_login(self.sales_a)
        bulk_url = reverse("quotations:quotation_item_bulk_margin", kwargs={"pk": q.pk})

        # 1. 原価なし行を混ぜて一括変更 → 全行ロールバックされ d1・d2 も変わらない
        self.client.post(
            bulk_url,
            {"item_ids": [str(d1.pk), str(d_nocost.pk)], "margin_rate": "25"},
        )
        d1.refresh_from_db()
        self.assertEqual(d1.unit_price, Decimal("10000.00"))

        # 2. 原価あり 2 行のみで実行 → 全行更新される（6000/0.75=8000, 7500/0.75=10000）
        self.client.post(
            bulk_url,
            {"item_ids": [str(d1.pk), str(d2.pk)], "margin_rate": "25"},
        )
        d1.refresh_from_db()
        d2.refresh_from_db()
        self.assertEqual(d1.unit_price, Decimal("8000.00"))
        self.assertEqual(d2.unit_price, Decimal("10000.00"))
        self.assertEqual(d1.margin_rate, Decimal("25.00"))
        self.assertEqual(d2.margin_rate, Decimal("25.00"))

    def test_heading_attachments_permissions_on_commit_unlink_and_no_copy_on_revise_copy(self):
        """見出し行添付の権限（閲覧者ダウンロード可・追加削除は編集者のみ）・行削除/種別変更時のon_commit実ファイル削除・改訂コピー非複製。"""
        q = self._create_draft()
        h1 = add_quotation_item(q, self.sales_a, item_type=DocumentItemType.HEADING, name="第1章見出し")
        h_child = add_quotation_item(
            q, self.sales_a, parent=h1, item_type=DocumentItemType.HEADING, name="子見出し"
        )
        d1 = add_quotation_item(
            q,
            self.sales_a,
            parent=h_child,
            item_type=DocumentItemType.DETAIL,
            name="明細",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )

        upload_url = reverse("attachments:attachment_upload")
        h1_att_url = reverse(
            "quotations:quotation_item_attachments",
            kwargs={"pk": q.pk, "item_pk": h1.pk},
        )
        h_child_att_url = reverse(
            "quotations:quotation_item_attachments",
            kwargs={"pk": q.pk, "item_pk": h_child.pk},
        )

        # 1. 明細行への添付は拒否される
        self.client.force_login(self.sales_a)
        self.client.post(
            upload_url,
            {
                "quotation_item_id": str(d1.pk),
                "files": SimpleUploadedFile("ng.txt", b"ng"),
                "next": h1_att_url,
            },
        )
        self.assertEqual(Attachment.objects.filter(quotation_item=d1).count(), 0)

        # 2. 見出し行 h1 と子見出し h_child に添付
        self.client.post(
            upload_url,
            {
                "quotation_item_id": str(h1.pk),
                "files": SimpleUploadedFile("quote_sub1.pdf", b"%PDF-1"),
                "next": h1_att_url,
            },
        )
        self.client.post(
            upload_url,
            {
                "quotation_item_id": str(h_child.pk),
                "files": SimpleUploadedFile("quote_sub2.pdf", b"%PDF-2"),
                "next": h_child_att_url,
            },
        )
        att1 = Attachment.objects.get(quotation_item=h1)
        att2 = Attachment.objects.get(quotation_item=h_child)
        att1_name = att1.file.name
        att2_name = att2.file.name
        att1_storage = att1.file.storage
        self.assertTrue(att1_storage.exists(att1_name))
        self.assertTrue(att1_storage.exists(att2_name))

        # 3. 閲覧のみユーザーは一覧・ダウンロードでき、追加・削除は拒否
        self.client.force_login(self.viewer_u)
        res_v = self.client.get(h1_att_url)
        self.assertEqual(res_v.status_code, 200)
        self.assertContains(res_v, "quote_sub1.pdf")
        self.assertNotContains(res_v, "ファイルを添付（見出し行のみ）")
        dl_res = self.client.get(
            reverse("attachments:attachment_download", kwargs={"pk": att1.pk})
        )
        self.assertEqual(dl_res.status_code, 200)
        dl_res.close()

        self.assertEqual(
            self.client.post(
                upload_url,
                {
                    "quotation_item_id": str(h1.pk),
                    "files": SimpleUploadedFile("ng2.pdf", b"x"),
                },
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("attachments:attachment_delete", kwargs={"pk": att1.pk})
            ).status_code,
            403,
        )

        # 4. 改訂・コピーで添付は複製されない
        finalize_quotation(q, self.sales_a)
        rev = revise_quotation(q, self.sales_a)
        copied = copy_quotation(q, self.sales_a, target_deal=self.deal_a)
        self.assertEqual(
            Attachment.objects.filter(quotation_item__quotation=rev).count(), 0
        )
        self.assertEqual(
            Attachment.objects.filter(quotation_item__quotation=copied).count(), 0
        )

        # 5. 下書きの見出し（添付付き）を行削除すると子孫添付も DB＋実ファイル（on_commit）が消える
        q2 = self._create_draft(title="添付実体削除テスト")
        h_del = add_quotation_item(q2, self.sales_a, item_type=DocumentItemType.HEADING, name="親見出し")
        h_sub = add_quotation_item(
            q2, self.sales_a, parent=h_del, item_type=DocumentItemType.HEADING, name="子見出し"
        )
        self.client.force_login(self.sales_a)
        self.client.post(
            upload_url,
            {
                "quotation_item_id": str(h_del.pk),
                "files": SimpleUploadedFile("p.txt", b"parent"),
            },
        )
        self.client.post(
            upload_url,
            {
                "quotation_item_id": str(h_sub.pk),
                "files": SimpleUploadedFile("c.txt", b"child"),
            },
        )
        p_att = Attachment.objects.get(quotation_item=h_del)
        c_att = Attachment.objects.get(quotation_item=h_sub)
        p_name, c_name = p_att.file.name, c_att.file.name
        storage = p_att.file.storage
        self.assertTrue(storage.exists(p_name))
        self.assertTrue(storage.exists(c_name))

        del_url = reverse(
            "quotations:quotation_item_delete",
            kwargs={"pk": q2.pk, "item_pk": h_del.pk},
        )
        self.assertContains(self.client.get(del_url), "添付 2 件も削除されます")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(del_url)
        self.assertFalse(Attachment.objects.filter(pk__in=[p_att.pk, c_att.pk]).exists())
        self.assertFalse(storage.exists(p_name))
        self.assertFalse(storage.exists(c_name))

        # 6. 見出し→メモへの種別変更時も DB＋実ファイル（on_commit）が消える
        h_ct = add_quotation_item(q2, self.sales_a, item_type=DocumentItemType.HEADING, name="種別変更見出し")
        self.client.post(
            upload_url,
            {
                "quotation_item_id": str(h_ct.pk),
                "files": SimpleUploadedFile("ct.txt", b"ct"),
            },
        )
        ct_att = Attachment.objects.get(quotation_item=h_ct)
        ct_name = ct_att.file.name
        self.assertTrue(storage.exists(ct_name))
        ct_url = reverse(
            "quotations:quotation_item_change_type",
            kwargs={"pk": q2.pk, "item_pk": h_ct.pk},
        )
        self.assertContains(
            self.client.get(ct_url, {"item_type": DocumentItemType.NOTE}),
            "添付 1 件も削除されます",
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                ct_url,
                {"item_type": DocumentItemType.NOTE, "name": "メモ化済み", "note": ""},
            )
        self.assertFalse(Attachment.objects.filter(pk=ct_att.pk).exists())
        self.assertFalse(storage.exists(ct_name))

    def test_child_row_addition_and_subsequent_edit_preserves_parent_and_heading_subtotal(self):
        """「子として追加」「この下に追加」および後続編集で parent が失われず見出し小計・合計に反映されること。"""
        self.client.force_login(self.sales_a)
        q = self._create_draft(title="子行親保持テスト")
        heading = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.HEADING,
            name="大項目1",
        )
        add_url = reverse("quotations:quotation_item_add", kwargs={"pk": q.pk})

        # 1. 見出し配下に子行を追加
        res_add = self._post_json(
            add_url,
            {
                "item_type": "detail",
                "name": "子明細A",
                "quantity": "1",
                "unit": "式",
                "unit_price": "5000",
                "tax_category": str(self.tax10.pk),
                "add_child_id": str(heading.pk),
                "parent": str(heading.pk),
                "edited_field": "name",
            },
        )
        self.assertEqual(res_add.status_code, 200)
        body_add = res_add.json()
        self.assertTrue(body_add["ok"])
        child_id = body_add["row"]["id"]
        self.assertEqual(body_add["row"]["parent_id"], str(heading.pk))
        self.assertEqual(body_add["heading_subtotals"][str(heading.pk)], "¥5,000")

        # 2a. 直後の自動保存（parent キーが欠落したリクエストでもサーバーが既存 parent を維持）
        edit_url = body_add["row"]["edit_url"]
        res_edit_omit = self._post_json(
            edit_url,
            {
                "item_type": "detail",
                "name": "子明細A",
                "quantity": "2",
                "unit": "台",
                "unit_price": "5000",
                "tax_category": str(self.tax10.pk),
                "edited_field": "quantity",
            },
        )
        self.assertEqual(res_edit_omit.status_code, 200)
        body_edit1 = res_edit_omit.json()
        self.assertTrue(body_edit1["ok"])
        self.assertFalse(body_edit1["reload"])
        self.assertEqual(body_edit1["row"]["parent_id"], str(heading.pk))
        self.assertEqual(body_edit1["heading_subtotals"][str(heading.pk)], "¥10,000")
        self.assertEqual(body_edit1["totals"]["subtotal_display"], "¥10,000")

        child = QuotationItem.objects.get(pk=child_id)
        self.assertEqual(child.parent_id, heading.pk)

        # 2b. 画面JSが保持した parent を含めて再保存しても parent と小計が維持される
        res_edit_with_parent = self._post_json(
            edit_url,
            {
                "item_type": "detail",
                "name": "子明細A改",
                "quantity": "2",
                "unit": "台",
                "unit_price": "6000",
                "tax_category": str(self.tax10.pk),
                "parent": str(heading.pk),
                "edited_field": "unit_price",
            },
        )
        self.assertEqual(res_edit_with_parent.status_code, 200)
        body_edit2 = res_edit_with_parent.json()
        self.assertTrue(body_edit2["ok"])
        self.assertFalse(body_edit2["reload"])
        self.assertEqual(body_edit2["row"]["parent_id"], str(heading.pk))
        self.assertEqual(body_edit2["heading_subtotals"][str(heading.pk)], "¥12,000")

        # 3. 子行の「この下に追加」(add_after_id) でも同じ親を引き継ぐ
        res_sibling = self._post_json(
            add_url,
            {
                "item_type": "detail",
                "name": "子明細B",
                "quantity": "1",
                "unit": "式",
                "unit_price": "3000",
                "tax_category": str(self.tax10.pk),
                "add_after_id": child_id,
                "parent": str(heading.pk),
                "edited_field": "name",
            },
        )
        self.assertEqual(res_sibling.status_code, 200)
        body_sib = res_sibling.json()
        self.assertEqual(body_sib["row"]["parent_id"], str(heading.pk))
        self.assertEqual(body_sib["heading_subtotals"][str(heading.pk)], "¥15,000")

        # 4. 明細編集画面に data-parent-id / data-indent-px / 直列保存キューの JS が含まれる
        res_html = self.client.get(reverse("quotations:quotation_items", kwargs={"pk": q.pk}))
        self.assertContains(res_html, f'data-parent-id="{heading.pk}"')
        self.assertContains(res_html, 'data-indent-px="20"')
        self.assertContains(res_html, "saveQueue")
        self.assertContains(res_html, "syncRowIdentity")
        self.assertContains(res_html, "findSubtreeLastRow")

    def test_negative_currency_display_across_screens(self):
        """負の金額が「¥-1,000」ではなく「-¥1,000」形式で全画面・共通関数に表示されること。"""
        self.assertEqual(format_currency_amount(Decimal("-1000"), "JPY"), "-¥1,000")
        self.assertEqual(format_currency_amount(Decimal("0"), "JPY"), "¥0")
        self.assertEqual(format_currency_amount(Decimal("-12.5"), "USD"), "-$12.50")

        self.client.force_login(self.sales_a)
        q = self._create_draft(title="マイナス表記確認見積")
        h = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.HEADING,
            name="見出しマイナス確認",
        )
        add_quotation_item(
            q,
            self.sales_a,
            parent=h,
            item_type=DocumentItemType.DETAIL,
            name="逆ざや商品",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("3000"),
        )
        add_quotation_item(
            q,
            self.sales_a,
            parent=h,
            item_type=DocumentItemType.DISCOUNT,
            name="大幅値引き",
            amount=Decimal("-5000"),
            tax_category=self.tax10,
        )

        # 1. 明細編集画面（行金額・見出し小計・粗利・下部バー合計・税率内訳）
        res_items = self.client.get(reverse("quotations:quotation_items", kwargs={"pk": q.pk}))
        self.assertEqual(res_items.status_code, 200)
        self.assertContains(res_items, "-¥5,000")
        self.assertContains(res_items, "-¥4,000")
        self.assertContains(res_items, "-¥400")
        self.assertContains(res_items, "-¥4,400")
        self.assertContains(res_items, "-¥7,000")
        self.assertNotContains(res_items, "¥-")

        # 2. 見積詳細画面
        res_detail = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": q.pk}))
        self.assertEqual(res_detail.status_code, 200)
        self.assertContains(res_detail, "-¥5,000")
        self.assertContains(res_detail, "-¥4,000")
        self.assertContains(res_detail, "-¥7,000")
        self.assertNotContains(res_detail, "¥-")

        # 3. 確定可能見積（全体課税額は正、値引きと粗利が負）での詳細・一覧画面確認
        q_pos = self._create_draft(title="確定マイナス値引き見積")
        add_quotation_item(
            q_pos,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="通常品目",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("12000"),
        )
        add_quotation_item(
            q_pos,
            self.sales_a,
            item_type=DocumentItemType.DISCOUNT,
            name="値引き",
            amount=Decimal("-1000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_pos, self.sales_a)
        res_pos_detail = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_pos.pk})
        )
        self.assertEqual(res_pos_detail.status_code, 200)
        self.assertContains(res_pos_detail, "-¥1,000")
        self.assertContains(res_pos_detail, "-¥3,000")
        self.assertNotContains(res_pos_detail, "¥-")

        res_list = self.client.get(
            reverse("quotations:quotation_list"), {"q": "確定マイナス値引き見積"}
        )
        self.assertEqual(res_list.status_code, 200)
        self.assertContains(res_list, "¥9,900")
        self.assertNotContains(res_list, "¥-")

    def test_lose_quotation_requires_non_blank_reason_on_view_and_service(self):
        """失注操作で失注理由が空または空白のみの場合、サーバー側で必ずエラーとなり状態遷移しないこと。"""
        self.client.force_login(self.sales_a)
        q = self._create_draft(title="失注必須確認見積")
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="提案品目",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q, self.sales_a)
        mark_quotation_submitted(q, self.sales_a)

        lose_url = reverse("quotations:quotation_lose", kwargs={"pk": q.pk})

        for blank_reason in ["", "   \u3000  "]:
            res = self.client.post(lose_url, {"lost_reason": blank_reason})
            self.assertEqual(res.status_code, 200)
            self.assertContains(res, "失注理由は必須です。")
            q.refresh_from_db()
            self.assertEqual(q.status, QuotationStatus.SUBMITTED)

        with self.assertRaises(ValidationError) as cm:
            lose_quotation(q, self.sales_a, lost_reason="   ")
        self.assertIn("失注理由は必須です。", str(cm.exception))
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)
