"""AccessList 管理画面のビュー（ACL設計方針 v1.29 §2.3.1 / §3.4 / §4.2.1 / §5.4 / §6.5 / HIG v1.6.3）。"""

from __future__ import annotations

import json
import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from accounts.models import CustomUser, Department, UserGroup
from back_navigator.back_navigator import BackNavigator

from .forms import (
    ROLE_FILTER_CHOICES,
    AccessListCreateForm,
    AccessListUpdateForm,
    ACLEntryForm,
)
from .models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)
from .services import AccessListService, SelfAdminLossConfirmationRequired

ROLE_BADGE_CLASS_MAP = {
    AclRole.ADMIN: "app-status-badge app-status-badge--info",
    AclRole.EDITOR: "app-status-badge app-status-badge--success",
    AclRole.VIEWER: "app-status-badge app-status-badge--muted",
}

PERMISSION_LEVEL_BADGE_CLASS_MAP = {
    AclPermissionLevel.ADMIN: "app-status-badge app-status-badge--info",
    AclPermissionLevel.EDITOR: "app-status-badge app-status-badge--success",
    AclPermissionLevel.VIEWER: "app-status-badge app-status-badge--muted",
    AclPermissionLevel.UNSET: "app-status-badge app-status-badge--warning",
}

TARGET_TYPE_LABEL_MAP = {
    "customuser": "ユーザー",
    "department": "部署",
    "usergroup": "ユーザーグループ",
}


def _build_entry_display_rows(
    entries: list[ACLEntry], *, viewer: CustomUser | None = None
) -> list[dict]:
    """ACLEntry 一覧を N+1 なしで業務語の表示行リストに変換する。"""
    user_ids: list[int] = []
    dept_ids: list[int] = []
    ug_ids: list[uuid.UUID] = []

    for entry in entries:
        if entry.is_all_users or not entry.target_content_type_id:
            continue
        model_name = entry.target_content_type.model
        if model_name == "customuser" and entry.target_object_id.isdigit():
            user_ids.append(int(entry.target_object_id))
        elif model_name == "department" and entry.target_object_id.isdigit():
            dept_ids.append(int(entry.target_object_id))
        elif model_name == "usergroup":
            try:
                ug_ids.append(uuid.UUID(entry.target_object_id))
            except (TypeError, ValueError):
                pass

    users_by_id = {
        u.pk: u
        for u in CustomUser.objects.filter(pk__in=user_ids).select_related(
            "person__primary_contact"
        )
    }
    depts_by_id = {
        d.pk: d
        for d in Department.objects.filter(pk__in=dept_ids).select_related("parent")
    }
    ugs_by_id = {ug.pk: ug for ug in UserGroup.objects.filter(pk__in=ug_ids)}
    accessible_ug_ids = (
        AccessListService.accessible_user_group_ids(viewer)
        if viewer is not None and ug_ids
        else set()
    )

    rows: list[dict] = []
    for entry in entries:
        target_url = ""
        if entry.is_all_users:
            target_type_label = "全ユーザー"
            target_label = "全社（有効な全ユーザー）"
            target_note = ""
        elif not entry.target_content_type_id:
            target_type_label = "不明"
            target_label = "-"
            target_note = ""
        else:
            model_name = entry.target_content_type.model
            target_type_label = TARGET_TYPE_LABEL_MAP.get(model_name, "不明")
            target_note = ""
            if model_name == "customuser" and entry.target_object_id.isdigit():
                u = users_by_id.get(int(entry.target_object_id))
                if u is None:
                    target_label = "（削除済みユーザー）"
                else:
                    disp = getattr(u, "display_name", "") or u.get_full_name()
                    target_label = (
                        f"{disp}（{u.username}）" if disp and disp != u.username else u.username
                    )
                    if not u.is_active:
                        target_note = "退職・無効"
            elif model_name == "department" and entry.target_object_id.isdigit():
                d = depts_by_id.get(int(entry.target_object_id))
                if d is None:
                    target_label = "（削除済み部署）"
                else:
                    target_label = str(d)
                    if not d.is_active:
                        target_note = "無効部署"
            elif model_name == "usergroup":
                try:
                    uid = uuid.UUID(entry.target_object_id)
                except (TypeError, ValueError):
                    uid = None
                ug = ugs_by_id.get(uid) if uid else None
                target_label = ug.name if ug is not None else "（削除済みグループ）"
                if ug is not None and ug.pk in accessible_ug_ids:
                    target_url = reverse(
                        "user_groups:user_group_detail", kwargs={"pk": ug.pk}
                    )
            else:
                target_label = "-"

        rows.append(
            {
                "entry": entry,
                "target_type_label": target_type_label,
                "target_label": target_label,
                "target_url": target_url,
                "target_note": target_note,
                "level_label": entry.get_permission_level_display(),
                "level_badge_class": PERMISSION_LEVEL_BADGE_CLASS_MAP.get(
                    entry.permission_level, "app-status-badge app-status-badge--muted"
                ),
            }
        )
    return rows


def _format_missing_change_perm_warning(users: list[CustomUser]) -> str:
    names = []
    for u in users:
        disp = getattr(u, "display_name", "") or u.get_full_name()
        names.append(f"{disp}（{u.username}）" if disp and disp != u.username else u.username)
    return (
        "注意: 管理者に含まれる次のユーザーはアクセスリスト編集権限（change_accesslist）を持たないため、"
        "設定画面からこのアクセスリストを編集できません: "
        + "、".join(names)
    )


def _emit_missing_change_perm_warning(request: HttpRequest, acl: AccessList) -> None:
    admin_ids = list(
        AccessListUserRole.objects.filter(
            access_list=acl, role=AclRole.ADMIN
        ).values_list("user_id", flat=True)
    )
    lacking = AccessListService.find_admins_without_change_accesslist(admin_ids)
    if lacking:
        messages.warning(request, _format_missing_change_perm_warning(lacking))


def _post_acl_fallback_url(
    request: HttpRequest,
    back: BackNavigator,
    acl: AccessList | None = None,
    *,
    deleted_detail_url: str = "",
) -> str:
    """操作後に閲覧権を失った場合でも 403 に遷移しない安全な戻り先を返す。"""
    if acl is not None and AccessListService.can_view_access_list(request.user, acl):
        detail_url = reverse("permissions:access_list_detail", kwargs={"pk": acl.pk})
        return back.redirect_to_detail(detail_url)
    fallback = (
        reverse("permissions:access_list_list")
        if AccessListService.can_use_access_list_menu(request.user)
        else reverse("home")
    )
    if deleted_detail_url:
        return back.redirect_after_delete(deleted_detail_url, fallback)
    return fallback


def _post_hidden_pairs(request: HttpRequest, *, exclude_keys: set[str] | None = None) -> list[tuple[str, str]]:
    excluded = {"csrfmiddlewaretoken", BackNavigator.PARAM_NAME}
    if exclude_keys:
        excluded |= exclude_keys
    pairs: list[tuple[str, str]] = []
    for key in request.POST:
        if key in excluded:
            continue
        for val in request.POST.getlist(key):
            pairs.append((key, val))
    return pairs


class AccessListListView(LoginRequiredMixin, View):
    """アクセスリスト一覧画面（§2.3.1 No.1）。"""

    template_name = "permissions/access_list_list.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        if not AccessListService.can_use_access_list_menu(request.user):
            raise PermissionDenied("アクセスリストを閲覧する権限がありません。")

        accessible_ids = AccessListService.accessible_access_list_ids(request.user)
        q = request.GET.get("q", "").strip()

        qs = (
            AccessList.objects.filter(pk__in=accessible_ids)
            .select_related("created_by")
            .annotate(entry_count=Count("entries", distinct=True))
            .order_by("name")
        )
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(description__icontains=q))

        paginator = Paginator(qs, 25)
        page_obj = paginator.get_page(request.GET.get("page"))

        page_ids = [a.pk for a in page_obj.object_list]
        role_by_acl = dict(
            AccessListUserRole.objects.filter(
                access_list_id__in=page_ids, user_id=request.user.pk
            ).values_list("access_list_id", "role")
        )
        role_count_by_acl = dict(
            AccessListUserRole.objects.filter(access_list_id__in=page_ids)
            .values_list("access_list_id")
            .annotate(cnt=Count("id"))
        )

        items = []
        for acl in page_obj.object_list:
            my_role = role_by_acl.get(acl.pk)
            if my_role:
                my_role_label = AclRole(my_role).label
                my_role_badge = ROLE_BADGE_CLASS_MAP.get(my_role, "")
            elif request.user.is_superuser:
                my_role_label = "スーパーユーザー閲覧"
                my_role_badge = "app-status-badge app-status-badge--info"
            else:
                my_role_label = "-"
                my_role_badge = ""
            items.append(
                {
                    "acl": acl,
                    "entry_count": acl.entry_count,
                    "role_count": role_count_by_acl.get(acl.pk, 0),
                    "my_role_label": my_role_label,
                    "my_role_badge": my_role_badge,
                    "can_edit": AccessListService.can_edit_access_list(request.user, acl),
                    "can_delete": AccessListService.can_delete_access_list(request.user, acl),
                }
            )

        back = BackNavigator(request)
        back.push_current("アクセスリスト一覧", ["q", "page"])

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "back": back,
                "q": q,
                "items": items,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "can_create": AccessListService.can_create_access_list(request.user),
                "can_rebuild_all": AccessListService.can_rebuild_all_access_lists(
                    request.user
                ),
            },
        )


class AccessListCreateView(LoginRequiredMixin, View):
    """アクセスリスト新規作成画面（§2.3.1 No.2 / §5.4 ひな形＋全社グループ）。"""

    template_name = "permissions/access_list_form.html"

    def dispatch(self, request: HttpRequest, *args, **kwargs):
        if request.user.is_authenticated and not AccessListService.can_create_access_list(
            request.user
        ):
            raise PermissionDenied("アクセスリストを作成する権限がありません。")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest) -> HttpResponse:
        form = AccessListCreateForm(user=request.user)
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "create",
                "form": form,
                "back": back,
            },
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        form = AccessListCreateForm(request.POST, user=request.user)
        back = BackNavigator(request)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                res = AccessListService.create_access_list_from_template(
                    name=cd["name"],
                    description=cd.get("description", ""),
                    created_by=request.user,
                    template_code=cd.get("template") or "none",
                    department=cd.get("department"),
                    company_edit_group=cd.get("company_edit_group"),
                    company_view_group=cd.get("company_view_group"),
                    enforce_permissions=True,
                )
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(
                    request,
                    f"アクセスリスト「{res.access_list.name}」を作成しました。",
                )
                _emit_missing_change_perm_warning(request, res.access_list)
                detail_url = reverse(
                    "permissions:access_list_detail",
                    kwargs={"pk": res.access_list.pk},
                )
                return redirect(back.append_url(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "create",
                "form": form,
                "back": back,
            },
        )


class AccessListDetailView(LoginRequiredMixin, View):
    """アクセスリスト詳細画面（§2.3.1 No.3 / §2.3.1.1 展開結果）。"""

    template_name = "permissions/access_list_detail.html"

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList.objects.select_related("created_by"), pk=pk)
        if not AccessListService.can_view_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを閲覧する権限がありません。")

        entries = list(
            ACLEntry.objects.filter(access_list=acl)
            .select_related("target_content_type")
            .order_by("order", "created_at", "id")
        )
        entry_rows = _build_entry_display_rows(entries, viewer=request.user)

        # §2.3.1.1 (1) ユーザーの権限リスト（展開結果）：再計算は行わずキャッシュを読む
        q = request.GET.get("q", "").strip()
        role_filter = request.GET.get("role", "").strip()
        if role_filter not in AclRole.values:
            role_filter = ""

        roles_qs = (
            AccessListUserRole.objects.filter(access_list=acl)
            .select_related("user", "user__department", "user__person", "user__person__primary_contact")
            .order_by("user__username")
        )
        total_role_count = roles_qs.count()
        if q:
            roles_qs = roles_qs.filter(
                Q(user__username__icontains=q)
                | Q(user__first_name__icontains=q)
                | Q(user__last_name__icontains=q)
                | Q(user__person__primary_contact__full_name__icontains=q)
            )
        if role_filter:
            roles_qs = roles_qs.filter(role=role_filter)

        paginator = Paginator(roles_qs, 20)
        page_obj = paginator.get_page(request.GET.get("page"))

        role_rows = []
        for r in page_obj.object_list:
            u = r.user
            disp = getattr(u, "display_name", "") or u.get_full_name()
            user_label = (
                f"{disp}（{u.username}）" if disp and disp != u.username else u.username
            )
            role_rows.append(
                {
                    "user": u,
                    "user_label": user_label,
                    "department_label": str(u.department) if u.department else "-",
                    "role_label": r.get_role_display(),
                    "role_badge_class": ROLE_BADGE_CLASS_MAP.get(
                        r.role, "app-status-badge app-status-badge--muted"
                    ),
                }
            )

        admin_ids = list(
            AccessListUserRole.objects.filter(
                access_list=acl, role=AclRole.ADMIN
            ).values_list("user_id", flat=True)
        )
        admins_without_change = AccessListService.find_admins_without_change_accesslist(
            admin_ids
        )
        admins_without_change_warning = (
            _format_missing_change_perm_warning(admins_without_change)
            if admins_without_change
            else ""
        )

        back = BackNavigator(request)
        back.push_current(f"ACL: {acl.name}", ["q", "role", "page"])

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "acl": acl,
                "back": back,
                "acl_usage": AccessListService.get_access_list_usage(
                    acl, viewer=request.user
                ),
                "entry_rows": entry_rows,
                "role_rows": role_rows,
                "total_role_count": total_role_count,
                "filtered_role_count": paginator.count,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "q": q,
                "role_filter": role_filter,
                "role_filter_choices": ROLE_FILTER_CHOICES,
                "can_edit": AccessListService.can_edit_access_list(request.user, acl),
                "can_delete": AccessListService.can_delete_access_list(request.user, acl),
                "can_rebuild": AccessListService.can_rebuild_access_list(request.user, acl),
                "can_rebuild_all": AccessListService.can_rebuild_all_access_lists(
                    request.user
                ),
                "admins_without_change_warning": admins_without_change_warning,
            },
        )


class AccessListUpdateView(LoginRequiredMixin, View):
    """アクセスリスト名前・説明編集画面（§2.3.1 No.4）。"""

    template_name = "permissions/access_list_form.html"

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        form = AccessListUpdateForm(
            initial={"name": acl.name, "description": acl.description}
        )
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "edit",
                "acl": acl,
                "form": form,
                "back": back,
            },
        )

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        form = AccessListUpdateForm(request.POST)
        back = BackNavigator(request)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                AccessListService.update_access_list_metadata(
                    acl,
                    name=cd["name"],
                    description=cd.get("description", ""),
                    operator=request.user,
                    enforce_permissions=True,
                )
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(request, f"アクセスリスト「{cd['name']}」を更新しました。")
                detail_url = reverse(
                    "permissions:access_list_detail", kwargs={"pk": acl.pk}
                )
                return redirect(back.redirect_to_detail(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "edit",
                "acl": acl,
                "form": form,
                "back": back,
            },
        )


class AccessListDeleteView(LoginRequiredMixin, View):
    """アクセスリスト削除確認・実行（§2.3.1 No.5 / §3.4 / HIG §3.3）。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        acl: AccessList,
        *,
        error_message: str = "",
    ) -> dict:
        entry_count = ACLEntry.objects.filter(access_list=acl).count()
        ug_count = UserGroup.objects.filter(access_list=acl).count()
        acl_usage = AccessListService.get_access_list_usage(acl, viewer=request.user)
        list_count = acl_usage["total_count"]
        blocked_msg = error_message
        if not blocked_msg and (ug_count > 0 or list_count > 0):
            if ug_count > 0 and list_count > 0:
                blocked_msg = (
                    f"このアクセスリストは {ug_count} 件のユーザーグループおよび "
                    f"{list_count} 件のリストから参照されているため、削除できません。"
                )
            elif ug_count > 0:
                blocked_msg = (
                    f"このアクセスリストは {ug_count} 件のユーザーグループから参照されているため、"
                    "削除できません。"
                )
            else:
                blocked_msg = (
                    f"このアクセスリストは {list_count} 件のリストから参照されているため、"
                    "削除できません。"
                )
        return {
            "active_app": "permissions",
            "active_menu": "permissions:access_list_list",
            "back": BackNavigator(request),
            "page_title": "アクセスリストの削除",
            "heading": "アクセスリストの削除",
            "prompt_message": f"アクセスリスト「{acl.name}」を削除しますか？",
            "irreversible_notice": "この操作は元に戻せません。設定されている行と付与権限もすべて削除されます。",
            "detail_rows": [
                ("名前", acl.name),
                ("説明", acl.description or "-"),
                ("登録行数", f"{entry_count} 件"),
                ("使用中リスト数", f"{list_count} 件"),
            ],
            "acl_usage": acl_usage,
            "error_message": blocked_msg,
            "can_execute": ug_count == 0 and list_count == 0 and not blocked_msg,
            "submit_label": "削除する",
            "submit_btn_class": "app-btn app-btn--danger",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_delete_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを削除する権限がありません。")
        return render(request, self.template_name, self._build_context(request, acl))

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_delete_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを削除する権限がありません。")

        acl_name = acl.name
        try:
            AccessListService.delete_access_list(
                acl, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            return render(
                request,
                self.template_name,
                self._build_context(request, acl, error_message=msg),
            )

        messages.success(request, f"アクセスリスト「{acl_name}」を削除しました。")
        deleted_detail_url = reverse(
            "permissions:access_list_detail", kwargs={"pk": pk}
        )
        return redirect(
            _post_acl_fallback_url(
                request, BackNavigator(request), deleted_detail_url=deleted_detail_url
            )
        )


class ACLEntryCreateView(LoginRequiredMixin, View):
    """ACLEntry 追加画面（§2.3.1 No.6 / §4.2.1）。"""

    template_name = "permissions/acl_entry_form.html"

    def _next_order(self, acl: AccessList) -> int:
        last = (
            ACLEntry.objects.filter(access_list=acl)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
        )
        return (last or 0) + 1

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        form = ACLEntryForm(initial={"order": self._next_order(acl)})
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "create",
                "acl": acl,
                "form": form,
                "back": back,
                "acl_usage": AccessListService.get_access_list_usage(
                    acl, viewer=request.user
                ),
            },
        )

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        form = ACLEntryForm(request.POST)
        back = BackNavigator(request)
        if form.is_valid():
            entry = form.build_entry(access_list=acl)
            confirm_demote = request.POST.get("confirm_self_demote") == "1"
            try:
                AccessListService.save_acl_entry(
                    entry,
                    operator=request.user,
                    confirm_self_demote=confirm_demote,
                    enforce_permissions=True,
                )
            except SelfAdminLossConfirmationRequired as exc:
                existing = list(ACLEntry.objects.filter(access_list=acl))
                lacking = AccessListService.find_admins_without_change_accesslist_for_entries(
                    existing + [entry]
                )
                return render(
                    request,
                    "permissions/confirm_action.html",
                    {
                        "active_app": "permissions",
                        "active_menu": "permissions:access_list_list",
                        "back": back,
                        "page_title": "管理者からの除外確認",
                        "heading": "管理者権限変更の確認",
                        "prompt_message": " ".join(exc.messages),
                        "warning_message": (
                            _format_missing_change_perm_warning(lacking)
                            if lacking
                            else ""
                        ),
                        "detail_rows": [
                            ("アクセスリスト", acl.name),
                            ("権限レベル", entry.get_permission_level_display()),
                            ("並び順", str(entry.order)),
                        ],
                        "acl_usage": AccessListService.get_access_list_usage(
                            acl, viewer=request.user
                        ),
                        "can_execute": True,
                        "submit_label": "確定して保存",
                        "submit_btn_class": "app-btn app-btn--warning",
                        "hidden_pairs": _post_hidden_pairs(
                            request, exclude_keys={"confirm_self_demote"}
                        )
                        + [("confirm_self_demote", "1")],
                    },
                )
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(request, "アクセスリストに行を追加しました。")
                _emit_missing_change_perm_warning(request, acl)
                detail_url = reverse(
                    "permissions:access_list_detail", kwargs={"pk": acl.pk}
                )
                return redirect(back.redirect_to_detail(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "create",
                "acl": acl,
                "form": form,
                "back": back,
                "acl_usage": AccessListService.get_access_list_usage(
                    acl, viewer=request.user
                ),
            },
        )


class ACLEntryUpdateView(LoginRequiredMixin, View):
    """ACLEntry 編集画面（§2.3.1 No.7 / §4.2.1）。"""

    template_name = "permissions/acl_entry_form.html"

    def _target_user_group_ctx(self, request: HttpRequest, entry: ACLEntry) -> dict:
        if (
            not entry.is_all_users
            and entry.target_content_type_id
            and entry.target_content_type.model == "usergroup"
        ):
            try:
                ug_uuid = uuid.UUID(entry.target_object_id)
            except (TypeError, ValueError):
                ug_uuid = None
            if ug_uuid is not None:
                ug = UserGroup.objects.filter(pk=ug_uuid).first()
                if ug is not None and AccessListService.can_view_user_group(request.user, ug):
                    return {
                        "target_user_group_obj": ug,
                        "target_user_group_url": reverse(
                            "user_groups:user_group_detail", kwargs={"pk": ug.pk}
                        ),
                    }
        return {"target_user_group_obj": None, "target_user_group_url": ""}

    def get(
        self, request: HttpRequest, pk: uuid.UUID, entry_pk: uuid.UUID
    ) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")
        entry = get_object_or_404(ACLEntry, pk=entry_pk, access_list=acl)

        form = ACLEntryForm(instance=entry)
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "edit",
                "acl": acl,
                "entry": entry,
                "form": form,
                "back": back,
                "acl_usage": AccessListService.get_access_list_usage(
                    acl, viewer=request.user
                ),
                **self._target_user_group_ctx(request, entry),
            },
        )

    def post(
        self, request: HttpRequest, pk: uuid.UUID, entry_pk: uuid.UUID
    ) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")
        entry = get_object_or_404(ACLEntry, pk=entry_pk, access_list=acl)

        form = ACLEntryForm(request.POST, instance=entry)
        back = BackNavigator(request)
        if form.is_valid():
            updated_entry = form.build_entry(access_list=acl)
            confirm_demote = request.POST.get("confirm_self_demote") == "1"
            try:
                AccessListService.save_acl_entry(
                    updated_entry,
                    operator=request.user,
                    confirm_self_demote=confirm_demote,
                    enforce_permissions=True,
                )
            except SelfAdminLossConfirmationRequired as exc:
                existing = list(ACLEntry.objects.filter(access_list=acl))
                proposed = [e for e in existing if e.pk != entry.pk] + [updated_entry]
                lacking = AccessListService.find_admins_without_change_accesslist_for_entries(
                    proposed
                )
                return render(
                    request,
                    "permissions/confirm_action.html",
                    {
                        "active_app": "permissions",
                        "active_menu": "permissions:access_list_list",
                        "back": back,
                        "page_title": "管理者からの除外確認",
                        "heading": "管理者権限変更の確認",
                        "prompt_message": " ".join(exc.messages),
                        "warning_message": (
                            _format_missing_change_perm_warning(lacking)
                            if lacking
                            else ""
                        ),
                        "detail_rows": [
                            ("アクセスリスト", acl.name),
                            ("権限レベル", updated_entry.get_permission_level_display()),
                            ("並び順", str(updated_entry.order)),
                        ],
                        "acl_usage": AccessListService.get_access_list_usage(
                            acl, viewer=request.user
                        ),
                        "can_execute": True,
                        "submit_label": "確定して修正",
                        "submit_btn_class": "app-btn app-btn--warning",
                        "hidden_pairs": _post_hidden_pairs(
                            request, exclude_keys={"confirm_self_demote"}
                        )
                        + [("confirm_self_demote", "1")],
                    },
                )
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(request, "アクセスリストの行を修正しました。")
                _emit_missing_change_perm_warning(request, acl)
                return redirect(_post_acl_fallback_url(request, back, acl))

        return render(
            request,
            self.template_name,
            {
                "active_app": "permissions",
                "active_menu": "permissions:access_list_list",
                "mode": "edit",
                "acl": acl,
                "entry": entry,
                "form": form,
                "back": back,
                "acl_usage": AccessListService.get_access_list_usage(
                    acl, viewer=request.user
                ),
                **self._target_user_group_ctx(request, entry),
            },
        )


class ACLEntryDeleteView(LoginRequiredMixin, View):
    """ACLEntry 削除確認・実行（§2.3.1 No.8 / §4.2.1 / HIG §3.3）。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        acl: AccessList,
        entry: ACLEntry,
        *,
        error_message: str = "",
        require_self_demote_flag: bool = False,
    ) -> dict:
        row_info = _build_entry_display_rows([entry])[0]
        existing = list(ACLEntry.objects.filter(access_list=acl))
        remaining = [e for e in existing if e.pk != entry.pk]
        ug_ids = list(
            UserGroup.objects.filter(access_list=acl).values_list("id", flat=True)
        )

        blocked_msg = error_message
        self_loss_warning = ""
        lacking_warning = ""
        before_admins = AccessListService._effective_admin_user_ids(existing)
        try:
            after_admins = AccessListService.validate_entries_structure(
                remaining, user_group_ids_using_this_acl=ug_ids
            )
            if request.user.pk in before_admins and request.user.pk not in after_admins:
                self_loss_warning = (
                    "この行を削除すると、あなた自身がこのアクセスリストの管理者でなくなります。"
                )
            lacking = AccessListService.find_admins_without_change_accesslist(
                after_admins
            )
            if lacking:
                lacking_warning = _format_missing_change_perm_warning(lacking)
        except ValidationError as exc:
            if not blocked_msg:
                blocked_msg = " ".join(exc.messages)

        combined_warning = "\n".join(
            [w for w in (self_loss_warning, lacking_warning) if w]
        )
        hidden_pairs = []
        if require_self_demote_flag or bool(self_loss_warning):
            hidden_pairs.append(("confirm_self_demote", "1"))

        return {
            "active_app": "permissions",
            "active_menu": "permissions:access_list_list",
            "back": BackNavigator(request),
            "page_title": "アクセスリスト行の削除",
            "heading": "アクセスリスト行の削除",
            "prompt_message": "この行をアクセスリストから削除しますか？",
            "irreversible_notice": "この操作は元に戻せません。",
            "warning_message": combined_warning,
            "error_message": blocked_msg,
            "detail_rows": [
                ("アクセスリスト", acl.name),
                ("並び順", str(entry.order)),
                ("対象種別", row_info["target_type_label"]),
                ("対象", row_info["target_label"]),
                ("権限レベル", row_info["level_label"]),
            ],
            "acl_usage": AccessListService.get_access_list_usage(
                acl, viewer=request.user
            ),
            "can_execute": not bool(blocked_msg),
            "submit_label": "削除する",
            "submit_btn_class": "app-btn app-btn--danger",
            "hidden_pairs": hidden_pairs,
        }

    def get(
        self, request: HttpRequest, pk: uuid.UUID, entry_pk: uuid.UUID
    ) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")
        entry = get_object_or_404(ACLEntry, pk=entry_pk, access_list=acl)
        return render(
            request, self.template_name, self._build_context(request, acl, entry)
        )

    def post(
        self, request: HttpRequest, pk: uuid.UUID, entry_pk: uuid.UUID
    ) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_edit_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")
        entry = get_object_or_404(ACLEntry, pk=entry_pk, access_list=acl)
        back = BackNavigator(request)
        confirm_demote = request.POST.get("confirm_self_demote") == "1"

        try:
            AccessListService.delete_acl_entry(
                entry,
                operator=request.user,
                confirm_self_demote=confirm_demote,
                enforce_permissions=True,
            )
        except SelfAdminLossConfirmationRequired as exc:
            ctx = self._build_context(
                request, acl, entry, require_self_demote_flag=True
            )
            if not ctx["warning_message"]:
                ctx["warning_message"] = " ".join(exc.messages)
            return render(request, self.template_name, ctx)
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, acl, entry, error_message=" ".join(exc.messages)
                ),
            )

        messages.success(request, "アクセスリストから行を削除しました。")
        _emit_missing_change_perm_warning(request, acl)
        return redirect(_post_acl_fallback_url(request, back, acl))


class ACLEntryReorderView(LoginRequiredMixin, View):
    """ACLEntry 並び替え確認・実行エンドポイント（§2.3.1 No.9 / §4.2.1）。"""

    def _is_json_request(self, request: HttpRequest) -> bool:
        ctype = request.content_type or ""
        accept = request.headers.get("Accept", "")
        return "application/json" in ctype or "application/json" in accept

    def _parse_payload(self, request: HttpRequest) -> tuple[list[str], bool, bool]:
        if "application/json" in (request.content_type or ""):
            try:
                data = json.loads(request.body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError("リクエスト形式が不正です。") from exc
            entry_ids = [str(x) for x in (data.get("entry_ids") or [])]
            confirmed = bool(data.get("confirmed", False))
            confirm_demote = bool(data.get("confirm_self_demote", False))
            return entry_ids, confirmed, confirm_demote

        entry_ids = request.POST.getlist("entry_ids")
        if not entry_ids and request.POST.get("entry_ids_csv"):
            entry_ids = [
                s.strip() for s in request.POST.get("entry_ids_csv", "").split(",") if s.strip()
            ]
        confirmed = request.POST.get("confirmed") == "1"
        confirm_demote = request.POST.get("confirm_self_demote") == "1"
        return entry_ids, confirmed, confirm_demote

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        is_json = self._is_json_request(request)
        if not AccessListService.can_edit_access_list(request.user, acl):
            if is_json:
                return JsonResponse(
                    {"error": "このアクセスリストを変更する権限がありません。"}, status=403
                )
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        back = BackNavigator(request)
        detail_url = reverse("permissions:access_list_detail", kwargs={"pk": acl.pk})

        try:
            entry_ids, confirmed, confirm_demote = self._parse_payload(request)
        except ValidationError as exc:
            if is_json:
                return JsonResponse({"error": " ".join(exc.messages)}, status=400)
            messages.error(request, " ".join(exc.messages))
            return redirect(back.redirect_to_detail(detail_url))

        # 保存前確認が未実施の場合は試算・検証のみ行い確認表示を返す（§2.3.1 No.9）
        if not confirmed:
            try:
                preview = AccessListService.preview_reorder_acl_entries(
                    acl, entry_ids, operator=request.user
                )
            except ValidationError as exc:
                msg = " ".join(exc.messages)
                if is_json:
                    return JsonResponse({"error": msg}, status=400)
                messages.error(request, msg)
                return redirect(back.redirect_to_detail(detail_url))

            lacking = AccessListService.find_admins_without_change_accesslist(
                preview.effective_admin_user_ids
            )
            lacking_warn = (
                _format_missing_change_perm_warning(lacking) if lacking else ""
            )
            entries_by_id = {
                str(e.pk): e
                for e in ACLEntry.objects.filter(access_list=acl).select_related(
                    "target_content_type"
                )
            }
            ordered_objs = [entries_by_id[eid] for eid in entry_ids if eid in entries_by_id]
            preview_rows = _build_entry_display_rows(ordered_objs)
            acl_usage = AccessListService.get_access_list_usage(
                acl, viewer=request.user
            )

            if is_json:
                return JsonResponse(
                    {
                        "needs_confirmation": True,
                        "operator_lost_admin": preview.operator_lost_admin,
                        "warning_message": lacking_warn,
                        "acl_usage": {
                            "total_count": acl_usage["total_count"],
                            "hidden_count": acl_usage["hidden_count"],
                            "visible_items": [
                                {
                                    "kind_label": item["kind_label"],
                                    "name": item["name"],
                                    "is_disabled": item["is_disabled"],
                                    "is_default": item["is_default"],
                                }
                                for item in acl_usage["visible_items"]
                            ],
                        },
                        "preview_entries": [
                            {
                                "id": str(row["entry"].pk),
                                "order": idx,
                                "target_type": row["target_type_label"],
                                "target": row["target_label"],
                                "permission_level": row["level_label"],
                            }
                            for idx, row in enumerate(preview_rows, start=1)
                        ],
                    }
                )

            warn_parts = []
            if preview.operator_lost_admin:
                warn_parts.append(
                    "並び替えの結果、あなた自身がこのアクセスリストの管理者でなくなります。"
                )
            if lacking_warn:
                warn_parts.append(lacking_warn)

            return render(
                request,
                "permissions/confirm_action.html",
                {
                    "active_app": "permissions",
                    "active_menu": "permissions:access_list_list",
                    "back": back,
                    "page_title": "並び順変更の確認",
                    "heading": "アクセスリスト行の並び順変更",
                    "prompt_message": (
                        f"アクセスリスト「{acl.name}」の並び順を以下の通り変更します。"
                        "先勝ちルールにより評価結果が変わる可能性があります。よろしいですか？"
                    ),
                    "warning_message": "\n".join(warn_parts),
                    "acl_usage": acl_usage,
                    "preview_table_rows": [
                        (idx, row["target_type_label"], row["target_label"], row["level_label"])
                        for idx, row in enumerate(preview_rows, start=1)
                    ],
                    "can_execute": True,
                    "submit_label": "この並び順で保存",
                    "submit_btn_class": (
                        "app-btn app-btn--warning"
                        if preview.operator_lost_admin
                        else "app-btn app-btn--primary"
                    ),
                    "hidden_pairs": [("entry_ids", eid) for eid in entry_ids]
                    + [
                        ("confirmed", "1"),
                        ("confirm_self_demote", "1" if preview.operator_lost_admin else "0"),
                    ],
                },
            )

        try:
            res = AccessListService.reorder_acl_entries(
                acl,
                entry_ids,
                operator=request.user,
                confirm_self_demote=confirm_demote,
                enforce_permissions=True,
            )
        except SelfAdminLossConfirmationRequired as exc:
            msg = " ".join(exc.messages)
            acl_usage = AccessListService.get_access_list_usage(
                acl, viewer=request.user
            )
            if is_json:
                return JsonResponse(
                    {
                        "needs_confirmation": True,
                        "operator_lost_admin": True,
                        "message": msg,
                        "acl_usage": {
                            "total_count": acl_usage["total_count"],
                            "hidden_count": acl_usage["hidden_count"],
                            "visible_items": [
                                {
                                    "kind_label": item["kind_label"],
                                    "name": item["name"],
                                    "is_disabled": item["is_disabled"],
                                    "is_default": item["is_default"],
                                }
                                for item in acl_usage["visible_items"]
                            ],
                        },
                    }
                )
            return render(
                request,
                "permissions/confirm_action.html",
                {
                    "active_app": "permissions",
                    "active_menu": "permissions:access_list_list",
                    "back": back,
                    "page_title": "管理者からの除外確認",
                    "heading": "管理者権限変更の確認",
                    "prompt_message": msg,
                    "acl_usage": acl_usage,
                    "can_execute": True,
                    "submit_label": "確定して保存",
                    "submit_btn_class": "app-btn app-btn--warning",
                    "hidden_pairs": [("entry_ids", eid) for eid in entry_ids]
                    + [("confirmed", "1"), ("confirm_self_demote", "1")],
                },
            )
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            messages.error(request, msg)
            return redirect(back.append_url(detail_url))

        messages.success(request, "アクセスリスト行の並び順を保存しました。")
        _emit_missing_change_perm_warning(request, acl)
        redirect_target = back.redirect_to_detail(detail_url)
        if is_json:
            return JsonResponse(
                {
                    "status": "ok",
                    "operator_lost_admin": res.operator_lost_admin,
                    "redirect_url": redirect_target,
                }
            )
        return redirect(redirect_target)


class AccessListRebuildView(LoginRequiredMixin, View):
    """単一 AccessList の手動再計算（§6.5・そのACLの管理者またはスーパーユーザー）。"""

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        acl = get_object_or_404(AccessList, pk=pk)
        if not AccessListService.can_rebuild_access_list(request.user, acl):
            raise PermissionDenied("このアクセスリストを再計算する権限がありません。")

        back = BackNavigator(request)
        detail_url = reverse("permissions:access_list_detail", kwargs={"pk": acl.pk})
        try:
            AccessListService.manual_rebuild_access_list(
                acl, operator=request.user, enforce_permissions=True
            )
        except Exception as exc:
            messages.error(request, f"権限の再計算に失敗しました: {exc}")
        else:
            messages.success(
                request, f"アクセスリスト「{acl.name}」の権限を再計算しました。"
            )
        return redirect(back.redirect_to_detail(detail_url))


class AccessListRebuildAllView(LoginRequiredMixin, View):
    """全 AccessList の手動再計算（§6.5・スーパーユーザー専用）。"""

    def post(self, request: HttpRequest) -> HttpResponse:
        if not AccessListService.can_rebuild_all_access_lists(request.user):
            raise PermissionDenied("全アクセスリストを再計算する権限がありません。")

        result = AccessListService.manual_rebuild_all_access_lists(
            operator=request.user, enforce_permissions=True
        )
        if result.failed:
            messages.warning(
                request,
                f"全アクセスリスト再計算を実行しました: 成功 {result.succeeded_count}/{result.total} 件、失敗 {len(result.failed)} 件。",
            )
        else:
            messages.success(
                request,
                f"全アクセスリスト（{result.total} 件）の権限を再計算しました。",
            )

        back = BackNavigator(request)
        next_pk = request.POST.get("return_to_acl")
        if next_pk:
            try:
                target_uuid = uuid.UUID(next_pk)
                detail_url = reverse(
                    "permissions:access_list_detail", kwargs={"pk": target_uuid}
                )
                return redirect(back.redirect_to_detail(detail_url))
            except (TypeError, ValueError):
                pass
        return redirect("permissions:access_list_list")
