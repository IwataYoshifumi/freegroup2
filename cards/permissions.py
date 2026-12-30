"""名刺・元画像の閲覧権限判定（ACL 設計方針 §8.3.1 / §8.3.2 / §8.3.3 / §8.3.4）。"""

from __future__ import annotations

from cards.models import BusinessCard, OriginalImage
from contacts.services.permissions import can_view_contact


def can_view_original_image(user, original: OriginalImage | None) -> bool:
    """元画像の閲覧可否を判定する（cards.view_originalimage AND アップロード者 or スーパーユーザー）。"""
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
        or original is None
        or not user.has_perm("cards.view_originalimage")
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return original.user_id == user.id


def can_view_business_card(user, card: BusinessCard | None) -> bool:
    """名刺単体の閲覧可否を判定する（cards.view_businesscard AND Contact 継承 or 元画像アップロード者）。

    Contact ありの名刺は Contact の可視判定（PersonList ACL または Contact.created_by 特例）に委譲し、
    cards.view_businesscard と contacts.view_contact が別々の場合でも cards.view_businesscard を
    入口の機能権限として要求しつつデータ範囲を一致させる（§8.3.1 / §8.3.4）。
    Contact なしの名刺は元画像のアップロード者（またはスーパーユーザー）のみ（§8.3.2）。
    """
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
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
    return card.original_image.user_id == user.id
