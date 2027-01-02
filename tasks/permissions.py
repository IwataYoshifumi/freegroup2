"""タスクの権限判定（スケジュール・タスク仕様書 §5.2・§5.7）。

子・孫のタスクは、最上位（ルート）のタスクの権限をそのまま使う。
データの権限はルートのタスクリストの ACL で決め、機能の権限（tasks.*_task）と AND にする。
木のどこかの参加者（TaskUser）は、タスクリストの ACL に入っていなくても、木の全部を閲覧だけできる。
"""

from django.db.models import Exists, OuterRef, Q

from permissions.services import AccessListService
from tasks.models import Task, TaskTemplate, TaskUser


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def _root_of(task) -> Task:
    """権限の判定に使う、ルートのタスク（タスクリストを読み込み済み）。"""
    if task.root_id == task.pk and task.task_list_id is not None:
        return task
    return Task.objects.select_related("task_list").get(pk=task.root_id)


def editable_task_list_ids(user):
    """タスクを登録できる（編集者以上の有効な）タスクリストの ID 集合を返す。

    [性質] 準関数（DB読み取り）
    """
    return AccessListService.editable_task_list_ids(user)


def is_task_participant(user, task) -> bool:
    """user が、そのタスク（1件）の参加者かを返す。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or task is None:
        return False
    return TaskUser.objects.filter(task_id=task.pk, user_id=user.pk).exists()


def is_tree_participant(user, root_id) -> bool:
    """user が、その木のどこかのタスクの参加者かを返す。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user):
        return False
    return TaskUser.objects.filter(task__root_id=root_id, user_id=user.pk).exists()


def can_view_task(user, task) -> bool:
    """タスクの閲覧可否（ルートのタスクリストの閲覧者以上、または木の参加者。かつ view_task）。

    [性質] 準関数（DB読み取り）
    [入力] user, task: Task
    [出力] bool
    """
    if (
        not _is_active_authenticated(user)
        or task is None
        or not user.has_perm("tasks.view_task")
    ):
        return False
    if user.is_superuser:
        return True
    root = _root_of(task)
    if AccessListService.accessible_task_list_ids(user).filter(pk=root.task_list_id).exists():
        return True
    return is_tree_participant(user, root.pk)


def can_edit_task(user, task) -> bool:
    """タスクの編集可否（ルートのタスクリストの編集者以上かつ編集範囲。参加者だけでは不可）。

    子を足す・付け替える・並べ替える・参加者を足すのも、この判定（§5.2）。

    [性質] 準関数（DB読み取り）
    [入力] user, task: Task
    [出力] bool
    """
    if not _is_active_authenticated(user) or task is None:
        return False
    if user.is_superuser:
        return True
    if not (user.has_perm("tasks.view_task") and user.has_perm("tasks.change_task")):
        return False
    root = _root_of(task)
    return AccessListService._can_edit_via_scoped_list(
        user,
        access_list_id=root.task_list.access_list_id,
        edit_scope=root.task_list.edit_scope,
        owner_id=root.owner_id,
    )


def can_delete_task(user, task) -> bool:
    """タスクの削除可否（ルートの担当者（編集者以上）・ACL 管理者・スーパーユーザー、かつ delete_task）。

    子・孫の1件の削除も、同じ判定。

    [性質] 準関数（DB読み取り）
    [入力] user, task: Task
    [出力] bool
    """
    if not _is_active_authenticated(user) or task is None:
        return False
    if user.is_superuser:
        return True
    if not (user.has_perm("tasks.view_task") and user.has_perm("tasks.delete_task")):
        return False
    root = _root_of(task)
    return AccessListService._is_owner_editor_or_acl_admin(
        user,
        access_list_id=root.task_list.access_list_id,
        owner_id=root.owner_id,
    )


def can_complete_task(user, task) -> bool:
    """完了・完了の取り消しをできるか（その木を編集できる人、またはそのタスクの参加者）。

    権限だけの判定。子の完了や順番による制限は、tasks.tree の判定で確かめる。

    [性質] 準関数（DB読み取り）
    [入力] user, task: Task
    [出力] bool
    """
    if (
        not _is_active_authenticated(user)
        or task is None
        or not user.has_perm("tasks.view_task")
    ):
        return False
    return can_edit_task(user, task) or is_task_participant(user, task)


def can_create_task(user) -> bool:
    """最上位のタスクを登録できるか（add_task があり、登録先にできるタスクリストが 1 つ以上ある）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user):
        return False
    if not (user.has_perm("tasks.view_task") and user.has_perm("tasks.add_task")):
        return False
    return editable_task_list_ids(user).exists()


def can_change_task_owner(user, task) -> bool:
    """担当者を変えられるか（ルートだけ。現担当者（編集者以上）・ACL 管理者・スーパーユーザー。§5.7）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user) or task is None or task.parent_id is not None:
        return False
    if user.is_superuser:
        return True
    if not (user.has_perm("tasks.view_task") and user.has_perm("tasks.change_task")):
        return False
    return AccessListService._is_owner_editor_or_acl_admin(
        user,
        access_list_id=task.task_list.access_list_id,
        owner_id=task.owner_id,
    )


def visible_tasks_for(user):
    """閲覧できるタスクの QuerySet（can_view_task と同じ集合。§5.6）。

    参加者の条件は Exists で書く（結合すると、参加者の数だけ行が重なるため）。

    [性質] 準関数（DB読み取り）
    [入力] user
    [出力] QuerySet[Task]
    """
    if not _is_active_authenticated(user) or not user.has_perm("tasks.view_task"):
        return Task.objects.none()
    if user.is_superuser:
        return Task.objects.all()
    participates = TaskUser.objects.filter(task__root_id=OuterRef("root_id"), user_id=user.pk)
    return Task.objects.filter(
        Q(root__task_list_id__in=AccessListService.accessible_task_list_ids(user))
        | Q(Exists(participates))
    )


# ---- テンプレート（§5.4） ----
# 置き場のタスクリストで判定する。閲覧・使う＝閲覧者以上、作成・変更・削除＝編集者以上。
# テンプレートには担当者（owner）がないので、タスクリストの編集範囲は使わない。


def visible_templates_for(user):
    """閲覧できるテンプレートの QuerySet。

    [性質] 準関数（DB読み取り）
    [出力] QuerySet[TaskTemplate]
    """
    if not _is_active_authenticated(user) or not user.has_perm("tasks.view_tasktemplate"):
        return TaskTemplate.objects.none()
    if user.is_superuser:
        return TaskTemplate.objects.all()
    return TaskTemplate.objects.filter(
        task_list_id__in=AccessListService.accessible_task_list_ids(user)
    )


def can_view_template(user, template) -> bool:
    """[性質] 準関数（DB読み取り）"""
    return template is not None and visible_templates_for(user).filter(pk=template.pk).exists()


def _is_template_editor(user, template, perm) -> bool:
    """置き場のタスクリストの編集者以上で、その機能権限があるか。"""
    if not _is_active_authenticated(user) or template is None:
        return False
    if user.is_superuser:
        return True
    if not (user.has_perm("tasks.view_tasktemplate") and user.has_perm(perm)):
        return False
    return AccessListService._can_edit_via_scoped_list(
        user,
        access_list_id=template.task_list.access_list_id,
        edit_scope="all_editors",
        owner_id=None,
    )


def can_edit_template(user, template) -> bool:
    """テンプレートと項目を変えられるか。

    [性質] 準関数（DB読み取り）
    """
    return _is_template_editor(user, template, "tasks.change_tasktemplate")


def can_delete_template(user, template) -> bool:
    """テンプレートを削除できるか。

    [性質] 準関数（DB読み取り）
    """
    return _is_template_editor(user, template, "tasks.delete_tasktemplate")


def can_create_template(user) -> bool:
    """テンプレートを登録できるか（add_tasktemplate と、置き場にできるタスクリストがある）。

    [性質] 準関数（DB読み取り）
    """
    if not _is_active_authenticated(user):
        return False
    if not (
        user.has_perm("tasks.view_tasktemplate") and user.has_perm("tasks.add_tasktemplate")
    ):
        return False
    return editable_task_list_ids(user).exists()
