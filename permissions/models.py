"""AccessList / ACLEntry / AccessListUserRole モデル定義（ACL設計方針 v1.29 §4.1〜§4.3, 別表A〜D）。"""

import re
import uuid

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

# 利用者ごとの表示名の最大文字数（リストの名前と同じ）
DISPLAY_NAME_MAX_LENGTH = 100


def validate_hex_color(value: str) -> None:
    """#RRGGBB 形式（空文字は既定色として許容）を検証する（§4.11.5）。"""
    if value in (None, ""):
        return
    if not isinstance(value, str) or not _HEX_COLOR_RE.fullmatch(value):
        raise ValidationError("色は #RRGGBB 形式で入力してください（例: #e0f2fe）。")


def validate_color_pair(background_color, text_color) -> tuple[str, str]:
    """
    背景色と文字色を組として検証し、小文字にそろえて返す（両方空は可、片方だけ空は不可）。

    [性質] 副作用あり（ValidationError を raise）
    [入力] background_color, text_color: str | None
    [出力] (背景色, 文字色)
    """
    bg = (background_color or "").strip()
    fg = (text_color or "").strip()
    validate_hex_color(bg)
    validate_hex_color(fg)
    if bool(bg) != bool(fg):
        raise ValidationError("背景色と文字色は、両方とも指定するか、両方とも空にしてください。")
    return bg.lower(), fg.lower()


class AclPermissionLevel(models.TextChoices):
    """ACLEntry の生の権限レベル設定値（未設定を含む、§4.2 / 別表C）。"""

    ADMIN = "admin", "管理者"
    EDITOR = "editor", "編集者"
    VIEWER = "viewer", "閲覧者"
    UNSET = "unset", "未設定"


class AclRole(models.TextChoices):
    """AccessListUserRole の確定済み権限レベル（§4.3 / 別表D）。"""

    ADMIN = "admin", "管理者"
    EDITOR = "editor", "編集者"
    VIEWER = "viewer", "閲覧者"


# ACLEntry で指定可能な対象モデル（全ユーザー行を除く3種、§4.2）
ALLOWED_ACL_TARGET_MODELS = frozenset(
    {
        ("accounts", "customuser"),
        ("accounts", "department"),
        ("accounts", "usergroup"),
    }
)


class AccessList(models.Model):
    """アクセスリスト（ACL設計方針 §4.1 / 別表B）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def clean(self):
        super().clean()
        if not self._state.adding and self.pk is not None and AccessList.objects.filter(pk=self.pk).exists():
            from accounts.models import UserGroup
            from permissions.services import AccessListService

            ug_ids = list(
                UserGroup.objects.filter(access_list_id=self.pk).values_list("id", flat=True)
            )
            AccessListService.validate_entries_structure(
                list(self.entries.all()),
                user_group_ids_using_this_acl=ug_ids,
            )

    def __str__(self):
        return self.name


class ACLEntry(models.Model):
    """アクセスリスト内エントリ（ACL設計方針 §4.2 / 別表C）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    access_list = models.ForeignKey(
        AccessList,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    order = models.PositiveIntegerField()
    permission_level = models.CharField(
        max_length=16,
        choices=AclPermissionLevel.choices,
    )
    target_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    is_all_users = models.BooleanField(default=False)
    target_object_id = models.CharField(max_length=64, blank=True, default="")
    target = GenericForeignKey("target_content_type", "target_object_id")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "created_at", "id"]
        indexes = [
            models.Index(fields=["target_content_type", "target_object_id"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(
                        is_all_users=True,
                        target_content_type__isnull=True,
                        target_object_id="",
                    )
                    | (
                        Q(is_all_users=False, target_content_type__isnull=False)
                        & ~Q(target_object_id="")
                    )
                ),
                name="permissions_aclentry_target_or_all_users",
            ),
            models.UniqueConstraint(
                fields=["access_list"],
                condition=Q(is_all_users=True),
                name="permissions_aclentry_unique_all_users_per_acl",
            ),
            models.CheckConstraint(
                condition=~(
                    Q(is_all_users=True)
                    & Q(permission_level=AclPermissionLevel.ADMIN)
                ),
                name="permissions_aclentry_all_users_not_admin",
            ),
            models.UniqueConstraint(
                fields=["access_list", "target_content_type", "target_object_id"],
                condition=Q(is_all_users=False),
                name="permissions_aclentry_unique_target_per_acl",
            ),
        ]

    def clean(self):
        super().clean()
        from accounts.models import UserGroup
        from permissions.services import AccessListService

        AccessListService.validate_single_entry_fields(self)

        if self.access_list_id is not None and AccessList.objects.filter(pk=self.access_list_id).exists():
            siblings = list(
                ACLEntry.objects.filter(access_list_id=self.access_list_id).exclude(pk=self.pk)
            )
            ug_ids = list(
                UserGroup.objects.filter(access_list_id=self.access_list_id).values_list("id", flat=True)
            )
            AccessListService.validate_entries_structure(
                siblings + [self],
                user_group_ids_using_this_acl=ug_ids,
            )

    def __str__(self):
        target_label = "全ユーザー" if self.is_all_users else f"{self.target_content_type}:{self.target_object_id}"
        return f"{self.access_list} #{self.order} {target_label} ({self.permission_level})"


class AccessListUserRole(models.Model):
    """ユーザーごとの実効権限フラット化キャッシュ（ACL設計方針 §4.3 / 別表D）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    access_list = models.ForeignKey(
        AccessList,
        on_delete=models.CASCADE,
        related_name="user_roles",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
    )
    role = models.CharField(max_length=16, choices=AclRole.choices)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["access_list", "user"]
        indexes = [
            models.Index(fields=["user", "access_list"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["access_list", "user"],
                name="permissions_userrole_unique_acl_user",
            ),
        ]

    def __str__(self):
        return f"{self.access_list} / {self.user} : {self.role}"


class BaseAccessScopedList(models.Model):
    """8つのアクセス範囲リスト（案件・パーソン・見積・キャンペーン・活動・カレンダー・施設・タスク）の共通基底モデル（別表F / §4.10）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("名前", max_length=100)
    description = models.TextField("説明", blank=True, default="")
    is_disabled = models.BooleanField("無効", default=False)
    is_default = models.BooleanField("デフォルト", default=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="+",
        verbose_name="作成者",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        if self.is_default and self.is_disabled:
            raise ValidationError("デフォルトのリストは無効化できません。")

        from permissions.list_registry import get_list_spec_for_model

        spec = get_list_spec_for_model(type(self))
        if spec is not None and spec.has_default_color:
            self.default_background_color, self.default_text_color = validate_color_pair(
                self.default_background_color, self.default_text_color
            )

    def delete(self, using=None, keep_parents=False):
        if self.is_default:
            raise ValidationError("デフォルトのリストは削除できません。")
        return super().delete(using=using, keep_parents=keep_parents)

    def __str__(self):
        return self.name


class BaseAccessScopedListPreference(models.Model):
    """ユーザー別リスト表示設定（色・非表示）の共通基底モデル（ACL設計方針 v1.29 §4.11.2 / 別表H）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    background_color = models.CharField(
        "背景色",
        max_length=7,
        blank=True,
        default="",
        validators=[validate_hex_color],
    )
    text_color = models.CharField(
        "文字色",
        max_length=7,
        blank=True,
        default="",
        validators=[validate_hex_color],
    )
    is_hidden = models.BooleanField("非表示", default=False)
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        abstract = True

    def clean(self):
        super().clean()
        if self.background_color:
            self.background_color = self.background_color.strip().lower()
            validate_hex_color(self.background_color)
        if self.text_color:
            self.text_color = self.text_color.strip().lower()
            validate_hex_color(self.text_color)


class BaseColoredAccessScopedList(BaseAccessScopedList):
    """リストの既定の色を持つリストの共通基底（スケジュール・タスク仕様書 §4.1.1）。

    利用者が自分の色を決めていないときに、この色を使う。背景色と文字色は組で持つ。
    """

    default_background_color = models.CharField(
        "既定の背景色",
        max_length=7,
        blank=True,
        default="",
        validators=[validate_hex_color],
    )
    default_text_color = models.CharField(
        "既定の文字色",
        max_length=7,
        blank=True,
        default="",
        validators=[validate_hex_color],
    )

    class Meta:
        abstract = True


class BaseNamedListPreference(BaseAccessScopedListPreference):
    """表示名と順番を持つ表示設定の共通基底（スケジュール・タスク仕様書 §4.1.2・§4.8）。

    カレンダーとタスクリストだけで使う。
    """

    display_name = models.CharField(
        "表示名",
        max_length=DISPLAY_NAME_MAX_LENGTH,
        blank=True,
        default="",
    )
    sort_order = models.PositiveIntegerField("順番", null=True, blank=True)

    class Meta:
        abstract = True
