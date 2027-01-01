"""ACL 3-2a（案件・パーソン・コンタクト・名刺の「見える」の判定）網羅テスト。"""

from __future__ import annotations

from datetime import date
import csv
import io
import shutil
import tempfile
import uuid

from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Department, Role
from activities.models import Activity, ActivityList, ActivityPerson, ActivityType, ActivityUser
from activities.permissions import visible_activities_for
from attachments.models import Attachment
from attachments.permissions import can_delete_attachment, can_edit_attachment, can_view_attachment
from cards.models import BusinessCard, OriginalImage
from cards.permissions import can_view_business_card, can_view_original_image
from companies.models import Company
from contacts.models import Contact, ContactFieldConfidence
from contacts.services.permissions import (
    can_edit_contact,
    can_view_contact,
    can_view_contact_via_acl,
    can_view_person,
    can_view_person_via_acl,
)
from deals.models import Deal, DealList, DealPerson, DealUser, PersonRole, Stage
from deals.permissions import (
    can_approve_deal,
    can_archive_deal,
    can_edit_deal,
    can_reassign_deal_owner,
    can_reassign_deal_primary_person,
    can_view_deal,
    visible_deals_for,
)
from duplicates.models import DuplicateCandidate, PersonMergeLog
from mailings.models import CampaignList, EmailTemplate, MailingList, MailingListMember
from permissions.admin import AccessScopedAdminMixin
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_restricted_person_list,
    create_test_activity,
    create_test_deal,
    create_test_person,
)
from persons.models import Person, PersonList
from quotations.forms.invoices import InvoiceHeaderForm
from quotations.forms.quotations import QuotationHeaderForm
from quotations.models import Invoice, InvoiceItem, Quotation, QuotationItem, QuotationList, TaxCategory
from quotations.permissions import can_edit_quotation
from facilities.models import Facility, FacilityList, Reservation
from schedules.models import Calendar, Event
from tasks.models import Task, TaskList, TaskTemplate
from tags.models import Tag, TagAssignment, TagCategory

User = get_user_model()


def _grant_perms(user, *pairs: tuple[str, str]):
    for app_label, codename in pairs:
        user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename=codename)
        )


class AclStage32aVisibilityTests(TestCase):
    """ACL 3-2a の QuerySet・画面・作成者特例・他アプリ連携・Admin を一括検証する。"""

    @classmethod
    def setUpTestData(cls):
        cls.viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        cls.sales_role, _ = Role.objects.get_or_create(code="sales", defaults={"name": "営業"})

        cls.superuser = User.objects.create_superuser(
            username="acl32a_su", email="su@example.jp", password="pw"
        )
        cls.owner_a = User.objects.create_user(
            username="acl32a_a", email="a@example.jp", password="pw", role=cls.viewer_role
        )
        cls.owner_b = User.objects.create_user(
            username="acl32a_b", email="b@example.jp", password="pw", role=cls.viewer_role
        )
        cls.no_perm_user = User.objects.create_user(
            username="acl32a_noperm", email="noperm@example.jp", password="pw", role=cls.viewer_role
        )
        cls.inactive_user = User.objects.create_user(
            username="acl32a_inactive",
            email="inactive@example.jp",
            password="pw",
            role=cls.viewer_role,
            is_active=False,
        )

        common_perms = (
            ("deals", "view_deal"),
            ("deals", "add_deal"),
            ("deals", "change_deal"),
            ("persons", "view_person"),
            ("persons", "add_person"),
            ("persons", "change_person"),
            ("persons", "merge_person"),
            ("contacts", "view_contact"),
            ("contacts", "add_contact"),
            ("contacts", "change_contact"),
            ("contacts", "export_contact"),
            ("cards", "view_businesscard"),
            ("cards", "view_originalimage"),
            ("activities", "view_activity"),
            ("activities", "add_activity"),
            ("quotations", "view_quotation"),
            ("quotations", "add_quotation"),
            ("quotations", "change_quotation"),
            ("quotations", "view_invoice"),
            ("quotations", "change_invoice"),
            ("attachments", "view_attachment"),
            ("attachments", "add_attachment"),
            ("attachments", "change_attachment"),
            ("attachments", "delete_attachment"),
            ("mailings", "view_mailinglist"),
            ("mailings", "add_mailinglist"),
            ("mailings", "change_mailinglist"),
            ("tags", "view_tag"),
            ("tags", "assign_tag"),
            ("companies", "view_company"),
        )
        for u in (cls.owner_a, cls.owner_b, cls.inactive_user):
            _grant_perms(u, *common_perms)

        # view_all_deals / edit_all_deals を持つが ACL 権限がないユーザー
        cls.legacy_all_user = User.objects.create_user(
            username="acl32a_legacy", email="legacy@example.jp", password="pw", role=cls.viewer_role
        )
        _grant_perms(
            cls.legacy_all_user,
            *common_perms,
            ("deals", "view_all_deals"),
            ("deals", "edit_all_deals"),
        )

        cls.company = Company.objects.create(organization="可視性テスト株式会社")

        cls.dl_a = create_restricted_deal_list(cls.owner_a, name="A限定案件リスト")
        cls.dl_b = create_restricted_deal_list(cls.owner_b, name="B限定案件リスト")
        cls.pl_a = create_restricted_person_list(cls.owner_a, name="A限定パーソンリスト")
        cls.pl_b = create_restricted_person_list(cls.owner_b, name="B限定パーソンリスト")

        cls.deal_a = create_test_deal(
            name="案件A", company=cls.company, owner=cls.owner_a, deal_list=cls.dl_a
        )
        cls.deal_b = create_test_deal(
            name="案件B", company=cls.company, owner=cls.owner_b, deal_list=cls.dl_b
        )
        cls.deal_b_member = create_test_deal(
            name="関係案件C", company=cls.company, owner=cls.owner_b, deal_list=cls.dl_b
        )
        DealUser.objects.create(deal=cls.deal_b_member, user=cls.owner_a, can_edit=False)

        cls.person_a = create_test_person(person_list=cls.pl_a)
        cls.contact_a = Contact.objects.create(
            person=cls.person_a,
            company=cls.company,
            last_name="可視",
            first_name="太郎",
            full_name="可視 太郎",
            email="visible_a@example.jp",
            status=Contact.Status.PRIMARY,
            created_by=cls.owner_a,
        )
        cls.person_a.primary_contact = cls.contact_a
        cls.person_a.save(update_fields=["primary_contact"])

        cls.person_b = create_test_person(person_list=cls.pl_b)
        cls.contact_b = Contact.objects.create(
            person=cls.person_b,
            company=cls.company,
            last_name="秘匿",
            first_name="花子",
            full_name="秘匿 花子",
            email="secret_b@example.jp",
            status=Contact.Status.PRIMARY,
            created_by=cls.owner_b,
        )
        cls.person_b.primary_contact = cls.contact_b
        cls.person_b.save(update_fields=["primary_contact"])

        # person_b に owner_a が作成した副コンタクト（created_by 特例用）と他人作成副コンタクト
        cls.contact_b_created_by_a = Contact.objects.create(
            person=cls.person_b,
            company=cls.company,
            last_name="秘匿",
            first_name="A登録名刺",
            full_name="秘匿 A登録名刺",
            email="created_by_a@example.jp",
            status=Contact.Status.ACTIVE,
            created_by=cls.owner_a,
        )
        cls.contact_b_other = Contact.objects.create(
            person=cls.person_b,
            company=cls.company,
            last_name="秘匿",
            first_name="他人登録",
            full_name="秘匿 他人登録",
            status=Contact.Status.ACTIVE,
            created_by=cls.owner_b,
        )

    def setUp(self):
        super().setUp()
        self._tmp_dir = tempfile.mkdtemp(prefix="fg2_acl32a_")
        self._media_override = override_settings(
            MEDIA_ROOT=self._tmp_dir,
            PROTECTED_MEDIA_ROOT=self._tmp_dir,
        )
        self._media_override.enable()
        self.addCleanup(self._media_override.disable)
        self.addCleanup(lambda: shutil.rmtree(self._tmp_dir, ignore_errors=True))

    def test_queryset_visibility_and_legacy_view_all_deals_abolished(self):
        # Superuser のみ全件
        self.assertEqual(
            set(Deal.objects.visible_for(self.superuser)),
            {self.deal_a, self.deal_b, self.deal_b_member},
        )
        self.assertEqual(
            set(Person.objects.visible_for(self.superuser)),
            {self.person_a, self.person_b},
        )

        # 無効ユーザー・権限なしは空
        self.assertEqual(Deal.objects.visible_for(self.inactive_user).count(), 0)
        self.assertEqual(Deal.objects.visible_for(self.no_perm_user).count(), 0)
        self.assertEqual(Person.objects.visible_for(self.no_perm_user).count(), 0)
        self.assertEqual(Contact.objects.visible_for(self.no_perm_user).count(), 0)

        # owner_a は ACL の deal_a + DealUser の deal_b_member。visible_for_acl_only は deal_a のみ
        self.assertEqual(set(visible_deals_for(self.owner_a)), {self.deal_a, self.deal_b_member})
        self.assertEqual(set(Deal.objects.visible_for_acl_only(self.owner_a)), {self.deal_a})

        # view_all_deals / edit_all_deals を持っていても deal_b は見えず、編集・削除・承認等も不可
        self.assertFalse(can_view_deal(self.legacy_all_user, self.deal_b))
        self.assertFalse(can_edit_deal(self.legacy_all_user, self.deal_b))
        self.assertFalse(can_approve_deal(self.legacy_all_user, self.deal_b))
        self.assertFalse(can_archive_deal(self.legacy_all_user, self.deal_b))
        self.assertFalse(can_reassign_deal_owner(self.legacy_all_user, self.deal_b))
        self.assertFalse(can_reassign_deal_primary_person(self.legacy_all_user, self.deal_b))
        self.assertEqual(visible_deals_for(self.legacy_all_user).count(), 0)

        # 添付・見積の不可視ガード（「見えないのに編集できる」を防止）
        att_b = Attachment.objects.create(
            deal=self.deal_b,
            file=ContentFile(b"b", name="b.txt"),
            original_filename="b.txt",
            uploaded_by=self.legacy_all_user,
        )
        self.assertFalse(can_view_attachment(self.legacy_all_user, att_b))
        self.assertFalse(can_edit_attachment(self.legacy_all_user, att_b))
        self.assertFalse(can_delete_attachment(self.legacy_all_user, att_b))

        q_b = Quotation.objects.create(
            deal=self.deal_b,
            number="Q-ACL-B-1",
            company=self.company,
            title="B案件見積",
            issued_on=date(2026, 12, 1),
            owner=self.legacy_all_user,
            created_by=self.legacy_all_user,
        )
        self.assertFalse(can_edit_quotation(self.legacy_all_user, q_b))

    def test_contact_created_by_exception_and_card_original_masking(self):
        # 作成者特例（§8.3.4）: owner_a は contact_b_created_by_a 経由で person_b 詳細を閲覧可能（マスク表示）
        self.assertFalse(can_view_person_via_acl(self.owner_a, self.person_b))
        self.assertFalse(can_view_contact_via_acl(self.owner_a, self.contact_b_created_by_a))
        self.assertTrue(can_view_person(self.owner_a, self.person_b))
        self.assertTrue(can_view_contact(self.owner_a, self.contact_b_created_by_a))
        self.assertFalse(can_view_contact(self.owner_a, self.contact_b))
        self.assertFalse(can_view_contact(self.owner_a, self.contact_b_other))
        self.assertFalse(can_edit_contact(self.owner_a, self.contact_b))
        self.assertTrue(can_edit_contact(self.owner_a, self.contact_b_created_by_a))

        # List には作成者特例を含めない
        self.assertEqual(set(Person.objects.visible_for(self.owner_a)), {self.person_a})
        self.assertEqual(set(Contact.objects.visible_for(self.owner_a)), {self.contact_a})

        # 元画像・名刺
        orig_a = OriginalImage.objects.create(
            user=self.owner_a,
            image_file=ContentFile(b"img_a", name="a.jpg"),
            uploaded_person_list=self.pl_a,
        )
        orig_b = OriginalImage.objects.create(
            user=self.owner_b,
            image_file=ContentFile(b"img_b", name="b.jpg"),
            uploaded_person_list=self.pl_b,
        )
        card_created_by_a = BusinessCard.objects.create(
            original_image=orig_b,
            card_index=0,
            card_image=ContentFile(b"crop", name="crop.jpg"),
        )
        self.contact_b_created_by_a.business_card = card_created_by_a
        self.contact_b_created_by_a.save(update_fields=["business_card"])

        card_b = BusinessCard.objects.create(
            original_image=orig_b,
            card_index=1,
        )
        self.contact_b.business_card = card_b
        self.contact_b.save(update_fields=["business_card"])
        self.assertEqual(set(OriginalImage.objects.visible_for(self.owner_a)), {orig_a})
        self.assertTrue(can_view_original_image(self.owner_a, orig_a))
        self.assertFalse(can_view_original_image(self.owner_a, orig_b))
        self.assertTrue(can_view_business_card(self.owner_a, card_created_by_a))
        self.assertFalse(can_view_business_card(self.owner_a, card_b))

        self.client.force_login(self.owner_a)

        # PersonDetailView: created_by_only 用テンプレートでマスク表示（自分のコンタクトと見える案件のみ）
        res_p = self.client.get(reverse("persons:person_detail", kwargs={"pk": self.person_b.pk}))
        self.assertEqual(res_p.status_code, 200)
        self.assertTemplateUsed(res_p, "persons/person_detail_created_by_only.html")
        self.assertContains(res_p, "秘匿 A登録名刺")
        self.assertNotContains(res_p, "secret_b@example.jp")
        self.assertNotContains(res_p, "秘匿 他人登録")

        # 作成者でないユーザー（legacy_all_user）は person_b / contact_b_created_by_a ともに 403
        self.client.force_login(self.legacy_all_user)
        self.assertEqual(
            self.client.get(reverse("persons:person_detail", kwargs={"pk": self.person_b.pk})).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(
                reverse("contacts:contact_detail", kwargs={"pk": self.contact_b_created_by_a.pk})
            ).status_code,
            403,
        )

        # CardDetailView: created_by 特例で開けるが元画像リンクは出ない
        self.client.force_login(self.owner_a)
        res_card = self.client.get(reverse("cards:card_detail", kwargs={"pk": card_created_by_a.pk}))
        self.assertEqual(res_card.status_code, 200)
        self.assertNotContains(res_card, "元画像を見る")
        self.assertEqual(
            self.client.get(reverse("cards:card_detail", kwargs={"pk": card_b.pk})).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(reverse("originals:original_detail", kwargs={"pk": orig_b.pk})).status_code,
            404,
        )

    def test_company_tags_duplicates_and_pickers_scoped(self):
        # 会社詳細の案件・コンタクト・活動絞り込み
        act_b = create_test_activity(
            title="秘密活動B",
            deal=self.deal_b,
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            user=self.owner_b,
        )
        act_a = create_test_activity(
            title="可視活動A",
            deal=self.deal_a,
            activity_type=ActivityType.VISIT,
            occurred_at=timezone.now(),
            user=self.owner_a,
        )
        self.assertEqual(set(visible_activities_for(self.owner_a)), {act_a})

        # タグ件数と一括付与拒否
        cat = TagCategory.objects.create(name="テスト区分")
        tag = Tag.objects.create(name="顧客", category=cat, created_by=self.owner_a)
        TagAssignment.objects.create(tag=tag, person=self.person_a, assigned_by=self.owner_a)
        TagAssignment.objects.create(tag=tag, person=self.person_b, assigned_by=self.owner_b)

        # 重複候補（person_a と person_b は片側が見えないので両者とも対象外）
        pa, pb = (
            (self.person_a, self.person_b)
            if self.person_a.id < self.person_b.id
            else (self.person_b, self.person_a)
        )
        gid = uuid.uuid4()
        DuplicateCandidate.objects.create(
            person_a=pa,
            person_b=pb,
            group_id=gid,
            score=120,
            rank=DuplicateCandidate.Rank.POSSIBLE_MID,
            review_status=DuplicateCandidate.ReviewStatus.PENDING,
            review_result=[],
        )

        self.client.force_login(self.owner_a)
        res_comp = self.client.get(reverse("companies:company_detail", kwargs={"pk": self.company.pk}))
        self.assertEqual(res_comp.status_code, 200)
        self.assertContains(res_comp, "可視 太郎")
        self.assertNotContains(res_comp, "秘匿 花子")
        self.assertContains(res_comp, "案件A")
        self.assertNotContains(res_comp, "案件B")
        self.assertContains(res_comp, "可視活動A")
        self.assertNotContains(res_comp, "秘密活動B")

        res_tag_detail = self.client.get(reverse("tags:tag_detail", kwargs={"pk": tag.pk}))
        self.assertEqual(res_tag_detail.status_code, 200)
        self.assertContains(res_tag_detail, "可視 太郎")
        self.assertNotContains(res_tag_detail, "秘匿 花子")

        res_dup_detail = self.client.get(
            reverse("duplicates:duplicate_group_detail", kwargs={"group_id": gid})
        )
        self.assertEqual(res_dup_detail.status_code, 403)

        # 見積・請求ヘッダフォームは既存の不可視 Person を保持しつつ選択肢は可視のみ
        tax = TaxCategory.objects.get(is_default=True)
        q_secret_p = Quotation.objects.create(
            deal=self.deal_a,
            number="Q-HOLD-P",
            company=self.company,
            person=self.person_b,
            title="保持テスト見積",
            issued_on=date(2026, 12, 1),
            owner=self.owner_a,
            created_by=self.owner_a,
        )
        q_form = QuotationHeaderForm(quotation=q_secret_p, user=self.owner_a)
        q_ids = set(q_form.fields["person"].queryset.values_list("pk", flat=True))
        self.assertEqual(q_ids, {self.person_a.pk, self.person_b.pk})

        inv_secret_p = Invoice.objects.create(
            deal=self.deal_a,
            number="INV-HOLD-P",
            company=self.company,
            person=self.person_b,
            title="保持テスト請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.owner_a,
            created_by=self.owner_a,
        )
        inv_form = InvoiceHeaderForm(invoice=inv_secret_p, user=self.owner_a)
        inv_ids = set(inv_form.fields["person"].queryset.values_list("pk", flat=True))
        self.assertEqual(inv_ids, {self.person_a.pk, self.person_b.pk})

        # CSV エクスポート：作成者特例(person_b に owner_a 作成コンタクトあり)を含めず、ACL 可視の person_a のみ出力
        ml = MailingList.objects.create(name="ACL出力テスト", created_by=self.owner_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.person_a, added_by=self.owner_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.person_b, added_by=self.owner_a)
        res_csv = self.client.post(
            reverse("mailings:mailing_list_member_export", kwargs={"pk": ml.pk}),
            {"fields": ["full_name", "email"]},
        )
        self.assertEqual(res_csv.status_code, 200)
        rows = list(csv.reader(io.StringIO(res_csv.content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1], ["可視 太郎", "visible_a@example.jp"])

    def test_django_admin_scoped_models_use_mixin_and_filter(self):
        """Django Admin（§4.17）：ACL対象全モデルが AccessScopedAdminMixin を持ち、superユーザー以外は絞り込まれること。"""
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
            Quotation,
            QuotationItem,
            Invoice,
            InvoiceItem,
            QuotationList,
            Activity,
            ActivityPerson,
            ActivityUser,
            ActivityList,
            EmailTemplate,
            CampaignList,
            Calendar,
            Event,
            FacilityList,
            Facility,
            Reservation,
            TaskList,
            Task,
            TaskTemplate,
        }
        for model in expected_scoped_models:
            self.assertIn(model, admin.site._registry)
            ma = admin.site._registry[model]
            self.assertIsInstance(
                ma,
                AccessScopedAdminMixin,
                f"{model.__name__}Admin は AccessScopedAdminMixin を継承している必要があります。",
            )

        self.owner_a.is_staff = True
        self.owner_a.save(update_fields=["is_staff"])
        rf = RequestFactory()
        req_a = rf.get("/admin/")
        req_a.user = self.owner_a
        req_su = rf.get("/admin/")
        req_su.user = self.superuser

        deal_admin = admin.site._registry[Deal]
        self.assertEqual(
            set(deal_admin.get_queryset(req_a)),
            {self.deal_a, self.deal_b_member},
        )
        self.assertEqual(
            set(deal_admin.get_queryset(req_su)),
            {self.deal_a, self.deal_b, self.deal_b_member},
        )
        # autocomplete (get_search_results)
        ac_qs, _ = deal_admin.get_search_results(req_a, Deal.objects.all(), "案件")
        self.assertEqual(set(ac_qs), {self.deal_a, self.deal_b_member})
        # formfield_for_foreignkey（deal_list の選択肢はアクセス可能なリストのみ）
        ff = deal_admin.formfield_for_foreignkey(Deal._meta.get_field("deal_list"), req_a)
        self.assertNotIn(self.dl_b, list(ff.queryset))
        self.assertIn(self.dl_a, list(ff.queryset))
