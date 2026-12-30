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
    """案件の編集権限判定（ACL 3-2b §6.2：deals.view_deal/change_deal と ACL 編集者以上・編集範囲の AND）。"""
    if not can_view_deal(user, deal):
        return False
    if not user.has_perm("deals.change_deal"):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_deal(user, deal)


def can_approve_deal(user, deal: Deal) -> bool:
    """案件の承認権限判定（スーパーユーザー、ACL 管理者、または DealUser.role == 'approver'）。"""
    if not can_view_deal(user, deal):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not user.has_perm("deals.change_deal"):
        return False
    from deals.models import UserRole
    from permissions.models import AccessListUserRole, AclRole

    if (
        deal.deal_list_id is not None
        and AccessListUserRole.objects.filter(
            access_list_id=deal.deal_list.access_list_id,
            user_id=user.pk,
            role=AclRole.ADMIN,
        ).exists()
    ):
        return True
    return deal.deal_users.filter(user=user, role=UserRole.APPROVER).exists()


def can_archive_deal(user, deal: Deal) -> bool:
    """案件のアーカイブ／解除権限判定（ACL 3-2b：案件を直せる人）。"""
    return can_edit_deal(user, deal)


def can_reassign_deal_owner(user, deal: Deal) -> bool:
    """案件担当者（owner）付け替えの判定（§4.14.1：今も編集者以上の現 owner・ACL 管理者・スーパーユーザー）。"""
    if not can_view_deal(user, deal):
        return False
    if not user.has_perm("deals.change_deal"):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_reassign_deal_owner(user, deal)


def can_reassign_deal_primary_person(user, deal: Deal) -> bool:
    """相手方主担当（DealPerson.is_primary）付け替えの判定（ACL 3-2b：案件を直せる人）。"""
    return can_edit_deal(user, deal)


def can_reassign_deal_list(user, deal: Deal | None) -> bool:
    """案件の所属案件リストを付け替えられるか判定する（§4.5 / §4.10）。"""
    from permissions.services import AccessListService

    return AccessListService.can_reassign_deal_list(user, deal)


def can_delete_deal(user, deal: Deal | None) -> bool:
    """案件の削除権限判定（§4.15：deals.delete_deal かつ 現 owner(編集者以上)・ACL 管理者・スーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or deal is None
        or not user.has_perm("deals.delete_deal")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_delete_deal(user, deal)


def visible_deals_for(user):
    """ユーザーが閲覧可能な案件 QuerySet を返す（ACL 設計方針 §8.1）。"""
    return Deal.objects.visible_for(user)


def editable_deals_for(user, queryset=None):
    """ユーザーが編集可能な案件 QuerySet を返す（can_edit_deal と一致・§4.13.3）。"""
    from django.db.models import Q
    from permissions.models import AclRole

    qs = queryset if queryset is not None else Deal.objects.all()
    if (
        not _is_active_authenticated(user)
        or not (user.has_perm("deals.view_deal") and user.has_perm("deals.change_deal"))
    ):
        return qs.none()
    if getattr(user, "is_superuser", False):
        return qs
    admin_q = Q(
        deal_list__access_list__user_roles__user_id=user.pk,
        deal_list__access_list__user_roles__role=AclRole.ADMIN,
    )
    editor_q = Q(
        deal_list__access_list__user_roles__user_id=user.pk,
        deal_list__access_list__user_roles__role=AclRole.EDITOR,
    ) & (
        Q(deal_list__edit_scope="all_editors")
        | Q(owner_id=user.pk)
        | Q(
            deal_list__edit_scope="creator_and_participants",
            deal_users__user_id=user.pk,
            deal_users__can_edit=True,
        )
    )
    return qs.filter(admin_q | editor_q).distinct()
