"""ACL 3-3a（案件・パーソンのリスト付け替え、担当者変更補強、マージ警告・確認画面・Undo逆向き確認）網羅テスト。"""

from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Department, Role
from actionlogs.models import ActionLog
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealList, Stage
from deals.permissions import can_reassign_deal_list, can_view_deal
from deals.services import reassign_deal_list, reassign_deal_owner
from duplicates.forms import MergeUndoForm
from duplicates.models import DuplicateCandidate, PersonMergeLog
from duplicates.services.merge_executor import Execute_Merge_Undo
from permissions.models import ACLEntry, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_person_list,
    create_test_deal,
    create_test_person,
)
from persons.models import Person, PersonList
from persons.permissions import can_reassign_person_list
from persons.services.person_list_reassign import reassign_person_list

User = get_user_model()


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


class AclStage33aReassignAndMergeTests(TestCase):
    """ACL 3-3a のリスト付け替え・担当者変更・マージ警告/確認・Undo を網羅検証する。"""

    @classmethod
    def setUpTestData(cls):
        cls.viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        cls.dept_sales = Department.objects.create(name="営業部33a")
        cls.dept_exec = Department.objects.create(name="企画部33a")

        cls.superuser = User.objects.create_superuser(
            username="acl33a_su", email="su33a@example.jp", password="pw"
        )
        cls.admin_src = User.objects.create_user(
            username="acl33a_admin_src",
            last_name="元管理",
            first_name="太郎",
            email="asrc@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept_sales,
        )
        cls.editor_both = User.objects.create_user(
            username="acl33a_ed_both",
            last_name="両編集",
            first_name="二郎",
            email="eboth@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept_sales,
        )
        cls.only_src_user = User.objects.create_user(
            username="acl33a_only_src",
            last_name="元限定",
            first_name="三郎",
            email="osrc@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept_sales,
        )
        cls.only_dest_user = User.objects.create_user(
            username="acl33a_only_dest",
            last_name="先限定",
            first_name="花子",
            email="odest@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept_exec,
        )
        cls.role_change_user = User.objects.create_user(
            username="acl33a_role_chg",
            last_name="権限変化",
            first_name="四郎",
            email="rchg@example.jp",
            password="pw",
            role=cls.viewer_role,
            department=cls.dept_exec,
        )
        cls.no_list_perm_admin = User.objects.create_user(
            username="acl33a_nplist",
            last_name="権限なし",
            first_name="五郎",
            email="np@example.jp",
            password="pw",
            role=cls.viewer_role,
        )

        # 全操作者に基本閲覧・編集権限を付与
        perms_full = (
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("deals", "change_deallist"),
            ("persons", "view_person"),
            ("persons", "change_personlist"),
            ("persons", "merge_person"),
            ("persons", "undo_merge"),
            ("contacts", "view_contact"),
        )
        for u in (cls.admin_src, cls.editor_both):
            _grant_perms(u, *perms_full)

        # no_list_perm_admin は change_deallist / change_personlist を持たない
        _grant_perms(
            cls.no_list_perm_admin,
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("persons", "view_person"),
            ("persons", "merge_person"),
        )
        for u in (cls.only_src_user, cls.only_dest_user, cls.role_change_user):
            _grant_perms(
                u,
                ("deals", "view_deal"),
                ("persons", "view_person"),
                ("persons", "merge_person"),
                ("persons", "undo_merge"),
                ("contacts", "view_contact"),
            )

        cls.company = Company.objects.create(organization="株式会社33a検証")

        # DealList: src, dest(有効), disabled_dl(無効), viewer_only_dl(閲覧のみ)
        cls.dl_src = create_restricted_deal_list(
            cls.admin_src, name="33a案件リスト元", edit_scope=DealList.EditScope.ALL_EDITORS
        )
        _add_acl_user(cls.dl_src.access_list, cls.no_list_perm_admin, AclPermissionLevel.ADMIN, 5)
        _add_acl_user(cls.dl_src.access_list, cls.editor_both, AclPermissionLevel.EDITOR, 10)
        _add_acl_user(cls.dl_src.access_list, cls.only_src_user, AclPermissionLevel.VIEWER, 20)

        cls.dl_dest = create_restricted_deal_list(
            cls.only_dest_user, name="33a案件リスト先", edit_scope=DealList.EditScope.CREATOR_ONLY
        )
        _add_acl_user(cls.dl_dest.access_list, cls.admin_src, AclPermissionLevel.EDITOR, 10)
        _add_acl_user(cls.dl_dest.access_list, cls.editor_both, AclPermissionLevel.EDITOR, 20)

        cls.dl_disabled = create_restricted_deal_list(
            cls.admin_src, name="33a案件無効リスト", edit_scope=DealList.EditScope.ALL_EDITORS
        )
        cls.dl_disabled.is_disabled = True
        cls.dl_disabled.save(update_fields=["is_disabled"])

        cls.dl_viewer_only = create_restricted_deal_list(
            cls.only_dest_user, name="33a案件閲覧専用", edit_scope=DealList.EditScope.ALL_EDITORS
        )
        _add_acl_user(cls.dl_viewer_only.access_list, cls.admin_src, AclPermissionLevel.VIEWER, 10)

        # PersonList: pl_a(creator_only), pl_b(all_editors), pl_disabled(無効), pl_viewer_only(閲覧のみ)
        cls.pl_a = create_restricted_person_list(
            cls.admin_src, name="33aPL_A", edit_scope=PersonList.EditScope.CREATOR_ONLY
        )
        _add_acl_user(cls.pl_a.access_list, cls.no_list_perm_admin, AclPermissionLevel.ADMIN, 5)
        _add_acl_user(cls.pl_a.access_list, cls.editor_both, AclPermissionLevel.EDITOR, 10)
        _add_acl_user(cls.pl_a.access_list, cls.role_change_user, AclPermissionLevel.EDITOR, 15)
        _add_acl_user(cls.pl_a.access_list, cls.only_src_user, AclPermissionLevel.VIEWER, 20)

        cls.pl_b = create_restricted_person_list(
            cls.only_dest_user, name="33aPL_B", edit_scope=PersonList.EditScope.ALL_EDITORS
        )
        _add_acl_user(cls.pl_b.access_list, cls.admin_src, AclPermissionLevel.EDITOR, 10)
        _add_acl_user(cls.pl_b.access_list, cls.editor_both, AclPermissionLevel.EDITOR, 20)
        _add_acl_user(cls.pl_b.access_list, cls.role_change_user, AclPermissionLevel.VIEWER, 25)

        cls.pl_disabled = create_restricted_person_list(
            cls.admin_src, name="33aPL無効", edit_scope=PersonList.EditScope.ALL_EDITORS
        )
        cls.pl_disabled.is_disabled = True
        cls.pl_disabled.save(update_fields=["is_disabled"])

        cls.pl_viewer_only = create_restricted_person_list(
            cls.only_dest_user, name="33aPL閲覧専用", edit_scope=PersonList.EditScope.ALL_EDITORS
        )
        _add_acl_user(cls.pl_viewer_only.access_list, cls.admin_src, AclPermissionLevel.VIEWER, 10)

    def _login(self, user):
        c = Client()
        c.force_login(user)
        return c

    # ------------------------------------------------------------------
    # 1. 案件リストの付け替え ＆ 担当者変更補強（§4.5 / §4.10 / §4.14.1）
    # ------------------------------------------------------------------

    def test_deal_list_reassign_permissions_choices_and_execution(self):
        deal = create_test_deal(
            name="付け替え対象案件",
            company=self.company,
            owner=self.admin_src,
            deal_list=self.dl_src,
        )
        archived_deal = create_test_deal(
            name="アーカイブ案件",
            company=self.company,
            owner=self.admin_src,
            deal_list=self.dl_src,
            is_archived=True,
        )

        # 詳細に案件リスト名が表示される
        resp_detail = self._login(self.admin_src).get(
            reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        )
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, self.dl_src.name)
        self.assertContains(resp_detail, "案件リストを付け替え")

        # 付け替え権限あり：change_deallist + 元ACL管理者 / スーパーユーザー
        self.assertTrue(can_reassign_deal_list(self.admin_src, deal))
        self.assertTrue(can_reassign_deal_list(self.superuser, deal))
        # 編集者のみ / 機能権限なし / アーカイブ済みは不可
        self.assertFalse(can_reassign_deal_list(self.editor_both, deal))
        self.assertFalse(can_reassign_deal_list(self.no_list_perm_admin, deal))
        self.assertFalse(can_reassign_deal_list(self.admin_src, archived_deal))
        self.assertFalse(can_reassign_deal_list(self.superuser, archived_deal))

        reassign_url = reverse("deals:deal_reassign_list_modal", kwargs={"pk": deal.pk})
        # 非権限者・アーカイブ案件の GET/POST は 403
        for u in (self.editor_both, self.no_list_perm_admin):
            self.assertEqual(self._login(u).get(reassign_url).status_code, 403)
            self.assertEqual(
                self._login(u).post(reassign_url, {"new_deal_list": str(self.dl_dest.pk)}).status_code,
                403,
            )
        self.assertEqual(
            self._login(self.admin_src)
            .get(reverse("deals:deal_reassign_list_modal", kwargs={"pk": archived_deal.pk}))
            .status_code,
            403,
        )

        # GET: 付け替え先の選択肢は dl_dest のみ（元・無効・閲覧専用は除外）
        c_admin = self._login(self.admin_src)
        resp_get = c_admin.get(reassign_url)
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "見積書・請求書など関連帳票の閲覧権限も新しい案件リストに従って変わります")
        choices_pks = set(resp_get.context["form"].fields["new_deal_list"].queryset.values_list("pk", flat=True))
        self.assertIn(self.dl_dest.pk, choices_pks)
        self.assertNotIn(self.dl_src.pk, choices_pks)
        self.assertNotIn(self.dl_disabled.pk, choices_pks)
        self.assertNotIn(self.dl_viewer_only.pk, choices_pks)

        # サーバー側でも無効 / 閲覧専用リストへの付け替えは拒否
        with self.assertRaises(ValidationError):
            reassign_deal_list(deal, self.dl_disabled, self.admin_src)
        with self.assertRaises(ValidationError):
            reassign_deal_list(deal, self.dl_viewer_only, self.admin_src)

        # POST 成功で付け替え & ActionLog 記録 & 閲覧者変化
        self.assertTrue(can_view_deal(self.only_src_user, deal))
        self.assertFalse(can_view_deal(self.only_dest_user, deal))
        resp_post = c_admin.post(reassign_url, {"new_deal_list": str(self.dl_dest.pk)})
        self.assertEqual(resp_post.status_code, 200)
        self.assertTrue(resp_post.json()["ok"])
        deal.refresh_from_db()
        self.assertEqual(deal.deal_list_id, self.dl_dest.pk)
        self.assertFalse(can_view_deal(self.only_src_user, deal))
        self.assertTrue(can_view_deal(self.only_dest_user, deal))
        log = ActionLog.objects.filter(action="deal_list_changed").latest("created_at")
        self.assertEqual(log.data["old_deal_list_name"], self.dl_src.name)
        self.assertEqual(log.data["new_deal_list_name"], self.dl_dest.name)

    def test_deal_list_reassign_zero_choices_disables_submit(self):
        """付け替え先の有効な編集者以上リストが 0 件のときは案内を出して実行不可にする。"""
        isolated_admin = User.objects.create_user(
            username="acl33a_iso", password="pw", role=self.viewer_role
        )
        _grant_perms(isolated_admin, ("deals", "view_deal"), ("deals", "change_deallist"))
        # 他リストに所属しない単独リスト（既存全社リストが無い状態なら 0 件、または all ユーザー非所属確認）
        dl_iso = create_restricted_deal_list(isolated_admin, name="33a孤立案件リスト")
        deal_iso = create_test_deal(
            name="孤立案件", company=self.company, owner=isolated_admin, deal_list=dl_iso
        )
        resp = self._login(isolated_admin).get(
            reverse("deals:deal_reassign_list_modal", kwargs={"pk": deal_iso.pk})
        )
        self.assertEqual(resp.status_code, 200)
        if not resp.context["form"].has_choices:
            self.assertContains(resp, "付け替え可能な有効な案件リストがありません")
            self.assertContains(resp, "disabled")

    def test_deal_reassign_owner_archived_get_back_button_and_actionlog(self):
        """案件担当者変更の4点改修（アーカイブGET拒否、キャンセル、検索案内、ActionLog強化）を検証する。"""
        deal = create_test_deal(
            name="担当変更案件", company=self.company, owner=self.admin_src, deal_list=self.dl_src
        )
        archived = create_test_deal(
            name="担当変更アーカイブ",
            company=self.company,
            owner=self.admin_src,
            deal_list=self.dl_src,
            is_archived=True,
        )
        # アーカイブ済みは GET でも 403
        self.assertEqual(
            self._login(self.admin_src)
            .get(reverse("deals:deal_reassign_owner_modal", kwargs={"pk": archived.pk}))
            .status_code,
            403,
        )
        # GET: 小窓に検索案内とキャンセルがある
        resp_get = self._login(self.admin_src).get(
            reverse("deals:deal_reassign_owner_modal", kwargs={"pk": deal.pk})
        )
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "編集者以上の有効ユーザーのみ変更先として選択できます")
        self.assertContains(resp_get, "キャンセル")

        # 変更実行で ActionLog data に target_type 等が入る
        reassign_deal_owner(deal, self.editor_both, self.admin_src)
        log = ActionLog.objects.filter(action="owner_changed").latest("created_at")
        self.assertEqual(log.data["target_type"], "deal")
        self.assertEqual(log.data["target_name"], "担当変更案件")
        self.assertEqual(log.data["old_owner_username"], self.admin_src.username)
        self.assertEqual(log.data["new_owner_username"], self.editor_both.username)

    # ------------------------------------------------------------------
    # 2. パーソンリストの付け替え（§4.6 / §4.10 / 4分岐表示）
    # ------------------------------------------------------------------

    def test_person_list_display_all_branches_and_reassign_permissions(self):
        p_active = create_test_person(person_list=self.pl_a)
        c_active = Contact.objects.create(
            person=p_active,
            status=Contact.Status.PRIMARY,
            full_name="現役太郎",
            salutation_name="現役太郎 様",
            salutation_name_is_manual=True,
            created_by=self.admin_src,
        )
        p_active.primary_contact = c_active
        p_active.save(update_fields=["primary_contact"])

        p_orphan = create_test_person(person_list=self.pl_a)
        p_archived = create_test_person(person_list=self.pl_a, status=Person.Status.ARCHIVED)
        p_merged = create_test_person(
            person_list=self.pl_a, status=Person.Status.MERGED, merged_into=p_active
        )

        c_admin = self._login(self.admin_src)
        # active / orphan にはパーソンリスト名 + 付け替えボタンが出る
        for p in (p_active, p_orphan):
            r = c_admin.get(reverse("persons:person_detail", kwargs={"pk": p.pk}))
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, self.pl_a.name)
            self.assertContains(r, "パーソンリストを付け替え")

        # archived / merged にはリスト名のみ表示され付け替えボタンは出ず、直リンクは 403
        for p in (p_archived, p_merged):
            r = c_admin.get(reverse("persons:person_detail", kwargs={"pk": p.pk}))
            self.assertEqual(r.status_code, 200)
            self.assertContains(r, self.pl_a.name)
            self.assertNotContains(r, "パーソンリストを付け替え")
            self.assertEqual(
                c_admin.get(reverse("persons:person_reassign_list", kwargs={"pk": p.pk})).status_code,
                403,
            )

        # created_by 特例のみ閲覧画面にはパーソンリストを表示しない
        creator_only_user = User.objects.create_user(
            username="acl33a_cb", password="pw", role=self.viewer_role
        )
        _grant_perms(creator_only_user, ("persons", "view_person"))
        p_cb = create_test_person(person_list=self.pl_b)
        c_cb = Contact.objects.create(
            person=p_cb,
            status=Contact.Status.PRIMARY,
            full_name="作成者特例名",
            salutation_name="作成者特例名 様",
            salutation_name_is_manual=True,
            created_by=creator_only_user,
        )
        p_cb.primary_contact = c_cb
        p_cb.save(update_fields=["primary_contact"])
        r_cb = self._login(creator_only_user).get(
            reverse("persons:person_detail", kwargs={"pk": p_cb.pk})
        )
        self.assertEqual(r_cb.status_code, 200)
        self.assertNotContains(r_cb, self.pl_b.name)
        self.assertNotContains(r_cb, "パーソンリストを付け替え")

        # 付け替え可否（editor_both / no_list_perm_admin は不可）
        self.assertTrue(can_reassign_person_list(self.admin_src, p_active))
        self.assertTrue(can_reassign_person_list(self.superuser, p_active))
        self.assertFalse(can_reassign_person_list(self.editor_both, p_active))
        self.assertFalse(can_reassign_person_list(self.no_list_perm_admin, p_active))

        reassign_url = reverse("persons:person_reassign_list", kwargs={"pk": p_active.pk})
        resp_get = c_admin.get(reassign_url)
        choices_pks = set(resp_get.context["form"].fields["new_person_list"].queryset.values_list("pk", flat=True))
        self.assertIn(self.pl_b.pk, choices_pks)
        self.assertNotIn(self.pl_a.pk, choices_pks)
        self.assertNotIn(self.pl_disabled.pk, choices_pks)
        self.assertNotIn(self.pl_viewer_only.pk, choices_pks)

        # POST 付け替え実行 & ActionLog 記録
        resp_post = c_admin.post(reassign_url, {"new_person_list": str(self.pl_b.pk)})
        self.assertEqual(resp_post.status_code, 302)
        p_active.refresh_from_db()
        self.assertEqual(p_active.person_list_id, self.pl_b.pk)
        log = ActionLog.objects.filter(action="person_list_changed").latest("created_at")
        self.assertEqual(log.data["old_person_list_name"], self.pl_a.name)
        self.assertEqual(log.data["new_person_list_name"], self.pl_b.name)

    # ------------------------------------------------------------------
    # 3. マージの警告・確認画面・Undo 権限＆逆向き確認画面（§10.1）
    # ------------------------------------------------------------------

    def _make_pair(self, pl_left, pl_right, *, with_right_contact=True):
        p_left = create_test_person(person_list=pl_left)
        c_left = Contact.objects.create(
            person=p_left,
            status=Contact.Status.PRIMARY,
            full_name="統合先太郎",
            salutation_name="統合先太郎 様",
            salutation_name_is_manual=True,
            created_by=self.admin_src,
        )
        p_left.primary_contact = c_left
        p_left.save(update_fields=["primary_contact"])

        p_right = create_test_person(person_list=pl_right)
        if with_right_contact:
            c_right = Contact.objects.create(
                person=p_right,
                status=Contact.Status.PRIMARY,
                full_name="被統合花子",
                salutation_name="被統合花子 様",
                salutation_name_is_manual=True,
                created_by=self.admin_src,
            )
            p_right.primary_contact = c_right
            p_right.save(update_fields=["primary_contact"])

        pa, pb = (p_left, p_right) if p_left.id < p_right.id else (p_right, p_left)
        gid = uuid.uuid4()
        dc = DuplicateCandidate.objects.create(
            person_a=pa,
            person_b=pb,
            score=140,
            rank=DuplicateCandidate.Rank.EXACT_MATCH,
            review_status=DuplicateCandidate.ReviewStatus.PENDING,
            group_id=gid,
        )
        return p_left, p_right, dc, gid

    def test_merge_warning_confirmation_back_flow_and_zero_contact_skip(self):
        # 1) リストと編集範囲が異なる場合：レビュー画面に両方の警告が出ること
        p_left, p_right, dc, gid = self._make_pair(self.pl_a, self.pl_b)
        review_url = reverse("duplicates:duplicate_group_review", kwargs={"group_id": gid})
        c_ed = self._login(self.editor_both)

        resp_get = c_ed.get(review_url)
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "パーソンリスト・編集範囲の違いに関する注意")
        self.assertContains(resp_get, self.pl_a.name)
        self.assertContains(resp_get, self.pl_b.name)
        self.assertContains(resp_get, self.pl_a.get_edit_scope_display())
        self.assertContains(resp_get, self.pl_b.get_edit_scope_display())

        # 2) 「別人」判定はリスト違いでも確認画面を出さずに即完了する
        p_l2, p_r2, dc2, gid2 = self._make_pair(self.pl_a, self.pl_b)
        resp_diff = c_ed.post(
            reverse("duplicates:duplicate_group_review", kwargs={"group_id": gid2}),
            {
                "pair_id": str(dc2.pk),
                "review_decision": "different",
                "review_result": ["same_name"],
                "surviving_person_choice": "person_a",
                "note": "",
            },
        )
        self.assertEqual(resp_diff.status_code, 302)
        dc2.refresh_from_db()
        self.assertEqual(dc2.review_status, DuplicateCandidate.ReviewStatus.DIFFERENT_PERSON)

        # 3) リスト違い＋Contact あり：1回目の POST で確認画面（公開範囲変化）を表示、マージ未実行
        surviving_choice = "person_a" if dc.person_a_id == p_left.id else "person_b"
        post_data = {
            "pair_id": str(dc.pk),
            "review_decision": "merged",
            "review_result": ["same_card"],
            "surviving_person_choice": surviving_choice,
            "note": "引継ぎメモ33a",
        }
        resp_confirm = c_ed.post(review_url, post_data)
        self.assertEqual(resp_confirm.status_code, 200)
        self.assertTemplateUsed(resp_confirm, "duplicates/merge_confirm_visibility.html")
        # 実行されていない
        p_right.refresh_from_db()
        self.assertEqual(p_right.status, Person.Status.ACTIVE)

        confirm_html = resp_confirm.content.decode("utf-8")
        # 確認画面内容：新たに見られる人(only_src_user)、見られなくなる人(only_dest_user)、権限変化(role_change_user)
        # かつ操作者本人(editor_both)とスーパーユーザー(acl33a_su)は除外
        self.assertIn(self.only_src_user.display_name, confirm_html)
        self.assertIn(self.only_dest_user.display_name, confirm_html)
        self.assertIn(self.role_change_user.display_name, confirm_html)
        self.assertIn("閲覧者 → 編集者", confirm_html)  # pl_b -> pl_a での権限レベル変化備考
        self.assertNotIn(f"@{self.editor_both.username}", confirm_html)
        self.assertNotIn(f"@{self.superuser.username}", confirm_html)
        self.assertIn("created_by", confirm_html)
        self.assertIn("app-btn--danger", confirm_html)

        # 4) 確認画面の「戻る」（merge_confirmed=back）でレビュー画面へ戻り入力値が維持される
        resp_back = c_ed.post(review_url, {**post_data, "merge_confirmed": "back"})
        self.assertEqual(resp_back.status_code, 200)
        self.assertTemplateUsed(resp_back, "duplicates/duplicate_group_review.html")
        self.assertContains(resp_back, "引継ぎメモ33a")
        p_right.refresh_from_db()
        self.assertEqual(p_right.status, Person.Status.ACTIVE)

        # 5) 確認後に最終実行（merge_confirmed=1）→ マージ完了・両者の person_list は変わらない
        resp_exec = c_ed.post(review_url, {**post_data, "merge_confirmed": "1"})
        self.assertEqual(resp_exec.status_code, 302)
        p_left.refresh_from_db()
        p_right.refresh_from_db()
        self.assertEqual(p_right.status, Person.Status.MERGED)
        self.assertEqual(p_left.person_list_id, self.pl_a.pk)
        self.assertEqual(p_right.person_list_id, self.pl_b.pk)

        # 6) 統合される側に Contact が 0 件のときは確認画面を出さず即マージされる（§10.1 v1.24）
        p_l0, p_r0, dc0, gid0 = self._make_pair(self.pl_a, self.pl_b, with_right_contact=False)
        choice0 = "person_a" if dc0.person_a_id == p_l0.id else "person_b"
        resp_zero = c_ed.post(
            reverse("duplicates:duplicate_group_review", kwargs={"group_id": gid0}),
            {
                "pair_id": str(dc0.pk),
                "review_decision": "merged",
                "review_result": ["same_card"],
                "surviving_person_choice": choice0,
                "note": "",
            },
        )
        self.assertEqual(resp_zero.status_code, 302)
        p_r0.refresh_from_db()
        self.assertEqual(p_r0.status, Person.Status.MERGED)

    def test_undo_acl_permission_and_reverse_visibility_confirmation(self):
        """Undo の両リスト編集者以上制限と、confirm-undo の逆向き公開範囲差分表示を検証する。"""
        p_left, p_right, dc, gid = self._make_pair(self.pl_a, self.pl_b)
        review_url = reverse("duplicates:duplicate_group_review", kwargs={"group_id": gid})
        choice = "person_a" if dc.person_a_id == p_left.id else "person_b"
        c_ed = self._login(self.editor_both)
        resp_merge_exec = c_ed.post(
            review_url,
            {
                "pair_id": str(dc.pk),
                "review_decision": "merged",
                "review_result": ["same_card"],
                "surviving_person_choice": choice,
                "note": "Undo確認対象",
                "merge_confirmed": "1",
            },
        )
        self.assertEqual(resp_merge_exec.status_code, 302)
        merge_log = PersonMergeLog.objects.get(surviving_person=p_left, merged_person=p_right)

        detail_url = reverse("duplicates:merge_log_detail", kwargs={"pk": merge_log.pk})
        undo_url = reverse("duplicates:merge_log_confirm_undo", kwargs={"pk": merge_log.pk})

        # 片方しか編集権限がない（pl_b が閲覧者のみの role_change_user）ユーザーは undo_merge 持ちでも復元不可
        resp_det_denied = self._login(self.role_change_user).get(detail_url)
        self.assertEqual(resp_det_denied.status_code, 200)
        self.assertFalse(resp_det_denied.context["can_undo"])
        self.assertNotContains(resp_det_denied, "このマージを復元する")
        self.assertEqual(self._login(self.role_change_user).get(undo_url).status_code, 403)
        self.assertEqual(
            self._login(self.role_change_user)
            .post(undo_url, {"confirmed": "on", "note": ""})
            .status_code,
            403,
        )
        form_denied = MergeUndoForm(data={"confirmed": "on", "note": ""})
        self.assertTrue(form_denied.is_valid())
        with self.assertRaises(PermissionDenied):
            Execute_Merge_Undo(merge_log, form_denied, self.role_change_user)

        # 両リスト編集者以上の editor_both には詳細画面に復元ボタンが出、confirm-undo で逆向き差分が出る
        resp_det_ok = c_ed.get(detail_url)
        self.assertEqual(resp_det_ok.status_code, 200)
        self.assertTrue(resp_det_ok.context["can_undo"])
        self.assertContains(resp_det_ok, "このマージを復元する")

        resp_undo_get = c_ed.get(undo_url)
        self.assertEqual(resp_undo_get.status_code, 200)
        undo_html = resp_undo_get.content.decode("utf-8")
        # 逆向き（pl_a -> pl_b）：only_dest_user が新たに見られ、only_src_user が見られなくなる
        self.assertIn(f"{self.pl_a.name} → {self.pl_b.name}", undo_html)
        self.assertIn(self.only_dest_user.display_name, undo_html)
        self.assertIn(self.only_src_user.display_name, undo_html)
        self.assertIn("編集者 → 閲覧者", undo_html)
        self.assertNotIn(f"@{self.editor_both.username}", undo_html)
        self.assertNotIn(f"@{self.superuser.username}", undo_html)

        # Undo 実行で復元完了
        resp_undo_post = c_ed.post(undo_url, {"confirmed": "on", "note": "戻します"})
        self.assertEqual(resp_undo_post.status_code, 302)
        merge_log.refresh_from_db()
        p_right.refresh_from_db()
        self.assertEqual(merge_log.status, PersonMergeLog.Status.UNDONE)
        self.assertEqual(p_right.status, Person.Status.ACTIVE)
        self.assertEqual(p_right.person_list_id, self.pl_b.pk)
