"""CSRF 検証失敗時の案内ビュー（CSRF_FAILURE_VIEW）。"""

import logging

from django.conf import settings
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme

csrf_logger = logging.getLogger("django.security.csrf")

CSRF_FAILURE_MESSAGE = (
    "画面の有効期限が切れました。お手数ですが、もう一度お試しください。"
)


def _expects_json(request) -> bool:
    """JSON 応答を期待する通信かを判定する。

    次のいずれかに該当する場合に True を返す：
      (a) X-Requested-With: XMLHttpRequest
      (b) Accept に application/json を含む
      (c) Content-Type が application/json
    """
    if request.headers.get("X-Requested-With", "").strip().lower() == "xmlhttprequest":
        return True
    if "application/json" in request.headers.get("Accept", "").lower():
        return True
    content_type = (
        getattr(request, "content_type", "")
        or request.META.get("CONTENT_TYPE", "")
    )
    if content_type.split(";")[0].strip().lower() == "application/json":
        return True
    return False


def csrf_failure(request, reason=""):
    """CSRF 検証失敗時に素の 403 を出さず、案内付きリダイレクトまたは 403 JSON を返す。

    公開発注確認ページ（/q/ 配下）ではログイン画面や社内トップへ飛ばさず、
    公開ページ専用の案内画面を HTTP 403 で返す。
    失敗理由（reason）は画面にも JSON にも露出させない。
    django.security.csrf の WARNING ログは CsrfViewMiddleware 側で従来どおり出力される。
    """
    if request.path.startswith("/q/"):
        from quotations.views.public_views import render_public_csrf_failure

        parts = [p for p in request.path.split("/") if p]
        token = parts[1] if len(parts) >= 2 and parts[0] == "q" else ""
        response = render_public_csrf_failure(request, token=token)
        csrf_logger.warning(
            "Forbidden (%s): %s",
            reason,
            request.path,
            extra={"status_code": response.status_code, "request": request},
        )
        response._has_been_logged = True
        return response

    if _expects_json(request):
        return JsonResponse(
            {
                "ok": False,
                "error": "csrf_failed",
                "message": CSRF_FAILURE_MESSAGE,
            },
            status=403,
        )

    messages.warning(request, CSRF_FAILURE_MESSAGE)

    user = getattr(request, "user", None)
    if not (user is not None and user.is_authenticated):
        response = redirect(settings.LOGIN_URL)
    else:
        referer = (request.META.get("HTTP_REFERER") or "").strip()
        if referer and url_has_allowed_host_and_scheme(
            url=referer,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            response = redirect(referer)
        else:
            response = redirect("home")

    # Django 本体の log_response() は 302 応答を WARNING として記録しないため、
    # リダイレクト時にも django.security.csrf の WARNING ログを従来どおり残す（秘密値は出さない）。
    csrf_logger.warning(
        "Forbidden (%s): %s",
        reason,
        request.path,
        extra={"status_code": response.status_code, "request": request},
    )
    response._has_been_logged = True
    return response
