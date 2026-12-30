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


def can_edit_contact(user, contact):
    """単一 Contact の編集可否判定（Phase 7 段2-B ＋ 3-2a 見えないデータ編集防止）。"""
    if not _is_active_authenticated(user) or contact is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    # 見えない PersonList に属する他人作成 Contact は edit_all_contacts 保持者でも編集不可
    if contact.created_by_id != user.id:
        if contact.person_id is None:
            return False
        from permissions.services import AccessListService

        if contact.person.person_list_id not in set(
            AccessListService.accessible_person_list_ids(user)
        ):
            return False
    if user.has_perm("contacts.edit_all_contacts"):
        return True
    return contact.created_by_id == user.id or contact.managed_by_id == user.id
