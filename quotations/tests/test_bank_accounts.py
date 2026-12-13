"""自社口座の管理画面（一覧・追加・編集・既定切替・有効/無効・権限定義・請求書確定条件）テスト。"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role
from actionlogs.models import ActionLog
from companies.models import Company
from quotations.models import (
    BankAccount,
    BankAccountType,
    DocumentItemType,
    InvoiceStatus,
    TaxCategory,
)
from quotations.services import (
    add_invoice_item,
    create_invoice,
    finalize_invoice,
    switch_default_bank_account,
    toggle_bank_account_active,
)

User = get_user_model()


class BankAccountManagementTests(TestCase):
    """自社口座管理のサービス・画面・権限・請求書確定連携テスト（§5.2 / §10.1 / §10.3）。"""

    @classmethod
    def setUpTestData(cls):
        cls.admin_role = Role.objects.get(code="admin")
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.doc_admin = User.objects.create_user(
            username="ba_doc_admin", password="pw", role=cls.admin_role
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.sales_user = User.objects.create_user(
            username="ba_sales", password="pw", role=cls.sales_role
        )
        cls.sales_user.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_user = User.objects.create_user(
            username="ba_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_user.groups.add(*cls.viewer_role.default_groups.all())

        cls.company = Company.objects.create(organization="口座テスト株式会社")
        cls.tax10 = TaxCategory.objects.get(is_default=True)

    def test_permissions_match_company_profile_management(self):
        """自社設定の管理権限（manage_company_profile）保持者のみ操作でき、営業・閲覧者は403となる。"""
        list_url = reverse("quotations:bank_account_list")
        create_url = reverse("quotations:bank_account_create")

        for u in (self.sales_user, self.viewer_user):
            self.client.force_login(u)
            self.assertEqual(self.client.get(list_url).status_code, 403)
            self.assertEqual(self.client.get(create_url).status_code, 403)
            self.assertEqual(
                self.client.post(
                    create_url,
                    {
                        "bank_name": "不正銀行",
                        "branch_name": "本店",
                        "account_type": BankAccountType.ORDINARY,
                        "account_number": "1111111",
                        "account_holder": "テスト",
                        "sort_order": 1,
                    },
                ).status_code,
                403,
            )

        self.client.force_login(self.doc_admin)
        resp = self.client.get(list_url)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "口座を追加")

        # 自社設定画面からも自社口座画面へ遷移できる
        prof_resp = self.client.get(reverse("quotations:company_profile"))
        self.assertEqual(prof_resp.status_code, 200)
        self.assertContains(prof_resp, list_url)

    def test_crud_default_switching_and_deactivation_keeps_at_most_one_default(self):
        """追加・編集・既定切替（常に高々1件）・無効化/有効化と操作ログを確認（削除は不可）。"""
        self.client.force_login(self.doc_admin)

        # 1件目追加（既定ON）
        resp1 = self.client.post(
            reverse("quotations:bank_account_create"),
            {
                "bank_name": "三菱UFJ銀行",
                "branch_name": "東京営業部",
                "account_type": BankAccountType.ORDINARY,
                "account_number": "1234567",
                "account_holder": "カ）フリーグループ",
                "is_default": "on",
                "sort_order": 1,
            },
        )
        self.assertRedirects(resp1, reverse("quotations:bank_account_list"))
        acc1 = BankAccount.objects.get(account_number="1234567")
        self.assertTrue(acc1.is_default)
        self.assertTrue(acc1.is_active)

        # 2件目追加（既定ON）-> 1件目の既定は自動で外れ、既定は常に高々1件
        resp2 = self.client.post(
            reverse("quotations:bank_account_create"),
            {
                "bank_name": "三井住友銀行",
                "branch_name": "渋谷支店",
                "account_type": BankAccountType.CHECKING,
                "account_number": "7654321",
                "account_holder": "カ）フリーグループ",
                "is_default": "on",
                "sort_order": 2,
            },
        )
        self.assertRedirects(resp2, reverse("quotations:bank_account_list"))
        acc1.refresh_from_db()
        acc2 = BankAccount.objects.get(account_number="7654321")
        self.assertFalse(acc1.is_default)
        self.assertTrue(acc2.is_default)
        self.assertEqual(BankAccount.objects.filter(is_default=True).count(), 1)

        # 編集で口座名義変更＋1件目を「既定にする」ボタンで切替
        resp_edit = self.client.post(
            reverse("quotations:bank_account_edit", kwargs={"pk": acc1.pk}),
            {
                "bank_name": "三菱UFJ銀行",
                "branch_name": "丸の内支店",
                "account_type": BankAccountType.ORDINARY,
                "account_number": "1234567",
                "account_holder": "カ）フリーグループカイ",
                "sort_order": 1,
            },
        )
        self.assertRedirects(resp_edit, reverse("quotations:bank_account_list"))
        acc1.refresh_from_db()
        self.assertEqual(acc1.branch_name, "丸の内支店")

        resp_def = self.client.post(
            reverse("quotations:bank_account_set_default", kwargs={"pk": acc1.pk})
        )
        self.assertRedirects(resp_def, reverse("quotations:bank_account_list"))
        acc1.refresh_from_db()
        acc2.refresh_from_db()
        self.assertTrue(acc1.is_default)
        self.assertFalse(acc2.is_default)
        self.assertEqual(BankAccount.objects.filter(is_default=True).count(), 1)

        # 既定口座を無効化 -> 既定フラグも外れる
        resp_toggle = self.client.post(
            reverse("quotations:bank_account_toggle_active", kwargs={"pk": acc1.pk})
        )
        self.assertRedirects(resp_toggle, reverse("quotations:bank_account_list"))
        acc1.refresh_from_db()
        self.assertFalse(acc1.is_active)
        self.assertFalse(acc1.is_default)
        self.assertEqual(BankAccount.objects.filter(is_default=True).count(), 0)

        # 無効な口座を既定にしようとすると拒否される
        with self.assertRaises(ValidationError):
            switch_default_bank_account(acc1, self.doc_admin)

        # 再度有効化できる（元のデータは消えていない）
        self.client.post(
            reverse("quotations:bank_account_toggle_active", kwargs={"pk": acc1.pk})
        )
        acc1.refresh_from_db()
        self.assertTrue(acc1.is_active)

        # 操作ログ記録確認
        self.assertTrue(
            ActionLog.objects.filter(action="bank_account_updated").exists()
        )

    def test_finalize_blocked_when_only_deactivated_bank_accounts_exist_and_links_shown(self):
        """無効化した口座しかない時も請求書確定が不可となり、作成画面・確定エラーに管理リンクが出る。"""
        acc = BankAccount.objects.create(
            bank_name="無効化予定銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="5555555",
            account_holder="カ）フリーグループ",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.doc_admin,
            title="口座無効化テスト請求",
            company=self.company,
            bank_account=acc,
            due_on=date(2027, 1, 31),
        )
        add_invoice_item(
            inv,
            self.doc_admin,
            item_type=DocumentItemType.DETAIL,
            name="作業費",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )

        # 有効口座をすべて無効化する（DB上は1件あるが、有効は0件）
        toggle_bank_account_active(acc, self.doc_admin)
        self.assertFalse(BankAccount.objects.filter(is_active=True).exists())

        # サービス層で確定不可
        with self.assertRaisesMessage(ValidationError, "自社設定で振込先口座を登録してください"):
            finalize_invoice(inv, self.doc_admin)

        # 確定画面（GET 警告 / POST エラー）に自社口座管理画面へのリンクが表示される
        self.client.force_login(self.doc_admin)
        bank_list_url = reverse("quotations:bank_account_list")
        fin_url = reverse("quotations:invoice_finalize", kwargs={"pk": inv.pk})

        resp_fin_get = self.client.get(fin_url)
        self.assertEqual(resp_fin_get.status_code, 200)
        self.assertContains(resp_fin_get, bank_list_url)

        resp_fin_post = self.client.post(fin_url)
        self.assertEqual(resp_fin_post.status_code, 200)
        self.assertContains(resp_fin_post, "自社設定で振込先口座を登録してください")
        self.assertContains(resp_fin_post, bank_list_url)

        # 請求書作成ステップ2にも自社口座リンクが出る
        self.client.post(
            reverse("quotations:invoice_create"),
            {"mode": "empty", "wizard_action": "next"},
        )
        sess = self.client.session
        state = sess["invoice_create_wizard"]
        state["mode"] = "empty"
        state["company_id"] = str(self.company.pk)
        sess["invoice_create_wizard"] = state
        sess.save()

        resp_s2 = self.client.get(reverse("quotations:invoice_create_step2"))
        self.assertEqual(resp_s2.status_code, 200)
        self.assertContains(resp_s2, bank_list_url)

        # 別の有効口座が存在しても、請求書に紐づく口座が無効なら確定を拒否
        acc2 = BankAccount.objects.create(
            bank_name="新しい有効銀行",
            branch_name="支店",
            account_type=BankAccountType.ORDINARY,
            account_number="8888888",
            account_holder="カ）フリーグループ",
            is_default=True,
            is_active=True,
        )
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.DRAFT)
        with self.assertRaises(ValidationError):
            finalize_invoice(inv, self.doc_admin)
        self.assertNotEqual(acc2.pk, inv.bank_account_id)
