from django.urls import path

from deals.member_views import (
    DealPersonModalSearchView,
    DealPersonModalView,
    DealUserModalSearchView,
    DealUserModalView,
)
from deals.reassign_views import (
    DealListModalView,
    DealOwnerModalSearchView,
    DealOwnerModalView,
)
from deals.views import (
    CompanySearchView,
    DealAddPersonView,
    DealAddUserView,
    DealApplyQuotationAmountView,
    DealArchiveView,
    DealChangeStageView,
    DealUnarchiveView,
    DealCloseView,
    DealCreateView,
    DealDeletePersonView,
    DealDeleteUserView,
    DealDetailView,
    DealListView,
    DealListVisibilityView,
    DealPersonManageView,
    DealReassignPrimaryPersonView,
    DealUpdateView,
    DealUserManageView,
    DealAttachmentManageView,
)

app_name = "deals"

urlpatterns = [
    path("", DealListView.as_view(), name="deal_list"),
    path("list-visibility/", DealListVisibilityView.as_view(), name="list_visibility"),
    path("company-search/", CompanySearchView.as_view(), name="company_search"),
    path("create/", DealCreateView.as_view(), name="deal_create"),
    path("<uuid:pk>/", DealDetailView.as_view(), name="deal_detail"),
    path("<uuid:pk>/edit/", DealUpdateView.as_view(), name="deal_update"),
    path("<uuid:pk>/change-stage/", DealChangeStageView.as_view(), name="deal_change_stage"),
    path("<uuid:pk>/close/", DealCloseView.as_view(), name="deal_close"),
    path(
        "<uuid:pk>/apply-quotation-amount/",
        DealApplyQuotationAmountView.as_view(),
        name="deal_apply_quotation_amount",
    ),
    path(
        "<uuid:pk>/reassign-owner/modal/",
        DealOwnerModalView.as_view(),
        name="deal_reassign_owner_modal",
    ),
    path(
        "<uuid:pk>/reassign-owner/modal/search/",
        DealOwnerModalSearchView.as_view(),
        name="deal_reassign_owner_modal_search",
    ),
    path(
        "<uuid:pk>/reassign-list/modal/",
        DealListModalView.as_view(),
        name="deal_reassign_list_modal",
    ),
    path(
        "<uuid:pk>/reassign-primary-person/",
        DealReassignPrimaryPersonView.as_view(),
        name="deal_reassign_primary_person",
    ),
    path("<uuid:pk>/archive/", DealArchiveView.as_view(), name="deal_archive"),
    path("<uuid:pk>/unarchive/", DealUnarchiveView.as_view(), name="deal_unarchive"),
    path("<uuid:pk>/persons/manage/", DealPersonManageView.as_view(), name="deal_persons_manage"),
    path("<uuid:pk>/persons/add/", DealAddPersonView.as_view(), name="deal_add_person"),
    path("<uuid:pk>/persons/modal/", DealPersonModalView.as_view(), name="deal_persons_modal"),
    path(
        "<uuid:pk>/persons/modal/search/",
        DealPersonModalSearchView.as_view(),
        name="deal_persons_modal_search",
    ),
    path(
        "<uuid:pk>/persons/<uuid:person_rel_id>/delete/",
        DealDeletePersonView.as_view(),
        name="deal_delete_person",
    ),
    path("<uuid:pk>/users/manage/", DealUserManageView.as_view(), name="deal_users_manage"),
    path("<uuid:pk>/users/add/", DealAddUserView.as_view(), name="deal_add_user"),
    path("<uuid:pk>/users/modal/", DealUserModalView.as_view(), name="deal_users_modal"),
    path(
        "<uuid:pk>/users/modal/search/",
        DealUserModalSearchView.as_view(),
        name="deal_users_modal_search",
    ),
    path(
        "<uuid:pk>/users/<uuid:user_rel_id>/delete/",
        DealDeleteUserView.as_view(),
        name="deal_delete_user",
    ),
    path("<uuid:pk>/attachments/manage/", DealAttachmentManageView.as_view(), name="deal_attachments_manage"),
]
