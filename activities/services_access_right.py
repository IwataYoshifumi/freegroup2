"""活動のアクセス権（活動リスト／連動）選び直し・連動戻し・差分算出・ActionLog 記録サービス（ACL設計方針 v1.29 §4.9 / §4.13.3）。"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from activities.models import Activity, ActivityList
from activities.permissions import (
    can_edit_activity,
    validate_editable_activity_list,
)
from permissions.access_diff import (
    AccessDiffResult,
    compute_access_diff,
    viewer_map_for_access_list,
)


def can_change_activity_list(user, activity: Activity | None) -> bool:
    """活動のアクセス権を選び直せるか判定する（非アーカイブ・can_edit_activity）。"""
    if activity is None or activity.is_archived:
        return False
    return can_edit_activity(user, activity)


def is_activity_related_archived(activity: Activity | None) -> bool:
    """関連する案件またはキャンペーンがアーカイブ済みか返す。"""
    if activity is None:
        return False
    if activity.deal_id is not None and activity.deal.is_archived:
        return True
    if activity.campaign_id is not None and activity.campaign.is_archived:
        return True
    return False


def can_relink_activity_to_related(user, activity: Activity | None) -> bool:
    """独立設定の活動を関連先連動へ戻せるか判定する。"""
    if not can_change_activity_list(user, activity):
        return False
    if activity.activity_list_id is None:
        return False
    if activity.deal_id is None and activity.campaign_id is None:
        return False
    if is_activity_related_archived(activity):
        return False
    if getattr(user, "is_superuser", False):
        return True
    from permissions.services import AccessListService

    return AccessListService.would_user_edit_activity_with_target(user, activity, None)


def _side_viewer_map_and_label(
    *,
    activity: Activity,
    activity_list: ActivityList | None,
) -> tuple[dict, str]:
    if activity_list is not None:
        return (
            viewer_map_for_access_list(activity_list.access_list_id),
            activity_list.name,
        )
    if activity.deal_id is not None and activity.deal.deal_list_id is not None:
        return (
            viewer_map_for_access_list(activity.deal.deal_list.access_list_id),
            f"案件に連動（{activity.deal.deal_list.name}）",
        )
    if activity.campaign_id is not None and activity.campaign.campaign_list_id is not None:
        return (
            viewer_map_for_access_list(activity.campaign.campaign_list.access_list_id),
            f"キャンペーンに連動（{activity.campaign.campaign_list.name}）",
        )
    return {}, "-"


def _participant_user_ids(activity: Activity) -> set:
    protected = set(activity.activity_users.values_list("user_id", flat=True))
    if activity.user_id is not None:
        protected.add(activity.user_id)
    if activity.created_by_id is not None:
        protected.add(activity.created_by_id)
    return protected


def validate_activity_list_reassignment(
    user,
    activity: Activity,
    target_activity_list: ActivityList | None,
) -> ActivityList | None:
    """活動リスト変更または連動戻しの妥当性と権限（操作者・現 owner・関連先状態）を検証する。"""
    from permissions.services import AccessListService

    has_related = activity.deal_id is not None or activity.campaign_id is not None
    if target_activity_list is None:
        if not has_related:
            raise ValidationError(
                "関連する案件またはキャンペーンがないため、連動には変更できません。"
            )
        if activity.activity_list_id is None:
            raise ValidationError("現在と同じアクセス権は指定できません。")
        if activity.deal_id is not None and activity.deal.is_archived:
            raise ValidationError("関連する案件はアーカイブ済みのため、連動に戻せません。")
        if activity.campaign_id is not None and activity.campaign.is_archived:
            raise ValidationError(
                "関連するキャンペーンはアーカイブ済みのため、連動に戻せません。"
            )
        if not getattr(user, "is_superuser", False) and not AccessListService.would_user_edit_activity_with_target(
            user, activity, None
        ):
            raise PermissionDenied(
                "連動に戻すとご自身が編集できなくなるため、連動に戻せません。"
            )
        return None

    validated = validate_editable_activity_list(
        user, target_activity_list, required=True
    )
    if validated.pk == activity.activity_list_id:
        raise ValidationError(
            {"activity_list": "現在と同じ活動リストは選択できません。"}
        )

    if not getattr(user, "is_superuser", False):
        if not AccessListService.would_user_edit_activity_with_target(
            user, activity, validated
        ):
            raise PermissionDenied(
                "変更後にご自身が編集できなくなる活動リストは選択できません。"
            )
        if (
            activity.owner_id is not None
            and not AccessListService.is_user_access_list_editor_or_admin(
                validated.access_list_id, activity.owner
            )
        ):
            raise ValidationError(
                {
                    "activity_list": (
                        "現在の活動担当者（owner）が選択した活動リストの"
                        "編集者以上ではないため変更できません。"
                    )
                }
            )
    return validated


def compute_activity_access_diff(
    *,
    activity: Activity,
    current_activity_list: ActivityList | None,
    target_activity_list: ActivityList | None,
) -> AccessDiffResult:
    """変更前後で活動をACL閲覧可能になる／できなくなるユーザー差分（当事者特例を除く）を算出する。"""
    before_map, before_label = _side_viewer_map_and_label(
        activity=activity,
        activity_list=current_activity_list,
    )
    after_map, after_label = _side_viewer_map_and_label(
        activity=activity,
        activity_list=target_activity_list,
    )
    return compute_access_diff(
        before_map=before_map,
        before_label=before_label,
        after_map=after_map,
        after_label=after_label,
        protected_user_ids=_participant_user_ids(activity),
    )


def change_activity_access_right(
    activity_or_id,
    user,
    *,
    target_activity_list: ActivityList | None = None,
) -> Activity:
    """活動のアクセス権（活動リスト／連動）を変更し ActionLog（activity_list_changed）を記録する。"""
    activity_id = (
        activity_or_id.pk if isinstance(activity_or_id, Activity) else activity_or_id
    )
    with transaction.atomic():
        activity = (
            Activity.objects.select_for_update(of=("self",))
            .select_related(
                "deal",
                "deal__deal_list",
                "campaign",
                "campaign__campaign_list",
                "activity_list",
                "owner",
            )
            .get(pk=activity_id)
        )
        if not can_edit_activity(user, activity):
            raise PermissionDenied("この活動のアクセス権を変更する権限がありません。")
        if activity.is_archived:
            raise ValidationError("アーカイブ済みの活動はアクセス権を変更できません。")

        validated = validate_activity_list_reassignment(
            user, activity, target_activity_list
        )
        old_list = activity.activity_list
        diff = compute_activity_access_diff(
            activity=activity,
            current_activity_list=old_list,
            target_activity_list=validated,
        )

        if old_list is None and validated is not None:
            kind = "detach"
        elif old_list is not None and validated is None:
            kind = "relink"
        else:
            kind = "reselect"

        activity.activity_list = validated
        activity.save(update_fields=["activity_list", "updated_at"])

        ActionLog.record(
            user=user,
            action="activity_list_changed",
            content_object=activity,
            object_repr=activity.title or str(activity.pk),
            data={
                "kind": kind,
                "activity_id": str(activity.pk),
                "deal_id": str(activity.deal_id) if activity.deal_id else None,
                "campaign_id": (
                    str(activity.campaign_id) if activity.campaign_id else None
                ),
                "from_activity_list_id": str(old_list.pk) if old_list is not None else None,
                "from_activity_list_name": old_list.name if old_list is not None else None,
                "to_activity_list_id": str(validated.pk) if validated is not None else None,
                "to_activity_list_name": validated.name if validated is not None else None,
                "lost_viewer_count": len(diff.lost_viewers),
                "gained_viewer_count": len(diff.gained_viewers),
            },
        )
        return activity
