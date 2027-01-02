"""タスクの登録・変更・削除・完了・並べ替え・付け替え（仕様書 §5.2・§11・§15）。

木の形と完了状態を変える操作は、必ず lock_task_for_write() でルートの行をロックしてから、
木を読み直して判定する（§11.1・§11.2）。
"""

import datetime
import uuid
from typing import NamedTuple

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from actionlogs.models import ActionLog
from attachments.models import Attachment
from contacts.services.permissions import can_view_person
from deals.permissions import can_view_deal, visible_deals_for
from permissions.models import AccessListUserRole, AclRole
from permissions.services import AccessListService
from persons.models import Person
from tasks.models import Task, TaskPerson, TaskUser
from tasks.permissions import (
    can_change_task_owner,
    can_complete_task,
    can_delete_task,
    can_edit_task,
    can_view_task,
    editable_task_list_ids,
)
from tasks.tree import TaskTree

# update_task で「案件は変えない」を表す値（None は「案件を外す」）
KEEP_DEAL = object()


class TaskSnapshot(NamedTuple):
    """通知メールに使う、ある時点のタスクの内容（削除のあとも読める）。"""

    pk: object
    title: str
    memo: str
    due_date: datetime.date | None
    is_sequential: bool
    parent_id: object
    parent_title: str
    participant_ids: frozenset
    person_ids: frozenset
    deal_id: object = None


def build_task_snapshot(task) -> TaskSnapshot:
    """タスクの今の内容を、通知用に写し取る。

    [性質] 準関数（DB読み取り）
    """
    parent_title = ""
    if task.parent_id is not None:
        parent_title = (
            Task.objects.filter(pk=task.parent_id).values_list("title", flat=True).first() or ""
        )
    return TaskSnapshot(
        pk=task.pk,
        title=task.title,
        memo=task.memo,
        due_date=task.due_date,
        is_sequential=task.is_sequential,
        parent_id=task.parent_id,
        parent_title=parent_title,
        participant_ids=frozenset(
            TaskUser.objects.filter(task_id=task.pk).values_list("user_id", flat=True)
        ),
        person_ids=frozenset(
            TaskPerson.objects.filter(task_id=task.pk).values_list("person_id", flat=True)
        ),
        deal_id=task.deal_id,
    )


def _require(condition, message):
    if not condition:
        raise PermissionDenied(message)


def load_tree(root_id) -> TaskTree:
    """1本の木を読み込む（担当者・完了者つき）。

    [性質] 準関数（DB読み取り）
    """
    return TaskTree(
        Task.objects.filter(root_id=root_id).select_related(
            "task_list", "owner", "completed_by"
        )
    )


def lock_task_for_write(task_id) -> tuple[TaskTree, Task]:
    """タスクのある木の、ルートの行をロックしてから、木を読み直す。transaction の中で呼ぶ。

    [性質] 副作用あり（行ロック。Task.DoesNotExist を raise）
    [入力] task_id: UUID
    [出力] (TaskTree, Task)
    """
    root_id = Task.objects.values_list("root_id", flat=True).get(pk=task_id)
    Task.objects.select_for_update(of=("self",)).get(pk=root_id)
    tree = load_tree(root_id)
    task = tree.by_id.get(task_id)
    if task is None:
        raise Task.DoesNotExist
    return tree, task


def _group_task_person_rows(task) -> list[TaskPerson]:
    """マージで同じ人が 2 行並んでいても 1 人にまとめる（§14.3）。"""
    rows = task.task_persons.select_related(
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


def get_visible_task_persons(user, task) -> list:
    """タスクの相手のうち、user が名前を見てよいパーソンを返す。

    [性質] 準関数（DB読み取り）
    """
    return [
        row.person for row in _group_task_person_rows(task) if can_view_person(user, row.person)
    ]


def validate_task_deal(operator, deal) -> None:
    """タスクに新しく付ける案件は、見られて、アーカイブされていないものだけ（§12.1）。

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


def _create_attachments(task, files, *, operator, memo):
    for upload in files:
        attachment = Attachment(
            task=task,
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
                "target_type": "task",
                "target_id": str(task.pk),
            },
        )


def _check_editable_list(operator, task_list):
    _require(
        task_list is not None
        and editable_task_list_ids(operator).filter(pk=task_list.pk).exists(),
        "このタスクリストを使う権限がありません。",
    )


def create_task(
    *,
    operator,
    title,
    task_list=None,
    parent_id=None,
    memo="",
    due_date=None,
    is_sequential=False,
    participants=(),
    persons=(),
    deal=None,
    files=(),
    attachment_memo="",
) -> Task:
    """タスクを登録する。parent_id があれば子、なければ task_list の最上位のタスク。

    最上位は登録した人が担当者になり、root を自分自身にして 1 回の INSERT で保存する。

    [性質] 副作用あり（DB書き込み・ファイル保存・ActionLog。ValidationError を raise）
    [出力] Task
    """
    participants = list({user.pk: user for user in participants}.values())
    persons = list({person.pk: person for person in persons}.values())
    files = list(files)
    with transaction.atomic():
        _require(operator.has_perm("tasks.view_task"), "タスクを登録する権限がありません。")
        new_id = uuid.uuid4()
        values = {
            "id": new_id,
            "title": title,
            "memo": memo,
            "due_date": due_date,
            "is_sequential": is_sequential,
            "deal": deal,
            "created_by": operator,
            "updated_by": operator,
        }
        if parent_id is None:
            _require(operator.has_perm("tasks.add_task"), "タスクを登録する権限がありません。")
            _check_editable_list(operator, task_list)
            task = Task(root_id=new_id, task_list=task_list, owner=operator, **values)
            task.full_clean(exclude=["root"])
        else:
            tree, parent = lock_task_for_write(parent_id)
            _require(can_edit_task(operator, parent), "このタスクに子を足す権限がありません。")
            reason = tree.add_child_block(parent)
            if reason:
                raise ValidationError(reason)
            siblings = tree.children(parent)
            task = Task(
                root_id=parent.root_id,
                parent=parent,
                sort_order=max((s.sort_order for s in siblings), default=0) + 1,
                **values,
            )
            task.full_clean()
        validate_task_deal(operator, deal)
        _validate_new_participants(participants)
        _validate_new_persons(operator, persons)
        if files:
            _require(
                operator.has_perm("attachments.add_attachment"),
                "添付ファイルを追加する権限がありません。",
            )
        task.save(force_insert=True)
        for user in participants:
            TaskUser.objects.create(task=task, user=user)
        for person in persons:
            TaskPerson.objects.create(task=task, person=person)
        ActionLog.record(
            user=operator,
            action="task_created",
            content_object=task,
            object_repr=task.title,
            data={
                "root_id": str(task.root_id),
                "parent_id": str(task.parent_id) if task.parent_id else None,
                "task_list_id": str(task.task_list_id) if task.task_list_id else None,
                "due_date": task.due_date.isoformat() if task.due_date else None,
                "participant_count": len(participants),
                "person_count": len(persons),
            },
        )
        _create_attachments(task, files, operator=operator, memo=attachment_memo)
    return task


def _sync_participants(task, participants) -> tuple[list[int], list[int]]:
    current = {row.user_id for row in task.task_users.all()}
    wanted = {user.pk: user for user in participants}
    added = [user for pk, user in wanted.items() if pk not in current]
    _validate_new_participants(added)
    removed_ids = [pk for pk in current if pk not in wanted]
    if removed_ids:
        task.task_users.filter(user_id__in=removed_ids).delete()
    for user in added:
        TaskUser.objects.create(task=task, user=user)
    return [user.pk for user in added], removed_ids


def _sync_persons(task, persons, *, operator) -> tuple[list[str], list[str]]:
    """相手を差し替える。operator に名前を出せない相手の行は、触らない。"""
    current = {row.person_id: row.person for row in _group_task_person_rows(task)}
    wanted = {person.pk: person for person in persons}
    added = [person for pk, person in wanted.items() if pk not in current]
    _validate_new_persons(operator, added)
    removed_ids = [
        pk
        for pk, person in current.items()
        if pk not in wanted and can_view_person(operator, person)
    ]
    if removed_ids:
        task.task_persons.filter(person_id__in=removed_ids).delete()
    for person in added:
        TaskPerson.objects.create(task=task, person=person)
    return [str(person.pk) for person in added], [str(pk) for pk in removed_ids]


def update_task(
    task_id,
    *,
    operator,
    title,
    memo,
    due_date,
    is_sequential,
    participants,
    persons,
    parent_id=None,
    deal=KEEP_DEAL,
    files=(),
    attachment_memo="",
) -> Task:
    """タスクを変更する。parent_id を渡すと、同じ木の中で親を付け替える（子孫ごと動く）。

    operator に見えない相手と案件は、渡された値にかかわらず、そのまま残す。
    files は添付に足す（今の添付は、そのまま）。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    [出力] Task
    """
    participants = list(participants)
    persons = list(persons)
    files = list(files)
    with transaction.atomic():
        tree, task = lock_task_for_write(task_id)
        _require(can_edit_task(operator, task), "このタスクを編集する権限がありません。")
        if files:
            _require(
                operator.has_perm("attachments.add_attachment"),
                "添付ファイルを追加する権限がありません。",
            )

        new_values = {
            "title": title,
            "memo": memo,
            "due_date": due_date,
            "is_sequential": is_sequential,
        }
        changed_fields = [
            name for name, value in new_values.items() if getattr(task, name) != value
        ]
        if is_sequential and not task.is_sequential:
            reason = tree.sequential_block(task)
            if reason:
                raise ValidationError({"is_sequential": reason})
        for name, value in new_values.items():
            setattr(task, name, value)

        if deal is not KEEP_DEAL and (deal.pk if deal else None) != task.deal_id:
            # 今の案件が見えない人の保存では、案件を変えない
            if task.deal_id is None or can_view_deal(operator, task.deal):
                validate_task_deal(operator, deal)
                task.deal = deal
                changed_fields.append("deal")

        old_parent_id = task.parent_id
        if parent_id is not None and parent_id != task.parent_id:
            if task.parent_id is None:
                raise ValidationError({"parent": "最上位のタスクには、親を付けられません。"})
            new_parent = tree.by_id.get(parent_id)
            if new_parent is None:
                raise ValidationError({"parent": "別の木のタスクは、親にできません。"})
            reason = tree.parent_block(task, new_parent)
            if reason:
                raise ValidationError({"parent": reason})
            siblings = tree.children(new_parent)
            task.sort_order = max((s.sort_order for s in siblings), default=0) + 1
            task.parent = new_parent
            changed_fields.append("parent")

        task.updated_by = operator
        task.full_clean()
        task.save()
        added_users, removed_users = _sync_participants(task, participants)
        added_persons, removed_persons = _sync_persons(task, persons, operator=operator)
        _create_attachments(task, files, operator=operator, memo=attachment_memo)

        if changed_fields or added_users or removed_users or added_persons or removed_persons:
            data = {
                "changed_fields": changed_fields,
                "participants_added": added_users,
                "participants_removed": removed_users,
                "persons_added": added_persons,
                "persons_removed": removed_persons,
            }
            if "parent" in changed_fields:
                data["parent"] = {"before": str(old_parent_id), "after": str(task.parent_id)}
            ActionLog.record(
                user=operator,
                action="task_updated",
                content_object=task,
                object_repr=task.title,
                data=data,
            )
    return task


def delete_task(task_id, *, operator) -> tuple[TaskSnapshot, int]:
    """タスクを削除する（子孫・参加者・相手・添付も一緒に消える）。

    [性質] 副作用あり（DB削除・ファイル削除・ActionLog）
    [出力] (削除したタスクの内容, 一緒に消えた子孫の件数)
    """
    with transaction.atomic():
        tree, task = lock_task_for_write(task_id)
        _require(can_delete_task(operator, task), "このタスクを削除する権限がありません。")
        descendants = tree.descendants(task)
        snapshot = build_task_snapshot(task)
        ActionLog.record(
            user=operator,
            action="task_deleted",
            content_object=task,
            object_repr=task.title,
            data={
                "title": task.title,
                "root_id": str(task.root_id),
                "task_list_id": str(tree.root.task_list_id),
                "descendant_count": len(descendants),
                "participant_count": len(snapshot.participant_ids),
                "person_count": len(_group_task_person_rows(task)),
                "attachment_filenames": list(
                    Attachment.objects.filter(
                        task_id__in=[task.pk] + [node.pk for node in descendants]
                    ).values_list("original_filename", flat=True)
                ),
            },
        )
        # 参照し合う行（root・parent）をまとめて消すので、QuerySet で消す
        Task.objects.filter(pk=task.pk).delete()
    return snapshot, len(descendants)


def _record_completion(operator, task, action):
    ActionLog.record(
        user=operator,
        action=action,
        content_object=task,
        object_repr=task.title,
        data={"root_id": str(task.root_id)},
    )


def complete_task(task_id, *, operator) -> bool:
    """タスクを完了にする。すでに完了なら何もしない（先に押した人の記録を残す）。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    [出力] bool（この操作で完了にしたら True）
    """
    with transaction.atomic():
        tree, task = lock_task_for_write(task_id)
        _require(can_complete_task(operator, task), "このタスクを完了にする権限がありません。")
        if task.is_completed:
            return False
        reason = tree.complete_block(task)
        if reason:
            raise ValidationError(reason)
        task.completed_at = timezone.now()
        task.completed_by = operator
        task.updated_by = operator
        task.save(update_fields=["completed_at", "completed_by", "updated_by", "updated_at"])
        _record_completion(operator, task, "task_completed")
    return True


def reopen_task(task_id, *, operator) -> bool:
    """完了を取り消す（完了者・日時を消す）。未完なら何もしない。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    [出力] bool（この操作で取り消したら True）
    """
    with transaction.atomic():
        tree, task = lock_task_for_write(task_id)
        _require(can_complete_task(operator, task), "このタスクの完了を取り消す権限がありません。")
        if not task.is_completed:
            return False
        reason = tree.reopen_block(task)
        if reason:
            raise ValidationError(reason)
        task.completed_at = None
        task.completed_by = None
        task.updated_by = operator
        task.save(update_fields=["completed_at", "completed_by", "updated_by", "updated_at"])
        _record_completion(operator, task, "task_reopened")
    return True


def reorder_task(task_id, *, operator, direction: str) -> bool:
    """同じ親の子の中で、1つ上か下へ動かす（§11.3）。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    [入力] task_id: 動かす子, operator, direction: "up" | "down"
    [出力] bool（端にいて動かなければ False）
    """
    if direction not in ("up", "down"):
        raise ValidationError("並べ替えの向きが正しくありません。")
    with transaction.atomic():
        tree, task = lock_task_for_write(task_id)
        _require(can_edit_task(operator, task), "このタスクを並べ替える権限がありません。")
        parent = tree.parent(task)
        if parent is None:
            return False
        reason = tree.reorder_block(parent)
        if reason:
            raise ValidationError(reason)
        siblings = list(tree.children(parent))
        index = siblings.index(task)
        other = index - 1 if direction == "up" else index + 1
        if not 0 <= other < len(siblings):
            return False
        orders = sorted(s.sort_order for s in siblings)
        if len(set(orders)) != len(orders):
            orders = list(range(1, len(siblings) + 1))
        siblings[index], siblings[other] = siblings[other], siblings[index]
        for sibling, order in zip(siblings, orders):
            if sibling.sort_order != order:
                Task.objects.filter(pk=sibling.pk).update(sort_order=order)
        ActionLog.record(
            user=operator,
            action="task_updated",
            content_object=task,
            object_repr=task.title,
            data={"changed_fields": ["sort_order"], "direction": direction},
        )
    return True


def validate_task_list_move(operator, task, target_list) -> None:
    """最上位のタスクを別のタスクリストへ移せるかを確かめる（予定のカレンダー移動と同じ考え方）。

    移した先で操作者自身が編集できなくなる移動と、担当者が移した先の編集者以上でなくなる移動は拒否する。
    子・孫は担当者を持たず、ルートの担当者を使う（DB の制約）ので、ルートの担当者を確かめれば木全体の分になる。
    移し先を使えるか（編集者以上の有効なリストか）は、呼ぶ側で先に確かめる。

    [性質] 準関数（DB読み取り。条件に合わないとき ValidationError）
    [入力] operator: User, task: 最上位の Task（owner を読める）, target_list: TaskList
    [出力] None
    """
    if not AccessListService._can_edit_via_scoped_list(
        operator,
        access_list_id=target_list.access_list_id,
        edit_scope=target_list.edit_scope,
        owner_id=task.owner_id,
    ):
        raise ValidationError(
            "移すとご自身が編集できなくなるため、このタスクリストへは移せません。"
        )
    if not AccessListService.is_user_access_list_editor_or_admin(
        target_list.access_list_id, task.owner
    ):
        raise ValidationError(
            "現在の担当者がこのタスクリストの編集者以上ではないため移せません。"
            "先に担当者を変えてください。"
        )


def change_task_list(task_id, *, operator, task_list) -> Task:
    """最上位のタスクを、木ごと別のタスクリストへ移す（ルート1行だけを直す。§5.2）。

    移せない条件は validate_task_list_move。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    """
    with transaction.atomic():
        tree, task = lock_task_for_write(task_id)
        _require(can_edit_task(operator, task), "このタスクを編集する権限がありません。")
        if task.parent_id is not None:
            raise ValidationError("タスクリストを変えられるのは、最上位のタスクだけです。")
        _check_editable_list(operator, task_list)
        old_list = task.task_list
        if task_list.pk == old_list.pk:
            raise ValidationError("今と同じタスクリストです。")
        validate_task_list_move(operator, task, task_list)
        task.task_list = task_list
        task.updated_by = operator
        task.save(update_fields=["task_list", "updated_by", "updated_at"])
        ActionLog.record(
            user=operator,
            action="task_list_changed",
            content_object=task,
            object_repr=task.title,
            data={
                "before": {"id": str(old_list.pk), "name": old_list.name},
                "after": {"id": str(task_list.pk), "name": task_list.name},
            },
        )
    return task


def get_task_owner_candidates(task):
    """担当者にできるユーザー（有効で、タスクリストの編集者以上）を返す（§5.7）。

    [性質] 準関数（DB読み取り）
    [入力] task: 最上位の Task
    [出力] QuerySet[User]
    """
    editor_ids = AccessListUserRole.objects.filter(
        access_list_id=task.task_list.access_list_id,
        role__in=[AclRole.EDITOR, AclRole.ADMIN],
    ).values("user_id")
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .filter(Q(is_superuser=True) | Q(pk__in=editor_ids))
        .exclude(pk=task.owner_id)
        .select_related("department")
        .order_by("username")
    )


def change_task_owner(task_id, *, operator, new_owner) -> Task:
    """最上位のタスクの担当者を変える（§5.7）。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    """
    with transaction.atomic():
        _tree, task = lock_task_for_write(task_id)
        _require(can_view_task(operator, task), "このタスクを見る権限がありません。")
        _require(can_change_task_owner(operator, task), "担当者を変える権限がありません。")
        if new_owner is None or not new_owner.is_active:
            raise ValidationError("有効なユーザーを選んでください。")
        if not AccessListService.is_user_access_list_editor_or_admin(
            task.task_list.access_list_id, new_owner
        ):
            raise ValidationError("担当者にできるのは、このタスクリストの編集者以上の人です。")
        if new_owner.pk == task.owner_id:
            raise ValidationError("現在の担当者と同じです。")
        old_owner = task.owner
        task.owner = new_owner
        task.updated_by = operator
        task.save(update_fields=["owner", "updated_by", "updated_at"])
        ActionLog.record(
            user=operator,
            action="owner_changed",
            content_object=task,
            object_repr=task.title,
            data={
                "before": {"id": old_owner.pk, "name": str(old_owner)},
                "after": {"id": new_owner.pk, "name": str(new_owner)},
            },
        )
    return task


def lock_task_for_owner_transfer(task_id) -> Task:
    """担当者の引き継ぎ用に、最上位のタスクの行をロックする。transaction の中で呼ぶ。

    [性質] 副作用あり（行ロック）
    """
    return Task.objects.select_for_update(of=("self",)).get(pk=task_id, parent__isnull=True)
