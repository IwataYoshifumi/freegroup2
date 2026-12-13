"""見積書の案件付け替え・案件紐づけ・案件なしにするサービス（仕様書 §6.7 / §12.1 / §14-32）。"""

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from activities.models import Activity
from activities.permissions import can_edit_activity
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal
from quotations.models import Quotation, QuotationStatus
from quotations.permissions import (
    can_edit_quotation,
    can_finalize_quotation,
    is_document_admin,
)


@dataclass(frozen=True)
class QuotationDealLinkResult:
    """案件紐づけ結果（確認画面・警告表示用の判定フラグ付き、§6.7 / §11.1 / §11.2）。"""

    quotation: Quotation
    deal_closed_warning: bool
    suggest_deal_won: bool
    suggest_deal_stage_quotation: bool


def reassign_quotation_deal(
    quotation_or_id, user, *, new_deal: Deal | None = None
) -> Quotation:
    """下書きの見積書の案件を付け替える、または案件なし（new_deal=None）にする（§6.7 / §14-32）。

    関連活動の案件も同じ値に付け替える（編集権限なし・キャンペーン競合時は全体を失敗させる）。
    見積書．会社および相手先担当者は変更しない。
    """
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_edit_quotation(user, quotation):
            raise PermissionDenied("この見積書を編集する権限がありません。")

        if quotation.status != QuotationStatus.DRAFT:
            raise ValidationError("下書き状態の見積書のみ案件を付け替え・解除できます。")

        if quotation.deal_id is None:
            if new_deal is not None:
                raise ValidationError(
                    "案件なしの見積書に案件を紐づける場合は「案件の紐づけ」を使用してください。"
                )
            raise ValidationError("すでに案件なしの見積書です。")

        if new_deal is not None:
            if not (is_document_admin(user) or can_edit_deal(user, new_deal)):
                raise PermissionDenied("付け替え先の案件を編集する権限がありません。")
            if new_deal.is_archived:
                raise ValidationError("アーカイブ済みの案件には付け替えられません。")

        old_deal_id = quotation.deal_id
        related_activities = list(
            Activity.objects.select_for_update(of=("self",)).filter(quotation=quotation)
        )
        for act in related_activities:
            if not can_edit_activity(user, act):
                raise PermissionDenied("関連活動を編集する権限がないため、案件を変更できません。")
            if new_deal is not None and act.campaign_id is not None:
                raise ValidationError(
                    "キャンペーンが設定された関連活動があるため、案件を変更できません。"
                )

        for act in related_activities:
            act.deal = new_deal
            act.save(update_fields=["deal", "updated_at"])

        quotation.deal = new_deal
        quotation.updated_by = user
        quotation.save(update_fields=["deal", "updated_by", "updated_at"])

        action_name = (
            "quotation_deal_unlinked" if new_deal is None else "quotation_deal_reassigned"
        )
        ActionLog.record(
            user=user,
            action=action_name,
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_deal_id": str(old_deal_id),
                "to_deal_id": str(new_deal.id) if new_deal is not None else None,
            },
        )
        return quotation


def link_quotation_to_deal(
    quotation_or_id, user, *, deal: Deal
) -> QuotationDealLinkResult:
    """案件なしの見積書に後から案件を紐づける（下書き〜受注まで可、§6.7 / §12.1 / §14-32）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書に案件を紐づける権限がありません。")
        if not (is_document_admin(user) or can_edit_deal(user, deal)):
            raise PermissionDenied("紐づけ先の案件を編集する権限がありません。")

        if quotation.deal_id is not None:
            raise ValidationError("すでに案件が設定されている見積書は紐づけできません。")

        if quotation.status not in (
            QuotationStatus.DRAFT,
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
            QuotationStatus.WON,
        ):
            raise ValidationError(
                "下書き・確定・提出済・受注の見積書のみ案件を紐づけられます。"
            )

        if deal.is_archived:
            raise ValidationError("アーカイブ済みの案件には紐づけられません。")

        related_activities = list(
            Activity.objects.select_for_update(of=("self",)).filter(quotation=quotation)
        )
        for act in related_activities:
            if act.campaign_id is not None:
                raise ValidationError(
                    "キャンペーンが設定された関連活動があるため、案件を紐づけられません。"
                )
            if act.deal_id is not None and act.deal_id != deal.id:
                raise ValidationError(
                    "別の案件が設定された関連活動があるため、案件を紐づけられません。"
                )

        for act in related_activities:
            if act.deal_id is None:
                act.deal = deal
                act.save(update_fields=["deal", "updated_at"])

        quotation.deal = deal
        quotation.updated_by = user
        quotation.save(update_fields=["deal", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="quotation_deal_linked",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "deal_id": str(deal.id),
                "deal_name": deal.name,
            },
        )

        deal_closed_warning = deal.stage in (Stage.WON, Stage.LOST)
        suggest_deal_won = (
            quotation.status == QuotationStatus.WON and deal.stage != Stage.WON
        )
        suggest_deal_stage_quotation = (
            quotation.status in (QuotationStatus.SUBMITTED, QuotationStatus.WON)
            and deal.stage in (Stage.INITIAL_MEETING, Stage.NEEDS_ANALYSIS)
        )
        return QuotationDealLinkResult(
            quotation=quotation,
            deal_closed_warning=deal_closed_warning,
            suggest_deal_won=suggest_deal_won,
            suggest_deal_stage_quotation=suggest_deal_stage_quotation,
        )
