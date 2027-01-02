"""案件詳細の「案件オーナーの変更」と「案件リストの付け替え」の小窓。

開く（部分テンプレート）・探す（JSON）・保存する（JSON）をすべて AJAX で受ける。
画面ではないので、戻るの履歴（BackNavigator.push_current）には積まない。
保存できたら、小窓の JS が案件詳細を取り直して書き換える（押せるボタンも権限に合わせて変わる）。
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views import View

from common.archive import format_validation_error
from deals.forms import DealReassignListForm, DealReassignOwnerForm
from deals.member_services import search_owner_candidates
from deals.models import Deal
from deals.permissions import can_reassign_deal_list, can_reassign_deal_owner, can_view_deal
from deals.services import reassign_deal_list, reassign_deal_owner
from permissions.services import AccessListService

CANDIDATE_LIMIT = 50


def _check_source_campaign(request) -> None:
    """
    見られないキャンペーンが指定されていたら断る。

    [性質] 副作用あり（PermissionDenied を raise）
    """
    from mailings.models import Campaign
    from mailings.services.permissions import can_view_campaign

    source_campaign_id = (
        request.POST.get("source_campaign")
        or request.GET.get("source_campaign")
        or request.GET.get("campaign")
    )
    if not source_campaign_id:
        return
    try:
        campaign = Campaign.objects.filter(pk=source_campaign_id).first()
    except Exception:
        campaign = None
    if campaign is not None and (
        campaign.is_archived or not can_view_campaign(request.user, campaign)
    ):
        raise PermissionDenied("選択したキャンペーンを閲覧する権限がありません。")


def _error(errors, status=400) -> JsonResponse:
    return JsonResponse({"ok": False, "errors": errors}, status=status)


def _saved(request, deal_pk, message) -> JsonResponse:
    """保存できた返事。案件が見られなくなったときだけ、一覧へ移る。"""
    deal = Deal.objects.select_related("deal_list").get(pk=deal_pk)
    if not can_view_deal(request.user, deal):
        messages.success(request, message)
        return JsonResponse({"ok": True, "redirect": reverse("deals:deal_list")})
    return JsonResponse({"ok": True, "refresh": True, "message": message})


class _DealOwnerView(LoginRequiredMixin, View):
    """案件オーナーを変更できる人だけが、開く・探す・保存する（アーカイブ中は不可）。"""

    def get_deal(self, pk) -> Deal:
        deal = get_object_or_404(Deal.objects.select_related("deal_list", "owner"), pk=pk)
        if deal.is_archived or not can_reassign_deal_owner(self.request.user, deal):
            raise PermissionDenied
        _check_source_campaign(self.request)
        return deal


class DealOwnerModalView(_DealOwnerView):
    """GET：小窓の中身。POST：保存。"""

    def get(self, request, pk):
        deal = self.get_deal(pk)
        return render(
            request,
            "deals/_reassign_owner_modal_body.html",
            {
                "deal": deal,
                "save_url": reverse("deals:deal_reassign_owner_modal", args=[deal.pk]),
                "search_url": reverse("deals:deal_reassign_owner_modal_search", args=[deal.pk]),
            },
        )

    def post(self, request, pk):
        deal = self.get_deal(pk)
        form = DealReassignOwnerForm(request.POST, deal=deal)
        if not form.is_valid():
            return _error([e for errors in form.errors.values() for e in errors])
        new_owner = form.cleaned_data["new_owner"]
        try:
            reassign_deal_owner(deal=deal, new_owner=new_owner, user=request.user)
        except ValidationError as exc:
            return _error([format_validation_error(exc)])
        return _saved(
            request,
            deal.pk,
            f"案件「{deal.name}」の案件オーナーを「{new_owner}」に変更しました。",
        )


class DealOwnerModalSearchView(_DealOwnerView):
    def get(self, request, pk):
        deal = self.get_deal(pk)
        q = request.GET.get("q", "").strip()
        found = list(search_owner_candidates(deal, q)[: CANDIDATE_LIMIT + 1]) if q else []
        return JsonResponse(
            {
                "results": [
                    {
                        "id": str(user.pk),
                        "name": user.display_name,
                        "affiliation": f"@{user.username}"
                        + (f"（{user.email}）" if user.email else ""),
                        # 今のオーナーは印を付ける（選ぶことはできる）
                        "label": "案件オーナー" if user.pk == deal.owner_id else "",
                    }
                    for user in found[:CANDIDATE_LIMIT]
                ],
                "more": len(found) > CANDIDATE_LIMIT,
            }
        )


class DealListModalView(LoginRequiredMixin, View):
    """GET：案件リストを付け替える小窓の中身。POST：保存。"""

    def get_deal(self, pk) -> Deal:
        deal = get_object_or_404(
            Deal.objects.select_related("deal_list", "deal_list__access_list"), pk=pk
        )
        if not can_reassign_deal_list(self.request.user, deal):
            raise PermissionDenied
        _check_source_campaign(self.request)
        return deal

    def get(self, request, pk):
        deal = self.get_deal(pk)
        quotation_count = deal.quotations.filter(quotation_list__isnull=False).count()
        invoice_count = deal.invoices.filter(quotation_list__isnull=False).count()
        return render(
            request,
            "deals/_reassign_list_modal_body.html",
            {
                "deal": deal,
                "form": DealReassignListForm(user=request.user, deal=deal),
                "non_linked_quotation_count": quotation_count,
                "non_linked_invoice_count": invoice_count,
                "non_linked_document_total": quotation_count + invoice_count,
                "deal_list_pref_map": AccessListService.get_deal_list_pref_map(request.user),
                "save_url": reverse("deals:deal_reassign_list_modal", args=[deal.pk]),
            },
        )

    def post(self, request, pk):
        deal = self.get_deal(pk)
        form = DealReassignListForm(request.POST, user=request.user, deal=deal)
        if not form.is_valid():
            return _error(
                [
                    f"{form[name].label}: {error}" if name in form.fields else error
                    for name, errors in form.errors.items()
                    for error in errors
                ]
            )
        new_deal_list = form.cleaned_data["new_deal_list"]
        try:
            reassign_deal_list(deal=deal, new_deal_list=new_deal_list, user=request.user)
        except ValidationError as exc:
            return _error([format_validation_error(exc)])
        except PermissionDenied as exc:
            return _error([str(exc)], status=403)
        return _saved(
            request,
            deal.pk,
            f"案件「{deal.name}」の案件リストを「{new_deal_list.name}」に変更しました。",
        )
