from zoneinfo import ZoneInfo

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import (
    Case,
    CharField,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Concat, NullIf, Trim
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views import View
from django.views.generic import DetailView, ListView
from django_otp.plugins.otp_totp.models import TOTPDevice

from back_navigator.back_navigator import BackNavigator
from persons.models import Person

from .constants import ADMIN_ROLE_CODE, AuthSource
from .department_forms import UserDepartmentChangeForm
from .forms import RoleCreateForm, RoleUpdateForm, UserSignatureForm
from .login_security.login_service import (
    COMMON_LOGIN_ERROR_MESSAGE,
    EXPIRED_PENDING_AUTH_MESSAGE,
    LoginStepStatus,
    apply_login_cookie,
    load_pending_auth,
    submit_first_factor,
    submit_second_factor,
)
from .login_security.notifications import summarize_user_agent
from .login_security.policy import is_two_factor_required
from .login_security.second_factor import SecondFactorMethod
from .login_security.totp import has_confirmed_totp
from .login_security.user_lookup import get_security_setting
from .models import AccountLock, CustomUser, LoginAttempt, Role
from .security_status import count_active_admins
from .services import (
    assign_role_to_user,
    can_change_user_department,
    change_user_department,
    create_role,
    delete_role,
    is_self_link_email_match,
    link_user_to_person,
    retire_user,
    role_holder_count,
    self_link_alert_context,
    self_link_person_list_url,
    unlink_user_from_person,
    update_role,
)


class LoginView(View):
    """独自ログインビュー（第一要素入力、仕様書 §4 順1〜5 / §14-8）。"""

    template_name = "accounts/login.html"

    def get(self, request):
        next_url = request.GET.get("next", "")
        return render(request, self.template_name, {"next": next_url})

    def post(self, request):
        username = request.POST.get("username", "")
        password = request.POST.get("password", "")
        next_url = request.POST.get("next", "")

        result = submit_first_factor(
            request,
            username=username,
            password=password,
            next_url=next_url,
        )

        if result.is_completed:
            response = redirect(result.redirect_url)
            apply_login_cookie(response, request, result)
            return response

        if result.status == LoginStepStatus.SECOND_FACTOR_REQUIRED:
            return redirect("accounts:login_verify")

        return render(
            request,
            self.template_name,
            {
                "next": next_url,
                "username": username,
                "error_message": result.error_message or COMMON_LOGIN_ERROR_MESSAGE,
            },
        )


class LoginVerifyView(View):
    """第二要素入力ビュー（認証アプリ／リカバリーコード、仕様書 §4 順6〜11）。"""

    template_name = "accounts/login_verify.html"

    def _resolve_method(self, raw_method: str | None) -> str:
        if raw_method == SecondFactorMethod.RECOVERY_CODE.value:
            return SecondFactorMethod.RECOVERY_CODE.value
        return SecondFactorMethod.TOTP.value

    def get(self, request):
        load_res = load_pending_auth(request)
        if load_res.state is None:
            if load_res.expired:
                messages.error(request, EXPIRED_PENDING_AUTH_MESSAGE)
            return redirect("accounts:login")

        method = self._resolve_method(request.GET.get("method"))
        cfg = get_security_setting()
        return render(
            request,
            self.template_name,
            {
                "method": method,
                "trusted_device_days": cfg.trusted_device_days,
            },
        )

    def post(self, request):
        method = self._resolve_method(request.POST.get("method"))
        code = request.POST.get("code", "")
        trust_device = bool(request.POST.get("trust_device"))

        result = submit_second_factor(
            request,
            code=code,
            method=method,
            trust_device=trust_device,
        )

        if result.is_completed:
            response = redirect(result.redirect_url)
            apply_login_cookie(response, request, result)
            return response

        if result.status in (LoginStepStatus.REJECTED, LoginStepStatus.EXPIRED):
            if result.error_message:
                messages.error(request, result.error_message)
            return redirect("accounts:login")

        error_message = (
            result.error_message
            if result.status == LoginStepStatus.CODE_USED
            else COMMON_LOGIN_ERROR_MESSAGE
        )
        cfg = get_security_setting()
        return render(
            request,
            self.template_name,
            {
                "method": method,
                "trusted_device_days": cfg.trusted_device_days,
                "error_message": error_message,
            },
        )


_PROFILE_JST = ZoneInfo("Asia/Tokyo")
_PROFILE_SECOND_FACTOR_LABELS = {
    LoginAttempt.SecondFactor.TOTP: "認証アプリ",
    LoginAttempt.SecondFactor.RECOVERY_CODE: "リカバリーコード",
    LoginAttempt.SecondFactor.TRUSTED_DEVICE: "省略（信頼済み端末）",
    LoginAttempt.SecondFactor.NONE: "未設定",
}


class ProfileView(LoginRequiredMixin, View):
    """ログインユーザ自身のプロフィール画面（仕様書 §12.8 / ログインセキュリティ §10）。"""

    template_name = "accounts/profile.html"

    def get(self, request):
        back = BackNavigator(request)
        back.push_current("プロフィール", ["page"])

        recent_attempts = list(
            LoginAttempt.objects.filter(
                user=request.user,
                result=LoginAttempt.Result.SUCCESS,
            ).order_by("-created_at", "-id")[:5]
        )
        recent_logins = [
            {
                "created_at": timezone.localtime(attempt.created_at, _PROFILE_JST),
                "ip_address": attempt.ip_address,
                "browser_summary": summarize_user_agent(attempt.user_agent),
                "second_factor_label": _PROFILE_SECOND_FACTOR_LABELS.get(
                    attempt.second_factor, "-"
                ),
                "is_new_device_label": "はい" if attempt.is_new_device else "いいえ",
            }
            for attempt in recent_attempts
        ]

        can_view_profile_card_image = False
        if request.user.person is not None:
            primary_c = request.user.person.primary_contact
            if primary_c is not None and getattr(primary_c, "business_card", None) is not None:
                from cards.permissions import can_view_card_image

                can_view_profile_card_image = can_view_card_image(
                    request.user, primary_c.business_card
                )

        ctx = {
            "back": back,
            "two_factor_enrolled": has_confirmed_totp(request.user),
            "two_factor_required": is_two_factor_required(request.user),
            "recent_logins": recent_logins,
            "can_view_profile_card_image": can_view_profile_card_image,
        }
        if request.user.person is None:
            ctx.update(self_link_alert_context(request.user))
        return render(request, self.template_name, ctx)


class SignatureUpdateView(LoginRequiredMixin, View):
    """ログインユーザ自身の署名（CustomUser.signature）編集画面。"""

    template_name = "accounts/signature_update.html"

    def get(self, request):
        form = UserSignatureForm(instance=request.user)
        ctx = {
            "form": form,
            "back": BackNavigator(request),
        }
        return render(request, self.template_name, ctx)

    def post(self, request):
        form = UserSignatureForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "署名を保存しました")
            return redirect("accounts:profile")
        ctx = {
            "form": form,
            "back": BackNavigator(request),
        }
        return render(request, self.template_name, ctx)



class LinkUserPersonConfirmView(LoginRequiredMixin, View):
    """User-Person 紐付け確認画面。GET: 確認表示 / POST: 紐付けまたは解除を実行。

    [性質] GET=準関数（DB読み取りのみ）/ POST=副作用あり（DB書込）
    [権限] LoginRequiredMixin のみ（本フローは常に request.user 自身への操作）
    """

    template_name = "accounts/link_user_person_confirm.html"

    def get(self, request, person_id):
        person = get_object_or_404(Person, pk=person_id)
        # 本フローは常に本人フロー（operator == user == request.user）。
        # メール不一致なら確認画面で link ボタンを出さず、理由を表示する（GET 時点判定）。
        email_match = is_self_link_email_match(request.user, person)
        # 出口も入口（active 限定）と揃える：非active Person には link ボタンを出さない。
        person_active = person.status == Person.Status.ACTIVE
        return render(request, self.template_name, {
            "person": person,
            "email_match": email_match,
            "person_active": person_active,
            "back": BackNavigator(request),
        })

    def post(self, request, person_id):
        person = get_object_or_404(Person, pk=person_id)
        action = request.POST.get("action")
        try:
            if action == "link":
                link_user_to_person(operator=request.user, user=request.user, person=person)
                messages.success(request, "紐付けました")
            elif action == "unlink":
                unlink_user_from_person(operator=request.user, user=request.user)
                messages.success(request, "紐付けを解除しました")
        except ValidationError as e:
            messages.error(request, str(e))
            return redirect("accounts:link_user_person_confirm", person_id=person_id)
        return redirect("accounts:profile")


class StartLinkFlowView(LoginRequiredMixin, View):
    """「Person を探して紐付ける」フロー開始 View。

    [性質] 副作用なし（messages.info + redirect のみ）
    [権限] LoginRequiredMixin（本人フロー開始のみ）
    """

    def get(self, request):
        messages.info(
            request,
            "紐付け対象の Person を表示しています。リストから自分の Person を選んでください。",
        )
        # 着地URLは accounts.services の共通ヘルパーで組み立て（複数候補誘導と同一）。
        return redirect(self_link_person_list_url(request.user))


class LinkUserPersonView(LoginRequiredMixin, View):
    """User と Person を紐付ける View（仕様書 §12.7）。

    権限: 本人（request.user == target_user）または accounts.link_user_to_person Permission。
    POST のみ受け付ける。
    """

    def post(self, request, user_id, person_id):
        target_user = get_object_or_404(CustomUser, pk=user_id)
        person = get_object_or_404(Person, pk=person_id)

        if request.user != target_user and not request.user.has_perm(
            "accounts.link_user_to_person"
        ):
            raise PermissionDenied("紐付けの権限がありません")

        try:
            link_user_to_person(
                operator=request.user, user=target_user, person=person
            )
            messages.success(request, "紐付けました")
        except ValidationError as e:
            messages.error(request, str(e))

        return redirect("home")


class UnlinkUserPersonView(LoginRequiredMixin, View):
    """User と Person の紐付けを解除する View（仕様書 §12.7）。

    権限: 本人または accounts.link_user_to_person Permission。POST のみ。
    """

    def post(self, request, user_id):
        target_user = get_object_or_404(CustomUser, pk=user_id)

        if request.user != target_user and not request.user.has_perm(
            "accounts.link_user_to_person"
        ):
            raise PermissionDenied("紐付け解除の権限がありません")

        try:
            unlink_user_from_person(operator=request.user, user=target_user)
            messages.success(request, "紐付けを解除しました")
        except ValidationError as e:
            messages.error(request, str(e))

        return redirect("home")


USER_LIST_SORTABLE_KEYS = (
    "username",
    "name",
    "role",
    "department",
    "auth_source",
    "status",
    "security",
)


def _build_user_list_sort_headers(effective_sort: str) -> dict[str, dict[str, str]]:
    """ユーザ一覧の列見出し用ソート状態（次リンク・▲▼表示・aria-sort）を組み立てる。"""
    active_field = effective_sort.lstrip("-")
    active_dir = "desc" if effective_sort.startswith("-") else "asc"
    headers: dict[str, dict[str, str]] = {}
    for field_key in USER_LIST_SORTABLE_KEYS:
        if effective_sort and active_field == field_key:
            next_sort = field_key if active_dir == "desc" else f"-{field_key}"
            indicator = "▼" if active_dir == "desc" else "▲"
            aria_sort = "descending" if active_dir == "desc" else "ascending"
        else:
            next_sort = field_key
            indicator = ""
            aria_sort = "none"
        headers[field_key] = {
            "next_sort": next_sort,
            "indicator": indicator,
            "aria_sort": aria_sort,
        }
    return headers


class UserListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """ユーザ管理一覧 View（退職者・未設定絞り込み・キーワード検索・列並べ替え対応）。"""

    model = CustomUser
    template_name = "accounts/user_list.html"
    context_object_name = "users"
    permission_required = "accounts.retire_user"

    def _resolve_sort_key(self) -> str:
        raw = self.request.GET.get("sort", "").strip()
        base = raw.lstrip("-")
        if base in USER_LIST_SORTABLE_KEYS and raw in (base, f"-{base}"):
            return raw
        return ""

    def _base_filtered_queryset(self):
        now = timezone.now()
        user_full_name_expr = NullIf(
            Trim(
                Concat(
                    Coalesce("last_name", Value("")),
                    Value(" "),
                    Coalesce("first_name", Value("")),
                )
            ),
            Value(""),
        )
        pc_full_name_expr = Coalesce(
            NullIf(F("person__primary_contact__full_name"), Value("")),
            NullIf(
                Trim(
                    Concat(
                        Coalesce("person__primary_contact__last_name", Value("")),
                        Value(" "),
                        Coalesce("person__primary_contact__first_name", Value("")),
                    )
                ),
                Value(""),
            ),
            output_field=CharField(),
        )
        sort_name_expr = Case(
            When(
                person_id__isnull=False,
                then=Coalesce(
                    pc_full_name_expr,
                    user_full_name_expr,
                    output_field=CharField(),
                ),
            ),
            default=user_full_name_expr,
            output_field=CharField(),
        )

        qs = (
            CustomUser.objects.select_related(
                "person", "person__primary_contact", "role", "department"
            )
            .annotate(
                has_confirmed_totp=Exists(
                    TOTPDevice.objects.filter(user_id=OuterRef("pk"), confirmed=True)
                ),
                is_currently_locked=Exists(
                    AccountLock.objects.filter(
                        user_id=OuterRef("pk"),
                        locked_until__gt=now,
                    )
                ),
                sort_name=sort_name_expr,
            )
        )
        if self.request.GET.get("show_retired") != "1":
            qs = qs.filter(is_active=True)

        q = self.request.GET.get("q", "").strip()
        if q:
            qs = qs.filter(
                Q(username__icontains=q)
                | Q(first_name__icontains=q)
                | Q(last_name__icontains=q)
                | Q(email__icontains=q)
                | Q(person__primary_contact__full_name__icontains=q)
            ).distinct()
        return qs

    def get_queryset(self):
        qs = self._base_filtered_queryset()
        if self.request.GET.get("no_role") == "1":
            qs = qs.filter(role__isnull=True)
        if self.request.GET.get("no_dept") == "1":
            qs = qs.filter(department__isnull=True)

        sort_key = self._resolve_sort_key()
        self._effective_sort = sort_key
        if sort_key:
            sort_map = {
                "username": ("username",),
                "-username": ("-username",),
                "name": (F("sort_name").asc(nulls_last=True), "username"),
                "-name": (F("sort_name").desc(nulls_last=True), "-username"),
                "role": (F("role__name").asc(nulls_last=True), "username"),
                "-role": (F("role__name").desc(nulls_last=True), "-username"),
                "department": (F("department__name").asc(nulls_last=True), "username"),
                "-department": (F("department__name").desc(nulls_last=True), "-username"),
                "auth_source": ("auth_source", "username"),
                "-auth_source": ("-auth_source", "-username"),
                "status": ("is_active", "username"),
                "-status": ("-is_active", "username"),
                "security": ("has_confirmed_totp", "is_currently_locked", "username"),
                "-security": ("-has_confirmed_totp", "-is_currently_locked", "-username"),
            }
            qs = qs.order_by(*sort_map[sort_key])
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        effective_sort = getattr(self, "_effective_sort", self._resolve_sort_key())

        context["q"] = self.request.GET.get("q", "")
        context["no_role"] = self.request.GET.get("no_role") == "1"
        context["no_dept"] = self.request.GET.get("no_dept") == "1"
        context["sort"] = effective_sort
        context["sort_headers"] = _build_user_list_sort_headers(effective_sort)
        context["active_app"] = "user_mgmt"
        context["active_menu"] = "accounts:user_list"
        admin_count = count_active_admins()
        context["admin_count"] = admin_count
        context["admin_count_warning"] = admin_count <= 1
        # BackNavigator：ユーザ管理一覧を起点画面として push_current で積む。子画面（ユーザ詳細）の
        # 「戻る」がここへ戻る。keys は一覧の状態を成すクエリ（検索・絞り込み・並べ替え）。
        back = BackNavigator(self.request)
        back.push_current("ユーザ管理", ["q", "show_retired", "no_role", "no_dept", "sort"])
        context["back"] = back
        for u in context["users"]:
            u.can_change_dept = can_change_user_department(self.request.user, u)
        return context


class UserDetailView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    """ユーザ詳細 View。"""

    model = CustomUser
    template_name = "accounts/user_detail.html"
    pk_url_kwarg = "user_id"
    permission_required = "accounts.retire_user"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        target_user = self.object
        now = timezone.now()
        lock_obj = AccountLock.objects.filter(
            user=target_user, locked_until__gt=now
        ).first()

        context["two_factor_enrolled"] = has_confirmed_totp(target_user)
        context["account_locked"] = lock_obj is not None
        context["locked_until"] = (
            timezone.localtime(lock_obj.locked_until, _PROFILE_JST)
            if lock_obj is not None
            else None
        )
        context["can_reset_two_factor"] = self.request.user.has_perm(
            "accounts.reset_two_factor"
        )
        context["is_self_detail"] = target_user.pk == self.request.user.pk
        context["can_change_dept"] = can_change_user_department(
            self.request.user, target_user
        )
        context["is_ldap_user"] = target_user.auth_source == AuthSource.LDAP

        context["active_app"] = "user_mgmt"
        context["active_menu"] = "accounts:user_list"
        back = BackNavigator(self.request)
        back.push_current("ユーザ詳細", ["page"])
        context["back"] = back
        return context


class RetireUserView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """退職処理の専用 View（管理者業務 UI、仕様書 §12.6 B）。

    GET: 後継者選択フォーム表示
    POST: retire_user() 実行 → ユーザ管理一覧にリダイレクト
    """

    permission_required = "accounts.retire_user"
    template_name = "accounts/retire_user.html"

    def get(self, request, user_id):
        from permissions.migration_audit import eligible_active_user_q

        target_user = get_object_or_404(CustomUser, pk=user_id)
        successor_choices = CustomUser.objects.filter(eligible_active_user_q()).exclude(
            pk=user_id
        )
        return render(request, self.template_name, {
            "target_user": target_user,
            "successor_choices": successor_choices,
            "back": BackNavigator(request),
            "active_app": "user_mgmt",
            "active_menu": "accounts:user_list",
        })

    def post(self, request, user_id):
        target_user = get_object_or_404(CustomUser, pk=user_id)
        back = BackNavigator(request)
        successor_id = request.POST.get("successor")
        successor = get_object_or_404(CustomUser, pk=successor_id)
        try:
            retire_user(user=target_user, successor=successor, operator=request.user)
            messages.success(request, f"{target_user.username} の退職処理を完了しました")
        except Exception as e:
            messages.error(request, f"退職処理に失敗しました: {e}")
        if back.back_exist:
            return redirect(back.back_url)
        return redirect("accounts:user_list")


class AssignRoleView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """ロール割り当ての専用 View（管理者業務 UI、宿題F・ロール割り当て UI）。

    GET: 対象ユーザと is_active な Role 選択肢を出す確認画面を表示
    POST: 選択された role を services.assign_role_to_user で適用 → user_detail へリダイレクト

    自爆防止：対象 == ログインユーザ本人のロール変更は GET/POST とも禁止する
    （admin が自分を誤って降格すると admin 不在で詰むため）。
    """

    permission_required = "accounts.assign_role_to_user"
    template_name = "accounts/assign_role.html"

    def _is_self(self, request, target_user):
        """[性質] 純関数（pk 比較のみ）／対象が操作者本人か判定する。"""
        return target_user.pk == request.user.pk

    def _safe_next(self, request, candidate):
        """[性質] 純関数（同一ホスト内の安全な戻り先 URL を返す）。

        オープンリダイレクト防止のため url_has_allowed_host_and_scheme で検証し、
        不正なら None を返す。
        """
        if candidate and url_has_allowed_host_and_scheme(
            candidate, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return candidate
        return None

    def _is_admin_target(self, target_user):
        """[性質] 準関数（target_user.role 参照のみ）／対象の現ロールが admin か判定する。"""
        return target_user.role is not None and target_user.role.code == ADMIN_ROLE_CODE

    def _redirect_back(self, request, back, user_id, next_url=None):
        if next_url:
            return redirect(next_url)
        if back.back_exist:
            return redirect(back.back_url)
        return redirect("accounts:user_detail", user_id=user_id)

    def get(self, request, user_id):
        target_user = get_object_or_404(CustomUser, pk=user_id)
        back = BackNavigator(request)
        if self._is_self(request, target_user):
            messages.error(request, "自分自身のロールは変更できません")
            return self._redirect_back(request, back, user_id)
        if self._is_admin_target(target_user):
            messages.error(
                request, "管理者ロールのユーザのロールは本体画面から変更できません"
            )
            return self._redirect_back(request, back, user_id)
        # 変更先に admin は選ばせない（昇格は Django 管理サイトで）。
        roles = (
            Role.objects.filter(is_active=True)
            .exclude(code=ADMIN_ROLE_CODE)
            .order_by("sort_order")
        )
        return render(request, self.template_name, {
            "target_user": target_user,
            "roles": roles,
            "next": self._safe_next(request, request.GET.get("next")) or "",
            "back": back,
            "active_app": "user_mgmt",
            "active_menu": "accounts:user_list",
        })

    def post(self, request, user_id):
        target_user = get_object_or_404(CustomUser, pk=user_id)
        back = BackNavigator(request)
        next_url = self._safe_next(request, request.POST.get("next"))
        if self._is_self(request, target_user):
            messages.error(request, "自分自身のロールは変更できません")
            return self._redirect_back(request, back, user_id, next_url)

        role_id = request.POST.get("role")
        role = get_object_or_404(Role, pk=role_id, is_active=True)
        try:
            changed = assign_role_to_user(
                operator=request.user, user=target_user, role=role
            )
        except ValidationError as e:
            # admin 両方向ガード（最終砦）に弾かれた場合など。
            messages.error(request, e.message if hasattr(e, "message") else str(e))
            return self._redirect_back(request, back, user_id, next_url)
        if changed:
            messages.success(
                request, f"{target_user.username} のロールを「{role}」に変更しました"
            )
        else:
            messages.info(request, "ロールに変更はありません")
        return self._redirect_back(request, back, user_id, next_url)


class ChangeUserDepartmentView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """ユーザーの所属部署変更画面（ユーザー管理者とスーパーユーザーのみ）。"""

    permission_required = "accounts.retire_user"
    template_name = "accounts/user_change_department.html"

    def _safe_next(self, request, candidate):
        if candidate and url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return candidate
        return None

    def _authorize_target(self, request, user_id):
        target_user = get_object_or_404(
            CustomUser.objects.select_related("department", "role"), pk=user_id
        )
        if target_user.pk == request.user.pk and not request.user.is_superuser:
            raise PermissionDenied("自分自身の部署はスーパーユーザーのみ変更できます。")
        if not target_user.is_active:
            raise PermissionDenied("退職済みユーザーの部署は変更できません。")
        if target_user.auth_source == AuthSource.LDAP:
            raise PermissionDenied("LDAPのユーザーの部署は変更できません。")
        return target_user

    def _render_form(self, request, target_user, form, next_url, back):
        return render(
            request,
            self.template_name,
            {
                "target_user": target_user,
                "form": form,
                "next": next_url,
                "back": back,
                "active_app": "user_mgmt",
                "active_menu": "accounts:user_list",
            },
        )

    def get(self, request, user_id):
        target_user = self._authorize_target(request, user_id)
        initial_dept = (
            target_user.department_id
            if target_user.department and target_user.department.is_active
            else None
        )
        form = UserDepartmentChangeForm(initial={"department": initial_dept})
        next_url = self._safe_next(request, request.GET.get("next")) or ""
        return self._render_form(
            request, target_user, form, next_url, BackNavigator(request)
        )

    def post(self, request, user_id):
        target_user = self._authorize_target(request, user_id)
        form = UserDepartmentChangeForm(request.POST)
        next_url = self._safe_next(request, request.POST.get("next")) or ""
        back = BackNavigator(request)
        if form.is_valid():
            dept = form.cleaned_data["department"]
            try:
                changed = change_user_department(
                    operator=request.user,
                    user=target_user,
                    department=dept,
                    enforce_permissions=True,
                )
            except PermissionDenied:
                raise
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
            else:
                if changed:
                    label = dept.name if dept is not None else "未設定"
                    messages.success(
                        request,
                        f"{target_user.username} の部署を「{label}」に変更しました",
                    )
                else:
                    messages.info(request, "部署に変更はありません")
                if next_url:
                    return redirect(next_url)
                if back.back_exist:
                    return redirect(back.back_url)
                return redirect("accounts:user_detail", user_id=user_id)
        return self._render_form(request, target_user, form, next_url, back)


# ---------------------------------------------------------------------------
# 業務ロール（Role）CRUD（アクセス管理UI (B)）
# ---------------------------------------------------------------------------


class RoleListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """業務ロール一覧 View。admin ロールは read-only（編集/削除導線を出さない）。"""

    model = Role
    template_name = "accounts/role_list.html"
    context_object_name = "roles"
    permission_required = "accounts.manage_role"

    def get_queryset(self):
        # num_holders は退職者も含む（user.role 全件）。
        return (
            Role.objects.annotate(num_holders=Count("users"))
            .order_by("sort_order", "name")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["admin_role_code"] = ADMIN_ROLE_CODE
        context["active_app"] = "user_mgmt"
        context["active_menu"] = "accounts:role_list"
        return context


class RoleCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """業務ロール新規作成 View。code は name から自動採番（Service 経由）。"""

    permission_required = "accounts.manage_role"
    template_name = "accounts/role_form.html"

    def get(self, request):
        return render(request, self.template_name, {
            "form": RoleCreateForm(),
            "mode": "create",
            "active_app": "user_mgmt",
            "active_menu": "accounts:role_list",
        })

    def post(self, request):
        form = RoleCreateForm(request.POST)
        if form.is_valid():
            try:
                role = create_role(
                    operator=request.user,
                    name=form.cleaned_data["name"],
                    sort_order=form.cleaned_data.get("sort_order") or 0,
                    memo=form.cleaned_data.get("memo") or "",
                )
            except ValidationError as e:
                messages.error(request, e.message if hasattr(e, "message") else str(e))
                return render(request, self.template_name, {
                    "form": form, "mode": "create",
                    "active_app": "user_mgmt", "active_menu": "accounts:role_list",
                })
            messages.success(request, f"ロール「{role.name}」を作成しました")
            return redirect("accounts:role_list")
        return render(request, self.template_name, {"form": form, "mode": "create"})


class RoleUpdateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """業務ロール編集 View（表示名 ＋ default_groups を集約）。admin ロールは編集不可。"""

    permission_required = "accounts.manage_role"
    template_name = "accounts/role_form.html"

    def _reject_admin(self, request, role):
        """[性質] 準関数／admin ロールなら一覧へ戻すリダイレクトを返す（編集不可）。"""
        if role.code == ADMIN_ROLE_CODE:
            messages.error(request, "管理者ロールは編集できません")
            return redirect("accounts:role_list")
        return None

    def get(self, request, pk):
        role = get_object_or_404(Role, pk=pk)
        rejected = self._reject_admin(request, role)
        if rejected:
            return rejected
        return render(request, self.template_name, {
            "form": RoleUpdateForm(instance=role),
            "mode": "edit",
            "role": role,
            "holder_count": role_holder_count(role),
            "active_app": "user_mgmt",
            "active_menu": "accounts:role_list",
        })

    def post(self, request, pk):
        role = get_object_or_404(Role, pk=pk)
        rejected = self._reject_admin(request, role)
        if rejected:
            return rejected
        form = RoleUpdateForm(request.POST, instance=role)
        if form.is_valid():
            try:
                result = update_role(
                    operator=request.user,
                    role=role,
                    name=form.cleaned_data["name"],
                    default_groups=list(form.cleaned_data["default_groups"]),
                    sort_order=form.cleaned_data.get("sort_order"),
                    memo=form.cleaned_data.get("memo"),
                )
            except ValidationError as e:
                messages.error(request, e.message if hasattr(e, "message") else str(e))
                return render(request, self.template_name, {
                    "form": form, "mode": "edit", "role": role,
                    "holder_count": role_holder_count(role),
                    "active_app": "user_mgmt", "active_menu": "accounts:role_list",
                })
            if result["groups_changed"]:
                messages.success(
                    request,
                    f"ロール「{role.name}」を更新しました。"
                    f"default_groups の変更を {result['affected_count']} 人（退職者含む）に反映しました。"
                )
            else:
                messages.success(request, f"ロール「{role.name}」を更新しました")
            return redirect("accounts:role_list")
        return render(request, self.template_name, {
            "form": form, "mode": "edit", "role": role,
            "holder_count": role_holder_count(role),
            "active_app": "user_mgmt", "active_menu": "accounts:role_list",
        })


class RoleDeleteView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """業務ロール削除 View。保持者（退職者含む）がいれば削除不可。admin ロールも不可。"""

    permission_required = "accounts.manage_role"
    template_name = "accounts/role_confirm_delete.html"

    def _reject_admin(self, request, role):
        if role.code == ADMIN_ROLE_CODE:
            messages.error(request, "管理者ロールは削除できません")
            return redirect("accounts:role_list")
        return None

    def get(self, request, pk):
        role = get_object_or_404(Role, pk=pk)
        rejected = self._reject_admin(request, role)
        if rejected:
            return rejected
        holders = role.users.all().order_by("-is_active", "username")
        return render(request, self.template_name, {
            "role": role,
            "holders": holders,
            "holder_count": holders.count(),
            "active_app": "user_mgmt",
            "active_menu": "accounts:role_list",
        })

    def post(self, request, pk):
        role = get_object_or_404(Role, pk=pk)
        rejected = self._reject_admin(request, role)
        if rejected:
            return rejected
        try:
            delete_role(operator=request.user, role=role)
        except ValidationError as e:
            messages.error(request, e.message if hasattr(e, "message") else str(e))
            return redirect("accounts:role_delete", pk=pk)
        messages.success(request, "ロールを削除しました")
        return redirect("accounts:role_list")


# ---------------------------------------------------------------------------
# 権限グループ（auth.Group）閲覧専用ビュー（アクセス管理UI (C-2)）
# ---------------------------------------------------------------------------

# 閲覧時に隠す Django フレームワーク app（CRUD permission のノイズを落とす）。
FRAMEWORK_APP_LABELS = {"admin", "auth", "contenttypes", "sessions"}


def _is_admin_group(group):
    """[性質] 純関数（グループ名判定のみ）／命名規約上 admin 系グループか判定する。

    admin 系は `*_admin`（campaign_admin / user_admin 等）で、末尾一致で全件判定できる。
    """
    return group.name.endswith("_admin")


def _permission_section_label(content_type):
    """[性質] 純関数／permission のグルーピング見出し（app / モデル）を返す。"""
    return f"{content_type.app_label} / {content_type.model}"


def group_permissions_by_section(permissions):
    """[性質] 純関数（与えられた Permission 群を app/モデル単位でグルーピングする・DB操作なし）。

    フレームワーク app（FRAMEWORK_APP_LABELS）由来は除外する。グループ詳細(C-2)と
    パーミッション一覧(D)で除外リスト・グルーピングを二重定義しないための共通処理。
    [入力] permissions: content_type を解決済み（select_related 推奨）の Permission iterable
    [出力] (sections: dict[str -> list[Permission]], hidden_count: int)
    """
    sections = {}
    hidden_count = 0
    for p in permissions:
        if p.content_type.app_label in FRAMEWORK_APP_LABELS:
            hidden_count += 1
            continue
        sections.setdefault(_permission_section_label(p.content_type), []).append(p)
    return sections, hidden_count


class GroupListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """権限グループ一覧（閲覧専用）。グループ名・保持 permission 数・紐づく Role・admin 系表示。"""

    model = Group
    template_name = "accounts/group_list.html"
    context_object_name = "groups"
    permission_required = "accounts.manage_role"

    def get_queryset(self):
        return (
            Group.objects.annotate(num_perms=Count("permissions"))
            .order_by("name")
            .prefetch_related("default_for_roles")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["groups_info"] = [
            {
                "group": g,
                "num_perms": g.num_perms,
                "roles": list(g.default_for_roles.all()),
                "is_admin": _is_admin_group(g),
            }
            for g in context["groups"]
        ]
        context["active_app"] = "user_mgmt"
        context["active_menu"] = "accounts:group_list"
        return context


class GroupDetailView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    """権限グループ詳細（閲覧専用）。保持 permission を app/モデル単位でグルーピング表示。

    フレームワーク app（admin/auth/contenttypes/sessions）由来の CRUD permission は
    閲覧の見やすさ優先で除外する（除外件数は画面に明示）。表示は素のまま（codename と
    既存 name を併記・日本語化変換はしない）。
    """

    model = Group
    template_name = "accounts/group_detail.html"
    context_object_name = "group"
    permission_required = "accounts.manage_role"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        perms = (
            self.object.permissions.select_related("content_type")
            .order_by("content_type__app_label", "content_type__model", "codename")
        )
        sections, hidden_count = group_permissions_by_section(perms)
        context["perm_sections"] = sections
        context["shown_count"] = sum(len(v) for v in sections.values())
        context["hidden_count"] = hidden_count
        context["is_admin_group"] = _is_admin_group(self.object)
        context["roles"] = list(self.object.default_for_roles.all())
        context["active_app"] = "user_mgmt"
        context["active_menu"] = "accounts:group_list"
        return context


class PermissionListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """パーミッション一覧（閲覧専用）。permission→それを含むグループの逆引きを見せる。

    (C-2) グループ詳細（グループ→permission の順引き）と対になる逆引きビュー。表示範囲は
    (C-2) と同一（ドメイン app に絞り・フレームワーク app 除外・app/モデル単位グルーピング）で、
    group_permissions_by_section に共通化している。codename / name は素のまま（日本語化なし）。
    """

    model = Permission
    template_name = "accounts/permission_list.html"
    context_object_name = "permissions"
    permission_required = "accounts.manage_role"

    def get_queryset(self):
        # 全 permission を app/モデル順→codename順で取得（フレームワーク app も含める＝除外しない。
        # アプリ▼の初期OFFで隠す方式へ移行）。テキスト/モデル/アプリ絞り込みはクライアント側 JS
        # 即時フィルタで行うためサーバサイド検索（q）は持たない。
        return (
            Permission.objects.select_related("content_type")
            .prefetch_related("group_set")
            .order_by("content_type__app_label", "content_type__model", "codename")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # 各行に app/モデル見出しを持たせるため (content_type ラベル, permission) を1リストで渡す
        # （グループ別表をやめ1表に統合）。並びは queryset の app/モデル順→codename順を踏襲。
        rows = [
            {"section": _permission_section_label(p.content_type), "perm": p}
            for p in context["permissions"]
        ]
        context["perm_rows"] = rows
        # ▼ドロップダウンのチェックボックス列挙用（出現順を保った distinct リスト）。
        context["content_types"] = list(dict.fromkeys(r["section"] for r in rows))
        context["app_labels"] = list(dict.fromkeys(r["perm"].content_type.app_label for r in rows))
        # フレームワーク app はアプリ▼で初期OFF（業務appのみ初期表示）にするためテンプレへ渡す。
        context["framework_apps"] = FRAMEWORK_APP_LABELS
        # アプリ▼の初期選択件数（業務app数）。JS でも更新するが初期描画を正確にするため。
        context["app_initial_count"] = sum(
            1 for a in context["app_labels"] if a not in FRAMEWORK_APP_LABELS
        )
        context["active_app"] = "user_mgmt"
        context["active_menu"] = "accounts:permission_list"
        return context


class AdminLoginRedirectView(View):
    """Django 管理画面のログイン（/admin/login/）を共通ログイン画面へ誘導する（§13 / §14-8）。"""

    http_method_names = ["get", "head"]

    def get(self, request):
        candidate = (request.GET.get("next") or "").strip()
        if candidate and url_has_allowed_host_and_scheme(
            candidate,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            target_next = candidate
        else:
            target_next = reverse("admin:index")

        login_url = reverse("accounts:login")
        return redirect(f"{login_url}?{urlencode({'next': target_next})}")


class PendingApprovalView(LoginRequiredMixin, View):
    """ロール未付与（承認待ち）ユーザー向けの案内画面（設計書 v1.28 第3章）。"""

    template_name = "accounts/pending_approval.html"

    def get(self, request):
        user = request.user
        if getattr(user, "is_superuser", False) or getattr(user, "role_id", None) is not None:
            return redirect("home")
        return render(request, self.template_name)
