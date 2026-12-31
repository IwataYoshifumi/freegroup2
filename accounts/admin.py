from django import forms
from django.contrib import admin, messages
from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import render

from .models import (
    CustomUser,
    Department,
    GroupProfile,
    LdapGroup,
    PasswordResetRequest,
    Role,
)
from .services import apply_role, retire_user


def _ldap_readonly_fields(model):
    """[性質] 純関数（モデルメタ参照のみ）／auth_source='ldap' 時に readonly にするフィールド名一覧。"""
    return [f.name for f in model._meta.fields if f.name != "id"]


class GroupProfileInline(admin.StackedInline):
    model = GroupProfile
    can_delete = False
    extra = 0

    def get_readonly_fields(self, request, obj=None):
        # obj は親 Group。新規作成中は obj is None（プロファイルもまだ無い）。
        # 既存 Group でも profile が無いケースは getattr で防御。
        profile = getattr(obj, "profile", None) if obj else None
        if profile and profile.auth_source == "ldap":
            return _ldap_readonly_fields(GroupProfile)
        return super().get_readonly_fields(request, obj)


class CustomGroupAdmin(GroupAdmin):
    inlines = [GroupProfileInline]


admin.site.unregister(Group)
admin.site.register(Group, CustomGroupAdmin)


class DepartmentAdminForm(forms.ModelForm):
    """DepartmentAdmin 用フォーム（保存前検査に操作者を渡す）。"""

    class Meta:
        model = Department
        fields = "__all__"

    def clean(self):
        if getattr(self, "_acl_operator", None) is not None:
            self.instance._acl_operator = self._acl_operator
        return super().clean()


@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    form = DepartmentAdminForm
    list_display = ("name", "code", "parent", "auth_source", "is_active")
    list_filter = ("auth_source", "is_active")
    search_fields = ("name", "code")

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.auth_source == "ldap":
            return _ldap_readonly_fields(Department)
        return super().get_readonly_fields(request, obj)

    def get_form(self, request, obj=None, **kwargs):
        form_cls = super().get_form(request, obj, **kwargs)

        class _BoundDepartmentAdminForm(form_cls):
            def __init__(self, *args, **inner_kwargs):
                super().__init__(*args, **inner_kwargs)
                self._acl_operator = request.user

        return _BoundDepartmentAdminForm

    def save_model(self, request, obj, form, change):
        if change and obj.pk is not None:
            db_row = (
                self.model.objects.filter(pk=obj.pk)
                .values_list("parent_id", "is_active")
                .first()
            )
            if db_row is not None:
                from permissions.services import AccessListService

                db_parent_id, db_is_active = db_row
                if db_is_active is True and not obj.is_active:
                    AccessListService.validate_department_deactivation(
                        obj, operator=request.user
                    )
                if db_parent_id != obj.parent_id:
                    AccessListService.validate_department_parent_change(
                        obj, obj.parent, operator=request.user
                    )
        super().save_model(request, obj, form, change)

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(
            objs, request
        )
        from permissions.services import AccessListService

        acl_protected = list(protected)
        for dept in objs:
            try:
                AccessListService.validate_department_deletion(dept)
            except ValidationError as exc:
                acl_protected.extend(exc.messages)
        return deleted_objects, model_count, perms_needed, acl_protected

    def delete_model(self, request, obj):
        from permissions.services import AccessListService

        AccessListService.validate_department_deletion(obj)
        super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        from permissions.services import AccessListService

        for dept in queryset:
            AccessListService.validate_department_deletion(dept)
        super().delete_queryset(request, queryset)


@admin.register(LdapGroup)
class LdapGroupAdmin(admin.ModelAdmin):
    list_display = ("name", "auth_source", "is_active")
    list_filter = ("auth_source", "is_active")
    search_fields = ("name",)

    def get_readonly_fields(self, request, obj=None):
        if obj and obj.auth_source == "ldap":
            return _ldap_readonly_fields(LdapGroup)
        return super().get_readonly_fields(request, obj)


@admin.register(Role)
class RoleAdmin(admin.ModelAdmin):
    list_display = ("name", "code", "sort_order", "is_active")
    list_filter = ("is_active",)
    search_fields = ("name", "code")


class CustomUserChangeForm(UserChangeForm):
    """CustomUser 管理画面の変更フォーム（ldap_uid の空文字を NULL へ正規化）。"""

    def clean_ldap_uid(self):
        val = self.cleaned_data.get("ldap_uid")
        if val is None:
            return None
        return val.strip() or None


@admin.register(CustomUser)
class CustomUserAdmin(UserAdmin):
    form = CustomUserChangeForm
    actions = ["retire_user_action"]
    list_display = (
        "username",
        "email",
        "role",
        "department",
        "auth_source",
        "is_active",
        "last_login",
    )
    list_filter = ("auth_source", "role", "department", "is_active", "is_staff")
    search_fields = ("username", "email", "first_name", "last_name")
    list_select_related = ("role", "department")

    # 変更フォームに追加する CustomUser 独自フィールドのセクション（宿題S-(2)）。
    # role を選んで保存すると save_model() の apply_role() が発火する経路の UI 入口。
    # person は含めない（紐付けは Service 層 link_user_to_person 経由が正本。admin 直編集は
    # 両側ガード・ActionLog を迂回するため禁止、仕様書 §12）。
    ROLE_FIELDSET = (
        "ロール・所属（v1.5）",
        {"fields": ("role", "department", "auth_source", "ldap_uid")},
    )

    # 新規作成フォーム（add_fieldsets）にも role を出す。新規作成時に Role を選んで保存すると
    # save_model() の `not change` 分岐で apply_role() が発火し default_groups が展開される。
    add_fieldsets = UserAdmin.add_fieldsets + (
        ("ロール設定", {"classes": ("wide",), "fields": ("role",)}),
    )

    def get_fieldsets(self, request, obj=None):
        """user_permissions と編集画面の password 欄を fieldsets から動的に除外しつつ、
        CustomUser 独自フィールド（role / department / auth_source）の編集セクションを追加する
        （仕様書 v1.5 §4.1 / パスワード仕様書 §12・§13-5）。

        新規作成（obj is None）では super() が add_fieldsets を返し、初期パスワード欄と
        role をそのまま残す。
        """
        fieldsets = super().get_fieldsets(request, obj)
        excluded_fields = {"user_permissions"}
        if obj is not None:
            excluded_fields.add("password")
        cleaned = []
        for name, opts in fieldsets:
            if "fields" in opts and any(f in excluded_fields for f in opts["fields"]):
                new_fields = tuple(f for f in opts["fields"] if f not in excluded_fields)
                cleaned.append((name, {**opts, "fields": new_fields}))
            else:
                cleaned.append((name, opts))
        if obj is not None:
            cleaned.append(self.ROLE_FIELDSET)
        return tuple(cleaned)

    def get_form(self, request, obj=None, **kwargs):
        """user_permissions および編集時の password 欄を除外（<id>/password/ リンク・URL 保護、仕様書 §12）。"""
        form = super().get_form(request, obj, **kwargs)
        form.base_fields.pop("user_permissions", None)
        if obj is not None:
            form.base_fields.pop("password", None)
        return form

    def user_change_password(self, request, id, form_url=""):
        """管理画面のユーザー別パスワード変更画面（<id>/password/）を塞ぐ（仕様書 §12 / §13-5）。"""
        raise Http404("この画面は無効化されています。")

    def get_search_results(self, request, queryset, search_term):
        from permissions.migration_audit import eligible_active_user_q

        qs, use_distinct = super().get_search_results(request, queryset, search_term)
        key = (
            (request.GET.get("app_label") or "").lower(),
            (request.GET.get("model_name") or "").lower(),
            (request.GET.get("field_name") or "").lower(),
        )
        if key in {
            ("deals", "deal", "owner"),
            ("deals", "dealuser", "user"),
            ("activities", "activity", "owner"),
            ("activities", "activity", "user"),
            ("activities", "activityuser", "user"),
            ("quotations", "quotation", "owner"),
            ("quotations", "invoice", "owner"),
            ("cards", "originalimage", "owner"),
        }:
            qs = qs.filter(eligible_active_user_q())
        return qs, use_distinct

    def retire_user_action(self, request, queryset):
        """選択されたユーザを退職処理する Admin アクション（インターメディエイト画面付き）。

        詳細仕様は §12.6 参照。
        """
        if "apply" in request.POST:
            successor_id = request.POST.get("successor")
            successor = CustomUser.objects.get(pk=successor_id)
            count = 0
            for user in queryset:
                try:
                    retire_user(user=user, successor=successor)
                    count += 1
                except Exception as e:
                    self.message_user(request, f"{user.username} の退職処理失敗: {e}", level="error")
            self.message_user(request, f"{count}名の退職処理が完了しました")
            return None

        from permissions.migration_audit import eligible_active_user_q

        successor_choices = CustomUser.objects.filter(eligible_active_user_q()).exclude(
            pk__in=queryset.values_list("pk", flat=True)
        )
        return render(request, "admin/accounts/retire_user_intermediate.html", {
            "users": queryset,
            "successor_choices": successor_choices,
            "action": "retire_user_action",
            "select_across": request.POST.get("select_across", "0"),
        })

    retire_user_action.short_description = "退職処理（後継者選択あり）"

    def save_model(self, request, obj, form, change):
        """Role が変わった時のみ apply_role() を呼ぶガード、および最後の ACL 管理者無効化ガード。"""
        old_role_id = None
        if change:
            old_row = (
                self.model.objects.filter(pk=obj.pk)
                .values_list("role_id", "is_active")
                .first()
            )
            if old_row is not None:
                old_role_id, old_is_active = old_row
                if old_is_active is True and not obj.is_active:
                    from permissions.services import AccessListService

                    AccessListService.validate_user_deactivation(
                        obj, operator=request.user
                    )
        role_changed = not change or old_role_id != obj.role_id
        obj._role_changed = role_changed
        super().save_model(request, obj, form, change)
        if role_changed:
            apply_role(obj, obj.role)

    def save_related(self, request, form, formsets, change):
        """フォームの M2M 保存後に apply_role を実行し、groups 競合を解消する。

        Django Admin 標準の form.save_m2m() でフォーム表示時の古い groups 選択状態が
        再上書きされてしまうため、M2M 保存完了直後に apply_role を再適用して
        ロールに対応するグループ（ロール解除時は clear）を最終確定させる。
        """
        super().save_related(request, form, formsets, change)
        if getattr(form.instance, "_role_changed", False):
            apply_role(form.instance, form.instance.role)


@admin.register(PasswordResetRequest)
class PasswordResetRequestAdmin(admin.ModelAdmin):
    """パスワードリセット申請記録（閲覧専用）。"""

    list_display = ("created_at", "email_input", "user", "ip_address", "result")
    list_filter = ("result", "created_at")
    search_fields = ("email_input", "ip_address", "user__username", "user__email")
    ordering = ("-created_at",)
    readonly_fields = (
        "id",
        "created_at",
        "email_input",
        "user",
        "ip_address",
        "result",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return True


# 仕様書 §13：django-otp が自動登録する TOTPDevice 管理画面（秘密鍵閲覧・編集可）を
# INSTALLED_APPS の読み込み順に依存せず確実に登録解除する。
import django_otp.plugins.otp_totp.admin  # noqa: E402, F401
from django_otp.plugins.otp_totp.models import TOTPDevice  # noqa: E402

if admin.site.is_registered(TOTPDevice):
    admin.site.unregister(TOTPDevice)

