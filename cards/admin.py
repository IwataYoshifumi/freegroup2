from django.contrib import admin

from permissions.admin import AccessScopedAdminMixin, AccessScopedRelatedListFilter

from .models import (
    BusinessCard,
    OriginalImage,
)


@admin.register(OriginalImage)
class OriginalImageAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "uploaded_person_list",
        "status",
        "detected_count",
        "created_at",
        "updated_at",
    )
    list_filter = (
        "status",
        ("uploaded_person_list", AccessScopedRelatedListFilter),
        "created_at",
    )
    search_fields = ("id", "user__username", "error_message")
    # v1.5.0: OriginalImage.raw_json は読み出し廃止（BC.raw_json_1/2 を参照）。
    # フィールド自体は物理残置されているが admin の表示からは外す。
    readonly_fields = ("id", "created_at", "updated_at")
    ordering = ("-created_at",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "uploaded_person_list":
            from permissions.services import AccessListService
            from persons.models import PersonList

            user = getattr(request, "user", None)
            editable_ids = AccessListService.editable_person_list_ids(user)
            kwargs["queryset"] = PersonList.objects.filter(
                pk__in=editable_ids, is_disabled=False
            ).order_by("name")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(BusinessCard)
class BusinessCardAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = (
        "id", "original_image", "card_index", "ocr_status", "ocr_result",
        "card_image", "created_at", "updated_at",
    )
    list_filter = ("ocr_status", "ocr_result", "created_at")
    search_fields = ("id", "original_image__id", "error_message")
    readonly_fields = (
        "id", "raw_json_1", "raw_json_2", "ocr_status", "claimed_at",
        "error_message", "created_at", "updated_at",
    )
    ordering = ("-created_at",)
