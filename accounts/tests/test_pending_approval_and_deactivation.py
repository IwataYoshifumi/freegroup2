"""承認待ち画面・ミドルウェアおよびユーザー無効化時のセッション切断の単体テスト（設計書 v1.28 第3章・第4.14節・第6.2節・第14章）。"""

from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Group
from django.contrib.sessions.models import Session
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.constants import ADMIN_ROLE_CODE, AuthSource
from accounts.ldap_sync import sync_ldap_user
from accounts.models import CustomUser, Role, SecuritySetting
from accounts.services import retire_user


class PendingApprovalMiddlewareTests(TestCase):
    """PendingApprovalMiddleware と PendingApprovalView のテスト。"""

    def setUp(self):
        self.pending_url = reverse("accounts:pending_approval")
        self.setup_url = reverse("accounts:two_factor_setup")
        self.recovery_url = reverse("accounts:two_factor_recovery_codes")
        self.home_url = reverse("home")

        self.setting = SecuritySetting.objects.get(id=1)
        self.setting.two_factor_enforcement = SecuritySetting.TwoFactorEnforcement.OPTIONAL
        self.setting.save()

        self.sales_role, _ = Role.objects.get_or_create(
            code="sales",
            defaults={"name": "営業"},
        )
        self.admin_role, _ = Role.objects.get_or_create(
            code=ADMIN_ROLE_CODE,
            defaults={"name": "管理者"},
        )
        self.pending_user = CustomUser.objects.create_user(
            username="pending_u",
            password="pw",
            email="pending@example.com",
            role=None,
        )
        self.role_user = CustomUser.objects.create_user(
            username="sales_u",
            password="pw",
            email="sales@example.com",
            role=self.sales_role,
        )
        self.super_user = CustomUser.objects.create_superuser(
            username="super_no_role",
            password="pw",
            email="super@example.com",
        )

    def test_middleware_order_places_pending_approval_after_two_factor(self):
        mw = list(settings.MIDDLEWARE)
        msg_idx = mw.index("django.contrib.messages.middleware.MessageMiddleware")
        tf_idx = mw.index("accounts.middleware.TwoFactorEnforcementMiddleware")
        pa_idx = mw.index("accounts.middleware.PendingApprovalMiddleware")
        self.assertEqual(tf_idx, msg_idx + 1)
        self.assertEqual(pa_idx, tf_idx + 1)

    def test_roleless_user_is_restricted_to_pending_approval_screen(self):
        self.client.force_login(self.pending_user)

        for target_url in (
            self.home_url,
            reverse("accounts:profile"),
            reverse("companies:company_list"),
            reverse("mailings:unsubscribe_list"),
        ):
            with self.subTest(url=target_url):
                res_get = self.client.get(target_url)
                self.assertRedirects(
                    res_get, self.pending_url, fetch_redirect_response=False
                )
                res_ajax = self.client.get(
                    target_url, HTTP_X_REQUESTED_WITH="XMLHttpRequest"
                )
                self.assertRedirects(
                    res_ajax, self.pending_url, fetch_redirect_response=False
                )

        # Group のみ付与して Role が無い場合も承認待ち扱いになる
        grp, _ = Group.objects.get_or_create(name="sales_group_only")
        self.pending_user.groups.add(grp)
        self.assertRedirects(
            self.client.get(self.home_url),
            self.pending_url,
            fetch_redirect_response=False,
        )

        # 承認待ち画面自体は 200 で文言・ログアウトがあり、他画面メニューが出ない
        res_pending = self.client.get(self.pending_url)
        self.assertEqual(res_pending.status_code, 200)
        self.assertContains(res_pending, "承認待ち")
        self.assertContains(res_pending, "管理者に連絡してください")
        self.assertContains(res_pending, reverse("accounts:logout"))
        html = res_pending.content.decode("utf-8")
        self.assertNotIn("app-topbar__user-btn", html)
        self.assertNotIn("app-app-switcher", html)
        self.assertNotIn("app-sidebar", html)
        self.assertNotIn(reverse("accounts:profile"), html)

    def test_role_user_and_superuser_are_not_blocked_and_redirect_from_pending_screen(self):
        for user in (self.role_user, self.super_user):
            self.client.force_login(user)
            res_home = self.client.get(self.home_url)
            self.assertEqual(res_home.status_code, 200)

            res_pending = self.client.get(self.pending_url)
            self.assertRedirects(
                res_pending, self.home_url, fetch_redirect_response=False
            )

        # 未ログインはログイン画面へ誘導
        self.client.logout()
        res_anon = self.client.get(self.pending_url)
        self.assertEqual(res_anon.status_code, 302)
        self.assertIn(reverse("accounts:login"), res_anon.url)

    def test_exempt_and_public_urls_pass_for_roleless_user(self):
        self.client.force_login(self.pending_user)

        exempt_get_urls = (
            self.pending_url,
            self.setup_url,
            self.recovery_url,
            reverse("accounts:password_change"),
            reverse("accounts:password_change_done"),
            reverse("accounts:password_reset"),
            reverse("accounts:password_reset_done"),
            reverse(
                "accounts:password_reset_confirm",
                kwargs={"uidb64": "dummy", "token": "set-password"},
            ),
            reverse("accounts:password_reset_complete"),
            f"{settings.STATIC_URL}css/app.css",
            reverse("quotations:public_quotation_detail", kwargs={"token": "dummy-token"}),
            reverse("quotations:public_quotation_pdf", kwargs={"token": "dummy-token"}),
            reverse("quotations:public_quotation_logo", kwargs={"token": "dummy-token"}),
            reverse("mailings:unsubscribe_page_tokenless"),
            reverse("mailings:unsubscribe_page", kwargs={"token": "dummy-token"}),
            reverse("mailings:unsubscribe_done", kwargs={"token": "dummy-token"}),
            reverse("mailings:tracking_redirect", kwargs={"token": "dummy-token"}),
        )
        for url in exempt_get_urls:
            with self.subTest(url=url):
                res = self.client.get(url)
                self.assertNotEqual(
                    getattr(res, "url", ""),
                    self.pending_url,
                    f"{url} should not redirect to pending_approval",
                )

        # POST 専用エンドポイント（バウンス Webhook / 配信停止確定 / ログアウト）
        res_webhook = self.client.post(reverse("mailings:bounce_webhook"), {})
        self.assertNotEqual(getattr(res_webhook, "url", ""), self.pending_url)

        res_unsub_post = self.client.post(
            reverse("mailings:unsubscribe_confirm", kwargs={"token": "dummy-token"}), {}
        )
        self.assertNotEqual(getattr(res_unsub_post, "url", ""), self.pending_url)

        res_admin_logout = self.client.post(reverse("admin:logout"))
        self.assertNotEqual(getattr(res_admin_logout, "url", ""), self.pending_url)

        self.client.force_login(self.pending_user)
        res_logout = self.client.post(reverse("accounts:logout"))
        self.assertEqual(res_logout.status_code, 302)
        self.assertNotEqual(res_logout.url, self.pending_url)

    def test_two_factor_registration_runs_before_pending_approval(self):
        self.setting.two_factor_enforcement = SecuritySetting.TwoFactorEnforcement.ALL
        self.setting.save()

        self.client.force_login(self.pending_user)

        # 二段階認証未登録の承認待ちユーザーは、まず二段階認証登録画面へ誘導される
        self.assertRedirects(
            self.client.get(self.home_url),
            self.setup_url,
            fetch_redirect_response=False,
        )
        self.assertRedirects(
            self.client.get(self.pending_url),
            self.setup_url,
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.get(self.setup_url).status_code, 200)

        # 二段階認証を登録完了すると、次は承認待ち画面へ誘導される
        TOTPDevice.objects.create(
            user=self.pending_user, name="confirmed", confirmed=True
        )
        self.assertRedirects(
            self.client.get(self.home_url),
            self.pending_url,
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.get(self.pending_url).status_code, 200)


class UserDeactivationSessionRevokeTests(TestCase):
    """CustomUser の is_active True -> False 確定時セッション削除のテスト。"""

    def setUp(self):
        self.role, _ = Role.objects.get_or_create(
            code="sales",
            defaults={"name": "営業"},
        )
        self.target = CustomUser.objects.create_user(
            username="deact_target",
            password="pw",
            email="target@example.com",
            role=self.role,
            is_active=True,
        )
        self.other = CustomUser.objects.create_user(
            username="deact_other",
            password="pw",
            email="other@example.com",
            role=self.role,
            is_active=True,
        )

    def _login_new_session(self, user: CustomUser) -> str:
        cli = self.client_class()
        cli.force_login(user)
        return cli.session.session_key

    def _session_exists(self, session_key: str) -> bool:
        return Session.objects.filter(session_key=session_key).exists()

    def test_save_deactivation_revokes_only_target_sessions_after_commit(self):
        target_s1 = self._login_new_session(self.target)
        target_s2 = self._login_new_session(self.target)
        other_s1 = self._login_new_session(self.other)

        with self.captureOnCommitCallbacks(execute=True):
            self.target.is_active = False
            self.target.save(update_fields=["is_active"])

        self.assertFalse(self._session_exists(target_s1))
        self.assertFalse(self._session_exists(target_s2))
        self.assertTrue(self._session_exists(other_s1))

    def test_retire_user_and_admin_change_and_ldap_sync_revoke_sessions(self):
        # 1. retire_user 経路
        s_retire = self._login_new_session(self.target)
        s_succ = self._login_new_session(self.other)
        with self.captureOnCommitCallbacks(execute=True):
            retire_user(self.target, self.other)
        self.assertFalse(self._session_exists(s_retire))
        self.assertTrue(self._session_exists(s_succ))

        # 2. 管理画面からの無効化経路
        admin_user = CustomUser.objects.create_superuser(
            username="adm_su", password="pw", email="adm@example.com"
        )
        u_admin_target = CustomUser.objects.create_user(
            username="adm_target",
            password="pw",
            email="adm_t@example.com",
            role=self.role,
            is_active=True,
        )
        s_admin_t = self._login_new_session(u_admin_target)
        self.client.force_login(admin_user)
        change_url = reverse("admin:accounts_customuser_change", args=[u_admin_target.pk])
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                change_url,
                {
                    "username": u_admin_target.username,
                    "first_name": "",
                    "last_name": "",
                    "email": u_admin_target.email,
                    "date_joined_0": "2026-12-29",
                    "date_joined_1": "00:00:00",
                    "role": str(self.role.pk),
                    "auth_source": AuthSource.LOCAL,
                    # is_active チェックを外して無効化
                },
            )
        self.assertEqual(res.status_code, 302)
        u_admin_target.refresh_from_db()
        self.assertFalse(u_admin_target.is_active)
        self.assertFalse(self._session_exists(s_admin_t))

        # 3. LDAP ログイン時無効化（sync_ldap_user）経路
        u_ldap = CustomUser.objects.create_user(
            username="ldap_target",
            password="pw",
            email="ldap@example.com",
            role=self.role,
            auth_source=AuthSource.LDAP,
            is_active=True,
        )
        s_ldap = self._login_new_session(u_ldap)
        fake_ldap_user = SimpleNamespace(
            dn="uid=ldap_target,ou=Users,dc=example,dc=com",
            attrs={
                "mail": ["ldap@example.com"],
                "givenName": ["Taro"],
                "sn": ["Yamada"],
                "userAccountControl": ["514"],
            },
        )
        with self.captureOnCommitCallbacks(execute=True):
            sync_ldap_user(u_ldap, fake_ldap_user)
        u_ldap.refresh_from_db()
        self.assertFalse(u_ldap.is_active)
        self.assertFalse(self._session_exists(s_ldap))

    def test_non_deactivation_saves_and_rollback_preserve_sessions(self):
        s_target = self._login_new_session(self.target)

        # last_login 更新・通常項目更新では消えない
        with self.captureOnCommitCallbacks(execute=True):
            self.target.last_login = timezone.now()
            self.target.save(update_fields=["last_login"])
            self.target.first_name = "Updated"
            self.target.save()
        self.assertTrue(self._session_exists(s_target))

        # ロールバックされた場合は消えない
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    self.target.is_active = False
                    self.target.save(update_fields=["is_active"])
                    raise RuntimeError("abort transaction")
            except RuntimeError:
                pass
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_active)
        self.assertTrue(self._session_exists(s_target))

        # 一度無効化してセッションを消した後の再保存・復職（False -> True）では revoke_user_sessions は呼ばれない
        with self.captureOnCommitCallbacks(execute=True):
            self.target.is_active = False
            self.target.save(update_fields=["is_active"])
        self.assertFalse(self._session_exists(s_target))

        with patch("accounts.user_signals.revoke_user_sessions") as mock_revoke:
            with self.captureOnCommitCallbacks(execute=True):
                self.target.first_name = "StillInactive"
                self.target.save()
                self.target.is_active = True
                self.target.save(update_fields=["is_active"])
        mock_revoke.assert_not_called()
