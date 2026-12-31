"""Step 4a（受注の社内部分・Web発注サービス・受注取り消し・履歴スナップショット・案件連動）のテスト。"""

from datetime import date, timedelta
from decimal import Decimal
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import NoReverseMatch, reverse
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
    cancel_quotation,
    cancel_quotation_order,
    create_quotation,
    finalize_quotation,
    lose_quotation,
    mark_quotation_submitted,
    register_internal_quotation_order,
    register_web_quotation_order,
)
from permissions.test_helpers import create_restricted_deal_list, create_test_deal, create_test_person

User = get_user_model()


class QuotationOrderStep4aTests(TestCase):
    """Step 4a 受注サービス・画面・取り消し・操作ログ全項目記録・案件連動テスト。"""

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
        cls.person = create_test_person(status=Person.Status.ACTIVE)
        cls.contact = Contact.objects.create(
            person=cls.person,
            company=cls.company,
            full_name="佐藤 発注",
            email="sato@customer.example.jp",
            status=Contact.Status.PRIMARY,
        )
        cls.person.primary_contact = cls.contact
        cls.person.save(update_fields=["primary_contact"])

        cls.deal = create_test_deal(
            name="受注連動テスト案件",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
            deal_list=create_restricted_deal_list(cls.sales_a),
        )
        DealUser.objects.create(deal=cls.deal, user=cls.viewer_u, can_edit=False)
        DealUser.objects.create(deal=cls.deal, user=cls.quote_editor_no_deal, can_edit=False)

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
        from permissions.test_helpers import get_or_create_test_quotation_list

        actor = creator or self.sales_a
        issued_on = min(date(2026, 12, 13), valid_until) if valid_until else date(2026, 12, 13)
        q = create_quotation(
            actor,
            deal=deal,
            quotation_list=(
                None
                if deal is not None
                else get_or_create_test_quotation_list(created_by=actor)
            ),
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
        expired_deal = create_test_deal(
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
        self.assertFalse(
            q_warn.attachments.filter(
                auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT
            ).exists()
        )
        manual_att = q_warn.attachments.get(original_filename="order_fax.pdf")
        self.assertEqual(manual_att.auto_generated_kind, "")
        self.assertEqual(manual_att.uploaded_by, self.sales_a)
        delete_attachment(manual_att, self.sales_a)  # 手動扱いなので削除可能

        # 自動の活動記録は作成されず、操作ログ quotation_won に受付全項目が記録される
        self.assertEqual(Activity.objects.count(), 0)

        log = ActionLog.objects.filter(action="quotation_won", object_id=str(q_warn.pk)).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.user, self.sales_a)
        self.assertEqual(log.data["order_channel"], OrderChannel.FAX)
        self.assertEqual(log.data["closed_at"], closed_local.isoformat())
        self.assertEqual(log.data["orderer_name"], "佐藤 部長")
        self.assertEqual(log.data["orderer_organization"], "")
        self.assertEqual(log.data["orderer_email"], "")
        self.assertEqual(log.data["orderer_phone"], "")
        self.assertEqual(log.data["orderer_comment"], "")
        self.assertEqual(log.data["customer_order_number"], "PO-FAX-99")
        self.assertEqual(log.data["order_ip"], "")
        self.assertEqual(log.data["recipient_name"], q_warn.recipient_name)
        self.assertEqual(log.data["recipient_address"], q_warn.recipient_address)
        self.assertEqual(log.data["recipient_title"], q_warn.recipient_title)
        self.assertEqual(log.data["subtotal"], str(q_warn.subtotal))
        self.assertEqual(log.data["tax_amount"], str(q_warn.tax_amount))
        self.assertEqual(log.data["total"], str(q_warn.total))
        self.assertEqual(log.data["currency"], q_warn.currency)

        # メールは送信されない
        self.assertEqual(len(mail.outbox), 0)

        # 二重受注（サービス直呼び）は拒否される
        with self.assertRaises(ValidationError):
            register_internal_quotation_order(
                q_warn,
                self.sales_a,
                order_channel=OrderChannel.EMAIL,
            )

    def test_web_order_service_no_receipt_pdf_action_log_emails_and_resilience(self):
        """Web受注の時刻・宛先不変・受付記録PDF非生成・操作ログ全項目記録・メール・失敗耐性。"""
        # 1. 失効見積・クローズ済み案件・アーカイブ案件は Web 発注不可
        q_exp = self._create_finalized_quote(deal=self.deal, valid_until=date(2020, 1, 1))
        with self.assertRaises(ValidationError):
            register_web_quotation_order(
                q_exp,
                orderer_name="発注者",
                orderer_email="o@example.jp",
                order_ip="203.0.113.10",
            )

        archived_deal = create_test_deal(
            name="アーカイブ案件",
            company=self.company,
            owner=self.sales_a,
            is_archived=False,
        )
        q_arch = self._create_finalized_quote(deal=archived_deal)
        archived_deal.is_archived = True
        archived_deal.save(update_fields=["is_archived"])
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

        # Web 発注でも受付記録 PDF は自動作成されない
        self.assertFalse(
            q.attachments.filter(
                auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT
            ).exists()
        )
        self.assertFalse(hasattr(result, "receipt_attachment"))
        self.assertFalse(hasattr(result, "receipt_pdf_error"))

        # 自動の活動記録は作成されず、操作ログ（user=None）に受付内容全項目が記録される
        self.assertIsNone(result.activity)
        self.assertFalse(result.activity_error)
        self.assertEqual(Activity.objects.count(), 0)
        web_log = ActionLog.objects.filter(
            action="quotation_web_ordered", object_id=str(q.pk)
        ).first()
        self.assertIsNotNone(web_log)
        self.assertIsNone(web_log.user)
        self.assertEqual(web_log.data["closed_at"], q.closed_at.isoformat())
        self.assertEqual(web_log.data["order_channel"], OrderChannel.WEB)
        self.assertEqual(web_log.data["orderer_name"], "高橋 花子")
        self.assertEqual(web_log.data["orderer_organization"], "株式会社別社名 開発部")
        self.assertEqual(web_log.data["orderer_email"], "hanako@client.example.jp")
        self.assertEqual(web_log.data["orderer_phone"], "03-9999-0000")
        self.assertEqual(web_log.data["customer_order_number"], "WEB-PO-123")
        self.assertEqual(web_log.data["orderer_comment"], "よろしくお願いします")
        self.assertEqual(web_log.data["order_ip"], "203.0.113.55")
        self.assertEqual(web_log.data["recipient_name"], q.recipient_name)
        self.assertEqual(web_log.data["recipient_address"], q.recipient_address)
        self.assertEqual(web_log.data["recipient_title"], q.recipient_title)
        self.assertEqual(web_log.data["subtotal"], str(q.subtotal))
        self.assertEqual(web_log.data["tax_amount"], str(q.tax_amount))
        self.assertEqual(web_log.data["total"], str(q.total))
        self.assertEqual(web_log.data["currency"], q.currency)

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
        sales_role = self.sales_a.role
        owner_no_email = User.objects.create_user(
            username="owner_no_email", password="pw", email="", role=sales_role
        )
        owner_no_email.groups.add(*sales_role.default_groups.all())
        deal_no_owner_email = create_test_deal(
            name="オーナーメール空案件", company=self.company, owner=owner_no_email
        )
        q_fallback_profile = self._create_finalized_quote(
            deal=deal_no_owner_email, creator=owner_no_email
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
        self.assertIsNone(res_nodeal.activity)
        self.assertFalse(res_nodeal.activity_error)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(mail.outbox[1].to, ["sales_b@example.jp"])

        # 案件なし・見積オーナーのメール空・自社設定メール空 → 社内通知送らずエラーログ、メール失敗でも受注成功
        mail.outbox.clear()
        profile = CompanyProfile.load()
        profile.email = ""
        profile.save()
        q_no_actor = self._create_finalized_quote(deal=None, creator=owner_no_email)
        Quotation.objects.filter(pk=q_no_actor.pk).update(created_by=None)

        with (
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
        self.assertIsNone(res_resilient.activity)
        self.assertFalse(res_resilient.activity_error)
        self.assertTrue(any("通知メール" in m or "確認メール" in m for m in order_logs.output))

        # 4. Web 受注でも自動の活動記録は作られないこと
        q_act_fail = self._create_finalized_quote(deal=self.deal)
        with self.captureOnCommitCallbacks(execute=True):
            res_act_fail = register_web_quotation_order(
                q_act_fail,
                orderer_name="顧客D",
                orderer_email="cust_d@example.jp",
            )
        q_act_fail.refresh_from_db()
        self.assertEqual(q_act_fail.status, QuotationStatus.WON)
        self.assertFalse(res_act_fail.activity_error)
        self.assertIsNone(res_act_fail.activity)
        self.assertEqual(Activity.objects.count(), 0)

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
        # 既存の旧受付記録PDF（作成済みデータ相当）および手動添付も追加＋案件を受注に変更しておく
        legacy_receipt = Attachment.objects.create(
            quotation=q_sub,
            auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT,
            uploaded_by=None,
            original_filename="発注受付記録_旧.pdf",
            file=SimpleUploadedFile("legacy_receipt.pdf", b"%PDF-1.4\nlegacy"),
            memo="過去の自動保存",
        )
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
        self.assertContains(res_get_sub, "取り消し理由は履歴（操作ログ）に残り")
        self.assertNotContains(res_get_sub, "発注受付記録PDFや")
        # 理由空は拒否
        res_empty = self.client.post(cancel_url, {"reason": "   "})
        self.assertEqual(res_empty.status_code, 200)
        self.assertContains(res_empty, "取り消し理由は必須")

        q_sub.refresh_from_db()
        expected_closed_iso = q_sub.closed_at.isoformat()
        expected_recipient_name = q_sub.recipient_name
        expected_recipient_addr = q_sub.recipient_address
        expected_recipient_title = q_sub.recipient_title
        expected_subtotal = str(q_sub.subtotal)
        expected_tax = str(q_sub.tax_amount)
        expected_total = str(q_sub.total)
        expected_currency = q_sub.currency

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

        # 作成済みの旧受付記録PDFと手動添付は残り、旧受付記録PDFは引き続き削除不可、案件のステージも戻らない
        self.assertTrue(Attachment.objects.filter(pk=legacy_receipt.pk).exists())
        with self.assertRaises(ValidationError):
            delete_attachment(legacy_receipt, self.sales_a)
        self.assertTrue(Attachment.objects.filter(pk=manual_att.pk).exists())
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.stage, Stage.WON)

        cancel_log = ActionLog.objects.filter(
            action="quotation_order_cancelled", object_id=str(q_sub.pk)
        ).first()
        self.assertIsNotNone(cancel_log)
        self.assertEqual(cancel_log.note, "顧客の誤発注による取り消し")
        self.assertEqual(cancel_log.data["reason"], "顧客の誤発注による取り消し")
        self.assertEqual(cancel_log.data["closed_at"], expected_closed_iso)
        self.assertEqual(cancel_log.data["order_channel"], OrderChannel.WEB)
        self.assertEqual(cancel_log.data["orderer_name"], "山中 太郎")
        self.assertEqual(cancel_log.data["orderer_organization"], "株式会社山中")
        self.assertEqual(cancel_log.data["orderer_email"], "yamanaka@example.jp")
        self.assertEqual(cancel_log.data["orderer_phone"], "03-0000-1111")
        self.assertEqual(cancel_log.data["customer_order_number"], "Y-100")
        self.assertEqual(cancel_log.data["orderer_comment"], "至急")
        self.assertEqual(cancel_log.data["order_ip"], "198.51.100.7")
        self.assertEqual(cancel_log.data["recipient_name"], expected_recipient_name)
        self.assertEqual(cancel_log.data["recipient_address"], expected_recipient_addr)
        self.assertEqual(cancel_log.data["recipient_title"], expected_recipient_title)
        self.assertEqual(cancel_log.data["subtotal"], expected_subtotal)
        self.assertEqual(cancel_log.data["tax_amount"], expected_tax)
        self.assertEqual(cancel_log.data["total"], expected_total)
        self.assertEqual(cancel_log.data["currency"], expected_currency)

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

    def test_order_cancel_and_reorder_preserves_history_and_removes_regenerate_url(self):
        """受付記録PDF再生成URL/導線が削除され、受注→取消→再登録後も双方の受付内容が履歴から確認できること。"""
        q = self._create_finalized_quote(deal=self.deal)
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        history_url = reverse("quotations:quotation_history", kwargs={"pk": q.pk})

        with self.assertRaises(NoReverseMatch):
            reverse("quotations:quotation_regenerate_order_receipt", kwargs={"pk": q.pk})

        # 1回目の Web 受注（受付記録PDFは作られない）
        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q,
                orderer_name="初回発注太郎",
                orderer_organization="株式会社初回テスト 営業部",
                orderer_email="first@example.jp",
                orderer_phone="03-1111-2222",
                customer_order_number="PO-FIRST-001",
                orderer_comment="初回コメント備考",
                order_ip="203.0.113.10",
            )
        self.assertFalse(
            q.attachments.filter(
                auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT
            ).exists()
        )

        self.client.force_login(self.sales_a)
        res_detail_first = self.client.get(detail_url)
        self.assertNotContains(res_detail_first, "発注受付記録 PDF を作り直す")

        # 受注を取り消してから、別内容で再登録（社内メール受注）
        cancel_quotation_order(q, self.sales_a, reason="担当者交代による取消")
        reorder_dt = (timezone.localtime() - timedelta(minutes=15)).replace(
            second=0, microsecond=0
        )
        register_internal_quotation_order(
            q,
            self.sales_a,
            order_channel=OrderChannel.EMAIL,
            closed_at=reorder_dt,
            orderer_name="再登録花子",
            customer_order_number="PO-SECOND-002",
        )

        # 詳細画面の履歴・履歴一覧画面の両方で、編集できる人（sales_a）には全項目が表示され、
        # 編集できない人（viewer_u）には発注者メール・発注者電話・接続元IPのみ非表示になること
        self.client.force_login(self.sales_a)
        for target_url in (detail_url, history_url):
            res_ed = self.client.get(target_url)
            self.assertEqual(res_ed.status_code, 200)
            self.assertContains(res_ed, "qt-history-details")
            self.assertContains(res_ed, "初回発注太郎")
            self.assertContains(res_ed, "株式会社初回テスト 営業部")
            self.assertContains(res_ed, "first@example.jp")
            self.assertContains(res_ed, "03-1111-2222")
            self.assertContains(res_ed, "PO-FIRST-001")
            self.assertContains(res_ed, "初回コメント備考")
            self.assertContains(res_ed, "203.0.113.10")
            self.assertContains(res_ed, "担当者交代による取消")
            self.assertContains(res_ed, "再登録花子")
            self.assertContains(res_ed, "PO-SECOND-002")
            self.assertContains(res_ed, q.recipient_name)
            self.assertContains(res_ed, q.recipient_title)

        self.client.force_login(self.viewer_u)
        for target_url in (detail_url, history_url):
            res_vw = self.client.get(target_url)
            self.assertEqual(res_vw.status_code, 200)
            self.assertContains(res_vw, "qt-history-details")
            self.assertContains(res_vw, "初回発注太郎")
            self.assertContains(res_vw, "株式会社初回テスト 営業部")
            self.assertContains(res_vw, "PO-FIRST-001")
            self.assertContains(res_vw, "初回コメント備考")
            self.assertContains(res_vw, "担当者交代による取消")
            self.assertContains(res_vw, "再登録花子")
            self.assertContains(res_vw, "PO-SECOND-002")
            self.assertNotContains(res_vw, "first@example.jp")
            self.assertNotContains(res_vw, "03-1111-2222")
            self.assertNotContains(res_vw, "203.0.113.10")
            self.assertNotContains(res_vw, "接続元IP")

        self.client.force_login(self.sales_b)
        self.assertEqual(self.client.get(history_url).status_code, 403)

    def test_deal_won_lost_no_auto_stage_change_and_amount_apply_integration(self):
        """見積の受注・失注で案件ステージが自動変更されないこと（手動クローズ維持）と案件金額反映を検証。"""
        # 1. 失注・オープン案件に紐づく見積を受注にしても、案件ステージは自動変更されず、見積詳細に提案バナーも出ない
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

        self.deal.refresh_from_db()
        self.assertEqual(self.deal.stage, Stage.LOST)

        self.client.force_login(self.sales_a)
        res_detail = self.client.get(detail_url)
        self.assertEqual(res_detail.status_code, 200)
        self.assertNotContains(res_detail, "案件を受注にしますか")

        # 案件側の専用クローズフォーム経由で手動受注するとステージが WON になる（amount は上書きされない）
        self.deal.amount = Decimal("50000")
        self.deal.save(update_fields=["amount"])
        res_close = self.client.post(
            reverse("deals:deal_close", kwargs={"pk": self.deal.pk}),
            {
                "stage": Stage.WON,
                "closed_at": timezone.localtime(order_dt).date().isoformat(),
                "lost_reason": "",
            },
            follow=True,
        )
        self.assertEqual(res_close.status_code, 200)
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.stage, Stage.WON)
        self.assertEqual(self.deal.lost_reason, "")
        self.assertEqual(self.deal.amount, Decimal("50000"))

        # 2. 案件詳細に「見積の合計を金額に反映」ボタン＋外貨注記＋受注見積のみの反映
        q_jpy_2 = self._create_finalized_quote(
            deal=self.deal, currency="JPY", unit_price=Decimal("25000"), title="追加JPY確定見積"
        )
        q_jpy_lost = self._create_finalized_quote(
            deal=self.deal, currency="JPY", unit_price=Decimal("90000"), title="失注除外見積"
        )
        lose_quotation(q_jpy_lost, self.sales_a, lost_reason="競合敗退")
        q_jpy_cancel = self._create_finalized_quote(
            deal=self.deal, currency="JPY", unit_price=Decimal("80000"), title="取消除外見積"
        )
        cancel_quotation(q_jpy_cancel, self.sales_a)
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
        self.assertContains(res_deal, "受注した見積の合計金額を反映")
        self.assertContains(res_deal, "円以外の受注見積があるため")

        res_apply = self.client.post(apply_url, {"next": deal_detail_url}, follow=True)
        self.assertRedirects(res_apply, deal_detail_url)
        self.assertContains(
            res_apply,
            "円建ての受注見積の税抜合計 ¥100,000 を案件金額に反映しました。",
        )
        self.assertNotContains(res_apply, "失注・取消除く")
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.amount, 100000)
        # 差額がなくなった後は「受注した見積の合計金額を反映」ボタンが非表示になること
        self.assertNotContains(res_apply, "受注した見積の合計金額を反映")
        amt_log = ActionLog.objects.filter(
            action="deal_amount_applied", object_id=str(self.deal.pk)
        ).first()
        self.assertIsNotNone(amt_log)
        self.assertEqual(amt_log.data["old_amount"], "50000")
        self.assertEqual(amt_log.data["new_amount"], "100000")

        # 3. オープン案件に紐づく見積を失注・取消にしても、案件ステージは自動変更されず提案バナーも出ない
        open_deal = create_test_deal(
            name="失注非連動オープン案件",
            company=self.company,
            owner=self.sales_a,
            stage=Stage.QUOTATION,
        )
        q1 = self._create_finalized_quote(deal=open_deal, title="見積1")
        q2 = self._create_finalized_quote(deal=open_deal, title="見積2")
        q1 = lose_quotation(q1, self.sales_a, lost_reason="予算見送り")
        cancel_quotation(q2, self.sales_a)
        open_deal.refresh_from_db()
        self.assertEqual(open_deal.stage, Stage.QUOTATION)
        res_q1 = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": q1.pk}))
        self.assertEqual(res_q1.status_code, 200)
        self.assertNotContains(res_q1, "案件を失注にしますか")
