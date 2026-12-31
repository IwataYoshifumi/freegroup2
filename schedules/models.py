"""カレンダー・施設リストと、その表示設定（スケジュール・タスク仕様書 §4.1・§4.3）。"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from permissions.models import (
    BaseAccessScopedList,
    BaseAccessScopedListPreference,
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


class FacilityList(BaseAccessScopedList):
    """施設リスト（施設を入れるリスト。編集範囲は持たない）。"""

    access_list = models.ForeignKey(
        "permissions.AccessList",
        on_delete=models.PROTECT,
        related_name="facility_lists",
        verbose_name="アクセスリスト",
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "施設リスト"
        verbose_name_plural = "施設リスト"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="schedules_facilitylist_single_default",
            ),
            models.CheckConstraint(
                condition=Q(is_default=False) | Q(is_disabled=False),
                name="schedules_facilitylist_default_not_disabled",
            ),
        ]


class FacilityListPreference(BaseAccessScopedListPreference):
    """ユーザー別の施設リスト表示設定。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="facility_list_prefs",
        verbose_name="ユーザー",
    )
    facility_list = models.ForeignKey(
        FacilityList,
        on_delete=models.CASCADE,
        related_name="user_prefs",
        verbose_name="施設リスト",
    )

    class Meta:
        verbose_name = "施設リスト表示設定"
        verbose_name_plural = "施設リスト表示設定"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "facility_list"],
                name="schedules_facilitylistpref_unique_user_list",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.facility_list}"
