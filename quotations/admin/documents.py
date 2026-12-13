"""見積書・請求書系モデルの Django 管理画面設定（仕様書 §14-2 / §14-29）。"""

from django.contrib import admin

from quotations.models import Invoice, InvoiceItem, Quotation, QuotationItem


@admin.register(Quotation)
class QuotationAdmin(admin.ModelAdmin):
    list_display = (
        "number",
        "branch_no",
        "title",
        "company",
        "person",
        "status",
        "issued_on",
        "total",
        "currency",
    )
    list_filter = ("status", "currency", "issued_on")
    search_fields = ("number", "title", "recipient_name")
    autocomplete_fields = (
        "deal",
        "revised_from",
        "company",
        "person",
        "previous_person",
        "finalized_by",
        "created_by",
        "updated_by",
    )
    readonly_fields = (
        "status",
        "number",
        "branch_no",
        "revised_from",
        "subtotal",
        "tax_amount",
        "total",
        "tax_breakdown",
        "recipient_name",
        "recipient_address",
        "recipient_title",
        "mail_sending_at",
        "finalized_at",
        "finalized_by",
        "submitted_at",
        "order_token",
        "closed_at",
        "lost_reason",
        "orderer_name",
        "orderer_organization",
        "orderer_email",
        "orderer_phone",
        "customer_order_number",
        "orderer_comment",
        "order_channel",
        "order_ip",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(QuotationItem)
class QuotationItemAdmin(admin.ModelAdmin):
    list_display = ("quotation", "sort_order", "item_type", "name", "quantity", "amount")
    list_filter = ("item_type", "is_overhead")
    search_fields = ("name", "quotation__number")
    autocomplete_fields = ("quotation", "tax_category", "item")
    raw_id_fields = ("parent",)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = (
        "number",
        "title",
        "company",
        "person",
        "status",
        "issued_on",
        "due_on",
        "total",
        "currency",
    )
    list_filter = ("status", "currency", "issued_on")
    search_fields = ("number", "title", "recipient_name")
    autocomplete_fields = (
        "deal",
        "corrected_from",
        "company",
        "person",
        "previous_person",
        "bank_account",
        "finalized_by",
        "created_by",
        "updated_by",
    )
    readonly_fields = (
        "status",
        "number",
        "corrected_from",
        "subtotal",
        "tax_amount",
        "total",
        "tax_breakdown",
        "recipient_name",
        "recipient_address",
        "recipient_title",
        "bank_account_text",
        "registration_number",
        "mail_sending_at",
        "finalized_at",
        "finalized_by",
        "issued_at",
        "paid_on",
        "cancel_reason",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InvoiceItem)
class InvoiceItemAdmin(admin.ModelAdmin):
    list_display = ("invoice", "sort_order", "item_type", "name", "quantity", "amount")
    list_filter = ("item_type",)
    search_fields = ("name", "invoice__number")
    autocomplete_fields = ("invoice", "tax_category", "item")
    raw_id_fields = ("parent",)

    def has_delete_permission(self, request, obj=None):
        return False
