"""担当者に問題があるレコードの一覧・確認・一括付け替えビュー（§9.2.2）。"""

from __future__ import annotations

from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from permissions.migration_audit import list_roleless_active_users
from permissions.owner_migration_forms import BulkOwnerReassignSelectForm
from permissions.owner_migration_services import (
    ISSUE_REASON_LABELS,
    OWNER_KIND_CHOICES,
    build_bulk_reassign_plan,
    can_user_access_owner_migration_view,
    execute_bulk_reassign,
    list_problematic_owner_items,
)


def _format_error(exc: ValidationError) -> str:
    if hasattr(exc, "messages"):
        return "; ".join(exc.messages)
    return str(exc)


def _resolve_list_return_url(back: BackNavigator, fallback_list_url: str) -> str:
    """confirm 画面から一覧へ戻す／完了後に遷移する URL を返す（一覧自身の二重スタックを防ぐ）。"""
    stack = list(back.back_stack)
    list_path = fallback_list_url.split("?")[0]
    target_url = fallback_list_url
    while stack and (
        stack[-1].get("view_name") == "permissions:owner_migration_list"
        or stack[-1].get("url", "").split("?")[0] == list_path
    ):
        target_url = stack.pop().get("url") or fallback_list_url
    if not stack:
        return target_url
    encoded = back._calc_encode_stack(stack)
    sep = "&" if "?" in target_url else "?"
    return f"{target_url}{sep}{urlencode({BackNavigator.PARAM_NAME: encoded})}"


class OwnerMigrationListView(LoginRequiredMixin, View):
    """担当者に問題があるレコードの一覧・ロール未設定ユーザー確認画面（§9.2.1(4)(c) / §9.2.2）。"""

    template_name = "permissions/owner_migration_list.html"

    def _build_context(
        self,
        request: HttpRequest,
        *,
        form: BulkOwnerReassignSelectForm,
        selected_tokens: list[str] | None = None,
        error_message: str = "",
    ) -> dict:
        kind_filter = (request.GET.get("kind") or "").strip()
        issue_filter = (request.GET.get("issue") or "").strip()
        archive_filter = (request.GET.get("archive") or "").strip()

        if kind_filter not in dict(OWNER_KIND_CHOICES):
            kind_filter = ""
        if issue_filter not in ISSUE_REASON_LABELS:
            issue_filter = ""
        if archive_filter not in ("active", "archived"):
            archive_filter = ""

        items = list_problematic_owner_items(
            request.user,
            kind_filter=kind_filter,
            issue_filter=issue_filter,
            archive_filter=archive_filter,
        )
        all_items = (
            items
            if not (kind_filter or issue_filter or archive_filter)
            else list_problematic_owner_items(request.user)
        )
        counts_by_kind = {k: 0 for k, _ in OWNER_KIND_CHOICES}
        for item in all_items:
            counts_by_kind[item.kind] = counts_by_kind.get(item.kind, 0) + 1

        # 「タスク」は、該当がある（または絞り込んでいる）ときだけ出す。該当がなければ今の画面のまま
        kind_choices = tuple(
            (k, label)
            for k, label in OWNER_KIND_CHOICES
            if k != "task" or counts_by_kind.get("task") or kind_filter == "task"
        )

        can_view_roleless = bool(
            getattr(request.user, "is_superuser", False)
            or request.user.has_perm("accounts.retire_user")
            or request.user.has_perm("accounts.assign_role_to_user")
        )
        roleless_users = list_roleless_active_users() if can_view_roleless else []

        back = BackNavigator(request)
        back.push_current("担当者移行確認", ["kind", "issue", "archive"])

        return {
            "active_app": "permissions",
            "active_menu": "permissions:owner_migration_list",
            "back": back,
            "items": items,
            "total_problematic_count": len(all_items),
            "counts_by_kind": [
                (k, label, counts_by_kind.get(k, 0)) for k, label in kind_choices
            ],
            "kind_choices": kind_choices,
            "issue_choices": tuple(ISSUE_REASON_LABELS.items()),
            "kind_filter": kind_filter,
            "issue_filter": issue_filter,
            "archive_filter": archive_filter,
            "can_clear_filters": bool(kind_filter or issue_filter or archive_filter),
            "form": form,
            "selected_tokens": set(selected_tokens or ()),
            "error_message": error_message,
            "can_view_roleless": can_view_roleless,
            "roleless_users": roleless_users,
        }

    def get(self, request: HttpRequest) -> HttpResponse:
        if not can_user_access_owner_migration_view(request.user):
            raise PermissionDenied("担当者移行確認画面を開く権限がありません。")
        selected_tokens: list[str] = []
        initial = None
        if request.GET.get("restore") == "1":
            saved = request.session.pop("owner_migration_restore", None)
            if isinstance(saved, dict):
                selected_tokens = [
                    str(t).strip()
                    for t in (saved.get("tokens") or [])
                    if str(t).strip()
                ]
                new_owner_id = str(saved.get("new_owner") or "").strip()
                if new_owner_id:
                    initial = {"new_owner": new_owner_id}
        form = BulkOwnerReassignSelectForm(initial=initial)
        ctx = self._build_context(
            request, form=form, selected_tokens=selected_tokens
        )
        return render(request, self.template_name, ctx)


class OwnerMigrationConfirmView(LoginRequiredMixin, View):
    """選択レコードの一括付け替え確認・実行ビュー（§9.2.2(3)〜(5)）。"""

    list_template_name = "permissions/owner_migration_list.html"
    confirm_template_name = "permissions/owner_migration_confirm.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        back = BackNavigator(request)
        list_url = reverse("permissions:owner_migration_list")
        return redirect(back.append_url(list_url) if back.back_exist else list_url)

    def _render_list_with_error(
        self,
        request: HttpRequest,
        *,
        form: BulkOwnerReassignSelectForm,
        selected_tokens: list[str],
        error_message: str,
    ) -> HttpResponse:
        helper = OwnerMigrationListView()
        ctx = helper._build_context(
            request,
            form=form,
            selected_tokens=selected_tokens,
            error_message=error_message,
        )
        return render(request, self.list_template_name, ctx)

    def post(self, request: HttpRequest) -> HttpResponse:
        if not can_user_access_owner_migration_view(request.user):
            raise PermissionDenied("担当者を付け替える権限がありません。")

        selected_tokens = [
            t.strip() for t in request.POST.getlist("selected_tokens") if t.strip()
        ]
        form = BulkOwnerReassignSelectForm(request.POST)

        if not selected_tokens:
            return self._render_list_with_error(
                request,
                form=form,
                selected_tokens=[],
                error_message="付け替えるレコードを1件以上選択してください。",
            )

        if not form.is_valid():
            return self._render_list_with_error(
                request,
                form=form,
                selected_tokens=selected_tokens,
                error_message="付け替え先にはロールが設定された有効なユーザーを選択してください。",
            )

        new_owner = form.cleaned_data["new_owner"]
        is_confirmed = request.POST.get("confirm") == "1"

        try:
            plan = build_bulk_reassign_plan(
                operator=request.user,
                tokens=selected_tokens,
                new_owner=new_owner,
            )
        except ValidationError as exc:
            return self._render_list_with_error(
                request,
                form=form,
                selected_tokens=selected_tokens,
                error_message=_format_error(exc),
            )

        back = BackNavigator(request)
        fallback_list_url = reverse("permissions:owner_migration_list")
        list_return_url = _resolve_list_return_url(back, fallback_list_url)
        restore_sep = "&" if "?" in list_return_url else "?"
        list_restore_url = f"{list_return_url}{restore_sep}restore=1"

        if not is_confirmed:
            request.session["owner_migration_restore"] = {
                "tokens": selected_tokens,
                "new_owner": str(new_owner.pk),
            }
            return render(
                request,
                self.confirm_template_name,
                {
                    "active_app": "permissions",
                    "active_menu": "permissions:owner_migration_list",
                    "back": back,
                    "fallback_list_url": fallback_list_url,
                    "list_return_url": list_return_url,
                    "list_restore_url": list_restore_url,
                    "plan": plan,
                    "new_owner": new_owner,
                    "selected_tokens": selected_tokens,
                    "error_message": "",
                },
            )

        if plan.has_zero_editor_list or not plan.can_execute:
            request.session["owner_migration_restore"] = {
                "tokens": selected_tokens,
                "new_owner": str(new_owner.pk),
            }
            return render(
                request,
                self.confirm_template_name,
                {
                    "active_app": "permissions",
                    "active_menu": "permissions:owner_migration_list",
                    "back": back,
                    "fallback_list_url": fallback_list_url,
                    "list_return_url": list_return_url,
                    "list_restore_url": list_restore_url,
                    "plan": plan,
                    "new_owner": new_owner,
                    "selected_tokens": selected_tokens,
                    "error_message": (
                        "先にACLに編集者を追加してください。"
                        if plan.has_zero_editor_list
                        else "付け替え可能なレコードがありません。"
                    ),
                },
            )

        try:
            result = execute_bulk_reassign(
                operator=request.user,
                tokens=selected_tokens,
                new_owner=new_owner,
            )
        except ValidationError as exc:
            return render(
                request,
                self.confirm_template_name,
                {
                    "active_app": "permissions",
                    "active_menu": "permissions:owner_migration_list",
                    "back": back,
                    "fallback_list_url": fallback_list_url,
                    "list_return_url": list_return_url,
                    "list_restore_url": list_restore_url,
                    "plan": plan,
                    "new_owner": new_owner,
                    "selected_tokens": selected_tokens,
                    "error_message": _format_error(exc),
                },
            )

        request.session.pop("owner_migration_restore", None)
        messages.success(
            request,
            f"{result.updated_count} 件の担当者を「{result.new_owner.display_name} (@{result.new_owner.username})」に付け替えました。",
        )
        return redirect(list_return_url)
