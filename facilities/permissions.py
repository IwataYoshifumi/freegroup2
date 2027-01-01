"""施設・予約の権限判定（スケジュール・タスク仕様書 §5.3）。

データの権限は施設リストの ACL で決め、機能の権限（facilities.*）と AND にする。
閲覧者＝予約表を見られる、編集者＝予約できる、管理者＝施設の登録・変更。
"""

from django.db.models import Q

from facilities.models import Facility, Reservation
from permissions.models import AccessListUserRole, AclRole
from permissions.services import AccessListService
from schedules.permissions import visible_events_for

EDITOR_ROLES = (AclRole.EDITOR, AclRole.ADMIN)


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def _list_role(user, facility_list):
    return (
        AccessListUserRole.objects.filter(
            access_list_id=facility_list.access_list_id, user_id=user.pk
        )
        .values_list("role", flat=True)
        .first()
    )


def get_editor_list_ids(user) -> set:
    """user が編集者以上の施設リストの ID（無効のリストも含む）。

    予約を作れるかではなく、「今の予約を動かせる・外せるか」に使う（無効が止めるのは新しい予約だけ）。

    [性質] 準関数（DB読み取り）
    """
    from facilities.models import FacilityList

    if not _is_active_authenticated(user):
        return set()
    queryset = FacilityList.objects.all()
    if not user.is_superuser:
        queryset = queryset.filter(
            access_list__user_roles__user_id=user.pk,
            access_list__user_roles__role__in=EDITOR_ROLES,
        )
    return set(queryset.values_list("pk", flat=True))


def get_admin_list_ids(user, *, include_disabled=True) -> set:
    """user が管理者の施設リストの ID。

    [性質] 準関数（DB読み取り）
    """
    from facilities.models import FacilityList

    if not _is_active_authenticated(user):
        return set()
    queryset = FacilityList.objects.all()
    if not include_disabled:
        queryset = queryset.filter(is_disabled=False)
    if not user.is_superuser:
        queryset = queryset.filter(
            access_list__user_roles__user_id=user.pk,
            access_list__user_roles__role=AclRole.ADMIN,
        )
    return set(queryset.values_list("pk", flat=True))


def visible_facilities_for(user):
    """閲覧できる施設（施設リストの閲覧者以上、かつ view_facility）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or not user.has_perm("facilities.view_facility"):
        return Facility.objects.none()
    return Facility.objects.filter(
        facility_list_id__in=AccessListService.accessible_facility_list_ids(user)
    )


def reservable_facilities_for(user):
    """新しく予約できる施設（有効な施設・有効なリスト・編集者以上、かつ add_reservation）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or not user.has_perm("facilities.add_reservation"):
        return Facility.objects.none()
    return Facility.objects.filter(
        is_active=True,
        facility_list_id__in=AccessListService.editable_facility_list_ids(user),
    )


def visible_reservations_for(user):
    """予約表に出す予約（見られる施設の予約）。件名を出せるかは別に判定する。

    [性質] 準関数（DB読み取り）
    """
    return Reservation.objects.filter(facility__in=visible_facilities_for(user))


def admin_reservations_for(user):
    """Django Admin に出す予約。予定に付いた予約は、その予定を見られる人にだけ出す（件名が出るため）。

    [性質] 準関数（DB読み取り）
    """
    return visible_reservations_for(user).filter(
        Q(event__isnull=True) | Q(event_id__in=visible_events_for(user).values("pk"))
    )


def _can_manage_reservation(user, reservation, codename) -> bool:
    # 予定に付いた予約は、予定の画面からだけ変える
    if not _is_active_authenticated(user) or reservation is None or reservation.event_id:
        return False
    if user.is_superuser:
        return True
    if not user.has_perm(f"facilities.{codename}"):
        return False
    return AccessListService._is_owner_editor_or_acl_admin(
        user,
        access_list_id=reservation.facility.facility_list.access_list_id,
        owner_id=reservation.owner_id,
    )


def can_change_reservation(user, reservation) -> bool:
    """単独の予約の変更（予約者〔今も編集者以上〕・リストの管理者・スーパーユーザー）。

    [性質] 準関数（DB読み取り）
    """
    return _can_manage_reservation(user, reservation, "change_reservation")


def can_cancel_reservation(user, reservation) -> bool:
    """単独の予約の取り消し（判定は変更と同じで、機能権限は delete_reservation）。

    [性質] 準関数（DB読み取り）
    """
    return _can_manage_reservation(user, reservation, "delete_reservation")


def can_add_facility(user) -> bool:
    """施設を登録できるか（add_facility があり、管理者の有効な施設リストがある）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or not user.has_perm("facilities.add_facility"):
        return False
    return bool(get_admin_list_ids(user, include_disabled=False))


def _can_manage_facility(user, facility, codename) -> bool:
    if not _is_active_authenticated(user) or facility is None:
        return False
    if user.is_superuser:
        return True
    if not user.has_perm(f"facilities.{codename}"):
        return False
    return _list_role(user, facility.facility_list) == AclRole.ADMIN


def can_change_facility(user, facility) -> bool:
    """[性質] 準関数（DB読み取り）"""
    return _can_manage_facility(user, facility, "change_facility")


def can_delete_facility(user, facility) -> bool:
    """[性質] 準関数（DB読み取り）"""
    return _can_manage_facility(user, facility, "delete_facility")
