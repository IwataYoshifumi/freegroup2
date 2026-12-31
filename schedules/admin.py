from django.contrib import admin

from permissions.admin import AccessScopedAdminMixin, BaseAccessScopedListAdmin

from .models import Calendar, FacilityList


@admin.register(Calendar)
class CalendarAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass


@admin.register(FacilityList)
class FacilityListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass
