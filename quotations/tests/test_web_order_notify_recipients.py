"""Web 受注の社内向け通知メール宛先変更テスト。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import TestCase, override_settings

from accounts.models import Role
from companies.models import Company
from deals.models import DealList, DealUser, Stage, UserRole
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import create_restricted_quotation_list, create_test_deal
from quotations.models import (
    BankAccount,
    BankAccountType,
    CompanyProfile,
    DocumentItemType,
    QuotationList,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    add_quotation_item,
    create_quotation,
    finalize_quotation,
    register_web_quotation_order,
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


class WebOrderNotifyRecipientsTests(TestCase):
    """Web 受注社内通知（複数宛先・重複排除・編集/有効/ロール条件・フォールバック・部分失敗耐性）。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.su_no_role = User.objects.create_superuser(
            username="won_su_norole",
            email="su_norole@example.com",
            password="pw",
        )
        cls.deal_owner = cls._make_user("won_deal_owner", "deal_owner@example.com", cls.sales_role)
        cls.participant_editor = cls._make_user(
            "won_part_editor", "part_editor@example.com", cls.sales_role
        )
        cls.participant_same_email = cls._make_user(
            "won_part_same_email", "DEAL_OWNER@example.com", cls.sales_role
        )
        cls.participant_viewer = cls._make_user(
            "won_part_viewer", "part_viewer@example.com", cls.viewer_role
        )
        cls.participant_no_email = cls._make_user("won_part_noemail", "", cls.sales_role)
        cls.participant_inactive = cls._make_user(
            "won_part_inactive", "inactive@example.com", cls.sales_role, is_active=False
        )
        cls.participant_roleless = cls._make_user(
            "won_part_roleless", "roleless@example.com", None
        )
        # ロールなしでも個別権限があるケースを明示的に用意して除外を確認
        for codename, app_label in (
            ("view_deal", "deals"),
            ("change_deal", "deals"),
            ("view_quotation", "quotations"),
            ("change_quotation", "quotations"),
        ):
            cls.participant_roleless.user_permissions.add(
                Permission.objects.get(
                    codename=codename, content_type__app_label=app_label
                )
            )
        cls.quote_owner = cls._make_user(
            "won_quote_owner", "quote_owner@example.com", cls.sales_role
        )

        cls.company = Company.objects.create(organization="受注通知テスト株式会社")
        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.bank = BankAccount.objects.create(
            bank_name="通知銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="7777777",
            account_holder="カ）ツウチ",
            is_default=True,
            is_active=True,
        )

        cls.acl_deal = _create_acl(
            name="Web通知案件ACL",
            admin_user=cls.deal_owner,
            editors=[
                cls.participant_editor,
                cls.participant_same_email,
                cls.participant_no_email,
                cls.participant_inactive,
                cls.participant_roleless,
                cls.quote_owner,
            ],
            viewers=[cls.participant_viewer],
        )
        cls.deal_list = DealList.objects.create(
            name="Web通知テスト案件リスト",
            access_list=cls.acl_deal,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=cls.deal_owner,
        )

    @classmethod
    def _make_user(cls, username: str, email: str, role, *, is_active: bool = True):
        u = User.objects.create_user(
            username=username,
            email=email,
            password="pw",
            role=role,
            is_active=is_active,
        )
        if role is not None:
            u.groups.set(role.default_groups.all())
        return u

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="fg2_won_notify_")
        self.override = override_settings(
            PROTECTED_MEDIA_ROOT=self.temp_dir,
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            DEFAULT_FROM_EMAIL="noreply@example.com",
            SITE_URL="https://crm.example.com",
        )
        self.override.enable()
        mail.outbox.clear()

        profile = CompanyProfile.load()
        profile.company_name = "通知テスト自社"
        profile.email = "company-fallback@example.com"
        profile.email_signature = "通知署名"
        profile.save()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _finalize_quote(self, *, deal, quotation_list=None, owner=None, creator=None):
        op = creator or self.deal_owner
        q = create_quotation(
            op,
            title="Web受注通知テスト見積",
            company=self.company,
            deal=deal,
            quotation_list=quotation_list,
            owner=owner or op,
            issued_on=date(2026, 12, 31),
        )
        add_quotation_item(
            q,
            op if quotation_list is None else self.su_no_role,
            item_type=DocumentItemType.DETAIL,
            name="商品A",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        return finalize_quotation(q, op if quotation_list is None else self.su_no_role)

    def test_deal_linked_notifies_all_eligible_and_dedupes_person_and_email(self):
        deal = create_test_deal(
            name="通知対象案件",
            company=self.company,
            owner=self.deal_owner,
            stage=Stage.QUOTATION,
            deal_list=self.deal_list,
        )
        # 案件担当者と同じ人を重複登録 + 条件を満たす参加者 + 大文字小文字違いの同一メール + 対象外群 + ロールなしSU
        DealUser.objects.create(deal=deal, user=self.deal_owner, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.participant_editor, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.participant_same_email, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.participant_viewer, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.participant_no_email, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.participant_inactive, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.participant_roleless, role=UserRole.SUPPORT)
        DealUser.objects.create(deal=deal, user=self.su_no_role, role=UserRole.SUPPORT)

        q = self._finalize_quote(deal=deal, owner=self.quote_owner, creator=self.deal_owner)

        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q,
                orderer_name="顧客太郎",
                orderer_email="customer@client.example.com",
            )

        # 顧客確認 1 通 + 条件を満たす 4 名（deal_owner, participant_editor, su_no_role, quote_owner）
        customer_mails = [m for m in mail.outbox if m.to == ["customer@client.example.com"]]
        internal_mails = [m for m in mail.outbox if m.subject.startswith("Web で受注しました")]
        self.assertEqual(len(customer_mails), 1)
        self.assertEqual(
            [m.to[0] for m in internal_mails],
            [
                "deal_owner@example.com",
                "part_editor@example.com",
                "su_norole@example.com",
                "quote_owner@example.com",
            ],
        )

    def test_quotation_list_override_excludes_deal_members_who_cannot_edit_quotation(self):
        # 案件では編集可でも、別設定の見積リストを編集できない案件担当者・参加者は除外されること
        deal = create_test_deal(
            name="見積リスト制限案件",
            company=self.company,
            owner=self.deal_owner,
            stage=Stage.QUOTATION,
            deal_list=self.deal_list,
        )
        DealUser.objects.create(deal=deal, user=self.participant_editor, role=UserRole.SUPPORT)
        ql_only_quote_owner = create_restricted_quotation_list(
            self.quote_owner, name="見積担当者限定リスト"
        )
        q = self._finalize_quote(
            deal=deal,
            quotation_list=ql_only_quote_owner,
            owner=self.quote_owner,
            creator=self.quote_owner,
        )

        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q,
                orderer_name="顧客次郎",
                orderer_email="customer2@client.example.com",
            )

        internal_mails = [m for m in mail.outbox if m.subject.startswith("Web で受注しました")]
        self.assertEqual([m.to[0] for m in internal_mails], ["quote_owner@example.com"])

    def test_no_deal_quotation_notifies_only_quotation_owner_and_ignores_roleless_or_fallback(self):
        ql = create_restricted_quotation_list(
            self.quote_owner, name="案件なし通知見積リスト"
        )
        # 案件なし・適格な見積担当者
        q_ok = self._finalize_quote(
            deal=None,
            quotation_list=ql,
            owner=self.quote_owner,
            creator=self.quote_owner,
        )
        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q_ok,
                orderer_name="顧客三郎",
                orderer_email="customer3@client.example.com",
            )
        internal_mails = [m for m in mail.outbox if m.subject.startswith("Web で受注しました")]
        self.assertEqual([m.to[0] for m in internal_mails], ["quote_owner@example.com"])

        # 案件なし・見積担当者がロールなし（対象者0名）→ 自社設定メールへフォールバック
        mail.outbox.clear()
        acl_rl = _create_acl(
            name="ロールなし見積通知ACL",
            admin_user=self.quote_owner,
            editors=[self.participant_roleless],
        )
        ql_rl = QuotationList.objects.create(
            name="ロールなし含む見積リスト",
            access_list=acl_rl,
            created_by=self.quote_owner,
        )
        q_roleless_owner = self._finalize_quote(
            deal=None,
            quotation_list=ql_rl,
            owner=self.participant_roleless,
            creator=self.quote_owner,
        )
        with self.captureOnCommitCallbacks(execute=True):
            register_web_quotation_order(
                q_roleless_owner,
                orderer_name="顧客四郎",
                orderer_email="customer4@client.example.com",
            )
        internal_mails2 = [m for m in mail.outbox if m.subject.startswith("Web で受注しました")]
        self.assertEqual([m.to[0] for m in internal_mails2], ["company-fallback@example.com"])

        # 該当者なし かつ 自社設定メールも空 → 社内通知は送らずエラーログ、受注と受付確認メールは成功
        mail.outbox.clear()
        profile = CompanyProfile.load()
        profile.email = ""
        profile.save(update_fields=["email"])
        q_no_fallback = self._finalize_quote(
            deal=None,
            quotation_list=ql,
            owner=self.participant_roleless,
            creator=self.quote_owner,
        )
        with (
            self.assertLogs("quotations.services.quotation_order", level="ERROR") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            register_web_quotation_order(
                q_no_fallback,
                orderer_name="顧客五郎",
                orderer_email="customer5@client.example.com",
            )
        q_no_fallback.refresh_from_db()
        self.assertEqual(q_no_fallback.status, QuotationStatus.WON)
        self.assertEqual([m.to[0] for m in mail.outbox], ["customer5@client.example.com"])
        self.assertTrue(any("通知メール" in msg for msg in logs.output))

    def test_partial_send_failure_or_exception_does_not_stop_others_or_order(self):
        deal = create_test_deal(
            name="送信一部失敗案件",
            company=self.company,
            owner=self.deal_owner,
            stage=Stage.QUOTATION,
            deal_list=self.deal_list,
        )
        DealUser.objects.create(deal=deal, user=self.participant_editor, role=UserRole.SUPPORT)
        q = self._finalize_quote(deal=deal, owner=self.quote_owner, creator=self.deal_owner)

        sent_to_when_ok = []

        def _flaky_send(*, to, subject, body, **kwargs):
            if to == "deal_owner@example.com":
                raise RuntimeError("SMTP transient failure")
            if to == "part_editor@example.com":
                return False
            sent_to_when_ok.append((to, subject))
            return True

        with (
            patch("quotations.services.quotation_order.send_mail_safely", side_effect=_flaky_send),
            self.assertLogs("quotations.services.quotation_order", level="ERROR") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            register_web_quotation_order(
                q,
                orderer_name="顧客六郎",
                orderer_email="customer6@client.example.com",
            )

        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.WON)
        self.assertEqual(
            [to for to, _ in sent_to_when_ok],
            ["customer6@client.example.com", "quote_owner@example.com"],
        )
        self.assertTrue(any("例外" in msg for msg in logs.output))
        self.assertTrue(any("送信に失敗" in msg for msg in logs.output))
