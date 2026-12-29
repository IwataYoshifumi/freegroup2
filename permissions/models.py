"""AccessList / ACLEntry / AccessListUserRole モデル定義（ACL設計方針 v1.29 §4.1〜§4.3, 別表A〜D）。"""

import uuid

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q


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
        if self.is_all_users:
            if self.target_content_type_id is not None or (self.target_object_id or "") != "":
                raise ValidationError(
                    "「全ユーザー」の行では対象種別と対象IDを空にしてください。"
                )
            if self.permission_level == AclPermissionLevel.ADMIN:
                raise ValidationError(
                    "「全ユーザー」の行では権限レベルに管理者を選べません。"
                )
        else:
            if self.target_content_type_id is None or not (self.target_object_id or "").strip():
                raise ValidationError(
                    "「全ユーザー」以外では対象種別と対象IDの両方を指定してください。"
                )
            ct = self.target_content_type
            if (ct.app_label, ct.model) not in ALLOWED_ACL_TARGET_MODELS:
                raise ValidationError(
                    "対象の種類はユーザー、部署、UserGroup のいずれかを指定してください。"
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
