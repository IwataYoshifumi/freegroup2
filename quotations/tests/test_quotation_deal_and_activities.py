"""案件連動・案件付け替え/紐づけ・活動関連見積書の単体テスト（仕様書 §6.7 / §11 / §12.1）。"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from activities.models import Activity
from companies.models import Company
from deals.models import Deal, Stage
from deals.services import (
    apply_won_quotations_to_deal_amount,
    change_deal_stage,
)
from mailings.models import Campaign, EmailTemplate, MailingList
from quotations.models import (
    DocumentItemType,
    Quotation,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    add_quotation_item,
    create_quotation,
    finalize_quotation,
    link_quotation_to_deal,
    mark_quotation_submitted,
    reassign_quotation_deal,
)
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_test_activity,
    create_test_campaign,
    create_test_deal,
    get_or_create_test_quotation_list,
)

User = get_user_model()


class QuotationDealAndActivitiesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        cls.sales_role = Group.objects.get(name="document_editor")
        cls.deal_editor_grp = Group.objects.get(name="deal_editor")
        cls.act_editor_grp = Group.objects.get(name="activity_editor")

        cls.user_a = User.objects.create_user(username="qa_deal_user", password="pw", role=viewer_role)
        cls.user_a.groups.add(cls.sales_role, cls.deal_editor_grp, cls.act_editor_grp)

        cls.user_b = User.objects.create_user(username="qb_deal_user", password="pw", role=viewer_role)
        cls.user_b.groups.add(cls.sales_role, cls.deal_editor_grp, cls.act_editor_grp)

        cls.company = Company.objects.create(organization="株式会社案件連動テスト")
        cls.deal_1 = create_test_deal(
            name="案件1",
            company=cls.company,
            owner=cls.user_a,
            stage=Stage.INITIAL_MEETING,
        )
        cls.deal_2 = create_test_deal(
            name="案件2",
            company=cls.company,
            owner=cls.user_a,
            stage=Stage.NEEDS_ANALYSIS,
        )
        cls.deal_b = create_test_deal(
            name="他人の案件",
            company=cls.company,
            owner=cls.user_b,
            stage=Stage.INITIAL_MEETING,
            deal_list=create_restricted_deal_list(cls.user_b),
        )
        cls.tax_10 = TaxCategory.objects.get(is_default=True)

    def test_reassign_and_unlink_quotation_deal_does_not_touch_activities(self):
        q = create_quotation(
            self.user_a,
            title="付け替え対象",
            company=self.company,
            deal=self.deal_1,
        )
        act = create_test_activity(
            deal=self.deal_1,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
            created_by=self.user_a,
        )

        # 付け替え権限のない案件には失敗
        with self.assertRaises(PermissionDenied):
            reassign_quotation_deal(q, self.user_a, new_deal=self.deal_b)

        # deal_1 -> deal_2 付け替えでも活動報告の案件は変更されない
        q = reassign_quotation_deal(q, self.user_a, new_deal=self.deal_2)
        act.refresh_from_db()
        self.assertEqual(q.deal_id, self.deal_2.id)
        self.assertEqual(act.deal_id, self.deal_1.id)
        self.assertTrue(ActionLog.objects.filter(action="quotation_deal_reassigned").exists())

        # 案件なしにする → 活動報告の案件は変更されない
        q = reassign_quotation_deal(
            q,
            self.user_a,
            new_deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user_a),
        )
        act.refresh_from_db()
        self.assertIsNone(q.deal_id)
        self.assertEqual(act.deal_id, self.deal_1.id)
        self.assertTrue(ActionLog.objects.filter(action="quotation_deal_unlinked").exists())

        # 確定後は案件付け替え不可
        add_quotation_item(
            q, self.user_a, item_type=DocumentItemType.DETAIL, name="x", quantity=Decimal("1"), unit_price=Decimal("100"), tax_category=self.tax_10
        )
        q = finalize_quotation(q, self.user_a)
        with self.assertRaises(ValidationError):
            reassign_quotation_deal(q, self.user_a, new_deal=None)

    def test_link_quotation_to_deal_does_not_touch_activities(self):
        q = create_quotation(
            self.user_a,
            title="案件なし見積",
            company=self.company,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user_a),
        )
        add_quotation_item(
            q, self.user_a, item_type=DocumentItemType.DETAIL, name="x", quantity=Decimal("1"), unit_price=Decimal("1000"), tax_category=self.tax_10
        )
        q = finalize_quotation(q, self.user_a)
        q = mark_quotation_submitted(q, self.user_a)

        act_no_deal = create_test_activity(
            deal=None,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
        )

        # アーカイブ済み案件には紐づけ不可
        archived_deal = create_test_deal(
            name="アーカイブ案件",
            company=self.company,
            owner=self.user_a,
            is_archived=True,
        )
        with self.assertRaises(ValidationError):
            link_quotation_to_deal(q, self.user_a, deal=archived_deal)

        # キャンペーン付き活動があっても見積書の案件紐づけは成功する
        ml = MailingList.objects.create(name="テストリスト", created_by=self.user_a)
        tpl = EmailTemplate.objects.create(
            name="テストテンプレ", subject="件名", body="本文", created_by=self.user_a
        )
        camp = create_test_campaign(
            name="キャンペーン", template=tpl, mailing_list=ml, created_by=self.user_a
        )
        create_test_activity(
            campaign=camp,
            activity_type=Activity.ActivityType.OTHER,
            occurred_at=timezone.now(),
            user=self.user_a,
        )

        # 確定・提出済の見積を後から紐づけでき、案件のステージ・活動は変更されない
        res = link_quotation_to_deal(q, self.user_a, deal=self.deal_1)
        act_no_deal.refresh_from_db()
        self.deal_1.refresh_from_db()
        self.assertEqual(res.quotation.deal_id, self.deal_1.id)
        self.assertIsNone(act_no_deal.deal_id)
        self.assertEqual(self.deal_1.stage, Stage.INITIAL_MEETING)
        self.assertFalse(res.deal_closed_warning)
        self.assertTrue(ActionLog.objects.filter(action="quotation_deal_linked").exists())

    def test_change_deal_stage_and_apply_won_quotations_to_deal_amount(self):
        # change_deal_stage: オープン間のみ変更可、受注・失注は拒否
        updated = change_deal_stage(self.deal_1, Stage.QUOTATION, self.user_a)
        self.assertEqual(updated.stage, Stage.QUOTATION)
        with self.assertRaises(ValueError):
            change_deal_stage(updated, Stage.WON, self.user_a)
        with self.assertRaises(PermissionDenied):
            change_deal_stage(self.deal_b, Stage.QUOTATION, self.user_a)

        # 金額反映：受注（won）の円見積（アーカイブ含む）の税抜合計のみ加算（下書き・確定・提出済・改訂済・失注・取消・USD・案件なしは除外）
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7101",
            company=self.company,
            title="受注1",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.WON,
            subtotal=Decimal("100000"),
            tax_amount=Decimal("10000"),
            total=Decimal("110000"),
            closed_at=timezone.now(),
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7102",
            company=self.company,
            title="追加受注2（アーカイブ）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.WON,
            subtotal=Decimal("50000"),
            tax_amount=Decimal("5000"),
            total=Decimal("55000"),
            closed_at=timezone.now(),
            is_archived=True,
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7103",
            company=self.company,
            title="提出済（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.SUBMITTED,
            subtotal=Decimal("30000"),
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7106",
            company=self.company,
            title="下書き（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.DRAFT,
            subtotal=Decimal("20000"),
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7110",
            company=self.company,
            title="改訂済（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.REVISED,
            subtotal=Decimal("40000"),
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7107",
            company=self.company,
            title="失注（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.LOST,
            subtotal=Decimal("77777"),
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7108",
            company=self.company,
            title="取消（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.CANCELLED,
            subtotal=Decimal("66666"),
            owner=self.user_a,
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7104",
            company=self.company,
            title="USD受注（除外）",
            issued_on=date(2026, 12, 13),
            currency="USD",
            status=QuotationStatus.WON,
            subtotal=Decimal("500.00"),
            closed_at=timezone.now(),
            owner=self.user_a,
            created_by=self.user_a,
        )
        # 案件なし見積（除外）
        Quotation.objects.create(
            deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user_a),
            number="Q-2026-7105",
            company=self.company,
            title="案件なし受注（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.WON,
            subtotal=Decimal("88888"),
            closed_at=timezone.now(),
            owner=self.user_a,
            created_by=self.user_a,
        )

        deal_after = apply_won_quotations_to_deal_amount(self.deal_1, self.user_a)
        self.assertEqual(deal_after.amount, 150000)
        self.assertTrue(ActionLog.objects.filter(action="deal_amount_applied").exists())

        # close_deal は deal.amount を自動上書きしないこと
        from deals.services import close_deal

        closed_deal = close_deal(deal_after, Stage.WON, self.user_a)
        self.assertEqual(closed_deal.amount, 150000)

        # 負の合計になる場合は MinValueValidator(0) で ValidationError になること
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7109",
            company=self.company,
            title="過大値引受注",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.WON,
            subtotal=Decimal("-500000"),
            closed_at=timezone.now(),
            owner=self.user_a,
            created_by=self.user_a,
        )
        with self.assertRaises(ValidationError):
            apply_won_quotations_to_deal_amount(self.deal_1, self.user_a)

    def test_activity_create_and_edit_views_do_not_have_quotation_field(self):
        act = create_test_activity(
            deal=self.deal_1,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
            created_by=self.user_a,
        )
        self.client.force_login(self.user_a)
        res_create = self.client.get(reverse("activities:activity_create"))
        self.assertEqual(res_create.status_code, 200)
        self.assertNotIn("quotation", res_create.context["form"].fields)
        self.assertNotContains(res_create, "関連見積書")

        res_update = self.client.get(reverse("activities:activity_update", kwargs={"pk": act.pk}))
        self.assertEqual(res_update.status_code, 200)
        self.assertNotIn("quotation", res_update.context["form"].fields)
        self.assertNotContains(res_update, "関連見積書")
