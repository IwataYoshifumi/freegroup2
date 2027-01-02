"""ACL 5-2（キャンペーンと活動の「見える・直せる」判定、廃止権限、§4.13/§4.15/§4.16/§4.17/§8.2/§8.7）網羅テスト。"""

from __future__ import annotations

from datetime import timedelta

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from activities.forms import ActivityForm
from activities.models import Activity, ActivityList, ActivityPerson, ActivityType, ActivityUser
from activities.permissions import (
    can_add_activity_participant,
    can_archive_activity,
    can_delete_activity,
    can_edit_activity,
    can_view_activity,
    is_activity_acl_visible,
    visible_activities_for,
)
from activities.services import add_activity_user
from attachments.models import Attachment
from companies.models import Company
from contacts.models import Contact
from deals.forms import DealCreateForm, DealForm, DealUpdateForm
from deals.models import Deal, DealList, DealType, PersonRole, Stage, UserRole
from mailings.models import Campaign, CampaignList, EmailTemplate, MailingConfig, MailingList, TrackingLink, ClickLog
from mailings.services.permissions import (
    can_archive_campaign,
    can_delete_campaign,
    can_edit_campaign,
    can_edit_campaign_template,
    can_send_campaign,
    can_view_campaign,
    editable_campaigns_for,
    visible_campaigns_for,
)
from permissions.models import AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_activity_list,
    create_restricted_campaign_list,
    create_restricted_deal_list,
    create_restricted_person_list,
    create_test_activity,
    create_test_campaign,
    create_test_deal,
    create_test_person,
)

User = get_user_model()


def _grant_perms(user, *perm_specs: tuple[str, str]):
    for app_label, codename in perm_specs:
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        user.user_permissions.add(perm)
    return User.objects.get(pk=user.pk)


class LegacyCampaignAndActivityPermissionsRemovedTests(TestCase):
    """廃止権限（view_all_campaigns / view_all_activities / edit_all_activities）のグループ剥奪と無効化確認。"""

    def test_migration_removed_legacy_all_perms_from_groups(self):
        for app_label, codename in (
            ("mailings", "view_all_campaigns"),
            ("activities", "view_all_activities"),
            ("activities", "edit_all_activities"),
        ):
            perm = Permission.objects.get(
                content_type__app_label=app_label, codename=codename
            )
            self.assertEqual(Group.objects.filter(permissions=perm).count(), 0)

    def test_legacy_all_perms_grant_no_bypass_and_sidebar_ignores_view_all(self):
        owner = User.objects.create_user(username="s52_leg_own", password="x")
        legacy = User.objects.create_user(username="s52_leg_priv", password="x")
        legacy = _grant_perms(
            legacy,
            ("mailings", "view_campaign"),
            ("mailings", "view_all_campaigns"),
            ("activities", "view_activity"),
            ("activities", "change_activity"),
            ("activities", "view_all_activities"),
            ("activities", "edit_all_activities"),
        )
        cl = create_restricted_campaign_list(owner, name="S52_LegCL")
        campaign = create_test_campaign(name="LegCamp", owner=owner, created_by=owner, campaign_list=cl)
        al = create_restricted_activity_list(owner, name="S52_LegAL")
        activity = create_test_activity(
            title="LegAct", owner=owner, user=owner, created_by=owner, activity_list=al
        )

        self.assertFalse(can_view_campaign(legacy, campaign))
        self.assertFalse(can_edit_campaign(legacy, campaign))
        self.assertFalse(visible_campaigns_for(legacy).filter(pk=campaign.pk).exists())
        self.assertFalse(can_view_activity(legacy, activity))
        self.assertFalse(can_edit_activity(legacy, activity))
        self.assertFalse(can_archive_activity(legacy, activity))
        self.assertFalse(visible_activities_for(legacy).filter(pk=activity.pk).exists())

        # サイドバー：view_all_campaigns だけで view_campaign 無しなら非表示
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        only_view_all = _grant_perms(
            User.objects.create_user(username="s52_only_va", password="x", role=viewer_role),
            ("mailings", "view_all_campaigns"),
            ("mailings", "view_unsubscribe"),
        )
        client = Client()
        client.force_login(only_view_all)
        res = client.get(reverse("mailings:unsubscribe_list"))
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("キャンペーン一覧", res.content.decode("utf-8"))


class CampaignStage52AuthorizationTests(TestCase):
    """キャンペーンの閲覧・編集・予約・テスト送信・テンプレート・アーカイブ・複製・連携の権限網羅検証。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.viewer_role = viewer_role
        MailingConfig.objects.get_or_create(
            pk=1,
            defaults={
                "company_name": "テスト社",
                "company_address": "東京都",
                "unsubscribe_contact": "unsub@ex.com",
            },
        )
        self.acl_admin = _grant_perms(
            User.objects.create_user(username="c52_admin", password="x", email="admin@ex.com", role=viewer_role),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "delete_campaign"),
            ("mailings", "send_campaign"),
            ("mailings", "manage_template"),
            ("mailings", "export_report"),
            ("mailings", "view_mailinglist"),
            ("mailings", "add_mailinglist"),
            ("deals", "view_deal"),
            ("deals", "add_deal"),
            ("activities", "add_activity"),
        )
        self.editor_owner = _grant_perms(
            User.objects.create_user(username="c52_ed_own", password="x", email="edown@ex.com", role=viewer_role),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "delete_campaign"),
            ("mailings", "send_campaign"),
            ("mailings", "manage_template"),
            ("mailings", "export_report"),
        )
        self.editor_other = _grant_perms(
            User.objects.create_user(username="c52_ed_oth", password="x", email="edoth@ex.com", role=viewer_role),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "delete_campaign"),
            ("mailings", "send_campaign"),
            ("mailings", "manage_template"),
            ("mailings", "export_report"),
        )
        self.viewer = _grant_perms(
            User.objects.create_user(username="c52_viewer", password="x", email="view@ex.com", role=viewer_role),
            ("mailings", "view_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "export_report"),
        )
        self.outsider = _grant_perms(
            User.objects.create_user(username="c52_out", password="x", email="out@ex.com", role=viewer_role),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "delete_campaign"),
            ("mailings", "send_campaign"),
            ("mailings", "manage_template"),
            ("mailings", "export_report"),
            ("mailings", "view_mailinglist"),
            ("mailings", "add_mailinglist"),
        )
        self.superuser = User.objects.create_superuser(
            username="c52_su", email="su@ex.com", password="x"
        )

        acl_res = AccessListService.create_access_list(
            name="C52_ACL_CO",
            created_by=self.acl_admin,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.acl_admin},
                {"order": 2, "permission_level": AclPermissionLevel.EDITOR, "target": self.editor_owner},
                {"order": 3, "permission_level": AclPermissionLevel.EDITOR, "target": self.editor_other},
                {"order": 4, "permission_level": AclPermissionLevel.VIEWER, "target": self.viewer},
            ],
            enforce_permissions=False,
        )
        self.cl_creator_only = CampaignList.objects.create(
            name="C52_CreatorOnly",
            access_list=acl_res.access_list,
            edit_scope=CampaignList.EditScope.CREATOR_ONLY,
            created_by=self.acl_admin,
        )
        self.cl_all_editors = CampaignList.objects.create(
            name="C52_AllEditors",
            access_list=acl_res.access_list,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            created_by=self.acl_admin,
        )
        self.ml = MailingList.objects.create(name="C52_ML", created_by=self.acl_admin)
        self.person = create_test_person()
        c = Contact.objects.create(
            person=self.person,
            status=Contact.Status.PRIMARY,
            last_name="鈴木",
            first_name="一郎",
            full_name="鈴木 一郎",
            email="suzuki@ex.com",
        )
        self.person.primary_contact = c
        self.person.save(update_fields=["primary_contact"])
        self.ml.members.create(person=self.person, added_by=self.acl_admin)

        self.campaign_co = create_test_campaign(
            name="C52_CO_Camp",
            campaign_list=self.cl_creator_only,
            mailing_list=self.ml,
            owner=self.editor_owner,
            created_by=self.acl_admin,  # created_by != owner（owner基準の確認）
        )
        self.campaign_all = create_test_campaign(
            name="C52_All_Camp",
            campaign_list=self.cl_all_editors,
            mailing_list=self.ml,
            owner=self.editor_owner,
            created_by=self.editor_owner,
        )

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_edit_scope_creator_only_vs_all_editors_and_owner_vs_created_by(self):
        # viewer は閲覧可だが編集・送信・アーカイブ不可
        self.assertTrue(can_view_campaign(self.viewer, self.campaign_co))
        self.assertFalse(can_edit_campaign(self.viewer, self.campaign_co))
        self.assertFalse(can_send_campaign(self.viewer, self.campaign_co))
        self.assertFalse(can_archive_campaign(self.viewer, self.campaign_co))

        # creator_only：owner と ACL管理者 と superuser のみ編集可（同じリストの別編集者は不可）
        self.assertTrue(can_edit_campaign(self.editor_owner, self.campaign_co))
        self.assertFalse(can_edit_campaign(self.editor_other, self.campaign_co))
        self.assertTrue(can_edit_campaign(self.acl_admin, self.campaign_co))
        self.assertTrue(can_edit_campaign(self.superuser, self.campaign_co))

        # all_editors：同じリストの別編集者も編集可
        self.assertTrue(can_edit_campaign(self.editor_other, self.campaign_all))

        # outsider は全拒否
        self.assertFalse(can_view_campaign(self.outsider, self.campaign_co))
        self.assertFalse(can_edit_campaign(self.outsider, self.campaign_co))

        # editable_campaigns_for 一致確認
        self.assertIn(self.campaign_co, editable_campaigns_for(self.editor_owner))
        self.assertNotIn(self.campaign_co, editable_campaigns_for(self.editor_other))
        self.assertIn(self.campaign_all, editable_campaigns_for(self.editor_other))

    def test_functional_permissions_and_with_acl(self):
        # change_campaign 無しでは can_edit_campaign_template / can_archive_campaign も不可
        no_chg = _grant_perms(
            User.objects.create_user(username="c52_no_chg", password="x"),
            ("mailings", "view_campaign"),
            ("mailings", "manage_template"),
            ("mailings", "delete_campaign"),
            ("mailings", "send_campaign"),
        )
        cl = create_restricted_campaign_list(no_chg, name="C52_NoChgCL")
        camp = create_test_campaign(name="NoChg", owner=no_chg, created_by=no_chg, campaign_list=cl)
        self.assertTrue(can_view_campaign(no_chg, camp))
        self.assertFalse(can_edit_campaign(no_chg, camp))
        self.assertFalse(can_edit_campaign_template(no_chg, camp))
        self.assertFalse(can_archive_campaign(no_chg, camp))
        self.assertFalse(can_send_campaign(no_chg, camp))

        # delete_campaign があるが viewer のみだと can_archive_campaign は False（§4.15 + 5-2 確認3(b)）
        viewer_with_del = _grant_perms(
            User.objects.create_user(username="c52_view_del", password="x"),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
            ("mailings", "delete_campaign"),
        )
        cl2 = create_restricted_campaign_list(
            self.acl_admin, name="C52_ViewerDelCL", extra_viewers=[viewer_with_del]
        )
        camp2 = create_test_campaign(
            name="ViewDel", owner=self.acl_admin, created_by=self.acl_admin, campaign_list=cl2
        )
        self.assertFalse(can_archive_campaign(viewer_with_del, camp2))

    def test_campaign_direct_urls_and_posts_rejected_when_forbidden(self):
        c_pk = self.campaign_co.pk
        tpl_pk = self.campaign_co.template_id
        future_str = (timezone.now() + timedelta(days=3)).strftime("%Y-%m-%dT%H:%M")

        # 閲覧権限なし（outsider）：詳細・複製・レポート・CSV・プレビュー・未フォロー一覧はすべて 403
        for url in (
            reverse("mailings:campaign_detail", args=[c_pk]),
            reverse("mailings:campaign_duplicate", args=[c_pk]),
            reverse("mailings:campaign_report", args=[c_pk]),
            reverse("mailings:campaign_report_clicked", args=[c_pk]),
            reverse("mailings:campaign_report_csv", args=[c_pk]),
            reverse("mailings:campaign_preview", args=[c_pk, self.person.pk]),
            reverse("activities:campaign_unfollowed_list", args=[c_pk]),
        ):
            self.assertEqual(self._client(self.outsider).get(url).status_code, 403, url)

        # 同じリストの別編集者（creator_only なので編集不可）：閲覧系は 200、編集系・紐づけ系はすべて 403
        self.assertEqual(
            self._client(self.editor_other).get(reverse("mailings:campaign_detail", args=[c_pk])).status_code,
            200,
        )
        self.assertEqual(
            self._client(self.editor_other).get(reverse("mailings:campaign_update", args=[c_pk])).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).get(reverse("mailings:template_update", args=[tpl_pk])).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(
                reverse("mailings:template_update", args=[tpl_pk]),
                data={"subject": "改竄", "body": "x"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(
                reverse("mailings:campaign_schedule_datetime", args=[c_pk]),
                data={"scheduled_at": future_str},
            ).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(reverse("mailings:campaign_schedule", args=[c_pk])).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(reverse("mailings:campaign_cancel_schedule", args=[c_pk])).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(reverse("mailings:campaign_test_send", args=[c_pk])).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(reverse("mailings:campaign_archive", args=[c_pk])).status_code,
            403,
        )

        # select_for_campaign / ?campaign= 宛先リスト紐づけの直叩きも 403
        _grant_perms(self.editor_other, ("mailings", "view_mailinglist"), ("mailings", "add_mailinglist"))
        self.assertEqual(
            self._client(self.editor_other).get(
                reverse("mailings:mailing_list_list") + f"?select_for_campaign={c_pk}"
            ).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).post(
                reverse("mailings:mailing_list_detail", args=[self.ml.pk]) + f"?select_for_campaign={c_pk}",
                data={"action": "link_existing"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self._client(self.editor_other).get(
                reverse("mailings:new_list_meta") + f"?campaign={c_pk}"
            ).status_code,
            403,
        )

    def test_template_update_requires_draft_and_non_archived(self):
        tpl_pk = self.campaign_co.template_id
        tpl_url = reverse("mailings:template_update", args=[tpl_pk])

        # 下書き以外は詳細画面へリダイレクト（編集不可）
        self.campaign_co.status = Campaign.Status.SCHEDULED
        self.campaign_co.scheduled_at = timezone.now() + timedelta(days=2)
        self.campaign_co.save(update_fields=["status", "scheduled_at"])
        res_non_draft = self._client(self.editor_owner).post(
            tpl_url, data={"subject": "NG", "body": "NG"}
        )
        self.assertRedirects(
            res_non_draft, reverse("mailings:campaign_detail", args=[self.campaign_co.pk])
        )
        self.campaign_co.template.refresh_from_db()
        self.assertNotEqual(self.campaign_co.template.subject, "NG")

        # アーカイブ済みは 403
        self.campaign_co.status = Campaign.Status.DRAFT
        self.campaign_co.is_archived = True
        self.campaign_co.save(update_fields=["status", "is_archived"])
        self.assertEqual(self._client(self.editor_owner).get(tpl_url).status_code, 403)
        self.assertEqual(
            self._client(self.editor_owner).post(tpl_url, data={"subject": "NG", "body": "NG"}).status_code,
            403,
        )

    def test_campaign_buttons_hidden_for_readonly_viewer_and_non_editor(self):
        # 編集不可 + 下書き状態でのチェックリストボタン非表示も確認
        self.campaign_co.status = Campaign.Status.DRAFT
        self.campaign_co.save(update_fields=["status"])
        detail_res = self._client(self.viewer).get(
            reverse("mailings:campaign_detail", args=[self.campaign_co.pk])
        )
        self.assertEqual(detail_res.status_code, 200)
        detail_html = detail_res.content.decode("utf-8")
        self.assertNotIn(reverse("mailings:campaign_update", args=[self.campaign_co.pk]), detail_html)
        self.assertNotIn("件名・本文を編集", detail_html)
        self.assertNotIn("日時を設定", detail_html)
        self.assertNotIn("予約する", detail_html)
        self.assertNotIn('data-target="campaignArchiveModal"', detail_html)

        # 完了状態にしてレポート関連ボタンも確認
        self.campaign_co.status = Campaign.Status.DONE
        self.campaign_co.save(update_fields=["status"])
        TrackingLink.objects.create(
            campaign=self.campaign_co,
            person=self.person,
            original_url="https://example.com/1",
            token="c52tok1",
            click_count=1,
            total_access_count=1,
            last_clicked_at=timezone.now(),
        )
        # クリック一覧：add_activity 無しなら「活動を記録」が出ない
        clicked_res = self._client(self.viewer).get(
            reverse("mailings:campaign_report_clicked", args=[self.campaign_co.pk])
        )
        self.assertEqual(clicked_res.status_code, 200)
        self.assertNotIn("活動を記録", clicked_res.content.decode("utf-8"))
        self.assertNotIn("案件を作成", clicked_res.content.decode("utf-8"))

        # レポート：export_report 無しなら「CSV 項目選択へ」が出ない
        no_csv_viewer = _grant_perms(
            User.objects.create_user(username="c52_nocsv", password="x", role=self.viewer_role),
            ("mailings", "view_campaign"),
        )
        cl = create_restricted_campaign_list(
            self.acl_admin, name="C52_NoCSV_CL", extra_viewers=[no_csv_viewer]
        )
        c_no_csv = create_test_campaign(
            name="C52_NoCSV",
            owner=self.acl_admin,
            created_by=self.acl_admin,
            campaign_list=cl,
            status=Campaign.Status.DONE,
        )
        rep_res = self._client(no_csv_viewer).get(
            reverse("mailings:campaign_report", args=[c_no_csv.pk])
        )
        self.assertEqual(rep_res.status_code, 200)
        self.assertNotIn("CSV 項目選択へ", rep_res.content.decode("utf-8"))

    def test_deal_source_campaign_visibility_and_link(self):
        acl_dl = AccessListService.create_access_list(
            name="C52_DealL_ACL",
            created_by=self.acl_admin,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.acl_admin},
                {"order": 2, "permission_level": AclPermissionLevel.EDITOR, "target": self.outsider},
                {"order": 3, "permission_level": AclPermissionLevel.VIEWER, "target": self.viewer},
            ],
            enforce_permissions=False,
        ).access_list
        dl = DealList.objects.create(
            name="C52_DealL",
            access_list=acl_dl,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=self.acl_admin,
        )
        _grant_perms(self.outsider, ("deals", "view_deal"), ("deals", "add_deal"), ("deals", "change_deal"))
        form_out = DealCreateForm(user=self.outsider)
        self.assertNotIn(self.campaign_co, form_out.fields["source_campaign"].queryset)

        # ?source_campaign= で閲覧不可キャンペーンを指定すると 403
        self.assertEqual(
            self._client(self.outsider).get(
                reverse("deals:deal_create") + f"?source_campaign={self.campaign_co.pk}"
            ).status_code,
            403,
        )

        # すでに source_campaign が紐付く Deal 詳細：見られないユーザーにはリンクを出さない
        company = Company.objects.create(organization="C52社")
        deal = create_test_deal(
            name="発生源CP確認案件",
            company=company,
            deal_list=dl,
            owner=self.acl_admin,
            source_campaign=self.campaign_co,
            lead_source=Deal.LeadSource.CAMPAIGN,
        )
        res_out = self._client(self.outsider).get(
            reverse("deals:deal_detail", args=[deal.pk])
        )
        self.assertEqual(res_out.status_code, 200)
        html_out = res_out.content.decode("utf-8")
        self.assertIn(self.campaign_co.name, html_out)
        self.assertNotIn(reverse("mailings:campaign_detail", args=[self.campaign_co.pk]), html_out)


class ActivityStage52AuthorizationTests(TestCase):
    """活動の閲覧・編集・アーカイブ・当事者特例・紐づけ制限・§4.16・Admin 網羅テスト。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        self.viewer_role = viewer_role
        self.admin_u = _grant_perms(
            User.objects.create_user(username="a52_admin", password="x", role=viewer_role),
            ("activities", "view_activity"),
            ("activities", "add_activity"),
            ("activities", "change_activity"),
            ("activities", "delete_activity"),
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
            ("persons", "view_person"),
        )
        self.owner_u = _grant_perms(
            User.objects.create_user(username="a52_owner", password="x", role=viewer_role),
            ("activities", "view_activity"),
            ("activities", "add_activity"),
            ("activities", "change_activity"),
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
        )
        self.attendee_u = _grant_perms(
            User.objects.create_user(username="a52_att", password="x", role=viewer_role),
            ("activities", "view_activity"),
            ("activities", "change_activity"),
            ("deals", "view_deal"),
            ("deals", "change_deal"),
        )
        self.other_editor = _grant_perms(
            User.objects.create_user(username="a52_othed", password="x", role=viewer_role),
            ("activities", "view_activity"),
            ("activities", "add_activity"),
            ("activities", "change_activity"),
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
        )
        self.viewer_u = _grant_perms(
            User.objects.create_user(username="a52_view", password="x", role=viewer_role),
            ("activities", "view_activity"),
            ("deals", "view_deal"),
            ("mailings", "view_campaign"),
        )
        self.outsider_u = _grant_perms(
            User.objects.create_user(username="a52_out", password="x", role=viewer_role),
            ("activities", "view_activity"),
            ("activities", "add_activity"),
            ("activities", "change_activity"),
            ("deals", "view_deal"),
            ("mailings", "view_campaign"),
        )
        self.superuser = User.objects.create_superuser(
            username="a52_su", email="su@ex.com", password="x"
        )

        acl_res = AccessListService.create_access_list(
            name="A52_ACL",
            created_by=self.admin_u,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.admin_u},
                {"order": 2, "permission_level": AclPermissionLevel.EDITOR, "target": self.owner_u},
                {"order": 3, "permission_level": AclPermissionLevel.EDITOR, "target": self.attendee_u},
                {"order": 4, "permission_level": AclPermissionLevel.EDITOR, "target": self.other_editor},
                {"order": 5, "permission_level": AclPermissionLevel.VIEWER, "target": self.viewer_u},
            ],
            enforce_permissions=False,
        )
        self.acl = acl_res.access_list
        self.al_co = ActivityList.objects.create(
            name="A52_AL_CO",
            access_list=self.acl,
            edit_scope=ActivityList.EditScope.CREATOR_ONLY,
            created_by=self.admin_u,
        )
        self.al_cp = ActivityList.objects.create(
            name="A52_AL_CP",
            access_list=self.acl,
            edit_scope=ActivityList.EditScope.CREATOR_AND_PARTICIPANTS,
            created_by=self.admin_u,
        )
        self.al_ae = ActivityList.objects.create(
            name="A52_AL_AE",
            access_list=self.acl,
            edit_scope=ActivityList.EditScope.ALL_EDITORS,
            created_by=self.admin_u,
        )

        self.company = Company.objects.create(organization="A52秘密商事")
        self.dl_all = DealList.objects.create(
            name="A52_DL_All",
            access_list=self.acl,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=self.admin_u,
        )
        self.deal = create_test_deal(
            name="A52極秘案件",
            company=self.company,
            deal_list=self.dl_all,
            owner=self.owner_u,
        )

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_activity_list_edit_scopes_and_archive_owner_rules(self):
        act_co = create_test_activity(
            title="ActCO", activity_list=self.al_co, owner=self.owner_u, user=self.owner_u
        )
        ActivityUser.objects.create(activity=act_co, user=self.attendee_u, role=UserRole.SUPPORT)
        act_cp = create_test_activity(
            title="ActCP", activity_list=self.al_cp, owner=self.owner_u, user=self.owner_u
        )
        ActivityUser.objects.create(activity=act_cp, user=self.attendee_u, role=UserRole.SUPPORT)
        act_ae = create_test_activity(
            title="ActAE", activity_list=self.al_ae, owner=self.owner_u, user=self.owner_u
        )

        # creator_only：同席者(attendee_u)でも編集不可、ACL管理者と owner は可
        self.assertTrue(can_edit_activity(self.owner_u, act_co))
        self.assertFalse(can_edit_activity(self.attendee_u, act_co))
        self.assertFalse(can_edit_activity(self.other_editor, act_co))
        self.assertTrue(can_edit_activity(self.admin_u, act_co))

        # creator_and_participants：同席者は編集可、他の編集者は不可
        self.assertTrue(can_edit_activity(self.attendee_u, act_cp))
        self.assertFalse(can_edit_activity(self.other_editor, act_cp))

        # all_editors：別編集者も編集可、閲覧者は不可
        self.assertTrue(can_edit_activity(self.other_editor, act_ae))
        self.assertFalse(can_edit_activity(self.viewer_u, act_ae))

        # アーカイブ（§4.13.3 / §4.15）：同席者は creator_and_participants でも不可、owner と ACL管理者 と SU のみ
        self.assertTrue(can_archive_activity(self.owner_u, act_cp))
        self.assertTrue(can_archive_activity(self.admin_u, act_cp))
        self.assertTrue(can_archive_activity(self.superuser, act_cp))
        self.assertFalse(can_archive_activity(self.attendee_u, act_cp))
        self.assertFalse(can_archive_activity(self.other_editor, act_ae))

    def test_linked_activity_deal_fixed_scope_and_archive_restriction(self):
        # Deal の edit_scope は ALL_EDITORS でも、連動中の活動は owner + 同席者 + ACL管理者 のみ編集可（§4.13.3）
        act_linked = create_test_activity(
            title="ActLinked", deal=self.deal, owner=self.owner_u, user=self.owner_u
        )
        ActivityUser.objects.create(activity=act_linked, user=self.attendee_u, role=UserRole.SUPPORT)

        self.assertTrue(can_view_activity(self.viewer_u, act_linked))
        self.assertFalse(can_edit_activity(self.viewer_u, act_linked))
        self.assertFalse(can_edit_activity(self.other_editor, act_linked))
        self.assertTrue(can_edit_activity(self.attendee_u, act_linked))
        self.assertTrue(can_edit_activity(self.owner_u, act_linked))
        self.assertTrue(can_edit_activity(self.admin_u, act_linked))
        # 同席者はアーカイブ不可
        self.assertFalse(can_archive_activity(self.attendee_u, act_linked))
        self.assertEqual(
            self._client(self.attendee_u).post(
                reverse("activities:activity_archive", args=[act_linked.pk])
            ).status_code,
            403,
        )
        # other_editor は連動活動の編集画面へ直接 GET/POST すると 403
        self.assertEqual(
            self._client(self.other_editor).get(
                reverse("activities:activity_update", args=[act_linked.pk])
            ).status_code,
            403,
        )

    def test_participant_exception_masks_secret_deal_and_campaign_and_allows_attachments(self):
        # outsider_u は Deal の ACL にはいないが ActivityUser（同席者）として参加
        _grant_perms(self.outsider_u, ("persons", "view_person"))
        visible_person = create_test_person(
            person_list=create_restricted_person_list(self.outsider_u, name="A52_VisP")
        )
        c_vis = Contact.objects.create(
            person=visible_person, status=Contact.Status.PRIMARY, last_name="見える", first_name="太郎"
        )
        visible_person.primary_contact = c_vis
        visible_person.save(update_fields=["primary_contact"])

        secret_person = create_test_person(
            person_list=create_restricted_person_list(self.admin_u, name="A52_SecP")
        )
        c_sec = Contact.objects.create(
            person=secret_person, status=Contact.Status.PRIMARY, last_name="秘密相手", first_name="花子"
        )
        secret_person.primary_contact = c_sec
        secret_person.save(update_fields=["primary_contact"])

        act_secret_deal = create_test_activity(
            title="特例閲覧テスト活動",
            deal=self.deal,
            owner=self.owner_u,
            user=self.owner_u,
            created_by=self.owner_u,
            memo="本文は見えてよい",
        )
        ActivityUser.objects.create(activity=act_secret_deal, user=self.outsider_u, role=UserRole.SUPPORT)
        ActivityPerson.objects.create(activity=act_secret_deal, person=visible_person)
        ActivityPerson.objects.create(activity=act_secret_deal, person=secret_person)
        Attachment.objects.create(
            activity=act_secret_deal,
            file=SimpleUploadedFile("secret_note.txt", b"hello"),
            original_filename="secret_note.txt",
            uploaded_by=self.owner_u,
        )

        # view_activity 無しなら特例でも閲覧不可（§6.2.1）
        no_view = User.objects.create_user(username="a52_noview", password="x")
        ActivityUser.objects.create(activity=act_secret_deal, user=no_view, role=UserRole.SUPPORT)
        self.assertFalse(can_view_activity(no_view, act_secret_deal))

        # outsider_u は閲覧特例で見られるが ACL 可視ではない
        self.assertTrue(can_view_activity(self.outsider_u, act_secret_deal))
        self.assertFalse(is_activity_acl_visible(self.outsider_u, act_secret_deal))
        # 特例だけでは編集不可
        self.assertFalse(can_edit_activity(self.outsider_u, act_secret_deal))

        # 詳細画面：活動本文・添付・相手氏名・同席者は出るが、案件名/リンクは出ない＆見える相手だけリンク
        res_det = self._client(self.outsider_u).get(
            reverse("activities:activity_detail", args=[act_secret_deal.pk])
        )
        self.assertEqual(res_det.status_code, 200)
        html_det = res_det.content.decode("utf-8")
        self.assertIn("本文は見えてよい", html_det)
        self.assertIn("secret_note.txt", html_det)
        self.assertNotIn("A52極秘案件", html_det)
        self.assertNotIn(reverse("deals:deal_detail", args=[self.deal.pk]), html_det)
        self.assertIn(visible_person.display_name, html_det)
        self.assertIn(reverse("persons:person_detail", args=[visible_person.pk]), html_det)
        self.assertIn(secret_person.display_name, html_det)
        self.assertNotIn(reverse("persons:person_detail", args=[secret_person.pk]), html_det)

        # 活動一覧＆キーワード検索：一覧にも案件名は出ず、案件名・会社名検索にヒットしない
        res_list = self._client(self.outsider_u).get(
            reverse("activities:activity_list") + "?mode=all"
        )
        self.assertEqual(res_list.status_code, 200)
        self.assertIn("特例閲覧テスト活動", res_list.content.decode("utf-8"))
        self.assertNotIn("A52極秘案件", res_list.content.decode("utf-8"))

        res_search_deal = self._client(self.outsider_u).get(
            reverse("activities:activity_list") + "?mode=all&q=A52極秘案件"
        )
        self.assertNotIn("特例閲覧テスト活動", res_search_deal.content.decode("utf-8"))
        res_search_comp = self._client(self.outsider_u).get(
            reverse("activities:activity_list") + "?mode=all&q=A52秘密商事"
        )
        self.assertNotIn("特例閲覧テスト活動", res_search_comp.content.decode("utf-8"))

        # パーソン詳細内活動一覧：見られる人の詳細でも、他人の秘密案件名は出さない
        res_p = self._client(self.outsider_u).get(
            reverse("persons:person_detail", args=[visible_person.pk])
        )
        self.assertEqual(res_p.status_code, 200)
        self.assertIn("特例閲覧テスト活動", res_p.content.decode("utf-8"))
        self.assertNotIn("A52極秘案件", res_p.content.decode("utf-8"))

    def test_deal_detail_hidden_activity_notice_and_new_activity_button(self):
        # 案件は見られる（viewer_u）が、その案件に別の活動リストを付けた見えない活動（5-3先行状態）があるとき件数のみ表示
        _grant_perms(self.viewer_u, ("activities", "add_activity"))
        hidden_al = create_restricted_activity_list(self.admin_u, name="A52_HiddenAL")
        create_test_activity(
            title="秘密の活動X",
            deal=self.deal,
            activity_list=hidden_al,
            owner=self.admin_u,
            user=self.admin_u,
        )
        visible_act = create_test_activity(
            title="公開活動Y",
            deal=self.deal,
            owner=self.owner_u,
            user=self.owner_u,
        )
        res = self._client(self.viewer_u).get(reverse("deals:deal_detail", args=[self.deal.pk]))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        self.assertIn("公開活動Y", html)
        self.assertNotIn("秘密の活動X", html)
        self.assertIn("ほかに見えない活動が 1 件あります", html)
        # 案件を直せない viewer_u には「新規活動報告」ボタンを出さない
        self.assertNotIn("新規活動報告", html)

    def test_activity_creation_and_relink_require_editable_deal_or_campaign(self):
        # creator_only の案件で owner != self.other_editor -> other_editor は閲覧可・編集不可
        dl_co = DealList.objects.create(
            name="A52_DL_CO",
            access_list=self.acl,
            edit_scope=DealList.EditScope.CREATOR_ONLY,
            created_by=self.admin_u,
        )
        deal_uneditable = create_test_deal(
            name="A52編集不可案件",
            company=self.company,
            deal_list=dl_co,
            owner=self.owner_u,
        )
        cl_co = CampaignList.objects.create(
            name="A52_CL_CO",
            access_list=self.acl,
            edit_scope=CampaignList.EditScope.CREATOR_ONLY,
            created_by=self.admin_u,
        )
        camp_uneditable = create_test_campaign(
            name="A52編集不可CP",
            campaign_list=cl_co,
            owner=self.owner_u,
            created_by=self.owner_u,
        )

        # ActivityForm 選択肢に含まれない
        form = ActivityForm(user=self.other_editor)
        self.assertNotIn(deal_uneditable, form.fields["deal"].queryset)
        self.assertNotIn(camp_uneditable, form.fields["campaign"].queryset)
        self.assertIn(self.deal, form.fields["deal"].queryset)

        # 直URL (?deal_id= / ?campaign=) と直POST で 403
        create_url = reverse("activities:activity_create")
        self.assertEqual(
            self._client(self.other_editor).get(create_url + f"?deal_id={deal_uneditable.pk}").status_code,
            403,
        )
        self.assertEqual(
            self._client(self.other_editor).get(create_url + f"?campaign={camp_uneditable.pk}").status_code,
            403,
        )
        payload = {
            "activity_type": ActivityType.PHONE,
            "occurred_at": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            "deal": str(deal_uneditable.pk),
            "memo": "不正紐づけ",
        }
        self.assertEqual(self._client(self.other_editor).post(create_url, data=payload).status_code, 403)
        self.assertFalse(Activity.objects.filter(memo="不正紐づけ").exists())

        # 既存活動：すでに紐付く編集不可案件は、他項目変更時は維持でき、別の編集不可案件へ付け替えは 403
        act_with_other_ed = create_test_activity(
            title="ActStay",
            deal=deal_uneditable,
            owner=self.owner_u,
            user=self.owner_u,
        )
        ActivityUser.objects.create(
            activity=act_with_other_ed, user=self.other_editor, role=UserRole.SUPPORT
        )
        res_keep = self._client(self.other_editor).post(
            reverse("activities:activity_update", args=[act_with_other_ed.pk]),
            data={
                "title": "ActStay更新",
                "activity_type": ActivityType.PHONE,
                "occurred_at": timezone.localtime(act_with_other_ed.occurred_at).strftime("%Y-%m-%dT%H:%M"),
                "deal": str(deal_uneditable.pk),
                "memo": "内容変更のみ",
            },
        )
        self.assertEqual(res_keep.status_code, 302)
        act_with_other_ed.refresh_from_db()
        self.assertEqual(act_with_other_ed.deal_id, deal_uneditable.pk)
        self.assertEqual(act_with_other_ed.title, "ActStay更新")

        # 別リストへの付け替え（deal2 も編集不可）は 403
        deal_uneditable2 = create_test_deal(
            name="A52編集不可案件2",
            company=self.company,
            deal_list=dl_co,
            owner=self.owner_u,
        )
        res_relink = self._client(self.other_editor).post(
            reverse("activities:activity_update", args=[act_with_other_ed.pk]),
            data={
                "title": "ActRelink",
                "activity_type": ActivityType.PHONE,
                "occurred_at": timezone.localtime(act_with_other_ed.occurred_at).strftime("%Y-%m-%dT%H:%M"),
                "deal": str(deal_uneditable2.pk),
            },
        )
        self.assertEqual(res_relink.status_code, 403)

    def test_activity_user_manage_and_add_enforces_section_4_16(self):
        act = create_test_activity(
            title="Act416", deal=self.deal, owner=self.owner_u, user=self.owner_u
        )
        self.assertTrue(can_add_activity_participant(act, self.viewer_u))
        self.assertFalse(can_add_activity_participant(act, self.outsider_u))

        # 管理画面の候補検索：閲覧者以上のみ、リストACL管理者名を表示
        res = self._client(self.owner_u).get(
            reverse("activities:activity_users_manage", args=[act.pk]) + "?wizard=1&q=a52_"
        )
        self.assertEqual(res.status_code, 200)
        cand_ids = {u.pk for u in res.context["candidate_users"]}
        self.assertIn(self.viewer_u.pk, cand_ids)
        self.assertNotIn(self.outsider_u.pk, cand_ids)
        self.assertContains(res, self.admin_u.display_name)

        # 直接 POST / サービス呼出で ACL 外ユーザーを追加しようとすると拒否
        res_post = self._client(self.owner_u).post(
            reverse("activities:activity_add_user", args=[act.pk]),
            data={"user": str(self.outsider_u.pk), "role": UserRole.SUPPORT},
            follow=True,
        )
        self.assertContains(res_post, "閲覧権限がないため追加できません")
        self.assertFalse(ActivityUser.objects.filter(activity=act, user=self.outsider_u).exists())
        with self.assertRaises(ValidationError):
            add_activity_user(act, self.outsider_u)

    def test_django_admin_enforces_acl_on_activity_and_email_template(self):
        for u in (self.admin_u, self.other_editor, self.viewer_u):
            u.is_staff = True
            u.save(update_fields=["is_staff"])

        act_owned = create_test_activity(
            title="AdminAct", activity_list=self.al_co, owner=self.owner_u, user=self.owner_u
        )
        cl = create_restricted_campaign_list(
            self.admin_u,
            name="AdminCampL",
            extra_viewers=[self.viewer_u],
        )
        camp = create_test_campaign(name="AdminCamp", owner=self.admin_u, created_by=self.admin_u, campaign_list=cl)

        rf = RequestFactory()
        req_su = rf.get("/admin/")
        req_su.user = self.superuser
        req_admin = rf.get("/admin/")
        req_admin.user = self.admin_u
        req_view = rf.get("/admin/")
        req_view.user = self.viewer_u

        act_admin = admin.site._registry[Activity]
        self.assertEqual(set(act_admin.get_queryset(req_view)), {act_owned})
        self.assertFalse(act_admin.has_change_permission(req_view, act_owned))
        self.assertFalse(act_admin.has_delete_permission(req_view, act_owned))
        self.assertTrue(act_admin.has_delete_permission(req_admin, act_owned))
        self.assertTrue(act_admin.has_change_permission(req_su, act_owned))

        tpl_admin = admin.site._registry[EmailTemplate]
        _grant_perms(self.admin_u, ("mailings", "change_campaign"), ("mailings", "view_campaign"))
        self.assertEqual(set(tpl_admin.get_queryset(req_admin)), {camp.template})
        self.assertFalse(tpl_admin.has_change_permission(req_view, camp.template))
        self.assertFalse(tpl_admin.has_delete_permission(req_view, camp.template))
        self.assertEqual(set(tpl_admin.get_queryset(req_su)), {camp.template})
