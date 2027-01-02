import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from deals.models import PersonRole, UserRole
from permissions.models import BaseAccessScopedList, BaseAccessScopedListPreference


class ActivityType(models.TextChoices):
    """活動種別（仕様書 v1.5 §2.9.3）。"""

    PHONE = "phone", _("電話")
    VISIT = "visit", _("訪問")
    EMAIL = "email", _("メール")
    WEB_MEETING = "web_meeting", _("Web会議")
    OTHER = "other", _("その他")


class Direction(models.TextChoices):
    """方向（仕様書 v1.5 §2.9.3）。"""

    OUTGOING = "outgoing", _("発信")
    INCOMING = "incoming", _("受信")


class Activity(models.Model):
    """活動記録（仕様書 v1.5 第3章）。"""

    ActivityType = ActivityType
    Direction = Direction

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    deal = models.ForeignKey(
        "deals.Deal",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="activities",
    )
    campaign = models.ForeignKey(
        "mailings.Campaign",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="activities",
    )
    activity_list = models.ForeignKey(
        "activities.ActivityList",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="activities",
        verbose_name="活動リスト",
    )
    activity_type = models.CharField(max_length=30, choices=ActivityType.choices)
    direction = models.CharField(
        max_length=10, choices=Direction.choices, blank=True, default=""
    )
    occurred_at = models.DateTimeField()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_activities",
        verbose_name="担当者",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="activities_performed",
        verbose_name="実施者",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    place = models.CharField(max_length=255, blank=True, default="")
    title = models.CharField("タイトル", max_length=255, blank=True, default="")
    memo = models.TextField(blank=True, default="")
    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-occurred_at"]
        verbose_name = "活動記録"
        verbose_name_plural = "活動記録"
        indexes = [
            models.Index(fields=["user", "occurred_at"]),
            models.Index(fields=["deal", "occurred_at"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(deal__isnull=True, campaign__isnull=True)
                    | models.Q(deal__isnull=False, campaign__isnull=True)
                    | models.Q(deal__isnull=True, campaign__isnull=False)
                ),
                name="activity_at_most_one_target",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(deal__isnull=False)
                    | models.Q(campaign__isnull=False)
                    | models.Q(activity_list__isnull=False)
                ),
                name="activity_require_target_or_activity_list",
            ),
        ]
        permissions = [
            ("view_all_activities", "Can view all activities"),
            ("edit_all_activities", "Can edit all activities"),
        ]

    @property
    def effective_access_list(self):
        """この活動の実効 AccessList を返す（§4.13.2）。"""
        if self.activity_list_id is not None:
            return self.activity_list.access_list
        if self.deal_id is not None and self.deal.deal_list_id is not None:
            return self.deal.deal_list.access_list
        if self.campaign_id is not None and self.campaign.campaign_list_id is not None:
            return self.campaign.campaign_list.access_list
        return None

    @property
    def access_right_display(self) -> str:
        """詳細表示用のアクセス権表記を返す。"""
        if self.activity_list_id is not None:
            return self.activity_list.name
        if self.deal_id is not None:
            return "案件に連動"
        if self.campaign_id is not None:
            return "キャンペーンに連動"
        return "-"

    def clean(self):
        super().clean()
        errors = {}
        if self.occurred_at and self.occurred_at > timezone.now():
            errors["occurred_at"] = "実施日時に未来の日時は指定できません。"
        if self.deal_id is not None and self.campaign_id is not None:
            errors["campaign"] = "案件とキャンペーンは同時に設定できません。"
        if (
            self.deal_id is None
            and self.campaign_id is None
            and self.activity_list_id is None
        ):
            errors["activity_list"] = "案件もキャンペーンも指定しない場合は活動リストを選択してください。"
        if errors:
            raise ValidationError(errors)

    @property
    def grouped_activity_persons(self):
        """同一人物の ActivityPerson 複数行を 1 人分にまとめて返す（仕様書 v1.16 §8.2）。"""
        from deals.services import group_persons_for_display

        if (
            hasattr(self, "_prefetched_objects_cache")
            and "activity_persons" in self._prefetched_objects_cache
        ):
            rows = list(self.activity_persons.all())
        else:
            rows = list(
                self.activity_persons.select_related("person__primary_contact").all()
            )
        return group_persons_for_display(rows)

    def has_view_permission(self, user):
        from activities.permissions import can_view_activity

        return can_view_activity(user, self)

    def __str__(self):
        date_str = timezone.localtime(self.occurred_at).strftime("%Y-%m-%d") if self.occurred_at else ""
        type_str = self.get_activity_type_display()
        if self.title:
            return f"{self.title} ({type_str})" if type_str else self.title
        return f"{date_str} {type_str}".strip()


class ActivityPerson(models.Model):
    """活動関係者（社外）（仕様書 v1.5 第3章 / 第5章）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    activity = models.ForeignKey(
        "activities.Activity",
        on_delete=models.CASCADE,
        related_name="activity_persons",
    )
    person = models.ForeignKey(
        "persons.Person",
        on_delete=models.CASCADE,
        related_name="activity_persons",
    )
    previous_person = models.ForeignKey(
        "persons.Person",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    role = models.CharField(max_length=30, choices=PersonRole.choices)
    memo = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = "活動関係者（社外）"
        verbose_name_plural = "活動関係者（社外）"
        constraints = [
            models.UniqueConstraint(
                fields=["activity", "person"],
                condition=models.Q(previous_person__isnull=True),
                name="unique_activity_person",
            ),
        ]

    def __str__(self):
        return f"{self.activity} - {self.person} ({self.get_role_display()})"


class ActivityUser(models.Model):
    """活動同席者（社内）（仕様書 v1.5 第3章 / 第5章）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    activity = models.ForeignKey(
        "activities.Activity",
        on_delete=models.CASCADE,
        related_name="activity_users",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="activity_users",
    )
    role = models.CharField(max_length=30, choices=UserRole.choices)
    memo = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = "活動同席者（社内）"
        verbose_name_plural = "活動同席者（社内）"
        constraints = [
            models.UniqueConstraint(
                fields=["activity", "user"],
                name="unique_activity_user",
            ),
        ]

    def clean(self):
        super().clean()
        if (
            self.activity_id
            and self.user_id
            and self.activity.user_id == self.user_id
        ):
            raise ValidationError(
                "実施者と同じUserをActivityUserに登録することはできません。"
            )

    def __str__(self):
        return f"{self.activity} - {self.user} ({self.get_role_display()})"


class ActivityList(BaseAccessScopedList):
    """活動リスト（ACL設計方針 v1.29 §4.13.2 / §4.10 / 別表F）。"""

    class EditScope(models.TextChoices):
        CREATOR_ONLY = "creator_only", "作成者のみ"
        CREATOR_AND_PARTICIPANTS = "creator_and_participants", "作成者・社内関係者"
        ALL_EDITORS = "all_editors", "編集者全員"

    access_list = models.ForeignKey(
        "permissions.AccessList",
        on_delete=models.PROTECT,
        related_name="activity_lists",
        verbose_name="アクセスリスト",
    )
    edit_scope = models.CharField(
        "編集範囲",
        max_length=32,
        choices=EditScope.choices,
        default=EditScope.CREATOR_AND_PARTICIPANTS,
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "活動リスト"
        verbose_name_plural = "活動リスト"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="activities_activitylist_single_default",
            ),
            models.CheckConstraint(
                condition=Q(is_default=False) | Q(is_disabled=False),
                name="activities_activitylist_default_not_disabled",
            ),
        ]


class ActivityListPreference(BaseAccessScopedListPreference):
    """ユーザー別の活動リスト表示設定（ACL設計方針 v1.29 §4.11.2 / §4.13.4 / 別表H）。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="activity_list_prefs",
        verbose_name="ユーザー",
    )
    activity_list = models.ForeignKey(
        ActivityList,
        on_delete=models.CASCADE,
        related_name="user_prefs",
        verbose_name="活動リスト",
    )

    class Meta:
        verbose_name = "活動リスト表示設定"
        verbose_name_plural = "活動リスト表示設定"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "activity_list"],
                name="activities_activitylistpref_unique_user_list",
            ),
        ]

    def __str__(self):
        return f"{self.user} / {self.activity_list}"
