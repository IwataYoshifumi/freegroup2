"""テンプレートの登録・変更・削除と、テンプレートからのタスクの一括作成（仕様書 §11.5・§15）。

項目の木を変える操作と、タスクの一括作成は、テンプレートの行をロックしてから項目を読み直す。
"""

import datetime
import hashlib
import json
import uuid
from typing import NamedTuple

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from tasks.models import Task, TaskTemplate, TaskTemplateItem, TaskUser
from tasks.services import validate_task_deal
from tasks.permissions import (
    can_create_template,
    can_delete_template,
    can_edit_template,
    can_view_template,
    editable_task_list_ids,
)
from tasks.template_tree import ItemTree

CHANGED_MESSAGE = "確認したあとに、タスクテンプレートの内容が変わりました。もう一度確認してください。"
ALREADY_CREATED_MESSAGE = "この内容のタスクは、もう作成しています。"
NO_ITEMS_MESSAGE = "項目がないので、タスクを作れません。"


class AlreadyCreated(ValidationError):
    """同じ確認画面から、2回作ろうとした。"""


class PlanChanged(ValidationError):
    """確認した内容と、今の内容が違う。"""


class PlanRow(NamedTuple):
    """作るタスクの1件。"""

    item: object
    depth: int
    number: object
    due_date: datetime.date | None
    assignee: object  # 参加者に入れるユーザー（いなければ None）
    skipped: object  # 無効なので入れない項目の参加者（いなければ None）


class Plan(NamedTuple):
    rows: list
    version: str


def _require(condition, message):
    if not condition:
        raise PermissionDenied(message)


def _check_editable_list(operator, task_list):
    _require(
        task_list is not None
        and editable_task_list_ids(operator).filter(pk=task_list.pk).exists(),
        "このタスクリストを使う権限がありません。",
    )


def load_item_tree(template_id) -> ItemTree:
    """[性質] 準関数（DB読み取り）"""
    return ItemTree(
        TaskTemplateItem.objects.filter(template_id=template_id).select_related(
            "assignee__department"
        )
    )


def _lock_template(template_id) -> TaskTemplate:
    """テンプレートの行をロックする。transaction の中で呼ぶ。

    [性質] 副作用あり（行ロック。TaskTemplate.DoesNotExist を raise）
    """
    TaskTemplate.objects.select_for_update(of=("self",)).get(pk=template_id)
    return TaskTemplate.objects.select_related("task_list").get(pk=template_id)


def _touch(template, operator):
    """項目を変えたときも、テンプレートの更新者・更新日時を進める。"""
    template.updated_by = operator
    template.save(update_fields=["updated_by", "updated_at"])


def _record(operator, template, action, data):
    ActionLog.record(
        user=operator,
        action=action,
        content_object=template,
        object_repr=template.name,
        data=data,
    )


# ---- テンプレート ----


def create_template(*, operator, name, task_list, description="") -> TaskTemplate:
    """[性質] 副作用あり（DB書き込み・ActionLog）"""
    with transaction.atomic():
        _require(can_create_template(operator), "タスクテンプレートを登録する権限がありません。")
        _check_editable_list(operator, task_list)
        template = TaskTemplate(
            name=name,
            description=description,
            task_list=task_list,
            created_by=operator,
            updated_by=operator,
        )
        template.full_clean()
        template.save(force_insert=True)
        _record(
            operator, template, "task_template_created", {"task_list_id": str(task_list.pk)}
        )
    return template


def update_template(template_id, *, operator, name, task_list, description="") -> TaskTemplate:
    """置き場のタスクリストを変えるときは、移す先でも編集者以上が要る。

    [性質] 副作用あり（DB書き込み・ActionLog）
    """
    with transaction.atomic():
        template = _lock_template(template_id)
        _require(can_edit_template(operator, template), "このタスクテンプレートを変更する権限がありません。")
        changed = [
            field
            for field, old, new in (
                ("name", template.name, name),
                ("description", template.description, description),
                ("task_list", template.task_list_id, task_list.pk if task_list else None),
            )
            if old != new
        ]
        if "task_list" in changed:
            _check_editable_list(operator, task_list)
            template.task_list = task_list
        template.name = name
        template.description = description
        template.updated_by = operator
        template.full_clean()
        template.save()
        if changed:
            _record(operator, template, "task_template_updated", {"changed_fields": changed})
    return template


def delete_template(template_id, *, operator) -> tuple[str, int]:
    """テンプレートを項目ごと削除する。作ったタスクは残る。

    [性質] 副作用あり（DB削除・ActionLog）
    [出力] (テンプレート名, 項目の件数)
    """
    with transaction.atomic():
        template = _lock_template(template_id)
        _require(can_delete_template(operator, template), "このタスクテンプレートを削除する権限がありません。")
        name, count = template.name, template.items.count()
        _record(operator, template, "task_template_deleted", {"name": name, "item_count": count})
        template.delete()
    return name, count


# ---- 項目 ----


def _validate_item(tree, item, *, parent_id, assignee, due_offset_days):
    """親・参加者・日数を確かめて、親の項目を返す（最上位なら None）。"""
    parent = None
    if parent_id is not None:
        parent = tree.by_id.get(parent_id)
        if parent is None:
            raise ValidationError({"parent": "親の項目が見つかりません。"})
        reason = tree.parent_block(item, parent)
        if reason:
            raise ValidationError({"parent": reason})
    if (
        assignee is not None
        and not assignee.is_active
        and (item is None or item.assignee_id != assignee.pk)
    ):
        raise ValidationError({"assignee": "無効なユーザーは参加者にできません。"})
    if due_offset_days is not None and not (
        0 <= due_offset_days <= TaskTemplateItem.MAX_DUE_OFFSET_DAYS
    ):
        raise ValidationError(
            {"due_offset_days": f"0〜{TaskTemplateItem.MAX_DUE_OFFSET_DAYS}の数で入力してください。"}
        )
    return parent


def _next_sort_order(siblings) -> int:
    return max((sibling.sort_order for sibling in siblings), default=0) + 1


def add_item(
    template_id,
    *,
    operator,
    title,
    parent_id=None,
    memo="",
    is_sequential=False,
    assignee=None,
    due_offset_days=None,
) -> TaskTemplateItem:
    """項目を、親の下（親がなければ最上位）の末尾に足す。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    """
    with transaction.atomic():
        template = _lock_template(template_id)
        _require(can_edit_template(operator, template), "このタスクテンプレートを変更する権限がありません。")
        tree = load_item_tree(template.pk)
        parent = _validate_item(
            tree, None, parent_id=parent_id, assignee=assignee, due_offset_days=due_offset_days
        )
        siblings = tree.children(parent) if parent else tree.roots()
        item = TaskTemplateItem(
            template=template,
            parent=parent,
            title=title,
            memo=memo,
            is_sequential=is_sequential,
            assignee=assignee,
            due_offset_days=due_offset_days,
            sort_order=_next_sort_order(siblings),
        )
        item.full_clean()
        item.save(force_insert=True)
        _touch(template, operator)
        _record(
            operator, template, "task_template_updated",
            {"item_added": str(item.pk), "title": title},
        )
    return item


def _lock_item(item_id) -> tuple[TaskTemplate, ItemTree, TaskTemplateItem]:
    template_id = TaskTemplateItem.objects.values_list("template_id", flat=True).get(pk=item_id)
    template = _lock_template(template_id)
    tree = load_item_tree(template_id)
    item = tree.by_id.get(item_id)
    if item is None:
        raise TaskTemplateItem.DoesNotExist
    return template, tree, item


def update_item(
    item_id,
    *,
    operator,
    title,
    parent_id=None,
    memo="",
    is_sequential=False,
    assignee=None,
    due_offset_days=None,
) -> TaskTemplateItem:
    """項目を変える。親を変えたときは、下の項目ごと動いて、移った先の末尾に入る。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    """
    with transaction.atomic():
        template, tree, item = _lock_item(item_id)
        _require(can_edit_template(operator, template), "このタスクテンプレートを変更する権限がありません。")
        parent = _validate_item(
            tree, item, parent_id=parent_id, assignee=assignee, due_offset_days=due_offset_days
        )
        if parent_id != item.parent_id:
            siblings = tree.children(parent) if parent else tree.roots()
            item.sort_order = _next_sort_order(siblings)
            item.parent = parent
        item.title = title
        item.memo = memo
        item.is_sequential = is_sequential
        item.assignee = assignee
        item.due_offset_days = due_offset_days
        item.full_clean()
        item.save()
        _touch(template, operator)
        _record(
            operator, template, "task_template_updated",
            {"item_updated": str(item.pk), "title": title},
        )
    return item


def delete_item(item_id, *, operator) -> tuple[TaskTemplate, str, int]:
    """項目を、下の項目ごと削除する。

    [性質] 副作用あり（DB削除・ActionLog）
    [出力] (テンプレート, 消した項目の件名, 一緒に消えた下の項目の件数)
    """
    with transaction.atomic():
        template, tree, item = _lock_item(item_id)
        _require(can_edit_template(operator, template), "このタスクテンプレートを変更する権限がありません。")
        title, count = item.title, len(tree.descendants(item))
        TaskTemplateItem.objects.filter(pk=item.pk).delete()
        _touch(template, operator)
        _record(
            operator, template, "task_template_updated",
            {"item_deleted": str(item_id), "title": title, "descendant_count": count},
        )
    return template, title, count


def reorder_item(item_id, *, operator, direction: str) -> bool:
    """同じ親の項目の中で、1つ上か下へ動かす。

    [性質] 副作用あり（DB書き込み・ActionLog）
    [出力] bool（端にいて動かなければ False）
    """
    if direction not in ("up", "down"):
        raise ValidationError("並べ替えの向きが正しくありません。")
    with transaction.atomic():
        template, tree, item = _lock_item(item_id)
        _require(can_edit_template(operator, template), "このタスクテンプレートを変更する権限がありません。")
        siblings = list(tree.siblings(item))
        index = siblings.index(item)
        other = index - 1 if direction == "up" else index + 1
        if not 0 <= other < len(siblings):
            return False
        orders = sorted(s.sort_order for s in siblings)
        if len(set(orders)) != len(orders):
            orders = list(range(1, len(siblings) + 1))
        siblings[index], siblings[other] = siblings[other], siblings[index]
        for sibling, order in zip(siblings, orders):
            if sibling.sort_order != order:
                TaskTemplateItem.objects.filter(pk=sibling.pk).update(sort_order=order)
        _touch(template, operator)
        _record(
            operator, template, "task_template_updated",
            {"item_reordered": str(item.pk), "direction": direction},
        )
    return True


# ---- テンプレートからタスクを作る ----


def build_plan(template, task_list, start_date) -> Plan:
    """作るタスクの一覧。確認画面に出し、作るときにも同じ内容かを version で確かめる。

    [性質] 準関数（DB読み取り）
    [入力] template, task_list: 作り先, start_date: 開始日
    [出力] Plan
    """
    tree = load_item_tree(template.pk)
    rows, facts = [], [str(task_list.pk), start_date.isoformat()]
    for item, depth in tree.walk():
        due = None
        if item.due_offset_days is not None:
            try:
                due = start_date + datetime.timedelta(days=item.due_offset_days)
            except OverflowError:
                raise ValidationError({"start_date": "開始日が遠すぎて、期限を計算できません。"})
        active = item.assignee is not None and item.assignee.is_active
        rows.append(
            PlanRow(
                item=item,
                depth=depth,
                number=tree.number(item),
                due_date=due,
                assignee=item.assignee if active else None,
                skipped=None if active else item.assignee,
            )
        )
        facts.append(
            [
                str(item.pk),
                str(item.parent_id),
                item.title,
                item.memo,
                item.is_sequential,
                str(due),
                str(item.assignee_id),
                active,
            ]
        )
    digest = hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode("utf-8")).hexdigest()
    return Plan(rows, digest)


def _task_id(token: uuid.UUID, item_id) -> uuid.UUID:
    """確認画面の1回分と項目から、作るタスクの ID を決める（2回押しても同じ ID になる）。"""
    return uuid.uuid5(token, str(item_id))


def create_tasks_from_template(
    template_id, *, operator, task_list, start_date, token, version, deal=None
) -> tuple[TaskTemplate, Plan, list]:
    """テンプレートからタスクを一括で作る。1つの transaction で、途中で失敗したら1件も作らない。

    作った人が、最上位のタスクの担当者になる。テンプレートの項目の参加者（assignee）は、参加者に入れる。
    deal（任意）は、作るタスクの全部に付ける。
    bulk_create を使うので、ID・root・並び順・作成者は、ここで明示して入れる（§17.1）。

    [性質] 副作用あり（DB書き込み・ActionLog。ValidationError を raise）
    [入力] token: 確認画面ごとの UUID, version: 確認画面で見せた内容の Plan.version
    [出力] (テンプレート, Plan, 作ったタスクの list。Plan.rows と同じ順)
    """
    with transaction.atomic():
        template = _lock_template(template_id)
        _require(
            can_view_template(operator, template)
            and operator.has_perm("tasks.view_task")
            and operator.has_perm("tasks.add_task"),
            "このタスクテンプレートからタスクを作る権限がありません。",
        )
        _check_editable_list(operator, task_list)
        validate_task_deal(operator, deal)
        plan = build_plan(template, task_list, start_date)
        if not plan.rows:
            raise ValidationError(NO_ITEMS_MESSAGE)
        if any(row.depth > Task.MAX_DEPTH for row in plan.rows):
            raise ValidationError(f"項目が{Task.MAX_DEPTH}段を超えています。")
        ids = {row.item.pk: _task_id(token, row.item.pk) for row in plan.rows}
        if Task.objects.filter(pk__in=ids.values()).exists():
            raise AlreadyCreated(ALREADY_CREATED_MESSAGE)
        if plan.version != version:
            raise PlanChanged(CHANGED_MESSAGE)

        tasks, participants, roots, orders = [], [], {}, {}
        for row in plan.rows:
            item = row.item
            task_id = ids[item.pk]
            is_root = item.parent_id is None
            root_id = task_id if is_root else roots[item.parent_id]
            roots[item.pk] = root_id
            orders[item.parent_id] = orders.get(item.parent_id, 0) + 1
            tasks.append(
                Task(
                    id=task_id,
                    root_id=root_id,
                    parent_id=None if is_root else ids[item.parent_id],
                    task_list=task_list if is_root else None,
                    owner=operator if is_root else None,
                    title=item.title,
                    memo=item.memo,
                    due_date=row.due_date,
                    is_sequential=item.is_sequential,
                    deal=deal,
                    sort_order=orders[item.parent_id],
                    created_by=operator,
                    updated_by=operator,
                )
            )
            if row.assignee is not None:
                participants.append(TaskUser(task_id=task_id, user=row.assignee))
        Task.objects.bulk_create(tasks)
        TaskUser.objects.bulk_create(participants)
        _record(
            operator,
            template,
            "task_template_used",
            {
                "count": len(tasks),
                "task_list_id": str(task_list.pk),
                "deal_id": str(deal.pk) if deal else None,
                "start_date": start_date.isoformat(),
                "root_ids": [str(task.pk) for task in tasks if task.parent_id is None],
            },
        )
    return template, plan, tasks


def get_plan_assignee_ids(plan) -> set:
    """知らせる相手（項目の参加者のうち、タスクに入る人）の ID。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return {row.assignee.pk for row in plan.rows if row.assignee is not None}


def get_assignee_candidates(item=None):
    """項目の参加者に選べるユーザー（有効な人と、今の参加者）。

    [性質] 準関数（DB読み取り）
    """
    from django.db.models import Q

    query = Q(is_active=True)
    if item is not None and item.assignee_id is not None:
        query |= Q(pk=item.assignee_id)
    return (
        get_user_model().objects.filter(query).select_related("department").order_by("username")
    )
