"""タスクリストと、その表示設定（スケジュール・タスク仕様書 §4.1）。"""

from django.conf import settings
from django.db import models
from django.db.models import Q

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
