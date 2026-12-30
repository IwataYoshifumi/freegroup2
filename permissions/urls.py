"""permissions アプリの URL ルーティング（設計書 §2.3.1 No.1〜9 / §6.5）。"""

from django.urls import path

from . import list_pref_views, list_views, views
from .list_registry import LIST_SPECS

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
    path(
        "list-prefs/",
        list_pref_views.ListPrefIndexView.as_view(),
        name="list_pref_index",
    ),
    path(
        "list-prefs/deal-lists/<uuid:list_pk>/colors/",
        list_pref_views.DealListPreferenceColorUpdateView.as_view(),
        name="deal_list_pref_colors",
    ),
    path(
        "list-prefs/person-lists/<uuid:list_pk>/colors/",
        list_pref_views.PersonListPreferenceColorUpdateView.as_view(),
        name="person_list_pref_colors",
    ),
    path(
        "list-prefs/deal-lists/<uuid:list_pk>/toggle-visibility/",
        list_pref_views.DealListPreferenceToggleVisibilityView.as_view(),
        name="deal_list_pref_toggle_visibility",
    ),
    path(
        "list-prefs/person-lists/<uuid:list_pk>/toggle-visibility/",
        list_pref_views.PersonListPreferenceToggleVisibilityView.as_view(),
        name="person_list_pref_toggle_visibility",
    ),
    path(
        "list-prefs/quotation-lists/<uuid:list_pk>/colors/",
        list_pref_views.QuotationListPreferenceColorUpdateView.as_view(),
        name="quotation_list_pref_colors",
    ),
    path(
        "list-prefs/quotation-lists/<uuid:list_pk>/toggle-visibility/",
        list_pref_views.QuotationListPreferenceToggleVisibilityView.as_view(),
        name="quotation_list_pref_toggle_visibility",
    ),
]

for _spec in LIST_SPECS:
    urlpatterns += [
        path(
            f"{_spec.url_prefix}/",
            list_views.EntityListIndexView.as_view(list_spec=_spec),
            name=f"{_spec.key}_list",
        ),
        path(
            f"{_spec.url_prefix}/create/",
            list_views.EntityListCreateView.as_view(list_spec=_spec),
            name=f"{_spec.key}_create",
        ),
        path(
            f"{_spec.url_prefix}/<uuid:pk>/edit/",
            list_views.EntityListUpdateView.as_view(list_spec=_spec),
            name=f"{_spec.key}_update",
        ),
        path(
            f"{_spec.url_prefix}/<uuid:pk>/disable/",
            list_views.EntityListDisableView.as_view(list_spec=_spec),
            name=f"{_spec.key}_disable",
        ),
        path(
            f"{_spec.url_prefix}/<uuid:pk>/enable/",
            list_views.EntityListEnableView.as_view(list_spec=_spec),
            name=f"{_spec.key}_enable",
        ),
        path(
            f"{_spec.url_prefix}/<uuid:pk>/delete/",
            list_views.EntityListDeleteView.as_view(list_spec=_spec),
            name=f"{_spec.key}_delete",
        ),
    ]
