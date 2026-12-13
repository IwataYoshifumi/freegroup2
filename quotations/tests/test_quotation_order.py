"""Step 4a（受注の社内部分・Web発注サービス・受注取り消し・受付記録PDF再生成・案件連動）のテスト。"""

import base64
from datetime import date, timedelta
from decimal import Decimal
import io
import re
import shutil
import tempfile
from unittest.mock import patch
import zlib

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from activities.models import Activity
from attachments.models import Attachment
from attachments.services import delete_attachment
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealUser, Stage
from persons.models import Person
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    OrderChannel,
    Quotation,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    add_quotation_item,
    build_order_receipt_pdf_filename,
    cancel_quotation,
    cancel_quotation_order,
    create_quotation,
    finalize_quotation,
    generate_order_receipt_pdf_bytes,
    get_canonical_order_receipt_attachment,
    lose_quotation,
    mark_quotation_submitted,
    regenerate_order_receipt_pdf,
    register_internal_quotation_order,
    register_web_quotation_order,
)

from quotations.tests.test_quotation_pdf import extract_pdf_text_per_page

User = get_user_model()


def _safe_decode_pdf_stream(hdr: bytes, raw: bytes) -> bytes:
    """/Length を優先してバイナリ Flate ストリーム末尾バイト欠損を防ぐデコーダ。"""
    len_m = re.search(rb"/Length\s+(\d+)", hdr)
    b = raw[: int(len_m.group(1))] if len_m else raw.rstrip(b"\r\n")
    if b"/ASCII85Decode" in hdr:
        b = b.strip()
        if not b.endswith(b"~>"):
            b += b"~>"
        b = base64.a85decode(b"<~" + b, adobe=True)
    if b"/FlateDecode" in hdr:
        b = zlib.decompress(b)
    return b


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    with patch(
        "quotations.tests.test_quotation_pdf._decode_pdf_stream",
        side_effect=_safe_decode_pdf_stream,
    ):
        return "\n".join(extract_pdf_text_per_page(pdf_bytes))


class QuotationOrderStep4aTests(TestCase):
    """Step 4a 受注サービス・画面・取り消し・受付記録PDF・案件連動テスト。"""

    @classmethod
    def setUpTestData(cls):
        from accounts.models import Role

        role_sales = Role.objects.get(code="sales")
        role_viewer = Role.objects.get(code="viewer")

        cls.sales_a = User.objects.create_user(
            username="qorder_sales_a",
            password="pw",
            email="sales_a@example.jp",
            role=role_sales,
        )
        cls.sales_a.groups.add(*role_sales.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="qorder_sales_b",
            password="pw",
            email="sales_b@example.jp",
            role=role_sales,
        )
        cls.sales_b.groups.add(*role_sales.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="qorder_viewer",
            password="pw",
            email="viewer@example.jp",
            role=role_viewer,
        )
        cls.viewer_u.groups.add(*role_viewer.default_groups.all())

        # 見積の編集権限はあるが案件の編集権限がない利用者（§17-1280）
        cls.quote_editor_no_deal = User.objects.create_user(
            username="qorder_quote_editor_nodeal",
            password="pw",
            email="editor_nodeal@example.jp",
            role=role_viewer,
        )
        cls.quote_editor_no_deal.groups.add(*role_viewer.default_groups.all())
        cls.quote_editor_no_deal.user_permissions.add(
            Permission.objects.get(
                codename="change_quotation", content_type__app_label="quotations"
            ),
            Permission.objects.get(
                codename="view_all_deals", content_type__app_label="deals"
            ),
        )

        # 帳票管理者（案件編集権限なし）
        cls.doc_admin_no_deal = User.objects.create_user(
            username="qorder_doc_admin",
            password="pw",
            email="doc_admin@example.jp",
        )
        cls.doc_admin_no_deal.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(
            organization="株式会社発注顧客",
            address="東京都渋谷区発注1-2-3",
        )
        cls.person = Person.objects.create(status=Person.Status.ACTIVE)
        cls.contact = Contact.objects.create(
            person=cls.person,
            company=cls.company,
            full_name="佐藤 発注",
            email="sato@customer.example.jp",
            status=Contact.Status.PRIMARY,
        )
        cls.person.primary_contact = cls.contact
        cls.person.save(update_fields=["primary_contact"])

        cls.deal = Deal.objects.create(
            name="受注連動テスト案件",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
        )
        DealUser.objects.create(deal=cls.deal, user=cls.viewer_u, can_edit=False)

        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.tax_usd = (
            TaxCategory.objects.filter(is_active=True)
            .exclude(kind="taxable")
            .first()
            or cls.tax10
        )

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="fg2_q4a_test_")
        self.override = override_settings(
            PROTECTED_MEDIA_ROOT=self.temp_dir,
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            DEFAULT_FROM_EMAIL="noreply@example.jp",
            SITE_URL="https://crm.example.jp",
            ENABLED_CURRENCIES=["JPY", "USD"],
        )
        self.override.enable()
        mail.outbox.clear()

        profile = CompanyProfile.load()
        profile.company_name = "自社テスト商事株式会社"
        profile.email = "company-fallback@example.jp"
        profile.email_signature = "自社テスト商事株式会社\n営業部"
        profile.save()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_finalized_quote(
        self,
        *,
        deal=None,
        valid_until=date(2027, 12, 31),
        currency="JPY",
        unit_price=Decimal("50000"),
        title="受注テスト見積",
        creator=None,
        submitted=False,
    ):
        actor = creator or self.sales_a
        issued_on = min(date(2026, 12, 13), valid_until) if valid_until else date(2026, 12, 13)
        q = create_quotation(
            actor,
            deal=deal,
            company=self.company,
            person=self.person,
            title=title,
            issued_on=issued_on,
            valid_until=valid_until,
            currency=currency,
        )
        add_quotation_item(
            q,
            actor,
            item_type=DocumentItemType.DETAIL,
            name="導入作業一式",
            quantity=Decimal("1"),
            unit="式",
            unit_price=unit_price,
            cost_unit_price=Decimal("20000"),
            tax_category=self.tax10 if currency == "JPY" else self.tax_usd,
        )
        q = finalize_quotation(q, actor)
        if submitted:
            q = mark_quotation_submitted(q, actor)
        return q

    def test_internal_order_registration_permissions_warnings_attachment_and_double_prevent(self):
        """社内受注登録の権限・初期値・未来日時拒否・失効/クローズ警告・手動添付・活動・ログ・二重拒否。"""
        q = self._create_finalized_quote(deal=self.deal)
        reg_url = reverse("quotations:quotation_register_order", kwargs={"pk": q.pk})

        # 閲覧のみ・他ユーザー・見積編集可でも案件編集不可のユーザーは 403（§17-1280）
        for denied_user in (self.viewer_u, self.sales_b, self.quote_editor_no_deal):
            self.client.force_login(denied_user)
            self.assertEqual(self.client.get(reg_url).status_code, 403)
            self.assertEqual(
                self.client.post(
                    reg_url,
                    {
                        "order_channel": OrderChannel.FAX,
                        "closed_at": "2026-12-13T10:00",
                    },
                ).status_code,
                403,
            )

        # 失効＋クローズ済み案件でも、編集権限があれば警告付きで開いて登録できる（§8.3）
        expired_deal = Deal.objects.create(
            name="失注済みテスト案件",
            company=self.company,
            owner=self.sales_a,
            stage=Stage.LOST,
            closed_at=date(2026, 12, 10),
            lost_reason="他社決定",
        )
        q_warn = self._create_finalized_quote(
            deal=expired_deal,
            valid_until=date(2020, 1, 31),
            title="遅れて届いた注文書見積",
        )
        warn_url = reverse("quotations:quotation_register_order", kwargs={"pk": q_warn.pk})

        self.client.force_login(self.sales_a)
        res_get = self.client.get(warn_url)
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, "有効期限を過ぎています")
        self.assertContains(res_get, "失注")
        self.assertEqual(res_get.context["form"].initial["orderer_name"], "佐藤 発注")

        # 未来の日時は拒否
        future_str = (timezone.localtime() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        res_future = self.client.post(
            warn_url,
            {
                "order_channel": OrderChannel.FAX,
                "closed_at": future_str,
                "orderer_name": "佐藤 発注",
            },
        )
        self.assertEqual(res_future.status_code, 200)
        self.assertContains(res_future, "未来の日時")

        # 危険拡張子の添付は拒否
        bad_file = SimpleUploadedFile("virus.exe", b"MZ...", content_type="application/octet-stream")
        res_bad_file = self.client.post(
            warn_url,
            {
                "order_channel": OrderChannel.FAX,
                "closed_at": timezone.localtime().replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M"),
                "orderer_name": "佐藤 発注",
                "attachment": bad_file,
            },
        )
        self.assertEqual(res_bad_file.status_code, 200)
        self.assertContains(res_bad_file, "セキュリティ上の理由")

        # Web 経路は社内受注サービスからは指定不可
        with self.assertRaises(ValidationError):
            register_internal_quotation_order(
                q_warn,
                self.sales_a,
                order_channel=OrderChannel.WEB,
            )

        # 正常登録（注文書PDFを手動添付）
        order_pdf = SimpleUploadedFile("order_fax.pdf", b"%PDF-1.4\nfax", content_type="application/pdf")
        closed_local = (timezone.localtime() - timedelta(hours=1)).replace(second=0, microsecond=0)
        res_ok = self.client.post(
            warn_url,
            {
                "order_channel": OrderChannel.FAX,
                "closed_at": closed_local.strftime("%Y-%m-%dT%H:%M"),
                "orderer_name": "佐藤 部長",
                "customer_order_number": "PO-FAX-99",
                "attachment": order_pdf,
            },
            follow=True,
        )
        self.assertRedirects(res_ok, reverse("quotations:quotation_detail", kwargs={"pk": q_warn.pk}))

        q_warn.refresh_from_db()
        self.assertEqual(q_warn.status, QuotationStatus.WON)
        self.assertEqual(q_warn.order_channel, OrderChannel.FAX)
        self.assertEqual(q_warn.orderer_name, "佐藤 部長")
        self.assertEqual(q_warn.customer_order_number, "PO-FAX-99")
        self.assertIsNone(q_warn.order_ip)
        self.assertIsNone(q_warn.submitted_at)
        self.assertEqual(q_warn.closed_at, closed_local)

        # 社内受注では受付記録PDFは作られず、添付ファイルは手動扱い（auto_generated_kind=""）
        self.assertIsNone(get_canonical_order_receipt_attachment(q_warn))
        manual_att = q_warn.attachments.get(original_filename="order_fax.pdf")
        self.assertEqual(manual_att.auto_generated_kind, "")
        self.assertEqual(manual_att.uploaded_by, self.sales_a)
        delete_attachment(manual_att, self.sales_a)  # 手動扱いなので削除可能

        # 活動（その他・受信・件名「受注（社内）<番号>」・実施者=案件オーナー）と操作ログ quotation_won
        act = Activity.objects.get(quotation=q_warn)
        self.assertEqual(act.activity_type, Activity.ActivityType.OTHER)
        self.assertEqual(act.direction, Activity.Direction.INCOMING)
        self.assertEqual(act.title, f"受注（社内）{q_warn.display_number}")
        self.assertEqual(act.user, self.sales_a)
        self.assertEqual(act.deal, expired_deal)

        log = ActionLog.objects.filter(action="quotation_won", object_id=str(q_warn.pk)).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.user, self.sales_a)

        # メールは送信されない
        self.assertEqual(len(mail.outbox), 0)

        # 二重受注（サービス直呼び）は拒否される
        with self.assertRaises(ValidationError):
            register_internal_quotation_order(
                q_warn,
                self.sales_a,
                order_channel=OrderChannel.EMAIL,
            )

    def test_web_order_service_receipt_pdf_activity_emails_and_resilience(self):
        """Web受注の時刻・宛先不変・受付記録PDF・活動・操作ログ・メール（on_commit・代替順）・失敗耐性。"""
        # 1. 失効見積・クローズ済み案件・アーカイブ案件は Web 発注不可
        q_exp = self._create_finalized_quote(deal=self.deal, valid_until=date(2020, 1, 1))
        with self.assertRaises(ValidationError):
            register_web_quotation_order(
                q_exp,
                orderer_name="発注者",
                orderer_email="o@example.jp",
                order_ip="203.0.113.10",
            )

        archived_deal = Deal.objects.create(
            name="アーカイブ案件",
            company=self.company,
            owner=self.sales_a,
            is_archived=True,
        )
        q_arch = self._create_finalized_quote(deal=archived_deal)
        with self.assertRaises(ValidationError):
            register_web_quotation_order(
                q_arch,
                orderer_name="発注者",
                orderer_email="o@example.jp",
                order_ip="203.0.113.10",
            )

        # 2. 正常な Web 受注（on_commit でメール送信、宛先会社は不変）
        q = self._create_finalized_quote(deal=self.deal, submitted=True)
        orig_company_id = q.company_id
        orig_recipient_name = q.recipient_name

        with self.captureOnCommitCallbacks(execute=True):
            result = register_web_quotation_order(
                q,
                orderer_name="高橋 花子",
                orderer_organization="株式会社別社名 開発部",
                orderer_email="hanako@client.example.jp",
                orderer_phone="03-9999-0000",
                customer_order_number="WEB-PO-123",
                orderer_comment="よろしくお願いします",
                order_ip="203.0.113.55",
            )

        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.WON)
        self.assertEqual(q.order_channel, OrderChannel.WEB)
        self.assertEqual(q.orderer_organization, "株式会社別社名 開発部")
        self.assertEqual(q.company_id, orig_company_id)
        self.assertEqual(q.recipient_name, orig_recipient_name)
        self.assertEqual(q.order_ip, "203.0.113.55")
        self.assertIsNotNone(q.closed_at)

        # 受付記録 PDF が自動保存され、元の受付日時・IP・発注者・金額が含まれる
        rec_att = result.receipt_attachment
        self.assertIsNotNone(rec_att)
        self.assertFalse(result.receipt_pdf_error)
        self.assertIsNone(rec_att.uploaded_by)
        self.assertEqual(rec_att.auto_generated_kind, Attachment.AutoGeneratedKind.ORDER_RECEIPT)
        self.assertEqual(rec_att.original_filename, build_order_receipt_pdf_filename(q))
        self.assertGreaterEqual(rec_att.created_at, q.closed_at)
        self.assertEqual(get_canonical_order_receipt_attachment(q), rec_att)
        with rec_att.file.open("rb") as fp:
            pdf_text = _extract_pdf_text(fp.read())
        self.assertIn(q.display_number, pdf_text)
        self.assertIn("203.0.113.55", pdf_text)
        self.assertIn("高橋 花子", pdf_text)

        # 活動（実施者=案件オーナー、created_by=None）＋操作ログ（user=None）
        self.assertIsNotNone(result.activity)
        self.assertEqual(result.activity.title, f"受注（Web）{q.display_number}")
        self.assertEqual(result.activity.user, self.sales_a)
        self.assertIsNone(result.activity.created_by)
        web_log = ActionLog.objects.filter(
            action="quotation_web_ordered", object_id=str(q.pk)
        ).first()
        self.assertIsNotNone(web_log)
        self.assertIsNone(web_log.user)

        # メール 2 通（お客様向け受付確認＝社内URLなし／社内向け受注通知＝社内URLあり）
        self.assertEqual(len(mail.outbox), 2)
        cust_mail, internal_mail = mail.outbox[0], mail.outbox[1]
        self.assertEqual(cust_mail.to, ["hanako@client.example.jp"])
        self.assertNotIn("/quotations/", cust_mail.body)
        self.assertEqual(cust_mail.attachments, [])
        self.assertEqual(internal_mail.to, ["sales_a@example.jp"])
        self.assertIn(
            reverse("quotations:quotation_detail", kwargs={"pk": q.pk}),
            internal_mail.body,
        )
        self.assertEqual(internal_mail.attachments, [])

        # 二重受注（Web 2回目・社内）はいずれも拒否
        with self.assertRaises(ValidationError):
            register_web_quotation_order(
                q, orderer_name="別", orderer_email="b@example.jp"
            )

        # 3. 受注通知の宛先代替順と送信失敗耐性（案件オーナーのメール空 → 自社設定メール、案件なし → 作成者 → 自社設定メール）
        mail.outbox.clear()
        owner_no_email = User.objects.create_user(
            username="owner_no_email", password="pw", email=""
        )
        deal_no_owner_email = Deal.objects.create(
            name="オーナーメール空案件", company=self.company, owner=owner_no_email
        )
        q_fallback_profile = self._create_finalized_quote(
            deal=deal_no_owner_email, creator=self.doc_admin_no_deal
        )
        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q_fallback_profile,
                orderer_name="顧客A",
                orderer_email="cust_a@example.jp",
            )
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].to, ["company-fallback@example.jp"])

        # 案件なしの見積 → 作成者のメールへ
        mail.outbox.clear()
        q_nodeal = self._create_finalized_quote(deal=None, creator=self.sales_b)
        with self.captureOnCommitCallbacks(execute=True):
            res_nodeal = register_web_quotation_order(
                q_nodeal,
                orderer_name="顧客B",
                orderer_email="cust_b@example.jp",
            )
        self.assertEqual(res_nodeal.activity.user, self.sales_b)
        self.assertIsNone(res_nodeal.activity.deal)
        self.assertEqual(mail.outbox[1].to, ["sales_b@example.jp"])

        # 案件なし・作成者なし・自社設定メール空 → 社内通知送らずエラーログ、活動は作成者なし（user=None）で作成、PDF生成失敗やメール失敗でも受注成功
        mail.outbox.clear()
        profile = CompanyProfile.load()
        profile.email = ""
        profile.save()
        q_no_actor = self._create_finalized_quote(deal=None, creator=self.doc_admin_no_deal)
        Quotation.objects.filter(pk=q_no_actor.pk).update(created_by=None)

        with (
            patch(
                "quotations.services.quotation_order.generate_order_receipt_pdf_bytes",
                side_effect=RuntimeError("PDF crash"),
            ),
            patch(
                "quotations.services.quotation_order.send_mail_safely",
                return_value=False,
            ),
            self.assertLogs("quotations.services.quotation_order", level="ERROR") as order_logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            res_resilient = register_web_quotation_order(
                q_no_actor,
                orderer_name="顧客C",
                orderer_email="cust_c@example.jp",
            )
        q_no_actor.refresh_from_db()
        self.assertEqual(q_no_actor.status, QuotationStatus.WON)
        self.assertTrue(res_resilient.receipt_pdf_error)
        self.assertIsNone(res_resilient.receipt_attachment)
        self.assertIsNotNone(res_resilient.activity)
        self.assertIsNone(res_resilient.activity.user)
        self.assertTrue(any("PDF" in m or "通知メール" in m for m in order_logs.output))

        # 4. 活動作成が ValidationError 等で失敗しても受注は成功すること（§8.4）
        q_act_fail = self._create_finalized_quote(deal=self.deal)
        with (
            patch.object(Activity, "full_clean", side_effect=ValidationError("必須不足")),
            self.assertLogs("quotations.services.quotation_order", level="ERROR") as act_logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            res_act_fail = register_web_quotation_order(
                q_act_fail,
                orderer_name="顧客D",
                orderer_email="cust_d@example.jp",
            )
        q_act_fail.refresh_from_db()
        self.assertEqual(q_act_fail.status, QuotationStatus.WON)
        self.assertTrue(res_act_fail.activity_error)
        self.assertIsNone(res_act_fail.activity)
        self.assertTrue(any("活動記録作成に失敗" in m for m in act_logs.output))

    def test_cancel_order_clears_order_fields_and_preserves_attachments_and_deal(self):
        """受注の取り消しで戻り先分岐（確定/提出済）・項目消去・添付保持・案件不変・理由必須を検証。"""
        # 1. 提出済経由で Web 受注 → 取り消すと提出済に戻る
        q_sub = self._create_finalized_quote(deal=self.deal, submitted=True)
        orig_submitted_at = q_sub.submitted_at
        orig_token = q_sub.order_token
        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q_sub,
                orderer_name="山中 太郎",
                orderer_organization="株式会社山中",
                orderer_email="yamanaka@example.jp",
                orderer_phone="03-0000-1111",
                customer_order_number="Y-100",
                orderer_comment="至急",
                order_ip="198.51.100.7",
            )
        # 手動添付も追加＋案件を受注に変更しておく
        manual_att = Attachment.objects.create(
            quotation=q_sub,
            uploaded_by=self.sales_a,
            original_filename="manual_po.txt",
            file=SimpleUploadedFile("manual_po.txt", b"po"),
            memo="注文書控え",
        )
        self.deal.stage = Stage.WON
        self.deal.closed_at = date(2026, 12, 13)
        self.deal.save(update_fields=["stage", "closed_at"])

        cancel_url = reverse("quotations:quotation_cancel_order", kwargs={"pk": q_sub.pk})
        # 権限なしは 403
        self.client.force_login(self.viewer_u)
        self.assertEqual(self.client.get(cancel_url).status_code, 403)
        self.client.force_login(self.quote_editor_no_deal)
        self.assertEqual(self.client.post(cancel_url, {"reason": "x"}).status_code, 403)

        self.client.force_login(self.sales_a)
        res_get_sub = self.client.get(cancel_url)
        self.assertEqual(res_get_sub.status_code, 200)
        self.assertContains(res_get_sub, "状態を「提出済」に戻し")
        # 理由空は拒否
        res_empty = self.client.post(cancel_url, {"reason": "   "})
        self.assertEqual(res_empty.status_code, 200)
        self.assertContains(res_empty, "取り消し理由は必須")

        res_ok = self.client.post(cancel_url, {"reason": "顧客の誤発注による取り消し"}, follow=True)
        self.assertRedirects(res_ok, reverse("quotations:quotation_detail", kwargs={"pk": q_sub.pk}))

        q_sub.refresh_from_db()
        self.assertEqual(q_sub.status, QuotationStatus.SUBMITTED)
        self.assertEqual(q_sub.submitted_at, orig_submitted_at)
        self.assertEqual(q_sub.order_token, orig_token)
        self.assertIsNone(q_sub.closed_at)
        self.assertEqual(q_sub.orderer_name, "")
        self.assertEqual(q_sub.orderer_organization, "")
        self.assertEqual(q_sub.orderer_email, "")
        self.assertEqual(q_sub.orderer_phone, "")
        self.assertEqual(q_sub.customer_order_number, "")
        self.assertEqual(q_sub.orderer_comment, "")
        self.assertEqual(q_sub.order_channel, "")
        self.assertIsNone(q_sub.order_ip)

        # 受付記録PDFと手動添付は残り、案件のステージも戻らない
        self.assertTrue(
            q_sub.attachments.filter(
                auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT
            ).exists()
        )
        self.assertTrue(Attachment.objects.filter(pk=manual_att.pk).exists())
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.stage, Stage.WON)

        cancel_log = ActionLog.objects.filter(
            action="quotation_order_cancelled", object_id=str(q_sub.pk)
        ).first()
        self.assertIsNotNone(cancel_log)
        self.assertEqual(cancel_log.note, "顧客の誤発注による取り消し")

        # 2. 確定（未提出）から直接社内受注 → 取り消し画面は「確定」と表示、取り消すと確定に戻る
        q_fin = self._create_finalized_quote(deal=self.deal, submitted=False)
        register_internal_quotation_order(
            q_fin,
            self.sales_a,
            order_channel=OrderChannel.PHONE,
            orderer_name="鈴木",
        )
        res_get_fin = self.client.get(
            reverse("quotations:quotation_cancel_order", kwargs={"pk": q_fin.pk})
        )
        self.assertEqual(res_get_fin.status_code, 200)
        self.assertContains(res_get_fin, "状態を「確定」に戻し")
        q_fin = cancel_quotation_order(q_fin, self.sales_a, reason="電話番号違い")
        self.assertEqual(q_fin.status, QuotationStatus.FINALIZED)
        self.assertIsNone(q_fin.submitted_at)

    def test_regenerate_order_receipt_pdf_conditions_and_boundary(self):
        """発注受付記録PDFの再生成条件（取消後の再発注・同値境界・社内受注不可・重複不可・原本日時維持）。"""
        q = self._create_finalized_quote(deal=self.deal)
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        regen_url = reverse("quotations:quotation_regenerate_order_receipt", kwargs={"pk": q.pk})

        # 1回目の Web 受注で受付記録 PDF が作られる
        with self.captureOnCommitCallbacks(execute=True):
            res1 = register_web_quotation_order(
                q,
                orderer_name="初回発注者",
                orderer_email="first@example.jp",
                order_ip="203.0.113.1",
            )
        rec1 = res1.receipt_attachment
        self.assertIsNotNone(rec1)

        # 受付記録が既にある時は詳細ボタン非表示＆再生成拒否
        self.client.force_login(self.sales_a)
        res_detail_has = self.client.get(detail_url)
        self.assertNotContains(res_detail_has, regen_url)
        with self.assertRaises(ValidationError):
            regenerate_order_receipt_pdf(q, self.sales_a)

        # 受注取り消し後に 2回目の Web 受注が入り、その 2回目で PDF 生成が失敗した場合
        # （1回目の受付記録が残っていても、2回目の受注日時以降の記録が無ければ作り直し対象になる §8.5）
        cancel_quotation_order(q, self.sales_a, reason="再発注のため")
        past_t1 = timezone.now() - timedelta(minutes=10)
        Attachment.objects.filter(pk=rec1.pk).update(created_at=past_t1)

        with (
            patch(
                "quotations.services.quotation_order.generate_order_receipt_pdf_bytes",
                side_effect=RuntimeError("一時失敗"),
            ),
            self.assertLogs("quotations.services.quotation_order", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            res2 = register_web_quotation_order(
                q,
                orderer_name="再発注者",
                orderer_email="second@example.jp",
                order_ip="203.0.113.2",
            )
        self.assertTrue(res2.receipt_pdf_error)
        q.refresh_from_db()
        self.assertIsNone(get_canonical_order_receipt_attachment(q))

        # 編集権限なしは 403、編集権限ありには詳細に作り直しボタンが出る
        self.client.force_login(self.viewer_u)
        self.assertNotContains(self.client.get(detail_url), regen_url)
        self.assertEqual(self.client.post(regen_url).status_code, 403)

        self.client.force_login(self.sales_a)
        self.assertContains(self.client.get(detail_url), regen_url)

        # 作り直し実行：元の受付日時と新作成日が印字され、ログが記録され、以降はボタンが消える
        res_regen = self.client.post(regen_url, follow=True)
        self.assertRedirects(res_regen, detail_url)
        self.assertNotContains(res_regen, regen_url)

        rec2 = get_canonical_order_receipt_attachment(q)
        self.assertIsNotNone(rec2)
        self.assertNotEqual(rec2.pk, rec1.pk)
        self.assertEqual(rec2.uploaded_by, self.sales_a)
        with rec2.file.open("rb") as fp:
            pdf_text = _extract_pdf_text(fp.read())
        self.assertIn("203.0.113.2", pdf_text)
        self.assertIn("再発注者", pdf_text)
        local_closed = timezone.localtime(q.closed_at)
        self.assertIn(local_closed.strftime("%Y年%m月%d日 %H:%M:%S"), pdf_text)
        today = timezone.localdate()
        self.assertIn(f"作成日：{today.year}年{today.month}月{today.day}日", pdf_text)

        self.assertTrue(
            ActionLog.objects.filter(
                action="quotation_order_receipt_regenerated", object_id=str(q.pk)
            ).exists()
        )

        # 同時刻境界（Attachment.created_at == quotation.closed_at）でも「正」として認識される（§17-1294）
        Attachment.objects.filter(pk=rec2.pk).update(created_at=q.closed_at)
        self.assertEqual(get_canonical_order_receipt_attachment(q), rec2)
        with self.assertRaises(ValidationError):
            regenerate_order_receipt_pdf(q, self.sales_a)

    def test_deal_won_lost_confirmation_and_amount_apply_integration(self):
        """受注・失注後の案件連動確認（出る/出ない条件・権限・アーカイブ・close_deal日付型）と案件金額反映。"""
        # 1. 失注案件に紐づく見積が受注 → 案件編集権限ありには「案件を受注にしますか」が出る
        self.deal.stage = Stage.LOST
        self.deal.closed_at = date(2026, 12, 10)
        self.deal.lost_reason = "一時失注"
        self.deal.save(update_fields=["stage", "closed_at", "lost_reason"])

        q_jpy = self._create_finalized_quote(deal=self.deal, currency="JPY", unit_price=Decimal("100000"))
        order_dt = (timezone.localtime() - timedelta(days=1)).replace(second=0, microsecond=0)
        register_internal_quotation_order(
            q_jpy,
            self.sales_a,
            order_channel=OrderChannel.EMAIL,
            closed_at=order_dt,
            orderer_name="佐藤",
        )
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q_jpy.pk})
        close_won_url = reverse("deals:deal_close_won", kwargs={"pk": self.deal.pk})

        # 閲覧のみ・帳票管理者（案件編集不可）には出ない
        self.client.force_login(self.viewer_u)
        self.assertNotContains(self.client.get(detail_url), close_won_url)
        self.assertEqual(self.client.post(close_won_url, {"quotation_id": q_jpy.pk}).status_code, 403)
        self.client.force_login(self.doc_admin_no_deal)
        self.assertNotContains(self.client.get(detail_url), close_won_url)

        # 案件編集権限ありには出る → 押下すると close_deal（Date型）が呼ばれ lost_reason が消える
        self.client.force_login(self.sales_a)
        res_detail = self.client.get(detail_url)
        self.assertContains(res_detail, "案件を受注にしますか")
        self.assertContains(res_detail, close_won_url)

        res_close_won = self.client.post(
            close_won_url,
            {"quotation_id": str(q_jpy.pk), "next": detail_url},
            follow=True,
        )
        self.assertRedirects(res_close_won, detail_url)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.stage, Stage.WON)
        self.assertEqual(self.deal.closed_at, timezone.localtime(order_dt).date())
        self.assertEqual(self.deal.lost_reason, "")
        self.assertNotContains(res_close_won, close_won_url)  # 案件も受注になったので消える

        # 2. 案件詳細に「受注した見積の合計を金額に反映」ボタン＋外貨注記＋既存の数値金額からの反映（§11.3）
        self.deal.amount = Decimal("50000")
        self.deal.save(update_fields=["amount"])
        q_jpy_2 = self._create_finalized_quote(
            deal=self.deal, currency="JPY", unit_price=Decimal("25000"), title="追加JPY見積"
        )
        register_internal_quotation_order(
            q_jpy_2, self.sales_a, order_channel=OrderChannel.PHONE
        )
        q_usd = self._create_finalized_quote(deal=self.deal, currency="USD", unit_price=Decimal("500.00"))
        register_internal_quotation_order(
            q_usd, self.sales_a, order_channel=OrderChannel.OTHER
        )
        deal_detail_url = reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})
        apply_url = reverse("deals:deal_apply_quotation_amount", kwargs={"pk": self.deal.pk})

        self.client.force_login(self.viewer_u)
        self.assertNotContains(self.client.get(deal_detail_url), apply_url)
        self.assertEqual(self.client.post(apply_url).status_code, 403)

        self.client.force_login(self.sales_a)
        res_deal = self.client.get(deal_detail_url)
        self.assertContains(res_deal, "受注した見積の合計を金額に反映")
        self.assertContains(res_deal, "円以外の見積があるため")

        res_apply = self.client.post(apply_url, {"next": deal_detail_url}, follow=True)
        self.assertRedirects(res_apply, deal_detail_url)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.amount, 125000)
        amt_log = ActionLog.objects.filter(
            action="deal_amount_applied", object_id=str(self.deal.pk)
        ).first()
        self.assertIsNotNone(amt_log)
        self.assertEqual(amt_log.data["old_amount"], "50000")
        self.assertEqual(amt_log.data["new_amount"], "125000")

        # 3. 失注見積の「案件を失注にしますか」（他の有効見積あり→出ない／なし→出る・失注理由引継）
        open_deal = Deal.objects.create(
            name="失注連動用オープン案件",
            company=self.company,
            owner=self.sales_a,
            stage=Stage.QUOTATION,
        )
        q1 = self._create_finalized_quote(deal=open_deal, title="見積1")
        q2 = self._create_finalized_quote(deal=open_deal, title="見積2")
        q1 = lose_quotation(q1, self.sales_a, lost_reason="予算見送り")
        q1_detail = reverse("quotations:quotation_detail", kwargs={"pk": q1.pk})
        close_lost_url = reverse("deals:deal_close_lost", kwargs={"pk": open_deal.pk})

        # q2 が確定（有効）なので出ない
        self.assertNotContains(self.client.get(q1_detail), close_lost_url)

        # q2 を取消にすると有効見積がなくなり表示される
        cancel_quotation(q2, self.sales_a)
        res_q1 = self.client.get(q1_detail)
        self.assertContains(res_q1, "案件を失注にしますか")
        self.assertContains(res_q1, close_lost_url)

        res_close_lost = self.client.post(
            close_lost_url,
            {"quotation_id": str(q1.pk), "next": q1_detail},
            follow=True,
        )
        self.assertRedirects(res_close_lost, q1_detail)
        open_deal.refresh_from_db()
        self.assertEqual(open_deal.stage, Stage.LOST)
        self.assertEqual(open_deal.lost_reason, "予算見送り")

        # 4. アーカイブ済み案件ではボタンが出ず「案件がアーカイブされています」のみ出る
        open_deal.is_archived = True
        open_deal.save(update_fields=["is_archived"])
        q3 = self._create_finalized_quote(deal=open_deal, title="見積3")
        register_internal_quotation_order(q3, self.sales_a, order_channel=OrderChannel.FAX)
        q3_detail = reverse("quotations:quotation_detail", kwargs={"pk": q3.pk})
        res_arch = self.client.get(q3_detail)
        self.assertContains(res_arch, "案件がアーカイブされています")
        self.assertNotContains(res_arch, reverse("deals:deal_close_won", kwargs={"pk": open_deal.pk}))
        self.client.post(reverse("deals:deal_close_won", kwargs={"pk": open_deal.pk}), {"quotation_id": str(q3.pk)})
        open_deal.refresh_from_db()
        self.assertEqual(open_deal.stage, Stage.LOST)
