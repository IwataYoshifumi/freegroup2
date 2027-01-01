"""アクセス範囲リスト共通の Django Admin 設定（デフォルトリストの無効化・削除拒否、ACL管理者確認）。"""

from __future__ import annotations

from django.contrib import admin
from django.core.exceptions import PermissionDenied, ValidationError

from permissions.list_registry import get_list_spec_for_model
from permissions.models import AccessList


class BaseAccessScopedListAdmin(admin.ModelAdmin):
    """アクセス範囲リスト共通の ModelAdmin。"""

    list_display = (
        "name",
        "access_list",
        "edit_scope",
        "is_disabled",
        "is_default",
        "updated_at",
    )
    list_filter = ("is_disabled", "is_default", "edit_scope")
    search_fields = ("name", "description")
    ordering = ("name",)

    def __init__(self, model, admin_site):
        super().__init__(model, admin_site)
        # 編集範囲を持たない種類は、一覧と絞り込みから外す
        spec = get_list_spec_for_model(model)
        if spec is not None and not spec.has_edit_scope:
            self.list_display = tuple(f for f in self.list_display if f != "edit_scope")
            self.list_filter = tuple(f for f in self.list_filter if f != "edit_scope")

    def _can_manage_obj(self, request, obj) -> bool:
        from permissions.services import AccessListService

        if getattr(request.user, "is_superuser", False):
            return True
        if obj is None:
            return True
        return obj.access_list_id in AccessListService.administrable_access_list_ids(
            request.user
        )

    def get_readonly_fields(self, request, obj=None):
        readonly = ["is_default", "created_by", "created_at", "updated_at"]
        if obj is not None and obj.is_default:
            readonly.append("is_disabled")
        return readonly

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "access_list":
            from permissions.services import AccessListService

            admin_ids = AccessListService.administrable_access_list_ids(request.user)
            kwargs["queryset"] = AccessList.objects.filter(pk__in=admin_ids).order_by(
                "name"
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj=obj):
            return False
        return self._can_manage_obj(request, obj)

    def has_delete_permission(self, request, obj=None):
        if not super().has_delete_permission(request, obj=obj):
            return False
        if obj is not None and obj.is_default:
            return False
        return self._can_manage_obj(request, obj)

    def save_model(self, request, obj, form, change):
        from permissions.services import AccessListService

        if obj.is_default and obj.is_disabled:
            AccessListService.record_default_list_rejection(
                obj, operator=request.user, attempted_action="disable"
            )
            raise ValidationError("デフォルトのリストは無効化できません。")

        if not getattr(request.user, "is_superuser", False):
            admin_ids = AccessListService.administrable_access_list_ids(request.user)
            if obj.access_list_id not in admin_ids:
                raise PermissionDenied("選択したアクセスリストの管理者ではありません。")
            if change and obj.pk is not None:
                old_acl_id = (
                    self.model.objects.filter(pk=obj.pk)
                    .values_list("access_list_id", flat=True)
                    .first()
                )
                if old_acl_id is not None and old_acl_id not in admin_ids:
                    raise PermissionDenied("このリストのアクセスリスト管理者ではありません。")

        if not change and not getattr(obj, "created_by_id", None):
            obj.created_by = request.user
        spec = get_list_spec_for_model(self.model)
        if (
            not change
            and spec is not None
            and spec.has_default_color
            and not obj.default_background_color
            and not obj.default_text_color
        ):
            from permissions.list_services import get_next_default_list_colors

            obj.default_background_color, obj.default_text_color = (
                get_next_default_list_colors(self.model)
            )
        super().save_model(request, obj, form, change)

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        protected_list = list(protected)
        for obj in objs:
            if obj.is_default:
                protected_list.append(
                    f"「{obj.name}」はデフォルトのリストのため削除できません。"
                )
            elif not self._can_manage_obj(request, obj):
                protected_list.append(
                    f"「{obj.name}」のアクセスリスト管理者ではないため削除できません。"
                )
        return deleted_objects, model_count, perms_needed, protected_list

    def delete_model(self, request, obj):
        from permissions.services import AccessListService

        if obj.is_default:
            AccessListService.record_default_list_rejection(
                obj, operator=request.user, attempted_action="delete"
            )
            raise ValidationError("デフォルトのリストは削除できません。")
        if not self._can_manage_obj(request, obj):
            raise PermissionDenied("このリストを削除する権限がありません。")
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from permissions.services import AccessListService

        objs = list(queryset)
        for obj in objs:
            if obj.is_default:
                AccessListService.record_default_list_rejection(
                    obj, operator=request.user, attempted_action="delete"
                )
                raise ValidationError("デフォルトのリストは削除できません。")
            if not self._can_manage_obj(request, obj):
                raise PermissionDenied("このリストを削除する権限がありません。")
        super().delete_queryset(request, queryset)


def _filter_scoped_admin_queryset(model, user, qs):
    """そのAdmin自身のモデルの絞り込み（get_queryset・検索用。§4.17）。

    分岐のないモデルは、スーパーユーザー以外には0件にする（絞り忘れを事故にしない）。
    """
    scoped = _filter_known_admin_queryset(model, user, qs)
    return qs.none() if scoped is None else scoped


def _filter_related_admin_queryset(model, user, qs):
    """外部キーの選択欄・絞り込みの相手側モデルの絞り込み。

    分岐のないモデル（ユーザー・会社・部署・タグなど）は、そのまま通す。
    """
    scoped = _filter_known_admin_queryset(model, user, qs)
    return qs if scoped is None else scoped


def _filter_known_admin_queryset(model, user, qs):
    """Django Admin 用のモデル別可視範囲フィルタを一元化する（§4.17）。

    全件閲覧はスーパーユーザーのみ。分岐のないモデルには None を返す。
    """
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return qs.none()
    if getattr(user, "is_superuser", False):
        return qs

    from permissions.services import AccessListService

    app_label = model._meta.app_label
    model_name = model._meta.model_name
    key = (app_label, model_name)

    if key == ("deals", "deal"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key in {("deals", "dealperson"), ("deals", "dealuser")}:
        from deals.models import Deal

        return qs.filter(deal_id__in=Deal.objects.visible_for(user).values("pk"))
    if key == ("deals", "deallist"):
        return qs.filter(pk__in=AccessListService.accessible_deal_list_ids(user))

    if key == ("persons", "person"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("persons", "personlist"):
        return qs.filter(pk__in=AccessListService.accessible_person_list_ids(user))

    if key == ("contacts", "contact"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("contacts", "contactfieldconfidence"):
        from contacts.models import Contact

        return qs.filter(contact_id__in=Contact.objects.visible_for(user).values("pk"))

    if key == ("cards", "originalimage"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("cards", "businesscard"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))

    if key == ("duplicates", "duplicatecandidate"):
        return qs.filter(pk__in=model.objects.visible_for(user).values("pk"))
    if key == ("duplicates", "personmergelog"):
        if not (
            user.has_perm("persons.view_person") or user.has_perm("persons.merge_person")
        ):
            return qs.none()
        accessible_ids = set(AccessListService.accessible_person_list_ids(user))
        if not accessible_ids:
            return qs.none()
        return qs.filter(
            surviving_person__person_list_id__in=accessible_ids,
            merged_person__person_list_id__in=accessible_ids,
        )

    if key == ("attachments", "attachment"):
        from django.db.models import Q
        from activities.permissions import visible_activities_for
        from deals.models import Deal
        from quotations.permissions import visible_invoices_for, visible_quotations_for
        from schedules.permissions import visible_events_for
        from tasks.permissions import visible_tasks_for

        visible_deals = Deal.objects.visible_for(user).values("pk")
        visible_acts = visible_activities_for(user).values("pk")
        visible_quots = visible_quotations_for(user).values("pk")
        visible_invs = visible_invoices_for(user).values("pk")
        return qs.filter(
            Q(deal_id__in=visible_deals)
            | Q(activity_id__in=visible_acts)
            | Q(quotation_id__in=visible_quots)
            | Q(invoice_id__in=visible_invs)
            | Q(quotation_item__quotation_id__in=visible_quots)
            | Q(event_id__in=visible_events_for(user).values("pk"))
            | Q(task_id__in=visible_tasks_for(user).values("pk"))
        )

    if key == ("quotations", "quotation"):
        from quotations.permissions import visible_quotations_for

        return qs.filter(pk__in=visible_quotations_for(user).values("pk"))
    if key == ("quotations", "quotationitem"):
        from quotations.permissions import visible_quotations_for

        return qs.filter(quotation_id__in=visible_quotations_for(user).values("pk"))
    if key == ("quotations", "invoice"):
        from quotations.permissions import visible_invoices_for

        return qs.filter(pk__in=visible_invoices_for(user).values("pk"))
    if key == ("quotations", "invoiceitem"):
        from quotations.permissions import visible_invoices_for

        return qs.filter(invoice_id__in=visible_invoices_for(user).values("pk"))
    if key == ("quotations", "quotationlist"):
        from quotations.permissions import accessible_quotation_list_ids

        return qs.filter(pk__in=accessible_quotation_list_ids(user))

    if key == ("activities", "activity"):
        from activities.permissions import visible_activities_for

        return qs.filter(pk__in=visible_activities_for(user).values("pk"))
    if key in {("activities", "activityperson"), ("activities", "activityuser")}:
        from activities.permissions import visible_activities_for

        return qs.filter(activity_id__in=visible_activities_for(user).values("pk"))
    if key == ("activities", "activitylist"):
        from activities.permissions import accessible_activity_list_ids

        return qs.filter(pk__in=accessible_activity_list_ids(user))

    if key == ("mailings", "campaign"):
        from mailings.services.permissions import visible_campaigns_for

        return visible_campaigns_for(user, qs)
    if key == ("mailings", "emailtemplate"):
        from mailings.services.permissions import visible_campaigns_for

        return qs.filter(campaign__in=visible_campaigns_for(user))
    if key == ("mailings", "campaignlist"):
        from mailings.services.permissions import accessible_campaign_list_ids

        return qs.filter(pk__in=accessible_campaign_list_ids(user))

    if key == ("schedules", "event"):
        from schedules.permissions import visible_events_for

        return qs.filter(pk__in=visible_events_for(user).values("pk"))
    if key in {("schedules", "eventuser"), ("schedules", "eventperson")}:
        from schedules.permissions import visible_events_for

        return qs.filter(event_id__in=visible_events_for(user).values("pk"))
    if key == ("schedules", "calendar"):
        return qs.filter(pk__in=AccessListService.accessible_calendar_list_ids(user))
    if key == ("facilities", "facilitylist"):
        return qs.filter(pk__in=AccessListService.accessible_facility_list_ids(user))
    if key == ("facilities", "facility"):
        return qs.filter(
            facility_list_id__in=AccessListService.accessible_facility_list_ids(user)
        )
    if key == ("facilities", "reservation"):
        from facilities.permissions import admin_reservations_for

        return qs.filter(pk__in=admin_reservations_for(user).values("pk"))
    if key == ("tasks", "tasklist"):
        return qs.filter(pk__in=AccessListService.accessible_task_list_ids(user))
    if key == ("tasks", "task"):
        from tasks.permissions import visible_tasks_for

        return qs.filter(pk__in=visible_tasks_for(user).values("pk"))
    if key in {("tasks", "taskuser"), ("tasks", "taskperson")}:
        from tasks.permissions import visible_tasks_for

        return qs.filter(task_id__in=visible_tasks_for(user).values("pk"))
    if key == ("tasks", "tasktemplate"):
        from tasks.permissions import visible_templates_for

        return qs.filter(pk__in=visible_templates_for(user).values("pk"))
    if key == ("tasks", "tasktemplateitem"):
        from tasks.permissions import visible_templates_for

        return qs.filter(template_id__in=visible_templates_for(user).values("pk"))

    return None


def _can_change_scoped_admin_obj(model, user, obj) -> bool:
    """Django Admin 用のモデル別変更可否判定を一元化する（§4.17）。"""
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if obj is None:
        return True

    from permissions.services import AccessListService

    key = (model._meta.app_label, model._meta.model_name)

    if key == ("deals", "deal"):
        from deals.permissions import can_edit_deal

        return can_edit_deal(user, obj)
    if key in {("deals", "dealperson"), ("deals", "dealuser")}:
        return obj.deal_id is not None and AccessListService.can_edit_deal(user, obj.deal)
    if key in {("deals", "deallist"), ("persons", "personlist"), ("quotations", "quotationlist")}:
        return True

    if key == ("persons", "person"):
        from persons.permissions import can_edit_person

        return can_edit_person(user, obj)

    if key == ("contacts", "contact"):
        from contacts.services.permissions import can_edit_contact

        return can_edit_contact(user, obj)
    if key == ("contacts", "contactfieldconfidence"):
        from contacts.services.permissions import can_edit_contact

        return obj.contact_id is not None and can_edit_contact(user, obj.contact)

    if key == ("cards", "originalimage"):
        from cards.permissions import can_edit_original_image

        return can_edit_original_image(user, obj)
    if key == ("cards", "businesscard"):
        from cards.permissions import can_edit_business_card

        return can_edit_business_card(user, obj)

    if key == ("duplicates", "duplicatecandidate"):
        return AccessListService.can_merge_person_acl(user, obj.person_a, obj.person_b)
    if key == ("duplicates", "personmergelog"):
        return AccessListService.can_merge_person_acl(
            user, obj.surviving_person, obj.merged_person
        )

    if key == ("attachments", "attachment"):
        from attachments.permissions import can_edit_attachment

        return can_edit_attachment(user, obj)

    if key == ("quotations", "quotation"):
        from quotations.permissions import can_edit_quotation

        return can_edit_quotation(user, obj)
    if key == ("quotations", "quotationitem"):
        from quotations.permissions import can_edit_quotation

        return obj.quotation_id is not None and can_edit_quotation(user, obj.quotation)
    if key == ("quotations", "invoice"):
        from quotations.permissions import can_edit_invoice

        return can_edit_invoice(user, obj)
    if key == ("quotations", "invoiceitem"):
        from quotations.permissions import can_edit_invoice

        return obj.invoice_id is not None and can_edit_invoice(user, obj.invoice)
    if key == ("quotations", "quotationlist"):
        return True

    if key == ("activities", "activity"):
        from activities.permissions import can_edit_activity

        return can_edit_activity(user, obj)
    if key in {("activities", "activityperson"), ("activities", "activityuser")}:
        return obj.activity_id is not None and AccessListService.can_edit_activity(
            user, obj.activity
        )
    if key == ("activities", "activitylist"):
        return True

    if key == ("mailings", "campaign"):
        from mailings.services.permissions import can_edit_campaign

        return can_edit_campaign(user, obj)
    if key == ("mailings", "emailtemplate"):
        from mailings.services.permissions import can_edit_campaign

        campaign = getattr(obj, "campaign", None)
        return campaign is not None and can_edit_campaign(user, campaign)
    if key == ("mailings", "campaignlist"):
        return True
    if key == ("schedules", "event"):
        from schedules.permissions import can_edit_event

        return can_edit_event(user, obj)
    if key in {("schedules", "eventuser"), ("schedules", "eventperson")}:
        from schedules.permissions import can_edit_event

        return obj.event_id is not None and can_edit_event(user, obj.event)
    if key == ("tasks", "task"):
        from tasks.permissions import can_edit_task

        return can_edit_task(user, obj)
    if key in {("tasks", "taskuser"), ("tasks", "taskperson")}:
        from tasks.permissions import can_edit_task

        return obj.task_id is not None and can_edit_task(user, obj.task)
    if key == ("tasks", "tasktemplate"):
        from tasks.permissions import can_edit_template

        return can_edit_template(user, obj)
    if key == ("tasks", "tasktemplateitem"):
        from tasks.permissions import can_edit_template

        return obj.template_id is not None and can_edit_template(user, obj.template)
    if key == ("facilities", "facility"):
        from facilities.permissions import can_change_facility

        return can_change_facility(user, obj)
    if key == ("facilities", "reservation"):
        from facilities.permissions import can_change_reservation

        return can_change_reservation(user, obj)
    # リストの管理者かどうかは、BaseAccessScopedListAdmin が確かめる
    if key in {("schedules", "calendar"), ("facilities", "facilitylist"), ("tasks", "tasklist")}:
        return True

    return False


def _can_delete_scoped_admin_obj(model, user, obj) -> bool:
    """Django Admin 用のモデル別削除可否判定を一元化する（§4.15 / §4.17）。"""
    if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
        return False
    if obj is None:
        return True

    key = (model._meta.app_label, model._meta.model_name)
    if key == ("attachments", "attachment"):
        from attachments.permissions import can_delete_attachment

        return can_delete_attachment(user, obj)

    if getattr(user, "is_superuser", False):
        return True

    from permissions.services import AccessListService

    if key == ("deals", "deal"):
        from deals.permissions import can_delete_deal

        return can_delete_deal(user, obj)
    if key in {("deals", "dealperson"), ("deals", "dealuser")}:
        return obj.deal_id is not None and AccessListService.can_edit_deal(user, obj.deal)
    if key in {("deals", "deallist"), ("persons", "personlist"), ("quotations", "quotationlist")}:
        return True

    if key == ("persons", "person"):
        from persons.permissions import can_delete_person

        return can_delete_person(user, obj)

    if key == ("contacts", "contact"):
        from contacts.services.permissions import can_delete_contact

        return can_delete_contact(user, obj)
    if key == ("contacts", "contactfieldconfidence"):
        return (
            obj.contact_id is not None
            and obj.contact.person_id is not None
            and AccessListService.can_delete_person_or_contact(user, obj.contact.person)
        )

    if key == ("cards", "originalimage"):
        from cards.permissions import can_delete_original_image

        return can_delete_original_image(user, obj)
    if key == ("cards", "businesscard"):
        from cards.permissions import can_delete_business_card

        return can_delete_business_card(user, obj)

    if key == ("duplicates", "duplicatecandidate"):
        return AccessListService.can_merge_person_acl(user, obj.person_a, obj.person_b)
    if key == ("duplicates", "personmergelog"):
        return AccessListService.can_merge_person_acl(
            user, obj.surviving_person, obj.merged_person
        )

    if key == ("attachments", "attachment"):
        from attachments.permissions import can_delete_attachment

        return can_delete_attachment(user, obj)

    if key == ("activities", "activity"):
        from activities.permissions import can_delete_activity

        return can_delete_activity(user, obj)
    if key in {("activities", "activityperson"), ("activities", "activityuser")}:
        return obj.activity_id is not None and AccessListService.can_edit_activity(
            user, obj.activity
        )
    if key == ("activities", "activitylist"):
        return True

    if key == ("mailings", "campaign"):
        from mailings.services.permissions import can_delete_campaign

        return can_delete_campaign(user, obj)
    if key == ("mailings", "emailtemplate"):
        from mailings.services.permissions import can_delete_campaign

        campaign = getattr(obj, "campaign", None)
        return campaign is not None and can_delete_campaign(user, campaign)
    if key == ("mailings", "campaignlist"):
        return True
    # 予定・タスク・テンプレートの削除は、スーパーユーザーだけ（上で True を返している）
    if key in {("schedules", "event"), ("schedules", "eventuser"), ("schedules", "eventperson")}:
        return False
    if key in {("tasks", "task"), ("tasks", "taskuser"), ("tasks", "taskperson")}:
        return False
    if key in {("tasks", "tasktemplate"), ("tasks", "tasktemplateitem")}:
        return False
    if key == ("facilities", "facility"):
        from facilities.permissions import can_delete_facility

        return can_delete_facility(user, obj)
    if key == ("facilities", "reservation"):
        from facilities.permissions import can_cancel_reservation

        return can_cancel_reservation(user, obj)
    if key in {("schedules", "calendar"), ("facilities", "facilitylist"), ("tasks", "tasklist")}:
        return True

    return False


class AccessScopedRelatedListFilter(admin.RelatedFieldListFilter):
    """list_filter に見えないレコード・リスト名を出さない共通フィルタ（§4.17）。"""

    def field_choices(self, field, request, model_admin):
        target_model = field.remote_field.model
        scoped_qs = _filter_related_admin_queryset(
            target_model, request.user, target_model._default_manager.all()
        )
        return field.get_choices(
            include_blank=False,
            limit_choices_to={"pk__in": list(scoped_qs.values_list("pk", flat=True))},
        )


class AccessScopedAdminMixin:
    """ACL 対象モデル用 Django Admin の共通 Mixin（§4.17）。

    get_queryset / formfield_for_foreignkey / autocomplete（get_search_results）を
    一元的にスーパーユーザー以外の可視範囲へ絞り込む。
    """

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return _filter_scoped_admin_queryset(
            self.model, getattr(request, "user", None), qs
        )

    def get_search_results(self, request, queryset, search_term):
        qs, may_have_duplicates = super().get_search_results(
            request, queryset, search_term
        )
        return (
            _filter_scoped_admin_queryset(
                self.model, getattr(request, "user", None), qs
            ),
            may_have_duplicates,
        )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        target_model = getattr(db_field.remote_field, "model", None)
        user = getattr(request, "user", None)
        if (
            target_model is not None
            and user is not None
            and not getattr(user, "is_superuser", False)
        ):
            base_qs = kwargs.get("queryset")
            if base_qs is None:
                base_qs = target_model._default_manager.all()
            kwargs["queryset"] = _filter_related_admin_queryset(
                target_model, user, base_qs
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj):
            return False
        if obj is None:
            return True
        return _can_change_scoped_admin_obj(
            self.model, getattr(request, "user", None), obj
        )

    def has_delete_permission(self, request, obj=None):
        user = getattr(request, "user", None)
        if (self.model._meta.app_label, self.model._meta.model_name) == (
            "attachments",
            "attachment",
        ):
            if (
                user is None
                or not getattr(user, "is_authenticated", False)
                or not getattr(user, "is_active", False)
            ):
                return False
            if obj is None:
                return bool(
                    getattr(user, "is_superuser", False) or getattr(user, "is_staff", False)
                )
            return _can_delete_scoped_admin_obj(self.model, user, obj)

        if not super().has_delete_permission(request, obj):
            return False
        if obj is None:
            return True
        return _can_delete_scoped_admin_obj(self.model, user, obj)

    def delete_model(self, request, obj):
        if isinstance(self, BaseAccessScopedListAdmin):
            super().delete_model(request, obj)
            return
        if not self.has_delete_permission(request, obj):
            raise PermissionDenied("このレコードを削除する権限がありません。")
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        if isinstance(self, BaseAccessScopedListAdmin):
            super().delete_queryset(request, queryset)
            return
        for obj in list(queryset):
            if not self.has_delete_permission(request, obj):
                raise PermissionDenied(
                    "削除権限のないレコードが選択に含まれています。"
                )
        super().delete_queryset(request, queryset)
