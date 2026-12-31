from django.contrib import admin

from permissions.admin import AccessScopedAdminMixin, BaseAccessScopedListAdmin

from .models import TaskList


@admin.register(TaskList)
class TaskListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass
