"""お客様向け公開ページ（発注確認ページ・Web 発注・PDF・ロゴ）の URL 定義（仕様書 §16.2 P1〜P5）。"""

from django.urls import path

from quotations.views import (
    PublicQuotationLogoView,
    PublicQuotationOrderConfirmView,
    PublicQuotationOrderDetailView,
    PublicQuotationOrderDoneView,
    PublicQuotationOrderFormPdfView,
    PublicQuotationOrderInputView,
    PublicQuotationPdfView,
)

urlpatterns = [
    path(
        "q/<str:token>/",
        PublicQuotationOrderDetailView.as_view(),
        name="public_quotation_detail",
    ),
    path(
        "q/<str:token>/order/",
        PublicQuotationOrderInputView.as_view(),
        name="public_quotation_order",
    ),
    path(
        "q/<str:token>/order/confirm/",
        PublicQuotationOrderConfirmView.as_view(),
        name="public_quotation_order_confirm",
    ),
    path(
        "q/<str:token>/order/done/",
        PublicQuotationOrderDoneView.as_view(),
        name="public_quotation_order_done",
    ),
    path(
        "q/<str:token>/pdf/",
        PublicQuotationPdfView.as_view(),
        name="public_quotation_pdf",
    ),
    path(
        "q/<str:token>/order-form/",
        PublicQuotationOrderFormPdfView.as_view(),
        name="public_quotation_order_form_pdf",
    ),
    path(
        "q/<str:token>/logo/",
        PublicQuotationLogoView.as_view(),
        name="public_quotation_logo",
    ),
]
