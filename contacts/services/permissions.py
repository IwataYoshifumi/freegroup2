"""Contact / Person の閲覧・所有者ベース編集権限判定。"""

from __future__ import annotations


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def has_person_list_read_access(user, person) -> bool:
    """機能権限を除いた PersonList ACL 閲覧可否を返す（スーパーユーザーは全件）。"""
    if not _is_active_authenticated(user) or person is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    if person.person_list_id is None:
        return False
    from permissions.services import AccessListService

    return person.person_list_id in set(
        AccessListService.accessible_person_list_ids(user)
    )


def can_view_person_via_acl(user, person) -> bool:
    """正規の PersonList ACL による Person 閲覧可否を返す（persons.view_person AND ACL、created_by 特例なし）。"""
    if not _is_active_authenticated(user) or person is None or not user.has_perm("persons.view_person"):
        return False
    return has_person_list_read_access(user, person)


def can_view_contact_via_acl(user, contact) -> bool:
    """正規の PersonList ACL による Contact 閲覧可否を返す（contacts.view_contact AND ACL、created_by 特例なし）。"""
    if (
        not _is_active_authenticated(user)
        or contact is None
        or contact.person_id is None
        or not user.has_perm("contacts.view_contact")
    ):
        return False
    return has_person_list_read_access(user, contact.person)


def can_view_person(user, person) -> bool:
    """Person 詳細画面の閲覧可否（PersonList ACL または配下 Contact.created_by 特例、§8.3.4）。"""
    if can_view_person_via_acl(user, person):
        return True
    if (
        not _is_active_authenticated(user)
        or person is None
        or not user.has_perm("persons.view_person")
    ):
        return False
    return person.contact_set.filter(created_by_id=user.id).exists()


def can_view_contact(user, contact) -> bool:
    """単一 Contact の閲覧可否判定（contacts.view_contact AND (PersonList ACL or created_by 特例)、§8.3.4）。"""
    if (
        not _is_active_authenticated(user)
        or contact is None
        or not user.has_perm("contacts.view_contact")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if contact.created_by_id == user.id:
        return True
    if contact.person_id is None:
        return False
    from permissions.services import AccessListService

    return contact.person.person_list_id in set(
        AccessListService.accessible_person_list_ids(user)
    )


def can_edit_contact(user, contact) -> bool:
    """単一 Contact の編集可否判定（ACL 3-2b：contacts.change_contact AND (created_by 特例 or PersonList ACL/編集範囲)）。"""
    if (
        not _is_active_authenticated(user)
        or contact is None
        or not user.has_perm("contacts.change_contact")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_edit_contact(user, contact)


def can_delete_contact(user, contact) -> bool:
    """単一 Contact の削除可否判定（§4.15：contacts.delete_contact AND PersonList ACL 管理者またはスーパーユーザー、created_by 特例なし）。"""
    if (
        not _is_active_authenticated(user)
        or contact is None
        or contact.person_id is None
        or not user.has_perm("contacts.delete_contact")
    ):
        return False
    from permissions.services import AccessListService

    return AccessListService.can_delete_person_or_contact(user, contact.person)
