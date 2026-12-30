from django.contrib import admin
from django.core.exceptions import PermissionDenied

from activities.permissions import (
    can_add_activity_participant,
    can_edit_activity,
    editable_activity_list_ids,
)
from permissions.admin import AccessScopedAdminMixin, BaseAccessScopedListAdmin

from .models import Activity, ActivityList, ActivityPerson, ActivityUser


class _ActivityListAdminMixin:
    """活動記録の Admin における活動リスト・owner 迂回防止（§4.13.2 / §4.5）。"""

    def _can_reassign_activity_list(self, request, obj) -> bool:
        from permissions.services import AccessListService

        user = getattr(request, "user", None)
        if getattr(user, "is_superuser", False):
            return True
        if obj is None:
            return True
        if user is None or not user.has_perm("activities.change_activitylist"):
            return False
        if obj.activity_list_id is None:
            return False
        admin_acl_ids = AccessListService.administrable_access_list_ids(user)
        return obj.activity_list.access_list_id in admin_acl_ids

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj=obj))
        if obj is not None:
            if "owner" not in readonly:
                readonly.append("owner")
            if (
                not self._can_reassign_activity_list(request, obj)
                and "activity_list" not in readonly
            ):
                readonly.append("activity_list")
        return readonly

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "activity_list":
            user = getattr(request, "user", None)
            editable_ids = editable_activity_list_ids(user)
            kwargs["queryset"] = ActivityList.objects.filter(
                pk__in=editable_ids,
                is_disabled=False,
            ).order_by("name")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        from permissions.services import AccessListService

        editable_ids = set(editable_activity_list_ids(request.user))
        if change:
            old_al_id = (
                self.model.objects.filter(pk=obj.pk)
                .values_list("activity_list_id", flat=True)
                .first()
            )
            if old_al_id != obj.activity_list_id and not getattr(
                request.user, "is_superuser", False
            ):
                old_al = (
                    ActivityList.objects.filter(pk=old_al_id).first()
                    if old_al_id is not None
                    else None
                )
                admin_acl_ids = AccessListService.administrable_access_list_ids(
                    request.user
                )
                if (
                    not request.user.has_perm("activities.change_activitylist")
                    or old_al is None
                    or old_al.access_list_id not in admin_acl_ids
                ):
                    raise PermissionDenied("元の活動リストを変更する権限がありません。")
                if (
                    obj.activity_list_id is not None
                    and obj.activity_list_id not in editable_ids
                ):
                    raise PermissionDenied("選択した活動リストへの編集権限がありません。")
        else:
            if not getattr(obj, "owner_id", None):
                obj.owner = request.user
            if not getattr(obj, "created_by_id", None):
                obj.created_by = request.user
            if (
                obj.activity_list_id is not None
                and not getattr(request.user, "is_superuser", False)
                and obj.activity_list_id not in editable_ids
            ):
                raise PermissionDenied("選択した活動リストへの編集権限がありません。")

        super().save_model(request, obj, form, change)


@admin.register(Activity)
class ActivityAdmin(AccessScopedAdminMixin, _ActivityListAdminMixin, admin.ModelAdmin):
    list_display = (
        "activity_type",
        "direction",
        "occurred_at",
        "activity_list",
        "owner",
        "user",
        "deal",
        "campaign",
        "is_archived",
    )
    list_filter = ("activity_type", "direction", "is_archived")
    search_fields = ("subject", "memo")
    autocomplete_fields = ("deal", "owner", "user", "created_by")

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj=obj))
        if obj is not None and "is_archived" not in readonly:
            readonly.append("is_archived")
        return readonly


@admin.register(ActivityPerson)
class ActivityPersonAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("activity", "person", "role", "created_at")
    list_filter = ("role",)
    autocomplete_fields = ("activity", "person")

    def get_readonly_fields(self, request, obj=None):
        return ["previous_person"]


@admin.register(ActivityUser)
class ActivityUserAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("activity", "user", "role", "created_at")
    list_filter = ("role",)
    autocomplete_fields = ("activity", "user")

    def save_model(self, request, obj, form, change):
        if obj.activity_id is None or not can_edit_activity(request.user, obj.activity):
            raise PermissionDenied("この活動を編集する権限がありません。")
        if not can_add_activity_participant(obj.activity, obj.user):
            raise PermissionDenied(
                "対象ユーザーはこの活動の実効リストの閲覧権限がないため追加できません。"
            )
        super().save_model(request, obj, form, change)


@admin.register(ActivityList)
class ActivityListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass
