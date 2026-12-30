"""マスタ系モデルの Django 管理画面設定（仕様書 §14-2 / §14-29 / 付録A.11）。"""

from django.contrib import admin

from permissions.admin import AccessScopedAdminMixin, BaseAccessScopedListAdmin
from quotations.models import (
    BankAccount,
    CompanyProfile,
    DocumentNumberSequence,
    Item,
    ItemCategory,
    QuotationList,
    TaxCategory,
)


@admin.register(QuotationList)
class QuotationListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass


@admin.register(CompanyProfile)
class CompanyProfileAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "company_name",
        "registration_number",
        "default_currency",
        "quotation_prefix",
        "invoice_prefix",
        "updated_at",
    )
    autocomplete_fields = ("updated_by",)
    readonly_fields = ("id", "updated_at")

    def has_add_permission(self, request):
        return not CompanyProfile.objects.exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(BankAccount)
class BankAccountAdmin(admin.ModelAdmin):
    list_display = (
        "bank_name",
        "branch_name",
        "account_type",
        "account_number",
        "account_holder",
        "is_default",
        "sort_order",
        "is_active",
    )
    list_filter = ("account_type", "is_default", "is_active")
    search_fields = ("bank_name", "branch_name", "account_number", "account_holder")

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(TaxCategory)
class TaxCategoryAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "kind",
        "rate",
        "print_label",
        "is_default",
        "is_reduced",
        "sort_order",
        "is_active",
    )
    list_filter = ("kind", "is_default", "is_reduced", "is_active")
    search_fields = ("name", "print_label")

    def get_readonly_fields(self, request, obj=None):
        readonly = ["is_default"]
        if obj is not None and obj.is_used():
            readonly.extend(["kind", "rate", "is_reduced"])
        return readonly

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DocumentNumberSequence)
class DocumentNumberSequenceAdmin(admin.ModelAdmin):
    list_display = ("doc_type", "year", "last_number")
    list_filter = ("doc_type", "year")
    readonly_fields = ("doc_type", "year", "last_number")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ItemCategory)
class ItemCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "sort_order", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name",)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Item)
class ItemAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "model_number",
        "maker_name",
        "category",
        "currency",
        "standard_unit_price",
        "is_active",
        "sort_order",
    )
    list_filter = ("is_active", "currency", "category")
    search_fields = ("name", "maker_name", "model_number")
    autocomplete_fields = (
        "category",
        "default_tax_category",
        "created_by",
        "updated_by",
    )
    readonly_fields = ("created_at", "updated_at")

    def has_delete_permission(self, request, obj=None):
        return False
