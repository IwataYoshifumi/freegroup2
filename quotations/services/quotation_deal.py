"""見積書の案件付け替え・案件紐づけ・案件なしにするサービス（仕様書 §6.7 / §12.1 / §14-32）。"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal
from quotations.currencies import format_currency_amount, get_currency_spec
from quotations.models import DocumentItemType, Quotation, QuotationStatus
from quotations.permissions import (
    can_edit_quotation,
    can_finalize_quotation,
    is_document_admin,
)
from quotations.services.calculation import calc_cost_amount


@dataclass(frozen=True)
class DealCurrencyTotal:
    """案件詳細「見積・請求」区画の通貨別受注見積税抜合計（§11.4）。"""

    currency: str
    currency_display: str
    subtotal: Decimal
    subtotal_display: str
    total_display: str = ""
    gross_profit_display: str = ""
    gross_margin_rate: Decimal | None = None
    is_negative: bool = False
    has_missing_cost: bool = False


@dataclass(frozen=True)
class DealCurrencyGrossProfit:
    """案件詳細「見積・請求」区画の通貨別見積粗利（§11.4）。"""

    currency: str
    currency_display: str
    won_subtotal_display: str
    cost_total_display: str
    gross_profit: Decimal
    gross_profit_display: str
    is_negative: bool
    gross_margin_rate: Decimal | None
    missing_cost_count: int


@dataclass(frozen=True)
class DealQuotationSummary:
    """案件詳細の「見積・請求」区画用データ（§11.4）。"""

    quotations: list[Quotation]
    won_totals: list[DealCurrencyTotal]
    gross_profits: list[DealCurrencyGrossProfit]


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

    見積書．会社および相手先担当者は変更しない。
    """
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_edit_quotation(user, quotation):
            raise PermissionDenied("この見積書を編集する権限がありません。")
        if quotation.is_archived:
            raise ValidationError(
                "アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。"
            )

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
        if quotation.is_archived:
            raise ValidationError(
                "アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。"
            )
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


def build_deal_quotation_summary(
    deal: Deal, *, include_cost: bool
) -> DealQuotationSummary:
    """案件に紐づく見積一覧・通貨別受注合計・Python 計算の見積粗利を返す（§11.4）。

    - 案件なしの見積は deal.quotations に含まれない。
    - 異なる通貨は合算せず通貨ごとに集計する。
    - 取消・失注・改訂済・下書き・未受注は受注合計および見積粗利に含めない。
    - 見積粗利は DB の SUM ではなく calc_cost_amount() を用いて Python で算出する。
      諸経費行（is_overhead）は原価未入力件数から除外する。
    """
    quotations = list(
        deal.quotations.select_related("company", "person__primary_contact")
        .prefetch_related("items__tax_category")
        .order_by("-issued_on", "-created_at")
    )
    from quotations.services.calculation import get_document_list_total

    for q in quotations:
        q.list_total_info = get_document_list_total(q)
        q_calc = q.calculate_totals() if (q.subtotal is None or q.total is None) else None
        q_sub = q.subtotal if q.subtotal is not None else q_calc.subtotal
        q.list_subtotal_display = format_currency_amount(q_sub, q.currency)
        if include_cost:
            q_cost = Decimal("0").quantize(get_currency_spec(q.currency).quantum)
            q_missing = 0
            for row in q.items.all():
                if row.item_type != DocumentItemType.DETAIL:
                    continue
                c_amt = calc_cost_amount(row, q.amount_rounding, q.currency)
                if c_amt is None:
                    if not row.is_overhead:
                        q_missing += 1
                else:
                    q_cost += c_amt
            q_gp = q_sub - q_cost
            q_rate = (
                ((q_gp / q_sub) * Decimal("100")).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if q_sub > Decimal("0")
                else None
            )
            q.list_gross_profit_info = {
                "display": format_currency_amount(q_gp, q.currency),
                "rate": q_rate,
                "is_negative": q_gp < Decimal("0"),
                "has_missing_cost": q_missing > 0,
            }

    won_by_currency: dict[str, list[Quotation]] = {}
    for q in quotations:
        if q.status == QuotationStatus.WON:
            won_by_currency.setdefault(q.currency, []).append(q)

    def _currency_sort_key(code: str):
        return (0 if code == "JPY" else 1, code)

    won_totals: list[DealCurrencyTotal] = []
    gross_profits: list[DealCurrencyGrossProfit] = []

    for currency in sorted(won_by_currency.keys(), key=_currency_sort_key):
        spec = get_currency_spec(currency)
        won_subtotal = Decimal("0").quantize(spec.quantum)
        won_total = Decimal("0").quantize(spec.quantum)
        cost_total = Decimal("0").quantize(spec.quantum)
        missing_cost_count = 0

        for q in won_by_currency[currency]:
            q_calc = q.calculate_totals() if (q.subtotal is None or q.total is None) else None
            q_sub = q.subtotal if q.subtotal is not None else q_calc.subtotal
            q_tot = q.total if q.total is not None else q_calc.total
            won_subtotal += q_sub
            won_total += q_tot

            if include_cost:
                for row in q.items.all():
                    if row.item_type != DocumentItemType.DETAIL:
                        continue
                    cost_amt = calc_cost_amount(row, q.amount_rounding, currency)
                    if cost_amt is None:
                        if not row.is_overhead:
                            missing_cost_count += 1
                    else:
                        cost_total += cost_amt

        gp_val = won_subtotal - cost_total if include_cost else Decimal("0")
        gp_rate = (
            ((gp_val / won_subtotal) * Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if include_cost and won_subtotal > Decimal("0")
            else None
        )
        won_totals.append(
            DealCurrencyTotal(
                currency=currency,
                currency_display=spec.name,
                subtotal=won_subtotal,
                subtotal_display=format_currency_amount(won_subtotal, currency),
                total_display=format_currency_amount(won_total, currency),
                gross_profit_display=(
                    format_currency_amount(gp_val, currency) if include_cost else ""
                ),
                gross_margin_rate=gp_rate,
                is_negative=gp_val < Decimal("0") if include_cost else False,
                has_missing_cost=missing_cost_count > 0 if include_cost else False,
            )
        )

        if include_cost:
            gross_profit = gp_val
            margin_rate = gp_rate
            gross_profits.append(
                DealCurrencyGrossProfit(
                    currency=currency,
                    currency_display=spec.name,
                    won_subtotal_display=format_currency_amount(won_subtotal, currency),
                    cost_total_display=format_currency_amount(cost_total, currency),
                    gross_profit=gross_profit,
                    gross_profit_display=format_currency_amount(gross_profit, currency),
                    is_negative=gross_profit < Decimal("0"),
                    gross_margin_rate=margin_rate,
                    missing_cost_count=missing_cost_count,
                )
            )

    return DealQuotationSummary(
        quotations=quotations,
        won_totals=won_totals,
        gross_profits=gross_profits,
    )
