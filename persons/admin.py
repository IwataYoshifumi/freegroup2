from django.contrib import admin
from django.core.exceptions import PermissionDenied

from permissions.admin import (
    AccessScopedAdminMixin,
    AccessScopedRelatedListFilter,
    BaseAccessScopedListAdmin,
)

from .models import Person, PersonList


@admin.register(Person)
class PersonAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("id", "person_list", "status", "created_at", "updated_at")
    list_filter = (
        "status",
        ("person_list", AccessScopedRelatedListFilter),
        "created_at",
    )
    search_fields = ("id",)
    ordering = ("-created_at",)

    def _can_reassign_person_list(self, request, obj) -> bool:
        from permissions.services import AccessListService

        user = getattr(request, "user", None)
        if getattr(user, "is_superuser", False):
            return True
        if obj is None:
            return True
        if user is None or not user.has_perm("persons.change_personlist"):
            return False
        if obj.person_list_id is None:
            return False
        admin_acl_ids = AccessListService.administrable_access_list_ids(user)
        return obj.person_list.access_list_id in admin_acl_ids

    def get_readonly_fields(self, request, obj=None):
        readonly = ["id", "created_at", "updated_at"]
        if obj is not None and not self._can_reassign_person_list(request, obj):
            readonly.append("person_list")
        return readonly

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "person_list":
            from permissions.services import AccessListService

            user = getattr(request, "user", None)
            editable_ids = AccessListService.editable_person_list_ids(user)
            kwargs["queryset"] = PersonList.objects.filter(
                pk__in=editable_ids, is_disabled=False
            ).order_by("name")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        from permissions.services import AccessListService

        editable_ids = set(AccessListService.editable_person_list_ids(request.user))
        if change:
            old_pl_id = (
                Person.objects.filter(pk=obj.pk)
                .values_list("person_list_id", flat=True)
                .first()
            )
            if old_pl_id is not None and old_pl_id != obj.person_list_id:
                old_pl = PersonList.objects.filter(pk=old_pl_id).first()
                if not getattr(request.user, "is_superuser", False):
                    admin_acl_ids = AccessListService.administrable_access_list_ids(
                        request.user
                    )
                    if (
                        not request.user.has_perm("persons.change_personlist")
                        or old_pl is None
                        or old_pl.access_list_id not in admin_acl_ids
                    ):
                        raise PermissionDenied("元のパーソンリストを変更する権限がありません。")
                    if obj.person_list_id not in editable_ids:
                        raise PermissionDenied(
                            "選択したパーソンリストへの編集権限がありません。"
                        )
        elif not getattr(request.user, "is_superuser", False):
            if obj.person_list_id not in editable_ids:
                raise PermissionDenied("選択したパーソンリストへの編集権限がありません。")

        super().save_model(request, obj, form, change)


@admin.register(PersonList)
class PersonListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass
