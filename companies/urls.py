from django.urls import path

from companies.views import (
    CompanyArchiveView,
    CompanyDetailView,
    CompanyDuplicateCandidateListView,
    CompanyListView,
    CompanyMarkDifferentView,
    CompanyMergeView,
    CompanyUnarchiveView,
    CompanyUpdateView,
)

app_name = "companies"

urlpatterns = [
    path("", CompanyListView.as_view(), name="company_list"),
    path("<uuid:pk>/", CompanyDetailView.as_view(), name="company_detail"),
    path("<uuid:pk>/edit/", CompanyUpdateView.as_view(), name="company_update"),
    path("<uuid:pk>/archive/", CompanyArchiveView.as_view(), name="company_archive"),
    path("<uuid:pk>/unarchive/", CompanyUnarchiveView.as_view(), name="company_unarchive"),
    path(
        "candidates/",
        CompanyDuplicateCandidateListView.as_view(),
        name="company_candidate_list",
    ),
    path(
        "candidates/",
        CompanyDuplicateCandidateListView.as_view(),
        name="candidate_list",
    ),
    path("merge/", CompanyMergeView.as_view(), name="company_merge"),
    path(
        "candidates/different/",
        CompanyMarkDifferentView.as_view(),
        name="company_mark_different_batch",
    ),
    path(
        "candidates/<uuid:pk>/different/",
        CompanyMarkDifferentView.as_view(),
        name="company_mark_different",
    ),
]
