"""請求書の案件付け替え・紐づけ・権限・ウィザード・画面・明細編集のスモークテスト（Step 6a）。"""

from datetime import date
from decimal import Decimal
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from companies.models import Company
from deals.models import Deal, Stage
from quotations.models import (
    BankAccount,
    BankAccountType,
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Item,
    OrderChannel,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import (
    can_edit_invoice,
    can_finalize_invoice,
    can_view_invoice,
    visible_invoices_for,
)
from quotations.services import (
    add_invoice_item,
    add_quotation_item,
    create_invoice,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    link_invoice_to_deal,
    reassign_invoice_deal,
    register_internal_quotation_order,
)

User = get_user_model()


class InvoiceDealPermissionsAndViewsTests(TestCase):
    """請求書の案件操作・権限（§13.1）・全画面スモークテスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.sales_a = User.objects.create_user(
            username="inv_view_sales_a", password="pw", role=cls.sales_role
        )
        cls.sales_a.groups.add(*cls.sales_role.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="inv_view_sales_b", password="pw", role=cls.sales_role
        )
        cls.sales_b.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="inv_view_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_u.groups.add(*cls.viewer_role.default_groups.all())

        cls.doc_admin = User.objects.create_user(
            username="inv_view_doc_admin", password="pw"
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(organization="請求画面テスト株式会社")
        cls.deal_a = Deal.objects.create(
            name="請求画面案件A",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.WON,
        )
        cls.deal_b = Deal.objects.create(
            name="請求画面案件B",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
        )
        cls.deal_other = Deal.objects.create(
            name="他者案件",
            company=cls.company,
            owner=cls.sales_b,
            stage=Stage.WON,
        )
        cls.deal_archived = Deal.objects.create(
            name="アーカイブ案件",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.WON,
            is_archived=True,
        )

        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.bank = BankAccount.objects.create(
            bank_name="三菱UFJ銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="7654321",
            account_holder="カ）フリーグループ",
            is_default=True,
            is_active=True,
        )

    def _make_won_quotation(self, deal=None):
        q = create_quotation(
            self.sales_a,
            title="受注見積書",
            deal=deal,
            company=self.company,
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="開発費",
            quantity=Decimal("1"),
            unit_price=Decimal("100000"),
            cost_unit_price=Decimal("40000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_a)
        register_internal_quotation_order(
            q, self.sales_a, order_channel=OrderChannel.FAX
        )
        q.refresh_from_db()
        return q

    def test_permissions_and_deal_less_visibility(self):
        """§13.1 請求書の閲覧・編集・確定権限および案件なしの閲覧範囲を確認。"""
        inv_no_deal = create_invoice(
            self.sales_a,
            title="案件なし請求書",
            company=self.company,
            due_on=date(2027, 1, 31),
        )
        self.assertTrue(can_view_invoice(self.sales_a, inv_no_deal))
        self.assertTrue(can_edit_invoice(self.sales_a, inv_no_deal))
        self.assertTrue(can_finalize_invoice(self.sales_a, inv_no_deal))
        self.assertTrue(can_view_invoice(self.doc_admin, inv_no_deal))
        self.assertTrue(can_edit_invoice(self.doc_admin, inv_no_deal))
        self.assertTrue(can_finalize_invoice(self.doc_admin, inv_no_deal))

        # 他者（sales_b）や閲覧専用は案件なし請求を見られない
        self.assertFalse(can_view_invoice(self.sales_b, inv_no_deal))
        self.assertFalse(can_edit_invoice(self.sales_b, inv_no_deal))
        self.assertFalse(can_view_invoice(self.viewer_u, inv_no_deal))

        # 案件あり請求：案件オーナー閲覧可、権限なしの他社・閲覧者は不可、帳票管理者は案件を見られなくても可
        inv_deal = create_invoice(
            self.sales_a,
            title="案件あり請求書",
            company=self.company,
            deal=self.deal_a,
            due_on=date(2027, 1, 31),
        )
        self.assertTrue(can_view_invoice(self.sales_a, inv_deal))
        self.assertTrue(can_finalize_invoice(self.sales_a, inv_deal))
        self.assertFalse(can_finalize_invoice(self.viewer_u, inv_deal))
        self.assertTrue(can_view_invoice(self.doc_admin, inv_deal))
        self.assertTrue(can_finalize_invoice(self.doc_admin, inv_deal))
        self.assertIn(inv_deal, visible_invoices_for(self.doc_admin))
        self.assertNotIn(inv_no_deal, visible_invoices_for(self.sales_b))

    def test_reassign_and_link_invoice_deal_rules(self):
        """案件の付け替え・案件なしにする・案件紐づけ（全状態・アーカイブ拒否・警告）を確認。"""
        inv = create_invoice(
            self.sales_a,
            title="案件移動テスト",
            company=self.company,
            deal=self.deal_a,
            due_on=date(2027, 1, 31),
        )
        # 付け替え（会社・担当者は変わらない）
        inv = reassign_invoice_deal(inv, self.sales_a, new_deal=self.deal_b)
        self.assertEqual(inv.deal, self.deal_b)
        self.assertEqual(inv.company, self.company)

        # アーカイブ案件には付け替え不可
        with self.assertRaises(ValidationError):
            reassign_invoice_deal(inv, self.sales_a, new_deal=self.deal_archived)

        # 案件なしにする
        inv = reassign_invoice_deal(inv, self.sales_a, new_deal=None)
        self.assertIsNone(inv.deal)

        # 確定後でも紐づけ可（受注・失注済み案件なら警告フラグ）
        add_invoice_item(
            inv,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="A",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        inv = finalize_invoice(inv, self.sales_a)
        res = link_invoice_to_deal(inv, self.sales_a, deal=self.deal_a)
        self.assertEqual(res.invoice.deal, self.deal_a)
        self.assertTrue(res.deal_closed_warning)

        # 編集権限のない他者の案件へは付け替え不可（一般ユーザー）
        inv_other = create_invoice(
            self.sales_a,
            title="権限制限",
            company=self.company,
            deal=self.deal_a,
            due_on=date(2027, 1, 31),
        )
        with self.assertRaises(PermissionDenied):
            reassign_invoice_deal(inv_other, self.sales_a, new_deal=self.deal_other)

    def test_wizard_from_won_quotation_and_entries_smoke(self):
        """見積詳細「請求書を作成」・案件詳細「請求書を作成」・一覧・ウィザード・明細編集画面・状態遷移画面のスモーク。"""
        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.sales_a)

        # 1) 受注した見積の詳細に「請求書を作成」が出る
        resp_qd = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": won_q.pk})
        )
        self.assertEqual(resp_qd.status_code, 200)
        self.assertContains(resp_qd, "請求書を作成")

        # 2) 案件詳細にも「請求書を作成」が出る（請求区画は 6b のため未追加）
        resp_deal = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        )
        self.assertEqual(resp_deal.status_code, 200)
        self.assertContains(resp_deal, "請求書を作成")

        # 3) 受注見積からウィザードへ進む（Step1 -> Step2 -> 作成）
        step1_url = reverse("quotations:invoice_create")
        resp_s1 = self.client.get(step1_url, {"quotation_id": str(won_q.pk)})
        self.assertEqual(resp_s1.status_code, 200)
        self.assertContains(resp_s1, won_q.display_number)

        resp_s1_post = self.client.post(
            step1_url,
            {
                "mode": "quotation",
                "quotation_choice": str(won_q.pk),
                "copy_mode": "summarize_headings",
                "wizard_action": "next",
            },
        )
        self.assertRedirects(resp_s1_post, reverse("quotations:invoice_create_step2"))

        resp_s2 = self.client.get(reverse("quotations:invoice_create_step2"))
        self.assertEqual(resp_s2.status_code, 200)
        self.assertContains(resp_s2, "受注見積の合計")

        resp_s2_post = self.client.post(
            reverse("quotations:invoice_create_step2"),
            {
                "title": "第1回請求書",
                "issued_on": "2026-12-13",
                "transaction_on": "2026-12-10",
                "due_on": "2027-01-31",
                "bank_account": str(self.bank.pk),
                "currency": "JPY",
                "note": "お振込みをお願いします。",
                "memo": "社内メモテスト",
                "wizard_action": "create",
            },
        )
        self.assertEqual(resp_s2_post.status_code, 302)
        inv = Invoice.objects.get(title="第1回請求書")

        # 4) 請求書一覧・詳細に原価項目が出ないこと
        resp_list = self.client.get(reverse("quotations:invoice_list"))
        self.assertEqual(resp_list.status_code, 200)
        self.assertContains(resp_list, inv.number)

        resp_det = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertEqual(resp_det.status_code, 200)
        self.assertNotContains(resp_det, "仕入れ単価")
        self.assertNotContains(resp_det, "粗利率")

        # 5) 請求明細編集画面（見積画面を流用・原価ツール/列が出ない + JSON行追加）
        items_url = reverse("quotations:invoice_items", kwargs={"pk": inv.pk})
        resp_items = self.client.get(items_url)
        self.assertEqual(resp_items.status_code, 200)
        self.assertNotContains(resp_items, "仕入れ単価")
        self.assertNotContains(resp_items, "諸経費計算")
        self.assertNotContains(resp_items, "粗利率を一括変更")

        add_json_resp = self.client.post(
            reverse("quotations:invoice_item_add", kwargs={"pk": inv.pk}),
            data=json.dumps(
                {
                    "item_type": "detail",
                    "name": "追加手数料",
                    "quantity": "1",
                    "unit": "式",
                    "unit_price": "5000",
                    "tax_category": str(self.tax10.pk),
                }
            ),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(add_json_resp.status_code, 200)
        self.assertTrue(add_json_resp.json()["ok"])

        # 品目検索（invoice_id）＆品目から追加
        item_master = Item.objects.create(
            name="設定代行",
            currency="JPY",
            standard_unit_price=Decimal("8000"),
            default_tax_category=self.tax10,
        )
        resp_item_search = self.client.get(
            reverse("quotations:item_search"), {"invoice_id": str(inv.pk)}
        )
        self.assertEqual(resp_item_search.status_code, 200)
        self.assertContains(resp_item_search, "この品目を追加")
        resp_pick = self.client.post(
            reverse("quotations:invoice_item_pick", kwargs={"pk": inv.pk}),
            {"catalog_item_id": str(item_master.pk)},
        )
        self.assertEqual(resp_pick.status_code, 302)
        self.assertTrue(inv.items.filter(item=item_master).exists())

        # 6) 確定・確定取り消し・再確定・入金・訂正再発行のスモーク
        resp_fin = self.client.post(
            reverse("quotations:invoice_finalize", kwargs={"pk": inv.pk})
        )
        self.assertEqual(resp_fin.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)

        resp_unfin = self.client.post(
            reverse("quotations:invoice_unfinalize", kwargs={"pk": inv.pk})
        )
        self.assertEqual(resp_unfin.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.DRAFT)

        # ヘッダ編集も通過確認
        resp_edit = self.client.post(
            reverse("quotations:invoice_edit", kwargs={"pk": inv.pk}),
            {
                "company": str(self.company.pk),
                "person": "",
                "title": "第1回請求書（更新）",
                "issued_on": "2026-12-13",
                "transaction_on": "2026-12-10",
                "due_on": "2027-01-31",
                "bank_account": str(self.bank.pk),
                "note": "変更後備考",
                "memo": "",
            },
        )
        self.assertEqual(resp_edit.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.title, "第1回請求書（更新）")

        # 再確定 → 発行済状態へ進めて入金・訂正再発行テスト
        inv = finalize_invoice(inv, self.sales_a)
        Invoice.objects.filter(pk=inv.pk).update(
            status=InvoiceStatus.ISSUED, issued_at=timezone.now()
        )
        resp_paid = self.client.post(
            reverse("quotations:invoice_mark_paid", kwargs={"pk": inv.pk}),
            {"paid_on": "2026-12-25"},
        )
        self.assertEqual(resp_paid.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.PAID)

        resp_cpay = self.client.post(
            reverse("quotations:invoice_cancel_payment", kwargs={"pk": inv.pk})
        )
        self.assertEqual(resp_cpay.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)

        resp_reissue = self.client.post(
            reverse("quotations:invoice_reissue", kwargs={"pk": inv.pk}),
            {"cancel_reason": "金額訂正"},
        )
        self.assertEqual(resp_reissue.status_code, 302)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.CANCELLED)
        self.assertEqual(inv.cancel_reason, "金額訂正")

        # 取消済み請求書の詳細には訂正後の請求書へのリンクが出る
        resp_old_detail = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertEqual(resp_old_detail.status_code, 200)
        reissued = inv.corrections.first()
        self.assertIsNotNone(reissued)
        self.assertContains(resp_old_detail, reissued.number)

    def test_viewer_cannot_see_edit_buttons_or_call_mutation_views(self):
        """閲覧のみのユーザーには操作ボタンが出ず、編集・状態遷移POSTは403で拒否される。"""
        inv = create_invoice(
            self.sales_a,
            title="権限制御テスト",
            company=self.company,
            due_on=date(2027, 1, 31),
        )
        # 閲覧者に案件を見られるようにする代わりに請求の編集権限なし確認（sales_bに閲覧権限だけ、またはviewerを追加）
        from deals.models import DealUser

        inv_with_deal = create_invoice(
            self.sales_a,
            title="閲覧専用テスト",
            company=self.company,
            deal=self.deal_a,
            due_on=date(2027, 1, 31),
        )
        DealUser.objects.create(deal=self.deal_a, user=self.viewer_u, can_edit=False)

        self.client.force_login(self.viewer_u)
        resp = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv_with_deal.pk})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "ヘッダ編集")
        self.assertNotContains(resp, "明細を編集")
        self.assertNotContains(resp, ">確定<")

        # POST 拒否
        self.assertEqual(
            self.client.post(
                reverse("quotations:invoice_finalize", kwargs={"pk": inv_with_deal.pk})
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse("quotations:invoice_create")).status_code,
            403,
        )
        # 案件なしの inv には 403
        self.assertEqual(
            self.client.get(
                reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
            ).status_code,
            403,
        )

    def test_document_admin_can_create_invoice_from_won_quotation_without_deal_view(self):
        """案件を見られない帳票管理者でも受注見積の詳細から請求書を作成でき、案件リンクが出ないこと。"""
        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.doc_admin)

        resp_qd = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": won_q.pk})
        )
        self.assertEqual(resp_qd.status_code, 200)
        self.assertContains(resp_qd, "請求書を作成")

        # 作成ウィザード経由で請求書作成し、詳細でも案件名は出るが案件詳細へのリンクは付かないこと
        self.client.get(reverse("quotations:invoice_create"), {"quotation_id": str(won_q.pk)})
        self.client.post(
            reverse("quotations:invoice_create"),
            {
                "mode": "quotation",
                "quotation_choice": str(won_q.pk),
                "copy_mode": "all",
                "wizard_action": "next",
            },
        )
        resp_create = self.client.post(
            reverse("quotations:invoice_create_step2"),
            {
                "title": "経理作成請求",
                "issued_on": "2026-12-13",
                "transaction_on": "2026-12-10",
                "due_on": "2027-01-31",
                "bank_account": str(self.bank.pk),
                "currency": "JPY",
                "wizard_action": "create",
            },
        )
        self.assertEqual(resp_create.status_code, 302)
        inv = Invoice.objects.get(title="経理作成請求")
        resp_det = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertEqual(resp_det.status_code, 200)
        self.assertContains(resp_det, self.deal_a.name)
        deal_url = reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        self.assertNotContains(resp_det, deal_url)
