"""Campaign のアクセス制御判定（ACL 設計方針 v1.29 §4.13.1 / §4.15 / §6.2.1 / §8.7）。

判定ロジックの正本は AccessListService と本モジュールの関数群に一元化し、
mailings.view_all_campaigns と created_by の暫定判定は廃止する（5-2）。
"""

from django.db.models import Q

from mailings.models import Campaign, CampaignList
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


def accessible_campaign_list_ids(user):
    """閲覧可能な CampaignList の ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§4.13.1 / §6.2）。"""
    return accessible_entity_list_ids(CampaignList, user)


def editable_campaign_list_ids(user):
    """編集者以上の有効な CampaignList の ID 集合（無効除外、スーパーユーザーは有効全件・§4.10 / §4.13.1）。"""
    return editable_entity_list_ids(CampaignList, user)


def validate_editable_campaign_list(
    user,
    campaign_list: CampaignList | None,
    *,
    required: bool = True,
) -> CampaignList | None:
    """キャンペーンリストが有効かつ user に編集権限があることを検証する（§4.13.1）。"""
    return validate_editable_entity_list(
        CampaignList,
        user,
        campaign_list,
        field_name="campaign_list",
        label="キャンペーンリスト",
        required=required,
    )


def can_view_campaign(user, campaign: Campaign | None) -> bool:
    """単一 Campaign の閲覧判定（mailings.view_campaign かつ キャンペーンリスト閲覧者以上、SUバイパス・§4.13.1 / §8.7）。"""
    if (
        not _is_active_authenticated(user)
        or campaign is None
        or not user.has_perm("mailings.view_campaign")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if getattr(campaign, "campaign_list_id", None) is None:
        return False
    return (
        accessible_campaign_list_ids(user)
        .filter(pk=campaign.campaign_list_id)
        .exists()
    )


def can_edit_campaign(user, campaign: Campaign | None) -> bool:
    """単一 Campaign の編集判定（view_campaign / change_campaign かつ ACL 編集者以上・編集範囲・§4.13.1）。"""
    if not can_view_campaign(user, campaign):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not user.has_perm("mailings.change_campaign"):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_campaign(user, campaign)


def can_edit_campaign_template(user, campaign: Campaign | None) -> bool:
    """Campaign に紐づく EmailTemplate の編集判定（can_edit_campaign かつ mailings.manage_template）。"""
    if not _is_active_authenticated(user) or campaign is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.has_perm("mailings.manage_template") and can_edit_campaign(user, campaign)


def can_send_campaign(user, campaign: Campaign | None) -> bool:
    """配信・テスト送信判定（can_edit_campaign かつ mailings.send_campaign・§4.13.1 / §6.2.1）。"""
    if not _is_active_authenticated(user) or campaign is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.has_perm("mailings.send_campaign") and can_edit_campaign(user, campaign)


def can_archive_campaign(user, campaign: Campaign | None) -> bool:
    """キャンペーンのアーカイブ／解除判定（can_edit_campaign かつ mailings.delete_campaign・§4.15）。"""
    if not _is_active_authenticated(user) or campaign is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.has_perm("mailings.delete_campaign") and can_edit_campaign(user, campaign)


def can_delete_campaign(user, campaign: Campaign | None) -> bool:
    """キャンペーンの物理削除判定（delete_campaign かつ 現owner(編集者以上)・ACL管理者・スーパーユーザー・§4.15）。"""
    if (
        not _is_active_authenticated(user)
        or campaign is None
        or not user.has_perm("mailings.delete_campaign")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_delete_campaign(user, campaign)


def visible_campaigns_for(user, queryset=None):
    """一覧用：user が閲覧できる Campaign に QuerySet レベルで絞る（§8.7）。"""
    qs = queryset if queryset is not None else Campaign.objects.all()
    if not _is_active_authenticated(user) or not user.has_perm("mailings.view_campaign"):
        return qs.none()
    if getattr(user, "is_superuser", False):
        return qs
    return qs.filter(campaign_list_id__in=accessible_campaign_list_ids(user))


def editable_campaigns_for(user, queryset=None):
    """選択用：user が編集できる Campaign に QuerySet レベルで絞る（can_edit_campaign と一致）。"""
    from permissions.models import AclRole

    qs = queryset if queryset is not None else Campaign.objects.all()
    if (
        not _is_active_authenticated(user)
        or not (user.has_perm("mailings.view_campaign") and user.has_perm("mailings.change_campaign"))
    ):
        return qs.none()
    if getattr(user, "is_superuser", False):
        return qs
    admin_q = Q(
        campaign_list__access_list__user_roles__user_id=user.pk,
        campaign_list__access_list__user_roles__role=AclRole.ADMIN,
    )
    editor_q = Q(
        campaign_list__access_list__user_roles__user_id=user.pk,
        campaign_list__access_list__user_roles__role=AclRole.EDITOR,
    ) & (
        Q(campaign_list__edit_scope=CampaignList.EditScope.ALL_EDITORS)
        | Q(owner_id=user.pk)
    )
    return qs.filter(admin_q | editor_q).distinct()
