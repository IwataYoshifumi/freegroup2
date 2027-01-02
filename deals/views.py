import uuid
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models import OuterRef, Q, Subquery
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import CreateView, DetailView, FormView, ListView, UpdateView

from actionlogs.models import ActionLog
from activities.models import Activity
from attachments.permissions import can_delete_attachment
from back_navigator.back_navigator import BackNavigator
from common.archive import ensure_not_archived, format_validation_error
from common.urls import resolve_safe_next_url
from companies.models import Company
from deals.forms import (
    DealCloseForm,
    DealCreateForm,
    DealForm,
    DealPersonForm,
    DealReassignListForm,
    DealReassignOwnerForm,
    DealReassignPrimaryPersonForm,
    DealUpdateForm,
    DealUserForm,
)
from deals.models import Deal, DealList, DealPerson, DealUser, PersonRole, Stage, UserRole
from deals.permissions import (
    can_archive_deal,
    can_edit_deal,
    can_reassign_deal_list,
    can_reassign_deal_owner,
    can_reassign_deal_primary_person,
    can_view_deal,
    visible_deals_for,
)
from deals.services import (
    add_deal_person,
    apply_won_quotations_to_deal_amount,
    archive_deal,
    change_deal_stage,
    ensure_deal_not_archived,
    close_deal,
    create_deal_with_primary_person,
    delete_deal_person,
    get_deal_person_row,
    group_persons_for_display,
    reassign_deal_list,
    reassign_deal_owner,
    reassign_deal_primary_person,
    unarchive_deal,
)
from permissions.list_pref_services import (
    accessible_list_ids_for_kind,
    build_sidebar_list_filter,
    set_list_visibility,
)
from permissions.services import AccessListService
from persons.models import Person


def _is_wizard_request(request):
    """リクエストがウィザード進行中かどうか判定する。"""
    if request.POST.get("wizard") == "1" or request.GET.get("wizard") == "1":
        return True
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    return "wizard=1" in next_url


KANBAN_COLUMNS_CONFIG = [
    {
        "key": "initial_meeting",
        "title": "初回商談",
        "stages": [Stage.INITIAL_MEETING],
    },
    {
        "key": "needs_analysis",
        "title": "ヒアリング・課題整理",
        "stages": [Stage.NEEDS_ANALYSIS],
    },
    {
        "key": "quotation",
        "title": "提案・見積提示",
        "stages": [Stage.QUOTATION],
    },
    {
        "key": "under_review",
        "title": "社内稟議・検討中",
        "stages": [Stage.UNDER_REVIEW, Stage.INTERNAL_APPROVAL],
    },
    {
        "key": "negotiation",
        "title": "最終交渉",
        "stages": [Stage.NEGOTIATION],
    },
]


class DealListVisibilityView(LoginRequiredMixin, View):
    """案件一覧のサイドバーのチェックの保存。「リスト表示設定」の表示・非表示と同じ設定を書く。

    切り替え（反転）ではなく、画面のチェックの状態を受け取る（押し直しや別のタブで食い違わない）。
    """

    def post(self, request):
        shown = request.POST.get("shown")
        if shown not in ("0", "1"):
            return JsonResponse({"ok": False}, status=400)
        try:
            list_id = uuid.UUID(request.POST.get("deal_list", ""))
        except ValueError:
            list_id = None
        deal_list = None
        if list_id:
            deal_list = DealList.objects.filter(
                pk=list_id,
                pk__in=accessible_list_ids_for_kind(request.user, "deal_list"),
            ).first()
        if deal_list is None:
            return JsonResponse({"ok": False}, status=404)
        set_list_visibility(
            user=request.user, kind="deal_list", target_list=deal_list, is_hidden=shown == "0"
        )
        return JsonResponse({"ok": True})


class DealListView(LoginRequiredMixin, ListView):
    """案件一覧画面（仕様書 v1.5 §2.5, §7.1, §9.1）。"""

    model = Deal
    template_name = "deals/deal_list.html"
    context_object_name = "deals"
    paginate_by = 20

    def get_paginate_by(self, queryset):
        if self.request.GET.get("view") == "kanban":
            return None
        return self.paginate_by

    def get_queryset(self):
        last_activity = (
            Activity.objects.filter(deal=OuterRef("pk"), is_archived=False)
            .order_by("-occurred_at")
            .values("occurred_at")[:1]
        )
        qs = visible_deals_for(self.request.user).annotate(
            last_contact_date=Subquery(
                last_activity, output_field=models.DateTimeField()
            )
        )

        status = self.request.GET.get("status", "active")
        if status == "active":
            qs = qs.filter(is_archived=False)
        elif status == "archived":
            qs = qs.filter(is_archived=True)

        stage = self.request.GET.get("stage")
        if stage:
            qs = qs.filter(stage=stage)

        q = self.request.GET.get("q")
        if q:
            q = q.strip()
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(company__organization__icontains=q)
                | (
                    Q(deal_persons__is_primary=True)
                    & (
                        Q(deal_persons__person__primary_contact__last_name__icontains=q)
                        | Q(deal_persons__person__primary_contact__first_name__icontains=q)
                    )
                )
            ).distinct()

        if self.request.GET.get("include_hidden") != "1":
            hidden_ids = AccessListService.hidden_deal_list_ids(self.request.user)
            if hidden_ids:
                qs = qs.exclude(deal_list_id__in=hidden_ids)

        return qs.select_related(
            "deal_list", "company", "owner", "owner__person__primary_contact"
        ).prefetch_related(
            Deal.primary_partner_prefetch()
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(
            title="案件一覧",
            keys=["q", "stage", "status", "include_hidden", "page", "view"],
        )
        context["back"] = back
        context["stages"] = Stage.choices
        context["current_stage"] = self.request.GET.get("stage", "")
        context["current_status"] = self.request.GET.get("status", "active")
        context["current_q"] = self.request.GET.get("q", "")
        context["include_hidden"] = self.request.GET.get("include_hidden") == "1"
        context["deal_list_pref_map"] = AccessListService.get_deal_list_pref_map(
            self.request.user
        )
        context["active_menu"] = "deals:deal_list"
        context["sidebar_list_filter"] = build_sidebar_list_filter(
            self.request.user,
            "deal_list",
            visibility_url=reverse("deals:list_visibility"),
            field="deal_list",
        )

        current_view = self.request.GET.get("view", "list")
        if current_view not in ["list", "kanban"]:
            current_view = "list"
        context["current_view"] = current_view
        context["today"] = timezone.localdate()

        # 一覧 ⇔ カンバン切り替え用URLの生成（既存パラメータ維持）
        params_list = self.request.GET.copy()
        if "page" in params_list:
            del params_list["page"]
        params_list["view"] = "list"
        context["list_url"] = f"?{params_list.urlencode()}"

        params_kanban = self.request.GET.copy()
        if "page" in params_kanban:
            del params_kanban["page"]
        params_kanban["view"] = "kanban"
        context["kanban_url"] = f"?{params_kanban.urlencode()}"

        # カンバン表示時のステージ別集計とグループ化
        if current_view == "kanban":
            all_deals = list(self.get_queryset())
            kanban_columns = []
            for col_cfg in KANBAN_COLUMNS_CONFIG:
                matching_deals = [d for d in all_deals if d.stage in col_cfg["stages"]]
                total_amount = sum((d.amount for d in matching_deals if d.amount is not None), Decimal(0))
                kanban_columns.append({
                    "key": col_cfg["key"],
                    "title": col_cfg["title"],
                    "stages": col_cfg["stages"],
                    "deals": matching_deals,
                    "count": len(matching_deals),
                    "total_amount": total_amount,
                })
            context["kanban_columns"] = kanban_columns

        return context


class DealDetailView(LoginRequiredMixin, DetailView):
    """案件詳細画面（仕様書 v1.5 §2.5, §7.1）。"""

    model = Deal
    template_name = "deals/deal_detail.html"
    context_object_name = "deal"

    def get_queryset(self):
        return Deal.objects.select_related(
            "deal_list",
            "company",
            "owner",
            "source_campaign",
            "created_by",
            "updated_by",
        ).prefetch_related(Deal.primary_partner_prefetch())

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        source_campaign_id = (request.POST.get("source_campaign") or "").strip()
        if (
            source_campaign_id
            and str(self.object.source_campaign_id or "") != source_campaign_id
        ):
            from mailings.models import Campaign
            from mailings.services.permissions import can_view_campaign

            try:
                campaign = Campaign.objects.filter(pk=source_campaign_id).first()
            except Exception:
                campaign = None
            if campaign is not None and (
                campaign.is_archived or not can_view_campaign(request.user, campaign)
            ):
                raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")
        return super().post(request, *args, **kwargs)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if not can_view_deal(self.request.user, obj):
            raise PermissionDenied
        return obj

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if request.GET.get("wizard_completed") == "1":
            messages.success(request, f"案件「{self.object.name}」を登録しました。")
        back = BackNavigator(request)
        back.push_current(title=f"案件: {self.object.name}", keys=["page"])
        context = self.get_context_data(object=self.object, back=back)
        return self.render_to_response(context)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        deal = self.object
        from activities.permissions import visible_activities_for
        from mailings.services.permissions import can_view_campaign

        all_deal_activities = deal.activities.filter(is_archived=False)
        visible_activities_list = list(
            visible_activities_for(self.request.user)
            .filter(deal=deal, is_archived=False)
            .select_related("user")
            .prefetch_related("activity_persons__person__primary_contact")
            .order_by("-occurred_at")
        )
        context["activities"] = visible_activities_list
        context["hidden_activity_count"] = max(
            0, all_deal_activities.count() - len(visible_activities_list)
        )
        context["can_view_source_campaign"] = bool(
            deal.source_campaign_id
            and can_view_campaign(self.request.user, deal.source_campaign)
        )
        raw_deal_persons = list(
            deal.deal_persons.filter(person__status=Person.Status.ACTIVE)
            .select_related("person__primary_contact__company")
            .all()
        )
        grouped_deal_persons = group_persons_for_display(raw_deal_persons)
        person_ids_to_check = {dp.person.effective_person.id for dp in grouped_deal_persons}
        primary_partner = deal.primary_partner
        if primary_partner is not None:
            person_ids_to_check.add(primary_partner.effective_person.id)
        visible_person_ids = (
            set(
                Person.objects.visible_for(self.request.user)
                .filter(pk__in=person_ids_to_check)
                .values_list("pk", flat=True)
            )
            if person_ids_to_check
            else set()
        )
        for dp in grouped_deal_persons:
            dp.can_view_person = dp.person.effective_person.id in visible_person_ids
        context["deal_persons"] = grouped_deal_persons
        context["can_view_primary_partner"] = bool(
            primary_partner is not None
            and primary_partner.effective_person.id in visible_person_ids
        )
        context["deal_users"] = deal.deal_users.select_related("user").all()
        attachments = list(deal.attachments.select_related("uploaded_by").all())
        for att in attachments:
            att.can_delete = not deal.is_archived and can_delete_attachment(
                self.request.user, att
            )
        context["attachments"] = attachments
        context["can_edit"] = can_edit_deal(self.request.user, deal) and not deal.is_archived
        context["can_archive"] = can_archive_deal(self.request.user, deal)
        context["can_reassign_owner"] = can_reassign_deal_owner(self.request.user, deal)
        context["can_reassign_primary_person"] = can_reassign_deal_primary_person(
            self.request.user, deal
        )
        context["can_reassign_deal_list"] = can_reassign_deal_list(
            self.request.user, deal
        )
        context["deal_list_pref_map"] = AccessListService.get_deal_list_pref_map(
            self.request.user
        )
        from quotations.models import InvoiceStatus, QuotationStatus
        from quotations.permissions import (
            can_create_invoice_from_quotation,
            can_view_deal_cost,
            editable_document_ids_for,
        )
        from quotations.services import (
            build_deal_invoice_summary,
            build_deal_quotation_summary,
        )

        can_view_quotations = self.request.user.has_perm("quotations.view_quotation")
        can_view_invoices = self.request.user.has_perm("quotations.view_invoice")
        can_view_cost_flag = can_view_deal_cost(self.request.user, deal)
        can_edit_deal_flag = can_edit_deal(self.request.user, deal)

        context["can_create_quotation"] = (
            not deal.is_archived
            and can_edit_deal_flag
            and self.request.user.has_perm("quotations.add_quotation")
        )
        context["can_copy_quotation"] = self.request.user.has_perm(
            "quotations.add_quotation"
        )
        context["can_create_invoice"] = (
            not deal.is_archived
            and can_edit_deal_flag
            and self.request.user.has_perm("quotations.add_invoice")
        )
        context["can_edit_deal"] = can_edit_deal_flag
        context["open_stage_choices"] = Deal.Stage.active_choices()
        context["can_change_open_stage"] = (
            can_edit_deal_flag
            and not deal.is_archived
            and self.request.user.has_perm("deals.change_deal")
            and deal.stage not in {Deal.Stage.WON, Deal.Stage.LOST}
        )
        context["can_view_quotations"] = can_view_quotations
        context["can_view_invoices"] = can_view_invoices
        context["can_view_deal_cost"] = can_view_cost_flag
        show_archived_docs = self.request.GET.get("show_archived_docs") == "1"
        show_cancelled_quotations = (
            self.request.GET.get("show_cancelled_quotations") == "1"
        )
        show_cancelled_invoices = (
            self.request.GET.get("show_cancelled_invoices") == "1"
        )
        context["show_archived_docs"] = show_archived_docs
        context["show_cancelled_quotations"] = show_cancelled_quotations
        context["show_cancelled_invoices"] = show_cancelled_invoices
        has_archived_quotations = False
        has_archived_invoices = False
        has_cancelled_quotations = False
        has_cancelled_invoices = False
        context["hidden_quotation_count"] = 0
        context["hidden_invoice_count"] = 0
        if can_view_quotations:
            summary = build_deal_quotation_summary(
                deal, include_cost=can_view_cost_flag, user=self.request.user
            )
            context["quotation_summary"] = summary
            context["hidden_quotation_count"] = summary.hidden_count
            has_archived_quotations = any(q.is_archived for q in summary.quotations)
            has_cancelled_quotations = any(
                q.status == QuotationStatus.CANCELLED
                and (show_archived_docs or not q.is_archived)
                for q in summary.quotations
            )
            deal_quotations = [
                q
                for q in summary.quotations
                if (show_archived_docs or not q.is_archived)
                and (show_cancelled_quotations or q.status != QuotationStatus.CANCELLED)
            ]
            editable_q_ids = editable_document_ids_for(
                self.request.user, deal_quotations, "quotations.change_quotation"
            )
            for q in deal_quotations:
                q.can_edit_row = (
                    not q.is_archived
                    and q.status == QuotationStatus.DRAFT
                    and q.pk in editable_q_ids
                )
                q.can_create_invoice_row = can_create_invoice_from_quotation(
                    self.request.user, q
                )
            context["deal_quotations"] = deal_quotations
            context["has_non_jpy_won_quotations"] = any(
                wt.currency != "JPY" for wt in summary.won_totals
            )
        else:
            context["deal_quotations"] = []
            context["has_non_jpy_won_quotations"] = False
        context["has_cancelled_quotations"] = has_cancelled_quotations
        if can_view_invoices:
            inv_summary = build_deal_invoice_summary(
                deal,
                include_won_comparison=can_view_quotations,
                user=self.request.user,
            )
            context["invoice_summary"] = inv_summary
            context["hidden_invoice_count"] = inv_summary.hidden_count
            has_archived_invoices = any(inv.is_archived for inv in inv_summary.invoices)
            has_cancelled_invoices = any(
                inv.status == InvoiceStatus.CANCELLED
                and (show_archived_docs or not inv.is_archived)
                for inv in inv_summary.invoices
            )
            deal_invoices = [
                inv
                for inv in inv_summary.invoices
                if (show_archived_docs or not inv.is_archived)
                and (show_cancelled_invoices or inv.status != InvoiceStatus.CANCELLED)
            ]
            editable_inv_ids = editable_document_ids_for(
                self.request.user, deal_invoices, "quotations.change_invoice"
            )
            for inv in deal_invoices:
                inv.can_edit_row = (
                    not inv.is_archived
                    and inv.status == InvoiceStatus.DRAFT
                    and inv.pk in editable_inv_ids
                )
            context["deal_invoices"] = deal_invoices
        else:
            context["deal_invoices"] = []
        context["has_archived_docs"] = has_archived_quotations or has_archived_invoices
        context["has_cancelled_invoices"] = has_cancelled_invoices
        show_apply_quotation_amount = False
        if context["can_edit_deal"] and not deal.is_archived:
            q_summary_for_amount = build_deal_quotation_summary(
                deal, include_cost=False
            )
            jpy_wt = next(
                (wt for wt in q_summary_for_amount.won_totals if wt.currency == "JPY"),
                None,
            )
            expected_jpy_amount = int(jpy_wt.subtotal) if jpy_wt is not None else 0
            if deal.amount is None:
                show_apply_quotation_amount = jpy_wt is not None
            else:
                show_apply_quotation_amount = int(deal.amount) != expected_jpy_amount
        context["show_apply_quotation_amount"] = show_apply_quotation_amount
        from attachments.forms import AttachmentUploadForm

        context["attachment_form"] = AttachmentUploadForm()
        if "back" in kwargs:
            context["back"] = kwargs["back"]
        else:
            back = BackNavigator(self.request)
            back.push_current(title=f"案件: {deal.name}", keys=["page"])
            context["back"] = back
        context["active_menu"] = "deals:deal_list"
        return context


class DealCreateView(LoginRequiredMixin, PermissionRequiredMixin, CreateView):
    """案件新規作成画面（仕様書 v1.5 §2.1）。"""

    model = Deal
    form_class = DealCreateForm
    template_name = "deals/deal_form.html"
    permission_required = "deals.add_deal"

    def _validate_source_campaign_access(self):
        from mailings.models import Campaign
        from mailings.services.permissions import can_view_campaign

        source_campaign_id = (
            self.request.POST.get("source_campaign")
            or self.request.GET.get("source_campaign")
            or self.request.GET.get("campaign")
        )
        if source_campaign_id:
            try:
                campaign = Campaign.objects.filter(pk=source_campaign_id).first()
            except Exception:
                campaign = None
            if campaign is not None and (
                campaign.is_archived or not can_view_campaign(self.request.user, campaign)
            ):
                raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")

    def get(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        initial["owner"] = self.request.user
        company_id = self.request.GET.get("company_id") or self.request.GET.get("company")
        person_id = self.request.GET.get("person") or self.request.GET.get("person_id")
        if person_id:
            try:
                person = (
                    Person.objects.visible_for(self.request.user)
                    .select_related("primary_contact__company")
                    .filter(pk=person_id)
                    .first()
                )
                if person:
                    if not company_id and person.primary_contact and person.primary_contact.company_id:
                        company_id = str(person.primary_contact.company_id)
            except Exception:
                pass
        if company_id:
            initial["company"] = company_id
        lead_source = self.request.GET.get("lead_source")
        if lead_source:
            initial["lead_source"] = lead_source
        source_campaign = self.request.GET.get("source_campaign") or self.request.GET.get("campaign")
        if source_campaign:
            initial["source_campaign"] = source_campaign
            if not lead_source:
                initial["lead_source"] = Deal.LeadSource.CAMPAIGN
        return initial

    def get_success_url(self):
        url = reverse("deals:deal_persons_manage", kwargs={"pk": self.object.pk}) + "?wizard=1"
        raw_back = self.request.GET.get(BackNavigator.PARAM_NAME) or self.request.POST.get(BackNavigator.PARAM_NAME)
        if raw_back:
            from urllib.parse import quote
            url += f"&{BackNavigator.PARAM_NAME}={quote(raw_back)}"
        return url

    @transaction.atomic
    def form_valid(self, form):
        from permissions.services import AccessListService

        deal = form.save(commit=False)
        editable_ids = set(AccessListService.editable_deal_list_ids(self.request.user))
        if deal.deal_list_id not in editable_ids:
            raise PermissionDenied("選択した案件リストへの編集権限がありません。")
        deal.created_by = self.request.user
        deal.updated_by = self.request.user
        if not deal.owner_id:
            deal.owner = self.request.user

        person_id = self.request.POST.get("person") or self.request.GET.get("person") or self.request.GET.get("person_id")
        person_obj = None
        if person_id:
            try:
                person_obj = (
                    Person.objects.visible_for(self.request.user)
                    .select_related("primary_contact__company")
                    .filter(pk=person_id)
                    .first()
                )
            except Exception:
                pass

        if person_obj:
            if not deal.company_id and person_obj.primary_contact and person_obj.primary_contact.company_id:
                deal.company = person_obj.primary_contact.company

        if person_obj and person_obj.status == Person.Status.ACTIVE:
            deal = create_deal_with_primary_person(
                deal,
                person_obj,
                self.request.user,
                role=PersonRole.CONTACT_WINDOW,
            )
        else:
            deal.save()
        self.object = deal

        ActionLog.record(
            user=self.request.user,
            action="deal_created",
            content_object=deal,
            data={
                "name": deal.name,
                "deal_id": str(deal.id),
                "deal_list_id": str(deal.deal_list_id),
            },
        )
        # ウィザード進行中は都度メッセージを抑制（最終ステップ完了時に詳細画面で発行）
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_create"] = True
        context["has_editable_deal_lists"] = getattr(
            context["form"], "has_editable_deal_lists", True
        )
        context["back"] = BackNavigator(self.request)
        context["active_menu"] = "deals:deal_list"
        company_val = self.request.POST.get("company") or self.request.GET.get("company") or self.request.GET.get("company_id")
        person_val = self.request.POST.get("person") or self.request.GET.get("person") or self.request.GET.get("person_id")
        if person_val:
            try:
                selected_person = Person.objects.select_related("primary_contact__company").filter(pk=person_val).first()
                if selected_person:
                    context["selected_person"] = selected_person
                    if not company_val and selected_person.primary_contact and selected_person.primary_contact.company:
                        company_val = str(selected_person.primary_contact.company_id)
            except Exception:
                pass
        if company_val:
            try:
                context["selected_company"] = Company.objects.filter(pk=company_val).first()
            except Exception:
                pass
        return context


class DealUpdateView(LoginRequiredMixin, PermissionRequiredMixin, UpdateView):
    """案件通常編集画面（仕様書 v1.5 §2.6, §0.15）。"""

    model = Deal
    form_class = DealUpdateForm
    template_name = "deals/deal_form.html"
    permission_required = "deals.change_deal"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        source_campaign_id = (request.POST.get("source_campaign") or "").strip()
        if (
            source_campaign_id
            and str(self.object.source_campaign_id or "") != source_campaign_id
        ):
            from mailings.models import Campaign
            from mailings.services.permissions import can_view_campaign

            try:
                campaign = Campaign.objects.filter(pk=source_campaign_id).first()
            except Exception:
                campaign = None
            if campaign is not None and (
                campaign.is_archived or not can_view_campaign(request.user, campaign)
            ):
                raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")
        return super().post(request, *args, **kwargs)

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if not can_edit_deal(self.request.user, obj):
            raise PermissionDenied
        return obj

    def get_success_url(self):
        url = reverse("deals:deal_detail", kwargs={"pk": self.object.pk})
        back = BackNavigator(self.request)
        return back.append_url(url)

    @transaction.atomic
    def form_valid(self, form):
        try:
            locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=self.object.pk)
            ensure_not_archived(locked_deal)
        except ValidationError as exc:
            messages.error(self.request, format_validation_error(exc))
            return redirect(_get_safe_deal_redirect_url(self.request, self.object))
        deal = form.save(commit=False)
        deal.updated_by = self.request.user
        deal.save()
        ActionLog.record(
            user=self.request.user,
            action="deal_updated",
            content_object=deal,
            data={"name": deal.name, "deal_id": str(deal.id)},
        )
        is_wizard = (self.request.GET.get("wizard") == "1" or self.request.POST.get("wizard") == "1")
        if not is_wizard:
            messages.success(self.request, f"案件「{deal.name}」を更新しました。")
        if is_wizard:
            url = reverse("deals:deal_persons_manage", kwargs={"pk": deal.pk}) + "?wizard=1"
            raw_back = self.request.POST.get(BackNavigator.PARAM_NAME) or self.request.GET.get(BackNavigator.PARAM_NAME)
            if raw_back:
                from urllib.parse import quote
                url += f"&{BackNavigator.PARAM_NAME}={quote(raw_back)}"
            return redirect(url)
        self.object = deal
        return redirect(self.get_success_url())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["is_create"] = False
        context["is_wizard"] = (self.request.GET.get("wizard") == "1" or self.request.POST.get("wizard") == "1")
        context["back"] = BackNavigator(self.request)
        context["active_menu"] = "deals:deal_list"
        company_val = self.request.POST.get("company")
        if company_val:
            try:
                context["selected_company"] = Company.objects.filter(pk=company_val).first()
            except Exception:
                pass
        elif self.object and self.object.company:
            context["selected_company"] = self.object.company
        return context


class CompanySearchView(LoginRequiredMixin, UserPassesTestMixin, View):
    """案件フォーム用会社検索エンドポイント（JSON返却）。

    会社を見られる人か、案件フォームを使える人（案件の作成・編集権限）だけが呼べる。
    """

    def test_func(self):
        u = self.request.user
        return (
            u.has_perm("companies.view_company")
            or u.has_perm("deals.add_deal")
            or u.has_perm("deals.change_deal")
        )

    def get(self, request, *args, **kwargs):
        q = request.GET.get("q", "").strip()
        qs = Company.objects.exclude(status=Company.Status.MERGED)
        if q:
            qs = qs.filter(
                Q(organization__icontains=q)
                | Q(domain__icontains=q)
                | Q(address__icontains=q)
            )
        qs = qs.order_by("organization")[:30]
        results = [
            {
                "id": str(c.id),
                "organization": c.organization,
                "domain": c.domain or "",
                "address": c.address or "",
            }
            for c in qs
        ]
        return JsonResponse({"results": results})


class DealCloseView(LoginRequiredMixin, PermissionRequiredMixin, FormView):
    """案件クローズ（受注/失注）画面（仕様書 v1.5 §2.5）。"""

    form_class = DealCloseForm
    template_name = "deals/deal_close.html"
    permission_required = "deals.change_deal"

    def dispatch(self, request, *args, **kwargs):
        self.deal = get_object_or_404(Deal, pk=kwargs["pk"])
        if not can_edit_deal(request.user, self.deal):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        stage = form.cleaned_data["stage"]
        closed_at = form.cleaned_data["closed_at"]
        lost_reason = form.cleaned_data["lost_reason"]
        try:
            close_deal(
                deal=self.deal,
                stage=stage,
                user=self.request.user,
                closed_at=closed_at,
                lost_reason=lost_reason,
            )
        except (ValidationError, ValueError) as exc:
            messages.error(self.request, format_validation_error(exc))
            return redirect(_get_safe_deal_redirect_url(self.request, self.deal))
        messages.success(
            self.request,
            f"案件「{self.deal.name}」を「{self.deal.get_stage_display()}」に更新しました。",
        )
        url = reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})
        back = BackNavigator(self.request)
        return redirect(back.append_url(url))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["deal"] = self.deal
        context["back"] = BackNavigator(self.request)
        context["active_menu"] = "deals:deal_list"
        return context


class DealReassignOwnerView(LoginRequiredMixin, FormView):
    """案件担当者（owner）付け替え画面（仕様書 v1.5 §2.6）。"""

    form_class = DealReassignOwnerForm
    template_name = "deals/deal_reassign_owner.html"

    def dispatch(self, request, *args, **kwargs):
        self.deal = get_object_or_404(Deal.objects.select_related("deal_list"), pk=kwargs["pk"])
        if self.deal.is_archived or not can_reassign_deal_owner(request.user, self.deal):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def _validate_source_campaign_access(self):
        from mailings.models import Campaign
        from mailings.services.permissions import can_view_campaign

        source_campaign_id = (
            self.request.POST.get("source_campaign")
            or self.request.GET.get("source_campaign")
            or self.request.GET.get("campaign")
        )
        if source_campaign_id:
            try:
                campaign = Campaign.objects.filter(pk=source_campaign_id).first()
            except Exception:
                campaign = None
            if campaign is not None and (
                campaign.is_archived or not can_view_campaign(self.request.user, campaign)
            ):
                raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")

    def get(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["deal"] = self.deal
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        if self.deal.owner:
            initial["new_owner"] = self.deal.owner
        return initial

    def form_valid(self, form):
        new_owner = form.cleaned_data["new_owner"]
        try:
            reassign_deal_owner(
                deal=self.deal,
                new_owner=new_owner,
                user=self.request.user,
            )
        except ValidationError as exc:
            messages.error(self.request, format_validation_error(exc))
            return redirect(_get_safe_deal_redirect_url(self.request, self.deal))
        messages.success(
            self.request,
            f"案件「{self.deal.name}」の案件オーナーを「{new_owner}」に変更しました。",
        )
        url = reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})
        back = BackNavigator(self.request)
        return redirect(back.append_url(url))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["deal"] = self.deal
        context["back"] = BackNavigator(self.request)
        context["active_menu"] = "deals:deal_list"

        q = self.request.GET.get("q", "").strip()
        if q:
            from permissions.migration_audit import eligible_active_user_q

            User = get_user_model()
            allowed_editor_ids = AccessListService.deal_list_editor_user_ids(
                self.deal.deal_list
            )
            user_qs = (
                User.objects.filter(eligible_active_user_q(), pk__in=allowed_editor_ids)
                .select_related("person__primary_contact")
                .order_by("username")
            )
            user_qs = list(
                user_qs.filter(
                    Q(username__icontains=q)
                    | Q(first_name__icontains=q)
                    | Q(last_name__icontains=q)
                    | Q(email__icontains=q)
                    | Q(person__primary_contact__full_name__icontains=q)
                    | Q(person__primary_contact__last_name__icontains=q)
                    | Q(person__primary_contact__first_name__icontains=q)
                    | Q(person__contact__full_name__icontains=q)
                    | Q(person__contact__last_name__icontains=q)
                    | Q(person__contact__first_name__icontains=q)
                ).distinct()[:50]
            )
        else:
            user_qs = []

        context["candidate_users"] = user_qs
        context["current_q"] = q
        return context


class DealReassignListView(LoginRequiredMixin, FormView):
    """案件の所属案件リスト付け替え画面（ACL §4.5 / §4.10）。"""

    form_class = DealReassignListForm
    template_name = "deals/deal_reassign_list.html"

    def dispatch(self, request, *args, **kwargs):
        self.deal = get_object_or_404(
            Deal.objects.select_related("deal_list", "deal_list__access_list"),
            pk=kwargs["pk"],
        )
        if not can_reassign_deal_list(request.user, self.deal):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def _validate_source_campaign_access(self):
        from mailings.models import Campaign
        from mailings.services.permissions import can_view_campaign

        source_campaign_id = (
            self.request.POST.get("source_campaign")
            or self.request.GET.get("source_campaign")
            or self.request.GET.get("campaign")
        )
        if source_campaign_id:
            try:
                campaign = Campaign.objects.filter(pk=source_campaign_id).first()
            except Exception:
                campaign = None
            if campaign is not None and (
                campaign.is_archived or not can_view_campaign(self.request.user, campaign)
            ):
                raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")

    def get(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        kwargs["deal"] = self.deal
        return kwargs

    def form_valid(self, form):
        new_deal_list = form.cleaned_data["new_deal_list"]
        try:
            reassign_deal_list(
                deal=self.deal,
                new_deal_list=new_deal_list,
                user=self.request.user,
            )
        except ValidationError as exc:
            messages.error(self.request, format_validation_error(exc))
            return redirect(_get_safe_deal_redirect_url(self.request, self.deal))
        messages.success(
            self.request,
            f"案件「{self.deal.name}」の案件リストを「{new_deal_list.name}」に変更しました。",
        )
        url = reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})
        back = BackNavigator(self.request)
        return redirect(back.append_url(url))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        non_linked_quotation_count = self.deal.quotations.filter(
            quotation_list__isnull=False
        ).count()
        non_linked_invoice_count = self.deal.invoices.filter(
            quotation_list__isnull=False
        ).count()
        context["deal"] = self.deal
        context["non_linked_quotation_count"] = non_linked_quotation_count
        context["non_linked_invoice_count"] = non_linked_invoice_count
        context["non_linked_document_total"] = (
            non_linked_quotation_count + non_linked_invoice_count
        )
        context["deal_list_pref_map"] = AccessListService.get_deal_list_pref_map(
            self.request.user
        )
        context["back"] = BackNavigator(self.request)
        context["fallback_detail_url"] = reverse(
            "deals:deal_detail", kwargs={"pk": self.deal.pk}
        )
        context["active_menu"] = "deals:deal_list"
        return context


class DealReassignPrimaryPersonView(LoginRequiredMixin, FormView):
    """案件主担当者（相手方Person）付け替え画面（仕様書 v1.5 §2.6.1）。"""

    form_class = DealReassignPrimaryPersonForm
    template_name = "deals/deal_reassign_primary_person.html"

    def dispatch(self, request, *args, **kwargs):
        self.deal = get_object_or_404(Deal, pk=kwargs["pk"])
        if not can_reassign_deal_primary_person(request.user, self.deal):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def _validate_source_campaign_access(self):
        from mailings.models import Campaign
        from mailings.services.permissions import can_view_campaign

        source_campaign_id = (
            self.request.POST.get("source_campaign")
            or self.request.GET.get("source_campaign")
            or self.request.GET.get("campaign")
        )
        if source_campaign_id:
            try:
                campaign = Campaign.objects.filter(pk=source_campaign_id).first()
            except Exception:
                campaign = None
            if campaign is not None and (
                campaign.is_archived or not can_view_campaign(self.request.user, campaign)
            ):
                raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")

    def get(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self._validate_source_campaign_access()
        return super().post(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_initial(self):
        initial = super().get_initial()
        primary_partner = self.deal.primary_partner
        if primary_partner:
            initial["new_person"] = primary_partner
        return initial

    def form_valid(self, form):
        new_person = form.cleaned_data["new_person"]
        try:
            reassign_deal_primary_person(
                deal=self.deal,
                new_person=new_person,
                user=self.request.user,
            )
        except ValidationError as exc:
            messages.error(self.request, format_validation_error(exc))
            return redirect(_get_safe_deal_redirect_url(self.request, self.deal))
        messages.success(
            self.request,
            f"案件「{self.deal.name}」の相手方主担当者を「{new_person}」に変更しました。",
        )
        url = reverse("deals:deal_detail", kwargs={"pk": self.deal.pk})
        back = BackNavigator(self.request)
        return redirect(back.append_url(url))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["deal"] = self.deal
        context["back"] = BackNavigator(self.request)
        context["active_menu"] = "deals:deal_list"
        return context


class DealArchiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """案件アーカイブエンドポイント（POST 専用、仕様書 v1.5 §2.8, §7.1）。"""

    permission_required = "deals.change_deal"
    http_method_names = ["post"]

    def dispatch(self, request, *args, **kwargs):
        self.deal = get_object_or_404(Deal, pk=kwargs["pk"])
        if not can_archive_deal(request.user, self.deal):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        archive_deal(self.deal, user=request.user)
        messages.success(request, f"案件「{self.deal.name}」をアーカイブしました。")
        return redirect(_get_safe_deal_redirect_url(request, self.deal))


class DealUnarchiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """案件アーカイブ解除エンドポイント（POST 専用）。"""

    permission_required = "deals.change_deal"
    http_method_names = ["post"]

    def dispatch(self, request, *args, **kwargs):
        self.deal = get_object_or_404(Deal, pk=kwargs["pk"])
        if not can_archive_deal(request.user, self.deal):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        unarchive_deal(self.deal, user=request.user)
        messages.success(request, f"案件「{self.deal.name}」のアーカイブを解除しました。")
        return redirect(_get_safe_deal_redirect_url(request, self.deal))


class DealAddPersonView(LoginRequiredMixin, View):
    """案件関係者（社外パーソン）追加。"""

    def post(self, request, pk):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        form = DealPersonForm(request.POST, deal=deal, user=request.user)
        if form.is_valid():
            try:
                person_rel = add_deal_person(
                    deal=deal,
                    person=form.cleaned_data["person"],
                    role=form.cleaned_data["role"],
                    memo=form.cleaned_data["memo"],
                )
                if not _is_wizard_request(request):
                    messages.success(request, f"関係者「{person_rel.person}」を追加しました。")
            except Exception as e:
                messages.error(request, f"関係者の追加に失敗しました: {format_validation_error(e)}")
        else:
            non_field = form.non_field_errors()
            messages.error(
                request,
                non_field[0] if non_field else "入力内容をご確認ください。",
            )
        return redirect(
            resolve_safe_next_url(request, reverse("deals:deal_detail", kwargs={"pk": deal.pk}))
        )


class DealDeletePersonView(LoginRequiredMixin, View):
    """案件関係者（社外パーソン）削除。"""

    def post(self, request, pk, person_rel_id):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        rel = get_object_or_404(DealPerson, pk=person_rel_id, deal=deal)
        try:
            delete_deal_person(rel, request.user)
            if not _is_wizard_request(request):
                messages.success(request, "関係者を解除しました。")
        except (ValidationError, ValueError) as e:
            messages.error(request, format_validation_error(e))
        return redirect(
            resolve_safe_next_url(request, reverse("deals:deal_detail", kwargs={"pk": deal.pk}))
        )


class DealAddUserView(LoginRequiredMixin, View):
    """案件担当者（社内ユーザー）追加。"""

    def post(self, request, pk):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        form = DealUserForm(request.POST)
        if form.is_valid():
            user_rel = form.save(commit=False)
            user_rel.deal = deal
            try:
                with transaction.atomic():
                    locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
                    ensure_not_archived(locked_deal)
                    if not AccessListService.can_add_deal_participant(locked_deal, user_rel.user):
                        raise ValidationError(
                            "この案件リストの閲覧権限がないため追加できません。リストの管理者にACLへの追加を依頼してください。"
                        )
                    user_rel.deal = locked_deal
                    user_rel.full_clean()
                    user_rel.save()
                if not _is_wizard_request(request):
                    messages.success(request, f"案件関係者（社内）「{user_rel.user}」を追加しました。")
            except Exception as e:
                messages.error(request, f"案件関係者（社内）の追加に失敗しました: {format_validation_error(e)}")
        else:
            messages.error(request, "入力内容をご確認ください。")
        return redirect(
            resolve_safe_next_url(request, reverse("deals:deal_detail", kwargs={"pk": deal.pk}))
        )


class DealDeleteUserView(LoginRequiredMixin, View):
    """案件担当者（社内ユーザー）削除。"""

    def post(self, request, pk, user_rel_id):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        try:
            with transaction.atomic():
                locked_deal = Deal.objects.select_for_update(of=("self",)).get(pk=deal.pk)
                ensure_not_archived(locked_deal)
                rel = get_object_or_404(DealUser, pk=user_rel_id, deal=locked_deal)
                rel.delete()
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
            return redirect(_get_safe_deal_redirect_url(request, deal))
        if not _is_wizard_request(request):
            messages.success(request, "案件関係者（社内）を解除しました。")
        return redirect(
            resolve_safe_next_url(request, reverse("deals:deal_detail", kwargs={"pk": deal.pk}))
        )


class DealPersonManageView(LoginRequiredMixin, View):
    """社外関係者管理画面（指示書 v1.7）。"""

    def get(self, request, pk):
        deal = get_object_or_404(
            Deal.objects.select_related("company", "owner"),
            pk=pk,
        )
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied

        raw_deal_persons = list(
            deal.deal_persons.select_related(
                "person__primary_contact__company",
            ).all()
        )
        grouped_deal_persons = group_persons_for_display(raw_deal_persons)

        existing_person_ids = {dp.person_id for dp in raw_deal_persons}

        q = request.GET.get("q", "").strip()
        is_searched = bool(q)
        if is_searched:
            person_qs = (
                Person.objects.visible_for(request.user)
                .filter(status=Person.Status.ACTIVE)
                .exclude(id__in=existing_person_ids)
                .select_related("primary_contact__company")
                .filter(
                    Q(primary_contact__first_name__icontains=q)
                    | Q(primary_contact__last_name__icontains=q)
                    | Q(primary_contact__company__organization__icontains=q)
                    | Q(primary_contact__organization__icontains=q)
                    | Q(primary_contact__title__icontains=q)
                    | Q(primary_contact__email__icontains=q)
                )
                .distinct()[:50]
            )
        else:
            person_qs = Person.objects.none()

        back = BackNavigator(request)
        deal_detail_url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        is_wizard = request.GET.get("wizard") == "1"
        if not is_wizard:
            back.push_current(title=f"案件関係者（社外）管理: {deal.name}", keys=["q"])
        else:
            back.push_current(title=f"案件関係者（社外）: {deal.name}", keys=["wizard", "q"])

        is_edit_mode = request.GET.get("edit") == "1"

        return render(
            request,
            "deals/deal_persons_manage.html",
            {
                "deal": deal,
                "deal_persons": grouped_deal_persons,
                "raw_deal_persons": raw_deal_persons,
                "candidate_persons": person_qs,
                "current_q": q,
                "q": q,
                "is_searched": is_searched,
                "is_edit_mode": is_edit_mode,
                "is_wizard": is_wizard,
                "person_roles": PersonRole.choices,
                "back": back,
                "deal_detail_url": deal_detail_url,
                "active_menu": "deals:deal_list",
            },
        )

    def post(self, request, pk):
        """社外関係者の一括更新（バッチアップデート）。"""
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        try:
            ensure_deal_not_archived(deal)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect(_get_safe_deal_redirect_url(request, deal))

        deal_persons = deal.deal_persons.all()
        updated_count = 0
        with transaction.atomic():
            for dp in deal_persons:
                exists_key = f"person_{dp.id}_exists"
                if exists_key not in request.POST:
                    continue
                role_key = f"person_{dp.id}_role"
                memo_key = f"person_{dp.id}_memo"

                if role_key in request.POST:
                    new_role = request.POST.get(role_key)
                    if new_role in dict(PersonRole.choices):
                        dp.role = new_role

                if memo_key in request.POST:
                    dp.memo = request.POST.get(memo_key, "").strip()

                dp.full_clean()
                dp.save()
                updated_count += 1

        if not _is_wizard_request(request):
            messages.success(request, f"案件関係者（社外）の情報を一括更新しました（{updated_count}件）。")
        redirect_url = reverse("deals:deal_persons_manage", kwargs={"pk": deal.pk})
        params = []
        if request.POST.get("wizard") == "1" or request.GET.get("wizard") == "1":
            params.append("wizard=1")
        q = request.POST.get("q", "").strip()
        if q:
            params.append(f"q={q}")
        raw_back = request.POST.get(BackNavigator.PARAM_NAME) or request.GET.get(BackNavigator.PARAM_NAME)
        if raw_back:
            from urllib.parse import quote
            params.append(f"{BackNavigator.PARAM_NAME}={quote(raw_back)}")
        if params:
            redirect_url += "?" + "&".join(params)
        return redirect(redirect_url)


class DealUserManageView(LoginRequiredMixin, View):
    """社内担当者管理画面（指示書 v1.7）。"""

    def get(self, request, pk):
        deal = get_object_or_404(
            Deal.objects.select_related("company", "owner"),
            pk=pk,
        )
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied

        deal_users = deal.deal_users.select_related("user", "user__person__primary_contact").all()

        existing_user_ids = set(deal_users.values_list("user_id", flat=True))

        User = get_user_model()

        q = request.GET.get("q", "").strip()
        is_searched = bool(q)
        allowed_viewer_ids = AccessListService.deal_list_viewer_user_ids(deal.deal_list)
        if is_searched:
            from permissions.migration_audit import eligible_active_user_q

            user_qs = (
                User.objects.filter(eligible_active_user_q(), pk__in=allowed_viewer_ids)
                .exclude(id__in=existing_user_ids)
                .select_related("person__primary_contact")
                .order_by("username")
                .filter(
                    Q(username__icontains=q)
                    | Q(first_name__icontains=q)
                    | Q(last_name__icontains=q)
                    | Q(email__icontains=q)
                    | Q(person__primary_contact__full_name__icontains=q)
                    | Q(person__primary_contact__last_name__icontains=q)
                    | Q(person__primary_contact__first_name__icontains=q)
                    | Q(person__contact__full_name__icontains=q)
                    | Q(person__contact__last_name__icontains=q)
                    | Q(person__contact__first_name__icontains=q)
                )
                .distinct()[:50]
            )
        else:
            user_qs = User.objects.none()

        acl_admins = AccessListService.get_deal_list_acl_admins(deal.deal_list)

        back = BackNavigator(request)
        deal_detail_url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        is_wizard = request.GET.get("wizard") == "1"
        if not is_wizard:
            back.push_current(title=f"案件関係者（社内）管理: {deal.name}", keys=["q"])
        else:
            back.push_current(title=f"案件関係者（社内）: {deal.name}", keys=["wizard", "q"])

        is_edit_mode = request.GET.get("edit") == "1"

        return render(
            request,
            "deals/deal_users_manage.html",
            {
                "deal": deal,
                "deal_users": deal_users,
                "candidate_users": user_qs,
                "acl_admins": acl_admins,
                "current_q": q,
                "q": q,
                "is_searched": is_searched,
                "is_edit_mode": is_edit_mode,
                "is_wizard": is_wizard,
                "user_roles": UserRole.choices,
                "back": back,
                "deal_detail_url": deal_detail_url,
                "active_menu": "deals:deal_list",
            },
        )

    def post(self, request, pk):
        """社内担当者の一括更新（バッチアップデート）。"""
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        try:
            ensure_deal_not_archived(deal)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect(_get_safe_deal_redirect_url(request, deal))

        deal_users = deal.deal_users.all()
        updated_count = 0
        with transaction.atomic():
            for du in deal_users:
                exists_key = f"user_{du.id}_exists"
                if exists_key not in request.POST:
                    continue
                role_key = f"user_{du.id}_role"
                can_edit_key = f"user_{du.id}_can_edit"
                memo_key = f"user_{du.id}_memo"

                if role_key in request.POST:
                    new_role = request.POST.get(role_key)
                    if new_role in dict(UserRole.choices):
                        du.role = new_role

                du.can_edit = (can_edit_key in request.POST)

                if memo_key in request.POST:
                    du.memo = request.POST.get(memo_key, "").strip()

                du.full_clean()
                du.save()
                updated_count += 1

        if not _is_wizard_request(request):
            messages.success(request, f"案件関係者（社内）の情報を一括更新しました（{updated_count}件）。")
        redirect_url = reverse("deals:deal_users_manage", kwargs={"pk": deal.pk})
        params = []
        if request.POST.get("wizard") == "1" or request.GET.get("wizard") == "1":
            params.append("wizard=1")
        q = request.POST.get("q", "").strip()
        if q:
            params.append(f"q={q}")
        raw_back = request.POST.get(BackNavigator.PARAM_NAME) or request.GET.get(BackNavigator.PARAM_NAME)
        if raw_back:
            from urllib.parse import quote
            params.append(f"{BackNavigator.PARAM_NAME}={quote(raw_back)}")
        if params:
            redirect_url += "?" + "&".join(params)
        return redirect(redirect_url)


class DealMembersView(LoginRequiredMixin, View):
    """案件関係者設定画面（ウィザード対応）。"""

    def get(self, request, pk):
        deal = get_object_or_404(
            Deal.objects.select_related("company", "owner"),
            pk=pk,
        )
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied

        raw_member_persons = list(
            deal.deal_persons.select_related(
                "person__primary_contact__company",
            ).all()
        )
        grouped_member_persons = group_persons_for_display(raw_member_persons)

        existing_person_ids = {dp.person_id for dp in raw_member_persons}

        q = request.GET.get("q", "").strip()
        is_searched = bool(q)
        if is_searched:
            person_qs = (
                Person.objects.visible_for(request.user)
                .filter(status=Person.Status.ACTIVE)
                .exclude(id__in=existing_person_ids)
                .select_related("primary_contact__company")
                .filter(
                    Q(primary_contact__first_name__icontains=q)
                    | Q(primary_contact__last_name__icontains=q)
                    | Q(primary_contact__company__organization__icontains=q)
                    | Q(primary_contact__organization__icontains=q)
                    | Q(primary_contact__title__icontains=q)
                    | Q(primary_contact__email__icontains=q)
                )
                .distinct()[:50]
            )
        else:
            person_qs = Person.objects.none()

        back = BackNavigator(request)
        deal_detail_url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        is_wizard = request.GET.get("wizard") == "1"
        if not is_wizard:
            back.push_current(title=f"関係者管理: {deal.name}", keys=["q"])

        is_edit_mode = request.GET.get("edit") == "1"

        return render(
            request,
            "deals/deal_members.html",
            {
                "deal": deal,
                "deal_persons": grouped_member_persons,
                "raw_deal_persons": raw_member_persons,
                "candidate_persons": person_qs,
                "current_q": q,
                "q": q,
                "is_searched": is_searched,
                "is_edit_mode": is_edit_mode,
                "is_wizard": is_wizard,
                "person_roles": PersonRole.choices,
                "back": back,
                "deal_detail_url": deal_detail_url,
                "active_menu": "deals:deal_list",
            },
        )

    def post(self, request, pk):
        """社外関係者の一括更新（バッチアップデート）。"""
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        try:
            ensure_deal_not_archived(deal)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect(_get_safe_deal_redirect_url(request, deal))

        deal_persons = deal.deal_persons.all()
        updated_count = 0
        with transaction.atomic():
            for dp in deal_persons:
                exists_key = f"person_{dp.id}_exists"
                if exists_key not in request.POST:
                    continue
                role_key = f"person_{dp.id}_role"
                memo_key = f"person_{dp.id}_memo"

                if role_key in request.POST:
                    new_role = request.POST.get(role_key)
                    if new_role in dict(PersonRole.choices):
                        dp.role = new_role

                if memo_key in request.POST:
                    dp.memo = request.POST.get(memo_key, "").strip()

                dp.full_clean()
                dp.save()
                updated_count += 1

        if not _is_wizard_request(request):
            messages.success(request, f"案件関係者（社外）の情報を一括更新しました（{updated_count}件）。")
        redirect_url = reverse("deals:deal_members", kwargs={"pk": deal.pk})
        params = []
        if request.POST.get("wizard") == "1" or request.GET.get("wizard") == "1":
            params.append("wizard=1")
        q = request.POST.get("q", "").strip()
        if q:
            params.append(f"q={q}")
        raw_back = request.POST.get(BackNavigator.PARAM_NAME) or request.GET.get(BackNavigator.PARAM_NAME)
        if raw_back:
            from urllib.parse import quote
            params.append(f"{BackNavigator.PARAM_NAME}={quote(raw_back)}")
        if params:
            redirect_url += "?" + "&".join(params)
        return redirect(redirect_url)


class DealAttachmentManageView(LoginRequiredMixin, View):
    """案件添付ファイル管理画面（ウィザード Step 4 対応）。"""

    def get(self, request, pk):
        deal = get_object_or_404(
            Deal.objects.select_related("company", "owner"),
            pk=pk,
        )
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied

        attachments = list(deal.attachments.select_related("uploaded_by").all())
        can_edit = can_edit_deal(request.user, deal)
        for att in attachments:
            att.can_delete = not deal.is_archived and can_delete_attachment(
                request.user, att
            )

        back = BackNavigator(request)
        deal_detail_url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        back.push_current(title=f"添付ファイル: {deal.name}", keys=["page"])

        return render(
            request,
            "deals/deal_attachments_manage.html",
            {
                "deal": deal,
                "attachments": attachments,
                "can_edit": can_edit,
                "back": back,
                "deal_detail_url": deal_detail_url,
                "active_menu": "deals:deal_list",
            },
        )

    def post(self, request, pk):
        """案件添付ファイルのアップロード（ウィザード Step 4 対応）。"""
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        try:
            ensure_deal_not_archived(deal)
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            return redirect(_get_safe_deal_redirect_url(request, deal))

        files = request.FILES.getlist("files") or request.FILES.getlist("file")
        default_redirect = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        redirect_url = resolve_safe_next_url(request, default_redirect)

        # ファイルが選択されていない場合はそのまま完了・リダイレクト
        if not files:
            return redirect(redirect_url)

        if not request.user.has_perm("attachments.add_attachment"):
            raise PermissionDenied

        memo = request.POST.get("memo", "").strip()
        from attachments.views import MAX_ATTACHMENT_SIZE, BLOCKED_EXTENSIONS
        from attachments.models import Attachment
        from actionlogs.models import ActionLog
        from pathlib import Path

        errors = []
        for f in files:
            if f.size > MAX_ATTACHMENT_SIZE:
                errors.append(f"「{f.name}」: ファイルサイズは15MB以下にしてください。")
            ext = Path(f.name).suffix.lower()
            if ext in BLOCKED_EXTENSIONS:
                errors.append(f"「{f.name}」: このファイル形式はセキュリティ上の理由によりアップロードできません。")

        if errors:
            for error in errors:
                messages.error(request, error)
            return redirect(reverse("deals:deal_attachments_manage", kwargs={"pk": deal.pk}))

        created_attachments = []
        try:
            with transaction.atomic():
                for f in files:
                    attachment = Attachment(
                        file=f,
                        memo=memo,
                        uploaded_by=request.user,
                        original_filename=f.name,
                        deal=deal,
                    )
                    attachment.save()
                    created_attachments.append(attachment)

                    ActionLog.record(
                        user=request.user,
                        action="attachment_uploaded",
                        content_object=attachment,
                        data={
                            "original_filename": attachment.original_filename,
                            "target_type": "deal",
                            "target_id": str(deal.id),
                        },
                    )
        except Exception as e:
            messages.error(request, f"ファイルのアップロード中にエラーが発生しました: {format_validation_error(e)}")
            return redirect(reverse("deals:deal_attachments_manage", kwargs={"pk": deal.pk}))

        if len(created_attachments) == 1:
            messages.success(request, "ファイルをアップロードしました。")
        else:
            messages.success(request, f"{len(created_attachments)}件のファイルをアップロードしました。")

        return redirect(redirect_url)


def _get_safe_deal_redirect_url(request, deal: Deal) -> str:
    """案件連動操作後の安全なリダイレクト先を解決する。"""
    url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
    fallback = BackNavigator(request).append_url(url)
    return resolve_safe_next_url(request, fallback)


class DealChangeStageView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """オープンなステージ間の変更エンドポイント（見積書DB §11.1 / §16.1 #20）。"""

    permission_required = "deals.change_deal"

    def get(self, request, pk):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        return redirect(_get_safe_deal_redirect_url(request, deal))

    def post(self, request, pk):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        target_stage = (request.POST.get("stage") or "").strip()
        try:
            updated = change_deal_stage(deal, target_stage, request.user)
            messages.success(
                request,
                f"案件「{updated.name}」のステージを「{updated.get_stage_display()}」に変更しました。",
            )
        except (ValidationError, ValueError) as exc:
            msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            messages.error(request, msg)
        return redirect(_get_safe_deal_redirect_url(request, deal))


class DealApplyQuotationAmountView(LoginRequiredMixin, View):
    """円建て受注見積の税抜合計の案件金額反映エンドポイント。"""

    def post(self, request, pk):
        deal = get_object_or_404(Deal, pk=pk)
        if not can_edit_deal(request.user, deal):
            raise PermissionDenied
        try:
            updated = apply_won_quotations_to_deal_amount(deal, request.user)
            messages.success(
                request,
                f"円建ての受注見積の税抜合計 ¥{updated.amount:,} を案件金額に反映しました。",
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect(_get_safe_deal_redirect_url(request, deal))


