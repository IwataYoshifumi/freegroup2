"""ACL 5-3（担当者基準の宛先抽出・0件/無効予約拒否・下書き戻し・配信リスト追加拒否と表示・レポート/CSV/配信拒否一覧・案件相手方リンク制御、§4.9/§8.7/§8.8）網羅テスト。"""

from __future__ import annotations

import csv
import io
import json
from datetime import timedelta

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealPerson, PersonRole, Stage
from mailings.models import (
    Campaign,
    DeliveryHistory,
    EmailTemplate,
    MailingConfig,
    MailingList,
    MailingListMember,
    TrackingLink,
    Unsubscribe,
    UnsubscribeLink,
)
from mailings.services.audit import (
    ACTION_CAMPAIGN_RETURNED_TO_DRAFT,
    ACTION_CAMPAIGN_SCHEDULED,
    get_campaign_returned_to_draft_reason,
)
from mailings.services.campaign_actions import (
    cancel_scheduled_campaign,
    run_test_send,
    schedule_campaign,
)
from mailings.services.campaign_send import execute_campaign_send
from mailings.services.recipient_extraction import extract_recipients
from mailings.views import NEW_LIST_SESSION_KEY, _add_by_tag_session_key, _selection_session_key
from permissions.admin import AccessScopedAdminMixin
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_campaign_list,
    create_restricted_deal_list,
    create_restricted_person_list,
    create_test_campaign,
    create_test_deal,
    create_test_person,
    get_or_create_test_campaign_list,
    get_or_create_test_deal_list,
    get_or_create_test_person_list,
)
from tags.models import Tag, TagAssignment, TagCategory

User = get_user_model()


def _grant_perms(user, *perm_specs: tuple[str, str]):
    for app_label, codename in perm_specs:
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        user.user_permissions.add(perm)
    return User.objects.get(pk=user.pk)


def _make_person_with_contact(
    person_list,
    *,
    full_name: str,
    email: str,
    organization: str = "テスト社",
    created_by=None,
):
    p = create_test_person(person_list=person_list, status="active")
    c = Contact.objects.create(
        person=p,
        status=Contact.Status.PRIMARY,
        full_name=full_name,
        email=email,
        organization=organization,
        salutation_name=f"{full_name} 様",
        created_by=created_by,
    )
    p.primary_contact = c
    p.save(update_fields=["primary_contact", "updated_at"])
    return p


class _Stage53Base(TestCase):
    def setUp(self):
        self.viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.user_a = User.objects.create_user(
            username="s53_a", email="a@example.com", password="x", role=self.viewer_role
        )
        self.user_b = User.objects.create_user(
            username="s53_b", email="b@example.com", password="x", role=self.viewer_role
        )
        perms = (
            ("persons", "view_person"),
            ("mailings", "view_campaign"),
            ("mailings", "add_campaign"),
            ("mailings", "change_campaign"),
            ("mailings", "delete_campaign"),
            ("mailings", "send_campaign"),
            ("mailings", "manage_template"),
            ("mailings", "export_report"),
            ("mailings", "view_mailinglist"),
            ("mailings", "add_mailinglist"),
            ("mailings", "change_mailinglist"),
            ("mailings", "view_unsubscribe"),
            ("contacts", "view_contact"),
            ("contacts", "export_contact"),
        )
        self.user_a = _grant_perms(self.user_a, *perms)
        self.user_b = _grant_perms(self.user_b, *perms)

        # shared ACL (both A and B are editors)
        self.acl_shared = AccessListService.create_access_list(
            name="S53_SharedACL",
            created_by=self.user_a,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.user_a},
                {"order": 2, "permission_level": AclPermissionLevel.EDITOR, "target": self.user_b},
            ],
            enforce_permissions=False,
        ).access_list

        self.pl_shared = get_or_create_test_person_list(
            name="S53_PL_Shared",
            created_by=self.user_a,
            access_list=self.acl_shared,
        )
        self.pl_a_only = create_restricted_person_list(
            self.user_a, name="S53_PL_A_Only"
        )
        self.pl_b_only = create_restricted_person_list(
            self.user_b, name="S53_PL_B_Only"
        )
        self.cl_shared = get_or_create_test_campaign_list(
            name="S53_CL_Shared",
            created_by=self.user_a,
            access_list=self.acl_shared,
            edit_scope="all_editors",
        )
        self.config = MailingConfig.objects.create(
            company_name="テスト株式会社",
            company_address="東京都",
            unsubscribe_contact="unsub@example.com",
            dkim_domain="example.com",
        )

        self.p_shared = _make_person_with_contact(
            self.pl_shared,
            full_name="共有太郎",
            email="shared@example.com",
            created_by=self.user_a,
        )
        self.p_a_only = _make_person_with_contact(
            self.pl_a_only,
            full_name="A専用花子",
            email="a_only@example.com",
            created_by=self.user_a,
        )
        self.p_b_only = _make_person_with_contact(
            self.pl_b_only,
            full_name="B専用次郎",
            email="b_only@example.com",
            created_by=self.user_b,
        )


class RecipientDeliveryByOwnerTests(_Stage53Base):
    """範囲 1：送信の宛先はキャンペーン担当者（owner）が見られるパーソンだけ＆開始時点確定。"""

    def test_extract_and_send_use_campaign_owner_visibility(self):
        ml = MailingList.objects.create(name="ML_OwnerScope", created_by=self.user_a)
        for p in (self.p_shared, self.p_a_only, self.p_b_only):
            MailingListMember.objects.create(mailing_list=ml, person=p, added_by=self.user_a)

        tpl = EmailTemplate.objects.create(
            name="T_OwnerScope", subject="件名", body="本文 {{フルネーム}}", created_by=self.user_a
        )
        campaign = create_test_campaign(
            name="CampOwnerB",
            template=tpl,
            mailing_list=ml,
            campaign_list=self.cl_shared,
            owner=self.user_b,
            created_by=self.user_a,
            scheduled_at=timezone.now() - timedelta(minutes=1),
            status=Campaign.Status.SCHEDULED,
        )

        # extract_recipients は owner(user_b) が見られる p_shared / p_b_only のみ返す
        extracted_ids = set(extract_recipients(campaign).values_list("pk", flat=True))
        self.assertEqual(extracted_ids, {self.p_shared.pk, self.p_b_only.pk})
        self.assertNotIn(self.p_a_only.pk, extracted_ids)

        # execute_campaign_send も p_shared / p_b_only のみに送信する
        mail.outbox = []
        summary = execute_campaign_send(campaign)
        self.assertEqual(summary["sent"], 2)
        sent_emails = {msg.to[0] for msg in mail.outbox}
        self.assertEqual(sent_emails, {"shared@example.com", "b_only@example.com"})
        self.assertFalse(
            DeliveryHistory.objects.filter(campaign=campaign, person=self.p_a_only).exists()
        )

    def test_owner_change_after_sending_started_does_not_rebuild_recipients(self):
        """送信開始後に担当者を変更しても、送信開始時点で確定した宛先は作り直さない。"""
        ml = MailingList.objects.create(name="ML_Freeze", created_by=self.user_a)
        for p in (self.p_a_only, self.p_b_only):
            MailingListMember.objects.create(mailing_list=ml, person=p, added_by=self.user_a)

        tpl = EmailTemplate.objects.create(
            name="T_Freeze", subject="件名", body="本文", created_by=self.user_a
        )
        campaign = create_test_campaign(
            name="CampFreeze",
            template=tpl,
            mailing_list=ml,
            campaign_list=self.cl_shared,
            owner=self.user_a,
            created_by=self.user_a,
            scheduled_at=timezone.now() - timedelta(minutes=1),
            status=Campaign.Status.SCHEDULED,
        )

        # user_a は p_a_only のみ見られるので batch 1 で p_a_only が確定＆送信される
        mail.outbox = []
        summary1 = execute_campaign_send(campaign, batch_limit=1)
        self.assertEqual(summary1["sent"], 1)
        self.assertEqual(mail.outbox[0].to, ["a_only@example.com"])
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DONE)

        # 分割送信途中で担当者を切り替えても、既に作成済みの DeliveryHistory は作り直さない検証
        ml2 = MailingList.objects.create(name="ML_Freeze2", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml2, person=self.p_shared, added_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml2, person=self.p_a_only, added_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml2, person=self.p_b_only, added_by=self.user_a)
        tpl2 = EmailTemplate.objects.create(
            name="T_Freeze2", subject="件名", body="本文", created_by=self.user_a
        )
        campaign2 = create_test_campaign(
            name="CampFreeze2",
            template=tpl2,
            mailing_list=ml2,
            campaign_list=self.cl_shared,
            owner=self.user_a,
            created_by=self.user_a,
            scheduled_at=timezone.now() - timedelta(minutes=1),
            status=Campaign.Status.SCHEDULED,
        )
        mail.outbox = []
        # 初回起動：user_a が見られる p_shared, p_a_only の 2 件が確定、1 件送信で SENDING 維持
        execute_campaign_send(campaign2, batch_limit=1)
        campaign2.refresh_from_db()
        self.assertEqual(campaign2.status, Campaign.Status.SENDING)

        # 送信開始後に owner を user_b に変更（p_a_only は user_b に見えないが既に確定済み）
        campaign2.owner = self.user_b
        campaign2.save(update_fields=["owner"])

        execute_campaign_send(campaign2, batch_limit=10)
        campaign2.refresh_from_db()
        self.assertEqual(campaign2.status, Campaign.Status.DONE)
        sent_emails2 = {msg.to[0] for msg in mail.outbox}
        # 初回起動時に owner=user_a で確定した 2 件（p_shared, p_a_only）に送られ、p_b_only は作られない
        self.assertEqual(sent_emails2, {"shared@example.com", "a_only@example.com"})


class ScheduleAndDraftReturnTests(_Stage53Base):
    """範囲 2・3：0件/担当者無効時の予約拒否、送信開始時の下書き戻し、ActionLogと理由表示。"""

    def _build_draft_campaign(self, *, mailing_list, owner):
        tpl = EmailTemplate.objects.create(
            name=f"T_{mailing_list.pk}_{owner.username}",
            subject="件名",
            body="本文",
            created_by=self.user_a,
        )
        return create_test_campaign(
            name="予約・戻しテストCP",
            template=tpl,
            mailing_list=mailing_list,
            campaign_list=self.cl_shared,
            owner=owner,
            created_by=self.user_a,
            scheduled_at=timezone.now() + timedelta(hours=2),
            status=Campaign.Status.DRAFT,
        )

    def test_schedule_rejected_when_zero_sendable_recipients(self):
        # p_b_only だけ入ったリストに対し、owner=user_a（見られない＝送れる相手0件）
        ml = MailingList.objects.create(name="ML_InvisibleToA", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_b_only, added_by=self.user_b)
        campaign = self._build_draft_campaign(mailing_list=ml, owner=self.user_a)

        with self.assertRaises(ValidationError):
            schedule_campaign(campaign, actor=self.user_a)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)

        # 画面 POST でも予約不可（エラーメッセージ付きで詳細へ戻り、status=DRAFTのまま）
        client = Client()
        client.force_login(self.user_a)
        res = client.post(reverse("mailings:campaign_schedule", args=[campaign.pk]), follow=True)
        self.assertEqual(res.status_code, 200)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)
        self.assertContains(res, "0 件のため予約できません")

    def test_schedule_rejected_when_owner_is_inactive(self):
        ml = MailingList.objects.create(name="ML_InactiveOwner", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)
        campaign = self._build_draft_campaign(mailing_list=ml, owner=self.user_b)
        self.user_b.is_active = False
        self.user_b.save(update_fields=["is_active"])

        with self.assertRaises(ValidationError):
            schedule_campaign(campaign, actor=self.user_a)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)

    def test_cron_returns_to_draft_when_no_recipients_and_clears_reason_on_reschedule_and_cancel(self):
        ml = MailingList.objects.create(name="ML_ReturnNoRecip", created_by=self.user_a)
        member = MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)
        campaign = self._build_draft_campaign(mailing_list=ml, owner=self.user_a)

        schedule_campaign(campaign, actor=self.user_a)
        self.assertTrue(
            ActionLog.objects.filter(
                action=ACTION_CAMPAIGN_SCHEDULED, object_id=str(campaign.pk)
            ).exists()
        )

        # 予約後に宛先を削除して 0 件にする、かつ予約日時を過去へ
        member.delete()
        campaign.scheduled_at = timezone.now() - timedelta(minutes=1)
        campaign.save(update_fields=["scheduled_at"])

        mail.outbox = []
        call_command("send_scheduled_campaigns")
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)
        self.assertIsNone(ml.members_frozen_at)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(
            ActionLog.objects.filter(
                action=ACTION_CAMPAIGN_RETURNED_TO_DRAFT, object_id=str(campaign.pk)
            ).exists()
        )
        reason_info = get_campaign_returned_to_draft_reason(campaign)
        self.assertIsNotNone(reason_info)
        self.assertEqual(reason_info["reason"], "no_recipients")

        # cron 再実行でも再ピックアップされない
        call_command("send_scheduled_campaigns")
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)

        # キャンペーン詳細画面に理由が表示される
        client = Client()
        client.force_login(self.user_a)
        detail_url = reverse("mailings:campaign_detail", args=[campaign.pk])
        res_reason = client.get(detail_url)
        self.assertContains(res_reason, "下書きへ戻されました")
        self.assertContains(res_reason, "0 件")

        # 宛先を戻して再予約すると理由が消える
        MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)
        campaign.scheduled_at = timezone.now() + timedelta(hours=3)
        campaign.save(update_fields=["scheduled_at"])
        schedule_campaign(campaign, actor=self.user_a)
        res_rescheduled = client.get(detail_url)
        self.assertNotContains(res_rescheduled, "下書きへ戻されました")

        # 再予約したあと手動で予約取り消ししても古い理由は復活しない（v1.29）
        cancel_scheduled_campaign(campaign)
        res_cancelled = client.get(detail_url)
        self.assertNotContains(res_cancelled, "下書きへ戻されました")

    def test_cron_returns_to_draft_when_owner_becomes_inactive(self):
        ml = MailingList.objects.create(name="ML_ReturnInactiveOwner", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)
        campaign = self._build_draft_campaign(mailing_list=ml, owner=self.user_b)
        schedule_campaign(campaign, actor=self.user_a)

        # 予約後に担当者を無効化
        self.user_b.is_active = False
        self.user_b.save(update_fields=["is_active"])
        campaign.scheduled_at = timezone.now() - timedelta(minutes=1)
        campaign.save(update_fields=["scheduled_at"])

        mail.outbox = []
        summary = execute_campaign_send(campaign)
        campaign.refresh_from_db()
        self.assertTrue(summary.get("returned_to_draft"))
        self.assertEqual(summary.get("return_reason"), "inactive_owner")
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)
        self.assertEqual(len(mail.outbox), 0)

        client = Client()
        client.force_login(self.user_a)
        res = client.get(reverse("mailings:campaign_detail", args=[campaign.pk]))
        self.assertContains(res, "担当者が無効")


class CampaignUIAndReportScopingTests(_Stage53Base):
    """範囲 4・6：送信前確認画面の不可視件数、詳細・テスト送信・プレビュー・レポート・CSVの可視性制御。"""

    def test_schedule_confirm_modal_and_campaign_detail_visibility(self):
        ml = MailingList.objects.create(name="ML_Confirm", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_b_only, added_by=self.user_b)
        tpl = EmailTemplate.objects.create(
            name="T_Confirm", subject="件名", body="本文", created_by=self.user_a
        )
        # owner = user_a -> p_b_only (1件) が担当者から見えない
        campaign = create_test_campaign(
            name="確認モーダルCP",
            template=tpl,
            mailing_list=ml,
            campaign_list=self.cl_shared,
            owner=self.user_a,
            created_by=self.user_a,
            scheduled_at=timezone.now() + timedelta(hours=2),
            status=Campaign.Status.DRAFT,
        )

        client = Client()
        client.force_login(self.user_a)
        res = client.get(reverse("mailings:campaign_detail", args=[campaign.pk]))
        self.assertEqual(res.status_code, 200)
        # 全体対象件数 2 件が出る一方、表の行には共有太郎だけ出て B専用次郎 は出ない
        self.assertContains(res, "対象件数：2 件")
        self.assertContains(res, "担当者が見られない宛先が 1 件あります")
        self.assertContains(res, "共有太郎")
        self.assertNotContains(res, "B専用次郎")

        # p_b_only を外して全員 owner に見えるなら、不可視注記は出さない
        MailingListMember.objects.filter(mailing_list=ml, person=self.p_b_only).delete()
        res_clean = client.get(reverse("mailings:campaign_detail", args=[campaign.pk]))
        self.assertNotContains(res_clean, "担当者が見られない宛先が")

    def test_test_send_and_preview_require_operator_visibility(self):
        ml = MailingList.objects.create(name="ML_TestSend", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_a_only, added_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_b_only, added_by=self.user_b)
        tpl = EmailTemplate.objects.create(
            name="T_TestSend", subject="こんにちは {{フルネーム}}", body="宛先 {{フルネーム}}", created_by=self.user_a
        )
        campaign = create_test_campaign(
            name="テスト送信ACL_CP",
            template=tpl,
            mailing_list=ml,
            campaign_list=self.cl_shared,
            owner=self.user_a,
            created_by=self.user_a,
            status=Campaign.Status.DRAFT,
        )

        # user_b が操作すると、user_b が見られる p_b_only だけを代表に選ぶ
        mail.outbox = []
        run_test_send(campaign, "op_b@example.com", user=self.user_b)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("B専用次郎", mail.outbox[0].subject)

        # テンプレート編集画面の preview_person_id も操作者 user_b が見られる p_b_only
        client = Client()
        client.force_login(self.user_b)
        res_tpl = client.get(reverse("mailings:template_update", args=[tpl.pk]))
        self.assertEqual(str(res_tpl.context["preview_person_id"]), str(self.p_b_only.pk))

        # user_b が直接 user_a 専用の preview URL を叩くと 403
        res_preview_forbidden = client.get(
            reverse("mailings:campaign_preview", args=[campaign.pk, self.p_a_only.pk])
        )
        self.assertEqual(res_preview_forbidden.status_code, 403)

    def test_report_lists_and_csv_hide_invisible_persons_while_keeping_total_counts(self):
        ml = MailingList.objects.create(name="ML_Report", created_by=self.user_a)
        tpl = EmailTemplate.objects.create(
            name="T_Report", subject="件名", body="本文", created_by=self.user_a
        )
        campaign = create_test_campaign(
            name="レポートACL_CP",
            template=tpl,
            mailing_list=ml,
            campaign_list=self.cl_shared,
            owner=self.user_a,
            created_by=self.user_a,
            status=Campaign.Status.DONE,
            total_count=2,
            sent_count=1,
            failed_count=0,
        )
        # p_a_only（A のみ可視）と p_shared（両方可視）にそれぞれ履歴・イベントを作成
        DeliveryHistory.objects.create(
            campaign=campaign,
            person=self.p_a_only,
            contact=self.p_a_only.primary_contact,
            to_email="a_only@example.com",
            full_name_at_send="A専用花子",
            status=DeliveryHistory.Status.BOUNCED,
        )
        DeliveryHistory.objects.create(
            campaign=campaign,
            person=self.p_shared,
            contact=self.p_shared.primary_contact,
            to_email="shared@example.com",
            full_name_at_send="共有太郎",
            status=DeliveryHistory.Status.SENT,
        )
        TrackingLink.objects.create(
            campaign=campaign,
            person=self.p_a_only,
            original_url="https://example.com/p1",
            token="tok_a_only",
            click_count=2,
            total_access_count=2,
            last_clicked_at=timezone.now(),
        )
        TrackingLink.objects.create(
            campaign=campaign,
            person=self.p_shared,
            original_url="https://example.com/p1",
            token="tok_shared",
            click_count=1,
            total_access_count=1,
            last_clicked_at=timezone.now(),
        )
        UnsubscribeLink.objects.create(
            campaign=campaign,
            person=self.p_a_only,
            target_email="a_only@example.com",
            token="utok_a_only",
            unsubscribed_at=timezone.now(),
        )
        UnsubscribeLink.objects.create(
            campaign=campaign,
            person=self.p_shared,
            target_email="shared@example.com",
            token="utok_shared",
            unsubscribed_at=timezone.now(),
        )

        # user_b（p_a_only 不可視）でログイン
        client = Client()
        client.force_login(self.user_b)

        # レポート概要の件数は全体（2件 / バウンス1 / クリック3 / 停止2）が出続ける
        res_summary = client.get(reverse("mailings:campaign_report", args=[campaign.pk]))
        self.assertEqual(res_summary.status_code, 200)
        self.assertEqual(res_summary.context["summary"]["total"], 2)
        self.assertEqual(res_summary.context["summary"]["bounced"], 1)
        self.assertEqual(res_summary.context["summary"]["valid_clicks"], 3)
        self.assertEqual(res_summary.context["summary"]["unsubscribed"], 2)

        # クリック一覧・バウンス一覧・配信停止一覧には p_shared のみ表示、p_a_only は非表示
        res_clicked = client.get(reverse("mailings:campaign_report_clicked", args=[campaign.pk]))
        self.assertContains(res_clicked, "共有太郎")
        self.assertNotContains(res_clicked, "A専用花子")

        res_bounced = client.get(reverse("mailings:campaign_report_bounced", args=[campaign.pk]))
        self.assertNotContains(res_bounced, "A専用花子")

        res_unsub = client.get(reverse("mailings:campaign_report_unsubscribed", args=[campaign.pk]))
        self.assertContains(res_unsub, "共有太郎")
        self.assertNotContains(res_unsub, "A専用花子")

        # レポート CSV にも共有太郎のみ出力され A専用花子 は含まれない
        res_csv = client.post(
            reverse("mailings:campaign_report_csv", args=[campaign.pk]),
            {"fields": ["full_name", "email"]},
        )
        self.assertEqual(res_csv.status_code, 200)
        csv_body = res_csv.content.decode("utf-8-sig")
        self.assertIn("共有太郎", csv_body)
        self.assertNotIn("A専用花子", csv_body)
        self.assertNotIn("a_only@example.com", csv_body)


class MailingListAccessScopingTests(_Stage53Base):
    """範囲 5・Admin・配信拒否一覧：追加全経路の403拒否、一覧の不可視件数、削除・Admin・Unsubscribe一覧。"""

    def test_mailing_list_detail_filters_rows_and_shows_hidden_count(self):
        ml = MailingList.objects.create(name="ML_DetailVis", created_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_a_only, added_by=self.user_a)

        client = Client()
        client.force_login(self.user_b)
        res = client.get(reverse("mailings:mailing_list_detail", args=[ml.pk]))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "全 2 件")
        self.assertContains(res, "あなたが見られない宛先が 1 件あります")
        self.assertContains(res, "共有太郎")
        self.assertNotContains(res, "A専用花子")
        self.assertNotContains(res, "a_only@example.com")

    def test_all_add_paths_reject_invisible_person_with_403(self):
        ml = MailingList.objects.create(name="ML_AddReject", created_by=self.user_b)
        client = Client()
        client.force_login(self.user_b)

        # 1) AJAX add-member
        res_ajax = client.post(
            reverse("mailings:list_add_member", args=[ml.pk]),
            data=json.dumps({"person_ids": [str(self.p_a_only.pk)]}),
            content_type="application/json",
        )
        self.assertEqual(res_ajax.status_code, 403)
        self.assertFalse(
            MailingListMember.objects.filter(mailing_list=ml, person=self.p_a_only).exists()
        )

        # 2) 個別追加 選択POST
        res_sel = client.post(
            reverse("mailings:list_member_add", args=[ml.pk]),
            {"person_ids": [str(self.p_a_only.pk)]},
        )
        self.assertEqual(res_sel.status_code, 403)

        # 3) 個別追加 確認・確定（改ざんセッション）
        sess = client.session
        sess[_selection_session_key(ml.pk, "add")] = [str(self.p_a_only.pk)]
        sess.save()
        self.assertEqual(
            client.get(reverse("mailings:list_member_add_confirm", args=[ml.pk])).status_code, 403
        )
        self.assertEqual(
            client.post(reverse("mailings:list_member_commit_add", args=[ml.pk])).status_code, 403
        )

        # 4) タグで追加（選択結果から除外＋改ざんセッション 403）
        cat = TagCategory.objects.create(name="S53Cat", sort_order=1)
        tag = Tag.objects.create(category=cat, name="S53Tag", created_by=self.user_a)
        TagAssignment.objects.create(person=self.p_a_only, tag=tag, assigned_by=self.user_a)
        TagAssignment.objects.create(person=self.p_shared, tag=tag, assigned_by=self.user_a)

        # 旧プレビュー / v2プレビュー どちらも共有太郎(1件)のみ
        res_prev1 = client.post(
            reverse("mailings:mailing_list_preview"), {"tag_ids": [str(tag.pk)]}
        )
        self.assertEqual(res_prev1.json()["count"], 1)

        res_tag_post = client.post(
            reverse("mailings:list_member_add_by_tag", args=[ml.pk]),
            {
                f"include_{cat.pk}": [str(tag.pk)],
                f"operator_{cat.pk}": "OR",
            },
        )
        self.assertEqual(res_tag_post.status_code, 302)
        tag_state = client.session[_add_by_tag_session_key(ml.pk)]
        self.assertEqual(tag_state["snapshot_person_ids"], [str(self.p_shared.pk)])

        sess = client.session
        sess[_add_by_tag_session_key(ml.pk)] = {
            "conditions": {"categories": [], "global_exclude_tag_ids": [str(tag.pk)]},
            "snapshot_person_ids": [str(self.p_a_only.pk)],
            "total_extracted": 1,
            "already_in_list_count": 0,
        }
        sess.save()
        self.assertEqual(
            client.get(reverse("mailings:list_member_add_by_tag_confirm", args=[ml.pk])).status_code,
            403,
        )
        self.assertEqual(
            client.post(reverse("mailings:list_member_commit_add_by_tag", args=[ml.pk])).status_code,
            403,
        )

        # 5) 新規リスト作成ウィザード（改ざんセッション 403）
        sess = client.session
        sess[NEW_LIST_SESSION_KEY] = {
            "step": "confirm",
            "name": "改ざんリスト",
            "description": "",
            "snapshot_person_ids": [str(self.p_a_only.pk)],
        }
        sess.save()
        self.assertEqual(client.get(reverse("mailings:new_list_confirm")).status_code, 403)
        self.assertEqual(client.post(reverse("mailings:new_list_commit")).status_code, 403)
        self.assertFalse(MailingList.objects.filter(name="改ざんリスト").exists())

    def test_remove_paths_hide_and_reject_invisible_members(self):
        ml = MailingList.objects.create(name="ML_RemoveScope", created_by=self.user_a)
        m_a = MailingListMember.objects.create(mailing_list=ml, person=self.p_a_only, added_by=self.user_a)
        MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)

        client = Client()
        client.force_login(self.user_b)

        res_remove_get = client.get(reverse("mailings:list_member_remove", args=[ml.pk]))
        self.assertContains(res_remove_get, "共有太郎")
        self.assertNotContains(res_remove_get, "A専用花子")

        res_remove_post = client.post(
            reverse("mailings:list_member_remove", args=[ml.pk]),
            {"person_ids": [str(self.p_a_only.pk)]},
        )
        self.assertEqual(res_remove_post.status_code, 403)

        # 凍結後「対象外」AJAXも閲覧権限外は 403 拒否
        res_frozen_remove = client.post(
            reverse("mailings:mailing_list_member_remove"),
            {"member_id": str(m_a.pk)},
        )
        self.assertEqual(res_frozen_remove.status_code, 403)
        self.assertTrue(MailingListMember.objects.filter(pk=m_a.pk).exists())

    def test_mailing_list_member_admin_scoped_by_person_visibility(self):
        ml = MailingList.objects.create(name="ML_Admin", created_by=self.user_a)
        m_a = MailingListMember.objects.create(mailing_list=ml, person=self.p_a_only, added_by=self.user_a)
        m_s = MailingListMember.objects.create(mailing_list=ml, person=self.p_shared, added_by=self.user_a)

        self.user_b.is_staff = True
        self.user_b.save(update_fields=["is_staff"])
        self.user_b = _grant_perms(
            self.user_b,
            ("mailings", "view_mailinglistmember"),
            ("mailings", "add_mailinglistmember"),
            ("mailings", "change_mailinglistmember"),
            ("mailings", "delete_mailinglistmember"),
        )
        ma = admin.site._registry[MailingListMember]
        req = RequestFactory().get("/admin/mailings/mailinglistmember/")
        req.user = self.user_b

        qs_ids = set(ma.get_queryset(req).values_list("pk", flat=True))
        self.assertIn(m_s.pk, qs_ids)
        self.assertNotIn(m_a.pk, qs_ids)
        self.assertFalse(ma.has_view_permission(req, m_a))
        self.assertFalse(ma.has_delete_permission(req, m_a))
        self.assertTrue(ma.has_view_permission(req, m_s))

        with self.assertRaises(PermissionDenied):
            new_m = MailingListMember(mailing_list=ml, person=self.p_a_only, added_by=self.user_b)
            ma.save_model(req, new_m, form=None, change=False)

    def test_unsubscribe_list_filters_rows_and_shows_total_count(self):
        Unsubscribe.objects.create(
            person=self.p_a_only,
            source_email="a_only@example.com",
            source=Unsubscribe.Source.MANUAL,
        )
        Unsubscribe.objects.create(
            person=self.p_shared,
            source_email="shared@example.com",
            source=Unsubscribe.Source.MANUAL,
        )

        client = Client()
        client.force_login(self.user_b)
        res = client.get(reverse("mailings:unsubscribe_list"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "全 2 件")
        self.assertContains(res, "共有太郎")
        self.assertNotContains(res, "A専用花子")
        self.assertNotContains(res, "a_only@example.com")


class DealPartnerLinkScopingTests(_Stage53Base):
    """第 8.8 節：案件の相手方など権限外 Person は氏名のみ表示しリンクを外す。"""

    def test_deal_detail_omits_person_link_for_invisible_partner_and_deal_persons(self):
        self.user_b = _grant_perms(self.user_b, ("deals", "view_deal"))
        dl = get_or_create_test_deal_list(
            name="S53_DL_Shared",
            created_by=self.user_a,
            access_list=self.acl_shared,
        )
        co = Company.objects.create(organization="確認用取引社", created_by=self.user_a)
        deal = create_test_deal(
            name="相手方リンク確認案件",
            deal_list=dl,
            company=co,
            owner=self.user_a,
            created_by=self.user_a,
            stage=Stage.INITIAL_MEETING,
        )
        DealPerson.objects.create(
            deal=deal,
            person=self.p_a_only,
            role=PersonRole.DECISION_MAKER,
            is_primary=True,
        )
        DealPerson.objects.create(
            deal=deal, person=self.p_shared, role=PersonRole.CONTACT_WINDOW
        )

        client = Client()
        client.force_login(self.user_b)
        res = client.get(reverse("deals:deal_detail", args=[deal.pk]))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")
        # 氏名は両方表示される
        self.assertIn("A専用花子", html)
        self.assertIn("共有太郎", html)
        # 閲覧可能な p_shared にはリンクあり、閲覧不可な p_a_only にはリンクなし
        self.assertIn(reverse("persons:person_detail", args=[self.p_shared.pk]), html)
        self.assertNotIn(reverse("persons:person_detail", args=[self.p_a_only.pk]), html)
