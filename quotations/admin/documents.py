"""見積書・請求書系モデルの Django 管理画面設定（仕様書 §14-2 / §14-29）。"""

from django.contrib import admin
from django.core.exceptions import PermissionDenied

from deals.permissions import can_edit_deal
from permissions.admin import AccessScopedAdminMixin
from quotations.models import Invoice, InvoiceItem, Quotation, QuotationItem, QuotationList
from quotations.permissions import editable_quotation_list_ids


class _QuotationListAdminMixin:
    """見積書・請求書の Admin における見積リスト付け替え迂回防止（§4.12.2 / §4.5）。"""

    def _can_reassign_quotation_list(self, request, obj) -> bool:
        from permissions.services import AccessListService

        user = getattr(request, "user", None)
        if getattr(user, "is_superuser", False):
            return True
        if obj is None:
            return True
        if user is None or not user.has_perm("quotations.change_quotationlist"):
            return False
        if obj.quotation_list_id is None:
            return False
        admin_acl_ids = AccessListService.administrable_access_list_ids(user)
        return obj.quotation_list.access_list_id in admin_acl_ids

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj=obj))
        if obj is not None:
            if "owner" not in readonly:
                readonly.append("owner")
            if not self._can_reassign_quotation_list(request, obj) and "quotation_list" not in readonly:
                readonly.append("quotation_list")
        return readonly

    def get_form(self, request, obj=None, **kwargs):
        from django.contrib.auth import get_user_model
        from django.db.models import Q
        from permissions.migration_audit import eligible_active_user_q

        form = super().get_form(request, obj=obj, **kwargs)
        if "owner" in form.base_fields:
            user_q = eligible_active_user_q()
            if obj is not None and obj.owner_id is not None:
                user_q = user_q | Q(pk=obj.owner_id)
            form.base_fields["owner"].queryset = (
                get_user_model().objects.filter(user_q).order_by("username")
            )
        return form

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "quotation_list":
            user = getattr(request, "user", None)
            editable_ids = editable_quotation_list_ids(user)
            kwargs["queryset"] = QuotationList.objects.filter(
                pk__in=editable_ids,
                is_disabled=False,
            ).order_by("name")
        elif db_field.name == "owner":
            from django.contrib.auth import get_user_model
            from permissions.migration_audit import eligible_active_user_q

            kwargs["queryset"] = (
                get_user_model().objects.filter(eligible_active_user_q()).order_by("username")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        from permissions.migration_audit import is_roleless_active_user
        from permissions.services import AccessListService

        editable_ids = set(editable_quotation_list_ids(request.user))
        if change:
            old_owner_id = (
                self.model.objects.filter(pk=obj.pk)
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
            old_ql_id = (
                self.model.objects.filter(pk=obj.pk)
                .values_list("quotation_list_id", flat=True)
                .first()
            )
            if old_ql_id != obj.quotation_list_id and not getattr(
                request.user, "is_superuser", False
            ):
                old_ql = (
                    QuotationList.objects.filter(pk=old_ql_id).first()
                    if old_ql_id is not None
                    else None
                )
                admin_acl_ids = AccessListService.administrable_access_list_ids(
                    request.user
                )
                if (
                    not request.user.has_perm("quotations.change_quotationlist")
                    or old_ql is None
                    or old_ql.access_list_id not in admin_acl_ids
                ):
                    raise PermissionDenied("元の見積リストを変更する権限がありません。")
                if (
                    obj.quotation_list_id is not None
                    and obj.quotation_list_id not in editable_ids
                ):
                    raise PermissionDenied("選択した見積リストへの編集権限がありません。")
        else:
            if not getattr(obj, "owner_id", None):
                obj.owner = request.user
            elif is_roleless_active_user(obj.owner):
                raise PermissionDenied(
                    "ロールが設定されていないユーザーは担当者に指定できません。"
                )
            if not getattr(obj, "created_by_id", None):
                obj.created_by = request.user
            if (
                obj.quotation_list_id is not None
                and not getattr(request.user, "is_superuser", False)
                and obj.quotation_list_id not in editable_ids
            ):
                raise PermissionDenied("選択した見積リストへの編集権限がありません。")

        if (
            not getattr(request.user, "is_superuser", False)
            and obj.quotation_list_id is None
            and obj.deal_id is not None
            and not can_edit_deal(request.user, obj.deal)
        ):
            raise PermissionDenied("選択した案件を編集する権限がありません。")

        super().save_model(request, obj, form, change)


@admin.register(Quotation)
class QuotationAdmin(AccessScopedAdminMixin, _QuotationListAdminMixin, admin.ModelAdmin):
    list_display = (
        "number",
        "branch_no",
        "title",
        "quotation_list",
        "owner",
        "company",
        "person",
        "status",
        "issued_on",
        "total",
        "currency",
    )
    list_filter = ("status", "currency", "issued_on")
    search_fields = ("number", "title", "recipient_name")
    autocomplete_fields = (
        "deal",
        "revised_from",
        "company",
        "person",
        "previous_person",
        "owner",
        "finalized_by",
        "created_by",
        "updated_by",
    )
    readonly_fields = (
        "status",
        "number",
        "branch_no",
        "revised_from",
        "subtotal",
        "tax_amount",
        "total",
        "tax_breakdown",
        "recipient_name",
        "recipient_address",
        "recipient_title",
        "mail_sending_at",
        "finalized_at",
        "finalized_by",
        "submitted_at",
        "order_token",
        "closed_at",
        "lost_reason",
        "orderer_name",
        "orderer_organization",
        "orderer_email",
        "orderer_phone",
        "customer_order_number",
        "orderer_comment",
        "order_channel",
        "order_ip",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(QuotationItem)
class QuotationItemAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("quotation", "sort_order", "item_type", "name", "quantity", "amount")
    list_filter = ("item_type", "is_overhead")
    search_fields = ("name", "quotation__number")
    autocomplete_fields = ("quotation", "tax_category", "item")
    raw_id_fields = ("parent",)

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Invoice)
class InvoiceAdmin(AccessScopedAdminMixin, _QuotationListAdminMixin, admin.ModelAdmin):
    list_display = (
        "number",
        "title",
        "quotation_list",
        "owner",
        "company",
        "person",
        "status",
        "issued_on",
        "due_on",
        "total",
        "currency",
    )
    list_filter = ("status", "currency", "issued_on")
    search_fields = ("number", "title", "recipient_name")
    autocomplete_fields = (
        "deal",
        "corrected_from",
        "company",
        "person",
        "previous_person",
        "owner",
        "finalized_by",
        "created_by",
        "updated_by",
    )
    readonly_fields = (
        "status",
        "number",
        "corrected_from",
        "subtotal",
        "tax_amount",
        "total",
        "tax_breakdown",
        "recipient_name",
        "recipient_address",
        "recipient_title",
        "bank_account_text",
        "registration_number",
        "mail_sending_at",
        "finalized_at",
        "finalized_by",
        "issued_at",
        "paid_on",
        "cancel_reason",
        "created_by",
        "updated_by",
        "created_at",
        "updated_at",
    )

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(InvoiceItem)
class InvoiceItemAdmin(AccessScopedAdminMixin, admin.ModelAdmin):
    list_display = ("invoice", "sort_order", "item_type", "name", "quantity", "amount")
    list_filter = ("item_type",)
    search_fields = ("name", "invoice__number")
    autocomplete_fields = ("invoice", "tax_category", "item")
    raw_id_fields = ("parent",)

    def has_delete_permission(self, request, obj=None):
        return False
