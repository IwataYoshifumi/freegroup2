from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.shortcuts import redirect

from permissions.admin import (
    AccessScopedAdminMixin,
    AccessScopedRelatedListFilter,
    BaseAccessScopedListAdmin,
)
from persons.models import Person

from . import services, template_services
from .models import Task, TaskList, TaskPerson, TaskTemplate, TaskTemplateItem, TaskUser


@admin.register(TaskList)
class TaskListAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass


class TaskAdminForm(forms.ModelForm):
    class Meta:
        model = Task
        fields = ["title", "memo", "due_date"]


class _ReadOnlyInline(admin.TabularInline):
    """参加者・相手は、画面から直す（サービス層と操作ログを通すため）。"""

    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return True


class TaskUserInline(_ReadOnlyInline):
    model = TaskUser
    fields = ("user", "created_at")
    readonly_fields = fields


class TaskPersonInline(_ReadOnlyInline):
    model = TaskPerson
    fields = ("person", "previous_person", "created_at")
    readonly_fields = fields

    def get_queryset(self, request):
        # 名前は、そのパーソンを見られる人にだけ出す
        return (
            super()
            .get_queryset(request)
            .filter(person__in=Person.objects.visible_for(request.user))
        )


@admin.register(Task)
class TaskAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    """タスクの追加はできない。木の形・完了・担当者は、画面から直す（§5.6）。"""

    form = TaskAdminForm
    list_display = ("title", "task_list", "parent", "due_date", "owner", "completed_at")
    list_filter = (("task_list", AccessScopedRelatedListFilter),)
    search_fields = ("title",)
    inlines = [TaskUserInline, TaskPersonInline]
    # 木の形・完了・担当者は、直接書き換えさせない（ロック・段数・完了のきまり・操作ログを通らないため）
    readonly_fields = (
        "task_list",
        "root",
        "parent",
        "is_sequential",
        "sort_order",
        "owner",
        "completed_at",
        "completed_by",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        if not getattr(request.user, "is_superuser", False):
            return False
        return super().has_delete_permission(request, obj)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
            return redirect(request.get_full_path())

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        services.update_task(
            obj.pk,
            operator=request.user,
            title=data["title"],
            memo=data["memo"],
            due_date=data["due_date"],
            is_sequential=obj.is_sequential,
            participants=[row.user for row in obj.task_users.select_related("user")],
            persons=[row.person for row in obj.task_persons.select_related("person")],
        )

    def delete_model(self, request, obj):
        services.delete_task(obj.pk, operator=request.user)

    def delete_queryset(self, request, queryset):
        for task_id in list(queryset.values_list("pk", flat=True)):
            # 親を消すと子も消えるので、残っているものだけを消す
            if Task.objects.filter(pk=task_id).exists():
                services.delete_task(task_id, operator=request.user)


class TaskTemplateAdminForm(forms.ModelForm):
    class Meta:
        model = TaskTemplate
        fields = ["name", "description"]


class TaskTemplateItemInline(_ReadOnlyInline):
    """項目は、画面から直す（木の形・段数・操作ログを通すため）。"""

    model = TaskTemplateItem
    fields = ("title", "parent", "participant", "due_offset_days", "is_sequential", "sort_order")
    readonly_fields = fields

    # 画面の呼び名は「参加者」（モデルの項目名は assignee のまま）
    @admin.display(description="参加者")
    def participant(self, obj):
        return obj.assignee


@admin.register(TaskTemplate)
class TaskTemplateAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    """テンプレートの追加はできない。置き場と項目は、画面から直す（§5.6）。"""

    form = TaskTemplateAdminForm
    list_display = ("name", "task_list", "created_by", "updated_at")
    list_filter = (("task_list", AccessScopedRelatedListFilter),)
    search_fields = ("name",)
    inlines = [TaskTemplateItemInline]
    readonly_fields = ("task_list", "created_by", "updated_by", "created_at", "updated_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        if not getattr(request.user, "is_superuser", False):
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        template_services.update_template(
            obj.pk,
            operator=request.user,
            name=data["name"],
            task_list=obj.task_list,
            description=data["description"],
        )

    def delete_model(self, request, obj):
        template_services.delete_template(obj.pk, operator=request.user)

    def delete_queryset(self, request, queryset):
        for template_id in list(queryset.values_list("pk", flat=True)):
            template_services.delete_template(template_id, operator=request.user)
