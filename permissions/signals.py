"""ACL 権限自動再計算シグナルハンドラ（ACL設計方針 v1.29 §6.1 / §6.2 / §6.4 / §6.5）。"""

from __future__ import annotations

from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from accounts.models import CustomUser, Department, UserGroup

from .models import AccessList, ACLEntry
from .services import AccessListService


# ======================================================================
# AccessList / ACLEntry シグナル
# ======================================================================


@receiver(post_save, sender=AccessList)
def acl_access_list_post_save(sender, instance: AccessList, raw: bool, **kwargs):
    """AccessList 作成・更新時にその ACL を再計算する。"""
    if raw:
        return
    AccessListService.handle_signal_acl_ids([instance.pk])


@receiver(post_delete, sender=AccessList)
def acl_access_list_post_delete(sender, instance: AccessList, **kwargs):
    """AccessList 削除時の後処理（対象 ACL が存在しない場合はサービス側で安全に無視）。"""
    AccessListService.handle_signal_acl_ids([instance.pk])


@receiver(pre_save, sender=ACLEntry)
def acl_entry_pre_save(sender, instance: ACLEntry, raw: bool, using, update_fields, **kwargs):
    """ACLEntry 更新前に元の access_list_id を記録する。"""
    if raw or instance._state.adding or instance.pk is None:
        instance._acl_pre_save_access_list_id = None
        return
    if update_fields is not None and "access_list" not in update_fields and "access_list_id" not in update_fields:
        instance._acl_pre_save_access_list_id = None
        return
    instance._acl_pre_save_access_list_id = (
        sender._default_manager.using(using)
        .filter(pk=instance.pk)
        .values_list("access_list_id", flat=True)
        .first()
    )


@receiver(post_save, sender=ACLEntry)
def acl_entry_post_save(sender, instance: ACLEntry, raw: bool, **kwargs):
    """ACLEntry 作成・更新時に該当 ACL を再計算する。"""
    prev_acl_id = getattr(instance, "_acl_pre_save_access_list_id", None)
    if hasattr(instance, "_acl_pre_save_access_list_id"):
        delattr(instance, "_acl_pre_save_access_list_id")

    if raw:
        return
    acl_ids = {instance.access_list_id}
    if prev_acl_id is not None:
        acl_ids.add(prev_acl_id)
    AccessListService.handle_signal_acl_ids(acl_ids)


@receiver(post_delete, sender=ACLEntry)
def acl_entry_post_delete(sender, instance: ACLEntry, **kwargs):
    """ACLEntry 削除時に所属していた ACL を再計算する。"""
    AccessListService.handle_signal_acl_ids([instance.access_list_id])


# ======================================================================
# CustomUser シグナル（作成・異動・有効/無効変更・削除）
# ======================================================================


@receiver(pre_save, sender=CustomUser)
def acl_user_pre_save(sender, instance: CustomUser, raw: bool, using, update_fields, **kwargs):
    """保存前の is_active / department_id を記録する（last_login のみの更新等は読み取り省略）。"""
    if raw or instance._state.adding or instance.pk is None:
        instance._acl_pre_save_state = None
        return

    if update_fields is not None:
        uf = set(update_fields)
        if not ({"is_active", "department", "department_id"} & uf):
            instance._acl_pre_save_state = ("skip", None, None)
            return

    row = (
        sender._default_manager.using(using)
        .filter(pk=instance.pk)
        .values_list("is_active", "department_id")
        .first()
    )
    instance._acl_pre_save_state = ("loaded", row[0], row[1]) if row is not None else None


@receiver(post_save, sender=CustomUser)
def acl_user_post_save(sender, instance: CustomUser, created: bool, raw: bool, update_fields, **kwargs):
    """ユーザー作成・部署異動・is_active 変更時に影響 ACL を重複排除・ID 昇順で再計算する。"""
    state = getattr(instance, "_acl_pre_save_state", None)
    if hasattr(instance, "_acl_pre_save_state"):
        delattr(instance, "_acl_pre_save_state")

    if raw:
        return

    if created:
        acl_ids = AccessListService.get_acl_ids_for_user_status_change(instance)
        AccessListService.handle_signal_acl_ids(acl_ids)
        return

    if state is None or state[0] == "skip":
        return

    _, prev_is_active, prev_dept_id = state
    uf = set(update_fields) if update_fields is not None else None

    active_changed = (
        (uf is None or "is_active" in uf)
        and prev_is_active != instance.is_active
    )
    dept_changed = (
        (uf is None or "department" in uf or "department_id" in uf)
        and prev_dept_id != instance.department_id
    )

    if not active_changed and not dept_changed:
        return

    acl_ids = set()
    if active_changed:
        acl_ids |= AccessListService.get_acl_ids_for_user_status_change(instance)
    if dept_changed:
        if prev_dept_id is not None:
            acl_ids |= AccessListService.get_acl_ids_for_department(prev_dept_id)
        if instance.department_id is not None:
            acl_ids |= AccessListService.get_acl_ids_for_department(instance.department_id)

    AccessListService.handle_signal_acl_ids(acl_ids)


@receiver(post_delete, sender=CustomUser)
def acl_user_post_delete(sender, instance: CustomUser, **kwargs):
    """ユーザー削除時に対象 ACLEntry を削除して影響 ACL を再計算する。"""
    user_ct = ContentType.objects.get_for_model(CustomUser)
    qs = ACLEntry.objects.filter(
        is_all_users=False,
        target_content_type=user_ct,
        target_object_id=str(instance.pk),
    )
    with AccessListService.defer_rebuild(non_blocking=False):
        acl_ids = set(qs.values_list("access_list_id", flat=True))
        if acl_ids:
            qs.delete()
            AccessListService.handle_signal_acl_ids(acl_ids)


# ======================================================================
# Department シグナル（親変更・無効化/有効化・削除）
# ======================================================================


@receiver(pre_save, sender=Department)
def acl_department_pre_save(sender, instance: Department, raw: bool, using, update_fields, **kwargs):
    """部署保存前の parent_id / is_active を記録する。"""
    if raw or instance._state.adding or instance.pk is None:
        instance._acl_pre_save_state = None
        return

    if update_fields is not None:
        uf = set(update_fields)
        if not ({"parent", "parent_id", "is_active"} & uf):
            instance._acl_pre_save_state = ("skip", None, None)
            return

    row = (
        sender._default_manager.using(using)
        .filter(pk=instance.pk)
        .values_list("parent_id", "is_active")
        .first()
    )
    instance._acl_pre_save_state = ("loaded", row[0], row[1]) if row is not None else None


@receiver(post_save, sender=Department)
def acl_department_post_save(sender, instance: Department, created: bool, raw: bool, update_fields, **kwargs):
    """部署の親変更（旧親・新親の祖先チェーン）および有効状態変更時に再計算する。"""
    state = getattr(instance, "_acl_pre_save_state", None)
    if hasattr(instance, "_acl_pre_save_state"):
        delattr(instance, "_acl_pre_save_state")

    if raw or created or state is None or state[0] == "skip":
        return

    _, prev_parent_id, prev_is_active = state
    uf = set(update_fields) if update_fields is not None else None

    parent_changed = (
        (uf is None or "parent" in uf or "parent_id" in uf)
        and prev_parent_id != instance.parent_id
    )
    active_changed = (
        (uf is None or "is_active" in uf)
        and prev_is_active != instance.is_active
    )

    if not parent_changed and not active_changed:
        return

    acl_ids = set()
    if parent_changed:
        if prev_parent_id is not None:
            acl_ids |= AccessListService.get_acl_ids_for_department(prev_parent_id)
        if instance.parent_id is not None:
            acl_ids |= AccessListService.get_acl_ids_for_department(instance.parent_id)
    if active_changed:
        acl_ids |= AccessListService.get_acl_ids_for_department(instance.pk)

    AccessListService.handle_signal_acl_ids(acl_ids)


@receiver(pre_delete, sender=Department)
def acl_department_pre_delete(sender, instance: Department, **kwargs):
    """部署削除前に、ACL 使用中・管理者0人になる削除を拒否し、削除後の再計算対象を捕捉する。"""
    AccessListService.validate_department_deletion(instance)
    instance._acl_pre_delete_acl_ids = AccessListService.get_acl_ids_for_department(
        instance.pk
    )


@receiver(post_delete, sender=Department)
def acl_department_post_delete(sender, instance: Department, **kwargs):
    """部署削除後（SET_NULL 反映後）に対象 ACLEntry を削除し、影響 ACL を再計算する。"""
    pre_acl_ids = getattr(instance, "_acl_pre_delete_acl_ids", set())
    if hasattr(instance, "_acl_pre_delete_acl_ids"):
        delattr(instance, "_acl_pre_delete_acl_ids")

    dept_ct = ContentType.objects.get_for_model(Department)
    qs = ACLEntry.objects.filter(
        is_all_users=False,
        target_content_type=dept_ct,
        target_object_id=str(instance.pk),
    )
    with AccessListService.defer_rebuild(non_blocking=False):
        entry_acl_ids = set(qs.values_list("access_list_id", flat=True))
        if entry_acl_ids:
            qs.delete()
        all_acl_ids = set(pre_acl_ids) | entry_acl_ids
        if all_acl_ids:
            AccessListService.handle_signal_acl_ids(all_acl_ids)


# ======================================================================
# UserGroup / メンバー変更シグナル（両方向対応・削除対応）
# ======================================================================


@receiver(m2m_changed, sender=UserGroup.members.through)
def acl_user_group_members_changed(sender, instance, action: str, reverse: bool, pk_set, **kwargs):
    """UserGroup.members の追加・除外・全解除（両方向）時の検証および再計算を行う（§4.2.1 / §6.2）。"""
    if action == "pre_remove":
        if pk_set:
            if isinstance(instance, UserGroup):
                AccessListService.validate_user_group_member_removal(instance, pk_set)
            else:
                for ug_id in sorted(pk_set):
                    AccessListService.validate_user_group_member_removal(
                        ug_id, {instance.pk}
                    )
        return

    if action == "pre_clear":
        if isinstance(instance, UserGroup):
            member_ids = list(instance.members.values_list("pk", flat=True))
            AccessListService.validate_user_group_member_removal(instance, member_ids)
        else:
            ug_ids = list(instance.user_groups.values_list("pk", flat=True))
            for ug_id in sorted(ug_ids):
                AccessListService.validate_user_group_member_removal(
                    ug_id, {instance.pk}
                )
            stack = getattr(instance, "_acl_pre_clear_ug_stack", None)
            if stack is None:
                stack = []
                instance._acl_pre_clear_ug_stack = stack
            stack.append(ug_ids)
        return

    if action in ("post_add", "post_remove"):
        if not pk_set:
            return
        ug_ids = {instance.pk} if isinstance(instance, UserGroup) else set(pk_set)
    elif action == "post_clear":
        if isinstance(instance, UserGroup):
            ug_ids = {instance.pk}
        else:
            stack = getattr(instance, "_acl_pre_clear_ug_stack", None)
            ug_ids = set(stack.pop()) if stack else set()
    else:
        return

    if not ug_ids:
        return

    acl_ids = set()
    for ug_id in ug_ids:
        acl_ids |= AccessListService.get_acl_ids_for_user_group(ug_id)
    AccessListService.handle_signal_acl_ids(acl_ids)


@receiver(pre_delete, sender=UserGroup)
def acl_user_group_pre_delete(sender, instance: UserGroup, **kwargs):
    """UserGroup 削除前に、ACL の行で使用中であれば拒否する（§4.4）。"""
    AccessListService.validate_user_group_deletion(instance)


@receiver(post_delete, sender=UserGroup)
def acl_user_group_post_delete(sender, instance: UserGroup, **kwargs):
    """UserGroup 削除時に対象 ACLEntry を削除して影響 ACL を再計算する。"""
    ug_ct = ContentType.objects.get_for_model(UserGroup)
    qs = ACLEntry.objects.filter(
        is_all_users=False,
        target_content_type=ug_ct,
        target_object_id=str(instance.pk),
    )
    with AccessListService.defer_rebuild(non_blocking=False):
        acl_ids = set(qs.values_list("access_list_id", flat=True))
        if acl_ids:
            qs.delete()
            AccessListService.handle_signal_acl_ids(acl_ids)
