"""CustomUser の保存ライフサイクルに連動するシグナル（AuthBackend 非依存）。"""

from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from .login_security.session_revoke import revoke_user_sessions
from .models import CustomUser


@receiver(pre_save, sender=CustomUser)
def capture_user_prev_is_active(
    sender,
    instance: CustomUser,
    raw: bool,
    using,
    update_fields,
    **kwargs,
):
    """更新保存前の DB 上の is_active 状態を記録する。"""
    if raw or instance._state.adding or instance.pk is None:
        instance._pre_save_is_active = None
        return
    if update_fields is not None and "is_active" not in update_fields:
        instance._pre_save_is_active = None
        return
    instance._pre_save_is_active = (
        sender._default_manager.using(using)
        .filter(pk=instance.pk)
        .values_list("is_active", flat=True)
        .first()
    )


@receiver(post_save, sender=CustomUser)
def revoke_sessions_on_user_deactivated(
    sender,
    instance: CustomUser,
    created: bool,
    raw: bool,
    using,
    **kwargs,
):
    """is_active が True -> False で保存確定した直後に既存セッションを削除する（設計書 §4.14 / §6.2）。"""
    prev_is_active = getattr(instance, "_pre_save_is_active", None)
    if hasattr(instance, "_pre_save_is_active"):
        delattr(instance, "_pre_save_is_active")

    if raw or created:
        return
    if prev_is_active is True and instance.is_active is False:
        user_pk = instance.pk
        user_ref = instance

        def _revoke_after_commit():
            if (
                sender._default_manager.using(using)
                .filter(pk=user_pk, is_active=False)
                .exists()
            ):
                revoke_user_sessions(user_ref)

        transaction.on_commit(_revoke_after_commit, using=using)
