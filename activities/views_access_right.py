"""活動のアクセス権（活動リスト／連動）選び直し・連動戻し・確認画面（ACL設計方針 v1.29 §4.9 / §4.13.3）。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from activities.forms import ActivityAccessRightForm
from activities.models import Activity, ActivityList
from activities.permissions import can_edit_activity, can_view_activity
from activities.services_access_right import (
    change_activity_access_right,
    compute_activity_access_diff,
    is_activity_related_archived,
    validate_activity_list_reassignment,
)
from back_navigator.back_navigator import BackNavigator
from permissions.access_diff import paginate_access_diff


def _redirect_with_back(request, url_name: str, *, pk) -> object:
    back = BackNavigator(request)
    url = reverse(url_name, kwargs={"pk": pk})
    return redirect(back.append_url(url) if back.back_exist else url)


class ActivityAccessRightView(LoginRequiredMixin, View):
    """活動のアクセス権（活動リスト／連動）変更・連動戻し・確認画面。"""

    select_template = "activities/activity_access_right_select.html"
    confirm_template = "activities/activity_access_right_confirm.html"

    def _get_activity_or_403(self, request, pk) -> Activity:
        activity = get_object_or_404(
            Activity.objects.select_related(
                "deal",
                "deal__deal_list",
                "campaign",
                "campaign__campaign_list",
                "activity_list",
                "owner",
                "user",
                "created_by",
            ),
            pk=pk,
        )
        if not can_view_activity(request.user, activity):
            raise PermissionDenied
        if not can_edit_activity(request.user, activity):
            raise PermissionDenied("この活動のアクセス権を変更する権限がありません。")
        return activity

    def _render_select(self, request, activity: Activity, form, *, error_message: str = ""):
        back = BackNavigator(request)
        detail_url = reverse("activities:activity_detail", kwargs={"pk": activity.pk})
        fallback_back_url = back.append_url(detail_url) if back.back_exist else detail_url
        return render(
            request,
            self.select_template,
            {
                "activity": activity,
                "form": form,
                "error_message": error_message,
                "current_access_label": activity.access_right_display,
                "related_archived": is_activity_related_archived(activity),
                "fallback_back_url": fallback_back_url,
                "back": back,
                "active_menu": "activities:activity_list",
            },
        )

    def _render_confirm(
        self,
        request,
        activity: Activity,
        target_al: ActivityList | None,
        target_raw: str,
        *,
        error_message: str = "",
        from_select: bool = False,
    ):
        back = BackNavigator(request)
        self_base = reverse("activities:activity_access_right", kwargs={"pk": activity.pk})
        detail_url = reverse("activities:activity_detail", kwargs={"pk": activity.pk})
        if from_select:
            select_back = f"{self_base}?{urlencode({'target': target_raw})}"
            cancel_url = back.append_url(select_back) if back.back_exist else select_back
        elif back.back_exist:
            cancel_url = back.back_url
        else:
            cancel_url = detail_url

        diff = compute_activity_access_diff(
            activity=activity,
            current_activity_list=activity.activity_list,
            target_activity_list=target_al,
        )
        related_label = (
            "案件"
            if activity.deal_id is not None
            else ("キャンペーン" if activity.campaign_id is not None else "")
        )
        ctx = {
            "activity": activity,
            "target_al": target_al,
            "target_raw": target_raw,
            "related_label": related_label,
            "is_relink": bool(
                (activity.deal_id is not None or activity.campaign_id is not None)
                and target_al is None
            ),
            "error_message": error_message,
            "form_action_url": self_base,
            "cancel_url": cancel_url,
            "back": back,
            "active_menu": "activities:activity_list",
            **paginate_access_diff(request, diff),
        }
        return render(request, self.confirm_template, ctx)

    def _resolve_target(self, request, activity: Activity, target_raw: str):
        if target_raw == "relink":
            return validate_activity_list_reassignment(request.user, activity, None)
        target_al = ActivityList.objects.filter(pk=target_raw).first()
        if target_al is None:
            raise ValidationError("指定された活動リストが見つかりません。")
        return validate_activity_list_reassignment(request.user, activity, target_al)

    def get(self, request, pk):
        activity = self._get_activity_or_403(request, pk)
        if activity.is_archived:
            messages.error(request, "アーカイブ済みの活動はアクセス権を変更できません。")
            return _redirect_with_back(request, "activities:activity_detail", pk=activity.pk)

        target_raw = (request.GET.get("target") or "").strip()
        if request.GET.get("confirm") == "1" and target_raw:
            try:
                target_al = self._resolve_target(request, activity, target_raw)
            except ValidationError as exc:
                msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                form = ActivityAccessRightForm(user=request.user, activity=activity)
                return self._render_select(request, activity, form, error_message=msg)
            except PermissionDenied as exc:
                form = ActivityAccessRightForm(user=request.user, activity=activity)
                return self._render_select(
                    request, activity, form, error_message=str(exc)
                )
            return self._render_confirm(
                request,
                activity,
                target_al,
                target_raw,
                from_select=(request.GET.get("from") == "select"),
            )

        initial = {}
        if target_raw and target_raw != "relink":
            initial["activity_list"] = target_raw
        form = ActivityAccessRightForm(
            user=request.user, activity=activity, initial=initial
        )
        return self._render_select(request, activity, form)

    def post(self, request, pk):
        activity = self._get_activity_or_403(request, pk)
        back = BackNavigator(request)
        step = (request.POST.get("step") or "select").strip()

        if step == "execute":
            target_raw = (request.POST.get("target") or "").strip()
            target_al = None
            if target_raw != "relink":
                target_al = ActivityList.objects.filter(pk=target_raw).first()
                if target_al is None:
                    form = ActivityAccessRightForm(user=request.user, activity=activity)
                    return self._render_select(
                        request,
                        activity,
                        form,
                        error_message="指定された活動リストが見つかりません。",
                    )
            try:
                updated = change_activity_access_right(
                    activity,
                    request.user,
                    target_activity_list=target_al,
                )
                messages.success(
                    request,
                    f"活動のアクセス権を「{updated.access_right_display}」に変更しました。",
                )
                return _redirect_with_back(
                    request, "activities:activity_detail", pk=updated.pk
                )
            except ValidationError as exc:
                msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
                return self._render_confirm(
                    request, activity, target_al, target_raw, error_message=msg
                )
            except PermissionDenied as exc:
                return self._render_confirm(
                    request,
                    activity,
                    target_al,
                    target_raw,
                    error_message=str(exc) or "この操作を行う権限がありません。",
                )

        if activity.is_archived:
            form = ActivityAccessRightForm(user=request.user, activity=activity)
            return self._render_select(
                request,
                activity,
                form,
                error_message="アーカイブ済みの活動はアクセス権を変更できません。",
            )

        form = ActivityAccessRightForm(
            request.POST, user=request.user, activity=activity
        )
        if form.is_valid():
            target_al = form.cleaned_data.get("activity_list")
            target_raw = str(target_al.pk) if target_al is not None else "relink"
            confirm_url = (
                reverse("activities:activity_access_right", kwargs={"pk": activity.pk})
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

        return self._render_select(request, activity, form)
