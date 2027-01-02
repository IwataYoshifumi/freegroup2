"""カレンダーと、その表示設定、予定（スケジュール・タスク仕様書 §4.1〜§4.3）。

施設リストは facilities アプリに置く（§3.3）。
"""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from permissions.models import (
    BaseColoredAccessScopedList,
    BaseNamedListPreference,
)


class Calendar(BaseColoredAccessScopedList):
    """カレンダー（予定を入れるリスト）。"""

    class EditScope(models.TextChoices):
        CREATOR_ONLY = "creator_only", "作成者のみ"
        ALL_EDITORS = "all_editors", "編集者全員"

    access_list = models.ForeignKey(
        "permissions.AccessList",
        on_delete=models.PROTECT,
        related_name="calendars",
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
        verbose_name = "カレンダー"
        verbose_name_plural = "カレンダー"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="schedules_calendar_single_default",
            ),
            models.CheckConstraint(
                condition=Q(is_default=False) | Q(is_disabled=False),
                name="schedules_calendar_default_not_disabled",
            ),
        ]


class CalendarPreference(BaseNamedListPreference):
    """ユーザー別のカレンダー表示設定。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="calendar_prefs",
        verbose_name="ユーザー",
    )
    calendar = models.ForeignKey(
        Calendar,
        on_delete=models.CASCADE,
        related_name="user_prefs",
        verbose_name="カレンダー",
    )

    class Meta:
        verbose_name = "カレンダー表示設定"
        verbose_name_plural = "カレンダー表示設定"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "calendar"],
                name="schedules_calendarpref_unique_user_list",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.calendar}"


class Event(models.Model):
    """予定（§4.2）。

    終日の予定は「開始＝最初の日の 0 時」「終了＝最後の日の翌日の 0 時」（日本時間）で持つ。
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    calendar = models.ForeignKey(
        Calendar,
        on_delete=models.PROTECT,
        related_name="events",
        verbose_name="カレンダー",
    )
    title = models.CharField("件名", max_length=255)
    start_at = models.DateTimeField("開始")
    end_at = models.DateTimeField("終了")
    is_all_day = models.BooleanField("終日", default=False)
    place = models.CharField("場所", max_length=255, blank=True, default="")
    memo = models.TextField("メモ", blank=True, default="")
    deal = models.ForeignKey(
        "deals.Deal",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="events",
        verbose_name="案件",
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_events",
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
    repeat_group = models.UUIDField("繰り返しグループ", null=True, blank=True)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["start_at", "end_at", "id"]
        verbose_name = "予定"
        verbose_name_plural = "予定"
        indexes = [
            models.Index(fields=["calendar", "start_at"], name="schedules_event_cal_start_idx"),
            models.Index(fields=["start_at", "end_at"], name="schedules_event_period_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_at__gt=F("start_at")),
                name="schedules_event_end_after_start",
            ),
        ]

    def __str__(self):
        return self.title

    def clean(self):
        super().clean()
        if self.start_at is None or self.end_at is None:
            return
        if self.end_at <= self.start_at:
            raise ValidationError({"end_at": "終了は開始より後にしてください。"})
        if self.is_all_day:
            for field in ("start_at", "end_at"):
                local = timezone.localtime(getattr(self, field))
                if (local.hour, local.minute, local.second, local.microsecond) != (0, 0, 0, 0):
                    raise ValidationError({field: "終日の予定の開始と終了は、0時にしてください。"})


class EventUser(models.Model):
    """予定の参加者（社内）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="event_users",
        verbose_name="予定",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="event_participations",
        verbose_name="ユーザー",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        verbose_name = "予定の参加者"
        verbose_name_plural = "予定の参加者"
        constraints = [
            models.UniqueConstraint(
                fields=["event", "user"],
                name="schedules_eventuser_unique",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "event"], name="schedules_eventuser_user_idx"),
        ]

    def __str__(self):
        return f"{self.event} / {self.user}"


class EventPerson(models.Model):
    """予定の社外の相手（パーソン）。付け替え方式は ActivityPerson と同じ（§14.3）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="event_persons",
        verbose_name="予定",
    )
    person = models.ForeignKey(
        "persons.Person",
        on_delete=models.CASCADE,
        related_name="event_persons",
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
        verbose_name = "予定の相手"
        verbose_name_plural = "予定の相手"
        constraints = [
            models.UniqueConstraint(
                fields=["event", "person"],
                condition=Q(previous_person__isnull=True),
                name="schedules_eventperson_unique",
            ),
        ]

    def __str__(self):
        return f"{self.event} / {self.person}"


class DepartmentPreference(models.Model):
    """利用者ごとの部署の順番と非表示（§4.8）。月・週・日の画面の見た目だけで、権限は変えない。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="department_display_prefs",
        verbose_name="ユーザー",
    )
    department = models.ForeignKey(
        "accounts.Department",
        on_delete=models.CASCADE,
        related_name="display_prefs",
        verbose_name="部署",
    )
    sort_order = models.PositiveIntegerField("順番")
    is_hidden = models.BooleanField("非表示", default=False)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["user", "sort_order"]
        verbose_name = "部署の表示設定"
        verbose_name_plural = "部署の表示設定"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "department"],
                name="schedules_departmentpref_unique",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.department}"


class UserDisplayPreference(models.Model):
    """利用者ごとの社員の順番と非表示（§4.8）。順番は部署をまたいで 1 本で持つ。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="user_display_prefs",
        verbose_name="ユーザー",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="displayed_by_prefs",
        verbose_name="社員",
    )
    sort_order = models.PositiveIntegerField("順番")
    is_hidden = models.BooleanField("非表示", default=False)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["user", "sort_order"]
        verbose_name = "社員の表示設定"
        verbose_name_plural = "社員の表示設定"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "target_user"],
                name="schedules_userdisplaypref_unique",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.target_user}"


class CalendarFeedToken(models.Model):
    """スマホのカレンダー用の購読URL（§4.4）。1人1本。

    トークンは保存せず、SHA-256 のハッシュだけを持つ。管理画面には出さない。
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="calendar_feed_token",
        verbose_name="ユーザー",
    )
    token_hash = models.CharField("トークンのハッシュ", max_length=64, unique=True)
    issued_at = models.DateTimeField("発行日時")

    class Meta:
        verbose_name = "購読URL"
        verbose_name_plural = "購読URL"
        # 権限で配るものはない（本人が自分の分だけを発行する）
        default_permissions = ()

    def __str__(self):
        return "購読URL"
