"""元画像（OriginalImage）の担当者（owner）変更ビュー（ACL 設計方針 §4.14.1 / §8.3.3）。"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from cards.forms import OriginalReassignOwnerForm
from cards.models import OriginalImage
from cards.permissions import can_reassign_original_owner
from cards.services_owner import reassign_original_image_owner


class OriginalReassignOwnerView(LoginRequiredMixin, View):
    """元画像の担当者（owner）変更画面（現 owner 本人またはスーパーユーザーのみ）。"""

    template_name = "cards/original_reassign_owner.html"

    def _get_original_or_403(self, request, pk) -> OriginalImage:
        original = get_object_or_404(
            OriginalImage.objects.select_related("user", "owner"),
            pk=pk,
        )
        if not can_reassign_original_owner(request.user, original):
            raise PermissionDenied("この元画像の担当者を変更する権限がありません。")
        return original

    def _render_form(self, request, original: OriginalImage, form, *, error_message: str = ""):
        back = BackNavigator(request)
        detail_url = reverse("originals:original_detail", kwargs={"pk": original.pk})
        fallback_back_url = back.append_url(detail_url) if back.back_exist else detail_url
        return render(
            request,
            self.template_name,
            {
                "original": original,
                "form": form,
                "error_message": error_message,
                "fallback_back_url": fallback_back_url,
                "back": back,
                "active_app": "cards",
                "active_menu": "originals:original_list",
            },
        )

    def get(self, request, pk):
        original = self._get_original_or_403(request, pk)
        form = OriginalReassignOwnerForm(original=original)
        return self._render_form(request, original, form)

    def post(self, request, pk):
        original = self._get_original_or_403(request, pk)
        form = OriginalReassignOwnerForm(request.POST, original=original)
        if not form.is_valid():
            return self._render_form(request, original, form)

        new_owner = form.cleaned_data["new_owner"]
        try:
            reassign_original_image_owner(original, new_owner, request.user)
        except ValidationError as exc:
            msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            return self._render_form(request, original, form, error_message=msg)
        except PermissionDenied as exc:
            return self._render_form(
                request,
                original,
                form,
                error_message=str(exc) or "この元画像の担当者を変更する権限がありません。",
            )

        messages.success(
            request,
            f"元画像の担当者を「{new_owner.display_name}（@{new_owner.username}）」に変更しました。",
        )
        back = BackNavigator(request)
        detail_url = reverse("originals:original_detail", kwargs={"pk": original.pk})
        return redirect(back.append_url(detail_url) if back.back_exist else detail_url)
