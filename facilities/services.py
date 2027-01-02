"""施設と予約の保存（スケジュール・タスク仕様書 §5.3・§10）。

二重予約を防ぐ決まり：予約を作る・時間や施設を変える処理は、必ず transaction の中で、
**対象の施設の行を ID の順にロックしてから**、重なりを調べて保存する。予定に付いた予約は、
**先に予定の行をロック**し、そのあと施設の行をロックする（順番は「予定 → 施設」。§10.1）。
"""

import datetime
import uuid
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from actionlogs.models import ActionLog
from facilities.models import Facility, FacilityList, Reservation
from facilities.permissions import (
    can_add_facility,
    can_cancel_reservation,
    can_change_facility,
    can_change_reservation,
    can_delete_facility,
    get_admin_list_ids,
    get_editor_list_ids,
    reservable_facilities_for,
    visible_facilities_for,
)
from permissions.access_diff import compute_access_diff, viewer_map_for_access_list
from permissions.models import AccessListUserRole, AclRole
from schedules.permissions import can_view_event

LOCKED_MESSAGE = (
    "この予定には、あなたが変更できない施設の予約があるため、日時の変更・削除はできません。"
    "施設を予約できる人に依頼してください"
)
NOT_RESERVABLE_MESSAGE = "この施設は予約できません。"


class FacilityLockedError(ValidationError):
    """予定の変更が、操作者が変更できない施設の予約を動かす・消すことになる。"""


class ReservationConflictError(ValidationError):
    """繰り返しの予定の予約に、空いていない回がある。conflicts に一覧を持つ。"""

    def __init__(self, conflicts):
        self.conflicts = conflicts
        super().__init__([row["message"] for row in conflicts])


def _require(condition, message):
    if not condition:
        raise PermissionDenied(message)


def _user_name(user) -> str:
    return user.display_name or user.username


def _as_uuid(value):
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def lock_facilities(facility_ids) -> dict:
    """施設の行を ID の順にロックして返す。transaction の中で呼ぶ。

    [性質] 副作用あり（行ロック）
    [入力] facility_ids: UUID の並び（重複・順不同でよい）
    [出力] {id: Facility（facility_list を読み込み済み）}
    """
    ids = sorted({_as_uuid(pk) for pk in facility_ids}, key=str)
    if not ids:
        return {}
    if connection.vendor == "sqlite":
        # SQLite には行ロックがないので、読む前に書いて、ほかの予約の保存を待たせる
        Facility.objects.filter(pk__in=ids).update(is_active=F("is_active"))
    return {
        facility.pk: facility
        for facility in Facility.objects.select_for_update(of=("self",))
        .select_related("facility_list")
        .filter(pk__in=ids)
        .order_by("id")
    }


def lock_facilities_of_events(events, extra_facility_ids=()) -> dict:
    """予定（ロック済み）に今付いている施設と、これから付ける施設を、まとめてロックする。

    複数の予定を扱うときも 1 回で呼ぶ（施設のロックを ID の順にそろえるため）。

    [性質] 副作用あり（行ロック）
    """
    current = Reservation.objects.filter(event_id__in=[event.pk for event in events]).values_list(
        "facility_id", flat=True
    )
    return lock_facilities([*current, *extra_facility_ids])


def find_conflict(facility_id, start_at, end_at, *, exclude_ids=()):
    """同じ施設で時間が重なる予約を 1 件返す。ちょうど続く時間は重ならない。

    施設の行をロックしてから呼ぶこと。

    [性質] 準関数（DB読み取り）
    """
    return (
        Reservation.objects.filter(
            facility_id=facility_id, start_at__lt=end_at, end_at__gt=start_at
        )
        .exclude(pk__in=list(exclude_ids))
        .select_related("owner", "event", "facility")
        .order_by("start_at", "id")
        .first()
    )


def calc_conflict_message(user, reservation) -> str:
    """重なったときの知らせ。予定を見られない人には、件名を出さない（§10.1）。

    [性質] 準関数（DB読み取り）
    """
    owner = _user_name(reservation.owner)
    start = timezone.localtime(reservation.start_at)
    end = timezone.localtime(reservation.end_at - datetime.timedelta(microseconds=1))
    day = f"{start.month}/{start.day}"
    if reservation.event_id and not can_view_event(user, reservation.event):
        who = f"予約済みです（{owner}さん）"
    else:
        who = f"{owner}さん（{reservation.title}）が予約しています"
    if end.date() != start.date():
        day += f"〜{end.month}/{end.day}"
    return f"「{reservation.facility.name}」の{day}：その時間は{who}"


def _check_free(user, facility, start_at, end_at, *, exclude_ids=()):
    conflict = find_conflict(facility.pk, start_at, end_at, exclude_ids=exclude_ids)
    if conflict is not None:
        raise ValidationError(calc_conflict_message(user, conflict))


def _check_period(start_at, end_at):
    if end_at <= start_at:
        raise ValidationError("終了は、開始より後にしてください。")


def _is_closed(facility) -> bool:
    """新しい予約を受けない（施設か施設リストが無効）。"""
    return not facility.is_active or facility.facility_list.is_disabled


def _check_reservable(operator, facility_ids):
    """新しく予約を作れる施設かを確かめる。施設の行をロックしてから呼ぶ。"""
    ids = set(facility_ids)
    if not ids:
        return
    allowed = set(reservable_facilities_for(operator).filter(pk__in=ids).values_list("pk", flat=True))
    if ids - allowed:
        raise ValidationError(NOT_RESERVABLE_MESSAGE)


# ---- 予定に付く予約 ----


def get_event_reservations(events) -> list:
    """予定に付いている予約（施設と施設リストを読み込み済み。施設の名前の順）。

    [性質] 準関数（DB読み取り）
    """
    return list(
        Reservation.objects.filter(event_id__in=[event.pk for event in events])
        .select_related("facility__facility_list", "owner")
        .order_by("facility__facility_list__name", "facility__name", "facility_id", "start_at")
    )


def find_locked_reservations(user, events) -> list:
    """events の予約のうち、user が動かせない・消せないもの（そのリストの編集者以上でない）。

    [性質] 準関数（DB読み取り）
    """
    if user.is_superuser:
        return []
    reservations = get_event_reservations(events)
    if not reservations:
        return []
    editable = get_editor_list_ids(user)
    return [r for r in reservations if r.facility.facility_list_id not in editable]


def get_locked_event_ids(user, event_ids) -> set:
    """event_ids のうち、user が日時を変えられない・削除できない予定（画面の表示用）。

    [性質] 準関数（DB読み取り）
    """
    if user.is_superuser or not event_ids:
        return set()
    return set(
        Reservation.objects.filter(event_id__in=list(event_ids))
        .exclude(facility__facility_list_id__in=get_editor_list_ids(user))
        .values_list("event_id", flat=True)
    )


def check_event_delete(operator, events) -> None:
    """予定を消してよいか。予定の行と施設の行をロックしたあとで呼ぶ（§5.3）。

    [性質] 準関数（DB読み取り。条件に合わないとき FacilityLockedError）
    """
    if find_locked_reservations(operator, events):
        raise FacilityLockedError(LOCKED_MESSAGE)


def apply_event_reservations(
    event, *, operator, facility_ids, times_changed, ignore_reservation_ids=()
) -> tuple[list, list]:
    """予定の内容に合わせて、予約を作る・動かす・消す（§5.3 の差分の判定と、重なりの確認）。

    予定の行と、関係する施設の行をロックしたあとで、予定を保存してから呼ぶ。1つでも条件に
    合わなければ例外を出す（呼んだ側の transaction ごと取り消される）。

    [性質] 副作用あり（DB書き込み。ValidationError / FacilityLockedError を raise）
    [入力] event: Event（変更後の日時）, operator: User,
           facility_ids: 変更後に付ける施設の ID（None は今のまま）,
           times_changed: 予定の開始・終了が変わったか,
           ignore_reservation_ids: 重なりを見ない予約（まとめて変更で、これから動かす・消すもの。
           変更後の内容どうしの重なりは、呼ぶ側が先に調べる）
    [出力] (足した施設の ID の一覧, 外した施設の ID の一覧)
    """
    current = {r.facility_id: r for r in get_event_reservations([event])}
    wanted = set(current) if facility_ids is None else {_as_uuid(pk) for pk in facility_ids}
    added = [pk for pk in wanted if pk not in current]
    removed = [pk for pk in current if pk not in wanted]
    kept = [current[pk] for pk in current if pk in wanted]

    # 差分の判定：編集者以上でないリストの予約は、同じ施設・同じ日時で残っていなければならない
    if not operator.is_superuser:
        editable = get_editor_list_ids(operator)
        touched = [current[pk] for pk in removed] + (kept if times_changed else [])
        if any(r.facility.facility_list_id not in editable for r in touched):
            raise FacilityLockedError(LOCKED_MESSAGE)

    if removed:
        Reservation.objects.filter(pk__in=[current[pk].pk for pk in removed]).delete()

    if times_changed:
        for reservation in kept:
            facility = reservation.facility
            if _is_closed(facility):
                raise ValidationError(
                    f"「{facility.name}」は現在、予約を受け付けていないため、日時を変更できません。"
                    "施設を外すと変更できます。"
                )
            _check_free(
                operator,
                facility,
                event.start_at,
                event.end_at,
                exclude_ids=[*(r.pk for r in kept), *ignore_reservation_ids],
            )
            reservation.start_at = event.start_at
            reservation.end_at = event.end_at
            reservation.save(update_fields=["start_at", "end_at", "updated_at"])

    if added:
        _check_reservable(operator, added)
        facilities = Facility.objects.select_related("facility_list").filter(pk__in=added)
        for facility in sorted(facilities, key=lambda f: (f.name, str(f.pk))):
            _check_free(
                operator,
                facility,
                event.start_at,
                event.end_at,
                exclude_ids=ignore_reservation_ids,
            )
            Reservation.objects.create(
                facility=facility,
                start_at=event.start_at,
                end_at=event.end_at,
                title=event.title,
                owner=event.owner,
                event=event,
            )
    return added, removed


def follow_event_owner(event) -> None:
    """予定の担当者に、予定の予約の予約者を合わせる（§5.7）。

    [性質] 副作用あり（DB書き込み）
    """
    Reservation.objects.filter(event_id=event.pk).exclude(owner_id=event.owner_id).update(
        owner_id=event.owner_id, updated_at=timezone.now()
    )


def follow_event_title(event) -> None:
    """予定の件名に、予定の予約の件名を合わせる（予定の件名を変えた保存のときに呼ぶ）。

    予定に付いていない予約は変えない。

    [性質] 副作用あり（DB書き込み）
    """
    Reservation.objects.filter(event_id=event.pk).exclude(title=event.title).update(
        title=event.title, updated_at=timezone.now()
    )


# ---- 繰り返しの予定の予約 ----


def _day(value) -> str:
    """「1/17（日）」の形。"""
    local = timezone.localtime(value)
    return f"{local.month}/{local.day}（{'月火水木金土日'[local.weekday()]}）"


def _period(start_at, end_at, is_all_day) -> SimpleNamespace:
    """画面の event_period フィルタに渡す形。"""
    return SimpleNamespace(start_at=start_at, end_at=end_at, is_all_day=is_all_day)


def _is_whole_days(start_at, end_at) -> bool:
    return all(
        timezone.localtime(value).time() == datetime.time(0, 0) for value in (start_at, end_at)
    )


def find_series_conflicts(user, rows, *, exclude_event_ids=()) -> list:
    """繰り返しの予定の予約のうち、空いていない回を全部返す（§7）。

    ほかの予約との重なりと、この繰り返しの回どうしの重なりを調べる。予定を見られない人には、
    件名を出さない（§10.1）。保存の前に調べるときは、施設の行をロックしてから呼ぶ。

    [性質] 準関数（DB読み取り）
    [入力] user, rows: 回ごとの (開始, 終了, 終日, 調べる施設の ID の集合, 変えない施設の ID の集合),
           exclude_event_ids: まとめて変更する予定（その予約は rows の内容で比べる）
    [出力] [{"period", "facility", "reserved"（相手の予約の日時）, "who", "message"}]
           回の開始の順
    """
    ids = set().union(*(row[3] for row in rows))
    if not ids:
        return []
    facilities = {f.pk: f for f in Facility.objects.filter(pk__in=ids)}
    existing = {pk: [] for pk in ids}
    for reservation in (
        Reservation.objects.filter(
            facility_id__in=ids,
            start_at__lt=max(row[1] for row in rows),
            end_at__gt=min(row[0] for row in rows),
        )
        .exclude(event_id__in=list(exclude_event_ids))
        .select_related("owner", "event__calendar")
        .order_by("start_at", "id")
    ):
        existing[reservation.facility_id].append(reservation)

    found, visible = [], {}

    def add(row, facility, reserved, who, sentence):
        found.append(
            (
                (row[0], facility.name, reserved.start_at),
                {
                    "period": _period(row[0], row[1], row[2]),
                    "facility": facility.name,
                    "reserved": reserved,
                    "who": who,
                    "message": f"{_day(row[0])}「{facility.name}」：{sentence}",
                },
            )
        )

    def can_view(reservation):
        if reservation.event_id not in visible:
            visible[reservation.event_id] = can_view_event(user, reservation.event)
        return visible[reservation.event_id]

    for row in rows:
        for pk in row[3]:
            for reservation in existing[pk]:
                if not (reservation.start_at < row[1] and reservation.end_at > row[0]):
                    continue
                owner = _user_name(reservation.owner)
                if reservation.event_id and not can_view(reservation):
                    who = f"{HIDDEN_LABEL}（{owner}）"
                    sentence = f"その時間は予約済みです（{owner}さん）"
                else:
                    who = f"{reservation.title}（{owner}）"
                    sentence = f"その時間は{owner}さん（{reservation.title}）が予約しています"
                reserved = _period(
                    reservation.start_at,
                    reservation.end_at,
                    _is_whole_days(reservation.start_at, reservation.end_at),
                )
                add(row, facilities[pk], reserved, who, sentence)

    # 回どうしの重なり（何日もかかる予定を毎日作る、など）
    for pk in ids:
        items = sorted(
            (row for row in rows if pk in row[3] or pk in row[4]), key=lambda row: row[:2]
        )
        active = []
        for row in items:
            active = [other for other in active if other[1] > row[0]]
            other = next((o for o in active if pk in o[3] or pk in row[3]), None)
            if other is not None:
                who = f"この繰り返しの{_day(other[0])}の回"
                add(row, facilities[pk], _period(*other[:3]), who, f"{who}と重なります")
            active.append(row)

    return [conflict for _, conflict in sorted(found, key=lambda item: item[0])]


def check_series_create(operator, facility_ids, periods, *, is_all_day, event_ids) -> None:
    """繰り返しの予定に付ける予約が、全部の回で作れるかを確かめる。

    施設の行をロックしたあとで呼ぶ。1回でも空いていなければ、全部を取りやめる（§7）。

    [性質] 準関数（DB読み取り。ValidationError / ReservationConflictError を raise）
    """
    ids = {_as_uuid(pk) for pk in facility_ids}
    _check_reservable(operator, ids)
    rows = [(start_at, end_at, is_all_day, ids, set()) for start_at, end_at in periods]
    conflicts = find_series_conflicts(operator, rows, exclude_event_ids=event_ids)
    if conflicts:
        raise ReservationConflictError(conflicts)


def split_event_facility_ids(user, events) -> dict:
    """予定ごとの予約の施設を、user が変えられるものと、外せないものに分ける。

    [性質] 準関数（DB読み取り）
    [出力] {event_id: (変えられる施設の ID の frozenset, 外せない施設の ID の frozenset)}
    """
    editable = None if user.is_superuser else get_editor_list_ids(user)
    result = {event.pk: (set(), set()) for event in events}
    for reservation in get_event_reservations(events):
        ok = editable is None or reservation.facility.facility_list_id in editable
        result[reservation.event_id][0 if ok else 1].add(reservation.facility_id)
    return {pk: (frozenset(a), frozenset(b)) for pk, (a, b) in result.items()}


def calc_series_reservation_plan(operator, items) -> tuple[list, tuple]:
    """「これ以降もまとめて変更」で、予約がどう変わるかを調べる。

    どれか1回でも、変更できない施設の予約を動かす・消すとき、受け付けていない施設の予約を
    動かすとき、予約できない施設を足すときは、ここで止める。空いていない回は一覧で返す。

    [性質] 準関数（DB読み取り。ValidationError / FacilityLockedError を raise）
    [入力] operator: User,
           items: [(予定, (変更後の開始, 終了, 終日), 変更後の施設の ID（None は今のまま）)]
    [出力] (空いていない回の一覧, (作る予約の件数, 消す予約の件数, 外せない予約を残すか))
    """
    events = [item[0] for item in items]
    current = {event.pk: {} for event in events}
    for reservation in get_event_reservations(events):
        current[reservation.event_id][reservation.facility_id] = reservation
    editable = None if operator.is_superuser else get_editor_list_ids(operator)

    rows, locked_days, closed, added_ids = [], [], set(), set()
    added_count = removed_count = 0
    keeps_locked = False
    for event, (start_at, end_at, is_all_day), facility_ids in items:
        have = current[event.pk]
        wanted = set(have) if facility_ids is None else {_as_uuid(pk) for pk in facility_ids}
        added, removed, kept = wanted - set(have), set(have) - wanted, wanted & set(have)
        moved = (start_at, end_at) != (event.start_at, event.end_at)
        touched = removed | (kept if moved else set())
        if editable is not None and any(
            have[pk].facility.facility_list_id not in editable for pk in touched
        ):
            locked_days.append(_day(event.start_at))
        if moved:
            closed.update(have[pk].facility.name for pk in kept if _is_closed(have[pk].facility))
        added_ids |= added
        keeps_locked = keeps_locked or (
            editable is not None
            and any(have[pk].facility.facility_list_id not in editable for pk in kept)
        )
        added_count += len(added)
        removed_count += len(removed)
        checked = added | kept if moved else added
        rows.append((start_at, end_at, is_all_day, checked, wanted - checked))

    if locked_days:
        raise FacilityLockedError(f"{LOCKED_MESSAGE}（{'、'.join(locked_days)}の回）")
    if closed:
        raise ValidationError(
            f"「{'」「'.join(sorted(closed))}」は現在、予約を受け付けていないため、"
            "日時を変更できません。施設を外すと変更できます。"
        )
    _check_reservable(operator, added_ids)
    conflicts = find_series_conflicts(
        operator, rows, exclude_event_ids=[event.pk for event in events]
    )
    return conflicts, (added_count, removed_count, keeps_locked)


# ---- 単独の予約 ----


def create_reservation(*, operator, facility_id, title, start_at, end_at) -> Reservation:
    """予定のない予約を作る。予約者は operator。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied / ValidationError を raise）
    """
    _require(operator.has_perm("facilities.add_reservation"), "予約する権限がありません。")
    _check_period(start_at, end_at)
    with transaction.atomic():
        facility = lock_facilities([facility_id]).get(facility_id)
        if facility is None:
            raise ValidationError(NOT_RESERVABLE_MESSAGE)
        _check_reservable(operator, [facility_id])
        _check_free(operator, facility, start_at, end_at)
        reservation = Reservation(
            facility=facility,
            start_at=start_at,
            end_at=end_at,
            title=title,
            owner=operator,
        )
        reservation.full_clean(exclude=["event"])
        reservation.save()
        ActionLog.record(
            user=operator,
            action="reservation_created",
            content_object=reservation,
            object_repr=title,
            data=_reservation_data(reservation),
        )
    return reservation


def _reservation_data(reservation) -> dict:
    return {
        "facility_id": str(reservation.facility_id),
        "facility_name": reservation.facility.name,
        "start_at": reservation.start_at.isoformat(),
        "end_at": reservation.end_at.isoformat(),
    }


def _get_single_reservation_for_write(reservation_id, facility_ids=()):
    """単独の予約と、その施設（と移り先）をロックして返す。"""
    current = (
        Reservation.objects.filter(pk=reservation_id, event__isnull=True)
        .values_list("facility_id", flat=True)
        .first()
    )
    if current is None:
        raise ValidationError("この予約は、もうありません。画面を更新してください。")
    facilities = lock_facilities([current, *facility_ids])
    reservation = (
        Reservation.objects.select_for_update(of=("self",))
        .select_related("facility__facility_list", "owner")
        .filter(pk=reservation_id, event__isnull=True)
        .first()
    )
    # ロックを待つ間に取り消された・別の施設へ移されたときは、やり直してもらう
    if reservation is None or reservation.facility_id != current:
        raise ValidationError("この予約は、他の人が変更しました。画面を更新してください。")
    return reservation, facilities


def update_reservation(
    reservation_id, *, operator, facility_id, title, start_at, end_at
) -> Reservation:
    """単独の予約を変える。施設と時間を変えなければ、無効の施設でも件名を直せる。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied / ValidationError を raise）
    """
    _check_period(start_at, end_at)
    with transaction.atomic():
        reservation, facilities = _get_single_reservation_for_write(reservation_id, [facility_id])
        _require(can_change_reservation(operator, reservation), "この予約を変更する権限がありません。")
        facility = facilities.get(facility_id)
        if facility is None:
            raise ValidationError(NOT_RESERVABLE_MESSAGE)
        moved = facility_id != reservation.facility_id
        retimed = (start_at, end_at) != (reservation.start_at, reservation.end_at)
        if moved:
            _check_reservable(operator, [facility_id])
        elif retimed and _is_closed(facility):
            raise ValidationError(
                f"「{facility.name}」は現在、予約を受け付けていないため、日時を変更できません。"
            )
        if moved or retimed:
            _check_free(operator, facility, start_at, end_at, exclude_ids=[reservation.pk])
        reservation.facility = facility
        reservation.title = title
        reservation.start_at = start_at
        reservation.end_at = end_at
        reservation.full_clean(exclude=["event"])
        reservation.save()
        ActionLog.record(
            user=operator,
            action="reservation_updated",
            content_object=reservation,
            object_repr=title,
            data=_reservation_data(reservation),
        )
    return reservation


def cancel_reservation(reservation_id, *, operator) -> None:
    """単独の予約を削除する。

    [性質] 副作用あり（DB削除・ActionLog。PermissionDenied / ValidationError を raise）
    """
    with transaction.atomic():
        reservation, _ = _get_single_reservation_for_write(reservation_id)
        _require(can_cancel_reservation(operator, reservation), "この予約を削除する権限がありません。")
        ActionLog.record(
            user=operator,
            action="reservation_cancelled",
            content_object=reservation,
            object_repr=reservation.title,
            data=_reservation_data(reservation),
        )
        reservation.delete()


def get_reservation_owner_candidates(reservation):
    """単独の予約の予約者にできる人（有効で、施設リストの編集者以上）。

    [性質] 準関数（DB読み取り）
    """
    editor_ids = AccessListUserRole.objects.filter(
        access_list_id=reservation.facility.facility_list.access_list_id,
        role__in=[AclRole.EDITOR, AclRole.ADMIN],
    ).values("user_id")
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(Q(is_superuser=True) | Q(pk__in=editor_ids))
        .exclude(pk=reservation.owner_id)
        .select_related("department")
        .order_by("username")
    )


def can_change_reservation_owner(user, reservation) -> bool:
    """予約者を付け替えられるか（現予約者〔今も編集者以上〕・リストの管理者・スーパーユーザー。§5.7）。

    [性質] 準関数（DB読み取り）
    """
    return can_change_reservation(user, reservation)


def change_reservation_owner(reservation_id, *, operator, new_owner) -> Reservation:
    """単独の予約の予約者を変える（§5.7）。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied / ValidationError を raise）
    """
    with transaction.atomic():
        reservation, _ = _get_single_reservation_for_write(reservation_id)
        _require(can_change_reservation_owner(operator, reservation), "予約者を変える権限がありません。")
        if new_owner is None or not new_owner.is_active:
            raise ValidationError("有効なユーザーを選んでください。")
        if not get_reservation_owner_candidates(reservation).filter(pk=new_owner.pk).exists():
            raise ValidationError("予約者にできるのは、この施設リストの編集者以上の人です。")
        old_owner = reservation.owner
        reservation.owner = new_owner
        reservation.save(update_fields=["owner", "updated_at"])
        ActionLog.record(
            user=operator,
            action="owner_changed",
            content_object=reservation,
            object_repr=reservation.title,
            data={
                "before": {"id": old_owner.pk, "name": str(old_owner)},
                "after": {"id": new_owner.pk, "name": str(new_owner)},
            },
        )
    return reservation


# ---- 施設 ----


def _check_target_list(operator, facility_list):
    """施設を入れられる先は、自分が管理者の有効な施設リスト。"""
    if facility_list.pk not in get_admin_list_ids(operator, include_disabled=False):
        raise ValidationError({"facility_list": "この施設リストには、施設を登録できません。"})


def create_facility(*, operator, facility_list, name, description="", is_active=True) -> Facility:
    """施設を登録する。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied / ValidationError を raise）
    """
    _require(can_add_facility(operator), "施設を登録する権限がありません。")
    with transaction.atomic():
        FacilityList.objects.select_for_update().get(pk=facility_list.pk)
        _check_target_list(operator, facility_list)
        facility = Facility(
            facility_list=facility_list,
            name=name,
            description=description,
            is_active=is_active,
        )
        facility.full_clean()
        facility.save()
        ActionLog.record(
            user=operator,
            action="facility_created",
            content_object=facility,
            object_repr=facility.name,
            data={"facility_list_id": str(facility_list.pk)},
        )
    return facility


def compute_facility_list_diff(facility, target_list):
    """施設リストを付け替える前後で、見られなくなる人・見られるようになる人。

    [性質] 準関数（DB読み取り）
    """
    return compute_access_diff(
        before_map=viewer_map_for_access_list(facility.facility_list.access_list_id),
        before_label=facility.facility_list.name,
        after_map=viewer_map_for_access_list(target_list.access_list_id),
        after_label=target_list.name,
    )


def update_facility(
    facility_id, *, operator, facility_list, name, description, is_active
) -> Facility:
    """施設を変える（施設リストの付け替え・有効と無効の切り替えを含む）。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied / ValidationError を raise）
    """
    with transaction.atomic():
        facility = lock_facilities([facility_id]).get(facility_id)
        if facility is None:
            raise ValidationError("この施設は、もうありません。")
        _require(can_change_facility(operator, facility), "この施設を変更する権限がありません。")
        old_list = facility.facility_list
        list_changed = facility_list.pk != old_list.pk
        if list_changed:
            _check_target_list(operator, facility_list)
        was_active = facility.is_active
        changed = [
            field
            for field, value in (("name", name), ("description", description))
            if getattr(facility, field) != value
        ]
        facility.facility_list = facility_list
        facility.name = name
        facility.description = description
        facility.is_active = is_active
        facility.full_clean()
        facility.save()
        if list_changed:
            ActionLog.record(
                user=operator,
                action="facility_list_changed",
                content_object=facility,
                object_repr=facility.name,
                data={
                    "before": {"id": str(old_list.pk), "name": old_list.name},
                    "after": {"id": str(facility_list.pk), "name": facility_list.name},
                },
            )
        if was_active and not is_active:
            ActionLog.record(
                user=operator,
                action="facility_deactivated",
                content_object=facility,
                object_repr=facility.name,
            )
        elif changed or (is_active and not was_active):
            ActionLog.record(
                user=operator,
                action="facility_updated",
                content_object=facility,
                object_repr=facility.name,
                data={"changed_fields": changed + (["is_active"] if is_active != was_active else [])},
            )
    return facility


def delete_facility(facility_id, *, operator) -> None:
    """施設を削除する。予約が 1 件でもあれば削除できない（無効にする）。

    [性質] 副作用あり（DB削除・ActionLog。PermissionDenied / ValidationError を raise）
    """
    with transaction.atomic():
        facility = lock_facilities([facility_id]).get(facility_id)
        if facility is None:
            raise ValidationError("この施設は、もうありません。")
        _require(can_delete_facility(operator, facility), "この施設を削除する権限がありません。")
        if facility.reservations.exists():
            raise ValidationError("予約がある施設は削除できません。無効にしてください。")
        ActionLog.record(
            user=operator,
            action="facility_deleted",
            content_object=facility,
            object_repr=facility.name,
            data={"facility_list_id": str(facility.facility_list_id)},
        )
        facility.delete()


# ---- 予定の画面に出す内容 ----

HIDDEN_LABEL = "予約済み"


def get_event_form_facilities(user, event) -> tuple[list, list]:
    """予定の入力欄の「施設」。選べる施設と、外せない予約の施設を返す。

    選べるのは、新しく予約できる施設と、今この予定で予約していて user が外せる施設。

    [性質] 準関数（DB読み取り）
    [入力] user, event: Event | None
    [出力] (選べる Facility の一覧, 外せない予約の Facility の一覧)
    """
    options = {
        f.pk: f for f in reservable_facilities_for(user).select_related("facility_list")
    }
    locked = []
    if event is not None:
        editable = get_editor_list_ids(user)
        for reservation in get_event_reservations([event]):
            facility = reservation.facility
            if facility.facility_list_id in editable:
                options[facility.pk] = facility
            else:
                locked.append(facility)
    return (
        sorted(options.values(), key=lambda f: (f.facility_list.name, f.name, str(f.pk))),
        locked,
    )


def get_facility_names(ids) -> dict:
    """施設の ID から名前を引く。見せてよい施設の ID だけを渡す。

    [性質] 準関数（DB読み取り）
    [出力] {id: 名前}（施設の表示の順）
    """
    return dict(Facility.objects.filter(pk__in=list(ids)).values_list("pk", "name"))


def calc_facility_labels(user, facilities) -> list:
    """施設の名前の一覧。見られない施設は「予約済み」とだけ出す（§5.3）。

    [性質] 準関数（DB読み取り）
    [出力] [{"name": 名前, "list_name": 施設リスト名（見られないときは空）, "facility": Facility | None}]
    """
    visible = set(
        visible_facilities_for(user)
        .filter(pk__in=[f.pk for f in facilities])
        .values_list("pk", flat=True)
    )
    return [
        {"name": f.name, "list_name": f.facility_list.name, "facility": f}
        if f.pk in visible
        else {"name": HIDDEN_LABEL, "list_name": "", "facility": None}
        for f in facilities
    ]


def find_event_filter_facilities(user) -> list:
    """予定の一覧の絞り込み「施設」に出す施設（見られるもの。無効のものを含む）。

    [性質] 準関数（DB読み取り）
    """
    return list(
        visible_facilities_for(user)
        .select_related("facility_list")
        .order_by("facility_list__name", "name", "id")
    )


def filter_events_by_facility(user, events, facility_ids):
    """events のうち、指定の施設を予約しているもの。見られない施設では絞り込めない。

    [性質] 準関数（DB読み取り。QuerySet を返す）
    """
    allowed = visible_facilities_for(user).filter(pk__in=list(facility_ids)).values("pk")
    return events.filter(
        pk__in=Reservation.objects.filter(event__isnull=False, facility_id__in=allowed).values(
            "event_id"
        )
    )


def calc_reserved_facility_names(user, events) -> list:
    """events の予約がある施設の名前（同じ施設は 1 回）。削除の確認に出す。

    [性質] 準関数（DB読み取り）
    """
    facilities = {r.facility_id: r.facility for r in get_event_reservations(events)}
    return [row["name"] for row in calc_facility_labels(user, list(facilities.values()))]


def get_event_facility_rows(user, event) -> list:
    """予定の詳細の「施設」の欄。

    [性質] 準関数（DB読み取り）
    """
    return calc_facility_labels(user, [r.facility for r in get_event_reservations([event])])
