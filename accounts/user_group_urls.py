"""UserGroup 管理画面の URL ルーティング（設計書 §2.3.2 No.10〜16）。"""

from django.urls import path

from . import views_user_groups

app_name = "user_groups"

urlpatterns = [
    path(
        "user-groups/",
        views_user_groups.UserGroupListView.as_view(),
        name="user_group_list",
    ),
    path(
        "user-groups/create/",
        views_user_groups.UserGroupCreateView.as_view(),
        name="user_group_create",
    ),
    path(
        "user-groups/<uuid:pk>/",
        views_user_groups.UserGroupDetailView.as_view(),
        name="user_group_detail",
    ),
    path(
        "user-groups/<uuid:pk>/update/",
        views_user_groups.UserGroupUpdateView.as_view(),
        name="user_group_update",
    ),
    path(
        "user-groups/<uuid:pk>/delete/",
        views_user_groups.UserGroupDeleteView.as_view(),
        name="user_group_delete",
    ),
    path(
        "user-groups/<uuid:pk>/add-member/",
        views_user_groups.UserGroupAddMemberView.as_view(),
        name="user_group_add_member",
    ),
    path(
        "user-groups/<uuid:pk>/remove-member/",
        views_user_groups.UserGroupRemoveMemberView.as_view(),
        name="user_group_remove_member",
    ),
]
