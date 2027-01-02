"""URL configuration for config project."""

from django.contrib import admin
from django.urls import include, path

from accounts.views import AdminLoginRedirectView
from accounts.views_password import (
    AdminPasswordChangeDoneRedirectView,
    AdminPasswordChangeRedirectView,
)
from home.views import HomeView
from schedules.feed_views import calendar_feed

urlpatterns = [
    path("admin/login/", AdminLoginRedirectView.as_view()),
    path("admin/password_change/", AdminPasswordChangeRedirectView.as_view()),
    path("admin/password_change/done/", AdminPasswordChangeDoneRedirectView.as_view()),
    path("admin/", admin.site.urls),
    path("", HomeView.as_view(), name="home"),
    path("accounts/", include("accounts.urls")),
    path("", include("accounts.user_group_urls", namespace="user_groups")),
    path("", include("permissions.urls", namespace="permissions")),
    path("cards/", include("cards.urls", namespace="cards")),
    path("originals/", include("cards.originals_urls", namespace="originals")),
    path("contacts/", include("contacts.urls", namespace="contacts")),
    path("persons/", include("persons.urls", namespace="persons")),
    path("duplicates/", include("duplicates.urls", namespace="duplicates")),
    path("tags/", include("tags.urls", namespace="tags")),
    path("deals/", include("deals.urls", namespace="deals")),
    path("activities/", include("activities.urls", namespace="activities")),
    path("companies/", include("companies.urls", namespace="companies")),
    # 購読URL（ログイン不要）。画面と混ざらないように /schedules/ の外に置く
    path("cal/<slug:token>.ics", calendar_feed, name="calendar_feed"),
    path("tasks/", include("tasks.urls")),
    path("schedules/", include("schedules.urls", namespace="schedules")),
    path("facilities/", include("facilities.urls", namespace="facilities")),
    path("attachments/", include("attachments.urls", namespace="attachments")),
    path("", include("quotations.urls", namespace="quotations")),
    # 仕様書 v1.6 §5.1 / §5.2.1：mailings アプリは通常 URL（`/mailings/` 配下）と
    # 極短 URL（プレフィックスなしの `/t/<token>/` 等）を 1 つの URLconf に統合し、
    # 空 prefix で include する。各 path 側で必要に応じて "mailings/" プレフィックスを
    # 明示する設計（Django の「同一 namespace で複数 URLconf 登録不可」制約の回避）。
    path("", include("mailings.urls", namespace="mailings")),
]
