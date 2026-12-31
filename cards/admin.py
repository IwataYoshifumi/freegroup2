from django.contrib import admin
from django.contrib.auth import get_user_model

from cards.permissions import can_view_original_image
from permissions.admin import AccessScopedAdminMixin, AccessScopedRelatedListFilter

from .models import (
    BusinessCard,
    OriginalImage,
)


@admin.register(OriginalImage)
class OriginalImageAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = (
        "id",
        "user",
        "owner",
        "uploaded_person_list",
        "status",
        "detected_count",
        "created_at",
        "updated_at",
    )
    list_filter = (
        "status",
        ("uploaded_person_list", AccessScopedRelatedListFilter),
        "created_at",
    )
    search_fields = ("id", "user__username", "owner__username", "error_message")
    # v1.5.0: OriginalImage.raw_json は読み出し廃止（BC.raw_json_1/2 を参照）。
    # フィールド自体は物理残置されているが admin の表示からは外す。
    readonly_fields = ("id", "created_at", "updated_at")
    ordering = ("-created_at",)

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj=obj))
        if obj is not None:
            # user（アップロード者）は事実の記録のため変更不可（§4.14）
            if "user" not in ro:
                ro.append("user")
            user = getattr(request, "user", None)
            if (
                user is not None
                and not getattr(user, "is_superuser", False)
                and obj.owner_id != user.id
                and "owner" not in ro
            ):
                ro.append("owner")
        return tuple(ro)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "uploaded_person_list":
            from permissions.services import AccessListService
            from persons.models import PersonList

            user = getattr(request, "user", None)
            editable_ids = AccessListService.editable_person_list_ids(user)
            kwargs["queryset"] = PersonList.objects.filter(
                pk__in=editable_ids, is_disabled=False
            ).order_by("name")
        elif db_field.name == "owner":
            from permissions.migration_audit import eligible_active_user_q

            kwargs["queryset"] = (
                get_user_model()
                .objects.filter(eligible_active_user_q())
                .order_by("username")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_form(self, request, obj=None, **kwargs):
        from django.db.models import Q
        from permissions.migration_audit import eligible_active_user_q

        form = super().get_form(request, obj=obj, **kwargs)
        if obj is not None and getattr(obj, "owner_id", None) is not None and "owner" in form.base_fields:
            form.base_fields["owner"].queryset = (
                get_user_model()
                .objects.filter(eligible_active_user_q() | Q(pk=obj.owner_id))
                .order_by("username")
            )
        return form

    def save_model(self, request, obj, form, change):
        from django.core.exceptions import PermissionDenied
        from permissions.migration_audit import is_roleless_active_user

        if not change:
            if getattr(obj, "owner", None) is not None and is_roleless_active_user(obj.owner):
                raise PermissionDenied(
                    "ロールが設定されていないユーザーは担当者に指定できません。"
                )
        else:
            old_owner_id = (
                OriginalImage.objects.filter(pk=obj.pk)
                .values_list("owner_id", flat=True)
                .first()
            )
            if (
                old_owner_id != obj.owner_id
                and getattr(obj, "owner", None) is not None
                and is_roleless_active_user(obj.owner)
            ):
                raise PermissionDenied(
                    "ロールが設定されていないユーザーは担当者に指定できません。"
                )
        super().save_model(request, obj, form, change)


@admin.register(BusinessCard)
class BusinessCardAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_filter = ("ocr_status", "ocr_result", "created_at")
    search_fields = ("id", "original_image__id", "error_message")
    readonly_fields = (
        "id", "raw_json_1", "raw_json_2", "ocr_status", "claimed_at",
        "error_message", "created_at", "updated_at",
    )
    ordering = ("-created_at",)

    def get_list_display(self, request):
        user = getattr(request, "user", None)

        @admin.display(description="Original image")
        def original_image_col(obj):
            if can_view_original_image(user, obj.original_image):
                return obj.original_image
            return "閲覧権限なし（マスク）"

        return (
            "id",
            original_image_col,
            "card_index",
            "ocr_status",
            "ocr_result",
            "card_image",
            "created_at",
            "updated_at",
        )

    @admin.display(description="Original image")
    def masked_original_image(self, obj):
        return "閲覧権限なし（マスク）"

    @admin.display(description="Raw json 1")
    def masked_raw_json_1(self, obj):
        return "閲覧権限なし（マスク）"

    @admin.display(description="Raw json 2")
    def masked_raw_json_2(self, obj):
        return "閲覧権限なし（マスク）"

    @admin.display(description="Osd json")
    def masked_osd_json(self, obj):
        return "閲覧権限なし（マスク）"

    def _mask_original_fields(self, request, obj):
        if obj is None:
            return False
        return not can_view_original_image(getattr(request, "user", None), obj.original_image)

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj=obj))
        if not self._mask_original_fields(request, obj):
            return fields
        replacements = {
            "original_image": "masked_original_image",
            "raw_json_1": "masked_raw_json_1",
            "raw_json_2": "masked_raw_json_2",
            "osd_json": "masked_osd_json",
        }
        return [replacements.get(f, f) for f in fields]

    def get_readonly_fields(self, request, obj=None):
        ro = list(super().get_readonly_fields(request, obj=obj))
        if not self._mask_original_fields(request, obj):
            return tuple(ro)
        masked = (
            "masked_original_image",
            "masked_raw_json_1",
            "masked_raw_json_2",
            "masked_osd_json",
        )
        for name in masked:
            if name not in ro:
                ro.append(name)
        return tuple(ro)
