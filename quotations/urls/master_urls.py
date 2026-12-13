"""マスタ系（自社設定・品目・カテゴリー）の URL 定義（仕様書 §16.1）。"""

from django.urls import path

from quotations.views import (
    CompanyProfileEditView,
    ItemCategoryCreateView,
    ItemCategoryListView,
    ItemCategoryUpdateView,
    ItemCreateView,
    ItemDetailView,
    ItemListView,
    ItemSearchView,
    ItemUpdateView,
)

urlpatterns = [
    path(
        "quotations/company-profile/",
        CompanyProfileEditView.as_view(),
        name="company_profile",
    ),
    path(
        "quotations/items/",
        ItemListView.as_view(),
        name="item_list",
    ),
    path(
        "quotations/items/create/",
        ItemCreateView.as_view(),
        name="item_create",
    ),
    path(
        "quotations/items/search/",
        ItemSearchView.as_view(),
        name="item_search",
    ),
    path(
        "quotations/items/<uuid:pk>/",
        ItemDetailView.as_view(),
        name="item_detail",
    ),
    path(
        "quotations/items/<uuid:pk>/edit/",
        ItemUpdateView.as_view(),
        name="item_edit",
    ),
    path(
        "quotations/item-categories/",
        ItemCategoryListView.as_view(),
        name="item_category_list",
    ),
    path(
        "quotations/item-categories/create/",
        ItemCategoryCreateView.as_view(),
        name="item_category_create",
    ),
    path(
        "quotations/item-categories/<uuid:pk>/edit/",
        ItemCategoryUpdateView.as_view(),
        name="item_category_edit",
    ),
]
