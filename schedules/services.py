"""予定の登録・変更・削除・担当者の変更（スケジュール・タスク仕様書 §5・§6・§15）。

更新・削除は、必ず lock_event_for_write() で行をロックしてから行う。
ロックの順番は「予定 → 施設」（§10.1）。
"""

import datetime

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
    compute_access_diff,
    make_diff_viewer_row,
    viewer_map_for_access_list,
)
from permissions.models import AccessListUserRole, AclRole
from permissions.services import AccessListService
from persons.models import Person
from schedules.models import Event, EventPerson, EventUser
from schedules.permissions import (
    can_change_event_owner,
    can_delete_event,
    can_edit_event,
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


def _require(condition, message):
    if not condition:
        raise PermissionDenied(message)


def lock_event_for_write(event_id) -> Event:
    """更新・削除の対象の予定をロックして返す。transaction の中で呼ぶ。

    ロックの順番は「予定の行 → 施設の行（ID 順）」（§10.1）。施設の予約を足す段階では、
    _lock_facilities_for_event() にロックを書く。

    [性質] 副作用あり（行ロック）
    [入力] event_id: UUID
    [出力] Event（calendar を読み込み済み）
    """
    event = (
        Event.objects.select_for_update(of=("self",))
        .select_related("calendar")
        .get(pk=event_id)
    )
    _lock_facilities_for_event(event)
    return event


def _lock_facilities_for_event(event) -> None:
    """[性質] 副作用あり（行ロック）。予約のモデルが無い段階では、ロックする行がない。"""
    return None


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
        raise ValidationError({"persons": "相手に追加できないパーソンが含まれています。"})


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
) -> Event:
    """予定を登録する。担当者と作成者は operator。

    [性質] 副作用あり（DB書き込み・ファイル保存・ActionLog）
    [入力] operator: User、予定の項目、participants: 社内ユーザー、persons: 社外のパーソン、
           files: 添付するアップロードファイル
    [出力] Event
    """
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
    participants = list(participants)
    persons = list(persons)
    validate_event_deal(operator, deal)
    _validate_new_participants(participants)
    _validate_new_persons(operator, persons)

    with transaction.atomic():
        event = Event(
            calendar=calendar,
            title=title,
            start_at=start_at,
            end_at=end_at,
            is_all_day=is_all_day,
            place=place,
            memo=memo,
            deal=deal,
            owner=operator,
            created_by=operator,
            updated_by=operator,
        )
        event.full_clean()
        event.save()
        for user in {user.pk: user for user in participants}.values():
            EventUser.objects.create(event=event, user=user)
        for person in {person.pk: person for person in persons}.values():
            EventPerson.objects.create(event=event, person=person)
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
            },
        )
    return event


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
) -> Event:
    """予定を変更する。

    operator に見えない案件と相手は、渡された値にかかわらず、そのまま残す。

    [性質] 副作用あり（DB書き込み・ActionLog）
    [入力] event_id: UUID、operator: User、予定の項目、participants、persons
    [出力] Event
    """
    participants = list(participants)
    persons = list(persons)
    with transaction.atomic():
        event = lock_event_for_write(event_id)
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
        for name, value in new_values.items():
            setattr(event, name, value)
        event.deal = deal
        event.calendar = calendar
        event.updated_by = operator
        event.full_clean()
        event.save()

        added_users, removed_users = _sync_participants(event, participants)
        added_persons, removed_persons = _sync_persons(event, persons, operator=operator)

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


def delete_event(event_id, *, operator) -> None:
    """予定を削除する（参加者・相手・添付も一緒に消える）。

    [性質] 副作用あり（DB削除・ファイル削除・ActionLog）
    [入力] event_id: UUID, operator: User
    [出力] None
    """
    with transaction.atomic():
        event = lock_event_for_write(event_id)
        _require(can_delete_event(operator, event), "この予定を削除する権限がありません。")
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
        event.delete()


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
