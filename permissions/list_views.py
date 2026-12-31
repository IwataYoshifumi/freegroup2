"""アクセス範囲リスト管理画面の共通ビュー（§2.3.3 / §2.3.5 / §2.3.7 / §2.3.8 / §4.10 / HIG v1.6.3）。"""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator

from .list_forms import EntityListForm
from .list_registry import AccessScopedListSpec
from .list_services import (
    can_create_entity_list,
    can_delete_entity_list,
    can_edit_entity_list,
    can_use_list_menu,
    create_entity_list,
    delete_entity_list,
    disable_entity_list,
    enable_entity_list,
    get_entity_list_delete_block_reason,
    record_default_list_rejection,
    update_entity_list,
)
from .services import AccessListService


def _post_list_return_url(back: BackNavigator, list_url: str) -> str:
    if back.back_exist:
        return back.back_url
    return list_url


class _BaseEntityListView(LoginRequiredMixin, View):
    list_spec: AccessScopedListSpec | None = None

    def _spec(self) -> AccessScopedListSpec:
        if self.list_spec is None:
            raise ImproperlyConfigured_or_AssertionError("list_spec is required")
        return self.list_spec


def ImproperlyConfigured_or_AssertionError(msg: str) -> AssertionError:
    return AssertionError(msg)


class EntityListIndexView(_BaseEntityListView):
    """5リスト管理一覧画面（既定は無効除外、「無効も含める」で表示、無効・デフォルト札付き）。"""

    template_name = "permissions/list_index.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        spec = self._spec()
        if not can_use_list_menu(request.user, spec):
            raise PermissionDenied(f"{spec.kind_label}を閲覧する権限がありません。")

        model_cls = spec.get_model()
        accessible_acl_ids = AccessListService.accessible_access_list_ids(request.user)
        include_disabled = request.GET.get("include_disabled") == "1"
        include_hidden = request.GET.get("include_hidden") == "1"
        from .list_pref_services import LIST_PREF_SPEC_BY_KIND

        supports_preferences = spec.key in LIST_PREF_SPEC_BY_KIND
        # 表示名を持つ種類（カレンダー・タスクリスト）は、非表示を一覧に効かせない
        supports_hidden_filter = supports_preferences and not spec.has_display_name
        q = request.GET.get("q", "").strip()

        qs = model_cls.objects.select_related("access_list", "created_by").order_by(
            "name"
        )
        if not getattr(request.user, "is_superuser", False):
            qs = qs.filter(access_list_id__in=accessible_acl_ids)
        if not include_disabled:
            qs = qs.filter(is_disabled=False)

        list_pref_map = {}
        hidden_ids: set = set()
        if supports_preferences:
            from .list_pref_services import get_list_pref_map

            list_pref_map = get_list_pref_map(request.user, spec.key)
            hidden_ids = {
                list_id
                for list_id, pref in list_pref_map.items()
                if pref.get("is_hidden")
            }
            if supports_hidden_filter and not include_hidden and hidden_ids:
                qs = qs.exclude(pk__in=hidden_ids)

        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(description__icontains=q)
                | Q(access_list__name__icontains=q)
            )

        paginator = Paginator(qs, 25)
        page_obj = paginator.get_page(request.GET.get("page"))

        items = []
        for obj in page_obj.object_list:
            items.append(
                {
                    "obj": obj,
                    "can_edit": can_edit_entity_list(request.user, spec, obj),
                    "can_delete": can_delete_entity_list(request.user, spec, obj),
                    "can_view_acl": obj.access_list_id in accessible_acl_ids,
                    "is_hidden": obj.pk in hidden_ids,
                }
            )

        back = BackNavigator(request)
        push_keys = ["q", "include_disabled", "page"]
        if supports_hidden_filter:
            push_keys.append("include_hidden")
        back.push_current(f"{spec.kind_label}一覧", push_keys)

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": spec.list_url_name,
                "spec": spec,
                "back": back,
                "q": q,
                "include_disabled": include_disabled,
                "include_hidden": include_hidden,
                "supports_preferences": supports_preferences,
                "supports_hidden_filter": supports_hidden_filter,
                "list_pref_map": list_pref_map,
                "can_clear_filters": bool(
                    q or include_disabled or (supports_hidden_filter and include_hidden)
                ),
                "items": items,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "can_create": can_create_entity_list(request.user, spec),
            },
        )


class EntityListCreateView(_BaseEntityListView):
    """5リスト新規作成画面（add_* の機能権限、ACL選択肢は自分が管理者のもののみ）。"""

    template_name = "permissions/list_form.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        spec = self._spec()
        if not can_create_entity_list(request.user, spec):
            raise PermissionDenied(f"{spec.kind_label}を作成する権限がありません。")

        form = EntityListForm(spec=spec, user=request.user)
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": spec.list_url_name,
                "spec": spec,
                "mode": "create",
                "form": form,
                "back": back,
                "has_admin_acls": form.fields["access_list"].queryset.exists(),
                "fallback_list_url": reverse(spec.list_url_name),
            },
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        spec = self._spec()
        if not can_create_entity_list(request.user, spec):
            raise PermissionDenied(f"{spec.kind_label}を作成する権限がありません。")

        form = EntityListForm(request.POST, spec=spec, user=request.user)
        back = BackNavigator(request)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                obj = create_entity_list(
                    spec,
                    name=cd["name"],
                    description=cd.get("description", ""),
                    access_list=cd["access_list"],
                    edit_scope=cd.get("edit_scope"),
                    default_background_color=cd.get("default_background_color"),
                    default_text_color=cd.get("default_text_color"),
                    operator=request.user,
                    enforce_permissions=True,
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(request, f"{spec.kind_label}「{obj.name}」を作成しました。")
                return redirect(
                    _post_list_return_url(back, reverse(spec.list_url_name))
                )

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": spec.list_url_name,
                "spec": spec,
                "mode": "create",
                "form": form,
                "back": back,
                "has_admin_acls": form.fields["access_list"].queryset.exists(),
                "fallback_list_url": reverse(spec.list_url_name),
            },
        )


class EntityListUpdateView(_BaseEntityListView):
    """5リスト変更画面（change_* かつそのリストの ACL 管理者またはスーパーユーザー）。"""

    template_name = "permissions/list_form.html"

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_edit_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を変更する権限がありません。")

        form = EntityListForm(
            spec=spec,
            user=request.user,
            initial={
                "name": obj.name,
                "description": obj.description,
                "access_list": obj.access_list_id,
                "edit_scope": obj.edit_scope if spec.has_edit_scope else None,
                **(
                    {
                        "default_background_color": obj.default_background_color,
                        "default_text_color": obj.default_text_color,
                    }
                    if spec.has_default_color
                    else {}
                ),
            },
        )
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": spec.list_url_name,
                "spec": spec,
                "obj": obj,
                "mode": "edit",
                "form": form,
                "back": back,
                "has_admin_acls": form.fields["access_list"].queryset.exists(),
                "fallback_list_url": reverse(spec.list_url_name),
            },
        )

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_edit_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を変更する権限がありません。")

        form = EntityListForm(request.POST, spec=spec, user=request.user)
        back = BackNavigator(request)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                updated = update_entity_list(
                    spec,
                    obj,
                    name=cd["name"],
                    description=cd.get("description", ""),
                    access_list=cd["access_list"],
                    edit_scope=cd.get("edit_scope"),
                    **{
                        field: cd.get(field) if field in request.POST else None
                        for field in (
                            "default_background_color",
                            "default_text_color",
                        )
                    },
                    operator=request.user,
                    enforce_permissions=True,
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(
                    request, f"{spec.kind_label}「{updated.name}」を更新しました。"
                )
                return redirect(
                    _post_list_return_url(back, reverse(spec.list_url_name))
                )

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": spec.list_url_name,
                "spec": spec,
                "obj": obj,
                "mode": "edit",
                "form": form,
                "back": back,
                "has_admin_acls": form.fields["access_list"].queryset.exists(),
                "fallback_list_url": reverse(spec.list_url_name),
            },
        )


def _list_confirm_detail_rows(spec: AccessScopedListSpec, obj) -> list[tuple[str, str]]:
    state = "無効" if obj.is_disabled else "有効"
    if obj.is_default:
        state = f"{state}（デフォルト）"
    rows = [
        ("種別", spec.kind_label),
        ("名前", obj.name),
        ("アクセスリスト", obj.access_list.name),
    ]
    if spec.has_edit_scope:
        rows.append(("編集範囲", obj.get_edit_scope_display()))
    rows.append(("状態", state))
    return rows


class EntityListDisableView(_BaseEntityListView):
    """5リスト無効化の確認・実行（デフォルトは画面・POST とも拒否）。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        spec: AccessScopedListSpec,
        obj,
        *,
        error_message: str = "",
    ) -> dict:
        blocked = error_message
        if not blocked:
            if obj.is_default:
                blocked = "デフォルトのリストは無効化できません。"
            elif obj.is_disabled:
                blocked = f"この{spec.kind_label}はすでに無効化されています。"
        return {
            "active_app": "permissions",
            "active_menu": spec.list_url_name,
            "fallback_list_url": reverse(spec.list_url_name),
            "back": BackNavigator(request),
            "page_title": f"{spec.kind_label}の無効化",
            "heading": f"{spec.kind_label}の無効化",
            "prompt_message": f"{spec.kind_label}「{obj.name}」を無効化しますか？",
            "warning_message": "無効にすると新規作成の選択肢と通常の一覧から隠れます（既存レコードはそのまま閲覧できます）。",
            "error_message": blocked,
            "detail_rows": _list_confirm_detail_rows(spec, obj),
            "can_execute": not bool(blocked),
            "submit_label": "無効化する",
            "submit_btn_class": "app-btn app-btn--warning",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_edit_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を無効化する権限がありません。")
        return render(request, self.template_name, self._build_context(request, spec, obj))

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_edit_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を無効化する権限がありません。")
        back = BackNavigator(request)
        try:
            updated = disable_entity_list(
                spec, obj, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, spec, obj, error_message=" ".join(exc.messages)
                ),
                status=400,
            )

        messages.success(request, f"{spec.kind_label}「{updated.name}」を無効化しました。")
        return redirect(_post_list_return_url(back, reverse(spec.list_url_name)))


class EntityListEnableView(_BaseEntityListView):
    """5リスト有効化の確認・実行。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        spec: AccessScopedListSpec,
        obj,
        *,
        error_message: str = "",
    ) -> dict:
        blocked = error_message
        if not blocked and not obj.is_disabled:
            blocked = f"この{spec.kind_label}はすでに有効です。"
        return {
            "active_app": "permissions",
            "active_menu": spec.list_url_name,
            "fallback_list_url": reverse(spec.list_url_name),
            "back": BackNavigator(request),
            "page_title": f"{spec.kind_label}の有効化",
            "heading": f"{spec.kind_label}の有効化",
            "prompt_message": f"{spec.kind_label}「{obj.name}」を有効に戻しますか？",
            "error_message": blocked,
            "detail_rows": _list_confirm_detail_rows(spec, obj),
            "can_execute": not bool(blocked),
            "submit_label": "有効化する",
            "submit_btn_class": "app-btn app-btn--primary",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_edit_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を有効化する権限がありません。")
        return render(request, self.template_name, self._build_context(request, spec, obj))

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_edit_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を有効化する権限がありません。")
        back = BackNavigator(request)
        try:
            updated = enable_entity_list(
                spec, obj, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, spec, obj, error_message=" ".join(exc.messages)
                ),
                status=400,
            )

        messages.success(request, f"{spec.kind_label}「{updated.name}」を有効化しました。")
        return redirect(_post_list_return_url(back, reverse(spec.list_url_name)))


class EntityListDeleteView(_BaseEntityListView):
    """5リスト削除の確認・実行（デフォルトは画面・POST とも拒否）。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        spec: AccessScopedListSpec,
        obj,
        *,
        error_message: str = "",
    ) -> dict:
        blocked = error_message
        if not blocked:
            blocked = get_entity_list_delete_block_reason(spec, obj)
        return {
            "active_app": "permissions",
            "active_menu": spec.list_url_name,
            "fallback_list_url": reverse(spec.list_url_name),
            "back": BackNavigator(request),
            "page_title": f"{spec.kind_label}の削除",
            "heading": f"{spec.kind_label}の削除",
            "prompt_message": f"{spec.kind_label}「{obj.name}」を削除しますか？",
            "irreversible_notice": "この操作は元に戻せません。",
            "error_message": blocked,
            "detail_rows": _list_confirm_detail_rows(spec, obj),
            "can_execute": not bool(blocked),
            "submit_label": "削除する",
            "submit_btn_class": "app-btn app-btn--danger",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_delete_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を削除する権限がありません。")
        return render(request, self.template_name, self._build_context(request, spec, obj))

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        spec = self._spec()
        obj = get_object_or_404(spec.get_model().objects.select_related("access_list"), pk=pk)
        if not can_delete_entity_list(request.user, spec, obj):
            raise PermissionDenied(f"この{spec.kind_label}を削除する権限がありません。")
        back = BackNavigator(request)
        obj_name = obj.name
        try:
            delete_entity_list(
                spec, obj, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, spec, obj, error_message=" ".join(exc.messages)
                ),
                status=400,
            )

        messages.success(request, f"{spec.kind_label}「{obj_name}」を削除しました。")
        return redirect(_post_list_return_url(back, reverse(spec.list_url_name)))
