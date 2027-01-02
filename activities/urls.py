from django.urls import path

from activities.views import (
    ActivityAddPersonView,
    ActivityAddUserView,
    ActivityArchiveView,
    ActivityCreateView,
    ActivityUnarchiveView,
    ActivityDeletePersonView,
    ActivityDeleteUserView,
    ActivityDetailView,
    ActivityListView,
    ActivityPersonManageView,
    ActivityUpdateView,
    ActivityUserManageView,
    ActivityAttachmentManageView,
    CampaignUnfollowedListView,
)
from activities.member_views import (
    ActivityPersonModalSearchView,
    ActivityPersonModalView,
    ActivityUserModalSearchView,
    ActivityUserModalView,
)
from activities.views_access_right import ActivityAccessRightView

app_name = "activities"

urlpatterns = [
    path("", ActivityListView.as_view(), name="activity_list"),
    path("create/", ActivityCreateView.as_view(), name="activity_create"),
    path("<uuid:pk>/", ActivityDetailView.as_view(), name="activity_detail"),
    path("<uuid:pk>/edit/", ActivityUpdateView.as_view(), name="activity_update"),
    path(
        "<uuid:pk>/access-right/",
        ActivityAccessRightView.as_view(),
        name="activity_access_right",
    ),
    path("<uuid:pk>/persons/modal/", ActivityPersonModalView.as_view(), name="activity_persons_modal"),
    path(
        "<uuid:pk>/persons/modal/search/",
        ActivityPersonModalSearchView.as_view(),
        name="activity_persons_modal_search",
    ),
    path("<uuid:pk>/users/modal/", ActivityUserModalView.as_view(), name="activity_users_modal"),
    path(
        "<uuid:pk>/users/modal/search/",
        ActivityUserModalSearchView.as_view(),
        name="activity_users_modal_search",
    ),
    path("<uuid:pk>/archive/", ActivityArchiveView.as_view(), name="activity_archive"),
    path("<uuid:pk>/unarchive/", ActivityUnarchiveView.as_view(), name="activity_unarchive"),
    path(
        "campaigns/<uuid:campaign_id>/unfollowed/",
        CampaignUnfollowedListView.as_view(),
        name="campaign_unfollowed_list",
    ),
    path(
        "<uuid:pk>/persons/manage/",
        ActivityPersonManageView.as_view(),
        name="activity_persons_manage",
    ),
    path("<uuid:pk>/persons/add/", ActivityAddPersonView.as_view(), name="activity_add_person"),
    path(
        "<uuid:pk>/persons/<uuid:person_rel_id>/delete/",
        ActivityDeletePersonView.as_view(),
        name="activity_delete_person",
    ),
    path(
        "<uuid:pk>/users/manage/",
        ActivityUserManageView.as_view(),
        name="activity_users_manage",
    ),
    path("<uuid:pk>/users/add/", ActivityAddUserView.as_view(), name="activity_add_user"),
    path(
        "<uuid:pk>/users/<uuid:user_rel_id>/delete/",
        ActivityDeleteUserView.as_view(),
        name="activity_delete_user",
    ),
    path(
        "<uuid:pk>/attachments/manage/",
        ActivityAttachmentManageView.as_view(),
        name="activity_attachments_manage",
    ),
]
