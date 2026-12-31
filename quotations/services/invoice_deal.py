"""請求書の案件付け替え・案件紐づけ・案件なしにする・比較集計サービス（仕様書 §10.2 / §10.5 / §14-32）。"""

from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from common.archive import ensure_not_archived
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal
from quotations.currencies import format_currency_amount, get_currency_spec
from quotations.models import Invoice, InvoiceStatus
from quotations.permissions import (
    can_edit_invoice,
    can_finalize_invoice,
    resolve_quotation_list_on_detach_deal,
    visible_invoices_for,
)
from quotations.services.quotation_deal import (
    DealCurrencyTotal,
    build_deal_quotation_summary,
)


@dataclass(frozen=True)
class InvoiceDealLinkResult:
    """案件紐づけ結果（確認画面・警告表示用の判定フラグ付き、§10.5）。"""

    invoice: Invoice
    deal_closed_warning: bool


@dataclass(frozen=True)
class DealInvoiceComparisonRow:
    """案件ごとの通貨別「受注見積合計 vs 請求書合計（取消除く）」比較行（§10.2）。"""

    currency: str
    currency_display: str
    won_quotation_subtotal_display: str
    invoice_subtotal_display: str
    invoice_total_display: str
    invoice_count: int


def build_deal_invoice_comparison(
    deal: Deal | None, *, user=None
) -> list[DealInvoiceComparisonRow]:
    """同一案件の受注見積合計と有効請求書合計（取消除く）を通貨別比較用に集計する（§10.2 / §8.5）。"""
    if deal is None:
        return []

    q_summary = build_deal_quotation_summary(deal, include_cost=False, user=user)
    won_by_currency: dict[str, DealCurrencyTotal] = {
        wt.currency: wt for wt in q_summary.won_totals
    }

    inv_base_qs = (
        visible_invoices_for(user).filter(deal=deal)
        if user is not None
        else deal.invoices.all()
    )
    active_invoices = list(
        inv_base_qs.exclude(status=InvoiceStatus.CANCELLED)
        .prefetch_related("items__tax_category")
        .order_by("-issued_on", "-created_at")
    )
    inv_by_currency: dict[str, list[Invoice]] = {}
    for inv in active_invoices:
        inv_by_currency.setdefault(inv.currency, []).append(inv)

    currencies = sorted(
        set(won_by_currency.keys()) | set(inv_by_currency.keys()),
        key=lambda code: (0 if code == "JPY" else 1, code),
    )

    rows: list[DealInvoiceComparisonRow] = []
    for cur in currencies:
        spec = get_currency_spec(cur)
        zero = Decimal("0").quantize(spec.quantum)
        wt = won_by_currency.get(cur)
        won_sub = wt.subtotal if wt is not None else zero

        inv_sub = zero
        inv_tot = zero
        inv_list = inv_by_currency.get(cur, [])
        for inv in inv_list:
            if inv.status != InvoiceStatus.DRAFT and inv.subtotal is not None and inv.total is not None:
                inv_sub += inv.subtotal
                inv_tot += inv.total
            else:
                calc = inv.calculate_totals()
                inv_sub += calc.subtotal
                inv_tot += calc.total

        rows.append(
            DealInvoiceComparisonRow(
                currency=cur,
                currency_display=spec.name,
                won_quotation_subtotal_display=format_currency_amount(won_sub, cur),
                invoice_subtotal_display=format_currency_amount(inv_sub, cur),
                invoice_total_display=format_currency_amount(inv_tot, cur),
                invoice_count=len(inv_list),
            )
        )
    return rows


def reassign_invoice_deal(
    invoice_or_id,
    user,
    *,
    new_deal: Deal | None = None,
    quotation_list=None,
) -> Invoice:
    """下書きの請求書の案件を付け替える、または案件なし（new_deal=None）にする（§10.5 / §14-32 / §4.12.4）。

    請求書．会社および請求先担当者は変更しない。
    """
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_edit_invoice(user, invoice):
            raise PermissionDenied("この請求書を編集する権限がありません。")
        ensure_not_archived(invoice)
        if invoice.status != InvoiceStatus.DRAFT:
            raise ValidationError("下書き状態の請求書のみ案件を付け替え・解除できます。")
        if invoice.deal_id is None:
            if new_deal is not None:
                raise ValidationError(
                    "案件なしの請求書に案件を紐づける場合は「案件の紐づけ」を使用してください。"
                )
            raise ValidationError("すでに案件なしの請求書です。")

        if new_deal is not None:
            if not can_edit_deal(user, new_deal):
                raise PermissionDenied("付け替え先の案件を編集する権限がありません。")
            if new_deal.is_archived:
                raise ValidationError("アーカイブ済みの案件には付け替えられません。")
            update_fields = ["deal", "updated_by", "updated_at"]
        else:
            eff_ql = resolve_quotation_list_on_detach_deal(
                user, invoice, quotation_list
            )
            invoice.quotation_list = eff_ql
            update_fields = ["deal", "quotation_list", "updated_by", "updated_at"]

        old_deal_id = invoice.deal_id
        invoice.deal = new_deal
        invoice.updated_by = user
        invoice.save(update_fields=update_fields)

        action_name = (
            "invoice_deal_unlinked" if new_deal is None else "invoice_deal_reassigned"
        )
        ActionLog.record(
            user=user,
            action=action_name,
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_deal_id": str(old_deal_id),
                "to_deal_id": str(new_deal.id) if new_deal is not None else None,
                "quotation_list_id": (
                    str(invoice.quotation_list_id)
                    if invoice.quotation_list_id is not None
                    else None
                ),
            },
        )
        return invoice


def link_invoice_to_deal(
    invoice_or_id,
    user,
    *,
    deal: Deal,
    keep_quotation_list: bool = False,
) -> InvoiceDealLinkResult:
    """案件なしの請求書に後から案件を紐づける（取消以外の全状態で可、§10.5 / §14-32 / §4.12.4）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書に案件を紐づける権限がありません。")
        ensure_not_archived(invoice)
        if not can_edit_deal(user, deal):
            raise PermissionDenied("紐づけ先の案件を編集する権限がありません。")

        if invoice.deal_id is not None:
            raise ValidationError("すでに案件が設定されている請求書は紐づけできません。")
        if invoice.status == InvoiceStatus.CANCELLED:
            raise ValidationError("取消状態の請求書には案件を紐づけられません。")
        if deal.is_archived:
            raise ValidationError("アーカイブ済みの案件には紐づけられません。")

        old_ql = invoice.quotation_list
        update_fields = ["deal", "updated_by", "updated_at"]
        if not keep_quotation_list and invoice.quotation_list_id is not None:
            invoice.quotation_list = None
            update_fields.append("quotation_list")

        invoice.deal = deal
        invoice.updated_by = user
        invoice.save(update_fields=update_fields)

        ActionLog.record(
            user=user,
            action="invoice_deal_linked",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "deal_id": str(deal.id),
                "deal_name": deal.name,
                "keep_quotation_list": bool(keep_quotation_list),
                "quotation_list_id": (
                    str(invoice.quotation_list_id)
                    if invoice.quotation_list_id is not None
                    else None
                ),
            },
        )
        if not keep_quotation_list and old_ql is not None:
            from quotations.services.access_right import record_quotation_list_changed_log

            record_quotation_list_changed_log(
                user=user,
                document=invoice,
                from_quotation_list=old_ql,
                to_quotation_list=None,
            )

        deal_closed_warning = deal.stage in (Stage.WON, Stage.LOST)
        return InvoiceDealLinkResult(
            invoice=invoice,
            deal_closed_warning=deal_closed_warning,
        )


@dataclass(frozen=True)
class DealInvoiceCurrencyTotal:
    """案件詳細「見積・請求」区画の通貨別請求合計・入金済合計・受注見積比較（§11.4）。"""

    currency: str
    currency_display: str
    invoiced_subtotal: Decimal
    invoiced_subtotal_display: str
    invoiced_total: Decimal
    invoiced_total_display: str
    paid_subtotal: Decimal
    paid_subtotal_display: str
    paid_total: Decimal
    paid_total_display: str
    won_subtotal: Decimal
    won_subtotal_display: str
    diff_subtotal: Decimal
    diff_subtotal_display: str
    has_difference: bool
    is_under_invoiced: bool
    is_over_invoiced: bool
    won_minus_invoiced_display: str = ""


@dataclass(frozen=True)
class DealInvoiceSummary:
    """案件詳細の「見積・請求」区画用請求サマリ（§11.4）。"""

    invoices: list[Invoice]
    currency_totals: list[DealInvoiceCurrencyTotal]
    hidden_count: int = 0


def build_deal_invoice_summary(
    deal: Deal | None, *, include_won_comparison: bool = True, user=None
) -> DealInvoiceSummary:
    """案件に紐づく請求一覧と、下書き・取消を除いた通貨別請求・入金済・受注比較を返す（§11.4 / §8.5）。"""
    if deal is None:
        return DealInvoiceSummary(invoices=[], currency_totals=[])

    total_count = deal.invoices.count() if user is not None else None
    inv_qs = (
        visible_invoices_for(user).filter(deal=deal)
        if user is not None
        else deal.invoices.all()
    )
    invoices = list(
        inv_qs.select_related("company", "person__primary_contact", "quotation_list")
        .prefetch_related("items__tax_category")
        .order_by("-issued_on", "-created_at")
    )
    hidden_count = max(0, total_count - len(invoices)) if total_count is not None else 0
    from quotations.services.calculation import get_document_list_total

    for inv in invoices:
        inv.list_total_info = get_document_list_total(inv)
        inv_sub = inv.subtotal if inv.subtotal is not None else inv.calculate_totals().subtotal
        inv.list_subtotal_display = format_currency_amount(inv_sub, inv.currency)

    won_by_currency: dict[str, DealCurrencyTotal] = {}
    if include_won_comparison:
        q_summary = build_deal_quotation_summary(deal, include_cost=False, user=user)
        won_by_currency = {wt.currency: wt for wt in q_summary.won_totals}

    active_statuses = {
        InvoiceStatus.FINALIZED,
        InvoiceStatus.ISSUED,
        InvoiceStatus.PAID,
    }
    invoiced_by_cur: dict[str, list[Invoice]] = {}
    for inv in invoices:
        if inv.status in active_statuses:
            invoiced_by_cur.setdefault(inv.currency, []).append(inv)

    currencies = sorted(
        set(invoiced_by_cur.keys()) | set(won_by_currency.keys()),
        key=lambda code: (0 if code == "JPY" else 1, code),
    )

    currency_totals: list[DealInvoiceCurrencyTotal] = []
    for cur in currencies:
        spec = get_currency_spec(cur)
        zero = Decimal("0").quantize(spec.quantum)
        invoiced_sub = zero
        invoiced_tot = zero
        paid_sub = zero
        paid_tot = zero

        for inv in invoiced_by_cur.get(cur, []):
            if inv.subtotal is not None and inv.total is not None:
                sub = inv.subtotal
                tot = inv.total
            else:
                calc = inv.calculate_totals()
                sub = calc.subtotal
                tot = calc.total
            invoiced_sub += sub
            invoiced_tot += tot
            if inv.status == InvoiceStatus.PAID:
                paid_sub += sub
                paid_tot += tot

        wt = won_by_currency.get(cur)
        won_sub = wt.subtotal if wt is not None else zero
        diff_sub = invoiced_sub - won_sub
        diff_sign = "+" if diff_sub > zero else ""
        diff_disp = f"{diff_sign}{format_currency_amount(diff_sub, cur)}"
        won_minus_inv = won_sub - invoiced_sub
        won_minus_sign = "+" if won_minus_inv > zero else ""
        won_minus_disp = f"{won_minus_sign}{format_currency_amount(won_minus_inv, cur)}"

        currency_totals.append(
            DealInvoiceCurrencyTotal(
                currency=cur,
                currency_display=spec.name,
                invoiced_subtotal=invoiced_sub,
                invoiced_subtotal_display=format_currency_amount(invoiced_sub, cur),
                invoiced_total=invoiced_tot,
                invoiced_total_display=format_currency_amount(invoiced_tot, cur),
                paid_subtotal=paid_sub,
                paid_subtotal_display=format_currency_amount(paid_sub, cur),
                paid_total=paid_tot,
                paid_total_display=format_currency_amount(paid_tot, cur),
                won_subtotal=won_sub,
                won_subtotal_display=format_currency_amount(won_sub, cur),
                diff_subtotal=diff_sub,
                diff_subtotal_display=diff_disp,
                has_difference=diff_sub != zero,
                is_under_invoiced=diff_sub < zero,
                is_over_invoiced=diff_sub > zero,
                won_minus_invoiced_display=won_minus_disp,
            )
        )

    return DealInvoiceSummary(
        invoices=invoices,
        currency_totals=currency_totals,
        hidden_count=hidden_count,
    )
