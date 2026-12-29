from django.contrib import admin
from django.core.exceptions import PermissionDenied

from permissions.admin import BaseAccessScopedListAdmin

from .models import Deal, DealList, DealPerson, DealUser


class DealPersonInline(admin.TabularInline):
    """案件管理画面のインライン（仕様書 v1.16 §7.6.1 / §9.2）。"""

    model = DealPerson
    extra = 0
    can_delete = False
    autocomplete_fields = ("person",)

    def get_readonly_fields(self, request, obj=None):
        return ["is_primary", "previous_person"]


@admin.register(Deal)
class DealAdmin(admin.ModelAdmin):
    list_display = ("name", "company", "owner", "stage", "amount", "is_archived")
    list_filter = ("stage", "is_archived", "deal_type", "lead_source")
    search_fields = ("name",)
    fields = (
        "name",
        "company",
        "owner",
        "created_by",
        "updated_by",
        "stage",
        "probability",
        "deal_type",
        "amount",
        "expected_close_date",
        "closed_at",
        "lead_source",
        "source_campaign",
        "lost_reason",
        "memo",
        "is_archived",
    )
    autocomplete_fields = (
        "company",
        "owner",
        "created_by",
        "updated_by",
    )
    inlines = [DealPersonInline]

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return []
        return ["owner", "is_archived"]


@admin.register(DealPerson)
class DealPersonAdmin(admin.ModelAdmin):
    list_display = ("deal", "person", "role", "is_primary", "created_at")
    list_filter = ("role", "is_primary")
    autocomplete_fields = ("deal", "person")

    def get_readonly_fields(self, request, obj=None):
        return ["is_primary", "previous_person"]

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.is_primary:
            return False
        return super().has_delete_permission(request, obj)

    def delete_model(self, request, obj):
        if obj.is_primary:
            raise PermissionDenied("主担当の相手方は削除できません。")
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        if queryset.filter(is_primary=True).exists():
            raise PermissionDenied(
                "選択項目に主担当の相手方が含まれています。個別に確認してください。"
            )
        super().delete_queryset(request, queryset)


@admin.register(DealUser)
class DealUserAdmin(admin.ModelAdmin):
    list_display = ("deal", "user", "role", "created_at")
    list_filter = ("role",)
    autocomplete_fields = ("deal", "user")


@admin.register(DealList)
class DealListAdmin(BaseAccessScopedListAdmin):
    pass
