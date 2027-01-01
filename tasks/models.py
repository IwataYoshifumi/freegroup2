"""タスクリスト・表示設定・タスク・参加者・相手（スケジュール・タスク仕様書 §4.1・§4.5）。"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q

from permissions.models import BaseColoredAccessScopedList, BaseNamedListPreference


class TaskList(BaseColoredAccessScopedList):
    """タスクリスト（タスクを入れるリスト）。"""

    class EditScope(models.TextChoices):
        CREATOR_ONLY = "creator_only", "作成者のみ"
        ALL_EDITORS = "all_editors", "編集者全員"

    access_list = models.ForeignKey(
        "permissions.AccessList",
        on_delete=models.PROTECT,
        related_name="task_lists",
        verbose_name="アクセスリスト",
    )
    edit_scope = models.CharField(
        "編集範囲",
        max_length=32,
        choices=EditScope.choices,
        default=EditScope.ALL_EDITORS,
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "タスクリスト"
        verbose_name_plural = "タスクリスト"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="tasks_tasklist_single_default",
            ),
            models.CheckConstraint(
                condition=Q(is_default=False) | Q(is_disabled=False),
                name="tasks_tasklist_default_not_disabled",
            ),
        ]


class TaskListPreference(BaseNamedListPreference):
    """ユーザー別のタスクリスト表示設定。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="task_list_prefs",
        verbose_name="ユーザー",
    )
    task_list = models.ForeignKey(
        TaskList,
        on_delete=models.CASCADE,
        related_name="user_prefs",
        verbose_name="タスクリスト",
    )

    class Meta:
        verbose_name = "タスクリスト表示設定"
        verbose_name_plural = "タスクリスト表示設定"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "task_list"],
                name="tasks_tasklistpref_unique_user_list",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.task_list}"


class Task(models.Model):
    """タスク（§4.5）。親を指す自己参照の木。

    タスクリストと担当者は、最上位のタスクにだけ値がある。子・孫は空で、ルートの値を使う。
    「完了」は completed_at の有無で表す。
    """

    # 最上位を1段目として、5段目まで（§11.1）
    MAX_DEPTH = 5

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task_list = models.ForeignKey(
        TaskList,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tasks",
        verbose_name="タスクリスト",
    )
    root = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        related_name="tree_tasks",
        verbose_name="最上位のタスク",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="親タスク",
    )
    title = models.CharField("件名", max_length=255)
    memo = models.TextField("メモ", blank=True, default="")
    due_date = models.DateField("期限", null=True, blank=True)
    is_sequential = models.BooleanField("順番どおりに行う", default=False)
    sort_order = models.PositiveIntegerField("並び順", default=0)
    deal = models.ForeignKey(
        "deals.Deal",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tasks",
        verbose_name="案件",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="owned_tasks",
        verbose_name="担当者",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="作成者",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="更新者",
    )
    completed_at = models.DateTimeField("完了日時", null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="完了者",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["sort_order", "created_at", "id"]
        verbose_name = "タスク"
        verbose_name_plural = "タスク"
        constraints = [
            # 親が空 ⇔ タスクリストと担当者がある ⇔ root が自分自身
            models.CheckConstraint(
                condition=(
                    Q(
                        parent__isnull=True,
                        task_list__isnull=False,
                        owner__isnull=False,
                        root=F("id"),
                    )
                    | (
                        Q(parent__isnull=False, task_list__isnull=True, owner__isnull=True)
                        & ~Q(root=F("id"))
                        & ~Q(parent=F("id"))
                    )
                ),
                name="tasks_task_root_or_child",
            ),
        ]

    def __str__(self):
        return self.title

    @property
    def is_completed(self) -> bool:
        return self.completed_at is not None


class TaskUser(models.Model):
    """タスクの参加者（社内）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="task_users",
        verbose_name="タスク",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="task_participations",
        verbose_name="ユーザー",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "タスクの参加者"
        verbose_name_plural = "タスクの参加者"
        constraints = [
            models.UniqueConstraint(fields=["task", "user"], name="tasks_taskuser_unique"),
        ]
        indexes = [
            models.Index(fields=["user", "task"], name="tasks_taskuser_user_idx"),
        ]

    def __str__(self):
        return f"{self.task} / {self.user}"


class TaskPerson(models.Model):
    """タスクの社外の相手（パーソン）。付け替え方式は ActivityPerson と同じ（§14.3）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey(
        Task,
        on_delete=models.CASCADE,
        related_name="task_persons",
        verbose_name="タスク",
    )
    person = models.ForeignKey(
        "persons.Person",
        on_delete=models.CASCADE,
        related_name="task_persons",
        verbose_name="パーソン",
    )
    previous_person = models.ForeignKey(
        "persons.Person",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="付け替え前のパーソン",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "タスクの相手"
        verbose_name_plural = "タスクの相手"
        constraints = [
            models.UniqueConstraint(
                fields=["task", "person"],
                condition=Q(previous_person__isnull=True),
                name="tasks_taskperson_unique",
            ),
        ]

    def __str__(self):
        return f"{self.task} / {self.person}"


class TaskTemplate(models.Model):
    """タスクのテンプレート（§4.6）。置き場のタスクリストの ACL で、見られる人・直せる人が決まる。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("テンプレート名", max_length=255)
    description = models.TextField("説明", blank=True, default="")
    task_list = models.ForeignKey(
        TaskList,
        on_delete=models.PROTECT,
        related_name="templates",
        verbose_name="タスクリスト",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="作成者",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="更新者",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["name", "created_at", "id"]
        verbose_name = "タスクのテンプレート"
        verbose_name_plural = "タスクのテンプレート"

    def __str__(self):
        return self.name


class TaskTemplateItem(models.Model):
    """テンプレートの項目（§4.6）。親を指す自己参照の木。深さはタスクと同じ5段まで。"""

    # 「開始日から○日後」の上限（日付があふれないように）
    MAX_DUE_OFFSET_DAYS = 3650

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    template = models.ForeignKey(
        TaskTemplate,
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="テンプレート",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="親の項目",
    )
    title = models.CharField("件名", max_length=255)
    memo = models.TextField("メモ", blank=True, default="")
    is_sequential = models.BooleanField("順番どおりに行う", default=False)
    sort_order = models.PositiveIntegerField("並び順", default=0)
    assignee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="担当者",
    )
    due_offset_days = models.PositiveIntegerField("開始日から○日後", null=True, blank=True)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["sort_order", "created_at", "id"]
        verbose_name = "テンプレートの項目"
        verbose_name_plural = "テンプレートの項目"

    def __str__(self):
        return self.title
