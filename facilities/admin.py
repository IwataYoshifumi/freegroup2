from django.contrib import admin

from permissions.admin import AccessScopedAdminMixin, BaseAccessScopedListAdmin

from .models import FacilityList


@admin.register(FacilityList)
class FacilityListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass
