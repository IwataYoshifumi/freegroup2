"""見積作成3ステップウィザード・共通検索画面・案件詳細ボタンのテスト（Step 3a-2）。"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from activities.models import Activity, ActivityType
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealPerson, DealUser, PersonRole, Stage
from persons.models import Person
from quotations.models import Quotation
from quotations.services import create_quotation

User = get_user_model()


def _make_person(
    full_name: str,
    *,
    company=None,
    status: str = Person.Status.ACTIVE,
) -> Person:
    person = Person.objects.create(status=status)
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


class QuotationWizardAndSearchTests(TestCase):
    """Step 3a-2 共通検索画面・3ステップウィザード・案件詳細ボタンの網羅テスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.sales_a = User.objects.create_user(
            username="wiz_sales_a", password="pw", role=cls.sales_role
        )
        cls.sales_a.groups.add(*cls.sales_role.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="wiz_sales_b", password="pw", role=cls.sales_role
        )
        cls.sales_b.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="wiz_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_u.groups.add(*cls.viewer_role.default_groups.all())

        cls.no_perm_user = User.objects.create_user(username="wiz_noperm", password="pw")

        # 会社：active / archived / merged
        cls.comp_a = Company.objects.create(organization="検索対象アルファ社", address="東京都1-1")
        cls.comp_b = Company.objects.create(organization="別会社ベータ社", address="大阪府2-2")
        cls.comp_archived = Company.objects.create(
            organization="アーカイブ会社", status=Company.Status.ARCHIVED
        )
        cls.comp_merged = Company.objects.create(
            organization="統合済み会社",
            status=Company.Status.MERGED,
            merged_into=cls.comp_a,
        )

        # パーソン：会社あり / 会社なし / archived / merged
        cls.person_with_comp = _make_person("鈴木一郎", company=cls.comp_a)
        cls.person_no_comp = _make_person("個人田中", company=None)
        cls.person_archived = _make_person(
            "無効鈴木", company=cls.comp_a, status=Person.Status.ARCHIVED
        )
        cls.person_merged = _make_person(
            "統合鈴木", company=cls.comp_a, status=Person.Status.MERGED
        )

        # 案件：
        # 1) comp_a に直接紐づく案件（sales_a 所有、viewer_u 閲覧可）
        cls.deal_comp_a = Deal.objects.create(
            name="アルファ社直結案件",
            company=cls.comp_a,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
        )
        DealUser.objects.create(deal=cls.deal_comp_a, user=cls.viewer_u, can_edit=False)

        # 2) comp_b だが person_no_comp が DealPerson として参加する案件（sales_a 所有）
        cls.deal_by_person = Deal.objects.create(
            name="担当者参加ベータ案件",
            company=cls.comp_b,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
        )
        DealPerson.objects.create(
            deal=cls.deal_by_person,
            person=cls.person_no_comp,
            role=PersonRole.CONTACT_WINDOW,
            is_primary=True,
        )

        # 3) comp_b の案件で、閲覧不可（sales_b 所有）
        cls.deal_secret_b = Deal.objects.create(
            name="営業B秘匿ベータ案件",
            company=cls.comp_b,
            owner=cls.sales_b,
            stage=Stage.QUOTATION,
        )

        # 4) アーカイブ案件（sales_a 所有）
        cls.deal_archived = Deal.objects.create(
            name="アーカイブ済み案件X",
            company=cls.comp_a,
            owner=cls.sales_a,
            is_archived=True,
        )

    @override_settings(DEBUG=True)
    def test_search_screens_filter_active_visible_and_return_selection(self):
        """会社・パーソン・案件・見積の検索画面で権限、active限定、アーカイブ除外、DEBUG=True、戻り遷移を検証。"""
        # 権限なしは 403
        self.client.force_login(self.no_perm_user)
        for name in (
            "quotations:search_companies",
            "quotations:search_persons",
            "quotations:search_deals",
            "quotations:search_quotations",
        ):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403)

        self.client.force_login(self.sales_a)
        step1_return = reverse("quotations:quotation_create") + "?keep=1"

        # 会社検索: active のみ、archived / merged が出ない、q で絞り込み、選択 URL 構成
        comp_res = self.client.get(
            reverse("quotations:search_companies"),
            {"q": "社", "next": step1_return, "param": "company_id"},
        )
        self.assertEqual(comp_res.status_code, 200)
        self.assertContains(comp_res, "検索対象アルファ社")
        self.assertNotContains(comp_res, "アーカイブ会社")
        self.assertNotContains(comp_res, "統合済み会社")

        # パーソン検索: active のみ、archived / merged が出ない
        pers_res = self.client.get(
            reverse("quotations:search_persons"),
            {"q": "鈴木", "next": step1_return, "param": "person_id"},
        )
        self.assertEqual(pers_res.status_code, 200)
        self.assertContains(pers_res, "鈴木一郎")
        self.assertNotContains(pers_res, "無効鈴木")
        self.assertNotContains(pers_res, "統合鈴木")

        # 案件検索: visible_deals_for のみ＆アーカイブ除外
        deal_res = self.client.get(
            reverse("quotations:search_deals"),
            {"q": "案件", "next": reverse("quotations:quotation_create_step2") + "?keep=1", "param": "deal_id"},
        )
        self.assertEqual(deal_res.status_code, 200)
        self.assertContains(deal_res, "アルファ社直結案件")
        self.assertNotContains(deal_res, "営業B秘匿ベータ案件")
        self.assertNotContains(deal_res, "アーカイブ済み案件X")

        # オープンリダイレクトは拒否され安全なフォールバックに戻ること
        bad_next_res = self.client.get(
            reverse("quotations:search_companies"),
            {"next": "https://evil.example.com/steal"},
        )
        self.assertEqual(bad_next_res.status_code, 200)
        self.assertNotContains(bad_next_res, "evil.example.com")

    @override_settings(DEBUG=True)
    def test_wizard_person_autofills_company_allows_no_company_preserves_back_and_warns_mismatch(
        self,
    ):
        """ウィザード：パーソン選択の会社補完、会社なし進行、戻る時の入力保持、会社不一致警告を検証。"""
        self.client.force_login(self.sales_a)
        step1_url = reverse("quotations:quotation_create")
        step2_url = reverse("quotations:quotation_create_step2")
        step3_url = reverse("quotations:quotation_create_step3")

        # 1. 初回表示（何も選ばず次へはエラー）
        self.assertEqual(self.client.get(step1_url).status_code, 200)
        err_res = self.client.post(step1_url, {"wizard_action": "next"})
        self.assertEqual(err_res.status_code, 200)
        self.assertContains(err_res, "宛先会社または相手先担当者のどちらかを選択してください。")

        # 2. パーソン検索から会社なしの個人パーソンを選択 → 会社空のままステップ2へ進める
        res_p_nocomp = self.client.get(
            step1_url, {"keep": "1", "person_id": str(self.person_no_comp.pk)}
        )
        self.assertEqual(res_p_nocomp.status_code, 200)
        self.assertIsNone(res_p_nocomp.context["company"])
        self.assertEqual(res_p_nocomp.context["person"], self.person_no_comp)

        res_step2_nocomp = self.client.post(step1_url, {"wizard_action": "next"}, follow=True)
        self.assertEqual(res_step2_nocomp.status_code, 200)
        # 個人田中が DealPerson で参加している担当者参加ベータ案件が候補に出る（秘匿案件は出ない）
        self.assertContains(res_step2_nocomp, "担当者参加ベータ案件")
        self.assertNotContains(res_step2_nocomp, "営業B秘匿ベータ案件")

        # 3. ステップ1に戻り、会社ありの鈴木一郎を選ぶと所属会社が自動補完される
        res_p_withcomp = self.client.get(
            step1_url, {"keep": "1", "person_id": str(self.person_with_comp.pk)}
        )
        self.assertEqual(res_p_withcomp.context["company"], self.comp_a)
        self.assertEqual(res_p_withcomp.context["person"], self.person_with_comp)

        # 4. ステップ2へ進み、別会社 comp_b の案件（担当者参加ベータ案件）を選択してステップ3へ
        self.client.post(step1_url, {"wizard_action": "next"})
        res_step2 = self.client.get(step2_url, {"deal_id": str(self.deal_by_person.pk)})
        self.assertEqual(res_step2.context["selected_deal"], self.deal_by_person)

        res_step3 = self.client.post(
            step2_url,
            {"deal_choice": str(self.deal_by_person.pk), "wizard_action": "next"},
            follow=True,
        )
        self.assertEqual(res_step3.status_code, 200)
        # 宛先の会社（comp_a）と案件の会社（comp_b）が違うため注意書きが出る
        self.assertContains(res_step3, "宛先の会社（検索対象アルファ社）と案件の会社（別会社ベータ社）が異なります。")

        # 5. ステップ3で入力した内容が「戻る」→ステップ2→ステップ1→ステップ2→ステップ3でも消えないこと
        back_to_step2 = self.client.post(
            step3_url,
            {
                "wizard_action": "back",
                "title": "入力保持テスト件名",
                "issued_on": "2026-12-13",
                "valid_until": "2027-01-20",
                "delivery_term": "30日以内",
                "payment_terms": "翌月末払い",
                "currency": "JPY",
                "note": "消えない備考",
                "memo": "消えない社内メモ",
            },
        )
        self.assertRedirects(back_to_step2, step2_url)
        back_to_step1 = self.client.post(step2_url, {"wizard_action": "back"})
        self.assertRedirects(back_to_step1, step1_url + "?keep=1")
        # 再びステップ3へ進むと入力値が残っている
        self.client.post(step1_url, {"wizard_action": "next"})
        self.client.post(step2_url, {"wizard_action": "next"})
        res_step3_again = self.client.get(step3_url)
        self.assertContains(res_step3_again, "入力保持テスト件名")
        self.assertContains(res_step3_again, "消えない備考")
        self.assertContains(res_step3_again, "消えない社内メモ")

        # 6. 宛先会社と案件会社が違っても作成自体は止めず成功すること
        res_created = self.client.post(
            step3_url,
            {
                "wizard_action": "create",
                "title": "入力保持テスト件名",
                "issued_on": "2026-12-13",
                "valid_until": "2027-01-20",
                "delivery_term": "30日以内",
                "payment_terms": "翌月末払い",
                "currency": "JPY",
                "note": "消えない備考",
                "memo": "消えない社内メモ",
            },
            follow=True,
        )
        self.assertEqual(res_created.status_code, 200)
        q = Quotation.objects.get(title="入力保持テスト件名")
        self.assertEqual(q.company, self.comp_a)
        self.assertEqual(q.person, self.person_with_comp)
        self.assertEqual(q.deal, self.deal_by_person)

    def test_deal_detail_quotation_create_button_visibility(self):
        """案件詳細画面の「新規見積作成」ボタンが、閲覧可能かつ見積追加権限ありの人だけに出ること。"""
        deal_url = reverse("deals:deal_detail", kwargs={"pk": self.deal_comp_a.pk})

        # sales_a: 閲覧可 + quotations.add_quotation あり → 表示される
        self.client.force_login(self.sales_a)
        res_sales = self.client.get(deal_url)
        self.assertEqual(res_sales.status_code, 200)
        self.assertContains(res_sales, "新規見積作成")
        self.assertContains(
            res_sales,
            reverse("quotations:quotation_create") + f"?deal_id={self.deal_comp_a.pk}",
        )

        # viewer_u: 案件閲覧可だが quotations.add_quotation なし → 出ない
        self.client.force_login(self.viewer_u)
        res_viewer = self.client.get(deal_url)
        self.assertEqual(res_viewer.status_code, 200)
        self.assertNotContains(res_viewer, "新規見積作成")

    def test_header_edit_and_activity_form_preserve_and_accept_picker_selection(self):
        """ヘッダ編集での検索画面経由の会社/担当者更新と、活動作成・編集での見積検索連携を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_comp_a,
            company=self.comp_a,
            person=self.person_with_comp,
            title="元の見積件名",
        )
        self.client.force_login(self.sales_a)

        # 1. ヘッダ編集で件名を編集しつつ「会社を検索して選ぶ」を押すと下書きが保存され検索画面へ飛ぶ
        edit_url = reverse("quotations:quotation_edit", kwargs={"pk": q.pk})
        pick_res = self.client.post(
            edit_url,
            {
                "pick_target": "company",
                "company": str(self.comp_a.pk),
                "person": str(self.person_with_comp.pk),
                "title": "編集中タイトル",
                "issued_on": "2026-12-13",
                "valid_until": "2027-01-13",
                "delivery_term": "",
                "payment_terms": "",
                "note": "編集中備考",
                "memo": "",
            },
        )
        self.assertEqual(pick_res.status_code, 302)
        self.assertIn(reverse("quotations:search_companies"), pick_res["Location"])

        # 2. 検索画面から comp_b を選んで戻ると「編集中タイトル」を保ったまま comp_b が表示される
        returned_res = self.client.get(
            edit_url, {"keep": "1", "company_id": str(self.comp_b.pk)}
        )
        self.assertEqual(returned_res.status_code, 200)
        self.assertContains(returned_res, "編集中タイトル")
        self.assertContains(returned_res, "別会社ベータ社")

        # 3. 活動作成・編集画面に見積検索導線があり、?quotation_id= で初期選択される
        act_create_url = reverse("activities:activity_create")
        act_create_res = self.client.get(act_create_url, {"quotation_id": str(q.pk)})
        self.assertEqual(act_create_res.status_code, 200)
        self.assertContains(act_create_res, "見積書を検索して選ぶ")
        self.assertEqual(
            str(act_create_res.context["form"].initial.get("quotation")), str(q.pk)
        )

        act = Activity.objects.create(
            title="既存活動",
            activity_type=ActivityType.VISIT,
            user=self.sales_a,
            deal=self.deal_comp_a,
            occurred_at=timezone.now(),
        )
        act_edit_res = self.client.get(
            reverse("activities:activity_update", kwargs={"pk": act.pk}),
            {"quotation_id": str(q.pk)},
        )
        self.assertEqual(act_edit_res.status_code, 200)
        self.assertContains(act_edit_res, "見積書を検索して選ぶ")
        self.assertEqual(
            str(act_edit_res.context["form"].initial.get("quotation")), str(q.pk)
        )

    def test_wizard_clear_recipient_change_and_fresh_start_reset_deal_and_session(self):
        """ステップ1のクリア・宛先変更で案件選択がリセットされ、新規開始時は前回セッションを持ち越さない。"""
        self.client.force_login(self.sales_a)
        step1_url = reverse("quotations:quotation_create")
        step2_url = reverse("quotations:quotation_create_step2")
        step3_url = reverse("quotations:quotation_create_step3")

        # 1. 案件詳細（deal_comp_a）から開始し、ステップ1で会社を「クリア」する
        self.client.get(step1_url, {"deal_id": str(self.deal_comp_a.pk)})
        clear_res = self.client.post(
            step1_url, {"wizard_action": "clear_company"}, follow=True
        )
        self.assertEqual(clear_res.status_code, 200)
        # locked_from_deal や選択中の案件表示も消える
        self.assertNotContains(clear_res, "選択中の案件：")
        # 別会社 comp_b を選んでステップ2へ進むと、deal_comp_a は選択されていない
        self.client.get(step1_url, {"keep": "1", "company_id": str(self.comp_b.pk)})
        step2_res = self.client.get(step2_url)
        self.assertEqual(step2_res.status_code, 200)
        self.assertIsNone(step2_res.context["selected_deal"])
        self.assertNotContains(step2_res, self.deal_comp_a.name)

        # 2. 担当者クリアでも案件選択がリセットされること
        self.client.post(step2_url, {"deal_choice": str(self.deal_by_person.pk)})
        self.client.post(step1_url, {"wizard_action": "clear_person"}, follow=True)
        step2_after_clear_person = self.client.get(step2_url)
        self.assertIsNone(step2_after_clear_person.context["selected_deal"])

        # 3. 宛先を変更（company_id / person_id）した場合も前回の案件選択がリセットされること
        # 現在 company=comp_b なので、comp_a へ変更する
        self.client.post(step2_url, {"deal_choice": str(self.deal_by_person.pk)})
        self.client.get(
            step1_url, {"keep": "1", "company_id": str(self.comp_a.pk)}
        )
        step2_after_comp_change = self.client.get(step2_url)
        self.assertIsNone(step2_after_comp_change.context["selected_deal"])

        # 担当者を選択・変更（未選択 -> person_with_comp -> person_no_comp）すると案件選択がリセットされる
        self.client.post(step2_url, {"deal_choice": str(self.deal_comp_a.pk)})
        self.client.get(
            step1_url, {"keep": "1", "person_id": str(self.person_with_comp.pk)}
        )
        self.assertIsNone(self.client.get(step2_url).context["selected_deal"])

        self.client.post(step2_url, {"deal_choice": str(self.deal_comp_a.pk)})
        self.client.get(
            step1_url, {"keep": "1", "person_id": str(self.person_no_comp.pk)}
        )
        step2_after_person_change = self.client.get(step2_url)
        self.assertIsNone(step2_after_person_change.context["selected_deal"])

        # 4. ステップ3入力後に途中離脱し、新しく開始（入口 / 案件詳細から）すると前回の内容を持ち越さない
        self.client.post(
            step3_url,
            {
                "wizard_action": "back",
                "title": "前回の残骸タイトル",
                "issued_on": "2026-12-13",
                "note": "前回の残骸備考",
                "memo": "前回の残骸メモ",
            },
        )
        fresh_res = self.client.get(step1_url)
        self.assertEqual(fresh_res.status_code, 200)
        self.assertIsNone(fresh_res.context["company"])
        self.assertIsNone(fresh_res.context["person"])
        self.assertIsNone(fresh_res.context["deal"])

        # 別の案件詳細から新規開始した場合も、前回のタイトル・メモ・会社は持ち越さない
        from_deal_res = self.client.get(
            step1_url, {"deal_id": str(self.deal_by_person.pk)}
        )
        self.assertEqual(from_deal_res.context["deal"], self.deal_by_person)
        self.assertEqual(from_deal_res.context["company"], self.comp_b)
        step3_fresh = self.client.get(step3_url)
        self.assertNotContains(step3_fresh, "前回の残骸タイトル")
        self.assertNotContains(step3_fresh, "前回の残骸備考")
        self.assertNotContains(step3_fresh, "前回の残骸メモ")

    def test_quotation_detail_add_activity_prefills_deal_and_quotation_selects(self):
        """見積詳細の「活動を追加」から活動作成を開くと、案件と関連見積書の両方が selected になること。"""
        import html as html_lib
        import re

        q_with_deal = create_quotation(
            self.sales_a,
            deal=self.deal_comp_a,
            company=self.comp_a,
            person=self.person_with_comp,
            title="詳細連携テスト見積（案件あり）",
        )
        q_no_deal = create_quotation(
            self.sales_a,
            deal=None,
            company=self.comp_a,
            title="詳細連携テスト見積（案件なし）",
        )

        self.client.force_login(self.sales_a)
        detail_res = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_with_deal.pk})
        )
        self.assertEqual(detail_res.status_code, 200)
        links = re.findall(
            r'href="([^"]*activities/create/[^"]*)"', detail_res.content.decode()
        )
        self.assertTrue(links)
        act_url = html_lib.unescape(links[0])
        self.assertIn(f"quotation_id={q_with_deal.pk}", act_url)
        self.assertIn(f"deal_id={self.deal_comp_a.pk}", act_url)

        act_res = self.client.get(act_url)
        self.assertEqual(act_res.status_code, 200)
        act_html = act_res.content.decode()
        self.assertRegex(
            act_html,
            rf'<option value="{re.escape(str(self.deal_comp_a.pk))}" selected>',
        )
        self.assertRegex(
            act_html,
            rf'<option value="{re.escape(str(q_with_deal.pk))}" selected>',
        )

        # 案件なし見積からの「活動を追加」でも関連見積書が selected になること
        detail_no_deal_res = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_no_deal.pk})
        )
        links_no_deal = re.findall(
            r'href="([^"]*activities/create/[^"]*)"', detail_no_deal_res.content.decode()
        )
        self.assertTrue(links_no_deal)
        act_no_deal_res = self.client.get(html_lib.unescape(links_no_deal[0]))
        self.assertEqual(act_no_deal_res.status_code, 200)
        self.assertRegex(
            act_no_deal_res.content.decode(),
            rf'<option value="{re.escape(str(q_no_deal.pk))}" selected>',
        )

    def test_top_nav_highlights_only_quotations_on_quotation_and_search_screens(self):
        """見積・請求画面およびその検索画面で上部ナビは「見積・請求」のみが強調表示されること。"""
        import re

        admin = User.objects.create_superuser(
            username="wiz_nav_admin", password="pw", email="nav@example.com"
        )
        self.client.force_login(admin)

        quotation_urls = [
            reverse("quotations:quotation_list"),
            reverse("quotations:quotation_create"),
            reverse("quotations:search_companies"),
            reverse("quotations:search_persons"),
            reverse("quotations:search_deals"),
            reverse("quotations:search_quotations"),
        ]
        for url in quotation_urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, url)
            switcher_match = re.search(
                r'<nav class="app-app-switcher"[^>]*>(.*?)</nav>',
                res.content.decode(),
                re.S,
            )
            self.assertIsNotNone(switcher_match, url)
            active_labels = re.findall(
                r'<a [^>]*class="[^"]*\bis-active\b[^"]*"[^>]*>([^<]+)</a>',
                switcher_match.group(1),
            )
            self.assertEqual(active_labels, ["見積・請求"], f"url={url}, got={active_labels}")

        # 他アプリ画面では見積・請求は強調されず、自アプリだけが強調される
        for url, expected_label in (
            (reverse("persons:person_list"), "名刺管理"),
            (reverse("companies:company_list"), "会社管理"),
            (reverse("deals:deal_list"), "案件管理"),
        ):
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, url)
            switcher_match = re.search(
                r'<nav class="app-app-switcher"[^>]*>(.*?)</nav>',
                res.content.decode(),
                re.S,
            )
            self.assertIsNotNone(switcher_match, url)
            active_labels = re.findall(
                r'<a [^>]*class="[^"]*\bis-active\b[^"]*"[^>]*>([^<]+)</a>',
                switcher_match.group(1),
            )
            self.assertEqual(active_labels, [expected_label], f"url={url}, got={active_labels}")
