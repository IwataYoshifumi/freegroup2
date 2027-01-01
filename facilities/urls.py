from django.urls import path

from facilities import board_views, views

app_name = "facilities"

urlpatterns = [
    path("", views.FacilityListView.as_view(), name="facility_list"),
    path("create/", views.FacilityCreateView.as_view(), name="facility_create"),
    path("<uuid:pk>/", views.FacilityDetailView.as_view(), name="facility_detail"),
    path("<uuid:pk>/edit/", views.FacilityUpdateView.as_view(), name="facility_update"),
    path("<uuid:pk>/delete/", views.FacilityDeleteView.as_view(), name="facility_delete"),
    path("reservations/", board_views.ReservationWeekView.as_view(), name="reservation_week"),
    path(
        "reservations/month/",
        board_views.ReservationMonthView.as_view(),
        name="reservation_month",
    ),
    path("reservations/day/", board_views.ReservationDayView.as_view(), name="reservation_day"),
    path(
        "reservations/visibility/",
        board_views.FacilityListVisibilityView.as_view(),
        name="reservation_visibility",
    ),
    path(
        "reservations/create/",
        views.ReservationCreateView.as_view(),
        name="reservation_create",
    ),
    path(
        "reservations/quick-create/",
        views.ReservationQuickCreateView.as_view(),
        name="reservation_quick_create",
    ),
    path(
        "reservations/<uuid:pk>/",
        views.ReservationDetailView.as_view(),
        name="reservation_detail",
    ),
    path(
        "reservations/<uuid:pk>/fragment/",
        views.ReservationFragmentView.as_view(),
        name="reservation_fragment",
    ),
    path(
        "reservations/<uuid:pk>/menu/",
        views.ReservationMenuView.as_view(),
        name="reservation_menu",
    ),
    path(
        "reservations/<uuid:pk>/edit/",
        views.ReservationUpdateView.as_view(),
        name="reservation_update",
    ),
    path(
        "reservations/<uuid:pk>/delete/",
        views.ReservationDeleteView.as_view(),
        name="reservation_delete",
    ),
    path(
        "reservations/<uuid:pk>/change-owner/",
        views.ReservationChangeOwnerView.as_view(),
        name="reservation_change_owner",
    ),
]
