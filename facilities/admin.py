from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import redirect

from permissions.admin import (
    AccessScopedAdminMixin,
    AccessScopedRelatedListFilter,
    BaseAccessScopedListAdmin,
)

from . import services
from .models import Facility, FacilityList, Reservation


@admin.register(FacilityList)
class FacilityListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass


class ServiceErrorAdminMixin:
    """保存を画面と同じサービス層に通し、断られた理由を Admin の知らせにする（§5.6）。

    サービス層の例外は、Admin の transaction ごと取り消される。
    """

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
            return redirect(request.get_full_path())


@admin.register(Facility)
class FacilityAdmin(ServiceErrorAdminMixin, AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "facility_list", "is_active")
    list_filter = ("is_active", ("facility_list", AccessScopedRelatedListFilter))
    search_fields = ("name", "description")
    readonly_fields = ("created_at", "updated_at")

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        values = {
            "operator": request.user,
            "facility_list": data["facility_list"],
            "name": data["name"],
            "description": data["description"],
            "is_active": data["is_active"],
        }
        if change:
            services.update_facility(obj.pk, **values)
            return
        facility = services.create_facility(**values)
        obj.pk = facility.pk

    def delete_model(self, request, obj):
        services.delete_facility(obj.pk, operator=request.user)

    def delete_queryset(self, request, queryset):
        for facility_id in list(queryset.values_list("pk", flat=True)):
            services.delete_facility(facility_id, operator=request.user)


class ReservationAdminForm(forms.ModelForm):
    class Meta:
        model = Reservation
        fields = ["facility", "title", "start_at", "end_at"]


@admin.register(Reservation)
class ReservationAdmin(ServiceErrorAdminMixin, AccessScopedAdminMixin, admin.ModelAdmin):
    """予定に付いた予約は読み取り専用で、削除もできない（予定の画面から直す。§5.6）。

    単独の予約の変更・削除は、画面と同じサービス層を通す。追加は予約表から行う。
    """

    form = ReservationAdminForm
    list_display = ("title", "facility", "start_at", "end_at", "owner", "event")
    list_filter = (("facility", AccessScopedRelatedListFilter),)
    search_fields = ("title",)
    readonly_fields = ("owner", "event", "created_at", "updated_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        if obj is not None and obj.event_id:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if obj is not None and obj.event_id:
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        services.update_reservation(
            obj.pk,
            operator=request.user,
            facility_id=data["facility"].pk,
            title=data["title"],
            start_at=data["start_at"],
            end_at=data["end_at"],
        )

    def delete_model(self, request, obj):
        services.cancel_reservation(obj.pk, operator=request.user)

    def delete_queryset(self, request, queryset):
        for obj in list(queryset):
            if not self.has_delete_permission(request, obj):
                raise PermissionDenied("削除できない予約が含まれています。")
        for obj in list(queryset):
            services.cancel_reservation(obj.pk, operator=request.user)
