"""見積項目（明細の編集・階層・粗利率・諸経費・品目コピー・単価更新）のサービス（仕様書 §7 / §14）。"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max

from actionlogs.models import ActionLog
from attachments.models import Attachment
from common.archive import ensure_not_archived
from quotations.models import (
    DocumentItemType,
    Item,
    Quotation,
    QuotationItem,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import can_edit_quotation
from quotations.currencies import format_currency_amount
from quotations.services.calculation import (
    apply_rounding,
    calc_cost_amount,
    calc_item_amount,
    calculate_document_totals,
)

_UNSET = object()
MIN_MARGIN_RATE = Decimal("-99999.99")
MAX_MARGIN_RATE = Decimal("99999.99")
logger = logging.getLogger(__name__)


def get_overhead_meta_display(item: QuotationItem, currency: str) -> tuple[str, str]:
    """諸経費行に保存された料率（表示・入力用文字列）と基準金額（表示用文字列）を返す。"""
    if not item.is_overhead or not isinstance(item.overhead_meta, dict):
        return "", ""
    rate_display = ""
    raw_rate = item.overhead_meta.get("rate_percent")
    if raw_rate not in (None, ""):
        try:
            rate_dec = Decimal(str(raw_rate)).normalize()
            text = format(rate_dec, "f")
            if "." in text:
                text = text.rstrip("0").rstrip(".")
            rate_display = text
        except (InvalidOperation, ValueError, TypeError):
            rate_display = ""
    base_display = ""
    raw_base = item.overhead_meta.get("base_amount")
    if raw_base not in (None, ""):
        try:
            base_display = format_currency_amount(Decimal(str(raw_base)), currency)
        except (InvalidOperation, ValueError, TypeError):
            base_display = ""
    return rate_display, base_display


def _delete_attachments_for_items(item_ids: list) -> int:
    """削除・種別変更対象の行（子孫含む）に紐づく添付ファイルを収集し、行削除＋on_commit で実体を削除する（§7.8）。"""
    if not item_ids:
        return 0
    attachments = list(Attachment.objects.filter(quotation_item_id__in=item_ids))
    if not attachments:
        return 0

    targets = [
        (att.file.storage, att.file.name)
        for att in attachments
        if att.file
    ]
    Attachment.objects.filter(pk__in=[att.pk for att in attachments]).delete()

    def _unlink_files():
        for file_storage, file_name in targets:
            try:
                if file_name and file_storage.exists(file_name):
                    file_storage.delete(file_name)
            except Exception:
                logger.exception("見積項目添付ファイルの実体削除に失敗しました: %s", file_name)

    transaction.on_commit(_unlink_files)
    return len(attachments)


@dataclass(frozen=True)
class QuotationTreeRow:
    """表示・PDF 用の階層付き見積項目（見出し行の小計・原価集計付き）。"""

    item: QuotationItem
    depth: int
    subtotal: Decimal | None
    cost_subtotal: Decimal | None = None
    gross_profit: Decimal | None = None
    gross_margin_rate: Decimal | None = None
    has_missing_cost: bool = False


def _compute_margin_rate(
    unit_price: Decimal | None,
    cost_unit_price: Decimal | None,
) -> Decimal | None:
    """単価と仕入れ単価から粗利率（%）を逆算する（0 以下は算出不能として None）。"""
    if unit_price is None or cost_unit_price is None:
        return None
    if unit_price <= Decimal("0"):
        return None
    rate = ((unit_price - cost_unit_price) / unit_price) * Decimal("100")
    rate_q = rate.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rate_q < MIN_MARGIN_RATE or rate_q > MAX_MARGIN_RATE:
        return None
    return rate_q


def _compute_unit_price_from_margin(
    cost_unit_price: Decimal,
    margin_rate_input: Decimal,
    amount_rounding: str,
    currency: str,
) -> Decimal:
    """仕入れ単価と粗利率（0 <= rate < 100）から単価を計算して丸める（§7.2）。"""
    rate_dec = Decimal(margin_rate_input)
    if rate_dec < Decimal("0") or rate_dec >= Decimal("100"):
        raise ValidationError("粗利率は 0 以上 100 未満で入力してください。")
    divisor = Decimal("1") - (rate_dec / Decimal("100"))
    raw_unit_price = Decimal(cost_unit_price) / divisor
    return apply_rounding(raw_unit_price, amount_rounding, currency)


def _lock_draft_quotation(quotation_or_id, user=None) -> Quotation:
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id
    quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
    if user is not None and not can_edit_quotation(user, quotation):
        raise PermissionDenied("この見積書を編集する権限がありません。")
    ensure_not_archived(quotation)
    if quotation.status != QuotationStatus.DRAFT:
        raise ValidationError("確定済みの見積書の明細は変更できません。")
    return quotation


def _touch_quotation(quotation: Quotation, user) -> None:
    quotation.updated_by = user
    quotation.save(update_fields=["updated_by", "updated_at"])


DEFAULT_DETAIL_UNIT = "式"


def normalize_document_item_unit(item_type: str, unit: str | None) -> str:
    """通常の明細行（DETAIL）で単位が空/空白のみのとき既定値「式」を返す。"""
    if item_type == DocumentItemType.DETAIL:
        trimmed = (unit or "").strip()
        return trimmed or DEFAULT_DETAIL_UNIT
    return ""


def _sync_detail_computed_fields(
    row: QuotationItem,
    quotation: Quotation,
    *,
    margin_rate_input: Decimal | None = None,
    recalculate_from_margin: bool = False,
) -> None:
    """明細行の単価・金額・粗利率・単位を仕様（§5.6・§7.2）に沿って整合させる。"""
    row.unit = normalize_document_item_unit(row.item_type, row.unit)
    if row.item_type != DocumentItemType.DETAIL:
        row.margin_rate = None
        row.cost_unit_price = None
        row.item_cost_unit_price = None
        if row.item_type in (DocumentItemType.HEADING, DocumentItemType.NOTE):
            row.amount = None
            row.tax_rate = None
        return

    if recalculate_from_margin:
        if row.cost_unit_price is None:
            raise ValidationError("粗利率から単価を計算するには仕入れ単価が必要です。")
        row.unit_price = _compute_unit_price_from_margin(
            row.cost_unit_price,
            margin_rate_input,
            quotation.amount_rounding,
            quotation.currency,
        )

    if row.quantity is not None and row.unit_price is not None:
        row.amount = calc_item_amount(
            row.quantity,
            row.unit_price,
            quotation.amount_rounding,
            quotation.currency,
        )
    row.margin_rate = _compute_margin_rate(row.unit_price, row.cost_unit_price)


def get_previous_detail_margin_rate(quotation: Quotation) -> Decimal | None:
    """表示順でたどった直前の明細行の粗利率（%）を初期値候補として返す（§7.2）。"""
    tree_rows = build_quotation_item_tree_rows(quotation)
    for tree_row in reversed(tree_rows):
        if tree_row.item.item_type == DocumentItemType.DETAIL:
            return tree_row.item.margin_rate
    return None


def build_quotation_item_tree_rows(quotation: Quotation) -> list[QuotationTreeRow]:
    """見積項目を表示順（階層順）に並べ、各見出し行の配下小計を算出して返す（§5.5 / §5.8）。"""
    totals = calculate_document_totals(quotation)
    items = list(
        quotation.items.select_related("tax_category", "item").order_by("sort_order", "id")
    )
    children_map: dict = {}
    for row in items:
        children_map.setdefault(row.parent_id, []).append(row)

    def _subtree_summary(node_id) -> tuple[Decimal, Decimal, bool]:
        total_sell = Decimal("0")
        total_cost = Decimal("0")
        has_missing = False
        for child in children_map.get(node_id, []):
            if child.item_type == DocumentItemType.HEADING:
                c_sell, c_cost, c_miss = _subtree_summary(child.id)
                total_sell += c_sell
                total_cost += c_cost
                if c_miss:
                    has_missing = True
            elif child.item_type in (DocumentItemType.DETAIL, DocumentItemType.DISCOUNT):
                total_sell += totals.line_amounts.get(child.id, Decimal("0"))
                if child.item_type == DocumentItemType.DETAIL:
                    c_amt = calc_cost_amount(
                        child, quotation.amount_rounding, quotation.currency
                    )
                    if c_amt is None:
                        if not getattr(child, "is_overhead", False):
                            has_missing = True
                    else:
                        total_cost += c_amt
        return total_sell, total_cost, has_missing

    result: list[QuotationTreeRow] = []

    def _walk(parent_id, depth: int):
        for child in children_map.get(parent_id, []):
            if child.item_type == DocumentItemType.HEADING:
                sub, cost_sub, has_missing = _subtree_summary(child.id)
                gp = sub - cost_sub
                if sub > Decimal("0"):
                    gm = ((gp / sub) * Decimal("100")).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                else:
                    gm = None
            else:
                sub = None
                cost_sub = None
                gp = None
                gm = None
                has_missing = False
            result.append(
                QuotationTreeRow(
                    item=child,
                    depth=depth,
                    subtotal=sub,
                    cost_subtotal=cost_sub,
                    gross_profit=gp,
                    gross_margin_rate=gm,
                    has_missing_cost=has_missing,
                )
            )
            _walk(child.id, depth + 1)

    _walk(None, 1)
    return result


def add_quotation_item(
    quotation_or_id,
    user,
    *,
    parent: QuotationItem | None = None,
    item_type: str,
    name: str,
    quantity: Decimal | None = None,
    unit: str = "",
    unit_price: Decimal | None = None,
    amount: Decimal | None = None,
    tax_category: TaxCategory | None = None,
    cost_unit_price: Decimal | None = None,
    margin_rate: Decimal | None = None,
    note: str = "",
    sort_order: int | None = None,
    item: Item | None = None,
    item_unit_price: Decimal | None = None,
    item_cost_unit_price: Decimal | None = None,
    is_overhead: bool = False,
) -> QuotationItem:
    """見積項目を 1 行追加する（§5.5 / §7.2 / §7.4 / §14-26）。"""
    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)

        if tax_category is not None and not tax_category.is_active:
            raise ValidationError("無効な税区分は選択できません。")

        parent_id = parent.id if parent is not None else None
        if sort_order is None:
            max_sort = (
                QuotationItem.objects.filter(
                    quotation=quotation, parent_id=parent_id
                ).aggregate(m=Max("sort_order"))["m"]
            )
            eff_sort_order = 1 if max_sort is None else max_sort + 1
        else:
            eff_sort_order = sort_order

        tax_rate = tax_category.rate if tax_category is not None else None
        recalc_from_margin = (
            item_type == DocumentItemType.DETAIL
            and margin_rate is not None
            and unit_price is None
        )

        row = QuotationItem(
            quotation=quotation,
            parent=parent,
            sort_order=eff_sort_order,
            item_type=item_type,
            name=name,
            quantity=quantity,
            unit=unit,
            unit_price=unit_price,
            amount=amount,
            tax_category=tax_category,
            tax_rate=tax_rate,
            item=item,
            item_unit_price=item_unit_price,
            item_cost_unit_price=item_cost_unit_price,
            cost_unit_price=cost_unit_price,
            margin_rate=margin_rate,
            is_overhead=is_overhead,
            note=note,
        )
        _sync_detail_computed_fields(
            row,
            quotation,
            margin_rate_input=margin_rate,
            recalculate_from_margin=recalc_from_margin,
        )
        row.full_clean()
        row.save()
        _touch_quotation(quotation, user)
        return row


def update_quotation_item(
    row_or_id,
    user,
    *,
    parent=_UNSET,
    item_type=_UNSET,
    name=_UNSET,
    quantity=_UNSET,
    unit=_UNSET,
    unit_price=_UNSET,
    amount=_UNSET,
    tax_category=_UNSET,
    cost_unit_price=_UNSET,
    margin_rate=_UNSET,
    note=_UNSET,
    sort_order=_UNSET,
    item=_UNSET,
    item_unit_price=_UNSET,
    item_cost_unit_price=_UNSET,
) -> QuotationItem:
    """見積項目を 1 行更新する（数量・単価・仕入れ単価変更時に粗利率と金額を再計算。§7.3 / §7.4）。"""
    row_id = row_or_id.id if isinstance(row_or_id, QuotationItem) else row_or_id

    with transaction.atomic():
        initial_row = QuotationItem.objects.select_related("quotation").get(pk=row_id)
        quotation = _lock_draft_quotation(initial_row.quotation_id, user)
        row = QuotationItem.objects.select_related("tax_category", "item").get(
            pk=row_id, quotation=quotation
        )

        old_item_type = row.item_type
        old_tax_cat_id = row.tax_category_id
        old_parent_id = row.parent_id
        for attr, val in (
            ("parent", parent),
            ("item_type", item_type),
            ("name", name),
            ("quantity", quantity),
            ("unit", unit),
            ("unit_price", unit_price),
            ("amount", amount),
            ("cost_unit_price", cost_unit_price),
            ("note", note),
            ("sort_order", sort_order),
            ("item", item),
            ("item_unit_price", item_unit_price),
            ("item_cost_unit_price", item_cost_unit_price),
        ):
            if val is not _UNSET:
                setattr(row, attr, val)

        if (
            old_item_type == DocumentItemType.HEADING
            and row.item_type != DocumentItemType.HEADING
            and QuotationItem.objects.filter(quotation=quotation, parent=row).exists()
        ):
            raise ValidationError(
                "子項目を持つ見出し行の行種別は変更できません。先に子項目を移動または削除してください。"
            )

        if row.item_type != DocumentItemType.DETAIL:
            row.item = None
            row.item_unit_price = None
            row.item_cost_unit_price = None

        if tax_category is not _UNSET:
            new_cat_id = tax_category.id if tax_category is not None else None
            if tax_category is not None and new_cat_id != old_tax_cat_id and not tax_category.is_active:
                raise ValidationError("無効な税区分は選択できません。")
            row.tax_category = tax_category
            row.tax_rate = tax_category.rate if tax_category is not None else None

        recalc_from_margin = (
            row.item_type == DocumentItemType.DETAIL
            and margin_rate is not _UNSET
            and margin_rate is not None
            and unit_price is _UNSET
        )
        _sync_detail_computed_fields(
            row,
            quotation,
            margin_rate_input=None if margin_rate is _UNSET else margin_rate,
            recalculate_from_margin=recalc_from_margin,
        )
        row.full_clean()
        if (
            old_item_type == DocumentItemType.HEADING
            and row.item_type != DocumentItemType.HEADING
        ):
            _delete_attachments_for_items([row.id])
        row.save()

        if parent is not _UNSET and sort_order is _UNSET and old_parent_id != row.parent_id:
            if row.parent_id is not None:
                max_sort = (
                    QuotationItem.objects.filter(
                        quotation=quotation, parent_id=row.parent_id
                    )
                    .exclude(pk=row.pk)
                    .aggregate(m=Max("sort_order"))["m"]
                )
                row.sort_order = 1 if max_sort is None else max_sort + 1
                row.save(update_fields=["sort_order"])
            elif old_parent_id is not None:
                top_anc_id = old_parent_id
                seen = set()
                while top_anc_id and top_anc_id not in seen:
                    seen.add(top_anc_id)
                    p_id = (
                        QuotationItem.objects.filter(pk=top_anc_id, quotation=quotation)
                        .values_list("parent_id", flat=True)
                        .first()
                    )
                    if p_id is None:
                        break
                    top_anc_id = p_id
                top_siblings = list(
                    QuotationItem.objects.filter(
                        quotation=quotation, parent_id__isnull=True
                    )
                    .exclude(pk=row.pk)
                    .order_by("sort_order", "id")
                )
                insert_idx = len(top_siblings)
                for idx, sib in enumerate(top_siblings):
                    if sib.pk == top_anc_id:
                        insert_idx = idx + 1
                        break
                top_siblings.insert(insert_idx, row)
                for order_no, sib in enumerate(top_siblings, start=1):
                    if sib.sort_order != order_no or sib.pk == row.pk:
                        sib.sort_order = order_no
                        sib.save(update_fields=["sort_order"])

        # 親項目を変更した場合、配下の子孫行を含めて階層上限を再検証する（§5.5 / §14-18）
        if parent is not _UNSET:
            all_rows = list(
                QuotationItem.objects.filter(quotation=quotation).select_related(
                    "quotation", "tax_category", "parent"
                )
            )
            by_id = {it.id: it for it in all_rows}
            for it in all_rows:
                it.parent = by_id.get(it.parent_id) if it.parent_id else None
            for it in all_rows:
                it.full_clean()

        _touch_quotation(quotation, user)
        return row


def delete_quotation_item(row_or_id, user) -> int:
    """見積項目とその子孫行をすべて削除し、削除件数を返す（確定後は不可、§5.5 / §7.4）。"""
    row_id = row_or_id.id if isinstance(row_or_id, QuotationItem) else row_or_id

    with transaction.atomic():
        initial_row = QuotationItem.objects.only("id", "quotation_id").get(pk=row_id)
        quotation = _lock_draft_quotation(initial_row.quotation_id, user)
        row = QuotationItem.objects.get(pk=row_id, quotation=quotation)

        all_rows = list(QuotationItem.objects.filter(quotation=quotation).only("id", "parent_id"))
        children_map: dict = {}
        for item in all_rows:
            children_map.setdefault(item.parent_id, []).append(item.id)

        to_delete = []
        stack = [row.id]
        while stack:
            cur = stack.pop()
            to_delete.append(cur)
            stack.extend(children_map.get(cur, []))

        count = len(to_delete)
        _delete_attachments_for_items(to_delete)
        row.delete()
        _touch_quotation(quotation, user)
        return count


def reorder_quotation_items(
    quotation_or_id, user, ordered_updates: list[dict]
) -> list[QuotationItem]:
    """複数行の並び順・親項目を 1 トランザクションで更新する（全行成功か全行失敗、§7.4 / §14-26）。

    ordered_updates: [{"id": item_id, "parent_id": parent_id_or_None, "sort_order": int}, ...]
    """
    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)
        items_by_id = {
            row.id: row
            for row in QuotationItem.objects.filter(quotation=quotation).select_related(
                "quotation", "tax_category"
            )
        }

        for spec in ordered_updates:
            item_id = spec["id"]
            if item_id not in items_by_id:
                raise ValidationError("異なる見積書または存在しない行が指定されました。")
            row = items_by_id[item_id]
            if "parent_id" in spec:
                pid = spec["parent_id"]
                if pid is not None and pid not in items_by_id:
                    raise ValidationError("親項目がこの見積書内に存在しません。")
                row.parent_id = pid
            row.sort_order = spec["sort_order"]

        # メモリ上の parent 参照を同期してから循環・階層上限を全行検証する
        for row in items_by_id.values():
            row.parent = items_by_id.get(row.parent_id) if row.parent_id else None

        for row in items_by_id.values():
            row.full_clean()

        for row in items_by_id.values():
            row.save(update_fields=["parent", "sort_order"])

        _touch_quotation(quotation, user)
        return list(
            QuotationItem.objects.filter(quotation=quotation).order_by("sort_order", "id")
        )


def bulk_update_margin_rate(
    quotation_or_id, user, item_ids: list, margin_rate: Decimal
) -> list[QuotationItem]:
    """選択された明細行の粗利率を一括変更し単価・金額を再計算する（1行でも不正なら全ロールバック、§7.2）。"""
    rate_dec = Decimal(margin_rate)
    if rate_dec < Decimal("0") or rate_dec >= Decimal("100"):
        raise ValidationError("粗利率は 0 以上 100 未満で入力してください。")
    if not item_ids:
        raise ValidationError("対象の明細行を 1 行以上選択してください。")

    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)
        rows = list(
            QuotationItem.objects.filter(quotation=quotation, pk__in=item_ids)
            .select_related("tax_category")
            .order_by("sort_order", "id")
        )
        if len(rows) != len(set(item_ids)):
            raise ValidationError("対象の見積書に含まれない行が指定されています。")

        for row in rows:
            if row.item_type != DocumentItemType.DETAIL:
                raise ValidationError(f"明細行以外（{row.name}）の粗利率は変更できません。")
            if row.cost_unit_price is None:
                raise ValidationError(
                    f"仕入れ単価が未入力の行（{row.name}）が含まれているため一括変更できません。"
                )
            _sync_detail_computed_fields(
                row,
                quotation,
                margin_rate_input=rate_dec,
                recalculate_from_margin=True,
            )
            row.full_clean()

        for row in rows:
            row.save(update_fields=["unit_price", "amount", "margin_rate"])

        _touch_quotation(quotation, user)
        return rows


def add_overhead_item(
    quotation_or_id,
    user,
    *,
    rate_percent: Decimal | None = None,
    parent: QuotationItem | None = None,
    name: str | None = None,
) -> QuotationItem:
    """対象範囲（全体または親見出し配下、諸経費行を除く）の明細金額から諸経費行を追加・更新する（§7.5）。

    同一の対象範囲（parent）に既存の諸経費行がある場合は新規追加せず、
    保存済みの料率（rate_percent 未指定時）と最新の明細金額を使って再計算・上書き更新する。
    """
    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)

        if parent is not None:
            parent_obj = QuotationItem.objects.get(pk=parent.id, quotation=quotation)
            if parent_obj.item_type != DocumentItemType.HEADING:
                raise ValidationError("対象範囲の親に見出し行以外は指定できません。")
            parent_id = parent_obj.id
        else:
            parent_obj = None
            parent_id = None

        all_items = list(
            QuotationItem.objects.filter(quotation=quotation).select_related("tax_category")
        )
        existing_overheads = sorted(
            [
                row
                for row in all_items
                if row.is_overhead and row.parent_id == parent_id
            ],
            key=lambda r: (r.sort_order, str(r.id)),
        )

        if rate_percent is not None:
            rate = Decimal(rate_percent)
        elif existing_overheads:
            stored_meta = existing_overheads[0].overhead_meta
            stored_rate = (
                stored_meta.get("rate_percent") if isinstance(stored_meta, dict) else None
            )
            if stored_rate in (None, ""):
                raise ValidationError("諸経費料率（%）を入力してください。")
            try:
                rate = Decimal(str(stored_rate))
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise ValidationError(
                    "保存されている諸経費料率が不正です。料率を入力してください。"
                ) from exc
        else:
            raise ValidationError("諸経費料率（%）を入力してください。")

        if rate < Decimal("0"):
            raise ValidationError("諸経費料率は 0 以上を指定してください。")

        children_map: dict = {}
        for it in all_items:
            children_map.setdefault(it.parent_id, []).append(it)

        def _collect_detail_rows(root_pid) -> list[QuotationItem]:
            found = []
            for child in children_map.get(root_pid, []):
                if child.item_type == DocumentItemType.DETAIL and not child.is_overhead:
                    found.append(child)
                elif child.item_type == DocumentItemType.HEADING:
                    found.extend(_collect_detail_rows(child.id))
            return found

        target_details = _collect_detail_rows(parent_id)
        base_sum = Decimal("0")
        for row in target_details:
            if row.quantity is not None and row.unit_price is not None:
                base_sum += calc_item_amount(
                    row.quantity, row.unit_price, quotation.amount_rounding, quotation.currency
                )

        overhead_amount = apply_rounding(
            base_sum * (rate / Decimal("100")),
            quotation.amount_rounding,
            quotation.currency,
        )
        meta_payload = {
            "rate_percent": format(rate.normalize(), "f"),
            "parent_id": str(parent_id) if parent_id else "",
            "base_amount": format(base_sum, "f"),
        }

        default_tax = TaxCategory.objects.filter(is_default=True, is_active=True).first()
        if default_tax is None:
            raise ValidationError("有効な既定の税区分が存在しません。")

        cleaned_name = (name or "").strip() if name is not None else ""
        if existing_overheads:
            existing = existing_overheads[0]
            if cleaned_name:
                existing.name = cleaned_name
            existing.quantity = Decimal("1")
            existing.unit = "式"
            existing.unit_price = overhead_amount
            existing.amount = overhead_amount
            existing.overhead_meta = meta_payload
            if existing.tax_category_id is None or not existing.tax_category.is_active:
                existing.tax_category = default_tax
                existing.tax_rate = default_tax.rate
            _sync_detail_computed_fields(existing, quotation)
            existing.full_clean()
            existing.save()
            _touch_quotation(quotation, user)
            return existing

        max_sort = (
            QuotationItem.objects.filter(quotation=quotation, parent_id=parent_id).aggregate(
                m=Max("sort_order")
            )["m"]
        )
        next_sort = 1 if max_sort is None else max_sort + 1

        overhead_row = QuotationItem(
            quotation=quotation,
            parent=parent_obj,
            sort_order=next_sort,
            item_type=DocumentItemType.DETAIL,
            name=cleaned_name or "諸経費",
            quantity=Decimal("1"),
            unit="式",
            unit_price=overhead_amount,
            amount=overhead_amount,
            tax_category=default_tax,
            tax_rate=default_tax.rate,
            is_overhead=True,
            overhead_meta=meta_payload,
        )
        overhead_row.full_clean()
        overhead_row.save()
        _touch_quotation(quotation, user)
        return overhead_row


def add_quotation_item_from_catalog(
    quotation_or_id,
    user,
    catalog_item: Item,
    *,
    parent: QuotationItem | None = None,
    sort_order: int | None = None,
) -> QuotationItem:
    """品目マスタから見積項目を 1 行コピー追加する（§7.6）。"""
    if not catalog_item.is_active:
        raise ValidationError("無効な品目は選択できません。")

    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)
        if catalog_item.currency != quotation.currency:
            raise ValidationError(
                f"品目の通貨（{catalog_item.currency}）が見積書の通貨（{quotation.currency}）と異なります。"
            )

        if catalog_item.model_number:
            copied_name = f"{catalog_item.name} {catalog_item.model_number}"[:255]
        else:
            copied_name = catalog_item.name[:255]

        tax_cat = catalog_item.default_tax_category
        if tax_cat is None or not tax_cat.is_active:
            tax_cat = TaxCategory.objects.filter(is_default=True, is_active=True).first()
        if tax_cat is None:
            raise ValidationError("有効な税区分が存在しません。")

        unit_price = (
            catalog_item.standard_unit_price
            if catalog_item.standard_unit_price is not None
            else Decimal("0")
        )
        cost_unit_price = catalog_item.standard_cost_unit_price

        parent_id = parent.id if parent is not None else None
        if sort_order is None:
            max_sort = (
                QuotationItem.objects.filter(
                    quotation=quotation, parent_id=parent_id
                ).aggregate(m=Max("sort_order"))["m"]
            )
            eff_sort = 1 if max_sort is None else max_sort + 1
        else:
            eff_sort = sort_order

        row = QuotationItem(
            quotation=quotation,
            parent=parent,
            sort_order=eff_sort,
            item_type=DocumentItemType.DETAIL,
            name=copied_name,
            quantity=Decimal("1"),
            unit=catalog_item.unit,
            unit_price=unit_price,
            tax_category=tax_cat,
            tax_rate=tax_cat.rate,
            item=catalog_item,
            item_unit_price=catalog_item.standard_unit_price,
            item_cost_unit_price=catalog_item.standard_cost_unit_price,
            cost_unit_price=cost_unit_price,
        )
        _sync_detail_computed_fields(row, quotation)
        row.full_clean()
        row.save()
        _touch_quotation(quotation, user)
        return row


def bulk_refresh_quotation_item_prices(
    quotation_or_id, user, item_ids: list
) -> list[QuotationItem]:
    """選択された品目連携済みの明細行に、品目マスタの最新単価・仕入れ単価を一括反映する。"""
    unique_ids = []
    seen_ids = set()
    for raw_id in item_ids or []:
        sid = str(raw_id or "").strip()
        if sid and sid not in seen_ids:
            seen_ids.add(sid)
            unique_ids.append(sid)

    if not unique_ids:
        raise ValidationError("更新する明細行を 1 行以上選択してください。")

    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)
        locked_rows = list(
            QuotationItem.objects.select_related("item", "tax_category")
            .select_for_update(of=("self",))
            .filter(quotation=quotation, pk__in=unique_ids)
        )
        rows_by_id = {str(r.pk): r for r in locked_rows}
        if len(rows_by_id) != len(unique_ids):
            raise ValidationError("この見積書に含まれない明細行が指定されています。")

        ordered_rows = [rows_by_id[sid] for sid in unique_ids]
        for row in ordered_rows:
            if (
                row.item_type != DocumentItemType.DETAIL
                or row.is_overhead
                or row.item_id is None
            ):
                raise ValidationError("品目と紐づいていない行の単価は更新できません。")
            if row.item.currency != quotation.currency:
                raise ValidationError(
                    "品目の通貨が見積書の通貨と異なる行は単価を更新できません。"
                )

        for row in ordered_rows:
            catalog = row.item
            if catalog.standard_unit_price is not None:
                row.unit_price = catalog.standard_unit_price
                row.item_unit_price = catalog.standard_unit_price
            if catalog.standard_cost_unit_price is not None:
                row.cost_unit_price = catalog.standard_cost_unit_price
                row.item_cost_unit_price = catalog.standard_cost_unit_price

            _sync_detail_computed_fields(row, quotation)
            row.full_clean()
            row.save()

        _touch_quotation(quotation, user)
        ActionLog.record(
            user=user,
            action="quotation_master_prices_refreshed",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "refreshed_count": len(ordered_rows),
                "item_ids": [str(r.pk) for r in ordered_rows],
            },
            note=f"{len(ordered_rows)}行に品目マスタの最新価格を反映",
        )
        return ordered_rows


def has_item_price_changed(q_item: QuotationItem) -> bool:
    """「品目の単価が変わっています」の更新表示条件を満たすか判定する（§7.7 / v0.6.10）。"""
    if q_item.quotation.status != QuotationStatus.DRAFT:
        return False
    if q_item.item_id is None:
        return False
    catalog = q_item.item
    if catalog.currency != q_item.quotation.currency:
        return False

    unit_changed = (
        q_item.item_unit_price is not None
        and catalog.standard_unit_price is not None
        and catalog.standard_unit_price != q_item.item_unit_price
    )
    cost_changed = (
        q_item.item_cost_unit_price is not None
        and catalog.standard_cost_unit_price is not None
        and catalog.standard_cost_unit_price != q_item.item_cost_unit_price
    )
    return unit_changed or cost_changed


def refresh_quotation_item_price(row_or_id, user) -> QuotationItem:
    """品目の現在の単価・仕入れ単価で明細行を更新し、保持した写しも更新する（§7.7 / v0.6.10）。"""
    row_id = row_or_id.id if isinstance(row_or_id, QuotationItem) else row_or_id

    with transaction.atomic():
        initial_row = QuotationItem.objects.only("id", "quotation_id").get(pk=row_id)
        quotation = _lock_draft_quotation(initial_row.quotation_id, user)
        row = QuotationItem.objects.select_related("item", "tax_category").get(
            pk=row_id, quotation=quotation
        )

        if row.item_id is None:
            raise ValidationError("品目と紐づいていない行の単価は更新できません。")
        catalog = row.item
        if catalog.currency != quotation.currency:
            raise ValidationError("品目の通貨が見積書の通貨と異なるため単価を更新できません。")

        if catalog.standard_unit_price is not None:
            row.unit_price = catalog.standard_unit_price
            row.item_unit_price = catalog.standard_unit_price
        if catalog.standard_cost_unit_price is not None:
            row.cost_unit_price = catalog.standard_cost_unit_price
            row.item_cost_unit_price = catalog.standard_cost_unit_price

        _sync_detail_computed_fields(row, quotation)
        row.full_clean()
        row.save()
        _touch_quotation(quotation, user)
        return row


def bulk_refresh_quotation_item_prices(
    quotation_or_id, user, item_ids: list
) -> list[QuotationItem]:
    """選択された品目連携済みの明細行に、品目マスタの最新単価・仕入れ単価を一括反映する。"""
    unique_ids = []
    seen_ids = set()
    for raw_id in item_ids or []:
        sid = str(raw_id or "").strip()
        if sid and sid not in seen_ids:
            seen_ids.add(sid)
            unique_ids.append(sid)

    if not unique_ids:
        raise ValidationError("更新する明細行を 1 行以上選択してください。")

    with transaction.atomic():
        quotation = _lock_draft_quotation(quotation_or_id, user)
        locked_rows = list(
            QuotationItem.objects.select_related("item", "tax_category")
            .select_for_update(of=("self",))
            .filter(quotation=quotation, pk__in=unique_ids)
        )
        rows_by_id = {str(r.pk): r for r in locked_rows}
        if len(rows_by_id) != len(unique_ids):
            raise ValidationError("この見積書に含まれない明細行が指定されています。")

        ordered_rows = [rows_by_id[sid] for sid in unique_ids]
        for row in ordered_rows:
            if (
                row.item_type != DocumentItemType.DETAIL
                or row.is_overhead
                or row.item_id is None
            ):
                raise ValidationError("品目と紐づいていない行の単価は更新できません。")
            if row.item.currency != quotation.currency:
                raise ValidationError(
                    "品目の通貨が見積書の通貨と異なる行は単価を更新できません。"
                )

        for row in ordered_rows:
            catalog = row.item
            if catalog.standard_unit_price is not None:
                row.unit_price = catalog.standard_unit_price
                row.item_unit_price = catalog.standard_unit_price
            if catalog.standard_cost_unit_price is not None:
                row.cost_unit_price = catalog.standard_cost_unit_price
                row.item_cost_unit_price = catalog.standard_cost_unit_price

            _sync_detail_computed_fields(row, quotation)
            row.full_clean()
            row.save()

        _touch_quotation(quotation, user)
        ActionLog.record(
            user=user,
            action="quotation_master_prices_refreshed",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "refreshed_count": len(ordered_rows),
                "item_ids": [str(r.pk) for r in ordered_rows],
            },
            note=f"{len(ordered_rows)}行に品目マスタの最新価格を反映",
        )
        return ordered_rows
