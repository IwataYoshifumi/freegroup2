from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from activities.models import Activity
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal
from persons.models import Person
from quotations.models import (
    BankAccount,
    BankAccountType,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    OrderChannel,
    Quotation,
    TaxCategory,
)
from quotations.services import (
    ACTION_LABELS,
    add_invoice_item,
    add_quotation_item,
    create_invoice,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    format_action_log_row,
    register_internal_quotation_order,
    register_web_quotation_order,
    send_invoice_email,
    send_quotation_email,
    unfinalize_invoice,
)
from permissions.models import AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import create_restricted_deal_list, create_test_deal, create_test_person

User = get_user_model()


class DocumentHistoryAndActivityRenameTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        role_sales = Role.objects.get(name="営業")
        role_viewer = Role.objects.get(name="閲覧者")

        cls.admin_user = User.objects.create_user(
            username="hist_admin",
            password="password",
            email="hist_admin@example.jp",
            last_name="管理",
            first_name="太郎",
            role=role_sales,
            is_staff=True,
        )
        cls.admin_user.groups.add(
            Group.objects.get(name="document_admin"),
            *role_sales.default_groups.all(),
        )

        cls.sales_user = User.objects.create_user(
            username="hist_sales",
            password="password",
            email="hist_sales@example.jp",
            last_name="営業",
            first_name="花子",
            role=role_sales,
        )
        cls.sales_user.groups.add(*role_sales.default_groups.all())

        cls.other_user = User.objects.create_user(
            username="hist_other",
            password="password",
            email="hist_other@example.jp",
            role=role_viewer,
        )
        cls.other_user.groups.add(*role_viewer.default_groups.all())

        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.company = Company.objects.create(organization="履歴テスト株式会社")
        cls.person = create_test_person(status=Person.Status.ACTIVE)
        cls.contact = Contact.objects.create(
            person=cls.person,
            company=cls.company,
            last_name="担当",
            first_name="一郎",
            email="tanto@example.jp",
            status="primary",
        )
        cls.person.primary_contact = cls.contact
        cls.person.save(update_fields=["primary_contact"])

        dl_hist = create_restricted_deal_list(cls.sales_user)
        AccessListService.save_access_list(
            dl_hist.access_list,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": cls.sales_user},
                {"order": 2, "permission_level": AclPermissionLevel.EDITOR, "target": cls.admin_user},
            ],
            operator=cls.sales_user,
            enforce_permissions=False,
        )
        cls.deal = create_test_deal(
            name="履歴テスト案件",
            company=cls.company,
            owner=cls.sales_user,
            deal_list=dl_hist,
        )
        profile = CompanyProfile.load()
        profile.company_name = "自社テスト株式会社"
        profile.email = "info@self.example.jp"
        profile.save()

        BankAccount.objects.create(
            bank_name="テスト銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="1234567",
            account_holder="自社テスト",
            is_default=True,
            is_active=True,
        )

    def _create_quotation_with_item(self) -> Quotation:
        q = create_quotation(
            self.admin_user,
            title="履歴確認見積",
            deal=self.deal,
            company=self.company,
            person=self.person,
            # 有効期限は、実行する日より後にする（過ぎると発注できない）
            issued_on=timezone.localdate(),
            valid_until=timezone.localdate() + timedelta(days=30),
        )
        add_quotation_item(
            q,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="作業費",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        return q

    def _create_invoice_with_item(self) -> Invoice:
        inv = create_invoice(
            self.admin_user,
            title="履歴確認請求",
            deal=self.deal,
            company=self.company,
            person=self.person,
            issued_on=timezone.localdate(),
            due_on=timezone.localdate() + timedelta(days=30),
        )
        add_invoice_item(
            inv,
            self.admin_user,
            item_type=DocumentItemType.DETAIL,
            name="作業費",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        return inv

    def test_no_auto_activity_on_quotation_send_order_and_invoice_send(self):
        q1 = finalize_quotation(self._create_quotation_with_item(), self.admin_user)
        res_send = send_quotation_email(
            q1,
            self.admin_user,
            to_email="tanto@example.jp",
            subject="見積送付",
            body="本文",
        )
        self.assertIsNone(res_send.activity)
        self.assertFalse(res_send.activity_error)

        res_internal = register_internal_quotation_order(
            q1,
            self.admin_user,
            order_channel=OrderChannel.EMAIL,
            closed_at=timezone.now(),
            orderer_name="担当 一郎",
        )
        self.assertIsNone(res_internal.activity)
        self.assertFalse(res_internal.activity_error)

        q2 = finalize_quotation(self._create_quotation_with_item(), self.admin_user)
        res_web = register_web_quotation_order(
            q2,
            orderer_name="Web 発注者",
            orderer_email="web@example.jp",
            order_ip="203.0.113.10",
        )
        self.assertIsNone(res_web.activity)
        self.assertFalse(res_web.activity_error)

        inv = finalize_invoice(self._create_invoice_with_item().pk, self.admin_user)
        res_inv = send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email="tanto@example.jp",
            subject="請求書送付",
            body="本文",
        )
        self.assertIsNone(res_inv.activity)
        self.assertFalse(res_inv.activity_error)
        self.assertEqual(Activity.objects.count(), 0)

    def test_quotation_detail_history_and_pagination_and_permissions(self):
        q = finalize_quotation(self._create_quotation_with_item(), self.admin_user)
        register_web_quotation_order(
            q,
            orderer_name="Web発注太郎",
            orderer_email="web@example.jp",
            order_ip="203.0.113.10",
        )

        # 詳細画面で日本語ラベル・Web発注システム表記・日時降順・折りたたみ受付内容を確認
        self.client.force_login(self.sales_user)
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        res = self.client.get(detail_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "履歴")
        self.assertContains(res, ACTION_LABELS["quotation_created"])
        self.assertContains(res, ACTION_LABELS["quotation_finalized"])
        self.assertContains(res, ACTION_LABELS["quotation_web_ordered"])
        self.assertContains(res, "システム（お客様のWeb発注）")
        self.assertContains(res, "Web発注太郎")
        self.assertContains(res, "qt-history-details")
        self.assertContains(res, "203.0.113.10")
        self.assertContains(res, "web@example.jp")
        self.assertNotContains(res, "すべて見る")

        # 35件になるよう履歴を追加し、詳細画面では10件＋「すべて見る」、一覧画面は30件ページングを確認
        ct = ContentType.objects.get_for_model(Quotation)
        base_time = timezone.now() - timedelta(days=5)
        for i in range(33):
            log = ActionLog.objects.create(
                user=None,
                action="quotation_sent",
                content_type=ct,
                object_id=str(q.pk),
                object_repr=q.number,
                data={"to_email": f"user{i}@example.jp", "cost_secret": "999999"},
            )
            ActionLog.objects.filter(pk=log.pk).update(
                created_at=base_time + timedelta(minutes=i)
            )

        res_many = self.client.get(detail_url)
        self.assertEqual(res_many.status_code, 200)
        self.assertEqual(len(res_many.context["history_rows"]), 10)
        self.assertContains(res_many, "すべて見る（全36件）")
        self.assertNotContains(res_many, "cost_secret")
        self.assertNotContains(res_many, "999999")

        history_url = reverse("quotations:quotation_history", kwargs={"pk": q.pk})
        res_hist_p1 = self.client.get(history_url)
        self.assertEqual(res_hist_p1.status_code, 200)
        self.assertEqual(len(res_hist_p1.context["history_rows"]), 30)
        self.assertContains(res_hist_p1, "1 / 2")

        res_hist_p2 = self.client.get(f"{history_url}?page=2")
        self.assertEqual(res_hist_p2.status_code, 200)
        self.assertEqual(len(res_hist_p2.context["history_rows"]), 6)
        self.assertContains(res_hist_p2, "2 / 2")

        # 権限のないユーザーは 403
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(history_url).status_code, 403)

    def test_invoice_detail_history_and_pagination_and_unknown_action_fallback(self):
        inv = finalize_invoice(self._create_invoice_with_item().pk, self.admin_user)
        send_invoice_email(
            inv.pk,
            self.admin_user,
            to_email="tanto@example.jp",
            subject="請求書送付",
            body="本文",
        )

        # 未定義の action キーでも例外にならずフォールバックすること
        ct = ContentType.objects.get_for_model(Invoice)
        unknown_log = ActionLog.objects.create(
            user=None,
            action="custom_unknown_action",
            content_type=ct,
            object_id=str(inv.pk),
            object_repr=inv.number,
            data={"secret_cost": 12345},
        )
        row = format_action_log_row(unknown_log)
        self.assertEqual(row.action_label, "custom_unknown_action")
        self.assertEqual(row.actor_display, "システム")
        self.assertEqual(row.summary, "-")

        self.client.force_login(self.sales_user)
        detail_url = reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        res = self.client.get(detail_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "履歴")
        self.assertContains(res, ACTION_LABELS["invoice_created"])
        self.assertContains(res, ACTION_LABELS["invoice_finalized"])
        self.assertContains(res, ACTION_LABELS["invoice_issued"])
        self.assertContains(res, ACTION_LABELS["invoice_sent"])
        self.assertContains(res, "custom_unknown_action")

        history_url = reverse("quotations:invoice_history", kwargs={"pk": inv.pk})
        res_hist = self.client.get(history_url)
        self.assertEqual(res_hist.status_code, 200)
        self.assertContains(res_hist, "請求書の履歴")

        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(history_url).status_code, 403)

    def test_activity_renamed_to_activity_report_on_ui(self):
        self.client.force_login(self.sales_user)
        q = self._create_quotation_with_item()

        res_act = self.client.get(reverse("activities:activity_list"))
        self.assertEqual(res_act.status_code, 200)
        self.assertContains(res_act, "活動報告一覧")
        self.assertContains(res_act, "新規活動報告")

        res_deal = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})
        )
        self.assertEqual(res_deal.status_code, 200)
        self.assertContains(res_deal, "活動報告")
        self.assertContains(res_deal, "新規活動報告")

        res_comp = self.client.get(
            reverse("companies:company_detail", kwargs={"pk": self.company.pk})
        )
        self.assertEqual(res_comp.status_code, 200)
        self.assertContains(res_comp, "活動報告")
        self.assertContains(res_comp, "新規活動報告")

        res_person = self.client.get(
            reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        )
        self.assertEqual(res_person.status_code, 200)
        self.assertContains(res_person, "活動報告")
        self.assertContains(res_person, "新規活動報告")

        res_q = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        )
        self.assertEqual(res_q.status_code, 200)
        self.assertNotContains(res_q, "関連する活動報告")
        self.assertNotContains(res_q, "新規活動報告")

    def test_auto_saved_pdf_version_badges_on_re_finalize(self):
        inv = self._create_invoice_with_item()
        inv = finalize_invoice(inv.pk, self.admin_user)

        self.client.force_login(self.sales_user)
        detail_url = reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        res_single = self.client.get(detail_url)
        self.assertEqual(res_single.status_code, 200)
        self.assertEqual(len(res_single.context["attachment_rows"]), 1)
        self.assertEqual(res_single.context["attachment_rows"][0]["version_badge"], "")
        self.assertContains(res_single, "請求書の確定")
        self.assertNotContains(res_single, "旧版")

        inv = unfinalize_invoice(inv.pk, self.admin_user)
        inv = finalize_invoice(inv.pk, self.admin_user)

        res_multi = self.client.get(detail_url)
        self.assertEqual(res_multi.status_code, 200)
        rows = res_multi.context["attachment_rows"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["version_badge"], "最新")
        self.assertEqual(rows[1]["version_badge"], "旧版")
        self.assertGreaterEqual(
            (rows[0]["attachment"].created_at, rows[0]["attachment"].id),
            (rows[1]["attachment"].created_at, rows[1]["attachment"].id),
        )
        self.assertContains(res_multi, "最新")
        self.assertContains(res_multi, "旧版")

    def test_attachment_preview_icon_and_delete_confirm_across_screens(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        from attachments.models import Attachment

        q = self._create_quotation_with_item()
        att_pdf = Attachment.objects.create(
            quotation=q,
            uploaded_by=self.admin_user,
            original_filename="sample.pdf",
            file=SimpleUploadedFile("sample.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
        )
        inv = self._create_invoice_with_item()
        Attachment.objects.create(
            invoice=inv,
            uploaded_by=self.admin_user,
            original_filename="inv.txt",
            file=SimpleUploadedFile("inv.txt", b"hello", content_type="text/plain"),
        )
        att_deal = Attachment.objects.create(
            deal=self.deal,
            uploaded_by=self.sales_user,
            original_filename="deal.png",
            file=SimpleUploadedFile("deal.png", b"\x89PNG\r\n", content_type="image/png"),
        )

        self.client.force_login(self.admin_user)
        for url in (
            reverse("quotations:quotation_detail", kwargs={"pk": q.pk}),
            reverse("quotations:invoice_detail", kwargs={"pk": inv.pk}),
        ):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200)
            self.assertNotContains(res, "bi-search")
            self.assertContains(res, "bi-download")
            self.assertContains(res, 'title="ダウンロード"')
            self.assertContains(res, "bi-trash")
            self.assertContains(res, 'title="削除"')
            self.assertContains(res, "attachment_preview")
            self.assertContains(res, "width=900,height=700")
            self.assertContains(res, "confirm('この添付ファイルを削除しますか？')")
            html = res.content.decode("utf-8")
            self.assertLess(html.index("bi-download"), html.index("bi-trash"))

        self.client.force_login(self.sales_user)
        for url in (
            reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}),
            reverse("deals:deal_attachments_manage", kwargs={"pk": self.deal.pk}),
        ):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200)
            self.assertNotContains(res, "bi-search")
            self.assertContains(res, "bi-download")
            self.assertContains(res, 'title="ダウンロード"')
            self.assertContains(res, "bi-trash")
            self.assertContains(res, 'title="削除"')
            self.assertContains(res, "attachment_preview")
            self.assertContains(res, "width=900,height=700")
            self.assertContains(res, "confirm('この添付ファイルを削除しますか？')")
            html = res.content.decode("utf-8")
            self.assertLess(html.index("bi-download"), html.index("bi-trash"))

        # ?inline=1 なら PDF/画像は inline、非 PDF/画像は attachment（ダウンロード）；?inline=1 なしなら PDF もダウンロード
        self.client.force_login(self.admin_user)
        res_pdf_dl = self.client.get(
            reverse("attachments:attachment_download", kwargs={"pk": att_pdf.pk})
        )
        self.assertTrue(res_pdf_dl["Content-Disposition"].startswith("attachment;"))
        res_pdf = self.client.get(
            reverse("attachments:attachment_download", kwargs={"pk": att_pdf.pk}) + "?inline=1"
        )
        self.assertTrue(res_pdf["Content-Disposition"].startswith("inline;"))
        res_txt = self.client.get(
            reverse("attachments:attachment_download", kwargs={"pk": inv.attachments.first().pk}) + "?inline=1"
        )
        self.assertTrue(res_txt["Content-Disposition"].startswith("attachment;"))
        self.client.force_login(self.sales_user)
        res_png = self.client.get(
            reverse("attachments:attachment_download", kwargs={"pk": att_deal.pk}) + "?inline=1"
        )
        self.assertTrue(res_png["Content-Disposition"].startswith("inline;"))

        # 削除不可の行（確定時の自動保存PDFなど）ではダウンロードアイコンのみ表示され、ゴミ箱アイコンは出ない
        att_pdf.delete()
        finalize_quotation(q, self.admin_user)
        self.client.force_login(self.admin_user)
        res_readonly = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": q.pk}))
        self.assertEqual(res_readonly.status_code, 200)
        self.assertContains(res_readonly, "bi-download")
        self.assertNotContains(res_readonly, "bi-trash")
