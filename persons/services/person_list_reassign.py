"""パーソンの所属パーソンリスト付け替えサービス（ACL §4.6 / §4.9 / §4.10）。"""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from permissions.services import AccessListService
from persons.models import Person, PersonList


def reassign_person_list(person: Person, new_person_list: PersonList, user) -> Person:
    """パーソンの所属パーソンリストを付け替える（§4.6 / §4.9 / §4.10）。"""
    with transaction.atomic():
        locked_person = (
            Person.objects.select_for_update(of=("self",))
            .select_related("person_list")
            .get(pk=person.pk)
        )
        if locked_person.status != Person.Status.ACTIVE:
            raise ValidationError("アーカイブ済みまたはマージ済みのパーソンのリストは変更できません。")
        if not AccessListService.can_reassign_person_list(user, locked_person):
            raise PermissionDenied("このパーソンのパーソンリストを変更する権限がありません。")
        if new_person_list is None or getattr(new_person_list, "is_disabled", True):
            raise ValidationError("有効なパーソンリストを選択してください。")
        if new_person_list.pk == locked_person.person_list_id:
            raise ValidationError("現在と同じパーソンリストは選択できません。")
        if new_person_list.pk not in set(AccessListService.editable_person_list_ids(user)):
            raise ValidationError("付け替え先のパーソンリストに対する編集権限がありません。")

        old_person_list = locked_person.person_list
        locked_person.person_list = new_person_list
        locked_person.save(update_fields=["person_list", "updated_at"])

        ActionLog.record(
            user=user,
            action="person_list_changed",
            content_object=locked_person,
            object_repr=str(locked_person),
            data={
                "old_person_list_id": str(old_person_list.pk) if old_person_list else None,
                "old_person_list_name": old_person_list.name if old_person_list else "",
                "new_person_list_id": str(new_person_list.pk),
                "new_person_list_name": new_person_list.name,
                "operator_id": str(user.pk),
                "operator_username": user.username,
            },
        )
        return locked_person
