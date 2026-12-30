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


def _filter_scoped_admin_queryset(model, user, qs):
    """Django Admin 用のモデル別可視範囲フィルタを一元化する（§4.17）。

    全件閲覧はスーパーユーザーのみ。ModelAdmin の get_queryset / autocomplete /
    formfield_for_foreignkey / list_filter から共通で呼び出す。
    """
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return qs.none()
    if getattr(user, "is_superuser", False):
        return qs

    from permissions.services import AccessListService

    app_label = model._meta.app_label
    model_name = model._meta.model_name
    key = (app_label, model_name)

    if key == ("deals", "deal"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key in {("deals", "dealperson"), ("deals", "dealuser")}:
        from deals.models import Deal

        return qs.filter(deal_id__in=Deal.objects.visible_for(user).values("pk"))
    if key == ("deals", "deallist"):
        return qs.filter(pk__in=AccessListService.accessible_deal_list_ids(user))

    if key == ("persons", "person"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("persons", "personlist"):
        return qs.filter(pk__in=AccessListService.accessible_person_list_ids(user))

    if key == ("contacts", "contact"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("contacts", "contactfieldconfidence"):
        from contacts.models import Contact

        return qs.filter(contact_id__in=Contact.objects.visible_for(user).values("pk"))

    if key == ("cards", "originalimage"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("cards", "businesscard"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))

    if key == ("duplicates", "duplicatecandidate"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("duplicates", "personmergelog"):
        if not (
            user.has_perm("persons.view_person") or user.has_perm("persons.merge_person")
        ):
            return qs.none()
        accessible_ids = set(AccessListService.accessible_person_list_ids(user))
        if not accessible_ids:
            return qs.none()
        return qs.filter(
            surviving_person__person_list_id__in=accessible_ids,
            merged_person__person_list_id__in=accessible_ids,
        )

    return qs


class AccessScopedRelatedListFilter(admin.RelatedFieldListFilter):
    """list_filter に見えないレコード・リスト名を出さない共通フィルタ（§4.17）。"""

    def field_choices(self, field, request, model_admin):
        target_model = field.remote_field.model
        scoped_qs = _filter_scoped_admin_queryset(
            target_model, request.user, target_model._default_manager.all()
        )
        return field.get_choices(
            include_blank=False,
            limit_choices_to={"pk__in": list(scoped_qs.values_list("pk", flat=True))},
        )


class AccessScopedAdminMixin:
    """ACL 対象モデル用 Django Admin の共通 Mixin（§4.17）。

    get_queryset / formfield_for_foreignkey / autocomplete（get_search_results）を
    一元的にスーパーユーザー以外の可視範囲へ絞り込む。
    """

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return _filter_scoped_admin_queryset(
            self.model, getattr(request, "user", None), qs
        )

    def get_search_results(self, request, queryset, search_term):
        qs, may_have_duplicates = super().get_search_results(
            request, queryset, search_term
        )
        return (
            _filter_scoped_admin_queryset(
                self.model, getattr(request, "user", None), qs
            ),
            may_have_duplicates,
        )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        target_model = getattr(db_field.remote_field, "model", None)
        user = getattr(request, "user", None)
        if (
            target_model is not None
            and user is not None
            and not getattr(user, "is_superuser", False)
        ):
            base_qs = kwargs.get("queryset")
            if base_qs is None:
                base_qs = target_model._default_manager.all()
            kwargs["queryset"] = _filter_scoped_admin_queryset(
                target_model, user, base_qs
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)
