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
from contacts.models import Contact
from deals.models import Deal, Stage
from persons.models import Person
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
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_quotation_list,
    create_test_deal,
    create_test_person,
    get_or_create_test_quotation_list,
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
            username="inv_view_doc_admin", password="pw", role=cls.viewer_role
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(organization="請求画面テスト株式会社")
        cls.deal_a = create_test_deal(
            name="請求画面案件A",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.WON,
        )
        cls.deal_b = create_test_deal(
            name="請求画面案件B",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
        )
        cls.deal_other = create_test_deal(
            name="他者案件",
            company=cls.company,
            owner=cls.sales_b,
            stage=Stage.WON,
            deal_list=create_restricted_deal_list(cls.sales_b),
        )
        cls.deal_archived = create_test_deal(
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
            quotation_list=create_restricted_quotation_list(self.sales_a),
            due_on=date(2027, 1, 31),
        )
        self.assertTrue(can_view_invoice(self.sales_a, inv_no_deal))
        self.assertTrue(can_edit_invoice(self.sales_a, inv_no_deal))
        self.assertTrue(can_finalize_invoice(self.sales_a, inv_no_deal))
        self.assertFalse(can_view_invoice(self.doc_admin, inv_no_deal))
        self.assertFalse(can_edit_invoice(self.doc_admin, inv_no_deal))
        self.assertFalse(can_finalize_invoice(self.doc_admin, inv_no_deal))

        # 他者（sales_b）や閲覧専用は案件なし請求を見られない
        self.assertFalse(can_view_invoice(self.sales_b, inv_no_deal))
        self.assertFalse(can_edit_invoice(self.sales_b, inv_no_deal))
        self.assertFalse(can_view_invoice(self.viewer_u, inv_no_deal))

        # 案件あり請求：案件オーナー閲覧可、権限なしの他社・閲覧者・ACLなし帳票管理者は不可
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
        self.assertFalse(can_view_invoice(self.doc_admin, inv_deal))
        self.assertFalse(can_finalize_invoice(self.doc_admin, inv_deal))
        self.assertNotIn(inv_deal, visible_invoices_for(self.doc_admin))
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
        inv = reassign_invoice_deal(
            inv,
            self.sales_a,
            new_deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_a),
        )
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
        """見積詳細「同じ内容で請求書を作成」・案件詳細「新規請求書」・一覧・ウィザード・明細編集画面・状態遷移画面のスモーク。"""
        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.sales_a)

        # 1) 受注した見積の詳細に「同じ内容で請求書を作成」が出る
        resp_qd = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": won_q.pk})
        )
        self.assertEqual(resp_qd.status_code, 200)
        self.assertContains(resp_qd, "同じ内容で請求書を作成")

        # 2) 案件詳細：請求書タイトルバーの「新規請求書」（app-btn--sm）と、受注見積の行メニュー（⋮）「同じ内容で請求書を作成」が出ること
        resp_deal = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        )
        self.assertEqual(resp_deal.status_code, 200)
        self.assertContains(resp_deal, "新規請求書")
        self.assertContains(resp_deal, "同じ内容で請求書を作成")
        self.assertContains(
            resp_deal,
            reverse("quotations:invoice_create") + f"?quotation_id={won_q.pk}",
        )

        # 3) 受注見積からウィザードへ進む（1画面目を飛ばして Step2 へ直行、Step1表示時の比較見出しも確認）
        step1_url = reverse("quotations:invoice_create")
        resp_s1 = self.client.get(step1_url, {"quotation_id": str(won_q.pk)})
        self.assertRedirects(resp_s1, reverse("quotations:invoice_create_step2"))

        resp_s1_back = self.client.get(step1_url, {"keep": "1"})
        self.assertEqual(resp_s1_back.status_code, 200)
        self.assertContains(resp_s1_back, "受注見積合計（税抜）")
        self.assertNotContains(resp_s1_back, "失注・取消除く")

        resp_s2 = self.client.get(reverse("quotations:invoice_create_step2"))
        self.assertEqual(resp_s2.status_code, 200)
        self.assertContains(resp_s2, "受注見積合計（税抜）")
        self.assertContains(resp_s2, 'name="copy_mode"')

        resp_s2_post = self.client.post(
            reverse("quotations:invoice_create_step2"),
            {
                "copy_mode": "summarize_headings",
                "title": "第1回請求書",
                "issued_on": "2026-12-13",
                "transaction_on": "2026-12-10",
                "due_on": "2027-01-31",
                "bank_accounts": [str(self.bank.pk)],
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
        self.assertNotContains(resp_items, 'data-fw-target="margin"')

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
                "bank_accounts": [str(self.bank.pk)],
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
            quotation_list=create_restricted_quotation_list(self.sales_a),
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
        self.assertNotContains(
            resp, reverse("quotations:invoice_finalize", kwargs={"pk": inv_with_deal.pk})
        )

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

    def test_document_admin_cannot_bypass_and_list_editor_without_deal_view_can_create_invoice(self):
        """4-2：ACLなし帳票管理者は請求書を作成不可。見積リスト編集者は案件を見られなくても作成可・案件リンクなし。"""
        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.doc_admin)
        self.assertEqual(
            self.client.get(
                reverse("quotations:quotation_detail", kwargs={"pk": won_q.pk})
            ).status_code,
            403,
        )

        # 案件あり＋doc_admin 編集可の見積リストにした場合は作成でき、案件リンクが出ない
        won_q.quotation_list = create_restricted_quotation_list(self.doc_admin)
        won_q.save(update_fields=["quotation_list"])

        resp_qd = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": won_q.pk})
        )
        self.assertEqual(resp_qd.status_code, 200)
        self.assertContains(resp_qd, "同じ内容で請求書を作成")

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
                "quotation_list": str(won_q.quotation_list_id),
                "title": "経理作成請求",
                "issued_on": "2026-12-13",
                "transaction_on": "2026-12-10",
                "due_on": "2027-01-31",
                "bank_accounts": [str(self.bank.pk)],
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

    def test_invoice_list_draft_reference_total_default_filter_and_query_count(self):
        """請求書一覧：下書き参考額、初期対応中絞込、案件集計非混入、クエリ数定数を検証。"""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from quotations.services import (
            add_invoice_item,
            cancel_invoice,
            create_invoice,
            finalize_invoice,
            mark_invoice_issued,
            mark_invoice_paid,
            set_invoice_archived,
        )

        inv_draft = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="請求下書き額テスト",
        )
        add_invoice_item(
            inv_draft,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="請求品目A",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )

        inv_paid = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="入金済請求テスト",
        )
        add_invoice_item(
            inv_paid,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="請求品目B",
            quantity=Decimal("1"),
            unit_price=Decimal("40000"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv_paid, self.sales_a)
        mark_invoice_issued(inv_paid, self.sales_a)
        mark_invoice_paid(inv_paid, self.sales_a, paid_on=date(2026, 12, 15))

        inv_cancelled = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="取消請求テスト",
        )
        cancel_invoice(inv_cancelled, self.sales_a)

        inv_archived = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="アーカイブ請求テスト",
        )
        set_invoice_archived(inv_archived, self.sales_a, archived=True)

        self.client.force_login(self.sales_a)
        list_url = reverse("quotations:invoice_list")

        # 初期表示（アーカイブ以外すべて）：下書き・入金済・取消は表示され、手動アーカイブだけ除かれる（「参考」表示なし）
        res_default = self.client.get(list_url)
        self.assertEqual(res_default.status_code, 200)
        self.assertContains(res_default, inv_draft.number)
        self.assertNotContains(res_default, "参考")
        self.assertContains(res_default, "¥33,000")
        self.assertContains(res_default, "var(--app-muted")
        self.assertContains(res_default, inv_paid.number)
        self.assertContains(res_default, "¥44,000")
        self.assertContains(res_default, inv_cancelled.number)
        self.assertNotContains(res_default, inv_archived.number)

        # 「アーカイブ済みも含める（include_archived=1）」を選ぶとアーカイブ済みも出る
        res_with_arch = self.client.get(list_url, {"include_archived": "1"})
        self.assertContains(res_with_arch, inv_archived.number)

        # 案件詳細の請求合計には下書き（¥30,000）が含まれない（請求合計税抜 ¥40,000 のみ）
        res_deal = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        )
        self.assertContains(res_deal, "¥33,000")
        self.assertContains(res_deal, "¥40,000")
        self.assertNotContains(res_deal, "¥70,000")

        # 一覧のクエリ数が件数に比例して増えないこと
        with CaptureQueriesContext(connection) as ctx_few:
            self.client.get(list_url)
        for i in range(10):
            inv_extra = create_invoice(
                self.sales_a,
                deal=self.deal_a,
                company=self.company,
                bank_accounts=[self.bank],
                title=f"追加請求下書き{i}",
            )
            add_invoice_item(
                inv_extra,
                self.sales_a,
                item_type=DocumentItemType.DETAIL,
                name=f"請求品目{i}",
                quantity=Decimal("1"),
                unit_price=Decimal("1000"),
                tax_category=self.tax10,
            )
        with CaptureQueriesContext(connection) as ctx_many:
            self.client.get(list_url)
        self.assertEqual(len(ctx_few), len(ctx_many))

    def test_invoice_detail_basic_info_layout_and_bank_account_display(self):
        """請求書詳細の基本情報が3列×2行＋詳細折りたたみで表示され、振込先口座未設定が赤字表示になること。"""
        self.client.force_login(self.sales_a)

        person = create_test_person(status=Person.Status.ACTIVE)
        Contact.objects.create(
            person=person,
            company=self.company,
            last_name="請求",
            first_name="太郎",
        )

        # 振込先口座未設定の下書き請求書
        inv_no_bank = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=person,
            bank_accounts=[],
            title="基本情報レイアウト確認",
        )
        res_draft = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv_no_bank.pk})
        )
        self.assertEqual(res_draft.status_code, 200)
        html_draft = res_draft.content.decode("utf-8")

        # 状態は基本情報から外れ、見出し横に編集の鉛筆アイコンが出ること
        self.assertIn("bi-pencil-fill", html_draft)
        self.assertIn('title="基本情報を編集"', html_draft)
        self.assertIn("app-detail-grid", html_draft)
        self.assertIn("app-collapsible", html_draft)
        self.assertIn('<span style="color: #b91c1c; font-weight: 700;">未設定</span>', html_draft)
        # 宛先会社に担当者「様」が併記されること
        self.assertIn(f"{self.company.organization} {person} 様", html_draft)

        # 振込先口座を設定した状態では「銀行名 支店名 種別 口座番号」が出ること
        inv_with_bank = create_invoice(
            self.sales_a,
            deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_a),
            company=self.company,
            bank_accounts=[self.bank],
            title="口座あり請求",
        )
        res_with_bank = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv_with_bank.pk})
        )
        self.assertEqual(res_with_bank.status_code, 200)
        self.assertContains(res_with_bank, "案件なし")
        self.assertContains(
            res_with_bank,
            f"{self.bank.bank_name} {self.bank.branch_name} {self.bank.get_account_type_display()} {self.bank.account_number}",
        )
        self.assertNotContains(res_with_bank, "未設定")
        # 詳細折りたたみ内の項目も含まれること
        self.assertContains(res_with_bank, "取引日")
        self.assertContains(res_with_bank, "通貨")
        self.assertContains(res_with_bank, "端数処理")
        self.assertContains(res_with_bank, "備考（社外向け）")
        self.assertContains(res_with_bank, "社内メモ")
        self.assertContains(res_with_bank, "作成者・日時")
        self.assertContains(res_with_bank, "更新者・日時")

    def test_invoice_wizard_skip_and_search_flows(self):
        """入口に応じた1画面目スキップ・検索選択・コピー方法2画面目移動・非受注拒否を検証。"""
        self.client.force_login(self.sales_a)
        step1_url = reverse("quotations:invoice_create")
        step2_url = reverse("quotations:invoice_create_step2")

        # 1. 請求書一覧からの1画面目：見積ラジオボタン一覧は出ず、「受注見積を検索して選ぶ」が出ること
        won_q = self._make_won_quotation(deal=self.deal_a)
        res_from_list = self.client.get(step1_url)
        self.assertEqual(res_from_list.status_code, 200)
        self.assertContains(res_from_list, "受注見積を検索して選ぶ")
        self.assertNotContains(res_from_list, 'name="quotation_choice"')
        self.assertNotContains(res_from_list, 'name="copy_mode"')
        self.assertNotContains(res_from_list, "の見積・請求比較（参考）")

        # 2. 見積検索画面（status=won）：受注見積だけが出て、下書き見積は出ないこと
        draft_q = create_quotation(
            self.sales_a, deal=self.deal_a, company=self.company, title="下書き検索除外テスト"
        )
        search_res = self.client.get(
            reverse("quotations:search_quotations"),
            {"status": QuotationStatus.WON, "next": f"{step1_url}?keep=1", "param": "quotation_id"},
        )
        self.assertEqual(search_res.status_code, 200)
        self.assertContains(search_res, won_q.display_number)
        self.assertNotContains(search_res, draft_q.display_number)

        # 3. 受注でない見積（下書き）では作成できないこと
        res_draft_q = self.client.get(step1_url, {"quotation_id": str(draft_q.pk)})
        self.assertEqual(res_draft_q.status_code, 200)
        self.assertContains(res_draft_q, "請求書を作成できる受注済みの見積書が見つかりません。")

        # 4. 案件詳細から来た場合：受注見積が1件だけなら1画面目を飛ばして2画面目に進むこと
        res_deal_one = self.client.get(step1_url, {"deal_id": str(self.deal_a.pk)})
        self.assertRedirects(res_deal_one, step2_url)
        res_s2 = self.client.get(step2_url)
        self.assertEqual(res_s2.status_code, 200)
        self.assertNotContains(res_s2, "戻る（1. 作成元・宛先へ）")
        self.assertContains(res_s2, 'name="copy_mode"')

        # 5. 案件の受注見積が2件以上なら1画面目に留まり、検索リンクに deal_id が付くこと
        self._make_won_quotation(deal=self.deal_a)
        res_deal_two = self.client.get(step1_url, {"deal_id": str(self.deal_a.pk)})
        self.assertEqual(res_deal_two.status_code, 200)
        self.assertContains(res_deal_two, f"deal_id={self.deal_a.pk}")
        self.assertContains(res_deal_two, "の見積・請求比較（参考）")

    def test_deal_detail_and_quotation_list_row_menu_invoice_entry(self):
        """案件詳細の見積表・見積一覧の⋮メニューから受注見積でのみ請求書作成でき、非受注・権限なしでは出ないこと。"""
        won_q = self._make_won_quotation(deal=self.deal_a)
        draft_q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            title="下書き見積（メニュー確認用）",
        )
        won_link = reverse("quotations:invoice_create") + f"?quotation_id={won_q.pk}"
        draft_link = reverse("quotations:invoice_create") + f"?quotation_id={draft_q.pk}"

        # sales_a: 請求書タイトルバーに「新規請求書」、見積行メニューに「同じ内容で見積書を作成」、受注見積のみ「同じ内容で請求書を作成」が出る
        self.client.force_login(self.sales_a)
        res_deal = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        )
        self.assertEqual(res_deal.status_code, 200)
        self.assertContains(res_deal, "新規請求書")
        self.assertContains(
            res_deal,
            reverse("quotations:invoice_create") + f"?deal_id={self.deal_a.pk}",
        )
        self.assertContains(res_deal, "qt-row-menu")
        self.assertContains(res_deal, "同じ内容で見積書を作成")
        self.assertContains(
            res_deal,
            reverse("quotations:quotation_copy", kwargs={"pk": won_q.pk}),
        )
        self.assertContains(res_deal, "同じ内容で請求書を作成")
        self.assertContains(res_deal, won_link)
        self.assertNotContains(res_deal, draft_link)

        res_list = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(res_list.status_code, 200)
        self.assertContains(res_list, "qt-row-menu")
        self.assertContains(res_list, "同じ内容で見積書を作成")
        self.assertContains(res_list, "同じ内容で請求書を作成")
        self.assertContains(res_list, won_link)
        self.assertNotContains(res_list, draft_link)

        # viewer_u: 案件閲覧は可だが作成権限がないため「新規請求書」「同じ内容で見積書を作成」「同じ内容で請求書を作成」は出ない
        from deals.models import DealUser

        DealUser.objects.get_or_create(
            deal=self.deal_a, user=self.viewer_u, defaults={"can_edit": False}
        )
        self.client.force_login(self.viewer_u)
        res_deal_viewer = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        )
        self.assertEqual(res_deal_viewer.status_code, 200)
        self.assertNotContains(res_deal_viewer, "新規請求書")
        self.assertNotContains(res_deal_viewer, "同じ内容で見積書を作成")
        self.assertNotContains(res_deal_viewer, "同じ内容で請求書を作成")
        self.assertContains(res_deal_viewer, "詳細を見る")

        res_list_viewer = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(res_list_viewer.status_code, 200)
        self.assertNotContains(res_list_viewer, "同じ内容で見積書を作成")
        self.assertNotContains(res_list_viewer, "同じ内容で請求書を作成")
        self.assertContains(res_list_viewer, "詳細を見る")

    def test_invoice_create_and_edit_with_blank_due_on(self):
        """支払期限（due_on）を未入力のままウィザード作成・ヘッダ編集・一覧/詳細表示できること。"""
        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.sales_a)

        self.client.get(reverse("quotations:invoice_create"), {"quotation_id": str(won_q.pk)})
        res_create = self.client.post(
            reverse("quotations:invoice_create_step2"),
            {
                "copy_mode": "all",
                "title": "支払期限なし請求書",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
                "note": "",
                "memo": "",
                "wizard_action": "create",
            },
        )
        inv = Invoice.objects.get(title="支払期限なし請求書")
        self.assertRedirects(
            res_create, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertIsNone(inv.due_on)

        res_edit = self.client.post(
            reverse("quotations:invoice_edit", kwargs={"pk": inv.pk}),
            {
                "company": str(self.company.pk),
                "person": "",
                "title": "支払期限なし請求書（更新）",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "",
                "bank_accounts": [str(self.bank.pk)],
                "note": "",
                "memo": "",
            },
        )
        self.assertRedirects(
            res_edit, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        inv.refresh_from_db()
        self.assertIsNone(inv.due_on)

        res_detail = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertEqual(res_detail.status_code, 200)
        res_list = self.client.get(reverse("quotations:invoice_list"))
        self.assertEqual(res_list.status_code, 200)

    def test_invoice_wizard_due_on_initial_next_month_end_and_no_overwrite(self):
        """請求書作成時の支払期限初期値が請求日の翌月末になり、入力済み・クリア値は上書きされないこと。"""
        from quotations.forms.invoices import InvoiceWizardContentForm, end_of_next_month

        # 翌月末計算（年跨ぎ・うるう年・平年・30日月）
        self.assertEqual(end_of_next_month(date(2026, 12, 28)), date(2027, 1, 31))
        self.assertEqual(end_of_next_month(date(2024, 1, 31)), date(2024, 2, 29))
        self.assertEqual(end_of_next_month(date(2025, 1, 31)), date(2025, 2, 28))
        self.assertEqual(end_of_next_month(date(2026, 3, 15)), date(2026, 4, 30))

        # フォーム単体：due_on 未指定なら issued_on の翌月末、指定済みなら上書きしない
        form_default = InvoiceWizardContentForm(initial={"issued_on": date(2026, 5, 10)})
        self.assertEqual(form_default.initial["due_on"], date(2026, 6, 30))

        form_keep = InvoiceWizardContentForm(
            initial={"issued_on": date(2026, 5, 10), "due_on": date(2026, 5, 25)}
        )
        self.assertEqual(form_keep.initial["due_on"], date(2026, 5, 25))

        form_keep_blank = InvoiceWizardContentForm(
            initial={"issued_on": date(2026, 5, 10), "due_on": ""}
        )
        self.assertEqual(form_keep_blank.initial["due_on"], "")

        # 画面フロー：Step2 初期表示で今日の翌月末が初期入力されている
        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.sales_a)
        self.client.get(reverse("quotations:invoice_create"), {"quotation_id": str(won_q.pk)})
        step2_url = reverse("quotations:invoice_create_step2")
        res_step2 = self.client.get(step2_url)
        self.assertEqual(res_step2.status_code, 200)
        expected_default = end_of_next_month(timezone.localdate())
        self.assertEqual(res_step2.context["form"].initial["due_on"], expected_default)

        # 手変更した値を持って Step1 へ戻ってから Step2 へ戻っても上書きされない
        self.client.post(
            step2_url,
            {
                "copy_mode": "all",
                "title": "手変更テスト請求書",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "2027-02-15",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
                "note": "",
                "memo": "",
                "wizard_action": "back",
            },
        )
        res_step2_back = self.client.get(step2_url)
        self.assertEqual(res_step2_back.context["form"].initial["due_on"], date(2027, 2, 15))

        # そのまま作成すると手変更値で保存される
        res_create = self.client.post(
            step2_url,
            {
                "copy_mode": "all",
                "title": "手変更テスト請求書",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "2027-02-15",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
                "note": "",
                "memo": "",
                "wizard_action": "create",
            },
        )
        inv = Invoice.objects.get(title="手変更テスト請求書")
        self.assertRedirects(
            res_create, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertEqual(inv.due_on, date(2027, 2, 15))

    def test_deal_detail_hides_cancelled_invoices_by_default_and_toggles_without_changing_totals(self):
        """案件詳細の請求書一覧は初期状態で取消請求書を隠し、取消も表示で表示、集計は不変であること。"""
        from quotations.services import cancel_invoice, finalize_invoice, mark_invoice_issued

        inv_active = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="有効請求書テスト",
        )
        add_invoice_item(
            inv_active,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="稼働費",
            quantity=Decimal("1"),
            unit_price=Decimal("40000"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv_active, self.sales_a)
        mark_invoice_issued(inv_active, self.sales_a)

        inv_cancelled = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="取消請求書テスト案件詳細",
        )
        add_invoice_item(
            inv_cancelled,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="取消品目",
            quantity=Decimal("1"),
            unit_price=Decimal("90000"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv_cancelled, self.sales_a)
        cancel_invoice(inv_cancelled, self.sales_a, cancel_reason="金額誤り")

        self.client.force_login(self.sales_a)
        deal_url = reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})

        # 初期状態：有効請求書のみ表示し、取消請求書は隠し、「取消も表示」を出す。集計は ¥40,000 / ¥44,000 のみ
        res_default = self.client.get(deal_url)
        self.assertEqual(res_default.status_code, 200)
        self.assertContains(res_default, inv_active.number)
        self.assertNotContains(res_default, inv_cancelled.number)
        self.assertContains(res_default, "取消も表示")
        self.assertContains(res_default, "¥40,000")
        self.assertContains(res_default, "¥44,000")
        self.assertNotContains(res_default, "¥90,000")

        # 「取消も表示」（show_cancelled_invoices=1）：取消請求書が出て「取消を隠す」に切り替わるが、集計は不変
        res_show = self.client.get(deal_url, {"show_cancelled_invoices": "1"})
        self.assertEqual(res_show.status_code, 200)
        self.assertContains(res_show, inv_active.number)
        self.assertContains(res_show, inv_cancelled.number)
        self.assertContains(res_show, "取消を隠す")
        self.assertContains(res_show, "¥40,000")
        self.assertContains(res_show, "¥44,000")
        self.assertNotContains(res_show, "¥130,000")

    def test_due_on_empty_save_and_finalize_while_default_is_next_month_end(self):
        """支払期限の初期値は翌月末のままで、空のまま保存・編集・確定・PDF生成できること。"""
        from quotations.forms.invoices import end_of_next_month
        from quotations.services import finalize_invoice, generate_invoice_pdf_bytes

        won_q = self._make_won_quotation(deal=self.deal_a)
        self.client.force_login(self.sales_a)
        self.client.get(reverse("quotations:invoice_create"), {"quotation_id": str(won_q.pk)})
        step2_url = reverse("quotations:invoice_create_step2")
        res_step2 = self.client.get(step2_url)
        self.assertEqual(res_step2.status_code, 200)
        self.assertEqual(
            res_step2.context["form"].initial["due_on"],
            end_of_next_month(timezone.localdate()),
        )

        # due_on を空にして請求書を作成
        res_create = self.client.post(
            step2_url,
            {
                "copy_mode": "all",
                "title": "支払期限空作成テスト請求書",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
                "note": "",
                "memo": "",
                "wizard_action": "create",
            },
        )
        inv = Invoice.objects.get(title="支払期限空作成テスト請求書")
        self.assertRedirects(res_create, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk}))
        self.assertIsNone(inv.due_on)

        # 基本情報編集でも due_on を空のまま保存できること
        res_edit = self.client.post(
            reverse("quotations:invoice_edit", kwargs={"pk": inv.pk}),
            {
                "company": str(inv.company_id) if inv.company_id else "",
                "person": str(inv.person_id) if inv.person_id else "",
                "title": "支払期限空作成テスト請求書（更新）",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "",
                "bank_accounts": [str(self.bank.pk)],
                "note": "",
                "memo": "",
            },
        )
        self.assertRedirects(res_edit, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk}))
        inv.refresh_from_db()
        self.assertEqual(inv.title, "支払期限空作成テスト請求書（更新）")
        self.assertIsNone(inv.due_on)

        # 支払期限が空のまま確定・PDF生成できること
        finalize_invoice(inv, self.sales_a)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)
        self.assertIsNone(inv.due_on)
        pdf_bytes = generate_invoice_pdf_bytes(inv, watermark=False)
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))

    def test_build_deal_invoice_comparison_uses_won_quotations_only(self):
        """請求書作成時の比較対象（build_deal_invoice_comparison）は受注見積のみを集計すること。"""
        from quotations.services import build_deal_invoice_comparison

        # 受注見積（100,000）
        self._make_won_quotation(deal=self.deal_a)
        # 下書き・確定・改訂済の見積は集計に入れない
        q_draft = create_quotation(self.sales_a, deal=self.deal_a, company=self.company, title="下書き見積")
        add_quotation_item(
            q_draft,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="追加品目",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )
        q_fin = create_quotation(self.sales_a, deal=self.deal_a, company=self.company, title="確定見積")
        add_quotation_item(
            q_fin,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="確定品目",
            quantity=Decimal("1"),
            unit_price=Decimal("70000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_fin, self.sales_a)

        comp = build_deal_invoice_comparison(self.deal_a)
        jpy_row = next(r for r in comp if r.currency == "JPY")
        self.assertEqual(jpy_row.won_quotation_subtotal_display, "¥100,000")

    def test_due_on_before_issued_on_rejected_everywhere_while_same_day_and_empty_allowed(self):
        """支払期限が請求日より前の場合は保存・編集・確定が拒否され、同日および空は許可されること。"""
        from django.core.exceptions import ValidationError
        from quotations.forms.invoices import InvoiceHeaderForm, InvoiceWizardContentForm
        from quotations.services import (
            create_invoice as create_empty_invoice,
            finalize_invoice,
            update_invoice_header,
        )

        # 1) 新規作成（サービス層・モデル clean）
        with self.assertRaises(ValidationError):
            create_empty_invoice(
                self.sales_a,
                deal=self.deal_a,
                company=self.company,
                bank_accounts=[self.bank],
                title="期限逆転NG",
                issued_on=date(2026, 12, 20),
                due_on=date(2026, 12, 19),
            )

        # 同日・空は作成可能
        inv_same = create_empty_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="同日OK",
            issued_on=date(2026, 12, 20),
            due_on=date(2026, 12, 20),
        )
        add_invoice_item(
            inv_same, self.sales_a, item_type=DocumentItemType.DETAIL,
            name="作業", quantity=Decimal("1"), unit_price=Decimal("10000"), tax_category=self.tax10,
        )
        finalize_invoice(inv_same, self.sales_a)

        # 2) ヘッダ更新でも逆転不可
        inv_edit = create_empty_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            bank_accounts=[self.bank],
            title="更新確認",
            issued_on=date(2026, 12, 20),
            due_on=None,
        )
        add_invoice_item(
            inv_edit, self.sales_a, item_type=DocumentItemType.DETAIL,
            name="作業", quantity=Decimal("1"), unit_price=Decimal("10000"), tax_category=self.tax10,
        )
        with self.assertRaises(ValidationError):
            update_invoice_header(
                inv_edit, self.sales_a, issued_on=date(2026, 12, 20), due_on=date(2026, 12, 10)
            )

        # 3) フォーム（ウィザード Step2・ヘッダ編集）でエラーになること
        f_wiz = InvoiceWizardContentForm(
            data={
                "title": "W",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "2026-12-19",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
            }
        )
        self.assertFalse(f_wiz.is_valid())
        self.assertIn("due_on", f_wiz.errors)

        f_hdr = InvoiceHeaderForm(
            data={
                "company": str(self.company.pk),
                "title": "H",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "2026-12-19",
                "bank_accounts": [str(self.bank.pk)],
            },
            invoice=inv_edit,
        )
        self.assertFalse(f_hdr.is_valid())
        self.assertIn("due_on", f_hdr.errors)

        # 4) DB上に逆転データがある場合は確定も拒否されること
        Invoice.objects.filter(pk=inv_edit.pk).update(due_on=date(2026, 12, 1))
        inv_edit.refresh_from_db()
        with self.assertRaises(ValidationError):
            finalize_invoice(inv_edit, self.sales_a)
