from django.urls import path

from . import views, views_protected

app_name = "cards"

urlpatterns = [
    path("", views.CardListView.as_view(), name="card_list"),
    path("upload/", views.UploadView.as_view(), name="card_upload"),
    path("bulk-delete/", views.CardBulkDeleteView.as_view(), name="card_bulk_delete"),
    path("<uuid:pk>/", views.CardDetailView.as_view(), name="card_detail"),
    path("<uuid:pk>/image/", views_protected.BusinessCardImageView.as_view(), name="card_image"),
    path("<uuid:pk>/ocr-json/", views_protected.BusinessCardOcrJsonDownloadView.as_view(), name="card_ocr_json"),
    path("<uuid:pk>/edit/", views.CardEditView.as_view(), name="card_edit"),
    path("<uuid:pk>/rotate/", views.CardRotateView.as_view(), name="card_rotate"),
    path("<uuid:pk>/delete/", views.CardDeleteView.as_view(), name="card_delete"),
]
