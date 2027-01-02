"""請求書の画面ビュー（一覧・2ステップ作成ウィザード・詳細・ヘッダ編集・状態操作・案件操作、仕様書 §10 / §16.1）。"""

from decimal import Decimal
import logging
from urllib.parse import quote, urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.decorators import method_decorator
from django.views import View
from django.views.generic import ListView

from back_navigator.back_navigator import BackNavigator
from companies.models import Company
from deals.models import Deal, Stage
from deals.permissions import can_view_deal, visible_deals_for
from permissions.list_pref_services import (
    build_sidebar_list_filter,
    get_list_pref_map,
    hidden_list_ids,
)
from persons.models import Person
from quotations.currencies import format_currency_amount
from quotations.forms import (
    InvoiceCancelForm,
    InvoiceHeaderForm,
    InvoiceLinkDealForm,
    InvoiceMarkPaidForm,
    InvoiceReassignDealForm,
    InvoiceReissueForm,
    InvoiceSendMailForm,
    InvoiceWizardContentForm,
)
from quotations.forms.quotations import get_selectable_deals_queryset
from quotations.models import (
    BankAccount,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationStatus,
)
from quotations.permissions import (
    can_change_invoice_access_right,
    can_create_invoice_from_quotation,
    can_edit_invoice,
    can_finalize_invoice,
    can_view_invoice,
    editable_document_ids_for,
    visible_invoices_for,
    visible_quotations_for,
)
from quotations.services import (
    INVOICE_COPY_MODE_ALL,
    INVOICE_COPY_MODE_SUMMARIZE_HEADINGS,
    build_deal_invoice_comparison,
    build_document_attachment_rows,
    build_invoice_email_defaults,
    build_invoice_item_tree_rows,
    build_invoice_pdf_filename,
    calculate_document_totals,
    cancel_invoice,
    cancel_invoice_payment,
    set_invoice_archived,
    compute_document_access_diff,
    create_invoice,
    create_invoice_from_quotation,
    finalize_invoice,
    format_action_log_row,
    get_document_history_queryset,
    get_document_history_rows,
    get_invoice_finalize_blocker,
    generate_invoice_pdf_bytes,
    get_canonical_invoice_pdf_attachment,
    link_invoice_to_deal,
    mark_invoice_issued,
    mark_invoice_paid,
    reassign_invoice_deal,
    reissue_invoice,
    send_invoice_email,
    unfinalize_invoice,
    update_invoice_header,
)
from quotations.views.access_right_views import paginate_document_access_diff
from quotations.views.quotation_views import _apply_validation_error_to_form

logger = logging.getLogger(__name__)
INVOICE_WIZARD_SESSION_KEY = "invoice_create_wizard"


def _new_invoice_wizard_state() -> dict:
    """請求書作成ウィザードの初期セッション辞書を返す。"""
    return {
        "mode": "quotation",
        "quotation_id": "",
        "copy_mode": INVOICE_COPY_MODE_ALL,
        "quotation_list": "",
        "company_id": "",
        "person_id": "",
        "deal_id": "",
        "locked_from_deal": False,
        "locked_from_quotation": False,
        "content_saved": False,
        "title": "",
        "issued_on": "",
        "transaction_on": "",
        "due_on": "",
        "bank_accounts": [],
        "currency": "",
        "note": "",
        "memo": "",
    }


def _reset_invoice_wizard_deal_selection(state: dict) -> None:
    state["deal_id"] = ""
    state["locked_from_deal"] = False


def _resolve_invoice_wizard_entities(state: dict, user):
    """ウィザード状態辞書から有効な見積書・会社・パーソン・案件を解決する。"""
    mode = state.get("mode") or "quotation"
    quotation = None
    q_id = (state.get("quotation_id") or "").strip()
    if q_id:
        quotation = (
            visible_quotations_for(user)
            .filter(pk=q_id, status=QuotationStatus.WON)
            .select_related(
                "deal__company",
                "quotation_list",
                "company",
                "person__primary_contact",
            )
            .first()
        )

    company = None
    company_id = (state.get("company_id") or "").strip()
    if company_id:
        company = Company.objects.filter(
            pk=company_id, status=Company.Status.ACTIVE
        ).first()

    person = None
    person_id = (state.get("person_id") or "").strip()
    if person_id:
        person = (
            Person.objects.visible_for(user)
            .filter(pk=person_id, status=Person.Status.ACTIVE)
            .select_related("primary_contact__company")
            .first()
        )

    deal = None
    deal_id = (state.get("deal_id") or "").strip()
    if deal_id:
        deal = (
            get_selectable_deals_queryset(user, require_edit=True)
            .filter(pk=deal_id)
            .select_related("company")
            .first()
        )

    return mode, quotation, company, person, deal


class _InvoiceObjectMixin(LoginRequiredMixin):
    """対象請求書を取得し、所定の権限関数でアクセス制御を行う共通基盤。"""

    required_permission_func = staticmethod(can_view_invoice)

    def get_invoice(self, pk) -> Invoice:
        invoice = get_object_or_404(
            Invoice.objects.select_related(
                "deal",
                "deal__owner",
                "quotation_list",
                "corrected_from",
                "company",
                "person__primary_contact",
                "created_by",
                "updated_by",
                "finalized_by",
            ),
            pk=pk,
        )
        if not self.required_permission_func(self.request.user, invoice):
            raise PermissionDenied
        return invoice


class _InvoiceWizardPermissionMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.has_perm("quotations.add_invoice")



def _redirect_to_invoice_detail(request, pk):
    url = reverse("quotations:invoice_detail", kwargs={"pk": pk})
    return redirect(BackNavigator(request).append_url(url))


class InvoiceListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    """請求書一覧画面（§10 / §16.1 #13）。"""

    model = Invoice
    template_name = "quotations/invoices/invoice_list.html"
    context_object_name = "invoices"
    paginate_by = 30

    def test_func(self):
        return self.request.user.has_perm("quotations.view_invoice")

    def get_queryset(self):
        qs = visible_invoices_for(self.request.user).select_related(
            "deal",
            "deal__deal_list",
            "deal__owner",
            "quotation_list",
            "company",
            "person__primary_contact",
            "created_by",
        )

        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(number__icontains=q)
                | Q(title__icontains=q)
                | Q(company__organization__icontains=q)
                | Q(deal__name__icontains=q)
                | Q(recipient_name__icontains=q)
                | Q(person__primary_contact__last_name__icontains=q)
                | Q(person__primary_contact__first_name__icontains=q)
            ).distinct()

        raw_statuses = self.request.GET.getlist("status")
        selected_statuses = [s for s in raw_statuses if s in InvoiceStatus.values]
        if selected_statuses:
            qs = qs.filter(status__in=selected_statuses)

        include_archived = self.request.GET.get("include_archived") == "1"
        if not include_archived:
            qs = qs.filter(is_archived=False)

        deal_filter = (self.request.GET.get("deal_filter") or "").strip()
        if deal_filter == "none":
            qs = qs.filter(deal__isnull=True)
        elif deal_filter == "assigned":
            qs = qs.filter(deal__isnull=False)

        date_from_raw = (self.request.GET.get("date_from") or "").strip()
        if date_from_raw:
            d_from = parse_date(date_from_raw)
            if d_from is not None:
                qs = qs.filter(issued_on__gte=d_from)

        date_to_raw = (self.request.GET.get("date_to") or "").strip()
        if date_to_raw:
            d_to = parse_date(date_to_raw)
            if d_to is not None:
                qs = qs.filter(issued_on__lte=d_to)

        if self.request.GET.get("include_hidden") != "1":
            hidden_ql_ids = hidden_list_ids(self.request.user, "quotation_list")
            hidden_dl_ids = hidden_list_ids(self.request.user, "deal_list")
            hidden_q = Q()
            if hidden_ql_ids:
                hidden_q |= Q(quotation_list_id__in=hidden_ql_ids)
            if hidden_dl_ids:
                hidden_q |= Q(
                    quotation_list__isnull=True,
                    deal__deal_list_id__in=hidden_dl_ids,
                )
            if hidden_q:
                qs = qs.exclude(hidden_q)

        sort_key = (self.request.GET.get("sort") or "-issued_on").strip()
        sort_map = {
            "-issued_on": ["-issued_on", "-created_at"],
            "issued_on": ["issued_on", "created_at"],
            "due_on": ["due_on", "-issued_on"],
            "-due_on": ["-due_on", "-issued_on"],
            "-total": ["-total", "-issued_on"],
            "total": ["total", "-issued_on"],
            "-updated_at": ["-updated_at"],
            "-number": ["-number"],
            "number": ["number"],
        }
        return qs.order_by(*sort_map.get(sort_key, ["-issued_on", "-created_at"]))

    def get_context_data(self, **kwargs):
        from django.db.models import prefetch_related_objects
        from quotations.services.calculation import get_document_list_total

        context = super().get_context_data(**kwargs)
        page_invoices = list(context["invoices"])
        prefetch_related_objects(page_invoices, "items__tax_category")
        editable_ids = editable_document_ids_for(
            self.request.user, page_invoices, "quotations.change_invoice"
        )
        for inv in page_invoices:
            inv.list_total_info = get_document_list_total(inv)
            inv.can_edit_row = (
                not inv.is_archived
                and inv.status == InvoiceStatus.DRAFT
                and inv.pk in editable_ids
            )
        context["invoices"] = page_invoices

        back = BackNavigator(self.request)
        back.push_current(
            title="請求書一覧",
            keys=[
                "q",
                "status",
                "include_archived",
                "filter_submitted",
                "deal_filter",
                "date_from",
                "date_to",
                "include_hidden",
                "sort",
                "page",
            ],
        )
        context["back"] = back
        context["active_menu"] = "quotations:invoice_list"
        context["can_create"] = self.request.user.has_perm("quotations.add_invoice")
        context["status_choices"] = list(InvoiceStatus.choices)
        filter_submitted = self.request.GET.get("filter_submitted") == "1"
        raw_statuses = self.request.GET.getlist("status")
        selected_statuses = [s for s in raw_statuses if s in InvoiceStatus.values]
        if selected_statuses:
            checked_statuses = set(selected_statuses)
        elif filter_submitted:
            checked_statuses = set()
        else:
            checked_statuses = set(InvoiceStatus.values)
        context["checked_statuses"] = checked_statuses
        context["selected_status_count"] = len(checked_statuses)
        context["include_archived"] = self.request.GET.get("include_archived") == "1"
        context["include_hidden"] = self.request.GET.get("include_hidden") == "1"
        context["sidebar_list_filter"] = build_sidebar_list_filter(
            self.request.user, "quotation_list"
        )
        context["ql_pref_map"] = get_list_pref_map(
            self.request.user, "quotation_list"
        )
        context["dl_pref_map"] = get_list_pref_map(
            self.request.user, "deal_list"
        )
        context["current_q"] = self.request.GET.get("q", "")
        context["current_deal_filter"] = self.request.GET.get("deal_filter", "")
        context["current_date_from"] = self.request.GET.get("date_from", "")
        context["current_date_to"] = self.request.GET.get("date_to", "")
        context["current_sort"] = self.request.GET.get("sort", "-issued_on")
        context["visible_deal_ids"] = set(
            visible_deals_for(self.request.user).values_list("id", flat=True)
        )
        return context


class InvoiceCreateWizardStep1View(_InvoiceWizardPermissionMixin, View):
    """請求書作成ウィザード ステップ 1：作成元（受注見積 / 空）と宛先選択（§10.2 / §16.1 #13）。"""

    template_name = "quotations/invoices/invoice_wizard_step1.html"

    def _build_picker_urls(self, state: dict, back: BackNavigator | None = None):
        return_url = reverse("quotations:invoice_create") + "?keep=1"
        if back is not None:
            return_url = back.append_url(return_url)
        q_params = {
            "next": return_url,
            "param": "quotation_id",
            "status": QuotationStatus.WON,
            "for_invoice": "1",
        }
        if state.get("locked_from_deal") and state.get("deal_id"):
            q_params["deal_id"] = state["deal_id"]
        search_quotation_url = (
            reverse("quotations:search_quotations") + "?" + urlencode(q_params)
        )
        search_company_url = (
            reverse("quotations:search_companies")
            + "?"
            + urlencode({"next": return_url, "param": "company_id"})
        )
        person_params = {"next": return_url, "param": "person_id"}
        if (state.get("company_id") or "").strip():
            person_params["company_id"] = state["company_id"].strip()
        search_person_url = (
            reverse("quotations:search_persons") + "?" + urlencode(person_params)
        )
        search_deal_url = (
            reverse("quotations:search_deals")
            + "?"
            + urlencode({"next": return_url, "param": "deal_id", "require_edit": "1"})
        )
        return (
            search_quotation_url,
            search_company_url,
            search_person_url,
            search_deal_url,
        )

    def _get_candidate_quotations(self, user, *, deal=None, selected_quotation=None):
        qs = (
            visible_quotations_for(user)
            .filter(status=QuotationStatus.WON)
            .select_related("deal", "deal__deal_list", "quotation_list", "company", "person__primary_contact")
            .order_by("-issued_on", "-created_at")
        )
        if deal is not None:
            qs = qs.filter(deal=deal)
        items = [q for q in qs[:60] if can_create_invoice_from_quotation(user, q)][:30]
        if (
            selected_quotation is not None
            and can_create_invoice_from_quotation(user, selected_quotation)
            and all(q.pk != selected_quotation.pk for q in items)
        ):
            items.insert(0, selected_quotation)
        return items

    def _get_related_deals(self, user, company, person):
        base_qs = get_selectable_deals_queryset(user, require_edit=True)
        rel_q = Q()
        if company is not None:
            rel_q |= Q(company=company)
        if person is not None:
            rel_q |= Q(deal_persons__person=person) | Q(company__contacts__person=person)
        if not rel_q:
            return []
        return list(
            base_qs.filter(rel_q)
            .select_related("company", "owner")
            .distinct()[:30]
        )

    def _render_step1(self, request, state: dict, *, error_message: str = ""):
        mode, quotation, company, person, deal = _resolve_invoice_wizard_entities(
            state, request.user
        )
        back = BackNavigator(request)
        (
            search_quotation_url,
            search_company_url,
            search_person_url,
            search_deal_url,
        ) = self._build_picker_urls(state, back=back)

        related_deals = self._get_related_deals(request.user, company, person)
        comparison_deal = (
            quotation.deal
            if mode == "quotation" and quotation is not None and quotation.deal_id
            else deal
        )
        deal_comparison = (
            build_deal_invoice_comparison(comparison_deal, user=request.user)
            if comparison_deal is not None
            else []
        )

        return render(
            request,
            self.template_name,
            {
                "mode": mode,
                "quotation": quotation,
                "company": company,
                "person": person,
                "deal": deal,
                "related_deals": related_deals,
                "locked_from_deal": bool(state.get("locked_from_deal")),
                "comparison_deal": comparison_deal,
                "deal_comparison": deal_comparison,
                "search_quotation_url": search_quotation_url,
                "search_company_url": search_company_url,
                "search_person_url": search_person_url,
                "search_deal_url": search_deal_url,
                "error_message": error_message,
                "back": back,
                "active_menu": "quotations:invoice_list",
            },
        )

    def _redirect_step2(self, request):
        return redirect(
            BackNavigator(request).append_url(reverse("quotations:invoice_create_step2"))
        )

    def get(self, request):
        keep = request.GET.get("keep") == "1"
        quotation_param = (request.GET.get("quotation_id") or "").strip()
        deal_param = (request.GET.get("deal_id") or request.GET.get("deal") or "").strip()
        company_param = (request.GET.get("company_id") or "").strip()
        person_param = (request.GET.get("person_id") or "").strip()

        if not keep:
            state = _new_invoice_wizard_state()
            if quotation_param:
                q_obj = (
                    visible_quotations_for(request.user)
                    .filter(pk=quotation_param, status=QuotationStatus.WON)
                    .select_related("deal", "company", "person")
                    .first()
                )
                if q_obj is not None:
                    if q_obj.is_archived or (
                        q_obj.deal is not None and q_obj.deal.is_archived
                    ):
                        messages.error(
                            request,
                            "アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。",
                        )
                        return redirect(
                            BackNavigator(request).append_url(
                                reverse(
                                    "quotations:quotation_detail",
                                    kwargs={"pk": q_obj.pk},
                                )
                            )
                        )
                    if not can_create_invoice_from_quotation(request.user, q_obj):
                        err = "この見積書から請求書を作成する権限がありません。"
                        messages.error(request, err)
                        request.session[INVOICE_WIZARD_SESSION_KEY] = state
                        return self._render_step1(request, state, error_message=err)
                    state["mode"] = "quotation"
                    state["quotation_id"] = str(q_obj.pk)
                    state["locked_from_quotation"] = True
                    state["copy_mode"] = INVOICE_COPY_MODE_ALL
                    state["title"] = q_obj.title
                    if q_obj.deal_id is not None:
                        state["deal_id"] = str(q_obj.deal_id)
                    request.session[INVOICE_WIZARD_SESSION_KEY] = state
                    return self._redirect_step2(request)
                err = "請求書を作成できる受注済みの見積書が見つかりません。"
                messages.error(request, err)
                request.session[INVOICE_WIZARD_SESSION_KEY] = state
                return self._render_step1(request, state, error_message=err)
            elif deal_param:
                deal = (
                    get_selectable_deals_queryset(request.user, require_edit=True)
                    .filter(pk=deal_param)
                    .select_related("company")
                    .prefetch_related(Deal.primary_partner_prefetch())
                    .first()
                )
                if deal is not None:
                    state["deal_id"] = str(deal.pk)
                    state["locked_from_deal"] = True
                    if deal.company_id is not None:
                        surv_company = deal.company.get_surviving_company()
                        if surv_company.status == Company.Status.ACTIVE:
                            state["company_id"] = str(surv_company.pk)
                    partner = deal.primary_partner
                    if partner is not None:
                        surv_person = partner.get_surviving_person()
                        if surv_person.status == Person.Status.ACTIVE:
                            state["person_id"] = str(surv_person.pk)
                    won_list = [
                        q
                        for q in (
                            visible_quotations_for(request.user)
                            .filter(deal=deal, status=QuotationStatus.WON)
                            .select_related("deal", "deal__deal_list", "quotation_list")
                            .order_by("-issued_on", "-created_at")[:10]
                        )
                        if can_create_invoice_from_quotation(request.user, q)
                    ]
                    if len(won_list) == 1:
                        only_q = won_list[0]
                        state["mode"] = "quotation"
                        state["quotation_id"] = str(only_q.pk)
                        state["locked_from_quotation"] = True
                        state["copy_mode"] = INVOICE_COPY_MODE_ALL
                        state["title"] = only_q.title
                        request.session[INVOICE_WIZARD_SESSION_KEY] = state
                        return self._redirect_step2(request)
                    elif len(won_list) >= 2:
                        state["mode"] = "quotation"
                        state["quotation_id"] = ""
                    else:
                        state["mode"] = "empty"
        else:
            state = dict(
                request.session.get(INVOICE_WIZARD_SESSION_KEY)
                or _new_invoice_wizard_state()
            )
            if quotation_param:
                q_obj = (
                    visible_quotations_for(request.user)
                    .filter(pk=quotation_param, status=QuotationStatus.WON)
                    .first()
                )
                if q_obj is not None:
                    if q_obj.is_archived or (
                        q_obj.deal is not None and q_obj.deal.is_archived
                    ):
                        messages.error(
                            request,
                            "アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。",
                        )
                        return redirect(
                            BackNavigator(request).append_url(
                                reverse(
                                    "quotations:quotation_detail",
                                    kwargs={"pk": q_obj.pk},
                                )
                            )
                        )
                    if str(q_obj.pk) != (state.get("quotation_id") or "").strip():
                        state["content_saved"] = False
                        state["title"] = q_obj.title
                    state["mode"] = "quotation"
                    state["quotation_id"] = str(q_obj.pk)

            prev_company_id = (state.get("company_id") or "").strip()
            prev_person_id = (state.get("person_id") or "").strip()
            if company_param:
                comp = Company.objects.filter(
                    pk=company_param, status=Company.Status.ACTIVE
                ).first()
                if comp is not None:
                    new_company_id = str(comp.pk)
                    if new_company_id != prev_company_id and not state.get("locked_from_deal"):
                        _reset_invoice_wizard_deal_selection(state)
                    state["mode"] = "empty"
                    state["company_id"] = new_company_id

            if person_param:
                person_obj = (
                    Person.objects.visible_for(request.user)
                    .filter(pk=person_param, status=Person.Status.ACTIVE)
                    .select_related("primary_contact__company")
                    .first()
                )
                if person_obj is not None:
                    new_person_id = str(person_obj.pk)
                    if new_person_id != prev_person_id and not state.get("locked_from_deal"):
                        _reset_invoice_wizard_deal_selection(state)
                    state["mode"] = "empty"
                    state["person_id"] = new_person_id
                    pc = person_obj.primary_contact
                    if pc is not None and pc.company_id is not None:
                        surv_company = pc.company.get_surviving_company()
                        if surv_company.status == Company.Status.ACTIVE:
                            if (
                                str(surv_company.pk) != prev_company_id
                                and not state.get("locked_from_deal")
                            ):
                                _reset_invoice_wizard_deal_selection(state)
                            state["company_id"] = str(surv_company.pk)

            if deal_param:
                deal_obj = (
                    get_selectable_deals_queryset(request.user, require_edit=True)
                    .filter(pk=deal_param)
                    .first()
                )
                if deal_obj is not None:
                    state["mode"] = "empty"
                    state["deal_id"] = str(deal_obj.pk)

        request.session[INVOICE_WIZARD_SESSION_KEY] = state
        return self._render_step1(request, state)

    def post(self, request):
        state = dict(
            request.session.get(INVOICE_WIZARD_SESSION_KEY)
            or _new_invoice_wizard_state()
        )
        action = request.POST.get("wizard_action", "next")

        if "mode" in request.POST:
            mode_val = (request.POST.get("mode") or "").strip()
            if mode_val in ("quotation", "empty"):
                state["mode"] = mode_val
        if "quotation_choice" in request.POST:
            q_choice = (request.POST.get("quotation_choice") or "").strip()
            if q_choice != (state.get("quotation_id") or "").strip():
                state["content_saved"] = False
            state["quotation_id"] = q_choice
        if "copy_mode" in request.POST:
            cm_val = (request.POST.get("copy_mode") or "").strip()
            if cm_val in (
                INVOICE_COPY_MODE_ALL,
                INVOICE_COPY_MODE_SUMMARIZE_HEADINGS,
            ):
                state["copy_mode"] = cm_val
        if "deal_choice" in request.POST and not state.get("locked_from_deal"):
            d_choice = (request.POST.get("deal_choice") or "").strip()
            state["deal_id"] = "" if d_choice == "__none__" else d_choice

        back = BackNavigator(request)
        keep_url = back.append_url(reverse("quotations:invoice_create") + "?keep=1")
        if action == "clear_quotation":
            state["quotation_id"] = ""
            state["content_saved"] = False
            request.session[INVOICE_WIZARD_SESSION_KEY] = state
            return redirect(keep_url)
        if action == "clear_company":
            state["mode"] = "empty"
            state["company_id"] = ""
            if not state.get("locked_from_deal"):
                _reset_invoice_wizard_deal_selection(state)
            request.session[INVOICE_WIZARD_SESSION_KEY] = state
            return redirect(keep_url)
        if action == "clear_person":
            state["mode"] = "empty"
            state["person_id"] = ""
            if not state.get("locked_from_deal"):
                _reset_invoice_wizard_deal_selection(state)
            request.session[INVOICE_WIZARD_SESSION_KEY] = state
            return redirect(keep_url)
        if action == "clear_deal":
            state["mode"] = "empty"
            _reset_invoice_wizard_deal_selection(state)
            request.session[INVOICE_WIZARD_SESSION_KEY] = state
            return redirect(keep_url)

        mode, quotation, company, person, _deal = _resolve_invoice_wizard_entities(
            state, request.user
        )
        if mode == "quotation":
            if quotation is None:
                request.session[INVOICE_WIZARD_SESSION_KEY] = state
                return self._render_step1(
                    request,
                    state,
                    error_message="作成元の受注済み見積書を選択してください（または「空の請求書を作成」を選んでください）。",
                )
            if not can_create_invoice_from_quotation(request.user, quotation):
                request.session[INVOICE_WIZARD_SESSION_KEY] = state
                return self._render_step1(
                    request,
                    state,
                    error_message="この見積書から請求書を作成する権限がありません。",
                )
            if not state.get("content_saved") and not state.get("title"):
                state["title"] = quotation.title
        else:
            if company is None and person is None:
                request.session[INVOICE_WIZARD_SESSION_KEY] = state
                return self._render_step1(
                    request,
                    state,
                    error_message="宛先会社または請求先担当者のどちらかを選択してください。",
                )

        request.session[INVOICE_WIZARD_SESSION_KEY] = state
        return self._redirect_step2(request)


class InvoiceCreateWizardStep2View(_InvoiceWizardPermissionMixin, View):
    """請求書作成ウィザード ステップ 2：内容入力・案件比較・作成実行（§10.2 / §16.1 #13）。"""

    template_name = "quotations/invoices/invoice_wizard_step2.html"

    def _build_initial_from_state(self, state: dict, quotation: Quotation | None) -> dict:
        if not state.get("content_saved"):
            if quotation is not None:
                return {"title": quotation.title, "currency": quotation.currency}
            return {}
        initial = {
            "title": state.get("title", ""),
            "issued_on": parse_date(state.get("issued_on", "")) or state.get("issued_on", ""),
            "transaction_on": (
                parse_date(state.get("transaction_on", ""))
                or state.get("transaction_on", "")
            ),
            "due_on": parse_date(state.get("due_on", "")) or state.get("due_on", ""),
            "bank_accounts": state.get("bank_accounts", []),
            "currency": (
                quotation.currency
                if quotation is not None
                else (state.get("currency") or CompanyProfile.load().default_currency)
            ),
            "note": state.get("note", ""),
            "memo": state.get("memo", ""),
        }
        if "quotation_list" in state:
            initial["quotation_list"] = state.get("quotation_list") or None
        return initial

    def _state_to_post_data(self, state: dict) -> QueryDict:
        qd = QueryDict("", mutable=True)
        for key in (
            "quotation_list",
            "title",
            "issued_on",
            "transaction_on",
            "due_on",
            "currency",
            "note",
            "memo",
        ):
            val = state.get(key)
            if val is not None:
                qd[key] = str(val)
        qd.setlist("bank_accounts", [str(v) for v in state.get("bank_accounts", [])])
        return qd

    def _save_post_to_state(self, state: dict, post_data) -> dict:
        state["content_saved"] = True
        for key in (
            "quotation_list",
            "title",
            "issued_on",
            "transaction_on",
            "due_on",
            "currency",
            "note",
            "memo",
        ):
            if key in post_data:
                state[key] = post_data.get(key, "")
        state["bank_accounts"] = post_data.getlist("bank_accounts")
        cm_val = (post_data.get("copy_mode") or "").strip()
        if cm_val in (
            INVOICE_COPY_MODE_ALL,
            INVOICE_COPY_MODE_SUMMARIZE_HEADINGS,
        ):
            state["copy_mode"] = cm_val
        return state

    def _get_company_mismatch_warning(self, company, deal) -> str:
        if deal is None:
            return ""
        if company is not None and deal.company_id != company.id:
            deal_comp_name = (
                deal.company.organization if deal.company_id is not None else "未設定"
            )
            return (
                f"宛先の会社（{company.organization}）と案件の会社（{deal_comp_name}）が異なります。"
                "このまま作成する場合は内容をご確認ください。"
            )
        if company is None and deal.company_id is not None:
            return (
                f"宛先の会社は未設定ですが、選択中の案件には会社（{deal.company.organization}）が設定されています。"
                "このまま作成する場合は内容をご確認ください。"
            )
        return ""

    def _render_step2(self, request, state: dict, form: InvoiceWizardContentForm):
        mode, quotation, company, person, deal = _resolve_invoice_wizard_entities(
            state, request.user
        )
        if mode == "quotation" and quotation is not None:
            target_company = quotation.company
            target_person = quotation.person
            target_deal = quotation.deal
            mismatch_warning = ""
        else:
            target_company = company
            target_person = person
            target_deal = deal
            mismatch_warning = self._get_company_mismatch_warning(company, deal)

        deal_comparison = build_deal_invoice_comparison(target_deal, user=request.user)
        copy_mode = state.get("copy_mode") or INVOICE_COPY_MODE_ALL
        copy_mode_label = (
            "見出し単位でまとめる"
            if copy_mode == INVOICE_COPY_MODE_SUMMARIZE_HEADINGS
            else "明細をすべて引き継ぐ"
        )

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "mode": mode,
                "quotation": quotation,
                "copy_mode": copy_mode,
                "copy_mode_label": copy_mode_label,
                "locked_from_quotation": bool(state.get("locked_from_quotation")),
                "company": target_company,
                "person": target_person,
                "deal": target_deal,
                "deal_comparison": deal_comparison,
                "company_mismatch_warning": mismatch_warning,
                "can_view_deal": bool(
                    target_deal is not None and can_view_deal(request.user, target_deal)
                ),
                "has_active_bank_accounts": BankAccount.objects.filter(
                    is_active=True
                ).exists(),
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def get(self, request):
        state = dict(
            request.session.get(INVOICE_WIZARD_SESSION_KEY)
            or _new_invoice_wizard_state()
        )
        mode, quotation, company, person, deal = _resolve_invoice_wizard_entities(
            state, request.user
        )
        back = BackNavigator(request)
        if mode == "quotation" and quotation is None:
            messages.warning(
                request, "先にステップ 1 で作成元（受注見積書または宛先）を選択してください。"
            )
            return redirect(back.append_url(reverse("quotations:invoice_create")))
        if mode == "empty" and company is None and person is None:
            messages.warning(
                request, "先にステップ 1 で宛先（会社または請求先担当者）を選択してください。"
            )
            return redirect(back.append_url(reverse("quotations:invoice_create")))

        fixed_currency = (
            quotation.currency if mode == "quotation" and quotation is not None else None
        )
        target_deal = (
            quotation.deal if mode == "quotation" and quotation is not None else deal
        )
        initial_inherited_ql_id = (
            quotation.quotation_list_id
            if (mode == "quotation" and quotation is not None)
            else None
        )
        if (
            request.GET.get("confirm") == "1"
            and state.get("content_saved")
            and target_deal is not None
        ):
            confirm_form = InvoiceWizardContentForm(
                self._state_to_post_data(state),
                fixed_currency=fixed_currency,
                user=request.user,
                deal=target_deal,
                source_quotation=(quotation if mode == "quotation" else None),
            )
            if confirm_form.is_valid():
                selected_ql = confirm_form.cleaned_data.get("quotation_list")
                if (
                    selected_ql is not None
                    and selected_ql.pk != initial_inherited_ql_id
                ):
                    diff = compute_document_access_diff(
                        deal=target_deal,
                        current_quotation_list=None,
                        target_quotation_list=selected_ql,
                        created_by_id=request.user.pk,
                    )
                    step2_url = reverse("quotations:invoice_create_step2")
                    cancel_url = (
                        back.append_url(step2_url) if back.back_exist else step2_url
                    )
                    return render(
                        request,
                        "quotations/access_right_confirm.html",
                        {
                            "mode": "create",
                            "doc_label": "請求書",
                            "doc_title": confirm_form.cleaned_data["title"],
                            "deal": target_deal,
                            "form_action_url": step2_url,
                            "submit_label": "この内容で請求書を作成する",
                            "cancel_url": cancel_url,
                            "cancel_label": "戻る（入力へ）",
                            "back": back,
                            "active_menu": "quotations:invoice_list",
                            **paginate_document_access_diff(request, diff),
                        },
                    )

        form = InvoiceWizardContentForm(
            fixed_currency=fixed_currency,
            user=request.user,
            deal=target_deal,
            source_quotation=(quotation if mode == "quotation" else None),
            initial=self._build_initial_from_state(state, quotation),
        )
        return self._render_step2(request, state, form)

    def _create_from_cleaned_data(self, request, state, mode, quotation, company, person, deal, cd):
        if mode == "quotation":
            extra_kwargs = {}
            if "quotation_list" in cd:
                extra_kwargs["quotation_list"] = cd["quotation_list"]
            return create_invoice_from_quotation(
                quotation,
                request.user,
                copy_mode=state.get("copy_mode") or INVOICE_COPY_MODE_ALL,
                title=cd["title"],
                issued_on=cd["issued_on"],
                transaction_on=cd["transaction_on"],
                due_on=cd["due_on"],
                bank_accounts=cd["bank_accounts"],
                note=cd["note"],
                memo=cd["memo"],
                **extra_kwargs,
            )
        return create_invoice(
            request.user,
            title=cd["title"],
            company=company,
            person=person,
            deal=deal,
            quotation_list=cd.get("quotation_list"),
            issued_on=cd["issued_on"],
            transaction_on=cd["transaction_on"],
            due_on=cd["due_on"],
            bank_accounts=cd["bank_accounts"],
            currency=cd["currency"],
            note=cd["note"],
            memo=cd["memo"],
        )

    def post(self, request):
        state = dict(
            request.session.get(INVOICE_WIZARD_SESSION_KEY)
            or _new_invoice_wizard_state()
        )
        mode, quotation, company, person, deal = _resolve_invoice_wizard_entities(
            state, request.user
        )
        back = BackNavigator(request)
        if mode == "quotation" and quotation is None:
            return redirect(back.append_url(reverse("quotations:invoice_create")))
        if mode == "empty" and company is None and person is None:
            return redirect(back.append_url(reverse("quotations:invoice_create")))

        fixed_currency = (
            quotation.currency if mode == "quotation" and quotation is not None else None
        )
        target_deal = (
            quotation.deal if mode == "quotation" and quotation is not None else deal
        )
        initial_inherited_ql_id = (
            quotation.quotation_list_id
            if (mode == "quotation" and quotation is not None)
            else None
        )
        wizard_action = request.POST.get("wizard_action")

        if wizard_action == "confirm_create":
            form = InvoiceWizardContentForm(
                self._state_to_post_data(state),
                fixed_currency=fixed_currency,
                user=request.user,
                deal=target_deal,
                source_quotation=(quotation if mode == "quotation" else None),
            )
            if form.is_valid():
                try:
                    invoice = self._create_from_cleaned_data(
                        request, state, mode, quotation, company, person, deal, form.cleaned_data
                    )
                    request.session.pop(INVOICE_WIZARD_SESSION_KEY, None)
                    messages.success(
                        request, f"請求書「{invoice.number}」を作成しました。"
                    )
                    return _redirect_to_invoice_detail(request, invoice.pk)
                except ValidationError as exc:
                    _apply_validation_error_to_form(form, exc)
                except PermissionDenied as exc:
                    form.add_error(None, str(exc) or "この操作を行う権限がありません。")
            return self._render_step2(request, state, form)

        state = self._save_post_to_state(state, request.POST)
        request.session[INVOICE_WIZARD_SESSION_KEY] = state

        if wizard_action == "back":
            return redirect(
                back.append_url(reverse("quotations:invoice_create") + "?keep=1")
            )

        form = InvoiceWizardContentForm(
            request.POST,
            fixed_currency=fixed_currency,
            user=request.user,
            deal=target_deal,
            source_quotation=(quotation if mode == "quotation" else None),
        )
        if form.is_valid():
            cd = form.cleaned_data
            selected_ql = cd.get("quotation_list")
            if (
                target_deal is not None
                and selected_ql is not None
                and selected_ql.pk != initial_inherited_ql_id
            ):
                confirm_url = reverse("quotations:invoice_create_step2") + "?confirm=1"
                return redirect(
                    back.append_url(confirm_url) if back.back_exist else confirm_url
                )
            try:
                invoice = self._create_from_cleaned_data(
                    request, state, mode, quotation, company, person, deal, cd
                )
                request.session.pop(INVOICE_WIZARD_SESSION_KEY, None)
                messages.success(
                    request, f"請求書「{invoice.number}」を作成しました。"
                )
                return _redirect_to_invoice_detail(request, invoice.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_step2(request, state, form)


class InvoiceDetailView(_InvoiceObjectMixin, View):
    """請求書詳細画面（§10 / §13.1 / §16.1 #13）。"""

    template_name = "quotations/invoices/invoice_detail.html"

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        user = request.user

        back = BackNavigator(request)
        back.push_current(title=f"請求: {invoice.number}", keys=["page"])

        can_edit = can_edit_invoice(user, invoice)
        can_finalize = can_finalize_invoice(user, invoice)
        can_view_deal_flag = bool(invoice.deal_id and can_view_deal(user, invoice.deal))
        can_view_source = bool(
            invoice.corrected_from_id and can_view_invoice(user, invoice.corrected_from)
        )
        correction_invoices = [
            c
            for c in invoice.corrections.order_by("-created_at")
            if can_view_invoice(user, c)
        ]

        item_rows = []
        totals = None
        calc_error = None
        try:
            tree_rows = build_invoice_item_tree_rows(invoice)
            totals = calculate_document_totals(invoice)
            for row in tree_rows:
                it = row.item
                if it.item_type == DocumentItemType.HEADING:
                    amount_disp = format_currency_amount(row.subtotal, invoice.currency)
                elif it.item_type == DocumentItemType.NOTE:
                    amount_disp = ""
                elif it.item_type == DocumentItemType.DISCOUNT:
                    amount_disp = format_currency_amount(it.amount, invoice.currency)
                else:
                    line_amt = totals.line_amounts.get(it.id, it.amount)
                    amount_disp = format_currency_amount(line_amt, invoice.currency)

                unit_price_disp = (
                    format_currency_amount(it.unit_price, invoice.currency)
                    if it.item_type == DocumentItemType.DETAIL and it.unit_price is not None
                    else ""
                )
                item_rows.append(
                    {
                        "item": it,
                        "depth": row.depth,
                        "indent_px": (row.depth - 1) * 18,
                        "unit_price_display": unit_price_disp,
                        "amount_display": amount_disp,
                    }
                )
        except ValidationError as exc:
            calc_error = " / ".join(exc.messages)

        if invoice.status != InvoiceStatus.DRAFT and invoice.total is not None:
            subtotal_disp = format_currency_amount(invoice.subtotal, invoice.currency)
            tax_disp = format_currency_amount(invoice.tax_amount, invoice.currency)
            total_disp = format_currency_amount(invoice.total, invoice.currency)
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
                for entry in (invoice.tax_breakdown or [])
            ]
        elif totals is not None:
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

        attachment_rows = build_document_attachment_rows(invoice.attachments, user)

        canonical_att = get_canonical_invoice_pdf_attachment(invoice)
        canonical_pdf_exists = bool(
            canonical_att
            and canonical_att.file
            and canonical_att.file.storage.exists(canonical_att.file.name)
        )
        st = invoice.status
        expects_finalized_pdf = st in (
            InvoiceStatus.FINALIZED,
            InvoiceStatus.ISSUED,
            InvoiceStatus.PAID,
        )
        pdf_missing_error = (
            "確定済みの請求書PDFが見つかりません。管理者にお問い合わせください。"
            if expects_finalized_pdf and not canonical_pdf_exists
            else ""
        )
        actions = {
            "view_pdf": st == InvoiceStatus.DRAFT or canonical_pdf_exists or expects_finalized_pdf,
            "edit_header": can_edit and st == InvoiceStatus.DRAFT,
            "edit_items": can_edit and st == InvoiceStatus.DRAFT,
            "finalize": can_finalize and st == InvoiceStatus.DRAFT,
            "unfinalize": can_finalize and st == InvoiceStatus.FINALIZED,
            "mark_issued": can_finalize and st == InvoiceStatus.FINALIZED,
            "send_mail": can_finalize
            and st in (InvoiceStatus.FINALIZED, InvoiceStatus.ISSUED),
            "mark_paid": can_finalize and st == InvoiceStatus.ISSUED,
            "cancel_payment": can_finalize and st == InvoiceStatus.PAID,
            "cancel": can_finalize
            and st in (InvoiceStatus.DRAFT, InvoiceStatus.FINALIZED, InvoiceStatus.ISSUED),
            "archive": can_edit,
            "reissue": can_finalize and st == InvoiceStatus.ISSUED,
            "reassign_deal": can_edit
            and st == InvoiceStatus.DRAFT
            and invoice.deal_id is not None,
            "link_deal": can_finalize
            and invoice.deal_id is None
            and st != InvoiceStatus.CANCELLED,
            "change_access_right": can_change_invoice_access_right(user, invoice),
        }

        finalize_blocker = (
            get_invoice_finalize_blocker(invoice)
            if st == InvoiceStatus.DRAFT and actions["finalize"]
            else None
        )

        history_rows, history_total = get_document_history_rows(invoice, limit=10)
        history_url = reverse(
            "quotations:invoice_history", kwargs={"pk": invoice.pk}
        )

        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "invoice_bank_accounts": list(
                    invoice.bank_accounts.order_by("sort_order", "id")
                ),
                "back": back,
                "active_menu": "quotations:invoice_list",
                "can_edit": can_edit,
                "can_finalize": can_finalize,
                "can_view_deal": can_view_deal_flag,
                "can_view_source": can_view_source,
                "correction_invoices": correction_invoices,
                "item_rows": item_rows,
                "calc_error": calc_error,
                "pdf_missing_error": pdf_missing_error,
                "subtotal_display": subtotal_disp,
                "tax_display": tax_disp,
                "total_display": total_disp,
                "tax_breakdown": tax_breakdown,
                "attachment_rows": attachment_rows,
                "actions": actions,
                "finalize_blocker": finalize_blocker,
                "history_rows": history_rows,
                "history_has_more": history_total > 10,
                "history_total": history_total,
                "history_url": history_url,
            },
        )


class InvoiceUpdateView(_InvoiceObjectMixin, View):
    """下書き請求書のヘッダ編集画面（§10.1 / §16.1 #13 / 検索画面選択対応）。"""

    required_permission_func = staticmethod(can_edit_invoice)
    template_name = "quotations/invoices/invoice_form.html"

    def _draft_key(self, invoice: Invoice) -> str:
        return f"invoice_edit_draft_{invoice.pk}"

    def _resolve_display_objects(self, form: InvoiceHeaderForm):
        comp_id = form["company"].value()
        pers_id = form["person"].value()
        selected_company = (
            Company.objects.filter(pk=comp_id).first() if comp_id else None
        )
        selected_person = (
            Person.objects.filter(pk=pers_id).select_related("primary_contact").first()
            if pers_id
            else None
        )
        return selected_company, selected_person

    def _render_edit(self, request, invoice: Invoice, form: InvoiceHeaderForm):
        selected_company, selected_person = self._resolve_display_objects(form)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "invoice": invoice,
                "selected_company": selected_company,
                "selected_person": selected_person,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status != InvoiceStatus.DRAFT:
            messages.error(request, "確定済みの請求書ヘッダは編集できません。")
            return _redirect_to_invoice_detail(request, invoice.pk)

        draft_key = self._draft_key(invoice)
        keep = request.GET.get("keep") == "1"
        company_param = (request.GET.get("company_id") or "").strip()
        person_param = (request.GET.get("person_id") or "").strip()

        if keep and draft_key in request.session:
            draft = dict(request.session[draft_key])
            if company_param:
                draft["company"] = company_param
            if person_param:
                draft["person"] = person_param
            request.session[draft_key] = draft
            form = InvoiceHeaderForm(invoice=invoice, initial=draft, user=request.user)
        elif company_param or person_param:
            request.session.pop(draft_key, None)
            initial = {
                "company": company_param or invoice.company_id,
                "person": person_param or invoice.person_id,
                "title": invoice.title,
                "issued_on": invoice.issued_on,
                "transaction_on": invoice.transaction_on,
                "due_on": invoice.due_on,
                "bank_accounts": list(invoice.bank_accounts.values_list("pk", flat=True)),
                "note": invoice.note,
                "memo": invoice.memo,
            }
            form = InvoiceHeaderForm(invoice=invoice, initial=initial, user=request.user)
        else:
            request.session.pop(draft_key, None)
            form = InvoiceHeaderForm(invoice=invoice, user=request.user)

        return self._render_edit(request, invoice, form)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        draft_key = self._draft_key(invoice)

        pick_target = request.POST.get("pick_target")
        clear_target = request.POST.get("clear_target")
        if pick_target in ("company", "person") or clear_target in ("company", "person"):
            draft = {
                "company": request.POST.get("company", ""),
                "person": request.POST.get("person", ""),
                "title": request.POST.get("title", ""),
                "issued_on": request.POST.get("issued_on", ""),
                "transaction_on": request.POST.get("transaction_on", ""),
                "due_on": request.POST.get("due_on", ""),
                "bank_accounts": request.POST.getlist("bank_accounts"),
                "note": request.POST.get("note", ""),
                "memo": request.POST.get("memo", ""),
            }
            if clear_target == "company":
                draft["company"] = ""
            elif clear_target == "person":
                draft["person"] = ""
            request.session[draft_key] = draft

            edit_keep_url = (
                reverse("quotations:invoice_edit", kwargs={"pk": invoice.pk}) + "?keep=1"
            )
            if pick_target == "company":
                return redirect(
                    reverse("quotations:search_companies")
                    + "?"
                    + urlencode({"next": edit_keep_url, "param": "company_id"})
                )
            if pick_target == "person":
                return redirect(
                    reverse("quotations:search_persons")
                    + "?"
                    + urlencode({"next": edit_keep_url, "param": "person_id"})
                )
            return redirect(edit_keep_url)

        form = InvoiceHeaderForm(request.POST, invoice=invoice, user=request.user)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                updated = update_invoice_header(
                    invoice,
                    request.user,
                    company=cd["company"],
                    person=cd["person"],
                    title=cd["title"],
                    issued_on=cd["issued_on"],
                    transaction_on=cd["transaction_on"],
                    due_on=cd["due_on"],
                    bank_accounts=cd["bank_accounts"],
                    note=cd["note"],
                    memo=cd["memo"],
                )
                request.session.pop(draft_key, None)
                messages.success(
                    request, f"請求書「{updated.number}」のヘッダを更新しました。"
                )
                return _redirect_to_invoice_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_edit(request, invoice, form)


class _SimpleInvoiceConfirmView(_InvoiceObjectMixin, View):
    """確認画面 + POST 実行のみの請求書状態遷移ビュー共通基底。"""

    required_permission_func = staticmethod(can_finalize_invoice)
    template_name = "quotations/invoices/invoice_confirm_action.html"
    action_title = ""
    action_description = ""
    submit_label = "実行する"
    submit_btn_class = "app-btn--primary"
    allowed_statuses: tuple[str, ...] = ()

    def get_warnings(self, invoice: Invoice) -> list[str]:
        return []

    def get_extra_context(self, request, invoice: Invoice) -> dict:
        return {}

    def perform_action(self, invoice: Invoice, request) -> tuple[Invoice, str]:
        raise NotImplementedError

    def _check_status_or_redirect(self, request, invoice: Invoice):
        if self.allowed_statuses and invoice.status not in self.allowed_statuses:
            messages.error(request, "現在の状態ではこの操作を実行できません。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        return None

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        redir = self._check_status_or_redirect(request, invoice)
        if redir is not None:
            return redir
        ctx = {
            "invoice": invoice,
            "action_title": self.action_title,
            "action_description": self.action_description,
            "submit_label": self.submit_label,
            "submit_btn_class": self.submit_btn_class,
            "warnings": self.get_warnings(invoice),
            "back": BackNavigator(request),
            "active_menu": "quotations:invoice_list",
        }
        ctx.update(self.get_extra_context(request, invoice))
        return render(request, self.template_name, ctx)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        try:
            target_inv, success_msg = self.perform_action(invoice, request)
            messages.success(request, success_msg)
            return _redirect_to_invoice_detail(request, target_inv.pk)
        except ValidationError as exc:
            ctx = {
                "invoice": invoice,
                "action_title": self.action_title,
                "action_description": self.action_description,
                "submit_label": self.submit_label,
                "submit_btn_class": self.submit_btn_class,
                "warnings": self.get_warnings(invoice),
                "errors": exc.messages,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            }
            ctx.update(self.get_extra_context(request, invoice))
            return render(request, self.template_name, ctx)
        except PermissionDenied as exc:
            messages.error(request, str(exc) or "この操作を行う権限がありません。")
        return _redirect_to_invoice_detail(request, invoice.pk)


class InvoiceFinalizeView(_SimpleInvoiceConfirmView):
    """請求書確定（§10.3 / §16.1 #14）。"""

    action_title = "請求書を確定する"
    action_description = (
        "明細・宛先・振込先口座・登録番号・合計金額を固定し、状態を「確定」へ変更します。"
        "確定後はヘッダおよび明細を直接編集できなくなります。"
    )
    submit_label = "確定する"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (InvoiceStatus.DRAFT,)

    def get_extra_context(self, request, invoice: Invoice) -> dict:
        return {
            "show_bank_account_link": (
                not BankAccount.objects.filter(is_active=True).exists()
                and request.user.has_perm("quotations.manage_company_profile")
            )
        }

    def get_warnings(self, invoice: Invoice) -> list[str]:
        warnings = []
        profile = CompanyProfile.load()
        if not (profile.registration_number or "").strip():
            warnings.append(
                "自社設定にインボイス登録番号が未設定です。登録番号が空のまま確定します。"
            )
        if not BankAccount.objects.filter(is_active=True).exists():
            warnings.append("自社口座で口座を登録してください")
        elif (
            not invoice.bank_accounts.exists()
            and not BankAccount.objects.filter(is_active=True, is_default=True).exists()
        ):
            warnings.append("振込先口座が未設定のため確定できません。ヘッダ編集から選択してください。")
        has_zero_price = invoice.items.filter(
            item_type=DocumentItemType.DETAIL,
            unit_price=Decimal("0"),
        ).exists()
        if has_zero_price:
            warnings.append("単価が 0 の明細行があります。このまま確定してもよろしいですか？")
        return warnings

    def perform_action(self, invoice: Invoice, request):
        updated = finalize_invoice(invoice, request.user)
        return updated, f"請求書「{updated.number}」を確定しました。"


class InvoiceUnfinalizeView(_SimpleInvoiceConfirmView):
    """請求書の確定取り消し（発行済前のみ、§10.3 / §16.1 #14）。"""

    action_title = "確定を取り消す"
    action_description = (
        "確定を取り消して「下書き」へ戻します。"
        "確定時に書き写した宛先・振込先口座・合計金額の固定は解除されます。"
    )
    submit_label = "確定を取り消す"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (InvoiceStatus.FINALIZED,)

    def perform_action(self, invoice: Invoice, request):
        updated = unfinalize_invoice(invoice, request.user)
        return updated, f"請求書「{updated.number}」を下書きに戻しました。"


class InvoiceMarkPaidView(_InvoiceObjectMixin, View):
    """請求書の入金済登録画面（入金日必須、§10.3 / §16.1 #14）。"""

    required_permission_func = staticmethod(can_finalize_invoice)
    template_name = "quotations/invoices/invoice_mark_paid.html"

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status != InvoiceStatus.ISSUED:
            messages.error(request, "発行済の請求書のみ入金済にできます。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        form = InvoiceMarkPaidForm()
        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        form = InvoiceMarkPaidForm(request.POST)
        if form.is_valid():
            try:
                updated = mark_invoice_paid(
                    invoice,
                    request.user,
                    paid_on=form.cleaned_data["paid_on"],
                )
                messages.success(
                    request, f"請求書「{updated.number}」を入金済にしました。"
                )
                return _redirect_to_invoice_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )


class InvoiceCancelPaymentView(_SimpleInvoiceConfirmView):
    """請求書の入金の取り消し（入金済 → 発行済、§10.3 / §16.1 #14）。"""

    action_title = "入金を取り消す"
    action_description = (
        "誤操作の訂正用に入金済を取り消し、状態を「発行済」へ戻します（入金日は消去されます）。"
    )
    submit_label = "入金を取り消す"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (InvoiceStatus.PAID,)

    def perform_action(self, invoice: Invoice, request):
        updated = cancel_invoice_payment(invoice, request.user)
        return updated, f"請求書「{updated.number}」の入金を取り消し、「発行済」に戻しました。"


class InvoiceCancelView(_InvoiceObjectMixin, View):
    """請求書の取消画面（発行済からは取消理由必須、入金済は不可、§10.3 / §16.1 #14）。"""

    required_permission_func = staticmethod(can_finalize_invoice)
    template_name = "quotations/invoices/invoice_cancel.html"

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status == InvoiceStatus.PAID:
            messages.error(request, "入金済の請求書は取り消せません。先に入金を取り消してください。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        if invoice.status not in (
            InvoiceStatus.DRAFT,
            InvoiceStatus.FINALIZED,
            InvoiceStatus.ISSUED,
        ):
            messages.error(request, "現在の状態では取り消せません。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        form = InvoiceCancelForm(invoice=invoice)
        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "require_reason": invoice.status == InvoiceStatus.ISSUED,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        form = InvoiceCancelForm(request.POST, invoice=invoice)
        if form.is_valid():
            try:
                updated = cancel_invoice(
                    invoice,
                    request.user,
                    cancel_reason=form.cleaned_data["cancel_reason"],
                )
                messages.success(
                    request, f"請求書「{updated.number}」を取り消しました。"
                )
                return _redirect_to_invoice_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "require_reason": invoice.status == InvoiceStatus.ISSUED,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )


class InvoiceArchiveToggleView(_InvoiceObjectMixin, View):
    """請求書のアーカイブ／解除（確認画面なし・編集権限で実行）。"""

    required_permission_func = staticmethod(can_edit_invoice)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        raw = (request.POST.get("archived") or "").strip()
        if raw in ("1", "true", "True"):
            target = True
        elif raw in ("0", "false", "False"):
            target = False
        else:
            target = not invoice.is_archived
        updated = set_invoice_archived(invoice, request.user, archived=target)
        if updated.is_archived:
            messages.success(request, f"請求書「{updated.number}」をアーカイブしました。")
        else:
            messages.success(request, f"請求書「{updated.number}」のアーカイブを解除しました。")
        return _redirect_to_invoice_detail(request, updated.pk)


class InvoiceReissueView(_InvoiceObjectMixin, View):
    """発行済請求書の訂正して再発行画面（§10.3 / §16.1 #14）。"""

    required_permission_func = staticmethod(can_finalize_invoice)
    template_name = "quotations/invoices/invoice_reissue.html"

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status != InvoiceStatus.ISSUED:
            messages.error(request, "発行済の請求書のみ訂正して再発行できます。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        form = InvoiceReissueForm()
        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        form = InvoiceReissueForm(request.POST)
        if form.is_valid():
            try:
                new_invoice = reissue_invoice(
                    invoice,
                    request.user,
                    cancel_reason=form.cleaned_data["cancel_reason"],
                )
                messages.success(
                    request,
                    f"元の請求書「{invoice.number}」を取り消し、訂正用の下書き「{new_invoice.number}」を作成しました。",
                )
                return _redirect_to_invoice_detail(request, new_invoice.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )


class InvoiceReassignDealView(_InvoiceObjectMixin, View):
    """下書き請求書の案件付け替え・案件なしにする画面（§10.5 / §16.1 #14）。"""

    required_permission_func = staticmethod(can_edit_invoice)
    template_name = "quotations/invoices/invoice_reassign_deal.html"

    def _render_reassign(
        self, request, invoice: Invoice, form: InvoiceReassignDealForm
    ):
        back = BackNavigator(request)
        deal_id = form["new_deal"].value()
        selected_deal = (
            Deal.objects.select_related("company").filter(pk=deal_id).first()
            if deal_id
            else None
        )
        clear_deal_url = back.append_url(
            reverse("quotations:invoice_reassign_deal", kwargs={"pk": invoice.pk})
        )
        search_deal_url = (
            reverse("quotations:search_deals")
            + "?"
            + urlencode(
                {
                    "next": clear_deal_url,
                    "param": "deal_id",
                    "require_edit": "1",
                    "exclude": str(invoice.deal_id or ""),
                }
            )
        )
        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "selected_deal": selected_deal,
                "clear_deal_url": clear_deal_url,
                "search_deal_url": search_deal_url,
                "back": back,
                "active_menu": "quotations:invoice_list",
            },
        )

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status != InvoiceStatus.DRAFT or invoice.deal_id is None:
            messages.error(
                request,
                "案件の付け替え・解除ができるのは、案件が設定されている下書き請求書だけです。",
            )
            return _redirect_to_invoice_detail(request, invoice.pk)
        initial = {}
        if request.GET.get("deal_id"):
            initial["new_deal"] = request.GET["deal_id"]
        form = InvoiceReassignDealForm(
            user=request.user, invoice=invoice, initial=initial
        )
        return self._render_reassign(request, invoice, form)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        form = InvoiceReassignDealForm(
            request.POST, user=request.user, invoice=invoice
        )
        if form.is_valid():
            new_deal = form.cleaned_data["new_deal"]
            try:
                updated = reassign_invoice_deal(
                    invoice,
                    request.user,
                    new_deal=new_deal,
                    quotation_list=form.cleaned_data.get("quotation_list"),
                )
                if new_deal is None:
                    messages.success(
                        request,
                        f"請求書「{updated.number}」を案件なしにしました。",
                    )
                else:
                    messages.success(
                        request,
                        f"請求書「{updated.number}」の案件を「{new_deal.name}」へ付け替えました。",
                    )
                return _redirect_to_invoice_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_reassign(request, invoice, form)


class InvoiceLinkDealView(_InvoiceObjectMixin, View):
    """案件なし請求書への案件紐づけ画面（§10.5 / §16.1 #14）。"""

    required_permission_func = staticmethod(can_finalize_invoice)
    template_name = "quotations/invoices/invoice_link_deal.html"

    def _render_link(self, request, invoice: Invoice, form: InvoiceLinkDealForm):
        back = BackNavigator(request)
        deal_id = form["deal"].value()
        selected_deal = (
            Deal.objects.select_related("company").filter(pk=deal_id).first()
            if deal_id
            else None
        )
        link_next_url = reverse(
            "quotations:invoice_link_deal", kwargs={"pk": invoice.pk}
        )
        if back.back_exist:
            link_next_url = back.append_url(link_next_url)
        search_deal_url = (
            reverse("quotations:search_deals")
            + "?"
            + urlencode(
                {
                    "next": link_next_url,
                    "param": "deal_id",
                    "require_edit": "1",
                }
            )
        )
        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "selected_deal": selected_deal,
                "is_selected_closed": bool(
                    selected_deal and selected_deal.stage in (Stage.WON, Stage.LOST)
                ),
                "search_deal_url": search_deal_url,
                "back": back,
                "active_menu": "quotations:invoice_list",
            },
        )

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.deal_id is not None or invoice.status == InvoiceStatus.CANCELLED:
            messages.error(
                request,
                "案件を紐づけられるのは、取消状態以外の案件なしの請求書だけです。",
            )
            return _redirect_to_invoice_detail(request, invoice.pk)
        initial = {}
        if request.GET.get("deal_id"):
            initial["deal"] = request.GET["deal_id"]
        form = InvoiceLinkDealForm(
            user=request.user, invoice=invoice, initial=initial
        )
        return self._render_link(request, invoice, form)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        form = InvoiceLinkDealForm(request.POST, user=request.user, invoice=invoice)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                result = link_invoice_to_deal(
                    invoice,
                    request.user,
                    deal=cd["deal"],
                    keep_quotation_list=(cd["access_mode"] == "keep_list"),
                )
                messages.success(
                    request,
                    f"請求書「{result.invoice.number}」に案件「{result.invoice.deal.name}」を紐づけました。",
                )
                if result.deal_closed_warning:
                    messages.warning(
                        request,
                        "受注・失注済みの案件に紐づけました（案件のステージは自動では変更されません）。",
                    )
                return _redirect_to_invoice_detail(request, result.invoice.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_link(request, invoice, form)


class InvoicePdfView(_InvoiceObjectMixin, View):
    """請求書 PDF 表示（下書き：透かしプレビュー生成、確定以降：保存済み正PDF配信、§10.4 / §16.1）。"""

    required_permission_func = staticmethod(can_view_invoice)

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        filename = build_invoice_pdf_filename(invoice)
        quoted_filename = quote(filename)
        disposition = (
            f'inline; filename="invoice.pdf"; filename*=UTF-8\'\'{quoted_filename}'
        )

        if invoice.status == InvoiceStatus.DRAFT:
            try:
                pdf_bytes = generate_invoice_pdf_bytes(invoice, watermark=True)
            except ValidationError as exc:
                for msg in exc.messages:
                    messages.error(request, msg)
                return _redirect_to_invoice_detail(request, invoice.pk)
            except Exception as exc:
                logger.exception(
                    "下書き請求書PDFの生成に失敗しました: invoice_id=%s exception_type=%s",
                    invoice.pk,
                    type(exc).__name__,
                )
                messages.error(
                    request,
                    "請求書PDFの生成に失敗しました。明細や入力内容をご確認ください。",
                )
                return _redirect_to_invoice_detail(request, invoice.pk)

            response = HttpResponse(pdf_bytes, content_type="application/pdf")
            response["Content-Disposition"] = disposition
            return response

        # 確定以降は保存済みの「正」PDF のみを返し、その場での再生成は行わない（§14-15）
        canonical_att = get_canonical_invoice_pdf_attachment(invoice)
        if (
            canonical_att is None
            or not canonical_att.file
            or not canonical_att.file.storage.exists(canonical_att.file.name)
        ):
            messages.error(
                request,
                "確定済みの請求書PDFが見つかりません。管理者にお問い合わせください。",
            )
            return _redirect_to_invoice_detail(request, invoice.pk)

        try:
            with canonical_att.file.open("rb") as fp:
                pdf_bytes = fp.read()
        except Exception as exc:
            logger.exception(
                "確定時請求書PDFの読み込みに失敗しました: invoice_id=%s attachment_id=%s exception_type=%s",
                invoice.pk,
                canonical_att.pk,
                type(exc).__name__,
            )
            messages.error(
                request,
                "確定済みの請求書PDFを読み込めませんでした。管理者にお問い合わせください。",
            )
            return _redirect_to_invoice_detail(request, invoice.pk)

        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = disposition
        return response


class InvoiceMarkIssuedView(_SimpleInvoiceConfirmView):
    """確定済み請求書を手動で発行済にする（メール送信・活動作成なし、§10.3）。"""

    action_title = "請求書を発行済にする"
    action_description = (
        "印刷・郵送などで先方へ送付した請求書の状態を「発行済」へ変更します。"
        "（メールは送信されず、活動記録も自動作成されません。）"
    )
    submit_label = "発行済にする"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (InvoiceStatus.FINALIZED,)

    def perform_action(self, invoice: Invoice, request) -> tuple[Invoice, str]:
        updated = mark_invoice_issued(invoice, request.user)
        return updated, f"請求書「{updated.number}」を発行済にしました。"


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class InvoiceSendMailView(_InvoiceObjectMixin, View):
    """請求書のメール送付画面（同期送付・非 ATOMIC リクエスト、§10.3 / §6.5 / §16.1）。"""

    required_permission_func = staticmethod(can_finalize_invoice)
    template_name = "quotations/invoices/invoice_send_mail.html"

    def _has_canonical_pdf(self, invoice: Invoice) -> bool:
        att = get_canonical_invoice_pdf_attachment(invoice)
        return bool(
            att and att.file and att.file.storage.exists(att.file.name)
        )

    def _render_send(self, request, invoice: Invoice, form: InvoiceSendMailForm):
        return render(
            request,
            self.template_name,
            {
                "invoice": invoice,
                "form": form,
                "is_resend": invoice.status == InvoiceStatus.ISSUED,
                "has_canonical_pdf": self._has_canonical_pdf(invoice),
                "pdf_filename": build_invoice_pdf_filename(invoice),
                "back": BackNavigator(request),
                "active_menu": "quotations:invoice_list",
            },
        )

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status not in (InvoiceStatus.FINALIZED, InvoiceStatus.ISSUED):
            messages.error(request, "確定または発行済の請求書のみメール送付できます。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        form = InvoiceSendMailForm(initial=build_invoice_email_defaults(invoice))
        return self._render_send(request, invoice, form)

    def post(self, request, pk):
        invoice = self.get_invoice(pk)
        if invoice.status not in (InvoiceStatus.FINALIZED, InvoiceStatus.ISSUED):
            messages.error(request, "確定または発行済の請求書のみメール送付できます。")
            return _redirect_to_invoice_detail(request, invoice.pk)
        form = InvoiceSendMailForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                result = send_invoice_email(
                    invoice,
                    request.user,
                    to_email=cd["to_email"],
                    subject=cd["subject"],
                    body=cd["body"],
                )
                if result.is_resend:
                    messages.success(
                        request,
                        f"請求書「{result.invoice.number}」をメールで再送しました。",
                    )
                elif result.status_changed_concurrently:
                    messages.success(
                        request,
                        f"請求書「{result.invoice.number}」をメールで送付しました。",
                    )
                    messages.warning(
                        request,
                        "送信中に他の操作により請求書の状態が変更されていたため、状態は上書きしませんでした。",
                    )
                else:
                    messages.success(
                        request,
                        f"請求書「{result.invoice.number}」をメールで送付し、「発行済」にしました。",
                    )

                return _redirect_to_invoice_detail(request, result.invoice.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_send(request, invoice, form)


class InvoiceHistoryView(_InvoiceObjectMixin, View):
    """請求書の操作履歴一覧（ページング付き）。"""

    template_name = "quotations/document_history.html"
    required_permission_func = staticmethod(can_view_invoice)

    def get(self, request, pk):
        invoice = self.get_invoice(pk)
        detail_url = reverse(
            "quotations:invoice_detail", kwargs={"pk": invoice.pk}
        )
        back = BackNavigator(request)
        paginator = Paginator(get_document_history_queryset(invoice), 30)
        page_obj = paginator.get_page(request.GET.get("page"))
        history_rows = [format_action_log_row(log) for log in page_obj.object_list]
        return render(
            request,
            self.template_name,
            {
                "document": invoice,
                "document_kind": "invoice",
                "document_label": "請求書",
                "detail_url": detail_url,
                "back": back,
                "active_menu": "quotations:invoice_list",
                "page_obj": page_obj,
                "history_rows": history_rows,
            },
        )
