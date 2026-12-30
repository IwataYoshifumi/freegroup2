from django.db import models

from activities.models import Activity, ActivityList
from deals.permissions import can_view_deal
from permissions.list_services import (
    accessible_entity_list_ids,
    editable_entity_list_ids,
    validate_editable_entity_list,
)


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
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


def is_activity_participant(user, activity: Activity | None) -> bool:
    """活動の閲覧特例対象（実施者 user / 作成者 created_by / 社内同席者 ActivityUser）か判定する（§8.2）。"""
    if not _is_active_authenticated(user) or activity is None:
        return False
    if activity.user_id == user.pk or activity.created_by_id == user.pk:
        return True
    return activity.activity_users.filter(user_id=user.pk).exists()


def is_activity_acl_visible(user, activity: Activity | None) -> bool:
    """当事者特例を除き、ACL（または連動先の閲覧判定）で活動を閲覧できるか判定する（§4.13.3 / §8.2）。"""
    if (
        not _is_active_authenticated(user)
        or activity is None
        or not user.has_perm("activities.view_activity")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if activity.activity_list_id is not None:
        return (
            accessible_activity_list_ids(user)
            .filter(pk=activity.activity_list_id)
            .exists()
        )
    if activity.deal_id is not None:
        return can_view_deal(user, activity.deal)
    if activity.campaign_id is not None:
        from mailings.services.permissions import can_view_campaign

        return can_view_campaign(user, activity.campaign)
    return False


def can_view_activity(user, activity: Activity | None) -> bool:
    """活動記録の閲覧権限判定（§4.13.3 / §6.2.1 / §8.2：activities.view_activity かつ ACL または当事者特例）。"""
    if (
        not _is_active_authenticated(user)
        or activity is None
        or not user.has_perm("activities.view_activity")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if is_activity_participant(user, activity):
        return True
    return is_activity_acl_visible(user, activity)


def can_edit_activity(user, activity: Activity | None) -> bool:
    """活動記録の編集権限判定（§4.13.3 / §6.2.1 / §8.2：view/change_activity かつ 実効ACL編集権限）。"""
    if not _is_active_authenticated(user) or activity is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not (
        user.has_perm("activities.view_activity")
        and user.has_perm("activities.change_activity")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_activity(user, activity)


def can_archive_activity(user, activity: Activity | None) -> bool:
    """活動記録のアーカイブ／解除権限判定（§4.13.3 / §4.15：現owner(編集者以上)・ACL管理者・SU かつ view/change_activity）。"""
    if not _is_active_authenticated(user) or activity is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not (
        user.has_perm("activities.view_activity")
        and user.has_perm("activities.change_activity")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_archive_or_delete_activity(user, activity)


def can_delete_activity(user, activity: Activity | None) -> bool:
    """活動記録の物理削除判定（§4.15：delete_activity かつ 現owner(編集者以上)・ACL管理者・スーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or activity is None
        or not user.has_perm("activities.delete_activity")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_archive_or_delete_activity(user, activity)


def can_add_activity_participant(activity: Activity | None, target_user) -> bool:
    """対象ユーザーを同席者（ActivityUser）に追加できるか判定する（§4.16）。"""
    from permissions.services import AccessListService

    return AccessListService.can_add_activity_participant(activity, target_user)


def visible_activities_for(user):
    """ユーザーが閲覧可能な活動記録 QuerySet を返す（§6.2.1 / §8.2：can_view_activity と同一集合）。"""
    if not _is_active_authenticated(user) or not user.has_perm("activities.view_activity"):
        return Activity.objects.none()
    if getattr(user, "is_superuser", False):
        return Activity.objects.all()

    from deals.permissions import visible_deals_for
    from mailings.services.permissions import visible_campaigns_for

    q = (
        models.Q(activity_list_id__in=accessible_activity_list_ids(user))
        | models.Q(
            activity_list__isnull=True,
            deal__isnull=False,
            deal__in=visible_deals_for(user),
        )
        | models.Q(
            activity_list__isnull=True,
            deal__isnull=True,
            campaign__isnull=False,
            campaign__in=visible_campaigns_for(user),
        )
        | models.Q(user=user)
        | models.Q(created_by=user)
        | models.Q(activity_users__user=user)
    )
    return Activity.objects.filter(q).distinct()
