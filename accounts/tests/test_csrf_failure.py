"""CSRF 失敗時の案内処理（CSRF_FAILURE_VIEW）およびリセット画面の Referrer-Policy のテスト。"""

from datetime import datetime, timedelta
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from accounts.models import Role
from accounts.views_csrf import CSRF_FAILURE_MESSAGE

User = get_user_model()


class PasswordResetReferrerPolicyTest(TestCase):
    """(a) パスワードリセット設定画面の Referrer-Policy が same-origin であること。"""

    def setUp(self):
        self.user = User.objects.create_user(
            username="csrf_rp_user",
            email="csrf_rp_user@example.com",
            password="Old#Password123",
        )
        self.uid = urlsafe_base64_encode(force_bytes(self.user.pk))

    def test_reset_confirm_referrer_policy_is_same_origin_and_keeps_no_store(self):
        token = default_token_generator.make_token(self.user)
        init_url = reverse(
            "accounts:password_reset_confirm",
            kwargs={"uidb64": self.uid, "token": token},
        )

        # 初回リダイレクト応答
        r_init = self.client.get(init_url)
        self.assertEqual(r_init.status_code, 302)
        self.assertEqual(r_init.headers.get("Referrer-Policy"), "same-origin")
        self.assertNotEqual(r_init.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", r_init.headers.get("Cache-Control", ""))

        # 設定フォーム GET 応答
        r_form = self.client.get(r_init.url)
        self.assertEqual(r_form.status_code, 200)
        self.assertEqual(r_form.headers.get("Referrer-Policy"), "same-origin")
        self.assertNotEqual(r_form.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", r_form.headers.get("Cache-Control", ""))

        # 入力エラー POST 応答
        r_err = self.client.post(
            r_init.url,
            {"new_password1": "New#Password123", "new_password2": "Different#123"},
        )
        self.assertEqual(r_err.status_code, 200)
        self.assertEqual(r_err.headers.get("Referrer-Policy"), "same-origin")
        self.assertNotEqual(r_err.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", r_err.headers.get("Cache-Control", ""))

    def test_expired_link_also_returns_same_origin(self):
        issued_at = datetime(2026, 11, 22, 12, 0, 0)
        with patch.object(default_token_generator, "_now", return_value=issued_at):
            token = default_token_generator.make_token(self.user)
        url = reverse(
            "accounts:password_reset_confirm",
            kwargs={"uidb64": self.uid, "token": token},
        )
        with patch.object(
            default_token_generator,
            "_now",
            return_value=issued_at + timedelta(seconds=3601),
        ):
            r_exp = self.client.get(url)
        self.assertEqual(r_exp.status_code, 200)
        self.assertEqual(r_exp.headers.get("Referrer-Policy"), "same-origin")
        self.assertNotEqual(r_exp.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", r_exp.headers.get("Cache-Control", ""))


class CsrfFailureViewTest(TestCase):
    """(b)〜(e) CSRF_FAILURE_VIEW の案内リダイレクト・JSON 応答・メッセージ 1 件表示。"""

    def setUp(self):
        viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.user = User.objects.create_user(
            username="csrf_fail_user",
            email="csrf_fail_user@example.com",
            password="Valid#Password123",
            role=viewer_role,
        )
        self.login_url = reverse("accounts:login")
        self.home_url = reverse("home")
        self.profile_url = reverse("accounts:profile")
        self.password_change_url = reverse("accounts:password_change")
        self.csrf_client = Client(enforce_csrf_checks=True)

    def test_unauthenticated_origin_null_redirects_to_login_with_single_message(self):
        with self.assertLogs("django.security.csrf", level="WARNING") as cm:
            resp = self.csrf_client.post(
                self.login_url,
                {"username": "csrf_fail_user", "password": "dummy"},
                HTTP_ORIGIN="null",
            )
        # 素の 403 ではなくログイン画面へ 302 リダイレクト
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, self.login_url)
        # django.security.csrf の WARNING ログが従来どおり残ること
        self.assertTrue(any("Origin checking failed" in line for line in cm.output))

        # リダイレクト先で案内メッセージが 1 件表示され、失敗理由は露出しない
        followed = self.csrf_client.get(resp.url)
        self.assertEqual(followed.status_code, 200)
        msgs = list(followed.context["messages"])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(str(msgs[0]), CSRF_FAILURE_MESSAGE)
        self.assertContains(followed, CSRF_FAILURE_MESSAGE, count=1)
        self.assertNotContains(followed, "Origin checking failed")
        self.assertNotContains(followed, "trusted origins")

    def test_authenticated_with_safe_same_origin_referer_redirects_back_with_message(self):
        self.csrf_client.force_login(self.user)
        safe_referer = f"http://testserver{self.profile_url}"

        with self.assertLogs("django.security.csrf", level="WARNING"):
            resp = self.csrf_client.post(
                self.password_change_url,
                {"old_password": "x", "new_password1": "y", "new_password2": "y"},
                HTTP_ORIGIN="null",
                HTTP_REFERER=safe_referer,
            )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, safe_referer)

        followed = self.csrf_client.get(self.profile_url)
        self.assertEqual(followed.status_code, 200)
        msgs = list(followed.context["messages"])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(str(msgs[0]), CSRF_FAILURE_MESSAGE)
        self.assertContains(followed, CSRF_FAILURE_MESSAGE, count=1)

    def test_authenticated_with_external_referer_ignores_it_and_redirects_home(self):
        self.csrf_client.force_login(self.user)

        with self.assertLogs("django.security.csrf", level="WARNING"):
            resp = self.csrf_client.post(
                self.password_change_url,
                {"old_password": "x", "new_password1": "y", "new_password2": "y"},
                HTTP_ORIGIN="null",
                HTTP_REFERER="https://evil.example.com/phishing/",
            )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, self.home_url)

        followed = self.csrf_client.get(resp.url)
        self.assertEqual(followed.status_code, 200)
        msgs = list(followed.context["messages"])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(str(msgs[0]), CSRF_FAILURE_MESSAGE)
        self.assertContains(followed, CSRF_FAILURE_MESSAGE, count=1)

    def test_authenticated_without_referer_redirects_home_with_message(self):
        self.csrf_client.force_login(self.user)

        with self.assertLogs("django.security.csrf", level="WARNING"):
            resp = self.csrf_client.post(
                self.password_change_url,
                {"old_password": "x", "new_password1": "y", "new_password2": "y"},
                HTTP_ORIGIN="null",
            )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, self.home_url)

        followed = self.csrf_client.get(resp.url)
        self.assertEqual(followed.status_code, 200)
        msgs = list(followed.context["messages"])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(str(msgs[0]), CSRF_FAILURE_MESSAGE)
        self.assertContains(followed, CSRF_FAILURE_MESSAGE, count=1)

    def test_json_request_via_x_requested_with_returns_403_json(self):
        self.csrf_client.force_login(self.user)
        with self.assertLogs("django.security.csrf", level="WARNING"):
            resp = self.csrf_client.post(
                self.password_change_url,
                {"old_password": "x"},
                HTTP_ORIGIN="null",
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json(), {
            "ok": False,
            "error": "csrf_failed",
            "message": CSRF_FAILURE_MESSAGE,
        })
        self.assertNotIn("Origin", resp.content.decode("utf-8"))

    def test_json_request_via_accept_header_returns_403_json(self):
        self.csrf_client.force_login(self.user)
        with self.assertLogs("django.security.csrf", level="WARNING"):
            resp = self.csrf_client.post(
                self.password_change_url,
                {"old_password": "x"},
                HTTP_ORIGIN="null",
                HTTP_ACCEPT="application/json, text/plain, */*",
            )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json(), {
            "ok": False,
            "error": "csrf_failed",
            "message": CSRF_FAILURE_MESSAGE,
        })
        self.assertNotIn("Origin", resp.content.decode("utf-8"))

    def test_json_request_via_content_type_returns_403_json(self):
        self.csrf_client.force_login(self.user)
        with self.assertLogs("django.security.csrf", level="WARNING"):
            resp = self.csrf_client.post(
                self.password_change_url,
                data=json.dumps({"memo": "test"}),
                content_type="application/json",
                HTTP_ORIGIN="null",
            )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json(), {
            "ok": False,
            "error": "csrf_failed",
            "message": CSRF_FAILURE_MESSAGE,
        })
        self.assertNotIn("Origin", resp.content.decode("utf-8"))
