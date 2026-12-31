from django.urls import path

from schedules import views

app_name = "schedules"

urlpatterns = [
    path("", views.ScheduleHomeView.as_view(), name="home"),
    path("list/", views.EventListView.as_view(), name="event_list"),
    path("create/", views.EventCreateView.as_view(), name="event_create"),
    path("person-search/", views.EventPersonSearchView.as_view(), name="person_search"),
    path("<uuid:pk>/", views.EventDetailView.as_view(), name="event_detail"),
    path("<uuid:pk>/edit/", views.EventUpdateView.as_view(), name="event_update"),
    path("<uuid:pk>/delete/", views.EventDeleteView.as_view(), name="event_delete"),
    path("<uuid:pk>/duplicate/", views.EventDuplicateView.as_view(), name="event_duplicate"),
    path(
        "<uuid:pk>/change-owner/",
        views.EventChangeOwnerView.as_view(),
        name="event_change_owner",
    ),
]
