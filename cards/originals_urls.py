from django.urls import path

from . import views, views_owner, views_protected

app_name = "originals"

urlpatterns = [
    path("", views.OriginalListView.as_view(), name="original_list"),
    path("<uuid:pk>/", views.OriginalDetailView.as_view(), name="original_detail"),
    path("<uuid:pk>/image/", views_protected.OriginalImageFileView.as_view(), name="original_image_file"),
    path("<uuid:pk>/masks/<uuid:mask_id>/", views_protected.DebugMaskImageView.as_view(), name="debug_mask_image"),
    path("<uuid:pk>/reassign-owner/", views_owner.OriginalReassignOwnerView.as_view(), name="original_reassign_owner"),
    path("<uuid:pk>/recalc-debug/", views.RecalcDebugView.as_view(), name="recalc_debug"),
    path("<uuid:pk>/manual-crop/", views.ManualCropView.as_view(), name="manual_crop"),
    path(
        "<uuid:pk>/manual-crop/preview/",
        views.ManualPreviewView.as_view(),
        name="manual_crop_preview",
    ),
]
