"""タスクの詳細の「参加者」「関係者（社外）」の小窓の保存。

小窓の中身（追加・解除）を、今の参加者と相手に当てはめて、タスクの変更（services.update_task）で保存する。
権限・確認・操作の記録は、タスクの変更画面と同じ。追加・解除の当てはめは、予定の小窓と同じ。
"""

from django.db import transaction

from contacts.services.permissions import can_view_person
from common.picker_base import MemberChanges
from schedules.member_services import (
    PARTICIPANT_CONDITION,
    MemberSaveResult,
    apply_participant_changes,
    apply_related_person_changes,
)
from tasks import services


def get_task_person_rows(user, task) -> list:
    """
    小窓に出す相手の行（user が名前を見てよい分）。

    [性質] 準関数（DB読み取り）
    """
    rows = task.task_persons.select_related(
        "person__primary_contact__company", "person__person_list"
    ).order_by("created_at", "id")
    return [row for row in rows if can_view_person(user, row.person)]


def _save_task_members(task, operator, before, *, participants, persons) -> MemberSaveResult:
    updated = services.update_task(
        task.pk,
        operator=operator,
        title=task.title,
        memo=task.memo,
        due_date=task.due_date,
        is_sequential=task.is_sequential,
        participants=participants,
        persons=persons,
    )
    return MemberSaveResult(updated, before, services.build_task_snapshot(updated))


def save_task_participants(task_id, *, operator, changes: MemberChanges) -> MemberSaveResult:
    """
    タスクの参加者の追加・解除を保存する。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied・ValidationError を raise）
    """
    with transaction.atomic():
        _, task = services.lock_task_for_write(task_id)
        before = services.build_task_snapshot(task)
        rows = {str(row.pk): row for row in task.task_users.select_related("user")}
        current = [row.user for row in rows.values()]
        participants = apply_participant_changes(current, rows, changes)
        if {user.pk for user in participants} == {user.pk for user in current}:
            return MemberSaveResult(task, before, before)
        return _save_task_members(
            task,
            operator,
            before,
            participants=participants,
            persons=[row.person for row in task.task_persons.select_related("person")],
        )


def save_task_persons(task_id, *, operator, changes: MemberChanges) -> MemberSaveResult:
    """
    タスクの相手（社外）の追加・解除を保存する。

    [性質] 副作用あり（DB書き込み・ActionLog。PermissionDenied・ValidationError を raise）
    """
    with transaction.atomic():
        _, task = services.lock_task_for_write(task_id)
        before = services.build_task_snapshot(task)
        rows = {str(row.pk): row for row in get_task_person_rows(operator, task)}
        current = [row.person for row in task.task_persons.select_related("person")]
        persons = apply_related_person_changes(operator, current, rows, changes)
        if {person.pk for person in persons} == {person.pk for person in current}:
            return MemberSaveResult(task, before, before)
        return _save_task_members(
            task,
            operator,
            before,
            participants=[row.user for row in task.task_users.select_related("user")],
            persons=persons,
        )
