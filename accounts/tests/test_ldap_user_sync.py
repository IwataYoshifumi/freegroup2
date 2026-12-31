"""LDAP ログイン時の所属決定と CustomUser.ldap_uid 管理の単体テスト（指示書 1-3a + 追加指示）。

python-ldap が無い環境でも、LDAP 情報を模したオブジェクトを用いて DB 反映・
設定チェック・ログイン拒否・Django Admin での固定IDクリアを検証する。
"""

import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.constants import AuthSource
from accounts.ldap_ou_sync import LDAP_OU_IMPORTED_ACTION
from accounts.ldap_sync import (
    get_ldap_department_source,
    resolve_ldap_user_department,
    sync_ldap_user,
)
from accounts.login_security.login_service import (
    COMMON_LOGIN_ERROR_MESSAGE,
    LoginStepStatus,
    submit_first_factor,
)
from accounts.models import CustomUser, Department
from actionlogs.models import ActionLog


def _fake_ldap_user(dn, attrs):
    return SimpleNamespace(dn=dn, attrs=attrs)


class LdapDepartmentSourceSettingTests(TestCase):
    """LDAP_DEPARTMENT_SOURCE 設定の初期値と不正値検証。"""

    def test_default_is_attribute(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LDAP_DEPARTMENT_SOURCE", None)
            self.assertEqual(get_ldap_department_source(), "attribute")

    @override_settings(LDAP_DEPARTMENT_SOURCE="invalid_mode")
    def test_unknown_value_raises_in_getter_and_system_check(self):
        with self.assertRaises(ImproperlyConfigured):
            get_ldap_department_source()

        from accounts.login_security.checks import check_ldap_department_source

        errors = check_ldap_department_source(None)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].id, "accounts.E001")

    def test_unknown_value_fails_on_settings_import_at_startup(self):
        """未知値設定時は settings 読み込み（起動時）に ImproperlyConfigured で失敗すること。"""
        env = os.environ.copy()
        env["LDAP_DEPARTMENT_SOURCE"] = "bogus_value"
        env["DJANGO_SETTINGS_MODULE"] = "config.settings"
        proc = subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            cwd=str(django_settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("ImproperlyConfigured", proc.stderr)
        self.assertIn("LDAP_DEPARTMENT_SOURCE", proc.stderr)


class LdapAttributeDepartmentResolutionTests(TestCase):
    """'attribute' モード（初期値）における所属決定と手動部署保護の検証。"""

    def test_code_and_name_match_and_manual_department_preservation(self):
        """番号優先・名前一致で入り、手動部署は内容・由来とも書き換えないこと。"""
        manual_by_code = Department.objects.create(
            code="M100",
            name="手動企画部",
            auth_source=AuthSource.LOCAL,
        )
        manual_by_name = Department.objects.create(
            name="手動法務部",
            auth_source=AuthSource.LOCAL,
        )

        # 1. 番号で手動部署に一致 → 本人を入れるが部署は書き換えない
        u1 = CustomUser(username="attr_u1")
        sync_ldap_user(
            u1,
            _fake_ldap_user(
                "uid=attr_u1,dc=example,dc=com",
                {
                    "departmentNumber": ["M100"],
                    "department": ["別名で来た部署"],
                    "mail": ["u1@example.com"],
                    "givenName": ["一朗"],
                    "sn": ["佐藤"],
                },
            ),
        )
        u1.refresh_from_db()
        manual_by_code.refresh_from_db()
        self.assertEqual(u1.department, manual_by_code)
        self.assertEqual(manual_by_code.name, "手動企画部")
        self.assertEqual(manual_by_code.auth_source, AuthSource.LOCAL)

        # 2. 番号なし・名前で手動部署に一致 → 本人を入れるが由来は local のまま
        u2 = CustomUser(username="attr_u2")
        sync_ldap_user(
            u2,
            _fake_ldap_user(
                "uid=attr_u2,dc=example,dc=com",
                {"department": ["手動法務部"]},
            ),
        )
        u2.refresh_from_db()
        manual_by_name.refresh_from_db()
        self.assertEqual(u2.department, manual_by_name)
        self.assertEqual(manual_by_name.auth_source, AuthSource.LOCAL)

        # 3. 当たる部署がなければ新規 LDAP 部署を作成、既存 LDAP 部署の改名は追従
        u3 = CustomUser(username="attr_u3")
        sync_ldap_user(
            u3,
            _fake_ldap_user(
                "uid=attr_u3,dc=example,dc=com",
                {"departmentNumber": ["L200"], "department": ["新規開発部"]},
            ),
        )
        ldap_dept = Department.objects.get(code="L200")
        self.assertEqual(ldap_dept.auth_source, AuthSource.LDAP)
        self.assertEqual(ldap_dept.name, "新規開発部")
        self.assertEqual(u3.department, ldap_dept)

        sync_ldap_user(
            u3,
            _fake_ldap_user(
                "uid=attr_u3,dc=example,dc=com",
                {"departmentNumber": ["L200"], "department": ["新技術開発部"]},
            ),
        )
        ldap_dept.refresh_from_db()
        self.assertEqual(ldap_dept.name, "新技術開発部")

    def test_ambiguous_name_sets_department_blank_without_login_error(self):
        """名前だけで探して2つ以上当たる場合はエラーにせず所属を空欄にすること。"""
        Department.objects.create(
            name="重複営業部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=重複営業部,ou=東京,dc=example,dc=com",
        )
        Department.objects.create(
            name="重複営業部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=重複営業部,ou=大阪,dc=example,dc=com",
        )
        existing_dept = Department.objects.create(name="旧部署", auth_source=AuthSource.LDAP)
        u = CustomUser.objects.create_user(
            username="amb_name_u",
            password="x",
            auth_source=AuthSource.LDAP,
            department=existing_dept,
        )

        sync_ldap_user(
            u,
            _fake_ldap_user(
                "uid=amb_name_u,dc=example,dc=com",
                {"department": ["重複営業部"]},
            ),
        )
        u.refresh_from_db()
        self.assertIsNone(u.department)

    def test_no_department_attribute_clears_previous_department(self):
        """部署属性がない人は前の所属を残さず空欄にすること。"""
        old_dept = Department.objects.create(name="以前の部署", auth_source=AuthSource.LDAP)
        u = CustomUser.objects.create_user(
            username="no_attr_u",
            password="x",
            auth_source=AuthSource.LDAP,
            department=old_dept,
        )

        sync_ldap_user(
            u,
            _fake_ldap_user(
                "uid=no_attr_u,dc=example,dc=com",
                {"mail": ["no_attr@example.com"]},
            ),
        )
        u.refresh_from_db()
        self.assertIsNone(u.department)


@override_settings(
    LDAP_DEPARTMENT_SOURCE="ou",
    LDAP_EXCLUDED_OU_DNS=["ou=除外コンテナ,ou=営業本部,dc=example,dc=com"],
)
class LdapOuDepartmentResolutionTests(TestCase):
    """'ou' モードにおける DN ベースの所属決定と 1-2 成功ログ前提の検証。"""

    def test_no_successful_ou_import_keeps_existing_and_leaves_new_blank(self):
        """1-2 の成功記録が 1 度もない間は、既存所属は不変・新規は空欄・部署作成もしないこと。"""
        # 失敗ログだけがある状態を作成
        ActionLog.record(
            None,
            LDAP_OU_IMPORTED_ACTION,
            object_repr="import_ldap_departments",
            data={"status": "failed", "success": False},
        )
        old_dept = Department.objects.create(
            name="既存配属先",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=営業本部,dc=example,dc=com",
        )
        existing_u = CustomUser.objects.create_user(
            username="ou_existing_before",
            password="x",
            auth_source=AuthSource.LDAP,
            department=old_dept,
        )
        new_u = CustomUser(username="ou_new_before")

        sync_ldap_user(
            existing_u,
            _fake_ldap_user(
                "uid=ou_existing_before,ou=別部署,dc=example,dc=com",
                {"department": ["属性側部署"], "departmentNumber": ["X999"]},
            ),
        )
        sync_ldap_user(
            new_u,
            _fake_ldap_user(
                "uid=ou_new_before,ou=営業本部,dc=example,dc=com",
                {"department": ["属性側部署"], "departmentNumber": ["X999"]},
            ),
        )

        existing_u.refresh_from_db()
        new_u.refresh_from_db()
        self.assertEqual(existing_u.department, old_dept)
        self.assertIsNone(new_u.department)
        # ou モードでは属性から部署を作らない
        self.assertFalse(Department.objects.filter(code="X999").exists())

    def test_ou_resolution_case_spacing_excluded_ancestor_and_no_fallback_to_attribute(self):
        """1-2 成功後は DN から引き、大文字小文字空白差吸収・除外スキップ・未該当空欄となること。"""
        ActionLog.record(
            None,
            LDAP_OU_IMPORTED_ACTION,
            object_repr="import_ldap_departments",
            data={"status": "success", "success": True},
        )
        hq = Department.objects.create(
            name="営業本部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=営業本部,dc=example,dc=com",
        )
        sales_sec = Department.objects.create(
            name="第一課",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=第一課,ou=営業本部,dc=example,dc=com",
            parent=hq,
        )

        # 1. 大文字小文字とカンマ後空白が異なっても第一課に一致
        u1 = CustomUser(username="ou_u1")
        sync_ldap_user(
            u1,
            _fake_ldap_user(
                "UID=ou_u1, OU=第一課, ou=営業本部, DC=Example, dc=COM",
                {},
            ),
        )
        u1.refresh_from_db()
        self.assertEqual(u1.department, sales_sec)

        # 2. 除外された ou の下にいる場合は上の「営業本部」へ辿る
        u2 = CustomUser(username="ou_u2")
        sync_ldap_user(
            u2,
            _fake_ldap_user(
                "uid=ou_u2,ou=除外コンテナ,ou=営業本部,dc=example,dc=com",
                {},
            ),
        )
        u2.refresh_from_db()
        self.assertEqual(u2.department, hq)

        # 3. 該当なしの場合は属性があっても属性へ切り替えず空欄（前所属も消す）
        u1.dn_check = True
        sync_ldap_user(
            u1,
            _fake_ldap_user(
                "uid=ou_u1,ou=People,dc=example,dc=com",
                {"department": ["管理部"], "departmentNumber": ["A01"]},
            ),
        )
        u1.refresh_from_db()
        self.assertIsNone(u1.department)
        self.assertFalse(Department.objects.filter(code="A01").exists())


class LdapUidAndCommonProtectionTests(TestCase):
    """CustomUser.ldap_uid の保存・不一致ログイン拒否・重複回避・ローカル保護・Admin クリア。"""

    def test_ldap_uid_saved_only_when_empty_and_preserved_if_missing(self):
        """固定IDは空のときだけ保存し、今回取れなくても通過・既存値は維持すること。"""
        # AD objectGUID (16-byte LE) で初回保存
        guid = uuid.UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        u = CustomUser(username="uid_u1")
        sync_ldap_user(
            u,
            _fake_ldap_user("uid=uid_u1,dc=example,dc=com", {"objectGUID": [guid.bytes_le]}),
        )
        u.refresh_from_db()
        self.assertEqual(u.ldap_uid, str(guid))

        # 今回 ldap_uid が取れなくても通過し、既存の記録は消えない
        sync_ldap_user(
            u,
            _fake_ldap_user("uid=uid_u1,dc=example,dc=com", {"mail": ["updated@example.com"]}),
        )
        u.refresh_from_db()
        self.assertEqual(u.ldap_uid, str(guid))
        self.assertEqual(u.email, "updated@example.com")

        # 同じ ldap_uid が来た場合も通過する（entryUUID ASCII 文字列でも比較できる）
        sync_ldap_user(
            u,
            _fake_ldap_user(
                "uid=uid_u1,dc=example,dc=com",
                {"entryUUID": [str(guid).encode("ascii")]},
            ),
        )
        u.refresh_from_db()
        self.assertEqual(u.ldap_uid, str(guid))

    def test_uid_mismatch_rejects_login_without_modifying_user_and_logs_reason(self):
        """固定IDが記録済みと異なる場合、ログを残してログインを断りユーザー情報を変更しないこと。"""
        old_dept = Department.objects.create(name="元部署", auth_source=AuthSource.LDAP)
        u = CustomUser.objects.create_user(
            username="uid_mismatch_u",
            password="x",
            email="before@example.com",
            first_name="太郎",
            last_name="鈴木",
            auth_source=AuthSource.LDAP,
            department=old_dept,
            ldap_uid="11111111-1111-1111-1111-111111111111",
            is_active=True,
        )

        with self.assertLogs("accounts.ldap_sync", level="WARNING") as cm:
            with self.assertRaises(PermissionDenied):
                sync_ldap_user(
                    u,
                    _fake_ldap_user(
                        "uid=uid_mismatch_u,dc=example,dc=com",
                        {
                            "entryUUID": [b"22222222-2222-2222-2222-222222222222"],
                            "mail": ["hijack@example.com"],
                            "givenName": ["別人"],
                            "sn": ["乗っ取り"],
                            "department": ["新部署"],
                            "userAccountControl": ["514"],
                        },
                    ),
                )

        # ログに拒否理由が出力されていること
        log_output = "\n".join(cm.output)
        self.assertIn("uid_mismatch_u", log_output)
        self.assertIn("11111111-1111-1111-1111-111111111111", log_output)
        self.assertIn("22222222-2222-2222-2222-222222222222", log_output)

        # ユーザー情報・部署が一切書き換わっていないこと
        u.refresh_from_db()
        self.assertEqual(u.ldap_uid, "11111111-1111-1111-1111-111111111111")
        self.assertEqual(u.email, "before@example.com")
        self.assertEqual(u.first_name, "太郎")
        self.assertEqual(u.last_name, "鈴木")
        self.assertEqual(u.department, old_dept)
        self.assertTrue(u.is_active)
        self.assertFalse(Department.objects.filter(name="新部署").exists())

    def test_uid_mismatch_through_login_flow_returns_common_error(self):
        """submit_first_factor 経由でも PermissionDenied により通常失敗と同じエラーになること。"""
        u = CustomUser.objects.create_user(
            username="flow_mismatch",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="11111111-1111-1111-1111-111111111111",
        )
        u.set_unusable_password()
        u.save()

        def fake_authenticate(request, **credentials):
            try:
                sync_ldap_user(
                    CustomUser.objects.get(username=credentials["username"]),
                    _fake_ldap_user(
                        "uid=flow_mismatch,dc=example,dc=com",
                        {"entryUUID": [b"99999999-9999-9999-9999-999999999999"]},
                    ),
                )
            except PermissionDenied:
                return None
            return None

        rf = self.client.get(reverse("accounts:login")).wsgi_request
        with patch("accounts.login_security.login_service.authenticate", side_effect=fake_authenticate):
            res = submit_first_factor(rf, username="flow_mismatch", password="pw")

        self.assertEqual(res.status, LoginStepStatus.INVALID_CREDENTIALS)
        self.assertEqual(res.error_message, COMMON_LOGIN_ERROR_MESSAGE)
        u.refresh_from_db()
        self.assertEqual(u.ldap_uid, "11111111-1111-1111-1111-111111111111")

    def test_duplicate_ldap_uid_on_another_user_skips_saving_without_error(self):
        """同じ固定IDが別ユーザーに記録済みの場合は保存せず進め、エラーにしないこと。"""
        existing = CustomUser.objects.create_user(
            username="uid_holder",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="33333333-3333-3333-3333-333333333333",
        )
        second = CustomUser.objects.create_user(
            username="uid_second",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid=None,
        )

        sync_ldap_user(
            second,
            _fake_ldap_user(
                "uid=uid_second,dc=example,dc=com",
                {
                    "entryUUID": [b"33333333-3333-3333-3333-333333333333"],
                    "mail": ["second@example.com"],
                },
            ),
        )
        second.refresh_from_db()
        existing.refresh_from_db()
        self.assertIsNone(second.ldap_uid)
        self.assertEqual(second.email, "second@example.com")
        self.assertEqual(existing.ldap_uid, "33333333-3333-3333-3333-333333333333")

    def test_local_user_department_is_never_changed_by_resolution(self):
        """共通処理はローカルユーザーの所属を絶対に変えないこと。"""
        local_dept = Department.objects.create(name="ローカル部署", auth_source=AuthSource.LOCAL)
        local_user = CustomUser.objects.create_user(
            username="local_keep",
            password="x",
            auth_source=AuthSource.LOCAL,
            department=local_dept,
        )
        res = resolve_ldap_user_department(
            local_user,
            dn="uid=local_keep,dc=example,dc=com",
            attrs={"department": ["別部署"]},
        )
        self.assertFalse(res.should_update)
        self.assertEqual(res.department, local_dept)

    def test_admin_can_clear_ldap_uid_to_null_for_multiple_users(self):
        """Django Admin ユーザー変更画面で ldap_uid を空欄にして保存でき、複数人でも一意制約に当たらないこと。"""
        superuser = CustomUser.objects.create_superuser(
            username="uid_admin", password="pw", email="admin@example.com"
        )
        target = CustomUser.objects.create_user(
            username="recreated_ldap_u",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="44444444-4444-4444-4444-444444444444",
        )
        self.client.force_login(superuser)
        change_url = reverse("admin:accounts_customuser_change", args=[target.pk])

        get_resp = self.client.get(change_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'name="ldap_uid"')

        # ldap_uid を空欄 "" にして保存しても None になり、既に NULL の他ユーザーと衝突しない
        post_data = {
            "username": target.username,
            "first_name": "",
            "last_name": "",
            "email": "",
            "is_active": "on",
            "auth_source": AuthSource.LDAP,
            "ldap_uid": "",
            "date_joined_0": target.date_joined.strftime("%Y-%m-%d"),
            "date_joined_1": target.date_joined.strftime("%H:%M:%S"),
        }
        post_resp = self.client.post(change_url, data=post_data)
        self.assertEqual(post_resp.status_code, 302)

        target.refresh_from_db()
        self.assertIsNone(target.ldap_uid)

        # クリア後に別 UID で再ログインして保存できること
        sync_ldap_user(
            target,
            _fake_ldap_user(
                "uid=recreated_ldap_u,dc=example,dc=com",
                {"entryUUID": [b"55555555-5555-5555-5555-555555555555"]},
            ),
        )
        target.refresh_from_db()
        self.assertEqual(target.ldap_uid, "55555555-5555-5555-5555-555555555555")
