"""ACL 4-2（見積書・請求書の「見える・直せる」判定、帳票管理者バイパス廃止、案件詳細・Admin・Web受注通知）テスト。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import shutil
import tempfile
from unittest.mock import patch

from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse

from accounts.models import Role
from attachments.models import Attachment
from attachments.permissions import can_delete_attachment, can_view_attachment
from companies.models import Company
from deals.models import Deal, DealList, DealUser, Stage
from deals.services import apply_won_quotations_to_deal_amount
from permissions.admin import AccessScopedAdminMixin
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_quotation_list,
    create_test_deal,
)
from quotations.models import (
    BankAccount,
    BankAccountType,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    InvoiceItem,
    InvoiceStatus,
    OrderChannel,
    Quotation,
    QuotationItem,
    QuotationList,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import (
    can_create_invoice_from_quotation,
    can_edit_invoice,
    can_edit_quotation,
    can_finalize_invoice,
    can_finalize_quotation,
    can_view_cost,
    can_view_deal_cost,
    can_view_invoice,
    can_view_quotation,
    editable_document_ids_for,
    visible_invoices_for,
    visible_quotations_for,
)
from quotations.services import (
    add_invoice_item,
    add_quotation_item,
    build_deal_invoice_summary,
    build_deal_quotation_summary,
    copy_quotation,
    create_invoice,
    create_invoice_from_quotation,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    mark_invoice_issued,
    register_web_quotation_order,
    revise_quotation,
)

User = get_user_model()


def _create_acl(*, name: str, admin_user, editors=(), viewers=()) -> AccessList:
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


class AclFourTwoDocumentPermissionTests(TestCase):
    """4-2 の §8.5 / §4.15 / §4.17 / 確認事項1-1〜3-3 総合テスト。"""

    @classmethod
    def setUpTestData(cls):
        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        cls.superuser = User.objects.create_superuser(
            username="acl42_su", email="su42@example.com", password="pw"
        )
        cls.owner_a = User.objects.create_user(
            username="acl42_owner_a", email="ownera@example.com", password="pw", role=sales_role
        )
        cls.owner_a.groups.set(sales_role.default_groups.all())

        cls.editor_b = User.objects.create_user(
            username="acl42_editor_b", email="editorb@example.com", password="pw", role=sales_role
        )
        cls.editor_b.groups.set(sales_role.default_groups.all())

        cls.list_admin_u = User.objects.create_user(
            username="acl42_list_admin", email="listadmin@example.com", password="pw", role=sales_role
        )
        cls.list_admin_u.groups.set(sales_role.default_groups.all())

        cls.deal_viewer_sales = User.objects.create_user(
            username="acl42_deal_viewer", email="dviewer@example.com", password="pw", role=sales_role
        )
        cls.deal_viewer_sales.groups.set(sales_role.default_groups.all())

        cls.outsider = User.objects.create_user(
            username="acl42_outsider", email="outsider@example.com", password="pw", role=sales_role
        )
        cls.outsider.groups.set(sales_role.default_groups.all())

        # document_admin（ACL権限なし）
        cls.doc_admin = User.objects.create_user(
            username="acl42_doc_admin",
            email="docadmin@example.com",
            password="pw",
            role=viewer_role,
            is_staff=True,
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        # 帳票機能権限のないユーザー（ACLでは閲覧者・編集者）
        cls.no_doc_perm_u = User.objects.create_user(
            username="acl42_nodocperm",
            email="nodocperm@example.com",
            password="pw",
            role=viewer_role,
        )
        cls.no_doc_perm_u.groups.add(Group.objects.get(name="deal_editor"))

        cls.company = Company.objects.create(organization="4-2検証株式会社")
        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.bank = BankAccount.objects.create(
            bank_name="みずほ42銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="4242424",
            account_holder="カ）ヨンニ",
            is_default=True,
            is_active=True,
        )

        # 案件リスト：owner_a と editor_b が編集可（all_editors）、deal_viewer_sales が閲覧可
        cls.acl_deal_shared = _create_acl(
            name="ACL42_案件共有",
            admin_user=cls.owner_a,
            editors=[cls.editor_b, cls.no_doc_perm_u],
            viewers=[cls.deal_viewer_sales],
        )
        cls.dl_shared = DealList.objects.create(
            name="4-2共有案件リスト",
            access_list=cls.acl_deal_shared,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=cls.owner_a,
        )
        cls.acl_owner_co = _create_acl(
            name="ACL42_作成者のみ案件",
            admin_user=cls.list_admin_u,
            editors=[cls.owner_a, cls.editor_b],
            viewers=[cls.deal_viewer_sales],
        )
        cls.dl_owner_co = DealList.objects.create(
            name="4-2作成者のみ案件リスト",
            access_list=cls.acl_owner_co,
            edit_scope=DealList.EditScope.CREATOR_ONLY,
            created_by=cls.list_admin_u,
        )

        cls.deal_shared = create_test_deal(
            name="共有案件",
            company=cls.company,
            owner=cls.owner_a,
            stage=Stage.INITIAL_MEETING,
            deal_list=cls.dl_shared,
        )
        cls.deal_co = create_test_deal(
            name="作成者のみ案件",
            company=cls.company,
            owner=cls.owner_a,
            stage=Stage.INITIAL_MEETING,
            deal_list=cls.dl_owner_co,
        )

        # 見積リスト：
        # 1) ql_all: editor_b・owner_a 編集可、deal_viewer_sales 閲覧可
        cls.acl_ql_all = _create_acl(
            name="ACL42_見積全員編集",
            admin_user=cls.list_admin_u,
            editors=[cls.owner_a, cls.editor_b],
            viewers=[cls.deal_viewer_sales],
        )
        cls.ql_all = QuotationList.objects.create(
            name="4-2全編集見積リスト",
            access_list=cls.acl_ql_all,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            created_by=cls.list_admin_u,
        )
        # 2) ql_co: list_admin_u が管理者、editor_b と owner_a が編集者（creator_only）、deal_viewer_sales が閲覧者
        cls.ql_co = QuotationList.objects.create(
            name="4-2作成者のみ見積リスト",
            access_list=cls.acl_ql_all,
            edit_scope=QuotationList.EditScope.CREATOR_ONLY,
            created_by=cls.list_admin_u,
        )
        # 3) ql_b_only: editor_b のみ（owner_a は外れる＝案件共有中でも見えない）
        cls.acl_ql_b_only = _create_acl(
            name="ACL42_B限定見積",
            admin_user=cls.editor_b,
            editors=[cls.no_doc_perm_u],
        )
        cls.ql_b_only = QuotationList.objects.create(
            name="4-2B限定見積リスト",
            access_list=cls.acl_ql_b_only,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            created_by=cls.editor_b,
        )
        # 4) ql_disabled: 無効化済み見積リスト（editor_b 編集可）
        cls.ql_disabled = QuotationList.objects.create(
            name="4-2無効見積リスト",
            access_list=cls.acl_ql_b_only,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            is_disabled=True,
            created_by=cls.editor_b,
        )

    def test_linked_vs_quotation_list_and_edit_scope_and_disabled(self):
        """連動・見積リスト選択（案件ACL無視）・編集範囲2段階・無効リスト既存編集可・機能権限ANDを検証。"""
        # 案件共有＋見積リスト別の帳票：owner_a は案件オーナーかつ作成者特例なし（editor_b 作成）なら見られない
        q_split = Quotation.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_b_only,
            number="Q-42-SPLIT",
            branch_no=1,
            company=self.company,
            title="B限定見積",
            issued_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        inv_split = Invoice.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_b_only,
            number="INV-42-SPLIT",
            company=self.company,
            title="B限定請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        # 案件オーナーであっても見積リスト外なら閲覧・編集不可
        self.assertFalse(can_view_quotation(self.owner_a, q_split))
        self.assertFalse(can_edit_quotation(self.owner_a, q_split))
        self.assertFalse(can_view_invoice(self.owner_a, inv_split))
        self.assertFalse(can_edit_invoice(self.owner_a, inv_split))
        self.assertNotIn(q_split, visible_quotations_for(self.owner_a))

        # DealUser を追加しても見積リスト外なら見られない
        DealUser.objects.create(deal=self.deal_shared, user=self.outsider, can_edit=True)
        self.assertFalse(can_view_quotation(self.outsider, q_split))

        # ACL 編集者でも機能権限（quotations.view_quotation）がなければ不可
        self.assertFalse(can_view_quotation(self.no_doc_perm_u, q_split))
        self.assertFalse(can_edit_quotation(self.no_doc_perm_u, q_split))

        # creator_only 見積リスト：owner は編集可、他編集者は不可、ACL 管理者は編集可
        q_co = Quotation.objects.create(
            deal=None,
            quotation_list=self.ql_co,
            number="Q-42-CO",
            branch_no=1,
            company=self.company,
            title="CO見積",
            issued_on=date(2026, 12, 1),
            owner=self.owner_a,
            created_by=self.owner_a,
        )
        self.assertTrue(can_edit_quotation(self.owner_a, q_co))
        self.assertFalse(can_edit_quotation(self.editor_b, q_co))
        self.assertTrue(can_view_quotation(self.editor_b, q_co))
        self.assertTrue(can_edit_quotation(self.list_admin_u, q_co))
        self.assertFalse(can_edit_quotation(self.deal_viewer_sales, q_co))

        # 無効化された見積リスト内の既存帳票も閲覧・編集できる（§4.10）
        q_dis = Quotation.objects.create(
            deal=None,
            quotation_list=self.ql_disabled,
            number="Q-42-DIS",
            branch_no=1,
            company=self.company,
            title="無効リスト見積",
            issued_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        self.assertTrue(can_view_quotation(self.editor_b, q_dis))
        self.assertTrue(can_edit_quotation(self.editor_b, q_dis))

        # スーパーユーザーは全件バイパス
        self.assertTrue(can_view_quotation(self.superuser, q_split))
        self.assertTrue(can_edit_quotation(self.superuser, q_co))
        self.assertEqual(
            editable_document_ids_for(
                self.editor_b, [q_split, q_co, q_dis], "quotations.change_quotation"
            ),
            {q_split.pk, q_dis.pk},
        )

    def test_creator_view_only_exception_and_copy(self):
        """作成者閲覧特例：権限喪失後も一覧・詳細・PDF・原価は閲覧可、編集・確定・添付削除等は403、複製は可。"""
        q = create_quotation(
            self.owner_a,
            title="作成者特例見積",
            company=self.company,
            quotation_list=self.ql_all,
        )
        add_quotation_item(
            q,
            self.owner_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        # owner_a を対象リストから外す（created_by=owner_a だけ残る）
        acl_temp = _create_acl(name="ACL42_一時剥奪", admin_user=self.editor_b)
        ql_temp = QuotationList.objects.create(
            name="一時剥奪リスト",
            access_list=acl_temp,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            created_by=self.editor_b,
        )
        q.quotation_list = ql_temp
        q.owner = self.editor_b
        q.save(update_fields=["quotation_list", "owner"])

        inv = Invoice.objects.create(
            deal=None,
            quotation_list=ql_temp,
            number="INV-42-CREATOR",
            company=self.company,
            title="作成者特例請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.owner_a,
        )

        self.assertTrue(can_view_quotation(self.owner_a, q))
        self.assertTrue(can_view_cost(self.owner_a, q))
        self.assertFalse(can_edit_quotation(self.owner_a, q))
        self.assertFalse(can_finalize_quotation(self.owner_a, q))
        self.assertIn(q, visible_quotations_for(self.owner_a))

        self.assertTrue(can_view_invoice(self.owner_a, inv))
        self.assertFalse(can_edit_invoice(self.owner_a, inv))
        self.assertIn(inv, visible_invoices_for(self.owner_a))

        client = Client()
        client.force_login(self.owner_a)
        self.assertEqual(
            client.get(reverse("quotations:quotation_detail", kwargs={"pk": q.pk})).status_code,
            200,
        )
        self.assertEqual(
            client.get(reverse("quotations:quotation_pdf", kwargs={"pk": q.pk})).status_code,
            200,
        )
        # 編集・確定・アーカイブ等の直叩きは 403
        for url in (
            reverse("quotations:quotation_edit", kwargs={"pk": q.pk}),
            reverse("quotations:quotation_finalize", kwargs={"pk": q.pk}),
            reverse("quotations:quotation_revise", kwargs={"pk": q.pk}),
        ):
            self.assertEqual(client.get(url).status_code, 403, url)
            self.assertEqual(client.post(url, {}).status_code, 403, url)
        self.assertEqual(
            client.get(reverse("quotations:quotation_items", kwargs={"pk": q.pk})).status_code,
            403,
        )
        self.assertEqual(
            client.post(reverse("quotations:quotation_archive_toggle", kwargs={"pk": q.pk}), {}).status_code,
            403,
        )

        # 後任・作成者本人が自分が編集できる別見積リストへ複製できる
        copied = copy_quotation(q, self.owner_a, target_deal=None, quotation_list=self.ql_all)
        self.assertTrue(can_edit_quotation(self.owner_a, copied))

    def test_document_admin_has_no_data_bypass_and_direct_urls_denied(self):
        """document_admin バイパス廃止：ACLなしなら一覧・詳細・PDF・添付・Picker・POST がすべて拒否される。"""
        q = create_quotation(
            self.editor_b,
            title="機密見積",
            company=self.company,
            quotation_list=self.ql_b_only,
        )
        add_quotation_item(
            q,
            self.editor_b,
            item_type=DocumentItemType.DETAIL,
            name="商品",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )
        inv = create_invoice(
            self.editor_b,
            title="機密請求",
            company=self.company,
            quotation_list=self.ql_b_only,
            due_on=date(2027, 1, 31),
        )
        tmp_dir = tempfile.mkdtemp(prefix="fg2_42_att_")
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))
        with override_settings(PROTECTED_MEDIA_ROOT=tmp_dir):
            att = Attachment.objects.create(
                quotation=q,
                uploaded_by=self.editor_b,
                original_filename="secret.txt",
                file=SimpleUploadedFile("secret.txt", b"secret"),
            )
            self.assertFalse(can_view_quotation(self.doc_admin, q))
            self.assertFalse(can_edit_quotation(self.doc_admin, q))
            self.assertFalse(can_finalize_quotation(self.doc_admin, q))
            self.assertFalse(can_view_cost(self.doc_admin, q))
            self.assertFalse(can_view_deal_cost(self.doc_admin, self.deal_shared))
            self.assertFalse(can_view_invoice(self.doc_admin, inv))
            self.assertFalse(can_edit_invoice(self.doc_admin, inv))
            self.assertFalse(can_view_attachment(self.doc_admin, att))
            self.assertFalse(can_delete_attachment(self.doc_admin, att))

            client = Client()
            client.force_login(self.doc_admin)
            for url in (
                reverse("quotations:quotation_detail", kwargs={"pk": q.pk}),
                reverse("quotations:quotation_items", kwargs={"pk": q.pk}),
                reverse("quotations:quotation_pdf", kwargs={"pk": q.pk}),
                reverse("quotations:quotation_history", kwargs={"pk": q.pk}),
                reverse("quotations:invoice_detail", kwargs={"pk": inv.pk}),
                reverse("quotations:invoice_pdf", kwargs={"pk": inv.pk}),
            ):
                self.assertEqual(client.get(url).status_code, 403, url)

            for url in (
                reverse("quotations:quotation_edit", kwargs={"pk": q.pk}),
                reverse("quotations:quotation_copy", kwargs={"pk": q.pk}),
                reverse("quotations:quotation_archive_toggle", kwargs={"pk": q.pk}),
                reverse("quotations:invoice_edit", kwargs={"pk": inv.pk}),
                reverse("quotations:invoice_archive_toggle", kwargs={"pk": inv.pk}),
            ):
                if "archive" not in url:
                    self.assertEqual(client.get(url).status_code, 403, url)
                self.assertEqual(client.post(url, {}).status_code, 403, url)

            self.assertEqual(
                client.post(reverse("attachments:attachment_delete", kwargs={"pk": att.pk})).status_code,
                403,
            )

        # 検索ピッカーにも出ない
        resp_deals = client.get(reverse("quotations:search_deals"))
        self.assertNotContains(resp_deals, self.deal_shared.name)
        resp_quots = client.get(reverse("quotations:search_quotations"))
        self.assertNotContains(resp_quots, q.display_number)

    def test_create_copy_revise_invoice_creation_require_edit_on_target(self):
        """確認1-1〜1-4：連動作成/複製先/請求書作成は編集権限が必要、改訂は finalize 権限で可。"""
        # deal_viewer_sales は deal_co で閲覧のみ（can_view_deal=True, can_edit_deal=False）
        with self.assertRaises(PermissionDenied):
            create_quotation(
                self.deal_viewer_sales,
                title="閲覧のみ案件見積NG",
                company=self.company,
                deal=self.deal_co,
            )
        with self.assertRaises(PermissionDenied):
            create_invoice(
                self.deal_viewer_sales,
                title="閲覧のみ案件請求NG",
                company=self.company,
                deal=self.deal_co,
                due_on=date(2027, 1, 31),
            )

        # 受注済み見積（案件に連動 vs 案件＋見積リスト選択）
        q_linked_won = create_quotation(
            self.owner_a,
            title="連動受注見積",
            company=self.company,
            deal=self.deal_co,
        )
        add_quotation_item(
            q_linked_won,
            self.owner_a,
            item_type=DocumentItemType.DETAIL,
            name="連動品",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        q_linked_won = finalize_quotation(q_linked_won, self.owner_a)
        q_linked_won.status = QuotationStatus.WON
        q_linked_won.save(update_fields=["status"])

        # deal_viewer_sales（連動案件が閲覧のみ）と editor_b（creator_only 案件で編集不可）は複製先 deal_co・請求書作成ともに不可
        with self.assertRaises(PermissionDenied):
            copy_quotation(q_linked_won, self.deal_viewer_sales, target_deal=self.deal_co)
        self.assertFalse(can_create_invoice_from_quotation(self.deal_viewer_sales, q_linked_won))
        self.assertFalse(can_create_invoice_from_quotation(self.editor_b, q_linked_won))
        with self.assertRaises(PermissionDenied):
            create_invoice_from_quotation(q_linked_won, self.deal_viewer_sales)

        # 案件詳細・見積詳細・ウィザードGET でもボタン非表示＆拒否
        client = Client()
        client.force_login(self.deal_viewer_sales)
        resp_dd = client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal_co.pk}))
        self.assertEqual(resp_dd.status_code, 200)
        self.assertNotContains(resp_dd, "新規見積書")
        self.assertNotContains(resp_dd, "新規請求書")
        self.assertNotContains(resp_dd, "同じ内容で請求書を作成")

        resp_qd = client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_linked_won.pk})
        )
        self.assertEqual(resp_qd.status_code, 200)
        self.assertNotContains(resp_qd, "同じ内容で請求書を作成")

        resp_wiz = client.get(
            reverse("quotations:invoice_create"), {"quotation_id": str(q_linked_won.pk)}
        )
        self.assertContains(resp_wiz, "この見積書から請求書を作成する権限がありません。")

        # 案件あり＋見積リスト選択（無効または閲覧のみなら不可）
        q_list_won = Quotation.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_all,
            number="Q-42-LISTWON",
            branch_no=1,
            company=self.company,
            title="リスト受注見積",
            issued_on=date(2026, 12, 1),
            status=QuotationStatus.WON,
            owner=self.owner_a,
            created_by=self.owner_a,
        )
        self.assertFalse(can_create_invoice_from_quotation(self.deal_viewer_sales, q_list_won))
        with self.assertRaises(PermissionDenied):
            create_invoice_from_quotation(q_list_won, self.deal_viewer_sales)
        self.assertTrue(can_create_invoice_from_quotation(self.editor_b, q_list_won))

        q_dis_won = Quotation.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_disabled,
            number="Q-42-DISWON",
            branch_no=1,
            company=self.company,
            title="無効リスト受注見積",
            issued_on=date(2026, 12, 1),
            status=QuotationStatus.WON,
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        self.assertFalse(can_create_invoice_from_quotation(self.editor_b, q_dis_won))
        with self.assertRaises(ValidationError):
            create_invoice_from_quotation(q_dis_won, self.editor_b)

        # 改訂は add_quotation なしでも finalize_quotation があれば可（確認1-4）
        rev_user = User.objects.create_user(
            username="acl42_rev_u", password="pw", role=Role.objects.get(code="viewer")
        )
        for app_label, codename in (
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("quotations", "view_quotation"),
            ("quotations", "change_quotation"),
            ("quotations", "finalize_quotation"),
        ):
            rev_user.user_permissions.add(
                Permission.objects.get(content_type__app_label=app_label, codename=codename)
            )
        acl_rev = _create_acl(name="ACL42_改訂", admin_user=rev_user)
        dl_rev = DealList.objects.create(
            name="改訂用案件リスト",
            access_list=acl_rev,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=rev_user,
        )
        deal_rev = create_test_deal(name="改訂案件", company=self.company, owner=rev_user, deal_list=dl_rev)
        q_rev_src = Quotation.objects.create(
            deal=deal_rev,
            number="Q-42-REV",
            branch_no=1,
            company=self.company,
            title="改訂元",
            issued_on=date(2026, 12, 1),
            owner=rev_user,
            created_by=rev_user,
        )
        revised = revise_quotation(q_rev_src, rev_user)
        self.assertEqual(revised.branch_no, 2)

    def test_deal_detail_visible_summary_hidden_note_and_apply_amount_guard(self):
        """確認2-1・2-2：案件詳細の帳票一覧/集計は閲覧分のみ・非可視件数注記・案件金額反映拒否。"""
        # 可視受注見積（10,000円）
        q_vis = create_quotation(
            self.owner_a,
            title="公開受注見積",
            company=self.company,
            deal=self.deal_shared,
        )
        add_quotation_item(
            q_vis,
            self.owner_a,
            item_type=DocumentItemType.DETAIL,
            name="可視品",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q_vis = finalize_quotation(q_vis, self.owner_a)
        q_vis.status = QuotationStatus.WON
        q_vis.save(update_fields=["status"])

        # 非可視受注見積（B限定見積リスト、50,000円）
        q_hid = Quotation.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_b_only,
            number="Q-42-SECRETWON",
            branch_no=1,
            company=self.company,
            title="秘匿受注見積タイトル",
            issued_on=date(2026, 12, 1),
            status=QuotationStatus.WON,
            subtotal=Decimal("50000"),
            tax_amount=Decimal("5000"),
            total=Decimal("55000"),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        # 非可視請求書（B限定見積リスト）
        Invoice.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_b_only,
            number="INV-42-SECRET",
            company=self.company,
            title="秘匿請求書",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            status=InvoiceStatus.FINALIZED,
            subtotal=Decimal("50000"),
            tax_amount=Decimal("5000"),
            total=Decimal("55000"),
            owner=self.editor_b,
            created_by=self.editor_b,
        )

        q_sum = build_deal_quotation_summary(self.deal_shared, include_cost=False, user=self.owner_a)
        self.assertEqual([q.pk for q in q_sum.quotations], [q_vis.pk])
        self.assertEqual(q_sum.hidden_count, 1)
        self.assertEqual(q_sum.won_totals[0].subtotal, Decimal("10000"))

        inv_sum = build_deal_invoice_summary(self.deal_shared, user=self.owner_a)
        self.assertEqual(inv_sum.invoices, [])
        self.assertEqual(inv_sum.hidden_count, 1)

        # 案件詳細画面：見える見積だけ表示＋件数注記＋金額反映ボタン表示
        client = Client()
        client.force_login(self.owner_a)
        detail_url = reverse("deals:deal_detail", kwargs={"pk": self.deal_shared.pk})
        resp = client.get(detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "公開受注見積")
        self.assertNotContains(resp, "秘匿受注見積タイトル")
        self.assertContains(resp, "閲覧できない見積書が 1 件あります（集計に含まれていません）。")
        self.assertContains(resp, "閲覧できない請求書が 1 件あります（集計に含まれていません）。")
        self.assertContains(resp, "受注した見積の合計金額を反映")

        # 反映実行：見られない受注見積があるためエラーになり、金額は更新されない
        with self.assertRaisesMessage(ValidationError, "閲覧できない受注見積があるため反映できません"):
            apply_won_quotations_to_deal_amount(self.deal_shared, self.owner_a)

        apply_url = reverse("deals:deal_apply_quotation_amount", kwargs={"pk": self.deal_shared.pk})
        resp_post = client.post(apply_url, follow=True)
        self.assertContains(resp_post, "閲覧できない受注見積があるため反映できません")
        self.assertNotContains(resp_post, "秘匿受注見積タイトル")
        self.assertNotContains(resp_post, "50,000")
        self.deal_shared.refresh_from_db()
        self.assertIsNone(self.deal_shared.amount)

        # 非可視の閲覧できる側（editor_b）は作成可能で、案件リンクなしのテスト（別確認）
        q_no_deal_view = Quotation.objects.create(
            deal=self.deal_shared,
            quotation_list=self.ql_b_only,
            number="Q-42-NODLINK",
            branch_no=1,
            company=self.company,
            title="案件リンク非表示テスト",
            issued_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        # editor_b を案件外にし、ql_b_only の閲覧だけにすると案件名は出るがリンクなし
        no_deal_user = User.objects.create_user(
            username="acl42_nodeal_view", password="pw", role=Role.objects.get(code="sales")
        )
        no_deal_user.groups.set(Role.objects.get(code="sales").default_groups.all())
        AccessListService.save_access_list(
            self.ql_b_only.access_list,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.editor_b},
                {"order": 2, "permission_level": AclPermissionLevel.VIEWER, "target": no_deal_user},
            ],
            operator=self.superuser,
            enforce_permissions=False,
        )
        client.force_login(no_deal_user)
        resp_no_link = client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_no_deal_view.pk})
        )
        self.assertContains(resp_no_link, self.deal_shared.name)
        self.assertNotContains(resp_no_link, detail_url)

    def test_django_admin_quotation_models_scoped(self):
        """確認3-1：Quotation / QuotationItem / Invoice / InvoiceItem / QuotationList Admin が §4.17 に従うこと。"""
        q_vis = Quotation.objects.create(
            deal=None,
            quotation_list=self.ql_all,
            number="Q-42-ADM1",
            branch_no=1,
            company=self.company,
            title="Admin可視",
            issued_on=date(2026, 12, 1),
            owner=self.owner_a,
            created_by=self.owner_a,
        )
        q_hid = Quotation.objects.create(
            deal=None,
            quotation_list=self.ql_b_only,
            number="Q-42-ADM2",
            branch_no=1,
            company=self.company,
            title="Admin非可視",
            issued_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        qi_vis = QuotationItem.objects.create(
            quotation=q_vis, sort_order=1, item_type=DocumentItemType.NOTE, name="可視明細"
        )
        qi_hid = QuotationItem.objects.create(
            quotation=q_hid, sort_order=1, item_type=DocumentItemType.NOTE, name="非可視明細"
        )
        inv_vis = Invoice.objects.create(
            deal=None,
            quotation_list=self.ql_all,
            number="INV-42-ADM1",
            company=self.company,
            title="Admin請求可視",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.owner_a,
            created_by=self.owner_a,
        )
        inv_hid = Invoice.objects.create(
            deal=None,
            quotation_list=self.ql_b_only,
            number="INV-42-ADM2",
            company=self.company,
            title="Admin請求非可視",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.editor_b,
            created_by=self.editor_b,
        )
        ii_vis = InvoiceItem.objects.create(
            invoice=inv_vis, sort_order=1, item_type=DocumentItemType.NOTE, name="請求可視明細"
        )
        ii_hid = InvoiceItem.objects.create(
            invoice=inv_hid, sort_order=1, item_type=DocumentItemType.NOTE, name="請求非可視明細"
        )

        self.owner_a.is_staff = True
        self.owner_a.save(update_fields=["is_staff"])
        rf = RequestFactory()
        req_a = rf.get("/admin/")
        req_a.user = self.owner_a
        req_doc = rf.get("/admin/")
        req_doc.user = self.doc_admin
        req_su = rf.get("/admin/")
        req_su.user = self.superuser

        q_ma = admin.site._registry[Quotation]
        qi_ma = admin.site._registry[QuotationItem]
        inv_ma = admin.site._registry[Invoice]
        ii_ma = admin.site._registry[InvoiceItem]
        ql_ma = admin.site._registry[QuotationList]

        for ma in (q_ma, qi_ma, inv_ma, ii_ma, ql_ma):
            self.assertIsInstance(ma, AccessScopedAdminMixin)

        self.assertEqual(set(q_ma.get_queryset(req_a)), {q_vis})
        self.assertEqual(set(q_ma.get_queryset(req_doc)), set())
        self.assertIn(q_hid, set(q_ma.get_queryset(req_su)))

        self.assertEqual(set(qi_ma.get_queryset(req_a)), {qi_vis})
        self.assertNotIn(qi_hid, set(qi_ma.get_queryset(req_a)))
        self.assertEqual(set(inv_ma.get_queryset(req_a)), {inv_vis})
        self.assertEqual(set(ii_ma.get_queryset(req_a)), {ii_vis})
        self.assertIn(self.ql_all, set(ql_ma.get_queryset(req_a)))
        self.assertNotIn(self.ql_b_only, set(ql_ma.get_queryset(req_a)))

        self.assertTrue(q_ma.has_change_permission(req_a, q_vis))
        self.assertFalse(q_ma.has_change_permission(req_a, q_hid))
        self.assertFalse(q_ma.has_change_permission(req_doc, q_vis))
        self.assertFalse(q_ma.has_delete_permission(req_su, q_vis))
        self.assertFalse(inv_ma.has_delete_permission(req_su, inv_vis))

    def test_web_order_notify_email_uses_deal_owner_or_quotation_owner(self):
        """確認3-2：Web受注通知先は案件owner、案件なし／owner空なら見積owner（created_by ではない）。"""
        profile = CompanyProfile.load()
        profile.email = "fallback@example.com"
        profile.save(update_fields=["email"])

        # 案件なし見積：created_by=owner_a、owner=editor_b -> editor_b.email へ通知されること
        q_no_deal = create_quotation(
            self.owner_a,
            title="Web受注通知テスト",
            company=self.company,
            quotation_list=self.ql_all,
            owner=self.editor_b,
        )
        add_quotation_item(
            q_no_deal,
            self.editor_b,
            item_type=DocumentItemType.DETAIL,
            name="Web品",
            quantity=Decimal("1"),
            unit_price=Decimal("3000"),
            tax_category=self.tax10,
        )
        q_no_deal = finalize_quotation(q_no_deal, self.editor_b)

        with patch("quotations.services.quotation_order.send_mail_safely", return_value=True) as mock_send:
            with self.captureOnCommitCallbacks(execute=True):
                register_web_quotation_order(
                    q_no_deal,
                    orderer_name="発注者",
                    orderer_email="customer@example.com",
                )
        sent_tos = [call.kwargs["to"] for call in mock_send.call_args_list]
        self.assertIn("customer@example.com", sent_tos)
        self.assertIn(self.editor_b.email, sent_tos)
        self.assertNotIn(self.owner_a.email, sent_tos)

        # 案件あり（deal.owner=owner_a）：quotation.owner=editor_b でも deal.owner へ通知されること
        q_with_deal = create_quotation(
            self.owner_a,
            title="Web受注案件通知テスト",
            company=self.company,
            deal=self.deal_shared,
            owner=self.editor_b,
        )
        add_quotation_item(
            q_with_deal,
            self.owner_a,
            item_type=DocumentItemType.DETAIL,
            name="Web品2",
            quantity=Decimal("1"),
            unit_price=Decimal("3000"),
            tax_category=self.tax10,
        )
        q_with_deal = finalize_quotation(q_with_deal, self.owner_a)

        with patch("quotations.services.quotation_order.send_mail_safely", return_value=True) as mock_send2:
            with self.captureOnCommitCallbacks(execute=True):
                register_web_quotation_order(
                    q_with_deal,
                    orderer_name="発注者2",
                    orderer_email="customer2@example.com",
                )
        # 案件あり（deal.owner=owner_a, quotation.owner=editor_b）：双方に編集権限があれば両方へ通知されること
        sent_tos2 = [call.kwargs["to"] for call in mock_send2.call_args_list]
        self.assertIn(self.owner_a.email, sent_tos2)
        self.assertIn(self.editor_b.email, sent_tos2)
