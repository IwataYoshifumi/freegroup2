"""部署（Department）管理画面のビュー（指示書 2-2c / HIG v1.6.3）。"""

from __future__ import annotations

import json

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from permissions.models import ACLEntry
from permissions.services import AccessListService

from .constants import AuthSource
from .department_forms import (
    DepartmentChangeParentForm,
    DepartmentCreateForm,
    DepartmentUpdateForm,
)
from .models import CustomUser, Department
from .services import (
    build_department_tree_rows,
    can_change_department,
    can_create_department,
    can_delete_department,
    can_use_department_menu,
    change_department_parent,
    create_department,
    delete_department,
    disable_department,
    enable_department,
    get_department_breadcrumbs,
    get_department_descendant_ids,
    move_department_order,
    reorder_sibling_departments,
    update_department,
    validate_department_deletion_for_ui,
)


def _format_user_label(user: CustomUser) -> str:
    disp = getattr(user, "display_name", "") or user.get_full_name()
    return f"{disp}（{user.username}）" if disp and disp != user.username else user.username


def _department_confirm_detail_rows(dept: Department, used_acl_count: int) -> list[tuple[str, str]]:
    active_users = CustomUser.objects.filter(department=dept, is_active=True).count()
    total_users = CustomUser.objects.filter(department=dept).count()
    child_count = Department.objects.filter(parent=dept).count()
    return [
        ("部署名", dept.name),
        ("部署コード", dept.code or "-"),
        ("親部署", dept.parent.name if dept.parent else "-"),
        ("由来", "LDAP" if dept.auth_source == AuthSource.LDAP else "手動"),
        ("状態", "有効" if dept.is_active else "無効"),
        ("下の部署", f"{child_count} 件"),
        ("所属ユーザー", f"有効 {active_users} 名（全 {total_users} 名）"),
        ("使われているACLの件数", f"{used_acl_count} 件"),
    ]


class DepartmentListView(LoginRequiredMixin, View):
    """部署一覧画面（親子ツリー字下げ・折りたたみ・ドラッグ並べ替え・⋮メニュー）。"""

    template_name = "accounts/departments/department_list.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        if not can_use_department_menu(request.user):
            raise PermissionDenied("部署を閲覧する権限がありません。")

        q = request.GET.get("q", "").strip()
        all_depts = list(
            Department.objects.select_related("parent")
            .annotate(
                active_user_count=Count(
                    "users", filter=Q(users__is_active=True), distinct=True
                ),
                total_user_count=Count("users", distinct=True),
            )
            .order_by("sort_order", "name", "pk")
        )

        parent_ids_with_children = {
            d.parent_id for d in all_depts if d.parent_id is not None
        }

        dept_ct = ContentType.objects.get_for_model(Department)
        acl_ids_by_dept: dict[str, set] = {}
        for target_obj_id, acl_id in ACLEntry.objects.filter(
            is_all_users=False, target_content_type=dept_ct
        ).values_list("target_object_id", "access_list_id"):
            acl_ids_by_dept.setdefault(target_obj_id, set()).add(acl_id)

        tree_rows = build_department_tree_rows(all_depts)
        if q:
            q_lower = q.lower()
            matched_rows = [
                row
                for row in tree_rows
                if q_lower in row["dept"].name.lower()
                or (row["dept"].code and q_lower in row["dept"].code.lower())
            ]
            matched_ids = {row["dept"].pk for row in matched_rows}
            visible_depth_by_id: dict[int, int] = {}
            display_rows = []
            for row in matched_rows:
                dept = row["dept"]
                if dept.parent_id in matched_ids:
                    depth = visible_depth_by_id[dept.parent_id] + 1
                else:
                    depth = 0
                visible_depth_by_id[dept.pk] = depth
                display_rows.append(
                    {
                        "dept": dept,
                        "depth": depth,
                        "indent_px": depth * 20,
                        "show_parent_hint": (
                            dept.parent is not None and dept.parent_id not in matched_ids
                        ),
                    }
                )
        else:
            display_rows = [
                {
                    "dept": row["dept"],
                    "depth": row["depth"],
                    "indent_px": row["indent_px"],
                    "show_parent_hint": False,
                }
                for row in tree_rows
            ]

        siblings_by_parent: dict[int | None, list[dict]] = {}
        if not q:
            for row in display_rows:
                siblings_by_parent.setdefault(row["dept"].parent_id, []).append(row)

        sibling_pos: dict[int, tuple[bool, bool]] = {}
        for sib_list in siblings_by_parent.values():
            total_sibs = len(sib_list)
            for idx, row in enumerate(sib_list):
                sibling_pos[row["dept"].pk] = (idx > 0, idx < total_sibs - 1)

        can_create = can_create_department(request.user)
        can_change = can_change_department(request.user)
        can_delete = can_delete_department(request.user)

        for row in display_rows:
            dept = row["dept"]
            is_ldap = dept.auth_source == AuthSource.LDAP
            can_up_pos, can_down_pos = sibling_pos.get(dept.pk, (False, False))
            has_children = dept.pk in parent_ids_with_children
            can_move_up = bool(not q and can_change and can_up_pos)
            can_move_down = bool(not q and can_change and can_down_pos)
            can_add_child = bool(can_create and not is_ldap)
            can_edit = bool(can_change and not is_ldap)
            can_change_parent = bool(can_change and not is_ldap)
            can_toggle_active = bool(can_change)
            show_row_menu = any(
                (
                    can_move_up,
                    can_move_down,
                    can_add_child,
                    can_edit,
                    can_change_parent,
                    can_toggle_active,
                    can_delete,
                )
            )
            row.update(
                {
                    "is_ldap": is_ldap,
                    "has_children": has_children,
                    "can_move_up": can_move_up,
                    "can_move_down": can_move_down,
                    "can_add_child": can_add_child,
                    "can_edit": can_edit,
                    "can_change_parent": can_change_parent,
                    "can_toggle_active": can_toggle_active,
                    "can_delete": can_delete,
                    "show_row_menu": show_row_menu,
                    "active_user_count": dept.active_user_count,
                    "total_user_count": dept.total_user_count,
                    "used_acl_count": len(acl_ids_by_dept.get(str(dept.pk), ())),
                }
            )

        back = BackNavigator(request)
        back.push_current("部署一覧", ["q"])

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "back": back,
                "q": q,
                "items": display_rows,
                "total_count": len(all_depts),
                "has_any_children": bool(parent_ids_with_children),
                "can_create": can_create,
                "can_drag": bool(can_change and not q),
            },
        )


class DepartmentCreateView(LoginRequiredMixin, View):
    """部署新規作成画面（手動部署を作成・同一親の末尾へ配置）。"""

    template_name = "accounts/departments/department_form.html"

    def dispatch(self, request: HttpRequest, *args, **kwargs):
        if request.user.is_authenticated and not can_create_department(request.user):
            raise PermissionDenied("部署を作成する権限がありません。")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request: HttpRequest) -> HttpResponse:
        initial: dict = {}
        parent_param = request.GET.get("parent", "").strip()
        if parent_param.isdigit():
            parent_obj = Department.objects.filter(pk=int(parent_param)).first()
            if parent_obj is not None:
                initial["parent"] = parent_obj.pk
        form = DepartmentCreateForm(initial=initial)
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "mode": "create",
                "form": form,
                "back": back,
            },
        )

    def post(self, request: HttpRequest) -> HttpResponse:
        form = DepartmentCreateForm(request.POST)
        back = BackNavigator(request)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                dept = create_department(
                    operator=request.user,
                    name=cd["name"],
                    code=cd.get("code"),
                    parent=cd.get("parent"),
                    enforce_permissions=True,
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(request, f"部署「{dept.name}」を作成しました。")
                detail_url = reverse(
                    "accounts:department_detail", kwargs={"pk": dept.pk}
                )
                return redirect(back.append_url(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "mode": "create",
                "form": form,
                "back": back,
            },
        )


class DepartmentDetailView(LoginRequiredMixin, View):
    """部署詳細画面（階層パンくず・所属ユーザー・下の部署・使用ACL件数）。"""

    template_name = "accounts/departments/department_detail.html"

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_use_department_menu(request.user):
            raise PermissionDenied("部署を閲覧する権限がありません。")

        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        is_ldap = dept.auth_source == AuthSource.LDAP
        can_change = can_change_department(request.user)
        can_delete = can_delete_department(request.user)
        can_view_users = request.user.has_perm("accounts.retire_user")

        used_acl_count = AccessListService.get_used_acl_count_for_department(dept)
        breadcrumbs = get_department_breadcrumbs(dept)

        child_departments = list(
            Department.objects.filter(parent=dept)
            .annotate(
                active_user_count=Count(
                    "users", filter=Q(users__is_active=True), distinct=True
                ),
                total_user_count=Count("users", distinct=True),
            )
            .order_by("sort_order", "name", "pk")
        )

        q = request.GET.get("q", "").strip()
        members_base = CustomUser.objects.filter(department=dept)
        total_user_count = members_base.count()
        active_user_count = members_base.filter(is_active=True).count()

        members_qs = members_base.select_related(
            "role", "person", "person__primary_contact"
        ).order_by("-is_active", "username")
        if q:
            members_qs = members_qs.filter(
                Q(username__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(person__primary_contact__full_name__icontains=q)
            )

        paginator = Paginator(members_qs, 20)
        page_obj = paginator.get_page(request.GET.get("page"))
        member_rows = [
            {
                "user": u,
                "user_label": _format_user_label(u),
            }
            for u in page_obj.object_list
        ]

        back = BackNavigator(request)
        back.push_current(f"部署: {dept.name}", ["q", "page"])

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "dept": dept,
                "breadcrumbs": breadcrumbs,
                "back": back,
                "is_ldap": is_ldap,
                "can_change": can_change,
                "can_edit": can_change and not is_ldap,
                "can_change_parent": can_change and not is_ldap,
                "can_delete": can_delete,
                "can_view_users": can_view_users,
                "used_acl_count": used_acl_count,
                "child_departments": child_departments,
                "member_rows": member_rows,
                "total_user_count": total_user_count,
                "active_user_count": active_user_count,
                "filtered_user_count": paginator.count,
                "page_obj": page_obj,
                "paginator": paginator,
                "is_paginated": page_obj.has_other_pages(),
                "q": q,
            },
        )


class DepartmentUpdateView(LoginRequiredMixin, View):
    """部署名・コード編集画面（手動部署のみ編集可・LDAP部署は拒否）。"""

    template_name = "accounts/departments/department_form.html"

    def _get_editable_dept(self, request: HttpRequest, pk: int) -> Department:
        if not can_change_department(request.user):
            raise PermissionDenied("部署を編集する権限がありません。")
        dept = get_object_or_404(Department, pk=pk)
        if dept.auth_source == AuthSource.LDAP:
            raise PermissionDenied(
                "LDAPから読み込んだ部署は、部署名や親部署などを編集できません。"
            )
        return dept

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        dept = self._get_editable_dept(request, pk)
        form = DepartmentUpdateForm(
            instance=dept,
            initial={
                "name": dept.name,
                "code": dept.code or "",
            },
        )
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "mode": "edit",
                "dept": dept,
                "form": form,
                "back": back,
            },
        )

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        dept = self._get_editable_dept(request, pk)
        form = DepartmentUpdateForm(request.POST, instance=dept)
        back = BackNavigator(request)
        if form.is_valid():
            cd = form.cleaned_data
            try:
                updated = update_department(
                    dept,
                    operator=request.user,
                    name=cd["name"],
                    code=cd.get("code"),
                    enforce_permissions=True,
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                messages.success(request, f"部署「{updated.name}」を更新しました。")
                detail_url = reverse(
                    "accounts:department_detail", kwargs={"pk": updated.pk}
                )
                return redirect(back.redirect_to_detail(detail_url))

        return render(
            request,
            self.template_name,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "mode": "edit",
                "dept": dept,
                "form": form,
                "back": back,
            },
        )


class DepartmentChangeParentView(LoginRequiredMixin, View):
    """親部署変更画面（変更先選択 → 確認画面 → 実行）。"""

    form_template = "accounts/departments/department_change_parent.html"
    confirm_template = "permissions/confirm_action.html"

    def _get_editable_dept(self, request: HttpRequest, pk: int) -> Department:
        if not can_change_department(request.user):
            raise PermissionDenied("親部署を変更する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        if dept.auth_source == AuthSource.LDAP:
            raise PermissionDenied("LDAPから読み込んだ部署は親部署を変更できません。")
        return dept

    def _render_form(
        self,
        request: HttpRequest,
        dept: Department,
        form: DepartmentChangeParentForm,
        back: BackNavigator,
    ) -> HttpResponse:
        return render(
            request,
            self.form_template,
            {
                "active_app": "user_mgmt",
                "active_menu": "accounts:department_list",
                "dept": dept,
                "form": form,
                "back": back,
            },
        )

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        dept = self._get_editable_dept(request, pk)
        form = DepartmentChangeParentForm(
            instance=dept, initial={"parent": dept.parent_id}
        )
        return self._render_form(request, dept, form, BackNavigator(request))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        dept = self._get_editable_dept(request, pk)
        form = DepartmentChangeParentForm(request.POST, instance=dept)
        back = BackNavigator(request)
        confirmed = request.POST.get("confirm") == "1"

        if not form.is_valid():
            return self._render_form(request, dept, form, back)

        new_parent = form.cleaned_data["parent"]
        descendant_count = len(get_department_descendant_ids(dept.pk))

        if not confirmed:
            blocked_msg = ""
            try:
                AccessListService.validate_department_parent_change(
                    dept, new_parent, operator=request.user
                )
            except ValidationError as exc:
                blocked_msg = " ".join(exc.messages)

            new_parent_label = new_parent.name if new_parent else "（最上位部署）"
            old_parent_label = dept.parent.name if dept.parent else "（最上位部署）"
            return render(
                request,
                self.confirm_template,
                {
                    "active_app": "user_mgmt",
                    "active_menu": "accounts:department_list",
                    "back": back,
                    "page_title": "親部署の変更",
                    "heading": "親部署の変更",
                    "prompt_message": f"部署「{dept.name}」の親部署を変更しますか？",
                    "error_message": blocked_msg,
                    "detail_rows": [
                        ("対象部署", dept.name),
                        ("現在の親部署", old_parent_label),
                        ("変更後の親部署", new_parent_label),
                        ("一緒に移動する下の部署", f"{descendant_count} 件"),
                    ],
                    "can_execute": not bool(blocked_msg),
                    "submit_label": "変更する",
                    "submit_btn_class": "app-btn app-btn--primary",
                    "hidden_pairs": [
                        ("parent", str(new_parent.pk) if new_parent else ""),
                        ("confirm", "1"),
                    ],
                },
            )

        try:
            updated = change_department_parent(
                dept,
                operator=request.user,
                new_parent=new_parent,
                enforce_permissions=True,
            )
        except ValidationError as exc:
            for msg in exc.messages:
                form.add_error(None, msg)
            return self._render_form(request, dept, form, back)

        messages.success(request, f"部署「{updated.name}」の親部署を変更しました。")
        detail_url = reverse("accounts:department_detail", kwargs={"pk": updated.pk})
        return redirect(back.redirect_to_detail(detail_url))


class DepartmentMoveView(LoginRequiredMixin, View):
    """同じ親の中での 1 段上下移動エンドポイント（POST 専用）。"""

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_change_department(request.user):
            raise PermissionDenied("部署を並べ替える権限がありません。")
        dept = get_object_or_404(Department, pk=pk)
        direction = request.POST.get("direction", "")
        try:
            move_department_order(
                dept,
                operator=request.user,
                direction=direction,
                enforce_permissions=True,
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        return redirect("accounts:department_list")


class DepartmentReorderView(LoginRequiredMixin, View):
    """同じ親の中でのドラッグ並べ替え保存（JSON POST）。"""

    def post(self, request: HttpRequest) -> HttpResponse:
        if not can_change_department(request.user):
            return JsonResponse(
                {"error": "部署を並べ替える権限がありません。"}, status=403
            )
        try:
            data = json.loads(request.body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse({"error": "リクエスト形式が不正です。"}, status=400)

        raw_parent_id = data.get("parent_id")
        parent_id: int | None
        if raw_parent_id in (None, ""):
            parent_id = None
        else:
            try:
                parent_id = int(raw_parent_id)
            except (TypeError, ValueError):
                return JsonResponse({"error": "親部署の指定が不正です。"}, status=400)

        raw_ids = data.get("ordered_ids")
        if not isinstance(raw_ids, list):
            return JsonResponse({"error": "並び順の指定が不正です。"}, status=400)
        try:
            ordered_ids = [int(x) for x in raw_ids]
        except (TypeError, ValueError):
            return JsonResponse({"error": "部署 ID が不正です。"}, status=400)

        try:
            reorder_sibling_departments(
                operator=request.user,
                parent_id=parent_id,
                ordered_ids=ordered_ids,
                enforce_permissions=True,
            )
        except ValidationError as exc:
            return JsonResponse({"error": " ".join(exc.messages)}, status=400)

        return JsonResponse({"status": "ok"})


class DepartmentDisableView(LoginRequiredMixin, View):
    """部署無効化の確認・実行（2-1c 検証・有効ユーザー所属拒否・ACL管理者0人拒否）。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        dept: Department,
        *,
        error_message: str = "",
    ) -> dict:
        blocked_msg = error_message
        if not blocked_msg:
            if not dept.is_active:
                blocked_msg = "この部署はすでに無効化されています。"
            else:
                try:
                    AccessListService.validate_department_deactivation(
                        dept, operator=request.user
                    )
                except ValidationError as exc:
                    blocked_msg = " ".join(exc.messages)

        warning_msg = ""
        if dept.auth_source == AuthSource.LDAP:
            warning_msg = (
                "この部署はLDAPから読み込んだ部署です。"
                "無効化すると無効状態が保たれます（削除した場合は、LDAPに残っている部署は次の読み込みで作り直されます）。"
            )

        used_acl_count = AccessListService.get_used_acl_count_for_department(dept)
        return {
            "active_app": "user_mgmt",
            "active_menu": "accounts:department_list",
            "back": BackNavigator(request),
            "page_title": "部署の無効化",
            "heading": "部署の無効化",
            "prompt_message": f"部署「{dept.name}」を無効化しますか？",
            "warning_message": warning_msg,
            "error_message": blocked_msg,
            "detail_rows": _department_confirm_detail_rows(dept, used_acl_count),
            "can_execute": not bool(blocked_msg),
            "submit_label": "無効化する",
            "submit_btn_class": "app-btn app-btn--warning",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_change_department(request.user):
            raise PermissionDenied("部署を無効化する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        return render(request, self.template_name, self._build_context(request, dept))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_change_department(request.user):
            raise PermissionDenied("部署を無効化する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        try:
            updated = disable_department(
                dept, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, dept, error_message=" ".join(exc.messages)
                ),
            )

        messages.success(request, f"部署「{updated.name}」を無効化しました。")
        detail_url = reverse("accounts:department_detail", kwargs={"pk": updated.pk})
        return redirect(BackNavigator(request).redirect_to_detail(detail_url))


class DepartmentEnableView(LoginRequiredMixin, View):
    """部署有効化の確認・実行。"""

    template_name = "permissions/confirm_action.html"

    def _build_context(
        self,
        request: HttpRequest,
        dept: Department,
        *,
        error_message: str = "",
    ) -> dict:
        blocked_msg = error_message
        if not blocked_msg and dept.is_active:
            blocked_msg = "この部署はすでに有効です。"
        used_acl_count = AccessListService.get_used_acl_count_for_department(dept)
        return {
            "active_app": "user_mgmt",
            "active_menu": "accounts:department_list",
            "back": BackNavigator(request),
            "page_title": "部署の有効化",
            "heading": "部署の有効化",
            "prompt_message": f"部署「{dept.name}」を有効化しますか？",
            "error_message": blocked_msg,
            "detail_rows": _department_confirm_detail_rows(dept, used_acl_count),
            "can_execute": not bool(blocked_msg),
            "submit_label": "有効化する",
            "submit_btn_class": "app-btn app-btn--primary",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_change_department(request.user):
            raise PermissionDenied("部署を有効化する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        return render(request, self.template_name, self._build_context(request, dept))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_change_department(request.user):
            raise PermissionDenied("部署を有効化する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        try:
            updated = enable_department(
                dept, operator=request.user, enforce_permissions=True
            )
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, dept, error_message=" ".join(exc.messages)
                ),
            )

        messages.success(request, f"部署「{updated.name}」を有効化しました。")
        detail_url = reverse("accounts:department_detail", kwargs={"pk": updated.pk})
        return redirect(BackNavigator(request).redirect_to_detail(detail_url))


class DepartmentDeleteView(LoginRequiredMixin, View):
    """部署削除の確認・実行（下の部署拒否・2-1c ACL 削除拒否・LDAP 再作成警告）。"""

    template_name = "permissions/confirm_action.html"

    def _collect_blockers(self, dept: Department) -> str:
        messages_list: list[str] = []
        if Department.objects.filter(parent_id=dept.pk).exists():
            messages_list.append(
                "下の部署が存在するため、削除できません。先に下の部署を移動または削除してください。"
            )
        try:
            AccessListService.validate_department_deletion(dept)
        except ValidationError as exc:
            messages_list.extend(exc.messages)
        return " ".join(messages_list)

    def _build_context(
        self,
        request: HttpRequest,
        dept: Department,
        *,
        error_message: str = "",
    ) -> dict:
        blocked_msg = error_message or self._collect_blockers(dept)
        warning_msg = ""
        if dept.auth_source == AuthSource.LDAP:
            warning_msg = (
                "注意: LDAPから読み込んだ部署です。"
                "LDAPに残っている部署は、次のLDAP読み込みで作り直されます。"
            )
        used_acl_count = AccessListService.get_used_acl_count_for_department(dept)
        return {
            "active_app": "user_mgmt",
            "active_menu": "accounts:department_list",
            "back": BackNavigator(request),
            "page_title": "部署の削除",
            "heading": "部署の削除",
            "prompt_message": f"部署「{dept.name}」を削除しますか？",
            "irreversible_notice": "この操作は元に戻せません。",
            "warning_message": warning_msg,
            "error_message": blocked_msg,
            "detail_rows": _department_confirm_detail_rows(dept, used_acl_count),
            "can_execute": not bool(blocked_msg),
            "submit_label": "削除する",
            "submit_btn_class": "app-btn app-btn--danger",
            "hidden_pairs": [],
        }

    def get(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_delete_department(request.user):
            raise PermissionDenied("部署を削除する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        return render(request, self.template_name, self._build_context(request, dept))

    def post(self, request: HttpRequest, pk: int) -> HttpResponse:
        if not can_delete_department(request.user):
            raise PermissionDenied("部署を削除する権限がありません。")
        dept = get_object_or_404(Department.objects.select_related("parent"), pk=pk)
        dept_name = dept.name
        try:
            validate_department_deletion_for_ui(dept)
            delete_department(dept, operator=request.user, enforce_permissions=True)
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                self._build_context(
                    request, dept, error_message=" ".join(exc.messages)
                ),
            )

        messages.success(request, f"部署「{dept_name}」を削除しました。")
        deleted_detail_url = reverse("accounts:department_detail", kwargs={"pk": pk})
        return redirect(
            BackNavigator(request).redirect_after_delete(
                deleted_detail_url, reverse("accounts:department_list")
            )
        )
