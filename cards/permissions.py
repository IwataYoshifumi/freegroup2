"""名刺・元画像の閲覧・編集・担当者変更・画像配信の権限判定（ACL 設計方針 §8.3.1〜§8.3.4 / §8.3.7）。"""

from __future__ import annotations

from cards.models import BusinessCard, OriginalImage
from contacts.services.permissions import can_edit_contact, can_view_contact


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def can_view_original_image(user, original: OriginalImage | None) -> bool:
    """元画像・OCR JSON・DebugMask の閲覧可否（cards.view_originalimage AND アップロード者 or owner or スーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or original is None
        or not user.has_perm("cards.view_originalimage")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return original.user_id == user.id or original.owner_id == user.id


def can_edit_original_image(user, original: OriginalImage | None) -> bool:
    """元画像の変更可否（cards.change_originalimage AND アップロード者 or owner or スーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or original is None
        or not user.has_perm("cards.change_originalimage")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return original.user_id == user.id or original.owner_id == user.id


def can_reassign_original_owner(user, original: OriginalImage | None) -> bool:
    """元画像の担当者（owner）変更可否（§4.14.1 / §8.3.3：現 owner 本人またはスーパーユーザー）。"""
    if not _is_active_authenticated(user) or original is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.has_perm("cards.view_originalimage") and original.owner_id == user.id


def can_delete_original_image(user, original: OriginalImage | None) -> bool:
    """元画像の削除可否（§4.15：cards.delete_originalimage AND 現 owner or スーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or original is None
        or not user.has_perm("cards.delete_originalimage")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return original.owner_id == user.id


def can_view_business_card(user, card: BusinessCard | None) -> bool:
    """名刺単体の閲覧可否を判定する（cards.view_businesscard AND Contact 継承 or 元画像アップロード者・owner）。

    Contact なしの名刺は元画像のアップロード者・owner（またはスーパーユーザー）のみ（§8.3.2）。
    """
    if (
        not _is_active_authenticated(user)
        or card is None
        or not user.has_perm("cards.view_businesscard")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    contact = getattr(card, "contact", None)
    if contact is not None:
        if contact.created_by_id == user.id:
            return True
        if contact.person_id is None:
            return False
        from permissions.services import AccessListService

        return contact.person.person_list_id in set(
            AccessListService.accessible_person_list_ids(user)
        )
    return (
        card.original_image.user_id == user.id
        or card.original_image.owner_id == user.id
    )


def can_view_card_image(user, card: BusinessCard | None) -> bool:
    """名刺切り抜き画像の配信可否を判定する（§8.3.1 / §8.3.2 / §8.3.4 / §8.3.7）。

    - Contact あり：その Contact を閲覧できる人（cards.view_businesscard は追加必須にしない）。
    - Contact なし：元画像のアップロード者・owner・スーパーユーザー＋cards.view_businesscard。
    """
    if not _is_active_authenticated(user) or card is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    contact = getattr(card, "contact", None)
    if contact is not None:
        return can_view_contact(user, contact)
    return can_view_business_card(user, card)


def can_edit_business_card(user, card: BusinessCard | None) -> bool:
    """名刺の変更可否を判定する（cards.change_businesscard AND 未リンクなら元画像アップロード者・owner、Contact ありは Contact 編集権限）。"""
    if (
        not _is_active_authenticated(user)
        or card is None
        or not user.has_perm("cards.change_businesscard")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    contact = getattr(card, "contact", None)
    if contact is not None:
        from permissions.services import AccessListService

        return user.has_perm("contacts.change_contact") and AccessListService.can_edit_contact(
            user, contact
        )
    return (
        card.original_image.user_id == user.id
        or card.original_image.owner_id == user.id
    )


def can_delete_business_card(user, card: BusinessCard | None) -> bool:
    """名刺の削除可否を判定する（Contact あり：パーソンリスト ACL 管理者 or スーパーユーザー、未リンク：元画像アップロード者・owner or スーパーユーザー）。"""
    if (
        not _is_active_authenticated(user)
        or card is None
        or not user.has_perm("cards.delete_businesscard")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    contact = getattr(card, "contact", None)
    if contact is not None:
        if contact.person_id is None:
            return False
        from permissions.services import AccessListService

        return AccessListService.can_delete_person_or_contact(user, contact.person)
    return (
        card.original_image.owner_id == user.id
        or card.original_image.user_id == user.id
    )
