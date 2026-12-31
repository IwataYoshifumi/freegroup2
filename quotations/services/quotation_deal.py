"""見積書の案件付け替え・案件紐づけ・案件なしにするサービス（仕様書 §6.7 / §12.1 / §14-32）。"""

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from common.archive import ensure_not_archived
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal
from quotations.currencies import format_currency_amount, get_currency_spec
from quotations.models import DocumentItemType, Quotation, QuotationStatus
from quotations.permissions import (
    can_edit_quotation,
    can_finalize_quotation,
    resolve_quotation_list_on_detach_deal,
    visible_quotations_for,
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
    prospect_totals: list[DealCurrencyTotal] = field(default_factory=list)
    hidden_count: int = 0


@dataclass(frozen=True)
class QuotationDealLinkResult:
    """案件紐づけ結果（確認画面・警告表示用の判定フラグ付き、§6.7）。"""

    quotation: Quotation
    deal_closed_warning: bool


def reassign_quotation_deal(
    quotation_or_id,
    user,
    *,
    new_deal: Deal | None = None,
    quotation_list=None,
) -> Quotation:
    """下書きの見積書の案件を付け替える、または案件なし（new_deal=None）にする（§6.7 / §14-32 / §4.12.4）。

    見積書．会社および相手先担当者は変更しない。
    """
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_edit_quotation(user, quotation):
            raise PermissionDenied("この見積書を編集する権限がありません。")
        ensure_not_archived(quotation)

        if quotation.status != QuotationStatus.DRAFT:
            raise ValidationError("下書き状態の見積書のみ案件を付け替え・解除できます。")

        if quotation.deal_id is None:
            if new_deal is not None:
                raise ValidationError(
                    "案件なしの見積書に案件を紐づける場合は「案件の紐づけ」を使用してください。"
                )
            raise ValidationError("すでに案件なしの見積書です。")

        if new_deal is not None:
            if not can_edit_deal(user, new_deal):
                raise PermissionDenied("付け替え先の案件を編集する権限がありません。")
            if new_deal.is_archived:
                raise ValidationError("アーカイブ済みの案件には付け替えられません。")
            update_fields = ["deal", "updated_by", "updated_at"]
        else:
            eff_ql = resolve_quotation_list_on_detach_deal(
                user, quotation, quotation_list
            )
            quotation.quotation_list = eff_ql
            update_fields = ["deal", "quotation_list", "updated_by", "updated_at"]

        old_deal_id = quotation.deal_id

        quotation.deal = new_deal
        quotation.updated_by = user
        quotation.save(update_fields=update_fields)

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
                "quotation_list_id": (
                    str(quotation.quotation_list_id)
                    if quotation.quotation_list_id is not None
                    else None
                ),
            },
        )
        return quotation


def link_quotation_to_deal(
    quotation_or_id,
    user,
    *,
    deal: Deal,
    keep_quotation_list: bool = False,
) -> QuotationDealLinkResult:
    """案件なしの見積書に後から案件を紐づける（下書き〜受注まで可、§6.7 / §12.1 / §4.12.4）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書に案件を紐づける権限がありません。")
        ensure_not_archived(quotation)
        if not can_edit_deal(user, deal):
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

        old_ql = quotation.quotation_list
        update_fields = ["deal", "updated_by", "updated_at"]
        if not keep_quotation_list and quotation.quotation_list_id is not None:
            quotation.quotation_list = None
            update_fields.append("quotation_list")

        quotation.deal = deal
        quotation.updated_by = user
        quotation.save(update_fields=update_fields)

        ActionLog.record(
            user=user,
            action="quotation_deal_linked",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "deal_id": str(deal.id),
                "deal_name": deal.name,
                "keep_quotation_list": bool(keep_quotation_list),
                "quotation_list_id": (
                    str(quotation.quotation_list_id)
                    if quotation.quotation_list_id is not None
                    else None
                ),
            },
        )
        if not keep_quotation_list and old_ql is not None:
            from quotations.services.access_right import record_quotation_list_changed_log

            record_quotation_list_changed_log(
                user=user,
                document=quotation,
                from_quotation_list=old_ql,
                to_quotation_list=None,
            )

        deal_closed_warning = deal.stage in (Stage.WON, Stage.LOST)
        return QuotationDealLinkResult(
            quotation=quotation,
            deal_closed_warning=deal_closed_warning,
        )


def _aggregate_quotations_by_currency(
    quotations_subset: list[Quotation], *, include_cost: bool
) -> tuple[list[DealCurrencyTotal], list[DealCurrencyGrossProfit]]:
    """指定された見積リストを通貨別に集計し、(合計リスト, 粗利リスト) を返す。"""
    by_currency: dict[str, list[Quotation]] = {}
    for q in quotations_subset:
        by_currency.setdefault(q.currency, []).append(q)

    def _currency_sort_key(code: str):
        return (0 if code == "JPY" else 1, code)

    currency_totals: list[DealCurrencyTotal] = []
    gross_profits: list[DealCurrencyGrossProfit] = []

    for currency in sorted(by_currency.keys(), key=_currency_sort_key):
        spec = get_currency_spec(currency)
        sum_subtotal = Decimal("0").quantize(spec.quantum)
        sum_total = Decimal("0").quantize(spec.quantum)
        cost_total = Decimal("0").quantize(spec.quantum)
        missing_cost_count = 0

        for q in by_currency[currency]:
            try:
                q_calc = q.calculate_totals() if (q.subtotal is None or q.total is None) else None
                q_sub = q.subtotal if q.subtotal is not None else q_calc.subtotal
                q_tot = q.total if q.total is not None else q_calc.total
            except ValidationError:
                q_sub = Decimal("0").quantize(spec.quantum)
                q_tot = Decimal("0").quantize(spec.quantum)
            sum_subtotal += q_sub
            sum_total += q_tot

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

        gp_val = sum_subtotal - cost_total if include_cost else Decimal("0")
        gp_rate = (
            ((gp_val / sum_subtotal) * Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if include_cost and sum_subtotal > Decimal("0")
            else None
        )
        currency_totals.append(
            DealCurrencyTotal(
                currency=currency,
                currency_display=spec.name,
                subtotal=sum_subtotal,
                subtotal_display=format_currency_amount(sum_subtotal, currency),
                total_display=format_currency_amount(sum_total, currency),
                gross_profit_display=(
                    format_currency_amount(gp_val, currency) if include_cost else ""
                ),
                gross_margin_rate=gp_rate,
                is_negative=gp_val < Decimal("0") if include_cost else False,
                has_missing_cost=missing_cost_count > 0 if include_cost else False,
            )
        )

        if include_cost:
            gross_profits.append(
                DealCurrencyGrossProfit(
                    currency=currency,
                    currency_display=spec.name,
                    won_subtotal_display=format_currency_amount(sum_subtotal, currency),
                    cost_total_display=format_currency_amount(cost_total, currency),
                    gross_profit=gp_val,
                    gross_profit_display=format_currency_amount(gp_val, currency),
                    is_negative=gp_val < Decimal("0"),
                    gross_margin_rate=gp_rate,
                    missing_cost_count=missing_cost_count,
                )
            )

    return currency_totals, gross_profits


def build_deal_quotation_summary(
    deal: Deal, *, include_cost: bool, user=None
) -> DealQuotationSummary:
    """案件に紐づく見積一覧・通貨別の受注合計／見込み合計・Python計算の見積粗利を返す。

    - 案件なしの見積は deal.quotations に含まれない。
    - user が指定された場合は visible_quotations_for(user) のみ対象とし、見られない件数を hidden_count に返す（§8.5）。
    - 異なる通貨は合算せず通貨ごとに集計する。
    - 改訂済（revised）・失注（lost）・取消（cancelled）はどの合計にも含めない。
    - 受注の合計・見積粗利は受注（won）のみを対象とする。
    - 見込みの合計は下書き・確定・提出済・受注（draft / finalized / submitted / won）を対象とする。
    - is_archived=True の見積も一覧の初期表示では隠すが、案件集計には含める。
    - 見積粗利は DB の SUM ではなく calc_cost_amount() を用いて Python で算出する。
      諸経費行（is_overhead）は原価未入力件数から除外する。
    """
    total_count = deal.quotations.count() if user is not None else None
    q_qs = (
        visible_quotations_for(user).filter(deal=deal)
        if user is not None
        else deal.quotations.all()
    )
    quotations = list(
        q_qs.select_related("company", "person__primary_contact", "quotation_list")
        .prefetch_related("items__tax_category")
        .order_by("-issued_on", "-created_at")
    )
    hidden_count = max(0, total_count - len(quotations)) if total_count is not None else 0
    from quotations.services.calculation import get_document_list_total

    for q in quotations:
        q.list_total_info = get_document_list_total(q)
        try:
            q_calc = q.calculate_totals() if (q.subtotal is None or q.total is None) else None
            q_sub = q.subtotal if q.subtotal is not None else q_calc.subtotal
        except ValidationError:
            q_sub = Decimal("0").quantize(get_currency_spec(q.currency).quantum)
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

    def _prospect_tier(q: Quotation) -> int:
        if q.status == QuotationStatus.WON:
            return 3
        if q.status in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED):
            return 2
        return 1

    won_quotations = [q for q in quotations if q.status == QuotationStatus.WON]
    prospect_by_number: dict[str, Quotation] = {}
    for q in quotations:
        if q.status not in (
            QuotationStatus.DRAFT,
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
            QuotationStatus.WON,
        ):
            continue
        existing = prospect_by_number.get(q.number)
        if existing is None:
            prospect_by_number[q.number] = q
            continue
        cur_key = (_prospect_tier(q), q.branch_no or 0, q.created_at, str(q.pk))
        prev_key = (
            _prospect_tier(existing),
            existing.branch_no or 0,
            existing.created_at,
            str(existing.pk),
        )
        if cur_key > prev_key:
            prospect_by_number[q.number] = q
    prospect_quotations = list(prospect_by_number.values())

    won_totals, gross_profits = _aggregate_quotations_by_currency(
        won_quotations, include_cost=include_cost
    )
    prospect_totals, _ = _aggregate_quotations_by_currency(
        prospect_quotations, include_cost=False
    )

    return DealQuotationSummary(
        quotations=quotations,
        won_totals=won_totals,
        gross_profits=gross_profits,
        prospect_totals=prospect_totals,
        hidden_count=hidden_count,
    )
