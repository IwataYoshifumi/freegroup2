"""金額計算・消費税・原価計算の共通サービス（仕様書 §5.6 / §5.7 / §7.1 / §7.3 / 付録A.3・A.11）。"""

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

from django.core.exceptions import ValidationError

from quotations.currencies import (
    format_currency_amount,
    get_currency_spec,
    validate_decimal_precision_for_currency,
)
from quotations.models.choices import DocumentItemType, RoundingMethod, TaxCategoryKind

MAX_DOCUMENT_DECIMAL_AMOUNT = Decimal("9999999999999.99")

ROUNDING_MODE_MAP = {
    RoundingMethod.FLOOR: ROUND_FLOOR,
    RoundingMethod.ROUND_HALF_UP: ROUND_HALF_UP,
    RoundingMethod.CEIL: ROUND_CEILING,
}


@dataclass(frozen=True)
class DocumentTotals:
    """帳票合計および税率別内訳の計算結果。"""

    subtotal: Decimal
    tax_amount: Decimal
    total: Decimal
    tax_breakdown: list[dict]
    line_amounts: dict


@dataclass(frozen=True)
class QuotationCostSummary:
    """見積書の原価・見積粗利集計結果。"""

    cost_total: Decimal
    gross_profit: Decimal
    gross_margin_rate: Decimal | None
    missing_cost_count: int


def _validate_amount_bounds(value: Decimal, label: str = "金額") -> Decimal:
    """金額が 15 桁・小数 2 桁（±9999999999999.99）に収まるか検証する（§5.6 桁あふれ検証）。"""
    if value > MAX_DOCUMENT_DECIMAL_AMOUNT or value < -MAX_DOCUMENT_DECIMAL_AMOUNT:
        raise ValidationError(f"{label}が許容桁数（15桁・小数2桁）を超えています: {value}")
    return value


def apply_rounding(value: Decimal, method: str, currency_code: str) -> Decimal:
    """指定された端数処理方式と通貨の小数桁で Decimal を丸める。"""
    if method not in ROUNDING_MODE_MAP:
        raise ValidationError(f"不正な端数処理方式です: {method!r}")
    spec = get_currency_spec(currency_code)
    rounded = Decimal(value).quantize(spec.quantum, rounding=ROUNDING_MODE_MAP[method])
    return _validate_amount_bounds(rounded)


def calc_item_amount(
    quantity: Decimal,
    unit_price: Decimal,
    amount_rounding: str,
    currency_code: str,
) -> Decimal:
    """明細行の金額（数量 × 単価）を通貨の小数桁で丸めて返す（§5.6 手順1）。"""
    raw = Decimal(quantity) * Decimal(unit_price)
    return apply_rounding(raw, amount_rounding, currency_code)


def calc_cost_amount(
    item, rounding: str, currency_code: str | None = None
) -> Decimal | None:
    """仕入れ金額（仕入れ単価 × 数量）を丸めて返す（保存せず都度計算、§7.1 / 付録A.3）。"""
    cost_unit = getattr(item, "cost_unit_price", None)
    qty = getattr(item, "quantity", None)
    if cost_unit is None or qty is None:
        return None
    if currency_code is None:
        doc = getattr(item, "quotation", None)
        currency_code = getattr(doc, "currency", "JPY") if doc is not None else "JPY"
    raw = Decimal(cost_unit) * Decimal(qty)
    return apply_rounding(raw, rounding, currency_code)


def _get_document_items(document) -> list:
    if (
        hasattr(document, "_prefetched_objects_cache")
        and "items" in document._prefetched_objects_cache
    ):
        return list(document.items.all())
    return list(document.items.select_related("tax_category").all())


def calculate_document_totals(document) -> DocumentTotals:
    """帳票（見積書・請求書）の金額合計および税率別内訳を計算する（§5.6）。

    消費税は明細行ごとではなく、帳票全体で税率（＋課税種類）ごとに合算して1回だけ丸める。
    """
    currency = document.currency
    amount_rounding = document.amount_rounding
    tax_rounding = document.tax_rounding
    spec = get_currency_spec(currency)

    items = _get_document_items(document)
    groups: dict[tuple[str, Decimal | None], dict] = {}
    line_amounts: dict = {}

    for row in items:
        if row.item_type not in (DocumentItemType.DETAIL, DocumentItemType.DISCOUNT):
            continue

        if row.item_type == DocumentItemType.DETAIL:
            if row.quantity is None or row.unit_price is None:
                raise ValidationError("明細行の数量または単価が未入力です。")
            if not validate_decimal_precision_for_currency(row.unit_price, currency):
                raise ValidationError(
                    f"単価の小数桁が通貨（{currency}）の仕様を超えています。"
                )
            line_amount = calc_item_amount(
                row.quantity, row.unit_price, amount_rounding, currency
            )
        else:
            if row.amount is None:
                raise ValidationError("値引き行の金額が未入力です。")
            if not validate_decimal_precision_for_currency(row.amount, currency):
                raise ValidationError(
                    f"値引き金額の小数桁が通貨（{currency}）の仕様を超えています。"
                )
            line_amount = _validate_amount_bounds(Decimal(row.amount), "値引き金額")

        if row.pk:
            line_amounts[row.pk] = line_amount

        tax_cat = row.tax_category
        if tax_cat is None:
            raise ValidationError("明細行・値引き行には税区分が必須です。")

        kind = tax_cat.kind
        if kind == TaxCategoryKind.TAXABLE:
            rate = row.tax_rate if row.tax_rate is not None else tax_cat.rate
            if rate is None:
                raise ValidationError("課税行に税率が設定されていません。")
            rate_dec = Decimal(rate).quantize(Decimal("0.01"))
        else:
            rate_dec = None

        key = (kind, rate_dec)
        if key not in groups:
            groups[key] = {
                "kind": kind,
                "rate": rate_dec,
                "label": tax_cat.print_label,
                "taxable_amount": Decimal("0").quantize(spec.quantum),
            }
        groups[key]["taxable_amount"] = _validate_amount_bounds(
            groups[key]["taxable_amount"] + line_amount, "税率別合計"
        )

    def _sort_key(item_kv):
        (kind, rate_dec), _ = item_kv
        if kind == TaxCategoryKind.TAXABLE:
            return (0, -(rate_dec or Decimal("0")))
        if kind == TaxCategoryKind.NON_TAXABLE:
            return (1, Decimal("0"))
        return (2, Decimal("0"))

    tax_breakdown: list[dict] = []
    subtotal = Decimal("0").quantize(spec.quantum)
    tax_amount = Decimal("0").quantize(spec.quantum)

    for _key, g in sorted(groups.items(), key=_sort_key):
        group_amount = g["taxable_amount"]
        if g["kind"] == TaxCategoryKind.TAXABLE:
            group_tax = apply_rounding(
                group_amount * g["rate"] / Decimal("100"),
                tax_rounding,
                currency,
            )
            rate_str = f"{g['rate']:.2f}"
        else:
            group_tax = Decimal("0").quantize(spec.quantum)
            rate_str = None

        subtotal = _validate_amount_bounds(subtotal + group_amount, "税抜合計")
        tax_amount = _validate_amount_bounds(tax_amount + group_tax, "消費税額")

        tax_breakdown.append(
            {
                "kind": g["kind"],
                "rate": rate_str,
                "label": g["label"],
                "taxable_amount": f"{group_amount:.2f}",
                "tax_amount": f"{group_tax:.2f}",
            }
        )

    total = _validate_amount_bounds(subtotal + tax_amount, "税込合計")

    return DocumentTotals(
        subtotal=subtotal,
        tax_amount=tax_amount,
        total=total,
        tax_breakdown=tax_breakdown,
        line_amounts=line_amounts,
    )


def calculate_quotation_cost_summary(quotation) -> QuotationCostSummary:
    """見積書の原価集計（仕入れ金額合計・見積粗利額・粗利率・原価未入力行数）を返す。"""
    totals = calculate_document_totals(quotation)
    currency = quotation.currency
    spec = get_currency_spec(currency)
    cost_total = Decimal("0").quantize(spec.quantum)
    missing_cost_count = 0

    for row in _get_document_items(quotation):
        if row.item_type != DocumentItemType.DETAIL:
            continue
        cost_amt = calc_cost_amount(row, quotation.amount_rounding, currency)
        if cost_amt is None:
            if not getattr(row, "is_overhead", False):
                missing_cost_count += 1
        else:
            cost_total = _validate_amount_bounds(cost_total + cost_amt, "仕入れ金額合計")

    gross_profit = _validate_amount_bounds(totals.subtotal - cost_total, "見積粗利額")
    if totals.subtotal > Decimal("0"):
        gross_margin_rate = (
            (gross_profit / totals.subtotal) * Decimal("100")
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        gross_margin_rate = None

    return QuotationCostSummary(
        cost_total=cost_total,
        gross_profit=gross_profit,
        gross_margin_rate=gross_margin_rate,
        missing_cost_count=missing_cost_count,
    )


@dataclass(frozen=True)
class DocumentListTotal:
    """一覧・案件詳細の税込合計表示用データ（下書きは参考額）。"""

    text: str
    is_reference: bool
    amount: Decimal | None = None


def get_document_list_total(document) -> DocumentListTotal:
    """確定以降は確定税込合計、下書きは明細ありなら参考税込合計、明細なしは '—' を返す。"""
    if document.status != "draft" and document.total is not None:
        return DocumentListTotal(
            text=format_currency_amount(document.total, document.currency),
            is_reference=False,
            amount=Decimal(document.total),
        )

    if document.status != "draft":
        return DocumentListTotal(text="—", is_reference=False, amount=None)

    items = _get_document_items(document)
    has_amount_items = any(
        row.item_type in (DocumentItemType.DETAIL, DocumentItemType.DISCOUNT)
        for row in items
    )
    if not has_amount_items:
        return DocumentListTotal(text="—", is_reference=False, amount=None)

    try:
        totals = calculate_document_totals(document)
    except ValidationError:
        return DocumentListTotal(text="—", is_reference=False, amount=None)

    return DocumentListTotal(
        text=format_currency_amount(totals.total, document.currency),
        is_reference=True,
        amount=totals.total,
    )
