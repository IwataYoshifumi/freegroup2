"""見積書の画面ビュー（一覧・3ステップ作成ウィザード・詳細・ヘッダ編集・状態操作・案件操作、仕様書 §6 / §16.1）。"""

from decimal import Decimal
import logging
from urllib.parse import quote, urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Case, CharField, Count, F, Q, Value, When
from django.db.models.functions import Coalesce, Concat
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.decorators import method_decorator
from django.views import View
from django.views.generic import ListView

from attachments.models import Attachment
from attachments.permissions import can_delete_attachment
from back_navigator.back_navigator import BackNavigator
from companies.models import Company
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal, can_view_deal, visible_deals_for
from permissions.list_pref_services import (
    build_sidebar_list_filter,
    get_list_pref_map,
    hidden_list_ids,
)
from persons.models import Person
from quotations.currencies import format_currency_amount
from quotations.forms import (
    QuotationCancelOrderForm,
    QuotationCopyForm,
    QuotationHeaderForm,
    QuotationLinkDealForm,
    QuotationLoseForm,
    QuotationReassignDealForm,
    QuotationRegisterOrderForm,
    QuotationSendMailForm,
    QuotationWizardContentForm,
)
from quotations.forms.quotations import get_selectable_deals_queryset
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    OrderChannel,
    Quotation,
    QuotationStatus,
)
from quotations.permissions import (
    can_change_quotation_access_right,
    can_create_invoice_from_quotation,
    can_edit_quotation,
    can_finalize_quotation,
    can_view_cost,
    can_view_quotation,
    editable_document_ids_for,
    visible_quotations_for,
)
from quotations.services import (
    build_document_attachment_rows,
    build_quotation_email_defaults,
    build_quotation_item_tree_rows,
    build_quotation_pdf_filename,
    calc_cost_amount,
    calculate_document_totals,
    cancel_quotation,
    cancel_quotation_order,
    set_quotation_archived,
    compute_document_access_diff,
    copy_quotation,
    create_quotation,
    finalize_quotation,
    format_action_log_row,
    get_document_history_queryset,
    get_document_history_rows,
    get_quotation_finalize_blocker,
    generate_quotation_pdf_bytes,
    get_canonical_quotation_pdf_attachment,
    link_quotation_to_deal,
    lose_quotation,
    mark_quotation_submitted,
    reassign_quotation_deal,
    register_internal_quotation_order,
    revise_quotation,
    send_quotation_email,
    unfinalize_quotation,
    update_quotation_header,
)
from quotations.services.calculation import get_document_list_total
from quotations.services.quotation_items import get_overhead_meta_display
from quotations.services.quotation_mail import resolve_quotation_public_base_url
from quotations.views.access_right_views import paginate_document_access_diff

logger = logging.getLogger(__name__)
QUOTATION_WIZARD_SESSION_KEY = "quotation_create_wizard"


def _apply_validation_error_to_form(form, exc: ValidationError) -> None:
    """サービスの ValidationError をフォームエラーへ安全に転記する。"""
    if hasattr(exc, "message_dict"):
        for field, msgs in exc.message_dict.items():
            target = field if field in form.fields else None
            for msg in msgs:
                form.add_error(target, msg)
    else:
        for msg in exc.messages:
            form.add_error(None, msg)


def _new_wizard_state() -> dict:
    """見積作成ウィザードの初期セッション辞書を返す。"""
    return {
        "company_id": "",
        "person_id": "",
        "deal_id": "",
        "locked_from_deal": False,
        "content_saved": False,
        "quotation_list": "",
        "title": "",
        "issued_on": "",
        "valid_until": "",
        "delivery_term": "",
        "payment_terms": "",
        "currency": "",
        "note": "",
        "memo": "",
    }


def _reset_wizard_deal_selection(state: dict) -> None:
    """宛先のクリア・変更時に案件選択とそれに依存する状態をリセットする。"""
    state["deal_id"] = ""
    state["locked_from_deal"] = False


def _resolve_wizard_entities(state: dict, user):
    """ウィザード状態辞書から有効な会社・パーソン・案件を解決する。"""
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
    return company, person, deal


class _QuotationObjectMixin(LoginRequiredMixin):
    """対象見積書を取得し、所定の権限関数でアクセス制御を行う共通基盤。"""

    required_permission_func = staticmethod(can_view_quotation)

    def get_quotation(self, pk) -> Quotation:
        quotation = get_object_or_404(
            Quotation.objects.select_related(
                "deal",
                "deal__owner",
                "quotation_list",
                "revised_from",
                "company",
                "person__primary_contact",
                "created_by",
                "updated_by",
                "finalized_by",
            ),
            pk=pk,
        )
        if not self.required_permission_func(self.request.user, quotation):
            raise PermissionDenied
        return quotation



def _redirect_to_quotation_detail(request, pk):
    url = reverse("quotations:quotation_detail", kwargs={"pk": pk})
    return redirect(BackNavigator(request).append_url(url))


QUOTATION_SORT_MAP = {
    "-issued_on": ["-issued_on", "-created_at"],
    "issued_on": ["issued_on", "created_at"],
    "-total": [F("total").desc(nulls_last=True), "-issued_on", "-created_at"],
    "total": [F("total").asc(nulls_last=True), "-issued_on", "-created_at"],
    "-updated_at": ["-updated_at"],
    "updated_at": ["updated_at"],
    "-number": ["-number", "-branch_no"],
    "number": ["number", "branch_no"],
    "-recipient": ["-sort_recipient", "-issued_on", "-created_at"],
    "recipient": ["sort_recipient", "-issued_on", "-created_at"],
    "-title": ["-title", "-issued_on", "-created_at"],
    "title": ["title", "-issued_on", "-created_at"],
    "-status": ["-status", "-issued_on", "-created_at"],
    "status": ["status", "-issued_on", "-created_at"],
    "-deal": [F("deal__name").desc(nulls_last=True), "-issued_on", "-created_at"],
    "deal": [F("deal__name").asc(nulls_last=True), "-issued_on", "-created_at"],
    "-valid_until": [F("valid_until").desc(nulls_last=True), "-issued_on", "-created_at"],
    "valid_until": [F("valid_until").asc(nulls_last=True), "-issued_on", "-created_at"],
}
QUOTATION_SORTABLE_HEADER_KEYS = (
    "number",
    "recipient",
    "title",
    "status",
    "total",
    "deal",
    "issued_on",
    "valid_until",
)


def _resolve_quotation_sort_key(
    raw_sort: str | None, raw_dir: str | None = None
) -> str:
    key = (raw_sort or "").strip()
    direction = (raw_dir or "").strip().lower()
    if direction in ("asc", "desc"):
        base_field = key.lstrip("-") if key else "issued_on"
        candidate = f"-{base_field}" if direction == "desc" else base_field
        if candidate in QUOTATION_SORT_MAP:
            return candidate
    return key if key in QUOTATION_SORT_MAP else "-issued_on"


def _build_quotation_sort_headers(effective_sort: str) -> dict[str, dict[str, str]]:
    active_field = effective_sort.lstrip("-")
    active_dir = "desc" if effective_sort.startswith("-") else "asc"
    headers: dict[str, dict[str, str]] = {}
    for field_key in QUOTATION_SORTABLE_HEADER_KEYS:
        if active_field == field_key:
            next_sort = field_key if active_dir == "desc" else f"-{field_key}"
            indicator = "▾" if active_dir == "desc" else "▴"
            aria_sort = "descending" if active_dir == "desc" else "ascending"
        else:
            next_sort = field_key
            indicator = ""
            aria_sort = "none"
        headers[field_key] = {
            "next_sort": next_sort,
            "indicator": indicator,
            "aria_sort": aria_sort,
        }
    return headers


class QuotationListView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    """見積一覧画面（§6.7 / §16.1 #1）。"""

    model = Quotation
    template_name = "quotations/quotations/quotation_list.html"
    context_object_name = "quotations"
    paginate_by = 30

    def test_func(self):
        return self.request.user.has_perm("quotations.view_quotation")

    def get_queryset(self):
        qs = visible_quotations_for(self.request.user).select_related(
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
            q_filter = (
                Q(number__icontains=q)
                | Q(title__icontains=q)
                | Q(company__organization__icontains=q)
                | Q(deal__name__icontains=q)
                | Q(recipient_name__icontains=q)
                | Q(person__primary_contact__last_name__icontains=q)
                | Q(person__primary_contact__first_name__icontains=q)
            )
            if "-" in q:
                base, _, branch = q.rpartition("-")
                if branch.isdigit() and base:
                    q_filter |= Q(number__icontains=base, branch_no=int(branch))
            qs = qs.filter(q_filter).distinct()

        raw_statuses = self.request.GET.getlist("status")
        selected_statuses = [s for s in raw_statuses if s in QuotationStatus.values]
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

        sort_key = _resolve_quotation_sort_key(
            self.request.GET.get("sort"),
            self.request.GET.get("dir"),
        )
        if sort_key in ("recipient", "-recipient"):
            qs = qs.annotate(
                sort_recipient=Case(
                    When(
                        ~Q(status=QuotationStatus.DRAFT) & ~Q(recipient_name=""),
                        then=F("recipient_name"),
                    ),
                    When(
                        company__isnull=False,
                        then=F("company__organization"),
                    ),
                    When(
                        person__isnull=False,
                        then=Case(
                            When(
                                ~Q(person__primary_contact__full_name="")
                                & Q(person__primary_contact__full_name__isnull=False),
                                then=F("person__primary_contact__full_name"),
                            ),
                            default=Concat(
                                Coalesce("person__primary_contact__last_name", Value("")),
                                Value(" "),
                                Coalesce("person__primary_contact__first_name", Value("")),
                            ),
                            output_field=CharField(),
                        ),
                    ),
                    default=Value(""),
                    output_field=CharField(),
                )
            )
        if sort_key in ("total", "-total"):
            rows = list(qs.prefetch_related("items__tax_category"))
            for q_obj in rows:
                q_obj.list_total_info = get_document_list_total(q_obj)
            rows.sort(key=lambda obj: (obj.issued_on, obj.created_at), reverse=True)
            with_total = [obj for obj in rows if obj.list_total_info.amount is not None]
            without_total = [obj for obj in rows if obj.list_total_info.amount is None]
            with_total.sort(
                key=lambda obj: obj.list_total_info.amount,
                reverse=(sort_key == "-total"),
            )
            return with_total + without_total
        return qs.order_by(*QUOTATION_SORT_MAP[sort_key])

    def get_context_data(self, **kwargs):
        from django.db.models import prefetch_related_objects

        context = super().get_context_data(**kwargs)
        page_quotations = list(context["quotations"])
        missing_total_rows = [
            q for q in page_quotations if not hasattr(q, "list_total_info")
        ]
        if missing_total_rows:
            prefetch_related_objects(missing_total_rows, "items__tax_category")
        editable_ids = editable_document_ids_for(
            self.request.user, page_quotations, "quotations.change_quotation"
        )
        for q in page_quotations:
            if not hasattr(q, "list_total_info"):
                q.list_total_info = get_document_list_total(q)
            q.can_edit_row = (
                not q.is_archived
                and q.status == QuotationStatus.DRAFT
                and q.pk in editable_ids
            )
            q.can_create_invoice_row = can_create_invoice_from_quotation(
                self.request.user, q
            )
        context["quotations"] = page_quotations

        back = BackNavigator(self.request)
        back.push_current(
            title="見積一覧",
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
        context["active_menu"] = "quotations:quotation_list"
        context["can_create"] = self.request.user.has_perm("quotations.add_quotation")
        context["can_create_invoice"] = self.request.user.has_perm(
            "quotations.add_invoice"
        )
        context["status_choices"] = list(QuotationStatus.choices)
        filter_submitted = self.request.GET.get("filter_submitted") == "1"
        raw_statuses = self.request.GET.getlist("status")
        selected_statuses = [s for s in raw_statuses if s in QuotationStatus.values]
        if selected_statuses:
            checked_statuses = set(selected_statuses)
        elif filter_submitted:
            checked_statuses = set()
        else:
            checked_statuses = set(QuotationStatus.values)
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
        filter_hidden_params: list[tuple[str, str]] = []
        if filter_submitted:
            filter_hidden_params.append(("filter_submitted", "1"))
        if context["current_q"]:
            filter_hidden_params.append(("q", context["current_q"]))
        for s in selected_statuses:
            filter_hidden_params.append(("status", s))
        if context["include_archived"]:
            filter_hidden_params.append(("include_archived", "1"))
        if context["include_hidden"]:
            filter_hidden_params.append(("include_hidden", "1"))
        if context["current_deal_filter"]:
            filter_hidden_params.append(("deal_filter", context["current_deal_filter"]))
        if context["current_date_from"]:
            filter_hidden_params.append(("date_from", context["current_date_from"]))
        if context["current_date_to"]:
            filter_hidden_params.append(("date_to", context["current_date_to"]))
        context["filter_hidden_params"] = filter_hidden_params
        effective_sort = _resolve_quotation_sort_key(
            self.request.GET.get("sort"),
            self.request.GET.get("dir"),
        )
        context["current_sort"] = effective_sort
        context["current_sort_field"] = effective_sort.lstrip("-")
        context["current_sort_dir"] = "desc" if effective_sort.startswith("-") else "asc"
        context["sort_headers"] = _build_quotation_sort_headers(effective_sort)
        context["visible_deal_ids"] = set(
            visible_deals_for(self.request.user).values_list("id", flat=True)
        )
        return context


class _WizardPermissionMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return self.request.user.has_perm("quotations.add_quotation")


class QuotationCreateWizardStep1View(_WizardPermissionMixin, View):
    """見積作成ウィザード ステップ 1：宛先選択（Step 3a-2）。"""

    template_name = "quotations/quotations/quotation_wizard_step1.html"

    def _build_picker_urls(self, company=None, back: BackNavigator | None = None):
        return_url = reverse("quotations:quotation_create") + "?keep=1"
        if back is not None:
            return_url = back.append_url(return_url)
        search_company_url = (
            reverse("quotations:search_companies")
            + "?"
            + urlencode({"next": return_url, "param": "company_id"})
        )
        person_params = {"next": return_url, "param": "person_id"}
        if company is not None:
            person_params["company_id"] = str(company.pk)
        search_person_url = (
            reverse("quotations:search_persons") + "?" + urlencode(person_params)
        )
        return search_company_url, search_person_url

    def get(self, request):
        deal_param = (request.GET.get("deal_id") or request.GET.get("deal") or "").strip()
        keep = request.GET.get("keep") == "1"
        company_param = (request.GET.get("company_id") or "").strip()
        person_param = (request.GET.get("person_id") or "").strip()

        if not keep:
            state = _new_wizard_state()
            if deal_param:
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
        else:
            state = dict(
                request.session.get(QUOTATION_WIZARD_SESSION_KEY) or _new_wizard_state()
            )

        prev_company_id = (state.get("company_id") or "").strip()
        prev_person_id = (state.get("person_id") or "").strip()

        if company_param:
            comp = Company.objects.filter(
                pk=company_param, status=Company.Status.ACTIVE
            ).first()
            if comp is not None:
                new_company_id = str(comp.pk)
                if new_company_id != prev_company_id and (
                    not state.get("locked_from_deal") or prev_company_id
                ):
                    _reset_wizard_deal_selection(state)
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
                if new_person_id != prev_person_id and (
                    not state.get("locked_from_deal") or prev_person_id
                ):
                    _reset_wizard_deal_selection(state)
                state["person_id"] = new_person_id
                # パーソン選択時は所属する有効な会社を自動補完する（所属会社がなければ空のまま）
                pc = person_obj.primary_contact
                if pc is not None and pc.company_id is not None:
                    surv_company = pc.company.get_surviving_company()
                    if surv_company.status == Company.Status.ACTIVE:
                        new_company_id = str(surv_company.pk)
                        if new_company_id != prev_company_id and not state.get(
                            "locked_from_deal"
                        ):
                            _reset_wizard_deal_selection(state)
                        state["company_id"] = new_company_id

        request.session[QUOTATION_WIZARD_SESSION_KEY] = state
        back = BackNavigator(request)
        company, person, deal = _resolve_wizard_entities(state, request.user)
        search_company_url, search_person_url = self._build_picker_urls(
            company=company, back=back
        )
        return render(
            request,
            self.template_name,
            {
                "company": company,
                "person": person,
                "deal": deal,
                "locked_from_deal": bool(state.get("locked_from_deal")),
                "skip_deal_step": bool(state.get("locked_from_deal") and deal is not None),
                "search_company_url": search_company_url,
                "search_person_url": search_person_url,
                "error_message": "",
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request):
        state = dict(request.session.get(QUOTATION_WIZARD_SESSION_KEY) or _new_wizard_state())
        back = BackNavigator(request)
        action = request.POST.get("wizard_action", "next")

        if action == "clear_company":
            state["company_id"] = ""
            _reset_wizard_deal_selection(state)
            request.session[QUOTATION_WIZARD_SESSION_KEY] = state
            return redirect(
                back.append_url(reverse("quotations:quotation_create") + "?keep=1")
            )

        if action == "clear_person":
            state["person_id"] = ""
            _reset_wizard_deal_selection(state)
            request.session[QUOTATION_WIZARD_SESSION_KEY] = state
            return redirect(
                back.append_url(reverse("quotations:quotation_create") + "?keep=1")
            )

        company, person, deal = _resolve_wizard_entities(state, request.user)
        if company is None and person is None:
            search_company_url, search_person_url = self._build_picker_urls(
                company=company, back=back
            )
            return render(
                request,
                self.template_name,
                {
                    "company": company,
                    "person": person,
                    "deal": deal,
                    "locked_from_deal": bool(state.get("locked_from_deal")),
                    "skip_deal_step": bool(state.get("locked_from_deal") and deal is not None),
                    "search_company_url": search_company_url,
                    "search_person_url": search_person_url,
                    "error_message": "宛先会社または相手先担当者のどちらかを選択してください。",
                    "back": back,
                    "active_menu": "quotations:quotation_list",
                },
            )

        request.session[QUOTATION_WIZARD_SESSION_KEY] = state
        if state.get("locked_from_deal") and deal is not None:
            next_url = reverse("quotations:quotation_create_step3")
        else:
            next_url = reverse("quotations:quotation_create_step2")
        return redirect(back.append_url(next_url) if back.back_exist else next_url)


class QuotationCreateWizardStep2View(_WizardPermissionMixin, View):
    """見積作成ウィザード ステップ 2：案件選択（Step 3a-2）。"""

    template_name = "quotations/quotations/quotation_wizard_step2.html"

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
            .distinct()[:50]
        )

    def get(self, request):
        state = dict(request.session.get(QUOTATION_WIZARD_SESSION_KEY) or _new_wizard_state())
        company, person, deal = _resolve_wizard_entities(state, request.user)
        back = BackNavigator(request)
        if company is None and person is None:
            messages.warning(request, "先にステップ 1 で宛先（会社または相手先担当者）を選択してください。")
            return redirect(back.append_url(reverse("quotations:quotation_create")))
        if state.get("locked_from_deal") and deal is not None:
            step3_url = reverse("quotations:quotation_create_step3")
            return redirect(back.append_url(step3_url) if back.back_exist else step3_url)

        picked_deal_id = (request.GET.get("deal_id") or "").strip()
        if picked_deal_id:
            picked = (
                get_selectable_deals_queryset(request.user, require_edit=True)
                .filter(pk=picked_deal_id)
                .first()
            )
            if picked is not None:
                state["deal_id"] = str(picked.pk)
                request.session[QUOTATION_WIZARD_SESSION_KEY] = state

        _, _, selected_deal = _resolve_wizard_entities(state, request.user)
        related_deals = self._get_related_deals(request.user, company, person)
        selected_deal_extra = (
            selected_deal
            if selected_deal is not None
            and all(d.pk != selected_deal.pk for d in related_deals)
            else None
        )

        step2_return_url = back.append_url(
            reverse("quotations:quotation_create_step2") + "?keep=1"
        )
        search_deal_url = (
            reverse("quotations:search_deals")
            + "?"
            + urlencode(
                {
                    "next": step2_return_url,
                    "param": "deal_id",
                    "require_edit": "1",
                }
            )
        )

        return render(
            request,
            self.template_name,
            {
                "company": company,
                "person": person,
                "selected_deal": selected_deal,
                "selected_deal_extra": selected_deal_extra,
                "related_deals": related_deals,
                "search_deal_url": search_deal_url,
                "locked_from_deal": bool(state.get("locked_from_deal")),
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request):
        back = BackNavigator(request)
        state = dict(request.session.get(QUOTATION_WIZARD_SESSION_KEY) or _new_wizard_state())
        company, person, _ = _resolve_wizard_entities(state, request.user)
        if company is None and person is None:
            return redirect(back.append_url(reverse("quotations:quotation_create")))

        if "deal_choice" in request.POST:
            choice = (request.POST.get("deal_choice") or "").strip()
            prev_deal_id = (state.get("deal_id") or "").strip()
            if choice == "__none__" or not choice:
                state["deal_id"] = ""
                state["locked_from_deal"] = False
            else:
                picked = (
                    get_selectable_deals_queryset(request.user, require_edit=True)
                    .filter(pk=choice)
                    .first()
                )
                if picked is not None:
                    state["deal_id"] = str(picked.pk)
                    if str(picked.pk) != prev_deal_id:
                        state["locked_from_deal"] = False
        request.session[QUOTATION_WIZARD_SESSION_KEY] = state

        if request.POST.get("wizard_action") == "back":
            return redirect(
                back.append_url(reverse("quotations:quotation_create") + "?keep=1")
            )
        return redirect(back.append_url(reverse("quotations:quotation_create_step3")))


class QuotationCreateWizardStep3View(_WizardPermissionMixin, View):
    """見積作成ウィザード ステップ 3：内容入力と確認・作成（Step 3a-2）。"""

    template_name = "quotations/quotations/quotation_wizard_step3.html"

    def _build_initial_from_state(self, state: dict) -> dict:
        if not state.get("content_saved"):
            return {}
        return {
            "quotation_list": state.get("quotation_list") or None,
            "title": state.get("title", ""),
            "issued_on": parse_date(state.get("issued_on", "")) or state.get("issued_on", ""),
            "valid_until": parse_date(state.get("valid_until", "")) or None,
            "delivery_term": state.get("delivery_term", ""),
            "payment_terms": state.get("payment_terms", ""),
            "currency": state.get("currency") or CompanyProfile.load().default_currency,
            "note": state.get("note", ""),
            "memo": state.get("memo", ""),
        }

    def _save_post_to_state(self, state: dict, post_data) -> dict:
        state["content_saved"] = True
        for key in (
            "quotation_list",
            "title",
            "issued_on",
            "valid_until",
            "delivery_term",
            "payment_terms",
            "currency",
            "note",
            "memo",
        ):
            if key in post_data:
                state[key] = post_data.get(key, "")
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

    def _state_to_post_data(self, state: dict) -> dict:
        return {
            key: state.get(key, "")
            for key in (
                "quotation_list",
                "title",
                "issued_on",
                "valid_until",
                "delivery_term",
                "payment_terms",
                "currency",
                "note",
                "memo",
            )
        }

    def get(self, request):
        state = dict(request.session.get(QUOTATION_WIZARD_SESSION_KEY) or _new_wizard_state())
        company, person, deal = _resolve_wizard_entities(state, request.user)
        back = BackNavigator(request)
        if company is None and person is None:
            messages.warning(request, "先にステップ 1 で宛先（会社または相手先担当者）を選択してください。")
            return redirect(back.append_url(reverse("quotations:quotation_create")))

        if (
            request.GET.get("confirm") == "1"
            and state.get("content_saved")
            and deal is not None
        ):
            confirm_form = QuotationWizardContentForm(
                self._state_to_post_data(state),
                user=request.user,
                deal=deal,
            )
            if confirm_form.is_valid():
                selected_ql = confirm_form.cleaned_data.get("quotation_list")
                if selected_ql is not None:
                    diff = compute_document_access_diff(
                        deal=deal,
                        current_quotation_list=None,
                        target_quotation_list=selected_ql,
                        created_by_id=request.user.pk,
                    )
                    step3_url = reverse("quotations:quotation_create_step3")
                    cancel_url = (
                        back.append_url(step3_url) if back.back_exist else step3_url
                    )
                    return render(
                        request,
                        "quotations/access_right_confirm.html",
                        {
                            "mode": "create",
                            "doc_label": "見積書",
                            "doc_title": confirm_form.cleaned_data["title"],
                            "deal": deal,
                            "form_action_url": step3_url,
                            "submit_label": "この内容で見積書を作成する",
                            "cancel_url": cancel_url,
                            "cancel_label": "戻る（入力へ）",
                            "back": back,
                            "active_menu": "quotations:quotation_list",
                            **paginate_document_access_diff(request, diff),
                        },
                    )

        form = QuotationWizardContentForm(
            initial=self._build_initial_from_state(state),
            user=request.user,
            deal=deal,
        )
        skip_deal_step = bool(state.get("locked_from_deal") and deal is not None)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "company": company,
                "person": person,
                "deal": deal,
                "skip_deal_step": skip_deal_step,
                "company_mismatch_warning": self._get_company_mismatch_warning(company, deal),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request):
        state = dict(request.session.get(QUOTATION_WIZARD_SESSION_KEY) or _new_wizard_state())
        company, person, deal = _resolve_wizard_entities(state, request.user)
        back = BackNavigator(request)
        if company is None and person is None:
            return redirect(back.append_url(reverse("quotations:quotation_create")))

        skip_deal_step = bool(state.get("locked_from_deal") and deal is not None)
        wizard_action = request.POST.get("wizard_action")

        if wizard_action == "confirm_create":
            form = QuotationWizardContentForm(
                self._state_to_post_data(state), user=request.user, deal=deal
            )
            if form.is_valid():
                cd = form.cleaned_data
                try:
                    quotation = create_quotation(
                        request.user,
                        title=cd["title"],
                        company=company,
                        person=person,
                        deal=deal,
                        quotation_list=cd.get("quotation_list"),
                        issued_on=cd["issued_on"],
                        valid_until=cd["valid_until"],
                        delivery_term=cd["delivery_term"],
                        payment_terms=cd["payment_terms"],
                        currency=cd["currency"],
                        note=cd["note"],
                        memo=cd["memo"],
                    )
                    request.session.pop(QUOTATION_WIZARD_SESSION_KEY, None)
                    messages.success(
                        request, f"見積書「{quotation.display_number}」を作成しました。"
                    )
                    return _redirect_to_quotation_detail(request, quotation.pk)
                except ValidationError as exc:
                    _apply_validation_error_to_form(form, exc)
                except PermissionDenied as exc:
                    form.add_error(None, str(exc) or "この操作を行う権限がありません。")
            return render(
                request,
                self.template_name,
                {
                    "form": form,
                    "company": company,
                    "person": person,
                    "deal": deal,
                    "skip_deal_step": skip_deal_step,
                    "company_mismatch_warning": self._get_company_mismatch_warning(
                        company, deal
                    ),
                    "back": back,
                    "active_menu": "quotations:quotation_list",
                },
            )

        state = self._save_post_to_state(state, request.POST)
        request.session[QUOTATION_WIZARD_SESSION_KEY] = state

        if wizard_action == "back":
            if skip_deal_step:
                back_target = reverse("quotations:quotation_create") + "?keep=1"
            else:
                back_target = reverse("quotations:quotation_create_step2")
            return redirect(back.append_url(back_target) if back.back_exist else back_target)

        form = QuotationWizardContentForm(request.POST, user=request.user, deal=deal)
        if form.is_valid():
            cd = form.cleaned_data
            if deal is not None and cd.get("quotation_list") is not None:
                confirm_url = reverse("quotations:quotation_create_step3") + "?confirm=1"
                return redirect(
                    back.append_url(confirm_url) if back.back_exist else confirm_url
                )
            try:
                quotation = create_quotation(
                    request.user,
                    title=cd["title"],
                    company=company,
                    person=person,
                    deal=deal,
                    quotation_list=cd.get("quotation_list"),
                    issued_on=cd["issued_on"],
                    valid_until=cd["valid_until"],
                    delivery_term=cd["delivery_term"],
                    payment_terms=cd["payment_terms"],
                    currency=cd["currency"],
                    note=cd["note"],
                    memo=cd["memo"],
                )
                request.session.pop(QUOTATION_WIZARD_SESSION_KEY, None)
                messages.success(
                    request, f"見積書「{quotation.display_number}」を作成しました。"
                )
                return _redirect_to_quotation_detail(request, quotation.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "company": company,
                "person": person,
                "deal": deal,
                "skip_deal_step": skip_deal_step,
                "company_mismatch_warning": self._get_company_mismatch_warning(company, deal),
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )


class QuotationDetailView(_QuotationObjectMixin, View):
    """見積詳細画面（§6 / §12.1 / §13.1 / §16.1 #3）。"""

    template_name = "quotations/quotations/quotation_detail.html"

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        user = request.user

        back = BackNavigator(request)
        back.push_current(title=f"見積: {quotation.display_number}", keys=["page"])

        can_edit = can_edit_quotation(user, quotation)
        can_finalize = can_finalize_quotation(user, quotation)
        can_copy = user.has_perm("quotations.add_quotation")
        can_view_cost_flag = can_view_cost(user, quotation)
        can_view_deal_flag = bool(quotation.deal_id and can_view_deal(user, quotation.deal))
        can_view_source = bool(
            quotation.revised_from_id and can_view_quotation(user, quotation.revised_from)
        )

        # 明細階層と合計・原価サマリー
        item_rows = []
        totals = None
        calc_error = None
        heading_attachments_map: dict = {}
        if can_view_cost_flag:
            for att in Attachment.objects.filter(
                quotation_item__quotation=quotation
            ).order_by("created_at", "id"):
                heading_attachments_map.setdefault(att.quotation_item_id, []).append(
                    att
                )
        heading_attach_counts = {
            k: len(v) for k, v in heading_attachments_map.items()
        }
        try:
            tree_rows = build_quotation_item_tree_rows(quotation)
            totals = calculate_document_totals(quotation)
            for row in tree_rows:
                it = row.item
                if it.item_type == DocumentItemType.HEADING:
                    amount_disp = format_currency_amount(row.subtotal, quotation.currency)
                elif it.item_type == DocumentItemType.NOTE:
                    amount_disp = ""
                elif it.item_type == DocumentItemType.DISCOUNT:
                    amount_disp = format_currency_amount(it.amount, quotation.currency)
                else:
                    line_amt = totals.line_amounts.get(it.id, it.amount)
                    amount_disp = format_currency_amount(line_amt, quotation.currency)

                unit_price_disp = (
                    format_currency_amount(it.unit_price, quotation.currency)
                    if it.item_type == DocumentItemType.DETAIL and it.unit_price is not None
                    else ""
                )
                cost_price_disp = (
                    format_currency_amount(it.cost_unit_price, quotation.currency)
                    if can_view_cost_flag
                    and it.item_type == DocumentItemType.DETAIL
                    and it.cost_unit_price is not None
                    else ""
                )
                cost_amount_disp = (
                    format_currency_amount(
                        calc_cost_amount(it, quotation.amount_rounding, quotation.currency),
                        quotation.currency,
                    )
                    if can_view_cost_flag
                    and it.item_type == DocumentItemType.DETAIL
                    and it.cost_unit_price is not None
                    else ""
                )
                is_neg_margin = bool(
                    can_view_cost_flag
                    and it.item_type == DocumentItemType.DETAIL
                    and it.margin_rate is not None
                    and it.margin_rate < Decimal("0")
                )
                oh_rate_disp, oh_base_disp = get_overhead_meta_display(it, quotation.currency)
                item_rows.append(
                    {
                        "item": it,
                        "depth": row.depth,
                        "indent_px": (row.depth - 1) * 18,
                        "overhead_rate_percent": oh_rate_disp,
                        "overhead_base_amount_display": oh_base_disp,
                        "unit_price_display": unit_price_disp,
                        "amount_display": amount_disp,
                        "cost_unit_price_display": cost_price_disp,
                        "cost_amount_display": cost_amount_disp,
                        "is_negative_margin": is_neg_margin,
                        "heading_cost_subtotal_display": (
                            format_currency_amount(row.cost_subtotal, quotation.currency)
                            if can_view_cost_flag and it.item_type == DocumentItemType.HEADING
                            else ""
                        ),
                        "heading_gross_profit_display": (
                            format_currency_amount(row.gross_profit, quotation.currency)
                            if can_view_cost_flag and it.item_type == DocumentItemType.HEADING
                            else ""
                        ),
                        "heading_gross_margin_rate": (
                            f"{row.gross_margin_rate:.2f}"
                            if (
                                can_view_cost_flag
                                and it.item_type == DocumentItemType.HEADING
                                and row.gross_margin_rate is not None
                            )
                            else None
                        ),
                        "heading_is_gross_profit_negative": bool(
                            can_view_cost_flag
                            and it.item_type == DocumentItemType.HEADING
                            and row.gross_profit is not None
                            and row.gross_profit < Decimal("0")
                        ),
                        "heading_has_missing_cost": bool(
                            can_view_cost_flag
                            and it.item_type == DocumentItemType.HEADING
                            and row.has_missing_cost
                        ),
                        "attachment_count": (
                            heading_attach_counts.get(it.id, 0)
                            if it.item_type == DocumentItemType.HEADING
                            else 0
                        ),
                        "attachments": (
                            heading_attachments_map.get(it.id, [])
                            if it.item_type == DocumentItemType.HEADING
                            else []
                        ),
                    }
                )
        except ValidationError as exc:
            calc_error = " / ".join(exc.messages)

        if quotation.status != QuotationStatus.DRAFT and quotation.total is not None:
            subtotal_disp = format_currency_amount(quotation.subtotal, quotation.currency)
            tax_disp = format_currency_amount(quotation.tax_amount, quotation.currency)
            total_disp = format_currency_amount(quotation.total, quotation.currency)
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
                for entry in (quotation.tax_breakdown or [])
            ]
        elif totals is not None:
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
            has_negative_margin = any(r["is_negative_margin"] for r in item_rows)
            cost_info = {
                "total_cost_display": format_currency_amount(
                    summary.cost_total, quotation.currency
                ),
                "gross_profit_display": (
                    format_currency_amount(summary.gross_profit, quotation.currency)
                    if summary.gross_profit is not None
                    else "—"
                ),
                "gross_margin_rate": summary.gross_margin_rate,
                "missing_cost_count": summary.missing_cost_count,
                "has_negative_margin": has_negative_margin,
                "is_gross_profit_negative": summary.gross_profit < Decimal("0"),
            }

        # 添付ファイル（新しい順・同一自動保存種別の最新/旧版バッジ付き）
        attachment_rows = build_document_attachment_rows(quotation.attachments, user)
        source_attachments = (
            list(quotation.revised_from.attachments.select_related("uploaded_by").all())
            if can_view_source
            else []
        )

        # 状態＋権限に基づく操作ボタン出し分け
        st = quotation.status
        canonical_pdf_att = (
            None if st == QuotationStatus.DRAFT else get_canonical_quotation_pdf_attachment(quotation)
        )
        canonical_pdf_exists = bool(
            canonical_pdf_att
            and canonical_pdf_att.file
            and canonical_pdf_att.file.storage.exists(canonical_pdf_att.file.name)
        )
        expects_finalized_pdf = _expects_finalized_quotation_pdf(quotation)
        pdf_missing_error = (
            "確定済みの見積書PDFが見つかりません。管理者にお問い合わせください。"
            if expects_finalized_pdf and not canonical_pdf_exists
            else ""
        )
        has_won_sibling = (
            Quotation.objects.filter(
                number=quotation.number,
                status=QuotationStatus.WON,
            )
            .exclude(pk=quotation.pk)
            .exists()
        )
        actions = {
            "view_pdf": st == QuotationStatus.DRAFT or canonical_pdf_exists or expects_finalized_pdf,
            "edit_header": can_edit and st == QuotationStatus.DRAFT,
            "edit_items": can_edit and st == QuotationStatus.DRAFT,
            "finalize": can_finalize and st == QuotationStatus.DRAFT,
            "unfinalize": can_finalize and st == QuotationStatus.FINALIZED,
            "mark_submitted": can_finalize and st == QuotationStatus.FINALIZED,
            "send_mail": can_finalize
            and st in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED),
            "revise": can_finalize
            and st not in (QuotationStatus.WON, QuotationStatus.REVISED)
            and not has_won_sibling,
            "lose": can_finalize
            and st in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED),
            "cancel": can_finalize
            and st in (QuotationStatus.DRAFT, QuotationStatus.FINALIZED),
            "archive": can_edit,
            "reassign_deal": can_edit
            and st == QuotationStatus.DRAFT
            and quotation.deal_id is not None,
            "link_deal": can_finalize
            and quotation.deal_id is None
            and st
            in (
                QuotationStatus.DRAFT,
                QuotationStatus.FINALIZED,
                QuotationStatus.SUBMITTED,
                QuotationStatus.WON,
            ),
            "copy": can_copy,
            "register_order": can_edit
            and st in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED)
            and not has_won_sibling,
            "cancel_order": can_edit and st == QuotationStatus.WON,
            "create_invoice": can_create_invoice_from_quotation(user, quotation),
            "change_access_right": can_change_quotation_access_right(user, quotation),
        }
        finalize_blocker = (
            get_quotation_finalize_blocker(quotation)
            if st == QuotationStatus.DRAFT and actions["finalize"]
            else None
        )

        history_rows, history_total = get_document_history_rows(
            quotation,
            limit=10,
            include_sensitive_order_fields=can_edit,
        )
        history_url = reverse(
            "quotations:quotation_history", kwargs={"pk": quotation.pk}
        )

        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "back": back,
                "active_menu": "quotations:quotation_list",
                "can_edit": can_edit,
                "has_won_sibling": has_won_sibling,
                "can_view_cost": can_view_cost_flag,
                "can_view_deal": can_view_deal_flag,
                "can_view_source": can_view_source,
                "item_rows": item_rows,
                "calc_error": calc_error,
                "pdf_missing_error": pdf_missing_error,
                "subtotal_display": subtotal_disp,
                "tax_display": tax_disp,
                "total_display": total_disp,
                "tax_breakdown": tax_breakdown,
                "cost_info": cost_info,
                "attachment_rows": attachment_rows,
                "source_attachments": source_attachments,
                "actions": actions,
                "finalize_blocker": finalize_blocker,
                "history_rows": history_rows,
                "history_has_more": history_total > 10,
                "history_total": history_total,
                "history_url": history_url,
            },
        )


class QuotationUpdateView(_QuotationObjectMixin, View):
    """下書き見積書のヘッダ編集画面（§6.4 / §16.1 #4 / 検索画面選択対応）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_form.html"

    def _draft_key(self, quotation: Quotation) -> str:
        return f"quotation_edit_draft_{quotation.pk}"

    def _resolve_display_objects(self, form: QuotationHeaderForm, quotation: Quotation):
        comp_id = form["company"].value()
        pers_id = form["person"].value()
        selected_company = (
            Company.objects.filter(pk=comp_id).first()
            if comp_id
            else None
        )
        selected_person = (
            Person.objects.filter(pk=pers_id)
            .select_related("primary_contact")
            .first()
            if pers_id
            else None
        )
        return selected_company, selected_person

    def _render_edit(self, request, quotation: Quotation, form: QuotationHeaderForm):
        selected_company, selected_person = self._resolve_display_objects(
            form, quotation
        )
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "quotation": quotation,
                "selected_company": selected_company,
                "selected_person": selected_person,
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.DRAFT:
            messages.error(request, "確定済みの見積書ヘッダは編集できません。")
            return _redirect_to_quotation_detail(request, quotation.pk)

        draft_key = self._draft_key(quotation)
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
            form = QuotationHeaderForm(
                quotation=quotation, initial=draft, user=request.user
            )
        elif company_param or person_param:
            request.session.pop(draft_key, None)
            initial = {
                "company": company_param or quotation.company_id,
                "person": person_param or quotation.person_id,
                "title": quotation.title,
                "issued_on": quotation.issued_on,
                "valid_until": quotation.valid_until,
                "delivery_term": quotation.delivery_term,
                "payment_terms": quotation.payment_terms,
                "note": quotation.note,
                "memo": quotation.memo,
            }
            form = QuotationHeaderForm(
                quotation=quotation, initial=initial, user=request.user
            )
        else:
            request.session.pop(draft_key, None)
            form = QuotationHeaderForm(quotation=quotation, user=request.user)

        return self._render_edit(request, quotation, form)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        draft_key = self._draft_key(quotation)

        pick_target = request.POST.get("pick_target")
        clear_target = request.POST.get("clear_target")
        if pick_target in ("company", "person") or clear_target in ("company", "person"):
            draft = {
                "company": request.POST.get("company", ""),
                "person": request.POST.get("person", ""),
                "title": request.POST.get("title", ""),
                "issued_on": request.POST.get("issued_on", ""),
                "valid_until": request.POST.get("valid_until", ""),
                "delivery_term": request.POST.get("delivery_term", ""),
                "payment_terms": request.POST.get("payment_terms", ""),
                "note": request.POST.get("note", ""),
                "memo": request.POST.get("memo", ""),
            }
            if clear_target == "company":
                draft["company"] = ""
            elif clear_target == "person":
                draft["person"] = ""
            request.session[draft_key] = draft

            edit_keep_url = (
                reverse("quotations:quotation_edit", kwargs={"pk": quotation.pk})
                + "?keep=1"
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

        form = QuotationHeaderForm(request.POST, quotation=quotation, user=request.user)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                updated = update_quotation_header(
                    quotation,
                    request.user,
                    company=cd["company"],
                    person=cd["person"],
                    title=cd["title"],
                    issued_on=cd["issued_on"],
                    valid_until=cd["valid_until"],
                    delivery_term=cd["delivery_term"],
                    payment_terms=cd["payment_terms"],
                    note=cd["note"],
                    memo=cd["memo"],
                )
                request.session.pop(draft_key, None)
                messages.success(
                    request, f"見積書「{updated.display_number}」のヘッダを更新しました。"
                )
                return _redirect_to_quotation_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_edit(request, quotation, form)


class _SimpleQuotationConfirmView(_QuotationObjectMixin, View):
    """確認画面 + POST 実行のみの状態遷移ビュー共通基底。"""

    required_permission_func = staticmethod(can_finalize_quotation)
    template_name = "quotations/quotations/quotation_confirm_action.html"
    action_title = ""
    action_description = ""
    submit_label = "実行する"
    submit_btn_class = "app-btn--primary"
    allowed_statuses: tuple[str, ...] = ()

    def get_warnings(self, quotation: Quotation) -> list[str]:
        return []

    def perform_action(self, quotation: Quotation, request) -> tuple[Quotation, str]:
        raise NotImplementedError

    def _check_status_or_redirect(self, request, quotation: Quotation):
        if self.allowed_statuses and quotation.status not in self.allowed_statuses:
            messages.error(request, "現在の状態ではこの操作を実行できません。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        return None

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        redir = self._check_status_or_redirect(request, quotation)
        if redir is not None:
            return redir
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "action_title": self.action_title,
                "action_description": self.action_description,
                "submit_label": self.submit_label,
                "submit_btn_class": self.submit_btn_class,
                "warnings": self.get_warnings(quotation),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        try:
            target_q, success_msg = self.perform_action(quotation, request)
            messages.success(request, success_msg)
            return _redirect_to_quotation_detail(request, target_q.pk)
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)
        except PermissionDenied as exc:
            messages.error(request, str(exc) or "この操作を行う権限がありません。")
        return _redirect_to_quotation_detail(request, quotation.pk)


class QuotationFinalizeView(_SimpleQuotationConfirmView):
    """見積確定（§6.4 / §16.1 #6）。"""

    action_title = "見積書を確定する"
    action_description = (
        "明細・宛先・合計金額を固定し、状態を「確定」へ変更します。"
        "確定後はヘッダおよび明細を直接編集できなくなります。"
    )
    submit_label = "確定する"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (QuotationStatus.DRAFT,)

    def get_warnings(self, quotation: Quotation) -> list[str]:
        warnings = []
        has_zero_price = quotation.items.filter(
            item_type=DocumentItemType.DETAIL,
            unit_price=Decimal("0"),
        ).exists()
        if has_zero_price:
            warnings.append("単価が 0 の明細行があります。このまま確定してもよろしいですか？")
        return warnings

    def _check_status_or_redirect(self, request, quotation: Quotation):
        redir = super()._check_status_or_redirect(request, quotation)
        if redir is not None:
            return redir
        if (
            Quotation.objects.filter(
                number=quotation.number,
                status=QuotationStatus.WON,
            )
            .exclude(pk=quotation.pk)
            .exists()
        ):
            messages.error(
                request,
                "同じ見積番号に受注済みの版があるため確定できません。追加の見積は複製（「同じ内容で見積書を作成」）で作成してください。",
            )
            return _redirect_to_quotation_detail(request, quotation.pk)
        return None

    def perform_action(self, quotation, request):
        updated = finalize_quotation(quotation, request.user)
        return updated, f"見積書「{updated.display_number}」を確定しました。"

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        try:
            target_q, success_msg = self.perform_action(quotation, request)
            messages.success(request, success_msg)
            return _redirect_to_quotation_detail(request, target_q.pk)
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                {
                    "quotation": quotation,
                    "action_title": self.action_title,
                    "action_description": self.action_description,
                    "submit_label": self.submit_label,
                    "submit_btn_class": self.submit_btn_class,
                    "warnings": self.get_warnings(quotation),
                    "errors": exc.messages,
                    "back": BackNavigator(request),
                    "active_menu": "quotations:quotation_list",
                },
            )
        except PermissionDenied as exc:
            messages.error(request, str(exc) or "この操作を行う権限がありません。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        except Exception as exc:
            logger.exception(
                "見積確定ビューで予期しないエラーが発生しました: quotation_id=%s exception_type=%s",
                quotation.pk,
                type(exc).__name__,
            )
            return render(
                request,
                self.template_name,
                {
                    "quotation": quotation,
                    "action_title": self.action_title,
                    "action_description": self.action_description,
                    "submit_label": self.submit_label,
                    "submit_btn_class": self.submit_btn_class,
                    "warnings": self.get_warnings(quotation),
                    "errors": ["見積書の確定処理に失敗しました。時間をおいて再度お試しください。"],
                    "back": BackNavigator(request),
                    "active_menu": "quotations:quotation_list",
                },
            )


class QuotationUnfinalizeView(_SimpleQuotationConfirmView):
    """確定の取り消し（§6.2 / §16.1 #6）。"""

    action_title = "確定を取り消す"
    action_description = (
        "確定を取り消して「下書き」へ戻します。"
        "発行済みの発注確認URL（トークン）は無効になります。"
    )
    submit_label = "確定を取り消す"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (QuotationStatus.FINALIZED,)

    def perform_action(self, quotation, request):
        updated = unfinalize_quotation(quotation, request.user)
        return updated, f"見積書「{updated.display_number}」を下書きに戻しました。"


class QuotationMarkSubmittedView(_SimpleQuotationConfirmView):
    """提出済にする（§6.5 / §16.1 #7）。"""

    action_title = "提出済にする"
    action_description = (
        "メール送付を行わず状態を「提出済」へ進めます（活動記録は自動作成されません）。"
        "提出済にすると確定の取り消しや取消はできなくなります。"
    )
    submit_label = "提出済にする"
    submit_btn_class = "app-btn--success"
    allowed_statuses = (QuotationStatus.FINALIZED,)

    def _check_status_or_redirect(self, request, quotation: Quotation):
        redir = super()._check_status_or_redirect(request, quotation)
        if redir is not None:
            return redir
        if (
            Quotation.objects.filter(
                number=quotation.number,
                status=QuotationStatus.WON,
            )
            .exclude(pk=quotation.pk)
            .exists()
        ):
            messages.error(
                request,
                "同じ見積番号に受注済みの版があるため提出済にできません。追加の見積は複製（「同じ内容で見積書を作成」）で作成してください。",
            )
            return _redirect_to_quotation_detail(request, quotation.pk)
        return None

    def perform_action(self, quotation, request):
        updated = mark_quotation_submitted(quotation, request.user)
        return updated, f"見積書「{updated.display_number}」を提出済にしました。"


class QuotationCancelView(_SimpleQuotationConfirmView):
    """見積取消（§6.2 / §16.1 #10）。"""

    action_title = "見積書を取り消す"
    action_description = (
        "この見積書を取り消します。この操作は元に戻せず、見積番号は欠番として残ります。"
        "取り消し後は状態を変更できません。"
    )
    submit_label = "取り消す"
    submit_btn_class = "app-btn--danger"
    allowed_statuses = (QuotationStatus.DRAFT, QuotationStatus.FINALIZED)

    def perform_action(self, quotation, request):
        updated = cancel_quotation(quotation, request.user)
        return updated, f"見積書「{updated.display_number}」を取り消しました。"


class QuotationArchiveToggleView(_QuotationObjectMixin, View):
    """見積書のアーカイブ／解除（確認画面なし・編集権限で実行）。"""

    required_permission_func = staticmethod(can_edit_quotation)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        raw = (request.POST.get("archived") or "").strip()
        if raw in ("1", "true", "True"):
            target = True
        elif raw in ("0", "false", "False"):
            target = False
        else:
            target = not quotation.is_archived
        updated = set_quotation_archived(quotation, request.user, archived=target)
        if updated.is_archived:
            messages.success(request, f"見積書「{updated.display_number}」をアーカイブしました。")
        else:
            messages.success(request, f"見積書「{updated.display_number}」のアーカイブを解除しました。")
        return _redirect_to_quotation_detail(request, updated.pk)


class QuotationReviseView(_SimpleQuotationConfirmView):
    """見積改訂（枝番作成、§6.6 / §16.1 #8）。"""

    action_title = "見積書を改訂する（枝番作成）"
    action_description = (
        "元の見積書の内容を引き継ぎ、同じ見積番号で新しい枝番の下書き見積書を作成します。"
        "確定・提出済の見積書を改訂した場合、新しい見積書を確定するまで元の見積書は有効なまま残ります。"
    )
    submit_label = "改訂の下書きを作成する"
    allowed_statuses = (
        QuotationStatus.DRAFT,
        QuotationStatus.FINALIZED,
        QuotationStatus.SUBMITTED,
        QuotationStatus.LOST,
        QuotationStatus.CANCELLED,
    )

    def _check_status_or_redirect(self, request, quotation: Quotation):
        redir = super()._check_status_or_redirect(request, quotation)
        if redir is not None:
            return redir
        if (
            Quotation.objects.filter(
                number=quotation.number,
                status=QuotationStatus.WON,
            )
            .exclude(pk=quotation.pk)
            .exists()
        ):
            messages.error(
                request,
                "同じ見積番号に受注済みの版があるため改訂できません。追加の見積は複製（「同じ内容で見積書を作成」）で作成してください。",
            )
            return _redirect_to_quotation_detail(request, quotation.pk)
        return None

    def perform_action(self, quotation, request):
        revised = revise_quotation(quotation, request.user)
        return revised, f"改訂下書き「{revised.display_number}」を作成しました。"


class QuotationLoseView(_QuotationObjectMixin, View):
    """旧見積失注URL（受注・失注登録画面へリダイレクト、§6.2 / §16.1 #10）。"""

    required_permission_func = staticmethod(can_finalize_quotation)

    def _redirect_to_register_order(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            messages.error(request, "確定または提出済の見積書のみ失注にできます。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        target_url = (
            reverse("quotations:quotation_register_order", kwargs={"pk": quotation.pk})
            + "?result=lost"
        )
        return redirect(BackNavigator(request).append_url(target_url))

    def get(self, request, pk):
        return self._redirect_to_register_order(request, pk)

    def post(self, request, pk):
        return self._redirect_to_register_order(request, pk)


class QuotationCopyView(_QuotationObjectMixin, View):
    """別の案件（または案件なし）への見積コピー（§6.7 / §16.1 #8 / 検索画面対応）。"""

    template_name = "quotations/quotations/quotation_copy.html"

    def _has_copy_perm(self, user, quotation) -> bool:
        return can_view_quotation(user, quotation) and user.has_perm(
            "quotations.add_quotation"
        )

    def _render_copy(self, request, quotation: Quotation, form: QuotationCopyForm):
        back = BackNavigator(request)
        deal_id = form["target_deal"].value()
        selected_deal = (
            Deal.objects.select_related("company").filter(pk=deal_id).first()
            if deal_id
            else None
        )
        base_copy_url = reverse("quotations:quotation_copy", kwargs={"pk": quotation.pk})
        next_copy_url = back.append_url(base_copy_url)
        clear_deal_url = back.append_url(base_copy_url + "?clear=1")
        search_deal_url = (
            reverse("quotations:search_deals")
            + "?"
            + urlencode(
                {
                    "next": next_copy_url,
                    "param": "deal_id",
                    "require_edit": "1",
                }
            )
        )
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": form,
                "selected_deal": selected_deal,
                "clear_deal_url": clear_deal_url,
                "search_deal_url": search_deal_url,
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if not self._has_copy_perm(request.user, quotation):
            raise PermissionDenied
        if request.GET.get("clear") == "1":
            form = QuotationCopyForm(
                user=request.user, quotation=quotation, initial={"target_deal": None}
            )
        elif request.GET.get("deal_id"):
            form = QuotationCopyForm(
                user=request.user,
                quotation=quotation,
                initial={"target_deal": request.GET["deal_id"]},
            )
        else:
            form = QuotationCopyForm(user=request.user, quotation=quotation)
        return self._render_copy(request, quotation, form)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if not self._has_copy_perm(request.user, quotation):
            raise PermissionDenied
        form = QuotationCopyForm(request.POST, user=request.user, quotation=quotation)
        if form.is_valid():
            try:
                copied = copy_quotation(
                    quotation,
                    request.user,
                    target_deal=form.cleaned_data["target_deal"],
                    quotation_list=form.cleaned_data.get("quotation_list"),
                )
                messages.success(
                    request, f"同じ内容で見積書「{copied.display_number}」を作成しました。"
                )
                return _redirect_to_quotation_detail(request, copied.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_copy(request, quotation, form)


class QuotationReassignDealView(_QuotationObjectMixin, View):
    """下書き見積書の案件付け替え・案件なしにする画面（§6.7 / §16.1 #12 / 検索画面対応）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_reassign_deal.html"

    def _render_reassign(
        self, request, quotation: Quotation, form: QuotationReassignDealForm
    ):
        back = BackNavigator(request)
        deal_id = form["new_deal"].value()
        selected_deal = (
            Deal.objects.select_related("company").filter(pk=deal_id).first()
            if deal_id
            else None
        )
        base_reassign_url = reverse(
            "quotations:quotation_reassign_deal", kwargs={"pk": quotation.pk}
        )
        clear_deal_url = back.append_url(base_reassign_url)
        search_deal_url = (
            reverse("quotations:search_deals")
            + "?"
            + urlencode(
                {
                    "next": clear_deal_url,
                    "param": "deal_id",
                    "require_edit": "1",
                    "exclude": str(quotation.deal_id or ""),
                }
            )
        )
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": form,
                "selected_deal": selected_deal,
                "clear_deal_url": clear_deal_url,
                "search_deal_url": search_deal_url,
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.DRAFT or quotation.deal_id is None:
            messages.error(
                request,
                "案件の付け替え・解除ができるのは、案件が設定されている下書き見積書だけです。",
            )
            return _redirect_to_quotation_detail(request, quotation.pk)
        initial = {}
        if request.GET.get("deal_id"):
            initial["new_deal"] = request.GET["deal_id"]
        form = QuotationReassignDealForm(
            user=request.user, quotation=quotation, initial=initial
        )
        return self._render_reassign(request, quotation, form)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        form = QuotationReassignDealForm(
            request.POST, user=request.user, quotation=quotation
        )
        if form.is_valid():
            new_deal = form.cleaned_data["new_deal"]
            try:
                updated = reassign_quotation_deal(
                    quotation,
                    request.user,
                    new_deal=new_deal,
                    quotation_list=form.cleaned_data.get("quotation_list"),
                )
                if new_deal is None:
                    messages.success(
                        request,
                        f"見積書「{updated.display_number}」を案件なしにしました。",
                    )
                else:
                    messages.success(
                        request,
                        f"見積書「{updated.display_number}」の案件を「{new_deal.name}」へ付け替えました。",
                    )
                return _redirect_to_quotation_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_reassign(request, quotation, form)


class QuotationLinkDealView(_QuotationObjectMixin, View):
    """案件なし見積書への案件紐づけ画面（§6.7 / §16.1 #12 / 検索画面対応）。"""

    required_permission_func = staticmethod(can_finalize_quotation)
    template_name = "quotations/quotations/quotation_link_deal.html"

    def _render_link(self, request, quotation: Quotation, form: QuotationLinkDealForm):
        back = BackNavigator(request)
        deal_id = form["deal"].value()
        selected_deal = (
            Deal.objects.select_related("company").filter(pk=deal_id).first()
            if deal_id
            else None
        )
        link_next_url = reverse(
            "quotations:quotation_link_deal", kwargs={"pk": quotation.pk}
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
                "quotation": quotation,
                "form": form,
                "selected_deal": selected_deal,
                "is_selected_closed": bool(
                    selected_deal and selected_deal.stage in (Stage.WON, Stage.LOST)
                ),
                "search_deal_url": search_deal_url,
                "back": back,
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.deal_id is not None or quotation.status not in (
            QuotationStatus.DRAFT,
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
            QuotationStatus.WON,
        ):
            messages.error(
                request,
                "案件を紐づけられるのは、下書き〜受注状態にある案件なしの見積書だけです。",
            )
            return _redirect_to_quotation_detail(request, quotation.pk)
        initial = {}
        if request.GET.get("deal_id"):
            initial["deal"] = request.GET["deal_id"]
        form = QuotationLinkDealForm(
            user=request.user, quotation=quotation, initial=initial
        )
        return self._render_link(request, quotation, form)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        form = QuotationLinkDealForm(request.POST, user=request.user, quotation=quotation)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                result = link_quotation_to_deal(
                    quotation,
                    request.user,
                    deal=cd["deal"],
                    keep_quotation_list=(cd["access_mode"] == "keep_list"),
                )
                messages.success(
                    request,
                    f"見積書「{result.quotation.display_number}」に案件「{result.quotation.deal.name}」を紐づけました。",
                )
                if result.deal_closed_warning:
                    messages.warning(
                        request,
                        "受注・失注済みの案件に紐づけました（案件のステージは自動では変更されません）。",
                    )
                return _redirect_to_quotation_detail(request, result.quotation.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_link(request, quotation, form)


def _expects_finalized_quotation_pdf(quotation: Quotation) -> bool:
    """確定済みの正PDFが存在すべき見積かどうかを返す（未確定のまま改訂済・取消になった版は除外）。"""
    return quotation.finalized_at is not None or quotation.status in (
        QuotationStatus.FINALIZED,
        QuotationStatus.SUBMITTED,
        QuotationStatus.WON,
        QuotationStatus.LOST,
    )


class QuotationPdfView(_QuotationObjectMixin, View):
    """見積書 PDF 表示（未確定：透かしプレビュー生成、確定後：保存済み正PDF配信、§5.8 / §16.1 #11）。"""

    required_permission_func = staticmethod(can_view_quotation)

    def _build_preview_pdf_response(self, request, quotation: Quotation, disposition: str):
        try:
            pdf_bytes = generate_quotation_pdf_bytes(quotation, watermark=True)
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)
            return _redirect_to_quotation_detail(request, quotation.pk)
        except Exception as exc:
            logger.exception(
                "見積書プレビューPDFの生成に失敗しました: quotation_id=%s exception_type=%s",
                quotation.pk,
                type(exc).__name__,
            )
            messages.error(
                request,
                "見積書PDFの生成に失敗しました。明細や入力内容をご確認ください。",
            )
            return _redirect_to_quotation_detail(request, quotation.pk)

        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = disposition
        return response

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        filename = build_quotation_pdf_filename(quotation)
        quoted_filename = quote(filename)
        disposition = (
            f'inline; filename="quotation.pdf"; filename*=UTF-8\'\'{quoted_filename}'
        )

        if quotation.status == QuotationStatus.DRAFT:
            return self._build_preview_pdf_response(request, quotation, disposition)

        # 確定後は保存済みの「正」PDF のみを返し、その場での再生成は行わない（§14-15）
        canonical_att = get_canonical_quotation_pdf_attachment(quotation)
        if (
            canonical_att is not None
            and canonical_att.file
            and canonical_att.file.storage.exists(canonical_att.file.name)
        ):
            response = FileResponse(
                canonical_att.file.open("rb"),
                content_type="application/pdf",
            )
            response["Content-Disposition"] = disposition
            return response

        # 一度も確定していない見積（下書きから改訂済・取消になった版など）は警告せずプレビューPDFを返す
        if not _expects_finalized_quotation_pdf(quotation):
            return self._build_preview_pdf_response(request, quotation, disposition)

        logger.error(
            "確定済み見積書の正PDFが見つかりません: quotation_id=%s",
            quotation.pk,
        )
        messages.error(
            request,
            "確定済みの見積書PDFが見つかりません。管理者にお問い合わせください。",
        )
        return _redirect_to_quotation_detail(request, quotation.pk)


@method_decorator(transaction.non_atomic_requests, name="dispatch")
class QuotationSendMailView(_QuotationObjectMixin, View):
    """見積書のメール送付画面（同期送付・非 ATOMIC リクエスト、§6.5 / §16.1 #7）。"""

    required_permission_func = staticmethod(can_finalize_quotation)
    template_name = "quotations/quotations/quotation_send_mail.html"

    def _has_canonical_pdf(self, quotation: Quotation) -> bool:
        att = get_canonical_quotation_pdf_attachment(quotation)
        return bool(att and att.file and att.file.storage.exists(att.file.name))

    def _render_send(self, request, quotation: Quotation, form: QuotationSendMailForm):
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": form,
                "is_resend": quotation.status == QuotationStatus.SUBMITTED,
                "has_canonical_pdf": self._has_canonical_pdf(quotation),
                "pdf_filename": build_quotation_pdf_filename(quotation),
                "public_base_url_missing": not bool(resolve_quotation_public_base_url()),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            messages.error(request, "確定済みまたは提出済みの見積書のみメール送付できます。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        form = QuotationSendMailForm(initial=build_quotation_email_defaults(quotation))
        return self._render_send(request, quotation, form)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            messages.error(request, "確定済みまたは提出済みの見積書のみメール送付できます。")
            return _redirect_to_quotation_detail(request, quotation.pk)

        form = QuotationSendMailForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                result = send_quotation_email(
                    quotation,
                    request.user,
                    to_email=cd["to_email"],
                    subject=cd["subject"],
                    body=cd["body"],
                )
                if result.is_resend:
                    messages.success(
                        request,
                        f"見積書「{result.quotation.display_number}」をメールで再送しました。",
                    )
                else:
                    messages.success(
                        request,
                        f"見積書「{result.quotation.display_number}」をメールで送付し、提出済にしました。",
                    )
                if result.status_changed_concurrently:
                    messages.warning(
                        request,
                        "メール送付中に別の操作で見積書の状態が変更されたため、状態と提出日時は変更しませんでした。",
                    )
                return _redirect_to_quotation_detail(request, result.quotation.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_send(request, quotation, form)


class QuotationRegisterOrderView(_QuotationObjectMixin, View):
    """社内の受注・失注登録統合画面（§8.3 / §6.2 / §16.1 #9・#10）。"""

    required_permission_func = staticmethod(
        lambda user, quotation: can_edit_quotation(user, quotation)
        or can_finalize_quotation(user, quotation)
    )
    template_name = "quotations/quotations/quotation_register_order.html"

    def _get_warnings(self, quotation: Quotation) -> list[str]:
        warnings = []
        if quotation.is_expired:
            warnings.append(
                "この見積書は有効期限を過ぎています（失効中）。遅れて届いた発注書等としてこのまま受注登録できます。"
            )
        if quotation.deal_id is not None:
            if quotation.deal.is_archived:
                warnings.append(
                    f"紐づく案件「{quotation.deal.name}」はアーカイブ済みです。確認のうえ受注登録を行ってください。"
                )
            elif quotation.deal.stage in (Stage.WON, Stage.LOST):
                warnings.append(
                    f"紐づく案件「{quotation.deal.name}」のステージはすでに「{quotation.deal.get_stage_display()}」です。"
                    "このまま見積書を受注登録できます。"
                )
        return warnings

    def _has_won_sibling(self, quotation: Quotation) -> bool:
        return (
            Quotation.objects.filter(
                number=quotation.number,
                status=QuotationStatus.WON,
            )
            .exclude(pk=quotation.pk)
            .exists()
        )

    def _available_results(self, user, quotation: Quotation) -> list[tuple[str, str]]:
        opts: list[tuple[str, str]] = []
        if can_edit_quotation(user, quotation) and not self._has_won_sibling(quotation):
            opts.append(("won", "受注"))
        if can_finalize_quotation(user, quotation):
            opts.append(("lost", "失注"))
        return opts

    def _resolve_selected_result(
        self, raw_result: str, available: list[tuple[str, str]]
    ) -> str:
        valid_keys = [k for k, _ in available]
        if raw_result in valid_keys:
            return raw_result
        return valid_keys[0] if valid_keys else "won"

    def _render_combined(
        self,
        request,
        quotation: Quotation,
        *,
        order_form: QuotationRegisterOrderForm,
        lose_form: QuotationLoseForm,
        available_results: list[tuple[str, str]],
        selected_result: str,
    ):
        active_form = order_form if selected_result == "won" else lose_form
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": active_form,
                "order_form": order_form,
                "lose_form": lose_form,
                "available_results": available_results,
                "selected_result": selected_result,
                "warnings": self._get_warnings(quotation),
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            messages.error(request, "確定済みまたは提出済みの見積書のみ受注・失注登録できます。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        available = self._available_results(request.user, quotation)
        if not available:
            messages.error(request, "同じ見積番号で別の版がすでに受注されているため受注登録できません。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        selected = self._resolve_selected_result(
            (request.GET.get("result") or "").strip(), available
        )
        return self._render_combined(
            request,
            quotation,
            order_form=QuotationRegisterOrderForm(quotation=quotation),
            lose_form=QuotationLoseForm(),
            available_results=available,
            selected_result=selected,
        )

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            messages.error(request, "確定済みまたは提出済みの見積書のみ受注・失注登録できます。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        available = self._available_results(request.user, quotation)
        if not available:
            messages.error(request, "同じ見積番号で別の版がすでに受注されているため受注登録できません。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        selected = self._resolve_selected_result(
            (request.POST.get("result") or "").strip(), available
        )

        if selected == "lost":
            order_form = QuotationRegisterOrderForm(quotation=quotation)
            lose_form = QuotationLoseForm(request.POST)
            if lose_form.is_valid():
                cd = lose_form.cleaned_data
                try:
                    updated = lose_quotation(
                        quotation,
                        request.user,
                        lost_reason=cd["lost_reason"],
                        closed_at=cd.get("closed_at"),
                    )
                    messages.success(
                        request, f"見積書「{updated.display_number}」を失注にしました。"
                    )
                    return _redirect_to_quotation_detail(request, updated.pk)
                except ValidationError as exc:
                    _apply_validation_error_to_form(lose_form, exc)
                except PermissionDenied as exc:
                    lose_form.add_error(None, str(exc) or "この操作を行う権限がありません。")
            return self._render_combined(
                request,
                quotation,
                order_form=order_form,
                lose_form=lose_form,
                available_results=available,
                selected_result="lost",
            )

        order_form = QuotationRegisterOrderForm(
            request.POST, request.FILES, quotation=quotation
        )
        lose_form = QuotationLoseForm()
        if order_form.is_valid():
            cd = order_form.cleaned_data
            uploaded_files = request.FILES.getlist("attachment")
            if not uploaded_files and cd.get("attachment") is not None:
                uploaded_files = [cd["attachment"]]
            try:
                result = register_internal_quotation_order(
                    quotation,
                    request.user,
                    order_channel=cd["order_channel"],
                    closed_at=cd["closed_at"],
                    orderer_name=cd["orderer_name"],
                    customer_order_number=cd["customer_order_number"],
                    uploaded_files=uploaded_files,
                )
                messages.success(
                    request,
                    f"見積書「{result.quotation.display_number}」を受注として登録しました。",
                )
                return _redirect_to_quotation_detail(request, result.quotation.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(order_form, exc)
            except PermissionDenied as exc:
                order_form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_combined(
            request,
            quotation,
            order_form=order_form,
            lose_form=lose_form,
            available_results=available,
            selected_result="won",
        )


class QuotationCancelOrderView(_QuotationObjectMixin, View):
    """見積書の受注取り消し画面（§6.2 / §16.1 #9）。"""

    required_permission_func = staticmethod(can_edit_quotation)
    template_name = "quotations/quotations/quotation_cancel_order.html"

    def _render_cancel(
        self, request, quotation: Quotation, form: QuotationCancelOrderForm
    ):
        target_label = "提出済" if quotation.submitted_at is not None else "確定"
        return render(
            request,
            self.template_name,
            {
                "quotation": quotation,
                "form": form,
                "target_label": target_label,
                "back": BackNavigator(request),
                "active_menu": "quotations:quotation_list",
            },
        )

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.WON:
            messages.error(request, "受注状態の見積書のみ受注を取り消せます。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        form = QuotationCancelOrderForm()
        return self._render_cancel(request, quotation, form)

    def post(self, request, pk):
        quotation = self.get_quotation(pk)
        if quotation.status != QuotationStatus.WON:
            messages.error(request, "受注状態の見積書のみ受注を取り消せます。")
            return _redirect_to_quotation_detail(request, quotation.pk)
        form = QuotationCancelOrderForm(request.POST)
        if form.is_valid():
            try:
                updated = cancel_quotation_order(
                    quotation,
                    request.user,
                    reason=form.cleaned_data["reason"],
                )
                messages.success(
                    request,
                    f"見積書「{updated.display_number}」の受注を取り消し、「{updated.get_status_display()}」に戻しました。",
                )
                return _redirect_to_quotation_detail(request, updated.pk)
            except ValidationError as exc:
                _apply_validation_error_to_form(form, exc)
            except PermissionDenied as exc:
                form.add_error(None, str(exc) or "この操作を行う権限がありません。")

        return self._render_cancel(request, quotation, form)


class QuotationHistoryView(_QuotationObjectMixin, View):
    """見積書の操作履歴一覧（ページング付き）。"""

    template_name = "quotations/document_history.html"
    required_permission_func = staticmethod(can_view_quotation)

    def get(self, request, pk):
        quotation = self.get_quotation(pk)
        detail_url = reverse(
            "quotations:quotation_detail", kwargs={"pk": quotation.pk}
        )
        back = BackNavigator(request)
        paginator = Paginator(get_document_history_queryset(quotation), 30)
        page_obj = paginator.get_page(request.GET.get("page"))
        include_sensitive = can_edit_quotation(request.user, quotation)
        history_rows = [
            format_action_log_row(
                log, include_sensitive_order_fields=include_sensitive
            )
            for log in page_obj.object_list
        ]
        return render(
            request,
            self.template_name,
            {
                "document": quotation,
                "document_kind": "quotation",
                "document_label": "見積書",
                "detail_url": detail_url,
                "back": back,
                "active_menu": "quotations:quotation_list",
                "page_obj": page_obj,
                "history_rows": history_rows,
            },
        )
