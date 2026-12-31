"""保護領域（PROTECTED_MEDIA_ROOT）からの認証・権限付き画像／OCR JSON 配信ビュー（ACL 設計方針 §8.3.7）。"""

from __future__ import annotations

import mimetypes
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views import View

from cards.models import BusinessCard, DebugMask, OriginalImage
from cards.permissions import can_view_card_image, can_view_original_image


def _serve_protected_media(relative_path: str, *, content_type: str) -> HttpResponse:
    """PROTECTED_MEDIA_ROOT 配下のファイルを配信する（設定により X-Accel-Redirect または FileResponse）。"""
    rel = str(relative_path or "").replace("\\", "/").lstrip("/")
    if not rel:
        raise Http404("ファイルパスが指定されていません。")
    pure = PurePosixPath(rel)
    if ".." in pure.parts or pure.is_absolute():
        raise Http404("不正なファイルパスです。")

    root = Path(settings.PROTECTED_MEDIA_ROOT).resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise Http404("不正なファイルパスです。") from exc
    if not target.is_file():
        raise Http404("ファイルが見つかりません。")

    if getattr(settings, "USE_X_ACCEL_REDIRECT", False):
        resp = HttpResponse(content_type=content_type)
        resp["X-Accel-Redirect"] = f"/_protected_media/{rel}"
        resp["Cache-Control"] = "private, no-cache"
        return resp

    resp = FileResponse(target.open("rb"), content_type=content_type)
    resp["Cache-Control"] = "private, no-cache"
    return resp


class OriginalImageFileView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """元画像本体（OriginalImage.image_file）の権限付き配信ビュー（§8.3.3 / §8.3.7）。"""

    permission_required = "cards.view_originalimage"

    def get(self, request, pk):
        original = get_object_or_404(OriginalImage, pk=pk)
        if not can_view_original_image(request.user, original):
            raise PermissionDenied("この元画像を閲覧する権限がありません。")
        if not original.image_file or not original.image_file.name:
            raise Http404("元画像ファイルが登録されていません。")
        mime_type, _ = mimetypes.guess_type(original.image_file.name)
        return _serve_protected_media(
            original.image_file.name,
            content_type=mime_type or "image/jpeg",
        )


class DebugMaskImageView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """OpenCV デバッグマスク画像（DebugMask.mask_image）の権限付き配信ビュー（§8.3.7）。"""

    permission_required = "cards.view_originalimage"

    def get(self, request, pk, mask_id):
        mask = get_object_or_404(
            DebugMask.objects.select_related("original_image"),
            pk=mask_id,
            original_image_id=pk,
        )
        if not can_view_original_image(request.user, mask.original_image):
            raise PermissionDenied("このマスク画像を閲覧する権限がありません。")
        if not mask.mask_image or not mask.mask_image.name:
            raise Http404("マスク画像ファイルが登録されていません。")
        mime_type, _ = mimetypes.guess_type(mask.mask_image.name)
        return _serve_protected_media(
            mask.mask_image.name,
            content_type=mime_type or "image/png",
        )


class BusinessCardImageView(LoginRequiredMixin, View):
    """名刺切り抜き画像（BusinessCard.card_image）の権限付き配信ビュー（§8.3.1 / §8.3.2 / §8.3.4 / §8.3.7）。"""

    def get(self, request, pk):
        card = get_object_or_404(
            BusinessCard.objects.select_related(
                "original_image",
                "contact",
                "contact__person",
            ),
            pk=pk,
        )
        if not can_view_card_image(request.user, card):
            raise PermissionDenied("この名刺画像を閲覧する権限がありません。")
        if not card.card_image or not card.card_image.name:
            raise Http404("名刺画像ファイルが登録されていません。")
        mime_type, _ = mimetypes.guess_type(card.card_image.name)
        return _serve_protected_media(
            card.card_image.name,
            content_type=mime_type or "image/jpeg",
        )


class BusinessCardOcrJsonDownloadView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """名刺 OCR JSON ファイル／生データの権限付き配信ビュー（§8.3.3 / §8.3.7）。"""

    permission_required = "cards.view_originalimage"

    def get(self, request, pk):
        card = get_object_or_404(
            BusinessCard.objects.select_related("original_image"),
            pk=pk,
        )
        if not can_view_original_image(request.user, card.original_image):
            raise PermissionDenied("この OCR JSON を閲覧する権限がありません。")

        rel = f"ocr_json/{card.original_image_id}-{card.card_index}.json"
        file_path = Path(settings.PROTECTED_MEDIA_ROOT) / rel
        if request.GET.get("attempt") is None and file_path.is_file():
            return _serve_protected_media(
                rel,
                content_type="application/json; charset=utf-8",
            )

        attempt = (request.GET.get("attempt") or "").strip()
        if attempt == "1" and card.raw_json_1 is not None:
            return JsonResponse(card.raw_json_1, json_dumps_params={"ensure_ascii": False})
        if attempt == "2" and card.raw_json_2 is not None:
            return JsonResponse(card.raw_json_2, json_dumps_params={"ensure_ascii": False})
        if not attempt:
            payload = card.raw_json_2 if card.raw_json_2 is not None else card.raw_json_1
            if payload is not None:
                return JsonResponse(payload, json_dumps_params={"ensure_ascii": False})
        raise Http404("OCR JSON が見つかりません。")
