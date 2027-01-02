"""案件関係者（社外・社内）の候補の検索と、小窓からのまとめての保存。

候補と追加できる人の条件は、専用の管理画面と同じもの（管理画面もここを使う）。
"""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from common.archive import ensure_not_archived
from common.person_picker import find_visible_person, removed_person_ids, search_person_candidates
from common.picker_base import MemberChanges, MemberConflict, check_unchanged
from common.user_picker import find_eligible_user, search_active_users
from deals.models import Deal, DealUser
from deals.permissions import can_reassign_deal_primary_person
from deals.services import add_deal_person, delete_deal_person, reassign_deal_primary_person
from permissions.services import AccessListService

OWNER_NOT_MEMBER_MESSAGE = "案件オーナーは、案件関係者（社内）に追加できません。"

DENIED_USER_MESSAGE = (
    "この案件リストの閲覧権限がないため追加できません。リストの管理者にACLへの追加を依頼してください。"
)


def search_user_candidates(deal: Deal, q: str):
    """
    社内の関係者の候補（案件リストを閲覧できる有効ユーザー）。追加済みの人も含む。

    [性質] 準関数（DB読み取り）
    """
    return search_active_users(
        AccessListService.deal_list_viewer_user_ids(deal.deal_list), q
    )


def search_owner_candidates(deal: Deal, q: str):
    """
    案件オーナーの変更先の候補（案件リストの編集者以上の有効ユーザー）。今のオーナーも含む。

    [性質] 準関数（DB読み取り）
    """
    return search_active_users(
        AccessListService.deal_list_editor_user_ids(deal.deal_list), q
    )


def _lock_deal(deal: Deal) -> Deal:
    locked = (
        Deal.objects.select_for_update(of=("self",))
        .select_related("deal_list")
        .get(pk=deal.pk)
    )
    ensure_not_archived(locked)
    return locked


@transaction.atomic
def apply_deal_person_changes(deal: Deal, user, changes: MemberChanges) -> None:
    """
    社外の関係者の追加・変更・解除・主担当の付け替えを、まとめて保存する。

    [性質] 副作用あり（DB書込）。1 件でも不正なら例外を送出し、何も保存しない
    [入力] user は、案件を編集できることを呼ぶ側で確認した人
    """
    locked = _lock_deal(deal)
    rows = {str(row.pk): row for row in locked.deal_persons.all()}
    check_unchanged(
        rows,
        [*changes.updated, *changes.removed],
        lambda row: {"role": row.role, "memo": row.memo},
    )

    removed = removed_person_ids(rows, changes)

    for line in changes.updated:
        row = rows[line.line_id]
        row.role = line.values["role"]
        row.memo = line.values["memo"].strip()
        row.full_clean()
        row.save(update_fields=["role", "memo"])

    for candidate_id, values in changes.added:
        person = find_visible_person(user, candidate_id)
        if person is None:
            raise ValidationError("追加できないパーソンが含まれています。")
        add_deal_person(locked, person, role=values["role"], memo=values["memo"].strip())

    if changes.primary is not None:
        if not can_reassign_deal_primary_person(user, locked):
            raise PermissionDenied("主担当を変える権限がありません。")
        current = locked.deal_persons.filter(is_primary=True).first()
        if str(current.person_id if current else "") != changes.original_primary:
            raise MemberConflict()
        person = find_visible_person(user, changes.primary)
        if person is None or not locked.deal_persons.filter(person=person).exists():
            raise ValidationError("主担当にできないパーソンです。")
        reassign_deal_primary_person(locked, person, user)

    for person_id in removed:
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
    check_unchanged(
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

    for candidate_id, values in changes.added:
        target = find_eligible_user(candidate_id)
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
