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

from . import services
from .models import Calendar, Event, EventPerson, EventUser


@admin.register(Calendar)
class CalendarAdmin(AccessScopedAdminMixin, BaseAccessScopedListAdmin):
    pass


class EventAdminForm(forms.ModelForm):
    """予定の Admin の入力チェック（画面と同じ決まりを通す）。"""

    request = None

    class Meta:
        model = Event
        fields = [
            "calendar",
            "title",
            "start_at",
            "end_at",
            "is_all_day",
            "place",
            "memo",
            "deal",
        ]

    def clean(self):
        cleaned = super().clean()
        if self.instance.pk is None:
            return cleaned
        original = Event.objects.select_related("calendar", "owner").get(pk=self.instance.pk)
        user = self.request.user
        calendar = cleaned.get("calendar")
        if calendar is not None and calendar.pk != original.calendar_id:
            services.validate_event_calendar_move(user, original, calendar)
        deal = cleaned.get("deal")
        if deal is not None and deal.pk != original.deal_id:
            services.validate_event_deal(user, deal)
        return cleaned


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


class EventUserInline(_ReadOnlyInline):
    model = EventUser
    fields = ("user", "created_at")
    readonly_fields = fields


class EventPersonInline(_ReadOnlyInline):
    model = EventPerson
    fields = ("person", "previous_person", "created_at")
    readonly_fields = fields

    def get_queryset(self, request):
        # 名前は、そのパーソンを見られる人にだけ出す
        return (
            super()
            .get_queryset(request)
            .filter(person__in=Person.objects.visible_for(request.user))
        )


@admin.register(Event)
class EventAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    """予定の追加はできない。変更と削除は、画面と同じサービス層を通す（§5.6）。"""

    form = EventAdminForm
    list_display = ("title", "calendar", "start_at", "end_at", "is_all_day", "owner")
    list_filter = ("is_all_day", ("calendar", AccessScopedRelatedListFilter))
    search_fields = ("title", "place")
    inlines = [EventUserInline, EventPersonInline]
    readonly_fields = (
        "owner",
        "repeat_group",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        return type(form.__name__, (form,), {"request": request})

    def has_add_permission(self, request):
        return False

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        # 施設が空いていない・施設の予約を変えられないときは、理由を出して取り消す
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except ValidationError as exc:
            self.message_user(request, " ".join(exc.messages), messages.ERROR)
            return redirect(request.get_full_path())

    def get_deleted_objects(self, objs, request):
        deleted, model_count, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        # 予約の画面からは予定の予約を消せないが、予定の削除（スーパーユーザー）では一緒に消える
        if request.user.is_superuser:
            perms_needed.discard("予約")
        return deleted, model_count, perms_needed, protected

    def has_delete_permission(self, request, obj=None):
        if not getattr(request.user, "is_superuser", False):
            return False
        return super().has_delete_permission(request, obj)

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        services.update_event(
            obj.pk,
            operator=request.user,
            calendar=data["calendar"],
            title=data["title"],
            start_at=data["start_at"],
            end_at=data["end_at"],
            is_all_day=data["is_all_day"],
            place=data["place"],
            memo=data["memo"],
            deal=data["deal"],
            participants=[row.user for row in obj.event_users.select_related("user")],
            persons=[row.person for row in obj.event_persons.select_related("person")],
        )

    def delete_model(self, request, obj):
        services.delete_event(obj.pk, operator=request.user)

    def delete_queryset(self, request, queryset):
        for event_id in list(queryset.values_list("pk", flat=True)):
            services.delete_event(event_id, operator=request.user)
