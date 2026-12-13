"""見積画面（一覧・作成・詳細・ヘッダ編集・状態操作・案件操作）のテスト（仕様書 §6 / §12.1 / §13.1 / §16.1 / §17）。"""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from activities.models import Activity, ActivityType
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealPerson, DealUser, PersonRole, Stage
from deals.services import create_deal_with_primary_person
from persons.models import Person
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
    mark_quotation_submitted,
)

User = get_user_model()


def _make_active_person(full_name: str, *, company=None) -> Person:
    person = Person.objects.create()
    contact = Contact.objects.create(
        person=person,
        status=Contact.Status.PRIMARY,
        last_name=full_name,
        full_name=full_name,
        company=company,
        postal_code="460-0001",
        address="名古屋市中区1-1",
    )
    person.primary_contact = contact
    person.save(update_fields=["primary_contact"])
    return person


class QuotationScreenTests(TestCase):
    """Step 3a 見積画面の権限・表示・遷移・エラーハンドリングの網羅テスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        # 1. 営業A（見積編集可・自身の案件あり）
        cls.sales_a = User.objects.create_user(
            username="qview_sales_a", password="pw", role=cls.sales_role
        )
        cls.sales_a.groups.add(*cls.sales_role.default_groups.all())

        # 2. 営業B（別ユーザー）
        cls.sales_b = User.objects.create_user(
            username="qview_sales_b", password="pw", role=cls.sales_role
        )
        cls.sales_b.groups.add(*cls.sales_role.default_groups.all())

        # 3. 閲覧のみ（viewer ロール：帳票閲覧者グループ）
        cls.viewer_u = User.objects.create_user(
            username="qview_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_u.groups.add(*cls.viewer_role.default_groups.all())

        # 4. 案件を見られない帳票管理者（deals の閲覧権限なし、document_admin + activity閲覧少し）
        cls.doc_admin_no_deal = User.objects.create_user(
            username="qview_doc_admin_nodeal", password="pw"
        )
        cls.doc_admin_no_deal.groups.add(Group.objects.get(name="document_admin"))
        cls.doc_admin_no_deal.user_permissions.add(
            Permission.objects.get(codename="add_activity", content_type__app_label="activities"),
            Permission.objects.get(codename="view_activity", content_type__app_label="activities"),
        )

        # 5. 見積権限なしユーザー
        cls.no_perm_user = User.objects.create_user(
            username="qview_noperm", password="pw"
        )

        cls.company = Company.objects.create(organization="画面テスト株式会社")
        cls.archived_company = Company.objects.create(
            organization="無効旧社", status=Company.Status.ARCHIVED
        )
        cls.person_a = _make_active_person("山田太郎", company=cls.company)
        cls.person_b = _make_active_person("佐藤花子", company=cls.company)
        cls.archived_person = _make_active_person("アーカイブ人物", company=cls.company)
        cls.archived_person.mark_as_archived()

        cls.deal_a = Deal.objects.create(
            name="案件A", company=cls.company, owner=cls.sales_a, stage=Stage.QUOTATION
        )
        create_deal_with_primary_person(
            cls.deal_a, cls.person_a, cls.sales_a, role=PersonRole.CONTACT_WINDOW
        )
        # viewer_u に案件Aの閲覧のみ付与
        DealUser.objects.create(deal=cls.deal_a, user=cls.viewer_u, can_edit=False)

        cls.deal_b = Deal.objects.create(
            name="案件B", company=cls.company, owner=cls.sales_b, stage=Stage.QUOTATION
        )
        cls.deal_archived = Deal.objects.create(
            name="アーカイブ案件",
            company=cls.company,
            owner=cls.sales_a,
            is_archived=True,
        )
        cls.deal_won = Deal.objects.create(
            name="受注済み案件",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.WON,
            closed_at=date(2026, 12, 1),
        )

        cls.tax10 = TaxCategory.objects.get(is_default=True)

    def test_navigation_and_sidebar_visibility(self):
        """権限のある人にだけ横断ナビ・サイドバーに見積導線が出ること。"""
        self.client.force_login(self.sales_a)
        home_ok = self.client.get(reverse("home"))
        self.assertEqual(home_ok.status_code, 200)
        self.assertContains(home_ok, "見積・請求", count=2)
        res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(
            res, '<a href="/quotations/" class="is-active">見積書</a>', count=2
        )

        self.client.force_login(self.no_perm_user)
        home_res = self.client.get(reverse("home"))
        self.assertEqual(home_res.status_code, 200)
        self.assertNotContains(home_res, "見積・請求")
        list_res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(list_res.status_code, 403)

    @override_settings(DEBUG=True)
    def test_all_quotation_views_work_under_debug_true_back_navigator(self):
        """DEBUG=True 環境でも BackNavigator が ValueError を出さず全画面が 200 で開くこと。"""
        q_draft = create_quotation(
            self.sales_a,
            deal=None,
            company=self.company,
            person=self.person_a,
            title="デバッグ確認下書き",
        )
        q_with_deal = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="デバッグ確認案件付き",
        )
        q_final = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="デバッグ確認確定",
        )
        add_quotation_item(
            q_final,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="ゼロ円行",
            quantity=Decimal("1"),
            unit_price=Decimal("0"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_final, self.sales_a)

        self.client.force_login(self.sales_a)
        urls = [
            reverse("quotations:quotation_list"),
            reverse("quotations:quotation_create") + f"?deal_id={self.deal_a.pk}",
            reverse("quotations:quotation_create_step2"),
            reverse("quotations:quotation_create_step3"),
            reverse("quotations:search_companies"),
            reverse("quotations:search_persons"),
            reverse("quotations:search_deals"),
            reverse("quotations:search_quotations"),
            reverse("quotations:quotation_detail", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_edit", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_finalize", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_cancel", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_link_deal", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_reassign_deal", kwargs={"pk": q_with_deal.pk}),
            reverse("quotations:quotation_unfinalize", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_mark_submitted", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_revise", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_lose", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_copy", kwargs={"pk": q_final.pk}),
        ]
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, f"Failed GET under DEBUG=True: {url}")

    def test_list_filtering_permissions_and_draft_dash_amount(self):
        """一覧の閲覧範囲、検索・状態（失効含む）・案件なし絞り込み、下書き金額「—」表示を検証。"""
        q_a_draft = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="検索対象アルファ",
            issued_on=date(2026, 12, 10),
        )
        q_a_expired = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="期限切れ見積",
            issued_on=date(2026, 11, 1),
            valid_until=date(2026, 11, 10),
        )
        add_quotation_item(
            q_a_expired,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="製品",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_a_expired, self.sales_a)

        q_a_no_deal = create_quotation(
            self.sales_a,
            deal=None,
            company=None,
            person=self.person_a,
            title="個人向け案件なし",
            issued_on=date(2026, 12, 12),
        )
        q_b_secret = create_quotation(
            self.sales_b,
            deal=self.deal_b,
            company=self.company,
            person=self.person_b,
            title="営業B秘匿見積",
        )

        # viewer_u は案件Aの2件だけ見え、案件なし（他人作成）と案件Bは見えない
        self.client.force_login(self.viewer_u)
        res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, q_a_draft.display_number)
        self.assertContains(res, "確定（失効）")
        self.assertContains(res, "¥11,000")
        self.assertContains(
            res, '<td style="text-align: right; white-space: nowrap;">—</td>', html=True
        )
        self.assertNotContains(res, q_a_no_deal.display_number)
        self.assertNotContains(res, q_b_secret.display_number)
        # 閲覧のみの人には新規作成ボタンが出ない
        self.assertNotContains(res, reverse("quotations:quotation_create"))

        # sales_a には自分の案件なしも見え、検索・失効・案件なしで絞れる
        self.client.force_login(self.sales_a)
        res_exp = self.client.get(
            reverse("quotations:quotation_list"), {"status": "expired"}
        )
        self.assertContains(res_exp, q_a_expired.display_number)
        self.assertNotContains(res_exp, q_a_draft.display_number)

        res_nodeal = self.client.get(
            reverse("quotations:quotation_list"), {"deal_filter": "none"}
        )
        self.assertContains(res_nodeal, q_a_no_deal.display_number)
        self.assertNotContains(res_nodeal, q_a_draft.display_number)

        res_search = self.client.get(
            reverse("quotations:quotation_list"), {"q": "アルファ"}
        )
        self.assertContains(res_search, q_a_draft.display_number)
        self.assertNotContains(res_search, q_a_expired.display_number)

    def test_create_wizard_from_deal_detail_and_no_simultaneous_deal_creation(self):
        """案件詳細からの3ステップ作成ウィザード遷移と、「新しい案件を同時に作る」廃止を検証。"""
        self.client.force_login(self.sales_a)
        step1_url = reverse("quotations:quotation_create")

        # 案件詳細から開くと案件・会社・主担当者が初期値に入り、「同時作成」欄は出ない
        res1 = self.client.get(step1_url + f"?deal_id={self.deal_a.pk}")
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.context["deal"], self.deal_a)
        self.assertEqual(res1.context["company"], self.company)
        self.assertEqual(res1.context["person"], self.person_a)
        self.assertNotContains(res1, "新しい案件を同時に作る")
        self.assertNotContains(res1, "案件の主担当者")

        # ステップ1 確認のみ → ステップ2 → ステップ3 → 作成
        res2 = self.client.post(step1_url, {"wizard_action": "next"}, follow=True)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.context["selected_deal"], self.deal_a)

        res3 = self.client.post(
            reverse("quotations:quotation_create_step2"),
            {"deal_choice": str(self.deal_a.pk), "wizard_action": "next"},
            follow=True,
        )
        self.assertEqual(res3.status_code, 200)

        res_done = self.client.post(
            reverse("quotations:quotation_create_step3"),
            {
                "wizard_action": "create",
                "title": "案件詳細からウィザード作成",
                "issued_on": "2026-12-13",
                "valid_until": "2027-01-13",
                "payment_terms": "月末締め",
                "currency": "JPY",
            },
            follow=True,
        )
        self.assertEqual(res_done.status_code, 200)
        created = Quotation.objects.get(title="案件詳細からウィザード作成")
        self.assertEqual(created.deal, self.deal_a)
        self.assertEqual(created.company, self.company)
        self.assertEqual(created.person, self.person_a)

    def test_detail_cost_deal_link_activities_and_attachments_per_role(self):
        """詳細画面の原価表示、案件を見られない帳票管理者のリンク抑止、関連活動と添付連携を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="詳細表示テスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="サーバー構築",
            quantity=Decimal("1"),
            unit_price=Decimal("100000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("60000"),
        )
        # 関連活動 2 件（1つは案件A経由のみで見える活動、1つは帳票管理者も実施者）
        act_secret = Activity.objects.create(
            title="営業秘密活動",
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now() - timedelta(hours=2),
            user=self.sales_a,
            deal=self.deal_a,
            quotation=q,
        )
        act_admin = Activity.objects.create(
            title="帳票管理者自身の活動",
            activity_type=ActivityType.EMAIL,
            occurred_at=timezone.now() - timedelta(hours=1),
            user=self.doc_admin_no_deal,
            deal=self.deal_a,
            quotation=q,
        )

        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})

        # 1. viewer_u（帳票閲覧者＋案件閲覧あり）：原価・粗利と案件リンクが見えるが編集ボタンは出ない
        self.client.force_login(self.viewer_u)
        res_viewer = self.client.get(detail_url)
        self.assertEqual(res_viewer.status_code, 200)
        self.assertContains(res_viewer, "原価・見積粗利")
        self.assertContains(res_viewer, "¥60,000")
        self.assertContains(res_viewer, reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk}))
        self.assertNotContains(res_viewer, "ヘッダ編集")
        self.assertNotContains(res_viewer, "確定")

        # 2. 案件を見られない帳票管理者：詳細・編集ボタン・原価は見えるが、案件リンクは外れ、見られる活動のみ出る
        self.client.force_login(self.doc_admin_no_deal)
        res_admin = self.client.get(detail_url)
        self.assertEqual(res_admin.status_code, 200)
        self.assertContains(res_admin, self.deal_a.name)
        self.assertNotContains(res_admin, reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk}))
        self.assertContains(res_admin, act_admin.title)
        self.assertNotContains(res_admin, act_secret.title)
        self.assertContains(res_admin, "ヘッダ編集")

        # 3. 活動追加リンクから活動作成画面を初期値付きで開ける
        act_create_url = (
            reverse("activities:activity_create")
            + f"?quotation_id={q.pk}&deal_id={self.deal_a.pk}"
        )
        self.client.force_login(self.sales_a)
        act_res = self.client.get(act_create_url)
        self.assertEqual(act_res.status_code, 200)
        self.assertEqual(str(act_res.context["form"].initial.get("quotation")), str(q.pk))
        self.assertEqual(str(act_res.context["form"].initial.get("deal")), str(self.deal_a.pk))

        # 4. 添付アップロードが quotation_detail へリダイレクトして一覧に表示される
        up_res = self.client.post(
            reverse("attachments:attachment_upload"),
            {
                "quotation_id": str(q.pk),
                "files": SimpleUploadedFile("spec.txt", b"hello"),
                "memo": "見積添付",
            },
            follow=True,
        )
        self.assertEqual(up_res.status_code, 200)
        self.assertRedirects(up_res, detail_url)
        self.assertContains(up_res, "spec.txt")

    def test_status_lifecycle_header_edit_deal_reassign_link_and_permission_denials(self):
        """ヘッダ編集、確定→取消→再確定→改訂→提出済→失注、コピー、案件付け替え/紐づけの遷移と権限拒否を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=None,
            company=self.company,
            person=self.person_a,
            title="ライフサイクルテスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="保守",
            quantity=Decimal("1"),
            unit_price=Decimal("0"),
            tax_category=self.tax10,
        )

        # 他ユーザー（sales_b）は案件なし見積を見られず 403
        self.client.force_login(self.sales_b)
        self.assertEqual(
            self.client.get(
                reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
            ).status_code,
            403,
        )

        self.client.force_login(self.sales_a)
        # ヘッダ編集（宛名変更＆備考更新）
        edit_res = self.client.post(
            reverse("quotations:quotation_edit", kwargs={"pk": q.pk}),
            {
                "company": str(self.company.pk),
                "person": str(self.person_b.pk),
                "title": "ライフサイクル更新後",
                "issued_on": "2026-12-13",
                "valid_until": "2027-01-13",
                "delivery_term": "即納",
                "payment_terms": "月末締め",
                "note": "更新備考",
                "memo": "社内メモ",
            },
            follow=True,
        )
        self.assertEqual(edit_res.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.title, "ライフサイクル更新後")
        self.assertEqual(q.person, self.person_b)

        # 案件の紐づけ（受注済み案件 → 警告メッセージ付きで成功、請求書注記あり）
        link_url = reverse("quotations:quotation_link_deal", kwargs={"pk": q.pk})
        link_get = self.client.get(link_url)
        self.assertContains(link_get, "請求書側でも案件を紐づけてください")
        link_post = self.client.post(
            link_url,
            {"deal": str(self.deal_won.pk)},
            follow=True,
        )
        self.assertEqual(link_post.status_code, 200)
        self.assertContains(link_post, "受注・失注済みの案件に紐づけました")
        q.refresh_from_db()
        self.assertEqual(q.deal, self.deal_won)

        # 案件付け替え（案件なしに戻す）
        reassign_url = reverse("quotations:quotation_reassign_deal", kwargs={"pk": q.pk})
        reassign_post = self.client.post(
            reassign_url, {"new_deal": ""}, follow=True
        )
        self.assertEqual(reassign_post.status_code, 200)
        q.refresh_from_db()
        self.assertIsNone(q.deal)

        # 単価0警告が確定確認画面に出ること → POST で確定
        fin_url = reverse("quotations:quotation_finalize", kwargs={"pk": q.pk})
        fin_get = self.client.get(fin_url)
        self.assertContains(fin_get, "単価が 0 の明細行があります")
        self.client.post(fin_url, follow=True)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)

        # 確定後はヘッダ編集画面 GET が詳細へ戻されること
        edit_blocked = self.client.get(
            reverse("quotations:quotation_edit", kwargs={"pk": q.pk})
        )
        self.assertRedirects(
            edit_blocked, reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        )

        # 確定の取り消し → 下書きに戻り、再確定
        self.client.post(
            reverse("quotations:quotation_unfinalize", kwargs={"pk": q.pk}), follow=True
        )
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.DRAFT)
        self.client.post(fin_url, follow=True)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)

        # 改訂（枝番2が作成され遷移すること）
        rev_res = self.client.post(
            reverse("quotations:quotation_revise", kwargs={"pk": q.pk}), follow=True
        )
        self.assertEqual(rev_res.status_code, 200)
        rev_q = Quotation.objects.get(number=q.number, branch_no=2)
        self.assertRedirects(
            rev_res, reverse("quotations:quotation_detail", kwargs={"pk": rev_q.pk})
        )

        # 改訂下書きを取消
        self.client.post(
            reverse("quotations:quotation_cancel", kwargs={"pk": rev_q.pk}), follow=True
        )
        rev_q.refresh_from_db()
        self.assertEqual(rev_q.status, QuotationStatus.CANCELLED)

        # 元見積を提出済にする → 失注（理由必須）
        self.client.post(
            reverse("quotations:quotation_mark_submitted", kwargs={"pk": q.pk}),
            follow=True,
        )
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)

        # 失注理由空は拒否
        lose_url = reverse("quotations:quotation_lose", kwargs={"pk": q.pk})
        lose_empty = self.client.post(lose_url, {"lost_reason": ""})
        self.assertEqual(lose_empty.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)

        self.client.post(lose_url, {"lost_reason": "予算都合"}, follow=True)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.LOST)
        self.assertEqual(q.lost_reason, "予算都合")

        # 別の案件へコピー（新規番号で下書き作成）
        copy_res = self.client.post(
            reverse("quotations:quotation_copy", kwargs={"pk": q.pk}),
            {"target_deal": str(self.deal_a.pk)},
            follow=True,
        )
        self.assertEqual(copy_res.status_code, 200)
        copied = Quotation.objects.filter(deal=self.deal_a, title=q.title).latest("created_at")
        self.assertEqual(copied.status, QuotationStatus.DRAFT)
        self.assertNotEqual(copied.number, q.number)
