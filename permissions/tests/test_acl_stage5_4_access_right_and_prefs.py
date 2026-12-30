"""ACL 5-4（キャンペーン・活動の選び直し・連動戻し・帯・リスト列・色と非表示）テスト。"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from activities.forms import ActivityForm
from activities.models import (
    Activity,
    ActivityList,
    ActivityListPreference,
    ActivityType,
    ActivityUser,
)
from activities.permissions import can_view_activity, visible_activities_for
from activities.services_access_right import (
    can_change_activity_list,
    change_activity_access_right,
)
from companies.models import Company
from deals.models import DealList
from mailings.models import (
    Campaign,
    CampaignList,
    CampaignListPreference,
    MailingList,
)
from mailings.services.access_right import (
    can_change_campaign_list,
    change_campaign_access_right,
)
from mailings.services.permissions import can_view_campaign, visible_campaigns_for
from permissions.list_pref_services import save_list_preference
from permissions.models import ACLEntry, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_acl,
    create_restricted_activity_list,
    create_restricted_campaign_list,
    create_restricted_deal_list,
    create_test_activity,
    create_test_campaign,
    create_test_deal,
)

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


class CampaignAccessRightTests(TestCase):
    def setUp(self):
        self.viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.su = User.objects.create_superuser(
            username="su54c", email="su54c@example.com", password="pw",
            last_name="鈴木", first_name="太郎",
        )
        self.alice = User.objects.create_user(
            username="alice54c", email="alice54c@example.com", password="pw",
            last_name="田中", first_name="花子", role=self.viewer_role,
        )
        self.bob = User.objects.create_user(
            username="bob54c", email="bob54c@example.com", password="pw",
            last_name="佐藤", first_name="次郎", role=self.viewer_role,
        )
        self.carol = User.objects.create_user(
            username="carol54c", email="carol54c@example.com", password="pw",
            last_name="高橋", first_name="三郎", role=self.viewer_role,
        )
        self.viewer = User.objects.create_user(
            username="viewer54c", email="viewer54c@example.com", password="pw",
            last_name="伊藤", first_name="四郎", role=self.viewer_role,
        )

        _grant_perms(
            self.alice,
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
        )
        _grant_perms(
            self.bob,
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
        )
        _grant_perms(
            self.carol,
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
        )
        _grant_perms(
            self.viewer,
            ("mailings", "view_campaign"),
            ("mailings", "change_campaign"),
        )

        # リスト1: alice(admin), bob(editor), viewer(viewer)
        self.cl1 = create_restricted_campaign_list(
            self.alice,
            name="CPリスト1",
        )
        _add_acl_user(self.cl1.access_list, self.bob, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(self.cl1.access_list, self.viewer, AclPermissionLevel.VIEWER, 10)

        # リスト2: alice(admin), bob(editor), carol(editor) — viewer は外れる
        self.cl2 = create_restricted_campaign_list(
            self.alice,
            name="CPリスト2",
        )
        _add_acl_user(self.cl2.access_list, self.bob, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(self.cl2.access_list, self.carol, AclPermissionLevel.EDITOR, 3)

        # リスト3(作成者のみ): alice(admin), bob(editor)
        self.cl_creator_only = create_restricted_campaign_list(
            self.alice,
            name="CPリスト作成者のみ",
            edit_scope=CampaignList.EditScope.CREATOR_ONLY,
        )
        _add_acl_user(
            self.cl_creator_only.access_list, self.bob, AclPermissionLevel.EDITOR, 2
        )

        # 無効リスト
        self.cl_disabled = CampaignList.objects.create(
            name="無効CPリスト",
            access_list=self.cl2.access_list,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=True,
            is_default=False,
            created_by=self.alice,
        )

        self.campaign = create_test_campaign(
            name="アクセス権テストCP",
            created_by=self.alice,
            owner=self.alice,
            campaign_list=self.cl1,
            status=Campaign.Status.DRAFT,
        )

    def test_editor_can_reassign_via_select_confirm_and_records_log(self):
        client = Client()
        client.force_login(self.bob)

        detail_url = reverse("mailings:campaign_detail", kwargs={"pk": self.campaign.pk})
        detail_res = client.get(detail_url)
        self.assertEqual(detail_res.status_code, 200)
        access_url = reverse(
            "mailings:campaign_access_right", kwargs={"pk": self.campaign.pk}
        )
        self.assertContains(detail_res, access_url)

        sel_res = client.get(access_url)
        self.assertEqual(sel_res.status_code, 200)
        self.assertContains(sel_res, self.cl2.name)
        self.assertNotContains(sel_res, self.cl_disabled.name)

        post_sel = client.post(
            access_url,
            {"step": "select", "campaign_list": str(self.cl2.pk)},
        )
        self.assertEqual(post_sel.status_code, 302)
        confirm_res = client.get(post_sel["Location"])
        self.assertEqual(confirm_res.status_code, 200)
        # viewer が見られなくなり、carol が新たに見られる（スーパーユーザー su54c は含まない）
        self.assertEqual(confirm_res.context["lost_count"], 1)
        self.assertEqual(confirm_res.context["gained_count"], 1)
        self.assertContains(confirm_res, self.viewer.username)
        self.assertContains(confirm_res, self.carol.username)
        self.assertNotContains(confirm_res, self.su.username)

        exec_res = client.post(
            access_url,
            {"step": "execute", "target": str(self.cl2.pk)},
        )
        self.assertEqual(exec_res.status_code, 302)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.campaign_list_id, self.cl2.pk)

        log = ActionLog.objects.filter(
            action="campaign_list_changed", object_id=str(self.campaign.pk)
        ).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.data["kind"], "reselect")
        self.assertEqual(log.data["from_campaign_list_id"], str(self.cl1.pk))
        self.assertEqual(log.data["to_campaign_list_id"], str(self.cl2.pk))

    def test_scheduled_done_failed_allowed_but_sending_and_archived_rejected(self):
        for st in (
            Campaign.Status.SCHEDULED,
            Campaign.Status.DONE,
            Campaign.Status.FAILED,
        ):
            self.campaign.status = st
            self.campaign.is_archived = False
            self.campaign.save(update_fields=["status", "is_archived"])
            self.assertTrue(can_change_campaign_list(self.alice, self.campaign))

        self.campaign.status = Campaign.Status.SENDING
        self.campaign.save(update_fields=["status"])
        self.assertFalse(can_change_campaign_list(self.alice, self.campaign))
        client = Client()
        client.force_login(self.alice)
        res = client.get(
            reverse("mailings:campaign_access_right", kwargs={"pk": self.campaign.pk})
        )
        self.assertEqual(res.status_code, 302)
        with self.assertRaises(ValidationError):
            change_campaign_access_right(
                self.campaign, self.alice, target_campaign_list=self.cl2
            )

        self.campaign.status = Campaign.Status.DRAFT
        self.campaign.is_archived = True
        self.campaign.save(update_fields=["status", "is_archived"])
        self.assertFalse(can_change_campaign_list(self.alice, self.campaign))
        with self.assertRaises(ValidationError):
            change_campaign_access_right(
                self.campaign, self.alice, target_campaign_list=self.cl2
            )

    def test_viewer_and_no_perm_denied_and_pencil_hidden(self):
        client = Client()
        client.force_login(self.viewer)
        detail_res = client.get(
            reverse("mailings:campaign_detail", kwargs={"pk": self.campaign.pk})
        )
        self.assertEqual(detail_res.status_code, 200)
        access_url = reverse(
            "mailings:campaign_access_right", kwargs={"pk": self.campaign.pk}
        )
        self.assertNotContains(detail_res, access_url)
        self.assertEqual(client.get(access_url).status_code, 403)
        self.assertEqual(
            client.post(
                access_url,
                {"step": "execute", "target": str(self.cl2.pk)},
            ).status_code,
            403,
        )

    def test_prevents_self_lockout_and_owner_non_editor_except_superuser(self):
        # bob(owner=alice) が creator_only の cl_creator_only に変更すると bob 自身が編集不可になるため拒否
        client = Client()
        client.force_login(self.bob)
        access_url = reverse(
            "mailings:campaign_access_right", kwargs={"pk": self.campaign.pk}
        )
        res = client.post(
            access_url,
            {"step": "select", "campaign_list": str(self.cl_creator_only.pk)},
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "編集できなくなる")

        # carol のみに開かれたリストへ変更しようとする場合：現 owner (alice) が編集者以上でないため拒否
        cl_only_bob_carol = create_restricted_campaign_list(
            self.bob,
            name="alice不在CPリスト",
        )
        _add_acl_user(
            cl_only_bob_carol.access_list, self.carol, AclPermissionLevel.EDITOR, 2
        )
        res_owner = client.post(
            access_url,
            {"step": "select", "campaign_list": str(cl_only_bob_carol.pk)},
        )
        self.assertEqual(res_owner.status_code, 200)
        self.assertContains(res_owner, "owner")

        # スーパーユーザーなら強制変更できる
        updated = change_campaign_access_right(
            self.campaign, self.su, target_campaign_list=cl_only_bob_carol
        )
        self.assertEqual(updated.campaign_list_id, cl_only_bob_carol.pk)


class ActivityAccessRightTests(TestCase):
    def setUp(self):
        self.viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.su = User.objects.create_superuser(
            username="su54a", email="su54a@example.com", password="pw",
            last_name="鈴木", first_name="管理",
        )
        self.alice = User.objects.create_user(
            username="alice54a", email="alice54a@example.com", password="pw",
            last_name="田中", first_name="一", role=self.viewer_role,
        )
        self.bob = User.objects.create_user(
            username="bob54a", email="bob54a@example.com", password="pw",
            last_name="佐藤", first_name="二", role=self.viewer_role,
        )
        self.carol = User.objects.create_user(
            username="carol54a", email="carol54a@example.com", password="pw",
            last_name="高橋", first_name="三", role=self.viewer_role,
        )
        self.viewer = User.objects.create_user(
            username="viewer54a", email="viewer54a@example.com", password="pw",
            last_name="伊藤", first_name="四", role=self.viewer_role,
        )
        self.attendee = User.objects.create_user(
            username="att54a", email="att54a@example.com", password="pw",
            last_name="渡辺", first_name="五", role=self.viewer_role,
        )

        perms = [
            ("activities", "view_activity"),
            ("activities", "change_activity"),
            ("deals", "view_deal"),
            ("mailings", "view_campaign"),
        ]
        for u in (self.alice, self.bob, self.carol, self.viewer, self.attendee):
            _grant_perms(u, *perms)

        self.deal_list = create_restricted_deal_list(
            self.alice,
            name="案件リスト54",
        )
        _add_acl_user(self.deal_list.access_list, self.bob, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(self.deal_list.access_list, self.viewer, AclPermissionLevel.VIEWER, 10)
        _add_acl_user(self.deal_list.access_list, self.attendee, AclPermissionLevel.VIEWER, 11)

        self.al1 = create_restricted_activity_list(
            self.alice,
            name="活動リスト1",
        )
        _add_acl_user(self.al1.access_list, self.bob, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(self.al1.access_list, self.viewer, AclPermissionLevel.VIEWER, 10)

        self.al2 = create_restricted_activity_list(
            self.alice,
            name="活動リスト2",
        )
        _add_acl_user(self.al2.access_list, self.bob, AclPermissionLevel.EDITOR, 2)
        _add_acl_user(self.al2.access_list, self.carol, AclPermissionLevel.EDITOR, 3)

        self.company = Company.objects.create(organization="確認会社54", created_by=self.alice)
        self.deal = create_test_deal(
            name="案件54",
            company=self.company,
            owner=self.alice,
            created_by=self.alice,
            deal_list=self.deal_list,
        )
        self.deal_activity = create_test_activity(
            title="案件連動活動54",
            deal=self.deal,
            user=self.alice,
            created_by=self.alice,
            owner=self.alice,
        )
        ActivityUser.objects.create(activity=self.deal_activity, user=self.bob)
        ActivityUser.objects.create(activity=self.deal_activity, user=self.attendee)

        self.standalone_activity = create_test_activity(
            title="独立活動54",
            activity_list=self.al1,
            user=self.alice,
            created_by=self.alice,
            owner=self.alice,
        )

    def test_detach_and_relink_flow_with_banner_and_participant_note(self):
        client = Client()
        client.force_login(self.bob)

        detail_url = reverse(
            "activities:activity_detail", kwargs={"pk": self.deal_activity.pk}
        )
        access_url = reverse(
            "activities:activity_access_right", kwargs={"pk": self.deal_activity.pk}
        )

        # 連動状態では帯なし
        res_before = client.get(detail_url)
        self.assertNotContains(res_before, "案件と別のアクセス権です")
        self.assertContains(res_before, "案件に連動")

        # 活動リスト2 へ切り離す
        post_sel = client.post(
            access_url,
            {"step": "select", "activity_list": str(self.al2.pk)},
        )
        self.assertEqual(post_sel.status_code, 302)
        confirm_res = client.get(post_sel["Location"])
        self.assertEqual(confirm_res.status_code, 200)
        # viewer は失い、attendee（同席者）と su は lost から除外される、carol は得る
        self.assertEqual(confirm_res.context["lost_count"], 1)
        self.assertEqual(confirm_res.context["gained_count"], 1)
        self.assertContains(confirm_res, self.viewer.username)
        self.assertNotContains(confirm_res, self.attendee.username)
        self.assertNotContains(confirm_res, self.su.username)
        self.assertContains(confirm_res, "当事者特例")

        exec_res = client.post(
            access_url,
            {"step": "execute", "target": str(self.al2.pk)},
        )
        self.assertEqual(exec_res.status_code, 302)
        self.deal_activity.refresh_from_db()
        self.assertEqual(self.deal_activity.activity_list_id, self.al2.pk)

        res_detached = client.get(detail_url)
        self.assertContains(res_detached, "案件と別のアクセス権です")
        self.assertContains(res_detached, "案件に連動へ戻す")

        detach_log = ActionLog.objects.filter(
            action="activity_list_changed", object_id=str(self.deal_activity.pk)
        ).order_by("-created_at").first()
        self.assertIsNotNone(detach_log)
        self.assertEqual(detach_log.data["kind"], "detach")

        # 当事者特例のみで閲覧している attendee には帯・リスト名・鉛筆を出さない
        att_client = Client()
        att_client.force_login(self.attendee)
        res_att = att_client.get(detail_url)
        self.assertEqual(res_att.status_code, 200)
        self.assertNotContains(res_att, "案件と別のアクセス権です")
        self.assertNotContains(res_att, self.al2.name)
        self.assertNotContains(res_att, access_url)

        # 連動へ戻す
        relink_confirm = client.get(f"{access_url}?confirm=1&target=relink")
        self.assertEqual(relink_confirm.status_code, 200)
        relink_exec = client.post(
            access_url,
            {"step": "execute", "target": "relink"},
        )
        self.assertEqual(relink_exec.status_code, 302)
        self.deal_activity.refresh_from_db()
        self.assertIsNone(self.deal_activity.activity_list_id)
        relink_log = ActionLog.objects.filter(
            action="activity_list_changed", object_id=str(self.deal_activity.pk)
        ).order_by("-created_at").first()
        self.assertEqual(relink_log.data["kind"], "relink")

    def test_relink_rejected_when_related_deal_or_campaign_archived(self):
        self.deal_activity.activity_list = self.al2
        self.deal_activity.save(update_fields=["activity_list"])
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])

        client = Client()
        client.force_login(self.alice)
        detail_url = reverse(
            "activities:activity_detail", kwargs={"pk": self.deal_activity.pk}
        )
        res_detail = client.get(detail_url)
        self.assertContains(res_detail, "案件と別のアクセス権です")
        self.assertNotContains(res_detail, "案件に連動へ戻す")

        access_url = reverse(
            "activities:activity_access_right", kwargs={"pk": self.deal_activity.pk}
        )
        res_relink_get = client.get(f"{access_url}?confirm=1&target=relink")
        self.assertEqual(res_relink_get.status_code, 200)
        self.assertContains(res_relink_get, "アーカイブ済み")
        with self.assertRaises(ValidationError):
            change_activity_access_right(
                self.deal_activity, self.alice, target_activity_list=None
            )

    def test_archived_activity_and_self_lockout_and_owner_check(self):
        self.standalone_activity.is_archived = True
        self.standalone_activity.save(update_fields=["is_archived"])
        self.assertFalse(can_change_activity_list(self.alice, self.standalone_activity))
        with self.assertRaises(ValidationError):
            change_activity_access_right(
                self.standalone_activity, self.alice, target_activity_list=self.al2
            )

        self.standalone_activity.is_archived = False
        self.standalone_activity.save(update_fields=["is_archived"])
        al_creator_only = create_restricted_activity_list(
            self.alice,
            name="作成者のみ活動リスト54",
            edit_scope=ActivityList.EditScope.CREATOR_ONLY,
        )
        _add_acl_user(
            al_creator_only.access_list, self.bob, AclPermissionLevel.EDITOR, 2
        )
        with self.assertRaises(PermissionDenied):
            change_activity_access_right(
                self.standalone_activity, self.bob, target_activity_list=al_creator_only
            )

        al_no_alice = create_restricted_activity_list(
            self.bob,
            name="alice不在活動リスト54",
        )
        _add_acl_user(
            al_no_alice.access_list, self.carol, AclPermissionLevel.EDITOR, 2
        )
        with self.assertRaises(ValidationError):
            change_activity_access_right(
                self.standalone_activity, self.bob, target_activity_list=al_no_alice
            )
        updated = change_activity_access_right(
            self.standalone_activity, self.su, target_activity_list=al_no_alice
        )
        self.assertEqual(updated.activity_list_id, al_no_alice.pk)


class CampaignAndActivityListPreferencesTests(TestCase):
    def setUp(self):
        self.viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.su = User.objects.create_superuser(
            username="su54p", email="su54p@example.com", password="pw",
        )
        self.alice = User.objects.create_user(
            username="alice54p", email="alice54p@example.com", password="pw",
            role=self.viewer_role,
        )
        self.bob = User.objects.create_user(
            username="bob54p", email="bob54p@example.com", password="pw",
            role=self.viewer_role,
        )
        _grant_perms(
            self.alice,
            ("mailings", "view_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "view_campaignlist"),
            ("activities", "view_activity"),
            ("activities", "add_activity"),
            ("activities", "view_activitylist"),
            ("companies", "view_company"),
            ("deals", "view_deal"),
        )
        _grant_perms(
            self.bob,
            ("mailings", "view_campaign"),
            ("activities", "view_activity"),
        )

        self.cl_visible = create_restricted_campaign_list(
            self.alice, name="CP表示リスト"
        )
        _add_acl_user(self.cl_visible.access_list, self.bob, AclPermissionLevel.VIEWER, 2)
        self.cl_hidden = create_restricted_campaign_list(
            self.alice, name="CP非表示リスト"
        )
        _add_acl_user(self.cl_hidden.access_list, self.bob, AclPermissionLevel.VIEWER, 2)
        self.cl_other = create_restricted_campaign_list(self.su, name="CP他者リスト")

        self.al_visible = create_restricted_activity_list(
            self.alice, name="活動表示リスト"
        )
        _add_acl_user(self.al_visible.access_list, self.bob, AclPermissionLevel.VIEWER, 2)
        self.al_hidden = create_restricted_activity_list(
            self.alice, name="活動非表示リスト"
        )
        _add_acl_user(self.al_hidden.access_list, self.bob, AclPermissionLevel.VIEWER, 2)
        self.al_other = create_restricted_activity_list(self.su, name="活動他者リスト")

        self.dl_open = create_restricted_deal_list(self.alice, name="案件公開リスト")
        self.company = Company.objects.create(organization="会社54P", created_by=self.alice)
        self.deal = create_test_deal(
            name="案件54P",
            company=self.company,
            owner=self.alice,
            created_by=self.alice,
            deal_list=self.dl_open,
        )

        self.camp_visible = create_test_campaign(
            name="見えるCP", created_by=self.alice, owner=self.alice, campaign_list=self.cl_visible
        )
        self.camp_hidden = create_test_campaign(
            name="隠すCP", created_by=self.alice, owner=self.alice, campaign_list=self.cl_hidden
        )

        self.act_visible = create_test_activity(
            title="見える活動",
            deal=self.deal,
            activity_list=self.al_visible,
            user=self.alice,
            created_by=self.alice,
            owner=self.alice,
        )
        self.act_hidden = create_test_activity(
            title="隠す活動",
            deal=self.deal,
            activity_list=self.al_hidden,
            user=self.alice,
            created_by=self.alice,
            owner=self.alice,
        )
        self.act_linked_hidden_cp = create_test_activity(
            title="隠すCP連動活動",
            campaign=self.camp_hidden,
            user=self.alice,
            created_by=self.alice,
            owner=self.alice,
        )

    def test_list_prefs_index_save_colors_toggle_visibility_and_isolation(self):
        client = Client()
        client.force_login(self.alice)

        index_url = reverse("permissions:list_pref_index")
        res = client.get(index_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "キャンペーンリスト")
        self.assertContains(res, "活動リスト")
        self.assertContains(res, self.cl_visible.name)
        self.assertContains(res, self.al_visible.name)
        self.assertNotContains(res, self.cl_other.name)
        self.assertNotContains(res, self.al_other.name)

        # 色保存
        res_color = client.post(
            reverse(
                "permissions:campaign_list_pref_colors",
                kwargs={"list_pk": self.cl_visible.pk},
            ),
            {"background_color": "#112233", "text_color": "#ffffff"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_color.status_code, 200)
        pref = CampaignListPreference.objects.get(
            user=self.alice, campaign_list=self.cl_visible
        )
        self.assertEqual(pref.background_color, "#112233")
        self.assertEqual(pref.text_color, "#ffffff")
        self.assertFalse(pref.is_hidden)

        # 表示切替（色は維持される）
        res_toggle = client.post(
            reverse(
                "permissions:campaign_list_pref_toggle_visibility",
                kwargs={"list_pk": self.cl_visible.pk},
            ),
            follow=True,
        )
        self.assertEqual(res_toggle.status_code, 200)
        pref.refresh_from_db()
        self.assertTrue(pref.is_hidden)
        self.assertEqual(pref.background_color, "#112233")

        # 活動リストも全編集リスト非表示警告を含めて確認
        save_list_preference(
            user=self.alice,
            kind="activity_list",
            target_list=self.al_visible,
            background_color="#abcdef",
            text_color="",
            is_hidden=True,
        )
        res_act_toggle = client.post(
            reverse(
                "permissions:activity_list_pref_toggle_visibility",
                kwargs={"list_pk": self.al_hidden.pk},
            ),
            follow=True,
        )
        self.assertEqual(res_act_toggle.status_code, 200)
        self.assertContains(res_act_toggle, "編集できる活動リストをすべて非表示にすると")

        # 閲覧権限のないリストは 404
        res_404 = client.post(
            reverse(
                "permissions:activity_list_pref_colors",
                kwargs={"list_pk": self.al_other.pk},
            ),
            {"background_color": "#000000", "text_color": "#ffffff"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_404.status_code, 404)

    def test_hidden_applies_to_lists_and_company_detail_but_not_details_forms_unfollowed_or_permissions(self):
        save_list_preference(
            user=self.alice,
            kind="campaign_list",
            target_list=self.cl_hidden,
            background_color="#ffe4e6",
            text_color="#881337",
            is_hidden=True,
        )
        save_list_preference(
            user=self.alice,
            kind="activity_list",
            target_list=self.al_hidden,
            background_color="#e0f2fe",
            text_color="#0c4a6e",
            is_hidden=True,
        )

        client = Client()
        client.force_login(self.alice)

        # 1. キャンペーン一覧：隠した CP は非表示、include_hidden=1 で表示。リスト列にも色が出る
        camp_list_url = reverse("mailings:campaign_list")
        res_camp_list = client.get(camp_list_url)
        self.assertEqual(res_camp_list.status_code, 200)
        self.assertContains(res_camp_list, self.camp_visible.name)
        self.assertNotContains(res_camp_list, self.camp_hidden.name)
        self.assertContains(res_camp_list, self.cl_visible.name)

        res_camp_list_all = client.get(f"{camp_list_url}?include_hidden=1")
        self.assertContains(res_camp_list_all, self.camp_hidden.name)
        self.assertContains(res_camp_list_all, "#ffe4e6")

        # 2. 管理一覧 (/campaign-lists/, /activity-lists/)
        res_mgmt_cl = client.get(reverse("permissions:campaign_list_list"))
        self.assertNotContains(res_mgmt_cl, self.cl_hidden.name)
        res_mgmt_cl_all = client.get(
            reverse("permissions:campaign_list_list") + "?include_hidden=1"
        )
        self.assertContains(res_mgmt_cl_all, self.cl_hidden.name)
        self.assertContains(res_mgmt_cl_all, "#ffe4e6")

        res_mgmt_al = client.get(reverse("permissions:activity_list_list"))
        self.assertNotContains(res_mgmt_al, self.al_hidden.name)
        res_mgmt_al_all = client.get(
            reverse("permissions:activity_list_list") + "?include_hidden=1"
        )
        self.assertContains(res_mgmt_al_all, self.al_hidden.name)

        # 3. 活動一覧：隠した活動リストと、隠したキャンペーンリスト連動活動が隠れ、include_hidden=1 で戻る
        act_list_url = reverse("activities:activity_list")
        res_act_list = client.get(act_list_url, {"status": "active", "mode": "all"})
        self.assertEqual(res_act_list.status_code, 200)
        self.assertContains(res_act_list, self.act_visible.title)
        self.assertNotContains(res_act_list, self.act_hidden.title)
        self.assertNotContains(res_act_list, self.act_linked_hidden_cp.title)
        # 独立設定の活動には「案件と別」マーク
        self.assertContains(res_act_list, "案件と別")

        res_act_list_all = client.get(
            act_list_url, {"status": "active", "mode": "all", "include_hidden": "1"}
        )
        self.assertContains(res_act_list_all, self.act_hidden.title)
        self.assertContains(res_act_list_all, self.act_linked_hidden_cp.title)
        self.assertContains(res_act_list_all, "#e0f2fe")

        # 4. 会社詳細の活動表も非表示を除外、include_hidden=1 で表示
        company_url = reverse("companies:company_detail", kwargs={"pk": self.company.pk})
        res_comp = client.get(company_url)
        self.assertContains(res_comp, self.act_visible.title)
        self.assertNotContains(res_comp, self.act_hidden.title)
        res_comp_all = client.get(f"{company_url}?include_hidden=1")
        self.assertContains(res_comp_all, self.act_hidden.title)

        # 5. 詳細・権限・作成選択肢・未フォロー一覧では隠さない
        self.assertEqual(
            client.get(
                reverse("mailings:campaign_detail", kwargs={"pk": self.camp_hidden.pk})
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("activities:activity_detail", kwargs={"pk": self.act_hidden.pk})
            ).status_code,
            200,
        )
        self.assertTrue(can_view_campaign(self.alice, self.camp_hidden))
        self.assertTrue(can_view_activity(self.alice, self.act_hidden))
        self.assertIn(self.camp_hidden, visible_campaigns_for(self.alice))
        self.assertIn(self.act_hidden, visible_activities_for(self.alice))

        form = ActivityForm(user=self.alice)
        self.assertIn(self.al_hidden, form.fields["activity_list"].queryset)

        res_unfollowed = client.get(
            reverse(
                "activities:campaign_unfollowed_list",
                kwargs={"campaign_id": self.camp_hidden.pk},
            )
        )
        self.assertEqual(res_unfollowed.status_code, 200)

        # 6. 別ユーザー bob の一覧には影響しない
        bob_client = Client()
        bob_client.force_login(self.bob)
        self.assertContains(bob_client.get(camp_list_url), self.camp_hidden.name)
        self.assertContains(
            bob_client.get(act_list_url, {"status": "active", "mode": "all"}),
            self.act_hidden.title,
        )
