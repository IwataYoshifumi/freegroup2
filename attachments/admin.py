from django.contrib import admin

from permissions.admin import AccessScopedAdminMixin

from .models import Attachment


@admin.register(Attachment)
class AttachmentAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = (
        "original_filename",
        "deal",
        "activity",
        "quotation",
        "invoice",
        "quotation_item",
        "event",
        "task",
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
        "event",
        "task",
        "uploaded_by",
    )
    raw_id_fields = ("quotation_item",)
    readonly_fields = ("auto_generated_kind",)
