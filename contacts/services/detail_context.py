"""主役 Contact 1 枚分の詳細表示 context を組み立てる共通部品。

ContactDetailView（/contacts/）と active 人物詳細（/persons/ の active+primary 分岐）の
両方から呼ぶ。同一の見た目（contact_detail.html）を「主役 Contact 1 枚」で描くために必要な
context をここに集約し、両画面でコピーせず共有する。

責務の線引き：
  - ここが返すのは「主役 Contact 1 枚分」の従属データのみ。
  - 画面メタ（back / active_app / active_menu / page_title）は各 View の責務＝含めない。
  - パーソン単位で増えるデータ（別肩書リスト・将来の案件等）も含めない。
"""

from accounts.services import is_self_link_email_match
from duplicates.models import DuplicateCandidate, PersonMergeLog
from permissions.services import AccessListService
from persons.models import Person

from ..models import Contact
from ..services.permissions import (
    can_edit_contact,
    can_view_contact_via_acl,
    can_view_person_via_acl,
)


def build_contact_detail_context(contact, user):
    """主役 Contact 1 枚を contact_detail.html で描くための context dict を返す。

    PersonList の正規権限を持たず Contact.created_by 特例のみで閲覧している場合は、
    他人の作成した Contact（他のアクティブコンタクト・inactive 履歴）、重複候補、
    マージログ、previous_person をマスキングして非表示にする（§8.3.4）。
    """
    # モード判定（D-3b §3.2）
    is_primary = contact.status == Contact.Status.PRIMARY
    is_active = contact.status == Contact.Status.ACTIVE
    is_inactive = contact.status == Contact.Status.INACTIVE
    is_editable = (
        contact.status in (Contact.Status.PRIMARY, Contact.Status.ACTIVE)
        and contact.person.status == "active"
        and can_edit_contact(user, contact)
    )

    has_acl_view = can_view_contact_via_acl(
        user, contact
    ) or can_view_person_via_acl(user, contact.person)

    # 他のアクティブコンタクト（D-3b 論点 4 / ACL §8.3.4 マスキング）
    if is_primary:
        other_qs = contact.person.contact_set.filter(status=Contact.Status.ACTIVE)
    elif is_active:
        other_qs = contact.person.contact_set.filter(
            status__in=[Contact.Status.PRIMARY, Contact.Status.ACTIVE]
        ).exclude(pk=contact.pk)
    else:
        other_qs = Contact.objects.none()

    if has_acl_view:
        other_active_contacts = other_qs
    else:
        other_active_contacts = other_qs.filter(created_by_id=user.id)

    # 重複候補・マージログ・previous_person
    if has_acl_view:
        pending_duplicates = DuplicateCandidate.get_pending(contact).select_related(
            "person_a__primary_contact",
            "person_b__primary_contact",
        )
        if not getattr(user, "is_superuser", False):
            accessible_pl_ids = AccessListService.accessible_person_list_ids(user)
            pending_duplicates = pending_duplicates.filter(
                person_a__person_list_id__in=accessible_pl_ids,
                person_b__person_list_id__in=accessible_pl_ids,
            )
        merge_logs = list(
            PersonMergeLog.get_for_person(contact.person).select_related(
                "surviving_person__primary_contact",
                "merged_person__primary_contact",
            )
        )
        PersonMergeLog.attach_display_names(merge_logs)
        previous_person = contact.previous_person
        inactive_contacts = contact.person.get_inactive_contacts().exclude(pk=contact.pk)
    else:
        pending_duplicates = DuplicateCandidate.objects.none()
        merge_logs = []
        previous_person = None
        inactive_contacts = (
            contact.person.get_inactive_contacts()
            .filter(created_by_id=user.id)
            .exclude(pk=contact.pk)
        )

    # 本人紐付けボタン（self-link 専用）の表示条件を出口ガードに揃える。
    # 既存の本人同定基準 is_self_link_email_match を再利用（新規判定は作らない）。
    person = contact.person
    email_match = (
        is_self_link_email_match(user, person) if person else False
    )
    person_active = bool(person and person.status == Person.Status.ACTIVE)

    return {
        "contact": contact,
        "field_confidences": contact.get_field_confidences(),
        "is_editable": is_editable,
        "is_primary": is_primary,
        "is_active": is_active,
        "is_inactive": is_inactive,
        "business_card": contact.business_card,
        "other_active_contacts": other_active_contacts,
        "pending_duplicates": pending_duplicates,
        "merge_logs": merge_logs,
        "previous_person": previous_person,
        "inactive_contacts": inactive_contacts,
        "email_match": email_match,
        "person_active": person_active,
    }
