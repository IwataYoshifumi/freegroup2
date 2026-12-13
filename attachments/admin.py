from django.contrib import admin

from .models import Attachment


@admin.register(Attachment)
class AttachmentAdmin(admin.ModelAdmin):
    list_display = (
        "original_filename",
        "deal",
        "activity",
        "quotation",
        "invoice",
        "quotation_item",
        "auto_generated_kind",
        "uploaded_by",
        "created_at",
    )
    list_filter = ("auto_generated_kind",)
    search_fields = ("original_filename", "memo")
    autocomplete_fields = (
        "deal",
        "activity",
        "quotation",
        "invoice",
        "uploaded_by",
    )
    raw_id_fields = ("quotation_item",)
    readonly_fields = ("auto_generated_kind",)

    def has_delete_permission(self, request, obj=None):
        return False
