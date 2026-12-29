"""UserGroup 管理画面のビュー（ACL設計方針 v1.29 §2.3.2 / §3.4 / §4.4 / §4.2.1 / §4.9 / HIG v1.6.3）。"""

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

from accounts.models import CustomUser, UserGroup
from back_navigator.back_navigator import BackNavigator
from permissions.models import AccessListUserRole, AclRole
from permissions.services import AccessListService, SelfAdminLossConfirmationRequired
from permissions.views import PERMISSION_LEVEL_BADGE_CLASS_MAP

from .user_group_forms import (
    UserGroupAddMemberForm,
    UserGroupCreateForm,
    UserGroupUpdateForm,
)


def _format_user_label(u: CustomUser) -> str:
    disp = getattr(u, "display_name", "") or u.get_full_name()
    return f"{disp}（{u.username}）" if disp and disp != u.username else u.username


def _post_user_group_fallback_url(
    request: HttpRequest,
    back: BackNavigator,
    ug: UserGroup | None = None,
    *,
    deleted_detail_url: str = "",
) -> str:
    """操作後に閲覧権を失った場合でも 403 に遷移しない安全な戻り先を返す。"""
    if ug is not None and AccessListService.can_view_user_group(request.user, ug):
        detail_url = reverse("user_groups:user_group_detail", kwargs={"pk": ug.pk})
        return back.redirect_to_detail(detail_url)
    fallback = (
        reverse("user_groups:user_group_list")
        if AccessListService.can_use_user_group_menu(request.user)
        else reverse("home")
    )
    if deleted_detail_url:
        return back.redirect_after_delete(deleted_detail_url, fallback)
    return fallback


def _annotate_usage_display(usage: dict) -> dict:
    """使用先 ACL 一覧の各行にバッジクラスを付与する。"""
    annotated = []
    for item in usage["visible_usages"]:
        annotated.append(
            {
                **item,
                "badge_class": PERMISSION_LEVEL_BADGE_CLASS_MAP.get(
                    item["permission_level"],
                    "app-status-badge app-status-badge--muted",
                ),
            }
        )
    return {
        **usage,
        "visible_usages": annotated,
    }


def _post_hidden_pairs(
    request: HttpRequest, *, exclude_keys: set[str] | None = None
) -> list[tuple[str, str]]:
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


def _build_usage_warning_lines(
    usage: dict, *, include_unset_remove_hint: bool = False
) -> list[str]:
    if usage["total_count"] <= 0:
        return []
    lines = [
        f"このユーザーグループは {usage['total_count']} 件のアクセスリストで使われています。"
    ]
    for item in usage["visible_usages"]:
        lines.append(f"・{item['access_list'].name}（{item['level_label']}）")
    if usage["hidden_count"] > 0:
        lines.append(f"・閲覧権限のないACL {usage['hidden_count']} 件")
    if include_unset_remove_hint and usage["has_unset_anywhere"]:
        lines.append(
            "注意: 「未設定」の行で使われているアクセスリストがあるため、メンバーを外すと、外した人がそのアクセスリストで見られるようになる場合があります。"
        )
    elif usage["has_unset_anywhere"]:
        lines.append("注意: 「未設定」の行として使われているアクセスリストが含まれます。")
    return lines


class UserGroupListView(LoginRequiredMixin, View):
    """ユーザーグループ一覧画面（§2.3.2 No.10）。"""

    template_name = "accounts/user_groups/user_group_list.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        if not AccessListService.can_use_user_group_menu(request.user):
            raise PermissionDenied("ユーザーグループを閲覧する権限がありません。")

        accessible_ids = AccessListService.accessible_user_group_ids(request.user)
        q = request.GET.get("q", "").strip()

        qs = (
            UserGroup.objects.filter(pk__in=accessible_ids)
            .select_related("access_list", "created_by")
            .annotate(member_count=Count("members", distinct=True))
            .order_by("name")
        )
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(description__icontains=q))

        paginator = Paginator(qs, 25)
        page_obj = paginator.get_page(request.GET.get("page"))

        acl_ids = {ug.access_list_id for ug in page_obj.object_list}
        role_by_acl = dict(
            AccessListUserRole.objects.filter(
                access_list_id__in=acl_ids, user_id=request.user.pk
            ).values_list("access_list_id", "role")
        )

        items = []
        for ug in page_obj.object_list:
            my_role = role_by_acl.get(ug.access_list_id)
            if my_role == AclRole.ADMIN or request.user.is_superuser:
                role_label = "管理者"
                role_badge = "app-status-badge app-status-badge--info"
            elif my_role:
                role_label = AclRole(my_role).label
                role_badge = "app-status-badge app-status-badge--muted"
            else:
                role_label = "-"
                role_badge = ""
            can_manage = AccessListService.can_manage_user_group(request.user, ug)
            items.append(
                {
                    "ug": ug,
                    "member_count": ug.member_count,
                    "can_view_acl": AccessListService.can_view_access_list(
                        request.user, ug.access_list_id
                    ),
                    "role_label": role_label,
                    "role_badge": role_badge,
                    "can_manage": can_manage,
                }
            )

        back = BackNavigator(request)
        back.push_current("ユーザーグループ一覧", ["q", "page"])

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_groups",
                "active_menu": "user_groups:user_group_list",
                "back": back,
                "q": q,
                "items": items,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "can_create": AccessListService.can_create_user_group(request.user),
            },
        )


class UserGroupCreateView(LoginRequiredMixin, View):
    """ユーザーグループ新規作成画面（§2.3.2 No.11 / §4.4）。"""

    template_name = "accounts/user_groups/user_group_form.html"

    def dispatch(self, request: HttpRequest, *args, **kwargs):
        if request.user.is_authenticated and not AccessListService.can_create_user_group(
            request.user
        ):
            raise PermissionDenied("ユーザーグループを作成する権限がありません。")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest) -> HttpResponse:
        form = UserGroupCreateForm(user=request.user)
        back = BackNavigator(request)
        has_admin_acls = form.fields["access_list"].queryset.exists()
        return render(
            request,
            self.template_name,
            {
                "active_app": "user_groups",
                "active_menu": "user_groups:user_group_list",
                "mode": "create",
                "form": form,
                "back": back,
                "can_create_new_acl": form.can_create_new_acl,
                "has_admin_acls": has_admin_acls,
            },
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        form = UserGroupCreateForm(request.POST, user=request.user)
        back = BackNavigator(request)
        has_admin_acls = form.fields["access_list"].queryset.exists()
        if form.is_valid():
            cd = form.cleaned_data
            create_new = cd["acl_mode"] == "create_new"
            try:
                ug = AccessListService.create_user_group(
                    name=cd["name"],
                    description=cd.get("description", ""),
                    created_by=request.user,
                    access_list=cd.get("access_list"),
                    create_new_acl=create_new,
                    new_acl_name=cd.get("new_acl_name", ""),
                    enforce_permissions=True,
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(
                    request, f"ユーザーグループ「{ug.name}」を作成しました。"
                )
                detail_url = reverse(
                    "user_groups:user_group_detail", kwargs={"pk": ug.pk}
                )
                return redirect(back.append_url(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_groups",
                "active_menu": "user_groups:user_group_list",
                "mode": "create",
                "form": form,
                "back": back,
                "can_create_new_acl": form.can_create_new_acl,
                "has_admin_acls": has_admin_acls,
            },
        )


class UserGroupDetailView(LoginRequiredMixin, View):
    """ユーザーグループ詳細・メンバー一覧・使用先 ACL 警告表示（§2.3.2 No.12 / §4.4）。"""

    template_name = "accounts/user_groups/user_group_detail.html"

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(
            UserGroup.objects.select_related("access_list", "created_by"), pk=pk
        )
        if not AccessListService.can_view_user_group(request.user, ug):
            raise PermissionDenied("このユーザーグループを閲覧する権限がありません。")

        can_manage = AccessListService.can_manage_user_group(request.user, ug)
        can_view_acl = AccessListService.can_view_access_list(
            request.user, ug.access_list_id
        )

        # §4.4: ACL で使われている旨の警告は、そのグループの ACL の管理者とスーパーユーザーにだけ見せる
        usage = None
        if can_manage:
            raw_usage = AccessListService.get_user_group_acl_usage(
                ug, viewer=request.user
            )
            usage = _annotate_usage_display(raw_usage)

        q = request.GET.get("q", "").strip()
        members_qs = ug.members.select_related(
            "department", "person", "person__primary_contact"
        ).order_by("username")
        total_member_count = members_qs.count()
        if q:
            members_qs = members_qs.filter(
                Q(username__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(person__primary_contact__full_name__icontains=q)
            )

        paginator = Paginator(members_qs, 20)
        page_obj = paginator.get_page(request.GET.get("page"))
        member_rows = []
        for u in page_obj.object_list:
            member_rows.append(
                {
                    "user": u,
                    "user_label": _format_user_label(u),
                    "department_label": str(u.department) if u.department else "-",
                }
            )

        add_form = UserGroupAddMemberForm(user_group=ug) if can_manage else None
        back = BackNavigator(request)
        back.push_current(f"グループ: {ug.name}", ["q", "page"])

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_groups",
                "active_menu": "user_groups:user_group_list",
                "ug": ug,
                "back": back,
                "can_manage": can_manage,
                "can_view_acl": can_view_acl,
                "usage": usage,
                "member_rows": member_rows,
                "total_member_count": total_member_count,
                "filtered_member_count": paginator.count,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "q": q,
                "add_form": add_form,
            },
        )


class UserGroupUpdateView(LoginRequiredMixin, View):
    """ユーザーグループ編集（基本情報・ACL 差し替え、§2.3.2 No.13 / §4.4）。"""

    template_name = "accounts/user_groups/user_group_form.html"

    def _usage_ctx(self, request: HttpRequest, ug: UserGroup) -> dict:
        return _annotate_usage_display(
            AccessListService.get_user_group_acl_usage(ug, viewer=request.user)
        )

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup.objects.select_related("access_list"), pk=pk)
        if not AccessListService.can_manage_user_group(request.user, ug):
            raise PermissionDenied("このユーザーグループを編集する権限がありません。")

        form = UserGroupUpdateForm(
            user=request.user,
            initial={
                "name": ug.name,
                "description": ug.description,
                "access_list": ug.access_list_id,
            },
        )
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "user_groups",
                "active_menu": "user_groups:user_group_list",
                "mode": "edit",
                "ug": ug,
                "form": form,
                "back": back,
                "usage": self._usage_ctx(request, ug),
            },
        )

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup.objects.select_related("access_list"), pk=pk)
        if not AccessListService.can_manage_user_group(request.user, ug):
            raise PermissionDenied("このユーザーグループを編集する権限がありません。")

        form = UserGroupUpdateForm(request.POST, user=request.user)
        back = BackNavigator(request)
        confirm_demote = request.POST.get("confirm_self_demote") == "1"

        if form.is_valid():
            cd = form.cleaned_data
            try:
                updated = AccessListService.update_user_group(
                    ug,
                    name=cd["name"],
                    description=cd.get("description", ""),
                    access_list=cd["access_list"],
                    operator=request.user,
                    confirm_self_demote=confirm_demote,
                    enforce_permissions=True,
                )
            except SelfAdminLossConfirmationRequired as exc:
                return render(
                    request,
                    "permissions/confirm_action.html",
                    {
                        "active_app": "user_groups",
                        "active_menu": "user_groups:user_group_list",
                        "back": back,
                        "page_title": "管理者権限変更の確認",
                        "heading": "管理者権限変更の確認",
                        "prompt_message": " ".join(exc.messages),
                        "warning_message": "\n".join(
                            _build_usage_warning_lines(self._usage_ctx(request, ug))
                        ),
                        "detail_rows": [
                            ("グループ名", cd["name"]),
                            ("差し替え前ACL", ug.access_list.name),
                            ("差し替え後ACL", cd["access_list"].name),
                        ],
                        "can_execute": True,
                        "submit_label": "確定して修正",
                        "submit_btn_class": "app-btn app-btn--warning",
                        "hidden_pairs": _post_hidden_pairs(
                            request, exclude_keys={"confirm_self_demote"}
                        )
                        + [("confirm_self_demote", "1")],
                    },
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(
                    request, f"ユーザーグループ「{updated.name}」を更新しました。"
                )
                detail_url = reverse(
                    "user_groups:user_group_detail", kwargs={"pk": updated.pk}
                )
                return redirect(back.redirect_to_detail(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_groups",
                "active_menu": "user_groups:user_group_list",
                "mode": "edit",
                "ug": ug,
                "form": form,
                "back": back,
                "usage": self._usage_ctx(request, ug),
            },
        )


class UserGroupDeleteView(LoginRequiredMixin, View):
    """ユーザーグループ削除確認・実行（§2.3.2 No.14 / §4.4 / HIG §3.3）。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        ug: UserGroup,
        *,
        error_message: str = "",
    ) -> dict:
        blocked_msg = error_message
        if not blocked_msg:
            try:
                AccessListService.validate_user_group_deletion(ug)
            except ValidationError as exc:
                blocked_msg = " ".join(exc.messages)

        member_count = ug.members.count()
        return {
            "active_app": "user_groups",
            "active_menu": "user_groups:user_group_list",
            "back": BackNavigator(request),
            "page_title": "ユーザーグループの削除",
            "heading": "ユーザーグループの削除",
            "prompt_message": f"ユーザーグループ「{ug.name}」を削除しますか？",
            "irreversible_notice": "この操作は元に戻せません。",
            "detail_rows": [
                ("グループ名", ug.name),
                ("説明", ug.description or "-"),
                ("メンバー数", f"{member_count} 名"),
            ],
            "error_message": blocked_msg,
            "can_execute": not bool(blocked_msg),
            "submit_label": "削除する",
            "submit_btn_class": "app-btn app-btn--danger",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup, pk=pk)
        if not AccessListService.can_manage_user_group(request.user, ug):
            raise PermissionDenied("このユーザーグループを削除する権限がありません。")
        return render(request, self.template_name, self._build_context(request, ug))

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup, pk=pk)
        if not AccessListService.can_manage_user_group(request.user, ug):
            raise PermissionDenied("このユーザーグループを削除する権限がありません。")

        ug_name = ug.name
        try:
            AccessListService.delete_user_group(
                ug, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, ug, error_message=" ".join(exc.messages)
                ),
            )

        messages.success(request, f"ユーザーグループ「{ug_name}」を削除しました。")
        deleted_detail_url = reverse("user_groups:user_group_detail", kwargs={"pk": pk})
        return redirect(
            _post_user_group_fallback_url(
                request, BackNavigator(request), deleted_detail_url=deleted_detail_url
            )
        )


class UserGroupAddMemberView(LoginRequiredMixin, View):
    """ユーザーグループへのメンバー追加確認・実行（§2.3.2 No.15 / §4.4 / §4.9）。"""

    def _is_json_request(self, request: HttpRequest) -> bool:
        ctype = request.content_type or ""
        accept = request.headers.get("Accept", "")
        return "application/json" in ctype or "application/json" in accept

    def _parse_input(self, request: HttpRequest) -> tuple[list[int], bool]:
        if "application/json" in (request.content_type or ""):
            try:
                data = json.loads(request.body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError("リクエスト形式が不正です。") from exc
            raw_ids = data.get("user_ids") or (
                [data["user"]] if data.get("user") else []
            )
            confirmed = bool(data.get("confirmed", False))
        else:
            raw_ids = request.POST.getlist("user_ids") or request.POST.getlist("user")
            confirmed = request.POST.get("confirmed") == "1"

        user_ids: list[int] = []
        for raw in raw_ids:
            try:
                user_ids.append(int(raw))
            except (TypeError, ValueError) as exc:
                raise ValidationError("指定されたユーザー ID が不正です。") from exc
        if not user_ids:
            raise ValidationError("追加するユーザーを選択してください。")
        return user_ids, confirmed

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup, pk=pk)
        is_json = self._is_json_request(request)
        if not AccessListService.can_manage_user_group(request.user, ug):
            if is_json:
                return JsonResponse(
                    {"error": "このユーザーグループのメンバーを追加する権限がありません。"},
                    status=403,
                )
            raise PermissionDenied("このユーザーグループのメンバーを追加する権限がありません。")

        back = BackNavigator(request)
        detail_url = reverse("user_groups:user_group_detail", kwargs={"pk": ug.pk})

        try:
            user_ids, confirmed = self._parse_input(request)
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            messages.error(request, msg)
            return redirect(back.append_url(detail_url))

        target_users = list(CustomUser.objects.filter(pk__in=user_ids, is_active=True))
        if len(target_users) != len(set(user_ids)):
            msg = "指定されたユーザーが存在しないか、無効化されています。"
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            messages.error(request, msg)
            return redirect(back.append_url(detail_url))

        usage = AccessListService.get_user_group_acl_usage(ug, viewer=request.user)
        # §2.3.2 No.15 / §4.4: 管理者の行で使われているグループへの追加は確認画面を出す
        if usage["used_as_admin"] and not confirmed:
            if is_json:
                return JsonResponse(
                    {
                        "needs_confirmation": True,
                        "used_as_admin": True,
                        "usage_total_count": usage["total_count"],
                        "visible_usages": [
                            {
                                "access_list_name": item["access_list"].name,
                                "permission_level": item["level_label"],
                            }
                            for item in usage["visible_usages"]
                        ],
                        "hidden_count": usage["hidden_count"],
                    }
                )
            warn_lines = [
                "このグループはアクセスリストの管理者権限で使われているため、メンバーを追加すると管理者権限が付与されます。"
            ] + _build_usage_warning_lines(usage)
            return render(
                request,
                "permissions/confirm_action.html",
                {
                    "active_app": "user_groups",
                    "active_menu": "user_groups:user_group_list",
                    "back": back,
                    "page_title": "メンバー追加の確認",
                    "heading": "メンバー追加の確認",
                    "prompt_message": (
                        f"ユーザーグループ「{ug.name}」に次のメンバーを追加しますか？"
                    ),
                    "warning_message": "\n".join(warn_lines),
                    "detail_rows": [
                        ("グループ名", ug.name),
                        (
                            "追加するユーザー",
                            "、".join(_format_user_label(u) for u in target_users),
                        ),
                    ],
                    "can_execute": True,
                    "submit_label": "追加する",
                    "submit_btn_class": "app-btn app-btn--warning",
                    "hidden_pairs": [("user_ids", str(u.pk)) for u in target_users]
                    + [("confirmed", "1")],
                },
            )

        try:
            AccessListService.add_user_group_members(
                ug,
                target_users,
                operator=request.user,
                enforce_permissions=True,
            )
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            messages.error(request, msg)
            return redirect(back.append_url(detail_url))

        messages.success(
            request,
            f"「{ug.name}」にメンバー {len(target_users)} 名を追加しました。",
        )
        redirect_target = back.redirect_to_detail(detail_url)
        if is_json:
            return JsonResponse({"status": "ok", "redirect_url": redirect_target})
        return redirect(redirect_target)


class UserGroupRemoveMemberView(LoginRequiredMixin, View):
    """ユーザーグループからのメンバー除外確認・実行（§2.3.2 No.16 / §4.4 / §4.9）。"""

    template_name = "permissions/confirm_action.html"

    def _is_json_request(self, request: HttpRequest) -> bool:
        ctype = request.content_type or ""
        accept = request.headers.get("Accept", "")
        return "application/json" in ctype or "application/json" in accept

    def _build_confirm_context(
        self,
        request: HttpRequest,
        ug: UserGroup,
        target_users: list[CustomUser],
        *,
        error_message: str = "",
    ) -> dict:
        target_ids = [u.pk for u in target_users]
        blocked_msg = error_message
        if not blocked_msg:
            try:
                AccessListService.validate_user_group_member_removal(
                    ug, target_ids, operator=request.user
                )
            except ValidationError as exc:
                blocked_msg = " ".join(exc.messages)

        usage = AccessListService.get_user_group_acl_usage(ug, viewer=request.user)
        will_lose_self = (
            AccessListService._will_lose_own_admin_after_user_group_member_removal(
                ug, target_ids, operator=request.user
            )
        )
        warn_lines: list[str] = []
        if will_lose_self:
            warn_lines.append(
                "警告: この操作を実行すると、あなた自身がこのグループの管理者でなくなります。実行後はメンバーを編集できなくなります。"
            )
        warn_lines.extend(
            _build_usage_warning_lines(usage, include_unset_remove_hint=True)
        )

        return {
            "active_app": "user_groups",
            "active_menu": "user_groups:user_group_list",
            "back": BackNavigator(request),
            "page_title": "メンバー除外の確認",
            "heading": "メンバー除外の確認",
            "prompt_message": (
                f"ユーザーグループ「{ug.name}」から以下のメンバーを外しますか？"
            ),
            "warning_message": "\n".join(warn_lines),
            "error_message": blocked_msg,
            "detail_rows": [
                ("グループ名", ug.name),
                (
                    "外すメンバー",
                    "、".join(_format_user_label(u) for u in target_users),
                ),
            ],
            "can_execute": not bool(blocked_msg),
            "submit_label": (
                "管理者から外れて除外する" if will_lose_self else "外す"
            ),
            "submit_btn_class": "app-btn app-btn--warning",
            "hidden_pairs": [("user_ids", str(u.pk)) for u in target_users]
            + [
                ("confirmed", "1"),
                ("confirm_self_demote", "1" if will_lose_self else "0"),
            ],
        }

    def get(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup, pk=pk)
        if not AccessListService.can_manage_user_group(request.user, ug):
            raise PermissionDenied("このユーザーグループのメンバーを除外する権限がありません。")

        raw_id = request.GET.get("user_id")
        if not raw_id or not str(raw_id).isdigit():
            raise ValidationError("除外するユーザーが指定されていません。")
        target_user = get_object_or_404(CustomUser, pk=int(raw_id))
        return render(
            request,
            self.template_name,
            self._build_confirm_context(request, ug, [target_user]),
        )

    def _parse_post(self, request: HttpRequest) -> tuple[list[int], bool, bool]:
        if "application/json" in (request.content_type or ""):
            try:
                data = json.loads(request.body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError("リクエスト形式が不正です。") from exc
            raw_ids = data.get("user_ids") or (
                [data["user_id"]] if data.get("user_id") else []
            )
            confirmed = bool(data.get("confirmed", False))
            confirm_demote = bool(data.get("confirm_self_demote", False))
        else:
            raw_ids = request.POST.getlist("user_ids") or request.POST.getlist("user_id")
            confirmed = request.POST.get("confirmed") == "1"
            confirm_demote = request.POST.get("confirm_self_demote") == "1"

        user_ids: list[int] = []
        for raw in raw_ids:
            try:
                user_ids.append(int(raw))
            except (TypeError, ValueError) as exc:
                raise ValidationError("指定されたユーザー ID が不正です。") from exc
        if not user_ids:
            raise ValidationError("除外するユーザーを選択してください。")
        return user_ids, confirmed, confirm_demote

    def post(self, request: HttpRequest, pk: uuid.UUID) -> HttpResponse:
        ug = get_object_or_404(UserGroup, pk=pk)
        is_json = self._is_json_request(request)
        if not AccessListService.can_manage_user_group(request.user, ug):
            if is_json:
                return JsonResponse(
                    {"error": "このユーザーグループのメンバーを除外する権限がありません。"},
                    status=403,
                )
            raise PermissionDenied("このユーザーグループのメンバーを除外する権限がありません。")

        back = BackNavigator(request)
        detail_url = reverse("user_groups:user_group_detail", kwargs={"pk": ug.pk})

        try:
            user_ids, confirmed, confirm_demote = self._parse_post(request)
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            messages.error(request, msg)
            return redirect(back.append_url(detail_url))

        target_users = list(CustomUser.objects.filter(pk__in=user_ids))
        if not target_users:
            msg = "対象のユーザーが見つかりません。"
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            messages.error(request, msg)
            return redirect(back.append_url(detail_url))

        # 最後の管理者チェックは確認画面より先に必ず拒否する
        try:
            AccessListService.validate_user_group_member_removal(
                ug, [u.pk for u in target_users], operator=request.user
            )
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            return render(
                request,
                self.template_name,
                self._build_confirm_context(request, ug, target_users, error_message=msg),
            )

        usage = AccessListService.get_user_group_acl_usage(ug, viewer=request.user)
        will_lose_self = (
            AccessListService._will_lose_own_admin_after_user_group_member_removal(
                ug, [u.pk for u in target_users], operator=request.user
            )
        )
        needs_confirm = (usage["total_count"] > 0 or will_lose_self) and not confirmed

        if needs_confirm:
            if is_json:
                return JsonResponse(
                    {
                        "needs_confirmation": True,
                        "will_lose_self_admin": will_lose_self,
                        "usage_total_count": usage["total_count"],
                        "has_unset_anywhere": usage["has_unset_anywhere"],
                        "hidden_count": usage["hidden_count"],
                        "visible_usages": [
                            {
                                "access_list_name": item["access_list"].name,
                                "permission_level": item["level_label"],
                            }
                            for item in usage["visible_usages"]
                        ],
                    }
                )
            return render(
                request,
                self.template_name,
                self._build_confirm_context(request, ug, target_users),
            )

        try:
            AccessListService.remove_user_group_members(
                ug,
                target_users,
                operator=request.user,
                confirm_self_demote=confirm_demote or confirmed,
                enforce_permissions=True,
            )
        except SelfAdminLossConfirmationRequired as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse(
                    {"needs_confirmation": True, "will_lose_self_admin": True, "message": msg}
                )
            return render(
                request,
                self.template_name,
                self._build_confirm_context(request, ug, target_users),
            )
        except ValidationError as exc:
            msg = " ".join(exc.messages)
            if is_json:
                return JsonResponse({"error": msg}, status=400)
            return render(
                request,
                self.template_name,
                self._build_confirm_context(request, ug, target_users, error_message=msg),
            )

        messages.success(
            request,
            f"「{ug.name}」からメンバー {len(target_users)} 名を除外しました。",
        )
        fallback_url = _post_user_group_fallback_url(request, back, ug)
        if is_json:
            return JsonResponse({"status": "ok", "redirect_url": fallback_url})

        return redirect(fallback_url)
