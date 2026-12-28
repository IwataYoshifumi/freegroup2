"""請求明細の直接編集画面および行単位自動保存ビュー（見積の明細編集画面を流用・原価なし、§10.2 / §16.1）。"""

from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from quotations.checks import get_document_item_max_depth
from quotations.currencies import format_currency_amount, get_currency_decimal_places
from quotations.forms.invoice_items import InvoiceItemForm
from quotations.forms.quotation_items import (
    apply_validation_error_to_form,
    format_decimal_for_input,
)
from quotations.models import (
    DocumentItemType,
    InvoiceItem,
    InvoiceStatus,
    Item,
    TaxCategory,
)
from quotations.permissions import can_edit_invoice, can_view_item_list
from quotations.services import (
    add_invoice_item,
    add_invoice_item_from_catalog,
    build_invoice_item_tree_rows,
    build_item_category_tree_rows,
    calculate_document_totals,
    delete_invoice_item,
    has_invoice_item_price_changed,
    refresh_invoice_item_price,
    reorder_invoice_items,
    update_invoice_item,
)
from quotations.services.quotation_items import normalize_document_item_unit
from quotations.views.invoice_views import _InvoiceObjectMixin
from quotations.views.quotation_item_views import (
    _bulk_move_document_items,
    _compute_indent_state,
    _extract_bulk_move_payload,
    _extract_post_data,
    _extract_reorder_payload,
    _format_form_errors_text,
    _is_ajax_request,
    _reorder_document_items,
    _resolve_add_target_parent,
)


def _build_invoice_items_url(
    request,
    invoice,
    *,
    anchor_item_id=None,
    query_params: dict[str, str] | None = None,
) -> str:
    """請求明細編集画面への URL を組み立てる（back_stack と保存行アンカーを維持）。"""
    base = reverse("quotations:invoice_items", kwargs={"pk": invoice.pk})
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


def _serialize_invoice_summary_payload(invoice) -> dict:
    """請求書の階層小計・画面下部合計を JSON 向けに集計して返す（原価なし）。"""
    tree_rows = build_invoice_item_tree_rows(invoice)
    totals = calculate_document_totals(invoice)

    heading_subtotals = {
        str(tr.item.pk): format_currency_amount(tr.subtotal, invoice.currency)
        for tr in tree_rows
        if tr.item.item_type == DocumentItemType.HEADING
    }

    totals_payload = {
        "subtotal_display": format_currency_amount(totals.subtotal, invoice.currency),
        "tax_display": format_currency_amount(totals.tax_amount, invoice.currency),
        "total_display": format_currency_amount(totals.total, invoice.currency),
        "tax_breakdown": [
            {
                "label": entry.get("label", ""),
                "taxable_display": format_currency_amount(
                    Decimal(entry["taxable_amount"]), invoice.currency
                ),
                "tax_display": format_currency_amount(
                    Decimal(entry["tax_amount"]), invoice.currency
                ),
            }
            for entry in totals.tax_breakdown
        ],
    }

    return {
        "tree_rows": tree_rows,
        "totals": totals,
        "heading_subtotals": heading_subtotals,
        "totals_payload": totals_payload,
    }


def _serialize_invoice_row_payload(
    invoice,
    row: InvoiceItem,
    *,
    totals_line_amounts: dict,
) -> dict:
    """保存後の請求項目 1 行分の表示値・入力値・操作 URL を JSON で返す（原価項目なし）。"""
    dec_places = get_currency_decimal_places(invoice.currency)
    is_detail = row.item_type == DocumentItemType.DETAIL
    is_discount = row.item_type == DocumentItemType.DISCOUNT
    is_heading = row.item_type == DocumentItemType.HEADING

    if is_detail:
        amt = totals_line_amounts.get(row.id, row.amount)
        amount_display = format_currency_amount(amt, invoice.currency)
    elif is_discount:
        amount_display = format_currency_amount(row.amount, invoice.currency)
    elif is_heading:
        amount_display = format_currency_amount(Decimal("0"), invoice.currency)
    else:
        amount_display = ""

    return {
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
        "is_overhead": False,
        "has_price_changed": has_invoice_item_price_changed(row),
        "edit_url": reverse(
            "quotations:invoice_item_edit",
            kwargs={"pk": invoice.pk, "item_pk": row.pk},
        ),
        "change_type_url": reverse(
            "quotations:invoice_item_change_type",
            kwargs={"pk": invoice.pk, "item_pk": row.pk},
        ),
        "move_url": reverse(
            "quotations:invoice_item_move",
            kwargs={"pk": invoice.pk, "item_pk": row.pk},
        ),
        "delete_url": reverse(
            "quotations:invoice_item_delete",
            kwargs={"pk": invoice.pk, "item_pk": row.pk},
        ),
    }


def _build_invoice_items_editor_context(request, invoice, *, back: BackNavigator):
    """請求明細編集画面のコンテキストを構築する（quotation_items_edit.html を共用、原価なし）。"""
    can_edit_items = invoice.status == InvoiceStatus.DRAFT
    dec_places = get_currency_decimal_places(invoice.currency)
    tree_rows = build_invoice_item_tree_rows(invoice)

    siblings_by_parent: dict = {}
    for tr in tree_rows:
        siblings_by_parent.setdefault(tr.item.parent_id, []).append(tr.item.id)

    move_flags: dict = {}
    for sib_ids in siblings_by_parent.values():
        last_idx = len(sib_ids) - 1
        for idx, sid in enumerate(sib_ids):
            move_flags[sid] = (idx > 0, idx < last_idx)

    children_map: dict = {}
    for tr in tree_rows:
        children_map.setdefault(tr.item.parent_id, []).append(tr.item.id)

    def _descendant_info(node_id) -> tuple[int, int]:
        desc_count = 0
        max_rel_depth = 1
        for cid in children_map.get(node_id, []):
            c_desc, c_rel_depth = _descendant_info(cid)
            desc_count += 1 + c_desc
            if 1 + c_rel_depth > max_rel_depth:
                max_rel_depth = 1 + c_rel_depth
        return desc_count, max_rel_depth

    max_depth = get_document_item_max_depth()

    calc_error = None
    totals = None
    try:
        totals = calculate_document_totals(invoice)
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
    prev_heading = None
    prev_heading_depth = 0
    for tr in tree_rows:
        it = tr.item
        is_heading = it.item_type == DocumentItemType.HEADING
        is_detail = it.item_type == DocumentItemType.DETAIL
        is_discount = it.item_type == DocumentItemType.DISCOUNT
        is_note = it.item_type == DocumentItemType.NOTE

        if is_heading:
            amount_disp = format_currency_amount(tr.subtotal, invoice.currency)
            unit_price_disp = ""
        elif is_note:
            amount_disp = ""
            unit_price_disp = ""
        elif is_discount:
            amount_disp = format_currency_amount(it.amount, invoice.currency)
            unit_price_disp = ""
        else:
            line_amt = totals.line_amounts.get(it.id, it.amount) if totals else it.amount
            amount_disp = format_currency_amount(line_amt, invoice.currency)
            unit_price_disp = format_currency_amount(it.unit_price, invoice.currency)

        can_up, can_down = move_flags.get(it.id, (False, False))
        desc_cnt, subtree_max_rel_depth = _descendant_info(it.id)
        can_indent, indent_target_parent_id, indent_disabled_reason = _compute_indent_state(
            is_editable=can_edit_items,
            is_heading=is_heading,
            item=it,
            prev_heading=prev_heading,
            prev_heading_depth=prev_heading_depth,
            subtree_max_rel_depth=subtree_max_rel_depth,
            max_depth=max_depth,
        )
        can_outdent = bool(can_edit_items and it.parent_id is not None)
        can_add_child_heading = bool(can_edit_items and is_heading and tr.depth < max_depth - 1)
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
                "is_editable_row": can_edit_items,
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
                "can_move_up": can_edit_items and can_up,
                "can_move_down": can_edit_items and can_down,
                "can_add_child": can_edit_items and is_heading,
                "can_indent": can_indent,
                "indent_target_parent_id": indent_target_parent_id,
                "can_outdent": can_outdent,
                "attachment_count": 0,
                "subtree_attachment_count": 0,
                "descendant_count": desc_cnt,
                "has_children": desc_cnt > 0,
                "has_price_changed": can_edit_items and has_invoice_item_price_changed(it),
                "edit_url": reverse(
                    "quotations:invoice_item_edit",
                    kwargs={"pk": invoice.pk, "item_pk": it.pk},
                ),
                "change_type_url": reverse(
                    "quotations:invoice_item_change_type",
                    kwargs={"pk": invoice.pk, "item_pk": it.pk},
                ),
                "move_url": reverse(
                    "quotations:invoice_item_move",
                    kwargs={"pk": invoice.pk, "item_pk": it.pk},
                ),
                "delete_url": reverse(
                    "quotations:invoice_item_delete",
                    kwargs={"pk": invoice.pk, "item_pk": it.pk},
                ),
                "refresh_price_url": reverse(
                    "quotations:invoice_item_refresh_price",
                    kwargs={"pk": invoice.pk, "item_pk": it.pk},
                ),
            }
        )

    if totals is not None:
        subtotal_disp = format_currency_amount(totals.subtotal, invoice.currency)
        tax_disp = format_currency_amount(totals.tax_amount, invoice.currency)
        total_disp = format_currency_amount(totals.total, invoice.currency)
        tax_breakdown = [
            {
                "label": entry.get("label", ""),
                "taxable_display": format_currency_amount(
                    Decimal(entry["taxable_amount"]), invoice.currency
                ),
                "tax_display": format_currency_amount(
                    Decimal(entry["tax_amount"]), invoice.currency
                ),
            }
            for entry in totals.tax_breakdown
        ]
    else:
        subtotal_disp = tax_disp = total_disp = "—"
        tax_breakdown = []

    pick_item_search_url = (
        reverse("quotations:item_search") + "?" + urlencode({"invoice_id": str(invoice.pk)})
    )
    item_suggest_url = (
        reverse("quotations:item_search_suggest")
        + "?"
        + urlencode({"invoice_id": str(invoice.pk)})
        if can_view_item_list(request.user)
        else ""
    )

    return {
        "doc": invoice,
        "invoice": invoice,
        "is_invoice": True,
        "doc_type_label": "請求書",
        "doc_edit_url": reverse("quotations:invoice_edit", kwargs={"pk": invoice.pk}),
        "doc_detail_url": reverse("quotations:invoice_detail", kwargs={"pk": invoice.pk}),
        "doc_detail_label": "請求詳細へ戻る",
        "item_add_url": reverse("quotations:invoice_item_add", kwargs={"pk": invoice.pk}),
        "bulk_move_url": reverse("quotations:invoice_item_bulk_move", kwargs={"pk": invoice.pk}),
        "reorder_url": reverse("quotations:invoice_item_reorder", kwargs={"pk": invoice.pk}),
        "pick_item_search_url": pick_item_search_url,
        "item_suggest_url": item_suggest_url,
        "show_quotation_item_tools": False,
        "rows": rows,
        "can_edit_items": can_edit_items,
        "can_view_cost": False,
        "can_edit_deal_header": can_edit_invoice(request.user, invoice) and can_edit_items,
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
        "cost_info": None,
        "prev_margin_rate": "",
        "back": back,
        "active_menu": "quotations:invoice_list",
    }


def _invoice_row_matches_submitted(row: InvoiceItem, cd: dict) -> bool:
    """送信された値が DB の現在の請求項目と同一か判定する。"""
    if row.item_type != cd["item_type"]:
        return False
    parent_obj = cd.get("parent")
    new_parent_id = parent_obj.id if parent_obj is not None else None
    if row.parent_id != new_parent_id:
        return False
    if (row.name or "") != (cd.get("name") or "") or (row.note or "") != (
        cd.get("note") or ""
    ):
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
        )
    if row.item_type == DocumentItemType.DISCOUNT:
        tax_obj = cd.get("tax_category")
        new_tax_id = tax_obj.id if tax_obj is not None else None
        return row.amount == cd.get("amount") and row.tax_category_id == new_tax_id
    return True


def _save_invoice_item_edit(row: InvoiceItem, form: InvoiceItemForm, user) -> InvoiceItem:
    cd = form.cleaned_data
    item_type = cd["item_type"]

    if item_type in (DocumentItemType.HEADING, DocumentItemType.NOTE):
        return update_invoice_item(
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
            note=cd["note"],
        )

    if item_type == DocumentItemType.DISCOUNT:
        return update_invoice_item(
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
            note=cd["note"],
        )

    return update_invoice_item(
        row,
        user,
        parent=cd["parent"],
        item_type=item_type,
        name=cd["name"],
        quantity=cd["quantity"],
        unit=cd["unit"],
        unit_price=cd["unit_price"],
        tax_category=cd["tax_category"],
        note=cd["note"],
    )


class InvoiceItemsView(_InvoiceObjectMixin, View):
    """請求明細の直接編集画面（見積明細画面を流用・原価なし、§10.2 / §16.1 #13）。"""

    required_permission_func = staticmethod(can_edit_invoice)
    template_name = "quotations/quotations/quotation_items_edit.html"

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        back = BackNavigator(request)
        back.push_current(
            title=f"請求明細編集: {invoice.number}",
            keys=["page"],
        )
        context = _build_invoice_items_editor_context(request, invoice, back=back)
        return render(request, self.template_name, context)


class InvoiceItemAddView(_InvoiceObjectMixin, View):
    """請求明細行の 1 行追加（fetch JSON / POST 両対応、§16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        return redirect(_build_invoice_items_url(request, invoice))

    def post(self, request, pk):
        is_ajax = _is_ajax_request(request)
        try:
            invoice = self.get_invoice(pk)
        except PermissionDenied as exc:
            if is_ajax:
                return JsonResponse(
                    {"ok": False, "error": str(exc) or "この請求書を編集する権限がありません。"},
                    status=403,
                )
            raise

        data = _extract_post_data(request)
        if invoice.status != InvoiceStatus.DRAFT:
            err = "確定済みの請求書の明細は変更できません。"
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            return redirect(_build_invoice_items_url(request, invoice))

        add_after_id = (data.get("add_after_id") or "").strip()
        add_child_id = (data.get("add_child_id") or "").strip()

        after_item = (
            get_object_or_404(InvoiceItem, pk=add_after_id, invoice=invoice)
            if add_after_id
            else None
        )
        child_parent = (
            get_object_or_404(InvoiceItem, pk=add_child_id, invoice=invoice)
            if add_child_id
            else None
        )

        form = InvoiceItemForm(data, invoice=invoice)
        if form.is_valid():
            cd = form.cleaned_data
            target_parent = _resolve_add_target_parent(
                cd, child_parent=child_parent, after_item=after_item
            )
            try:
                with transaction.atomic():
                    new_row = add_invoice_item(
                        invoice,
                        request.user,
                        parent=target_parent,
                        item_type=cd["item_type"],
                        name=cd["name"],
                        quantity=cd.get("quantity"),
                        unit=cd.get("unit") or "",
                        unit_price=cd.get("unit_price"),
                        amount=cd.get("amount"),
                        tax_category=cd.get("tax_category"),
                        note=cd.get("note") or "",
                    )
                    if after_item is not None:
                        target_pid = target_parent.id if target_parent is not None else None
                        siblings = list(
                            InvoiceItem.objects.filter(
                                invoice=invoice, parent_id=target_pid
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
                        reorder_invoice_items(invoice, request.user, updates)

                if is_ajax:
                    summary_data = _serialize_invoice_summary_payload(invoice)
                    return JsonResponse(
                        {
                            "ok": True,
                            "message": "保存しました",
                            "row": _serialize_invoice_row_payload(
                                invoice,
                                new_row,
                                totals_line_amounts=summary_data["totals"].line_amounts,
                            ),
                            "heading_subtotals": summary_data["heading_subtotals"],
                            "totals": summary_data["totals_payload"],
                        }
                    )

                messages.success(request, f"明細行「{new_row.name}」を追加しました。")
                return redirect(
                    _build_invoice_items_url(request, invoice, anchor_item_id=new_row.pk)
                )
            except ValidationError as exc:
                apply_validation_error_to_form(form, exc)

        err_text = _format_form_errors_text(form)
        if is_ajax:
            return JsonResponse({"ok": False, "error": err_text}, status=400)
        messages.error(request, err_text)
        return redirect(_build_invoice_items_url(request, invoice))


class InvoiceItemEditView(_InvoiceObjectMixin, View):
    """請求明細行の 1 行単位自動保存・更新（fetch JSON / POST 両対応、§16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def get(self, request, pk, item_pk):
        invoice = self.get_invoice(pk)
        row = get_object_or_404(InvoiceItem, pk=item_pk, invoice=invoice)
        return redirect(_build_invoice_items_url(request, invoice, anchor_item_id=row.pk))

    def post(self, request, pk, item_pk):
        is_ajax = _is_ajax_request(request)
        try:
            invoice = self.get_invoice(pk)
        except PermissionDenied as exc:
            if is_ajax:
                return JsonResponse(
                    {"ok": False, "error": str(exc) or "この請求書を編集する権限がありません。"},
                    status=403,
                )
            raise

        row = get_object_or_404(InvoiceItem, pk=item_pk, invoice=invoice)
        data = _extract_post_data(request)
        if "parent" not in data and row.parent_id is not None:
            data = data.copy() if hasattr(data, "copy") else dict(data)
            data["parent"] = str(row.parent_id)

        form = InvoiceItemForm(data, invoice=invoice, instance=row)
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
            elif _invoice_row_matches_submitted(row, form.cleaned_data):
                if invoice.status != InvoiceStatus.DRAFT:
                    err = "確定済みの請求書の明細は変更できません。"
                    if is_ajax:
                        return JsonResponse({"ok": False, "error": err}, status=400)
                    messages.error(request, err)
                    return redirect(
                        _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
                    )
                if is_ajax:
                    return JsonResponse({"ok": True, "unchanged": True})
                return redirect(
                    _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
                )
            else:
                parent_changed = (
                    (
                        form.cleaned_data.get("parent").id
                        if form.cleaned_data.get("parent")
                        else None
                    )
                    != row.parent_id
                )
                try:
                    updated = _save_invoice_item_edit(row, form, request.user)
                    if is_ajax:
                        summary_data = _serialize_invoice_summary_payload(invoice)
                        return JsonResponse(
                            {
                                "ok": True,
                                "message": "保存しました",
                                "reload": parent_changed,
                                "row": _serialize_invoice_row_payload(
                                    invoice,
                                    updated,
                                    totals_line_amounts=summary_data["totals"].line_amounts,
                                ),
                                "heading_subtotals": summary_data["heading_subtotals"],
                                "totals": summary_data["totals_payload"],
                            }
                        )

                    messages.success(
                        request, f"明細行「{updated.name}」を更新しました。"
                    )
                    return redirect(
                        _build_invoice_items_url(
                            request, invoice, anchor_item_id=updated.pk
                        )
                    )
                except ValidationError as exc:
                    apply_validation_error_to_form(form, exc)

        err_text = _format_form_errors_text(form)
        if is_ajax:
            return JsonResponse({"ok": False, "error": err_text}, status=400)
        messages.error(request, err_text)
        return redirect(_build_invoice_items_url(request, invoice, anchor_item_id=row.pk))


class InvoiceItemChangeTypeView(_InvoiceObjectMixin, View):
    """請求明細行の行種別変更（§16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk, item_pk):
        invoice = self.get_invoice(pk)
        row = get_object_or_404(InvoiceItem, pk=item_pk, invoice=invoice)
        if invoice.status != InvoiceStatus.DRAFT:
            messages.error(request, "確定済みの請求書の明細は変更できません。")
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
            )

        form = InvoiceItemForm(request.POST, invoice=invoice, instance=row)
        if form.is_valid():
            new_type = form.cleaned_data["item_type"]
            if (
                row.item_type == DocumentItemType.HEADING
                and new_type != DocumentItemType.HEADING
                and row.children.exists()
            ):
                messages.error(
                    request,
                    "子項目を持つ見出し行の行種別は変更できません。先に子項目を移動または削除してください。",
                )
            else:
                try:
                    updated = _save_invoice_item_edit(row, form, request.user)
                    messages.success(
                        request,
                        f"明細行「{updated.name}」の行種別を変更しました。",
                    )
                    return redirect(
                        _build_invoice_items_url(
                            request, invoice, anchor_item_id=updated.pk
                        )
                    )
                except ValidationError as exc:
                    apply_validation_error_to_form(form, exc)
                    messages.error(request, _format_form_errors_text(form))
        else:
            messages.error(request, _format_form_errors_text(form))

        return redirect(_build_invoice_items_url(request, invoice, anchor_item_id=row.pk))


class InvoiceItemMoveView(_InvoiceObjectMixin, View):
    """同じ親項目の中での上下移動（§16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk, item_pk):
        invoice = self.get_invoice(pk)
        row = get_object_or_404(InvoiceItem, pk=item_pk, invoice=invoice)
        direction = (request.POST.get("direction") or "").strip()

        siblings = list(
            InvoiceItem.objects.filter(
                invoice=invoice, parent_id=row.parent_id
            ).order_by("sort_order", "id")
        )
        idx = next((i for i, s in enumerate(siblings) if s.pk == row.pk), None)
        if idx is None or direction not in ("up", "down"):
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
            )

        swap_idx = idx - 1 if direction == "up" else idx + 1
        if swap_idx < 0 or swap_idx >= len(siblings):
            if invoice.status != InvoiceStatus.DRAFT:
                messages.error(request, "確定済みの請求書の明細は変更できません。")
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
            )

        siblings[idx], siblings[swap_idx] = siblings[swap_idx], siblings[idx]
        updates = [
            {"id": sib.pk, "parent_id": sib.parent_id, "sort_order": order_no}
            for order_no, sib in enumerate(siblings, start=1)
        ]
        try:
            reorder_invoice_items(invoice, request.user, updates)
            messages.success(request, f"明細行「{row.name}」の並び順を変更しました。")
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_invoice_items_url(request, invoice, anchor_item_id=row.pk))


class InvoiceItemDeleteView(_InvoiceObjectMixin, View):
    """請求明細行の削除（§16.1 #5-2）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk, item_pk):
        invoice = self.get_invoice(pk)
        row = get_object_or_404(InvoiceItem, pk=item_pk, invoice=invoice)
        row_name = row.name
        try:
            deleted_count = delete_invoice_item(row, request.user)
            if deleted_count > 1:
                messages.success(
                    request,
                    f"明細行「{row_name}」と配下を含む {deleted_count} 行を削除しました。",
                )
            else:
                messages.success(request, f"明細行「{row_name}」を削除しました。")
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_invoice_items_url(request, invoice))


class InvoiceItemPickCatalogView(_InvoiceObjectMixin, View):
    """品目検索画面から 1 件を選んで請求明細に追加する（§7.6 / §16.1 #5-2 pick-item/）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        item_id = (request.POST.get("catalog_item_id") or "").strip()
        parent_id = (request.POST.get("parent_id") or "").strip()

        catalog_item = get_object_or_404(Item, pk=item_id)
        if parent_id:
            parent_obj = get_object_or_404(
                InvoiceItem, pk=parent_id, invoice=invoice
            )
        else:
            tree_rows = build_invoice_item_tree_rows(invoice)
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
            new_row = add_invoice_item_from_catalog(
                invoice,
                request.user,
                catalog_item,
                parent=parent_obj,
            )
            messages.success(
                request,
                f"品目から「{new_row.name}」を請求明細に追加しました。",
            )
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=new_row.pk)
            )
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
            return redirect(_build_invoice_items_url(request, invoice))


class InvoiceItemRefreshPriceView(_InvoiceObjectMixin, View):
    """請求明細行の品目単価更新確認画面および実行（§7.7 / §16.1 #5-3 / 原価なし）。"""

    required_permission_func = staticmethod(can_edit_invoice)
    template_name = "quotations/quotations/quotation_item_refresh_price.html"

    def get(self, request, pk, item_pk):
        invoice = self.get_invoice(pk)
        row = get_object_or_404(
            InvoiceItem.objects.select_related("item"), pk=item_pk, invoice=invoice
        )
        if invoice.status != InvoiceStatus.DRAFT:
            messages.error(request, "確定済みの請求書の単価は更新できません。")
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
            )
        if row.item_id is None:
            messages.error(request, "品目と紐づいていない行の単価は更新できません。")
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
            )
        if row.item.currency != invoice.currency:
            messages.error(
                request, "品目の通貨が請求書の通貨と異なるため単価を更新できません。"
            )
            return redirect(
                _build_invoice_items_url(request, invoice, anchor_item_id=row.pk)
            )

        catalog = row.item
        return render(
            request,
            self.template_name,
            {
                "doc": invoice,
                "quotation": invoice,
                "is_invoice": True,
                "item": row,
                "catalog": catalog,
                "can_view_cost": False,
                "current_unit_price_display": format_currency_amount(
                    row.unit_price, invoice.currency
                ),
                "new_unit_price_display": (
                    format_currency_amount(catalog.standard_unit_price, invoice.currency)
                    if catalog.standard_unit_price is not None
                    else "変更なし（品目側が空）"
                ),
                "current_cost_price_display": "",
                "new_cost_price_display": "",
                "cancel_url": _build_invoice_items_url(
                    request, invoice, anchor_item_id=row.pk
                ),
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def post(self, request, pk, item_pk):
        invoice = self.get_invoice(pk)
        row = get_object_or_404(InvoiceItem, pk=item_pk, invoice=invoice)
        try:
            updated = refresh_invoice_item_price(row, request.user)
            messages.success(
                request,
                f"明細行「{updated.name}」の単価を品目の最新価格に更新しました。",
            )
        except ValidationError as exc:
            messages.error(request, " / ".join(exc.messages))
        return redirect(_build_invoice_items_url(request, invoice, anchor_item_id=row.pk))


class InvoiceItemBulkMoveView(_InvoiceObjectMixin, View):
    """請求明細で複数行を選択し、指定見出し（または最上位）の配下末尾へまとめて移動する。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status != InvoiceStatus.DRAFT:
            return JsonResponse(
                {"ok": False, "error": "確定済みの請求書の明細は変更できません。"},
                status=400,
            )
        raw_ids, target_parent_id = _extract_bulk_move_payload(request)
        tree_rows = build_invoice_item_tree_rows(invoice)
        try:
            _bulk_move_document_items(
                invoice,
                doc_filter_kwargs={"invoice": invoice},
                item_model=InvoiceItem,
                tree_rows=tree_rows,
                reorder_fn=reorder_invoice_items,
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


class InvoiceItemReorderView(_InvoiceObjectMixin, View):
    """ドラッグ＆ドロップによる請求明細の並べ替え（同一階層・親変更両対応）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status != InvoiceStatus.DRAFT:
            return JsonResponse(
                {"ok": False, "error": "確定済みの請求書の明細は変更できません。"},
                status=400,
            )
        raw_parent_id, raw_ordered_ids = _extract_reorder_payload(request)
        tree_rows = build_invoice_item_tree_rows(invoice)
        try:
            _reorder_document_items(
                invoice,
                tree_rows=tree_rows,
                reorder_fn=reorder_invoice_items,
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
