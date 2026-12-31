"""帳票（見積書・請求書）のアクセス権選び直し・連動戻し・作成時確認画面（ACL設計方針 v1.29 §4.12.4）。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from deals.permissions import can_edit_deal
from quotations.forms import DocumentAccessRightForm
from quotations.models import Invoice, InvoiceStatus, Quotation, QuotationList, QuotationStatus
from quotations.permissions import (
    can_edit_invoice,
    can_edit_quotation,
    can_finalize_invoice,
    can_finalize_quotation,
    can_view_invoice,
    can_view_quotation,
    validate_operator_editable_quotation_list,
)
from quotations.services.access_right import (
    DocumentAccessDiff,
    change_invoice_access_right,
    change_quotation_access_right,
    compute_document_access_diff,
)

ACCESS_DIFF_PER_PAGE = 30


def paginate_document_access_diff(
    request, diff: DocumentAccessDiff, *, per_page: int = ACCESS_DIFF_PER_PAGE
) -> dict:
    """確認画面の閲覧差分一覧（失う人・得る人）をページ分割してコンテキスト辞書を返す。"""
    lost_paginator = Paginator(diff.lost_viewers, per_page)
    gained_paginator = Paginator(diff.gained_viewers, per_page)
    lost_page = lost_paginator.get_page(request.GET.get("page_lost"))
    gained_page = gained_paginator.get_page(request.GET.get("page_gained"))
    return {
        "diff": diff,
        "lost_page": lost_page,
        "gained_page": gained_page,
        "lost_count": len(diff.lost_viewers),
        "gained_count": len(diff.gained_viewers),
    }


def _redirect_with_back(request, url_name: str, *, pk) -> object:
    back = BackNavigator(request)
    url = reverse(url_name, kwargs={"pk": pk})
    return redirect(back.append_url(url) if back.back_exist else url)


class _BaseDocumentAccessRightView(LoginRequiredMixin, View):
    """見積書・請求書共通のアクセス権変更（選択 → 確認画面 → 実行）ビュー（§4.12.4）。"""

    doc_kind: str = ""  # "quotation" or "invoice"
    select_template = "quotations/access_right_select.html"
    confirm_template = "quotations/access_right_confirm.html"

    def _spec(self) -> dict:
        if self.doc_kind == "quotation":
            return {
                "model": Quotation,
                "doc_label": "見積書",
                "can_view": can_view_quotation,
                "can_edit": can_edit_quotation,
                "can_finalize": can_finalize_quotation,
                "change_service": change_quotation_access_right,
                "detail_url_name": "quotations:quotation_detail",
                "self_url_name": "quotations:quotation_access_right",
                "active_menu": "quotations:quotation_list",
                "allowed_statuses": (
                    QuotationStatus.DRAFT,
                    QuotationStatus.FINALIZED,
                    QuotationStatus.SUBMITTED,
                    QuotationStatus.WON,
                ),
                "status_error": "この状態の見積書はアクセス権を変更できません。",
            }
        return {
            "model": Invoice,
            "doc_label": "請求書",
            "can_view": can_view_invoice,
            "can_edit": can_edit_invoice,
            "can_finalize": can_finalize_invoice,
            "change_service": change_invoice_access_right,
            "detail_url_name": "quotations:invoice_detail",
            "self_url_name": "quotations:invoice_access_right",
            "active_menu": "quotations:invoice_list",
            "allowed_statuses": (
                InvoiceStatus.DRAFT,
                InvoiceStatus.FINALIZED,
                InvoiceStatus.ISSUED,
                InvoiceStatus.PAID,
            ),
            "status_error": "取消状態の請求書はアクセス権を変更できません。",
        }

    def _get_doc_or_403(self, request, pk, spec):
        doc = get_object_or_404(
            spec["model"].objects.select_related(
                "deal", "deal__deal_list", "quotation_list", "company", "person"
            ),
            pk=pk,
        )
        user = request.user
        if not spec["can_view"](user, doc):
            raise PermissionDenied
        if not getattr(user, "is_superuser", False):
            if doc.deal_id is not None and not can_edit_deal(user, doc.deal):
                raise PermissionDenied("関連する案件を編集する権限がありません。")
            is_draft = doc.status == QuotationStatus.DRAFT
            has_perm = (
                spec["can_edit"](user, doc)
                if is_draft
                else spec["can_finalize"](user, doc)
            )
            if not has_perm:
                raise PermissionDenied("この帳票のアクセス権を変更する権限がありません。")
        return doc

    def _doc_number(self, doc) -> str:
        return (
            doc.display_number
            if hasattr(doc, "display_number")
            else doc.number
        )

    def _resolve_target(self, request, doc, target_raw: str):
        if target_raw == "relink":
            if doc.deal_id is None or doc.quotation_list_id is None:
                raise ValidationError("「案件に連動」に変更できる状態ではありません。")
            return None

        target_ql = QuotationList.objects.filter(pk=target_raw).first()
        if target_ql is None:
            raise ValidationError("指定された見積リストが見つかりません。")
        if doc.quotation_list_id == target_ql.pk:
            raise ValidationError("現在と同じ見積リストは選択できません。")
        return validate_operator_editable_quotation_list(
            request.user,
            target_ql,
            owner_id=doc.owner_id,
            required=True,
        )

    def _render_select(self, request, doc, form, spec, *, error_message: str = ""):
        back = BackNavigator(request)
        detail_url = reverse(spec["detail_url_name"], kwargs={"pk": doc.pk})
        fallback_back_url = back.append_url(detail_url) if back.back_exist else detail_url
        return render(
            request,
            self.select_template,
            {
                "doc": doc,
                "doc_label": spec["doc_label"],
                "doc_number": self._doc_number(doc),
                "form": form,
                "error_message": error_message,
                "current_access_label": doc.access_right_display,
                "fallback_back_url": fallback_back_url,
                "back": back,
                "active_menu": spec["active_menu"],
            },
        )

    def _render_confirm(
        self,
        request,
        doc,
        target_ql,
        target_raw: str,
        spec,
        *,
        error_message: str = "",
        from_select: bool = False,
    ):
        back = BackNavigator(request)
        self_base = reverse(spec["self_url_name"], kwargs={"pk": doc.pk})
        detail_url = reverse(spec["detail_url_name"], kwargs={"pk": doc.pk})
        if from_select:
            select_back = f"{self_base}?{urlencode({'target': target_raw})}"
            cancel_url = back.append_url(select_back) if back.back_exist else select_back
        elif back.back_exist:
            cancel_url = back.back_url
        else:
            cancel_url = detail_url

        diff = compute_document_access_diff(
            deal=doc.deal,
            current_quotation_list=doc.quotation_list,
            target_quotation_list=target_ql,
            created_by_id=doc.created_by_id,
        )
        ctx = {
            "mode": "change",
            "doc": doc,
            "doc_label": spec["doc_label"],
            "doc_number": self._doc_number(doc),
            "target_ql": target_ql,
            "target_raw": target_raw,
            "deal": doc.deal,
            "is_detach_or_create": bool(
                doc.deal_id is not None and target_ql is not None and doc.quotation_list_id is None
            ),
            "is_relink": bool(doc.deal_id is not None and target_ql is None),
            "error_message": error_message,
            "form_action_url": self_base,
            "submit_label": "アクセス権を変更する",
            "cancel_url": cancel_url,
            "cancel_label": "戻る",
            "back": back,
            "active_menu": spec["active_menu"],
            **paginate_document_access_diff(request, diff),
        }
        return render(request, self.confirm_template, ctx)

    def get(self, request, pk):
        spec = self._spec()
        doc = self._get_doc_or_403(request, pk, spec)
        if doc.is_archived:
            messages.error(request, "アーカイブ済みの帳票はアクセス権を変更できません。")
            return _redirect_with_back(request, spec["detail_url_name"], pk=doc.pk)
        if doc.status not in spec["allowed_statuses"]:
            messages.error(request, spec["status_error"])
            return _redirect_with_back(request, spec["detail_url_name"], pk=doc.pk)

        target_raw = (request.GET.get("target") or "").strip()
        if request.GET.get("confirm") == "1" and target_raw:
            try:
                target_ql = self._resolve_target(request, doc, target_raw)
            except ValidationError as exc:
                msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                form = DocumentAccessRightForm(user=request.user, document=doc)
                return self._render_select(request, doc, form, spec, error_message=msg)
            except PermissionDenied as exc:
                form = DocumentAccessRightForm(user=request.user, document=doc)
                return self._render_select(
                    request, doc, form, spec, error_message=str(exc)
                )
            return self._render_confirm(
                request,
                doc,
                target_ql,
                target_raw,
                spec,
                from_select=(request.GET.get("from") == "select"),
            )

        initial = {}
        if target_raw and target_raw != "relink":
            initial["quotation_list"] = target_raw
        form = DocumentAccessRightForm(
            user=request.user, document=doc, initial=initial
        )
        return self._render_select(request, doc, form, spec)

    def post(self, request, pk):
        spec = self._spec()
        doc = self._get_doc_or_403(request, pk, spec)
        back = BackNavigator(request)
        step = (request.POST.get("step") or "select").strip()

        if step == "execute":
            target_raw = (request.POST.get("target") or "").strip()
            target_ql = None
            if target_raw != "relink":
                target_ql = QuotationList.objects.filter(pk=target_raw).first()
                if target_ql is None:
                    form = DocumentAccessRightForm(user=request.user, document=doc)
                    return self._render_select(
                        request,
                        doc,
                        form,
                        spec,
                        error_message="指定された見積リストが見つかりません。",
                    )
            try:
                updated = spec["change_service"](
                    doc,
                    request.user,
                    target_quotation_list=target_ql,
                )
                messages.success(
                    request,
                    f"{spec['doc_label']}「{self._doc_number(updated)}」のアクセス権を「{updated.access_right_display}」に変更しました。",
                )
                return _redirect_with_back(
                    request, spec["detail_url_name"], pk=updated.pk
                )
            except ValidationError as exc:
                msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                return self._render_confirm(
                    request, doc, target_ql, target_raw, spec, error_message=msg
                )
            except PermissionDenied as exc:
                return self._render_confirm(
                    request,
                    doc,
                    target_ql,
                    target_raw,
                    spec,
                    error_message=str(exc) or "この操作を行う権限がありません。",
                )

        if doc.is_archived:
            form = DocumentAccessRightForm(user=request.user, document=doc)
            return self._render_select(
                request,
                doc,
                form,
                spec,
                error_message="アーカイブ済みの帳票はアクセス権を変更できません。",
            )
        if doc.status not in spec["allowed_statuses"]:
            form = DocumentAccessRightForm(user=request.user, document=doc)
            return self._render_select(
                request, doc, form, spec, error_message=spec["status_error"]
            )

        form = DocumentAccessRightForm(
            request.POST, user=request.user, document=doc
        )
        if form.is_valid():
            target_ql = form.cleaned_data.get("quotation_list")
            target_raw = str(target_ql.pk) if target_ql is not None else "relink"
            confirm_url = (
                reverse(spec["self_url_name"], kwargs={"pk": doc.pk})
                + "?"
                + urlencode(
                    {
                        "confirm": "1",
                        "target": target_raw,
                        "from": "select",
                    }
                )
            )
            return redirect(
                back.append_url(confirm_url) if back.back_exist else confirm_url
            )

        return self._render_select(request, doc, form, spec)


class QuotationAccessRightView(_BaseDocumentAccessRightView):
    """見積書のアクセス権変更画面（§4.12.4）。"""

    doc_kind = "quotation"


class InvoiceAccessRightView(_BaseDocumentAccessRightView):
    """請求書のアクセス権変更画面（§4.12.4）。"""

    doc_kind = "invoice"
