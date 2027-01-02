"""予定の詳細の「参加者」「関係者（社外）」の小窓の保存。

小窓の中身（追加・解除）を、今の参加者と相手に当てはめて、予定の変更（services.update_event）で保存する。
権限・確認・操作の記録は、予定の変更画面と同じ。変えるのは、その予定だけ（繰り返しのほかの回は変えない）。
"""

from typing import NamedTuple

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from common.person_picker import find_visible_person, removed_person_ids
from common.picker_base import MemberChanges, check_unchanged
from common.user_picker import find_eligible_user
from contacts.services.permissions import can_view_person
from schedules import services

# 参加者にできるのは、有効なユーザー（予定の入力欄と同じ。ロールのない人も含む）
PARTICIPANT_CONDITION = Q(is_active=True)


class MemberSaveResult(NamedTuple):
    """保存の結果。before・after は、通知に使う予定の写し（変えていなければ同じもの）。"""

    target: object
    before: object
    after: object


def get_event_person_rows(user, event) -> list:
    """
    小窓に出す相手の行（user が名前を見てよい分）。

    [性質] 準関数（DB読み取り）
    """
    rows = event.event_persons.select_related(
        "person__primary_contact__company", "person__person_list"
    ).order_by("created_at", "id")
    return [row for row in rows if can_view_person(user, row.person)]


def apply_participant_changes(current: list, rows: dict, changes: MemberChanges) -> list:
    """
    参加者の追加・解除を当てはめた、新しい参加者の一覧。

    [性質] 準関数（DB読み取り。ValidationError・MemberConflict を raise）
    [入力] current: 今の参加者（User）、rows: {行の id: 参加者の行（user_id を持つ）}、changes
    """
    check_unchanged(rows, changes.removed, lambda row: {})
    removed = {rows[line.line_id].user_id for line in changes.removed}
    participants = [user for user in current if user.pk not in removed]
    present = {user.pk for user in participants}
    for candidate_id, _ in changes.added:
        user = find_eligible_user(candidate_id, PARTICIPANT_CONDITION)
        if user is None:
            raise ValidationError("無効なユーザーは参加者に追加できません。")
        if user.pk not in present:
            present.add(user.pk)
            participants.append(user)
    return participants


def apply_related_person_changes(operator, current: list, rows: dict, changes: MemberChanges) -> list:
    """
    相手（社外）の追加・解除を当てはめた、新しい相手の一覧。

    operator に名前を出せない相手は rows にないので、そのまま残る。

    [性質] 準関数（DB読み取り。ValidationError・MemberConflict を raise）
    [入力] current: 今の相手（Person）、rows: {行の id: 相手の行（person_id を持つ）}、changes
    """
    check_unchanged(rows, changes.removed, lambda row: {})
    removed = removed_person_ids(rows, changes)
    persons = [person for person in current if person.pk not in removed]
    present = {person.pk for person in persons}
    for candidate_id, _ in changes.added:
        person = find_visible_person(operator, candidate_id)
        if person is None:
            raise ValidationError("関係者に追加できないパーソンが含まれています。")
        if person.pk not in present:
            present.add(person.pk)
            persons.append(person)
    return persons


def _save_event_members(event, operator, before, *, participants, persons) -> MemberSaveResult:
    updated = services.update_event(
        event.pk,
        operator=operator,
        calendar=event.calendar,
        title=event.title,
        start_at=event.start_at,
        end_at=event.end_at,
        is_all_day=event.is_all_day,
        place=event.place,
        memo=event.memo,
        deal=event.deal,
        participants=participants,
        persons=persons,
    )
    return MemberSaveResult(updated, before, services.build_event_snapshot(updated))


def save_event_participants(event_id, *, operator, changes: MemberChanges) -> MemberSaveResult:
    """
    予定の参加者の追加・解除を保存する。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied・ValidationError を raise）
    """
    with transaction.atomic():
        event = services.lock_event_for_write(event_id)
        before = services.build_event_snapshot(event)
        rows = {str(row.pk): row for row in event.event_users.select_related("user")}
        current = [row.user for row in rows.values()]
        participants = apply_participant_changes(current, rows, changes)
        if {user.pk for user in participants} == {user.pk for user in current}:
            return MemberSaveResult(event, before, before)
        return _save_event_members(
            event,
            operator,
            before,
            participants=participants,
            persons=[row.person for row in event.event_persons.select_related("person")],
        )


def save_event_persons(event_id, *, operator, changes: MemberChanges) -> MemberSaveResult:
    """
    予定の相手（社外）の追加・解除を保存する。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied・ValidationError を raise）
    """
    with transaction.atomic():
        event = services.lock_event_for_write(event_id)
        before = services.build_event_snapshot(event)
        rows = {str(row.pk): row for row in get_event_person_rows(operator, event)}
        current = [row.person for row in event.event_persons.select_related("person")]
        persons = apply_related_person_changes(operator, current, rows, changes)
        if {person.pk for person in persons} == {person.pk for person in current}:
            return MemberSaveResult(event, before, before)
        return _save_event_members(
            event,
            operator,
            before,
            participants=[row.user for row in event.event_users.select_related("user")],
            persons=persons,
        )
