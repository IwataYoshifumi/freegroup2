from deals.models import Deal


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def can_view_deal(user, deal: Deal | None) -> bool:
    """案件の閲覧権限判定（ACL 設計方針 §6.2 / §8.1）。deals.view_deal と OR 条件の AND。"""
    if (
        not _is_active_authenticated(user)
        or deal is None
        or not user.has_perm("deals.view_deal")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if deal.owner_id == user.id:
        return True
    if deal.deal_users.filter(user=user).exists():
        return True
    if deal.deal_list_id is None:
        return False
    from permissions.services import AccessListService

    return deal.deal_list_id in set(AccessListService.accessible_deal_list_ids(user))


def can_edit_deal(user, deal: Deal) -> bool:
    """案件の編集権限判定（仕様書 §7.1 / ACL §3-2a 見えない案件の編集は不可）。change_deal 権限を AND 条件に含む。"""
    if not can_view_deal(user, deal):
        return False
    if user.has_perm("deals.edit_all_deals"):
        return True
    if not user.has_perm("deals.change_deal"):
        return False
    if deal.owner_id == user.id:
        return True
    return deal.deal_users.filter(user=user, can_edit=True).exists()


def can_approve_deal(user, deal: Deal) -> bool:
    """案件の承認権限判定（DealUser.role == 'approver' または edit_all_deals 保持者）。"""
    if not can_view_deal(user, deal):
        return False
    if user.has_perm("deals.edit_all_deals"):
        return True
    if not user.has_perm("deals.change_deal"):
        return False
    from deals.models import UserRole
    return deal.deal_users.filter(user=user, role=UserRole.APPROVER).exists()


def can_archive_deal(user, deal: Deal) -> bool:
    """案件のアーカイブ権限判定（仕様書 §7.1）。DealUser は不可、owner 本人か edit_all_deals 保持者のみ。"""
    if not can_view_deal(user, deal):
        return False
    if user.has_perm("deals.edit_all_deals"):
        return True
    if not user.has_perm("deals.change_deal"):
        return False
    return deal.owner_id == user.id


def can_reassign_deal_owner(user, deal: Deal) -> bool:
    """案件担当者（owner）付け替えの判定（仕様書 §2.6）。"""
    if not can_view_deal(user, deal):
        return False
    if user.has_perm("deals.edit_all_deals"):
        return True
    if not user.has_perm("deals.change_deal"):
        return False
    return deal.owner_id == user.id


def can_reassign_deal_primary_person(user, deal: Deal) -> bool:
    """相手方主担当（DealPerson.is_primary）付け替えの判定（仕様書 §2.6.1）。"""
    if not can_view_deal(user, deal):
        return False
    if user.has_perm("deals.edit_all_deals"):
        return True
    if not user.has_perm("deals.change_deal"):
        return False
    return deal.owner_id == user.id


def visible_deals_for(user):
    """ユーザーが閲覧可能な案件 QuerySet を返す（ACL 設計方針 §8.1）。"""
    return Deal.objects.visible_for(user)
