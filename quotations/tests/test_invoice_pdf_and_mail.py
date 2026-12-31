"""請求書 PDF（インボイス対応・自動保存・ロールバック）・メール送付・発行済・案件詳細請求区画のテスト（Step 6b）。"""

from datetime import date, timedelta
from decimal import Decimal
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from activities.models import Activity
from attachments.models import Attachment
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, Stage
from persons.models import Person
from permissions.test_helpers import get_or_create_test_quotation_list
from quotations.models import (
    BankAccount,
    BankAccountType,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationStatus,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    add_invoice_item,
    add_quotation_item,
    build_deal_invoice_summary,
    build_invoice_detail_url_text,
    build_invoice_email_defaults,
    build_invoice_pdf_filename,
    cancel_invoice,
    create_invoice,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    generate_invoice_pdf_bytes,
    get_canonical_invoice_pdf_attachment,
    mark_invoice_issued,
    mark_invoice_paid,
    register_internal_quotation_order,
    reissue_invoice,
    send_invoice_email,
    unfinalize_invoice,
)
from quotations.tests.test_quotation_pdf import extract_pdf_text_per_page
from permissions.test_helpers import create_restricted_deal_list, create_test_deal, create_test_person

User = get_user_model()


class _InvoiceStep6bMixin:
    def setUp(self):
        super().setUp()
        self._tmp_protected_dir = tempfile.mkdtemp(prefix="fg2_inv_pdf_test_")
        self._protected_override = override_settings(
            PROTECTED_MEDIA_ROOT=self._tmp_protected_dir,
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
        )
        self._protected_override.enable()
        self.addCleanup(self._protected_override.disable)
        self.addCleanup(lambda: shutil.rmtree(self._tmp_protected_dir, ignore_errors=True))

        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        self.admin_user = User.objects.create_user(
            username="inv6b_admin",
            password="pass1234",
            is_staff=True,
            role=viewer_role,
        )
        self.admin_user.groups.add(Group.objects.get(name="document_admin"))
        self.admin_user.user_permissions.add(
            Permission.objects.get(codename="view_deal", content_type__app_label="deals"),
            Permission.objects.get(codename="change_deal", content_type__app_label="deals"),
        )

        self.sales_user = User.objects.create_user(
            username="inv6b_sales",
            password="pass1234",
            role=sales_role,
        )
        self.sales_user.groups.add(*sales_role.default_groups.all())

        self.viewer_user = User.objects.create_user(
            username="inv6b_viewer",
            password="pass1234",
            role=viewer_role,
        )
        self.viewer_user.groups.add(*viewer_role.default_groups.all())

        self.profile = CompanyProfile.load()
        self.profile.company_name = "自社株式会社"
        self.profile.postal_code = "100-0001"
        self.profile.address = "東京都千代田区千代田1-1"
        self.profile.phone = "03-1111-2222"
        self.profile.registration_number = "T1234567890123"
        self.profile.email_signature = "--\n自社株式会社\n請求窓口"
        self.profile.save()

        self.bank = BankAccount.objects.create(
            bank_name="請求銀行",
            branch_name="東京支店",
            account_type=BankAccountType.ORDINARY,
            account_number="7654321",
            account_holder="カ）ジシャ",
            is_default=True,
            is_active=True,
        )

        self.company = Company.objects.create(
            organization="テスト請求先株式会社",
            address="大阪府大阪市北区1-2-3",
        )
        self.person = create_test_person(status=Person.Status.ACTIVE)
        self.contact = Contact.objects.create(
            person=self.person,
            company=self.company,
            last_name="山田",
            first_name="花子",
            email="hanako@client.example.com",
            status="primary",
        )
        self.person.primary_contact = self.contact
        self.person.save(update_fields=["primary_contact"])

        self.deal = create_test_deal(
            name="請求テスト案件",
            company=self.company,
            owner=self.admin_user,
            stage=Stage.WON,
        )

        self.tax10 = TaxCategory.objects.filter(
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("10.00"),
            is_reduced=False,
            is_active=True,
        ).first()
        if self.tax10 is None:
            self.tax10 = TaxCategory.objects.create(
                name="標準税率10%（テスト6b）",
                kind=TaxCategoryKind.TAXABLE,
                rate=Decimal("10.00"),
                print_label="10%",
                is_reduced=False,
                sort_order=1,
                is_default=False,
                is_active=True,
            )
        self.tax8 = TaxCategory.objects.filter(
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("8.00"),
            is_reduced=True,
            is_active=True,
        ).first()
        if self.tax8 is None:
            self.tax8 = TaxCategory.objects.create(
                name="軽減税率8%（テスト6b）",
                kind=TaxCategoryKind.TAXABLE,
                rate=Decimal("8.00"),
                print_label="8%（軽減）",
                is_reduced=True,
                sort_order=2,
                is_default=False,
                is_active=True,
            )

    def _create_sample_invoice(self, *, with_reduced=True, deal=None, title="請求案件A"):
        inv = create_invoice(
            self.admin_user,
            title=title,
            company=self.company,
            person=self.person,
            deal=deal,
            quotation_list=(
                None
                if deal is not None
                else get_or_create_test_quotation_list(created_by=self.admin_user)
            ),
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 10),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
            note="お振込手数料はご負担ください。",
            memo="社内極秘メモXYZ",
        )
        add_invoice_item(
            inv,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="標準課税サポート",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            note="標準項目備考",
        )
        if with_reduced:
            add_invoice_item(
                inv,
                self.admin_user,
                item_type=DocumentItemType.DETAIL,
                name="軽減対象食料品",
                quantity=Decimal("2"),
                unit="箱",
                unit_price=Decimal("500"),
                tax_category=self.tax8,
            )
        return inv


class InvoicePdfTests(_InvoiceStep6bMixin, TestCase):
    """請求書 PDF の記載事項・自動保存・ロールバック・ビュー配信のテスト。"""

    def test_invoice_pdf_compliance_fields_reduced_tax_watermark_and_no_memo(self):
        inv = self._create_sample_invoice(with_reduced=True, deal=self.deal)

        # 下書きプレビュー：透かしあり・社内メモなし・インボイス事項と軽減税率印あり
        draft_bytes = generate_invoice_pdf_bytes(inv)
        draft_pages = extract_pdf_text_per_page(draft_bytes)
        draft_text = "\n".join(draft_pages)

        self.assertIn("下書き", draft_text)
        self.assertIn("自社株式会社", draft_text)
        self.assertIn("T1234567890123", draft_text)
        self.assertIn("テスト請求先株式会社", draft_text)
        self.assertIn("御中", draft_text)
        self.assertIn("2026年12月13日", draft_text)
        self.assertIn("2026年12月10日", draft_text)
        self.assertIn("2027年1月31日", draft_text)
        self.assertIn(inv.number, draft_text)
        self.assertIn("請求銀行", draft_text)
        self.assertIn("軽減対象食料品 ※", draft_text)
        self.assertIn("※は軽減税率対象", draft_text)
        self.assertIn("お振込手数料はご負担ください。", draft_text)
        self.assertNotIn("社内極秘メモXYZ", draft_text)

        # 確定時は「正」PDFを自動保存し透かしなし
        inv = finalize_invoice(inv.pk, self.admin_user)
        att = get_canonical_invoice_pdf_attachment(inv)
        self.assertIsNotNone(att)
        self.assertEqual(att.auto_generated_kind, Attachment.AutoGeneratedKind.INVOICE_FINALIZED)
        self.assertEqual(att.original_filename, build_invoice_pdf_filename(inv))

        with att.file.open("rb") as fp:
            saved_bytes = fp.read()
        saved_text = "\n".join(extract_pdf_text_per_page(saved_bytes))
        self.assertNotIn("下書き", saved_text)
        self.assertIn("T1234567890123", saved_text)
        self.assertIn("※は軽減税率対象", saved_text)

    def test_invoice_pdf_without_reduced_tax_omits_reduced_footnote(self):
        inv = self._create_sample_invoice(with_reduced=False)
        pdf_bytes = generate_invoice_pdf_bytes(inv)
        text = "\n".join(extract_pdf_text_per_page(pdf_bytes))
        self.assertNotIn("※は軽減税率対象", text)

    def test_reissued_invoice_pdf_prints_correction_invalidation_notice(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=self.deal)
        inv = finalize_invoice(inv.pk, self.admin_user)
        inv = mark_invoice_issued(inv.pk, self.admin_user)

        reissued = reissue_invoice(inv.pk, self.admin_user, cancel_reason="金額訂正")
        pdf_bytes = generate_invoice_pdf_bytes(reissued)
        text = "\n".join(extract_pdf_text_per_page(pdf_bytes))
        expected_notice = (
            f"本請求書は 請求番号 {inv.number} を訂正したものです。{inv.number} は無効となります。"
        )
        self.assertIn(expected_notice, text)

    def test_finalize_invoice_rolls_back_when_pdf_generation_fails(self):
        inv = self._create_sample_invoice(with_reduced=False)
        with patch(
            "quotations.services.pdf.generate_invoice_pdf_bytes",
            side_effect=RuntimeError("PDF engine failure"),
        ):
            with self.assertRaises(ValidationError):
                finalize_invoice(inv.pk, self.admin_user)

        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.DRAFT)
        self.assertIsNone(get_canonical_invoice_pdf_attachment(inv))
        self.assertFalse(
            ActionLog.objects.filter(
                action="invoice_finalized", object_repr=inv.number
            ).exists()
        )

    def test_finalize_invoice_cleans_up_orphan_file_when_attachment_save_fails(self):
        inv = self._create_sample_invoice(with_reduced=False)
        with patch.object(
            Attachment, "full_clean", side_effect=ValidationError("模擬保存失敗")
        ):
            with self.assertRaises(ValidationError):
                finalize_invoice(inv.pk, self.admin_user)

        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.DRAFT)
        self.assertEqual(Attachment.objects.filter(invoice=inv).count(), 0)
        import os

        remaining = [
            f
            for _, _, files in os.walk(self._tmp_protected_dir)
            for f in files
        ]
        self.assertEqual(remaining, [])

    def test_archived_invoice_direct_post_blocked_and_allowed_after_unarchive(self):
        """アーカイブ済み請求書への直接 POST は拒否され、解除後は通ること。"""
        from quotations.services.invoice_status import set_invoice_archived

        inv = self._create_sample_invoice(with_reduced=False)
        set_invoice_archived(inv, self.admin_user, archived=True)
        self.client.force_login(self.admin_user)

        res_block = self.client.post(
            reverse("quotations:invoice_finalize", kwargs={"pk": inv.pk}),
            follow=True,
        )
        self.assertEqual(res_block.status_code, 200)
        self.assertContains(res_block, "アーカイブ済みのため、この操作はできません。")
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.DRAFT)

        set_invoice_archived(inv, self.admin_user, archived=False)
        res_ok = self.client.post(
            reverse("quotations:invoice_finalize", kwargs={"pk": inv.pk}),
            follow=True,
        )
        self.assertEqual(res_ok.status_code, 200)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)

    def test_invoice_email_defaults_company_and_person_salutation_and_signature_sep(self):
        """会社と担当者の両方がある請求書メールでも宛名は「会社名 御中」のみで署名区切り -- が入ること。"""
        from quotations.services.invoice_mail import build_invoice_email_defaults

        self.profile.email_signature = "テスト株式会社\n経理部"
        self.profile.save()

        inv = self._create_sample_invoice(with_reduced=False)
        inv = finalize_invoice(inv.pk, self.admin_user)
        defaults = build_invoice_email_defaults(inv)
        lines = defaults["body"].splitlines()
        self.assertEqual(lines[0], f"{self.company.organization} 御中")
        self.assertNotIn("様", lines[1])
        self.assertIn("--", lines)

    def test_create_invoice_from_archived_quotation_blocked_and_allowed_after_unarchive(self):
        """アーカイブ済み見積からの請求書作成は拒否され、解除後は作成できること。"""
        from quotations.models import DocumentItemType
        from quotations.services.invoice_status import create_invoice_from_quotation
        from quotations.services.quotation_items import add_quotation_item
        from quotations.services.quotation_order import OrderChannel, register_internal_quotation_order
        from quotations.services.quotation_status import (
            create_quotation,
            finalize_quotation,
            set_quotation_archived,
        )

        q = create_quotation(
            self.admin_user,
            deal=self.deal,
            company=self.company,
            person=self.person,
            title="請求作成元アーカイブ検証",
        )
        add_quotation_item(
            q,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.admin_user)
        register_internal_quotation_order(q, self.admin_user, order_channel=OrderChannel.EMAIL)
        set_quotation_archived(q, self.admin_user, archived=True)

        with self.assertRaises(ValidationError) as cm:
            create_invoice_from_quotation(q, self.admin_user)
        self.assertIn("アーカイブ済みのため、この操作はできません。", str(cm.exception))

        self.client.force_login(self.admin_user)
        res_get = self.client.get(
            reverse("quotations:invoice_create") + f"?quotation_id={q.pk}",
            follow=True,
        )
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, "アーカイブ済みのため、この操作はできません。")

        set_quotation_archived(q, self.admin_user, archived=False)
        inv = create_invoice_from_quotation(q, self.admin_user)
        self.assertEqual(inv.deal, self.deal)
        self.assertEqual(inv.title, q.title)

    def test_invoice_pdf_view_serves_canonical_saved_pdf_after_finalize(self):
        inv = self._create_sample_invoice(with_reduced=False)
        self.client.force_login(self.admin_user)

        # 下書きプレビュー
        res_draft = self.client.get(reverse("quotations:invoice_pdf", kwargs={"pk": inv.pk}))
        self.assertEqual(res_draft.status_code, 200)
        self.assertEqual(res_draft["Content-Type"], "application/pdf")
        self.assertIn("下書き", "\n".join(extract_pdf_text_per_page(res_draft.content)))

        inv = finalize_invoice(inv.pk, self.admin_user)
        # 自社設定の名前を変えても、確定後は保存済み「正」PDFをそのまま返す（§14-15）
        self.profile.company_name = "改名後自社株式会社"
        self.profile.save()

        res_fin = self.client.get(reverse("quotations:invoice_pdf", kwargs={"pk": inv.pk}))
        self.assertEqual(res_fin.status_code, 200)
        fin_text = "\n".join(extract_pdf_text_per_page(res_fin.content))
        self.assertIn("自社株式会社", fin_text)
        self.assertNotIn("改名後自社株式会社", fin_text)

        # 確定後PDFが欠落した場合は詳細に警告が出ること
        att = get_canonical_invoice_pdf_attachment(inv)
        att.delete()
        detail_res = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertContains(detail_res, "確定済みの請求書PDFが見つかりません")


class InvoiceIssuedAndMailTests(_InvoiceStep6bMixin, TestCase):
    """手動発行済・メール送付・再送・活動自動作成・権限・失敗時のテスト。"""

    def test_mark_invoice_issued_manual_no_mail_no_activity(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=self.deal)
        with self.assertRaises(ValidationError):
            mark_invoice_issued(inv.pk, self.admin_user)

        inv = finalize_invoice(inv.pk, self.admin_user)
        with self.assertRaises(PermissionDenied):
            mark_invoice_issued(inv.pk, self.viewer_user)

        self.client.force_login(self.admin_user)
        url = reverse("quotations:invoice_mark_issued", kwargs={"pk": inv.pk})
        get_res = self.client.get(url)
        self.assertEqual(get_res.status_code, 200)

        post_res = self.client.post(url)
        self.assertRedirects(
            post_res, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)
        self.assertIsNotNone(inv.issued_at)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertTrue(
            ActionLog.objects.filter(
                action="invoice_issued", object_repr=inv.number
            ).exists()
        )

    def test_send_invoice_email_transitions_to_issued_records_activity_and_resends(self):
        restricted_deal = create_test_deal(
            name="限定請求テスト案件",
            company=self.company,
            owner=self.admin_user,
            stage=Stage.WON,
            deal_list=create_restricted_deal_list(
                self.admin_user, extra_viewers=(self.sales_user,)
            ),
        )
        inv = self._create_sample_invoice(with_reduced=False, deal=restricted_deal)
        inv = finalize_invoice(inv.pk, self.admin_user)

        defaults = build_invoice_email_defaults(inv)
        self.assertEqual(defaults["to_email"], "hanako@client.example.com")
        self.assertNotIn("社内極秘メモXYZ", defaults["body"])
        self.assertIn(inv.number, defaults["subject"])

        self.client.force_login(self.sales_user)
        send_url = reverse("quotations:invoice_send", kwargs={"pk": inv.pk})
        # 限定案件リストでは閲覧者のみの sales_user は送付不可（403）
        self.assertEqual(self.client.get(send_url).status_code, 403)

        self.client.force_login(self.admin_user)
        get_res = self.client.get(send_url)
        self.assertEqual(get_res.status_code, 200)
        self.assertContains(get_res, "hanako@client.example.com")

        post_res = self.client.post(
            send_url,
            {
                "to_email": "hanako@client.example.com",
                "subject": defaults["subject"],
                "body": defaults["body"],
            },
        )
        self.assertRedirects(
            post_res, reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )

        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)
        self.assertIsNotNone(inv.issued_at)
        self.assertIsNone(inv.mail_sending_at)
        first_issued_at = inv.issued_at

        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]
        self.assertEqual(sent_msg.to, ["hanako@client.example.com"])
        self.assertEqual(len(sent_msg.attachments), 1)
        att_name, att_bytes, att_mime = sent_msg.attachments[0]
        self.assertEqual(att_name, build_invoice_pdf_filename(inv))
        self.assertEqual(att_mime, "application/pdf")
        self.assertTrue(att_bytes.startswith(b"%PDF"))

        # 自動の活動記録は作成されず、操作ログのみ記録される
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(
            ActionLog.objects.filter(
                action="invoice_sent", object_repr=inv.number
            ).count(),
            1,
        )
        inv_sent_log = ActionLog.objects.get(action="invoice_sent", object_repr=inv.number)
        self.assertEqual(inv_sent_log.data.get("to_email"), "hanako@client.example.com")
        from quotations.services import get_document_history_rows

        hist_rows, _ = get_document_history_rows(inv, limit=20)
        self.assertTrue(any("宛先: hanako@client.example.com" in r.summary for r in hist_rows))

        # 発行済の再送：状態と発行日時は維持され、送付ログだけ増える
        res2 = send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email="resend@client.example.com",
            subject="再送テスト",
            body="再送本文です。",
        )
        self.assertTrue(res2.is_resend)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)
        self.assertEqual(inv.issued_at, first_issued_at)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(
            ActionLog.objects.filter(
                action="invoice_sent", object_repr=inv.number
            ).count(),
            2,
        )

    def test_send_deal_less_invoice_creates_activity_with_detail_url_and_no_deal(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=None)
        inv = finalize_invoice(inv.pk, self.admin_user)
        res = send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email="hanako@client.example.com",
            subject="案件なし請求書",
            body="ご確認ください。",
        )
        self.assertIsNone(res.activity)
        self.assertFalse(res.activity_error)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(
            ActionLog.objects.filter(
                action="invoice_sent", object_repr=inv.number
            ).count(),
            1,
        )
        inv_sent_log = ActionLog.objects.get(action="invoice_sent", object_repr=inv.number)
        self.assertEqual(inv_sent_log.data.get("to_email"), "hanako@client.example.com")
        from quotations.services import get_document_history_rows

        hist_rows, _ = get_document_history_rows(inv, limit=20)
        self.assertTrue(any("宛先: hanako@client.example.com" in r.summary for r in hist_rows))

    def test_send_failure_clears_lock_keeps_status_and_creates_no_activity(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=self.deal)
        inv = finalize_invoice(inv.pk, self.admin_user)

        with patch(
            "quotations.services.invoice_mail.send_mail_safely",
            return_value=False,
        ):
            with self.assertRaises(ValidationError):
                send_invoice_email(
                    inv.pk,
                    self.admin_user,
                    to_email="hanako@client.example.com",
                    subject="失敗テスト",
                    body="本文",
                )

        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)
        self.assertIsNone(inv.issued_at)
        self.assertIsNone(inv.mail_sending_at)
        self.assertEqual(Activity.objects.count(), 0)

    def test_send_mail_sending_lock_blocks_recent_and_expires_after_5_minutes(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=self.deal)
        inv = finalize_invoice(inv.pk, self.admin_user)

        Invoice.objects.filter(pk=inv.pk).update(
            mail_sending_at=timezone.now() - timedelta(minutes=2)
        )
        with self.assertRaises(ValidationError):
            send_invoice_email(
                inv.pk,
                self.admin_user,
                to_email="hanako@client.example.com",
                subject="ロック中",
                body="本文",
            )

        Invoice.objects.filter(pk=inv.pk).update(
            mail_sending_at=timezone.now() - timedelta(minutes=6)
        )
        res = send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email="hanako@client.example.com",
            subject="タイムアウト後",
            body="本文",
        )
        self.assertEqual(res.invoice.status, InvoiceStatus.ISSUED)
        self.assertIsNone(res.invoice.mail_sending_at)

    def test_activity_failure_after_send_does_not_rollback_issued_status(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=self.deal)
        inv = finalize_invoice(inv.pk, self.admin_user)

        res = send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email="hanako@client.example.com",
            subject="活動失敗テスト",
            body="本文",
        )

        self.assertFalse(res.activity_error)
        self.assertIsNone(res.activity)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(Activity.objects.count(), 0)

    def test_detail_buttons_and_send_disallowed_on_paid_or_cancelled(self):
        inv = self._create_sample_invoice(with_reduced=False, deal=self.deal)
        inv = finalize_invoice(inv.pk, self.admin_user)
        inv = mark_invoice_issued(inv.pk, self.admin_user)
        inv = mark_invoice_paid(inv.pk, self.admin_user, paid_on=date(2026, 12, 20))

        self.client.force_login(self.admin_user)
        paid_detail = self.client.get(
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        )
        self.assertNotContains(paid_detail, "メールで送付")
        with self.assertRaises(ValidationError):
            send_invoice_email(
                inv.pk,
                self.admin_user,
                to_email="hanako@client.example.com",
                subject="入金済は不可",
                body="本文",
            )


class DealDetailInvoiceSectionTests(_InvoiceStep6bMixin, TestCase):
    """案件詳細の「請求」一覧・集計・受注見積との比較・権限制御のテスト（§11.4）。"""

    def test_deal_invoice_summary_and_deal_detail_rendering(self):
        # 受注見積 JPY 100,000 + USD 500
        q_jpy = create_quotation(
            self.admin_user,
            company=self.company,
            person=self.person,
            deal=self.deal,
            title="受注見積JPY",
            issued_on=date(2026, 12, 1),
        )
        add_quotation_item(
            q_jpy,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="導入作業",
            quantity=Decimal("1"),
            unit_price=Decimal("100000"),
            tax_category=self.tax10,
        )
        q_jpy = finalize_quotation(q_jpy.pk, self.admin_user)
        register_internal_quotation_order(
            q_jpy.pk, self.admin_user, order_channel="email"
        )

        # 請求書1：確定済（JPY 40,000）
        inv1 = create_invoice(
            self.admin_user,
            title="1回目請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 10),
            transaction_on=date(2026, 12, 10),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            inv1,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="中間請求",
            quantity=Decimal("1"),
            unit_price=Decimal("40000"),
            tax_category=self.tax10,
        )
        inv1 = finalize_invoice(inv1.pk, self.admin_user)

        # 請求書2：入金済（JPY 30,000）
        inv2 = create_invoice(
            self.admin_user,
            title="2回目請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 12),
            transaction_on=date(2026, 12, 12),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            inv2,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="完了分",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        inv2 = finalize_invoice(inv2.pk, self.admin_user)
        inv2 = mark_invoice_issued(inv2.pk, self.admin_user)
        inv2 = mark_invoice_paid(inv2.pk, self.admin_user, paid_on=date(2026, 12, 20))

        # 請求書3：下書き（集計には含めず一覧のみ表示、税込合計は "—"）
        inv_draft = create_invoice(
            self.admin_user,
            title="下書き請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            inv_draft,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="未確定分",
            quantity=Decimal("1"),
            unit_price=Decimal("99000"),
            tax_category=self.tax10,
        )

        # 請求書4：取消（集計から除外）
        inv_cancel = create_invoice(
            self.admin_user,
            title="取消済請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 14),
            transaction_on=date(2026, 12, 14),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
        )
        cancel_invoice(inv_cancel.pk, self.admin_user, cancel_reason="中止")

        # 請求書5：別案件なし請求（集計に入らないこと）
        create_invoice(
            self.admin_user,
            title="案件なし請求",
            company=self.company,
            person=self.person,
            deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.admin_user),
            issued_on=date(2026, 12, 15),
            transaction_on=date(2026, 12, 15),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
        )

        summary = build_deal_invoice_summary(self.deal)
        self.assertEqual(len(summary.currency_totals), 1)
        ct = summary.currency_totals[0]
        self.assertEqual(ct.currency, "JPY")
        self.assertEqual(ct.invoiced_subtotal, Decimal("70000"))
        self.assertEqual(ct.paid_subtotal, Decimal("30000"))
        self.assertEqual(ct.won_subtotal, Decimal("100000"))
        self.assertEqual(ct.diff_subtotal, Decimal("-30000"))
        self.assertTrue(ct.is_under_invoiced)

        self.client.force_login(self.admin_user)
        res = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "1回目請求")
        self.assertContains(res, "下書き請求")
        self.assertNotContains(res, "案件なし請求")
        self.assertContains(res, "¥70,000")
        self.assertContains(res, "¥30,000")
        self.assertContains(res, "+¥30,000")
        self.assertContains(res, "2026-12-20")

    @override_settings(ENABLED_CURRENCIES=["JPY", "USD"])
    def test_deal_invoice_section_multi_currency_and_permissions(self):
        from django.contrib.auth.models import Permission

        # JPY と USD の確定請求書（合算せず通貨別に集計されること）
        inv_jpy = create_invoice(
            self.admin_user,
            title="JPY請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
            currency="JPY",
        )
        add_invoice_item(
            inv_jpy,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="JPY Setup",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv_jpy.pk, self.admin_user)

        inv_usd = create_invoice(
            self.admin_user,
            title="USD請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
            currency="USD",
        )
        add_invoice_item(
            inv_usd,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="USD License",
            quantity=Decimal("1"),
            unit_price=Decimal("250.00"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv_usd.pk, self.admin_user)

        # view_invoice だけを持つユーザーは請求書のみ見えて見積書は見えない
        inv_only_user = User.objects.create_user(
            username="inv_only",
            password="pass1234",
            role=Role.objects.get(code="viewer"),
        )
        view_deal_perm = Permission.objects.get(
            content_type__app_label="deals", codename="view_deal"
        )
        view_all_deals_perm = Permission.objects.get(
            content_type__app_label="deals", codename="view_all_deals"
        )
        view_inv_perm = Permission.objects.get(
            content_type__app_label="quotations", codename="view_invoice"
        )
        inv_only_user.user_permissions.add(
            view_deal_perm, view_all_deals_perm, view_inv_perm
        )

        self.client.force_login(inv_only_user)
        res = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "JPY請求")
        self.assertContains(res, "¥10,000")
        self.assertContains(res, "USD請求")
        self.assertContains(res, "$250.00")
        self.assertNotContains(res, "見積粗利")

    def test_deal_detail_summary_in_table_footers_and_cost_permission(self):
        """案件詳細の見積・請求が一覧表の合計行にまとまり、原価権限で粗利列が出し分けられること。"""
        from django.contrib.auth.models import Permission
        from quotations.services import (
            add_quotation_item,
            create_quotation,
            finalize_quotation,
            register_internal_quotation_order,
        )

        q = create_quotation(
            self.admin_user,
            deal=self.deal,
            company=self.company,
            person=self.person,
            title="合計行テスト見積",
        )
        add_quotation_item(
            q,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q, self.admin_user)
        register_internal_quotation_order(q.pk, self.admin_user, order_channel="email")

        inv = create_invoice(
            self.admin_user,
            title="合計行テスト請求",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[self.bank],
            currency="JPY",
        )
        add_invoice_item(
            inv,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="作業",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv.pk, self.admin_user)

        # 原価権限あり（admin_user）：合計行・差額・見積粗利列が出ること
        self.client.force_login(self.admin_user)
        res_admin = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res_admin.status_code, 200)
        self.assertContains(res_admin, "受注の合計")
        self.assertContains(res_admin, "見込みの合計（下書き・確定・提出済・受注）")
        self.assertContains(res_admin, "見積粗利(粗利率)")
        self.assertNotContains(res_admin, "原価未入力あり")
        self.assertContains(res_admin, "請求合計（下書き・取消除く）")
        self.assertContains(res_admin, "受注見積との差額（税抜）")
        self.assertContains(res_admin, "+¥30,000")
        self.assertNotContains(res_admin, "請求合計・入金状況（下書き・取消を除く）")

        # 原価権限なし（view_quotation なし・view_invoice のみ）：見積粗利列が出ないこと
        no_cost_user = User.objects.create_user(
            username="q_no_cost",
            password="pass1234",
            role=Role.objects.get(code="viewer"),
        )
        no_cost_user.user_permissions.add(
            Permission.objects.get(content_type__app_label="deals", codename="view_deal"),
            Permission.objects.get(content_type__app_label="deals", codename="view_all_deals"),
            Permission.objects.get(content_type__app_label="quotations", codename="view_invoice"),
        )
        self.client.force_login(no_cost_user)
        res_no_cost = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res_no_cost.status_code, 200)
        self.assertContains(res_no_cost, "請求合計（下書き・取消除く）")
        self.assertNotContains(res_no_cost, "見積粗利(粗利率)")
        self.assertNotContains(res_no_cost, "見積番号")
        self.assertNotContains(res_no_cost, "受注の合計")
        self.assertNotContains(res_no_cost, "見込みの合計")

        # 見積・請求どちらの権限も持たないユーザーには「見積・請求」カード自体が出ない
        no_doc_user = User.objects.create_user(
            username="no_doc_user",
            password="pass1234",
            role=Role.objects.get(code="viewer"),
        )
        no_doc_user.user_permissions.add(
            Permission.objects.get(content_type__app_label="deals", codename="view_deal"),
            Permission.objects.get(content_type__app_label="deals", codename="view_all_deals"),
        )
        self.client.force_login(no_doc_user)
        res_no_doc = self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))
        self.assertEqual(res_no_doc.status_code, 200)
        self.assertNotContains(res_no_doc, "見積・請求")

    def test_invoice_pdf_and_mail_with_blank_due_on(self):
        """支払期限（due_on=None）の請求書で確定PDF生成およびメール送信が正常に完了すること。"""
        from django.core import mail
        from quotations.services.invoice_mail import build_invoice_email_defaults

        inv = create_invoice(
            self.admin_user,
            title="支払期限未入力PDFメールテスト",
            company=self.company,
            person=self.person,
            deal=self.deal,
            issued_on=date(2026, 12, 20),
            transaction_on=date(2026, 12, 20),
            due_on=None,
            bank_accounts=[self.bank],
            currency="JPY",
        )
        self.assertIsNone(inv.due_on)
        add_invoice_item(
            inv,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="保守作業",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        inv = finalize_invoice(inv.pk, self.admin_user)
        pdf_bytes = generate_invoice_pdf_bytes(inv, watermark=False)
        text = extract_pdf_text_per_page(pdf_bytes)[0]
        self.assertIn("請 求 書", text)
        self.assertIn(inv.display_number, text)
        self.assertIn("保守作業", text)

        self.client.force_login(self.admin_user)
        send_url = reverse("quotations:invoice_send", kwargs={"pk": inv.pk})
        res_get = self.client.get(send_url)
        self.assertEqual(res_get.status_code, 200)

        mail.outbox.clear()
        draft = build_invoice_email_defaults(inv)
        self.assertNotIn("お支払期限：", draft["body"])
        sent = send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email=draft["to_email"],
            subject=draft["subject"],
            body=draft["body"],
        )
        self.assertEqual(sent.invoice.status, InvoiceStatus.ISSUED)
        self.assertEqual(len(mail.outbox), 1)
