"""Person の編集・アーカイブ・別肩書追加・削除の権限判定（ACL 3-2b / §4.15 / §6.2）。"""

from __future__ import annotations


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def can_edit_person(user, person) -> bool:
    """パーソン本体を編集できるか判定する（persons.change_person AND ACL 編集範囲）。"""
    if (
        not _is_active_authenticated(user)
        or person is None
        or not user.has_perm("persons.change_person")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_person(user, person)


def can_archive_person(user, person) -> bool:
    """パーソンをアーカイブ・解除できるか判定する（§4.15：パーソンを直せる人）。"""
    return can_edit_person(user, person)


def can_add_additional_role(user, person) -> bool:
    """別肩書を追加できるか判定する（contacts.add_contact AND ACL 編集範囲）。"""
    if (
        not _is_active_authenticated(user)
        or person is None
        or not user.has_perm("contacts.add_contact")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_person(user, person)


def can_assign_tag_to_person(user, person) -> bool:
    """パーソンにタグ付与・解除できるか判定する（tags.assign_tag AND ACL 編集範囲）。"""
    if (
        not _is_active_authenticated(user)
        or person is None
        or not user.has_perm("tags.assign_tag")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_person(user, person)


def can_delete_person(user, person) -> bool:
    """パーソンを削除できるか判定する（§4.15：persons.delete_person AND ACL 管理者またはスーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or person is None
        or not user.has_perm("persons.delete_person")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_delete_person_or_contact(user, person)


def can_reassign_person_list(user, person) -> bool:
    """パーソンの所属パーソンリストを付け替えられるか判定する（§4.6 / §4.10）。"""
    from permissions.services import AccessListService

    return AccessListService.can_reassign_person_list(user, person)
