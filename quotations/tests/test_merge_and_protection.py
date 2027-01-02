"""会社・パーソンのマージ・復元による帳票付け替えと削除保護のテスト（仕様書 §12.4 / §17）。"""

from datetime import date, timedelta
from decimal import Decimal
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db.models import ProtectedError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from companies.models import Company
from companies.services import execute_company_merge
from contacts.models import Contact
from deals.models import Deal, Stage
from duplicates.forms import MergeForm, MergeUndoForm
from duplicates.models import DuplicateCandidate, PersonMergeLog
from duplicates.services.merge_executor import Execute_Merge_Only, Execute_Merge_Undo
from persons.models import Person
from permissions.test_helpers import (
    create_test_deal,
    create_test_invoice,
    create_test_person,
    get_or_create_test_quotation_list,
)
from quotations.models import (
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationItem,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    add_quotation_item,
    copy_quotation,
    create_quotation,
    finalize_quotation,
    mark_quotation_submitted,
    revise_quotation,
    update_quotation_header,
)
from permissions.test_helpers import create_test_deal, create_test_person

User = get_user_model()


def _make_person_with_primary(full_name: str, *, company=None, created_by=None):
    person = create_test_person()
    contact = Contact.objects.create(
        person=person,
        status=Contact.Status.PRIMARY,
        full_name=full_name,
        company=company,
        postal_code="460-0001",
        address="名古屋市中区1-1",
        created_by=created_by,
    )
    person.primary_contact = contact
    person.save(update_fields=["primary_contact", "updated_at"])
    return person, contact


def _make_candidate(person_a, person_b, *, score=120):
    if person_a.id > person_b.id:
        person_a, person_b = person_b, person_a
    return DuplicateCandidate.objects.create(
        person_a=person_a,
        person_b=person_b,
        score=score,
        rank=DuplicateCandidate.Rank.EXACT_MATCH,
        review_status=DuplicateCandidate.ReviewStatus.PENDING,
        group_id=uuid.uuid4(),
        review_result=[],
    )


class QuotationInvoiceMergeTransferTests(TestCase):
    """仕様書 §12.4 / §17「会社・パーソンのマージ」の網羅テスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="merge_q_user", password="pw")
        cls.other_user = User.objects.create_user(username="merge_q_other", password="pw")
        doc_admin = Group.objects.get(name="document_admin")
        cls.user.groups.add(doc_admin)
        cls.other_user.groups.add(doc_admin)
        cls.user.user_permissions.add(
            Permission.objects.get(codename="merge_person", content_type__app_label="persons"),
            Permission.objects.get(codename="undo_merge", content_type__app_label="persons"),
        )
        cls.tax10 = TaxCategory.objects.get(is_default=True)

    def _create_quotation_with_status(
        self,
        *,
        company=None,
        person=None,
        deal=None,
        target_status: str,
        title: str,
        creator=None,
    ) -> Quotation:
        actor = creator or self.user
        q = create_quotation(
            actor,
            deal=deal,
            quotation_list=(
                None if deal is not None else get_or_create_test_quotation_list(created_by=actor)
            ),
            company=company,
            person=person,
            title=title,
            issued_on=date(2026, 12, 13),
        )
        if target_status == QuotationStatus.DRAFT:
            return q

        add_quotation_item(
            q,
            actor,
            item_type=DocumentItemType.DETAIL,
            name="保守作業",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, actor)
        if target_status == QuotationStatus.FINALIZED:
            return q
        if target_status == QuotationStatus.SUBMITTED:
            return mark_quotation_submitted(q, actor)
        if target_status == QuotationStatus.WON:
            Quotation.objects.filter(pk=q.pk).update(
                status=QuotationStatus.WON,
                closed_at=timezone.now(),
            )
            q.refresh_from_db()
            return q
        raise ValueError(target_status)

    def _create_invoice(
        self,
        *,
        company=None,
        person=None,
        deal=None,
        status: str = InvoiceStatus.DRAFT,
        number: str,
        recipient_name: str = "",
        recipient_address: str = "",
        recipient_title: str = "",
    ) -> Invoice:
        return create_test_invoice(
            deal=deal,
            number=number,
            company=company,
            person=person,
            title=f"請求書 {number}",
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            status=status,
            recipient_name=recipient_name,
            recipient_address=recipient_address,
            recipient_title=recipient_title,
            created_by=self.other_user,
            updated_by=self.other_user,
        )

    def _run_person_merge(self, surviving: Person, merged: Person) -> PersonMergeLog:
        candidate = _make_candidate(surviving, merged)
        choice = "person_a" if candidate.person_a_id == surviving.id else "person_b"
        form = MergeForm(
            candidate=candidate,
            surviving_person=surviving,
            merged_person=merged,
            data={
                "review_decision": "merged",
                "review_result": ["same_card"],
                "surviving_person_choice": choice,
                "note": "帳票付け替えテスト",
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        Execute_Merge_Only(candidate, surviving, merged, form, self.user)
        return PersonMergeLog.objects.filter(
            surviving_person=surviving,
            merged_person=merged,
        ).latest("executed_at")

    def _run_person_undo(self, merge_log: PersonMergeLog) -> dict:
        form = MergeUndoForm(data={"confirmed": "on", "note": "帳票復元テスト"})
        self.assertTrue(form.is_valid(), form.errors)
        return Execute_Merge_Undo(merge_log, form, self.user)

    def test_company_merge_transfers_quotations_and_invoices_across_all_statuses_without_modifying_snapshots_or_logs(
        self,
    ):
        """会社マージで全状態の帳票会社が付け替わり、宛先文字・更新日時/更新者・帳票ログが不変で復元もないこと。"""
        surviving = Company.objects.create(organization="統合先株式会社", address="東京都千代田区1-1")
        merged_a = Company.objects.create(organization="旧A株式会社", address="大阪府大阪市2-2")
        merged_b = Company.objects.create(organization="旧B株式会社", address="愛知県名古屋市3-3")

        p_a, _ = _make_person_with_primary("担当A", company=merged_a, created_by=self.user)
        p_b, _ = _make_person_with_primary("担当B", company=merged_b, created_by=self.user)

        q_draft = self._create_quotation_with_status(
            company=merged_a, person=p_a, target_status=QuotationStatus.DRAFT, title="下書き見積", creator=self.other_user
        )
        q_final = self._create_quotation_with_status(
            company=merged_a, person=p_a, target_status=QuotationStatus.FINALIZED, title="確定見積", creator=self.other_user
        )
        q_sub = self._create_quotation_with_status(
            company=merged_b, person=p_b, target_status=QuotationStatus.SUBMITTED, title="提出見積", creator=self.other_user
        )
        q_won = self._create_quotation_with_status(
            company=merged_b, person=None, target_status=QuotationStatus.WON, title="受注見積", creator=self.other_user
        )
        inv_issued = self._create_invoice(
            company=merged_a,
            person=None,
            status=InvoiceStatus.ISSUED,
            number="INV-2026-9001",
            recipient_name="旧A株式会社",
            recipient_address="大阪府大阪市2-2",
            recipient_title="御中",
        )
        inv_surviving = self._create_invoice(
            company=surviving,
            person=None,
            status=InvoiceStatus.DRAFT,
            number="INV-2026-9002",
        )

        # updated_at を過去に固定し、QuerySet.update で更新されないことを厳密に確認する
        past_dt = timezone.now() - timedelta(days=5)
        Quotation.objects.filter(pk__in=[q_draft.pk, q_final.pk, q_sub.pk, q_won.pk]).update(
            updated_at=past_dt
        )
        Invoice.objects.filter(pk=inv_issued.pk).update(updated_at=past_dt)
        for obj in (q_draft, q_final, q_sub, q_won, inv_issued):
            obj.refresh_from_db()

        log_count_before = ActionLog.objects.filter(
            action__startswith="quotation_"
        ).count() + ActionLog.objects.filter(action__startswith="invoice_").count()

        execute_company_merge(surviving, [merged_a, merged_b], user=self.user)

        for q in (q_draft, q_final, q_sub, q_won):
            q.refresh_from_db()
            self.assertEqual(q.company, surviving)
            self.assertEqual(q.updated_at, past_dt)
            self.assertEqual(q.updated_by, self.other_user)

        # 確定済みの宛先文字が変わっていないこと
        self.assertEqual(q_final.recipient_name, "旧A株式会社")
        self.assertEqual(q_final.recipient_address, "大阪府大阪市2-2")
        self.assertEqual(q_final.recipient_title, "御中")
        self.assertEqual(q_sub.recipient_name, "旧B株式会社")
        self.assertEqual(q_sub.recipient_address, "愛知県名古屋市3-3")
        self.assertEqual(q_sub.recipient_title, "御中")

        inv_issued.refresh_from_db()
        inv_surviving.refresh_from_db()
        self.assertEqual(inv_issued.company, surviving)
        self.assertEqual(inv_issued.recipient_name, "旧A株式会社")
        self.assertEqual(inv_issued.recipient_address, "大阪府大阪市2-2")
        self.assertEqual(inv_issued.recipient_title, "御中")
        self.assertEqual(inv_issued.updated_at, past_dt)
        self.assertEqual(inv_issued.updated_by, self.other_user)
        # 同じ統合先に複数帳票が並んでもエラーにならない
        self.assertEqual(Invoice.objects.filter(company=surviving).count(), 2)
        self.assertEqual(Quotation.objects.filter(company=surviving).count(), 4)

        # 帳票個別の操作ログが増えていないこと（会社マージログのみ）
        log_count_after = ActionLog.objects.filter(
            action__startswith="quotation_"
        ).count() + ActionLog.objects.filter(action__startswith="invoice_").count()
        self.assertEqual(log_count_after, log_count_before)
        self.assertEqual(ActionLog.objects.filter(action="company_merged").count(), 2)
        # 会社マージに復元機能はない（元の会社は merged のまま）
        merged_a.refresh_from_db()
        self.assertEqual(merged_a.status, Company.Status.MERGED)

    def test_person_merge_and_undo_across_statuses_preserves_snapshots_and_handles_multistep(
        self,
    ):
        """パーソンマージで全状態の帳票 person が付け替わり previous_person が記録され、復元・多段マージも仕様どおり動くこと。"""
        surviving, _ = _make_person_with_primary("残るA", created_by=self.user)
        merged_b, _ = _make_person_with_primary("統合B", created_by=self.user)
        merged_x, _ = _make_person_with_primary("統合X", created_by=self.user)

        # 統合X が持つ帳票（個人客：会社なし、§14-34 制約も満たす）
        q_x_final = self._create_quotation_with_status(
            company=None, person=merged_x, target_status=QuotationStatus.FINALIZED, title="X確定", creator=self.other_user
        )
        inv_x_issued = self._create_invoice(
            company=None,
            person=merged_x,
            status=InvoiceStatus.ISSUED,
            number="INV-2026-9101",
            recipient_name="統合X",
            recipient_address="〒460-0001 名古屋市中区1-1",
            recipient_title="様",
        )

        # 1段階目: X -> B マージ
        log_xb = self._run_person_merge(merged_b, merged_x)
        q_x_final.refresh_from_db()
        inv_x_issued.refresh_from_db()
        self.assertEqual(q_x_final.person, merged_b)
        self.assertEqual(q_x_final.previous_person, merged_x)
        self.assertEqual(q_x_final.recipient_name, "統合X")
        self.assertEqual(q_x_final.recipient_title, "様")
        self.assertEqual(inv_x_issued.person, merged_b)
        self.assertEqual(inv_x_issued.previous_person, merged_x)

        # B 自身が持つ帳票（下書き・提出済・受注）と、A 自身が持つ帳票
        q_b_draft = self._create_quotation_with_status(
            company=None, person=merged_b, target_status=QuotationStatus.DRAFT, title="B下書き", creator=self.other_user
        )
        q_b_sub = self._create_quotation_with_status(
            company=None, person=merged_b, target_status=QuotationStatus.SUBMITTED, title="B提出", creator=self.other_user
        )
        q_b_won = self._create_quotation_with_status(
            company=None, person=merged_b, target_status=QuotationStatus.WON, title="B受注", creator=self.other_user
        )
        q_a_own = self._create_quotation_with_status(
            company=None, person=surviving, target_status=QuotationStatus.DRAFT, title="A自社担当", creator=self.other_user
        )

        past_dt = timezone.now() - timedelta(days=3)
        Quotation.objects.filter(
            pk__in=[q_x_final.pk, q_b_draft.pk, q_b_sub.pk, q_b_won.pk, q_a_own.pk]
        ).update(updated_at=past_dt)
        Invoice.objects.filter(pk=inv_x_issued.pk).update(updated_at=past_dt)

        log_count_before = ActionLog.objects.filter(
            action__startswith="quotation_"
        ).count() + ActionLog.objects.filter(action__startswith="invoice_").count()

        # 2段階目: B -> A マージ（X 由来の帳票も previous_person が B に上書きされて問題なく移る）
        log_ba = self._run_person_merge(surviving, merged_b)
        log_xb.refresh_from_db()
        self.assertEqual(log_xb.status, PersonMergeLog.Status.LOCKED)

        for doc in (q_x_final, q_b_draft, q_b_sub, q_b_won, inv_x_issued):
            doc.refresh_from_db()
            self.assertEqual(doc.person, surviving)
            self.assertEqual(doc.previous_person, merged_b)
            self.assertEqual(doc.updated_at, past_dt)
            self.assertEqual(doc.updated_by, self.other_user)

        q_a_own.refresh_from_db()
        self.assertEqual(q_a_own.person, surviving)
        self.assertIsNone(q_a_own.previous_person)

        # 宛先スナップショット不変 & 帳票個別ログ増加なし
        self.assertEqual(q_x_final.recipient_name, "統合X")
        self.assertEqual(q_b_sub.recipient_name, "統合B")
        self.assertEqual(inv_x_issued.recipient_name, "統合X")
        log_count_after = ActionLog.objects.filter(
            action__startswith="quotation_"
        ).count() + ActionLog.objects.filter(action__startswith="invoice_").count()
        self.assertEqual(log_count_after, log_count_before)

        # B -> A 復元: 戻り値辞書に帳票の項目は増えない
        undo_result = self._run_person_undo(log_ba)
        self.assertEqual(
            set(undo_result.keys()),
            {
                "contacts_restored_count",
                "deal_persons_restored_count",
                "activity_persons_restored_count",
                "event_persons_restored_count",
                "task_persons_restored_count",
            },
        )

        for doc in (q_x_final, q_b_draft, q_b_sub, q_b_won, inv_x_issued):
            doc.refresh_from_db()
            self.assertEqual(doc.person, merged_b)
            self.assertIsNone(doc.previous_person)
            self.assertEqual(doc.updated_at, past_dt)
            self.assertEqual(doc.updated_by, self.other_user)

        # A 自身の行は戻らない
        q_a_own.refresh_from_db()
        self.assertEqual(q_a_own.person, surviving)
        self.assertIsNone(q_a_own.previous_person)

        # X -> B は locked かつ previous_person も空なので X へは戻らない
        log_xb.refresh_from_db()
        self.assertEqual(log_xb.status, PersonMergeLog.Status.LOCKED)

    def test_previous_person_cleared_on_manual_change_and_not_copied_on_revise_or_copy(
        self,
    ):
        """マージ以外での担当者変更で previous_person が空になり、改訂・コピーで写らないこと、および再変更された行は復元されないこと。"""
        surviving, _ = _make_person_with_primary("残るA", created_by=self.user)
        merged, _ = _make_person_with_primary("統合B", created_by=self.user)
        third, _ = _make_person_with_primary("別担当者C", created_by=self.user)
        comp = Company.objects.create(organization="取引先C")

        q_edit = self._create_quotation_with_status(
            company=comp, person=merged, target_status=QuotationStatus.DRAFT, title="ヘッダ変更対象"
        )
        q_final = self._create_quotation_with_status(
            company=comp, person=merged, target_status=QuotationStatus.FINALIZED, title="改訂・コピー元"
        )

        merge_log = self._run_person_merge(surviving, merged)
        q_edit.refresh_from_db()
        q_final.refresh_from_db()
        self.assertEqual(q_edit.previous_person, merged)
        self.assertEqual(q_final.previous_person, merged)

        # 改訂・コピーでは previous_person を写さない（§12.4）
        revised = revise_quotation(q_final, self.user)
        self.assertEqual(revised.person, surviving)
        self.assertIsNone(revised.previous_person)

        copied = copy_quotation(
            q_final,
            self.user,
            quotation_list=get_or_create_test_quotation_list(created_by=self.user),
        )
        self.assertEqual(copied.person, surviving)
        self.assertIsNone(copied.previous_person)

        # マージ以外（update_quotation_header）で相手先担当者を変えると previous_person が空になる
        update_quotation_header(q_edit, self.user, person=third)
        q_edit.refresh_from_db()
        self.assertEqual(q_edit.person, third)
        self.assertIsNone(q_edit.previous_person)

        # このあとマージを復元しても、person=third に変わった q_edit は戻らない
        self._run_person_undo(merge_log)
        q_edit.refresh_from_db()
        q_final.refresh_from_db()
        self.assertEqual(q_edit.person, third)
        self.assertIsNone(q_edit.previous_person)
        self.assertEqual(q_final.person, merged)
        self.assertIsNone(q_final.previous_person)


class ProtectedDeletionTests(TestCase):
    """方針2：帳票が参照する会社・パーソン・案件の削除禁止と管理画面保護の検証。"""

    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            username="protect_su", password="pw", email="su@example.com"
        )
        cls.company = Company.objects.create(organization="削除禁止テスト社")
        cls.person, _ = _make_person_with_primary(
            "削除禁止テスト人", company=cls.company, created_by=cls.superuser
        )
        cls.deal = create_test_deal(
            name="削除禁止テスト案件",
            company=cls.company,
            owner=cls.superuser,
            stage=Stage.INITIAL_MEETING,
        )
        cls.quotation = create_quotation(
            cls.superuser,
            deal=cls.deal,
            company=cls.company,
            person=cls.person,
            title="保護対象見積",
            issued_on=date(2026, 12, 13),
        )
        cls.invoice = create_test_invoice(
            deal=cls.deal,
            number="INV-2026-9991",
            company=cls.company,
            person=cls.person,
            title="保護対象請求",
            issued_on=date(2026, 12, 13),
            transaction_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            created_by=cls.superuser,
        )

    def test_orm_delete_raises_protected_error_for_company_person_deal(self):
        """見積書・請求書が参照している会社・パーソン・案件の物理削除が ProtectedError で拒否されること。"""
        with self.assertRaises(ProtectedError):
            self.company.delete()
        with self.assertRaises(ProtectedError):
            self.person.delete()
        with self.assertRaises(ProtectedError):
            self.deal.delete()

        self.assertTrue(Company.objects.filter(pk=self.company.pk).exists())
        self.assertTrue(Person.objects.filter(pk=self.person.pk).exists())
        self.assertTrue(Deal.objects.filter(pk=self.deal.pk).exists())

    def test_admin_delete_views_show_protection_without_500(self):
        """管理画面の削除確認で 500 にならず保護画面（200）が表示され、レコードが残ること。"""
        client = Client()
        client.force_login(self.superuser)

        targets = [
            (
                reverse("admin:companies_company_delete", args=[self.company.pk]),
                Company,
                self.company.pk,
            ),
            (
                reverse("admin:persons_person_delete", args=[self.person.pk]),
                Person,
                self.person.pk,
            ),
            (
                reverse("admin:deals_deal_delete", args=[self.deal.pk]),
                Deal,
                self.deal.pk,
            ),
        ]
        for url, model_cls, pk in targets:
            res_get = client.get(url)
            self.assertEqual(res_get.status_code, 200)
            self.assertContains(res_get, "削除できません")
            # 念のため POST しても 500 にならず保護画面を返し、削除されない
            res_post = client.post(url, {"post": "yes"})
            self.assertEqual(res_post.status_code, 200)
            self.assertTrue(model_cls.objects.filter(pk=pk).exists())
