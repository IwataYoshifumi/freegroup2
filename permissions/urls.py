"""permissions アプリの URL ルーティング（設計書 §2.3.1 No.1〜9 / §6.5）。"""

from django.urls import path

from . import views

app_name = "permissions"

urlpatterns = [
    path(
        "access-lists/",
        views.AccessListListView.as_view(),
        name="access_list_list",
    ),
    path(
        "access-lists/create/",
        views.AccessListCreateView.as_view(),
        name="access_list_create",
    ),
    path(
        "access-lists/rebuild-all/",
        views.AccessListRebuildAllView.as_view(),
        name="access_list_rebuild_all",
    ),
    path(
        "access-lists/<uuid:pk>/",
        views.AccessListDetailView.as_view(),
        name="access_list_detail",
    ),
    path(
        "access-lists/<uuid:pk>/update/",
        views.AccessListUpdateView.as_view(),
        name="access_list_update",
    ),
    path(
        "access-lists/<uuid:pk>/delete/",
        views.AccessListDeleteView.as_view(),
        name="access_list_delete",
    ),
    path(
        "access-lists/<uuid:pk>/rebuild/",
        views.AccessListRebuildView.as_view(),
        name="access_list_rebuild",
    ),
    path(
        "access-lists/<uuid:pk>/entries/create/",
        views.ACLEntryCreateView.as_view(),
        name="acl_entry_create",
    ),
    path(
        "access-lists/<uuid:pk>/entries/reorder/",
        views.ACLEntryReorderView.as_view(),
        name="acl_entry_reorder",
    ),
    path(
        "access-lists/<uuid:pk>/entries/<uuid:entry_pk>/update/",
        views.ACLEntryUpdateView.as_view(),
        name="acl_entry_update",
    ),
    path(
        "access-lists/<uuid:pk>/entries/<uuid:entry_pk>/delete/",
        views.ACLEntryDeleteView.as_view(),
        name="acl_entry_delete",
    ),
]
