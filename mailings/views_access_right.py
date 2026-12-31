"""キャンペーンのアクセス権（CampaignList）選び直し・確認画面（ACL設計方針 v1.29 §4.9 / §4.13.1）。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from mailings.forms import CampaignAccessRightForm
from mailings.models import Campaign, CampaignList
from mailings.services.access_right import (
    change_campaign_access_right,
    compute_campaign_access_diff,
    validate_campaign_list_reassignment,
)
from mailings.services.permissions import can_edit_campaign, can_view_campaign
from permissions.access_diff import paginate_access_diff


def _redirect_with_back(request, url_name: str, *, pk) -> object:
    back = BackNavigator(request)
    url = reverse(url_name, kwargs={"pk": pk})
    return redirect(back.append_url(url) if back.back_exist else url)


class CampaignAccessRightView(LoginRequiredMixin, View):
    """キャンペーンのアクセス権（CampaignList）変更・確認画面。"""

    select_template = "mailings/campaign_access_right_select.html"
    confirm_template = "mailings/campaign_access_right_confirm.html"

    def _get_campaign_or_403(self, request, pk) -> Campaign:
        campaign = get_object_or_404(
            Campaign.objects.select_related(
                "campaign_list", "owner", "template", "mailing_list"
            ),
            pk=pk,
        )
        if not can_view_campaign(request.user, campaign):
            raise PermissionDenied
        if not can_edit_campaign(request.user, campaign):
            raise PermissionDenied("このキャンペーンのアクセス権を変更する権限がありません。")
        return campaign

    def _blocked_redirect_if_invalid_state(self, request, campaign: Campaign):
        if campaign.is_archived:
            messages.error(request, "アーカイブ済みのキャンペーンはアクセス権を変更できません。")
            return _redirect_with_back(request, "mailings:campaign_detail", pk=campaign.pk)
        if campaign.status == Campaign.Status.SENDING:
            messages.error(request, "配信中のキャンペーンはアクセス権を変更できません。")
            return _redirect_with_back(request, "mailings:campaign_detail", pk=campaign.pk)
        return None

    def _render_select(self, request, campaign: Campaign, form, *, error_message: str = ""):
        back = BackNavigator(request)
        detail_url = reverse("mailings:campaign_detail", kwargs={"pk": campaign.pk})
        fallback_back_url = back.append_url(detail_url) if back.back_exist else detail_url
        return render(
            request,
            self.select_template,
            {
                "campaign": campaign,
                "form": form,
                "error_message": error_message,
                "current_access_label": campaign.access_right_display,
                "fallback_back_url": fallback_back_url,
                "back": back,
                "active_app": "mailings",
                "active_menu": "mailings:campaign_list",
            },
        )

    def _render_confirm(
        self,
        request,
        campaign: Campaign,
        target_list: CampaignList,
        *,
        error_message: str = "",
        from_select: bool = False,
    ):
        back = BackNavigator(request)
        self_base = reverse("mailings:campaign_access_right", kwargs={"pk": campaign.pk})
        detail_url = reverse("mailings:campaign_detail", kwargs={"pk": campaign.pk})
        if from_select:
            select_back = f"{self_base}?{urlencode({'target': str(target_list.pk)})}"
            cancel_url = back.append_url(select_back) if back.back_exist else select_back
        elif back.back_exist:
            cancel_url = back.back_url
        else:
            cancel_url = detail_url

        diff = compute_campaign_access_diff(
            current_campaign_list=campaign.campaign_list,
            target_campaign_list=target_list,
        )
        ctx = {
            "campaign": campaign,
            "target_list": target_list,
            "target_raw": str(target_list.pk),
            "error_message": error_message,
            "form_action_url": self_base,
            "cancel_url": cancel_url,
            "back": back,
            "active_app": "mailings",
            "active_menu": "mailings:campaign_list",
            **paginate_access_diff(request, diff),
        }
        return render(request, self.confirm_template, ctx)

    def get(self, request, pk):
        campaign = self._get_campaign_or_403(request, pk)
        blocked = self._blocked_redirect_if_invalid_state(request, campaign)
        if blocked is not None:
            return blocked

        target_raw = (request.GET.get("target") or "").strip()
        if request.GET.get("confirm") == "1" and target_raw:
            target_list = CampaignList.objects.filter(pk=target_raw).first()
            if target_list is None:
                form = CampaignAccessRightForm(user=request.user, campaign=campaign)
                return self._render_select(
                    request,
                    campaign,
                    form,
                    error_message="指定されたキャンペーンリストが見つかりません。",
                )
            try:
                validated = validate_campaign_list_reassignment(
                    request.user, campaign, target_list
                )
            except ValidationError as exc:
                msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                form = CampaignAccessRightForm(user=request.user, campaign=campaign)
                return self._render_select(request, campaign, form, error_message=msg)
            except PermissionDenied as exc:
                form = CampaignAccessRightForm(user=request.user, campaign=campaign)
                return self._render_select(
                    request, campaign, form, error_message=str(exc)
                )
            return self._render_confirm(
                request,
                campaign,
                validated,
                from_select=(request.GET.get("from") == "select"),
            )

        initial = {}
        if target_raw:
            initial["campaign_list"] = target_raw
        form = CampaignAccessRightForm(
            user=request.user, campaign=campaign, initial=initial
        )
        return self._render_select(request, campaign, form)

    def post(self, request, pk):
        campaign = self._get_campaign_or_403(request, pk)
        back = BackNavigator(request)
        step = (request.POST.get("step") or "select").strip()

        if step == "execute":
            target_raw = (request.POST.get("target") or "").strip()
            target_list = CampaignList.objects.filter(pk=target_raw).first()
            if target_list is None:
                form = CampaignAccessRightForm(user=request.user, campaign=campaign)
                return self._render_select(
                    request,
                    campaign,
                    form,
                    error_message="指定されたキャンペーンリストが見つかりません。",
                )
            try:
                updated = change_campaign_access_right(
                    campaign,
                    request.user,
                    target_campaign_list=target_list,
                )
                messages.success(
                    request,
                    f"キャンペーン「{updated.name}」のアクセス権を「{updated.access_right_display}」に変更しました。",
                )
                return _redirect_with_back(
                    request, "mailings:campaign_detail", pk=updated.pk
                )
            except ValidationError as exc:
                msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                return self._render_confirm(
                    request, campaign, target_list, error_message=msg
                )
            except PermissionDenied as exc:
                return self._render_confirm(
                    request,
                    campaign,
                    target_list,
                    error_message=str(exc) or "この操作を行う権限がありません。",
                )

        if campaign.is_archived:
            form = CampaignAccessRightForm(user=request.user, campaign=campaign)
            return self._render_select(
                request,
                campaign,
                form,
                error_message="アーカイブ済みのキャンペーンはアクセス権を変更できません。",
            )
        if campaign.status == Campaign.Status.SENDING:
            form = CampaignAccessRightForm(user=request.user, campaign=campaign)
            return self._render_select(
                request,
                campaign,
                form,
                error_message="配信中のキャンペーンはアクセス権を変更できません。",
            )

        form = CampaignAccessRightForm(
            request.POST, user=request.user, campaign=campaign
        )
        if form.is_valid():
            target_list = form.cleaned_data["campaign_list"]
            confirm_url = (
                reverse("mailings:campaign_access_right", kwargs={"pk": campaign.pk})
                + "?"
                + urlencode(
                    {
                        "confirm": "1",
                        "target": str(target_list.pk),
                        "from": "select",
                    }
                )
            )
            return redirect(
                back.append_url(confirm_url) if back.back_exist else confirm_url
            )

        return self._render_select(request, campaign, form)
