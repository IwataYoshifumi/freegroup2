"""予定の権限判定（スケジュール・タスク仕様書 §5.1・§5.7）。

データの権限はカレンダーの ACL で決め、機能の権限（schedules.*_event）と AND にする。
参加者（EventUser）は、カレンダーの ACL に入っていなくても閲覧だけできる。
"""

from django.db.models import Exists, OuterRef, Q

from contacts.services.permissions import can_view_person
from deals.permissions import can_view_deal
from permissions.services import AccessListService
from schedules.models import Event, EventUser


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def editable_calendar_list_ids(user):
    """予定を登録できる（編集者以上の有効な）カレンダーの ID 集合を返す。

    [性質] 準関数（DB読み取り）
    """
    return AccessListService.editable_calendar_list_ids(user)


def is_event_participant(user, event) -> bool:
    """user が予定の参加者かを返す。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or event is None:
        return False
    return EventUser.objects.filter(event_id=event.pk, user_id=user.pk).exists()


def can_view_event(user, event) -> bool:
    """予定の閲覧可否（カレンダーの閲覧者以上または参加者、かつ view_event）。

    [性質] 準関数（DB読み取り）
    [入力] user, event: Event
    [出力] bool
    """
    if (
        not _is_active_authenticated(user)
        or event is None
        or not user.has_perm("schedules.view_event")
    ):
        return False
    if user.is_superuser:
        return True
    if AccessListService.accessible_calendar_list_ids(user).filter(
        pk=event.calendar_id
    ).exists():
        return True
    return is_event_participant(user, event)


def can_edit_event(user, event) -> bool:
    """予定の編集可否（編集者以上かつ編集範囲、ACL 管理者はどちらでも可。参加者だけでは不可）。

    [性質] 準関数（DB読み取り）
    [入力] user, event: Event
    [出力] bool
    """
    if not _is_active_authenticated(user) or event is None:
        return False
    if user.is_superuser:
        return True
    if not (
        user.has_perm("schedules.view_event")
        and user.has_perm("schedules.change_event")
    ):
        return False
    return AccessListService._can_edit_via_scoped_list(
        user,
        access_list_id=event.calendar.access_list_id,
        edit_scope=event.calendar.edit_scope,
        owner_id=event.owner_id,
    )


def get_editable_event_ids(user, events) -> set:
    """events のうち、user が編集できる予定の ID。帯をつかめるかの表示に使う。

    can_edit_event の結果は「カレンダー」と「自分が担当者か」で決まるので、その組ごとに 1 回だけ
    判定する（予定の件数ぶんの問い合わせをしない）。保存のときは、必ず判定し直す。

    [性質] 準関数（DB読み取り）
    [入力] user, events: Event の並び（calendar を読み込み済み）
    [出力] set[UUID]
    """
    results = {}
    editable = set()
    for event in events:
        key = (event.calendar_id, event.owner_id == user.pk)
        if key not in results:
            results[key] = can_edit_event(user, event)
        if results[key]:
            editable.add(event.pk)
    return editable


def can_delete_event(user, event) -> bool:
    """予定の削除可否（現 owner（編集者以上）・ACL 管理者・スーパーユーザー、かつ delete_event）。

    [性質] 準関数（DB読み取り）
    [入力] user, event: Event
    [出力] bool
    """
    if not _is_active_authenticated(user) or event is None:
        return False
    if user.is_superuser:
        return True
    if not (
        user.has_perm("schedules.view_event")
        and user.has_perm("schedules.delete_event")
    ):
        return False
    return AccessListService._is_owner_editor_or_acl_admin(
        user,
        access_list_id=event.calendar.access_list_id,
        owner_id=event.owner_id,
    )


def can_delete_events(user, events) -> bool:
    """events を全部削除できるか（「これ以降をまとめて削除」。§7）。

    判定は「カレンダー」と「自分が担当者か」で決まるので、その組ごとに 1 回だけ行う。

    [性質] 準関数（DB読み取り）
    [入力] user, events: Event の並び（calendar を読み込み済み）
    """
    results = {}
    for event in events:
        key = (event.calendar_id, event.owner_id == user.pk)
        if key not in results:
            results[key] = can_delete_event(user, event)
        if not results[key]:
            return False
    return bool(results)


def can_edit_events(user, events) -> bool:
    """events を全部編集できるか（「これ以降の予定もまとめて変更」。§7）。

    [性質] 準関数（DB読み取り）
    [入力] user, events: Event の並び（calendar を読み込み済み）
    """
    events = list(events)
    return bool(events) and len(get_editable_event_ids(user, events)) == len(events)


def can_create_event(user) -> bool:
    """予定を登録できるか（add_event があり、登録先にできるカレンダーが 1 つ以上ある）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user):
        return False
    if not (
        user.has_perm("schedules.view_event") and user.has_perm("schedules.add_event")
    ):
        return False
    return editable_calendar_list_ids(user).exists()


def can_change_event_owner(user, event) -> bool:
    """担当者を変えられるか（現 owner（編集者以上）・ACL 管理者・スーパーユーザー。§5.7）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or event is None:
        return False
    if user.is_superuser:
        return True
    if not (
        user.has_perm("schedules.view_event")
        and user.has_perm("schedules.change_event")
    ):
        return False
    return AccessListService._is_owner_editor_or_acl_admin(
        user,
        access_list_id=event.calendar.access_list_id,
        owner_id=event.owner_id,
    )


def visible_events_for(user):
    """閲覧できる予定の QuerySet（can_view_event と同じ集合。§5.6）。

    [性質] 準関数（DB読み取り）
    [入力] user
    [出力] QuerySet[Event]
    """
    if not _is_active_authenticated(user) or not user.has_perm("schedules.view_event"):
        return Event.objects.none()
    if user.is_superuser:
        return Event.objects.all()
    participates = EventUser.objects.filter(event_id=OuterRef("pk"), user_id=user.pk)
    return Event.objects.filter(
        Q(calendar_id__in=AccessListService.accessible_calendar_list_ids(user))
        | Q(Exists(participates))
    )


def can_view_event_deal(user, event) -> bool:
    """予定の案件を、名前とリンクつきで見せてよいかを返す（§5.1）。

    [性質] 準関数（DB読み取り）
    """
    return event.deal_id is not None and can_view_deal(user, event.deal)


def can_view_event_person(user, person) -> bool:
    """予定の相手を、名前とリンクつきで見せてよいかを返す（§5.1）。

    [性質] 準関数（DB読み取り）
    """
    return can_view_person(user, person)
