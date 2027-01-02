from django.contrib import admin
from django.core.exceptions import PermissionDenied

from permissions.admin import (
    AccessScopedAdminMixin,
    AccessScopedRelatedListFilter,
    BaseAccessScopedListAdmin,
)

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
class DealAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "deal_list", "company", "owner", "stage", "amount", "is_archived")
    list_filter = (
        "stage",
        "is_archived",
        "deal_type",
        "lead_source",
        ("deal_list", AccessScopedRelatedListFilter),
    )
    search_fields = ("name",)
    fields = (
        "name",
        "deal_list",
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

    def _can_reassign_deal_list(self, request, obj) -> bool:
        from permissions.services import AccessListService

        user = getattr(request, "user", None)
        if getattr(user, "is_superuser", False):
            return True
        if obj is None:
            return True
        if user is None or not user.has_perm("deals.change_deallist"):
            return False
        if obj.deal_list_id is None:
            return False
        admin_acl_ids = AccessListService.administrable_access_list_ids(user)
        return obj.deal_list.access_list_id in admin_acl_ids

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return []
        readonly = ["owner", "is_archived"]
        if not self._can_reassign_deal_list(request, obj):
            readonly.append("deal_list")
        return readonly

    def get_form(self, request, obj=None, **kwargs):
        from django.contrib.auth import get_user_model
        from django.db.models import Q
        from permissions.migration_audit import eligible_active_user_q

        form = super().get_form(request, obj=obj, **kwargs)
        if "owner" in form.base_fields:
            user_q = eligible_active_user_q()
            if obj is not None and obj.owner_id is not None:
                user_q = user_q | Q(pk=obj.owner_id)
            form.base_fields["owner"].queryset = (
                get_user_model().objects.filter(user_q).order_by("username")
            )
        return form

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "deal_list":
            from permissions.services import AccessListService

            user = getattr(request, "user", None)
            editable_ids = AccessListService.editable_deal_list_ids(user)
            kwargs["queryset"] = DealList.objects.filter(
                pk__in=editable_ids, is_disabled=False
            ).order_by("name")
        elif db_field.name == "owner":
            from django.contrib.auth import get_user_model
            from permissions.migration_audit import eligible_active_user_q

            kwargs["queryset"] = (
                get_user_model().objects.filter(eligible_active_user_q()).order_by("username")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        from permissions.migration_audit import is_roleless_active_user
        from permissions.services import AccessListService

        editable_ids = set(AccessListService.editable_deal_list_ids(request.user))
        if change:
            old_owner_id = (
                Deal.objects.filter(pk=obj.pk)
                .values_list("owner_id", flat=True)
                .first()
            )
            if (
                old_owner_id != obj.owner_id
                and getattr(obj, "owner", None) is not None
                and is_roleless_active_user(obj.owner)
            ):
                raise PermissionDenied(
                    "ロールが設定されていないユーザーは案件オーナーに指定できません。"
                )
            old_dl_id = (
                Deal.objects.filter(pk=obj.pk)
                .values_list("deal_list_id", flat=True)
                .first()
            )
            if old_dl_id is not None and old_dl_id != obj.deal_list_id:
                old_dl = DealList.objects.filter(pk=old_dl_id).first()
                if not getattr(request.user, "is_superuser", False):
                    admin_acl_ids = AccessListService.administrable_access_list_ids(
                        request.user
                    )
                    if (
                        not request.user.has_perm("deals.change_deallist")
                        or old_dl is None
                        or old_dl.access_list_id not in admin_acl_ids
                    ):
                        raise PermissionDenied("元の案件リストを変更する権限がありません。")
                    if obj.deal_list_id not in editable_ids:
                        raise PermissionDenied(
                            "選択した案件リストへの編集権限がありません。"
                        )
        elif not getattr(request.user, "is_superuser", False):
            if obj.deal_list_id not in editable_ids:
                raise PermissionDenied("選択した案件リストへの編集権限がありません。")
        if not change and getattr(obj, "owner", None) is not None and is_roleless_active_user(obj.owner):
            raise PermissionDenied(
                "ロールが設定されていないユーザーは案件オーナーに指定できません。"
            )

        super().save_model(request, obj, form, change)


@admin.register(DealPerson)
class DealPersonAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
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
class DealUserAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("deal", "user", "role", "created_at")
    list_filter = ("role",)
    autocomplete_fields = ("deal", "user")

    def get_form(self, request, obj=None, **kwargs):
        from django.contrib.auth import get_user_model
        from django.db.models import Q
        from permissions.migration_audit import eligible_active_user_q

        form = super().get_form(request, obj=obj, **kwargs)
        if "user" in form.base_fields:
            user_q = eligible_active_user_q()
            if obj is not None and obj.user_id is not None:
                user_q = user_q | Q(pk=obj.user_id)
            form.base_fields["user"].queryset = (
                get_user_model().objects.filter(user_q).order_by("username")
            )
        return form

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "user":
            from django.contrib.auth import get_user_model
            from permissions.migration_audit import eligible_active_user_q

            kwargs["queryset"] = (
                get_user_model().objects.filter(eligible_active_user_q()).order_by("username")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        from deals.permissions import can_edit_deal
        from permissions.services import AccessListService

        if obj.deal_id is None or not can_edit_deal(request.user, obj.deal):
            raise PermissionDenied("この案件を編集する権限がありません。")
        old_pair = (
            DealUser.objects.filter(pk=obj.pk)
            .values_list("deal_id", "user_id")
            .first()
            if change
            else None
        )
        if (not change or old_pair != (obj.deal_id, obj.user_id)) and (
            not AccessListService.can_add_deal_participant(obj.deal, obj.user)
        ):
            raise PermissionDenied(
                "対象ユーザーはこの案件リストの閲覧権限がないため追加できません。"
            )
        super().save_model(request, obj, form, change)


@admin.register(DealList)
class DealListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass
