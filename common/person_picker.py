"""社外の関係者（パーソン）を選ぶ小窓。土台は common/picker_base.py。

使う側は PersonPickerModalView と PersonPickerSearchView を継いで、
get_target（対象と、使える人）、get_rows・apply・saved_response、役割の選択肢を決める。
"""

import uuid

from django.db.models import Q

from common.picker_base import (
    MemberChanges,
    MemberConflict,
    PickerModalView,
    PickerSearchView,
    join_affiliation,
)
from persons.models import Person


def search_person_candidates(user, q: str):
    """
    社外の関係者の候補（user が見られる有効なパーソン）。追加済みの人も含む。

    [性質] 準関数（DB読み取り）
    """
    return (
        Person.objects.visible_for(user)
        .filter(status=Person.Status.ACTIVE)
        .select_related("primary_contact__company")
        .filter(
            Q(primary_contact__first_name__icontains=q)
            | Q(primary_contact__last_name__icontains=q)
            | Q(primary_contact__company__organization__icontains=q)
            | Q(primary_contact__organization__icontains=q)
            | Q(primary_contact__title__icontains=q)
            | Q(primary_contact__email__icontains=q)
        )
        .distinct()
    )


def find_visible_person(user, candidate_id: str):
    """
    追加・主担当に指定されたパーソン。user が見られる有効な人でなければ None。

    [性質] 準関数（DB読み取り）
    """
    try:
        uuid.UUID(candidate_id)
    except (ValueError, TypeError, AttributeError):
        return None
    return (
        Person.objects.visible_for(user)
        .filter(status=Person.Status.ACTIVE, pk=candidate_id)
        .first()
    )


def removed_person_ids(rows: dict, changes: MemberChanges) -> set:
    """
    解除する人の id。解除は人の単位なので、開いたあとに同じ人の行が増えていたら断る。

    [性質] 副作用あり（MemberConflict を raise）
    [入力] rows: {行の id: 行（person_id を持つ）}
    """
    removed_lines = {line.line_id for line in changes.removed}
    person_ids = {rows[line_id].person_id for line_id in removed_lines}
    if any(
        row.person_id in person_ids and line_id not in removed_lines
        for line_id, row in rows.items()
    ):
        raise MemberConflict()
    return person_ids


class PersonPickerModalView(PickerModalView):
    template_name = "person_picker/body.html"
    search_placeholder = "氏名・会社名・役職・メールで検索..."

    def get_rows(self, target):
        """対象に登録済みの行（person・role・memo、主担当がある場合は is_primary）。"""
        raise NotImplementedError

    def can_choose_primary(self, target) -> bool:
        return False

    def get_picker_context(self, target) -> dict:
        rows = list(self.get_rows(target))
        visible_ids = set(
            Person.objects.visible_for(self.request.user)
            .filter(pk__in=[row.person_id for row in rows], status=Person.Status.ACTIVE)
            .values_list("pk", flat=True)
        )
        members = {}
        primary_id = ""
        for row in rows:
            person = row.person
            member = members.setdefault(
                row.person_id,
                {
                    "candidate_id": str(row.person_id),
                    "name": person.display_name,
                    "affiliation": join_affiliation(
                        person.effective_company_name, person.effective_department
                    ),
                    "is_inactive": person.status != Person.Status.ACTIVE,
                    "is_primary": False,
                    "can_be_primary": row.person_id in visible_ids,
                    "lines": [],
                },
            )
            if getattr(row, "is_primary", False):
                member["is_primary"] = True
                primary_id = str(row.person_id)
            member["lines"].append(
                {"id": str(row.pk), "role": getattr(row, "role", ""), "memo": getattr(row, "memo", "")}
            )
        context = super().get_picker_context(target)
        context.update(
            members=list(members.values()),
            primary_id=primary_id,
            can_choose_primary=self.can_choose_primary(target),
        )
        return context


class PersonPickerSearchView(PickerSearchView):
    def search(self, target, q: str):
        return search_person_candidates(self.request.user, q)

    def candidate_data(self, target, person) -> dict:
        return {
            "id": str(person.pk),
            "name": person.display_name,
            "affiliation": join_affiliation(
                person.effective_company_name, person.effective_department
            ),
            # 同じ名前を見分けるためのメール。パーソンの一覧で見られる人（＝候補）の代表コンタクトの分だけ
            "email": person.primary_contact.email if person.primary_contact else "",
        }
