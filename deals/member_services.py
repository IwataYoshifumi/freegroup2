"""案件関係者（社外・社内）の候補の検索と、小窓からのまとめての保存。

候補と追加できる人の条件は、専用の管理画面と同じもの（管理画面もここを使う）。
"""

import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q

from common.archive import ensure_not_archived
from common.people_editor import MemberChanges, MemberConflict
from deals.models import Deal, DealUser
from deals.permissions import can_reassign_deal_primary_person
from deals.services import add_deal_person, delete_deal_person, reassign_deal_primary_person
from permissions.migration_audit import eligible_active_user_q
from permissions.services import AccessListService
from persons.models import Person

OWNER_NOT_MEMBER_MESSAGE = "案件オーナーは、案件関係者（社内）に追加できません。"

DENIED_USER_MESSAGE = (
    "この案件リストの閲覧権限がないため追加できません。リストの管理者にACLへの追加を依頼してください。"
)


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


def search_user_candidates(deal: Deal, q: str):
    """
    社内の関係者の候補（案件リストを閲覧できる有効ユーザー）。追加済みの人も含む。

    [性質] 準関数（DB読み取り）
    """
    return _search_active_users(
        AccessListService.deal_list_viewer_user_ids(deal.deal_list), q
    )


def search_owner_candidates(deal: Deal, q: str):
    """
    案件オーナーの変更先の候補（案件リストの編集者以上の有効ユーザー）。今のオーナーも含む。

    [性質] 準関数（DB読み取り）
    """
    return _search_active_users(
        AccessListService.deal_list_editor_user_ids(deal.deal_list), q
    )


def _search_active_users(user_ids, q: str):
    """[性質] 準関数（DB読み取り）"""
    return (
        get_user_model()
        .objects.filter(eligible_active_user_q(), pk__in=user_ids)
        .select_related("person__primary_contact", "department")
        .order_by("username")
        .filter(
            Q(username__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(email__icontains=q)
            | Q(person__primary_contact__full_name__icontains=q)
            | Q(person__primary_contact__last_name__icontains=q)
            | Q(person__primary_contact__first_name__icontains=q)
            | Q(person__contact__full_name__icontains=q)
            | Q(person__contact__last_name__icontains=q)
            | Q(person__contact__first_name__icontains=q)
        )
        .distinct()
    )


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def _lock_deal(deal: Deal) -> Deal:
    locked = (
        Deal.objects.select_for_update(of=("self",))
        .select_related("deal_list")
        .get(pk=deal.pk)
    )
    ensure_not_archived(locked)
    return locked


def _check_unchanged(rows: dict, lines: list, current_values) -> None:
    """変える行・外す行が、小窓を開いた時のままかを確かめる。"""
    for line in lines:
        row = rows.get(line.line_id)
        if row is None or current_values(row) != line.original:
            raise MemberConflict()


@transaction.atomic
def apply_deal_person_changes(deal: Deal, user, changes: MemberChanges) -> None:
    """
    社外の関係者の追加・変更・解除・主担当の付け替えを、まとめて保存する。

    [性質] 副作用あり（DB書込）。1 件でも不正なら例外を送出し、何も保存しない
    [入力] user は、案件を編集できることを呼ぶ側で確認した人
    """
    locked = _lock_deal(deal)
    rows = {str(row.pk): row for row in locked.deal_persons.all()}
    _check_unchanged(
        rows,
        [*changes.updated, *changes.removed],
        lambda row: {"role": row.role, "memo": row.memo},
    )

    removed_ids = {line.line_id for line in changes.removed}
    removed_person_ids = {rows[line_id].person_id for line_id in removed_ids}
    # 解除は人の単位。開いたあとに同じ人の行が増えていたら、消さない
    if any(
        row.person_id in removed_person_ids and line_id not in removed_ids
        for line_id, row in rows.items()
    ):
        raise MemberConflict()

    for line in changes.updated:
        row = rows[line.line_id]
        row.role = line.values["role"]
        row.memo = line.values["memo"].strip()
        row.full_clean()
        row.save(update_fields=["role", "memo"])

    visible = Person.objects.visible_for(user).filter(status=Person.Status.ACTIVE)
    for candidate_id, values in changes.added:
        person = visible.filter(pk=candidate_id).first() if _is_uuid(candidate_id) else None
        if person is None:
            raise ValidationError("追加できないパーソンが含まれています。")
        add_deal_person(locked, person, role=values["role"], memo=values["memo"].strip())

    if changes.primary is not None:
        if not can_reassign_deal_primary_person(user, locked):
            raise PermissionDenied("主担当を変える権限がありません。")
        current = locked.deal_persons.filter(is_primary=True).first()
        if str(current.person_id if current else "") != changes.original_primary:
            raise MemberConflict()
        person = visible.filter(pk=changes.primary).first() if _is_uuid(changes.primary) else None
        if person is None or not locked.deal_persons.filter(person=person).exists():
            raise ValidationError("主担当にできないパーソンです。")
        reassign_deal_primary_person(locked, person, user)

    for person_id in removed_person_ids:
        try:
            delete_deal_person(locked, person_id)
        except ValueError as exc:
            raise ValidationError(str(exc))


@transaction.atomic
def apply_deal_user_changes(deal: Deal, changes: MemberChanges) -> None:
    """
    社内の関係者の追加・変更・解除を、まとめて保存する。

    [性質] 副作用あり（DB書込）。1 件でも不正なら例外を送出し、何も保存しない
    """
    locked = _lock_deal(deal)
    rows = {str(row.pk): row for row in locked.deal_users.all()}
    _check_unchanged(
        rows,
        [*changes.updated, *changes.removed],
        lambda row: {"role": row.role, "memo": row.memo, "can_edit": "1" if row.can_edit else "0"},
    )

    for line in changes.updated:
        row = rows[line.line_id]
        row.role = line.values["role"]
        row.memo = line.values["memo"].strip()
        row.can_edit = line.values["can_edit"] == "1"
        row.full_clean()
        row.save(update_fields=["role", "memo", "can_edit"])

    User = get_user_model()
    for candidate_id, values in changes.added:
        target = (
            User.objects.filter(eligible_active_user_q(), pk=int(candidate_id)).first()
            if candidate_id.isdecimal()
            else None
        )
        if target is None or not AccessListService.can_add_deal_participant(locked, target):
            raise ValidationError(DENIED_USER_MESSAGE)
        if target.pk == locked.owner_id:
            raise ValidationError(OWNER_NOT_MEMBER_MESSAGE)
        if locked.deal_users.filter(user=target).exists():
            raise ValidationError(f"{target.display_name} さんはすでに登録されています。")
        row = DealUser(
            deal=locked,
            user=target,
            role=values["role"],
            memo=values["memo"].strip(),
            can_edit=values["can_edit"] == "1",
        )
        row.full_clean()
        row.save()

    for line in changes.removed:
        rows[line.line_id].delete()
