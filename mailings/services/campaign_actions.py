"""Campaign アクション 5 関数（(b) で新設、仕様書 §4.3 / §7.2.5 / §7.7 / §12.4）。

Campaign の各業務アクションをサービス関数として集約する：

  - create_campaign_with_template：新規作成（空 EmailTemplate + Campaign を atomic）
  - schedule_campaign：DRAFT → SCHEDULED 遷移
  - cancel_scheduled_campaign：SCHEDULED → DRAFT 復帰（§7.2.5、scheduled_at 維持）
  - archive_campaign：Campaign + EmailTemplate を同一 atomic で is_archived=True（§12.4）
  - run_test_send：代表 Person で prepare(mode=TEST)、to_email 差し替え、SMTP 送信（§7.7）

3 処理単位の配信実行サービス（campaign_send.py）には手を入れず、_send_email_via_backend
を import 再利用する形でテスト送信を組む。
"""

from __future__ import annotations

from dataclasses import replace

from django.core.exceptions import ValidationError
from django.db import transaction

from mailings.models import Campaign, EmailTemplate
from mailings.services.permissions import validate_editable_campaign_list


def create_campaign_with_template(form, user):
    """新規 Campaign + 空 EmailTemplate を atomic 生成（(b) §5.1、仕様書 §4.3 rev17 / §4.13.1）。

    [性質] 副作用あり（DB 書込：EmailTemplate + Campaign を 1 トランザクション内で作成）
    [入力] form: CampaignForm（is_valid() 済み、cleaned_data を使う）、user: CustomUser
    [出力] Campaign（保存済み、template 紐付け済み）

    OneToOne 制約上、EmailTemplate を先に作って Campaign.template に紐付ける。
    両者を 1 atomic で囲むことで「Campaign は作られたのに template だけ無い」を構造的に防ぐ。
    """
    campaign_list = form.cleaned_data.get("campaign_list")
    validate_editable_campaign_list(user, campaign_list, required=True)
    with transaction.atomic():
        template = EmailTemplate.objects.create(
            name=form.cleaned_data["name"],
            subject="",
            body="",
            created_by=user,
        )
        campaign = form.save(commit=False)
        campaign.template = template
        campaign.campaign_list = campaign_list
        campaign.owner = user
        campaign.created_by = user
        campaign.full_clean()
        campaign.save()
        return campaign


def schedule_campaign(campaign, *, actor=None):
    """DRAFT → SCHEDULED 遷移（(b) §5.4、仕様書 §4.2 / §7.8.4 / ACL §8.8）。"""
    from mailings.services.audit import record_campaign_scheduled_action
    from mailings.services.recipient_extraction import extract_recipients

    if campaign.status != Campaign.Status.DRAFT:
        raise ValidationError(
            f"DRAFT 状態のキャンペーンのみ予約できます（現在: {campaign.status}）"
        )
    if campaign.owner_id is None or not campaign.owner.is_active:
        raise ValidationError(
            {"owner": ["担当者が無効なため予約できません。有効な担当者を設定してください。"]}
        )
    campaign.status = Campaign.Status.SCHEDULED
    try:
        campaign.full_clean()
    except ValidationError:
        campaign.status = Campaign.Status.DRAFT
        raise
    if not extract_recipients(campaign).exists():
        campaign.status = Campaign.Status.DRAFT
        raise ValidationError("送信可能な宛先が 0 件のため予約できません。")
    campaign.save(update_fields=["status", "updated_at"])
    record_campaign_scheduled_action(actor, campaign)


def cancel_scheduled_campaign(campaign):
    """SCHEDULED → DRAFT 復帰（(b) §5.5、仕様書 §7.2.5）。

    [性質] 副作用あり（DB 書込：Campaign.status / updated_at）
    [入力] campaign: Campaign（status=SCHEDULED）
    [例外] ValidationError

    scheduled_at は維持（指示書 §5.5、再予約時のデフォルト値として残す、UX）。
    cron が拾って sending に移行した後は呼ばない前提（呼ばれたら ValidationError）。
    """
    if campaign.status != Campaign.Status.SCHEDULED:
        raise ValidationError(
            f"SCHEDULED 状態のキャンペーンのみ予約取消できます（現在: {campaign.status}）"
        )
    campaign.status = Campaign.Status.DRAFT
    # scheduled_at はクリアしない（指示書 §5.5、UX）
    campaign.save(update_fields=["status", "updated_at"])


def archive_campaign(campaign):
    """Campaign + 紐付く EmailTemplate を同一 atomic で is_archived=True（(b) §5.6、仕様書 §12.4）。

    [性質] 副作用あり（DB 書込：Campaign.is_archived / EmailTemplate.is_archived を 1 atomic）
    [入力] campaign: Campaign

    OneToOne PROTECT のため物理削除不可。Campaign 単独 archive は禁止＝必ず EmailTemplate も
    連動（§12.4）。1 atomic で「片方だけ is_archived=True」を構造的に作らせない。
    """
    with transaction.atomic():
        template = campaign.template
        campaign.is_archived = True
        campaign.save(update_fields=["is_archived", "updated_at"])
        template.is_archived = True
        template.save(update_fields=["is_archived", "updated_at"])


def unarchive_campaign(campaign):
    """Campaign + 紐付く EmailTemplate を同一 atomic で is_archived=False（復元）。

    [性質] 副作用あり（DB 書込：Campaign.is_archived / EmailTemplate.is_archived を 1 atomic）
    [入力] campaign: Campaign
    """
    with transaction.atomic():
        template = campaign.template
        campaign.is_archived = False
        campaign.save(update_fields=["is_archived", "updated_at"])
        template.is_archived = False
        template.save(update_fields=["is_archived", "updated_at"])



def run_test_send(campaign, recipient_email, *, user=None):
    """テスト送信（(b) §5.7、仕様書 §7.7、ACL §8.7）。

    代表 Person は操作者（未指定時は campaign.owner）が閲覧可能な有効宛先から選ぶ。
    """
    from mailings.services.campaign_send import _send_email_via_backend
    from mailings.services.email_context import EmailContext, EmailMode
    from mailings.services.recipient_extraction import extract_recipients

    target_user = user if user is not None else campaign.owner
    person = extract_recipients(campaign, for_user=target_user).first()
    if person is None:
        raise ValueError(
            "テスト送信の代表 Person が見つかりません（操作者が閲覧可能な宛先が 0 件、または有効な"
            "メールアドレスを持つ Person がいません）"
        )
    ctx = EmailContext.prepare(campaign, person, EmailMode.TEST)
    ctx = replace(ctx, to_email=recipient_email)
    _send_email_via_backend(ctx)


def duplicate_campaign(original_campaign, user, new_name=None, campaign_list=None):
    """Campaign + EmailTemplateを複製する（§4.13.3）。

    [性質] 副作用あり（DB書込：新規Campaign・EmailTemplate作成）
    [入力] original_campaign: Campaign, user: User,
           new_name: str | None, campaign_list: CampaignList | None
    [出力] 新規作成されたCampaign
    """
    validate_editable_campaign_list(user, campaign_list, required=True)
    with transaction.atomic():
        name = (new_name or "").strip() or f"{original_campaign.name} のコピー"
        orig_tpl = original_campaign.template
        new_template = EmailTemplate.objects.create(
            name=name,
            subject=orig_tpl.subject,
            body=orig_tpl.body,
            body_text=orig_tpl.body_text,
            body_text_is_manual=orig_tpl.body_text_is_manual,
            created_by=user,
        )
        new_campaign = Campaign(
            name=name,
            template=new_template,
            campaign_list=campaign_list,
            mailing_list=original_campaign.mailing_list,
            sender_mode=original_campaign.sender_mode,
            sender_email=original_campaign.sender_email,
            sender_name=original_campaign.sender_name,
            apply_unsubscribe_filter=original_campaign.apply_unsubscribe_filter,
            status=Campaign.Status.DRAFT,
            owner=user,
            created_by=user,
        )
        new_campaign.full_clean()
        new_campaign.save()
        return new_campaign

