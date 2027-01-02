"""会社・パーソン・案件・見積書の共通検索画面（ウィザード・編集用）。"""

from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db.models import Q
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import ListView

from back_navigator.back_navigator import BackNavigator
from companies.models import Company
from deals.permissions import can_edit_deal, visible_deals_for
from persons.models import Person
from quotations.forms.quotations import get_selectable_deals_queryset
from quotations.permissions import (
    can_create_invoice_from_quotation,
    visible_quotations_for,
)


from common.urls import resolve_safe_next_url as _resolve_safe_next_url


def _append_param_to_url(base_url: str, param_name: str, value: str) -> str:
    parsed = urlparse(base_url)
    query_pairs = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != param_name
    ]
    query_pairs.append((param_name, value))
    new_query = urlencode(query_pairs)
    return urlunparse(
        (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment)
    )


class _BasePickerSearchView(LoginRequiredMixin, UserPassesTestMixin, ListView):
    """名前検索して選択行を呼び出し元 URL に戻す共通検索ビュー基底。"""

    template_name = "quotations/search/picker_list.html"
    context_object_name = "rows"
    paginate_by = 20
    page_title = "検索"
    search_placeholder = "名前で検索"
    default_param_name = "selected_id"
    table_headers: tuple[str, ...] = ()
    back_keys: list[str] = ["q", "next", "param", "page"]

    def get_param_name(self) -> str:
        raw = (self.request.GET.get("param") or "").strip()
        if raw and raw.replace("_", "").isalnum():
            return raw
        return self.default_param_name

    def get_next_url(self) -> str:
        return _resolve_safe_next_url(
            self.request, reverse("quotations:quotation_list")
        )

    def build_row_dict(self, obj, next_url: str, param_name: str) -> dict:
        raise NotImplementedError

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        next_url = self.get_next_url()
        param_name = self.get_param_name()
        rows = [
            self.build_row_dict(obj, next_url, param_name)
            for obj in context[self.context_object_name]
        ]

        back = BackNavigator(self.request)
        back.push_current(title=self.page_title, keys=self.back_keys)

        context["rows"] = rows
        context["back"] = back
        context["page_title"] = self.page_title
        context["search_placeholder"] = self.search_placeholder
        context["table_headers"] = self.table_headers
        context["current_q"] = (self.request.GET.get("q") or "").strip()
        context["next_url"] = next_url
        context["param_name"] = param_name
        context["extra_hidden_params"] = [
            (k, self.request.GET.get(k, ""))
            for k in ("require_edit", "exclude", "deal_id", "deal_none", "status")
            if self.request.GET.get(k)
        ]
        context["active_menu"] = "quotations:quotation_list"
        return context


class CompanyPickerView(_BasePickerSearchView):
    """会社検索画面（active のみ、§1 / Step 3a-2）。"""

    page_title = "会社を検索して選択"
    search_placeholder = "会社名・ドメイン・住所で検索"
    default_param_name = "company_id"
    table_headers = ("会社名", "ドメイン", "住所")

    def test_func(self):
        u = self.request.user
        return (
            u.has_perm("companies.view_company")
            or u.has_perm("quotations.view_quotation")
            or u.has_perm("quotations.add_quotation")
            or u.has_perm("quotations.change_quotation")
            or u.has_perm("quotations.view_invoice")
            or u.has_perm("quotations.add_invoice")
            or u.has_perm("quotations.change_invoice")
        )

    def get_queryset(self):
        qs = Company.objects.filter(status=Company.Status.ACTIVE)
        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(organization__icontains=q)
                | Q(domain__icontains=q)
                | Q(address__icontains=q)
            )
        return qs.order_by("organization", "id")

    def build_row_dict(self, obj: Company, next_url: str, param_name: str) -> dict:
        return {
            "select_url": _append_param_to_url(next_url, param_name, str(obj.pk)),
            "cells": [obj.organization, obj.domain or "-", obj.address or "-"],
        }


class PersonPickerView(_BasePickerSearchView):
    """パーソン検索画面（active のみ、§1 / Step 3a-2）。"""

    search_placeholder = "氏名・会社名・メールアドレスで検索"
    default_param_name = "person_id"
    table_headers = ("氏名", "所属会社", "部署・役職")
    back_keys = ["q", "next", "param", "company_id", "page"]

    @property
    def person_role_label(self) -> str:
        """選ぶ人の呼び名。請求書の画面から来たときは「請求先担当者」。"""
        path = urlparse(self.get_next_url()).path
        return "請求先担当者" if "/invoices/" in path else "相手先担当者"

    @property
    def page_title(self) -> str:
        return f"{self.person_role_label}を検索して選択"

    def test_func(self):
        u = self.request.user
        return (
            u.has_perm("persons.view_person")
            or u.has_perm("quotations.view_quotation")
            or u.has_perm("quotations.add_quotation")
            or u.has_perm("quotations.change_quotation")
            or u.has_perm("quotations.view_invoice")
            or u.has_perm("quotations.add_invoice")
            or u.has_perm("quotations.change_invoice")
        )

    def _get_filter_company(self) -> Company | None:
        raw_id = (self.request.GET.get("company_id") or "").strip()
        if not raw_id:
            return None
        comp = Company.objects.filter(pk=raw_id).first()
        if comp is None:
            return None
        surv = comp.get_surviving_company()
        if surv.status != Company.Status.ACTIVE:
            return None
        return surv

    def _get_merged_company_ids(self, root_company: Company) -> list:
        """統合元会社も含め、最終的に root_company に帰属する会社 ID 一覧を返す。"""
        ids = {root_company.pk}
        frontier = [root_company.pk]
        while frontier:
            children = list(
                Company.objects.filter(
                    status=Company.Status.MERGED,
                    merged_into_id__in=frontier,
                ).values_list("pk", flat=True)
            )
            new_ids = [cid for cid in children if cid not in ids]
            ids.update(new_ids)
            frontier = new_ids
        return list(ids)

    def get_queryset(self):
        qs = (
            Person.objects.visible_for(self.request.user)
            .filter(status=Person.Status.ACTIVE)
            .select_related("primary_contact__company")
        )
        filter_company = self._get_filter_company()
        if filter_company is not None:
            company_ids = self._get_merged_company_ids(filter_company)
            qs = qs.filter(primary_contact__company_id__in=company_ids)
        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(primary_contact__full_name__icontains=q)
                | Q(primary_contact__last_name__icontains=q)
                | Q(primary_contact__first_name__icontains=q)
                | Q(primary_contact__company__organization__icontains=q)
                | Q(primary_contact__organization__icontains=q)
                | Q(primary_contact__email__icontains=q)
            ).distinct()
        return qs.order_by("primary_contact__last_name", "primary_contact__first_name", "id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filter_company = self._get_filter_company()
        context["filter_company"] = filter_company
        context["person_role_label"] = self.person_role_label
        if filter_company is not None:
            context["extra_hidden_params"] = list(context["extra_hidden_params"]) + [
                ("company_id", str(filter_company.pk))
            ]
            clear_params = [
                (k, v)
                for k, v in self.request.GET.items()
                if k not in ("company_id", "page") and v != ""
            ]
            clear_query = urlencode(clear_params)
            base_url = reverse("quotations:search_persons")
            context["clear_company_filter_url"] = (
                f"{base_url}?{clear_query}" if clear_query else base_url
            )
        return context

    def build_row_dict(self, obj: Person, next_url: str, param_name: str) -> dict:
        c = obj.primary_contact
        company_name = "-"
        if c is not None:
            if c.company is not None:
                surv = c.company.get_surviving_company()
                if surv.status == Company.Status.ACTIVE:
                    company_name = surv.organization
            elif c.organization:
                company_name = c.organization
        dept_title = " / ".join(
            p for p in [getattr(c, "department", ""), getattr(c, "title", "")] if p
        )
        return {
            "select_url": _append_param_to_url(next_url, param_name, str(obj.pk)),
            "cells": [obj.display_name, company_name, dept_title or "-"],
        }


class DealPickerView(_BasePickerSearchView):
    """案件検索画面（visible_deals_for 準拠、アーカイブ除外）。"""

    page_title = "案件を検索して選択"
    search_placeholder = "案件名・会社名で検索"
    default_param_name = "deal_id"
    table_headers = ("案件名", "会社", "ステージ", "オーナー")
    back_keys = ["q", "next", "param", "require_edit", "exclude", "page"]

    def test_func(self):
        u = self.request.user
        return (
            u.has_perm("deals.view_deal")
            or u.has_perm("quotations.view_quotation")
            or u.has_perm("quotations.add_quotation")
            or u.has_perm("quotations.change_quotation")
            or u.has_perm("quotations.view_invoice")
            or u.has_perm("quotations.add_invoice")
            or u.has_perm("quotations.change_invoice")
            or u.has_perm("quotations.finalize_invoice")
        )

    def get_queryset(self):
        require_edit = self.request.GET.get("require_edit") == "1"
        exclude_id = (self.request.GET.get("exclude") or "").strip() or None
        qs = get_selectable_deals_queryset(
            self.request.user,
            require_edit=require_edit,
            exclude_deal_id=exclude_id,
        ).select_related("company", "owner")
        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q) | Q(company__organization__icontains=q)
            )
        return qs

    def build_row_dict(self, obj, next_url: str, param_name: str) -> dict:
        return {
            "select_url": _append_param_to_url(next_url, param_name, str(obj.pk)),
            "cells": [
                obj.name,
                obj.company.organization if obj.company_id else "-",
                obj.get_stage_display(),
                str(obj.owner) if obj.owner_id else "-",
            ],
        }


class QuotationPickerView(_BasePickerSearchView):
    """見積書検索画面（請求書作成時の参照見積書選択用、visible_quotations_for 準拠）。"""

    page_title = "見積書を検索して選択"
    search_placeholder = "見積番号・件名・会社名・案件名で検索"
    default_param_name = "quotation_id"
    table_headers = ("見積番号", "状態", "件名", "宛先", "案件")
    back_keys = ["q", "next", "param", "deal_id", "deal_none", "status", "for_invoice", "page"]

    def test_func(self):
        u = self.request.user
        return (
            u.has_perm("quotations.view_quotation")
            or u.has_perm("quotations.add_invoice")
        )

    def get_queryset(self):
        qs = visible_quotations_for(self.request.user).select_related(
            "deal", "deal__deal_list", "quotation_list", "company", "person__primary_contact"
        )
        status_filter = (self.request.GET.get("status") or "").strip()
        if status_filter:
            qs = qs.filter(status=status_filter)
        deal_id = (self.request.GET.get("deal_id") or "").strip()
        if deal_id:
            qs = qs.filter(deal_id=deal_id)
        elif self.request.GET.get("deal_none") == "1":
            qs = qs.filter(deal__isnull=True)

        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(number__icontains=q)
                | Q(title__icontains=q)
                | Q(company__organization__icontains=q)
                | Q(deal__name__icontains=q)
                | Q(recipient_name__icontains=q)
            )
        ordered = qs.order_by("-issued_on", "-created_at")
        if self.request.GET.get("for_invoice") == "1":
            return [
                obj for obj in ordered if can_create_invoice_from_quotation(self.request.user, obj)
            ]
        return ordered

    def build_row_dict(self, obj, next_url: str, param_name: str) -> dict:
        return {
            "select_url": _append_param_to_url(next_url, param_name, str(obj.pk)),
            "cells": [
                obj.display_number,
                obj.display_status,
                obj.title,
                obj.display_recipient or "-",
                obj.deal.name if obj.deal_id else "案件なし",
            ],
        }
