"""請求項目（明細の追加・編集・削除・並べ替え・品目コピー・単価更新）のサービス（仕様書 §5.5 / §10.1 / §14）。"""

from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Max

from quotations.models import (
    DocumentItemType,
    Invoice,
    InvoiceItem,
    InvoiceStatus,
    Item,
    TaxCategory,
)
from quotations.permissions import can_edit_invoice
from quotations.services.calculation import calc_item_amount, calculate_document_totals
from quotations.services.quotation_items import normalize_document_item_unit

_UNSET = object()


@dataclass(frozen=True)
class InvoiceTreeRow:
    """表示・PDF 用の階層付き請求項目（見出し行の小計付き）。"""

    item: InvoiceItem
    depth: int
    subtotal: Decimal | None


def _lock_draft_invoice(invoice_or_id, user=None) -> Invoice:
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id
    invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
    if user is not None and not can_edit_invoice(user, invoice):
        raise PermissionDenied("この請求書を編集する権限がありません。")
    if invoice.is_archived:
        raise ValidationError("アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。")
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError("確定済みの請求書の明細は変更できません。")
    return invoice


def _touch_invoice(invoice: Invoice, user) -> None:
    invoice.updated_by = user
    invoice.save(update_fields=["updated_by", "updated_at"])


def _sync_invoice_detail_fields(row: InvoiceItem, invoice: Invoice) -> None:
    """行種別に応じて金額・税率・単位を整合させる（請求項目は原価を持たない）。"""
    row.unit = normalize_document_item_unit(row.item_type, row.unit)
    if row.item_type != DocumentItemType.DETAIL:
        if row.item_type in (DocumentItemType.HEADING, DocumentItemType.NOTE):
            row.amount = None
            row.tax_rate = None
        return

    if row.quantity is not None and row.unit_price is not None:
        row.amount = calc_item_amount(
            row.quantity,
            row.unit_price,
            invoice.amount_rounding,
            invoice.currency,
        )


def build_invoice_item_tree_rows(invoice: Invoice) -> list[InvoiceTreeRow]:
    """請求項目を表示順（階層順）に並べ、各見出し行の配下小計を算出して返す（§5.5）。"""
    totals = calculate_document_totals(invoice)
    items = list(
        invoice.items.select_related("tax_category", "item").order_by("sort_order", "id")
    )
    children_map: dict = {}
    for row in items:
        children_map.setdefault(row.parent_id, []).append(row)

    def _subtree_sum(node_id) -> Decimal:
        total_sub = Decimal("0")
        for child in children_map.get(node_id, []):
            if child.item_type == DocumentItemType.HEADING:
                total_sub += _subtree_sum(child.id)
            elif child.item_type in (DocumentItemType.DETAIL, DocumentItemType.DISCOUNT):
                total_sub += totals.line_amounts.get(child.id, Decimal("0"))
        return total_sub

    result: list[InvoiceTreeRow] = []

    def _walk(parent_id, depth: int):
        for child in children_map.get(parent_id, []):
            sub = (
                _subtree_sum(child.id)
                if child.item_type == DocumentItemType.HEADING
                else None
            )
            result.append(InvoiceTreeRow(item=child, depth=depth, subtotal=sub))
            _walk(child.id, depth + 1)

    _walk(None, 1)
    return result


def add_invoice_item(
    invoice_or_id,
    user,
    *,
    parent: InvoiceItem | None = None,
    item_type: str,
    name: str,
    quantity: Decimal | None = None,
    unit: str = "",
    unit_price: Decimal | None = None,
    amount: Decimal | None = None,
    tax_category: TaxCategory | None = None,
    note: str = "",
    sort_order: int | None = None,
    item: Item | None = None,
    item_unit_price: Decimal | None = None,
) -> InvoiceItem:
    """請求項目を 1 行追加する（§5.5 / §14-26）。"""
    with transaction.atomic():
        invoice = _lock_draft_invoice(invoice_or_id, user)

        if tax_category is not None and not tax_category.is_active:
            raise ValidationError("無効な税区分は選択できません。")

        parent_id = parent.id if parent is not None else None
        if sort_order is None:
            max_sort = (
                InvoiceItem.objects.filter(
                    invoice=invoice, parent_id=parent_id
                ).aggregate(m=Max("sort_order"))["m"]
            )
            eff_sort_order = 1 if max_sort is None else max_sort + 1
        else:
            eff_sort_order = sort_order

        tax_rate = tax_category.rate if tax_category is not None else None
        row = InvoiceItem(
            invoice=invoice,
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
            note=note,
        )
        _sync_invoice_detail_fields(row, invoice)
        row.full_clean()
        row.save()
        _touch_invoice(invoice, user)
        return row


def update_invoice_item(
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
    note=_UNSET,
    sort_order=_UNSET,
) -> InvoiceItem:
    """請求項目を 1 行更新する（確定後は不可、§5.5 / §14-26）。"""
    row_id = row_or_id.id if isinstance(row_or_id, InvoiceItem) else row_or_id

    with transaction.atomic():
        initial_row = InvoiceItem.objects.select_related("invoice").get(pk=row_id)
        invoice = _lock_draft_invoice(initial_row.invoice_id, user)
        row = InvoiceItem.objects.select_related("tax_category").get(
            pk=row_id, invoice=invoice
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
            ("note", note),
            ("sort_order", sort_order),
        ):
            if val is not _UNSET:
                setattr(row, attr, val)

        if (
            old_item_type == DocumentItemType.HEADING
            and row.item_type != DocumentItemType.HEADING
            and InvoiceItem.objects.filter(invoice=invoice, parent=row).exists()
        ):
            raise ValidationError(
                "子項目を持つ見出し行の行種別は変更できません。先に子項目を移動または削除してください。"
            )

        if row.item_type != DocumentItemType.DETAIL:
            row.item = None
            row.item_unit_price = None

        if tax_category is not _UNSET:
            new_cat_id = tax_category.id if tax_category is not None else None
            if (
                tax_category is not None
                and new_cat_id != old_tax_cat_id
                and not tax_category.is_active
            ):
                raise ValidationError("無効な税区分は選択できません。")
            row.tax_category = tax_category
            row.tax_rate = tax_category.rate if tax_category is not None else None

        _sync_invoice_detail_fields(row, invoice)
        row.full_clean()
        row.save()

        if parent is not _UNSET and sort_order is _UNSET and old_parent_id != row.parent_id:
            if row.parent_id is not None:
                max_sort = (
                    InvoiceItem.objects.filter(invoice=invoice, parent_id=row.parent_id)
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
                        InvoiceItem.objects.filter(pk=top_anc_id, invoice=invoice)
                        .values_list("parent_id", flat=True)
                        .first()
                    )
                    if p_id is None:
                        break
                    top_anc_id = p_id
                top_siblings = list(
                    InvoiceItem.objects.filter(invoice=invoice, parent_id__isnull=True)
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

        if parent is not _UNSET:
            all_rows = list(
                InvoiceItem.objects.filter(invoice=invoice).select_related(
                    "invoice", "tax_category", "parent"
                )
            )
            by_id = {it.id: it for it in all_rows}
            for it in all_rows:
                it.parent = by_id.get(it.parent_id) if it.parent_id else None
            for it in all_rows:
                it.full_clean()

        _touch_invoice(invoice, user)
        return row


def delete_invoice_item(row_or_id, user) -> int:
    """請求項目とその子孫行をすべて削除し、削除件数を返す（確定後は不可、§5.5 / §14-26）。"""
    row_id = row_or_id.id if isinstance(row_or_id, InvoiceItem) else row_or_id

    with transaction.atomic():
        initial_row = InvoiceItem.objects.only("id", "invoice_id").get(pk=row_id)
        invoice = _lock_draft_invoice(initial_row.invoice_id, user)
        row = InvoiceItem.objects.get(pk=row_id, invoice=invoice)

        all_rows = list(InvoiceItem.objects.filter(invoice=invoice).only("id", "parent_id"))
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
        row.delete()
        _touch_invoice(invoice, user)
        return count


def reorder_invoice_items(
    invoice_or_id, user, ordered_updates: list[dict]
) -> list[InvoiceItem]:
    """複数行の並び順・親項目を 1 トランザクションで更新する（§14-26）。"""
    with transaction.atomic():
        invoice = _lock_draft_invoice(invoice_or_id, user)
        items_by_id = {
            row.id: row
            for row in InvoiceItem.objects.filter(invoice=invoice).select_related(
                "invoice", "tax_category"
            )
        }

        for spec in ordered_updates:
            item_id = spec["id"]
            if item_id not in items_by_id:
                raise ValidationError("異なる請求書または存在しない行が指定されました。")
            row = items_by_id[item_id]
            if "parent_id" in spec:
                pid = spec["parent_id"]
                if pid is not None and pid not in items_by_id:
                    raise ValidationError("親項目がこの請求書内に存在しません。")
                row.parent_id = pid
            row.sort_order = spec["sort_order"]

        for row in items_by_id.values():
            row.parent = items_by_id.get(row.parent_id) if row.parent_id else None

        for row in items_by_id.values():
            row.full_clean()

        for row in items_by_id.values():
            row.save(update_fields=["parent", "sort_order"])

        _touch_invoice(invoice, user)
        return list(
            InvoiceItem.objects.filter(invoice=invoice).order_by("sort_order", "id")
        )


def add_invoice_item_from_catalog(
    invoice_or_id,
    user,
    catalog_item: Item,
    *,
    parent: InvoiceItem | None = None,
    sort_order: int | None = None,
) -> InvoiceItem:
    """品目マスタから請求項目を 1 行コピー追加する（§7.6 / 原価項目はコピーしない）。"""
    if not catalog_item.is_active:
        raise ValidationError("無効な品目は選択できません。")

    with transaction.atomic():
        invoice = _lock_draft_invoice(invoice_or_id, user)
        if catalog_item.currency != invoice.currency:
            raise ValidationError(
                f"品目の通貨（{catalog_item.currency}）が請求書の通貨（{invoice.currency}）と異なります。"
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

        parent_id = parent.id if parent is not None else None
        if sort_order is None:
            max_sort = (
                InvoiceItem.objects.filter(
                    invoice=invoice, parent_id=parent_id
                ).aggregate(m=Max("sort_order"))["m"]
            )
            eff_sort = 1 if max_sort is None else max_sort + 1
        else:
            eff_sort = sort_order

        row = InvoiceItem(
            invoice=invoice,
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
        )
        _sync_invoice_detail_fields(row, invoice)
        row.full_clean()
        row.save()
        _touch_invoice(invoice, user)
        return row


def has_invoice_item_price_changed(inv_item: InvoiceItem) -> bool:
    """「品目の単価が変わっています」の更新表示条件を満たすか判定する（§7.7）。"""
    if inv_item.invoice.status != InvoiceStatus.DRAFT:
        return False
    if inv_item.item_id is None:
        return False
    catalog = inv_item.item
    if catalog.currency != inv_item.invoice.currency:
        return False
    return bool(
        inv_item.item_unit_price is not None
        and catalog.standard_unit_price is not None
        and catalog.standard_unit_price != inv_item.item_unit_price
    )


def refresh_invoice_item_price(row_or_id, user) -> InvoiceItem:
    """品目の現在の標準単価で請求項目を更新し、保持した写しも更新する（§7.7）。"""
    row_id = row_or_id.id if isinstance(row_or_id, InvoiceItem) else row_or_id

    with transaction.atomic():
        initial_row = InvoiceItem.objects.only("id", "invoice_id").get(pk=row_id)
        invoice = _lock_draft_invoice(initial_row.invoice_id, user)
        row = InvoiceItem.objects.select_related("item", "tax_category").get(
            pk=row_id, invoice=invoice
        )

        if row.item_id is None:
            raise ValidationError("品目と紐づいていない行の単価は更新できません。")
        catalog = row.item
        if catalog.currency != invoice.currency:
            raise ValidationError("品目の通貨が請求書の通貨と異なるため単価を更新できません。")

        if catalog.standard_unit_price is not None:
            row.unit_price = catalog.standard_unit_price
            row.item_unit_price = catalog.standard_unit_price

        _sync_invoice_detail_fields(row, invoice)
        row.full_clean()
        row.save()
        _touch_invoice(invoice, user)
        return row
