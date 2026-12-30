"""Step 7：案件詳細の通貨別集計・原価権限の出し分け・権限別サイドバー・相互導線のテスト（§11.4 / §13 / §16.3）。"""

from datetime import date, timedelta
from decimal import Decimal
import shutil
import tempfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from accounts.models import Role
from companies.models import Company
from deals.models import Deal, DealUser, Stage, UserRole
from quotations.models import (
    BankAccount,
    BankAccountType,
    CompanyProfile,
    DocumentItemType,
    Quotation,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.permissions import can_view_deal_cost
from quotations.services import (
    add_invoice_item,
    add_overhead_item,
    add_quotation_item,
    build_deal_quotation_summary,
    cancel_invoice,
    cancel_quotation,
    create_invoice,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    lose_quotation,
    mark_invoice_issued,
    mark_invoice_paid,
    register_internal_quotation_order,
    revise_quotation,
)
from permissions.test_helpers import create_test_deal, get_or_create_test_quotation_list

User = get_user_model()


class Step7DealSummaryAndCostPermissionTests(TestCase):
    """案件詳細の集計（通貨別・取消除外・粗利）と原価権限の出し分けのテスト（§11.4 / §13）。"""

    def setUp(self):
        self._tmp_protected_dir = tempfile.mkdtemp(prefix="fg2_step7_test_")
        self._protected_override = override_settings(
            PROTECTED_MEDIA_ROOT=self._tmp_protected_dir,
            ENABLED_CURRENCIES=["JPY", "USD"],
        )
        self._protected_override.enable()
        self.addCleanup(self._protected_override.disable)
        self.addCleanup(lambda: shutil.rmtree(self._tmp_protected_dir, ignore_errors=True))

        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        self.doc_admin = User.objects.create_user(
            username="s7_doc_admin", password="pw", role=viewer_role
        )
        self.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        self.sales_user = User.objects.create_user(
            username="s7_sales", password="pw", role=sales_role
        )
        self.sales_user.groups.add(*sales_role.default_groups.all())

        self.viewer_user = User.objects.create_user(
            username="s7_viewer", password="pw", role=viewer_role
        )
        self.viewer_user.groups.add(*viewer_role.default_groups.all())

        self.company = Company.objects.create(organization="Step7テスト株式会社")
        self.deal = create_test_deal(
            name="Step7集計テスト案件",
            company=self.company,
            owner=self.sales_user,
            stage=Stage.WON,
        )

        self.profile = CompanyProfile.load()
        self.profile.company_name = "自社テスト"
        self.profile.save()

        self.bank = BankAccount.objects.create(
            bank_name="Step7銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="1112222",
            account_holder="カ）テスト",
            is_default=True,
            is_active=True,
        )

        self.tax10 = TaxCategory.objects.filter(
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("10.00"),
            is_reduced=False,
            is_active=True,
        ).first()

    def test_multi_currency_aggregation_excludes_cancelled_lost_revised_draft_and_calculates_gross_profit(self):
        # 1) 受注見積（JPY）：明細1（原価あり）、明細2（原価なし）、諸経費（原価なし件数から除外）、値引き
        q_won_jpy = create_quotation(
            self.sales_user,
            company=self.company,
            deal=self.deal,
            title="受注JPY見積",
            issued_on=date(2026, 12, 1),
            currency="JPY",
        )
        add_quotation_item(
            q_won_jpy,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="本体機器",
            quantity=Decimal("2"),
            unit="台",
            unit_price=Decimal("50000"),
            cost_unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q_won_jpy,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="原価未入力作業",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("20000"),
            cost_unit_price=None,
            tax_category=self.tax10,
        )
        add_overhead_item(
            q_won_jpy,
            self.sales_user,
            name="諸経費（10%）",
            rate_percent=Decimal("10"),
        )
        add_quotation_item(
            q_won_jpy,
            self.sales_user,
            item_type=DocumentItemType.DISCOUNT,
            name="出精値引き",
            amount=Decimal("-12000"),
            tax_category=self.tax10,
        )
        q_won_jpy = finalize_quotation(q_won_jpy.pk, self.sales_user)
        register_internal_quotation_order(
            q_won_jpy.pk, self.sales_user, order_channel="email"
        )

        # 2) 受注見積（USD）：JPY と合算せず別集計されること
        q_won_usd = create_quotation(
            self.sales_user,
            company=self.company,
            deal=self.deal,
            title="受注USD見積",
            issued_on=date(2026, 12, 2),
            currency="USD",
        )
        add_quotation_item(
            q_won_usd,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="Cloud License",
            quantity=Decimal("1"),
            unit="set",
            unit_price=Decimal("500.00"),
            cost_unit_price=Decimal("200.00"),
            tax_category=self.tax10,
        )
        q_won_usd = finalize_quotation(q_won_usd.pk, self.sales_user)
        register_internal_quotation_order(
            q_won_usd.pk, self.sales_user, order_channel="email"
        )

        # 3) 集計対象外の見積群（取消・失注・改訂済・失効確定・下書き・案件なし）
        q_cancelled = create_quotation(
            self.sales_user, company=self.company, deal=self.deal, title="取消見積", issued_on=date(2026, 12, 3)
        )
        add_quotation_item(
            q_cancelled, self.sales_user, item_type=DocumentItemType.DETAIL, name="取消品", quantity=Decimal("1"), unit_price=Decimal("99000"), tax_category=self.tax10
        )
        cancel_quotation(q_cancelled.pk, self.sales_user)

        q_lost = create_quotation(
            self.sales_user, company=self.company, deal=self.deal, title="失注見積", issued_on=date(2026, 12, 4)
        )
        add_quotation_item(
            q_lost, self.sales_user, item_type=DocumentItemType.DETAIL, name="失注品", quantity=Decimal("1"), unit_price=Decimal("88000"), tax_category=self.tax10
        )
        q_lost = finalize_quotation(q_lost.pk, self.sales_user)
        lose_quotation(q_lost.pk, self.sales_user, lost_reason="競合敗退")

        q_rev_src = create_quotation(
            self.sales_user, company=self.company, deal=self.deal, title="改訂元", issued_on=date(2026, 12, 5)
        )
        add_quotation_item(
            q_rev_src, self.sales_user, item_type=DocumentItemType.DETAIL, name="旧品", quantity=Decimal("1"), unit_price=Decimal("77000"), tax_category=self.tax10
        )
        q_rev_src = finalize_quotation(q_rev_src.pk, self.sales_user)
        q_rev_new = revise_quotation(q_rev_src.pk, self.sales_user)
        add_quotation_item(
            q_rev_new, self.sales_user, item_type=DocumentItemType.DETAIL, name="下書き改訂品", quantity=Decimal("1"), unit_price=Decimal("77000"), tax_category=self.tax10
        )

        # 失効した確定見積（一覧では（失効）と出るが受注していないので集計には入らない）
        q_expired = create_quotation(
            self.sales_user,
            company=self.company,
            deal=self.deal,
            title="失効見積",
            issued_on=date.today() - timedelta(days=20),
            valid_until=date.today() - timedelta(days=5),
        )
        add_quotation_item(
            q_expired, self.sales_user, item_type=DocumentItemType.DETAIL, name="失効品", quantity=Decimal("1"), unit_price=Decimal("55000"), tax_category=self.tax10
        )
        finalize_quotation(q_expired.pk, self.sales_user)

        # 案件なしの受注見積（集計から除外）
        q_dealless = create_quotation(
            self.sales_user,
            company=self.company,
            deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_user),
            title="案件なし見積",
            issued_on=date(2026, 12, 6),
        )
        add_quotation_item(
            q_dealless, self.sales_user, item_type=DocumentItemType.DETAIL, name="無関係品", quantity=Decimal("1"), unit_price=Decimal("111111"), tax_category=self.tax10
        )
        q_dealless = finalize_quotation(q_dealless.pk, self.sales_user)
        register_internal_quotation_order(q_dealless.pk, self.sales_user, order_channel="email")

        # 請求書（JPY：入金済 60,000 + 取消 40,000 + 下書き 50,000）
        inv_paid = create_invoice(
            self.sales_user,
            company=self.company,
            deal=self.deal,
            title="入金済請求",
            issued_on=date(2026, 12, 10),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            inv_paid, self.sales_user, item_type=DocumentItemType.DETAIL, name="請求A", quantity=Decimal("1"), unit_price=Decimal("60000"), tax_category=self.tax10
        )
        inv_paid = finalize_invoice(inv_paid.pk, self.sales_user)
        inv_paid = mark_invoice_issued(inv_paid.pk, self.sales_user)
        mark_invoice_paid(inv_paid.pk, self.sales_user, paid_on=date(2026, 12, 15))

        inv_cancelled = create_invoice(
            self.sales_user, company=self.company, deal=self.deal, title="取消請求", issued_on=date(2026, 12, 11), due_on=date(2027, 1, 31), bank_accounts=[self.bank]
        )
        add_invoice_item(
            inv_cancelled, self.sales_user, item_type=DocumentItemType.DETAIL, name="取消分", quantity=Decimal("1"), unit_price=Decimal("40000"), tax_category=self.tax10
        )
        inv_cancelled = finalize_invoice(inv_cancelled.pk, self.sales_user)
        inv_cancelled = mark_invoice_issued(inv_cancelled.pk, self.sales_user)
        cancel_invoice(inv_cancelled.pk, self.sales_user, cancel_reason="取消テスト")

        summary = build_deal_quotation_summary(self.deal, include_cost=True)
        # 受注の合計・見積粗利(JPY) = q_won_jpy(120,000) のみ。原価合計(JPY) = 2 * 30,000 = 60,000、原価未入力 = 1行
        # 粗利(JPY) = 120,000 - 60,000 = 60,000 (50.00%)
        # 見込みの合計(JPY) = q_won_jpy(120,000) + q_rev_src(77,000: 同番号で確定が下書きに優先) + q_expired(55,000) = 252,000
        # 取消(99,000)・失注(88,000)・案件なし(111,111)は除外
        self.assertEqual(len(summary.won_totals), 2)
        jpy_wt = next(wt for wt in summary.won_totals if wt.currency == "JPY")
        usd_wt = next(wt for wt in summary.won_totals if wt.currency == "USD")
        self.assertEqual(jpy_wt.subtotal, Decimal("120000"))
        self.assertEqual(usd_wt.subtotal, Decimal("500.00"))

        jpy_pt = next(pt for pt in summary.prospect_totals if pt.currency == "JPY")
        self.assertEqual(jpy_pt.subtotal, Decimal("252000"))

        jpy_gp = next(gp for gp in summary.gross_profits if gp.currency == "JPY")
        usd_gp = next(gp for gp in summary.gross_profits if gp.currency == "USD")
        self.assertEqual(jpy_gp.gross_profit, Decimal("60000"))
        self.assertEqual(jpy_gp.missing_cost_count, 1)
        self.assertEqual(jpy_gp.gross_margin_rate, Decimal("50.00"))
        self.assertEqual(usd_gp.gross_profit, Decimal("300.00"))
        self.assertEqual(usd_gp.missing_cost_count, 0)

        # 閲覧者（帳票閲覧者グループ＋案件の閲覧担当者）も案件を見られるなら見積粗利を見られる（§13.1）
        DealUser.objects.create(
            deal=self.deal,
            user=self.viewer_user,
            role=UserRole.OBSERVER,
            can_edit=False,
        )
        self.assertTrue(can_view_deal_cost(self.viewer_user, self.deal))
        self.client.force_login(self.viewer_user)
        res = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "見積粗利")
        self.assertContains(res, "受注の合計")
        self.assertContains(res, "見込みの合計（下書き・確定・提出済・受注）")
        self.assertContains(res, "受注した見積の仕入れ単価から計算（請求の実績ではありません）")
        self.assertNotContains(res, "原価未入力あり")
        self.assertContains(res, "¥120,000")
        self.assertContains(res, "¥252,000")
        self.assertContains(res, "$500.00")
        self.assertContains(res, "確定（失効）")
        self.assertContains(res, "¥60,000")
        self.assertNotContains(res, "案件なし見積")

        # q_rev_new を確定すると q_rev_src は REVISED になり、q_rev_new(154,000) が見込みに入る
        finalize_quotation(q_rev_new.pk, self.sales_user)
        summary_after_rev = build_deal_quotation_summary(self.deal, include_cost=False)
        jpy_pt_after = next(pt for pt in summary_after_rev.prospect_totals if pt.currency == "JPY")
        self.assertEqual(jpy_pt_after.subtotal, Decimal("329000"))  # 120,000 + 154,000 + 55,000

        # 相互導線：案件詳細→見積詳細のリンクに back が付き、見積詳細から案件詳細へ戻れるリンクがある
        q_detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q_won_jpy.pk})
        self.assertContains(res, q_detail_url)
        q_res = self.client.get(q_detail_url)
        self.assertContains(q_res, reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))

    def test_prospect_totals_deduplicates_same_number_by_priority_and_branch(self):
        """見込みの合計は同一番号につき1版のみ数え、受注 > 確定・提出済 > 下書き、同区分は枝番大を採ること。"""
        from quotations.models import Quotation, QuotationStatus

        # 1) 確定・提出済 vs 下書き → 確定・提出済（10,000）を採る
        q_s1 = create_quotation(self.sales_user, company=self.company, deal=self.deal, title="番号A")
        add_quotation_item(q_s1, self.sales_user, item_type=DocumentItemType.DETAIL, name="P1", quantity=Decimal("1"), unit_price=Decimal("10000"), tax_category=self.tax10)
        q_s1 = finalize_quotation(q_s1.pk, self.sales_user)
        q_s2 = revise_quotation(q_s1.pk, self.sales_user)
        add_quotation_item(q_s2, self.sales_user, item_type=DocumentItemType.DETAIL, name="P2", quantity=Decimal("1"), unit_price=Decimal("90000"), tax_category=self.tax10)
        s1 = build_deal_quotation_summary(self.deal, include_cost=False)
        self.assertEqual(next(p for p in s1.prospect_totals if p.currency == "JPY").subtotal, Decimal("10000"))

        # 2) 同区分（確定・提出済が複数）→ 枝番が大きい方（30,000）を採る
        Quotation.objects.create(
            deal=self.deal, number=q_s1.number, branch_no=3, company=self.company,
            title="番号A-3", issued_on=q_s1.issued_on, status=QuotationStatus.SUBMITTED,
            subtotal=Decimal("30000"), tax_amount=Decimal("3000"), total=Decimal("33000"),
            owner=self.sales_user, created_by=self.sales_user, updated_by=self.sales_user,
        )
        s2 = build_deal_quotation_summary(self.deal, include_cost=False)
        self.assertEqual(next(p for p in s2.prospect_totals if p.currency == "JPY").subtotal, Decimal("30000"))

        # 3) 受注 vs 提出済・下書き → 受注（5,000）が優先される
        Quotation.objects.create(
            deal=self.deal, number=q_s1.number, branch_no=4, company=self.company,
            title="番号A-4", issued_on=q_s1.issued_on, status=QuotationStatus.WON,
            subtotal=Decimal("5000"), tax_amount=Decimal("500"), total=Decimal("5500"),
            owner=self.sales_user, created_by=self.sales_user, updated_by=self.sales_user,
        )
        s3 = build_deal_quotation_summary(self.deal, include_cost=False)
        self.assertEqual(next(p for p in s3.prospect_totals if p.currency == "JPY").subtotal, Decimal("5000"))

        # 4) 複数下書きのみ → 枝番が大きい方を採る
        q_d1 = create_quotation(self.sales_user, company=self.company, deal=self.deal, title="番号B-1")
        add_quotation_item(q_d1, self.sales_user, item_type=DocumentItemType.DETAIL, name="D1", quantity=Decimal("1"), unit_price=Decimal("2000"), tax_category=self.tax10)
        q_d2 = Quotation.objects.create(
            deal=self.deal, number=q_d1.number, branch_no=2, company=self.company,
            title="番号B-2", issued_on=q_d1.issued_on, status=QuotationStatus.DRAFT,
            owner=self.sales_user, created_by=self.sales_user, updated_by=self.sales_user,
        )
        add_quotation_item(q_d2, self.sales_user, item_type=DocumentItemType.DETAIL, name="D2", quantity=Decimal("1"), unit_price=Decimal("7000"), tax_category=self.tax10)
        s4 = build_deal_quotation_summary(self.deal, include_cost=False)
        self.assertEqual(next(p for p in s4.prospect_totals if p.currency == "JPY").subtotal, Decimal("12000"))  # 5,000 + 7,000

    def test_cost_and_won_quotation_hidden_without_quotation_view_permission(self):
        # 受注見積があっても請求書が 0 件の場合、view_invoice のみの利用者へ見積情報は一切出ない
        q = create_quotation(
            self.sales_user, company=self.company, deal=self.deal, title="秘密見積", issued_on=date(2026, 12, 1)
        )
        add_quotation_item(
            q,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="極秘原価項目",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            cost_unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q.pk, self.sales_user)
        register_internal_quotation_order(q.pk, self.sales_user, order_channel="email")

        inv_only_user = User.objects.create_user(
            username="s7_inv_only", password="pw", role=Role.objects.get(code="viewer")
        )
        inv_only_user.user_permissions.add(
            Permission.objects.get(content_type__app_label="deals", codename="view_deal"),
            Permission.objects.get(content_type__app_label="deals", codename="view_all_deals"),
            Permission.objects.get(content_type__app_label="quotations", codename="view_invoice"),
        )
        self.assertFalse(can_view_deal_cost(inv_only_user, self.deal))

        self.client.force_login(inv_only_user)
        res = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, "見積粗利")
        self.assertNotContains(res, "原価合計")
        self.assertNotContains(res, "受注の合計")
        self.assertNotContains(res, "受注見積との差額")
        self.assertNotContains(res, "秘密見積")
        # 請求書は 0 件なので未存在の受注見積通貨枠（¥0 / ¥0）も漏れない
        self.assertContains(res, "請求書はまだ登録されていません。")

        # 案件を見られない帳票管理者は can_view_deal_cost False かつ案件詳細 403（§13.3）
        doc_admin_no_deal = self.doc_admin
        self.assertFalse(can_view_deal_cost(doc_admin_no_deal, self.deal))
        self.client.force_login(doc_admin_no_deal)
        self.assertEqual(
            self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})).status_code,
            403,
        )


class Step7SidebarAndAppSwitcherPermissionTests(TestCase):
    """権限別の見積・請求サイドバーとアプリ切替ナビの表示テスト（Step 7 / §16.3）。"""

    def setUp(self):
        self.factory = RequestFactory()
        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        self.doc_admin = User.objects.create_user(
            username="s7_nav_admin", password="pw", role=viewer_role
        )
        self.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        self.sales_user = User.objects.create_user(
            username="s7_nav_sales", password="pw", role=sales_role
        )
        self.sales_user.groups.add(*sales_role.default_groups.all())

        self.viewer_user = User.objects.create_user(
            username="s7_nav_viewer", password="pw", role=viewer_role
        )
        self.viewer_user.groups.add(*viewer_role.default_groups.all())

        self.company_mgr = User.objects.create_user(
            username="s7_nav_comp", password="pw", role=viewer_role
        )
        self.company_mgr.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="quotations", codename="manage_company_profile"
            )
        )

        self.inv_only = User.objects.create_user(
            username="s7_nav_inv", password="pw", role=viewer_role
        )
        self.inv_only.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="quotations", codename="view_invoice"
            )
        )

        self.no_perm_user = User.objects.create_user(
            username="s7_nav_none", password="pw", role=viewer_role
        )

    def test_sidebar_items_by_role_and_permission(self):
        # 帳票管理者：すべて表示
        self.client.force_login(self.doc_admin)
        admin_res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(admin_res.status_code, 200)
        for label in ("見積書", "請求書", "品目一覧", "品目カテゴリー", "自社設定", "自社口座"):
            self.assertContains(admin_res, label)

        # 営業：自社設定・自社口座は出ない
        self.client.force_login(self.sales_user)
        sales_res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(sales_res.status_code, 200)
        for label in ("見積書", "請求書", "品目一覧", "品目カテゴリー"):
            self.assertContains(sales_res, label)
        self.assertNotContains(sales_res, f'href="{reverse("quotations:company_profile")}"')
        self.assertNotContains(sales_res, f'href="{reverse("quotations:bank_account_list")}"')

        # 閲覧者：品目カテゴリー・自社設定・自社口座は出ない
        self.client.force_login(self.viewer_user)
        viewer_res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(viewer_res.status_code, 200)
        for url_name in (
            "quotations:quotation_list",
            "quotations:invoice_list",
            "quotations:item_list",
        ):
            self.assertContains(viewer_res, f'href="{reverse(url_name)}"')
        for url_name in (
            "quotations:item_category_list",
            "quotations:company_profile",
            "quotations:bank_account_list",
        ):
            self.assertNotContains(viewer_res, f'href="{reverse(url_name)}"')

        # 自社設定のみ：帳票と品目は出ず、自社設定・自社口座だけ出る
        self.client.force_login(self.company_mgr)
        comp_res = self.client.get(reverse("quotations:company_profile"))
        self.assertEqual(comp_res.status_code, 200)
        self.assertContains(comp_res, f'href="{reverse("quotations:company_profile")}"')
        self.assertContains(comp_res, f'href="{reverse("quotations:bank_account_list")}"')
        self.assertNotContains(comp_res, f'href="{reverse("quotations:quotation_list")}"')
        self.assertNotContains(comp_res, f'href="{reverse("quotations:invoice_list")}"')
        self.assertNotContains(comp_res, f'href="{reverse("quotations:item_list")}"')
        self.assertNotContains(comp_res, f'href="{reverse("quotations:item_category_list")}"')

        # 請求書閲覧のみ：請求書と品目一覧だけ出る
        self.client.force_login(self.inv_only)
        inv_res = self.client.get(reverse("quotations:invoice_list"))
        self.assertEqual(inv_res.status_code, 200)
        self.assertContains(inv_res, f'href="{reverse("quotations:invoice_list")}"')
        self.assertContains(inv_res, f'href="{reverse("quotations:item_list")}"')
        self.assertNotContains(inv_res, f'href="{reverse("quotations:quotation_list")}"')
        self.assertNotContains(inv_res, f'href="{reverse("quotations:item_category_list")}"')
        self.assertNotContains(inv_res, f'href="{reverse("quotations:company_profile")}"')

        # 全く権限なし：アプリ切替に「見積・請求」が出ず、サイドバーに「マスタ・設定」見出しも出ない
        self.client.force_login(self.no_perm_user)
        home_res = self.client.get(reverse("home"))
        self.assertEqual(home_res.status_code, 200)
        self.assertNotContains(home_res, "見積・請求")

        req = self.factory.get("/")
        req.user = self.no_perm_user
        rendered_sidebar = render_to_string(
            "quotations/_sidebar.html",
            {"active_menu": ""},
            request=req,
        )
        self.assertNotIn("帳票", rendered_sidebar)
        self.assertNotIn("マスタ・設定", rendered_sidebar)
