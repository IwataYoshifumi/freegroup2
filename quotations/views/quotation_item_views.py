"""見積明細の Misoca 風直接編集画面および行単位自動保存ビュー（§5.5 / §5.6 / §7.1〜7.8 / §16.1）。"""

import json
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from attachments.models import Attachment
from attachments.permissions import can_delete_attachment
from back_navigator.back_navigator import BackNavigator
from quotations.checks import get_document_item_max_depth
from quotations.currencies import format_currency_amount, get_currency_decimal_places
from quotations.forms.quotation_items import (
    QuotationBulkMarginForm,
    QuotationItemForm,
    QuotationOverheadForm,
    apply_validation_error_to_form,
    format_decimal_for_input,
)
from quotations.models import (
    DocumentItemType,
    Item,
    QuotationItem,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import can_edit_quotation, can_view_cost, can_view_item_list
from quotations.services import (
    add_overhead_item,
    add_quotation_item,
    add_quotation_item_from_catalog,
    build_item_category_tree_rows,
    build_quotation_item_tree_rows,
    bulk_update_margin_rate,
    calc_cost_amount,
    calculate_document_totals,
    delete_quotation_item,
    get_previous_detail_margin_rate,
    has_item_price_changed,
    refresh_quotation_item_price,
    reorder_quotation_items,
    update_quotation_item,
)
from quotations.services.quotation_items import normalize_document_item_unit
from quotations.views.quotation_views import _QuotationObjectMixin


def _is_ajax_request(request) -> bool:
    """fetch / XHR による JSON 要求かを判定する。"""
    accept = request.headers.get("Accept", "")
    return (
        request.headers.get("x-requested-with") == "XMLHttpRequest"
        or "application/json" in accept
        or (request.content_type or "").startswith("application/json")
    )


def _extract_post_data(request):
    """JSON または form-encoded POST データを辞書状に取得する。"""
    if (request.content_type or "").startswith("application/json"):
        try:
            raw = json.loads(request.body.decode("utf-8") or "{}")
            if isinstance(raw, dict):
                return {k: ("" if v is None else str(v)) for k, v in raw.items()}
        except (ValueError, UnicodeDecodeError):
            return {}
    return request.POST


def _format_form_errors_text(form: QuotationItemForm) -> str:
    """フォーム上の全エラーを 1 行の利用者向けメッセージにまとめる。"""
    msgs = []
    for err in form.non_field_errors():
        msgs.append(str(err))
    for field_errs in form.errors.values():
        for err in field_errs:
            txt = str(err)
            if txt not in msgs:
                msgs.append(txt)
    return " / ".join(msgs)


def _build_items_url(
    request,
    quotation,
    *,
    anchor_item_id=None,
    query_params: dict[str, str] | None = None,
) -> str:
    """明細編集画面への URL を組み立てる（back_stack と保存行アンカーを維持）。"""
    base = reverse("quotations:quotation_items", kwargs={"pk": quotation.pk})
    params: dict[str, str] = {}
    if query_params:
        params.update({k: v for k, v in query_params.items() if v})
    raw_back = (
        request.POST.get(BackNavigator.PARAM_NAME)
        or request.GET.get(BackNavigator.PARAM_NAME)
        or ""
    ).strip()
    if raw_back:
        params[BackNavigator.PARAM_NAME] = raw_back
    if params:
        base += "?" + urlencode(params)
    if anchor_item_id:
        base += f"#row-{anchor_item_id}"
    return base


def _get_subtree_ids(quotation, root_item_id) -> list:
    """指定行とその全子孫行の ID リストを返す。"""
    all_rows = list(
        QuotationItem.objects.filter(quotation=quotation).values_list("id", "parent_id")
    )
    children_map: dict = {}
    for row_id, pid in all_rows:
        children_map.setdefault(pid, []).append(row_id)
    result = []
    stack = [root_item_id]
    while stack:
        cur = stack.pop()
        result.append(cur)
        stack.extend(children_map.get(cur, []))
    return result


def _compute_indent_state(
    *,
    is_editable: bool,
    is_heading: bool,
    item,
    prev_heading,
    prev_heading_depth: int,
    subtree_max_rel_depth: int,
    max_depth: int,
) -> tuple[bool, str, str]:
    """段下げ可否・親見出しID・無効理由ツールチップを返す（§5.5）。"""
    if not is_editable or prev_heading is None or item.parent_id == prev_heading.id:
        return False, "", ""
    new_self_depth = prev_heading_depth + 1
    new_deepest_depth = prev_heading_depth + subtree_max_rel_depth
    if is_heading and new_self_depth >= max_depth:
        return False, "", f"見出しは{max_depth - 1}段目までです"
    if new_deepest_depth > max_depth:
        return False, "", f"階層は最大{max_depth}段までです"
    return True, str(prev_heading.id), ""


def _resolve_add_target_parent(cd: dict, *, child_parent, after_item):
    """行追加時の親項目を解決する（見出し行でも親指定を許可、§5.5）。"""
    if child_parent is not None:
        return child_parent
    if after_item is not None:
        return (
            after_item
            if after_item.item_type == DocumentItemType.HEADING
            else after_item.parent
        )
    return cd.get("parent")


def _bulk_move_document_items(
    doc,
    *,
    doc_filter_kwargs: dict,
    item_model,
    tree_rows: list,
    reorder_fn,
    user,
    raw_item_ids,
    raw_target_parent_id: str,
) -> None:
    """複数行を選択し、指定見出し（または最上位）の配下末尾へまとめて移動する。"""
    if not isinstance(raw_item_ids, list) or not raw_item_ids:
        raise ValidationError("移動する行を 1 行以上選択してください。")

    items_by_id = {str(tr.item.pk): tr.item for tr in tree_rows}
    selected_ids = []
    seen_ids = set()
    for raw_id in raw_item_ids:
        sid = str(raw_id or "").strip()
        if sid and sid not in seen_ids:
            if sid not in items_by_id:
                raise ValidationError("この帳票に含まれない行が指定されています。")
            seen_ids.add(sid)
            selected_ids.append(sid)
    if not selected_ids:
        raise ValidationError("移動する行を 1 行以上選択してください。")

    target_parent = None
    target_parent_pk = None
    target_depth = 0
    if raw_target_parent_id:
        if raw_target_parent_id not in items_by_id:
            raise ValidationError("移動先の見出しがこの帳票内に存在しません。")
        target_parent = items_by_id[raw_target_parent_id]
        if target_parent.item_type != DocumentItemType.HEADING:
            raise ValidationError("移動先に指定できるのは見出し行だけです。")
        target_parent_pk = target_parent.pk
        target_depth = target_parent.get_depth()

    children_map: dict = {}
    for tr in tree_rows:
        children_map.setdefault(tr.item.parent_id, []).append(tr.item)

    def _has_selected_ancestor(item) -> bool:
        pid = item.parent_id
        guard = 0
        while pid is not None and guard < 30:
            guard += 1
            if str(pid) in seen_ids:
                return True
            parent_obj = items_by_id.get(str(pid))
            pid = parent_obj.parent_id if parent_obj is not None else None
        return False

    roots_to_move = [
        tr.item
        for tr in tree_rows
        if str(tr.item.pk) in seen_ids and not _has_selected_ancestor(tr.item)
    ]
    root_pks = {r.pk for r in roots_to_move}

    def _collect_subtree_ids(root_pk) -> set:
        found = {root_pk}
        stack = [root_pk]
        while stack:
            cur = stack.pop()
            for child in children_map.get(cur, []):
                if child.pk not in found:
                    found.add(child.pk)
                    stack.append(child.pk)
        return found

    if target_parent_pk is not None:
        for r in roots_to_move:
            if target_parent_pk in _collect_subtree_ids(r.pk):
                raise ValidationError("自分自身または配下の見出しへは移動できません。")

    def _subtree_max_rel_depth(node_pk) -> int:
        children = children_map.get(node_pk, [])
        if not children:
            return 1
        return 1 + max(_subtree_max_rel_depth(c.pk) for c in children)

    max_depth = get_document_item_max_depth()
    max_rel = max(_subtree_max_rel_depth(r.pk) for r in roots_to_move)
    if target_depth + max_rel > max_depth:
        raise ValidationError(f"明細の階層は最大 {max_depth} 段までです。")

    existing_target_children = list(
        item_model.objects.filter(parent_id=target_parent_pk, **doc_filter_kwargs)
        .exclude(pk__in=root_pks)
        .order_by("sort_order", "id")
    )
    new_order = existing_target_children + roots_to_move
    updates = [
        {"id": obj.pk, "parent_id": target_parent_pk, "sort_order": idx}
        for idx, obj in enumerate(new_order, start=1)
    ]
    reorder_fn(doc, user, updates)


def _serialize_summary_payload(quotation, *, can_view_cost_flag: bool) -> dict:
    """見積書の階層小計・画面下部合計・原価サマリーを JSON 向けに集計して返す。"""
    tree_rows = build_quotation_item_tree_rows(quotation)
    totals = calculate_document_totals(quotation)

    heading_subtotals = {
        str(tr.item.pk): format_currency_amount(tr.subtotal, quotation.currency)
        for tr in tree_rows
        if tr.item.item_type == DocumentItemType.HEADING
    }

    totals_payload = {
        "subtotal_display": format_currency_amount(totals.subtotal, quotation.currency),
        "tax_display": format_currency_amount(totals.tax_amount, quotation.currency),
        "total_display": format_currency_amount(totals.total, quotation.currency),
        "tax_breakdown": [
            {
                "label": entry.get("label", ""),
                "taxable_display": format_currency_amount(
                    Decimal(entry["taxable_amount"]), quotation.currency
                ),
                "tax_display": format_currency_amount(
                    Decimal(entry["tax_amount"]), quotation.currency
                ),
            }
            for entry in totals.tax_breakdown
        ],
    }

    cost_payload = None
    heading_cost_summaries = {}
    if can_view_cost_flag:
        for tr in tree_rows:
            if tr.item.item_type == DocumentItemType.HEADING:
                heading_cost_summaries[str(tr.item.pk)] = {
                    "cost_subtotal_display": format_currency_amount(
                        tr.cost_subtotal, quotation.currency
                    ),
                    "gross_profit_display": format_currency_amount(
                        tr.gross_profit, quotation.currency
                    ),
                    "gross_margin_rate": (
                        f"{tr.gross_margin_rate:.2f}"
                        if tr.gross_margin_rate is not None
                        else None
                    ),
                    "is_gross_profit_negative": bool(
                        tr.gross_profit is not None and tr.gross_profit < Decimal("0")
                    ),
                    "has_missing_cost": tr.has_missing_cost,
                }
        summary = quotation.cost_summary()
        has_neg_margin = any(
            tr.item.item_type == DocumentItemType.DETAIL
            and tr.item.margin_rate is not None
            and tr.item.margin_rate < Decimal("0")
            for tr in tree_rows
        )
        cost_payload = {
            "total_cost_display": format_currency_amount(
                summary.cost_total, quotation.currency
            ),
            "gross_profit_display": format_currency_amount(
                summary.gross_profit, quotation.currency
            ),
            "gross_margin_rate": (
                str(summary.gross_margin_rate)
                if summary.gross_margin_rate is not None
                else None
            ),
            "missing_cost_count": summary.missing_cost_count,
            "has_negative_margin": has_neg_margin,
            "is_gross_profit_negative": summary.gross_profit < Decimal("0"),
        }

    return {
        "tree_rows": tree_rows,
        "totals": totals,
        "heading_subtotals": heading_subtotals,
        "heading_cost_summaries": heading_cost_summaries,
        "totals_payload": totals_payload,
        "cost_payload": cost_payload,
    }


def _serialize_row_payload(
    quotation,
    row: QuotationItem,
    *,
    totals_line_amounts: dict,
    can_view_cost_flag: bool,
) -> dict:
    """保存後の 1 行分の表示値・入力値・操作 URL を JSON で返す（原価は can_view_cost のみ）。"""
    dec_places = get_currency_decimal_places(quotation.currency)
    is_detail = row.item_type == DocumentItemType.DETAIL
    is_discount = row.item_type == DocumentItemType.DISCOUNT
    is_heading = row.item_type == DocumentItemType.HEADING

    if is_detail:
        amt = totals_line_amounts.get(row.id, row.amount)
        amount_display = format_currency_amount(amt, quotation.currency)
    elif is_discount:
        amount_display = format_currency_amount(row.amount, quotation.currency)
    elif is_heading:
        amount_display = format_currency_amount(Decimal("0"), quotation.currency)
    else:
        amount_display = ""

    payload = {
        "id": str(row.pk),
        "item_type": row.item_type,
        "item_type_display": row.get_item_type_display(),
        "parent_id": str(row.parent_id) if row.parent_id else "",
        "name": row.name,
        "quantity": format_decimal_for_input(row.quantity),
        "unit": row.unit,
        "unit_price": format_decimal_for_input(row.unit_price, dec_places),
        "amount_input": (
            format_decimal_for_input(row.amount, dec_places) if is_discount else ""
        ),
        "tax_category": str(row.tax_category_id) if row.tax_category_id else "",
        "note": row.note,
        "amount_display": amount_display,
        "is_overhead": bool(row.is_overhead),
        "has_price_changed": has_item_price_changed(row),
        "edit_url": reverse(
            "quotations:quotation_item_edit",
            kwargs={"pk": quotation.pk, "item_pk": row.pk},
        ),
        "change_type_url": reverse(
            "quotations:quotation_item_change_type",
            kwargs={"pk": quotation.pk, "item_pk": row.pk},
        ),
        "move_url": reverse(
            "quotations:quotation_item_move",
            kwargs={"pk": quotation.pk, "item_pk": row.pk},
        ),
        "delete_url": reverse(
            "quotations:quotation_item_delete",
            kwargs={"pk": quotation.pk, "item_pk": row.pk},
        ),
    }

    if can_view_cost_flag:
        cost_amt = (
            calc_cost_amount(row, quotation.amount_rounding, quotation.currency)
            if is_detail and row.cost_unit_price is not None
            else None
        )
        is_neg = bool(
            is_detail
            and row.margin_rate is not None
            and row.margin_rate < Decimal("0")
        )
        payload.update(
            {
                "cost_unit_price": format_decimal_for_input(
                    row.cost_unit_price, dec_places
                ),
                "cost_unit_price_display": (
                    format_currency_amount(row.cost_unit_price, quotation.currency)
                    if is_detail and row.cost_unit_price is not None
                    else ""
                ),
                "cost_amount_display": (
                    format_currency_amount(cost_amt, quotation.currency)
                    if cost_amt is not None
                    else ""
                ),
                "margin_rate": (
                    str(row.margin_rate) if row.margin_rate is not None else ""
                ),
                "is_negative_margin": is_neg,
            }
        )
    return payload


def _build_items_editor_context(request, quotation, *, back: BackNavigator):
    """明細編集画面のコンテキストを構築する。"""
    can_edit_items = quotation.status == QuotationStatus.DRAFT
    can_view_cost_flag = can_view_cost(request.user, quotation)
    dec_places = get_currency_decimal_places(quotation.currency)
    prev_margin_rate = get_previous_detail_margin_rate(quotation)

    tree_rows = build_quotation_item_tree_rows(quotation)

    siblings_by_parent: dict = {}
    for tr in tree_rows:
        siblings_by_parent.setdefault(tr.item.parent_id, []).append(tr.item.id)

    move_flags: dict = {}
    for sib_ids in siblings_by_parent.values():
        last_idx = len(sib_ids) - 1
        for idx, sid in enumerate(sib_ids):
            move_flags[sid] = (idx > 0, idx < last_idx)

    direct_attach_map: dict = {}
    for att in Attachment.objects.filter(quotation_item__quotation=quotation).order_by(
        "created_at", "id"
    ):
        direct_attach_map.setdefault(att.quotation_item_id, []).append(att)
    direct_attach_counts = {k: len(v) for k, v in direct_attach_map.items()}
    children_map: dict = {}
    for tr in tree_rows:
        children_map.setdefault(tr.item.parent_id, []).append(tr.item.id)

    def _descendant_info(node_id):
        desc_count = 0
        total_att = direct_attach_counts.get(node_id, 0)
        max_rel_depth = 1
        for cid in children_map.get(node_id, []):
            c_desc, c_att, c_rel_depth = _descendant_info(cid)
            desc_count += 1 + c_desc
            total_att += c_att
            if 1 + c_rel_depth > max_rel_depth:
                max_rel_depth = 1 + c_rel_depth
        return desc_count, total_att, max_rel_depth

    max_depth = get_document_item_max_depth()

    calc_error = None
    totals = None
    try:
        totals = calculate_document_totals(quotation)
    except ValidationError as exc:
        calc_error = " / ".join(exc.messages)

    active_taxes = list(
        TaxCategory.objects.filter(is_active=True).order_by("sort_order", "id")
    )
    default_tax = next((t for t in active_taxes if t.is_default), None)
    heading_choices = [
        {"id": str(tr.item.pk), "name": tr.item.name, "depth": tr.depth}
        for tr in tree_rows
        if tr.item.item_type == DocumentItemType.HEADING
    ]

    rows = []
    has_negative_margin = False
    prev_heading = None
    prev_heading_depth = 0
    for tr in tree_rows:
        it = tr.item
        is_heading = it.item_type == DocumentItemType.HEADING
        is_detail = it.item_type == DocumentItemType.DETAIL
        is_discount = it.item_type == DocumentItemType.DISCOUNT
        is_note = it.item_type == DocumentItemType.NOTE

        if is_heading:
            amount_disp = format_currency_amount(tr.subtotal, quotation.currency)
            unit_price_disp = ""
        elif is_note:
            amount_disp = ""
            unit_price_disp = ""
        elif is_discount:
            amount_disp = format_currency_amount(it.amount, quotation.currency)
            unit_price_disp = ""
        else:
            line_amt = totals.line_amounts.get(it.id, it.amount) if totals else it.amount
            amount_disp = format_currency_amount(line_amt, quotation.currency)
            unit_price_disp = format_currency_amount(it.unit_price, quotation.currency)

        cost_unit_disp = ""
        cost_amount_disp = ""
        cost_unit_input = ""
        margin_input = ""
        is_neg_margin = False
        heading_cost_subtotal_disp = ""
        heading_gross_profit_disp = ""
        heading_gross_margin_rate = None
        heading_is_gross_profit_neg = False
        heading_has_missing_cost = False
        if can_view_cost_flag and is_heading:
            heading_cost_subtotal_disp = format_currency_amount(
                tr.cost_subtotal, quotation.currency
            )
            heading_gross_profit_disp = format_currency_amount(
                tr.gross_profit, quotation.currency
            )
            heading_gross_margin_rate = (
                f"{tr.gross_margin_rate:.2f}"
                if tr.gross_margin_rate is not None
                else None
            )
            heading_is_gross_profit_neg = bool(
                tr.gross_profit is not None and tr.gross_profit < Decimal("0")
            )
            heading_has_missing_cost = tr.has_missing_cost
        if can_view_cost_flag and is_detail:
            if it.cost_unit_price is not None:
                cost_unit_input = format_decimal_for_input(it.cost_unit_price, dec_places)
                cost_unit_disp = format_currency_amount(
                    it.cost_unit_price, quotation.currency
                )
                cost_amt = calc_cost_amount(
                    it, quotation.amount_rounding, quotation.currency
                )
                cost_amount_disp = format_currency_amount(cost_amt, quotation.currency)
            if it.margin_rate is not None:
                margin_input = str(it.margin_rate)
                if it.margin_rate < Decimal("0"):
                    is_neg_margin = True
                    has_negative_margin = True

        can_up, can_down = move_flags.get(it.id, (False, False))
        desc_cnt, subtree_att_cnt, subtree_max_rel_depth = _descendant_info(it.id)
        direct_att_cnt = direct_attach_counts.get(it.id, 0)
        is_editable = can_edit_items and not it.is_overhead
        can_indent, indent_target_parent_id, indent_disabled_reason = _compute_indent_state(
            is_editable=is_editable,
            is_heading=is_heading,
            item=it,
            prev_heading=prev_heading,
            prev_heading_depth=prev_heading_depth,
            subtree_max_rel_depth=subtree_max_rel_depth,
            max_depth=max_depth,
        )
        can_outdent = bool(is_editable and it.parent_id is not None)
        can_add_child_heading = bool(is_editable and is_heading and tr.depth < max_depth - 1)
        if is_heading:
            prev_heading = it
            prev_heading_depth = tr.depth

        rows.append(
            {
                "item": it,
                "depth": tr.depth,
                "indent_px": max(0, (tr.depth - 1) * 20),
                "is_heading": is_heading,
                "is_detail": is_detail,
                "is_discount": is_discount,
                "is_note": is_note,
                "is_editable_row": can_edit_items and not it.is_overhead,
                "can_add_child_heading": can_add_child_heading,
                "indent_disabled_reason": indent_disabled_reason,
                "quantity_input": format_decimal_for_input(it.quantity),
                "unit_price_input": (
                    format_decimal_for_input(it.unit_price, dec_places)
                    if is_detail
                    else (
                        format_decimal_for_input(it.amount, dec_places)
                        if is_discount
                        else ""
                    )
                ),
                "unit_price_display": unit_price_disp,
                "amount_display": amount_disp,
                "cost_unit_input": cost_unit_input,
                "margin_input": margin_input,
                "cost_unit_price_display": cost_unit_disp,
                "cost_amount_display": cost_amount_disp,
                "is_negative_margin": is_neg_margin,
                "heading_cost_subtotal_display": heading_cost_subtotal_disp,
                "heading_gross_profit_display": heading_gross_profit_disp,
                "heading_gross_margin_rate": heading_gross_margin_rate,
                "heading_is_gross_profit_negative": heading_is_gross_profit_neg,
                "heading_has_missing_cost": heading_has_missing_cost,
                "can_move_up": can_edit_items and can_up,
                "can_move_down": can_edit_items and can_down,
                "can_add_child": can_edit_items and is_heading,
                "can_indent": can_indent,
                "indent_target_parent_id": indent_target_parent_id,
                "can_outdent": can_outdent,
                "attachment_count": direct_att_cnt,
                "attachments": direct_attach_map.get(it.id, []) if is_heading else [],
                "subtree_attachment_count": subtree_att_cnt,
                "descendant_count": desc_cnt,
                "has_children": desc_cnt > 0,
                "has_price_changed": can_edit_items and has_item_price_changed(it),
                "edit_url": reverse(
                    "quotations:quotation_item_edit",
                    kwargs={"pk": quotation.pk, "item_pk": it.pk},
                ),
                "change_type_url": reverse(
                    "quotations:quotation_item_change_type",
                    kwargs={"pk": quotation.pk, "item_pk": it.pk},
                ),
                "move_url": reverse(
                    "quotations:quotation_item_move",
                    kwargs={"pk": quotation.pk, "item_pk": it.pk},
                ),
                "delete_url": reverse(
                    "quotations:quotation_item_delete",
                    kwargs={"pk": quotation.pk, "item_pk": it.pk},
                ),
                "refresh_price_url": reverse(
                    "quotations:quotation_item_refresh_price",
                    kwargs={"pk": quotation.pk, "item_pk": it.pk},
                ),
            }
        )

    if totals is not None:
        subtotal_disp = format_currency_amount(totals.subtotal, quotation.currency)
        tax_disp = format_currency_amount(totals.tax_amount, quotation.currency)
        total_disp = format_currency_amount(totals.total, quotation.currency)
        tax_breakdown = [
            {
                "label": entry.get("label", ""),
                "taxable_display": format_currency_amount(
                    Decimal(entry["taxable_amount"]), quotation.currency
                ),
                "tax_display": format_currency_amount(
                    Decimal(entry["tax_amount"]), quotation.currency
                ),
            }
            for entry in totals.tax_breakdown
        ]
    else:
        subtotal_disp = tax_disp = total_disp = "—"
        tax_breakdown = []

    cost_info = None
    if can_view_cost_flag and calc_error is None:
        summary = quotation.cost_summary()
        cost_info = {
            "total_cost_display": format_currency_amount(
                summary.cost_total, quotation.currency
            ),
            "gross_profit_display": format_currency_amount(
                summary.gross_profit, quotation.currency
            ),
            "gross_margin_rate": summary.gross_margin_rate,
            "missing_cost_count": summary.missing_cost_count,
            "has_negative_margin": has_negative_margin,
            "is_gross_profit_negative": summary.gross_profit < Decimal("0"),
        }

    pick_item_search_url = (
        reverse("quotations:item_search") + "?" + urlencode({"quotation_id": str(quotation.pk)})
    )
    item_suggest_url = (
        reverse("quotations:item_search_suggest")
        + "?"
        + urlencode({"quotation_id": str(quotation.pk)})
        if can_view_item_list(request.user)
        else ""
    )

    return {
        "doc": quotation,
        "quotation": quotation,
        "is_invoice": False,
        "doc_type_label": "見積書",
        "doc_edit_url": reverse("quotations:quotation_edit", kwargs={"pk": quotation.pk}),
        "doc_detail_url": reverse("quotations:quotation_detail", kwargs={"pk": quotation.pk}),
        "doc_detail_label": "見積詳細へ戻る",
        "item_add_url": reverse("quotations:quotation_item_add", kwargs={"pk": quotation.pk}),
        "bulk_move_url": reverse("quotations:quotation_item_bulk_move", kwargs={"pk": quotation.pk}),
        "reorder_url": reverse("quotations:quotation_item_reorder", kwargs={"pk": quotation.pk}),
        "pick_item_search_url": pick_item_search_url,
        "item_suggest_url": item_suggest_url,
        "show_quotation_item_tools": True,
        "rows": rows,
        "can_edit_items": can_edit_items,
        "can_view_cost": can_view_cost_flag,
        "can_edit_deal_header": can_edit_quotation(request.user, quotation) and can_edit_items,
        "active_taxes": active_taxes,
        "item_categories": build_item_category_tree_rows(active_only=True),
        "default_tax_id": str(default_tax.pk) if default_tax is not None else "",
        "heading_choices": heading_choices,
        "decimal_step": "1" if dec_places <= 0 else "0.01",
        "max_depth": max_depth,
        "calc_error": calc_error,
        "subtotal_display": subtotal_disp,
        "tax_display": tax_disp,
        "total_display": total_disp,
        "tax_breakdown": tax_breakdown,
        "cost_info": cost_info,
        "overhead_form": QuotationOverheadForm(quotation=quotation),
        "bulk_margin_form": QuotationBulkMarginForm(),
        "prev_margin_rate": (
            format_decimal_for_input(prev_margin_rate)
            if prev_margin_rate is not None
            else ""
        ),
        "back": back,
        "active_menu": "quotations:quotation_list",
    }


def _row_matches_submitted(row: QuotationItem, cd: dict, edited_field: str) -> bool:
    """送信された値が DB の現在の行内容と同一（変更なし）か判定する。"""
    if edited_field == "margin_rate":
        return False
    if row.item_type != cd["item_type"]:
        return False
    parent_obj = cd.get("parent")
    new_parent_id = parent_obj.id if parent_obj is not None else None
    if row.parent_id != new_parent_id:
        return False
    if (row.name or "") != (cd.get("name") or "") or (row.note or "") != (cd.get("note") or ""):
        return False

    if row.item_type == DocumentItemType.DETAIL:
        tax_obj = cd.get("tax_category")
        new_tax_id = tax_obj.id if tax_obj is not None else None
        return (
            row.quantity == cd.get("quantity")
            and (row.unit or "") == normalize_document_item_unit(
                DocumentItemType.DETAIL, cd.get("unit")
            )
            and row.unit_price == cd.get("unit_price")
            and row.tax_category_id == new_tax_id
            and row.cost_unit_price == cd.get("cost_unit_price")
        )
    if row.item_type == DocumentItemType.DISCOUNT:
        tax_obj = cd.get("tax_category")
        new_tax_id = tax_obj.id if tax_obj is not None else None
        return row.amount == cd.get("amount") and row.tax_category_id == new_tax_id
    return True


def _save_item_edit(
    quotation,
    row: QuotationItem,
    form: QuotationItemForm,
    user,
) -> QuotationItem:
    """QuotationItemForm の cleaned_data を用いて update_quotation_item を呼ぶ。"""
    cd = form.cleaned_data
    item_type = cd["item_type"]

    if item_type in (DocumentItemType.HEADING, DocumentItemType.NOTE):
        return update_quotation_item(
            row,
            user,
            parent=cd["parent"],
            item_type=item_type,
            name=cd["name"],
            quantity=None,
            unit="",
            unit_price=None,
            amount=None,
            tax_category=None,
            cost_unit_price=None,
            note=cd["note"],
        )

    if item_type == DocumentItemType.DISCOUNT:
        return update_quotation_item(
            row,
            user,
            parent=cd["parent"],
            item_type=item_type,
            name=cd["name"],
            quantity=None,
            unit="",
            unit_price=None,
            amount=cd["amount"],
            tax_category=cd["tax_category"],
            cost_unit_price=None,
            note=cd["note"],
        )

    recalc_from_margin = form.compute_recalc_from_margin()
    kwargs = {
        "parent": cd["parent"],
        "item_type": item_type,
        "name": cd["name"],
        "quantity": cd["quantity"],
        "unit": cd["unit"],
        "tax_category": cd["tax_category"],
        "cost_unit_price": cd["cost_unit_price"],
        "note": cd["note"],
    }
    if recalc_from_margin:
        kwargs["margin_rate"] = cd["margin_rate"]
    else:
        kwargs["unit_price"] = cd["unit_price"]
    return update_quotation_item(row, user, **kwargs)


class QuotationItemsView(_QuotationObjectMixin, View):
    """見積明細の Misoca 風直接編集画面（確定後は表示のみ、§7.4 / §16.1 #5）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_items_edit.html"

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        back = BackNavigator(request)
        back.push_current(
            title=f"明細編集: {quotation.display_number}",
            keys=["cost", "page"],
        )
        context = _build_items_editor_context(request, quotation, back=back)
        return render(request, self.template_name, context)


class QuotationItemAddView(_QuotationObjectMixin, View):
    """明細行の 1 行追加（最下部・下に追加・子として追加、fetch JSON / POST 両対応、§16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        return redirect(_build_items_url(request, quotation))

    def post(self, request, pk):
        is_ajax = _is_ajax_request(request)
        try:
            quotation = self.get_quotation(pk)
        except PermissionDenied as exc:
            if is_ajax:
                return JsonResponse(
                    {"ok": False, "error": str(exc) or "この見積書を編集する権限がありません。"},
                    status=403,
                )
            raise

        data = _extract_post_data(request)
        if quotation.status != QuotationStatus.DRAFT:
            err = "確定済みの見積書の明細は変更できません。"
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            return redirect(_build_items_url(request, quotation))

        can_view_cost_flag = can_view_cost(request.user, quotation)
        prev_margin = get_previous_detail_margin_rate(quotation)

        add_after_id = (data.get("add_after_id") or "").strip()
        add_child_id = (data.get("add_child_id") or "").strip()
        edited_field = (data.get("edited_field") or "").strip()

        after_item = (
            get_object_or_404(QuotationItem, pk=add_after_id, quotation=quotation)
            if add_after_id
            else None
        )
        child_parent = (
            get_object_or_404(QuotationItem, pk=add_child_id, quotation=quotation)
            if add_child_id
            else None
        )

        form = QuotationItemForm(
            data,
            quotation=quotation,
            can_view_cost=can_view_cost_flag,
            default_margin_rate=prev_margin,
            edited_field=edited_field,
        )
        if form.is_valid():
            cd = form.cleaned_data
            target_parent = _resolve_add_target_parent(
                cd, child_parent=child_parent, after_item=after_item
            )
            recalc_from_margin = form.compute_recalc_from_margin()
            add_unit_price = None if recalc_from_margin else cd.get("unit_price")
            try:
                with transaction.atomic():
                    new_row = add_quotation_item(
                        quotation,
                        request.user,
                        parent=target_parent,
                        item_type=cd["item_type"],
                        name=cd["name"],
                        quantity=cd.get("quantity"),
                        unit=cd.get("unit") or "",
                        unit_price=add_unit_price,
                        amount=cd.get("amount"),
                        tax_category=cd.get("tax_category"),
                        cost_unit_price=cd.get("cost_unit_price"),
                        margin_rate=cd.get("margin_rate"),
                        note=cd.get("note") or "",
                    )
                    if after_item is not None:
                        target_pid = target_parent.id if target_parent is not None else None
                        siblings = list(
                            QuotationItem.objects.filter(
                                quotation=quotation, parent_id=target_pid
                            )
                            .exclude(pk=new_row.pk)
                            .order_by("sort_order", "id")
                        )
                        if (
                            after_item.item_type == DocumentItemType.HEADING
                            and target_parent == after_item
                        ):
                            insert_idx = 0
                        else:
                            insert_idx = len(siblings)
                            for idx, sib in enumerate(siblings):
                                if sib.pk == after_item.pk:
                                    insert_idx = idx + 1
                                    break
                        siblings.insert(insert_idx, new_row)
                        updates = [
                            {
                                "id": sib.pk,
                                "parent_id": sib.parent_id,
                                "sort_order": order_no,
                            }
                            for order_no, sib in enumerate(siblings, start=1)
                        ]
                        reorder_quotation_items(quotation, request.user, updates)

                if is_ajax:
                    summary_data = _serialize_summary_payload(
                        quotation, can_view_cost_flag=can_view_cost_flag
                    )
                    resp = {
                        "ok": True,
                        "message": "保存しました",
                        "row": _serialize_row_payload(
                            quotation,
                            new_row,
                            totals_line_amounts=summary_data["totals"].line_amounts,
                            can_view_cost_flag=can_view_cost_flag,
                        ),
                        "heading_subtotals": summary_data["heading_subtotals"],
                        "totals": summary_data["totals_payload"],
                    }
                    if can_view_cost_flag:
                        resp["cost_info"] = summary_data["cost_payload"]
                        resp["heading_cost_summaries"] = summary_data["heading_cost_summaries"]
                    return JsonResponse(resp)

                messages.success(request, f"明細行「{new_row.name}」を追加しました。")
                return redirect(
                    _build_items_url(request, quotation, anchor_item_id=new_row.pk)
                )
            except ValidationError as exc:
                apply_validation_error_to_form(form, exc)

        err_text = _format_form_errors_text(form)
        if is_ajax:
            return JsonResponse({"ok": False, "error": err_text}, status=400)
        messages.error(request, err_text)
        return redirect(_build_items_url(request, quotation))


class QuotationItemEditView(_QuotationObjectMixin, View):
    """明細行の 1 行単位自動保存・更新（fetch JSON / POST 両対応、§7.4 / §16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def get(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

    def post(self, request, pk, item_pk):
        is_ajax = _is_ajax_request(request)
        try:
            quotation = self.get_quotation(pk)
        except PermissionDenied as exc:
            if is_ajax:
                return JsonResponse(
                    {"ok": False, "error": str(exc) or "この見積書を編集する権限がありません。"},
                    status=403,
                )
            raise

        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        data = _extract_post_data(request)
        if "parent" not in data and row.parent_id is not None:
            data = data.copy() if hasattr(data, "copy") else dict(data)
            data["parent"] = str(row.parent_id)
        edited_field = (data.get("edited_field") or "").strip()

        if row.is_overhead:
            err = "諸経費行は直接編集できません。"
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        can_view_cost_flag = can_view_cost(request.user, quotation)
        prev_margin = get_previous_detail_margin_rate(quotation)

        form = QuotationItemForm(
            data,
            quotation=quotation,
            instance=row,
            can_view_cost=can_view_cost_flag,
            default_margin_rate=prev_margin,
            edited_field=edited_field,
        )
        if form.is_valid():
            new_type = form.cleaned_data["item_type"]
            if (
                row.item_type == DocumentItemType.HEADING
                and new_type != DocumentItemType.HEADING
                and row.children.exists()
            ):
                form.add_error(
                    "item_type",
                    "子項目を持つ見出し行の行種別は変更できません。先に子項目を移動または削除してください。",
                )
            elif _row_matches_submitted(row, form.cleaned_data, edited_field):
                if quotation.status != QuotationStatus.DRAFT:
                    err = "確定済みの見積書の明細は変更できません。"
                    if is_ajax:
                        return JsonResponse({"ok": False, "error": err}, status=400)
                    messages.error(request, err)
                    return redirect(
                        _build_items_url(request, quotation, anchor_item_id=row.pk)
                    )
                if is_ajax:
                    return JsonResponse({"ok": True, "unchanged": True})
                return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))
            else:
                parent_changed = (
                    (form.cleaned_data.get("parent").id if form.cleaned_data.get("parent") else None)
                    != row.parent_id
                )
                try:
                    updated = _save_item_edit(quotation, row, form, request.user)
                    if is_ajax:
                        summary_data = _serialize_summary_payload(
                            quotation, can_view_cost_flag=can_view_cost_flag
                        )
                        resp = {
                            "ok": True,
                            "message": "保存しました",
                            "reload": parent_changed,
                            "row": _serialize_row_payload(
                                quotation,
                                updated,
                                totals_line_amounts=summary_data["totals"].line_amounts,
                                can_view_cost_flag=can_view_cost_flag,
                            ),
                            "heading_subtotals": summary_data["heading_subtotals"],
                            "totals": summary_data["totals_payload"],
                        }
                        if can_view_cost_flag:
                            resp["cost_info"] = summary_data["cost_payload"]
                            resp["heading_cost_summaries"] = summary_data["heading_cost_summaries"]
                        return JsonResponse(resp)

                    messages.success(
                        request, f"明細行「{updated.name}」を更新しました。"
                    )
                    return redirect(
                        _build_items_url(request, quotation, anchor_item_id=updated.pk)
                    )
                except ValidationError as exc:
                    apply_validation_error_to_form(form, exc)

        err_text = _format_form_errors_text(form)
        if is_ajax:
            return JsonResponse({"ok": False, "error": err_text}, status=400)
        messages.error(request, err_text)
        return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))


class QuotationItemChangeTypeView(_QuotationObjectMixin, View):
    """明細行の行種別変更（添付がある場合は確認画面を表示、§16.1 #5-2 / #5-5）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_item_confirm_action.html"

    def _build_initial_type_form(self, request, quotation, row, target_type: str):
        can_view_cost_flag = can_view_cost(request.user, quotation)
        prev_margin = get_previous_detail_margin_rate(quotation)
        form = QuotationItemForm(
            quotation=quotation,
            instance=row,
            can_view_cost=can_view_cost_flag,
            default_margin_rate=prev_margin,
        )
        if target_type in DocumentItemType.values:
            form.fields["item_type"].initial = target_type
            if target_type == DocumentItemType.DETAIL:
                if row.quantity is None:
                    form.fields["quantity"].initial = "1"
                if row.unit_price is None:
                    form.fields["unit_price"].initial = "0"
                if row.tax_category_id is None:
                    default_tax = TaxCategory.objects.filter(
                        is_default=True, is_active=True
                    ).first()
                    if default_tax is not None:
                        form.fields["tax_category"].initial = default_tax.pk
            elif target_type == DocumentItemType.DISCOUNT:
                if row.tax_category_id is None:
                    default_tax = TaxCategory.objects.filter(
                        is_default=True, is_active=True
                    ).first()
                    if default_tax is not None:
                        form.fields["tax_category"].initial = default_tax.pk
        return form

    def get(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書の明細は変更できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        target_type = (request.GET.get("item_type") or "").strip()
        form = self._build_initial_type_form(request, quotation, row, target_type)
        attachment_count = row.attachments.count()

        return render(
            request,
            self.template_name,
            {
                "action_mode": "change_type",
                "quotation": quotation,
                "item": row,
                "form": form,
                "attachment_count": attachment_count,
                "descendant_count": row.children.count(),
                "cancel_url": _build_items_url(
                    request, quotation, anchor_item_id=row.pk
                ),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書の明細は変更できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        can_view_cost_flag = can_view_cost(request.user, quotation)
        prev_margin = get_previous_detail_margin_rate(quotation)
        form = QuotationItemForm(
            request.POST,
            quotation=quotation,
            instance=row,
            can_view_cost=can_view_cost_flag,
            default_margin_rate=prev_margin,
        )
        if form.is_valid():
            new_type = form.cleaned_data["item_type"]
            if (
                row.item_type == DocumentItemType.HEADING
                and new_type != DocumentItemType.HEADING
                and row.children.exists()
            ):
                form.add_error(
                    "item_type",
                    "子項目を持つ見出し行の行種別は変更できません。先に子項目を移動または削除してください。",
                )
            else:
                try:
                    updated = _save_item_edit(quotation, row, form, request.user)
                    messages.success(
                        request,
                        f"明細行「{updated.name}」の行種別を変更しました。",
                    )
                    return redirect(
                        _build_items_url(request, quotation, anchor_item_id=updated.pk)
                    )
                except ValidationError as exc:
                    apply_validation_error_to_form(form, exc)

        return render(
            request,
            self.template_name,
            {
                "action_mode": "change_type",
                "quotation": quotation,
                "item": row,
                "form": form,
                "attachment_count": row.attachments.count(),
                "descendant_count": row.children.count(),
                "cancel_url": _build_items_url(
                    request, quotation, anchor_item_id=row.pk
                ),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )


class QuotationItemMoveView(_QuotationObjectMixin, View):
    """同じ親項目の中での上下移動（§7.4 / §16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def post(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        direction = (request.POST.get("direction") or "").strip()

        siblings = list(
            QuotationItem.objects.filter(
                quotation=quotation, parent_id=row.parent_id
            ).order_by("sort_order", "id")
        )
        idx = next((i for i, s in enumerate(siblings) if s.pk == row.pk), None)
        if idx is None or direction not in ("up", "down"):
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        swap_idx = idx - 1 if direction == "up" else idx + 1
        if swap_idx < 0 or swap_idx >= len(siblings):
            if quotation.status != QuotationStatus.DRAFT:
                messages.error(request, "確定済みの見積書の明細は変更できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        siblings[idx], siblings[swap_idx] = siblings[swap_idx], siblings[idx]
        updates = [
            {"id": sib.pk, "parent_id": sib.parent_id, "sort_order": order_no}
            for order_no, sib in enumerate(siblings, start=1)
        ]
        try:
            reorder_quotation_items(quotation, request.user, updates)
            messages.success(request, f"明細行「{row.name}」の並び順を変更しました。")
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))


class QuotationItemDeleteView(_QuotationObjectMixin, View):
    """明細行の削除（添付がある場合は確認画面を表示、ない場合は即実行、§16.1 #5-2 / #5-5）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_item_confirm_action.html"

    def get(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書の明細は変更できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        subtree_ids = _get_subtree_ids(quotation, row.pk)
        attachment_count = Attachment.objects.filter(
            quotation_item_id__in=subtree_ids
        ).count()
        descendant_count = max(0, len(subtree_ids) - 1)

        return render(
            request,
            self.template_name,
            {
                "action_mode": "delete",
                "quotation": quotation,
                "item": row,
                "attachment_count": attachment_count,
                "descendant_count": descendant_count,
                "cancel_url": _build_items_url(
                    request, quotation, anchor_item_id=row.pk
                ),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        row_name = row.name
        try:
            deleted_count = delete_quotation_item(row, request.user)
            if deleted_count > 1:
                messages.success(
                    request,
                    f"明細行「{row_name}」と配下を含む {deleted_count} 行を削除しました。",
                )
            else:
                messages.success(request, f"明細行「{row_name}」を削除しました。")
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_items_url(request, quotation))


class QuotationItemOverheadView(_QuotationObjectMixin, View):
    """諸経費計算画面・実行ビュー（§7.5 / §16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_item_overhead.html"

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書には諸経費を追加できません。")
            return redirect(_build_items_url(request, quotation))

        form = QuotationOverheadForm(quotation=quotation)
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": form,
                "cancel_url": _build_items_url(request, quotation),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書には諸経費を追加できません。")
            return redirect(_build_items_url(request, quotation))

        form = QuotationOverheadForm(request.POST, quotation=quotation)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                overhead_row = add_overhead_item(
                    quotation,
                    request.user,
                    rate_percent=cd["rate_percent"],
                    parent=cd["parent"],
                    name=cd["name"],
                )
                messages.success(
                    request,
                    f"諸経費行「{overhead_row.name}」を追加しました。",
                )
                return redirect(
                    _build_items_url(request, quotation, anchor_item_id=overhead_row.pk)
                )
            except ValidationError as exc:
                apply_validation_error_to_form(form, exc)

        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": form,
                "cancel_url": _build_items_url(request, quotation),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )


class QuotationItemPickCatalogView(_QuotationObjectMixin, View):
    """品目検索画面から 1 件を選んで明細に追加する（§7.6 / §16.1 #5-2 pick-item/）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        item_id = (request.POST.get("catalog_item_id") or "").strip()
        parent_id = (request.POST.get("parent_id") or "").strip()

        catalog_item = get_object_or_404(Item, pk=item_id)
        if parent_id:
            parent_obj = get_object_or_404(
                QuotationItem, pk=parent_id, quotation=quotation
            )
        else:
            tree_rows = build_quotation_item_tree_rows(quotation)
            if tree_rows:
                last_item = tree_rows[-1].item
                parent_obj = (
                    last_item
                    if last_item.item_type == DocumentItemType.HEADING
                    else last_item.parent
                )
            else:
                parent_obj = None
        try:
            new_row = add_quotation_item_from_catalog(
                quotation,
                request.user,
                catalog_item,
                parent=parent_obj,
            )
            messages.success(
                request,
                f"品目から「{new_row.name}」を明細に追加しました。",
            )
            return redirect(
                _build_items_url(request, quotation, anchor_item_id=new_row.pk)
            )
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
            return redirect(_build_items_url(request, quotation))


class QuotationItemRefreshPriceView(_QuotationObjectMixin, View):
    """品目の単価・仕入れ単価の更新確認画面および実行（§7.7 / §16.1 #5-3）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_item_refresh_price.html"

    def get(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(
            QuotationItem.objects.select_related("item"), pk=item_pk, quotation=quotation
        )
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書の単価は更新できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))
        if row.item_id is None:
            messages.error(request, "品目と紐づいていない行の単価は更新できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))
        if row.item.currency != quotation.currency:
            messages.error(request, "品目の通貨が見積書の通貨と異なるため単価を更新できません。")
            return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))

        catalog = row.item
        can_view_cost_flag = can_view_cost(request.user, quotation)

        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "item": row,
                "catalog": catalog,
                "can_view_cost": can_view_cost_flag,
                "current_unit_price_display": format_currency_amount(
                    row.unit_price, quotation.currency
                ),
                "new_unit_price_display": (
                    format_currency_amount(catalog.standard_unit_price, quotation.currency)
                    if catalog.standard_unit_price is not None
                    else "変更なし（品目側が空）"
                ),
                "current_cost_price_display": (
                    format_currency_amount(row.cost_unit_price, quotation.currency)
                    if can_view_cost_flag
                    else ""
                ),
                "new_cost_price_display": (
                    (
                        format_currency_amount(
                            catalog.standard_cost_unit_price, quotation.currency
                        )
                        if catalog.standard_cost_unit_price is not None
                        else "変更なし（品目側が空）"
                    )
                    if can_view_cost_flag
                    else ""
                ),
                "cancel_url": _build_items_url(
                    request, quotation, anchor_item_id=row.pk
                ),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        try:
            updated = refresh_quotation_item_price(row, request.user)
            messages.success(
                request,
                f"明細行「{updated.name}」の単価を品目の最新価格に更新しました。",
            )
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_items_url(request, quotation, anchor_item_id=row.pk))


class QuotationItemBulkMarginView(_QuotationObjectMixin, View):
    """選択した明細行の粗利率を一括変更する（§7.2 / §16.1 #5-2 bulk-margin/）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        return redirect(_build_items_url(request, quotation))

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        item_ids = [x for x in request.POST.getlist("item_ids") if x]
        raw_rate = (request.POST.get("margin_rate") or "").strip()

        if not raw_rate:
            messages.error(request, "粗利率（%）を入力してください。")
            return redirect(_build_items_url(request, quotation))
        try:
            margin_rate = Decimal(raw_rate)
        except (InvalidOperation, ValueError):
            messages.error(request, "粗利率は数値で入力してください。")
            return redirect(_build_items_url(request, quotation))

        try:
            updated_rows = bulk_update_margin_rate(
                quotation, request.user, item_ids, margin_rate
            )
            messages.success(
                request, f"{len(updated_rows)} 行の粗利率を一括変更しました。"
            )
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_items_url(request, quotation))


class QuotationItemAttachmentsView(_QuotationObjectMixin, View):
    """見出し行の添付ファイル一覧・追加・削除導線（§7.8 / §12.2 / §16.1 #5-4）。"""

    required_permission_func = staticmethod(can_view_cost)
    template_name = "quotations/quotations/quotation_item_attachments.html"

    def get(self, request, pk, item_pk):
        quotation = self.get_quotation(pk)
        row = get_object_or_404(QuotationItem, pk=item_pk, quotation=quotation)
        if row.item_type != DocumentItemType.HEADING:
            messages.error(request, "添付ファイルを扱えるのは見出し行だけです。")
            return redirect(
                reverse("quotations:quotation_detail", kwargs={"pk": quotation.pk})
            )

        attachment_rows = [
            {
                "attachment": att,
                "can_delete": can_delete_attachment(request.user, att),
            }
            for att in row.attachments.select_related("uploaded_by").all()
        ]
        can_upload = can_edit_quotation(
            request.user, quotation
        ) and request.user.has_perm("attachments.add_attachment")

        back = BackNavigator(request)
        back.push_current(title=f"行の添付: {row.name}", keys=["page"])

        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "item": row,
                "attachment_rows": attachment_rows,
                "can_upload": can_upload,
                "can_edit": can_edit_quotation(request.user, quotation),
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )


def _extract_reorder_payload(request) -> tuple[str, list]:
    """ドラッグ並べ替え用の JSON ペイロードから (parent_id, ordered_ids) を取り出す。"""
    if (request.content_type or "").startswith("application/json"):
        try:
            raw = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            raw = {}
        if isinstance(raw, dict):
            parent_id = str(raw.get("parent_id") or "").strip()
            ordered_ids = raw.get("ordered_ids") or []
            return parent_id, ordered_ids
    parent_id = str(request.POST.get("parent_id") or "").strip()
    ordered_ids = request.POST.getlist("ordered_ids")
    return parent_id, ordered_ids


def _reorder_document_items(
    doc,
    *,
    tree_rows: list,
    reorder_fn,
    user,
    raw_parent_id: str,
    raw_ordered_ids,
) -> None:
    """同一階層（または親変更を伴う）並び順を検証して保存する。"""
    if not isinstance(raw_ordered_ids, list) or not raw_ordered_ids:
        raise ValidationError("並び替え対象の行が指定されていません。")
    items_by_id = {str(tr.item.pk): tr.item for tr in tree_rows}
    parent_pk = None
    if raw_parent_id:
        if raw_parent_id not in items_by_id:
            raise ValidationError("親項目がこの帳票内に存在しません。")
        parent_obj = items_by_id[raw_parent_id]
        if parent_obj.item_type != DocumentItemType.HEADING:
            raise ValidationError("親項目に指定できるのは見出し行だけです。")
        parent_pk = parent_obj.pk

    updates = []
    seen = set()
    for idx, raw_id in enumerate(raw_ordered_ids, start=1):
        sid = str(raw_id or "").strip()
        if not sid or sid in seen:
            continue
        if sid not in items_by_id:
            raise ValidationError("この帳票に含まれない行が指定されています。")
        seen.add(sid)
        updates.append({"id": items_by_id[sid].pk, "parent_id": parent_pk, "sort_order": idx})
    if not updates:
        raise ValidationError("並び替え対象の行が指定されていません。")
    reorder_fn(doc, user, updates)


def _extract_bulk_move_payload(request) -> tuple[list, str]:
    """まとめて移動用の JSON / POST ペイロードから (item_ids, target_parent_id) を取り出す。"""
    if (request.content_type or "").startswith("application/json"):
        try:
            raw = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            raw = {}
        if isinstance(raw, dict):
            raw_ids = raw.get("item_ids") or []
            target_parent_id = str(raw.get("target_parent_id") or "").strip()
            return raw_ids, target_parent_id
    raw_ids = request.POST.getlist("item_ids")
    target_parent_id = str(request.POST.get("target_parent_id") or "").strip()
    return raw_ids, target_parent_id


class QuotationItemBulkMoveView(_QuotationObjectMixin, View):
    """複数行を選択し、指定見出し（または最上位）の配下末尾へまとめて移動する。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.DRAFT:
            return JsonResponse(
                {"ok": False, "error": "確定済みの見積書の明細は変更できません。"},
                status=400,
            )
        raw_ids, target_parent_id = _extract_bulk_move_payload(request)
        tree_rows = build_quotation_item_tree_rows(quotation)
        try:
            _bulk_move_document_items(
                quotation,
                doc_filter_kwargs={"quotation": quotation},
                item_model=QuotationItem,
                tree_rows=tree_rows,
                reorder_fn=reorder_quotation_items,
                user=request.user,
                raw_item_ids=raw_ids,
                raw_target_parent_id=target_parent_id,
            )
            return JsonResponse({"ok": True, "message": "選択した行を移動しました。"})
        except ValidationError as exc:
            return JsonResponse(
                {"ok": False, "error": " / ".join(exc.messages)},
                status=400,
            )


class QuotationItemReorderView(_QuotationObjectMixin, View):
    """ドラッグ＆ドロップによる明細の並べ替え（同一階層・親変更両対応）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.DRAFT:
            return JsonResponse(
                {"ok": False, "error": "確定済みの見積書の明細は変更できません。"},
                status=400,
            )
        raw_parent_id, raw_ordered_ids = _extract_reorder_payload(request)
        tree_rows = build_quotation_item_tree_rows(quotation)
        try:
            _reorder_document_items(
                quotation,
                tree_rows=tree_rows,
                reorder_fn=reorder_quotation_items,
                user=request.user,
                raw_parent_id=raw_parent_id,
                raw_ordered_ids=raw_ordered_ids,
            )
            return JsonResponse({"ok": True, "message": "並び順を更新しました。"})
        except ValidationError as exc:
            return JsonResponse(
                {"ok": False, "error": " / ".join(exc.messages)},
                status=400,
            )
