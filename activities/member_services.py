"""活動報告の関係者（社外・社内）の、保存の決まり。

詳細画面の小窓（activities/member_views.py）と、登録手順の社外の一括編集で使う。
追加と解除は activities/services.py の処理（アーカイブ中・重複・閲覧権限の確認つき）を呼ぶ。
"""

from django.core.exceptions import ValidationError
from django.db import transaction

from activities.models import Activity
from activities.services import (
    add_activity_person,
    add_activity_user,
    delete_activity_person,
    delete_activity_user,
)
from common.archive import ensure_not_archived
from common.person_picker import find_visible_person, removed_person_ids
from common.picker_base import MemberChanges, check_unchanged
from common.user_picker import find_eligible_user
from deals.models import PersonRole
from permissions.services import AccessListService

EXECUTOR_NOT_MEMBER_MESSAGE = "実施者本人を社内関係者に追加することはできません。"


def get_effective_list_label(activity: Activity) -> str:
    """
    活動に効いているアクセスリストの呼び名（活動→案件→キャンペーンの順）。なければ空。

    [性質] 準関数（DB読み取り）
    """
    if activity.activity_list_id is not None:
        return f"活動リスト「{activity.activity_list.name}」"
    if activity.deal_id is not None and activity.deal.deal_list_id is not None:
        return f"案件リスト「{activity.deal.deal_list.name}」"
    if activity.campaign_id is not None and activity.campaign.campaign_list_id is not None:
        return f"キャンペーンリスト「{activity.campaign.campaign_list.name}」"
    return ""


def _lock_activity(activity: Activity) -> Activity:
    locked = Activity.objects.select_for_update(of=("self",)).get(pk=activity.pk)
    ensure_not_archived(locked)
    return locked


@transaction.atomic
def apply_activity_person_changes(activity: Activity, user, changes: MemberChanges) -> None:
    """
    社外の関係者の追加・変更・解除を、まとめて保存する。

    [性質] 副作用あり（DB書込）。1 件でも不正なら例外を送出し、何も保存しない
    [入力] user は、活動を編集できることを呼ぶ側で確認した人
    """
    locked = _lock_activity(activity)
    rows = {str(row.pk): row for row in locked.activity_persons.all()}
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
        add_activity_person(locked, person, role=values["role"], memo=values["memo"].strip())

    for person_id in removed:
        delete_activity_person(locked, person_id)


@transaction.atomic
def apply_activity_user_changes(activity: Activity, changes: MemberChanges) -> None:
    """
    社内関係者の追加・変更・解除を、まとめて保存する。

    [性質] 副作用あり（DB書込）。1 件でも不正なら例外を送出し、何も保存しない
    """
    locked = _lock_activity(activity)
    rows = {str(row.pk): row for row in locked.activity_users.all()}
    check_unchanged(
        rows,
        [*changes.updated, *changes.removed],
        lambda row: {"role": row.role, "memo": row.memo},
    )

    for line in changes.updated:
        row = rows[line.line_id]
        row.role = line.values["role"]
        row.memo = line.values["memo"].strip()
        row.full_clean()
        row.save(update_fields=["role", "memo"])

    for candidate_id, values in changes.added:
        target = find_eligible_user(candidate_id)
        if target is None or not AccessListService.can_add_activity_participant(locked, target):
            raise ValidationError(
                "この活動の実効リストの閲覧権限がないため追加できません。リストの管理者にACLへの追加を依頼してください。"
            )
        if target.pk == locked.user_id:
            raise ValidationError(EXECUTOR_NOT_MEMBER_MESSAGE)
        if locked.activity_users.filter(user=target).exists():
            raise ValidationError(f"{target.display_name} さんはすでに登録されています。")
        add_activity_user(locked, target, role=values["role"], memo=values["memo"].strip())

    for line in changes.removed:
        delete_activity_user(locked, rows[line.line_id].pk)


@transaction.atomic
def bulk_update_activity_persons(activity: Activity, post) -> int:
    """
    登録手順の社外の一括編集を保存する。アーカイブ済みの活動は断る。

    [性質] 副作用あり（DB書込）
    [入力] post: request.POST（person_<行の id>_exists・_role・_memo）
    [出力] 保存した行の数
    """
    locked = _lock_activity(activity)
    updated_count = 0
    for row in locked.activity_persons.all():
        if f"person_{row.id}_exists" not in post:
            continue
        new_role = post.get(f"person_{row.id}_role")
        if new_role in dict(PersonRole.choices):
            row.role = new_role
        memo_key = f"person_{row.id}_memo"
        if memo_key in post:
            row.memo = post.get(memo_key, "").strip()
        row.full_clean()
        row.save()
        updated_count += 1
    return updated_count
