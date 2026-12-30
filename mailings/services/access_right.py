"""キャンペーンのアクセス権（CampaignList）選び直し・差分算出・ActionLog 記録サービス（ACL設計方針 v1.29 §4.9 / §4.13.1）。"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from mailings.models import Campaign, CampaignList
from mailings.services.permissions import (
    can_edit_campaign,
    validate_editable_campaign_list,
)
from permissions.access_diff import (
    AccessDiffResult,
    compute_access_diff,
    viewer_map_for_access_list,
)


def can_change_campaign_list(user, campaign: Campaign | None) -> bool:
    """キャンペーンリストを選び直せるか判定する（非アーカイブ・非配信中・can_edit_campaign）。"""
    if campaign is None:
        return False
    if campaign.is_archived or campaign.status == Campaign.Status.SENDING:
        return False
    return can_edit_campaign(user, campaign)


def validate_campaign_list_reassignment(
    user,
    campaign: Campaign,
    target_campaign_list: CampaignList | None,
) -> CampaignList:
    """キャンペーンリスト変更先の妥当性と権限（操作者および現 owner）を検証する。"""
    from permissions.services import AccessListService

    validated = validate_editable_campaign_list(
        user, target_campaign_list, required=True
    )
    if validated.pk == campaign.campaign_list_id:
        raise ValidationError({"campaign_list": "現在と同じキャンペーンリストは選択できません。"})

    if not getattr(user, "is_superuser", False):
        if not AccessListService.would_user_edit_campaign_with_list(
            user, campaign, validated
        ):
            raise PermissionDenied(
                "変更後にご自身が編集できなくなるキャンペーンリストは選択できません。"
            )
        if campaign.owner_id is not None and not AccessListService.is_user_access_list_editor_or_admin(
            validated.access_list_id, campaign.owner
        ):
            raise ValidationError(
                {
                    "campaign_list": (
                        "現在のキャンペーン担当者（owner）が選択したキャンペーンリストの"
                        "編集者以上ではないため変更できません。"
                    )
                }
            )
    return validated


def compute_campaign_access_diff(
    *,
    current_campaign_list: CampaignList,
    target_campaign_list: CampaignList,
) -> AccessDiffResult:
    """変更前後でキャンペーンを閲覧可能になる／できなくなるユーザーの差分を算出する。"""
    return compute_access_diff(
        before_map=viewer_map_for_access_list(current_campaign_list.access_list_id),
        before_label=current_campaign_list.name,
        after_map=viewer_map_for_access_list(target_campaign_list.access_list_id),
        after_label=target_campaign_list.name,
        protected_user_ids=(),
    )


def change_campaign_access_right(
    campaign_or_id,
    user,
    *,
    target_campaign_list: CampaignList,
) -> Campaign:
    """キャンペーンの CampaignList を変更し ActionLog（campaign_list_changed）を記録する（§4.9 / §4.13.1）。"""
    campaign_id = (
        campaign_or_id.pk if isinstance(campaign_or_id, Campaign) else campaign_or_id
    )
    with transaction.atomic():
        campaign = (
            Campaign.objects.select_for_update(of=("self",))
            .select_related("campaign_list", "owner")
            .get(pk=campaign_id)
        )
        if not can_edit_campaign(user, campaign):
            raise PermissionDenied("このキャンペーンのアクセス権を変更する権限がありません。")
        if campaign.is_archived:
            raise ValidationError("アーカイブ済みのキャンペーンはアクセス権を変更できません。")
        if campaign.status == Campaign.Status.SENDING:
            raise ValidationError("配信中のキャンペーンはアクセス権を変更できません。")

        validated_cl = validate_campaign_list_reassignment(
            user, campaign, target_campaign_list
        )
        old_cl = campaign.campaign_list
        diff = compute_campaign_access_diff(
            current_campaign_list=old_cl,
            target_campaign_list=validated_cl,
        )

        campaign.campaign_list = validated_cl
        campaign.save(update_fields=["campaign_list", "updated_at"])

        ActionLog.record(
            user=user,
            action="campaign_list_changed",
            content_object=campaign,
            object_repr=campaign.name,
            data={
                "kind": "reselect",
                "from_campaign_list_id": str(old_cl.pk),
                "from_campaign_list_name": old_cl.name,
                "to_campaign_list_id": str(validated_cl.pk),
                "to_campaign_list_name": validated_cl.name,
                "lost_viewer_count": len(diff.lost_viewers),
                "gained_viewer_count": len(diff.gained_viewers),
            },
        )
        return campaign
