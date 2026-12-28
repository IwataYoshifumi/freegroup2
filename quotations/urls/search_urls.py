"""共通検索画面（会社・パーソン・案件・見積書）の URL 定義（Step 3a-2）。"""

from django.urls import path

from quotations.views.search_views import (
    CompanyPickerView,
    DealPickerView,
    PersonPickerView,
    QuotationPickerView,
)

urlpatterns = [
    path(
        "quotations/search/companies/",
        CompanyPickerView.as_view(),
        name="search_companies",
    ),
    path(
        "quotations/search/persons/",
        PersonPickerView.as_view(),
        name="search_persons",
    ),
    path(
        "quotations/search/deals/",
        DealPickerView.as_view(),
        name="search_deals",
    ),
    path(
        "quotations/search/quotations/",
        QuotationPickerView.as_view(),
        name="search_quotations",
    ),
]
