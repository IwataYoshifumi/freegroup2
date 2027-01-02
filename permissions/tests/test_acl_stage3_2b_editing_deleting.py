"""ACL 3-2b（案件・パーソン・コンタクト・名刺・添付の「直せる・削除できる」判定）網羅テスト。"""

from __future__ import annotations

from datetime import date
import json
import shutil
import tempfile
import uuid

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from activities.models import Activity, ActivityList, ActivityPerson, ActivityType, ActivityUser
from attachments.models import Attachment
from attachments.permissions import can_delete_attachment, can_edit_attachment
from cards.models import BusinessCard, OriginalImage
from cards.permissions import (
    can_delete_business_card,
    can_delete_original_image,
    can_edit_business_card,
    can_edit_original_image,
)
from companies.models import Company
from contacts.models import Contact, ContactFieldConfidence
from contacts.services.permissions import can_delete_contact, can_edit_contact
from deals.models import Deal, DealList, DealPerson, DealUser, PersonRole, Stage, UserRole
from deals.permissions import (
    can_archive_deal,
    can_delete_deal,
    can_edit_deal,
    can_reassign_deal_owner,
    can_reassign_deal_primary_person,
    can_view_deal,
)
from deals.services import reassign_deal_owner
from duplicates.forms import MergeForm
from mailings.models import CampaignList, EmailTemplate
from duplicates.services.merge_executor import Execute_Merge_Only
from duplicates.models import DuplicateCandidate, PersonMergeLog
from permissions.admin import AccessScopedAdminMixin
from permissions.models import ACLEntry, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_person_list,
    create_test_activity,
    create_test_deal,
    create_test_person,
)
from persons.models import Person, PersonList
from persons.permissions import (
    can_add_additional_role,
    can_archive_person,
    can_assign_tag_to_person,
    can_delete_person,
    can_edit_person,
)
from quotations.models import (
    DocumentItemType,
    Invoice,
    Quotation,
    QuotationItem,
    TaxCategory,
)
from quotations.permissions import (
    can_edit_invoice,
    can_edit_quotation,
    editable_document_ids_for,
)
from tags.models import Tag, TagAssignment, TagCategory

User = get_user_model()


def _grant_perms(user, *pairs: tuple[str, str]):
    for app_label, codename in pairs:
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=codename)
        )


def _add_acl_user_entry(access_list, user, level: str, order: int):
    ACLEntry.objects.create(
        access_list=access_list,
        order=order,
        permission_level=level,
        target_content_type=ContentType.objects.get_for_model(User),
        target_object_id=str(user.pk),
    )
    AccessListService.rebuild_for_access_list(access_list)


def _empty_sns_post():
    return {
        "sns-TOTAL_FORMS": "0",
        "sns-INITIAL_FORMS": "0",
        "sns-MIN_NUM_FORMS": "0",
        "sns-MAX_NUM_FORMS": "1000",
    }


class AclStage32bEditingAndDeletingTests(TestCase):
    """ACL 3-2b の編集・削除・参加者追加・担当者変更・マージ・Admin の一括検証。"""

    @classmethod
    def setUpTestData(cls):
        cls.viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})

        cls.superuser = User.objects.create_superuser(
            username="acl32b_su", email="su32b@example.jp", password="pw"
        )
        cls.acl_admin = User.objects.create_user(
            username="acl32b_admin",
            last_name="管理",
            first_name="太郎",
            email="admin32b@example.jp",
            password="pw",
            role=cls.viewer_role,
        )
        cls.editor_owner = User.objects.create_user(
            username="acl32b_ed_owner",
            last_name="編集",
            first_name="一郎",
            email="ed1@example.jp",
            password="pw",
            role=cls.viewer_role,
        )
        cls.editor_other = User.objects.create_user(
            username="acl32b_ed_other",
            last_name="編集",
            first_name="二郎",
            email="ed2@example.jp",
            password="pw",
            role=cls.viewer_role,
        )
        cls.viewer_user = User.objects.create_user(
            username="acl32b_viewer",
            last_name="閲覧",
            first_name="花子",
            email="viewer32b@example.jp",
            password="pw",
            role=cls.viewer_role,
        )
        cls.outsider = User.objects.create_user(
            username="acl32b_outsider",
            last_name="部外",
            first_name="三郎",
            email="out32b@example.jp",
            password="pw",
            role=cls.viewer_role,
        )

        # 全メンバーに機能権限を付与（ACL のみで可否を切り分けるため。delete_attachment は付与しない）
        common_perms = (
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("deals", "delete_deal"),
            ("persons", "view_person"),
            ("persons", "change_person"),
            ("persons", "delete_person"),
            ("persons", "merge_person"),
            ("contacts", "view_contact"),
            ("contacts", "add_contact"),
            ("contacts", "change_contact"),
            ("contacts", "delete_contact"),
            ("cards", "view_businesscard"),
            ("cards", "change_businesscard"),
            ("cards", "delete_businesscard"),
            ("cards", "view_originalimage"),
            ("cards", "change_originalimage"),
            ("cards", "delete_originalimage"),
            ("activities", "view_activity"),
            ("activities", "change_activity"),
            ("quotations", "view_quotation"),
            ("quotations", "change_quotation"),
            ("quotations", "view_invoice"),
            ("quotations", "change_invoice"),
            ("tags", "assign_tag"),
            ("attachments", "view_attachment"),
            ("attachments", "change_attachment"),
        )
        for u in (cls.acl_admin, cls.editor_owner, cls.editor_other, cls.viewer_user):
            _grant_perms(u, *common_perms)
        # viewer_user には旧特権を明示付与して無効化を実証する
        _grant_perms(
            cls.viewer_user,
            ("deals", "view_all_deals"),
            ("deals", "edit_all_deals"),
            ("contacts", "edit_all_contacts"),
        )

        cls.company = Company.objects.create(organization="株式会社3-2b検証")

        # 3種の edit_scope を持つ限定 DealList
        cls.dl_creator_only = create_restricted_deal_list(
            cls.acl_admin, name="32b_creator_only", edit_scope=DealList.EditScope.CREATOR_ONLY
        )
        cls.dl_participants = create_restricted_deal_list(
            cls.acl_admin,
            name="32b_participants",
            edit_scope=DealList.EditScope.CREATOR_AND_PARTICIPANTS,
        )
        cls.dl_all_editors = create_restricted_deal_list(
            cls.acl_admin, name="32b_all_editors", edit_scope=DealList.EditScope.ALL_EDITORS
        )
        for dl in (cls.dl_creator_only, cls.dl_participants, cls.dl_all_editors):
            _add_acl_user_entry(dl.access_list, cls.editor_owner, AclPermissionLevel.EDITOR, 10)
            _add_acl_user_entry(dl.access_list, cls.editor_other, AclPermissionLevel.EDITOR, 20)
            _add_acl_user_entry(dl.access_list, cls.viewer_user, AclPermissionLevel.VIEWER, 30)

        cls.deal_co = create_test_deal(
            name="CO案件", company=cls.company, owner=cls.editor_owner, deal_list=cls.dl_creator_only
        )
        DealUser.objects.create(
            deal=cls.deal_co, user=cls.editor_other, role=UserRole.SUPPORT, can_edit=True
        )
        cls.deal_part = create_test_deal(
            name="Part案件", company=cls.company, owner=cls.editor_owner, deal_list=cls.dl_participants
        )
        DealUser.objects.create(
            deal=cls.deal_part, user=cls.editor_other, role=UserRole.SUPPORT, can_edit=True
        )
        DealUser.objects.create(
            deal=cls.deal_part, user=cls.viewer_user, role=UserRole.SUPPORT, can_edit=True
        )
        cls.deal_all = create_test_deal(
            name="All案件", company=cls.company, owner=cls.editor_owner, deal_list=cls.dl_all_editors
        )

        # 2種の edit_scope を持つ限定 PersonList
        cls.pl_creator_only = create_restricted_person_list(
            cls.acl_admin,
            name="32b_pl_creator_only",
            edit_scope=PersonList.EditScope.CREATOR_ONLY,
        )
        cls.pl_all_editors = create_restricted_person_list(
            cls.acl_admin,
            name="32b_pl_all_editors",
            edit_scope=PersonList.EditScope.ALL_EDITORS,
        )
        for pl in (cls.pl_creator_only, cls.pl_all_editors):
            _add_acl_user_entry(pl.access_list, cls.editor_owner, AclPermissionLevel.EDITOR, 10)
            _add_acl_user_entry(pl.access_list, cls.editor_other, AclPermissionLevel.EDITOR, 20)
            _add_acl_user_entry(pl.access_list, cls.viewer_user, AclPermissionLevel.VIEWER, 30)

        cls.person_co = create_test_person(person_list=cls.pl_creator_only)
        cls.contact_co_owner = Contact.objects.create(
            person=cls.person_co,
            status=Contact.Status.PRIMARY,
            full_name="CO太郎",
            salutation_name="CO太郎 様",
            salutation_name_is_manual=True,
            created_by=cls.editor_owner,
            managed_by=cls.viewer_user,
        )
        cls.person_co.primary_contact = cls.contact_co_owner
        cls.person_co.save(update_fields=["primary_contact"])

        cls.person_all = create_test_person(person_list=cls.pl_all_editors)
        cls.contact_all = Contact.objects.create(
            person=cls.person_all,
            status=Contact.Status.PRIMARY,
            full_name="All花子",
            salutation_name="All花子 様",
            salutation_name_is_manual=True,
            created_by=cls.editor_owner,
        )
        cls.person_all.primary_contact = cls.contact_all
        cls.person_all.save(update_fields=["primary_contact"])

        cls.tag_cat = TagCategory.objects.create(name="32bカテゴリ")
        cls.tag = Tag.objects.create(name="32bタグ", category=cls.tag_cat, created_by=cls.acl_admin)
        cls.tax10 = TaxCategory.objects.get(is_default=True)

    def _login(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_deal_edit_scope_matrix_and_functional_and_is_disabled(self):
        """案件の edit_scope 3種、機能権限 AND、is_disabled 無関係、旧特権無効を検証する。"""
        # creator_only: owner と ACL 管理者のみ可、can_edit=True の参加者でも非 owner は不可
        self.assertTrue(can_edit_deal(self.acl_admin, self.deal_co))
        self.assertTrue(can_edit_deal(self.editor_owner, self.deal_co))
        self.assertFalse(can_edit_deal(self.editor_other, self.deal_co))
        self.assertFalse(can_edit_deal(self.viewer_user, self.deal_co))
        self.assertFalse(can_edit_deal(self.outsider, self.deal_co))

        # creator_and_participants: owner / can_edit=True の編集者 / ACL 管理者は可、viewer は不可
        self.assertTrue(can_edit_deal(self.acl_admin, self.deal_part))
        self.assertTrue(can_edit_deal(self.editor_owner, self.deal_part))
        self.assertTrue(can_edit_deal(self.editor_other, self.deal_part))
        self.assertFalse(can_edit_deal(self.viewer_user, self.deal_part))

        # DealUser.can_edit=False にすると不可に戻る
        du = DealUser.objects.get(deal=self.deal_part, user=self.editor_other)
        du.can_edit = False
        du.save(update_fields=["can_edit"])
        self.assertFalse(can_edit_deal(self.editor_other, self.deal_part))

        # all_editors: 編集者以上は全員可、閲覧者（旧特権 edit_all_deals 持ち）は不可
        self.assertTrue(can_edit_deal(self.editor_other, self.deal_all))
        self.assertFalse(can_edit_deal(self.viewer_user, self.deal_all))
        self.assertFalse(can_view_deal(self.outsider, self.deal_all))

        # 機能権限 deals.change_deal なし → 編集者・ACL 管理者でも False、スーパーユーザーのみ True
        no_change_admin = User.objects.create_user(
            username="acl32b_noc_admin", password="pw", role=self.viewer_role
        )
        _grant_perms(no_change_admin, ("deals", "view_deal"))
        _add_acl_user_entry(
            self.dl_all_editors.access_list, no_change_admin, AclPermissionLevel.ADMIN, 5
        )
        self.assertFalse(can_edit_deal(no_change_admin, self.deal_all))
        self.assertTrue(can_edit_deal(self.superuser, self.deal_co))

        # リストを無効化（is_disabled=True）しても既存案件の編集可否には影響しない（§4.5）
        self.dl_all_editors.is_disabled = True
        self.dl_all_editors.save(update_fields=["is_disabled"])
        try:
            self.assertTrue(can_edit_deal(self.editor_other, self.deal_all))
        finally:
            self.dl_all_editors.is_disabled = False
            self.dl_all_editors.save(update_fields=["is_disabled"])

    def test_deal_ui_buttons_hidden_and_direct_post_403_for_non_editors(self):
        """案件詳細・操作URLで閲覧のみの人はボタン非表示かつ直接 POST で 403 になる。"""
        # viewer_user は deal_all を閲覧できるが編集不可
        resp_v = self._login(self.viewer_user).get(
            reverse("deals:deal_detail", kwargs={"pk": self.deal_all.pk})
        )
        self.assertEqual(resp_v.status_code, 200)
        html_v = resp_v.content.decode("utf-8")
        self.assertNotIn("案件を編集", html_v)
        self.assertNotIn('data-target="dealArchiveModal"', html_v)
        self.assertNotIn("案件オーナーを変更", html_v)
        self.assertNotIn("案件関係者（社外）を管理・追加", html_v)
        self.assertNotIn("案件関係者（社内）を管理・追加", html_v)

        c_viewer = self._login(self.viewer_user)
        for url in (
            reverse("deals:deal_update", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_close", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_archive", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_unarchive", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_reassign_owner_modal", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_reassign_primary_person", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_change_stage", kwargs={"pk": self.deal_all.pk}),
            reverse("deals:deal_add_user", kwargs={"pk": self.deal_all.pk}),
        ):
            self.assertEqual(c_viewer.post(url, {}).status_code, 403, f"expected 403 on {url}")

        # editor_other（非 owner）は deal_all をアーカイブ・主担当変更はできるが、担当者(owner)付け替えは不可（§4.14.1）
        self.assertTrue(can_archive_deal(self.editor_other, self.deal_all))
        self.assertTrue(can_reassign_deal_primary_person(self.editor_other, self.deal_all))
        self.assertFalse(can_reassign_deal_owner(self.editor_other, self.deal_all))
        self.assertEqual(
            self._login(self.editor_other)
            .post(reverse("deals:deal_reassign_owner_modal", kwargs={"pk": self.deal_all.pk}), {})
            .status_code,
            403,
        )

    def test_deal_participant_add_and_owner_reassignment_rules(self):
        """§4.16 参加者追加の閲覧権限チェック・ACL管理者案内と §4.14.1 担当者付け替え制限。"""
        manage_url = reverse("deals:deal_users_manage", kwargs={"pk": self.deal_all.pk})
        c_owner = self._login(self.editor_owner)

        # 検索画面に常設のACL管理者案内と管理者の表示名が出ること、候補は閲覧者以上のみで outsider は出ないこと
        resp_search = c_owner.get(manage_url, {"q": "acl32b"})
        self.assertEqual(resp_search.status_code, 200)
        body = resp_search.content.decode("utf-8")
        self.assertIn("アクセスリスト（ACL）への追加を依頼してください", body)
        self.assertIn(self.acl_admin.display_name, body)
        candidate_ids = {u.pk for u in resp_search.context["candidate_users"]}
        self.assertIn(self.viewer_user.pk, candidate_ids)
        self.assertNotIn(self.outsider.pk, candidate_ids)

        # outsider を直接 POST で参加者追加しても拒否され DB に保存されない
        add_url = reverse("deals:deal_add_user", kwargs={"pk": self.deal_all.pk})
        c_owner.post(
            add_url,
            {"user": str(self.outsider.pk), "role": UserRole.SUPPORT, "can_edit": ""},
        )
        self.assertFalse(DealUser.objects.filter(deal=self.deal_all, user=self.outsider).exists())

        # viewer_user は閲覧者以上なので追加成功
        c_owner.post(
            add_url,
            {"user": str(self.viewer_user.pk), "role": UserRole.SUPPORT, "can_edit": ""},
        )
        self.assertTrue(DealUser.objects.filter(deal=self.deal_all, user=self.viewer_user).exists())

        # §4.14.1 担当者(owner)付け替え：移譲先が閲覧者のみ / 部外者は拒否（Service ＆ Form 両方）
        with self.assertRaises(ValidationError):
            reassign_deal_owner(self.deal_all, self.viewer_user, user=self.editor_owner)
        with self.assertRaises(ValidationError):
            reassign_deal_owner(self.deal_all, self.outsider, user=self.acl_admin)

        reassign_url = reverse("deals:deal_reassign_owner_modal", kwargs={"pk": self.deal_all.pk})
        search_url = reverse(
            "deals:deal_reassign_owner_modal_search", kwargs={"pk": self.deal_all.pk}
        )
        resp_q = c_owner.get(search_url, {"q": "acl32b"})
        reassign_candidates = {int(row["id"]) for row in resp_q.json()["results"]}
        self.assertIn(self.editor_other.pk, reassign_candidates)
        self.assertNotIn(self.viewer_user.pk, reassign_candidates)
        self.assertNotIn(self.outsider.pk, reassign_candidates)

        # 新担当者 POST に viewer_user を直打ちしてもフォーム検証で拒否され owner は変わらない
        c_owner.post(reassign_url, {"new_owner": str(self.viewer_user.pk)})
        self.deal_all.refresh_from_db()
        self.assertEqual(self.deal_all.owner_id, self.editor_owner.pk)

        # 旧担当者が閲覧者へ降格されると、自分自身の付け替え権限も失う（§4.14.1）
        downgrade_dl = create_restricted_deal_list(
            self.acl_admin, name="32b_downgrade", edit_scope=DealList.EditScope.ALL_EDITORS
        )
        _add_acl_user_entry(
            downgrade_dl.access_list, self.editor_owner, AclPermissionLevel.VIEWER, 10
        )
        d_down = create_test_deal(
            name="降格案件", company=self.company, owner=self.editor_owner, deal_list=downgrade_dl
        )
        self.assertFalse(can_reassign_deal_owner(self.editor_owner, d_down))
        self.assertTrue(can_reassign_deal_owner(self.acl_admin, d_down))

    def test_person_contact_tag_and_additional_role_rules(self):
        """パーソン編集範囲（all_editors / creator_only）、Contact.created_by 特例、タグ・別肩書・削除判定を検証する。"""
        # creator_only PersonList: ACL 管理者のみ Person 本体操作可（editor_owner/editor_other/viewer は不可）
        self.assertTrue(can_edit_person(self.acl_admin, self.person_co))
        self.assertFalse(can_edit_person(self.editor_owner, self.person_co))
        self.assertFalse(can_archive_person(self.editor_owner, self.person_co))
        self.assertFalse(can_add_additional_role(self.editor_owner, self.person_co))
        self.assertFalse(can_assign_tag_to_person(self.editor_owner, self.person_co))

        # Contact.created_by 特例：created_by 本人は creator_only リストでもその Contact のみ編集可（§8.3.4）
        self.assertTrue(can_edit_contact(self.editor_owner, self.contact_co_owner))
        self.assertTrue(can_edit_contact(self.acl_admin, self.contact_co_owner))
        self.assertFalse(can_edit_contact(self.editor_other, self.contact_co_owner))
        # managed_by + edit_all_contacts だけの viewer_user は編集不可
        self.assertFalse(can_edit_contact(self.viewer_user, self.contact_co_owner))

        # 削除（§4.15）：ACL 管理者 or スーパーユーザーのみ（created_by や通常編集者は削除不可）
        self.assertTrue(can_delete_person(self.acl_admin, self.person_co))
        self.assertTrue(can_delete_contact(self.acl_admin, self.contact_co_owner))
        self.assertTrue(can_delete_person(self.superuser, self.person_all))
        self.assertFalse(can_delete_person(self.editor_owner, self.person_all))
        self.assertFalse(can_delete_contact(self.editor_owner, self.contact_co_owner))

        # 画面 UI（editor_owner が person_co を見た場合：別肩書追加・アーカイブ・タグ編集ボタンは出ない）
        resp_co = self._login(self.editor_owner).get(
            reverse("persons:person_detail", kwargs={"pk": self.person_co.pk})
        )
        self.assertEqual(resp_co.status_code, 200)
        html_co = resp_co.content.decode("utf-8")
        self.assertNotIn("別肩書を追加", html_co)
        self.assertNotIn("アーカイブ化", html_co)
        self.assertNotIn("js-person-tag-edit-toggle", html_co)
        # 一方 Contact.created_by 特例で主コンタクトの修正鉛筆は出る
        self.assertIn("主コンタクトを修正", html_co)

        # 直接 POST は 403
        c_ed = self._login(self.editor_owner)
        self.assertEqual(
            c_ed.post(reverse("persons:person_archive", kwargs={"pk": self.person_co.pk})).status_code,
            403,
        )
        self.assertEqual(
            c_ed.get(
                reverse("persons:person_add_additional_role", kwargs={"pk": self.person_co.pk})
            ).status_code,
            403,
        )
        self.assertEqual(
            c_ed.post(
                reverse("tags:tag_assign"),
                data=json.dumps({"person_id": str(self.person_co.pk), "tag_id": str(self.tag.pk)}),
                content_type="application/json",
            ).status_code,
            403,
        )
        # 一括タグ付与でも creator_only の他編集者不可パーソンは無視される
        c_ed.post(
            reverse("tags:bulk_tagging"),
            {"person_ids": [str(self.person_co.pk), str(self.person_all.pk)], "tag_ids": [str(self.tag.pk)]},
        )
        self.assertFalse(TagAssignment.objects.filter(person=self.person_co, tag=self.tag).exists())
        self.assertTrue(TagAssignment.objects.filter(person=self.person_all, tag=self.tag).exists())

        # all_editors PersonList では editor_other も別肩書追加・タグ・アーカイブ可、viewer は不可
        self.assertTrue(can_edit_person(self.editor_other, self.person_all))
        self.assertTrue(can_add_additional_role(self.editor_other, self.person_all))
        self.assertTrue(can_assign_tag_to_person(self.editor_other, self.person_all))
        self.assertFalse(can_edit_person(self.viewer_user, self.person_all))
        self.assertFalse(can_add_additional_role(self.viewer_user, self.person_all))
        self.assertFalse(can_assign_tag_to_person(self.viewer_user, self.person_all))

    def test_quotation_invoice_editable_document_ids_align_with_deal(self):
        """見積・請求の編集可否と editable_document_ids_for が案件と連動し、document_admin も ACL なしで編集不可・edit_all_deals 無視を検証する（4-2）。"""
        q_all = Quotation.objects.create(
            deal=self.deal_all,
            number="Q-32B-1",
            company=self.company,
            title="連動見積",
            issued_on=date(2026, 12, 1),
            owner=self.editor_owner,
            created_by=self.editor_owner,
        )
        inv_all = Invoice.objects.create(
            deal=self.deal_all,
            number="INV-32B-1",
            company=self.company,
            title="連動請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.editor_owner,
            created_by=self.editor_owner,
        )
        q_co = Quotation.objects.create(
            deal=self.deal_co,
            number="Q-32B-2",
            company=self.company,
            title="CO見積",
            issued_on=date(2026, 12, 1),
            owner=self.editor_owner,
            created_by=self.editor_owner,
        )

        # editor_other: all_editors は可、creator_only は不可
        self.assertTrue(can_edit_quotation(self.editor_other, q_all))
        self.assertTrue(can_edit_invoice(self.editor_other, inv_all))
        self.assertFalse(can_edit_quotation(self.editor_other, q_co))
        self.assertEqual(
            editable_document_ids_for(self.editor_other, [q_all, q_co], "quotations.change_quotation"),
            {q_all.pk},
        )
        # viewer_user（edit_all_deals 保持・閲覧のみ）は不可
        self.assertFalse(can_edit_quotation(self.viewer_user, q_all))
        self.assertEqual(
            editable_document_ids_for(self.viewer_user, [q_all, q_co], "quotations.change_quotation"),
            set(),
        )
        # document_admin でも ACL 権限がなければ編集不可（4-2 でバイパス廃止）
        doc_admin = User.objects.create_user(
            username="acl32b_docadmin", password="pw", role=self.viewer_role
        )
        doc_admin.groups.add(Group.objects.get(name="document_admin"))
        self.assertFalse(can_edit_quotation(doc_admin, q_co))

    def test_attachment_deletion_delegates_to_parent_without_delete_attachment_perm(self):
        """添付ファイル削除（案件/活動/見積/請求/明細）：親を直せる人は attachments.delete_attachment 不要、自動生成PDFは不可。"""
        tmp_dir = tempfile.mkdtemp(prefix="fg2_32b_att_")
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

        with override_settings(PROTECTED_MEDIA_ROOT=tmp_dir):
            act = create_test_activity(
                deal=self.deal_all,
                activity_type=ActivityType.EMAIL,
                occurred_at=timezone.now(),
                user=self.editor_owner,
                created_by=self.editor_owner,
            )
            q = Quotation.objects.create(
                deal=self.deal_all,
                number="Q-ATT-1",
                company=self.company,
                title="添付見積",
                issued_on=date(2026, 12, 1),
                owner=self.editor_owner,
                created_by=self.editor_owner,
            )
            q_item = QuotationItem.objects.create(
                quotation=q,
                sort_order=1,
                item_type=DocumentItemType.DETAIL,
                name="明細",
                tax_category=self.tax10,
            )
            inv = Invoice.objects.create(
                deal=self.deal_all,
                number="INV-ATT-1",
                company=self.company,
                title="添付請求",
                issued_on=date(2026, 12, 1),
                transaction_on=date(2026, 12, 1),
                owner=self.editor_owner,
                created_by=self.editor_owner,
            )

            att_deal = Attachment.objects.create(
                deal=self.deal_all,
                file=ContentFile(b"d", name="d.pdf"),
                original_filename="d.pdf",
                uploaded_by=self.editor_owner,
            )
            att_act = Attachment.objects.create(
                activity=act,
                file=ContentFile(b"a", name="a.pdf"),
                original_filename="a.pdf",
                uploaded_by=self.editor_owner,
            )
            att_q = Attachment.objects.create(
                quotation=q,
                file=ContentFile(b"q", name="q.pdf"),
                original_filename="q.pdf",
                uploaded_by=self.editor_owner,
            )
            att_qi = Attachment.objects.create(
                quotation_item=q_item,
                file=ContentFile(b"qi", name="qi.pdf"),
                original_filename="qi.pdf",
                uploaded_by=self.editor_owner,
            )
            att_inv = Attachment.objects.create(
                invoice=inv,
                file=ContentFile(b"i", name="i.pdf"),
                original_filename="i.pdf",
                uploaded_by=self.editor_owner,
            )
            att_auto = Attachment.objects.create(
                quotation=q,
                file=ContentFile(b"auto", name="auto.pdf"),
                original_filename="auto.pdf",
                uploaded_by=self.editor_owner,
                auto_generated_kind=Attachment.AutoGeneratedKind.QUOTATION_FINALIZED,
            )

            self.assertFalse(self.editor_other.has_perm("attachments.delete_attachment"))
            self.assertFalse(self.editor_owner.has_perm("attachments.delete_attachment"))
            for att in (att_deal, att_q, att_qi, att_inv):
                self.assertTrue(can_delete_attachment(self.editor_other, att))
                self.assertFalse(can_delete_attachment(self.viewer_user, att))
            # 活動添付は現在の活動の編集判定（user/created_by/activity_users）に連動する
            self.assertTrue(can_delete_attachment(self.editor_owner, att_act))
            self.assertFalse(can_delete_attachment(self.editor_other, att_act))
            self.assertFalse(can_delete_attachment(self.viewer_user, att_act))
            self.assertFalse(can_delete_attachment(self.superuser, att_auto))
            self.assertFalse(can_delete_attachment(self.editor_owner, att_auto))

            # AttachmentDeleteView: delete_attachment なしでも削除可（viewer は 403、自動生成 PDF は 403）
            self.assertEqual(
                self._login(self.viewer_user)
                .post(reverse("attachments:attachment_delete", kwargs={"pk": att_deal.pk}))
                .status_code,
                403,
            )
            self.assertEqual(
                self._login(self.superuser)
                .post(reverse("attachments:attachment_delete", kwargs={"pk": att_auto.pk}))
                .status_code,
                403,
            )
            resp_del = self._login(self.editor_other).post(
                reverse("attachments:attachment_delete", kwargs={"pk": att_deal.pk})
            )
            self.assertEqual(resp_del.status_code, 302)
            self.assertFalse(Attachment.objects.filter(pk=att_deal.pk).exists())

    def test_cards_and_original_image_edit_delete_rules(self):
        """名刺・元画像の変更/削除判定と CardEditView / CardDeleteView 403 ガードを検証する。"""
        oi = OriginalImage.objects.create(
            user=self.editor_owner,
            uploaded_person_list=self.pl_creator_only,
            status=OriginalImage.STATUS_EXTRACTED,
        )
        bc_unlinked = BusinessCard.objects.create(
            original_image=oi,
            card_index=0,
            ocr_result=BusinessCard.OcrResult.NOT_BUSINESS_CARD,
        )
        bc_linked = BusinessCard.objects.create(
            original_image=oi,
            card_index=1,
            ocr_result=BusinessCard.OcrResult.BUSINESS_CARD,
        )
        c_linked = Contact.objects.create(
            person=self.person_co,
            business_card=bc_linked,
            status=Contact.Status.ACTIVE,
            full_name="BC紐付",
            salutation_name="BC紐付 様",
            salutation_name_is_manual=True,
            created_by=self.editor_owner,
        )
        # reverse OneToOne キャッシュクリアのため再取得
        bc_linked = BusinessCard.objects.select_related("contact__person__person_list").get(
            pk=bc_linked.pk
        )

        # 元画像と未リンク BC：アップロード者本人・スーパーユーザーのみ変更/削除可
        self.assertTrue(can_edit_original_image(self.editor_owner, oi))
        self.assertTrue(can_delete_original_image(self.editor_owner, oi))
        self.assertFalse(can_edit_original_image(self.acl_admin, oi))
        self.assertFalse(can_delete_original_image(self.acl_admin, oi))
        self.assertTrue(can_edit_original_image(self.superuser, oi))

        self.assertTrue(can_edit_business_card(self.editor_owner, bc_unlinked))
        self.assertTrue(can_delete_business_card(self.editor_owner, bc_unlinked))
        self.assertFalse(can_edit_business_card(self.acl_admin, bc_unlinked))
        self.assertFalse(can_delete_business_card(self.acl_admin, bc_unlinked))

        # Contact ありの BC 削除：PersonList の ACL 管理者・スーパーユーザーのみ（作成者でも不可）
        self.assertTrue(can_delete_business_card(self.acl_admin, bc_linked))
        self.assertTrue(can_delete_business_card(self.superuser, bc_linked))
        self.assertFalse(can_delete_business_card(self.editor_owner, bc_linked))
        # View ガード：未リンク BC を他者が編集・削除しようとすると 403
        self.assertEqual(
            self._login(self.editor_other)
            .get(reverse("cards:card_edit", kwargs={"pk": bc_unlinked.pk}))
            .status_code,
            403,
        )
        self.assertEqual(
            self._login(self.editor_other)
            .post(reverse("cards:card_delete", kwargs={"pk": bc_unlinked.pk}))
            .status_code,
            403,
        )
        self.assertEqual(c_linked.person_id, self.person_co.pk)

    def test_merge_execution_requires_editor_on_both_lists_independent_of_edit_scope(self):
        """§10.3：マージ実行は両方の PersonList で編集者以上が必要（creator_only でも編集者なら可、閲覧者なら 403）。"""
        pl_a = create_restricted_person_list(
            self.acl_admin, name="32b_merge_a", edit_scope=PersonList.EditScope.CREATOR_ONLY
        )
        pl_b = create_restricted_person_list(
            self.acl_admin, name="32b_merge_b", edit_scope=PersonList.EditScope.CREATOR_ONLY
        )
        # editor_other は両方 EDITOR、half_user は pl_a のみ VIEWER / pl_b は EDITOR
        half_user = User.objects.create_user(
            username="acl32b_half", password="pw", role=self.viewer_role
        )
        _grant_perms(
            half_user,
            ("persons", "view_person"),
            ("persons", "merge_person"),
        )
        _add_acl_user_entry(pl_a.access_list, self.editor_other, AclPermissionLevel.EDITOR, 10)
        _add_acl_user_entry(pl_b.access_list, self.editor_other, AclPermissionLevel.EDITOR, 10)
        _add_acl_user_entry(pl_a.access_list, half_user, AclPermissionLevel.VIEWER, 20)
        _add_acl_user_entry(pl_b.access_list, half_user, AclPermissionLevel.EDITOR, 20)

        p_a = create_test_person(person_list=pl_a)
        c_a = Contact.objects.create(
            person=p_a, status=Contact.Status.PRIMARY, full_name="重複A",
            salutation_name="重複A 様", salutation_name_is_manual=True, created_by=self.acl_admin,
        )
        p_a.primary_contact = c_a
        p_a.save(update_fields=["primary_contact"])

        p_b = create_test_person(person_list=pl_b)
        c_b = Contact.objects.create(
            person=p_b, status=Contact.Status.PRIMARY, full_name="重複B",
            salutation_name="重複B 様", salutation_name_is_manual=True, created_by=self.acl_admin,
        )
        p_b.primary_contact = c_b
        p_b.save(update_fields=["primary_contact"])

        pa, pb = (p_a, p_b) if p_a.id < p_b.id else (p_b, p_a)
        gid = uuid.uuid4()
        dc = DuplicateCandidate.objects.create(
            person_a=pa,
            person_b=pb,
            score=140,
            rank=DuplicateCandidate.Rank.EXACT_MATCH,
            review_status=DuplicateCandidate.ReviewStatus.PENDING,
            group_id=gid,
        )

        # half_user（片方が閲覧者）はレビュー GET で確定ボタン非表示、POST/Service は PermissionDenied/403
        review_url = reverse("duplicates:duplicate_group_review", kwargs={"group_id": gid})
        resp_half_get = self._login(half_user).get(review_url)
        self.assertEqual(resp_half_get.status_code, 200)
        self.assertFalse(resp_half_get.context["can_execute_merge"])
        self.assertContains(resp_half_get, "両方のパーソンリストの編集権限がないため確定できません")
        self.assertNotContains(resp_half_get, ">決定</button>")

        post_data = {
            "pair_id": str(dc.pk),
            "review_decision": "merged",
            "review_result": ["same_card"],
            "surviving_person_choice": "person_a",
            "note": "",
        }
        self.assertEqual(self._login(half_user).post(review_url, post_data).status_code, 403)

        form = MergeForm(
            candidate=dc, surviving_person=pa, merged_person=pb, data=post_data
        )
        self.assertTrue(form.is_valid(), form.errors)
        with self.assertRaises(PermissionDenied):
            Execute_Merge_Only(dc, pa, pb, form, half_user)

        # editor_other（両方が creator_only でも両方 EDITOR）はマージ実行可
        Execute_Merge_Only(dc, pa, pb, form, self.editor_other)
        dc.refresh_from_db()
        self.assertEqual(dc.review_status, DuplicateCandidate.ReviewStatus.MERGED)

    def test_django_admin_change_and_delete_permissions(self):
        """Django Admin（§4.17）：全 ACL 対象モデル＋AttachmentAdmin が編集・削除・一括削除で同じ判定を通す。"""
        expected_scoped_models = {
            Deal,
            DealPerson,
            DealUser,
            DealList,
            Person,
            PersonList,
            Contact,
            ContactFieldConfidence,
            OriginalImage,
            BusinessCard,
            DuplicateCandidate,
            PersonMergeLog,
            Attachment,
            Activity,
            ActivityPerson,
            ActivityUser,
            ActivityList,
            EmailTemplate,
            CampaignList,
        }
        for model in expected_scoped_models:
            ma = admin.site._registry[model]
            self.assertIsInstance(ma, AccessScopedAdminMixin)

        for u in (self.acl_admin, self.editor_other, self.viewer_user):
            u.is_staff = True
            u.save(update_fields=["is_staff"])

        rf = RequestFactory()
        req_admin = rf.get("/admin/")
        req_admin.user = self.acl_admin
        req_ed = rf.get("/admin/")
        req_ed.user = self.editor_other
        req_view = rf.get("/admin/")
        req_view.user = self.viewer_user
        req_su = rf.get("/admin/")
        req_su.user = self.superuser

        deal_admin = admin.site._registry[Deal]
        self.assertTrue(deal_admin.has_change_permission(req_ed, self.deal_all))
        self.assertFalse(deal_admin.has_change_permission(req_ed, self.deal_co))
        self.assertFalse(deal_admin.has_delete_permission(req_ed, self.deal_all))
        self.assertTrue(deal_admin.has_delete_permission(req_admin, self.deal_all))
        self.assertFalse(deal_admin.has_change_permission(req_view, self.deal_all))
        with self.assertRaises(PermissionDenied):
            deal_admin.delete_queryset(req_ed, Deal.objects.filter(pk=self.deal_all.pk))

        person_admin = admin.site._registry[Person]
        self.assertFalse(person_admin.has_change_permission(req_ed, self.person_co))
        self.assertTrue(person_admin.has_change_permission(req_ed, self.person_all))
        self.assertFalse(person_admin.has_delete_permission(req_ed, self.person_all))
        self.assertTrue(person_admin.has_delete_permission(req_admin, self.person_all))

        contact_admin = admin.site._registry[Contact]
        self.assertFalse(contact_admin.has_change_permission(req_ed, self.contact_co_owner))
        self.assertTrue(contact_admin.has_change_permission(req_admin, self.contact_co_owner))
        self.assertFalse(contact_admin.has_delete_permission(req_ed, self.contact_all))
        self.assertTrue(contact_admin.has_delete_permission(req_admin, self.contact_all))

        tmp_dir = tempfile.mkdtemp(prefix="fg2_32b_adm_")
        self.addCleanup(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))
        with override_settings(PROTECTED_MEDIA_ROOT=tmp_dir):
            att_all = Attachment.objects.create(
                deal=self.deal_all,
                file=ContentFile(b"adm", name="adm.pdf"),
                original_filename="adm.pdf",
                uploaded_by=self.editor_owner,
            )
            att_auto = Attachment.objects.create(
                deal=self.deal_all,
                file=ContentFile(b"auto", name="auto_adm.pdf"),
                original_filename="auto_adm.pdf",
                uploaded_by=self.editor_owner,
                auto_generated_kind=Attachment.AutoGeneratedKind.QUOTATION_FINALIZED,
            )
            att_admin = admin.site._registry[Attachment]
            # AttachmentAdmin: get_queryset 絞り込み + delete_attachment 不要で親編集者削除可 + 自動生成不可
            self.assertIn(att_all, list(att_admin.get_queryset(req_ed)))
            self.assertTrue(att_admin.has_delete_permission(req_ed, att_all))
            self.assertFalse(att_admin.has_delete_permission(req_view, att_all))
            self.assertFalse(att_admin.has_delete_permission(req_su, att_auto))
            with self.assertRaises(PermissionDenied):
                att_admin.delete_queryset(req_ed, Attachment.objects.filter(pk__in=[att_all.pk, att_auto.pk]))
