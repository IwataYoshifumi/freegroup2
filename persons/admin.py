from django.contrib import admin

from permissions.admin import BaseAccessScopedListAdmin

from .models import Person, PersonList


@admin.register(Person)
class PersonAdmin(admin.ModelAdmin):
    list_display = ("id", "created_at", "updated_at")
    list_filter = ("created_at",)
    search_fields = ("id",)
    readonly_fields = ("id", "created_at", "updated_at")
    ordering = ("-created_at",)


@admin.register(PersonList)
class PersonListAdmin(BaseAccessScopedListAdmin):
    pass
