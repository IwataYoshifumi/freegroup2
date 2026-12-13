"""案件連動・案件付け替え/紐づけ・活動関連見積書の単体テスト（仕様書 §6.7 / §11 / §12.1）。"""

from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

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

User = get_user_model()


class QuotationDealAndActivitiesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Group.objects.get(name="document_editor")
        cls.deal_editor_grp = Group.objects.get(name="deal_editor")
        cls.act_editor_grp = Group.objects.get(name="activity_editor")

        cls.user_a = User.objects.create_user(username="qa_deal_user", password="pw")
        cls.user_a.groups.add(cls.sales_role, cls.deal_editor_grp, cls.act_editor_grp)

        cls.user_b = User.objects.create_user(username="qb_deal_user", password="pw")
        cls.user_b.groups.add(cls.sales_role, cls.deal_editor_grp, cls.act_editor_grp)

        cls.company = Company.objects.create(organization="株式会社案件連動テスト")
        cls.deal_1 = Deal.objects.create(
            name="案件1",
            company=cls.company,
            owner=cls.user_a,
            stage=Stage.INITIAL_MEETING,
        )
        cls.deal_2 = Deal.objects.create(
            name="案件2",
            company=cls.company,
            owner=cls.user_a,
            stage=Stage.NEEDS_ANALYSIS,
        )
        cls.deal_b = Deal.objects.create(
            name="他人の案件",
            company=cls.company,
            owner=cls.user_b,
            stage=Stage.INITIAL_MEETING,
        )
        cls.tax_10 = TaxCategory.objects.get(is_default=True)

    def test_reassign_and_unlink_quotation_deal_syncs_activities(self):
        q = create_quotation(
            self.user_a,
            title="付け替え対象",
            company=self.company,
            deal=self.deal_1,
        )
        act = Activity.objects.create(
            deal=self.deal_1,
            quotation=q,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
            created_by=self.user_a,
        )

        # 付け替え権限のない案件には失敗
        with self.assertRaises(PermissionDenied):
            reassign_quotation_deal(q, self.user_a, new_deal=self.deal_b)

        # deal_1 -> deal_2 付け替えで関連活動も同じ案件へ
        q = reassign_quotation_deal(q, self.user_a, new_deal=self.deal_2)
        act.refresh_from_db()
        self.assertEqual(q.deal_id, self.deal_2.id)
        self.assertEqual(act.deal_id, self.deal_2.id)
        self.assertTrue(ActionLog.objects.filter(action="quotation_deal_reassigned").exists())

        # 案件なしにする → 関連活動の案件も外れる
        q = reassign_quotation_deal(q, self.user_a, new_deal=None)
        act.refresh_from_db()
        self.assertIsNone(q.deal_id)
        self.assertIsNone(act.deal_id)
        self.assertTrue(ActionLog.objects.filter(action="quotation_deal_unlinked").exists())

        # 確定後は案件付け替え不可
        add_quotation_item(
            q, self.user_a, item_type=DocumentItemType.DETAIL, name="x", quantity=Decimal("1"), unit_price=Decimal("100"), tax_category=self.tax_10
        )
        q = finalize_quotation(q, self.user_a)
        with self.assertRaises(ValidationError):
            reassign_quotation_deal(q, self.user_a, new_deal=None)

    def test_link_quotation_to_deal_rules_and_campaign_conflict(self):
        q = create_quotation(self.user_a, title="案件なし見積", company=self.company)
        add_quotation_item(
            q, self.user_a, item_type=DocumentItemType.DETAIL, name="x", quantity=Decimal("1"), unit_price=Decimal("1000"), tax_category=self.tax_10
        )
        q = finalize_quotation(q, self.user_a)
        q = mark_quotation_submitted(q, self.user_a)

        act_no_deal = Activity.objects.create(
            deal=None,
            quotation=q,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
        )

        # アーカイブ済み案件には紐づけ不可
        archived_deal = Deal.objects.create(
            name="アーカイブ案件",
            company=self.company,
            owner=self.user_a,
            is_archived=True,
        )
        with self.assertRaises(ValidationError):
            link_quotation_to_deal(q, self.user_a, deal=archived_deal)

        # キャンペーン付き活動がある場合はエラーで止める（§6.7 / §12.1）
        ml = MailingList.objects.create(name="テストリスト", created_by=self.user_a)
        tpl = EmailTemplate.objects.create(
            name="テストテンプレ", subject="件名", body="本文", created_by=self.user_a
        )
        camp = Campaign.objects.create(
            name="キャンペーン", template=tpl, mailing_list=ml, created_by=self.user_a
        )
        act_camp = Activity.objects.create(
            campaign=camp,
            quotation=q,
            activity_type=Activity.ActivityType.OTHER,
            occurred_at=timezone.now(),
            user=self.user_a,
        )
        with self.assertRaises(ValidationError):
            link_quotation_to_deal(q, self.user_a, deal=self.deal_1)
        act_camp.delete()

        # 確定・提出済の見積を後から紐づけできる＋ステージ確認フラグ・関連活動の案件補完
        res = link_quotation_to_deal(q, self.user_a, deal=self.deal_1)
        act_no_deal.refresh_from_db()
        self.assertEqual(res.quotation.deal_id, self.deal_1.id)
        self.assertEqual(act_no_deal.deal_id, self.deal_1.id)
        self.assertTrue(res.suggest_deal_stage_quotation)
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

        # 金額反映：受注した円見積の税抜合計だけを加算（他状態・USD は除外）
        q_won_1 = Quotation.objects.create(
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
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7102",
            company=self.company,
            title="追加受注2",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.WON,
            subtotal=Decimal("50000"),
            tax_amount=Decimal("5000"),
            total=Decimal("55000"),
            closed_at=timezone.now(),
            created_by=self.user_a,
        )
        Quotation.objects.create(
            deal=self.deal_1,
            number="Q-2026-7103",
            company=self.company,
            title="提出済（未受注）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.SUBMITTED,
            subtotal=Decimal("999999"),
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
            created_by=self.user_a,
        )
        # 案件なし見積（除外）
        Quotation.objects.create(
            deal=None,
            number="Q-2026-7105",
            company=self.company,
            title="案件なし受注（除外）",
            issued_on=date(2026, 12, 13),
            currency="JPY",
            status=QuotationStatus.WON,
            subtotal=Decimal("88888"),
            closed_at=timezone.now(),
            created_by=self.user_a,
        )

        deal_after = apply_won_quotations_to_deal_amount(self.deal_1, self.user_a)
        self.assertEqual(deal_after.amount, 150000)
        self.assertTrue(ActionLog.objects.filter(action="deal_amount_applied").exists())

    def test_activity_clean_and_edit_view_quotation_choices(self):
        q_a = create_quotation(self.user_a, title="Aの見積", company=self.company, deal=self.deal_1)
        q_b = create_quotation(self.user_b, title="Bの見積", company=self.company, deal=self.deal_b)
        q_other_deal = create_quotation(self.user_a, title="別案件の見積", company=self.company, deal=self.deal_2)

        # 別案件の見積を Activity に設定すると clean() が弾く
        bad_act = Activity(
            deal=self.deal_1,
            quotation=q_other_deal,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
        )
        with self.assertRaises(ValidationError):
            bad_act.full_clean()

        # ActivityUpdateView の選択肢には閲覧できる同案件の見積だけが出る（§12.1 / §17）
        act = Activity.objects.create(
            deal=self.deal_1,
            activity_type=Activity.ActivityType.EMAIL,
            occurred_at=timezone.now(),
            user=self.user_a,
            created_by=self.user_a,
        )
        self.client.force_login(self.user_a)
        res = self.client.get(reverse("activities:activity_update", kwargs={"pk": act.pk}))
        self.assertEqual(res.status_code, 200)
        qs = res.context["form"].fields["quotation"].queryset
        self.assertIn(q_a, qs)
        self.assertNotIn(q_b, qs)
        self.assertNotIn(q_other_deal, qs)
