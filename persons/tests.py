"""persons アプリの View 層テスト（v1.4.2 §11.4 / §11.5）。"""

import html
import re
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from companies.models import Company
from config.constants import DuplicateMergeReason
from contacts.models import Contact, ContactSns
from duplicates.models import PersonMergeLog
from persons.models import Person
from permissions.test_helpers import create_test_activity, create_test_deal, create_test_person


User = get_user_model()


def _grant_view_person(user):
    """Phase 7 段3-1：PersonListView / PersonDetailView は persons.view_person を要求する
    （URL一覧表 rev20 No.7 / No.8 ★1）。これらの View を叩く既存テストの正常系を保つため、
    テストユーザーに閲覧権限を付与する補正ヘルパー。"""
    from django.contrib.auth.models import Permission

    user.user_permissions.add(
        Permission.objects.get(
            codename="view_person", content_type__app_label="persons"
        )
    )


def _grant_add_contact(user):
    """Phase 7 段3-2：PersonAddAdditionalRoleView は新規 Contact 作成のため
    contacts.add_contact を要求する（rev20 No.9 ★2）。add-role 系テストの正常系を保つ補正。"""
    from django.contrib.auth.models import Permission

    user.user_permissions.add(
        Permission.objects.get(
            codename="add_contact", content_type__app_label="contacts"
        )
    )


def _empty_sns_management_form(prefix="sns"):
    """ContactSns InlineFormSet の空 management_form（POST テスト用、Phase F1 §11.6.7）。"""
    return {
        f"{prefix}-TOTAL_FORMS": "0",
        f"{prefix}-INITIAL_FORMS": "0",
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "1000",
    }


def _sns_management_form(total, initial=0, prefix="sns"):
    """ContactSns InlineFormSet の management_form（行ありテスト用、Phase F1 §11.6.7）。"""
    return {
        f"{prefix}-TOTAL_FORMS": str(total),
        f"{prefix}-INITIAL_FORMS": str(initial),
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": "1000",
    }


class PersonListViewTests(TestCase):
    """PersonListView の単体テスト。

    7 フィールド検索（primary_contact 経由）、status 3 チェックボックス、
    初回 active のみ、ページネーション、primary_contact NULL Person のリスト掲載
    を検証する。
    """

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(
            username="person_list_test_user", password="dummy", role=viewer_role
        )
        _grant_view_person(self.user)
        self.person_a = create_test_person()
        self.contact_a = Contact.objects.create(
            person=self.person_a,
            status=Contact.Status.PRIMARY,
            full_name="Alice Smith",
            organization="Acme Corp",
            department="Sales",
            title="Manager",
            email="alice@acme.example",
            personal_phone="03-1234-5678",
            address="Tokyo",
        )
        self.person_a.primary_contact = self.contact_a
        self.person_a.save(update_fields=["primary_contact", "updated_at"])

        self.client = Client()
        self.client.force_login(self.user)
        self.url = reverse("persons:person_list")

    def _make_active_with_primary(self, **contact_kwargs):
        """active な Person + primary Contact のセットを作るヘルパー。"""
        person = create_test_person()
        contact = Contact.objects.create(
            person=person, status=Contact.Status.PRIMARY, **contact_kwargs
        )
        person.primary_contact = contact
        person.save(update_fields=["primary_contact", "updated_at"])
        return person, contact

    def test_lang_column_exposes_raw_lang_sort_key(self):
        """言語列の <td> に lang 生値の data-sort-key が描画される。

        見出しクリックのその場並べ替え（app.js initTable）用の隠し値。
        表示は日本語ラベルのまま、比較用に primary_contact.lang の生値を出す。
        """
        # person_a の primary_contact.lang は既定 "ja"。
        html = self.client.get(self.url).content.decode()
        self.assertIn('data-col-key="lang" data-sort-key="ja"', html)

    def test_unconfirmed_low_mid_shows_confirm_badge(self):
        """primary_contact が未確認 low/mid CFC を持つ行に「要確認」バッジが出る。"""
        from contacts.models import ContactFieldConfidence

        ContactFieldConfidence.objects.create(
            contact=self.contact_a,
            field_name="organization",
            confidence=ContactFieldConfidence.Confidence.LOW,
        )
        html = self.client.get(self.url).content.decode()
        # テーブル氏名セル + モバイル app-list-card の 2 箇所に出る。
        self.assertEqual(html.count('aria-label="要確認"'), 2)

    def test_no_cfc_hides_confirm_badge(self):
        """CFC が無い行にはバッジが出ない（既定の person_a）。"""
        html = self.client.get(self.url).content.decode()
        self.assertNotIn("要確認", html)

    def test_default_shows_active_only(self):
        """初回（searched なし）→ active のみ、merged / archived は非表示。"""
        merged = create_test_person(status=Person.Status.MERGED)
        archived = create_test_person(status=Person.Status.ARCHIVED)

        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 200)
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(self.person_a.id, ids)
        self.assertNotIn(merged.id, ids)
        self.assertNotIn(archived.id, ids)
        self.assertEqual(resp.context["selected_statuses"], ["active"])
        self.assertFalse(resp.context["searched"])

    def test_status_filter_merged(self):
        """?status=merged&searched=1 → merged のみ表示。"""
        merged = create_test_person(status=Person.Status.MERGED)
        archived = create_test_person(status=Person.Status.ARCHIVED)

        resp = self.client.get(self.url, {"searched": "1", "status": "merged"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(merged.id, ids)
        self.assertNotIn(self.person_a.id, ids)
        self.assertNotIn(archived.id, ids)

    def test_status_filter_all_unchecked(self):
        """?searched=1 + status なし → 0 件。"""
        create_test_person(status=Person.Status.MERGED)
        resp = self.client.get(self.url, {"searched": "1"})
        self.assertEqual(list(resp.context["persons"]), [])
        self.assertEqual(resp.context["selected_statuses"], [])

    def test_search_name_through_primary_contact(self):
        """primary_contact.full_name で検索ヒット。"""
        p_other, _ = self._make_active_with_primary(full_name="Bob Other")

        resp = self.client.get(self.url, {"name": "Alice"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(self.person_a.id, ids)
        self.assertNotIn(p_other.id, ids)

    def test_search_tel_or_personal_phone_mobile_phone_personal_fax(self):
        """tel は primary_contact の personal_phone / mobile_phone / personal_fax の OR 一致。"""
        p_mobile_phone, _ = self._make_active_with_primary(
            full_name="MobOnly", mobile_phone="090-1111-2222"
        )
        p_personal_fax, _ = self._make_active_with_primary(
            full_name="FaxOnly", personal_fax="06-9999-8888"
        )

        resp = self.client.get(self.url, {"tel": "1234"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(self.person_a.id, ids)
        self.assertNotIn(p_mobile_phone.id, ids)
        self.assertNotIn(p_personal_fax.id, ids)

        resp = self.client.get(self.url, {"tel": "090-1111"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(p_mobile_phone.id, ids)
        self.assertNotIn(self.person_a.id, ids)

        resp = self.client.get(self.url, {"tel": "06-9999"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(p_personal_fax.id, ids)
        self.assertNotIn(self.person_a.id, ids)

    def test_search_and_name_organization(self):
        """name と organization の AND 検索。"""
        self._make_active_with_primary(
            full_name="Alice Tanaka", organization="Wonder Corp"
        )
        self._make_active_with_primary(
            full_name="Bob Smith", organization="Acme Industries"
        )
        p_both, _ = self._make_active_with_primary(
            full_name="Alice Brown", organization="Acme Group"
        )

        resp = self.client.get(self.url, {"name": "Alice", "organization": "Acme"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(self.person_a.id, ids)
        self.assertIn(p_both.id, ids)
        self.assertEqual(len(ids), 2)

    def test_freeword_search_single_keyword(self):
        """フリーワード検索（q）単一キーワードで氏名・会社・電話・住所等にヒットする。"""
        p_company, _ = self._make_active_with_primary(
            full_name="Taro Yamada", organization="UniqueTech"
        )
        p_tel, _ = self._make_active_with_primary(
            full_name="Jiro Sato", mobile_phone="080-9999-7777"
        )

        resp = self.client.get(self.url, {"q": "UniqueTech"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(p_company.id, ids)
        self.assertNotIn(p_tel.id, ids)

        resp = self.client.get(self.url, {"q": "9999"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(p_tel.id, ids)
        self.assertNotIn(p_company.id, ids)

    def test_freeword_search_multiple_keywords_and(self):
        """フリーワード検索（q）半角・全角スペース分割の複数キーワードで AND 検索になる。"""
        p1, _ = self._make_active_with_primary(
            full_name="Hanako Suzuki", organization="Global Corp", department="Sales"
        )
        p2, _ = self._make_active_with_primary(
            full_name="Hanako Tanaka", organization="Global Corp", department="Engineering"
        )

        # 半角・全角スペース交じり
        resp = self.client.get(self.url, {"q": "Hanako　Global  Sales"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(p1.id, ids)
        self.assertNotIn(p2.id, ids)

    def test_freeword_search_and_detail_search_combined(self):
        """フリーワード検索（q）と詳細検索（name等）の併用で AND 検索になる。"""
        p1, _ = self._make_active_with_primary(
            full_name="Ken Sato", organization="Next Innovation"
        )
        p2, _ = self._make_active_with_primary(
            full_name="Ken Kondo", organization="Next Innovation"
        )

        resp = self.client.get(self.url, {"q": "Next", "name": "Sato"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(p1.id, ids)
        self.assertNotIn(p2.id, ids)

    # ---- HIG 第6章：多段ソート（単一 sort パラメータ、例 ?sort=company,-title,name）----

    def test_single_key_sort_asc_and_desc(self):
        """?sort=company（昇順）/ ?sort=-company（降順）で会社順に並ぶ。"""
        p_c, _ = self._make_active_with_primary(full_name="C", organization="Cccorp")
        p_a, _ = self._make_active_with_primary(full_name="A", organization="Aaacorp")
        p_b, _ = self._make_active_with_primary(full_name="B", organization="Bbbcorp")

        resp = self.client.get(self.url, {"sort": "company"})
        ids = [p.id for p in resp.context["persons"]]
        # Aaacorp < Acme Corp(person_a) < Bbbcorp < Cccorp
        self.assertLess(ids.index(p_a.id), ids.index(p_b.id))
        self.assertLess(ids.index(p_b.id), ids.index(p_c.id))
        self.assertTrue(resp.context["sort_is_active"])
        self.assertEqual(resp.context["sort_rows"][0], {"key": "company", "dir": "asc"})

        resp = self.client.get(self.url, {"sort": "-company"})
        ids = [p.id for p in resp.context["persons"]]
        self.assertLess(ids.index(p_c.id), ids.index(p_b.id))
        self.assertLess(ids.index(p_b.id), ids.index(p_a.id))
        self.assertEqual(resp.context["sort_rows"][0], {"key": "company", "dir": "desc"})

    def test_multi_key_sort_priority(self):
        """?sort=company,-name で 会社昇順 → 同社内は氏名降順（多段・全件）。"""
        # 同じ会社 "Same" を持つ 2 人を氏名違いで作る。
        # 氏名ソートは phonetic_name（読み）順なので、-name 降順で Zoe→Amy になるよう読みを付ける。
        p_same_z, _ = self._make_active_with_primary(
            full_name="Zoe", organization="Same", phonetic_name="ゾエ"
        )
        p_same_a, _ = self._make_active_with_primary(
            full_name="Amy", organization="Same", phonetic_name="エイミー"
        )
        # 別会社（後ろに来る）
        p_other, _ = self._make_active_with_primary(
            full_name="Mike", organization="Zzcorp"
        )
        resp = self.client.get(self.url, {"sort": "company,-name"})
        ids = [p.id for p in resp.context["persons"]]
        # 会社 "Same" グループが "Zzcorp" より前、グループ内は氏名降順 Zoe→Amy
        self.assertLess(ids.index(p_same_z.id), ids.index(p_same_a.id))
        self.assertLess(ids.index(p_same_a.id), ids.index(p_other.id))
        # sort_rows が 2 段ぶん復元される
        self.assertEqual(resp.context["sort_rows"][0], {"key": "company", "dir": "asc"})
        self.assertEqual(resp.context["sort_rows"][1], {"key": "name", "dir": "desc"})

    def test_name_sort_uses_phonetic_name(self):
        """氏名ソート（?sort=name）は漢字コード順でなく phonetic_name（カタカナ読み）の五十音順。"""
        # 漢字コード順と読み順が一致しない 3 人を用意（読み: サトウ < スズキ < タナカ）。
        # 漢字順なら 佐(U+4F50) < 田(U+7530) < 鈴(U+9234) で sato→tanaka→suzuki になり、
        # 読み順（sato→suzuki→tanaka）と食い違うため、読みで並んでいることを区別できる。
        p_tanaka, _ = self._make_active_with_primary(
            full_name="田中", phonetic_name="タナカ"
        )
        p_suzuki, _ = self._make_active_with_primary(
            full_name="鈴木", phonetic_name="スズキ"
        )
        p_sato, _ = self._make_active_with_primary(
            full_name="佐藤", phonetic_name="サトウ"
        )

        resp = self.client.get(self.url, {"sort": "name"})
        ids = [p.id for p in resp.context["persons"]]
        # 読み昇順：サトウ → スズキ → タナカ
        self.assertLess(ids.index(p_sato.id), ids.index(p_suzuki.id))
        self.assertLess(ids.index(p_suzuki.id), ids.index(p_tanaka.id))

        resp = self.client.get(self.url, {"sort": "-name"})
        ids = [p.id for p in resp.context["persons"]]
        # 読み降順：タナカ → スズキ → サトウ
        self.assertLess(ids.index(p_tanaka.id), ids.index(p_suzuki.id))
        self.assertLess(ids.index(p_suzuki.id), ids.index(p_sato.id))

    def test_invalid_keys_ignored_in_multi(self):
        """許可リスト外キー（department/address）は無視され、有効キーだけ適用される。"""
        p_z, _ = self._make_active_with_primary(full_name="Z", organization="Zzcorp")
        p_a, _ = self._make_active_with_primary(full_name="A", organization="Aaacorp")
        resp = self.client.get(self.url, {"sort": "department,company,address"})
        ids = [p.id for p in resp.context["persons"]]
        # company 昇順だけが効く
        self.assertLess(ids.index(p_a.id), ids.index(p_z.id))
        self.assertTrue(resp.context["sort_is_active"])
        self.assertEqual(resp.context["sort_rows"][0], {"key": "company", "dir": "asc"})

    def test_all_invalid_or_empty_sort_keeps_default(self):
        """全キーが不正（or 空）なら sort 無効＝既定の並びを維持し、折りたたみは閉じ判定。"""
        resp = self.client.get(self.url, {"sort": "department,invalid_key"})
        self.assertFalse(resp.context["sort_is_active"])
        self.assertEqual(resp.context["sort_value"], "")
        # 全行が「指定なし」
        self.assertTrue(all(r["key"] == "" for r in resp.context["sort_rows"]))

        resp_empty = self.client.get(self.url, {"sort": ""})
        self.assertFalse(resp_empty.context["sort_is_active"])

    def test_no_sort_param_keeps_default_order(self):
        """sort 未指定なら search_persons の既定並びを維持し、折りたたみは閉じ判定。"""
        resp = self.client.get(self.url)
        self.assertFalse(resp.context["sort_is_active"])
        self.assertEqual(resp.context["sort_value"], "")

    def test_duplicate_key_first_wins(self):
        """同一キーの二重指定は先勝ち（?sort=-company,company → company 降順のみ）。"""
        resp = self.client.get(self.url, {"sort": "-company,company"})
        rows = resp.context["sort_rows"]
        self.assertEqual(rows[0], {"key": "company", "dir": "desc"})
        # 2 行目以降は未指定（重複が落ちている）
        self.assertEqual(rows[1]["key"], "")

    def test_collapse_open_state_reflects_sort(self):
        """ソート指定があれば折りたたみは開く（is-open）、無ければ閉じる。"""
        resp_sorted = self.client.get(self.url, {"sort": "company"})
        self.assertContains(resp_sorted, "js-person-sort-control is-open")
        resp_plain = self.client.get(self.url)
        self.assertNotContains(resp_plain, "js-person-sort-control is-open")

    def test_thead_uses_japanese_status_heading(self):
        """<thead> 見出しが「状態」になり、英字見出し status を出さない（HIG 原則4）。"""
        resp = self.client.get(self.url)
        self.assertContains(resp, "状態")
        self.assertNotContains(resp, ">status<")

    def test_header_sort_removed_and_sort_control_rendered(self):
        """列見出しクリックのソート（data-sort-key/方向アイコン script）は廃止され、
        検索フォーム内のソートコントロール＋列切替が描画される。"""
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        # 旧・列見出しクリックの URL 書き換え式ソート（__personSortHeaderInit）は消えている。
        # ※ data-sort-key は現在ページ内 DOM ソートの氏名 phonetic 比較用に正当に使うため、
        #    「存在しないこと」のチェック対象からは外す（旧式の判定指標は __personSortHeaderInit）。
        self.assertNotIn("__personSortHeaderInit", body)
        # フォーム内ソートコントロール（折りたたみ＋4列ドロップダウン＋方向トグル）
        self.assertIn("js-person-sort-control", body)
        self.assertIn('name="sort"', body)
        self.assertIn("app-radio-toggle", body)
        for label in ("指定なし", "氏名", "会社", "役職"):
            self.assertIn(label, body)
        # 列切替（data-col-key と persons 専用キー）は維持
        self.assertIn("data-col-key", body)
        self.assertIn("person_list_visible_columns", body)

    def test_column_toggle_script_runs_after_table(self):
        """列切替の処理が表より後に走る（再読込時もテーブルに表示状態が適用される）。

        部品はテーブルより上に置かれるため、処理は defer で読み込む共通の app.js が受け持つ。
        """
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        self.assertIn("js-column-toggle", body)
        self.assertRegex(body, r'js/app\.js\?v=[^"]+" defer')
        self.assertIn("person_list_visible_columns", body)

    def test_pagination_preserves_sort_query(self):
        """ソート状態でページ送りしても sort が失われない（_pagination.html）。"""
        for i in range(25):
            self._make_active_with_primary(
                full_name=f"pp-{i:02d}", organization=f"org{i:02d}"
            )
        resp = self.client.get(self.url, {"sort": "-company"})
        self.assertTrue(resp.context["is_paginated"])
        body = resp.content.decode("utf-8")
        # urlencode で - は %2D にエンコードされるため両表記を許容して確認
        self.assertTrue("sort=-company" in body or "sort=%2Dcompany" in body)

    def test_push_current_captures_sort_not_dir(self):
        """戻る復元用に push_current が sort を取り込み、廃止した dir は keys に無い（HIG 6.1）。"""
        resp = self.client.get(self.url, {"sort": "company,-title"})
        back = resp.context["back"]
        urls = " ".join(entry.get("url", "") for entry in back.back_stack)
        self.assertIn("sort=", urls)
        self.assertIn("company", urls)
        self.assertNotIn("dir=", urls)

    def test_pagination_21_records(self):
        """21 件以上で 2 ページに分かれる（paginate_by=20）。"""
        for i in range(20):
            self._make_active_with_primary(full_name=f"page-{i:02d}")

        resp = self.client.get(self.url)
        self.assertTrue(resp.context["is_paginated"])
        self.assertEqual(len(list(resp.context["persons"])), 20)

        resp2 = self.client.get(self.url, {"page": "2"})
        self.assertEqual(len(list(resp2.context["persons"])), 1)

    def test_per_page_param_changes_page_size(self):
        """per_page は 20/50/100 のみ許可。不正値・未指定は 20 へフォールバック。"""
        for i in range(25):
            self._make_active_with_primary(full_name=f"pp-size-{i:02d}")

        # 未指定: 既定 20（25件なので paginated）
        resp_default = self.client.get(self.url)
        self.assertEqual(resp_default.context["per_page"], 20)
        self.assertTrue(resp_default.context["is_paginated"])
        self.assertEqual(len(list(resp_default.context["persons"])), 20)

        # per_page=50: 1ページに収まる（setUp の 1 件 + 25 件 = 26 件）
        resp_50 = self.client.get(self.url, {"per_page": "50"})
        self.assertEqual(resp_50.context["per_page"], 50)
        self.assertFalse(resp_50.context["is_paginated"])
        self.assertEqual(len(list(resp_50.context["persons"])), 26)

        # per_page=100
        resp_100 = self.client.get(self.url, {"per_page": "100"})
        self.assertEqual(resp_100.context["per_page"], 100)

        # 不正値: 既定 20 へフォールバック
        for invalid in ("abc", "30", "-1", "200"):
            resp_inv = self.client.get(self.url, {"per_page": invalid})
            self.assertEqual(resp_inv.context["per_page"], 20)

    def test_pagination_no_duplicate_page_param(self):
        """2ページ目以降のリンクで page パラメータが重複しない（{% querystring %}）。"""
        for i in range(25):
            self._make_active_with_primary(full_name=f"dup-page-{i:02d}")

        resp = self.client.get(self.url, {"page": "2", "status": "active"})
        body = resp.content.decode("utf-8")
        # page=2&page= のような重複がないこと
        self.assertNotIn("page=2&amp;page=", body)
        self.assertNotIn("page=2&page=", body)
        # 前のページへのリンクが正しく生成されていること
        self.assertIn("page=1", body)

    def test_per_page_in_push_current(self):
        """戻る復元用に push_current が per_page を保持する。"""
        resp = self.client.get(self.url, {"per_page": "50"})
        back = resp.context["back"]
        urls = " ".join(entry.get("url", "") for entry in back.back_stack)
        self.assertIn("per_page=50", urls)

    def test_sort_control_renders_per_page_choices(self):
        """ソート折りたたみに表示件数セレクト（20/50/100）が描画され、見出しが「ソート・表示件数」になる。"""
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        self.assertIn("ソート・表示件数", body)
        self.assertIn('name="per_page"', body)
        self.assertIn('value="20"', body)
        self.assertIn('value="50"', body)
        self.assertIn('value="100"', body)

        # per_page=50 のときは折りたたみが初期状態で開く（is-open）
        resp_50 = self.client.get(self.url, {"per_page": "50"})
        body_50 = resp_50.content.decode("utf-8")
        self.assertIn("js-person-sort-control is-open", body_50)

    def test_orphan_person_in_list(self):
        """primary_contact NULL の active Person もリストに表示される。"""
        orphan = create_test_person()  # primary_contact=None, status=active
        resp = self.client.get(self.url)
        ids = [p.id for p in resp.context["persons"]]
        self.assertIn(orphan.id, ids)
        body = resp.content.decode()
        # 氏名欄は内部語を出さず (氏名なし) に畳む（HIG 原則4）
        self.assertIn("(氏名なし)", body)
        self.assertNotIn("(primary_contact 未設定)", body)

    # ---- v1.6 残UI改修：連絡先4列分割・住所列・ステータス業務語/トグル/折りたたみ・列見出しJSソート ----

    def test_contact_columns_split_into_four_and_address(self):
        """連絡先1列が メール/携帯電話/個人電話・FAX/会社電話・FAX の4列に分割され、住所列が増える。

        電話・FAX セルは両値あれば「TEL ◯◯／FAX ◯◯」併記、片方だけならそれだけ出す（item 8）。
        """
        self._make_active_with_primary(
            full_name="Carol Contact",
            email="carol@ex.example",
            mobile_phone="090-5555-6666",
            org_phone="0561-00-0000",
            org_fax="0561-11-1111",
            personal_phone="052-2222-3333",
            address="Aichi Toyota",
        )
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        # 見出し（業務語・分割後）
        for head in ("メール", "携帯電話", "個人電話・FAX", "会社電話・FAX", "住所"):
            self.assertIn(head, body)
        # 値（携帯・住所・会社電話/FAX 縦積み）
        self.assertIn("090-5555-6666", body)
        self.assertIn("Aichi Toyota", body)
        self.assertIn("TEL 0561-00-0000", body)
        self.assertIn("FAX 0561-11-1111", body)
        # 個人は phone のみ → TEL のみ（FAX 併記なし）
        self.assertIn("TEL 052-2222-3333", body)

    def test_status_filter_japanese_business_words_and_toggle(self):
        """ステータスフィルタが業務語（有効/マージ済み/アーカイブ）＋複数選択トグルで描画される。

        表示は業務語、送信値（internal）は active/merged/archived のまま（item 2/3）。
        """
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        for label in ("有効", "マージ済み", "アーカイブ"):
            self.assertIn(label, body)
        # 送信値は internal を維持
        for value in ('value="active"', 'value="merged"', 'value="archived"'):
            self.assertIn(value, body)
        # 複数選択トグル（checkbox を app-radio-toggle でトグル化、name は維持）
        self.assertIn("app-radio-toggle", body)
        self.assertIn('name="status"', body)

    def test_status_filter_collapsed_by_default(self):
        """ステータスフィルタは折りたたみ（app-collapsible）に入り、初期は閉（item 4）。"""
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        self.assertIn("app-person-filter-collapsible", body)
        # ステータス見出しの折りたたみは初期 aria-expanded=false（自動展開しない）
        self.assertIn("<span>ステータス</span>", body)
        self.assertIn('aria-expanded="false"', body)

    def test_search_card_width_scoped_to_persons(self):
        """検索カードに persons 専用の横幅スコープ class が付く（item 1・共有partを汚さない）。"""
        resp = self.client.get(self.url)
        self.assertContains(resp, "app-person-search")

    def test_column_toggle_lists_new_columns_with_off_defaults(self):
        """列切替メニューに新列が並び、増えた3列は data-default="0"（初期OFF）になる（item 9）。"""
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        for key in ("status", "email", "mobile_phone",
                    "personal_contact", "org_contact", "address"):
            self.assertIn('data-col-key="%s"' % key, body)
        # 増設3列は初期OFF
        for key in ("personal_contact", "org_contact", "address"):
            self.assertIn('data-col-key="%s" data-default="0"' % key, body)

    def test_page_sort_markers_present_and_not_url_rewrite(self):
        """列見出しの現在ページ内JSソート用マーカーが出る一方、旧URL書き換え方式の痕跡は無い（item 11）。"""
        resp = self.client.get(self.url)
        body = resp.content.decode("utf-8")
        # クライアント側DOMソートの目印
        self.assertIn("js-person-page-sort", body)
        self.assertIn("data-sort-col", body)
        # 旧 URL クエリ書き換え方式（サーバー側ソートへの入力）と取り違えていないこと。
        # ※ data-sort-key は現在ページ内 DOM ソートの氏名 phonetic 比較用に正当に使うため、
        #    取り違え検出の指標は __personSortHeaderInit（旧式 JS の初期化マーカー）の不在で判定する。
        self.assertNotIn("__personSortHeaderInit", body)


class PersonDetailViewTests(TestCase):
    """PersonDetailView の単体テスト（status による 4 分岐）。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(
            username="person_detail_test_user", password="dummy", role=viewer_role
        )
        _grant_view_person(self.user)
        _grant_add_contact(self.user)
        self.client = Client()
        self.client.force_login(self.user)

    def _url(self, person):
        return reverse("persons:person_detail", kwargs={"pk": person.pk})

    def _make_active_with_primary(self):
        person = create_test_person()
        contact = Contact.objects.create(
            person=person,
            status=Contact.Status.PRIMARY,
            full_name="A",
            created_by=self.user,
        )
        person.primary_contact = contact
        person.save(update_fields=["primary_contact", "updated_at"])
        return person, contact

    def test_active_person_address_shows_inline_confirm_and_edit_link(self):
        """人物詳細（active・contact_detail.html 流用）でも住所の確認OK＋要修正リンクが出る。"""
        from django.contrib.auth.models import Permission
        from contacts.models import ContactFieldConfidence

        self.user.user_permissions.add(
            Permission.objects.get(
                codename="change_contact", content_type__app_label="contacts"
            )
        )
        self.user = User.objects.get(pk=self.user.pk)
        self.client.force_login(self.user)

        person, contact = self._make_active_with_primary()
        contact.address = "愛知県豊田市西町1-2-3"
        contact.save()
        ContactFieldConfidence.objects.create(
            contact=contact,
            field_name="address",
            confidence=ContactFieldConfidence.Confidence.MID,
        )
        html = self.client.get(self._url(person)).content.decode()
        # 確認OK（インライン）＋要修正（primary_contact は status=primary → 主コンタクト修正へ fix 直行）。
        self.assertIn('name="contact-field-action-address"', html)
        self.assertIn(
            reverse("contacts:contact_update_primary", kwargs={"pk": contact.pk}),
            html,
        )
        self.assertIn("change_reason=fix", html)

    def test_active_person_renders_person_detail(self):
        """active + primary_contact あり → リダイレクトせず人物詳細を render。

        主役 Contact（primary_contact）の情報で person_detail_active.html をレンダリングし、
        タイトルは「パーソン詳細」。
        """
        person, contact = self._make_active_with_primary()
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "persons/person_detail_active.html")
        self.assertIn("deals", resp.context)
        self.assertIn("activities", resp.context)
        body = resp.content.decode()
        # タイトル（h1・タブ）が「パーソン詳細」、主コンタクトの氏名が出る。
        self.assertIn("パーソン詳細", body)
        self.assertIn(contact.full_name, body)

    def test_active_person_without_additional_roles_shows_empty_section(self):
        """v1.7：別肩書 0 件でも人物詳細では別肩書セクションを表示する。

        「別肩書を追加」「コンタクト一覧」導線を見出し横に常時残すため、0 件でも
        セクション見出し＋空状態メッセージを出す（追加導線の孤児化を防ぐ）。テーブル
        行（詳細ボタン）は出ない。"""
        person, _ = self._make_active_with_primary()
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        # 見出しと追加導線は 0 件でも出る。
        self.assertIn(">別肩書</h2>", body)
        self.assertIn("別肩書を追加", body)
        # 空状態メッセージが出て、テーブル行（詳細ボタン）は無い。
        self.assertIn("別肩書はまだありません", body)
        self.assertNotRegex(
            body,
            r'class="app-btn app-btn--outline-secondary app-btn--sm"[^>]*>\s*詳細\s*</a>',
        )

    def test_active_person_with_additional_roles_shows_section(self):
        """別肩書を持つ人物詳細では「別肩書」セクションに会社・部署・役職が出て、
        各行から該当コンタクト詳細へ飛べる（created_at 昇順）。氏名は別肩書行に出さない。"""
        person, primary = self._make_active_with_primary()
        role1 = Contact.objects.create(
            person=person,
            status=Contact.Status.ACTIVE,
            full_name="役職テスト氏名1",
            organization="別肩書カンパニーA",
            department="営業部",
            title="課長",
        )
        role2 = Contact.objects.create(
            person=person,
            status=Contact.Status.ACTIVE,
            full_name="役職テスト氏名2",
            organization="別肩書カンパニーB",
            department="技術部",
            title="主任",
        )
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        # 見出し「別肩書」（セクション h2）と会社・部署・役職が出る。
        self.assertIn(">別肩書</h2>", body)
        for value in ("別肩書カンパニーA", "営業部", "課長",
                      "別肩書カンパニーB", "技術部", "主任"):
            self.assertIn(value, body)
        # 各別肩書行は該当コンタクト詳細へのリンクを持つ。
        self.assertIn(
            reverse("contacts:contact_detail", kwargs={"pk": role1.id}), body
        )
        self.assertIn(
            reverse("contacts:contact_detail", kwargs={"pk": role2.id}), body
        )
        # 別肩書行に氏名は出さない（仕様）。
        self.assertNotIn("役職テスト氏名1", body)
        # created_at 昇順（role1 が role2 より前に出る）。
        self.assertLess(body.index("別肩書カンパニーA"), body.index("別肩書カンパニーB"))

    def test_additional_roles_table_detail_button_no_row_link(self):
        """v1.7：別肩書は表形式。行全体クリックは無く「詳細」ボタン経由のみ。

        thead は（操作｜状態｜会社｜部署｜役職｜メール｜携帯）。詳細ボタン
        （app-btn--outline-secondary）が該当コンタクト詳細へ。カード全体を包む
        <a class="app-list-card"> は無い。会社・部署・役職・メール・携帯が個別列に出て、
        氏名は出ない。内容自動調整（app-table--nowrap・状態列固定幅は無し）。
        """
        person, _ = self._make_active_with_primary()
        role = Contact.objects.create(
            person=person,
            status=Contact.Status.ACTIVE,
            full_name="別肩書氏名X",
            organization="サンプル商事",
            department="営業部",
            title="課長",
            email="role-x@example.com",
            mobile_phone="090-1111-2222",
        )
        resp = self.client.get(self._url(person))
        body = resp.content.decode()
        # テーブル化（app-table）され、行全体クリック <a class="app-list-card"> は無い。
        self.assertIn("app-table", body)
        self.assertNotRegex(body, r'<a[^>]*class="app-list-card"')
        # thead は（操作｜状態｜会社｜部署｜役職｜メール｜携帯）。
        for col in ("操作", "状態", "会社", "部署", "役職", "メール", "携帯"):
            self.assertIn(col, body)
        # 内容自動調整：当テーブルは素の app-table（nowrap なし）、状態列固定幅も無し。
        self.assertIn('<table class="app-table">', body)
        self.assertNotIn("width:48px", body)
        # 詳細ボタン（outline-secondary）が該当コンタクト詳細へ。
        self.assertRegex(
            body,
            r'class="app-btn app-btn--outline-secondary app-btn--sm"[^>]*>\s*詳細\s*</a>',
        )
        self.assertIn(
            reverse("contacts:contact_detail", kwargs={"pk": role.id}), body
        )
        # 会社・部署・役職・メール・携帯が個別列に出る。
        for value in ("サンプル商事", "営業部", "課長",
                      "role-x@example.com", "090-1111-2222"):
            self.assertIn(value, body)
        # 別肩書行に氏名は出さない。
        table_start = body.find('<h2 style="margin:0;">別肩書</h2>')
        table_end = body.find("</table>", table_start) if table_start != -1 else -1
        table_html = body[table_start:table_end] if table_start != -1 and table_end != -1 else body
        self.assertNotIn("別肩書氏名X", table_html)

    def test_role_buttons_moved_to_section_heading(self):
        """v1.7：別肩書を追加・コンタクト一覧ボタンはアクション帯から別肩書セクション
        見出し横へ移設。

        移設後はいずれも app-btn--sm（見出し横の小ボタン）。アクション帯の旧ボタン
        （--sm 無し：別肩書を追加＝primary／コンタクト一覧＝secondary）は出ない。
        コンタクト一覧の絞り込みクエリは維持。
        """
        person, _ = self._make_active_with_primary()
        Contact.objects.create(
            person=person,
            status=Contact.Status.ACTIVE,
            full_name="別肩書ロール",
            organization="別肩書社",
        )
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        # 別肩書を追加・コンタクト一覧は見出し横の小ボタン（--sm）として存在。
        self.assertIn(
            'app-btn--primary app-btn--sm">別肩書を追加</a>', body
        )
        self.assertIn(
            'app-btn--secondary app-btn--sm">コンタクト一覧</a>', body
        )
        # アクション帯の旧ボタン（--sm 無し）は無くなる。
        self.assertNotIn('app-btn--primary">別肩書を追加', body)
        self.assertNotIn('app-btn--secondary">コンタクト一覧', body)
        # 絞り込みクエリ（person 全 active = status=primary かつ active）は維持。
        self.assertIn("person=%s" % person.id, body)
        self.assertIn("status=primary", body)
        self.assertIn("status=active", body)

    SELF_LINK_LABEL = "このパーソンをログインアカウントに紐付ける"

    def test_active_person_band_shows_self_link_when_email_match_unlinked(self):
        """v1.7：パーソン詳細 band で email 一致 ∧ active ∧ 未紐付けのとき、
        黄（warning）の「このパーソンをログインアカウントに紐付ける」を出す。"""
        self.user.email = "selflink-person@example.com"
        self.user.save(update_fields=["email"])
        person = create_test_person()
        contact = Contact.objects.create(
            person=person,
            status=Contact.Status.PRIMARY,
            full_name="A",
            email="selflink-person@example.com",
        )
        person.primary_contact = contact
        person.save(update_fields=["primary_contact", "updated_at"])
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["can_self_link"])
        body = resp.content.decode()
        self.assertIn(self.SELF_LINK_LABEL, body)
        self.assertIn('app-btn--warning">' + self.SELF_LINK_LABEL, body)

    def test_active_person_band_hides_self_link_when_mismatch_or_linked(self):
        """email 不一致／既に紐付け済みのときは人物詳細 band に紐付けボタンを出さない。"""
        # (1) email 不一致（primary の email 空 → 一致しない）。
        self.user.email = "me@example.com"
        self.user.save(update_fields=["email"])
        person, _ = self._make_active_with_primary()
        resp = self.client.get(self._url(person))
        self.assertFalse(resp.context["can_self_link"])
        self.assertNotIn(self.SELF_LINK_LABEL, resp.content.decode())

        # (2) email 一致でも既に紐付け済み（linked_user あり）なら出さない。
        person2 = create_test_person()
        c2 = Contact.objects.create(
            person=person2,
            status=Contact.Status.PRIMARY,
            full_name="B",
            email="me@example.com",
        )
        person2.primary_contact = c2
        person2.save(update_fields=["primary_contact", "updated_at"])
        self.user.person = person2
        self.user.save(update_fields=["person"])
        resp2 = self.client.get(self._url(person2))
        self.assertFalse(resp2.context["can_self_link"])
        self.assertNotIn(self.SELF_LINK_LABEL, resp2.content.decode())

    def test_active_person_with_null_primary_renders_orphan_page(self):
        """active + primary_contact NULL → orphan テンプレート + Admin リンク + 内部語なし。"""
        person = create_test_person()
        Contact.objects.create(
            person=person,
            status=Contact.Status.ACTIVE,
            full_name="有効サブ太郎",
        )
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "persons/person_detail_orphan.html")
        self.assertNotIn("deals", resp.context)
        self.assertNotIn("activities", resp.context)
        body = resp.content.decode()
        self.assertIn("Django Admin で編集", body)
        self.assertIn("主連絡先未設定", body)
        self.assertIn("有効な連絡先一覧", body)
        self.assertNotIn("Person ID", body)
        self.assertNotIn("primary_contact", body)
        self.assertNotIn("active Contact", body)

    def test_merged_person_renders_merged_page(self):
        """merged → merged テンプレート + 統合先パーソン氏名リンク表示（内部語・生UUIDなし）。"""
        surviving = create_test_person()
        surviving_c = Contact.objects.create(
            person=surviving,
            status=Contact.Status.PRIMARY,
            full_name="統合先太郎",
        )
        surviving.primary_contact = surviving_c
        surviving.save(update_fields=["primary_contact", "updated_at"])
        merged = create_test_person(
            status=Person.Status.MERGED, merged_into=surviving
        )
        resp = self.client.get(self._url(merged))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "persons/person_detail_merged.html")
        self.assertNotIn("deals", resp.context)
        self.assertNotIn("activities", resp.context)
        body = resp.content.decode()
        self.assertIn("統合先のパーソン", body)
        self.assertIn("統合先太郎", body)
        self.assertIn(
            reverse("persons:person_detail", kwargs={"pk": surviving.id}), body
        )
        self.assertIn("過去の連絡先の履歴", body)
        self.assertNotIn("Person ID", body)
        self.assertNotIn("統合先 Person", body)
        self.assertNotIn("残存 active Contact", body)
        self.assertNotIn("inactive Contact", body)
        self.assertNotIn(f">{surviving.id}<", body)

    def test_archived_person_renders_archived_page(self):
        """archived → archived テンプレート使用（内部語なし）。"""
        archived = create_test_person(status=Person.Status.ARCHIVED)
        Contact.objects.create(
            person=archived,
            status=Contact.Status.ACTIVE,
            full_name="アーカイブ内有効",
        )
        resp = self.client.get(self._url(archived))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "persons/person_detail_archived.html")
        self.assertNotIn("deals", resp.context)
        self.assertNotIn("activities", resp.context)
        # status バッジは status_badge タグで日本語ラベル表示（HIG 原則4・英字値は出さない）
        body = resp.content.decode()
        self.assertIn("アーカイブ", body)
        self.assertIn("有効な連絡先", body)
        self.assertIn("過去の連絡先の履歴", body)
        self.assertNotIn(">archived<", body)
        self.assertNotIn("Person ID", body)
        self.assertNotIn("active Contact", body)
        self.assertNotIn("inactive Contact", body)

    def test_merged_person_shows_merge_logs(self):
        """merged Person はマージ履歴セクションを表示。"""
        surviving = create_test_person()
        merged = create_test_person(
            status=Person.Status.MERGED, merged_into=surviving
        )
        PersonMergeLog.objects.create(
            surviving_person=surviving,
            merged_person=merged,
            executed_at=timezone.now(),
            executed_by=self.user,
        )
        resp = self.client.get(self._url(merged))
        body = resp.content.decode()
        self.assertIn("マージ履歴", body)
        # デフォルト status は UNDOABLE → 「復元可能」バッジが出る
        self.assertIn("復元可能", body)

    def test_active_person_merge_logs_section_links_to_merge_log_detail(self):
        """active Person 詳細のマージログ欄が「詳細（準備中）」ではなくマージログ詳細へリンクすること。"""
        active_p, _ = self._make_active_with_primary()
        merged_p = create_test_person(
            status=Person.Status.MERGED, merged_into=active_p
        )
        log = PersonMergeLog.objects.create(
            surviving_person=active_p,
            merged_person=merged_p,
            executed_at=timezone.now(),
            executed_by=self.user,
        )
        resp = self.client.get(self._url(active_p))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        detail_url = reverse("duplicates:merge_log_detail", kwargs={"pk": log.pk})
        self.assertIn(detail_url, body)
        merge_log_section = body.split("<h3>マージログ</h3>", 1)[1].split(
            "<h3>", 1
        )[0]
        self.assertNotIn("詳細（準備中）", merge_log_section)
        self.assertIn(">詳細</a>", merge_log_section)

    def test_active_person_pending_duplicates_links_without_disabled_placeholder(self):
        """active Person 詳細の重複候補（pending）欄に「詳細（準備中）」が無く既存画面へリンクすること。"""
        import uuid

        from duplicates.models import DuplicateCandidate

        active_p, _ = self._make_active_with_primary()
        other_grouped = create_test_person(status=Person.Status.ACTIVE)
        other_ungrouped = create_test_person(status=Person.Status.ACTIVE)
        gid = uuid.uuid4()
        for other, grp in ((other_grouped, gid), (other_ungrouped, None)):
            pa, pb = (active_p, other) if active_p.id < other.id else (other, active_p)
            DuplicateCandidate.objects.create(
                person_a=pa,
                person_b=pb,
                group_id=grp,
                score=100,
                rank=DuplicateCandidate.Rank.EXACT_MATCH,
                review_status=DuplicateCandidate.ReviewStatus.PENDING,
            )

        resp = self.client.get(self._url(active_p))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("詳細（準備中）", body)
        pending_section = body.split("<h3>重複候補（未確認）</h3>", 1)[1].split(
            "<h3>", 1
        )[0]
        self.assertIn(
            reverse("duplicates:duplicate_group_detail", kwargs={"group_id": gid}),
            pending_section,
        )
        self.assertIn(reverse("duplicates:duplicate_group_list"), pending_section)
        self.assertIn(">詳細</a>", pending_section)

    def test_active_person_merge_info_shows_names_and_business_terms_without_uuids(self):
        """active Person 詳細のマージ関連情報欄に氏名と業務語が出て、UUID・内部値が出ないこと。"""
        import re
        import uuid
        from duplicates.models import DuplicateCandidate

        active_p, primary_c = self._make_active_with_primary()
        primary_c.full_name = "主役太郎"
        primary_c.save(update_fields=["full_name", "updated_at"])

        other_named = create_test_person(status=Person.Status.ACTIVE)
        other_c = Contact.objects.create(
            person=other_named, status=Contact.Status.PRIMARY, full_name="候補花子"
        )
        other_named.primary_contact = other_c
        other_named.save(update_fields=["primary_contact", "updated_at"])

        other_nameless = create_test_person(status=Person.Status.ACTIVE)
        gid = uuid.uuid4()
        for other in (other_named, other_nameless):
            pa, pb = (active_p, other) if active_p.id < other.id else (other, active_p)
            DuplicateCandidate.objects.create(
                person_a=pa,
                person_b=pb,
                group_id=gid,
                score=95,
                rank=DuplicateCandidate.Rank.EXACT_MATCH,
                review_status=DuplicateCandidate.ReviewStatus.PENDING,
            )

        merged_src = create_test_person(status=Person.Status.ACTIVE)
        merged_c = Contact.objects.create(
            person=merged_src, status=Contact.Status.PRIMARY, full_name="統合元次郎"
        )
        merged_c.person = active_p
        merged_c.previous_person = merged_src
        merged_c.previous_status = Contact.Status.PRIMARY
        merged_c.status = Contact.Status.INACTIVE
        merged_c.save()
        merged_src.mark_as_merged(active_p)
        PersonMergeLog.create(active_p, merged_src, self.user)

        resp = self.client.get(self._url(active_p))
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()

        self.assertIn("重複候補（未確認）", body)
        self.assertIn("過去の連絡先の履歴", body)
        self.assertNotIn("重複候補（pending）", body)
        self.assertNotIn("過去のコンタクト（inactive 履歴）", body)
        self.assertNotIn("inactive Contact なし", body)

        pending_section = body.split("<h3>重複候補（未確認）</h3>", 1)[1].split(
            "<h3>", 1
        )[0]
        pending_text = re.sub(r"<[^>]+>", "", pending_section)
        self.assertIn("主役太郎", pending_text)
        self.assertIn("候補花子", pending_text)
        self.assertIn("(氏名なし)", pending_text)
        self.assertIn("完全一致", pending_text)
        self.assertIn("スコア：95", pending_text)
        self.assertNotIn("rank=", pending_text)
        self.assertNotIn("pending", pending_text)
        self.assertNotIn(str(active_p.id), pending_text)
        self.assertNotIn(str(other_named.id), pending_text)
        self.assertNotIn(str(other_nameless.id), pending_text)

        merge_log_section = body.split("<h3>マージログ</h3>", 1)[1].split(
            "<h3>", 1
        )[0]
        merge_log_text = re.sub(r"<[^>]+>", "", merge_log_section)
        self.assertIn("統合元次郎 → 主役太郎", merge_log_text)
        self.assertIn("復元可能", merge_log_text)
        self.assertNotIn("status=", merge_log_text)
        self.assertNotIn("undoable", merge_log_text)
        self.assertNotIn(str(active_p.id), merge_log_text)
        self.assertNotIn(str(merged_src.id), merge_log_text)

    def test_merged_person_shows_inactive_contacts(self):
        """merged Person は過去の連絡先の履歴セクションを表示。"""
        surviving = create_test_person()
        merged = create_test_person(
            status=Person.Status.MERGED, merged_into=surviving
        )
        Contact.objects.create(
            person=merged,
            status=Contact.Status.INACTIVE,
            full_name="inactive-name",
        )
        resp = self.client.get(self._url(merged))
        body = resp.content.decode()
        self.assertIn("過去の連絡先の履歴", body)
        self.assertIn("inactive-name", body)


class PersonDetailOrphanSelfLinkButtonTests(TestCase):
    """person_detail_orphan「このユーザーで紐付ける」ボタン（self-link 専用）の表示条件が
    出口ガード（email_match＋person_active）に揃うことの検証。"""

    LABEL = "このユーザーで紐付ける"

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(
            username="orphan_selflink_user", password="dummy", email="me@example.com", role=viewer_role
        )
        _grant_view_person(self.user)
        self.client = Client()
        self.client.force_login(self.user)

    def _url(self, person):
        return reverse("persons:person_detail", kwargs={"pk": person.pk})

    def _orphan_with_primary_email(self, email):
        # orphan（primary_contact NULL → orphan テンプレート）だが status=primary の
        # Contact を持たせ、is_self_link_email_match の判定対象を作る。
        person = create_test_person()  # active, primary_contact NULL
        Contact.objects.create(
            person=person, status=Contact.Status.PRIMARY,
            full_name="孤児", email=email,
        )
        return person

    def test_orphan_button_shown_when_email_match(self):
        person = self._orphan_with_primary_email("me@example.com")
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "persons/person_detail_orphan.html")
        self.assertTrue(resp.context["email_match"])
        self.assertTrue(resp.context["person_active"])
        self.assertContains(resp, self.LABEL)

    def test_orphan_button_hidden_when_email_mismatch(self):
        person = self._orphan_with_primary_email("other@example.com")
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["email_match"])
        self.assertNotContains(resp, self.LABEL)

    def test_orphan_button_hidden_when_no_primary_contact(self):
        # 真の孤児（primary Contact なし）→ メール一致しようがなく非表示。
        person = create_test_person()
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["email_match"])
        self.assertNotContains(resp, self.LABEL)

    def test_orphan_linked_to_self_shows_unlink(self):
        person = self._orphan_with_primary_email("me@example.com")
        self.user.person = person
        self.user.save(update_fields=["person"])
        resp = self.client.get(self._url(person))
        self.assertEqual(resp.status_code, 200)
        # 本人紐付け済み → 解除導線。self-link ボタンは出ない。
        self.assertContains(resp, "紐付けを解除")
        self.assertNotContains(resp, self.LABEL)


# ======================================================================
# D-Form ステップ2：PersonAddAdditionalRoleView (9 番) のテスト
# ======================================================================


class PersonAddAdditionalRoleViewTests(TestCase):
    """PersonAddAdditionalRoleView（9 番、仕様書 §3.6 / §10.12 / §11.4.5）の単体テスト。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(
            username="add_role_test_user", password="dummy", role=viewer_role
        )
        _grant_add_contact(self.user)
        self.person = create_test_person()
        self.primary = Contact.objects.create(
            person=self.person,
            status=Contact.Status.PRIMARY,
            full_name="P-name",
            organization="P-co",
            # salutation_name を埋め is_manual=True とし、Contact.save() の自動補完を抑止する
            # （補完されると salutation_name の CFC が増えてカウントがずれるため）。
            salutation_name="テスト 様",
            salutation_name_is_manual=True,
        )
        self.person.primary_contact = self.primary
        self.person.save(update_fields=["primary_contact", "updated_at"])

        self.client = Client()
        self.client.force_login(self.user)

    def _url(self, person=None):
        return reverse(
            "persons:person_add_additional_role",
            kwargs={"pk": (person or self.person).pk},
        )

    def _base_post_data(self):
        from contacts.models import Contact as _Contact

        data = {f: "" for f in _Contact.UPDATABLE_FIELDS}
        # Phase F1 で 9 番も salutation_name 必須化。既定で有効値を入れておく
        # （空必須エラーを検証する test では明示的に空へ上書きする）。
        data["salutation_name"] = "別肩書 様"
        data.update(_empty_sns_management_form())
        return data

    # ---- GET ----

    def test_get_active_returns_200(self):
        """active Person → 200、context に form / person / back を含む。"""
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        self.assertIn("form", resp.context)
        self.assertEqual(resp.context["person"], self.person)
        self.assertIn("back", resp.context)

    def test_get_active_orphan_returns_200(self):
        """active かつ primary_contact NULL（orphan）→ 200。"""
        orphan = create_test_person()  # status=ACTIVE (default), primary_contact=None
        self.assertIsNone(orphan.primary_contact_id)
        resp = self.client.get(self._url(orphan))
        self.assertEqual(resp.status_code, 200)

    def test_get_archived_returns_404(self):
        self.person.status = Person.Status.ARCHIVED
        self.person.save(update_fields=["status", "updated_at"])
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 404)

    def test_get_merged_returns_404(self):
        self.person.status = Person.Status.MERGED
        self.person.save(update_fields=["status", "updated_at"])
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 404)

    def test_get_nonexistent_returns_404(self):
        import uuid as _uuid

        url = reverse(
            "persons:person_add_additional_role",
            kwargs={"pk": _uuid.uuid4()},
        )
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 404)

    def test_unauthenticated_redirects(self):
        """LoginRequiredMixin → 未ログインは login にリダイレクト（302）。"""
        c = Client()
        resp = c.get(self._url())
        self.assertEqual(resp.status_code, 302)

    # ---- POST ----

    def test_post_valid_creates_active_contact_and_redirects(self):
        """有効データ → 新規 active Contact 作成、Contact 詳細画面にリダイレクト。"""
        data = self._base_post_data()
        data["full_name"] = "別肩書 太郎"
        data["organization"] = "別会社"

        resp = self.client.post(self._url(), data=data)

        self.assertEqual(resp.status_code, 302)
        # full_name は §3.4 正規化で空白除去される（"別肩書 太郎" → "別肩書太郎"）
        new_contact = Contact.objects.filter(
            person=self.person, full_name="別肩書太郎"
        ).first()
        self.assertIsNotNone(new_contact)
        self.assertEqual(new_contact.status, Contact.Status.ACTIVE)
        self.assertEqual(new_contact.organization, "別会社")
        self.assertEqual(
            resp.url,
            reverse(
                "contacts:contact_detail", kwargs={"pk": new_contact.pk}
            ),
        )

    def test_post_does_not_create_field_confidence_records(self):
        """別肩書追加では ContactFieldConfidence は作成されない（仕様書 §10.12）。"""
        from contacts.models import ContactFieldConfidence

        cfc_before = ContactFieldConfidence.objects.count()
        data = self._base_post_data()
        data["full_name"] = "新規 CFC 不要"
        # salutation_name を埋めて Contact.save() の自動補完を回避する（補完されると
        # salutation_name の CFC が 1 件作られる）。Phase D で Form が必須化 + is_manual セット。
        data["salutation_name"] = "テスト 様"
        resp = self.client.post(self._url(), data=data)
        self.assertEqual(resp.status_code, 302)
        cfc_after = ContactFieldConfidence.objects.count()
        self.assertEqual(cfc_after, cfc_before)

    def test_post_primary_contact_of_person_unchanged(self):
        """別肩書追加で元の primary_contact は影響を受けない。"""
        data = self._base_post_data()
        data["full_name"] = "別肩書"
        self.client.post(self._url(), data=data)

        self.person.refresh_from_db()
        self.assertEqual(self.person.primary_contact_id, self.primary.pk)
        self.primary.refresh_from_db()
        self.assertEqual(self.primary.status, Contact.Status.PRIMARY)

    def test_post_invalid_redisplays_form(self):
        """max_length 違反データ → 200 でフォーム再表示、Contact 未作成。"""
        data = self._base_post_data()
        data["full_name"] = "x" * 300  # max_length=255 違反
        resp = self.client.post(self._url(), data=data)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("full_name", resp.context["form"].errors)
        self.assertFalse(
            Contact.objects.filter(full_name="x" * 300).exists()
        )

    def test_post_blank_salutation_invalid(self):
        """salutation_name 空 → 200 でフォーム再表示、Contact 未作成（Phase F1 必須化）。"""
        data = self._base_post_data()
        data["full_name"] = "宛名なし太郎"
        data["salutation_name"] = ""  # 必須化により空はエラー
        contact_count_before = Contact.objects.count()
        resp = self.client.post(self._url(), data=data)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("salutation_name", resp.context["form"].errors)
        self.assertEqual(Contact.objects.count(), contact_count_before)

    def test_post_to_archived_returns_404(self):
        """archived Person への POST も 404（dispatch ガードが POST にも効く）。"""
        self.person.status = Person.Status.ARCHIVED
        self.person.save(update_fields=["status", "updated_at"])
        data = self._base_post_data()
        data["full_name"] = "X"
        before = Contact.objects.count()
        resp = self.client.post(self._url(), data=data)
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(Contact.objects.count(), before)


class PersonTransferContactsToTests(TestCase):
    """Person.transfer_contacts_to() の単体テスト（D-4d-1 第 4 弾 §6-C）。

    merge_reason が list[str]（MultipleChoiceField 化）に変更されたことに伴い、
    元 primary の遷移先 status 判定が `== ADDITIONAL_ROLE` → `ADDITIONAL_ROLE in list`
    に変わった。本テスト群はその挙動を担保する。
    """

    def setUp(self):
        self.surviving = create_test_person()
        Contact.objects.create(
            person=self.surviving,
            status=Contact.Status.PRIMARY,
            full_name="surviving",
        )
        self.merged = create_test_person()
        self.merged_primary = Contact.objects.create(
            person=self.merged,
            status=Contact.Status.PRIMARY,
            full_name="merged",
        )

    def _run_transfer(self, merge_reason):
        with transaction.atomic():
            self.merged.transfer_contacts_to(self.surviving, merge_reason)
        self.merged_primary.refresh_from_db()

    def test_additional_role_only_sets_primary_active(self):
        """ADDITIONAL_ROLE 単独 → 元 primary は ACTIVE に遷移。"""
        self._run_transfer([DuplicateMergeReason.ADDITIONAL_ROLE.value])
        self.assertEqual(self.merged_primary.status, Contact.Status.ACTIVE)

    def test_non_additional_role_sets_primary_inactive(self):
        """ADDITIONAL_ROLE を含まない単独 → 元 primary は INACTIVE に遷移。"""
        self._run_transfer([DuplicateMergeReason.SAME_CARD.value])
        self.assertEqual(self.merged_primary.status, Contact.Status.INACTIVE)

    def test_additional_role_in_multiple_sets_primary_active(self):
        """複数値で ADDITIONAL_ROLE を含む → 元 primary は ACTIVE に遷移。"""
        self._run_transfer(
            [
                DuplicateMergeReason.TRANSFER.value,
                DuplicateMergeReason.ADDITIONAL_ROLE.value,
            ]
        )
        self.assertEqual(self.merged_primary.status, Contact.Status.ACTIVE)

    def test_multiple_without_additional_role_sets_primary_inactive(self):
        """複数値で ADDITIONAL_ROLE を含まない → 元 primary は INACTIVE に遷移。"""
        self._run_transfer(
            [
                DuplicateMergeReason.TRANSFER.value,
                DuplicateMergeReason.PROMOTION.value,
            ]
        )
        self.assertEqual(self.merged_primary.status, Contact.Status.INACTIVE)


@override_settings(DEBUG=True)
class PersonDetailDebugUidTests(TestCase):
    """DEBUG=True 時の Person UID コピペ表示（D-4d-1 第 6 弾 §2-1）。

    person_detail_orphan / merged / archived の 3 テンプレを覆う。active Person は
    ContactDetailView へ redirect されるため本クラスでは扱わない（contacts 側でカバー）。
    """

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(username="person_dbg", password="dummy", role=viewer_role)
        _grant_view_person(self.user)
        self.client = Client()
        self.client.force_login(self.user)

    def _url(self, person):
        return reverse("persons:person_detail", kwargs={"pk": person.pk})

    def test_orphan_template_shows_person_uid(self):
        person = create_test_person()  # primary_contact=NULL → orphan テンプレ
        resp = self.client.get(self._url(person))
        self.assertContains(resp, 'class="app-debug-uid"')
        self.assertContains(resp, "Person UID:")
        self.assertContains(resp, str(person.id))

    def test_merged_template_shows_person_uid(self):
        surviving = create_test_person()
        merged = create_test_person()
        merged.status = Person.Status.MERGED
        merged.merged_into = surviving
        merged.save(update_fields=["status", "merged_into", "updated_at"])
        resp = self.client.get(self._url(merged))
        self.assertContains(resp, 'class="app-debug-uid"')
        self.assertContains(resp, str(merged.id))

    def test_archived_template_shows_person_uid(self):
        archived = create_test_person()
        archived.status = Person.Status.ARCHIVED
        archived.save(update_fields=["status", "updated_at"])
        resp = self.client.get(self._url(archived))
        self.assertContains(resp, 'class="app-debug-uid"')
        self.assertContains(resp, str(archived.id))


class PersonDetailDebugUidOffTests(TestCase):
    """DEBUG=False 時に Person UID コピペ表示が出ないこと（orphan 1 シナリオで担保）。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(username="person_dbg_off", password="dummy", role=viewer_role)
        _grant_view_person(self.user)
        self.client = Client()
        self.client.force_login(self.user)

    @override_settings(DEBUG=False)
    def test_orphan_template_hides_person_uid(self):
        person = create_test_person()
        resp = self.client.get(
            reverse("persons:person_detail", kwargs={"pk": person.pk})
        )
        self.assertNotContains(resp, "Person UID:")
        self.assertNotContains(resp, "app-debug-uid")


# ======================================================================
# Phase F1：9 番別肩書追加の ContactSns 連携 + テンプレ D/D2/E 改修（§11.6.7 / §1.4）
# ======================================================================


class PersonAddAdditionalRoleSnsTests(TestCase):
    """9 番 PersonAddAdditionalRoleView の ContactSns 引き継ぎ（§11.6.7 / §1.8.2）。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(username="add_sns_user", password="x", role=viewer_role)
        _grant_add_contact(self.user)
        self.person = create_test_person()
        self.primary = Contact.objects.create(
            person=self.person,
            status=Contact.Status.PRIMARY,
            full_name="P",
            salutation_name="P 様",
            salutation_name_is_manual=True,
        )
        self.person.primary_contact = self.primary
        self.person.save(update_fields=["primary_contact", "updated_at"])
        ContactSns.objects.create(
            contact=self.primary, sns_type="twitter", sns_id="@p"
        )
        self.client = Client()
        self.client.force_login(self.user)

    def _url(self):
        return reverse(
            "persons:person_add_additional_role", kwargs={"pk": self.person.pk}
        )

    def test_get_prefills_primary_sns(self):
        """GET 時に primary の SNS が初期表示行として引き継がれる。"""
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        formset = resp.context["sns_formset"]
        self.assertEqual(formset.total_form_count(), 1)
        self.assertContains(resp, "@p")

    def test_post_creates_sns_on_new_contact(self):
        data = {f: "" for f in Contact.UPDATABLE_FIELDS}
        data["full_name"] = "別肩書"
        data["salutation_name"] = "別肩書 様"
        # 引き継いだ 1 行 + 追加 1 行を submit（id なし＝新規 Contact に作成）
        data.update(_sns_management_form(2, initial=0))
        data["sns-0-sns_type"] = "twitter"
        data["sns-0-sns_id"] = "@p"
        data["sns-1-sns_type"] = "github"
        data["sns-1-sns_id"] = "newgh"
        resp = self.client.post(self._url(), data=data)
        self.assertEqual(resp.status_code, 302)
        new_contact = Contact.objects.get(
            person=self.person, full_name="別肩書"
        )
        self.assertEqual(new_contact.sns_accounts.count(), 2)
        # primary 側は変更されない
        self.assertEqual(self.primary.sns_accounts.count(), 1)


class PersonAddAdditionalRoleRenderTests(TestCase):
    """9 番テンプレの D/D2/E 相当改修の回帰（§1.4 / §1.8.3）。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(username="add_render_user", password="x", role=viewer_role)
        _grant_add_contact(self.user)
        self.person = create_test_person()
        self.primary = Contact.objects.create(
            person=self.person, status=Contact.Status.PRIMARY, full_name="P"
        )
        self.person.primary_contact = self.primary
        self.person.save(update_fields=["primary_contact", "updated_at"])
        self.client = Client()
        self.client.force_login(self.user)

    def _url(self):
        return reverse(
            "persons:person_add_additional_role", kwargs={"pk": self.person.pk}
        )

    def test_renders_all_updatable_fields(self):
        """UPDATABLE_FIELDS 全 31 フィールドの input/select id が描画される。"""
        resp = self.client.get(self._url())
        self.assertEqual(resp.status_code, 200)
        for field_name in Contact.UPDATABLE_FIELDS:
            self.assertContains(resp, f'id="id_{field_name}"')

    def test_does_not_render_address_field(self):
        """address は UPDATABLE_FIELDS 外（Phase E）。フォームフィールドとして描画しない。"""
        resp = self.client.get(self._url())
        self.assertNotContains(resp, 'id="id_address"')

    def test_has_app_form_label_and_sns_container(self):
        resp = self.client.get(self._url())
        self.assertContains(resp, "app-form__label")
        self.assertContains(resp, "js-sns-formset-container")


class Phase7PersonViewAuthTests(TestCase):
    """Phase 7 段3-1：PersonListView / PersonDetailView の persons.view_person ガード
    （URL一覧表 rev20 No.7 / No.8 ★1）。owner 判定は持たない（v1.7+ 先送り）。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.viewer_role = viewer_role
        self.viewer = User.objects.create_user(username="pv_viewer", password="x", role=viewer_role)
        _grant_view_person(self.viewer)
        self.noperm = User.objects.create_user(username="pv_noperm", password="x", role=viewer_role)
        # 詳細が 200 を返す orphan Person（active + primary_contact NULL）
        self.person = create_test_person()

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_list_requires_view_person(self):
        url = reverse("persons:person_list")
        self.assertEqual(self._client(self.noperm).get(url).status_code, 403)
        self.assertEqual(self._client(self.viewer).get(url).status_code, 200)

    def test_detail_requires_view_person(self):
        url = reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        self.assertEqual(self._client(self.noperm).get(url).status_code, 403)
        # orphan Person 詳細は 200（active + primary_contact あり なら ContactDetail へ 302）
        self.assertEqual(self._client(self.viewer).get(url).status_code, 200)

    def test_list_anonymous_redirects(self):
        """未ログインは LoginRequiredMixin で 302（段1 の回帰確認）。"""
        self.assertEqual(Client().get(reverse("persons:person_list")).status_code, 302)

    def test_add_additional_role_requires_add_contact(self):
        """Phase 7 段3-2 No.9：別肩書追加は contacts.add_contact を要求する
        （実体は active Person 配下への Contact 作成）。"""
        url = reverse(
            "persons:person_add_additional_role", kwargs={"pk": self.person.pk}
        )
        # contacts.add_contact なし → 403
        self.assertEqual(self._client(self.noperm).get(url).status_code, 403)
        # contacts.add_contact あり → 200（active Person 配下のフォーム表示）
        adder = User.objects.create_user(username="pv_adder", password="x", role=self.viewer_role)
        _grant_add_contact(adder)
        self.assertEqual(self._client(adder).get(url).status_code, 200)


class PersonTagUIReadonlyTests(TestCase):
    """merged / archived 人物詳細画面のタグUI表示専用化のテスト。"""

    def setUp(self):
        from django.contrib.auth.models import Permission
        from tags.models import Tag, TagAssignment, TagCategory

        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(username="tag_ui_user", password="x", role=viewer_role)
        self.user.user_permissions.add(
            Permission.objects.get(codename="view_person"),
            Permission.objects.get(codename="assign_tag"),
        )
        self.client = Client()
        self.client.force_login(self.user)

        self.category = TagCategory.objects.create(name="業種")
        self.tag = Tag.objects.create(
            name="IT", category=self.category, created_by=self.user
        )

        # orphan Person (active + primary_contact NULL)
        self.orphan_person = create_test_person()
        TagAssignment.objects.create(
            tag=self.tag, person=self.orphan_person, assigned_by=self.user
        )

        # merged Person
        self.surviving_person = create_test_person()
        self.merged_person = create_test_person(
            status=Person.Status.MERGED, merged_into=self.surviving_person
        )
        TagAssignment.objects.create(
            tag=self.tag, person=self.merged_person, assigned_by=self.user
        )

        # archived Person
        self.archived_person = create_test_person(status=Person.Status.ARCHIVED)
        TagAssignment.objects.create(
            tag=self.tag, person=self.archived_person, assigned_by=self.user
        )

    def test_merged_person_tag_ui_is_readonly(self):
        """merged Person の詳細画面では、タグチップ（閲覧・リンク付き）は表示されるが、編集ボタン・編集フォームは非表示。"""
        url = reverse("persons:person_detail", kwargs={"pk": self.merged_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        body = resp.content.decode("utf-8")
        self.assertIn("IT", body)                                  # タグ名は表示される
        self.assertIn(reverse("tags:tag_detail", kwargs={"pk": self.tag.pk}), body) # tag_detail へのリンクが含まれる
        self.assertIn("app-btn--outline-secondary", body)          # ボタン形状クラスが含まれる
        self.assertNotIn("js-person-tag-edit-toggle", body)        # 編集ボタン（鉛筆）は非表示
        self.assertNotIn("js-person-tag-edit-mode", body)          # 編集モード枠は非表示
        self.assertNotIn("js-person-tag-checkbox", body)           # チェックボックスは非表示

    def test_archived_person_tag_ui_is_readonly(self):
        """archived Person の詳細画面では、タグチップ（閲覧・リンク付き）は表示されるが、編集ボタン・編集フォームは非表示。"""
        url = reverse("persons:person_detail", kwargs={"pk": self.archived_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        body = resp.content.decode("utf-8")
        self.assertIn("IT", body)                                  # タグ名は表示される
        self.assertIn(reverse("tags:tag_detail", kwargs={"pk": self.tag.pk}), body) # tag_detail へのリンクが含まれる
        self.assertIn("app-btn--outline-secondary", body)          # ボタン形状クラスが含まれる
        self.assertNotIn("js-person-tag-edit-toggle", body)        # 編集ボタン（鉛筆）は非表示
        self.assertNotIn("js-person-tag-edit-mode", body)          # 編集モード枠は非表示
        self.assertNotIn("js-person-tag-checkbox", body)           # チェックボックスは非表示

    def test_orphan_person_tag_ui_is_editable(self):
        """orphan (active) Person の詳細画面では、編集ボタン・編集フォームが表示される。"""
        url = reverse("persons:person_detail", kwargs={"pk": self.orphan_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        body = resp.content.decode("utf-8")
        self.assertIn("IT", body)                                  # タグ名が表示される
        self.assertIn(reverse("tags:tag_detail", kwargs={"pk": self.tag.pk}), body) # tag_detail へのリンクが含まれる
        self.assertIn("js-person-tag-edit-toggle", body)           # 編集ボタン（鉛筆）が表示される
        self.assertIn("js-person-tag-edit-mode", body)             # 編集モード枠が表示される
        self.assertIn("js-person-tag-checkbox", body)              # チェックボックスが表示される

    def test_active_person_with_primary_tag_ui_is_editable(self):
        """active かつ primary_contact ありの Person 詳細画面（person_detail_active.html）でも、編集ボタン・編集フォームが表示される。"""
        from contacts.models import Contact
        from tags.models import TagAssignment
        active_person = create_test_person()
        contact = Contact.objects.create(
            person=active_person, full_name="アクティブ太郎", status=Contact.Status.PRIMARY
        )
        active_person.primary_contact = contact
        active_person.save()

        TagAssignment.objects.create(
            tag=self.tag, person=active_person, assigned_by=self.user
        )

        url = reverse("persons:person_detail", kwargs={"pk": active_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "persons/person_detail_active.html")

        body = resp.content.decode("utf-8")
        self.assertIn("IT", body)                                  # タグ名が表示される
        self.assertIn(reverse("tags:tag_detail", kwargs={"pk": self.tag.pk}), body) # tag_detail へのリンクが含まれる
        self.assertIn("js-person-tag-edit-toggle", body)           # 編集ボタン（鉛筆）が表示される
        self.assertIn("js-person-tag-edit-mode", body)             # 編集モード枠が表示される
        self.assertIn("js-person-tag-checkbox", body)              # チェックボックスが表示される
        self.assertIn(f'data-person-id="{active_person.id}"', body) # person.id が正しく解決されている


class PersonMailingListMembershipUITests(TestCase):
    """パーソン詳細画面での所属配信リスト表示 UI の単体テスト。"""

    def setUp(self):
        from django.contrib.auth.models import Permission
        from mailings.models import MailingList, MailingListMember

        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.viewer_role = viewer_role
        self.user = get_user_model().objects.create_user(
            username="ml_viewer", password="password", role=viewer_role
        )
        _grant_view_person(self.user)
        view_ml_perm = Permission.objects.get(codename="view_mailinglist")
        self.user.user_permissions.add(view_ml_perm)
        self.client.login(username="ml_viewer", password="password")

        # Person 状態各種
        self.orphan_person = create_test_person(status=Person.Status.ACTIVE)
        self.merged_person = create_test_person(status=Person.Status.MERGED)
        self.archived_person = create_test_person(status=Person.Status.ARCHIVED)

        from contacts.models import Contact
        self.active_person = create_test_person(status=Person.Status.ACTIVE)
        self.contact = Contact.objects.create(
            person=self.active_person, full_name="アクティブ花子", status=Contact.Status.PRIMARY
        )
        self.active_person.primary_contact = self.contact
        self.active_person.save()

        # リストを作成
        self.normal_list = MailingList.objects.create(name="一般配信リスト", created_by=self.user)
        self.frozen_list = MailingList.objects.create(
            name="凍結リスト", created_by=self.user, members_frozen_at=timezone.now()
        )
        self.archived_list = MailingList.objects.create(
            name="アーカイブ済みリスト", created_by=self.user, is_archived=True
        )

        MailingListMember.objects.create(mailing_list=self.normal_list, person=self.orphan_person, added_by=self.user)
        MailingListMember.objects.create(mailing_list=self.frozen_list, person=self.orphan_person, added_by=self.user)
        MailingListMember.objects.create(mailing_list=self.archived_list, person=self.orphan_person, added_by=self.user)

        MailingListMember.objects.create(mailing_list=self.normal_list, person=self.active_person, added_by=self.user)
        MailingListMember.objects.create(mailing_list=self.normal_list, person=self.merged_person, added_by=self.user)
        MailingListMember.objects.create(mailing_list=self.normal_list, person=self.archived_person, added_by=self.user)

    def test_mailing_list_membership_rendered_in_all_person_detail_pages(self):
        """orphan / merged / archived / active 各画面で所属配信リストが正しく表示されること。"""
        for person in [self.orphan_person, self.merged_person, self.archived_person, self.active_person]:
            url = reverse("persons:person_detail", kwargs={"pk": person.pk})
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            body = resp.content.decode("utf-8")
            self.assertIn("所属配信リスト", body)
            self.assertIn("一般配信リスト", body)

    def test_frozen_and_archived_mailing_lists_display_indicators(self):
        """凍結済みリストに 🔒 アイコン（bi-lock-fill）、アーカイブ済みリストにバッジが表示されること。"""
        url = reverse("persons:person_detail", kwargs={"pk": self.orphan_person.pk})
        resp = self.client.get(url)
        body = resp.content.decode("utf-8")

        self.assertIn("凍結リスト", body)
        self.assertIn("bi-lock-fill", body)  # 🔒 アイコン

        self.assertIn("アーカイブ済みリスト", body)  # アーカイブ済みリストも表示される
        self.assertIn("アーカイブ", body)           # アーカイブバッジ

    def test_empty_mailing_list_memberships(self):
        """所属している配信リストが 0 件の場合、空メッセージが表示されること。"""
        empty_person = create_test_person(status=Person.Status.ACTIVE)
        url = reverse("persons:person_detail", kwargs={"pk": empty_person.pk})
        resp = self.client.get(url)
        body = resp.content.decode("utf-8")

        self.assertIn("所属配信リスト", body)
        self.assertIn("所属している配信リストはありません", body)

    def test_view_mailinglist_permission_guarded(self):
        """mailings.view_mailinglist 権限がないユーザーには所属配信リストセクション自体が表示されないこと。"""
        no_perm_user = get_user_model().objects.create_user(
            username="noperm_ml", password="password", role=self.viewer_role
        )
        _grant_view_person(no_perm_user)
        self.client.login(username="noperm_ml", password="password")

        url = reverse("persons:person_detail", kwargs={"pk": self.orphan_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")

        self.assertNotIn("js-person-mailing-list-section", body)
        self.assertNotIn("所属配信リスト", body)

    def test_pending_duplicates_badge_rendered_as_clickable_link(self):
        """pending_duplicates がある場合、マージ候補バッジがリンクボタンとしてレンダリングされる。"""
        import uuid
        from django.contrib.auth.models import Permission
        from duplicates.models import DuplicateCandidate

        self.user.user_permissions.add(
            Permission.objects.get(codename="merge_person", content_type__app_label="persons")
        )

        person_b = create_test_person(status=Person.Status.ACTIVE)
        group_id = uuid.uuid4()
        DuplicateCandidate.objects.create(
            person_a=self.active_person,
            person_b=person_b,
            score=90,
            rank=DuplicateCandidate.Rank.POSSIBLE_HIGH,
            review_status=DuplicateCandidate.ReviewStatus.PENDING,
            group_id=group_id,
        )

        url = reverse("persons:person_detail", kwargs={"pk": self.active_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        body = resp.content.decode("utf-8")
        self.assertIn("マージ候補 1 件", body)
        self.assertNotIn("マージ画面へ", body)                      # プレースホルダボタンは除去済み
        expected_url = reverse("duplicates:duplicate_group_detail", kwargs={"group_id": group_id})
        self.assertIn(expected_url, body)
        self.assertIn("app-btn--outline-secondary", body)

    def test_pending_duplicates_badge_not_rendered_when_empty(self):
        """pending_duplicates がない場合、マージ候補バッジが表示されない。"""
        url = reverse("persons:person_detail", kwargs={"pk": self.active_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        body = resp.content.decode("utf-8")
        self.assertNotIn("マージ候補", body)


class PersonListSortTests(TestCase):
    """Person 一覧の多段ソート（HIG v1.6.3 §6.2）およびヨミカナ列表示のテスト。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = get_user_model().objects.create_user(
            username="person_sort_tester", password="password", role=viewer_role
        )
        _grant_view_person(self.user)
        self.client.login(username="person_sort_tester", password="password")

    def test_parse_person_sort_all_12_keys(self):
        from persons.views import (
            PERSON_LIST_SORT_FIELD_MAP,
            _parse_person_sort,
        )

        expected_keys = {
            "name",
            "phonetic_name",
            "status",
            "company",
            "title",
            "email",
            "mobile_phone",
            "personal_contact",
            "org_contact",
            "address",
            "lang",
            "updated_at",
        }
        self.assertEqual(set(PERSON_LIST_SORT_FIELD_MAP.keys()), expected_keys)

        # 全キーが昇順・降順で正しくパースできること
        for k in expected_keys:
            self.assertEqual(_parse_person_sort({"sort": k}), [(k, "asc")])
            self.assertEqual(_parse_person_sort({"sort": f"-{k}"}), [(k, "desc")])

    def test_parse_person_sort_filters_invalid_and_limits(self):
        from persons.views import _parse_person_sort

        # 不正キー無視、重複除外、最大3段
        params = {"sort": "status,invalid_key,-company,status,updated_at,lang"}
        tokens = _parse_person_sort(params)
        self.assertEqual(
            tokens,
            [("status", "asc"), ("company", "desc"), ("updated_at", "asc")],
        )

    def test_apply_person_list_sort(self):
        from persons.views import _apply_person_list_sort

        qs = Person.objects.all()
        # 空パラメータ
        self.assertEqual(_apply_person_list_sort(qs, {}), qs)

        # ソート適用
        sorted_qs = _apply_person_list_sort(qs, {"sort": "status,-phonetic_name"})
        self.assertEqual(
            sorted_qs.query.order_by,
            ("status", "-primary_contact__phonetic_name", "primary_contact__full_name", "pk"),
        )

    def test_person_list_html_renders_phonetic_name_column_and_sort_options(self):
        url = reverse("persons:person_list")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")

        # ヨミカナ列ヘッダ
        self.assertIn('data-col-key="phonetic_name"', body)
        self.assertIn("ヨミカナ", body)

        # 列トグル
        self.assertIn('data-col-key="phonetic_name" data-default="0"', body)

        # ソートコントロールの選択肢
        self.assertIn('value="phonetic_name"', body)
        self.assertIn('value="mobile_phone"', body)
        self.assertIn('value="personal_contact"', body)
        self.assertIn('value="org_contact"', body)
        self.assertIn('value="updated_at"', body)


class PersonDetailActionButtonsTests(TestCase):
    """パーソン詳細画面の「新規案件」「活動記録」ボタンの表示・HIG是正および関連案件・活動履歴セクションを検証。"""

    def setUp(self):
        from activities.models import Activity, ActivityPerson, ActivityType
        from deals.models import Deal, DealPerson, PersonRole
        from django.utils import timezone

        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = get_user_model().objects.create_user(
            username="person_btn_tester", password="password", role=viewer_role
        )
        _grant_view_person(self.user)
        from django.contrib.auth.models import Permission
        self.user.user_permissions.add(
            Permission.objects.get(codename="add_deal", content_type__app_label="deals"),
            Permission.objects.get(codename="view_deal", content_type__app_label="deals"),
            Permission.objects.get(codename="add_activity", content_type__app_label="activities"),
            Permission.objects.get(codename="view_activity", content_type__app_label="activities"),
            Permission.objects.get(codename="change_contact", content_type__app_label="contacts"),
            Permission.objects.get(codename="view_contact", content_type__app_label="contacts"),
            Permission.objects.get(codename="change_person", content_type__app_label="persons"),
            Permission.objects.get(codename="merge_person", content_type__app_label="persons"),
        )
        self.client.login(username="person_btn_tester", password="password")

        self.person = create_test_person(status=Person.Status.ACTIVE)
        self.contact = Contact.objects.create(
            person=self.person,
            last_name="佐藤",
            first_name="花子",
            status=Contact.Status.ACTIVE,
            created_by=self.user,
        )
        self.person.primary_contact = self.contact
        self.person.save(update_fields=["primary_contact"])

        # 関連案件
        self.deal1 = create_test_deal(
            name="花子主担当案件",
            owner=self.user,
        )
        DealPerson.objects.create(
            deal=self.deal1,
            person=self.person,
            role=PersonRole.CONTACT_WINDOW,
            is_primary=True,
        )
        self.deal2 = create_test_deal(
            name="花子関係者案件",
            owner=self.user,
        )
        DealPerson.objects.create(
            deal=self.deal2,
            person=self.person,
            role=PersonRole.DECISION_MAKER,
        )

        # 関連活動
        self.activity = create_test_activity(
            deal=self.deal1,
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            user=self.user,
            memo="花子様訪問商談",
        )
        ActivityPerson.objects.create(
            activity=self.activity,
            person=self.person,
            role=PersonRole.ATTENDEE,
        )

    def test_person_detail_sections_and_action_buttons(self):
        """person_detail の HTML 内で上部ボタンが撤去され、関連案件・活動履歴セクションに見出しと app-btn--primary ボタンおよびレコードが表示されること。"""
        import re

        url = reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # 1. コンテキストに deals および activities が含まれていること
        self.assertIn("deals", resp.context)
        self.assertIn("activities", resp.context)
        deals_list = list(resp.context["deals"])
        self.assertIn(self.deal1, deals_list)
        self.assertIn(self.deal2, deals_list)
        activities_list = list(resp.context["activities"])
        self.assertIn(self.activity, activities_list)

        # 2. テーブル内に各案件・活動名・主担当が表示されていること
        self.assertIn("花子主担当案件", html)
        self.assertIn("花子関係者案件", html)
        self.assertIn("佐藤 花子", html)
        self.assertIn("花子様訪問商談", html)

        # 3. 画面上部のアクション帯に新規案件・活動記録ボタンが存在しないこと
        top_action_area_match = re.search(
            r'<div style="max-width:1100px; display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-top:var\(--app-space-sm\);">(.*?)</div>\s*<div style="display:grid;',
            html,
            re.DOTALL,
        )
        if top_action_area_match:
            top_action_html = top_action_area_match.group(1)
            self.assertNotIn("新規案件", top_action_html)
            self.assertNotIn("新規活動報告", top_action_html)

        # 4. 「関連案件」「活動報告」セクション見出しが存在すること
        self.assertIn("関連案件（2件）", html)
        self.assertIn("活動報告（1件）", html)

        # 5. 各セクション見出し横に app-btn--primary の新規案件・新規活動報告ボタン（「＋」なし）が存在すること
        deal_create_base = reverse("deals:deal_create")
        pattern_deal = rf'href="({re.escape(deal_create_base)}\?person={self.person.pk}&amp;back_stack=[^"]+|{re.escape(deal_create_base)}\?person={self.person.pk}&back_stack=[^"]+)"\s+class="app-btn app-btn--primary app-btn--sm">\s*新規案件\s*</a>'
        self.assertRegex(html, pattern_deal)

        act_create_base = reverse("activities:activity_create")
        pattern_act = rf'href="({re.escape(act_create_base)}\?person={self.person.pk}&amp;back_stack=[^"]+|{re.escape(act_create_base)}\?person={self.person.pk}&back_stack=[^"]+)"\s+class="app-btn app-btn--primary app-btn--sm">\s*新規活動報告\s*</a>'
        self.assertRegex(html, pattern_act)

    def test_person_detail_merge_button_and_edit_icon_layout(self):
        """マージ候補ボタンがタイトル下部に黄色ボタンで配置され、編集アイコンが氏名直横に配置されること。"""
        import re
        from duplicates.models import DuplicateCandidate

        # マージ候補を作成
        other_person = create_test_person(status=Person.Status.ACTIVE)
        DuplicateCandidate.objects.create(
            person_a=self.person,
            person_b=other_person,
            score=90,
            rank="A",
        )

        url = reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        # 1. タイトル下部に黄色ボタン（app-btn--warning app-btn--sm）でマージ候補ボタンが存在すること
        self.assertRegex(html, r'<a\s+href="[^"]*duplicates[^"]*"\s+class="app-btn app-btn--warning app-btn--sm"[^>]*>\s*マージ候補 1 件\s*</a>')

        # マージ候補ボタンと戻るボタングループが同一フレックス行（justify-content:space-between; align-items:center;）に配置されていること
        self.assertIn("display:flex; justify-content:space-between; align-items:center;", html)

        # back_stack がある場合に戻るボタンが表示され、同一行内に配置されること
        from back_navigator.back_navigator import BackNavigator
        back_nav = BackNavigator(resp.wsgi_request)
        encoded_stack = back_nav._calc_encode_stack([{"title": "一覧", "url": "/persons/"}])
        resp_with_back = self.client.get(f"{url}?back_stack={encoded_stack}")
        html_with_back = resp_with_back.content.decode("utf-8")
        self.assertIn(">戻る</a>", html_with_back)

        # 2. 氏名表示セル（.app-detail-value）内の検証
        name_cell_match = re.search(r'<div class="app-detail-label">氏名</div>\s*<div class="app-detail-value"[^>]*>(.*?)</div>\s*</div>', html, re.DOTALL)
        self.assertIsNotNone(name_cell_match)
        name_cell_html = name_cell_match.group(1)

        # 氏名セル内にはマージ候補ボタンが存在しないこと
        self.assertNotIn("マージ候補", name_cell_html)

        # 氏名セル内にインフォアイコン（app-help-icon または bi-info-circle）が存在しないこと（完全撤去）
        self.assertNotIn("app-help-icon", name_cell_html)
        self.assertNotIn("bi-info-circle", name_cell_html)

        # 氏名セルの右端エリア（margin-left:auto）には鉛筆アイコンがなく、アーカイブアイコンのみ存在すること
        right_end_match = re.search(r'<span style="margin-left:auto;[^"]*">(.*?)</span>', name_cell_html, re.DOTALL)
        self.assertIsNotNone(right_end_match)
        right_end_html = right_end_match.group(1)
        self.assertNotIn("bi-pencil-fill", right_end_html)
        self.assertIn("bi-archive-fill", right_end_html)

        # 氏名セル全体としては鉛筆アイコンが存在すること
        self.assertIn("bi-pencil-fill", name_cell_html)

    def test_person_detail_sections_empty(self):
        """紐づく案件・活動がない場合、0件表示と空メッセージが表示されること。"""
        empty_person = create_test_person(status=Person.Status.ACTIVE)
        contact = Contact.objects.create(
            person=empty_person,
            last_name="山田",
            first_name="太郎",
            status=Contact.Status.ACTIVE,
        )
        empty_person.primary_contact = contact
        empty_person.save(update_fields=["primary_contact"])

        url = reverse("persons:person_detail", kwargs={"pk": empty_person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertIn("関連案件（0件）", html)
        self.assertIn("紐づく案件はありません。", html)
        self.assertIn("活動報告（0件）", html)
        self.assertIn("紐づく活動報告はありません。", html)

    def test_person_detail_deals_distinct_when_multiple_deal_person_rows_and_shows_primary_partner(self):
        """同一人物にマージ由来を含む2行の DealPerson があっても関連案件が重複せず、主担当列は is_primary=True の人を表示すること。"""
        from deals.models import Deal, DealPerson, PersonRole

        merged_old = create_test_person(status=Person.Status.MERGED, merged_into=self.person)
        other_primary = create_test_person(status=Person.Status.ACTIVE)
        other_contact = Contact.objects.create(
            person=other_primary,
            last_name="別社",
            first_name="主担当",
            status=Contact.Status.PRIMARY,
        )
        other_primary.primary_contact = other_contact
        other_primary.save(update_fields=["primary_contact"])

        dup_deal = create_test_deal(name="2行並存重複防止案件", owner=self.user)
        DealPerson.objects.create(
            deal=dup_deal,
            person=self.person,
            role=PersonRole.ATTENDEE,
            is_primary=False,
        )
        DealPerson.objects.create(
            deal=dup_deal,
            person=self.person,
            previous_person=merged_old,
            role=PersonRole.TECHNICAL,
            is_primary=False,
        )
        DealPerson.objects.create(
            deal=dup_deal,
            person=other_primary,
            role=PersonRole.DECISION_MAKER,
            is_primary=True,
        )

        url = reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        deals_list = list(resp.context["deals"])
        self.assertEqual(deals_list.count(dup_deal), 1)
        self.assertContains(resp, "別社 主担当")


class ViewerActionButtonsGuardedTests(TestCase):
    """閲覧者（Viewer）ロール相当の権限（view_* のみ）時に操作系UIが非表示になることの検証。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.viewer = User.objects.create_user(
            username="viewer_user", password="password", role=viewer_role
        )
        _grant_view_person(self.viewer)
        self.client = Client()
        self.client.force_login(self.viewer)

        self.person = create_test_person(status=Person.Status.ACTIVE)
        self.contact = Contact.objects.create(
            person=self.person,
            last_name="閲覧",
            first_name="太郎",
            status=Contact.Status.PRIMARY,
        )
        self.person.primary_contact = self.contact
        self.person.save(update_fields=["primary_contact"])

    def test_person_list_guarded_for_viewer(self):
        """パーソン一覧で新規パーソンボタン・行編集鉛筆アイコンが非表示であること。"""
        resp = self.client.get(reverse("persons:person_list"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("新規パーソン", html)
        self.assertNotIn("bi-pencil-fill", html)

    def test_person_detail_guarded_for_viewer(self):
        """パーソン詳細で主コンタクト修正鉛筆・アーカイブ・別肩書追加・新規案件・活動記録・マージ候補ボタンが非表示であること。"""
        from duplicates.models import DuplicateCandidate

        other_person = create_test_person(status=Person.Status.ACTIVE)
        DuplicateCandidate.objects.create(
            person_a=self.person,
            person_b=other_person,
            score=90,
            rank="A",
        )

        resp = self.client.get(
            reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("主コンタクトを修正", html)
        self.assertNotIn("bi-pencil-fill", html)
        self.assertNotIn("bi-archive-fill", html)
        self.assertNotIn("別肩書を追加", html)
        self.assertNotIn("新規案件", html)
        self.assertNotIn("活動記録", html)
        self.assertNotIn("マージ候補", html)
        self.assertNotIn("名刺画像アップロード", html)
        self.assertNotIn("重複チェック", html)


class SalesActionButtonsGuardedTests(TestCase):
    """営業（sales）ロール等の行レベル認可ユーザーにおける詳細画面編集ガードの検証。"""

    def setUp(self):
        from accounts.models import Role
        from django.contrib.auth.models import Permission

        self.sales_user = get_user_model().objects.create_user(
            username="sales_tester", password="password"
        )
        sales_role = Role.objects.filter(code="sales").first()
        if sales_role:
            self.sales_user.role = sales_role
            self.sales_user.save()
            for g in sales_role.default_groups.all():
                self.sales_user.groups.add(g)
        else:
            _grant_view_person(self.sales_user)
            self.sales_user.user_permissions.add(
                Permission.objects.get(codename="change_contact", content_type__app_label="contacts"),
            )

        self.other_user = get_user_model().objects.create_user(
            username="other_sales_user", password="password"
        )

        self.client = Client()
        self.client.login(username="sales_tester", password="password")

        from permissions.test_helpers import create_restricted_person_list

        # creator_only のパーソンリスト上の他人パーソン（sales_user は閲覧者）
        creator_only_pl = create_restricted_person_list(
            self.other_user,
            edit_scope="creator_only",
            extra_viewers=(self.sales_user,),
        )
        self.other_person = create_test_person(
            status=Person.Status.ACTIVE,
            person_list=creator_only_pl,
        )
        self.other_contact = Contact.objects.create(
            person=self.other_person,
            last_name="他社",
            first_name="太郎",
            status=Contact.Status.PRIMARY,
            created_by=self.other_user,
        )
        self.other_person.primary_contact = self.other_contact
        self.other_person.save(update_fields=["primary_contact"])

        # 自身のパーソン
        self.own_person = create_test_person(status=Person.Status.ACTIVE)
        self.own_contact = Contact.objects.create(
            person=self.own_person,
            last_name="自社",
            first_name="次郎",
            status=Contact.Status.PRIMARY,
            created_by=self.sales_user,
        )
        self.own_person.primary_contact = self.own_contact
        self.own_person.save(update_fields=["primary_contact"])

    def test_other_person_detail_is_read_only_for_sales(self):
        """他人のパーソン詳細では is_editable が False となり編集鉛筆アイコンが非表示で表示のみモードとなること。"""
        resp = self.client.get(
            reverse("persons:person_detail", kwargs={"pk": self.other_person.pk})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["is_editable"])
        html = resp.content.decode("utf-8")
        self.assertNotIn("主コンタクトを修正", html)
        self.assertIn("表示のみモード（編集不可）", html)

    def test_own_person_detail_is_editable_for_sales(self):
        """自身のパーソン詳細では is_editable が True となり編集鉛筆アイコンが表示されること。"""
        resp = self.client.get(
            reverse("persons:person_detail", kwargs={"pk": self.own_person.pk})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["is_editable"])
        html = resp.content.decode("utf-8")
        self.assertIn("主コンタクトを修正", html)
        self.assertNotIn("表示のみモード（編集不可）", html)


class PersonListCompanyLinkTests(TestCase):
    """パーソン一覧の会社名：会社を見られる人だけ会社詳細へのリンクになる。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.user = User.objects.create_user(
            username="person_list_company_link_user", password="dummy", role=viewer_role
        )
        _grant_view_person(self.user)
        self.company = Company.objects.create(organization="リンク確認商事")
        self.person = create_test_person()
        contact = Contact.objects.create(
            person=self.person,
            status=Contact.Status.PRIMARY,
            full_name="会社 ありこ",
            organization="リンク確認商事",
            company=self.company,
        )
        self.person.primary_contact = contact
        self.person.save()
        self.company_url = reverse("companies:company_detail", kwargs={"pk": self.company.pk})
        self.client.force_login(self.user)

    def _grant_view_company(self):
        from django.contrib.auth.models import Permission

        self.user.user_permissions.add(
            Permission.objects.get(
                codename="view_company", content_type__app_label="companies"
            )
        )

    def _list_body(self, query=None):
        resp = self.client.get(reverse("persons:person_list"), query or {})
        return resp.content.decode("utf-8")

    def test_links_to_company_and_back_keeps_conditions(self):
        self._grant_view_company()
        body = self._list_body({"q": "リンク確認", "per_page": "50"})
        match = re.search('href="(%s[?]back_stack=[^"]+)"' % re.escape(self.company_url), body)
        self.assertIsNotNone(match)
        detail = self.client.get(html.unescape(match.group(1)))
        back_url = detail.context["back"].back_url
        self.assertEqual(urlsplit(back_url).path, reverse("persons:person_list"))
        self.assertEqual(
            parse_qs(urlsplit(back_url).query), {"q": ["リンク確認"], "per_page": ["50"]}
        )

    def test_plain_text_without_view_company(self):
        self.assertFalse(self.user.has_perm("companies.view_company"))
        body = self._list_body()
        self.assertIn("リンク確認商事", body)
        self.assertNotIn(self.company_url, body)

    def test_plain_text_without_company(self):
        self._grant_view_company()
        Contact.objects.filter(pk=self.person.primary_contact_id).update(company=None)
        body = self._list_body()
        self.assertIn("リンク確認商事", body)
        self.assertNotIn(self.company_url, body)
