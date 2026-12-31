"""元画像（OriginalImage）の担当者（owner）変更サービス（ACL 設計方針 §4.14.1 / §8.3.3）。"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from cards.models import OriginalImage
from cards.permissions import can_reassign_original_owner


def reassign_original_image_owner(original: OriginalImage, new_owner, operator) -> OriginalImage:
    """元画像の担当者（owner）を変更し ActionLog（owner_changed）を記録する。"""
    with transaction.atomic():
        locked = OriginalImage.objects.select_for_update(of=("self",)).get(pk=original.pk)
        if not can_reassign_original_owner(operator, locked):
            raise PermissionDenied("この元画像の担当者を変更する権限がありません。")
        if new_owner is None or not getattr(new_owner, "is_active", False):
            raise ValidationError("変更先の担当者は有効なユーザーである必要があります。")
        from permissions.migration_audit import is_roleless_active_user

        if is_roleless_active_user(new_owner):
            raise ValidationError("ロールが設定されていないユーザーは変更先の担当者に指定できません。")
        if new_owner.pk == locked.owner_id:
            raise ValidationError("現在と同じ担当者は選択できません。")

        old_owner = locked.owner
        old_owner_id = locked.owner_id
        locked.owner = new_owner
        locked.save(update_fields=["owner", "updated_at"])

        ActionLog.record(
            user=operator,
            action="owner_changed",
            content_object=locked,
            object_repr=str(locked),
            data={
                "target_type": "original_image",
                "target_id": str(locked.pk),
                "old_owner_id": str(old_owner_id) if old_owner_id else None,
                "old_owner_username": old_owner.username if old_owner else None,
                "new_owner_id": str(new_owner.pk),
                "new_owner_username": new_owner.username,
            },
        )
        return locked
