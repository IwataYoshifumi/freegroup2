"""ACL 5-1（Campaign / Activity へのリスト・owner 追加、制約、作成・複製、移行、削除拒否、Admin）テスト。"""

from __future__ import annotations

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from activities.admin import ActivityAdmin
from activities.forms import ActivityForm
from activities.models import Activity, ActivityList, ActivityType, Direction
from activities.permissions import (
    accessible_activity_list_ids,
    editable_activity_list_ids,
    validate_editable_activity_list,
)
from companies.models import Company
from deals.models import Deal
from mailings.models import Campaign, CampaignList, EmailTemplate
from mailings.services.campaign_actions import duplicate_campaign
from mailings.services.permissions import (
    accessible_campaign_list_ids,
    editable_campaign_list_ids,
    validate_editable_campaign_list,
)
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.list_services import delete_entity_list
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_test_activity,
    create_test_campaign,
    create_test_deal,
)

User = get_user_model()


def _create_acl_with_roles(
    *,
    name: str,
    admin_user,
    editors=(),
    viewers=(),
) -> AccessList:
    entries = [
        {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": admin_user}
    ]
    order = 2
    for u in editors:
        entries.append(
            {"order": order, "permission_level": AclPermissionLevel.EDITOR, "target": u}
        )
        order += 1
    for u in viewers:
        entries.append(
            {"order": order, "permission_level": AclPermissionLevel.VIEWER, "target": u}
        )
        order += 1
    return AccessListService.create_access_list(
        name=name,
        created_by=admin_user,
        entries=entries,
        enforce_permissions=False,
    ).access_list


class CampaignAndActivityListStage51Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        cls.superuser = User.objects.create_superuser(
            username="acl51_su", email="su@example.com", password="pw"
        )
        cls.user_a = User.objects.create_user(
            username="acl51_a", email="a@example.com", password="pw", role=sales_role
        )
        cls.user_a.groups.set(sales_role.default_groups.all())
        cls.user_b = User.objects.create_user(
            username="acl51_b", email="b@example.com", password="pw", role=sales_role
        )
        cls.user_b.groups.set(sales_role.default_groups.all())
        cls.no_list_user = User.objects.create_user(
            username="acl51_nolist", email="nl@example.com", password="pw", role=sales_role
        )
        cls.no_list_user.groups.set(sales_role.default_groups.all())
        cls.staff_user = User.objects.create_user(
            username="acl51_staff", email="staff@example.com", password="pw", role=viewer_role, is_staff=True
        )
        cls.staff_user.groups.add(Group.objects.get(name="activity_editor"))
        for codename in ("view_campaign", "add_campaign", "change_campaign"):
            for u in (cls.user_a, cls.user_b, cls.no_list_user):
                u.user_permissions.add(
                    Permission.objects.get(content_type__app_label="mailings", codename=codename)
                )

        cls.company = Company.objects.create(organization="5-1検証株式会社")
        cls.deal_a = create_test_deal(name="A案件51", company=cls.company, owner=cls.user_a)

        # ACL
        cls.acl_a_edit = _create_acl_with_roles(
            name="ACL51_A編集",
            admin_user=cls.user_a,
            editors=[cls.staff_user],
        )
        cls.acl_a_view = _create_acl_with_roles(
            name="ACL51_A閲覧",
            admin_user=cls.user_b,
            viewers=[cls.user_a],
        )
        cls.acl_b_only = _create_acl_with_roles(
            name="ACL51_B専用",
            admin_user=cls.user_b,
        )
        cls.acl_ab_edit = _create_acl_with_roles(
            name="ACL51_AB編集",
            admin_user=cls.user_a,
            editors=[cls.user_b],
        )

        # CampaignLists
        cls.cl_a1 = CampaignList.objects.create(
            name="Aキャンペーンリスト",
            access_list=cls.acl_a_edit,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_a,
        )
        cls.cl_a_view = CampaignList.objects.create(
            name="A閲覧専用キャンペーンリスト",
            access_list=cls.acl_a_view,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_b,
        )
        cls.cl_b_only = CampaignList.objects.create(
            name="B専用キャンペーンリスト",
            access_list=cls.acl_b_only,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_b,
        )
        cls.cl_ab = CampaignList.objects.create(
            name="AB共通キャンペーンリスト",
            access_list=cls.acl_ab_edit,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_a,
        )
        cls.cl_disabled = CampaignList.objects.create(
            name="無効キャンペーンリスト",
            access_list=cls.acl_a_edit,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=True,
            created_by=cls.user_a,
        )

        # ActivityLists
        cls.al_a1 = ActivityList.objects.create(
            name="A活動リスト",
            access_list=cls.acl_a_edit,
            edit_scope=ActivityList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_a,
        )
        cls.al_a2 = ActivityList.objects.create(
            name="A活動リスト2",
            access_list=cls.acl_ab_edit,
            edit_scope=ActivityList.EditScope.CREATOR_ONLY,
            is_disabled=False,
            created_by=cls.user_a,
        )
        cls.al_a_view = ActivityList.objects.create(
            name="A閲覧専用活動リスト",
            access_list=cls.acl_a_view,
            edit_scope=ActivityList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_b,
        )
        cls.al_b_only = ActivityList.objects.create(
            name="B専用活動リスト",
            access_list=cls.acl_b_only,
            edit_scope=ActivityList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=cls.user_b,
        )
        cls.al_disabled = ActivityList.objects.create(
            name="無効活動リスト",
            access_list=cls.acl_a_edit,
            edit_scope=ActivityList.EditScope.ALL_EDITORS,
            is_disabled=True,
            created_by=cls.user_a,
        )

    def test_permission_helpers_for_campaign_and_activity_lists(self):
        self.assertEqual(
            set(accessible_campaign_list_ids(self.user_a)),
            {self.cl_a1.pk, self.cl_a_view.pk, self.cl_ab.pk, self.cl_disabled.pk},
        )
        self.assertEqual(
            set(editable_campaign_list_ids(self.user_a)),
            {self.cl_a1.pk, self.cl_ab.pk},
        )
        self.assertEqual(
            set(editable_campaign_list_ids(self.no_list_user)),
            set(),
        )
        self.assertIn(self.cl_b_only.pk, set(editable_campaign_list_ids(self.superuser)))
        self.assertNotIn(self.cl_disabled.pk, set(editable_campaign_list_ids(self.superuser)))

        self.assertEqual(
            set(accessible_activity_list_ids(self.user_a)),
            {self.al_a1.pk, self.al_a2.pk, self.al_a_view.pk, self.al_disabled.pk},
        )
        self.assertEqual(
            set(editable_activity_list_ids(self.user_a)),
            {self.al_a1.pk, self.al_a2.pk},
        )

        with self.assertRaises(ValidationError):
            validate_editable_campaign_list(self.user_a, None, required=True)
        with self.assertRaises(ValidationError):
            validate_editable_campaign_list(self.user_a, self.cl_disabled, required=True)
        with self.assertRaises(PermissionDenied):
            validate_editable_campaign_list(self.user_a, self.cl_a_view, required=True)
        with self.assertRaises(PermissionDenied):
            validate_editable_activity_list(self.user_a, self.al_b_only, required=True)

    def test_activity_and_campaign_db_constraints_and_protect(self):
        # Activity: deal と campaign を同時に指定できない（モデル clean + DB CheckConstraint）
        camp = create_test_campaign(name="制約CP", campaign_list=self.cl_a1, owner=self.user_a, created_by=self.user_a)
        both_act = Activity(
            deal=self.deal_a,
            campaign=camp,
            activity_type=ActivityType.OTHER,
            occurred_at=timezone.now(),
            owner=self.user_a,
        )
        with self.assertRaises(ValidationError) as ctx:
            both_act.full_clean()
        self.assertIn("campaign", ctx.exception.message_dict)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                both_act.save()

        # Activity: deal / campaign / activity_list がすべて空は不可
        empty_act = Activity(
            activity_type=ActivityType.OTHER,
            occurred_at=timezone.now(),
            owner=self.user_a,
        )
        with self.assertRaises(ValidationError) as ctx2:
            empty_act.full_clean()
        self.assertIn("activity_list", ctx2.exception.message_dict)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                empty_act.save()

        # Activity: owner 必須
        no_owner_act = Activity(
            activity_list=self.al_a1,
            activity_type=ActivityType.OTHER,
            occurred_at=timezone.now(),
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                no_owner_act.save()

        # on_delete=PROTECT（Deal, Campaign, ActivityList, CampaignList, owner）
        deal_act = create_test_activity(deal=self.deal_a, owner=self.user_a, user=self.user_a)
        camp_act = create_test_activity(campaign=camp, owner=self.user_a, user=self.user_a)
        standalone_act = create_test_activity(activity_list=self.al_a1, owner=self.user_a, user=self.user_a)
        with self.assertRaises(ProtectedError):
            self.deal_a.delete()
        with self.assertRaises(ProtectedError):
            camp.delete()
        with self.assertRaises(ProtectedError):
            self.al_a1.delete()
        with self.assertRaises(ProtectedError):
            self.cl_a1.delete()
        self.assertEqual(deal_act.access_right_display, "案件に連動")
        self.assertEqual(camp_act.access_right_display, "キャンペーンに連動")
        self.assertEqual(standalone_act.access_right_display, self.al_a1.name)

    def test_campaign_create_requires_editable_list_and_blocks_zero_lists(self):
        # 編集可能リスト 0 件のユーザーは案内が出てボタン disabled、POST も拒否
        self.client.force_login(self.no_list_user)
        url = reverse("mailings:campaign_create")
        res_zero = self.client.get(url)
        self.assertEqual(res_zero.status_code, 200)
        self.assertContains(res_zero, "選択可能なキャンペーンリストがありません")
        self.assertContains(res_zero, "disabled")
        res_zero_post = self.client.post(
            url,
            {"name": "不正CP", "campaign_list": str(self.cl_a1.pk)},
        )
        self.assertEqual(res_zero_post.status_code, 200)
        self.assertFalse(Campaign.objects.filter(name="不正CP").exists())

        # user_a: 選択肢は有効・編集可能のみ、初期値なし
        self.client.force_login(self.user_a)
        res_get = self.client.get(url)
        self.assertEqual(res_get.status_code, 200)
        form = res_get.context["form"]
        self.assertEqual(
            set(form.fields["campaign_list"].queryset.values_list("pk", flat=True)),
            {self.cl_a1.pk, self.cl_ab.pk},
        )
        self.assertFalse(form.initial.get("campaign_list"))

        # 未選択・無効リスト・閲覧専用リストは拒否
        for bad_val in ("", str(self.cl_disabled.pk), str(self.cl_a_view.pk), str(self.cl_b_only.pk)):
            res_bad = self.client.post(url, {"name": "NG作成", "campaign_list": bad_val})
            self.assertEqual(res_bad.status_code, 200)
            self.assertFalse(Campaign.objects.filter(name="NG作成").exists())

        # 正常作成: owner=created_by=user_a, 詳細に「アクセス権」表示, 編集画面に campaign_list なし
        res_ok = self.client.post(
            url,
            {"name": "OK作成CP", "campaign_list": str(self.cl_a1.pk)},
        )
        self.assertEqual(res_ok.status_code, 302)
        camp = Campaign.objects.get(name="OK作成CP")
        self.assertEqual(camp.owner, self.user_a)
        self.assertEqual(camp.created_by, self.user_a)
        self.assertEqual(camp.campaign_list, self.cl_a1)

        detail_res = self.client.get(reverse("mailings:campaign_detail", kwargs={"pk": camp.pk}))
        self.assertContains(detail_res, "アクセス権")
        self.assertContains(detail_res, self.cl_a1.name)
        edit_res = self.client.get(reverse("mailings:campaign_update", kwargs={"pk": camp.pk}))
        self.assertNotContains(edit_res, 'name="campaign_list"')

    def test_campaign_duplicate_screen_and_service(self):
        orig_restricted = create_test_campaign(
            name="閲覧不可元キャンペーン",
            campaign_list=self.cl_a1,
            owner=self.user_a,
            created_by=self.user_a,
        )
        # サービス直接呼び出しでも無効/未権限リストは拒否
        with self.assertRaises(ValidationError):
            duplicate_campaign(orig_restricted, self.user_b, campaign_list=None)
        with self.assertRaises(PermissionDenied):
            duplicate_campaign(orig_restricted, self.user_b, campaign_list=self.cl_a1)

        # ACL5-2：閲覧権限がない元キャンペーンの複製画面は 403
        self.client.force_login(self.user_b)
        self.assertEqual(
            self.client.get(
                reverse("mailings:campaign_duplicate", kwargs={"pk": orig_restricted.pk})
            ).status_code,
            403,
        )

        # 閲覧可・編集不可のキャンペーンリストで複製画面・コピー先選択肢・owner継承を検証
        acl_view_src = _create_acl_with_roles(
            name="ACL51_複製閲覧元",
            admin_user=self.user_a,
            viewers=[self.user_b, self.no_list_user],
        )
        cl_view_src = CampaignList.objects.create(
            name="複製閲覧用CPリスト",
            access_list=acl_view_src,
            edit_scope=CampaignList.EditScope.ALL_EDITORS,
            is_disabled=False,
            created_by=self.user_a,
        )
        orig = create_test_campaign(
            name="元キャンペーン",
            campaign_list=cl_view_src,
            owner=self.user_a,
            created_by=self.user_a,
        )

        # user_b は orig.campaign_list を編集できないので、複製画面では未選択
        dup_url = reverse("mailings:campaign_duplicate", kwargs={"pk": orig.pk})
        res_get = self.client.get(dup_url)
        self.assertEqual(res_get.status_code, 200)
        dup_form = res_get.context["form"]
        self.assertIsNone(dup_form.initial.get("campaign_list"))
        self.assertEqual(
            set(dup_form.fields["campaign_list"].queryset.values_list("pk", flat=True)),
            {self.cl_b_only.pk, self.cl_ab.pk, self.cl_a_view.pk},
        )

        # 不正リスト POST は拒否
        res_bad = self.client.post(dup_url, {"name": "複製NG", "campaign_list": str(self.cl_a1.pk)})
        self.assertEqual(res_bad.status_code, 200)
        self.assertFalse(Campaign.objects.filter(name="複製NG").exists())

        # user_b が編集可能な cl_ab で複製 → owner=user_b、一覧へリダイレクト
        res_ok = self.client.post(dup_url, {"name": "Bが複製", "campaign_list": str(self.cl_ab.pk)})
        self.assertEqual(res_ok.status_code, 302)
        self.assertTrue(res_ok.url.startswith(reverse("mailings:campaign_list")))
        copied = Campaign.objects.get(name="Bが複製")
        self.assertEqual(copied.owner, self.user_b)
        self.assertEqual(copied.created_by, self.user_b)
        self.assertEqual(copied.campaign_list, self.cl_ab)

        # 0 件ユーザーは案内＋disabled
        self.client.force_login(self.no_list_user)
        res_nolist = self.client.get(dup_url)
        self.assertContains(res_nolist, "選択可能なキャンペーンリストがありません")
        self.assertContains(res_nolist, "disabled")

    def test_activity_create_and_update_list_validation_and_owner(self):
        url = reverse("activities:activity_create")
        now_str = timezone.localtime().strftime("%Y-%m-%dT%H:%M")

        # 0 件ユーザーには案内が出る
        self.client.force_login(self.no_list_user)
        res_nl = self.client.get(url)
        self.assertContains(res_nl, "選択可能な活動リストがありません")

        # user_a: 選択肢は有効・編集可能のみ
        self.client.force_login(self.user_a)
        res_get = self.client.get(url)
        form = res_get.context["form"]
        self.assertEqual(
            set(form.fields["activity_list"].queryset.values_list("pk", flat=True)),
            {self.al_a1.pk, self.al_a2.pk},
        )
        self.assertFalse(form.initial.get("activity_list"))

        # 案件もキャンペーンも空で、activity_list 未選択・無効・未権限は拒否
        for bad_al in ("", str(self.al_disabled.pk), str(self.al_a_view.pk), str(self.al_b_only.pk)):
            res_bad = self.client.post(
                url,
                {
                    "title": "NG活動",
                    "activity_type": ActivityType.VISIT,
                    "direction": Direction.OUTGOING,
                    "occurred_at": now_str,
                    "deal": "",
                    "campaign": "",
                    "activity_list": bad_al,
                },
            )
            self.assertEqual(res_bad.status_code, 200)
            self.assertFalse(Activity.objects.filter(title="NG活動").exists())

        # 案件・キャンペーンの同時指定は拒否
        camp = create_test_campaign(name="連動検証CP", campaign_list=self.cl_a1, owner=self.user_a, created_by=self.user_a)
        res_both = self.client.post(
            url,
            {
                "title": "両方指定NG",
                "activity_type": ActivityType.VISIT,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "deal": str(self.deal_a.pk),
                "campaign": str(camp.pk),
                "activity_list": "",
            },
        )
        self.assertEqual(res_both.status_code, 200)
        self.assertFalse(Activity.objects.filter(title="両方指定NG").exists())

        # 単独作成：activity_list 必須選択 → owner=user_a, detail にアクセス権表示
        res_standalone = self.client.post(
            url,
            {
                "title": "単独活動51",
                "activity_type": ActivityType.VISIT,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "activity_list": str(self.al_a1.pk),
            },
        )
        self.assertEqual(res_standalone.status_code, 302)
        act_standalone = Activity.objects.get(title="単独活動51")
        self.assertEqual(act_standalone.owner, self.user_a)
        self.assertEqual(act_standalone.activity_list, self.al_a1)
        det_standalone = self.client.get(reverse("activities:activity_detail", kwargs={"pk": act_standalone.pk}))
        self.assertContains(det_standalone, "アクセス権")
        self.assertContains(det_standalone, self.al_a1.name)

        # 案件連動作成：activity_list の値が送られても None（連動）になる
        res_deal = self.client.post(
            url,
            {
                "title": "案件連動活動51",
                "activity_type": ActivityType.VISIT,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "deal": str(self.deal_a.pk),
                "activity_list": str(self.al_a1.pk),
            },
        )
        self.assertEqual(res_deal.status_code, 302)
        act_deal = Activity.objects.get(title="案件連動活動51")
        self.assertEqual(act_deal.owner, self.user_a)
        self.assertIsNone(act_deal.activity_list_id)
        det_deal = self.client.get(reverse("activities:activity_detail", kwargs={"pk": act_deal.pk}))
        self.assertContains(det_deal, "案件に連動")

        # 編集画面で案件を外して activity_list 空ならエラー、選択すれば更新
        update_url = reverse("activities:activity_update", kwargs={"pk": act_deal.pk})
        res_upd_ng = self.client.post(
            update_url,
            {
                "title": "案件外しNG",
                "activity_type": ActivityType.VISIT,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "deal": "",
                "campaign": "",
                "activity_list": "",
            },
        )
        self.assertEqual(res_upd_ng.status_code, 200)
        res_upd_ok = self.client.post(
            update_url,
            {
                "title": "案件外しOK",
                "activity_type": ActivityType.VISIT,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "deal": "",
                "campaign": "",
                "activity_list": str(self.al_a2.pk),
            },
        )
        self.assertEqual(res_upd_ok.status_code, 302)
        act_deal.refresh_from_db()
        self.assertIsNone(act_deal.deal_id)
        self.assertEqual(act_deal.activity_list_id, self.al_a2.pk)

    def test_activity_campaign_queryset_filtering_and_preservation(self):
        url = reverse("activities:activity_create")
        now_str = timezone.localtime().strftime("%Y-%m-%dT%H:%M")

        camp_a_active = create_test_campaign(
            name="A公開CP",
            campaign_list=self.cl_a1,
            owner=self.user_a,
            created_by=self.user_a,
            is_archived=False,
        )
        camp_a_archived = create_test_campaign(
            name="AアーカイブCP",
            campaign_list=self.cl_a1,
            owner=self.user_a,
            created_by=self.user_a,
            is_archived=True,
        )
        camp_b_active = create_test_campaign(
            name="B公開CP",
            campaign_list=self.cl_b_only,
            owner=self.user_b,
            created_by=self.user_b,
            is_archived=False,
        )

        # 1) view_campaign がないユーザーは候補ゼロ＆サーバー側でも保存拒否
        viewer_role = Role.objects.get(code="viewer")
        no_camp_view_user = User.objects.create_user(
            username="acl51_nocampview", email="ncv@example.com", password="pw", role=viewer_role
        )
        no_camp_view_user.groups.add(Group.objects.get(name="activity_editor"))
        create_test_campaign(
            name="本人作成だがview_campaignなしCP",
            campaign_list=self.cl_a1,
            owner=no_camp_view_user,
            created_by=no_camp_view_user,
            is_archived=False,
        )
        self.client.force_login(no_camp_view_user)
        res_no_perm = self.client.get(url)
        self.assertEqual(res_no_perm.context["form"].fields["campaign"].queryset.count(), 0)
        res_no_perm_post = self.client.post(
            url,
            {
                "title": "権限なしCP紐付けNG",
                "activity_type": ActivityType.EMAIL,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "campaign": str(camp_a_active.pk),
            },
        )
        self.assertEqual(res_no_perm_post.status_code, 403)
        self.assertFalse(Activity.objects.filter(title="権限なしCP紐付けNG").exists())

        # 2) user_a は自分が編集可能な非アーカイブ CP のみ表示
        self.client.force_login(self.user_a)
        res_a = self.client.get(url)
        qs_a_ids = set(
            res_a.context["form"].fields["campaign"].queryset.values_list("pk", flat=True)
        )
        self.assertIn(camp_a_active.pk, qs_a_ids)
        self.assertNotIn(camp_a_archived.pk, qs_a_ids)
        self.assertNotIn(camp_b_active.pk, qs_a_ids)

        # 見られない CP / アーカイブ CP を直接 POST しても 403 で拒否＆フォーム検証でも拒否
        for bad_camp in (camp_b_active, camp_a_archived):
            form_bad = ActivityForm(
                data={
                    "title": f"拒否_{bad_camp.name}",
                    "activity_type": ActivityType.EMAIL,
                    "direction": Direction.OUTGOING,
                    "occurred_at": now_str,
                    "campaign": str(bad_camp.pk),
                },
                user=self.user_a,
            )
            self.assertFalse(form_bad.is_valid())
            res_bad = self.client.post(
                url,
                {
                    "title": f"拒否_{bad_camp.name}",
                    "activity_type": ActivityType.EMAIL,
                    "direction": Direction.OUTGOING,
                    "occurred_at": now_str,
                    "campaign": str(bad_camp.pk),
                },
            )
            self.assertEqual(res_bad.status_code, 403)
            self.assertFalse(Activity.objects.filter(title=f"拒否_{bad_camp.name}").exists())

        # 3) スーパーユーザーは他人の非アーカイブ CP も選択可能（アーカイブは引き続き除外）
        self.client.force_login(self.superuser)
        res_all = self.client.get(url)
        qs_all_ids = set(
            res_all.context["form"].fields["campaign"].queryset.values_list("pk", flat=True)
        )
        self.assertIn(camp_a_active.pk, qs_all_ids)
        self.assertIn(camp_b_active.pk, qs_all_ids)
        self.assertNotIn(camp_a_archived.pk, qs_all_ids)

        # 4) 編集時の既存紐付け維持（後からアーカイブ化などで新規選択できなくなった CP でも外れず保存可）
        act_linked = create_test_activity(
            title="既存CP連動活動",
            campaign=camp_b_active,
            owner=self.user_b,
            user=self.user_b,
            created_by=self.user_b,
        )
        camp_b_active.is_archived = True
        camp_b_active.save(update_fields=["is_archived"])
        self.client.force_login(self.user_b)
        upd_url = reverse("activities:activity_update", kwargs={"pk": act_linked.pk})
        res_upd_get = self.client.get(upd_url)
        upd_qs_ids = set(
            res_upd_get.context["form"].fields["campaign"].queryset.values_list("pk", flat=True)
        )
        self.assertIn(camp_b_active.pk, upd_qs_ids)
        res_upd_post = self.client.post(
            upd_url,
            {
                "title": "既存CP連動活動_更新後",
                "activity_type": ActivityType.EMAIL,
                "direction": Direction.OUTGOING,
                "occurred_at": now_str,
                "campaign": str(camp_b_active.pk),
            },
        )
        self.assertEqual(res_upd_post.status_code, 302)
        act_linked.refresh_from_db()
        self.assertEqual(act_linked.title, "既存CP連動活動_更新後")
        self.assertEqual(act_linked.campaign_id, camp_b_active.pk)

    def test_delete_block_and_access_list_usage_for_campaign_and_activity_lists(self):
        create_test_campaign(name="使用中CP", campaign_list=self.cl_a1, owner=self.user_a, created_by=self.user_a)
        create_test_activity(activity_list=self.al_a1, owner=self.user_a, user=self.user_a)

        self.client.force_login(self.superuser)
        for key, obj in (("campaign_list", self.cl_a1), ("activity_list", self.al_a1)):
            spec = LIST_SPEC_BY_KEY[key]
            with self.assertRaises(ValidationError):
                delete_entity_list(spec, obj, operator=self.superuser, enforce_permissions=True)
            del_get = self.client.get(reverse(spec.delete_url_name, args=[obj.pk]))
            self.assertFalse(del_get.context["can_execute"])

        acl_detail = self.client.get(
            reverse("permissions:access_list_detail", args=[self.acl_a_edit.pk])
        )
        self.assertContains(acl_detail, "使用先一覧")
        self.assertContains(acl_detail, self.cl_a1.name)
        self.assertContains(acl_detail, self.al_a1.name)

    def test_activity_admin_list_and_owner_protection(self):
        rf = RequestFactory()
        site = AdminSite()
        act_admin = ActivityAdmin(Activity, site)

        standalone = create_test_activity(activity_list=self.al_a1, owner=self.user_a, user=self.user_a)
        linked = create_test_activity(deal=self.deal_a, owner=self.user_a, user=self.user_a)

        # staff_user は acl_a_edit の編集者だが管理者でも change_activitylist 持ちでもない → readonly
        req_staff = rf.get("/admin/activities/activity/")
        req_staff.user = self.staff_user
        self.assertIn("owner", act_admin.get_readonly_fields(req_staff, obj=standalone))
        self.assertIn("activity_list", act_admin.get_readonly_fields(req_staff, obj=standalone))
        self.assertIn("activity_list", act_admin.get_readonly_fields(req_staff, obj=linked))

        # user_a は acl_a_edit の管理者だが change_activitylist 権限がなければ変更不可
        req_a = rf.post("/admin/activities/activity/")
        req_a.user = self.user_a
        self.assertIn("activity_list", act_admin.get_readonly_fields(req_a, obj=standalone))
        standalone.activity_list = self.al_a2
        with self.assertRaises(PermissionDenied):
            act_admin.save_model(req_a, standalone, form=None, change=True)

        # change_activitylist を付与すると acl_a_edit 管理下 → 編集可能リストへ付け替え可
        self.user_a.user_permissions.add(
            Permission.objects.get(content_type__app_label="activities", codename="change_activitylist")
        )
        self.user_a = User.objects.get(pk=self.user_a.pk)
        req_a.user = self.user_a
        self.assertNotIn("activity_list", act_admin.get_readonly_fields(req_a, obj=standalone))
        self.assertIn("activity_list", act_admin.get_readonly_fields(req_a, obj=linked))
        act_admin.save_model(req_a, standalone, form=None, change=True)
        standalone.refresh_from_db()
        self.assertEqual(standalone.activity_list_id, self.al_a2.pk)

        # 権限のないリストへは PermissionDenied
        standalone.activity_list = self.al_b_only
        with self.assertRaises(PermissionDenied):
            act_admin.save_model(req_a, standalone, form=None, change=True)


class CampaignAndActivityMigrationTests(TransactionTestCase):
    """5-1 のデータ移行（Campaign 0012→0015、Activity 0007→0010）と停止条件を検証する。"""

    def test_campaign_migration_populates_default_list_and_owner(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        other_leaves = [node for node in all_leaves if node[0] != "mailings"]
        migrate_from = other_leaves + [("mailings", "0012_campaignlist")]
        migrate_to = other_leaves + [("mailings", "0015_campaign_list_owner_required")]

        try:
            executor.migrate(migrate_from)
            old_apps = executor.loader.project_state(migrate_from).apps
            OldUser = old_apps.get_model("accounts", "CustomUser")
            OldTemplate = old_apps.get_model("mailings", "EmailTemplate")
            OldCampaign = old_apps.get_model("mailings", "Campaign")

            su = OldUser.objects.create_superuser(username="mig51_su", email="", password="pw")
            u = OldUser.objects.create_user(username="mig51_u", email="", password="pw")
            tpl = OldTemplate.objects.create(name="旧テンプレ", subject="s", body="b", created_by=u)
            c = OldCampaign.objects.create(name="移行対象CP", template=tpl, created_by=u)
            self.assertIsNotNone(su.pk)

            executor2 = MigrationExecutor(connection)
            executor2.migrate(migrate_to)
            new_apps = executor2.loader.project_state(migrate_to).apps
            NewCampaign = new_apps.get_model("mailings", "Campaign")
            NewCampaignList = new_apps.get_model("mailings", "CampaignList")

            migrated = NewCampaign.objects.get(pk=c.pk)
            default_cl = NewCampaignList.objects.get(is_default=True)
            self.assertEqual(migrated.campaign_list_id, default_cl.pk)
            self.assertEqual(migrated.owner_id, u.pk)
        finally:
            MigrationExecutor(connection).migrate(all_leaves)

    def test_activity_migration_backfill_and_error_stops(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        other_leaves = [node for node in all_leaves if node[0] != "activities"]
        migrate_from = other_leaves + [("activities", "0007_activitylist")]
        migrate_to = other_leaves + [("activities", "0010_activity_owner_required_and_constraints")]

        try:
            executor.migrate(migrate_from)
            old_apps = executor.loader.project_state(migrate_from).apps
            OldUser = old_apps.get_model("accounts", "CustomUser")
            OldAccessList = old_apps.get_model("permissions", "AccessList")
            OldDealList = old_apps.get_model("deals", "DealList")
            OldDeal = old_apps.get_model("deals", "Deal")
            OldCampaignList = old_apps.get_model("mailings", "CampaignList")
            OldTemplate = old_apps.get_model("mailings", "EmailTemplate")
            OldCampaign = old_apps.get_model("mailings", "Campaign")
            OldActivity = old_apps.get_model("activities", "Activity")

            su = OldUser.objects.create_superuser(username="act51_su", email="", password="pw")
            u_creator = OldUser.objects.create_user(username="act51_c", email="", password="pw")
            u_performer = OldUser.objects.create_user(username="act51_p", email="", password="pw")
            u_deal_owner = OldUser.objects.create_user(username="act51_d", email="", password="pw")

            acl = OldAccessList.objects.create(name="act51_acl", created_by=su)
            dl = OldDealList.objects.create(name="act51_dl", access_list=acl, created_by=su)
            deal = OldDeal.objects.create(name="移行案件", deal_list=dl, owner=u_deal_owner)
            cl = OldCampaignList.objects.create(name="act51_cl", access_list=acl, created_by=su)
            tpl = OldTemplate.objects.create(name="t", subject="s", body="b", created_by=u_creator)
            camp = OldCampaign.objects.create(
                name="移行CP", template=tpl, campaign_list=cl, owner=u_creator, created_by=u_creator
            )

            # 1) 両方持つ Activity があると count と ID を出して停止（0004 CheckConstraint 前の状態を模した直接検査）
            import importlib
            from types import SimpleNamespace
            from unittest.mock import MagicMock

            mig0009 = importlib.import_module("activities.migrations.0009_populate_activity_list_owner")
            fake_qs = MagicMock()
            fake_qs.order_by.return_value.values_list.return_value = ["11111111-1111-1111-1111-111111111111"]
            fake_activity_cls = MagicMock()
            fake_activity_cls.objects.filter.return_value = fake_qs
            fake_apps = SimpleNamespace(get_model=lambda app, name: fake_activity_cls)
            with self.assertRaises(ValidationError) as ctx_both:
                mig0009.populate_activity_list_and_owner(fake_apps, None)
            msg_both = " ".join(ctx_both.exception.messages)
            self.assertIn("1 件", msg_both)
            self.assertIn("11111111-1111-1111-1111-111111111111", msg_both)

            # 2) owner 候補 3 段とも空の Activity があると count と ID を出して停止
            bad_owner = OldActivity.objects.create(
                activity_type="other",
                occurred_at=timezone.now(),
                deal=None,
                campaign=None,
                user=None,
                created_by=None,
            )
            with self.assertRaises(ValidationError) as ctx_owner:
                MigrationExecutor(connection).migrate(migrate_to)
            msg_owner = " ".join(ctx_owner.exception.messages)
            self.assertIn("1 件", msg_owner)
            self.assertIn(str(bad_owner.pk), msg_owner)
            bad_owner.delete()

            # 3) 正常パターン：3段解決 & 連動は activity_list=None / 単独はデフォルト ActivityList
            a_creator = OldActivity.objects.create(
                deal=deal,
                activity_type="phone",
                occurred_at=timezone.now(),
                user=u_performer,
                created_by=u_creator,
            )
            a_performer = OldActivity.objects.create(
                campaign=camp,
                activity_type="email",
                occurred_at=timezone.now(),
                user=u_performer,
                created_by=None,
            )
            a_deal_owner = OldActivity.objects.create(
                deal=deal,
                activity_type="visit",
                occurred_at=timezone.now(),
                user=None,
                created_by=None,
            )
            a_standalone = OldActivity.objects.create(
                activity_type="other",
                occurred_at=timezone.now(),
                user=u_performer,
                created_by=None,
            )

            executor_ok = MigrationExecutor(connection)
            executor_ok.migrate(migrate_to)
            new_apps = executor_ok.loader.project_state(migrate_to).apps
            NewActivity = new_apps.get_model("activities", "Activity")
            NewActivityList = new_apps.get_model("activities", "ActivityList")
            default_al = NewActivityList.objects.get(is_default=True)

            na_c = NewActivity.objects.get(pk=a_creator.pk)
            na_p = NewActivity.objects.get(pk=a_performer.pk)
            na_d = NewActivity.objects.get(pk=a_deal_owner.pk)
            na_s = NewActivity.objects.get(pk=a_standalone.pk)

            self.assertEqual(na_c.owner_id, u_creator.pk)
            self.assertIsNone(na_c.activity_list_id)
            self.assertEqual(na_p.owner_id, u_performer.pk)
            self.assertIsNone(na_p.activity_list_id)
            self.assertEqual(na_d.owner_id, u_deal_owner.pk)
            self.assertIsNone(na_d.activity_list_id)
            self.assertEqual(na_s.owner_id, u_performer.pk)
            self.assertEqual(na_s.activity_list_id, default_al.pk)
        finally:
            MigrationExecutor(connection).migrate(all_leaves)
