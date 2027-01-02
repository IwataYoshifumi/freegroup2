"""購読URLの発行画面と、購読URLの本体（仕様書 §9）。"""

import os

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.http import HttpResponse, HttpResponseNotFound
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_safe

from back_navigator.back_navigator import BackNavigator
from schedules import feed_services


def _site_url(request) -> str:
    """URL の先頭。SITE_URL があればそれ、なければ今開いているアドレス。"""
    configured = (getattr(settings, "SITE_URL", "") or os.getenv("SITE_URL", "")).strip()
    return (configured or request.build_absolute_uri("/")).rstrip("/")


@require_safe
@sensitive_variables("token")
def calendar_feed(request, token):
    """購読URLの本体（/cal/<トークン>.ics）。ログインも Cookie も使わない。

    request.user・session には触らない（ログイン中のブラウザで開いても、持ち主はトークンで決まる）。
    """
    user = feed_services.find_feed_owner(token)
    if user is None:
        # 違う・再発行で古くなった・退職・承認待ちは、区別できないように同じ答えにする
        response = HttpResponseNotFound("Not Found", content_type="text/plain; charset=utf-8")
    else:
        response = HttpResponse(
            feed_services.get_feed_text(user, base_url=_site_url(request)),
            content_type="text/calendar; charset=utf-8",
        )
        response["Content-Disposition"] = 'inline; filename="freegroup2.ics"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "no-referrer"
    return response


@method_decorator(never_cache, name="dispatch")
class FeedSettingsView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """「カレンダーを購読する」（自分の URL の発行・再発行）。"""

    permission_required = "schedules.view_event"
    template_name = "schedules/feed_settings.html"

    def _render(self, request, feed_url=""):
        record = feed_services.get_feed_token(request.user)
        return render(
            request,
            self.template_name,
            {
                "back": BackNavigator(request),
                "record": record,
                "version": feed_services.calc_token_version(record),
                "feed_url": feed_url,
                "active_menu": "schedules:feed_settings",
            },
        )

    def get(self, request):
        return self._render(request)

    @method_decorator(sensitive_variables("token"))
    def post(self, request):
        token = feed_services.create_feed_token(
            request.user, expected_version=request.POST.get("version", "")
        )
        if token is None:
            messages.warning(
                request,
                "この画面を開いたあとに URL が発行されています。必要なら、もう一度発行してください。",
            )
            return redirect(BackNavigator(request).append_url(reverse("schedules:feed_settings")))
        # URL は保存しないので、移動せず、この応答でだけ見せる
        path = reverse("calendar_feed", kwargs={"token": token})
        return self._render(request, feed_url=_site_url(request) + path)
