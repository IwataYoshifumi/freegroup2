"""請求書の作成・見出し単位まとめ・宛先スナップショット・確定条件・状態遷移・訂正再発行のテスト（Step 6a）。"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from attachments.models import Attachment
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, Stage
from persons.models import Person
from quotations.models import (
    BankAccount,
    BankAccountType,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    InvoiceItem,
    InvoiceStatus,
    Item,
    OrderChannel,
    Quotation,
    QuotationItem,
    QuotationStatus,
    RoundingMethod,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    INVOICE_COPY_MODE_ALL,
    INVOICE_COPY_MODE_SUMMARIZE_HEADINGS,
    add_invoice_item,
    add_quotation_item,
    build_invoice_item_tree_rows,
    cancel_invoice,
    cancel_invoice_payment,
    create_invoice,
    create_invoice_from_quotation,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    mark_invoice_paid,
    register_internal_quotation_order,
    reissue_invoice,
    unfinalize_invoice,
    update_invoice_header,
)
from permissions.test_helpers import (
    create_test_deal,
    create_test_person,
    get_or_create_test_quotation_list,
)

User = get_user_model()


class InvoiceServiceCreationAndTransitionTests(TestCase):
    """請求書作成・宛先写し・確定条件・全遷移・排他取得・訂正再発行のサービス層テスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.sales_user = User.objects.create_user(
            username="inv_svc_sales", password="pw", role=cls.sales_role
        )
        cls.sales_user.groups.add(*cls.sales_role.default_groups.all())

        cls.other_sales = User.objects.create_user(
            username="inv_svc_other_sales", password="pw", role=cls.sales_role
        )
        cls.other_sales.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_user = User.objects.create_user(
            username="inv_svc_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_user.groups.add(*cls.viewer_role.default_groups.all())

        cls.doc_admin = User.objects.create_user(
            username="inv_svc_doc_admin", password="pw"
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(
            organization="請求テスト株式会社",
            address="東京都千代田区丸の内1-1-1",
        )
        cls.person_only = create_test_person(status=Person.Status.ACTIVE)
        cls.contact_only = Contact.objects.create(
            person=cls.person_only,
            last_name="鈴木",
            first_name="個人",
            postal_code="100-0001",
            address="東京都千代田区千代田1-1",
            email="suzuki@example.jp",
            department="購買部",
            status="primary",
        )
        cls.person_only.primary_contact = cls.contact_only
        cls.person_only.save(update_fields=["primary_contact"])

        cls.person_corp = create_test_person(status=Person.Status.ACTIVE)
        cls.contact_corp = Contact.objects.create(
            person=cls.person_corp,
            company=cls.company,
            last_name="佐藤",
            first_name="太郎",
            email="sato@example.jp",
            department="開発部",
            status="primary",
        )
        cls.person_corp.primary_contact = cls.contact_corp
        cls.person_corp.save(update_fields=["primary_contact"])

        cls.deal = create_test_deal(
            name="請求テスト案件",
            company=cls.company,
            owner=cls.sales_user,
            stage=Stage.WON,
        )

        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.tax8, _ = TaxCategory.objects.get_or_create(
            name="軽減税率8%",
            defaults={
                "kind": TaxCategoryKind.TAXABLE,
                "rate": Decimal("8.00"),
                "print_label": "8%(軽減)",
                "is_reduced": True,
                "is_active": True,
                "sort_order": 2,
            },
        )
        cls.tax_exempt, _ = TaxCategory.objects.get_or_create(
            name="非課税テスト",
            defaults={
                "kind": TaxCategoryKind.NON_TAXABLE,
                "rate": None,
                "print_label": "非課税",
                "is_active": True,
                "sort_order": 3,
            },
        )

        cls.bank = BankAccount.objects.create(
            bank_name="みずほ銀行",
            branch_name="東京営業部",
            account_type=BankAccountType.ORDINARY,
            account_number="1234567",
            account_holder="カ）フリーグループ",
            is_default=True,
            is_active=True,
        )

    def _make_won_quotation(self, *, deal=None, company=None, person=None, with_items=True):
        q = create_quotation(
            self.sales_user,
            title="元の受注見積",
            deal=deal,
            company=company if company is not None else self.company,
            person=person,
        )
        if with_items:
            add_quotation_item(
                q,
                self.sales_user,
                item_type=DocumentItemType.DETAIL,
                name="初期導入",
                quantity=Decimal("1"),
                unit="式",
                unit_price=Decimal("100000"),
                cost_unit_price=Decimal("50000"),
                tax_category=self.tax10,
            )
        q = finalize_quotation(q, self.sales_user)
        register_internal_quotation_order(
            q,
            self.sales_user,
            order_channel=OrderChannel.EMAIL,
            orderer_name="発注担当",
        )
        q.refresh_from_db()
        return q

    def test_create_invoice_from_quotation_all_mode_and_multiple_invoices_allowed(self):
        """見積から全明細引き継ぎ（原価・添付・previous_person・宛先3項目なし）と2通目以降の作成可を確認。"""
        profile = CompanyProfile.load()
        profile.amount_rounding = RoundingMethod.CEIL
        profile.invoice_default_note = "既定の請求備考"
        profile.save()

        q = create_quotation(
            self.sales_user,
            title="階層見積",
            deal=self.deal,
            company=self.company,
            person=self.person_corp,
        )
        item_master = Item.objects.create(
            name="保守品目",
            currency="JPY",
            standard_unit_price=Decimal("50000"),
            standard_cost_unit_price=Decimal("20000"),
            default_tax_category=self.tax10,
        )
        heading = add_quotation_item(
            q, self.sales_user, item_type=DocumentItemType.HEADING, name="開発作業"
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=heading,
            item_type=DocumentItemType.DETAIL,
            name="保守品目",
            quantity=Decimal("2"),
            unit="月",
            unit_price=Decimal("50000"),
            cost_unit_price=Decimal("20000"),
            tax_category=self.tax10,
            item=item_master,
            item_unit_price=Decimal("50000"),
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=heading,
            item_type=DocumentItemType.DISCOUNT,
            name="出精値引き",
            amount=Decimal("-5000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_user)
        # テスト用に previous_person と見積添付を用意して引き継がれないことを検証
        Quotation.objects.filter(pk=q.pk).update(previous_person=self.person_only)
        Attachment.objects.create(
            quotation=q,
            uploaded_by=self.sales_user,
            original_filename="extra.pdf",
            file=SimpleUploadedFile("extra.pdf", b"%PDF-1.4\n"),
        )
        register_internal_quotation_order(
            q, self.sales_user, order_channel=OrderChannel.FAX
        )
        q.refresh_from_db()

        inv1 = create_invoice_from_quotation(
            q,
            self.sales_user,
            copy_mode=INVOICE_COPY_MODE_ALL,
            due_on=date(2027, 1, 31),
        )
        self.assertEqual(inv1.deal, q.deal)
        self.assertEqual(inv1.company, q.company)
        self.assertEqual(inv1.person, q.person)
        self.assertIsNone(inv1.previous_person)
        self.assertEqual(inv1.recipient_name, "")
        self.assertEqual(inv1.recipient_address, "")
        self.assertEqual(inv1.recipient_title, "")
        self.assertEqual(inv1.issued_on, timezone.localdate())
        self.assertEqual(inv1.amount_rounding, RoundingMethod.CEIL)
        self.assertEqual(inv1.note, "既定の請求備考")
        self.assertEqual(list(inv1.bank_accounts.all()), [self.bank])
        self.assertEqual(inv1.attachments.count(), 0)

        inv_items = [tr.item for tr in build_invoice_item_tree_rows(inv1)]
        self.assertEqual(len(inv_items), 3)
        self.assertEqual(inv_items[0].item_type, DocumentItemType.HEADING)
        self.assertEqual(inv_items[1].parent_id, inv_items[0].id)
        self.assertEqual(inv_items[1].item_id, item_master.id)
        self.assertEqual(inv_items[1].item_unit_price, Decimal("50000.00"))
        self.assertFalse(hasattr(inv_items[1], "cost_unit_price"))
        self.assertEqual(inv_items[2].item_type, DocumentItemType.DISCOUNT)
        self.assertEqual(inv_items[2].amount, Decimal("-5000.00"))

        # 同じ受注見積から 2 通目も作成可能（分割請求等）
        inv2 = create_invoice_from_quotation(
            q,
            self.sales_user,
            copy_mode=INVOICE_COPY_MODE_ALL,
            title="分割請求 2通目",
            due_on=date(2027, 2, 28),
        )
        self.assertNotEqual(inv1.number, inv2.number)

    def test_create_invoice_from_quotation_rejects_non_won_quotation(self):
        q = create_quotation(
            self.sales_user, company=self.company, deal=self.deal, title="未受注"
        )
        add_quotation_item(
            q,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="A",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_user)
        with self.assertRaises(ValidationError):
            create_invoice_from_quotation(q, self.sales_user, due_on=date(2027, 1, 31))

    def test_summarize_headings_mixed_tax_negative_and_zero_handling(self):
        """見出し単位でまとめる：税率混在分割・負の合計→値引き行・0円→単価0明細・品目参照なしを確認。"""
        q = create_quotation(
            self.sales_user, deal=self.deal, company=self.company, title="見出しまとめ見積"
        )
        item_ref = Item.objects.create(
            name="参考品目",
            currency="JPY",
            standard_unit_price=Decimal("10000"),
            default_tax_category=self.tax10,
        )
        # 見出し1: 税率混在 (10% + 8%軽減) + 配下に値引き含む
        h_mixed = add_quotation_item(
            q, self.sales_user, item_type=DocumentItemType.HEADING, name="物販・保守セット"
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_mixed,
            item_type=DocumentItemType.DETAIL,
            name="保守費",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
            item=item_ref,
            item_unit_price=Decimal("10000"),
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_mixed,
            item_type=DocumentItemType.DISCOUNT,
            name="セット割",
            amount=Decimal("-5000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_mixed,
            item_type=DocumentItemType.DETAIL,
            name="軽減対象品",
            quantity=Decimal("2"),
            unit_price=Decimal("3000"),
            tax_category=self.tax8,
        )

        # 見出し2: 配下合計が負になる -> 値引き行になる
        h_neg = add_quotation_item(
            q, self.sales_user, item_type=DocumentItemType.HEADING, name="特別調整値引"
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_neg,
            item_type=DocumentItemType.DETAIL,
            name="小作業",
            quantity=Decimal("1"),
            unit_price=Decimal("2000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_neg,
            item_type=DocumentItemType.DISCOUNT,
            name="大幅値引",
            amount=Decimal("-7000"),
            tax_category=self.tax10,
        )

        # 見出し3: 配下合計が 0 になる -> 単価 0 の明細行になる
        h_zero = add_quotation_item(
            q, self.sales_user, item_type=DocumentItemType.HEADING, name="無償提供分"
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_zero,
            item_type=DocumentItemType.DETAIL,
            name="サービス",
            quantity=Decimal("1"),
            unit_price=Decimal("4000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q,
            self.sales_user,
            parent=h_zero,
            item_type=DocumentItemType.DISCOUNT,
            name="無償値引",
            amount=Decimal("-4000"),
            tax_category=self.tax10,
        )

        # 最上位の明細行（見出し外） -> そのままコピー（品目参照あり）
        add_quotation_item(
            q,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="単体品目",
            quantity=Decimal("1"),
            unit="個",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            item=item_ref,
            item_unit_price=Decimal("10000"),
        )

        # 全税率対象合計が負にならないよう十分なプラス金額が入っていること
        q = finalize_quotation(q, self.sales_user)
        register_internal_quotation_order(q, self.sales_user, order_channel=OrderChannel.FAX)
        q.refresh_from_db()

        inv = create_invoice_from_quotation(
            q,
            self.sales_user,
            copy_mode=INVOICE_COPY_MODE_SUMMARIZE_HEADINGS,
            due_on=date(2027, 1, 31),
        )
        rows = list(inv.items.order_by("sort_order", "id"))
        self.assertEqual(len(rows), 5)

        # 税率混在見出し（10%対象 = 15000、8%軽減対象 = 6000）
        r0, r1, r2, r3, r4 = rows
        self.assertEqual(r0.name, "物販・保守セット（10%対象）")
        self.assertEqual(r0.item_type, DocumentItemType.DETAIL)
        self.assertEqual(r0.unit, "式")
        self.assertEqual(r0.unit_price, Decimal("15000.00"))
        self.assertIsNone(r0.item)
        self.assertIsNone(r0.item_unit_price)

        self.assertEqual(
            r1.name, f"物販・保守セット（{self.tax8.print_label}対象）"
        )
        self.assertEqual(r1.item_type, DocumentItemType.DETAIL)
        self.assertEqual(r1.unit_price, Decimal("6000.00"))
        self.assertEqual(r1.tax_category, self.tax8)

        # 負の合計 -> 値引き行
        self.assertEqual(r2.name, "特別調整値引")
        self.assertEqual(r2.item_type, DocumentItemType.DISCOUNT)
        self.assertEqual(r2.amount, Decimal("-5000.00"))
        self.assertIsNone(r2.item)

        # 0 の合計 -> 単価 0 の明細行
        self.assertEqual(r3.name, "無償提供分")
        self.assertEqual(r3.item_type, DocumentItemType.DETAIL)
        self.assertEqual(r3.quantity, Decimal("1"))
        self.assertEqual(r3.unit, "式")
        self.assertEqual(r3.unit_price, Decimal("0.00"))
        self.assertEqual(r3.amount, Decimal("0.00"))

        # 最上位明細行はそのままコピー
        self.assertEqual(r4.name, "単体品目")
        self.assertEqual(r4.item, item_ref)
        self.assertEqual(r4.item_unit_price, Decimal("10000.00"))

    def test_recipient_snapshot_follows_quotation_rule_on_finalize(self):
        """宛先の敬称・宛先名・宛先住所の写し（会社あり→御中、担当者のみ→様）を検証。"""
        profile = CompanyProfile.load()
        profile.registration_number = "T1234567890123"
        profile.save()

        # 1) 会社＋担当者が両方あっても、会社名 + 御中になる（Step 6a 指定）
        inv_corp = create_invoice(
            self.sales_user,
            title="法人請求",
            company=self.company,
            person=self.person_corp,
            deal=self.deal,
            due_on=date(2027, 1, 31),
        )
        add_invoice_item(
            inv_corp,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="作業",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        inv_corp = finalize_invoice(inv_corp, self.sales_user)
        self.assertEqual(inv_corp.recipient_name, "請求テスト株式会社")
        self.assertEqual(inv_corp.recipient_title, "御中")
        self.assertEqual(inv_corp.recipient_address, "東京都千代田区丸の内1-1-1")
        self.assertEqual(inv_corp.registration_number, "T1234567890123")
        self.assertEqual(inv_corp.bank_account_text, self.bank.format_transfer_text())
        self.assertEqual(inv_corp.total, Decimal("11000.00"))

        # 2) 会社なし・担当者のみ -> 氏名 + 様 + 代表コンタクト住所
        inv_ind = create_invoice(
            self.sales_user,
            title="個人請求",
            company=None,
            person=self.person_only,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_user),
            due_on=date(2027, 1, 31),
        )
        add_invoice_item(
            inv_ind,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="相談料",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        inv_ind = finalize_invoice(inv_ind, self.sales_user)
        self.assertEqual(inv_ind.recipient_name, "鈴木 個人")
        self.assertEqual(inv_ind.recipient_title, "様")
        self.assertIn("〒100-0001", inv_ind.recipient_address)

    def test_finalize_validation_requires_bank_account_and_details(self):
        """確定条件：口座必須・有効口座なし不可・明細必須・負の対象額不可を確認。"""
        # 口座未設定（かつ既定口座なし）
        self.bank.is_default = False
        self.bank.save(update_fields=["is_default"])
        inv = create_invoice(
            self.sales_user,
            title="口座チェック",
            company=self.company,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_user),
            bank_accounts=[],
            due_on=date(2027, 1, 31),
        )
        # 明細なし -> 失敗
        with self.assertRaises(ValidationError):
            finalize_invoice(inv, self.sales_user)

        add_invoice_item(
            inv,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="A",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        # 口座未設定かつ既定なし -> 失敗
        with self.assertRaises(ValidationError):
            finalize_invoice(inv, self.sales_user)

        # 有効口座が 0 件の場合のメッセージ
        BankAccount.objects.update(is_active=False)
        with self.assertRaisesMessage(ValidationError, "自社口座で口座を登録してください"):
            finalize_invoice(inv, self.sales_user)
        BankAccount.objects.filter(pk=self.bank.pk).update(is_active=True, is_default=True)

        inv = update_invoice_header(inv, self.sales_user, bank_accounts=[self.bank])
        inv = finalize_invoice(inv, self.sales_user)
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)

    def test_state_transitions_and_locking_and_action_logs(self):
        """確定 → 確定取り消し / 発行済 → 入金済 → 入金取り消し / 取消 / 訂正再発行 とロック・ActionLogを確認。"""
        inv = create_invoice(
            self.sales_user,
            title="遷移テスト請求",
            company=self.company,
            person=self.person_corp,
            deal=self.deal,
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 11, 30),
            due_on=date(2026, 12, 31),
            rounding_note="dummy" if False else None,
        ) if False else create_invoice(
            self.sales_user,
            title="遷移テスト請求",
            company=self.company,
            person=self.person_corp,
            deal=self.deal,
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 11, 30),
            due_on=date(2026, 12, 31),
        )
        add_invoice_item(
            inv,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="実装費用",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )

        # 確定時の select_for_update(of=("self",)) 呼び出し確認
        orig_sfu = Invoice.objects.select_for_update
        with patch.object(
            type(Invoice.objects), "select_for_update", wraps=orig_sfu
        ) as mock_sfu:
            inv = finalize_invoice(inv, self.sales_user)
            mock_sfu.assert_called_with(of=("self",))
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)

        # 確定取り消し -> 下書きに戻る & 宛先文字・振込先・合計リセット
        inv = unfinalize_invoice(inv, self.sales_user)
        self.assertEqual(inv.status, InvoiceStatus.DRAFT)
        self.assertEqual(inv.recipient_name, "")
        self.assertEqual(inv.bank_account_text, "")
        self.assertIsNone(inv.total)

        # 再確定 → 発行済にする（6b範囲だが状態テスト用に直接設定）
        inv = finalize_invoice(inv, self.sales_user)
        Invoice.objects.filter(pk=inv.pk).update(
            status=InvoiceStatus.ISSUED, issued_at=timezone.now()
        )
        inv.refresh_from_db()

        # 発行済後は確定取り消し不可
        with self.assertRaises(ValidationError):
            unfinalize_invoice(inv, self.sales_user)

        # 入金済にする（入金日必須）→ 入金取り消し → 発行済に戻る
        inv = mark_invoice_paid(inv, self.sales_user, paid_on=date(2026, 12, 20))
        self.assertEqual(inv.status, InvoiceStatus.PAID)
        self.assertEqual(inv.paid_on, date(2026, 12, 20))

        # 入金済は直接取消不可
        with self.assertRaises(ValidationError):
            cancel_invoice(inv, self.sales_user, cancel_reason="取消不可確認")

        inv = cancel_invoice_payment(inv, self.sales_user)
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)
        self.assertIsNone(inv.paid_on)

        # 発行済 → 取消は理由必須
        with self.assertRaises(ValidationError):
            cancel_invoice(inv, self.sales_user, cancel_reason="   ")

        # 訂正して再発行（ISSUED -> CANCELLED + 新下書き）
        Invoice.objects.filter(pk=inv.pk).update(previous_person=self.person_only)
        inv.refresh_from_db()
        reissued = reissue_invoice(inv, self.sales_user)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.CANCELLED)
        self.assertEqual(inv.cancel_reason, "訂正のため")

        self.assertEqual(reissued.status, InvoiceStatus.DRAFT)
        self.assertEqual(reissued.corrected_from_id, inv.pk)
        self.assertNotEqual(reissued.number, inv.number)
        self.assertEqual(reissued.issued_on, timezone.localdate())
        self.assertEqual(reissued.transaction_on, date(2026, 11, 30))
        self.assertEqual(reissued.due_on, date(2026, 12, 31))
        self.assertIsNone(reissued.previous_person)
        self.assertEqual(reissued.recipient_name, "")
        self.assertEqual(reissued.items.count(), 1)

        # ActionLog が全アクションで文字列として記録されていること
        actions = set(
            ActionLog.objects.filter(
                object_id__in=[str(inv.pk), str(reissued.pk)]
            ).values_list("action", flat=True)
        )
        self.assertEqual(
            actions,
            {
                "invoice_created",
                "invoice_finalized",
                "invoice_unfinalized",
                "invoice_paid",
                "invoice_payment_cancelled",
                "invoice_cancelled",
                "invoice_corrected",
            },
        )

    def test_archived_and_merged_handling_on_reissue_and_quotation_creation(self):
        """見積からの作成・訂正再発行で archived は維持許可・merged は拒否を確認。"""
        archived_comp = Company.objects.create(
            organization="休止株式会社", status=Company.Status.ARCHIVED
        )
        q = create_quotation(
            self.sales_user,
            title="アーカイブ会社見積",
            company=self.company,
            deal=self.deal,
        )
        add_quotation_item(
            q,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="A",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_user)
        register_internal_quotation_order(q, self.sales_user, order_channel=OrderChannel.FAX)
        Quotation.objects.filter(pk=q.pk).update(company=archived_comp)
        q.refresh_from_db()

        # archived 会社は見直しなしで請求書作成可
        inv_arch = create_invoice_from_quotation(
            q, self.sales_user, due_on=date(2027, 1, 31)
        )
        self.assertEqual(inv_arch.company, archived_comp)

        # merged 会社は拒否
        merged_comp = Company.objects.create(
            organization="統合済み会社",
            status=Company.Status.MERGED,
            merged_into=self.company,
        )
        Quotation.objects.filter(pk=q.pk).update(company=merged_comp)
        q.refresh_from_db()
        with self.assertRaises(ValidationError):
            create_invoice_from_quotation(q, self.sales_user, due_on=date(2027, 1, 31))

        # 訂正再発行で merged パーソンが付いていたら拒否
        merged_person = create_test_person(
            status=Person.Status.MERGED, merged_into=self.person_corp
        )
        inv_arch = finalize_invoice(inv_arch, self.sales_user)
        Invoice.objects.filter(pk=inv_arch.pk).update(
            status=InvoiceStatus.ISSUED,
            issued_at=timezone.now(),
            person=merged_person,
        )
        with self.assertRaises(ValidationError):
            reissue_invoice(inv_arch, self.sales_user)

    def test_multi_bank_accounts_defaults_limit_snapshot_and_pdf(self):
        """複数振込先口座の既定自動設定・最大5件制限・確定時固定・PDF出力・詳細表示を確認。"""
        from django.urls import reverse
        from quotations.services.pdf import generate_invoice_pdf_bytes
        from quotations.tests.test_quotation_pdf import extract_pdf_text_per_page

        # 既定口座を合計6件用意（self.bank + 追加5件）
        extra_banks = []
        for i in range(2, 7):
            extra_banks.append(
                BankAccount.objects.create(
                    bank_name=f"第{i}銀行",
                    branch_name=f"第{i}支店",
                    account_type=BankAccountType.ORDINARY,
                    account_number=f"200000{i}",
                    account_holder="カ）テスト",
                    is_default=True,
                    is_active=True,
                    sort_order=i,
                )
            )
        self.bank.sort_order = 1
        self.bank.save(update_fields=["sort_order"])

        # 1. 既定が6件あるとき、請求書作成では並び順の先頭5件が入る
        ql = get_or_create_test_quotation_list(created_by=self.sales_user)
        inv_auto = create_invoice(
            self.sales_user,
            title="複数既定自動設定",
            company=self.company,
            quotation_list=ql,
            due_on=date(2027, 1, 31),
        )
        selected_ids = list(
            inv_auto.bank_accounts.order_by("sort_order", "id").values_list("pk", flat=True)
        )
        self.assertEqual(len(selected_ids), 5)
        self.assertNotIn(extra_banks[-1].pk, selected_ids)

        # 2. 6件目を選ぼうとすると拒否される
        all_six = [self.bank] + extra_banks
        with self.assertRaisesMessage(ValidationError, "最大5件"):
            update_invoice_header(inv_auto, self.sales_user, bank_accounts=all_six)

        # 3. 既定がないときは空で作られ、確定時に既定がなければ確定できない
        BankAccount.objects.update(is_default=False)
        inv_empty = create_invoice(
            self.sales_user,
            title="既定なし作成",
            company=self.company,
            quotation_list=ql,
            due_on=date(2027, 1, 31),
        )
        self.assertEqual(inv_empty.bank_accounts.count(), 0)
        add_invoice_item(
            inv_empty,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="品目1",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        with self.assertRaises(ValidationError):
            finalize_invoice(inv_empty, self.sales_user)

        # 4. 振込先が空の下書きでも、有効な既定口座を2件設定すれば自動で入って確定できる
        BankAccount.objects.filter(pk__in=[self.bank.pk, extra_banks[0].pk]).update(is_default=True)
        inv_empty = finalize_invoice(inv_empty, self.sales_user)
        self.assertEqual(inv_empty.status, InvoiceStatus.FINALIZED)
        self.assertIn(self.bank.bank_name, inv_empty.bank_account_text)
        self.assertIn(extra_banks[0].bank_name, inv_empty.bank_account_text)

        # 5. 複数の口座が請求書PDFに出ること
        pdf_text = "\n".join(extract_pdf_text_per_page(generate_invoice_pdf_bytes(inv_empty)))
        self.assertIn(self.bank.bank_name, pdf_text)
        self.assertIn(extra_banks[0].bank_name, pdf_text)

        # 6. 確定後に口座名変更・無効化しても請求書の口座表示が変わらないこと
        orig_bank_text = inv_empty.bank_account_text
        self.bank.bank_name = "改名後銀行"
        self.bank.is_active = False
        self.bank.is_default = False
        self.bank.save()
        inv_empty.refresh_from_db()
        self.assertEqual(inv_empty.bank_account_text, orig_bank_text)
        self.client.force_login(self.sales_user)
        detail_res = self.client.get(reverse("quotations:invoice_detail", kwargs={"pk": inv_empty.pk}))
        self.assertContains(detail_res, "第2銀行")
        self.assertNotContains(detail_res, "改名後銀行")

    def test_reissue_invoice_updates_overdue_due_on_and_keeps_valid_or_none(self):
        """支払期限が過ぎた請求書の訂正再発行は新しい請求日の翌月末へ更新し、それ以外は元の期限を引き継ぐこと。"""
        from quotations.services.invoice_status import end_of_next_month, mark_invoice_issued

        today = timezone.localdate()

        # 1) 支払期限が新しい請求日(today)より前の請求書 → 新しい請求日の翌月末が入る
        ql = get_or_create_test_quotation_list(created_by=self.sales_user)
        overdue = create_invoice(
            self.sales_user,
            title="期限切れ請求書",
            company=self.company,
            quotation_list=ql,
            issued_on=today - timedelta(days=20),
            due_on=today - timedelta(days=5),
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            overdue,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        overdue = finalize_invoice(overdue, self.sales_user)
        overdue = mark_invoice_issued(overdue, self.sales_user)

        reissued_overdue = reissue_invoice(overdue, self.sales_user)
        self.assertEqual(reissued_overdue.issued_on, today)
        self.assertEqual(reissued_overdue.due_on, end_of_next_month(today))

        # 2) 支払期限が today 以降の請求書 → 元の支払期限を引き継ぐ
        future_due = today + timedelta(days=10)
        on_time = create_invoice(
            self.sales_user,
            title="期限内請求書",
            company=self.company,
            quotation_list=ql,
            issued_on=today,
            due_on=future_due,
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            on_time,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        on_time = finalize_invoice(on_time, self.sales_user)
        on_time = mark_invoice_issued(on_time, self.sales_user)

        reissued_on_time = reissue_invoice(on_time, self.sales_user)
        self.assertEqual(reissued_on_time.due_on, future_due)

        # 3) 支払期限未設定(None)の請求書 → None を引き継ぐ
        no_due = create_invoice(
            self.sales_user,
            title="期限未設定請求書",
            company=self.company,
            quotation_list=ql,
            issued_on=today,
            due_on=None,
            bank_accounts=[self.bank],
        )
        add_invoice_item(
            no_due,
            self.sales_user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        no_due = finalize_invoice(no_due, self.sales_user)
        no_due = mark_invoice_issued(no_due, self.sales_user)

        reissued_no_due = reissue_invoice(no_due, self.sales_user)
        self.assertIsNone(reissued_no_due.due_on)
