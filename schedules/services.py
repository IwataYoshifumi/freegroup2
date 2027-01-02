"""予定の登録・変更・削除・担当者の変更（スケジュール・タスク仕様書 §5・§6・§15）。

更新・削除は、必ず lock_event_for_write() で行をロックしてから行う。
ロックの順番は「予定 → 施設」（§10.1）。
"""

import datetime
import hashlib
import uuid
from typing import NamedTuple

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from actionlogs.models import ActionLog
from attachments.models import Attachment
from contacts.services.permissions import can_view_person
from deals.permissions import can_view_deal, visible_deals_for
from permissions.access_diff import (
    AccessDiffResult,
    compute_access_diff,
    make_diff_viewer_row,
    viewer_map_for_access_list,
)
from permissions.models import AccessListUserRole, AclRole
from permissions.services import AccessListService
from persons.models import Person
from schedules.models import Event, EventPerson, EventUser
from schedules.recurrence import REPEAT_LIMIT
from schedules.permissions import (
    can_change_event_owner,
    can_delete_event,
    can_delete_events,
    can_edit_event,
    can_edit_events,
    can_view_event,
    editable_calendar_list_ids,
)

PARTICIPANT_DIFF_LABEL = "参加者"

# ドラッグで動かせる日数と、動かしたあとの日付の範囲（§13.5）
MOVE_DAYS_LIMIT = 400
MOVE_MIN_DATE = datetime.date(2000, 1, 1)
MOVE_MAX_DATE = datetime.date(2100, 12, 31)


class EventConflictError(Exception):
    """画面を読み込んだあとに、他の人が予定を変更していた。"""


class SeriesDateChangedError(Exception):
    """日付を変えたので、「これ以降の予定もまとめて変更」はできない。"""


# 「これ以降の予定もまとめて変更」で反映できる項目。日付と添付は対象にしない
SERIES_ITEM_LABELS = {
    "title": "件名",
    "time": "時刻・終日",
    "facilities": "施設",
    "place": "場所",
    "memo": "メモ",
    "calendar": "カレンダー",
    "participants": "参加者",
    "persons": "関係者",
    "deal": "案件",
}
SERIES_BLOCKED_MESSAGE = "変更できない予定が含まれるため、まとめて変更できません。"
SERIES_STALE_MESSAGE = (
    "この予定は、画面を開いたあとに変更されています。開き直してから、もう一度変更してください。"
)


class SeriesPlan(NamedTuple):
    """まとめて変更の中身。確認の画面と、保存の両方で使う。"""

    targets: list  # 対象の予定（この回と、それより後の回。開始の順）
    changed: tuple  # 今回の編集で変えた項目（SERIES_ITEM_LABELS のキー）
    updates: list  # [(予定, update_event に渡す値)]。内容が変わる予定だけ
    periods: list  # 対象ごとの、変更後の (開始, 終了, 終日)
    participant_ids: frozenset  # 変更後の参加者（対象の全部）
    differing: dict  # 項目 → この回と違う内容になっていて、上書きされる件数
    token: str  # 確認した内容のしるし。対象が変わると、値も変わる
    conflicts: list  # 施設が空いていない回（1件でもあれば、全部を保存しない）
    reservation_changes: tuple  # (作る予約の件数, 消す予約の件数, 外せない予約を残すか)
    after: dict  # 項目 → 変更後の内容（比べる形）
    currents: list  # [(予定, 項目 → 今の内容（比べる形）)]。targets と同じ順


class EventSnapshot(NamedTuple):
    """通知メールに使う、ある時点の予定の内容（削除のあとも読める）。"""

    pk: object
    title: str
    start_at: datetime.datetime
    end_at: datetime.datetime
    is_all_day: bool
    place: str
    memo: str
    calendar_id: object
    deal_id: object
    participant_ids: frozenset
    person_ids: frozenset


def build_event_snapshot(event) -> EventSnapshot:
    """予定の今の内容を、通知用に写し取る。

    [性質] 準関数（DB読み取り）
    """
    return EventSnapshot(
        pk=event.pk,
        title=event.title,
        start_at=event.start_at,
        end_at=event.end_at,
        is_all_day=event.is_all_day,
        place=event.place,
        memo=event.memo,
        calendar_id=event.calendar_id,
        deal_id=event.deal_id,
        participant_ids=frozenset(
            EventUser.objects.filter(event_id=event.pk).values_list("user_id", flat=True)
        ),
        person_ids=frozenset(
            EventPerson.objects.filter(event_id=event.pk).values_list("person_id", flat=True)
        ),
    )


def _require(condition, message):
    if not condition:
        raise PermissionDenied(message)


def get_facility_services():
    """施設予約のサービス。施設予約アプリを入れていないときは None（§3.1）。

    schedules は facilities をモジュールの先頭で読み込まない。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    if not apps.is_installed("facilities"):
        return None
    from facilities import services as facility_services

    return facility_services


def lock_event_for_write(event_id, *, facility_ids=()) -> Event:
    """更新・削除の対象の予定と、その施設をロックして返す。transaction の中で呼ぶ。

    ロックの順番は「予定の行 → 施設の行（ID 順）」（§10.1）。

    [性質] 副作用あり（行ロック）
    [入力] event_id: UUID, facility_ids: これから予定に付ける施設（今付いている施設は自動で含む）
    [出力] Event（calendar を読み込み済み）
    """
    event = (
        Event.objects.select_for_update(of=("self",))
        .select_related("calendar")
        .get(pk=event_id)
    )
    _lock_facilities_for_events([event], facility_ids)
    return event


def _lock_facilities_for_events(events, facility_ids=()) -> None:
    """予定の行をロックしたあとで呼ぶ。

    [性質] 副作用あり（行ロック）
    """
    facility_services = get_facility_services()
    if facility_services is not None:
        facility_services.lock_facilities_of_events(events, facility_ids)


def _group_event_person_rows(event) -> list[EventPerson]:
    """マージで同じ人が 2 行並んでいても 1 人にまとめる（§14.3）。"""
    rows = event.event_persons.select_related(
        "person__primary_contact__company", "person__person_list"
    ).order_by("created_at", "id")
    seen = set()
    grouped = []
    for row in rows:
        if row.person_id in seen:
            continue
        seen.add(row.person_id)
        grouped.append(row)
    return grouped


def get_visible_event_persons(user, event) -> list:
    """予定の相手のうち、user が名前を見てよいパーソンを返す（§5.1）。

    [性質] 準関数（DB読み取り）
    [入力] user, event: Event
    [出力] list[Person]
    """
    return [
        row.person
        for row in _group_event_person_rows(event)
        if can_view_person(user, row.person)
    ]


def validate_event_deal(operator, deal) -> None:
    """予定に新しく付ける案件は、見られて、アーカイブされていないものだけ（§12.1）。

    [性質] 準関数（DB読み取り。条件に合わないとき ValidationError）
    [入力] operator: User, deal: Deal | None
    """
    if deal is None:
        return
    if deal.is_archived or not visible_deals_for(operator).filter(pk=deal.pk).exists():
        raise ValidationError({"deal": "この案件は選べません。"})


def _validate_new_participants(users):
    if any(not user.is_active for user in users):
        raise ValidationError({"participants": "無効なユーザーは参加者に追加できません。"})


def _validate_new_persons(operator, persons):
    """相手に足せるのは、見られる有効なパーソンだけ（§12.2・§14.3）。"""
    if not persons:
        return
    ids = {person.pk for person in persons}
    allowed = set(
        Person.objects.visible_for(operator)
        .filter(pk__in=ids, status=Person.Status.ACTIVE)
        .values_list("pk", flat=True)
    )
    if ids - allowed:
        raise ValidationError({"persons": "関係者に追加できないパーソンが含まれています。"})


def _calendar_in_editable(operator, calendar) -> bool:
    return (
        calendar is not None
        and editable_calendar_list_ids(operator).filter(pk=calendar.pk).exists()
    )


def validate_event_calendar_move(operator, event, target_calendar) -> None:
    """予定を別のカレンダーへ移せるかを確かめる（§5.1・ACL v1.29 §4.12.4）。

    移した先で操作者自身が編集できなくなる移動と、担当者が移した先の編集者以上でなくなる移動は拒否する。

    [性質] 準関数（DB読み取り。条件に合わないとき ValidationError）
    [入力] operator: User, event: Event, target_calendar: Calendar
    [出力] None
    """
    if not _calendar_in_editable(operator, target_calendar):
        raise ValidationError({"calendar": "このカレンダーには移せません。"})
    if not operator.is_superuser and not AccessListService._can_edit_via_scoped_list(
        operator,
        access_list_id=target_calendar.access_list_id,
        edit_scope=target_calendar.edit_scope,
        owner_id=event.owner_id,
    ):
        raise ValidationError(
            {"calendar": "移すとご自身が編集できなくなるため、このカレンダーへは移せません。"}
        )
    if not AccessListService.is_user_access_list_editor_or_admin(
        target_calendar.access_list_id, event.owner
    ):
        raise ValidationError(
            {
                "calendar": (
                    "現在の担当者がこのカレンダーの編集者以上ではないため移せません。"
                    "先に担当者を変えてください。"
                )
            }
        )


def compute_event_calendar_diff(event, *, target_calendar, target_participants):
    """カレンダーを移す前後で、予定を見られなくなる人・見られるようになる人を返す。

    カレンダーの ACL と参加者の両方を数える（スーパーユーザーは含めない。機能の権限は考えない）。

    [性質] 準関数（DB読み取り）
    [入力] event: Event（DB 上の現在の値）, target_calendar: Calendar, target_participants: 移したあとの参加者
    [出力] permissions.access_diff.AccessDiffResult
    """

    def side(calendar, users):
        viewers = viewer_map_for_access_list(calendar.access_list_id)
        for user in users:
            if user.is_active and not user.is_superuser and user.pk not in viewers:
                viewers[user.pk] = make_diff_viewer_row(user, PARTICIPANT_DIFF_LABEL)
        return viewers

    current_users = [
        row.user for row in event.event_users.select_related("user__department")
    ]
    return compute_access_diff(
        before_map=side(event.calendar, current_users),
        before_label=event.calendar.name,
        after_map=side(target_calendar, target_participants),
        after_label=target_calendar.name,
    )


def _create_attachments(event, files, *, operator, memo):
    for upload in files:
        attachment = Attachment(
            event=event,
            file=upload,
            memo=memo,
            uploaded_by=operator,
            original_filename=upload.name,
        )
        attachment.save()
        ActionLog.record(
            user=operator,
            action="attachment_uploaded",
            content_object=attachment,
            data={
                "original_filename": attachment.original_filename,
                "target_type": "event",
                "target_id": str(event.pk),
            },
        )


def _check_create(operator, *, calendar, deal, participants, persons, files):
    """登録できるかを確かめる（1件でも、繰り返しでも同じ）。"""
    _require(
        operator.has_perm("schedules.view_event")
        and operator.has_perm("schedules.add_event"),
        "予定を登録する権限がありません。",
    )
    _require(
        _calendar_in_editable(operator, calendar),
        "このカレンダーに予定を登録する権限がありません。",
    )
    if files:
        _require(
            operator.has_perm("attachments.add_attachment"),
            "添付ファイルを追加する権限がありません。",
        )
    validate_event_deal(operator, deal)
    _validate_new_participants(participants)
    _validate_new_persons(operator, persons)


def _save_new_event(operator, *, participants, persons, **fields) -> Event:
    """予定を 1 件保存し、参加者と相手を付ける。transaction の中で呼ぶ。"""
    event = Event(owner=operator, created_by=operator, updated_by=operator, **fields)
    event.full_clean()
    event.save()
    for user in {user.pk: user for user in participants}.values():
        EventUser.objects.create(event=event, user=user)
    for person in {person.pk: person for person in persons}.values():
        EventPerson.objects.create(event=event, person=person)
    return event


def create_event(
    *,
    operator,
    calendar,
    title,
    start_at,
    end_at,
    is_all_day=False,
    place="",
    memo="",
    deal=None,
    participants=(),
    persons=(),
    files=(),
    file_memo="",
    facility_ids=(),
) -> Event:
    """予定を登録する。担当者と作成者は operator。

    施設を付けるときは、予定の日時がそのまま予約の時間になる。空いていない施設があれば、
    予定も作らない。

    [性質] 副作用あり（DB書き込み・ファイル保存・ActionLog。ValidationError を raise）
    [入力] operator: User、予定の項目、participants: 社内ユーザー、persons: 社外のパーソン、
           files: 添付するアップロードファイル、facility_ids: 予約する施設の ID
    [出力] Event
    """
    participants = list(participants)
    persons = list(persons)
    _check_create(
        operator,
        calendar=calendar,
        deal=deal,
        participants=participants,
        persons=persons,
        files=files,
    )

    with transaction.atomic():
        event = _save_new_event(
            operator,
            participants=participants,
            persons=persons,
            calendar=calendar,
            title=title,
            start_at=start_at,
            end_at=end_at,
            is_all_day=is_all_day,
            place=place,
            memo=memo,
            deal=deal,
        )
        added_facilities = []
        facility_services = get_facility_services()
        if facility_services is not None and facility_ids:
            # 予定の行は、この transaction で作ったので、ほかからは見えない。次は施設のロック
            facility_services.lock_facilities(facility_ids)
            added_facilities, _ = facility_services.apply_event_reservations(
                event, operator=operator, facility_ids=facility_ids, times_changed=False
            )
        _create_attachments(event, files, operator=operator, memo=file_memo)
        ActionLog.record(
            user=operator,
            action="event_created",
            content_object=event,
            object_repr=event.title,
            data={
                "calendar_id": str(calendar.pk),
                "start_at": event.start_at.isoformat(),
                "end_at": event.end_at.isoformat(),
                "is_all_day": event.is_all_day,
                "participant_count": len({user.pk for user in participants}),
                "person_count": len({person.pk for person in persons}),
                "attachment_count": len(files),
                "facility_ids": [str(pk) for pk in added_facilities],
            },
        )
    return event


def create_event_series(
    *,
    operator,
    periods,
    calendar,
    title,
    is_all_day=False,
    place="",
    memo="",
    deal=None,
    participants=(),
    persons=(),
    facility_ids=(),
) -> list:
    """繰り返しの予定をまとめて登録する（§7）。日時だけが違う予定に、同じ repeat_group を付ける。

    添付は付けない。施設は、全部の回で予約する。1件でも保存できなければ、全部を取り消す。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise。施設が空いていない回が
           あるときは facilities の ReservationConflictError）
    [入力] operator: User、periods: [(start_at, end_at), ...]（開始の順）、予定の項目、
           facility_ids: 予約する施設の ID
    [出力] list[Event]
    """
    periods = list(periods)
    if not 1 <= len(periods) <= REPEAT_LIMIT:
        raise ValidationError(f"繰り返しで作れるのは{REPEAT_LIMIT}件までです。")
    participants = list(participants)
    persons = list(persons)
    _check_create(
        operator,
        calendar=calendar,
        deal=deal,
        participants=participants,
        persons=persons,
        files=(),
    )

    group = uuid.uuid4()
    with transaction.atomic():
        events = [
            _save_new_event(
                operator,
                participants=participants,
                persons=persons,
                calendar=calendar,
                title=title,
                start_at=start_at,
                end_at=end_at,
                is_all_day=is_all_day,
                place=place,
                memo=memo,
                deal=deal,
                repeat_group=group,
            )
            for start_at, end_at in periods
        ]
        added_facilities = []
        facility_services = get_facility_services()
        if facility_services is not None and facility_ids:
            # 予定の行は、この transaction で作ったので、ほかからは見えない。施設をまとめて
            # ロックしてから、全部の回の空きを確かめる（§10.1）
            facility_services.lock_facilities(facility_ids)
            facility_services.check_series_create(
                operator,
                facility_ids,
                periods,
                is_all_day=is_all_day,
                event_ids=[event.pk for event in events],
            )
            for event in events:
                added_facilities, _ = facility_services.apply_event_reservations(
                    event, operator=operator, facility_ids=facility_ids, times_changed=False
                )
        ActionLog.record(
            user=operator,
            action="event_series_created",
            content_object=events[0],
            object_repr=title,
            data={
                "calendar_id": str(calendar.pk),
                "repeat_group": str(group),
                "count": len(events),
                "first_start_at": events[0].start_at.isoformat(),
                "last_start_at": events[-1].start_at.isoformat(),
                "participant_count": len({user.pk for user in participants}),
                "person_count": len({person.pk for person in persons}),
                "facility_ids": [str(pk) for pk in added_facilities],
            },
        )
    return events


def _sync_participants(event, participants) -> tuple[list[int], list[int]]:
    current = {row.user_id: row for row in event.event_users.all()}
    wanted = {user.pk: user for user in participants}
    added = [user for pk, user in wanted.items() if pk not in current]
    _validate_new_participants(added)
    removed_ids = [pk for pk in current if pk not in wanted]
    if removed_ids:
        event.event_users.filter(user_id__in=removed_ids).delete()
    for user in added:
        EventUser.objects.create(event=event, user=user)
    return [user.pk for user in added], removed_ids


def _sync_persons(event, persons, *, operator) -> tuple[list[str], list[str]]:
    """相手を差し替える。operator に名前を出せない相手の行は、触らない。"""
    current = {row.person_id: row.person for row in _group_event_person_rows(event)}
    wanted = {person.pk: person for person in persons}
    added = [person for pk, person in wanted.items() if pk not in current]
    _validate_new_persons(operator, added)
    removed_ids = [
        pk
        for pk, person in current.items()
        if pk not in wanted and can_view_person(operator, person)
    ]
    if removed_ids:
        event.event_persons.filter(person_id__in=removed_ids).delete()
    for person in added:
        EventPerson.objects.create(event=event, person=person)
    return [str(person.pk) for person in added], [str(pk) for pk in removed_ids]


def update_event(
    event_id,
    *,
    operator,
    calendar,
    title,
    start_at,
    end_at,
    is_all_day,
    place,
    memo,
    deal,
    participants,
    persons,
    facility_ids=None,
    ignore_reservation_ids=(),
) -> Event:
    """予定を変更する。

    operator に見えない案件と相手は、渡された値にかかわらず、そのまま残す。
    施設の予約は、予定の日時に合わせて動かす。operator が変更できない施設の予約を
    動かす・外すことになる変更と、空いていない日時への変更は、全体を取り消す（§5.3）。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    [入力] event_id: UUID、operator: User、予定の項目、participants、persons、
           facility_ids: 変更後に付ける施設の ID（None は今のまま）、
           ignore_reservation_ids: 重なりを見ない予約（まとめて変更が、先に調べた分）
    [出力] Event
    """
    participants = list(participants)
    persons = list(persons)
    if facility_ids is not None:
        facility_ids = list(facility_ids)
    with transaction.atomic():
        event = lock_event_for_write(event_id, facility_ids=facility_ids or ())
        _require(can_edit_event(operator, event), "この予定を編集する権限がありません。")

        old_calendar = event.calendar
        calendar_changed = calendar.pk != old_calendar.pk
        if calendar_changed:
            validate_event_calendar_move(operator, event, calendar)

        if event.deal_id is not None and not can_view_deal(operator, event.deal):
            deal = event.deal
        elif deal is not None and deal.pk != event.deal_id:
            validate_event_deal(operator, deal)

        new_values = {
            "title": title,
            "start_at": start_at,
            "end_at": end_at,
            "is_all_day": is_all_day,
            "place": place,
            "memo": memo,
        }
        changed_fields = [
            name for name, value in new_values.items() if getattr(event, name) != value
        ]
        if (deal.pk if deal else None) != event.deal_id:
            changed_fields.append("deal")
        times_changed = (event.start_at, event.end_at) != (start_at, end_at)
        for name, value in new_values.items():
            setattr(event, name, value)
        event.deal = deal
        event.calendar = calendar
        event.updated_by = operator
        event.full_clean()
        event.save()

        added_users, removed_users = _sync_participants(event, participants)
        added_persons, removed_persons = _sync_persons(event, persons, operator=operator)
        added_facilities, removed_facilities = [], []
        facility_services = get_facility_services()
        if facility_services is not None:
            added_facilities, removed_facilities = facility_services.apply_event_reservations(
                event,
                operator=operator,
                facility_ids=facility_ids,
                times_changed=times_changed,
                ignore_reservation_ids=ignore_reservation_ids,
            )
            # 件名を変えた保存だけ（ほかの項目の保存では、予約の件名を書き換えない）
            if "title" in changed_fields:
                facility_services.follow_event_title(event)
        if added_facilities or removed_facilities:
            changed_fields.append("facilities")

        if calendar_changed:
            ActionLog.record(
                user=operator,
                action="event_calendar_changed",
                content_object=event,
                object_repr=event.title,
                data={
                    "before": {"id": str(old_calendar.pk), "name": old_calendar.name},
                    "after": {"id": str(calendar.pk), "name": calendar.name},
                },
            )
        if changed_fields or added_users or removed_users or added_persons or removed_persons:
            ActionLog.record(
                user=operator,
                action="event_updated",
                content_object=event,
                object_repr=event.title,
                data={
                    "changed_fields": changed_fields,
                    "participants_added": added_users,
                    "participants_removed": removed_users,
                    "persons_added": added_persons,
                    "persons_removed": removed_persons,
                    "facilities_added": [str(pk) for pk in added_facilities],
                    "facilities_removed": [str(pk) for pk in removed_facilities],
                },
            )
    return event


def _calc_date_span(start_at, end_at) -> tuple[datetime.date, datetime.date]:
    """予定がかかる最初の日と最後の日（終了の瞬間は含まない）。"""
    first = timezone.localtime(start_at).date()
    last = timezone.localtime(end_at - datetime.timedelta(microseconds=1)).date()
    return first, max(first, last)


def move_event(event_id, *, operator, days: int, expected_updated_at) -> Event:
    """予定の日付を days 日ずらす（月・週の画面のドラッグ。§13.5）。

    変えるのは日付だけで、時刻・日数・参加者・相手・施設は変えない。保存は、編集画面と同じ
    update_event() を通す。

    [性質] 副作用あり（DB書き込み・ActionLog。EventConflictError / ValidationError を raise）
    [入力] event_id: UUID、operator: User、days: 動かす日数（±400 まで）、
           expected_updated_at: 画面が読み込んだときの更新日時（aware な datetime）
    [出力] Event
    """
    if not -MOVE_DAYS_LIMIT <= days <= MOVE_DAYS_LIMIT:
        raise ValidationError(f"一度に動かせるのは{MOVE_DAYS_LIMIT}日までです。")
    with transaction.atomic():
        event = lock_event_for_write(event_id)
        _require(can_edit_event(operator, event), "この予定を編集する権限がありません。")
        if event.updated_at != expected_updated_at:
            raise EventConflictError("他の人が先に変更しました。画面を更新してください。")
        if days == 0:
            return event

        before = _calc_date_span(event.start_at, event.end_at)
        try:
            delta = datetime.timedelta(days=days)
            start_at = timezone.localtime(event.start_at) + delta
            end_at = timezone.localtime(event.end_at) + delta
            after = _calc_date_span(start_at, end_at)
        except OverflowError as exc:
            raise ValidationError("その日には移せません。") from exc
        if after[0] < MOVE_MIN_DATE or after[1] > MOVE_MAX_DATE:
            raise ValidationError("その日には移せません。")

        event = update_event(
            event.pk,
            operator=operator,
            calendar=event.calendar,
            title=event.title,
            start_at=start_at,
            end_at=end_at,
            is_all_day=event.is_all_day,
            place=event.place,
            memo=event.memo,
            deal=event.deal,
            participants=[row.user for row in event.event_users.select_related("user")],
            persons=[row.person for row in _group_event_person_rows(event)],
        )
        ActionLog.record(
            user=operator,
            action="event_moved",
            content_object=event,
            object_repr=event.title,
            data={
                "before": {"start_date": before[0].isoformat(), "end_date": before[1].isoformat()},
                "after": {"start_date": after[0].isoformat(), "end_date": after[1].isoformat()},
                "days": days,
            },
        )
    return event


def find_series_events_from(event) -> list:
    """同じ繰り返しのうち、開始が event の**今の**開始以降の予定（event を含む）。§7。

    [性質] 準関数（DB読み取り）
    """
    if event.repeat_group is None:
        return [event]
    return list(
        Event.objects.filter(repeat_group=event.repeat_group, start_at__gte=event.start_at)
        .select_related("calendar")
        .order_by("start_at", "id")
    )


def delete_events_from(event_id, *, operator) -> list:
    """この予定を含む、これ以降の同じ繰り返しの予定をまとめて削除する（§7）。

    1件でも削除できない予定があれば、全部を止める。

    [性質] 副作用あり（DB削除・ファイル削除・ActionLog。PermissionDenied を raise）
    [入力] event_id: UUID, operator: User
    [出力] list[EventSnapshot]（削除した予定。開始の順）
    """
    with transaction.atomic():
        group = Event.objects.values_list("repeat_group", flat=True).get(pk=event_id)
        if group is None:
            raise ValidationError("繰り返しの予定ではありません。")
        # ロックの順番は、予定の ID の順（§10.1）
        rows = list(
            Event.objects.select_for_update(of=("self",))
            .select_related("calendar")
            .filter(repeat_group=group)
            .order_by("id")
        )
        base = next((row for row in rows if row.pk == event_id), None)
        if base is None:
            raise Event.DoesNotExist
        targets = sorted(
            (row for row in rows if row.start_at >= base.start_at),
            key=lambda row: (row.start_at, str(row.pk)),
        )
        _require(
            can_delete_events(operator, targets),
            "削除できない予定が含まれるため、まとめて削除できません。",
        )
        _lock_facilities_for_events(targets)
        facility_services = get_facility_services()
        if facility_services is not None:
            facility_services.check_event_delete(operator, targets)
        snapshots = [build_event_snapshot(event) for event in targets]
        ActionLog.record(
            user=operator,
            action="event_series_deleted_from",
            content_object=base,
            object_repr=base.title,
            data={
                "repeat_group": str(group),
                "count": len(targets),
                "first_start_at": targets[0].start_at.isoformat(),
                "last_start_at": targets[-1].start_at.isoformat(),
                "attachment_filenames": list(
                    Attachment.objects.filter(event__in=targets).values_list(
                        "original_filename", flat=True
                    )
                ),
            },
        )
        for event in targets:
            event.delete()
    return snapshots


def calc_form_dates(start_at, end_at, is_all_day) -> tuple[datetime.date, datetime.date]:
    """入力の画面に出る開始日と終了日（終日は、終了の前の日が終了日）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    first = timezone.localtime(start_at).date()
    end = timezone.localtime(end_at)
    if is_all_day:
        return first, end.date() - datetime.timedelta(days=1)
    return first, end.date()


def _clock(value) -> str:
    return timezone.localtime(value).strftime("%H:%M")


def _time_item(start_at, end_at, is_all_day) -> tuple:
    """「時刻・終日」の内容。日付は含めない。"""
    if is_all_day:
        return (True,)
    return (False, _clock(start_at), _clock(end_at))


def _text_item(value) -> str:
    return str(value or "").replace("\r\n", "\n").strip()


def _series_items(operator, event, facility_ids) -> dict:
    """予定の今の内容を、比べられる形にする。相手は、operator に名前を出せる分だけ。

    facility_ids は、この予定の予約の施設のうち、operator が変えられる分。
    """
    return {
        "title": event.title,
        "time": _time_item(event.start_at, event.end_at, event.is_all_day),
        "facilities": facility_ids,
        "place": event.place,
        "memo": _text_item(event.memo),
        "calendar": event.calendar_id,
        "participants": frozenset(event.event_users.values_list("user_id", flat=True)),
        "persons": frozenset(p.pk for p in get_visible_event_persons(operator, event)),
        "deal": event.deal_id,
    }


def _submitted_items(values) -> dict:
    return {
        "title": values["title"],
        "time": _time_item(values["start_at"], values["end_at"], values["is_all_day"]),
        "place": values["place"],
        "memo": _text_item(values["memo"]),
        "calendar": values["calendar"].pk,
        "participants": frozenset(user.pk for user in values["participants"]),
        "persons": frozenset(person.pk for person in values["persons"]),
        "deal": values["deal"].pk if values["deal"] else None,
    }


def _series_period(event, base, values, changed) -> tuple:
    """回の日付はそのままで、変えた時刻・終日を入れた (開始, 終了, 終日)。"""
    if "time" not in changed:
        return event.start_at, event.end_at, event.is_all_day

    def at(date, time=datetime.time(0, 0)):
        return timezone.make_aware(datetime.datetime.combine(date, time))

    if values["is_all_day"]:
        first, last = _calc_date_span(event.start_at, event.end_at)
        return at(first), at(last + datetime.timedelta(days=1)), True
    first, last = calc_form_dates(event.start_at, event.end_at, event.is_all_day)
    base_first, base_last = calc_form_dates(base.start_at, base.end_at, base.is_all_day)
    # 日数がこの回と違う回は、予定がかかっている日を使う（0時に終わる回が、1日延びないように）
    if last - first != base_last - base_first:
        first, last = _calc_date_span(event.start_at, event.end_at)
    start = at(first, timezone.localtime(values["start_at"]).time())
    end = at(last, timezone.localtime(values["end_at"]).time())
    if end <= start:
        raise ValidationError(
            f"{first.month}月{first.day}日の回は、この時刻にすると終了が開始より後にならないため、"
            "まとめて変更できません。"
        )
    return start, end, False


def plan_series_update(operator, event, *, values, expected_updated_at) -> SeriesPlan:
    """「これ以降の予定もまとめて変更」で、どの予定がどう変わるかを組み立てる（§7）。

    今回の編集で変えた項目だけを反映し、ほかの項目と日付は各回のままにする。
    1件でも変更できない予定があれば、全部を止める。

    [性質] 準関数（DB読み取り。PermissionDenied・ValidationError・
           SeriesDateChangedError・EventConflictError を raise）
    [入力] operator: User, event: 編集した予定（DB 上の今の値）,
           values: EventForm.event_values(), expected_updated_at: 画面を開いたときの更新日時
    [出力] SeriesPlan
    """
    if event.repeat_group is None:
        raise ValidationError("繰り返しの予定ではありません。")
    targets = find_series_events_from(event)
    _require(can_edit_events(operator, targets), SERIES_BLOCKED_MESSAGE)
    if expected_updated_at != event.updated_at:
        raise EventConflictError(SERIES_STALE_MESSAGE)
    if calc_form_dates(
        values["start_at"], values["end_at"], values["is_all_day"]
    ) != calc_form_dates(event.start_at, event.end_at, event.is_all_day):
        raise SeriesDateChangedError

    facility_services = get_facility_services()
    # 予定ごとの (operator が変えられる施設, 外せない施設)
    reserved = (
        facility_services.split_event_facility_ids(operator, targets)
        if facility_services is not None
        else {}
    )

    def facilities_of(target):
        return reserved.get(target.pk, (frozenset(), frozenset()))

    before = _series_items(operator, event, facilities_of(event)[0])
    after = _submitted_items(values)
    # 施設の欄がないときは比べない。外せない施設は、どの回もそのまま残す
    if values.get("facility_ids") is None:
        after["facilities"] = before["facilities"]
    else:
        after["facilities"] = frozenset(values["facility_ids"]) - facilities_of(event)[1]
    # 見られない案件の予定では、画面に案件の欄がない。案件は比べない
    if event.deal_id is not None and not can_view_deal(operator, event.deal):
        after["deal"] = before["deal"]
    changed = tuple(key for key in SERIES_ITEM_LABELS if before[key] != after[key])
    if not changed:
        raise ValidationError("まとめて反映する項目がありません。項目を変えてから保存してください。")

    calendar = values["calendar"]
    deal = values["deal"]
    if "deal" in changed:
        _require(
            all(t.deal_id is None or can_view_deal(operator, t.deal) for t in targets),
            SERIES_BLOCKED_MESSAGE,
        )
        if deal is not None and any(t.deal_id != deal.pk for t in targets):
            validate_event_deal(operator, deal)

    updates, periods, participant_ids, reservation_items = [], [], set(), []
    currents = []
    differing = dict.fromkeys(changed, 0)
    for target in targets:
        is_base = target.pk == event.pk
        current = (
            before if is_base else _series_items(operator, target, facilities_of(target)[0])
        )
        currents.append((target, current))
        if "calendar" in changed and target.calendar_id != calendar.pk:
            validate_event_calendar_move(operator, target, calendar)
        if is_base and "time" in changed:
            period = (values["start_at"], values["end_at"], values["is_all_day"])
        else:
            period = _series_period(target, event, values, changed)
        new = dict(current)
        new.update({key: after[key] for key in changed if key != "time"})
        new["time"] = _time_item(*period)

        users = [row.user for row in target.event_users.select_related("user")]
        persons = [row.person for row in _group_event_person_rows(target)]
        if "participants" in changed:
            _validate_new_participants(
                [u for u in values["participants"] if u.pk not in current["participants"]]
            )
            users = values["participants"]
        if "persons" in changed:
            _validate_new_persons(
                operator,
                [p for p in values["persons"] if p.pk not in {row.pk for row in persons}],
            )
            persons = values["persons"]

        periods.append(period)
        facility_ids = (
            new["facilities"] | facilities_of(target)[1] if "facilities" in changed else None
        )
        reservation_items.append((target, period, facility_ids))
        participant_ids.update(new["participants"])
        for key in changed:
            if current[key] != before[key] and current[key] != new[key]:
                differing[key] += 1
        if new == current:
            continue
        updates.append(
            (
                target,
                {
                    "calendar": calendar if "calendar" in changed else target.calendar,
                    "title": new["title"] if "title" in changed else target.title,
                    "start_at": period[0],
                    "end_at": period[1],
                    "is_all_day": period[2],
                    "place": values["place"] if "place" in changed else target.place,
                    "memo": values["memo"] if "memo" in changed else target.memo,
                    "deal": deal if "deal" in changed else target.deal,
                    "participants": users,
                    "persons": persons,
                    "facility_ids": facility_ids,
                },
            )
        )

    conflicts, reservation_changes = [], (0, 0, False)
    if facility_services is not None:
        conflicts, reservation_changes = facility_services.calc_series_reservation_plan(
            operator, reservation_items
        )

    marks = [f"{t.pk}:{t.updated_at.isoformat()}" for t in targets]
    token = hashlib.sha256("|".join(marks + list(changed)).encode()).hexdigest()
    return SeriesPlan(
        targets,
        changed,
        updates,
        periods,
        frozenset(participant_ids),
        differing,
        token,
        conflicts,
        reservation_changes,
        after,
        currents,
    )


def compute_series_calendar_diff(plan, target_calendar):
    """まとめてカレンダーを移すときに、見られなくなる回・見られるようになる回がある人。

    [性質] 準関数（DB読み取り）
    [入力] plan: SeriesPlan, target_calendar: Calendar
    [出力] permissions.access_diff.AccessDiffResult（変更する予定の全部を合わせた一覧）
    """
    lost, gained, cache = {}, {}, {}
    for target, values in plan.updates:
        key = (
            target.calendar_id,
            frozenset(target.event_users.values_list("user_id", flat=True)),
            frozenset(user.pk for user in values["participants"]),
        )
        if key not in cache:
            cache[key] = compute_event_calendar_diff(
                target,
                target_calendar=target_calendar,
                target_participants=values["participants"],
            )
        lost.update({row.user.pk: row for row in cache[key].lost_viewers})
        gained.update({row.user.pk: row for row in cache[key].gained_viewers})

    def ordered(rows):
        return tuple(sorted(rows.values(), key=lambda r: (r.display_name, r.username)))

    return AccessDiffResult("", target_calendar.name, ordered(lost), ordered(gained))


def update_events_from(
    event_id, *, operator, values, expected_updated_at, expected_token
) -> tuple[SeriesPlan, list]:
    """この予定を含む、これ以降の同じ繰り返しの予定をまとめて変更する（§7）。

    1件でも変更できなければ、全部を取り消す。予定ごとの記録は update_event が残す。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied・ValidationError・
           SeriesDateChangedError・EventConflictError を raise）
    [入力] event_id: UUID, operator: User, values: EventForm.event_values(),
           expected_updated_at: 画面を開いたときの更新日時, expected_token: 確認した SeriesPlan.token
    [出力] (SeriesPlan, 変更後の EventSnapshot の一覧（開始の順。対象の全部）)
    """
    with transaction.atomic():
        group = Event.objects.values_list("repeat_group", flat=True).get(pk=event_id)
        if group is None:
            raise ValidationError("繰り返しの予定ではありません。")
        # ロックの順番は、予定の ID の順（§10.1）
        rows = list(
            Event.objects.select_for_update(of=("self",))
            .select_related("calendar")
            .filter(repeat_group=group)
            .order_by("id")
        )
        base = next((row for row in rows if row.pk == event_id), None)
        if base is None:
            raise Event.DoesNotExist
        _lock_facilities_for_events(rows, values.get("facility_ids") or ())
        plan = plan_series_update(
            operator, base, values=values, expected_updated_at=expected_updated_at
        )
        if plan.token != expected_token:
            raise EventConflictError(
                "確認のあとで予定が変わりました。もう一度保存して、内容を確かめてください。"
            )
        facility_services = get_facility_services()
        ignored = []
        if facility_services is not None:
            if plan.conflicts:
                raise facility_services.ReservationConflictError(plan.conflicts)
            # 変更後の内容どうしの重なりは、確かめ済み。今の日時の予約とは比べない
            ignored = [r.pk for r in facility_services.get_event_reservations(plan.targets)]
        for target, target_values in plan.updates:
            update_event(
                target.pk,
                operator=operator,
                ignore_reservation_ids=ignored,
                **target_values,
            )
        ActionLog.record(
            user=operator,
            action="event_series_updated",
            content_object=base,
            object_repr=base.title,
            data={
                "repeat_group": str(group),
                "count": len(plan.targets),
                "updated_count": len(plan.updates),
                "changed_items": list(plan.changed),
                "first_start_at": plan.periods[0][0].isoformat(),
                "last_start_at": plan.periods[-1][0].isoformat(),
            },
        )
        saved = {
            event.pk: event
            for event in Event.objects.select_related("calendar").filter(
                pk__in=[t.pk for t in plan.targets]
            )
        }
        snapshots = [build_event_snapshot(saved[t.pk]) for t in plan.targets]
    return plan, snapshots


def delete_event(event_id, *, operator) -> EventSnapshot:
    """予定を削除する（参加者・相手・添付も一緒に消える）。

    [性質] 副作用あり（DB削除・ファイル削除・ActionLog）
    [入力] event_id: UUID, operator: User
    [出力] EventSnapshot（削除した予定の内容。通知に使う）
    """
    with transaction.atomic():
        event = lock_event_for_write(event_id)
        _require(can_delete_event(operator, event), "この予定を削除する権限がありません。")
        facility_services = get_facility_services()
        if facility_services is not None:
            facility_services.check_event_delete(operator, [event])
        ActionLog.record(
            user=operator,
            action="event_deleted",
            content_object=event,
            object_repr=event.title,
            data={
                "title": event.title,
                "calendar_id": str(event.calendar_id),
                "start_at": event.start_at.isoformat(),
                "end_at": event.end_at.isoformat(),
                "participant_count": event.event_users.count(),
                "person_count": len(_group_event_person_rows(event)),
                "attachment_filenames": list(
                    event.attachments.values_list("original_filename", flat=True)
                ),
            },
        )
        snapshot = build_event_snapshot(event)
        event.delete()
    return snapshot


def get_event_owner_candidates(event):
    """担当者にできるユーザー（有効で、カレンダーの編集者以上）を返す（§5.7）。

    [性質] 準関数（DB読み取り）
    [入力] event: Event
    [出力] QuerySet[User]
    """
    editor_ids = AccessListUserRole.objects.filter(
        access_list_id=event.calendar.access_list_id,
        role__in=[AclRole.EDITOR, AclRole.ADMIN],
    ).values("user_id")
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(Q(is_superuser=True) | Q(pk__in=editor_ids))
        .exclude(pk=event.owner_id)
        .select_related("department")
        .order_by("username")
    )


def change_event_owner(event_id, *, operator, new_owner) -> Event:
    """予定の担当者を変える（§5.7）。

    [性質] 副作用あり（DB書き込み・ActionLog）
    [入力] event_id: UUID, operator: User, new_owner: User
    [出力] Event
    """
    with transaction.atomic():
        event = lock_event_for_write(event_id)
        _require(can_view_event(operator, event), "この予定を見る権限がありません。")
        _require(
            can_change_event_owner(operator, event),
            "担当者を変える権限がありません。",
        )
        if new_owner is None or not new_owner.is_active:
            raise ValidationError("有効なユーザーを選んでください。")
        if not AccessListService.is_user_access_list_editor_or_admin(
            event.calendar.access_list_id, new_owner
        ):
            raise ValidationError("担当者にできるのは、このカレンダーの編集者以上の人です。")
        if new_owner.pk == event.owner_id:
            raise ValidationError("現在の担当者と同じです。")
        old_owner = event.owner
        event.owner = new_owner
        event.updated_by = operator
        event.save(update_fields=["owner", "updated_by", "updated_at"])
        facility_services = get_facility_services()
        if facility_services is not None:
            facility_services.follow_event_owner(event)
        ActionLog.record(
            user=operator,
            action="owner_changed",
            content_object=event,
            object_repr=event.title,
            data={
                "before": {"id": old_owner.pk, "name": str(old_owner)},
                "after": {"id": new_owner.pk, "name": str(new_owner)},
            },
        )
    return event


def get_event_duplicate_initial(user, source) -> dict:
    """複製の登録画面に入れる値を返す（§6.1）。

    参加者・相手・案件・場所・メモは引き継ぐ。添付と repeat_group は引き継がない。
    名前を出せない相手、有効でない参加者・相手、アーカイブ済みや見られない案件は入れない。

    [性質] 準関数（DB読み取り）
    [入力] user, source: Event
    [出力] dict（予定の項目。persons は list[Person]、participants は list[User]）
    """
    deal = source.deal
    if deal is not None and (deal.is_archived or not can_view_deal(user, deal)):
        deal = None
    visible_ids = set(
        Person.objects.visible_for(user)
        .filter(status=Person.Status.ACTIVE)
        .filter(event_persons__event=source)
        .values_list("pk", flat=True)
    )
    calendar = source.calendar
    if not _calendar_in_editable(user, calendar):
        calendar = None
    return {
        "calendar": calendar,
        "title": source.title,
        "start_at": source.start_at,
        "end_at": source.end_at,
        "is_all_day": source.is_all_day,
        "place": source.place,
        "memo": source.memo,
        "deal": deal,
        "participants": [
            row.user for row in source.event_users.select_related("user") if row.user.is_active
        ],
        "persons": [
            row.person
            for row in _group_event_person_rows(source)
            if row.person_id in visible_ids
        ],
    }
