"""施設リストと、その表示設定（スケジュール・タスク仕様書 §3.3・§4.1）。

施設・予約（段階5a）もこのアプリに置く。schedules のモデルはこのアプリを読み込まない（§3.1）。
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Q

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


class Facility(models.Model):
    """予約の対象（会議室・車など）。どれかの施設リストに入る（§4.3）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility_list = models.ForeignKey(
        FacilityList,
        on_delete=models.PROTECT,
        related_name="facilities",
        verbose_name="施設リスト",
    )
    name = models.CharField("名前", max_length=100)
    description = models.TextField("説明", blank=True, default="")
    is_active = models.BooleanField("有効", default=True)
    created_at = models.DateTimeField("登録日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "施設"
        verbose_name_plural = "施設"
        constraints = [
            # リストをまたぐ一意にすると、見られないリストの施設の名前が、重複の知らせで漏れる
            models.UniqueConstraint(
                fields=["facility_list", "name"],
                name="facilities_facility_unique_name_in_list",
                violation_error_message="この施設リストには、同じ名前の施設があります。",
            ),
        ]

    def __str__(self):
        return self.name


class Reservation(models.Model):
    """施設の予約。event があれば予定に付いた予約、なければ単独の予約（§4.3）。

    予約の作成・時間の変更は、必ず facilities.services を通す（二重予約を防ぐロックのため）。
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    facility = models.ForeignKey(
        Facility,
        on_delete=models.PROTECT,
        related_name="reservations",
        verbose_name="施設",
    )
    start_at = models.DateTimeField("開始")
    end_at = models.DateTimeField("終了")
    title = models.CharField("件名", max_length=255)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_reservations",
        verbose_name="予約者",
    )
    event = models.ForeignKey(
        "schedules.Event",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="reservations",
        verbose_name="予定",
    )
    created_at = models.DateTimeField("登録日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["start_at", "id"]
        verbose_name = "予約"
        verbose_name_plural = "予約"
        indexes = [
            models.Index(fields=["facility", "start_at", "end_at"], name="fac_reservation_period"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(end_at__gt=F("start_at")),
                name="facilities_reservation_end_after_start",
            ),
            models.UniqueConstraint(
                fields=["event", "facility"],
                condition=Q(event__isnull=False),
                name="facilities_reservation_unique_event_facility",
            ),
        ]

    def __str__(self):
        return f"{self.facility} {self.start_at:%Y-%m-%d %H:%M}"
