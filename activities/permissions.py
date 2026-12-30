from django.db import models

from activities.models import Activity, ActivityList
from deals.permissions import can_view_deal
from permissions.list_services import (
    accessible_entity_list_ids,
    editable_entity_list_ids,
    validate_editable_entity_list,
)


def accessible_activity_list_ids(user):
    """閲覧可能な ActivityList の ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§4.13.2 / §6.2）。"""
    return accessible_entity_list_ids(ActivityList, user)


def editable_activity_list_ids(user):
    """編集者以上の有効な ActivityList の ID 集合（無効除外、スーパーユーザーは有効全件・§4.10 / §4.13.2）。"""
    return editable_entity_list_ids(ActivityList, user)


def validate_editable_activity_list(
    user,
    activity_list: ActivityList | None,
    *,
    required: bool = False,
) -> ActivityList | None:
    """活動リストが有効かつ user に編集権限があることを検証する（§4.13.2）。"""
    return validate_editable_entity_list(
        ActivityList,
        user,
        activity_list,
        field_name="activity_list",
        label="活動リスト",
        required=required,
    )


def can_view_activity(user, activity: Activity) -> bool:
    """活動記録の閲覧権限判定（仕様書 §7.3）。"""
    if user.has_perm("activities.view_all_activities"):
        return True
    if activity.user_id == user.id:
        return True
    if activity.activity_users.filter(user=user).exists():
        return True
    if activity.deal_id is not None:
        return can_view_deal(user, activity.deal)
    if activity.campaign_id is not None and hasattr(activity.campaign, "has_view_permission"):
        return activity.campaign.has_view_permission(user)
    return False


def can_edit_activity(user, activity: Activity) -> bool:
    """活動記録の編集権限判定（仕様書 §7.3）。change_activity 権限を AND 条件に含む。"""
    if user.has_perm("activities.edit_all_activities"):
        return True
    if not user.has_perm("activities.change_activity"):
        return False
    if activity.user_id == user.id or activity.created_by_id == user.id:
        return True
    return activity.activity_users.filter(user=user).exists()


def can_archive_activity(user, activity: Activity) -> bool:
    """活動記録のアーカイブ権限判定（仕様書 §7.3）。ActivityUser は不可、実施者/作成者本人または edit_all_activities 保持者のみ。"""
    if user.has_perm("activities.edit_all_activities"):
        return True
    if not user.has_perm("activities.change_activity"):
        return False
    return activity.user_id == user.id or activity.created_by_id == user.id


def visible_activities_for(user):
    """ユーザーが閲覧可能な活動記録 QuerySet を返す（仕様書 §7.3）。"""
    if user.has_perm("activities.view_all_activities"):
        return Activity.objects.all()

    q = models.Q(user=user) | models.Q(activity_users__user=user)

    # Deal 経由の認可委譲（ACL §3-2a / §8.2：view_all_deals 廃止に伴い visible_deals_for に一本化）
    from deals.permissions import visible_deals_for

    q |= models.Q(deal__in=visible_deals_for(user))

    # Campaign 経由の認可委譲
    if user.has_perm("mailings.view_all_campaigns"):
        q |= models.Q(campaign__isnull=False)
    else:
        q |= models.Q(campaign__created_by=user)

    return Activity.objects.filter(q).distinct()
