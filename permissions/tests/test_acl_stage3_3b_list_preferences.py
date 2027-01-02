"""ACL 3-3b（案件リスト・パーソンリストの色・非表示・表示設定画面）網羅テスト。"""

from __future__ import annotations

import re
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Department, Role
from activities.models import Activity, ActivityType
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealList, DealListPreference, DealUser, Stage, UserRole
from deals.permissions import can_edit_deal, can_view_deal
from contacts.services.permissions import can_view_person
from persons.permissions import can_edit_person
from permissions.list_pref_services import (
    build_all_editable_hidden_warning,
    save_list_preference,
)
from permissions.models import ACLEntry, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_person_list,
    create_test_activity,
    create_test_deal,
)
from persons.models import Person, PersonList, PersonListPreference
from tags.models import Tag, TagAssignment, TagCategory

User = get_user_model()


def _create_person_with_contact(
    *,
    full_name: str,
    person_list: PersonList,
    email: str,
    company: Company,
    created_by,
) -> Person:
    person = Person.objects.create(status=Person.Status.ACTIVE, person_list=person_list)
    contact = Contact.objects.create(
        person=person,
        status=Contact.Status.PRIMARY,
        full_name=full_name,
        last_name=full_name,
        first_name="テスト",
        email=email,
        company=company,
        organization=company.organization,
        created_by=created_by,
        updated_by=created_by,
    )
    person.set_primary_contact(contact)
    return person


def _grant_perms(user, *pairs: tuple[str, str]):
    for app_label, codename in pairs:
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=codename)
        )


def _add_acl_user(access_list, user, level: str, order: int):
    ACLEntry.objects.create(
        access_list=access_list,
        order=order,
        permission_level=level,
        target_content_type=ContentType.objects.get_for_model(User),
        target_object_id=str(user.pk),
    )
    AccessListService.rebuild_for_access_list(access_list)


class AclStage33bListPreferencesTests(TestCase):
    """ACL 3-3b のモデル・画面・非表示適用/非適用・色表示・権限独立性を検証する。"""

    @classmethod
    def setUpTestData(cls):
        cls.viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        cls.dept = Department.objects.create(name="営業部33b")

        cls.superuser = User.objects.create_superuser(
            username="acl33b_su", email="su33b@example.jp", password="pw"
        )
        cls.user_a = User.objects.create_user(
            username="acl33b_user_a",
            last_name="表示",
            first_name="太郎",
            email="ua33b@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept,
        )
        cls.user_b = User.objects.create_user(
            username="acl33b_user_b",
            last_name="別者",
            first_name="花子",
            email="ub33b@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept,
        )
        cls.pending_user = User.objects.create_user(
            username="acl33b_pending",
            email="pending33b@example.jp",
            password="pw",
            role=None,
        )
        _grant_perms(
            cls.user_a,
            ("deals", "view_deal"),
            ("deals", "add_deal"),
            ("deals", "change_deal"),
            ("deals", "view_deallist"),
            ("persons", "view_person"),
            ("persons", "change_person"),
            ("companies", "view_company"),
            ("persons", "view_personlist"),
            ("contacts", "view_contact"),
            ("contacts", "add_contact"),
            ("activities", "view_activity"),
            ("tags", "view_tag"),
            ("tags", "change_tag"),
        )
        _grant_perms(
            cls.user_b,
            ("deals", "view_deal"),
            ("persons", "view_person"),
            ("contacts", "view_contact"),
            ("activities", "view_activity"),
        )

        # DealLists:
        # - dl_edit_1: user_a=EDITOR, user_b=VIEWER
        # - dl_edit_2: user_a=EDITOR
        # - dl_view_only: user_a=VIEWER
        # - dl_disabled_edit: user_a=EDITOR, is_disabled=True
        # - dl_secret: user_b=ADMIN only (user_a inaccessible)
        cls.dl_edit_1 = create_restricted_deal_list(
            cls.superuser,
            name="案件リスト編集1_33b",
            edit_scope=DealList.EditScope.ALL_EDITORS,
        )
        _add_acl_user(cls.dl_edit_1.access_list, cls.user_a, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(cls.dl_edit_1.access_list, cls.user_b, AclPermissionLevel.VIEWER, 3)

        cls.dl_edit_2 = create_restricted_deal_list(
            cls.superuser,
            name="案件リスト編集2_33b",
            edit_scope=DealList.EditScope.ALL_EDITORS,
        )
        _add_acl_user(cls.dl_edit_2.access_list, cls.user_a, AclPermissionLevel.EDITOR, 2)

        cls.dl_view_only = create_restricted_deal_list(
            cls.superuser,
            name="案件リスト閲覧専用_33b",
            edit_scope=DealList.EditScope.ALL_EDITORS,
        )
        _add_acl_user(
            cls.dl_view_only.access_list, cls.user_a, AclPermissionLevel.VIEWER, 2
        )

        cls.dl_disabled_edit = create_restricted_deal_list(
            cls.superuser,
            name="案件リスト無効_33b",
            edit_scope=DealList.EditScope.ALL_EDITORS,
        )
        _add_acl_user(
            cls.dl_disabled_edit.access_list, cls.user_a, AclPermissionLevel.EDITOR, 2
        )
        cls.dl_disabled_edit.is_disabled = True
        cls.dl_disabled_edit.save(update_fields=["is_disabled", "updated_at"])

        cls.dl_secret = create_restricted_deal_list(
            cls.user_b,
            name="案件リスト秘密_33b",
            edit_scope=DealList.EditScope.ALL_EDITORS,
        )

        # PersonLists:
        # - pl_edit_1: user_a=EDITOR, user_b=VIEWER
        # - pl_edit_2: user_a=EDITOR
        # - pl_secret: user_b=ADMIN only (user_a inaccessible)
        cls.pl_edit_1 = create_restricted_person_list(
            cls.superuser,
            name="パーソンリスト編集1_33b",
            edit_scope=PersonList.EditScope.ALL_EDITORS,
        )
        _add_acl_user(cls.pl_edit_1.access_list, cls.user_a, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(cls.pl_edit_1.access_list, cls.user_b, AclPermissionLevel.VIEWER, 3)

        cls.pl_edit_2 = create_restricted_person_list(
            cls.superuser,
            name="パーソンリスト編集2_33b",
            edit_scope=PersonList.EditScope.ALL_EDITORS,
        )
        _add_acl_user(cls.pl_edit_2.access_list, cls.user_a, AclPermissionLevel.EDITOR, 2)

        cls.pl_secret = create_restricted_person_list(
            cls.user_b,
            name="パーソンリスト秘密_33b",
            edit_scope=PersonList.EditScope.ALL_EDITORS,
        )

        cls.company = Company.objects.create(organization="表示設定テスト株式会社")

        cls.deal_1 = create_test_deal(
            name="案件_編集1所属",
            deal_list=cls.dl_edit_1,
            owner=cls.user_a,
            created_by=cls.user_a,
        )
        cls.deal_1.company = cls.company
        cls.deal_1.save(update_fields=["company"])
        DealUser.objects.create(deal=cls.deal_1, user=cls.user_a, role=UserRole.PRIMARY)

        cls.deal_2 = create_test_deal(
            name="案件_編集2所属",
            deal_list=cls.dl_edit_2,
            owner=cls.user_a,
            created_by=cls.user_a,
        )
        cls.deal_2.company = cls.company
        cls.deal_2.save(update_fields=["company"])

        cls.act_1 = create_test_activity(
            title="活動_編集1案件連動",
            deal=cls.deal_1,
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            user=cls.user_a,
        )
        cls.act_2 = create_test_activity(
            title="活動_編集2案件連動",
            deal=cls.deal_2,
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            user=cls.user_a,
        )

        cls.person_1 = _create_person_with_contact(
            full_name="パーソン表示1",
            person_list=cls.pl_edit_1,
            email="p1_33b@example.jp",
            company=cls.company,
            created_by=cls.user_a,
        )
        cls.person_2 = _create_person_with_contact(
            full_name="パーソン表示2",
            person_list=cls.pl_edit_2,
            email="p2_33b@example.jp",
            company=cls.company,
            created_by=cls.user_a,
        )

        cls.tag_cat = TagCategory.objects.create(name="カテゴリ33b")
        cls.tag = Tag.objects.create(name="タグ33b", category=cls.tag_cat, created_by=cls.superuser)
        TagAssignment.objects.create(person=cls.person_1, tag=cls.tag, assigned_by=cls.superuser)
        TagAssignment.objects.create(person=cls.person_2, tag=cls.tag, assigned_by=cls.superuser)

    def test_lazy_creation_unique_constraint_and_hex_validation(self):
        """遅延作成・一意制約・#RRGGBB形式のみ許可を検証する。"""
        self.assertEqual(DealListPreference.objects.count(), 0)
        self.assertEqual(PersonListPreference.objects.count(), 0)
        self.assertEqual(AccessListService.hidden_deal_list_ids(self.user_a), set())
        self.assertEqual(AccessListService.hidden_person_list_ids(self.user_a), set())

        # 有効な #RRGGBB（大文字小文字どちらも受け付け、小文字正規化）
        pref, warn = save_list_preference(
            user=self.user_a,
            kind="deal_list",
            target_list=self.dl_edit_1,
            background_color="#E0F2FE",
            text_color="#0F172A",
            is_hidden=False,
        )
        self.assertFalse(warn)
        self.assertEqual(pref.background_color, "#e0f2fe")
        self.assertEqual(pref.text_color, "#0f172a")
        self.assertEqual(DealListPreference.objects.count(), 1)

        # UniqueConstraint により同一 (user, deal_list) の重複作成を拒否
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                DealListPreference.objects.create(user=self.user_a, deal_list=self.dl_edit_1)

        # 既存行があれば更新される（行数増えない）
        pref2, _ = save_list_preference(
            user=self.user_a,
            kind="deal_list",
            target_list=self.dl_edit_1,
            background_color="",
            text_color="",
            is_hidden=False,
        )
        self.assertEqual(pref2.pk, pref.pk)
        self.assertEqual(DealListPreference.objects.count(), 1)

        # 不正な色形式は拒否される
        for bad_color in ("red", "#12345", "#gggggg", "123456", "#123456;color:red"):
            with self.assertRaises(ValidationError):
                save_list_preference(
                    user=self.user_a,
                    kind="deal_list",
                    target_list=self.dl_edit_1,
                    background_color=bad_color,
                    text_color="",
                    is_hidden=False,
                )
            p_bad = PersonListPreference(
                user=self.user_a,
                person_list=self.pl_edit_1,
                background_color=bad_color,
            )
            with self.assertRaises(ValidationError):
                p_bad.full_clean()

    def test_preference_views_auth_isolation_and_inaccessible_list_rejection(self):
        """表示設定一覧と編集画面：ログイン誰でも利用可・閲覧不可リスト拒否・本人分のみ更新。"""
        c_anon = Client()
        resp_anon = c_anon.get(reverse("permissions:list_pref_index"))
        self.assertEqual(resp_anon.status_code, 302)

        # 承認待ちユーザーは PendingApprovalMiddleware に止められる
        c_pending = Client()
        c_pending.force_login(self.pending_user)
        resp_pending = c_pending.get(reverse("permissions:list_pref_index"))
        self.assertEqual(resp_pending.status_code, 302)

        c_a = Client()
        c_a.force_login(self.user_a)

        # トップバーに「リスト表示設定」の入口が出ている
        resp_home = c_a.get(reverse("home"))
        self.assertEqual(resp_home.status_code, 200)
        self.assertContains(resp_home, reverse("permissions:list_pref_index"))

        # 一覧：閲覧できるリストのみ表示（秘密リストは出ない）。モーダルと目のアイコンも出力される
        resp_idx = c_a.get(reverse("permissions:list_pref_index"))
        self.assertEqual(resp_idx.status_code, 200)
        self.assertContains(resp_idx, "案件リスト編集1_33b")
        self.assertContains(resp_idx, "案件リスト閲覧専用_33b")
        self.assertContains(resp_idx, "パーソンリスト編集1_33b")
        self.assertContains(resp_idx, "listPrefColorModal")
        self.assertContains(resp_idx, "listPrefVisibilityModal")
        self.assertContains(resp_idx, "bi-eye-fill")
        self.assertNotContains(resp_idx, "案件リスト秘密_33b")
        self.assertNotContains(resp_idx, "パーソンリスト秘密_33b")

        # 閲覧できないリストの POST（色保存・表示切替）は 404（存在確認に使わせない、§4.11.6）
        secret_deal_color_url = reverse(
            "permissions:deal_list_pref_colors", kwargs={"list_pk": self.dl_secret.pk}
        )
        secret_deal_vis_url = reverse(
            "permissions:deal_list_pref_toggle_visibility",
            kwargs={"list_pk": self.dl_secret.pk},
        )
        secret_person_color_url = reverse(
            "permissions:person_list_pref_colors", kwargs={"list_pk": self.pl_secret.pk}
        )
        secret_person_vis_url = reverse(
            "permissions:person_list_pref_toggle_visibility",
            kwargs={"list_pk": self.pl_secret.pk},
        )
        self.assertEqual(
            c_a.post(secret_deal_color_url, {"background_color": "#111111"}).status_code,
            404,
        )
        self.assertEqual(c_a.post(secret_deal_vis_url, {}).status_code, 404)
        self.assertEqual(
            c_a.post(secret_person_color_url, {"background_color": "#111111"}).status_code,
            404,
        )
        self.assertEqual(c_a.post(secret_person_vis_url, {}).status_code, 404)
        # サービス直接呼び出しも PermissionDenied
        with self.assertRaises(PermissionDenied):
            save_list_preference(
                user=self.user_a,
                kind="deal_list",
                target_list=self.dl_secret,
                is_hidden=True,
            )

        # 不正な色はモーダル向け AJAX で 400 JSON エラーになり保存されない
        color_url = reverse(
            "permissions:deal_list_pref_colors", kwargs={"list_pk": self.dl_edit_1.pk}
        )
        vis_url = reverse(
            "permissions:deal_list_pref_toggle_visibility",
            kwargs={"list_pk": self.dl_edit_1.pk},
        )
        resp_bad = c_a.post(
            color_url,
            {"background_color": "blue", "text_color": "#000000"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_bad.status_code, 400)
        self.assertFalse(resp_bad.json()["ok"])
        self.assertEqual(DealListPreference.objects.count(), 0)

        # 色の保存と表示切替は互いに影響しない（色だけ保存→表示中のまま、非表示切替→色は保持）
        resp_color_ok = c_a.post(
            color_url,
            {"background_color": "#dbeafe", "text_color": "#1e3a8a"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_color_ok.status_code, 200)
        self.assertTrue(resp_color_ok.json()["ok"])
        pref_after_color = DealListPreference.objects.get(user=self.user_a, deal_list=self.dl_edit_1)
        self.assertEqual(pref_after_color.background_color, "#dbeafe")
        self.assertEqual(pref_after_color.text_color, "#1e3a8a")
        self.assertFalse(pref_after_color.is_hidden)

        # 目のアイコン切替で非表示にしても色は変わらない
        resp_vis_ok = c_a.post(vis_url, {}, follow=True)
        self.assertEqual(resp_vis_ok.status_code, 200)
        pref_after_vis = DealListPreference.objects.get(user=self.user_a, deal_list=self.dl_edit_1)
        self.assertTrue(pref_after_vis.is_hidden)
        self.assertEqual(pref_after_vis.background_color, "#dbeafe")
        self.assertEqual(pref_after_vis.text_color, "#1e3a8a")

        # 再度色を更新しても非表示状態は変わらない
        resp_color_2 = c_a.post(
            color_url,
            {"background_color": "#e0f2fe", "text_color": "#0c4a6e"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_color_2.status_code, 200)
        pref_after_color_2 = DealListPreference.objects.get(user=self.user_a, deal_list=self.dl_edit_1)
        self.assertTrue(pref_after_color_2.is_hidden)
        self.assertEqual(pref_after_color_2.background_color, "#e0f2fe")

        # 他人の設定には一切影響しない
        self.assertEqual(DealListPreference.objects.filter(user=self.user_b).count(), 0)
        self.assertEqual(
            AccessListService.hidden_deal_list_ids(self.user_a), {self.dl_edit_1.pk}
        )
        self.assertEqual(AccessListService.hidden_deal_list_ids(self.user_b), set())

        # 一覧 /list-prefs/ 自体は非表示設定にしたリストも常に表示する（目の閉じたアイコン）
        resp_idx2 = c_a.get(reverse("permissions:list_pref_index"))
        self.assertContains(resp_idx2, "案件リスト編集1_33b")
        self.assertContains(resp_idx2, "#e0f2fe")
        self.assertContains(resp_idx2, "bi-eye-slash-fill")
        self.assertContains(resp_idx2, "非表示")

        # user_b の案件一覧では案件1がそのまま見える
        c_b = Client()
        c_b.force_login(self.user_b)
        resp_b_deals = c_b.get(reverse("deals:deal_list"))
        self.assertContains(resp_b_deals, "案件_編集1所属")

    def test_all_editable_hidden_warning_only_when_all_editable_active_hidden(self):
        """編集できる有効リストをすべて非表示にしたときだけダイアログ注意・警告が出る（§4.11.4）。"""
        c_a = Client()
        c_a.force_login(self.user_a)

        u1 = reverse(
            "permissions:deal_list_pref_toggle_visibility",
            kwargs={"list_pk": self.dl_edit_1.pk},
        )
        u2 = reverse(
            "permissions:deal_list_pref_toggle_visibility",
            kwargs={"list_pk": self.dl_edit_2.pk},
        )
        u_view = reverse(
            "permissions:deal_list_pref_toggle_visibility",
            kwargs={"list_pk": self.dl_view_only.pk},
        )
        warn_deal_msg = build_all_editable_hidden_warning("deal_list")

        # 閲覧専用を非表示にしても警告は出ない
        r_view = c_a.post(u_view, {}, follow=True)
        self.assertNotIn(warn_deal_msg, [str(m) for m in r_view.context["messages"]])

        # 編集できる有効リスト2件のうち1件目だけを非表示にしても警告は出ない
        r1 = c_a.post(u1, {}, follow=True)
        self.assertNotIn(warn_deal_msg, [str(m) for m in r1.context["messages"]])
        # 一覧上で残り1件（dl_edit_2）のボタンに data-will-hide-all="1" が付いている
        self.assertRegex(
            r1.content.decode("utf-8"),
            rf'data-will-hide-all="1"[^>]*data-toggle-url="{re.escape(u2)}"',
        )

        # 2件目も非表示にすると、無効リスト(dl_disabled_edit)が残っていても警告が出る
        r2 = c_a.post(u2, {}, follow=True)
        self.assertIn(warn_deal_msg, [str(m) for m in r2.context["messages"]])

        # 1件目を再表示に戻すと警告は出ない
        r_unhide = c_a.post(u1, {}, follow=True)
        self.assertNotIn(warn_deal_msg, [str(m) for m in r_unhide.context["messages"]])

        # パーソンリストも同様
        pu1 = reverse(
            "permissions:person_list_pref_toggle_visibility",
            kwargs={"list_pk": self.pl_edit_1.pk},
        )
        pu2 = reverse(
            "permissions:person_list_pref_toggle_visibility",
            kwargs={"list_pk": self.pl_edit_2.pk},
        )
        warn_person_msg = build_all_editable_hidden_warning("person_list")
        pr1 = c_a.post(pu1, {}, follow=True)
        self.assertNotIn(warn_person_msg, [str(m) for m in pr1.context["messages"]])
        pr2 = c_a.post(pu2, {}, follow=True)
        self.assertIn(warn_person_msg, [str(m) for m in pr2.context["messages"]])

    def test_hidden_filtering_colors_and_non_impact_on_permissions_details_and_forms(self):
        """非表示の適用画面・解除・色バッジ・非適用画面（権限/詳細/選択肢/他機能）を検証する。"""
        save_list_preference(
            user=self.user_a,
            kind="deal_list",
            target_list=self.dl_edit_1,
            background_color="#fef3c7",
            text_color="#92400e",
            is_hidden=True,
        )
        save_list_preference(
            user=self.user_a,
            kind="person_list",
            target_list=self.pl_edit_1,
            background_color="#dcfce7",
            text_color="#166534",
            is_hidden=True,
        )

        # 1. 権限判定・visible_for は一切変わらない
        self.assertIn(self.deal_1.pk, Deal.objects.visible_for(self.user_a).values_list("id", flat=True))
        self.assertIn(self.person_1.pk, Person.objects.visible_for(self.user_a).values_list("id", flat=True))
        self.assertIn(
            self.person_1.primary_contact_id,
            Contact.objects.visible_for(self.user_a).values_list("id", flat=True),
        )
        self.assertTrue(can_view_deal(self.user_a, self.deal_1))
        self.assertTrue(can_edit_deal(self.user_a, self.deal_1))
        self.assertTrue(can_view_person(self.user_a, self.person_1))
        self.assertTrue(can_edit_person(self.user_a, self.person_1))
        self.assertIn(self.dl_edit_1.pk, AccessListService.editable_deal_list_ids(self.user_a))
        self.assertIn(self.pl_edit_1.pk, AccessListService.editable_person_list_ids(self.user_a))

        c_a = Client()
        c_a.force_login(self.user_a)

        # 2. 案件一覧・カンバン：非表示が効き、include_hidden=1 で解除、色付き札が出る
        r_deals = c_a.get(reverse("deals:deal_list"))
        self.assertEqual(r_deals.status_code, 200)
        self.assertNotContains(r_deals, "案件_編集1所属")
        self.assertContains(r_deals, "案件_編集2所属")
        self.assertContains(r_deals, "案件リスト編集2_33b")
        r_deals_inc = c_a.get(reverse("deals:deal_list"), {"include_hidden": "1"})
        self.assertContains(r_deals_inc, "案件_編集1所属")
        self.assertContains(r_deals_inc, "background-color: #fef3c7")
        self.assertContains(r_deals_inc, "color: #92400e")
        self.assertContains(r_deals_inc, "案件リスト編集1_33b")

        r_kanban = c_a.get(reverse("deals:deal_list"), {"view": "kanban"})
        self.assertNotContains(r_kanban, "案件_編集1所属")
        self.assertContains(r_kanban, "案件_編集2所属")
        r_kanban_inc = c_a.get(
            reverse("deals:deal_list"), {"view": "kanban", "include_hidden": "1"}
        )
        self.assertContains(r_kanban_inc, "案件_編集1所属")
        self.assertContains(r_kanban_inc, "background-color: #fef3c7")

        # 3. パーソン一覧：非表示が効き、include_hidden=1 で解除、色付き札が出る
        r_persons = c_a.get(reverse("persons:person_list"))
        self.assertEqual(r_persons.status_code, 200)
        self.assertNotContains(r_persons, "パーソン表示1")
        self.assertContains(r_persons, "パーソン表示2")
        self.assertContains(r_persons, "パーソンリスト編集2_33b")
        r_persons_inc = c_a.get(reverse("persons:person_list"), {"include_hidden": "1"})
        self.assertContains(r_persons_inc, "パーソン表示1")
        self.assertContains(r_persons_inc, "background-color: #dcfce7")
        self.assertContains(r_persons_inc, "color: #166534")

        # 4. コンタクト一覧：非表示が効き（作成者本人でも）、include_hidden=1 で解除、色付き札が出る
        r_contacts = c_a.get(reverse("contacts:contact_list"))
        self.assertEqual(r_contacts.status_code, 200)
        self.assertNotContains(r_contacts, "パーソン表示1")
        self.assertContains(r_contacts, "パーソン表示2")
        r_contacts_inc = c_a.get(reverse("contacts:contact_list"), {"include_hidden": "1"})
        self.assertContains(r_contacts_inc, "パーソン表示1")
        self.assertContains(r_contacts_inc, "background-color: #dcfce7")

        # 5. 会社詳細：1つの切替で案件・連動活動・コンタクトすべてに効く
        comp_url = reverse("companies:company_detail", kwargs={"pk": self.company.pk})
        r_comp = c_a.get(comp_url)
        self.assertEqual(r_comp.status_code, 200)
        self.assertNotContains(r_comp, "案件_編集1所属")
        self.assertNotContains(r_comp, "活動_編集1案件連動")
        self.assertNotContains(r_comp, "パーソン表示1")
        self.assertContains(r_comp, "案件_編集2所属")
        self.assertContains(r_comp, "活動_編集2案件連動")
        self.assertContains(r_comp, "パーソン表示2")

        r_comp_inc = c_a.get(comp_url, {"include_hidden": "1"})
        self.assertContains(r_comp_inc, "案件_編集1所属")
        self.assertContains(r_comp_inc, "活動_編集1案件連動")
        self.assertContains(r_comp_inc, "パーソン表示1")
        self.assertContains(r_comp_inc, "background-color: #fef3c7")
        self.assertContains(r_comp_inc, "background-color: #dcfce7")

        # 6. リスト管理一覧：既定で非表示除外、include_hidden=1 で表示＋色・非表示札、「表示設定」リンクあり
        r_dl_mgmt = c_a.get(reverse("permissions:deal_list_list"))
        self.assertEqual(r_dl_mgmt.status_code, 200)
        self.assertNotContains(r_dl_mgmt, "案件リスト編集1_33b")
        self.assertContains(r_dl_mgmt, "案件リスト編集2_33b")
        self.assertContains(r_dl_mgmt, reverse("permissions:list_pref_index"))
        r_dl_mgmt_inc = c_a.get(
            reverse("permissions:deal_list_list"), {"include_hidden": "1"}
        )
        self.assertContains(r_dl_mgmt_inc, "案件リスト編集1_33b")
        self.assertContains(r_dl_mgmt_inc, "background-color: #fef3c7")

        r_pl_mgmt = c_a.get(reverse("permissions:person_list_list"))
        self.assertEqual(r_pl_mgmt.status_code, 200)
        self.assertNotContains(r_pl_mgmt, "パーソンリスト編集1_33b")
        self.assertContains(r_pl_mgmt, "パーソンリスト編集2_33b")
        r_pl_mgmt_inc = c_a.get(
            reverse("permissions:person_list_list"), {"include_hidden": "1"}
        )
        self.assertContains(r_pl_mgmt_inc, "パーソンリスト編集1_33b")
        self.assertContains(r_pl_mgmt_inc, "background-color: #dcfce7")

        # 7. 詳細画面・新規作成選択肢・タグ画面には非表示が効かない
        r_deal_detail = c_a.get(reverse("deals:deal_detail", kwargs={"pk": self.deal_1.pk}))
        self.assertEqual(r_deal_detail.status_code, 200)
        self.assertContains(r_deal_detail, "background-color: #fef3c7")
        self.assertContains(r_deal_detail, "案件リスト編集1_33b")

        r_person_detail = c_a.get(reverse("persons:person_detail", kwargs={"pk": self.person_1.pk}))
        self.assertEqual(r_person_detail.status_code, 200)
        self.assertContains(r_person_detail, "background-color: #dcfce7")
        self.assertContains(r_person_detail, "パーソンリスト編集1_33b")

        r_contact_detail = c_a.get(
            reverse("contacts:contact_detail", kwargs={"pk": self.person_1.primary_contact_id})
        )
        self.assertEqual(r_contact_detail.status_code, 200)

        r_deal_create = c_a.get(reverse("deals:deal_create"))
        self.assertContains(r_deal_create, "案件リスト編集1_33b")
        r_contact_create = c_a.get(reverse("contacts:contact_create"))
        self.assertContains(r_contact_create, "パーソンリスト編集1_33b")

        r_tag_detail = c_a.get(reverse("tags:tag_detail", kwargs={"pk": self.tag.pk}))
        self.assertEqual(r_tag_detail.status_code, 200)
        self.assertContains(r_tag_detail, "パーソン表示1")

    @override_settings(DEBUG=True)
    def test_list_pref_views_with_debug_true_and_table_auto_layout(self):
        """DEBUG=True 環境で表示設定一覧・モーダル色保存・表示切替後の一覧再表示が開け、一覧テーブルが列潰れしない。"""
        c_a = Client()
        c_a.force_login(self.user_a)

        index_url = reverse("permissions:list_pref_index")
        r_index = c_a.get(index_url)
        self.assertEqual(r_index.status_code, 200)

        deal_color_url = reverse(
            "permissions:deal_list_pref_colors", kwargs={"list_pk": self.dl_edit_1.pk}
        )
        deal_vis_url = reverse(
            "permissions:deal_list_pref_toggle_visibility",
            kwargs={"list_pk": self.dl_edit_1.pk},
        )
        person_color_url = reverse(
            "permissions:person_list_pref_colors", kwargs={"list_pk": self.pl_edit_1.pk}
        )
        person_vis_url = reverse(
            "permissions:person_list_pref_toggle_visibility",
            kwargs={"list_pk": self.pl_edit_1.pk},
        )

        # 色保存（AJAX JSON + 通常 POST）と表示切替（POST → 一覧へリダイレクト）が DEBUG=True で正常動作
        r_dc = c_a.post(
            deal_color_url,
            {"background_color": "#e0f2fe", "text_color": "#0c4a6e"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(r_dc.status_code, 200)
        self.assertTrue(r_dc.json()["ok"])

        r_dv = c_a.post(deal_vis_url, {}, follow=True)
        self.assertEqual(r_dv.status_code, 200)
        self.assertContains(r_dv, "案件リスト編集1_33b")

        r_pc = c_a.post(
            person_color_url,
            {"background_color": "#dcfce7", "text_color": "#14532d"},
            follow=True,
        )
        self.assertEqual(r_pc.status_code, 200)
        self.assertContains(r_pc, "パーソンリスト編集1_33b")

        r_pv = c_a.post(person_vis_url, {}, follow=True)
        self.assertEqual(r_pv.status_code, 200)
        self.assertContains(r_pv, "パーソンリスト編集1_33b")

        # 案件・パーソン・コンタクト一覧が table-layout: auto 系クラスを持ち、カンバン・詳細・会社詳細も開ける
        for url, expected_table_class in (
            (reverse("deals:deal_list"), "app-doc-list-table"),
            (reverse("persons:person_list"), "app-table--auto-nowrap"),
            (reverse("contacts:contact_list"), "app-table--auto-nowrap"),
        ):
            r = c_a.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, expected_table_class)
            self.assertContains(r, "app-list-badge")

        self.assertEqual(c_a.get(reverse("deals:deal_list"), {"view": "kanban"}).status_code, 200)
        self.assertEqual(c_a.get(reverse("deals:deal_detail", kwargs={"pk": self.deal_1.pk})).status_code, 200)
        self.assertEqual(c_a.get(reverse("companies:company_detail", kwargs={"pk": self.company.pk})).status_code, 200)
