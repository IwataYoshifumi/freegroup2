"""施設リストと、その表示設定（スケジュール・タスク仕様書 §3.3・§4.1）。

施設・予約（段階5a）もこのアプリに置く。schedules のモデルはこのアプリを読み込まない（§3.1）。
"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from permissions.models import BaseAccessScopedList, BaseAccessScopedListPreference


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
                name="facilities_facilitylist_single_default",
            ),
            models.CheckConstraint(
                condition=Q(is_default=False) | Q(is_disabled=False),
                name="facilities_facilitylist_default_not_disabled",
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
                name="facilities_facilitylistpref_unique_user_list",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.facility_list}"
