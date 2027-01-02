from django.urls import path

from schedules import calendar_views, display_views, feed_views, member_views, views

app_name = "schedules"

urlpatterns = [
    # 詳細の「参加者」「関係者（社外）」の小窓
    path("<uuid:pk>/persons/modal/", member_views.EventPersonModalView.as_view(), name="event_persons_modal"),
    path(
        "<uuid:pk>/persons/modal/search/",
        member_views.EventPersonModalSearchView.as_view(),
        name="event_persons_modal_search",
    ),
    path("<uuid:pk>/users/modal/", member_views.EventUserModalView.as_view(), name="event_users_modal"),
    path(
        "<uuid:pk>/users/modal/search/",
        member_views.EventUserModalSearchView.as_view(),
        name="event_users_modal_search",
    ),
    path("", calendar_views.MonthView.as_view(), name="month"),
    path("week/", calendar_views.WeekView.as_view(), name="week"),
    path("day/", calendar_views.DayView.as_view(), name="day"),
    path("list/", views.EventListView.as_view(), name="event_list"),
    path(
        "display-settings/",
        display_views.DisplaySettingsView.as_view(),
        name="display_settings",
    ),
    path("calendar-order/", display_views.CalendarOrderView.as_view(), name="calendar_order"),
    path(
        "calendar-visibility/",
        display_views.CalendarVisibilityView.as_view(),
        name="calendar_visibility",
    ),
    path("feed/settings/", feed_views.FeedSettingsView.as_view(), name="feed_settings"),
    path("create/", views.EventCreateView.as_view(), name="event_create"),
    path("person-search/", views.EventPersonSearchView.as_view(), name="person_search"),
    path("deal-search/", views.EventDealSearchView.as_view(), name="deal_search"),
    path("quick-create/", views.EventQuickCreateView.as_view(), name="event_quick_create"),
    path("<uuid:pk>/", views.EventDetailView.as_view(), name="event_detail"),
    path(
        "<uuid:pk>/fragment/",
        calendar_views.EventFragmentView.as_view(),
        name="event_fragment",
    ),
    path("<uuid:pk>/edit/", views.EventUpdateView.as_view(), name="event_update"),
    path("<uuid:pk>/menu/", views.EventMenuView.as_view(), name="event_menu"),
    path("<uuid:pk>/move/", views.EventMoveView.as_view(), name="event_move"),
    path("<uuid:pk>/delete/", views.EventDeleteView.as_view(), name="event_delete"),
    path("<uuid:pk>/duplicate/", views.EventDuplicateView.as_view(), name="event_duplicate"),
    path(
        "<uuid:pk>/change-owner/",
        views.EventChangeOwnerView.as_view(),
        name="event_change_owner",
    ),
]
