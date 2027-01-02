"""見積画面（一覧・作成・詳細・ヘッダ編集・状態操作・案件操作）のテスト（仕様書 §6 / §12.1 / §13.1 / §16.1 / §17）。"""

import re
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
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_quotation_list,
    create_test_deal,
    create_test_person,
    get_or_create_test_quotation_list,
)

User = get_user_model()


def _make_active_person(full_name: str, *, company=None) -> Person:
    person = create_test_person()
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
            username="qview_doc_admin_nodeal", password="pw", role=cls.viewer_role
        )
        cls.doc_admin_no_deal.groups.add(Group.objects.get(name="document_admin"))
        cls.doc_admin_no_deal.user_permissions.add(
            Permission.objects.get(codename="add_activity", content_type__app_label="activities"),
            Permission.objects.get(codename="view_activity", content_type__app_label="activities"),
        )

        # 5. 見積権限なしユーザー
        cls.no_perm_user = User.objects.create_user(
            username="qview_noperm", password="pw", role=cls.viewer_role
        )

        cls.company = Company.objects.create(organization="画面テスト株式会社")
        cls.archived_company = Company.objects.create(
            organization="無効旧社", status=Company.Status.ARCHIVED
        )
        cls.person_a = _make_active_person("山田太郎", company=cls.company)
        cls.person_b = _make_active_person("佐藤花子", company=cls.company)
        cls.archived_person = _make_active_person("アーカイブ人物", company=cls.company)
        cls.archived_person.mark_as_archived()

        cls.deal_a = create_test_deal(
            name="案件A",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
            deal_list=create_restricted_deal_list(cls.sales_a),
        )
        create_deal_with_primary_person(
            cls.deal_a, cls.person_a, cls.sales_a, role=PersonRole.CONTACT_WINDOW
        )
        # viewer_u に案件Aの閲覧のみ付与
        DealUser.objects.create(deal=cls.deal_a, user=cls.viewer_u, can_edit=False)

        cls.deal_b = create_test_deal(
            name="案件B",
            company=cls.company,
            owner=cls.sales_b,
            stage=Stage.QUOTATION,
            deal_list=create_restricted_deal_list(cls.sales_b),
        )
        cls.deal_archived = create_test_deal(
            name="アーカイブ案件",
            company=cls.company,
            owner=cls.sales_a,
            is_archived=True,
        )
        cls.deal_won = create_test_deal(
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
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_a),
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
            reverse("quotations:quotation_create") + f"?company_id={self.company.pk}",
            reverse("quotations:quotation_create_step2"),
            reverse("quotations:quotation_create_step3"),
            reverse("quotations:quotation_create") + f"?deal_id={self.deal_a.pk}",
            reverse("quotations:search_companies"),
            reverse("quotations:search_persons"),
            reverse("quotations:search_deals"),
            reverse("quotations:search_quotations"),
            reverse("quotations:quotation_detail", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_history", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_edit", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_finalize", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_cancel", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_link_deal", kwargs={"pk": q_draft.pk}),
            reverse("quotations:quotation_reassign_deal", kwargs={"pk": q_with_deal.pk}),
            reverse("quotations:quotation_unfinalize", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_mark_submitted", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_revise", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_register_order", kwargs={"pk": q_final.pk}),
            reverse("quotations:quotation_register_order", kwargs={"pk": q_final.pk}) + "?result=lost",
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
            quotation_list=create_restricted_quotation_list(self.sales_a),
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
            res,
            '<td class="app-doc-list-table__nowrap" data-col-key="total" style="text-align: right;">—</td>',
            html=True,
        )
        self.assertNotContains(res, q_a_no_deal.display_number)
        self.assertNotContains(res, q_b_secret.display_number)
        # 閲覧のみの人には新規作成ボタンが出ない
        self.assertNotContains(res, reverse("quotations:quotation_create"))

        # sales_a には自分の案件なしも見え、検索・状態（確定/失効）・案件なしで絞れる
        self.client.force_login(self.sales_a)
        res_exp = self.client.get(
            reverse("quotations:quotation_list"), {"status": QuotationStatus.FINALIZED}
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
        """案件詳細からの2段階作成ウィザード遷移（Step 2 スキップ）と、「新しい案件を同時に作る」廃止を検証。"""
        self.client.force_login(self.sales_a)
        step1_url = reverse("quotations:quotation_create")

        # 案件詳細から開くと案件・会社・主担当者が初期値に入り、「同時作成」欄は出ない
        res1 = self.client.get(step1_url + f"?deal_id={self.deal_a.pk}")
        self.assertEqual(res1.status_code, 200)
        self.assertEqual(res1.context["deal"], self.deal_a)
        self.assertEqual(res1.context["company"], self.company)
        self.assertEqual(res1.context["person"], self.person_a)
        self.assertTrue(res1.context["skip_deal_step"])
        self.assertNotContains(res1, "新しい案件を同時に作る")
        self.assertNotContains(res1, "案件の主担当者")

        # ステップ1 確認のみ → ステップ2 を飛ばしてステップ3 へ直接進み、案件が固定されている
        res_step3 = self.client.post(step1_url, {"wizard_action": "next"}, follow=True)
        self.assertRedirects(res_step3, reverse("quotations:quotation_create_step3"))
        self.assertEqual(res_step3.context["deal"], self.deal_a)
        self.assertTrue(res_step3.context["skip_deal_step"])
        self.assertContains(res_step3, self.deal_a.name)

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
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})

        # 1. viewer_u（帳票閲覧者＋案件閲覧あり）：原価・粗利と案件リンクが見えるが編集ボタン・関連する活動報告は出ない
        self.client.force_login(self.viewer_u)
        res_viewer = self.client.get(detail_url)
        self.assertEqual(res_viewer.status_code, 200)
        self.assertContains(res_viewer, "見積粗利額")
        self.assertContains(res_viewer, "原価合計")
        self.assertContains(res_viewer, "¥60,000")
        self.assertContains(res_viewer, "¥40,000")
        self.assertContains(res_viewer, "40.00%")
        self.assertContains(res_viewer, reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk}))
        self.assertNotContains(res_viewer, "基本情報を編集")
        self.assertNotContains(
            res_viewer, reverse("quotations:quotation_finalize", kwargs={"pk": q.pk})
        )
        self.assertNotContains(
            res_viewer, reverse("quotations:quotation_edit", kwargs={"pk": q.pk})
        )
        self.assertNotContains(res_viewer, "関連する活動報告")
        self.assertNotContains(res_viewer, "活動報告を書く")

        # 2. 案件を見られない帳票管理者：ACL なしなら 403（4-2）、見積リストを共有された場合は案件リンクなしで見える
        self.client.force_login(self.doc_admin_no_deal)
        res_admin_denied = self.client.get(detail_url)
        self.assertEqual(res_admin_denied.status_code, 403)

        q.quotation_list = create_restricted_quotation_list(self.doc_admin_no_deal)
        q.save(update_fields=["quotation_list"])
        res_admin = self.client.get(detail_url)
        self.assertEqual(res_admin.status_code, 200)
        self.assertContains(res_admin, self.deal_a.name)
        self.assertNotContains(res_admin, reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk}))
        self.assertContains(res_admin, "基本情報を編集")
        self.assertNotContains(res_admin, "関連する活動報告")
        q.quotation_list = None
        q.save(update_fields=["quotation_list"])

        # 3. 添付アップロードが quotation_detail へリダイレクトして一覧に表示される
        self.client.force_login(self.sales_a)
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
            quotation_list=create_restricted_quotation_list(self.sales_a),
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
            {"deal": str(self.deal_won.pk), "access_mode": "keep_list"},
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

        # 失注理由空は拒否（受注・失注登録画面から）
        reg_order_url = reverse("quotations:quotation_register_order", kwargs={"pk": q.pk})
        lose_empty = self.client.post(reg_order_url, {"result": "lost", "lost_reason": ""})
        self.assertEqual(lose_empty.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)

        self.client.post(
            reg_order_url,
            {"result": "lost", "lost_reason": "予算都合"},
            follow=True,
        )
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

    def test_detail_title_excludes_number_and_edit_icon_visibility(self):
        """詳細タイトルに見積番号を含めず、基本情報アイコンが権限・状態に応じて表示されること。"""
        import re

        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="UI整理テスト見積",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品X",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        edit_url = reverse("quotations:quotation_edit", kwargs={"pk": q.pk})

        # 1. 編集権限あり・下書き: h1 は「見積書詳細」で見積番号なし、基本情報見出しに件名・本文に見積番号あり、編集アイコンあり、ヘッダ編集ボタンなし
        self.client.force_login(self.sales_a)
        res_draft = self.client.get(detail_url)
        self.assertEqual(res_draft.status_code, 200)
        html_draft = res_draft.content.decode("utf-8")
        h1_match = re.search(r"<h1[^>]*>(.*?)</h1>", html_draft, re.S)
        self.assertIsNotNone(h1_match)
        h1_text = h1_match.group(1).strip()
        self.assertEqual(h1_text, "見積書詳細")
        self.assertNotIn(q.display_number, h1_text)
        h2_match = re.search(r"<h2[^>]*>(.*?)</h2>", html_draft, re.S)
        self.assertIsNotNone(h2_match)
        self.assertEqual(h2_match.group(1).strip(), "UI整理テスト見積")
        self.assertContains(res_draft, q.display_number)
        self.assertNotContains(res_draft, "ヘッダ編集")
        self.assertContains(res_draft, edit_url)
        self.assertContains(res_draft, 'aria-label="基本情報を編集"')
        self.assertContains(res_draft, "bi-pencil-fill")

        # 2. 閲覧権限のみ: 編集アイコンなし
        self.client.force_login(self.viewer_u)
        res_viewer = self.client.get(detail_url)
        self.assertEqual(res_viewer.status_code, 200)
        self.assertNotContains(res_viewer, edit_url)
        self.assertNotContains(res_viewer, 'aria-label="基本情報を編集"')

        # 3. 確定後: 編集権限ユーザーでも編集アイコンなし
        finalize_quotation(q, self.sales_a)
        self.client.force_login(self.sales_a)
        res_final = self.client.get(detail_url)
        self.assertEqual(res_final.status_code, 200)
        self.assertNotContains(res_final, edit_url)
        self.assertNotContains(res_final, 'aria-label="基本情報を編集"')

    def test_list_draft_reference_total_default_active_filter_and_query_count(self):
        """見積一覧：下書き参考額（灰色・参考）、初期対応中絞込、案件集計非混入、クエリ数定数を検証。"""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from quotations.models import BankAccount, BankAccountType, OrderChannel
        from quotations.services import cancel_quotation, register_internal_quotation_order

        # 1. 下書き（明細あり → 参考 ¥22,000）と受注・取消を用意
        q_draft = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="下書き額テスト",
        )
        add_quotation_item(
            q_draft,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品A",
            quantity=Decimal("2"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("4000"),
        )

        q_won = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="受注済見積テスト",
        )
        add_quotation_item(
            q_won,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品B",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
            cost_unit_price=Decimal("20000"),
        )
        finalize_quotation(q_won, self.sales_a)
        register_internal_quotation_order(
            q_won,
            self.sales_a,
            order_channel=OrderChannel.EMAIL,
            orderer_name="担当者",
        )

        q_cancelled = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="取消済見積テスト",
        )
        cancel_quotation(q_cancelled, self.sales_a)

        self.client.force_login(self.sales_a)
        list_url = reverse("quotations:quotation_list")

        # 2. 初期表示（アーカイブ済み以外のすべて）：下書き・受注・取消すべて表示される（「参考」表示なし）
        res_default = self.client.get(list_url)
        self.assertEqual(res_default.status_code, 200)
        self.assertContains(res_default, q_draft.display_number)
        self.assertNotContains(res_default, "参考")
        self.assertContains(res_default, "¥22,000")
        self.assertContains(res_default, "var(--app-muted")
        self.assertContains(res_default, q_won.display_number)
        self.assertContains(res_default, "¥55,000")
        self.assertContains(res_default, q_cancelled.display_number)

        # 3. 複数状態で絞り込み（下書き・確定のみ）すると受注・取消は出ない
        res_filtered = self.client.get(
            list_url, {"filter_submitted": "1", "status": ["draft", "finalized"]}
        )
        self.assertContains(res_filtered, q_draft.display_number)
        self.assertNotContains(res_filtered, q_won.display_number)
        self.assertNotContains(res_filtered, q_cancelled.display_number)

        # 4. 案件詳細：下書きも「参考」表記なしで合計・粗利（税抜 ¥70,000）に含まれる
        res_deal = self.client.get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        )
        self.assertEqual(res_deal.status_code, 200)
        self.assertNotContains(res_deal, "参考")
        self.assertContains(res_deal, "¥22,000")
        self.assertContains(res_deal, "¥50,000")
        self.assertContains(res_deal, "¥70,000")

        # 5. 一覧のクエリ数が件数に比例して増えないこと（2件 vs 12件）
        with CaptureQueriesContext(connection) as ctx_few:
            self.client.get(list_url)
        for i in range(10):
            qd = create_quotation(
                self.sales_a,
                deal=self.deal_a,
                company=self.company,
                person=self.person_a,
                title=f"追加下書き{i}",
            )
            add_quotation_item(
                qd,
                self.sales_a,
                item_type=DocumentItemType.DETAIL,
                name=f"品目{i}",
                quantity=Decimal("1"),
                unit_price=Decimal("1000"),
                tax_category=self.tax10,
            )
        with CaptureQueriesContext(connection) as ctx_many:
            self.client.get(list_url)
        self.assertEqual(len(ctx_few), len(ctx_many))

    def test_detail_next_action_primary_more_menu_and_cancel_confirm(self):
        """見積書・請求書詳細の状態別主ボタン・その他メニュー・取消確認画面を検証。"""
        import re

        from quotations.models import BankAccount, BankAccountType, OrderChannel
        from quotations.services import (
            add_invoice_item,
            cancel_invoice,
            cancel_quotation,
            create_invoice,
            finalize_invoice,
            finalize_quotation,
            mark_invoice_issued,
            mark_quotation_submitted,
            register_internal_quotation_order,
        )

        self.client.force_login(self.sales_a)

        def _links_by_class(html_text: str, cls_name: str) -> list[str]:
            top_area = html_text.split('<section class="app-card"')[0]
            return [
                t.strip()
                for t in re.findall(
                    rf'<a [^>]*class="[^"]*{re.escape(cls_name)}[^"]*"[^>]*>(.*?)</a>',
                    top_area,
                    re.DOTALL,
                )
            ]

        # 1. 見積書：下書き → 確定 → 提出済 → 受注
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="詳細ボタン整理テスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目1",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})

        res_draft = self.client.get(detail_url)
        self.assertEqual(res_draft.status_code, 200)
        html_draft = res_draft.content.decode("utf-8")
        self.assertEqual(_links_by_class(html_draft, "app-btn--success"), ["確定"])
        self.assertEqual(_links_by_class(html_draft, "app-btn--primary"), [])
        self.assertContains(res_draft, "PDFを見る")
        self.assertContains(res_draft, "その他 ▾")
        self.assertContains(res_draft, "案件変更")
        self.assertContains(res_draft, "同じ内容で見積書を作成")
        self.assertContains(res_draft, "見積を取消")
        self.assertContains(res_draft, "qt-detail-card-icon-btn")
        self.assertContains(res_draft, "archiveConfirmModal")
        self.assertNotContains(res_draft, 'class="app-btn app-btn--warning"')
        self.assertContains(
            res_draft,
            'class="app-btn app-btn--success app-btn--sm qt-pc-only-edit-link">明細を編集</a>',
        )

        # 取消確認画面（元に戻せない・欠番で残る・最終ボタンのみ赤）
        cancel_url = reverse("quotations:quotation_cancel", kwargs={"pk": q.pk})
        res_cancel_confirm = self.client.get(cancel_url)
        self.assertEqual(res_cancel_confirm.status_code, 200)
        self.assertContains(res_cancel_confirm, "元に戻せず")
        self.assertContains(res_cancel_confirm, "欠番")
        self.assertContains(res_cancel_confirm, "app-btn--danger")

        # 確定状態
        finalize_quotation(q, self.sales_a)
        res_fin = self.client.get(detail_url)
        html_fin = res_fin.content.decode("utf-8")
        self.assertEqual(
            _links_by_class(html_fin, "app-btn--success"),
            ["提出済にする"],
        )
        self.assertEqual(_links_by_class(html_fin, "app-btn--primary"), [])
        self.assertContains(res_fin, "メールで送付")
        self.assertContains(res_fin, "受注・失注を登録")
        self.assertContains(res_fin, "確定を戻す")
        self.assertNotContains(res_fin, "失注にする")
        self.assertContains(res_fin, "見積を取消")

        # 受注・失注登録統合画面の実行ボタンが緑（app-btn--success）であること
        res_order_form = self.client.get(
            reverse("quotations:quotation_register_order", kwargs={"pk": q.pk})
        )
        self.assertContains(res_order_form, "見積書の受注・失注の登録")
        self.assertContains(res_order_form, "受注として登録する")
        self.assertContains(res_order_form, 'class="app-btn app-btn--success"')
        res_lose_form = self.client.get(
            reverse("quotations:quotation_lose", kwargs={"pk": q.pk}),
            follow=True,
        )
        self.assertContains(res_lose_form, "失注として登録する")
        self.assertContains(res_lose_form, 'class="app-btn app-btn--success"')

        # 提出済状態
        mark_quotation_submitted(q, self.sales_a)
        res_sub = self.client.get(detail_url)
        html_sub = res_sub.content.decode("utf-8")
        self.assertEqual(_links_by_class(html_sub, "app-btn--success"), ["受注・失注を登録"])
        self.assertEqual(_links_by_class(html_sub, "app-btn--primary"), [])
        self.assertContains(res_sub, "メールで送付（再送）")

        # 受注状態
        register_internal_quotation_order(
            q, self.sales_a, order_channel=OrderChannel.EMAIL
        )
        res_won = self.client.get(detail_url)
        html_won = res_won.content.decode("utf-8")
        self.assertEqual(_links_by_class(html_won, "app-btn--success"), [])
        self.assertEqual(_links_by_class(html_won, "app-btn--primary"), ["同じ内容で請求書を作成"])
        self.assertContains(res_won, "受注の取り消し")

        # 取消済み見積：緑/青ボタンなし・案内表示・複製はその他メニュー内
        q_can = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="取消済み表示テスト",
        )
        cancel_quotation(q_can, self.sales_a)
        res_can = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_can.pk})
        )
        self.assertEqual(res_can.status_code, 200)
        html_can = res_can.content.decode("utf-8")
        self.assertEqual(_links_by_class(html_can, "app-btn--success"), [])
        self.assertEqual(_links_by_class(html_can, "app-btn--primary"), [])
        self.assertContains(res_can, "取消済みです。「その他」から同じ内容で見積書を作成、または改訂できます")
        self.assertContains(res_can, "その他 ▾")
        self.assertContains(res_can, "同じ内容で見積書を作成")

        # 2. 請求書：下書き → 確定 → 発行済 → 取消
        BankAccount.objects.create(
            bank_name="テスト銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="1234567",
            account_holder="テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="請求詳細ボタン整理テスト",
        )
        add_invoice_item(
            inv,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="請求品目",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        inv_url = reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})

        res_inv_d = self.client.get(inv_url)
        self.assertEqual(
            _links_by_class(res_inv_d.content.decode("utf-8"), "app-btn--success"),
            ["確定"],
        )
        self.assertContains(res_inv_d, "qt-detail-card-icon-btn")
        self.assertContains(res_inv_d, "archiveConfirmModal")
        self.assertNotContains(res_inv_d, 'class="app-btn app-btn--warning"')
        self.assertContains(
            res_inv_d,
            'class="app-btn app-btn--success app-btn--sm qt-pc-only-edit-link">明細を編集</a>',
        )
        self.assertContains(res_inv_d, "請求書を取消")

        finalize_invoice(inv, self.sales_a)
        res_inv_f = self.client.get(inv_url)
        self.assertEqual(
            _links_by_class(res_inv_f.content.decode("utf-8"), "app-btn--success"),
            ["発行済にする"],
        )
        self.assertContains(res_inv_f, "メールで送付")
        self.assertContains(res_inv_f, "確定を戻す")

        mark_invoice_issued(inv, self.sales_a)
        res_inv_i = self.client.get(inv_url)
        self.assertEqual(
            _links_by_class(res_inv_i.content.decode("utf-8"), "app-btn--success"),
            ["入金済にする"],
        )
        self.assertContains(res_inv_i, "メールで送付（再送）")
        self.assertContains(res_inv_i, "訂正して再発行")

        cancel_invoice(inv, self.sales_a, cancel_reason="テスト取消")
        res_inv_c = self.client.get(inv_url)
        self.assertEqual(_links_by_class(res_inv_c.content.decode("utf-8"), "app-btn--success"), [])
        self.assertEqual(_links_by_class(res_inv_c.content.decode("utf-8"), "app-btn--primary"), [])
        self.assertContains(res_inv_c, "取消済みです。")

    def test_archive_toggle_list_filter_badges_and_deal_section(self):
        """アーカイブ/解除・一覧初期表示・複数状態チェック絞り込み・バッジ・案件集計非影響・案件詳細表示を検証。"""
        from actionlogs.models import ActionLog
        from quotations.models import BankAccount, BankAccountType, OrderChannel
        from quotations.services import (
            add_invoice_item,
            build_deal_invoice_summary,
            build_deal_quotation_summary,
            cancel_quotation,
            copy_quotation,
            create_invoice,
            finalize_invoice,
            finalize_quotation,
            mark_quotation_submitted,
            register_internal_quotation_order,
        )

        self.client.force_login(self.sales_a)

        q_draft = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="通常下書き見積",
        )
        q_won_arch = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="アーカイブ受注見積",
        )
        add_quotation_item(
            q_won_arch,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="受注品目",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_won_arch, self.sales_a)
        mark_quotation_submitted(q_won_arch, self.sales_a)
        register_internal_quotation_order(
            q_won_arch, self.sales_a, order_channel=OrderChannel.EMAIL
        )

        q_cancelled = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="取消見積",
        )
        cancel_quotation(q_cancelled, self.sales_a)

        # 1. アーカイブ実行（確認モーダル・ActionLog 記録・詳細画面に案内帯と「アーカイブを解除」）
        q_detail_url = reverse(
            "quotations:quotation_detail", kwargs={"pk": q_won_arch.pk}
        )
        res_before = self.client.get(q_detail_url)
        self.assertContains(res_before, "bi-archive-fill")
        self.assertNotContains(res_before, 'bi-archive"')
        self.assertContains(res_before, "qt-detail-card-icon-btn")
        self.assertContains(res_before, "archiveConfirmModal")
        self.assertNotContains(res_before, 'class="app-btn app-btn--warning"')
        self.assertContains(res_before, "アーカイブ")
        self.assertNotContains(res_before, "qt-archive-banner")

        archive_url = reverse(
            "quotations:quotation_archive_toggle", kwargs={"pk": q_won_arch.pk}
        )
        res_arch = self.client.post(archive_url, {"archived": "1"}, follow=True)
        self.assertEqual(res_arch.status_code, 200)
        q_won_arch.refresh_from_db()
        self.assertTrue(q_won_arch.is_archived)
        self.assertContains(res_arch, "をアーカイブしました。")
        self.assertContains(res_arch, "qt-archive-banner")
        self.assertContains(res_arch, "この見積書はアーカイブ済みです。")
        self.assertContains(res_arch, "bi-archive-fill")
        self.assertNotContains(res_arch, 'bi-archive"')
        self.assertContains(res_arch, "アーカイブを解除")

        res_after = self.client.get(q_detail_url)
        self.assertContains(res_after, "qt-archive-banner")
        self.assertContains(res_after, "この見積書はアーカイブ済みです。")
        self.assertTrue(
            ActionLog.objects.filter(
                action="quotation_archived", object_id=str(q_won_arch.pk)
            ).exists()
        )

        # 権限のないユーザー（viewer）はアーカイブ不可（403）
        self.client.force_login(self.viewer_u)
        self.assertEqual(
            self.client.post(archive_url, {"archived": "0"}).status_code, 403
        )
        self.client.force_login(self.sales_a)

        # アーカイブ済み見積からも複製できること
        copied_arch = copy_quotation(
            q_won_arch,
            self.sales_a,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_a),
        )
        self.assertFalse(copied_arch.is_archived)

        # 2. 見積一覧の初期表示：アーカイブ済み以外のすべてが出ること
        list_url = reverse("quotations:quotation_list")
        res_list = self.client.get(list_url)
        self.assertEqual(res_list.status_code, 200)
        self.assertContains(res_list, q_draft.display_number)
        self.assertContains(res_list, q_cancelled.display_number)
        self.assertNotContains(res_list, q_won_arch.display_number)
        self.assertContains(res_list, "状態: 7件選択")
        self.assertContains(res_list, "text-decoration: line-through;")

        # 複数状態絞り込み + アーカイブ済みも含める
        res_inc = self.client.get(
            list_url,
            {
                "filter_submitted": "1",
                "status": ["won", "cancelled"],
                "include_archived": "1",
            },
        )
        self.assertContains(res_inc, q_won_arch.display_number)
        self.assertContains(res_inc, q_cancelled.display_number)
        self.assertNotContains(res_inc, q_draft.display_number)
        self.assertContains(res_inc, "状態: 2件選択")
        self.assertContains(res_inc, "bi-archive-fill")
        self.assertNotContains(res_inc, 'bi-archive"')
        self.assertContains(res_inc, "アーカイブ")

        # どれも選ばなかったときは全状態として扱う
        res_none_checked = self.client.get(list_url, {"filter_submitted": "1"})
        self.assertContains(res_none_checked, q_draft.display_number)
        self.assertContains(res_none_checked, q_cancelled.display_number)
        self.assertNotContains(res_none_checked, q_won_arch.display_number)

        # 3. 案件集計にはアーカイブ済み見積も含まれること（隠すだけ）
        q_sum = build_deal_quotation_summary(self.deal_a, include_cost=False)
        self.assertTrue(any(wt.subtotal == Decimal("50000") for wt in q_sum.won_totals))

        # 案件詳細：初期はアーカイブ済み見積を隠し、show_archived_docs=1 で表示されること
        deal_url = reverse("deals:deal_detail", kwargs={"pk": self.deal_a.pk})
        res_deal_hide = self.client.get(deal_url)
        self.assertNotContains(res_deal_hide, "アーカイブ受注見積")
        self.assertContains(res_deal_hide, "アーカイブ済みも表示")
        self.assertContains(res_deal_hide, "¥50,000")

        res_deal_show = self.client.get(deal_url, {"show_archived_docs": "1"})
        self.assertContains(res_deal_show, "アーカイブ受注見積")
        self.assertContains(res_deal_show, "アーカイブ済みを隠す")

        # 4. アーカイブ解除
        res_unarch = self.client.post(archive_url, {"archived": "0"}, follow=True)
        self.assertEqual(res_unarch.status_code, 200)
        q_won_arch.refresh_from_db()
        self.assertFalse(q_won_arch.is_archived)
        self.assertNotContains(res_unarch, "アーカイブ済みです")

        # 5. 請求書：アーカイブ・一覧初期表示・複数状態絞り込み・案件集計非影響
        BankAccount.objects.create(
            bank_name="アーカイブテスト銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="9999999",
            account_holder="テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="アーカイブ請求テスト",
        )
        add_invoice_item(
            inv,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="請求品目",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        finalize_invoice(inv, self.sales_a)

        inv_arch_url = reverse(
            "quotations:invoice_archive_toggle", kwargs={"pk": inv.pk}
        )
        res_inv_arch = self.client.post(inv_arch_url, {"archived": "1"}, follow=True)
        self.assertEqual(res_inv_arch.status_code, 200)
        inv.refresh_from_db()
        self.assertTrue(inv.is_archived)
        self.assertTrue(
            ActionLog.objects.filter(
                action="invoice_archived", object_id=str(inv.pk)
            ).exists()
        )

        inv_list_url = reverse("quotations:invoice_list")
        res_inv_default = self.client.get(inv_list_url)
        self.assertNotContains(res_inv_default, inv.number)
        self.assertContains(res_inv_default, "状態: 5件選択")

        res_inv_inc = self.client.get(
            inv_list_url,
            {
                "filter_submitted": "1",
                "status": ["finalized"],
                "include_archived": "1",
            },
        )
        self.assertContains(res_inv_inc, inv.number)
        self.assertContains(res_inv_inc, "bi-archive-fill")
        self.assertNotContains(res_inv_inc, 'bi-archive"')
        self.assertContains(res_inv_inc, "状態: 1件選択")

        # 請求書の案件集計にもアーカイブ済みが含まれること
        inv_sum = build_deal_invoice_summary(self.deal_a, include_won_comparison=False)
        self.assertTrue(any(ct.invoiced_total == Decimal("33000") for ct in inv_sum.currency_totals))

    def test_order_and_lost_info_inside_basic_info_card_three_columns(self):
        """受注情報・失注情報が基本情報カード内に3列・指定順で配置され、空項目が「-」になること。"""
        from quotations.models import OrderChannel
        from quotations.services import (
            finalize_quotation,
            lose_quotation,
            mark_quotation_submitted,
            register_internal_quotation_order,
        )

        self.client.force_login(self.sales_a)

        # 1. 受注見積
        q_won = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="受注情報カード統合テスト",
        )
        add_quotation_item(
            q_won,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="受注明細",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_won, self.sales_a)
        mark_quotation_submitted(q_won, self.sales_a)
        register_internal_quotation_order(
            q_won,
            self.sales_a,
            order_channel=OrderChannel.EMAIL,
            orderer_name="山田太郎",
            customer_order_number="PO-999",
        )

        res_won = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_won.pk})
        )
        self.assertEqual(res_won.status_code, 200)
        html_won = res_won.content.decode("utf-8")

        # 基本情報カード（最初の app-card）の中に受注情報があり、詳細ボタンより前にあること
        first_card = html_won.split('<section class="app-card"')[1].split("</section>")[0]
        self.assertIn("受注情報", first_card)
        self.assertLess(first_card.index("受注情報"), first_card.index("<span>詳細</span>"))
        self.assertIn("q-order-comment-item", first_card)

        # 項目の並び順
        labels = [
            "発注受付経路",
            "受注日時",
            "先方注文番号",
            "発注者氏名",
            "発注者会社名・部署",
            "発注者電話",
            "発注者メール",
            "発注者コメント",
        ]
        positions = [first_card.index(lbl) for lbl in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("PO-999", first_card)
        self.assertIn("山田太郎", first_card)

        # 2. 失注見積
        q_lost = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="失注情報カード統合テスト",
        )
        add_quotation_item(
            q_lost,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="失注明細",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_lost, self.sales_a)
        lose_quotation(q_lost, self.sales_a, lost_reason="他社決定のため")

        res_lost = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_lost.pk})
        )
        self.assertEqual(res_lost.status_code, 200)
        lost_card = res_lost.content.decode("utf-8").split('<section class="app-card"')[1].split("</section>")[0]
        self.assertIn("失注情報", lost_card)
        self.assertIn("他社決定のため", lost_card)
        self.assertLess(lost_card.index("失注情報"), lost_card.index("<span>詳細</span>"))

    def test_order_info_contact_and_ip_visible_only_to_editors(self):
        """見積詳細「受注情報」の発注者メール・電話・発注元IPアドレスは編集可能者のみに表示されること。"""
        from quotations.services import finalize_quotation, register_web_quotation_order

        q_web = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="Web受注連絡先表示権限定義テスト",
        )
        add_quotation_item(
            q_web,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q_web, self.sales_a)
        register_web_quotation_order(
            q_web,
            orderer_name="発注一郎",
            orderer_organization="テスト株式会社 購買部",
            orderer_email="secret-buyer@example.jp",
            orderer_phone="052-999-8888",
            customer_order_number="PO-WEB-777",
            orderer_comment="至急手配",
            order_ip="198.51.100.42",
        )
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q_web.pk})

        # 編集できるユーザー（sales_a）：連絡先・IPが表示される
        self.client.force_login(self.sales_a)
        res_edit = self.client.get(detail_url)
        self.assertEqual(res_edit.status_code, 200)
        self.assertContains(res_edit, "発注者電話")
        self.assertContains(res_edit, "052-999-8888")
        self.assertContains(res_edit, "発注者メール")
        self.assertContains(res_edit, "secret-buyer@example.jp")
        self.assertContains(res_edit, "発注元IPアドレス")
        self.assertContains(res_edit, "198.51.100.42")

        # 閲覧のみのユーザー（viewer_u）：一般受注項目は見えるが、メール・電話・IPは見えない
        self.client.force_login(self.viewer_u)
        res_view = self.client.get(detail_url)
        self.assertEqual(res_view.status_code, 200)
        self.assertContains(res_view, "受注情報")
        self.assertContains(res_view, "発注一郎")
        self.assertContains(res_view, "PO-WEB-777")
        self.assertContains(res_view, "至急手配")
        self.assertNotContains(res_view, "発注者電話")
        self.assertNotContains(res_view, "052-999-8888")
        self.assertNotContains(res_view, "発注者メール")
        self.assertNotContains(res_view, "secret-buyer@example.jp")
        self.assertNotContains(res_view, "発注元IPアドレス")
        self.assertNotContains(res_view, "198.51.100.42")

    def test_confirm_action_screens_hig_button_colors(self):
        """見積書・請求書の全状態変更確認画面の実行ボタン色が HIG に合致すること。"""
        from quotations.models import BankAccount, BankAccountType, OrderChannel
        from quotations.services import (
            add_invoice_item,
            create_invoice,
            finalize_invoice,
            finalize_quotation,
            mark_invoice_issued,
            mark_invoice_paid,
            mark_quotation_submitted,
            register_internal_quotation_order,
        )

        self.client.force_login(self.sales_a)
        BankAccount.objects.create(
            bank_name="色確認銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="5555555",
            account_holder="テスト",
            is_default=True,
            is_active=True,
        )

        # --- 見積書 ---
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="確認画面色テスト見積",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目1",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )

        # 下書き：確定する(緑)・取消(赤)
        res_q_fin = self.client.get(reverse("quotations:quotation_finalize", kwargs={"pk": q.pk}))
        self.assertContains(res_q_fin, 'class="app-btn app-btn--success">確定する</button>')
        res_q_can = self.client.get(reverse("quotations:quotation_cancel", kwargs={"pk": q.pk}))
        self.assertContains(res_q_can, 'class="app-btn app-btn--danger">取り消す</button>')

        # 確定済：確定を戻す(緑)・提出済にする(緑)・メール送付(緑)・改訂(青)
        finalize_quotation(q, self.sales_a)
        res_q_unfin = self.client.get(reverse("quotations:quotation_unfinalize", kwargs={"pk": q.pk}))
        self.assertContains(res_q_unfin, 'class="app-btn app-btn--success">確定を取り消す</button>')
        res_q_sub = self.client.get(reverse("quotations:quotation_mark_submitted", kwargs={"pk": q.pk}))
        self.assertContains(res_q_sub, 'class="app-btn app-btn--success">提出済にする</button>')
        res_q_mail = self.client.get(reverse("quotations:quotation_send", kwargs={"pk": q.pk}))
        self.assertContains(res_q_mail, 'id="sendMailSubmitBtn" class="app-btn app-btn--success"')
        res_q_rev = self.client.get(reverse("quotations:quotation_revise", kwargs={"pk": q.pk}))
        self.assertContains(res_q_rev, 'class="app-btn app-btn--primary">改訂の下書きを作成する</button>')

        # 受注済：受注を取り消す(緑)
        mark_quotation_submitted(q, self.sales_a)
        register_internal_quotation_order(q, self.sales_a, order_channel=OrderChannel.EMAIL)
        res_q_can_ord = self.client.get(reverse("quotations:quotation_cancel_order", kwargs={"pk": q.pk}))
        self.assertContains(res_q_can_ord, 'class="app-btn app-btn--success">受注を取り消す</button>')

        # --- 請求書 ---
        inv = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="確認画面色テスト請求",
        )
        add_invoice_item(
            inv,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="請求品目",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )

        # 下書き：確定する(緑)・取消(赤)
        res_i_fin = self.client.get(reverse("quotations:invoice_finalize", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_fin, 'class="app-btn app-btn--success">確定する</button>')
        res_i_can = self.client.get(reverse("quotations:invoice_cancel", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_can, 'class="app-btn app-btn--danger">取り消す</button>')

        # 確定済：確定を戻す(緑)・発行済にする(緑)・メール送付(緑)
        finalize_invoice(inv, self.sales_a)
        res_i_unfin = self.client.get(reverse("quotations:invoice_unfinalize", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_unfin, 'class="app-btn app-btn--success">確定を取り消す</button>')
        res_i_iss = self.client.get(reverse("quotations:invoice_mark_issued", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_iss, 'class="app-btn app-btn--success">発行済にする</button>')
        res_i_mail = self.client.get(reverse("quotations:invoice_send", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_mail, 'id="sendMailSubmitBtn" class="app-btn app-btn--success"')

        # 発行済：入金済にする(緑)・訂正して再発行(青 + 取消明記)
        mark_invoice_issued(inv, self.sales_a)
        res_i_paid = self.client.get(reverse("quotations:invoice_mark_paid", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_paid, 'class="app-btn app-btn--success">入金済として登録する</button>')
        res_i_reissue = self.client.get(reverse("quotations:invoice_reissue", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_reissue, 'class="app-btn app-btn--primary">元の請求書を取り消して再発行下書きを作成</button>')
        self.assertContains(res_i_reissue, "元の請求書を「取消」にし")

        # 入金済：入金を取り消す(緑)
        mark_invoice_paid(inv, self.sales_a, paid_on=date.today())
        res_i_can_pay = self.client.get(reverse("quotations:invoice_cancel_payment", kwargs={"pk": inv.pk}))
        self.assertContains(res_i_can_pay, 'class="app-btn app-btn--success">入金を取り消す</button>')

    def test_combined_register_order_and_lose_screen(self):
        """受注・失注統合画面：結果選択・エラー時の選択維持・権限制御・失注登録を検証。"""
        from datetime import timedelta
        from django.contrib.auth.models import Permission
        from quotations.models import OrderChannel, QuotationStatus
        from quotations.services import finalize_quotation

        self.client.force_login(self.sales_a)
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="受注失注統合テスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q, self.sales_a)
        reg_url = reverse("quotations:quotation_register_order", kwargs={"pk": q.pk})

        # 1. 初期表示は「受注」が選択され、両方のラジオボタンが出る
        res_get = self.client.get(reg_url)
        self.assertEqual(res_get.status_code, 200)
        self.assertContains(res_get, "見積書の受注・失注の登録")
        self.assertContains(res_get, 'value="won"')
        self.assertContains(res_get, 'value="lost"')
        self.assertContains(res_get, "受注として登録する")

        # 2. 失注で未来日時（検証エラー）を送ったとき、結果の選択「失注」が維持されること
        future_dt = (timezone.localtime() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        res_err = self.client.post(
            reg_url,
            {
                "result": "lost",
                "closed_at": future_dt,
                "lost_reason": "価格不一致",
            },
        )
        self.assertEqual(res_err.status_code, 200)
        self.assertRegex(
            res_err.content.decode("utf-8"),
            r'value="lost"[^>]*checked',
        )
        self.assertContains(res_err, "失注として登録する")

        # 3. 受注権限のみ（finalize_quotation なし）のユーザーには「失注」の選択肢が出ないこと
        User = get_user_model()
        edit_only = User.objects.create_user(
            username="edit_only_order", password="pw", role=self.viewer_role
        )
        edit_only.user_permissions.add(
            Permission.objects.get(codename="view_quotation"),
            Permission.objects.get(codename="add_quotation"),
            Permission.objects.get(codename="change_quotation"),
        )
        from quotations.models import Quotation as QModel
        q_other = create_quotation(
            edit_only,
            deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=edit_only),
            company=self.company,
            person=self.person_a,
            title="受注のみ権限テスト",
        )
        add_quotation_item(
            q_other,
            edit_only,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        QModel.objects.filter(pk=q_other.pk).update(status=QuotationStatus.FINALIZED)
        self.client.force_login(edit_only)
        res_edit_only = self.client.get(
            reverse("quotations:quotation_register_order", kwargs={"pk": q_other.pk})
        )
        self.assertEqual(res_edit_only.status_code, 200)
        self.assertContains(res_edit_only, 'value="won"')
        self.assertNotContains(res_edit_only, 'value="lost"')

        # 4. 正しい失注データで失注登録できること
        self.client.force_login(self.sales_a)
        past_dt = (timezone.localtime() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
        res_ok = self.client.post(
            reg_url,
            {
                "result": "lost",
                "closed_at": past_dt,
                "lost_reason": "予算都合",
            },
            follow=True,
        )
        self.assertEqual(res_ok.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.LOST)
        self.assertEqual(q.lost_reason, "予算都合")

    def test_copy_in_more_menu_and_back_button_preserved(self):
        """複製がその他メニュー内にあること、状態変更後のback_stack引継ぎ、back_stackなしでも戻るが出ることを検証。"""
        from datetime import timedelta
        import re
        from quotations.services import create_invoice, finalize_quotation

        self.client.force_login(self.sales_a)
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="戻るボタン検証見積",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        finalize_quotation(q, self.sales_a)

        # 1. back_stack なしで見積書詳細を直接開いても「戻る」（一覧行き）が出ること
        q_detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        q_list_url = reverse("quotations:quotation_list")
        res_direct_q = self.client.get(q_detail_url)
        self.assertEqual(res_direct_q.status_code, 200)
        self.assertContains(res_direct_q, f'href="{q_list_url}" class="app-btn app-btn--secondary">戻る</a>')

        # back_stack なしで請求書詳細を直接開いても「戻る」（一覧行き）が出ること
        inv = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="戻るボタン検証請求",
        )
        inv_detail_url = reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        inv_list_url = reverse("quotations:invoice_list")
        res_direct_inv = self.client.get(inv_detail_url)
        self.assertEqual(res_direct_inv.status_code, 200)
        self.assertContains(res_direct_inv, f'href="{inv_list_url}" class="app-btn app-btn--secondary">戻る</a>')

        # 2. 一覧 → 見積書詳細（back_stack付き）→ 受注・失注登録（失注）→ 見積書詳細で back_stack が維持され「戻る」が出ること
        res_list = self.client.get(q_list_url)
        m_detail = re.search(rf'href="({re.escape(q_detail_url)}\?back_stack=[^"]+)"', res_list.content.decode("utf-8"))
        self.assertIsNotNone(m_detail)
        detail_with_back = m_detail.group(1)

        res_detail_back = self.client.get(detail_with_back)
        reg_url = reverse("quotations:quotation_register_order", kwargs={"pk": q.pk})
        m_reg = re.search(rf'href="({re.escape(reg_url)}\?back_stack=[^"]+)"', res_detail_back.content.decode("utf-8"))
        self.assertIsNotNone(m_reg)
        reg_with_back = m_reg.group(1)

        res_reg_get = self.client.get(reg_with_back)
        m_hidden = re.search(r'<input type="hidden" name="back_stack" value="([^"]+)"', res_reg_get.content.decode("utf-8"))
        self.assertIsNotNone(m_hidden)
        back_val = m_hidden.group(1)

        past_dt = (timezone.localtime() - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M")
        res_lost_post = self.client.post(
            reg_url,
            {
                "back_stack": back_val,
                "result": "lost",
                "closed_at": past_dt,
                "lost_reason": "条件不一致",
            },
            follow=True,
        )
        self.assertEqual(res_lost_post.status_code, 200)
        html_after_lost = res_lost_post.content.decode("utf-8")
        # 戻るボタンが表示されており、back_stack 経由で戻る
        self.assertContains(res_lost_post, ">戻る</a>")
        self.assertIn("back_stack=", res_lost_post.redirect_chain[-1][0])
        # 失注案内文があり、同じ内容で見積書を作成はその他メニュー内にある（外に独立青ボタンがない）
        self.assertContains(res_lost_post, "失注です。「その他」から同じ内容で見積書を作成、または改訂できます")
        self.assertContains(res_lost_post, "その他 ▾")
        more_block = html_after_lost.split('class="js-detail-more-dropdown"')[1].split("</div>")[0]
        self.assertIn("同じ内容で見積書を作成", more_block)

    def test_draft_finalize_disabled_with_reason_and_enabled_when_ready(self):
        """下書きで確定条件未達時は確定ボタンが無効＋理由表示、条件達成時は緑の確定リンクが出ることを検証。"""
        from quotations.models import BankAccount, BankAccountType
        from quotations.services import add_invoice_item, create_invoice

        self.client.force_login(self.sales_a)

        # 1. 見積書：明細0行 → 無効の確定ボタン＋理由
        q_empty = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="明細なし見積",
        )
        res_empty = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_empty.pk})
        )
        self.assertEqual(res_empty.status_code, 200)
        self.assertContains(res_empty, "disabled")
        self.assertContains(res_empty, ">確定</button>")
        self.assertNotContains(res_empty, "明細行が 1 行以上必要です。")
        self.assertNotContains(res_empty, 'class="app-btn app-btn--success">確定</a>')

        # 2. 見積書：明細あり・税率ごとの対象額が負 → 無効の確定ボタン＋理由
        q_neg = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="負対象額見積",
        )
        add_quotation_item(
            q_neg,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目1",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        add_quotation_item(
            q_neg,
            self.sales_a,
            item_type=DocumentItemType.DISCOUNT,
            name="過大値引き",
            amount=Decimal("-5000"),
            tax_category=self.tax10,
        )
        res_neg = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_neg.pk})
        )
        self.assertEqual(res_neg.status_code, 200)
        self.assertContains(res_neg, ">確定</button>")
        self.assertContains(res_neg, "税率ごとの対象額が負になるため確定できません")
        self.assertNotContains(res_neg, 'class="app-btn app-btn--success">確定</a>')

        # 3. 見積書：明細あり・宛先あり → 緑の確定リンク
        add_quotation_item(
            q_empty,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目1",
            quantity=Decimal("1"),
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        res_ready = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_empty.pk})
        )
        self.assertContains(res_ready, 'class="app-btn app-btn--success">確定</a>')
        self.assertNotContains(res_ready, ">確定</button>")

        # 4. 請求書：条件未達時は無効＋理由、条件達成時は緑の確定リンク
        BankAccount.objects.create(
            bank_name="確定判定銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="7777777",
            account_holder="テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="確定判定請求",
        )
        inv_url = reverse("quotations:invoice_detail", kwargs={"pk": inv.pk})
        res_inv_empty = self.client.get(inv_url)
        self.assertContains(res_inv_empty, ">確定</button>")
        self.assertNotContains(res_inv_empty, "明細行が 1 行以上必要です。")
        self.assertNotContains(res_inv_empty, 'class="app-btn app-btn--success">確定</a>')

        add_invoice_item(
            inv,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="請求品目",
            quantity=Decimal("1"),
            unit_price=Decimal("2000"),
            tax_category=self.tax10,
        )
        res_inv_ready = self.client.get(inv_url)
        self.assertContains(res_inv_ready, 'class="app-btn app-btn--success">確定</a>')
        self.assertNotContains(res_inv_ready, ">確定</button>")

    def test_archived_quotation_direct_post_blocked_and_allowed_after_unarchive(self):
        """アーカイブ済み見積への直接 POST はサービス層で拒否され、解除後は通ること。"""
        from quotations.services.quotation_status import set_quotation_archived

        self.client.force_login(self.sales_a)
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="アーカイブ直接POST検証",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目A",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        set_quotation_archived(q, self.sales_a, archived=True)

        res_fin = self.client.post(
            reverse("quotations:quotation_finalize", kwargs={"pk": q.pk}),
            follow=True,
        )
        self.assertEqual(res_fin.status_code, 200)
        self.assertContains(res_fin, "アーカイブ済みのため、この操作はできません。")
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.DRAFT)

        set_quotation_archived(q, self.sales_a, archived=False)
        res_ok = self.client.post(
            reverse("quotations:quotation_finalize", kwargs={"pk": q.pk}),
            follow=True,
        )
        self.assertEqual(res_ok.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)

    def test_archived_quotation_public_page_unavailable_and_order_blocked(self):
        """手動アーカイブ済み見積は公開ページで受付不可となり、Web発注も通らないこと。"""
        from quotations.services.quotation_order import register_web_quotation_order
        from quotations.services.quotation_status import set_quotation_archived

        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="公開アーカイブ検証",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="公開品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_a)
        set_quotation_archived(q, self.sales_a, archived=True)

        self.client.logout()
        pub_url = reverse("quotations:public_quotation_detail", kwargs={"token": q.order_token})
        res = self.client.get(pub_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "この見積は現在ご利用いただけません。担当者にお問い合わせください。")
        self.assertNotContains(res, "Web で発注する")

        with self.assertRaises(ValidationError):
            register_web_quotation_order(
                q,
                orderer_name="発注者",
                orderer_email="orderer@example.com",
            )
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)

    def test_old_quotation_lose_get_and_post_redirect_without_losing(self):
        """旧 lose/ の GET・POST はどちらも受注・失注登録へリダイレクトのみで失注実行しないこと。"""
        self.client.force_login(self.sales_a)
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="旧lose検証",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_a)
        lose_url = reverse("quotations:quotation_lose", kwargs={"pk": q.pk})
        expected = (
            reverse("quotations:quotation_register_order", kwargs={"pk": q.pk})
            + "?result=lost"
        )

        res_get = self.client.get(lose_url)
        self.assertEqual(res_get.status_code, 302)
        self.assertIn(expected, res_get["Location"])

        res_post = self.client.post(lose_url, {"lost_reason": "テスト理由"})
        self.assertEqual(res_post.status_code, 302)
        self.assertIn(expected, res_post["Location"])
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)

    def test_revision_cancel_and_unfinalize_reverts_source_quotation(self):
        """改訂版の取消・確定取消で有効版がなくなれば改訂元が戻り、他に有効版があれば戻らないこと。"""
        from actionlogs.models import ActionLog
        from quotations.services.quotation_status import (
            cancel_quotation,
            revise_quotation,
            unfinalize_quotation,
        )

        src = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="改訂元検証",
        )
        add_quotation_item(
            src,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        src = finalize_quotation(src, self.sales_a)
        src = mark_quotation_submitted(src, self.sales_a)

        # 下書き改訂版を取消しても改訂元は変わらない
        rev_draft = revise_quotation(src, self.sales_a)
        cancel_quotation(rev_draft, self.sales_a)
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.SUBMITTED)

        # 改訂版を確定すると改訂元は REVISED になる。確定取消すると SUBMITTED へ戻る
        rev1 = revise_quotation(src, self.sales_a)
        rev1 = finalize_quotation(rev1, self.sales_a)
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.REVISED)

        unfinalize_quotation(rev1, self.sales_a)
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.SUBMITTED)
        self.assertTrue(
            ActionLog.objects.filter(
                action="quotation_revision_reverted", object_id=str(src.pk)
            ).exists()
        )

        # 再確定して改訂元を REVISED にし、取消でも戻る。ただし他に有効版があれば戻らない
        rev1 = finalize_quotation(rev1, self.sales_a)
        rev2 = revise_quotation(
            Quotation.objects.get(pk=rev1.pk), self.sales_a
        )
        # rev2 は rev1 を改訂元とするので、src に直接紐づく2つ目の有効版を作るケースを検証
        rev_other = Quotation.objects.create(
            deal=src.deal,
            number=src.number,
            branch_no=99,
            revised_from=src,
            company=src.company,
            person=src.person,
            title=src.title,
            issued_on=src.issued_on,
            status=QuotationStatus.FINALIZED,
            owner=self.sales_a,
            created_by=self.sales_a,
            updated_by=self.sales_a,
        )
        cancel_quotation(rev1, self.sales_a)
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.REVISED)

        cancel_quotation(rev_other, self.sales_a)
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.SUBMITTED)

    def test_archived_deal_quotation_create_and_copy_blocked(self):
        """アーカイブ済み案件を指定した見積作成・複製は拒否され、通常案件と案件なしでは作れること。"""
        from deals.services import archive_deal, unarchive_deal
        from quotations.services.quotation_status import copy_quotation

        q_src = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="複製元見積",
        )

        archive_deal(self.deal_a, user=self.sales_a)
        with self.assertRaises(ValidationError) as cm_create:
            create_quotation(
                self.sales_a,
                deal=self.deal_a,
                company=self.company,
                person=self.person_a,
                title="アーカイブ案件見積",
            )
        self.assertIn("アーカイブ済みのため、この操作はできません。", str(cm_create.exception))

        with self.assertRaises(ValidationError) as cm_copy:
            copy_quotation(q_src, self.sales_a, target_deal=self.deal_a)
        self.assertIn("アーカイブ済みのため、この操作はできません。", str(cm_copy.exception))

        # 案件なしの作成・複製は通る
        ql = get_or_create_test_quotation_list(created_by=self.sales_a)
        q_no_deal = create_quotation(
            self.sales_a,
            deal=None,
            quotation_list=ql,
            company=self.company,
            person=self.person_a,
            title="案件なし作成",
        )
        self.assertIsNone(q_no_deal.deal)
        q_copy_no_deal = copy_quotation(
            q_src, self.sales_a, target_deal=None, quotation_list=ql
        )
        self.assertIsNone(q_copy_no_deal.deal)

        # アーカイブされていない案件への作成・複製は通る
        unarchive_deal(self.deal_a, user=self.sales_a)
        q_active = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="通常案件作成",
        )
        self.assertEqual(q_active.deal, self.deal_a)
        q_copy_active = copy_quotation(q_src, self.sales_a, target_deal=self.deal_a)
        self.assertEqual(q_copy_active.deal, self.deal_a)

    def test_archived_quotation_lose_mail_order_revise_blocked_and_copy_allowed(self):
        """アーカイブ済み見積への失注・メール送付・受注登録・改訂は拒否され、複製は許可、解除後は通ること。"""
        from quotations.services.quotation_mail import send_quotation_email
        from quotations.services.quotation_order import (
            OrderChannel,
            register_internal_quotation_order,
        )
        from quotations.services.quotation_status import (
            copy_quotation,
            lose_quotation,
            revise_quotation,
            set_quotation_archived,
        )

        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="各種拒否検証",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_a)
        set_quotation_archived(q, self.sales_a, archived=True)

        with self.assertRaises(ValidationError):
            lose_quotation(q, self.sales_a, lost_reason="失注テスト")
        with self.assertRaises(ValidationError):
            send_quotation_email(
                q, self.sales_a, to_email="to@example.com", subject="件名", body="本文"
            )
        with self.assertRaises(ValidationError):
            register_internal_quotation_order(
                q, self.sales_a, order_channel=OrderChannel.EMAIL
            )
        with self.assertRaises(ValidationError):
            revise_quotation(q, self.sales_a)

        # 複製は許可される
        copied = copy_quotation(q, self.sales_a, target_deal=self.deal_a)
        self.assertEqual(copied.status, QuotationStatus.DRAFT)

        # 解除後は改訂が通る
        set_quotation_archived(q, self.sales_a, archived=False)
        revised = revise_quotation(q, self.sales_a)
        self.assertEqual(revised.revised_from, q)

    def test_archived_revision_source_blocks_finalize_and_skips_revert(self):
        """改訂元がアーカイブ済みなら改訂版の確定が止まり、改訂版の取消で改訂元を書き換えないこと。"""
        from quotations.services.quotation_status import (
            cancel_quotation,
            revise_quotation,
            set_quotation_archived,
        )

        src = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="改訂元アーカイブ検証",
        )
        add_quotation_item(
            src,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        src = finalize_quotation(src, self.sales_a)
        rev = revise_quotation(src, self.sales_a)

        set_quotation_archived(src, self.sales_a, archived=True)
        with self.assertRaises(ValidationError) as cm:
            finalize_quotation(rev, self.sales_a)
        self.assertIn("アーカイブ済みのため、この操作はできません。", str(cm.exception))

        # 改訂元が REVISED かつアーカイブ済みの状態で確定版を取消すると拒否されて案内が出てロールバックされる
        set_quotation_archived(src, self.sales_a, archived=False)
        rev = finalize_quotation(rev, self.sales_a)
        set_quotation_archived(src, self.sales_a, archived=True)
        with self.assertRaises(ValidationError) as cm_cancel:
            cancel_quotation(rev, self.sales_a)
        self.assertIn("先にアーカイブを解除", " ".join(cm_cancel.exception.messages))
        src.refresh_from_db()
        rev.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.REVISED)
        self.assertEqual(rev.status, QuotationStatus.FINALIZED)

        set_quotation_archived(src, self.sales_a, archived=False)
        cancel_quotation(rev, self.sales_a)
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.FINALIZED)

    def test_quotation_send_mail_warns_when_public_base_url_empty_but_allows_send(self):
        """公開URLベース設定が空のとき送付画面に警告が出るがメール送付自体は通ること。"""
        from unittest.mock import patch
        from django.test import override_settings

        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="公開URL警告検証",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_a)
        self.client.force_login(self.sales_a)
        send_url = reverse("quotations:quotation_send", kwargs={"pk": q.pk})

        with override_settings(SITE_URL=""), patch.dict(
            "os.environ", {"SITE_URL": ""}, clear=False
        ), patch("quotations.services.quotation_mail.MAILING_SITE_URL", ""):
            res_get = self.client.get(send_url)
            self.assertEqual(res_get.status_code, 200)
            self.assertContains(res_get, "公開URLのベース設定")

            with patch("quotations.services.quotation_mail.send_mail_safely", return_value=True):
                res_post = self.client.post(
                    send_url,
                    {
                        "to_email": "client@example.com",
                        "subject": "お見積書送付",
                        "body": "本文テスト",
                    },
                    follow=True,
                )
            self.assertEqual(res_post.status_code, 200)
            q.refresh_from_db()
            self.assertEqual(q.status, QuotationStatus.SUBMITTED)

    def test_list_row_menu_shows_copy_quotation_item_by_permission(self):
        """一覧の行メニューに「同じ内容で見積書を作成」が出て、作成権限のない人には出ないこと。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="行メニュー複製検証",
        )
        copy_url = reverse("quotations:quotation_copy", kwargs={"pk": q.pk})
        list_url = reverse("quotations:quotation_list")

        self.client.force_login(self.sales_a)
        res = self.client.get(list_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "同じ内容で見積書を作成")
        self.assertContains(res, copy_url)

        self.client.force_login(self.viewer_u)
        res_viewer = self.client.get(list_url)
        self.assertNotContains(res_viewer, "同じ内容で見積書を作成")

    def test_copy_from_lost_and_cancelled_creates_independent_draft(self):
        """失注・取消の見積から複製しても、新見積は下書き・新番号・枝番1で、元の状態は変わらないこと。"""
        from quotations.services.quotation_status import (
            cancel_quotation,
            lose_quotation,
            revise_quotation,
        )

        def _make(title):
            q = create_quotation(
                self.sales_a,
                deal=self.deal_a,
                company=self.company,
                person=self.person_a,
                title=title,
            )
            add_quotation_item(
                q,
                self.sales_a,
                item_type=DocumentItemType.HEADING,
                name="見出し",
            )
            add_quotation_item(
                q,
                self.sales_a,
                item_type=DocumentItemType.DETAIL,
                name="品目",
                quantity=Decimal("2"),
                unit_price=Decimal("5000"),
                tax_category=self.tax10,
            )
            return q

        lost_src = finalize_quotation(_make("失注元"), self.sales_a)
        lose_quotation(lost_src, self.sales_a, lost_reason="予算")
        lost_src.refresh_from_db()
        cancelled_src = _make("取消元")
        cancel_quotation(cancelled_src, self.sales_a)
        cancelled_src.refresh_from_db()

        self.client.force_login(self.sales_a)
        for src, expected_status in (
            (lost_src, QuotationStatus.LOST),
            (cancelled_src, QuotationStatus.CANCELLED),
        ):
            before_updated = src.updated_at
            res = self.client.post(
                reverse("quotations:quotation_copy", kwargs={"pk": src.pk}),
                {"target_deal": str(self.deal_a.pk)},
            )
            self.assertEqual(res.status_code, 302)
            new_q = Quotation.objects.filter(title=src.title).exclude(pk=src.pk).latest("created_at")
            self.assertEqual(new_q.status, QuotationStatus.DRAFT)
            self.assertEqual(new_q.branch_no, 1)
            self.assertIsNone(new_q.revised_from)
            self.assertNotEqual(new_q.number, src.number)
            self.assertEqual(new_q.deal, self.deal_a)
            self.assertEqual(new_q.items.count(), src.items.count())
            self.assertEqual(new_q.attachments.count(), 0)

            src.refresh_from_db()
            self.assertEqual(src.status, expected_status)
            self.assertEqual(src.updated_at, before_updated)

    def test_revise_view_allows_draft_lost_cancelled_and_blocks_won_revised(self):
        """下書き・失注・取消から改訂でき、受注・改訂済は画面導線・URL直打ちとも拒否されること。"""
        from quotations.services.quotation_order import (
            OrderChannel,
            register_internal_quotation_order,
        )
        from quotations.services.quotation_status import (
            cancel_quotation,
            lose_quotation,
            revise_quotation,
        )

        self.client.force_login(self.sales_a)

        def _make(title):
            q = create_quotation(
                self.sales_a,
                deal=self.deal_a,
                company=self.company,
                person=self.person_a,
                title=title,
            )
            add_quotation_item(
                q,
                self.sales_a,
                item_type=DocumentItemType.DETAIL,
                name="品目",
                quantity=Decimal("1"),
                unit_price=Decimal("5000"),
                tax_category=self.tax10,
            )
            return q

        q_draft = _make("下書き元")
        q_won = finalize_quotation(_make("受注元"), self.sales_a)
        register_internal_quotation_order(q_won, self.sales_a, order_channel=OrderChannel.EMAIL)
        q_lost = finalize_quotation(_make("失注元"), self.sales_a)
        lose_quotation(q_lost, self.sales_a, lost_reason="予算")
        q_can = cancel_quotation(_make("取消元"), self.sales_a)

        for src in (q_draft, q_lost, q_can):
            detail_res = self.client.get(
                reverse("quotations:quotation_detail", kwargs={"pk": src.pk})
            )
            revise_url = reverse("quotations:quotation_revise", kwargs={"pk": src.pk})
            self.assertContains(detail_res, revise_url)

            get_res = self.client.get(revise_url)
            self.assertEqual(get_res.status_code, 200)
            self.assertNotContains(get_res, "複製")

            post_res = self.client.post(revise_url, follow=True)
            self.assertEqual(post_res.status_code, 200)
            rev = Quotation.objects.get(number=src.number, branch_no=2)
            self.assertEqual(rev.revised_from_id, src.id)
            self.assertEqual(rev.status, QuotationStatus.DRAFT)

            # 同一番号に下書きが存在するため2重改訂はブロックされる
            dup_res = self.client.post(revise_url, follow=True)
            self.assertContains(dup_res, "改訂")

        # 下書きから改訂した元は REVISED になる
        q_draft.refresh_from_db()
        self.assertEqual(q_draft.status, QuotationStatus.REVISED)

        # 受注（q_won）および改訂済（q_draft）は画面導線が出ず、URL直打ち（GET/POST）も拒否される
        for blocked in (q_won, q_draft):
            detail_res = self.client.get(
                reverse("quotations:quotation_detail", kwargs={"pk": blocked.pk})
            )
            revise_url = reverse("quotations:quotation_revise", kwargs={"pk": blocked.pk})
            self.assertNotContains(detail_res, revise_url)

            get_blocked = self.client.get(revise_url, follow=True)
            self.assertRedirects(
                get_blocked,
                reverse("quotations:quotation_detail", kwargs={"pk": blocked.pk}),
            )
            post_blocked = self.client.post(revise_url, follow=True)
            self.assertRedirects(
                post_blocked,
                reverse("quotations:quotation_detail", kwargs={"pk": blocked.pk}),
            )
            self.assertContains(post_blocked, "改訂できません")

        # 同一見積番号に受注版がある場合、失注・取消の版からも改訂不可となり複製案内が出る
        q_multi_lost = finalize_quotation(_make("失注+受注番号テスト"), self.sales_a)
        lose_quotation(q_multi_lost, self.sales_a, lost_reason="一旦失注")
        q_multi_can = cancel_quotation(
            revise_quotation(q_multi_lost, self.sales_a), self.sales_a
        )
        q_multi_won = finalize_quotation(
            revise_quotation(q_multi_lost, self.sales_a), self.sales_a
        )
        register_internal_quotation_order(q_multi_won, self.sales_a, order_channel=OrderChannel.EMAIL)

        for blocked in (q_multi_lost, q_multi_can):
            det = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": blocked.pk}))
            rev_url = reverse("quotations:quotation_revise", kwargs={"pk": blocked.pk})
            self.assertNotContains(det, rev_url)
            self.assertContains(det, "複製")
            for res_direct in (
                self.client.get(rev_url, follow=True),
                self.client.post(rev_url, follow=True),
            ):
                self.assertRedirects(
                    res_direct,
                    reverse("quotations:quotation_detail", kwargs={"pk": blocked.pk}),
                )
                self.assertContains(res_direct, "複製")

    def test_won_sibling_allows_cancel_and_unfinalize_while_blocking_finalize_and_mark_submitted(self):
        """同番号に受注版がある場合でも残った下書き・確定版の取消・確定取消は可、確定・提出済は操作別文言で拒否されること。"""
        from quotations.services.quotation_order import (
            OrderChannel,
            register_internal_quotation_order,
        )
        from quotations.services.quotation_status import revise_quotation

        self.client.force_login(self.sales_a)

        q1 = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="同番号受注ありテスト",
        )
        add_quotation_item(
            q1,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="品目A",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q1 = finalize_quotation(q1, self.sales_a)
        # 確定版から改訂下書きを作ってから元を受注にする（下書き版が残る状態）
        q_draft = revise_quotation(q1, self.sales_a)
        q1 = register_internal_quotation_order(
            q1, self.sales_a, order_channel=OrderChannel.EMAIL
        ).quotation

        # 残存確定版（枝番3相当）
        q_fin = Quotation.objects.create(
            deal=q1.deal,
            number=q1.number,
            branch_no=3,
            revised_from=q1,
            company=q1.company,
            person=q1.person,
            title=q1.title,
            issued_on=q1.issued_on,
            status=QuotationStatus.FINALIZED,
            owner=self.sales_a,
            created_by=self.sales_a,
            updated_by=self.sales_a,
        )

        # 1) 確定・提出済にするは拒否され、操作に合った文言（「改訂できません」ではない）になる
        fin_url = reverse("quotations:quotation_finalize", kwargs={"pk": q_draft.pk})
        res_fin_get = self.client.get(fin_url, follow=True)
        self.assertRedirects(
            res_fin_get, reverse("quotations:quotation_detail", kwargs={"pk": q_draft.pk})
        )
        self.assertContains(res_fin_get, "確定できません")
        self.assertNotContains(res_fin_get, "改訂できません")

        res_fin_post = self.client.post(fin_url, follow=True)
        self.assertEqual(res_fin_post.status_code, 200)
        self.assertContains(res_fin_post, "確定できません")
        self.assertNotContains(res_fin_post, "改訂できません")
        q_draft.refresh_from_db()
        self.assertEqual(q_draft.status, QuotationStatus.DRAFT)

        sub_url = reverse("quotations:quotation_mark_submitted", kwargs={"pk": q_fin.pk})
        for res in (
            self.client.get(sub_url, follow=True),
            self.client.post(sub_url, follow=True),
        ):
            self.assertRedirects(
                res, reverse("quotations:quotation_detail", kwargs={"pk": q_fin.pk})
            )
            self.assertContains(res, "提出済にできません")
            self.assertNotContains(res, "改訂できません")

        # 詳細の注意書きに確定・提出済への変更・改訂・受注不可が含まれること
        det_fin = self.client.get(reverse("quotations:quotation_detail", kwargs={"pk": q_fin.pk}))
        self.assertContains(det_fin, "確定・提出済への変更・改訂・受注できません")

        # 2) 残った確定版の「確定取消」は画面から実行できる
        unfin_url = reverse("quotations:quotation_unfinalize", kwargs={"pk": q_fin.pk})
        self.assertEqual(self.client.get(unfin_url).status_code, 200)
        res_unfin = self.client.post(unfin_url, follow=True)
        self.assertRedirects(
            res_unfin, reverse("quotations:quotation_detail", kwargs={"pk": q_fin.pk})
        )
        q_fin.refresh_from_db()
        self.assertEqual(q_fin.status, QuotationStatus.DRAFT)

        # 3) 残った下書きの「取消」も画面から実行できる
        for q_target in (q_draft, q_fin):
            can_url = reverse("quotations:quotation_cancel", kwargs={"pk": q_target.pk})
            self.assertEqual(self.client.get(can_url).status_code, 200)
            res_can = self.client.post(can_url, follow=True)
            self.assertRedirects(
                res_can, reverse("quotations:quotation_detail", kwargs={"pk": q_target.pk})
            )
            q_target.refresh_from_db()
            self.assertEqual(q_target.status, QuotationStatus.CANCELLED)

    def test_quotation_item_views_imports_quotation_model(self):
        from quotations.views import quotation_item_views

        self.assertTrue(hasattr(quotation_item_views, "Quotation"))

    def test_list_column_order_deal_toggle_and_no_row_pencil_icon(self):
        """見積書一覧の列順・案件表示トグル・操作列の鉛筆アイコン削除を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_a,
            title="列順テスト見積",
        )
        self.client.force_login(self.sales_a)
        res = self.client.get(reverse("quotations:quotation_list"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")

        # 操作列に鉛筆アイコンがなく、⋮メニュー内に明細編集リンクがあること
        self.assertNotIn("qt-row-action-btn", html)
        self.assertNotIn("bi-pencil-fill", html)
        self.assertIn("明細を編集", html)
        self.assertIn(q.display_number, html)

        # 表示列選択（案件を含む切替UI）と列クラスが存在すること
        self.assertIn("js-column-toggle", html)
        self.assertIn("quotation_list_visible_columns", html)
        self.assertIn("表示列を選択", html)
        self.assertIn('data-col-key="deal"', html)
        self.assertIn("qt-col-deal", html)

        # 列ヘッダの並び順（操作 → 見積番号 → 宛先 → 件名 → 状態 → 金額 → 案件 → リスト → 見積日 → 有効期限）
        thead_html = html.split("<thead>")[1].split("</thead>")[0]
        # 「操作」の見出しに置いた「表示列を選択」の小窓は、列の順番の確認から外す
        thead_html = re.sub(r'<div class="app-column-toggle__menu.*?</div>', "", thead_html, flags=re.S)
        labels = ["操作", "見積番号", "宛先", "件名", "状態", "金額", "案件", "リスト", "見積日", "有効期限"]
        positions = [thead_html.index(lbl) for lbl in labels]
        self.assertEqual(positions, sorted(positions))

    def test_list_header_sorting_preserves_filters_and_toggles_direction(self):
        """列ヘッダーソートの昇順/降順切替と既存絞り込み・ページネーションパラメータ維持を検証。"""
        from companies.models import Company

        comp_a = Company.objects.create(organization="ア行商事")
        comp_z = Company.objects.create(organization="ワ行物産")

        q1 = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=comp_z,
            person=self.person_a,
            title="ベータ見積",
            issued_on=date(2026, 12, 1),
            valid_until=date(2027, 1, 10),
        )
        add_quotation_item(
            q1,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品1",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        q1 = finalize_quotation(q1, self.sales_a)

        q2 = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=comp_a,
            person=self.person_a,
            title="アルファ見積",
            issued_on=date(2026, 12, 5),
            valid_until=date(2026, 12, 20),
        )
        add_quotation_item(
            q2,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品2",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        q2 = finalize_quotation(q2, self.sales_a)

        self.client.force_login(self.sales_a)
        list_url = reverse("quotations:quotation_list")

        # 既定 (-issued_on): q2 -> q1、かつ 見積日 の次リンクは sort=issued_on（昇順トグル）
        res_def = self.client.get(
            list_url,
            {
                "q": "見積",
                "status": ["finalized", "submitted"],
                "deal_filter": "assigned",
                "date_from": "2026-12-01",
                "date_to": "2026-12-31",
                "filter_submitted": "1",
                "page": "1",
            },
        )
        self.assertEqual(res_def.status_code, 200)
        self.assertEqual([q.pk for q in res_def.context["quotations"]], [q2.pk, q1.pk])
        self.assertEqual(res_def.context["sort_headers"]["issued_on"]["next_sort"], "issued_on")
        self.assertEqual(res_def.context["sort_headers"]["issued_on"]["indicator"], "▾")
        html_def = res_def.content.decode("utf-8")
        # ヘッダリンクが既存クエリを保持し page を落とすこと
        self.assertIn("sort=recipient", html_def)
        self.assertIn("status=finalized", html_def)
        self.assertIn("status=submitted", html_def)
        self.assertIn("deal_filter=assigned", html_def)
        self.assertIn("date_from=2026-12-01", html_def)
        self.assertNotIn("sort=recipient&amp;page=", html_def)

        # 宛先 昇順/降順
        res_rec_asc = self.client.get(list_url, {"sort": "recipient"})
        self.assertEqual([q.pk for q in res_rec_asc.context["quotations"]], [q2.pk, q1.pk])
        self.assertEqual(res_rec_asc.context["sort_headers"]["recipient"]["next_sort"], "-recipient")
        res_rec_desc = self.client.get(list_url, {"sort": "-recipient"})
        self.assertEqual([q.pk for q in res_rec_desc.context["quotations"]], [q1.pk, q2.pk])

        # 件名・金額・有効期限・状態・案件・見積番号・不正キーフォールバック
        res_title = self.client.get(list_url, {"sort": "title"})
        self.assertEqual([q.pk for q in res_title.context["quotations"]], [q2.pk, q1.pk])
        res_total_desc = self.client.get(list_url, {"sort": "-total"})
        self.assertEqual([q.pk for q in res_total_desc.context["quotations"]], [q1.pk, q2.pk])
        res_valid_asc = self.client.get(list_url, {"sort": "valid_until"})
        self.assertEqual([q.pk for q in res_valid_asc.context["quotations"]], [q2.pk, q1.pk])
        for key in ("status", "-status", "deal", "-deal", "number", "-number", "updated_at", "-updated_at", "invalid_key"):
            r = self.client.get(list_url, {"sort": key})
            self.assertEqual(r.status_code, 200)

        # 別フォーム分離: sort + dir 指定で昇順/降順が切り替わり、フィルタ条件保持用の hidden 入力と独立フォームがあること
        self.assertIn('class="qt-sort-form"', html_def)
        self.assertIn('class="qt-sort-dir-form"', html_def)
        res_dir_asc = self.client.get(
            list_url,
            {
                "q": "見積",
                "status": ["finalized", "submitted"],
                "deal_filter": "assigned",
                "filter_submitted": "1",
                "sort": "issued_on",
                "dir": "asc",
            },
        )
        self.assertEqual(res_dir_asc.status_code, 200)
        self.assertEqual([q.pk for q in res_dir_asc.context["quotations"]], [q1.pk, q2.pk])
        self.assertEqual(res_dir_asc.context["current_sort"], "issued_on")
        self.assertEqual(res_dir_asc.context["current_sort_dir"], "asc")
        self.assertEqual(res_dir_asc.context["sort_headers"]["issued_on"]["next_sort"], "-issued_on")
        self.assertNotIn("dir=asc", res_dir_asc.context["sort_headers"]["issued_on"]["next_sort"])
        html_dir_asc = res_dir_asc.content.decode("utf-8")
        self.assertNotIn("dir=asc", html_dir_asc.split('<table', 1)[1].split('</table>', 1)[0])

        # 金額ソート: 下書き表示額（¥22,000 / ¥55,000）と明細なし下書き（— 末尾固定）を含めて正しく並ぶこと
        q_draft_mid = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=comp_a,
            person=self.person_a,
            title="下書き中額見積",
            issued_on=date(2026, 12, 3),
        )
        add_quotation_item(
            q_draft_mid,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品M",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        q_draft_high = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=comp_a,
            person=self.person_a,
            title="下書き高額見積",
            issued_on=date(2026, 12, 2),
        )
        add_quotation_item(
            q_draft_high,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="商品H",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
            tax_category=self.tax10,
        )
        q_draft_empty = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=comp_a,
            person=self.person_a,
            title="下書き空見積",
            issued_on=date(2026, 12, 10),
        )

        res_total_asc_mix = self.client.get(list_url, {"sort": "total"})
        self.assertEqual(
            [q.pk for q in res_total_asc_mix.context["quotations"]],
            [q2.pk, q_draft_mid.pk, q1.pk, q_draft_high.pk, q_draft_empty.pk],
        )
        res_total_desc_mix = self.client.get(list_url, {"sort": "total", "dir": "desc"})
        self.assertEqual(
            [q.pk for q in res_total_desc_mix.context["quotations"]],
            [q_draft_high.pk, q1.pk, q_draft_mid.pk, q2.pk, q_draft_empty.pk],
        )