"""Step 3d（見積メール送付・提出済・案件ステージ変更提案・案件詳細「見積・請求」区画）の統合テスト。"""

from datetime import date, timedelta
from decimal import Decimal
import re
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

from actionlogs.models import ActionLog
from activities.models import Activity
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealUser, Stage
from deals.services import change_deal_stage
from persons.models import Person
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    add_overhead_item,
    add_quotation_item,
    build_deal_quotation_summary,
    build_quotation_email_defaults,
    build_quotation_pdf_filename,
    build_quotation_public_order_url_text,
    cancel_quotation,
    create_quotation,
    finalize_quotation,
    lose_quotation,
    revise_quotation,
    send_quotation_email,
    unfinalize_quotation,
)
from quotations.views.quotation_views import QuotationSendMailView
from permissions.test_helpers import create_restricted_deal_list, create_test_deal, create_test_person

User = get_user_model()


class QuotationSendAndDealSectionTests(TestCase):
    """見積書メール送付・提出済・ステージ変更提案・案件詳細見積区画テスト（§6.5 / §11.1 / §11.4）。"""

    @classmethod
    def setUpTestData(cls):
        from accounts.models import Role

        role_sales = Role.objects.get(code="sales")
        role_viewer = Role.objects.get(code="viewer")

        cls.sales_a = User.objects.create_user(
            username="qsend_sales_a", password="pw", role=role_sales
        )
        cls.sales_a.groups.add(*role_sales.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="qsend_sales_b", password="pw", role=role_sales
        )
        cls.sales_b.groups.add(*role_sales.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="qsend_viewer", password="pw", role=role_viewer
        )
        cls.viewer_u.groups.add(*role_viewer.default_groups.all())

        # 案件は見られるが見積閲覧権限を持たないユーザー
        cls.deal_only_u = User.objects.create_user(
            username="qsend_deal_only", password="pw", role=role_viewer
        )
        cls.deal_only_u.user_permissions.add(
            Permission.objects.get(codename="view_deal", content_type__app_label="deals")
        )

        # 帳票管理者（案件編集権限なし）
        cls.doc_admin_no_deal = User.objects.create_user(
            username="qsend_doc_admin", password="pw", role=role_viewer
        )
        cls.doc_admin_no_deal.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(
            organization="株式会社メールテスト顧客",
            address="東京都港区テスト1-1",
        )
        cls.person = create_test_person(status=Person.Status.ACTIVE)
        cls.contact = Contact.objects.create(
            person=cls.person,
            company=cls.company,
            full_name="高橋 窓口",
            email="takahashi@example.co.jp",
            status=Contact.Status.PRIMARY,
        )
        cls.person.primary_contact = cls.contact
        cls.person.save(update_fields=["primary_contact"])

        cls.deal_early = create_test_deal(
            name="初期商談テスト案件",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.INITIAL_MEETING,
            deal_list=create_restricted_deal_list(
                cls.sales_a,
                extra_viewers=(cls.viewer_u, cls.deal_only_u, cls.sales_b),
            ),
        )
        DealUser.objects.create(deal=cls.deal_early, user=cls.viewer_u, can_edit=False)
        DealUser.objects.create(deal=cls.deal_early, user=cls.deal_only_u, can_edit=False)

        cls.tax10 = TaxCategory.objects.get(is_default=True)

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="fg2_q3d_test_")
        self.override = override_settings(
            PROTECTED_MEDIA_ROOT=self.temp_dir,
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            DEFAULT_FROM_EMAIL="noreply@example.jp",
        )
        self.override.enable()
        mail.outbox.clear()

        profile = CompanyProfile.load()
        profile.company_name = "自社テスト商事株式会社"
        profile.email_signature = "自社テスト商事株式会社\n営業部\nTEL: 03-1111-2222"
        profile.save()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_finalized_quote(
        self,
        *,
        deal=None,
        issued_on=date(2026, 12, 13),
        valid_until=date(2027, 1, 31),
        currency="JPY",
        unit_price=Decimal("10000"),
        cost_unit_price=Decimal("6000"),
        title="送付テスト見積",
        creator=None,
    ):
        from permissions.test_helpers import get_or_create_test_quotation_list

        actor = creator or self.sales_a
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
            name="サーバー構築",
            quantity=Decimal("1"),
            unit="式",
            unit_price=unit_price,
            cost_unit_price=cost_unit_price,
            tax_category=self.tax10,
        )
        return finalize_quotation(q, actor)

    @override_settings(DEBUG=True)
    def test_send_mail_success_resend_failure_lock_and_expired_with_debug_true(self):
        """同期メール送付・再送・失敗ロールバック・活動失敗耐性・二重防止・失効警告・非ATOMIC設定・DEBUG=True。"""
        # ビューが non_atomic_requests であること
        self.assertTrue(getattr(QuotationSendMailView.dispatch, "_non_atomic_requests", False))
        self.assertEqual(build_quotation_public_order_url_text(None), "")

        q = self._create_finalized_quote(deal=self.deal_early)
        send_url = reverse("quotations:quotation_send", kwargs={"pk": q.pk})
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})

        # 閲覧のみ・他ユーザーは 403
        self.client.force_login(self.viewer_u)
        self.assertEqual(self.client.get(send_url).status_code, 403)
        self.client.force_login(self.sales_b)
        self.assertEqual(self.client.get(send_url).status_code, 403)

        # GET: 初期値（宛先メール・見積番号・件名・税込合計・有効期限・自社署名・PDF添付名）
        self.client.force_login(self.sales_a)
        res_before_detail = self.client.get(detail_url)
        self.assertEqual(res_before_detail.status_code, 200)
        self.assertNotContains(res_before_detail, "提出日時")

        res_get = self.client.get(send_url)
        self.assertEqual(res_get.status_code, 200)
        initial = res_get.context["form"].initial
        self.assertEqual(initial["to_email"], "takahashi@example.co.jp")
        self.assertIn(q.display_number, initial["subject"])
        self.assertIn(q.title, initial["subject"])
        self.assertIn("¥11,000", initial["body"])
        self.assertIn("2027年01月31日", initial["body"])
        self.assertIn("自社テスト商事株式会社", initial["body"])
        self.assertContains(res_get, build_quotation_pdf_filename(q))

        # 発注確認ページ URL 接続点のフックが有効化された場合は本文に含まれること
        with patch(
            "quotations.services.quotation_mail.build_quotation_public_order_url_text",
            return_value="発注確認ページ: https://example.jp/q/dummy/",
        ):
            hooked = build_quotation_email_defaults(q)
            self.assertIn("https://example.jp/q/dummy/", hooked["body"])

        # 1. 送信失敗（send_mail_safely=False / 例外発生）→ エラーログ記録・状態・提出日時不変・印解除・操作ログなし
        with (
            patch("quotations.services.quotation_mail.send_mail_safely", return_value=False),
            self.assertLogs("quotations.services.quotation_mail", level="ERROR") as mail_svc_logs,
        ):
            res_fail = self.client.post(
                send_url,
                {
                    "to_email": "takahashi@example.co.jp",
                    "subject": initial["subject"],
                    "body": initial["body"],
                },
            )
        self.assertEqual(res_fail.status_code, 200)
        self.assertContains(res_fail, "メールの送信に失敗しました")
        self.assertTrue(any(str(q.pk) in msg for msg in mail_svc_logs.output))
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)
        self.assertIsNone(q.submitted_at)
        self.assertIsNone(q.mail_sending_at)
        self.assertFalse(ActionLog.objects.filter(action="quotation_sent").exists())
        self.assertEqual(Activity.objects.count(), 0)

        with (
            patch("common.mail.get_connection", side_effect=ConnectionRefusedError("SMTP refused")),
            self.assertLogs("common.mail", level="ERROR") as common_mail_logs,
            self.assertLogs("quotations.services.quotation_mail", level="ERROR"),
        ):
            res_smtp_fail = self.client.post(
                send_url,
                {
                    "to_email": "takahashi@example.co.jp",
                    "subject": initial["subject"],
                    "body": initial["body"],
                },
            )
        self.assertEqual(res_smtp_fail.status_code, 200)
        self.assertContains(res_smtp_fail, "メールの送信に失敗しました")
        self.assertTrue(any("ConnectionRefusedError" in msg for msg in common_mail_logs.output))
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)
        self.assertIsNone(q.submitted_at)
        self.assertIsNone(q.mail_sending_at)

        # 2. 送付中の印（5分以内）がある間は二重送付を拒否、5分超過は無効として許可
        q.mail_sending_at = timezone.now() - timedelta(minutes=2)
        q.save(update_fields=["mail_sending_at"])
        with self.assertRaises(ValidationError):
            send_quotation_email(
                q,
                self.sales_a,
                to_email="takahashi@example.co.jp",
                subject="二重防止",
                body="本文",
            )
        self.assertEqual(len(mail.outbox), 0)

        q.mail_sending_at = timezone.now() - timedelta(minutes=6)
        q.save(update_fields=["mail_sending_at"])

        # 3. 送信成功（確定 → 提出済）＋添付 PDF＋活動記録＋操作ログ quotation_sent/submitted
        res_ok = self.client.post(
            send_url,
            {
                "to_email": "client-override@example.co.jp",
                "subject": initial["subject"],
                "body": initial["body"],
            },
            follow=True,
        )
        self.assertRedirects(res_ok, detail_url)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)
        self.assertIsNotNone(q.submitted_at)
        self.assertIsNone(q.mail_sending_at)
        first_submitted_at = q.submitted_at
        submitted_str = timezone.localtime(first_submitted_at).strftime("%Y-%m-%d %H:%M")
        self.assertRegex(
            res_ok.content.decode("utf-8"),
            rf"<dt[^>]*>提出日時</dt>\s*<dd[^>]*>{re.escape(submitted_str)}</dd>",
        )

        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]
        self.assertEqual(sent_msg.to, ["client-override@example.co.jp"])
        self.assertEqual(len(sent_msg.attachments), 1)
        att_fname, att_bytes, att_mime = sent_msg.attachments[0]
        self.assertEqual(att_fname, build_quotation_pdf_filename(q))
        self.assertEqual(att_mime, "application/pdf")
        self.assertTrue(att_bytes.startswith(b"%PDF-"))

        self.assertEqual(Activity.objects.count(), 0)

        self.assertEqual(ActionLog.objects.filter(action="quotation_sent").count(), 1)
        sent_log = ActionLog.objects.get(action="quotation_sent")
        self.assertEqual(sent_log.data.get("to_email"), "client-override@example.co.jp")
        self.assertEqual(ActionLog.objects.filter(action="quotation_submitted").count(), 1)
        history_res = self.client.get(
            reverse("quotations:quotation_history", kwargs={"pk": q.pk})
        )
        self.assertContains(history_res, "宛先: client-override@example.co.jp")

        # 送信だけでは案件ステージは自動で変わらないこと
        self.deal_early.refresh_from_db()
        self.assertEqual(self.deal_early.stage, Stage.INITIAL_MEETING)

        # 4. 提出済からの再送 → 状態・submitted_at 不変、メール・quotation_sent のみ増える
        res_resend_get = self.client.get(send_url)
        self.assertContains(res_resend_get, "すでに提出済み")
        res_resend = self.client.post(
            send_url,
            {
                "to_email": "takahashi@example.co.jp",
                "subject": initial["subject"],
                "body": initial["body"],
            },
            follow=True,
        )
        self.assertEqual(res_resend.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)
        self.assertEqual(q.submitted_at, first_submitted_at)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(ActionLog.objects.filter(action="quotation_sent").count(), 2)
        self.assertEqual(ActionLog.objects.filter(action="quotation_submitted").count(), 1)

        # 5. 失効見積は警告表示付きで送付可能／自動活動は作成されず操作ログのみ記録
        q_exp = self._create_finalized_quote(
            deal=None,
            issued_on=date(2020, 1, 1),
            valid_until=date(2020, 1, 31),
            title="失効済送付テスト",
            creator=self.sales_a,
        )
        exp_send_url = reverse("quotations:quotation_send", kwargs={"pk": q_exp.pk})
        self.assertContains(self.client.get(exp_send_url), "有効期限")

        res_act_err = self.client.post(
            exp_send_url,
            {
                "to_email": "takahashi@example.co.jp",
                "subject": "失効送付",
                "body": "本文",
            },
            follow=True,
        )
        self.assertEqual(res_act_err.status_code, 200)
        q_exp.refresh_from_db()
        self.assertEqual(q_exp.status, QuotationStatus.SUBMITTED)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(
            ActionLog.objects.filter(
                action="quotation_sent", object_id=str(q_exp.pk)
            ).count(),
            1,
        )

        # 6. 送信中に別操作で状態が変わっていた場合は状態・提出日時を上書きせず警告付きで完了
        q_conc = self._create_finalized_quote(deal=None, title="並行状態変化テスト")

        def _fake_send_and_unfinalize(**kwargs):
            from django.core.mail import EmailMessage

            EmailMessage(
                subject=kwargs["subject"],
                body=kwargs["body"],
                to=list(kwargs["to"]) if not isinstance(kwargs["to"], str) else [kwargs["to"]],
            ).send()
            unfinalize_quotation(q_conc, self.sales_a)
            return True

        with patch(
            "quotations.services.quotation_mail.send_mail_safely",
            side_effect=_fake_send_and_unfinalize,
        ):
            conc_result = send_quotation_email(
                q_conc,
                self.sales_a,
                to_email="c@example.com",
                subject="件名",
                body="本文",
            )
        self.assertTrue(conc_result.status_changed_concurrently)
        q_conc.refresh_from_db()
        self.assertEqual(q_conc.status, QuotationStatus.DRAFT)
        self.assertIsNone(q_conc.submitted_at)
        self.assertIsNone(q_conc.mail_sending_at)
        self.assertEqual(
            ActionLog.objects.filter(action="quotation_sent", object_id=str(q_conc.pk)).count(),
            1,
        )

    def test_activity_performer_fallback_created_by_and_acting_user(self):
        """案件なし見積送付で自動活動は作られず、操作ログの操作者が記録されること。"""
        q_creator = self._create_finalized_quote(
            deal=None, creator=self.sales_a, title="作成者実施者テスト"
        )
        res1 = send_quotation_email(
            q_creator,
            self.doc_admin_no_deal,
            to_email="a@example.com",
            subject="件名",
            body="本文",
        )
        self.assertIsNone(res1.activity)
        self.assertFalse(res1.activity_error)
        self.assertEqual(Activity.objects.count(), 0)
        log1 = ActionLog.objects.filter(
            action="quotation_sent", object_id=str(q_creator.pk)
        ).first()
        self.assertIsNotNone(log1)
        self.assertEqual(log1.user, self.doc_admin_no_deal)

        q_no_creator = self._create_finalized_quote(
            deal=None, creator=self.sales_a, title="作成者空テスト"
        )
        q_no_creator.created_by = None
        q_no_creator.save(update_fields=["created_by"])
        res2 = send_quotation_email(
            q_no_creator,
            self.doc_admin_no_deal,
            to_email="b@example.com",
            subject="件名",
            body="本文",
        )
        self.assertIsNone(res2.activity)
        self.assertFalse(res2.activity_error)
        self.assertEqual(Activity.objects.count(), 0)
        log2 = ActionLog.objects.filter(
            action="quotation_sent", object_id=str(q_no_creator.pk)
        ).first()
        self.assertIsNotNone(log2)
        self.assertEqual(log2.user, self.doc_admin_no_deal)

    def test_mark_submitted_without_email_and_deal_stage_suggestion_permissions(self):
        """メールなし「提出済にする」・案件ステージ変更提案の表示条件と権限制御（§6.5 / §11.1）。"""
        deal_stage = create_test_deal(
            name="ステージ提案案件",
            company=self.company,
            owner=self.sales_a,
            stage=Stage.NEEDS_ANALYSIS,
        )
        DealUser.objects.create(deal=deal_stage, user=self.viewer_u, can_edit=False)

        q = self._create_finalized_quote(deal=deal_stage, title="提出済ステージ確認")
        mark_url = reverse("quotations:quotation_mark_submitted", kwargs={"pk": q.pk})
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        stage_url = reverse("deals:deal_change_stage", kwargs={"pk": deal_stage.pk})

        # viewer は「提出済にする」403
        self.client.force_login(self.viewer_u)
        self.assertEqual(self.client.post(mark_url).status_code, 403)

        # sales_a がメールなしで「提出済にする」
        self.client.force_login(self.sales_a)
        res_mark = self.client.post(mark_url, follow=True)
        self.assertRedirects(res_mark, detail_url)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Activity.objects.count(), 0)
        self.assertEqual(ActionLog.objects.filter(action="quotation_submitted").count(), 1)
        self.assertEqual(ActionLog.objects.filter(action="quotation_sent").count(), 0)

        # 提出済にしても案件ステージは自動変更されず、見積詳細にステージ変更提案バナーも出ない
        deal_stage.refresh_from_db()
        self.assertEqual(deal_stage.stage, Stage.NEEDS_ANALYSIS)
        self.assertNotContains(res_mark, "「見積提示」に変更しますか")
        self.assertNotContains(res_mark, stage_url)

        # 案件編集権限のない viewer_u からの手動ステージ変更は 403（詳細表示は可）
        self.client.force_login(self.viewer_u)
        res_other = self.client.get(detail_url)
        self.assertEqual(res_other.status_code, 200)
        self.assertNotContains(res_other, "「見積提示」に変更しますか")
        self.assertEqual(
            self.client.post(stage_url, {"stage": Stage.QUOTATION}).status_code,
            403,
        )
        # ACL 権限のない doc_admin_no_deal は詳細もステージ変更も 403（4-2）
        self.client.force_login(self.doc_admin_no_deal)
        self.assertEqual(self.client.get(detail_url).status_code, 403)
        self.assertEqual(
            self.client.post(stage_url, {"stage": Stage.QUOTATION}).status_code,
            403,
        )

        # 案件側の手動操作（deals:deal_change_stage）で「見積提示」へ変更でき、操作ログが記録される
        self.client.force_login(self.sales_a)
        res_stage = self.client.post(
            stage_url,
            {"stage": Stage.QUOTATION, "next": detail_url},
            follow=True,
        )
        self.assertRedirects(res_stage, detail_url)
        deal_stage.refresh_from_db()
        self.assertEqual(deal_stage.stage, Stage.QUOTATION)
        self.assertEqual(deal_stage.updated_by, self.sales_a)
        self.assertTrue(
            ActionLog.objects.filter(
                action="stage_changed",
                object_id=str(deal_stage.pk),
            ).exists()
        )

        # change_deal_stage で受注/失注ステージへの直接指定は ValueError
        with self.assertRaises(ValueError):
            change_deal_stage(deal_stage, Stage.WON, self.sales_a)
        with self.assertRaises(PermissionDenied):
            change_deal_stage(deal_stage, Stage.NEGOTIATION, self.viewer_u)

    @override_settings(DEBUG=True, ENABLED_CURRENCIES="JPY,USD")
    def test_deal_detail_quotation_section_multi_currency_gross_profit_and_permissions(self):
        """案件詳細「見積・請求」区画：一覧（失効・下書き—）、通貨別受注合計、Python粗利、権限、案件なし除外。"""
        deal = create_test_deal(
            name="集計確認案件",
            company=self.company,
            owner=self.sales_a,
            stage=Stage.NEGOTIATION,
        )
        DealUser.objects.create(deal=deal, user=self.viewer_u, can_edit=False)
        DealUser.objects.create(deal=deal, user=self.deal_only_u, can_edit=False)

        # 1. JPY 受注見積（値引き・諸経費・原価未入力明細を含む）
        q_jpy_won = create_quotation(
            self.sales_a,
            deal=deal,
            company=self.company,
            person=self.person,
            title="JPY受注案件見積",
        )
        add_quotation_item(
            q_jpy_won,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="本体",
            quantity=Decimal("2"),
            unit="台",
            unit_price=Decimal("50000"),
            cost_unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q_jpy_won,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="原価未入力サービス",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("20000"),
            cost_unit_price=None,
            tax_category=self.tax10,
        )
        add_overhead_item(q_jpy_won, self.sales_a, rate_percent=Decimal("10"), name="諸経費")
        # 諸経費 = (100000 + 20000) * 10% = 12000; subtotal = 132000 - 2000 = 130000
        add_quotation_item(
            q_jpy_won,
            self.sales_a,
            item_type=DocumentItemType.DISCOUNT,
            name="値引き",
            amount=Decimal("-2000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_jpy_won, self.sales_a)
        q_jpy_won.status = QuotationStatus.WON
        q_jpy_won.closed_at = timezone.now()
        q_jpy_won.save(update_fields=["status", "closed_at"])

        # 2. USD 受注見積（通貨別集計・合算されないこと）
        q_usd_won = create_quotation(
            self.sales_a,
            deal=deal,
            company=self.company,
            person=self.person,
            title="USD受注見積",
            currency="USD",
        )
        add_quotation_item(
            q_usd_won,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="License",
            quantity=Decimal("1"),
            unit="ea",
            unit_price=Decimal("1000.00"),
            cost_unit_price=Decimal("400.00"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_usd_won, self.sales_a)
        q_usd_won.status = QuotationStatus.WON
        q_usd_won.closed_at = timezone.now()
        q_usd_won.save(update_fields=["status", "closed_at"])

        # 3. 集計から除外すべき見積（下書き、確定失効、失注、取消、改訂済、および案件なし受注見積）
        q_draft = create_quotation(
            self.sales_a, deal=deal, company=self.company, title="下書き見積"
        )
        add_quotation_item(
            q_draft,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="ドラフト",
            quantity=Decimal("1"),
            unit_price=Decimal("99999"),
            tax_category=self.tax10,
        )
        q_expired = create_quotation(
            self.sales_a,
            deal=deal,
            company=self.company,
            title="期限切れ見積",
            issued_on=date(2025, 1, 1),
            valid_until=date(2025, 1, 15),
        )
        add_quotation_item(
            q_expired,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="保守",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )
        q_expired = finalize_quotation(q_expired, self.sales_a)

        q_rev_src = self._create_finalized_quote(deal=deal, unit_price=Decimal("88888"), title="改訂元")
        rev_draft = revise_quotation(q_rev_src, self.sales_a)
        finalize_quotation(rev_draft, self.sales_a)  # q_rev_src は REVISED に
        q_lost = self._create_finalized_quote(deal=deal, unit_price=Decimal("77777"), title="失注見積")
        lose_quotation(q_lost, self.sales_a, lost_reason="予算不足")
        q_cancel = self._create_finalized_quote(deal=deal, unit_price=Decimal("66666"), title="取消見積")
        cancel_quotation(q_cancel, self.sales_a)

        q_nodeal_won = self._create_finalized_quote(deal=None, unit_price=Decimal("555555"), title="案件なし受注")
        q_nodeal_won.status = QuotationStatus.WON
        q_nodeal_won.save(update_fields=["status"])

        # サービス層サマリー検証
        # 受注の合計・見積粗利(JPY): q_jpy_won(130,000, cost=60,000) -> 粗利 70,000、missing = 1 (諸経費行は除外)
        # 見込みの合計(JPY): q_jpy_won(130,000) + q_draft(99,999) + q_expired(50,000)
        #                  + rev_draft(88,888) = 368,887
        # 改訂元 q_rev_src(88,888, REVISED)・失注(77,777)・取消(66,666)・案件なし(555,555)は除外
        summary = build_deal_quotation_summary(deal, include_cost=True)
        jpy_gp = next(g for g in summary.gross_profits if g.currency == "JPY")
        self.assertEqual(jpy_gp.won_subtotal_display, "¥130,000")
        self.assertEqual(jpy_gp.cost_total_display, "¥60,000")
        self.assertEqual(jpy_gp.gross_profit, Decimal("70000"))
        self.assertEqual(jpy_gp.missing_cost_count, 1)

        jpy_prospect = next(p for p in summary.prospect_totals if p.currency == "JPY")
        self.assertEqual(jpy_prospect.subtotal_display, "¥368,887")

        usd_gp = next(g for g in summary.gross_profits if g.currency == "USD")
        self.assertEqual(usd_gp.won_subtotal_display, "$1,000.00")
        self.assertEqual(usd_gp.cost_total_display, "$400.00")
        self.assertEqual(usd_gp.gross_profit, Decimal("600.00"))
        self.assertEqual(usd_gp.missing_cost_count, 0)

        deal_url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})

        # 1. 閲覧のみユーザー（viewer_u: view_quotation あり → 一覧・受注合計・見込み合計・見積粗利すべて表示）
        self.client.force_login(self.viewer_u)
        res_viewer = self.client.get(deal_url)
        self.assertEqual(res_viewer.status_code, 200)
        self.assertContains(res_viewer, "見積書")
        self.assertContains(res_viewer, "受注の合計")
        self.assertContains(res_viewer, "見込みの合計（下書き・確定・提出済・受注）")
        self.assertContains(res_viewer, q_jpy_won.display_number)
        self.assertContains(res_viewer, q_draft.display_number)
        self.assertContains(res_viewer, "確定（失効）")
        self.assertContains(res_viewer, "¥130,000")
        self.assertContains(res_viewer, "¥368,887")
        self.assertContains(res_viewer, "$1,000.00")
        self.assertContains(res_viewer, "¥70,000")
        self.assertNotContains(res_viewer, "原価未入力あり")
        self.assertContains(res_viewer, "受注した見積の仕入れ単価から計算（請求の実績ではありません）")
        self.assertNotContains(res_viewer, q_nodeal_won.display_number)
        self.assertNotContains(res_viewer, "¥555,555")

        # 2. 見積閲覧権限がない案件閲覧ユーザー（deal_only_u）には見積一覧も見積粗利も一切出ない
        self.client.force_login(self.deal_only_u)
        res_deal_only = self.client.get(deal_url)
        self.assertEqual(res_deal_only.status_code, 200)
        self.assertNotContains(res_deal_only, "見積書")
        self.assertNotContains(res_deal_only, "見積粗利")
        self.assertNotContains(res_deal_only, q_jpy_won.display_number)
        self.assertNotContains(res_deal_only, "¥70,000")

        # 3. 帳票管理者（can_view_deal が True でない＝can_view_deal_cost False、ここでは DealUser なし→そもそも DealDetail 403、
        #    can_view_deal_cost を False でモックした場合は見積粗利のみ非表示になることも検証）
        self.client.force_login(self.sales_a)
        with patch("quotations.permissions.can_view_deal_cost", return_value=False):
            res_no_cost = self.client.get(deal_url)
            self.assertEqual(res_no_cost.status_code, 200)
            self.assertContains(res_no_cost, "見積書")
            self.assertContains(res_no_cost, "¥368,887")
            self.assertNotContains(res_no_cost, "見積粗利")
            self.assertNotContains(res_no_cost, "¥70,000")

        # 4. 取消の見積（q_cancel）は初期表示で隠れ、?show_cancelled_quotations=1 で表示されること
        res_default_cancel = self.client.get(deal_url)
        self.assertEqual(res_default_cancel.status_code, 200)
        self.assertNotContains(res_default_cancel, q_cancel.display_number)
        self.assertContains(res_default_cancel, "show_cancelled_quotations=1")

        res_show_cancel = self.client.get(deal_url, {"show_cancelled_quotations": "1"})
        self.assertEqual(res_show_cancel.status_code, 200)
        self.assertContains(res_show_cancel, q_cancel.display_number)
        self.assertContains(res_show_cancel, "¥130,000")
        self.assertContains(res_show_cancel, "¥368,887")
