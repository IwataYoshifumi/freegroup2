from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from actionlogs.models import ActionLog
from common.archive import ARCHIVED_OPERATION_ERROR, ensure_not_archived
from deals.models import Deal, DealList, DealPerson, PersonRole
from permissions.services import AccessListService
from deals.permissions import (
    can_approve_deal,
    can_archive_deal,
    can_edit_deal,
    can_reassign_deal_owner,
    can_reassign_deal_primary_person,
    can_view_deal,
    visible_deals_for,
)
from persons.models import Person

DEAL_CLOSED_STAGE_VALUES = {Deal.Stage.WON, Deal.Stage.LOST}

ensure_deal_not_archived = ensure_not_archived


@dataclass
class GroupedPersonDisplay:
    """画面表示用に同一 Person の複数関係行を 1 人分にまとめた結果（仕様書 v1.16 §8.2）。"""

    person: Person
    person_id: object
    rows: list
    representative: object
    roles: list[str]
    role_labels: list[str]
    role_display: str
    memos: list[str]
    memo_display: str
    is_primary: bool


def group_persons_for_display(rows) -> list[GroupedPersonDisplay]:
    """同一 person_id の DealPerson / ActivityPerson 複数行を 1 人分にまとめて返す（仕様書 v1.16 §8.2）。

    - 役割：表示名を重複を除いて「、」で連結
    - メモ：空でないものを改行で連結
    - 主担当：いずれかの行が is_primary=True なら True
    """
    grouped: dict = {}
    for row in rows:
        pid = row.person_id
        if pid not in grouped:
            grouped[pid] = []
        grouped[pid].append(row)

    results: list[GroupedPersonDisplay] = []
    for pid, group_rows in grouped.items():
        representative = next(
            (r for r in group_rows if getattr(r, "previous_person_id", None) is None),
            group_rows[0],
        )
        roles: list[str] = []
        role_labels: list[str] = []
        memos: list[str] = []
        for r in group_rows:
            if r.role not in roles:
                roles.append(r.role)
                role_labels.append(r.get_role_display())
            memo_text = (r.memo or "").strip()
            if memo_text:
                memos.append(memo_text)
        results.append(
            GroupedPersonDisplay(
                person=representative.person,
                person_id=pid,
                rows=group_rows,
                representative=representative,
                roles=roles,
                role_labels=role_labels,
                role_display="、".join(role_labels),
                memos=memos,
                memo_display="\n".join(memos),
                is_primary=any(getattr(r, "is_primary", False) for r in group_rows),
            )
        )
    return results


def get_deal_person_row(deal: Deal, person: Person) -> DealPerson | None:
    """(deal, person) に一致する DealPerson 行を 1 件返す（仕様書 v1.16 §2.6.1）。

    Person マージで同じ人が 2 件並んでいる場合でも MultipleObjectsReturned を起こさず、
    previous_person が空の行を優先し、なければ created_at 順の先頭行を返す。
    """
    rows = deal.deal_persons.filter(person=person)
    return (
        rows.filter(previous_person__isnull=True).first()
        or rows.order_by("created_at").first()
    )


def create_deal_with_primary_person(
    deal: Deal,
    primary_person: Person,
    user,
    role: str = PersonRole.CONTACT_WINDOW,
) -> Deal:
    """案件新規作成時、主担当となる DealPerson（is_primary=True）を同一トランザクションで作成する（仕様書 v1.16 §2.6.1）。"""
    if primary_person is None or primary_person.status != Person.Status.ACTIVE:
        raise ValidationError("有効（通常）状態のパーソンを指定してください。")

    with transaction.atomic():
        deal.created_by = user
        if not deal.updated_by_id:
            deal.updated_by = user
        deal.save()
        DealPerson.objects.create(
            deal=deal,
            person=primary_person,
            role=role,
            is_primary=True,
        )
    return deal


def add_deal_person(
    deal: Deal,
    person: Person,
    role: str = PersonRole.CONTACT_WINDOW,
    memo: str = "",
) -> DealPerson:
    """案件関係者を手動追加する（previous_person の有無を問わず全行で重複チェック、active のみ許可）。"""
    if person is None or person.status != Person.Status.ACTIVE:
        raise ValidationError("有効（通常）状態のパーソン以外は追加できません。")

    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_not_archived(locked_deal)
        if locked_deal.deal_persons.filter(person=person).exists():
            raise ValidationError("この相手方はすでに登録されています。")

        deal_person = DealPerson(
            deal=locked_deal,
            person=person,
            role=role,
            memo=memo,
        )
        deal_person.full_clean()
        deal_person.save()
        return deal_person


def delete_deal_person(deal_or_row, person_or_user=None, user=None) -> int:
    """案件から指定した人の DealPerson 行をすべて削除する（仕様書 v1.16 §2.6.1 / §8.2）。

    同じ人の行が複数ある場合は全行を削除する。
    ただし、そのうち 1 行でも is_primary=True（主担当）が含まれる場合は
    1 行も削除せずに ValueError で拒否する。操作ログは残さない。
    """
    if isinstance(deal_or_row, DealPerson):
        deal = deal_or_row.deal
        person_id = deal_or_row.person_id
    else:
        deal = deal_or_row
        person_id = person_or_user.id if isinstance(person_or_user, Person) else person_or_user

    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_not_archived(locked_deal)
        rows = list(locked_deal.deal_persons.filter(person_id=person_id))
        if any(row.is_primary for row in rows):
            raise ValueError(
                "主担当の相手方は削除できません。"
                "先に別の相手方を主担当に指定してから削除してください。"
            )
        for row in rows:
            row.delete()
        return len(rows)


def close_deal(deal: Deal, stage: str, user, closed_at=None, lost_reason="") -> Deal:
    """案件をクローズ（受注/失注）状態へ遷移させる（仕様書 §2.5）。"""
    if stage not in DEAL_CLOSED_STAGE_VALUES:
        raise ValueError("close_deal() は won/lost への遷移専用です。")

    if closed_at is None:
        closed_at = timezone.localdate()

    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_not_archived(locked_deal)
        old_stage = locked_deal.stage
        locked_deal.stage = stage
        locked_deal.closed_at = closed_at
        locked_deal.lost_reason = lost_reason if stage == Deal.Stage.LOST else ""
        locked_deal.updated_by = user
        locked_deal.clean()
        locked_deal.save(update_fields=["stage", "closed_at", "lost_reason", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="stage_changed",
            content_object=locked_deal,
            object_repr=locked_deal.name,
            data={"from_stage": old_stage, "to_stage": stage},
        )
        return locked_deal


def reassign_deal_owner(deal: Deal, new_owner, user) -> Deal:
    """案件担当者（owner）を変更する（仕様書 §2.6, ACL §4.14.1）。"""
    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_not_archived(locked_deal)
        if not getattr(new_owner, "is_active", False):
            raise ValidationError("新しい案件オーナーが有効ユーザーではありません。")
        from permissions.migration_audit import is_roleless_active_user

        if is_roleless_active_user(new_owner):
            raise ValidationError("ロールが設定されていないユーザーは新しい案件オーナーに指定できません。")
        if locked_deal.deal_list_id and not AccessListService.is_user_deal_list_editor_or_admin(
            locked_deal.deal_list, new_owner
        ):
            raise ValidationError(
                "新しい案件オーナーはこの案件リストの編集者以上である必要があります。"
            )
        old_owner = locked_deal.owner
        old_owner_id = locked_deal.owner_id

        # new_owner が既存の DealUser なら重複防止のため削除
        locked_deal.deal_users.filter(user=new_owner).delete()

        locked_deal.owner = new_owner
        locked_deal.updated_by = user
        locked_deal.save(update_fields=["owner", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="owner_changed",
            content_object=locked_deal,
            object_repr=locked_deal.name,
            data={
                "target_type": "deal",
                "target_id": str(locked_deal.pk),
                "target_name": locked_deal.name,
                "old_owner_id": str(old_owner_id) if old_owner_id else None,
                "old_owner_username": old_owner.username if old_owner else None,
                "new_owner_id": str(new_owner.id),
                "new_owner_username": new_owner.username,
            },
        )
        return locked_deal


def reassign_deal_list(deal: Deal, new_deal_list: DealList, user) -> Deal:
    """案件の所属案件リストを付け替える（ACL §4.5 / §4.9 / §4.10）。"""
    with transaction.atomic():
        locked_deal = (
            Deal.objects.select_for_update(of=("self",))
            .select_related("deal_list")
            .get(pk=deal.pk)
        )
        ensure_not_archived(locked_deal)
        if not AccessListService.can_reassign_deal_list(user, locked_deal):
            raise PermissionDenied("この案件の案件リストを変更する権限がありません。")
        if new_deal_list is None or getattr(new_deal_list, "is_disabled", True):
            raise ValidationError("有効な案件リストを選択してください。")
        if new_deal_list.pk == locked_deal.deal_list_id:
            raise ValidationError("現在と同じ案件リストは選択できません。")
        if new_deal_list.pk not in set(AccessListService.editable_deal_list_ids(user)):
            raise ValidationError("付け替え先の案件リストに対する編集権限がありません。")

        old_deal_list = locked_deal.deal_list
        locked_deal.deal_list = new_deal_list
        locked_deal.updated_by = user
        locked_deal.save(update_fields=["deal_list", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="deal_list_changed",
            content_object=locked_deal,
            object_repr=locked_deal.name,
            data={
                "old_deal_list_id": str(old_deal_list.pk) if old_deal_list else None,
                "old_deal_list_name": old_deal_list.name if old_deal_list else "",
                "new_deal_list_id": str(new_deal_list.pk),
                "new_deal_list_name": new_deal_list.name,
                "operator_id": str(user.pk),
                "operator_username": user.username,
            },
        )
        return locked_deal


def reassign_deal_primary_person(deal: Deal, new_person: Person, user) -> Deal:
    """相手方の主担当（DealPerson.is_primary）を変更する（仕様書 v1.16 §2.6.1）。"""
    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_not_archived(locked_deal)
        old_primary = locked_deal.deal_persons.filter(is_primary=True).first()
        old_primary_person_id = old_primary.person_id if old_primary else None

        if old_primary is not None and old_primary.person_id == new_person.id:
            return locked_deal

        if old_primary is not None:
            old_primary.is_primary = False
            old_primary.save(update_fields=["is_primary"])

        new_dp = get_deal_person_row(locked_deal, new_person)
        if new_dp is None:
            if new_person.status != Person.Status.ACTIVE:
                raise ValidationError("無効（アーカイブ済み・マージ済み）のパーソンは登録できません。")
            DealPerson.objects.create(
                deal=locked_deal,
                person=new_person,
                is_primary=True,
                role=PersonRole.DECISION_MAKER,
            )
        else:
            new_dp.is_primary = True
            new_dp.save(update_fields=["is_primary"])

        locked_deal.updated_by = user
        locked_deal.save(update_fields=["updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="primary_person_changed",
            content_object=locked_deal,
            object_repr=locked_deal.name,
            data={
                "old_primary_person_id": str(old_primary_person_id) if old_primary_person_id else None,
                "new_primary_person_id": str(new_person.id),
            },
        )
        return locked_deal


def archive_deal(deal: Deal, user) -> Deal:
    """案件をアーカイブする（仕様書 §7.1）。"""
    with transaction.atomic():
        deal.is_archived = True
        deal.updated_by = user
        deal.save(update_fields=["is_archived", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="deal_archived",
            content_object=deal,
            object_repr=deal.name,
            data={"deal_id": str(deal.id)},
        )
        return deal


def unarchive_deal(deal: Deal, user) -> Deal:
    """案件のアーカイブを解除する（archive_deal と対）。"""
    with transaction.atomic():
        deal.is_archived = False
        update_fields = ["is_archived", "updated_by", "updated_at"]
        if not deal.stage:
            deal.stage = Deal.Stage.INITIAL_MEETING
            update_fields.append("stage")
        deal.updated_by = user
        deal.save(update_fields=update_fields)

        ActionLog.record(
            user=user,
            action="deal_unarchived",
            content_object=deal,
            object_repr=deal.name,
            data={"deal_id": str(deal.id)},
        )
        return deal


def change_deal_stage(deal: Deal, stage: str, user) -> Deal:
    """オープンなステージ間で案件ステージを変更する（見積書DB仕様書 §11.1 / 付録A.7）。"""
    open_stage_values = {s for s, _label in Deal.Stage.active_choices()}
    if stage not in open_stage_values:
        raise ValueError(
            "change_deal_stage() はオープンなステージ間の遷移専用です（受注・失注は close_deal を使用してください）。"
        )
    if not user or not user.is_authenticated or not can_edit_deal(user, deal):
        raise PermissionDenied("この案件を編集する権限がありません。")

    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_deal_not_archived(locked_deal)
        if locked_deal.stage in DEAL_CLOSED_STAGE_VALUES:
            raise ValueError("受注・失注済みの案件のステージは変更できません。")

        old_stage = locked_deal.stage
        locked_deal.stage = stage
        locked_deal.updated_by = user
        locked_deal.clean()
        locked_deal.save(update_fields=["stage", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="stage_changed",
            content_object=locked_deal,
            object_repr=locked_deal.name,
            data={"from_stage": old_stage, "to_stage": stage},
        )
        return locked_deal


def apply_won_quotations_to_deal_amount(deal: Deal, user) -> Deal:
    """案件に紐づく円建て受注見積（won）の税抜合計の和を案件金額に反映する。

    - 受注（won）のみを対象とし、下書き・確定・提出済・改訂済・失注・取消は除外する。
    - is_archived=True の見積も件別集計（build_deal_quotation_summary）と同様に集計対象に含める。
    - 異通貨を無言合算しないため currency='JPY' のみを対象とする。
    """
    if not user or not user.is_authenticated or not can_edit_deal(user, deal):
        raise PermissionDenied("この案件を編集する権限がありません。")

    from quotations.models import Quotation, QuotationStatus
    from quotations.permissions import visible_quotations_for

    with transaction.atomic():
        locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
        ensure_deal_not_archived(locked_deal)
        target_quotations = list(
            Quotation.objects.filter(
                deal=locked_deal,
                currency="JPY",
                status=QuotationStatus.WON,
            )
        )
        if target_quotations:
            visible_ids = set(
                visible_quotations_for(user)
                .filter(pk__in=[q.pk for q in target_quotations])
                .values_list("pk", flat=True)
            )
            if len(visible_ids) < len(target_quotations):
                raise ValidationError("閲覧できない受注見積があるため反映できません。")
        total_subtotal = Decimal("0")
        for q in target_quotations:
            if q.subtotal is not None:
                total_subtotal += q.subtotal
            else:
                try:
                    total_subtotal += q.calculate_totals().subtotal
                except ValidationError:
                    pass

        old_amount = locked_deal.amount
        new_amount = int(total_subtotal)
        locked_deal.amount = new_amount
        locked_deal.updated_by = user
        locked_deal.full_clean()
        locked_deal.save(update_fields=["amount", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="deal_amount_applied",
            content_object=locked_deal,
            object_repr=locked_deal.name,
            data={
                "old_amount": str(old_amount) if old_amount is not None else None,
                "new_amount": str(new_amount),
                "quotation_count": len(target_quotations),
            },
        )
        return locked_deal
