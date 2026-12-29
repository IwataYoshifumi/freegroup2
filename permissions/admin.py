"""5リスト共通 Django Admin 設定（デフォルトリストの無効化・削除拒否、ACL管理者確認）。"""

from __future__ import annotations

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError

from permissions.models import AccessList


class BaseAccessScopedListAdmin(admin.ModelAdmin):
    """5つのアクセス範囲リスト共通の ModelAdmin。"""

    list_display = (
        "name",
        "access_list",
        "edit_scope",
        "is_disabled",
        "is_default",
        "updated_at",
    )
    list_filter = ("is_disabled", "is_default", "edit_scope")
    search_fields = ("name", "description")
    ordering = ("name",)

    def _can_manage_obj(self, request, obj) -> bool:
        from permissions.services import AccessListService

        if getattr(request.user, "is_superuser", False):
            return True
        if obj is None:
            return True
        return obj.access_list_id in AccessListService.administrable_access_list_ids(
            request.user
        )

    def get_readonly_fields(self, request, obj=None):
        readonly = ["is_default", "created_by", "created_at", "updated_at"]
        if obj is not None and obj.is_default:
            readonly.append("is_disabled")
        return readonly

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "access_list":
            from permissions.services import AccessListService

            admin_ids = AccessListService.administrable_access_list_ids(request.user)
            kwargs["queryset"] = AccessList.objects.filter(pk__in=admin_ids).order_by(
                "name"
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj=obj):
            return False
        return self._can_manage_obj(request, obj)

    def has_delete_permission(self, request, obj=None):
        if not super().has_delete_permission(request, obj=obj):
            return False
        if obj is not None and obj.is_default:
            return False
        return self._can_manage_obj(request, obj)

    def save_model(self, request, obj, form, change):
        from permissions.services import AccessListService

        if obj.is_default and obj.is_disabled:
            AccessListService.record_default_list_rejection(
                obj, operator=request.user, attempted_action="disable"
            )
            raise ValidationError("デフォルトのリストは無効化できません。")

        if not getattr(request.user, "is_superuser", False):
            admin_ids = AccessListService.administrable_access_list_ids(request.user)
            if obj.access_list_id not in admin_ids:
                raise PermissionDenied("選択したアクセスリストの管理者ではありません。")
            if change and obj.pk is not None:
                old_acl_id = (
                    self.model.objects.filter(pk=obj.pk)
                    .values_list("access_list_id", flat=True)
                    .first()
                )
                if old_acl_id is not None and old_acl_id not in admin_ids:
                    raise PermissionDenied("このリストのアクセスリスト管理者ではありません。")

        if not change and not getattr(obj, "created_by_id", None):
            obj.created_by = request.user
        super().save_model(request, obj, form, change)

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        protected_list = list(protected)
        for obj in objs:
            if obj.is_default:
                protected_list.append(
                    f"「{obj.name}」はデフォルトのリストのため削除できません。"
                )
            elif not self._can_manage_obj(request, obj):
                protected_list.append(
                    f"「{obj.name}」のアクセスリスト管理者ではないため削除できません。"
                )
        return deleted_objects, model_count, perms_needed, protected_list

    def delete_model(self, request, obj):
        from permissions.services import AccessListService

        if obj.is_default:
            AccessListService.record_default_list_rejection(
                obj, operator=request.user, attempted_action="delete"
            )
            raise ValidationError("デフォルトのリストは削除できません。")
        if not self._can_manage_obj(request, obj):
            raise PermissionDenied("このリストを削除する権限がありません。")
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from permissions.services import AccessListService

        objs = list(queryset)
        for obj in objs:
            if obj.is_default:
                AccessListService.record_default_list_rejection(
                    obj, operator=request.user, attempted_action="delete"
                )
                raise ValidationError("デフォルトのリストは削除できません。")
            if not self._can_manage_obj(request, obj):
                raise PermissionDenied("このリストを削除する権限がありません。")
        super().delete_queryset(request, queryset)
