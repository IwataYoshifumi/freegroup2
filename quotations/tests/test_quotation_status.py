"""見積書の作成・状態遷移・改訂・コピーの単体テスト（仕様書 §6 / §14 / §17）。"""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.utils import timezone

from actionlogs.models import ActionLog
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal
from deals.services import create_deal_with_primary_person
from persons.models import Person
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    Quotation,
    QuotationItem,
    QuotationStatus,
    RoundingMethod,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    add_quotation_item,
    cancel_quotation,
    copy_quotation,
    create_quotation,
    finalize_quotation,
    lose_quotation,
    mark_quotation_submitted,
    revise_quotation,
    unfinalize_quotation,
    update_quotation_header,
)
from permissions.test_helpers import (
    create_test_person,
    get_or_create_test_deal_list,
    get_or_create_test_quotation_list,
)

User = get_user_model()


def _make_person_with_contact(full_name: str, postal: str = "460-0001", addr: str = "名古屋市中区1-1", company=None):
    person = create_test_person()
    contact = Contact.objects.create(
        person=person,
        status=Contact.Status.PRIMARY,
        full_name=full_name,
        postal_code=postal,
        address=addr,
        company=company,
    )
    person.primary_contact = contact
    person.save(update_fields=["primary_contact"])
    return person


class QuotationStatusLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="q_status_user", password="pw")
        cls.user.groups.add(Group.objects.get(name="document_editor"))
        cls.company = Company.objects.create(
            organization="株式会社みどり商事",
            address="名古屋市中区栄 1-2-3",
        )
        cls.person = _make_person_with_contact("個人 太郎", company=cls.company)
        cls.individual = _make_person_with_contact(
            "山田 花子", postal="100-0001", addr="東京都千代田区1-1"
        )
        cls.tax_10 = TaxCategory.objects.get(is_default=True)

    def _create_ready_quotation(self, *, company=None, person=None):
        q = create_quotation(
            self.user,
            title="基盤刷新見積",
            company=company,
            person=person,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )
        add_quotation_item(
            q,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="サーバー構築",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("100000"),
            tax_category=self.tax_10,
        )
        return q

    def test_create_uses_company_profile_defaults_and_actionlog(self):
        profile = CompanyProfile.load()
        profile.quotation_valid_days = 15
        profile.default_payment_terms = "月末締め翌月末払い"
        profile.quotation_default_note = "既定の備考"
        profile.save()

        q = create_quotation(
            self.user,
            title="新規見積",
            company=self.company,
            person=self.person,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )
        self.assertEqual(q.status, QuotationStatus.DRAFT)
        self.assertEqual(q.branch_no, 1)
        self.assertTrue(q.number.startswith("Q-"))
        self.assertEqual(q.valid_until, q.issued_on + timedelta(days=15))
        self.assertEqual(q.payment_terms, "月末締め翌月末払い")
        self.assertEqual(q.note, "既定の備考")
        self.assertTrue(
            ActionLog.objects.filter(
                action="quotation_created",
                object_repr=q.display_number,
            ).exists()
        )

    def test_finalize_snapshots_company_or_individual_and_unfinalize_clears(self):
        # 1) 会社あり・担当者あり → 宛先名は会社名のみ（担当者名を出さない）、宛名は「御中」
        q_corp = self._create_ready_quotation(company=self.company, person=self.person)
        q_corp = finalize_quotation(q_corp, self.user)
        self.assertEqual(q_corp.status, QuotationStatus.FINALIZED)
        self.assertEqual(q_corp.subtotal, Decimal("100000"))
        self.assertEqual(q_corp.tax_amount, Decimal("10000"))
        self.assertEqual(q_corp.total, Decimal("110000"))
        self.assertEqual(q_corp.recipient_name, "株式会社みどり商事")
        self.assertEqual(q_corp.recipient_address, "名古屋市中区栄 1-2-3")
        self.assertEqual(q_corp.recipient_title, "御中")
        self.assertTrue(q_corp.order_token)

        # 確定後に会社の名前・住所を変えても確定済みスナップショットは変わらない（§14-33）
        self.company.organization = "株式会社名称変更後"
        self.company.address = "別住所"
        self.company.save()
        q_corp.refresh_from_db()
        self.assertEqual(q_corp.recipient_name, "株式会社みどり商事")
        self.assertEqual(q_corp.recipient_address, "名古屋市中区栄 1-2-3")

        # 確定の取り消しで下書きに戻り、トークン・宛先3項目・合計が消去される
        q_corp = unfinalize_quotation(q_corp, self.user)
        self.assertEqual(q_corp.status, QuotationStatus.DRAFT)
        self.assertIsNone(q_corp.order_token)
        self.assertEqual(q_corp.recipient_name, "")
        self.assertEqual(q_corp.recipient_address, "")
        self.assertEqual(q_corp.recipient_title, "")
        self.assertIsNone(q_corp.total)
        self.assertEqual(q_corp.tax_breakdown, [])

        # 2) 会社なし・個人のお客様 → 宛先名は個人名、住所は代表コンタクト、宛名は「様」
        q_ind = self._create_ready_quotation(company=None, person=self.individual)
        q_ind = finalize_quotation(q_ind, self.user)
        self.assertEqual(q_ind.recipient_name, "山田 花子")
        self.assertEqual(q_ind.recipient_address, "〒100-0001 東京都千代田区1-1")
        self.assertEqual(q_ind.recipient_title, "様")

    def test_finalize_rejections_detail_tax_inactive_mismatch_and_negative_base(self):
        # 明細行なし（見出しのみ）→ 確定不可
        ql = get_or_create_test_quotation_list(created_by=self.user)
        q_empty = create_quotation(
            self.user, title="明細なし", company=self.company, quotation_list=ql
        )
        add_quotation_item(q_empty, self.user, item_type=DocumentItemType.HEADING, name="見出しのみ")
        with self.assertRaises(ValidationError):
            finalize_quotation(q_empty, self.user)

        # 無効な税区分の行がある → 確定不可（§5.6 / §14-27）
        temp_tax = TaxCategory.objects.create(
            name="旧税率5%",
            kind=TaxCategoryKind.TAXABLE,
            rate=Decimal("5.00"),
            print_label="5%",
            sort_order=20,
            is_active=True,
        )
        q_old_tax = create_quotation(
            self.user, title="無効区分テスト", company=self.company, quotation_list=ql
        )
        item = add_quotation_item(
            q_old_tax,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=temp_tax,
        )
        temp_tax.is_active = False
        temp_tax.save(update_fields=["is_active"])
        with self.assertRaises(ValidationError):
            finalize_quotation(q_old_tax, self.user)

        # 税区分の税率と行に写した税率の不一致 → 確定不可
        temp_tax.is_active = True
        temp_tax.save(update_fields=["is_active"])
        item.tax_rate = Decimal("8.00")
        item.save(update_fields=["tax_rate"])
        with self.assertRaises(ValidationError):
            finalize_quotation(q_old_tax, self.user)

        # 税率別対象額が負（値引き超過）→ 確定不可（§5.6）
        q_neg = self._create_ready_quotation(company=self.company)
        add_quotation_item(
            q_neg,
            self.user,
            item_type=DocumentItemType.DISCOUNT,
            name="過大値引き",
            amount=Decimal("-200000"),
            tax_category=self.tax_10,
        )
        with self.assertRaises(ValidationError):
            finalize_quotation(q_neg, self.user)

    def test_allowed_and_disallowed_transitions(self):
        q = self._create_ready_quotation(company=self.company)

        # 下書きのまま提出・失注・取り消しは不可（取消のみ下書き可）
        with self.assertRaises(ValidationError):
            mark_quotation_submitted(q, self.user)
        with self.assertRaises(ValidationError):
            lose_quotation(q, self.user, lost_reason="予算見送り")
        with self.assertRaises(ValidationError):
            unfinalize_quotation(q, self.user)

        # 確定 → 提出済
        q = finalize_quotation(q, self.user)
        q = mark_quotation_submitted(q, self.user)
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)
        self.assertIsNotNone(q.submitted_at)
        # メールを使わない「提出済にする」では quotation_submitted だけ（quotation_sent なし）
        self.assertTrue(ActionLog.objects.filter(action="quotation_submitted").exists())
        self.assertFalse(ActionLog.objects.filter(action="quotation_sent").exists())

        # 提出済は確定取り消し・取消不可、失注は可
        with self.assertRaises(ValidationError):
            unfinalize_quotation(q, self.user)
        with self.assertRaises(ValidationError):
            cancel_quotation(q, self.user)

        token_before = q.order_token
        q = lose_quotation(q, self.user, lost_reason="他社決定")
        self.assertEqual(q.status, QuotationStatus.LOST)
        self.assertEqual(q.order_token, token_before)  # 失注でもトークンは維持
        self.assertEqual(q.lost_reason, "他社決定")

        # 下書きの取消（番号は残る）
        q2 = self._create_ready_quotation(company=self.company)
        q2 = cancel_quotation(q2, self.user)
        self.assertEqual(q2.status, QuotationStatus.CANCELLED)

    def test_update_header_clears_previous_person_on_person_change_and_no_actionlog(self):
        other_person = _make_person_with_contact("変更後 担当者", company=self.company)
        prev_dummy = _make_person_with_contact("マージ前 パーソン")
        q = create_quotation(
            self.user,
            title="ヘッダテスト",
            company=self.company,
            person=self.person,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )
        Quotation.objects.filter(pk=q.pk).update(previous_person=prev_dummy)

        before_log_count = ActionLog.objects.count()
        q = update_quotation_header(q, self.user, person=other_person, title="変更後件名")
        self.assertIsNone(q.previous_person)
        self.assertEqual(q.title, "変更後件名")
        self.assertEqual(ActionLog.objects.count(), before_log_count)

        # 確定後はヘッダ編集不可
        add_quotation_item(
            q, self.user, item_type=DocumentItemType.DETAIL, name="x", quantity=Decimal("1"), unit_price=Decimal("100"), tax_category=self.tax_10
        )
        finalize_quotation(q, self.user)
        with self.assertRaises(ValidationError):
            update_quotation_header(q, self.user, title="確定後NG")


class QuotationReviseAndCopyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="q_rev_user", password="pw")
        cls.user.groups.add(
            Group.objects.get(name="document_editor"),
            Group.objects.get(name="deal_editor"),
        )
        cls.company = Company.objects.create(organization="株式会社改訂テスト")
        cls.person = _make_person_with_contact("担当 一郎", company=cls.company)
        cls.prev_person = _make_person_with_contact("旧パーソン")
        cls.tax_10 = TaxCategory.objects.get(is_default=True)

    def test_revise_workflow_and_rules(self):
        # 元見積を CEIL 設定で作って確定（失効していても改訂可能）
        profile = CompanyProfile.load()
        profile.amount_rounding = RoundingMethod.CEIL
        profile.tax_rounding = RoundingMethod.CEIL
        profile.quotation_valid_days = 20
        profile.save()

        today = timezone.localdate()
        q1 = create_quotation(
            self.user,
            title="オリジナル見積",
            company=self.company,
            person=self.person,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
            issued_on=today - timedelta(days=30),
            valid_until=today - timedelta(days=1),
        )
        Quotation.objects.filter(pk=q1.pk).update(previous_person=self.prev_person)
        h = add_quotation_item(q1, self.user, item_type=DocumentItemType.HEADING, name="見出し1")
        add_quotation_item(
            q1,
            self.user,
            parent=h,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            cost_unit_price=Decimal("30000"),
            tax_category=self.tax_10,
        )
        q1 = finalize_quotation(q1, self.user)
        self.assertTrue(q1.is_expired)
        self.assertTrue(q1.can_be_revised)

        # 改訂作成：枝番2、下書き、見積日=今日・有効期限再計算・previous_person 空・端数処理は元を維持
        profile.amount_rounding = RoundingMethod.FLOOR
        profile.save()

        q2 = revise_quotation(q1, self.user)
        self.assertEqual(q2.number, q1.number)
        self.assertEqual(q2.branch_no, 2)
        self.assertEqual(q2.display_number, f"{q1.number}-2")
        self.assertEqual(q2.status, QuotationStatus.DRAFT)
        self.assertEqual(q2.revised_from_id, q1.id)
        self.assertIsNone(q2.previous_person)
        self.assertEqual(q2.issued_on, today)
        self.assertEqual(q2.valid_until, today + timedelta(days=20))
        self.assertEqual(q2.amount_rounding, RoundingMethod.CEIL)
        self.assertEqual(q2.items.count(), 2)
        cloned_detail = q2.items.get(item_type=DocumentItemType.DETAIL)
        self.assertIsNotNone(cloned_detail.parent_id)
        self.assertEqual(cloned_detail.cost_unit_price, Decimal("30000"))

        # 同じ見積番号の改訂下書きは1件まで
        with self.assertRaises(ValidationError):
            revise_quotation(q1, self.user)

        # 改訂下書き中は元見積も有効（FINALIZED のまま）
        q1.refresh_from_db()
        self.assertEqual(q1.status, QuotationStatus.FINALIZED)

        # 改訂下書きを確定すると元見積が REVISED になる
        q2 = finalize_quotation(q2, self.user)
        q1.refresh_from_db()
        self.assertEqual(q1.status, QuotationStatus.REVISED)
        self.assertEqual(q2.status, QuotationStatus.FINALIZED)

    def test_revise_allowed_and_blocked_statuses_and_double_order_guard(self):
        from quotations.services import (
            cancel_quotation,
            lose_quotation,
            register_internal_quotation_order,
            register_web_quotation_order,
            unfinalize_quotation,
        )

        # 1) DRAFT からの改訂：その時点で元が REVISED になり、改訂下書きを取消すると DRAFT に戻る
        ql = get_or_create_test_quotation_list(created_by=self.user)
        q_draft = create_quotation(
            self.user, title="下書き改訂元", company=self.company, quotation_list=ql
        )
        add_quotation_item(
            q_draft,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="A",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        self.assertTrue(q_draft.can_be_revised)
        q_draft_rev = revise_quotation(q_draft, self.user)
        q_draft.refresh_from_db()
        self.assertEqual(q_draft.status, QuotationStatus.REVISED)
        self.assertEqual(q_draft_rev.number, q_draft.number)
        self.assertEqual(q_draft_rev.branch_no, 2)
        self.assertEqual(q_draft_rev.revised_from_id, q_draft.id)
        self.assertEqual(q_draft_rev.status, QuotationStatus.DRAFT)

        # 元（REVISED）は改訂不可
        self.assertFalse(q_draft.can_be_revised)
        with self.assertRaises(ValidationError):
            revise_quotation(q_draft, self.user)

        # 確定→確定取消（q_draft_rev が DRAFT のまま残る）時は q_draft が DRAFT に戻らず二重下書きにならない
        q_draft_rev = finalize_quotation(q_draft_rev, self.user)
        q_draft_rev = unfinalize_quotation(q_draft_rev, self.user)
        q_draft.refresh_from_db()
        self.assertEqual(q_draft.status, QuotationStatus.REVISED)

        # 改訂下書きを取消して有効な版がなくなると、元（q_draft）が DRAFT に戻る
        cancel_quotation(q_draft_rev, self.user)
        q_draft.refresh_from_db()
        self.assertEqual(q_draft.status, QuotationStatus.DRAFT)

        # 2) CANCELLED / LOST からの改訂は引き続き許可され、確定しても元の状態を上書きしない
        for status_kind in ("cancelled", "lost"):
            src = create_quotation(
                self.user, title=f"{status_kind}元", company=self.company, quotation_list=ql
            )
            add_quotation_item(
                src,
                self.user,
                item_type=DocumentItemType.DETAIL,
                name="品目",
                quantity=Decimal("1"),
                unit_price=Decimal("2000"),
                tax_category=self.tax_10,
            )
            if status_kind == "cancelled":
                src = cancel_quotation(src, self.user)
                expected_status = QuotationStatus.CANCELLED
            else:
                src = finalize_quotation(src, self.user)
                src = lose_quotation(src, self.user, lost_reason="予算見送り")
                expected_status = QuotationStatus.LOST

            rev = revise_quotation(src, self.user)
            self.assertEqual(rev.number, src.number)
            self.assertEqual(rev.branch_no, 2)
            self.assertEqual(rev.revised_from_id, src.id)
            self.assertEqual(rev.status, QuotationStatus.DRAFT)

            with self.assertRaises(ValidationError):
                revise_quotation(src, self.user)

            rev = finalize_quotation(rev, self.user)
            src.refresh_from_db()
            self.assertEqual(rev.status, QuotationStatus.FINALIZED)
            self.assertEqual(src.status, expected_status)

        # 3) WON と REVISED は改訂不可
        q_won = create_quotation(
            self.user, title="受注不可元", company=self.company, quotation_list=ql
        )
        add_quotation_item(
            q_won,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="B",
            quantity=Decimal("1"),
            unit_price=Decimal("3000"),
            tax_category=self.tax_10,
        )
        q_won = finalize_quotation(q_won, self.user)
        register_internal_quotation_order(q_won, self.user, order_channel="email")
        q_won.refresh_from_db()
        self.assertFalse(q_won.can_be_revised)
        with self.assertRaises(ValidationError):
            revise_quotation(q_won, self.user)

        q_fin = create_quotation(
            self.user, title="改訂済不可元", company=self.company, quotation_list=ql
        )
        add_quotation_item(
            q_fin,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="C",
            quantity=Decimal("1"),
            unit_price=Decimal("3000"),
            tax_category=self.tax_10,
        )
        q_fin = finalize_quotation(q_fin, self.user)
        q_fin_2 = revise_quotation(q_fin, self.user)
        q_fin_2 = finalize_quotation(q_fin_2, self.user)
        q_fin.refresh_from_db()
        self.assertEqual(q_fin.status, QuotationStatus.REVISED)
        self.assertFalse(q_fin.can_be_revised)
        with self.assertRaises(ValidationError):
            revise_quotation(q_fin, self.user)

        # 4) ある版を確定したら、同じ見積番号の他の版（下書き・確定・提出済）はすべて REVISED になる
        q_b1 = create_quotation(
            self.user, title="複数版テスト", company=self.company, quotation_list=ql
        )
        add_quotation_item(
            q_b1, self.user, item_type=DocumentItemType.DETAIL, name="P1", quantity=Decimal("1"), unit_price=Decimal("5000"), tax_category=self.tax_10
        )
        q_b1 = finalize_quotation(q_b1, self.user)
        q_b2 = Quotation.objects.create(
            deal=q_b1.deal,
            quotation_list=q_b1.quotation_list,
            number=q_b1.number,
            branch_no=2,
            company=q_b1.company,
            title="同番号下書き",
            issued_on=q_b1.issued_on,
            status=QuotationStatus.DRAFT,
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )
        q_b3 = Quotation.objects.create(
            deal=q_b1.deal,
            quotation_list=q_b1.quotation_list,
            number=q_b1.number,
            branch_no=3,
            company=q_b1.company,
            title="確定する版",
            issued_on=q_b1.issued_on,
            status=QuotationStatus.DRAFT,
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )
        add_quotation_item(
            q_b3, self.user, item_type=DocumentItemType.DETAIL, name="P3", quantity=Decimal("1"), unit_price=Decimal("6000"), tax_category=self.tax_10
        )
        q_b3 = finalize_quotation(q_b3, self.user)
        q_b1.refresh_from_db()
        q_b2.refresh_from_db()
        self.assertEqual(q_b1.status, QuotationStatus.REVISED)
        self.assertEqual(q_b2.status, QuotationStatus.REVISED)

        # 5) 同じ番号に受注の版がある場合、他の版の確定・受注（Web発注含む）は拒否される
        register_internal_quotation_order(q_b3, self.user, order_channel="email")
        q_b4 = Quotation.objects.create(
            deal=q_b1.deal,
            quotation_list=q_b1.quotation_list,
            number=q_b1.number,
            branch_no=4,
            company=q_b1.company,
            title="追加下書き",
            issued_on=q_b1.issued_on,
            status=QuotationStatus.DRAFT,
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )
        add_quotation_item(
            q_b4, self.user, item_type=DocumentItemType.DETAIL, name="P4", quantity=Decimal("1"), unit_price=Decimal("7000"), tax_category=self.tax_10
        )
        with self.assertRaises(ValidationError):
            finalize_quotation(q_b4, self.user)

        q_b5 = Quotation.objects.create(
            deal=q_b1.deal,
            quotation_list=q_b1.quotation_list,
            number=q_b1.number,
            branch_no=5,
            company=q_b1.company,
            title="別確定版",
            issued_on=q_b1.issued_on,
            status=QuotationStatus.FINALIZED,
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )
        with self.assertRaises(ValidationError):
            register_internal_quotation_order(q_b5, self.user, order_channel="email")
        with self.assertRaises(ValidationError):
            register_web_quotation_order(
                q_b5,
                orderer_name="発注太郎",
                orderer_email="order@example.com",
            )

    def test_copy_to_another_deal_uses_current_profile_rounding_and_clears_previous_person(self):
        profile = CompanyProfile.load()
        profile.amount_rounding = RoundingMethod.CEIL
        profile.save()

        src = create_quotation(
            self.user,
            title="コピー元",
            company=self.company,
            person=self.person,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )
        Quotation.objects.filter(pk=src.pk).update(previous_person=self.prev_person)
        add_quotation_item(
            src,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="作業",
            quantity=Decimal("1.5"),
            unit_price=Decimal("1001"),  # ceil -> 1502
            cost_unit_price=Decimal("500"),
            tax_category=self.tax_10,
        )

        # 自社設定を FLOOR に変更した上で別案件へコピー
        profile.amount_rounding = RoundingMethod.FLOOR
        profile.save()

        comp2 = Company.objects.create(organization="株式会社コピー先")
        p2 = _make_person_with_contact("コピー先 主担当", company=comp2)
        deal2 = create_deal_with_primary_person(
            Deal(
                name="案件2",
                company=comp2,
                owner=self.user,
                deal_list=get_or_create_test_deal_list(),
            ),
            p2,
            self.user,
        )

        copied = copy_quotation(src, self.user, target_deal=deal2)
        self.assertNotEqual(copied.number, src.number)
        self.assertEqual(copied.branch_no, 1)
        self.assertEqual(copied.deal_id, deal2.id)
        self.assertEqual(copied.company_id, comp2.id)
        self.assertEqual(copied.person_id, p2.id)
        self.assertIsNone(copied.previous_person)
        self.assertEqual(copied.amount_rounding, RoundingMethod.FLOOR)
        # コピー先の FLOOR で 1.5 * 1001 = 1501.5 -> 1501 に丸め直される
        self.assertEqual(copied.items.first().amount, Decimal("1501"))

    def test_revise_supersedes_log_restores_superseded_on_cancel_unfinalize_and_blocks_archived_or_won_sibling(self):
        """確定/改訂で改訂済にした版がログ記録され、取消/確定取消で元に戻ること・アーカイブ済復元拒否・受注版ありで失注/取消からの改訂不可を検証。"""
        from django.contrib.contenttypes.models import ContentType
        from quotations.services import (
            cancel_quotation,
            lose_quotation,
            mark_quotation_submitted,
            register_internal_quotation_order,
            set_quotation_archived,
            unfinalize_quotation,
        )

        # 1) 枝番1を提出済 → 枝番2(下書き)を取消 → 枝番2から改訂した枝番3を確定 → 枝番3を取消 → 枝番1が提出済に戻る
        ql = get_or_create_test_quotation_list(created_by=self.user)
        b1 = create_quotation(
            self.user, title="枝番1提出済", company=self.company, person=self.person, quotation_list=ql
        )
        add_quotation_item(b1, self.user, item_type=DocumentItemType.DETAIL, name="P1", quantity=Decimal("1"), unit_price=Decimal("10000"), tax_category=self.tax_10)
        b1 = finalize_quotation(b1, self.user)
        b1 = mark_quotation_submitted(b1, self.user)

        b2 = revise_quotation(b1, self.user)
        b2 = cancel_quotation(b2, self.user)

        b3 = revise_quotation(b2, self.user)
        self.assertEqual(b3.branch_no, 3)
        self.assertEqual(b3.revised_from_id, b2.id)

        b3 = finalize_quotation(b3, self.user)
        b1.refresh_from_db()
        b2.refresh_from_db()
        self.assertEqual(b1.status, QuotationStatus.REVISED)
        self.assertEqual(b2.status, QuotationStatus.CANCELLED)

        ct = ContentType.objects.get_for_model(Quotation)
        fin_log = ActionLog.objects.filter(
            content_type=ct, object_id=str(b3.id), action="quotation_finalized"
        ).order_by("-created_at", "-id").first()
        self.assertIsNotNone(fin_log)
        self.assertEqual(
            [e["quotation_id"] for e in fin_log.data.get("superseded_versions", [])],
            [str(b1.id)],
        )

        # 戻し先 b1 がアーカイブ済みの場合は取消も確定取消も拒否され、b3 の状態はロールバックで変わらない
        set_quotation_archived(b1, self.user, archived=True)
        with self.assertRaises(ValidationError) as ctx_unfin:
            unfinalize_quotation(b3, self.user)
        self.assertIn("アーカイブを解除", " ".join(ctx_unfin.exception.messages))
        b3.refresh_from_db()
        self.assertEqual(b3.status, QuotationStatus.FINALIZED)

        with self.assertRaises(ValidationError) as ctx_cancel:
            cancel_quotation(b3, self.user)
        self.assertIn("アーカイブを解除", " ".join(ctx_cancel.exception.messages))
        b3.refresh_from_db()
        self.assertEqual(b3.status, QuotationStatus.FINALIZED)

        # アーカイブ解除後に確定取消 → 枝番1が提出済に戻る、再確定→取消でも枝番1が提出済に戻る
        set_quotation_archived(b1, self.user, archived=False)
        b3 = unfinalize_quotation(b3, self.user)
        b1.refresh_from_db()
        self.assertEqual(b3.status, QuotationStatus.DRAFT)
        self.assertEqual(b1.status, QuotationStatus.SUBMITTED)

        b3 = finalize_quotation(b3, self.user)
        b1.refresh_from_db()
        self.assertEqual(b1.status, QuotationStatus.REVISED)
        b3 = cancel_quotation(b3, self.user)
        b1.refresh_from_db()
        b2.refresh_from_db()
        self.assertEqual(b1.status, QuotationStatus.SUBMITTED)
        self.assertEqual(b2.status, QuotationStatus.CANCELLED)

        # 2) 同じ番号に受注の版がある場合、失注・取消の版からも改訂できない
        q_lost = create_quotation(
            self.user,
            title="失注・取消改訂ブロック",
            company=self.company,
            person=self.person,
            quotation_list=ql,
        )
        add_quotation_item(q_lost, self.user, item_type=DocumentItemType.DETAIL, name="X", quantity=Decimal("1"), unit_price=Decimal("1000"), tax_category=self.tax_10)
        q_lost = finalize_quotation(q_lost, self.user)
        q_lost = lose_quotation(q_lost, self.user, lost_reason="一旦失注")

        q_can = revise_quotation(q_lost, self.user)
        q_can = cancel_quotation(q_can, self.user)

        q_won = revise_quotation(q_lost, self.user)
        q_won = finalize_quotation(q_won, self.user)
        register_internal_quotation_order(q_won, self.user, order_channel="email")

        for blocked in (q_lost, q_can):
            blocked.refresh_from_db()
            self.assertFalse(blocked.can_be_revised)
            with self.assertRaises(ValidationError) as cm:
                revise_quotation(blocked, self.user)
            self.assertIn("複製", " ".join(cm.exception.messages))

    def test_lock_quotation_number_group_rereads_and_mark_submitted_blocks_won_sibling(self):
        """lock_quotation_number_group が再読込することと、受注済み同番号版があるとき mark_quotation_submitted が拒否すること。"""
        from django.db import connection, transaction
        from django.test.utils import CaptureQueriesContext
        from quotations.services.quotation_order import register_internal_quotation_order
        from quotations.services.quotation_status import (
            lock_quotation_number_group,
            mark_quotation_submitted,
        )

        q1 = create_quotation(
            self.user,
            title="ロック再読込テスト",
            company=self.company,
            person=self.person,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )
        add_quotation_item(
            q1,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="P1",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax_10,
        )
        q1 = finalize_quotation(q1, self.user)

        with transaction.atomic():
            with CaptureQueriesContext(connection) as queries:
                target, siblings = lock_quotation_number_group(q1.pk)
        self.assertEqual(target.pk, q1.pk)
        self.assertEqual([s.pk for s in siblings], [q1.pk])
        # number 取得 + 初回 select_for_update + 確定再取得 select_for_update で最低3クエリ発行される
        self.assertGreaterEqual(len(queries), 3)

        q2 = Quotation.objects.create(
            deal=q1.deal,
            quotation_list=q1.quotation_list,
            number=q1.number,
            branch_no=2,
            revised_from=q1,
            company=q1.company,
            person=q1.person,
            title=q1.title,
            issued_on=q1.issued_on,
            status=QuotationStatus.FINALIZED,
            owner=self.user,
            created_by=self.user,
            updated_by=self.user,
        )
        register_internal_quotation_order(q1, self.user, order_channel="email")

        with self.assertRaises(ValidationError) as cm:
            mark_quotation_submitted(q2, self.user)
        self.assertIn("提出済にできません", " ".join(cm.exception.messages))
