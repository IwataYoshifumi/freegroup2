"""LDAP ユーザーの夜間確認コマンド（sync_ldap）の単体テスト（指示書 1-3b）。"""

from io import StringIO
import sys
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from accounts.constants import ADMIN_ROLE_CODE, AuthSource
from accounts.ldap_nightly_sync import (
    LDAP_SYNC_EXECUTED_ACTION,
    LdapUserRecord,
    run_nightly_ldap_sync,
)
from accounts.ldap_ou_sync import LDAP_OU_IMPORTED_ACTION, LdapOuEntry, LdapOuImportError
from accounts.models import CustomUser, Department, Role
from actionlogs.models import ActionLog
from contacts.models import Contact
from persons.models import Person
from permissions.test_helpers import create_test_person


class NightlyLdapSyncTests(TestCase):
    """部署読み込み→LDAP ユーザー確認→通知・ActionLog の検証。"""

    def setUp(self):
        mail.outbox.clear()
        self.admin_role, _ = Role.objects.get_or_create(
            code=ADMIN_ROLE_CODE, defaults={"name": "管理者"}
        )
        self.viewer_role, _ = Role.objects.get_or_create(
            code="viewer", defaults={"name": "閲覧者"}
        )
        self.admin = CustomUser.objects.create_user(
            username="nightly_admin",
            password="pw",
            email="admin@example.com",
            auth_source=AuthSource.LOCAL,
            role=self.admin_role,
        )
        self.local_viewer = CustomUser.objects.create_user(
            username="nightly_local_viewer",
            password="pw",
            email="viewer@example.com",
            auth_source=AuthSource.LOCAL,
            role=self.viewer_role,
        )

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="ou",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_order_of_execution_ou_then_users_and_dry_run_no_writes_no_mail(self):
        """1-2 部署読み込み→1-3b ユーザー確認の順で実行され、--dry-run は何も書かずメールも送らないこと。"""
        call_order: list[str] = []

        def fake_ou_fetcher(base, page_size=500):
            call_order.append("ou")
            return [
                LdapOuEntry(dn="ou=営業部,dc=example,dc=com", name="営業部", ldap_uid="ou-uid-sales"),
            ]

        def fake_user_fetcher(page_size=500):
            call_order.append("users")
            return [
                LdapUserRecord(
                    dn="uid=u1,ou=営業部,dc=example,dc=com",
                    username="u1",
                    ldap_uid="user-uid-1",
                    attrs={"department": ["営業部"]},
                ),
            ]

        u1 = CustomUser.objects.create_user(
            username="u1", password="x", auth_source=AuthSource.LDAP, ldap_uid=None
        )

        # 属性モードで --dry-run の動作（新規部署を作成しないこと）も併せて確認するため
        # まず ou モードの順序と dry-run をテスト（事前に成功記録1件あり）
        ActionLog.record(
            None,
            LDAP_OU_IMPORTED_ACTION,
            object_repr="import_ldap_departments",
            data={"status": "success", "success": True},
        )
        Department.objects.create(
            name="仮営業部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=仮営業部,dc=example,dc=com",
            ldap_uid="ou-uid-sales",
        )

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_ou_sync.fetch_ldap_ous", side_effect=fake_ou_fetcher):
                with patch("accounts.ldap_nightly_sync.fetch_ldap_users", side_effect=fake_user_fetcher):
                    call_command("sync_ldap", "--dry-run", stdout=out)

        self.assertEqual(call_order, ["ou", "users"])
        self.assertEqual(mail.outbox, [])
        # dry-run のため ActionLog('ldap_sync_executed') は増えず、仮営業部も「仮営業部」のまま
        self.assertEqual(ActionLog.objects.filter(action=LDAP_SYNC_EXECUTED_ACTION).count(), 0)
        self.assertEqual(Department.objects.get(ldap_uid="ou-uid-sales").name, "仮営業部")
        u1.refresh_from_db()
        self.assertIsNone(u1.ldap_uid)
        self.assertIsNone(u1.department)
        self.assertIn("[DRY-RUN", out.getvalue())

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="attribute",
        LDAP_OU_SEARCH_BASE="",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_attribute_dry_run_skips_ou_import_and_does_not_create_department(self):
        """ou 起点未設定+attribute モードで部署読み込みをスキップし、dry-run で新規部署を作らないこと。"""
        old_dept = Department.objects.create(name="旧部署", auth_source=AuthSource.LDAP)
        u_move = CustomUser.objects.create_user(
            username="u_attr_new",
            password="x",
            auth_source=AuthSource.LDAP,
            department=old_dept,
        )
        u_clear = CustomUser.objects.create_user(
            username="u_attr_clear",
            password="x",
            auth_source=AuthSource.LDAP,
            department=old_dept,
        )

        records = [
            LdapUserRecord(
                dn="uid=u_attr_new,dc=example,dc=com",
                username="u_attr_new",
                ldap_uid="uid-move",
                attrs={"departmentNumber": ["NEW01"], "department": ["未作成新部署"]},
            ),
            LdapUserRecord(
                dn="uid=u_attr_clear,dc=example,dc=com",
                username="u_attr_clear",
                ldap_uid="uid-clear",
                attrs={},
            ),
        ]
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_ou_sync.fetch_ldap_ous") as mock_ou:
                with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=records):
                    call_command("sync_ldap", "--dry-run", stdout=out)
                mock_ou.assert_not_called()

        self.assertFalse(Department.objects.filter(code="NEW01").exists())
        u_move.refresh_from_db()
        u_clear.refresh_from_db()
        self.assertEqual(u_move.department, old_dept)
        self.assertEqual(u_clear.department, old_dept)
        self.assertEqual(mail.outbox, [])
        text = out.getvalue()
        self.assertIn("部署読み込み: スキップ", text)
        self.assertIn("所属が変わる人: 合計 2名", text)
        self.assertIn("空欄になる: 1名", text)
        self.assertIn("u_attr_new", text)
        self.assertIn("u_attr_clear", text)

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="ou",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_update_clear_uid_linking_mismatch_missing_disabled_and_second_run_silent(self):
        """所属更新・空欄化・UID保存・不一致・未発見(managed_by件数)・無効検知・2回目メール不送信を一貫検証。"""
        sales_dept = Department.objects.create(
            name="営業部", auth_source=AuthSource.LDAP, ldap_dn="ou=営業部,dc=example,dc=com", ldap_uid="ou-sales"
        )
        dev_dept = Department.objects.create(
            name="開発部", auth_source=AuthSource.LDAP, ldap_dn="ou=開発部,dc=example,dc=com", ldap_uid="ou-dev"
        )

        # 1. 固定IDあり（LDAP側でユーザー名が old_name -> renamed_name に変わっていても見つかり開発部→営業部へ）
        u_uid_found = CustomUser.objects.create_user(
            username="old_login",
            password="x",
            first_name="A",
            auth_source=AuthSource.LDAP,
            ldap_uid="uid-100",
            department=dev_dept,
            is_active=True,
        )
        # 2. 固定ID空・ログイン名一致 → 固定ID保存＋所属が空欄化
        u_name_clear = CustomUser.objects.create_user(
            username="clear_user",
            password="x",
            first_name="B",
            auth_source=AuthSource.LDAP,
            ldap_uid=None,
            department=dev_dept,
            is_active=True,
        )
        # 3. 固定ID不一致 → 何も変えず報告
        u_mismatch = CustomUser.objects.create_user(
            username="mismatch_u",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="uid-recorded",
            department=dev_dept,
            is_active=True,
        )
        # 4. 見つからない人 → 所属・有効状態維持＋managed_by 件数報告
        u_missing = CustomUser.objects.create_user(
            username="missing_u",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="uid-missing",
            department=sales_dept,
            is_active=True,
        )
        create_test_person(managed_by=u_missing)
        p_for_contact = create_test_person()
        Contact.objects.create(person=p_for_contact, managed_by=u_missing, full_name="担当先1")
        Contact.objects.create(person=p_for_contact, managed_by=u_missing, full_name="担当先2")

        # 5. LDAP側で無効の人 → 報告・メールされるが FG2 の is_active は True のまま
        u_disabled_ldap = CustomUser.objects.create_user(
            username="disabled_in_ldap",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="uid-disabled",
            department=sales_dept,
            is_active=True,
        )
        # 6. FG2 で既に退職無効な LDAP ユーザー（対象外）とローカルユーザー（対象外）
        u_inactive_fg2 = CustomUser.objects.create_user(
            username="retired_fg2",
            password="x",
            auth_source=AuthSource.LDAP,
            is_active=False,
            department=dev_dept,
        )
        u_local = CustomUser.objects.create_user(
            username="local_u",
            password="x",
            auth_source=AuthSource.LOCAL,
            department=dev_dept,
            is_active=True,
        )

        ous = [
            LdapOuEntry(dn="ou=営業部,dc=example,dc=com", name="営業部", ldap_uid="ou-sales"),
            LdapOuEntry(dn="ou=開発部,dc=example,dc=com", name="開発部", ldap_uid="ou-dev"),
        ]
        user_records = [
            LdapUserRecord(
                dn="uid=renamed_login,ou=営業部,dc=example,dc=com",
                username="renamed_login",
                ldap_uid="uid-100",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=clear_user,ou=People,dc=example,dc=com",
                username="clear_user",
                ldap_uid="uid-clear-saved",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=mismatch_u,ou=営業部,dc=example,dc=com",
                username="mismatch_u",
                ldap_uid="uid-different",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=disabled_in_ldap,ou=営業部,dc=example,dc=com",
                username="disabled_in_ldap",
                ldap_uid="uid-disabled",
                attrs={"userAccountControl": ["514"]},
            ),
            LdapUserRecord(
                dn="uid=brand_new_ldap,ou=営業部,dc=example,dc=com",
                username="brand_new_ldap",
                ldap_uid="uid-brandnew",
                attrs={},
            ),
        ]

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=ous):
                with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=user_records):
                    call_command("sync_ldap", stdout=out)

        # 検証: 新規ユーザー brand_new_ldap は作成されない
        self.assertFalse(CustomUser.objects.filter(username="brand_new_ldap").exists())

        u_uid_found.refresh_from_db()
        self.assertEqual(u_uid_found.department, sales_dept)

        u_name_clear.refresh_from_db()
        self.assertEqual(u_name_clear.ldap_uid, "uid-clear-saved")
        self.assertIsNone(u_name_clear.department)

        u_mismatch.refresh_from_db()
        self.assertEqual(u_mismatch.department, dev_dept)
        self.assertEqual(u_mismatch.ldap_uid, "uid-recorded")

        u_missing.refresh_from_db()
        self.assertTrue(u_missing.is_active)
        self.assertEqual(u_missing.department, sales_dept)

        u_disabled_ldap.refresh_from_db()
        self.assertTrue(u_disabled_ldap.is_active)

        u_inactive_fg2.refresh_from_db()
        self.assertEqual(u_inactive_fg2.department, dev_dept)
        u_local.refresh_from_db()
        self.assertEqual(u_local.department, dev_dept)

        # 出力・メール検証（メールは 1 通、管理者のみ、担当件数入り）
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].bcc, [self.admin.email])
        body = mail.outbox[0].body
        self.assertIn("担当パーソン=1件, 担当コンタクト=2件", body)
        self.assertIn("mismatch_u", body)
        self.assertIn("disabled_in_ldap", body)
        self.assertIn("clear_user", body)

        log = ActionLog.objects.filter(action=LDAP_SYNC_EXECUTED_ACTION).get()
        self.assertEqual(log.data["status"], "success")
        self.assertEqual(log.data["department_changed_count"], 2)
        self.assertEqual(log.data["department_cleared_count"], 1)
        self.assertEqual(log.data["missing_user_count"], 1)
        self.assertEqual(log.data["uid_mismatch_count"], 1)
        self.assertEqual(log.data["ldap_disabled_count"], 1)

        # 2回目実行：問題のユーザー（missing/mismatch/disabled）を除いたクリーン状態なら所属変更 0・メール 0 通
        mail.outbox.clear()
        clean_users = [
            LdapUserRecord(
                dn="uid=renamed_login,ou=営業部,dc=example,dc=com",
                username="renamed_login",
                ldap_uid="uid-100",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=clear_user,ou=People,dc=example,dc=com",
                username="clear_user",
                ldap_uid="uid-clear-saved",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=missing_u,ou=営業部,dc=example,dc=com",
                username="missing_u",
                ldap_uid="uid-missing",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=mismatch_u,ou=開発部,dc=example,dc=com",
                username="mismatch_u",
                ldap_uid="uid-recorded",
                attrs={},
            ),
            LdapUserRecord(
                dn="uid=disabled_in_ldap,ou=営業部,dc=example,dc=com",
                username="disabled_in_ldap",
                ldap_uid="uid-disabled",
                attrs={"userAccountControl": ["512"]},
            ),
        ]
        # まず1回同期して u_missing / u_mismatch を最新状態へ揃える
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=ous):
                with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=clean_users):
                    call_command("sync_ldap")
        mail.outbox.clear()

        # 同じ状態で続けてもう1回（2回目）：所属変化なし・メールも送信されないこと
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=ous):
                with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=clean_users):
                    res2 = run_nightly_ldap_sync()

        self.assertEqual(res2.department_changed, [])
        self.assertFalse(res2.mail_should_send)
        self.assertFalse(res2.mail_sent)
        self.assertEqual(mail.outbox, [])

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="ou",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_ou_mode_ou_import_failure_preserves_all_user_departments(self):
        """ou モードでその回の部署読み込みが失敗したら、誰の所属も変えないこと。"""
        # 過去に成功ログが1回あっても、今回の部署読み込みが失敗なら変えない
        ActionLog.record(
            None,
            LDAP_OU_IMPORTED_ACTION,
            object_repr="import_ldap_departments",
            data={"status": "success", "success": True},
        )
        dept_a = Department.objects.create(
            name="A部", auth_source=AuthSource.LDAP, ldap_dn="ou=A部,dc=example,dc=com"
        )
        Department.objects.create(
            name="B部", auth_source=AuthSource.LDAP, ldap_dn="ou=B部,dc=example,dc=com"
        )
        u = CustomUser.objects.create_user(
            username="ou_fail_u",
            password="x",
            auth_source=AuthSource.LDAP,
            department=dept_a,
        )

        with self.captureOnCommitCallbacks(execute=True):
            with patch(
                "accounts.ldap_ou_sync.fetch_ldap_ous",
                side_effect=LdapOuImportError("途中取得失敗"),
            ):
                with patch("accounts.ldap_nightly_sync.fetch_ldap_users") as mock_user_fetch:
                    with self.assertRaises(CommandError):
                        call_command("sync_ldap")
                    mock_user_fetch.assert_not_called()

        u.refresh_from_db()
        self.assertEqual(u.department, dept_a)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("途中取得失敗", mail.outbox[0].body)
        log = ActionLog.objects.filter(action=LDAP_SYNC_EXECUTED_ACTION).get()
        self.assertEqual(log.data["status"], "failed")

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="attribute",
        LDAP_OU_SEARCH_BASE="",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_user_fetch_failure_zero_results_and_no_matches_preserve_all_departments(self):
        """ユーザー検索失敗・途中失敗・0件・全員未発見時に誰の所属も変えないこと。"""
        dept_a = Department.objects.create(name="保持A", auth_source=AuthSource.LDAP)
        u1 = CustomUser.objects.create_user(
            username="safe_u1", password="x", auth_source=AuthSource.LDAP, department=dept_a
        )
        u2 = CustomUser.objects.create_user(
            username="safe_u2", password="x", auth_source=AuthSource.LDAP, department=dept_a
        )

        # 1. 検索エラー（途中エラー含む）
        with self.captureOnCommitCallbacks(execute=True):
            with patch(
                "accounts.ldap_nightly_sync.fetch_ldap_users",
                side_effect=RuntimeError("途中切断"),
            ):
                with self.assertRaises(CommandError):
                    call_command("sync_ldap")

        # 2. 検索結果 0 件
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=[]):
                with self.assertRaises(CommandError):
                    call_command("sync_ldap")

        # 3. ディレクトリには別人がいるが FG2 対象者が 1 人も見つからない
        stranger_only = [
            LdapUserRecord(dn="uid=other,dc=example,dc=com", username="other", ldap_uid="uid-other", attrs={})
        ]
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=stranger_only):
                with self.assertRaises(CommandError):
                    call_command("sync_ldap")

        u1.refresh_from_db()
        u2.refresh_from_db()
        self.assertEqual(u1.department, dept_a)
        self.assertEqual(u2.department, dept_a)
        self.assertIsNone(u1.ldap_uid)
        self.assertEqual(len(mail.outbox), 3)

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="attribute",
        LDAP_OU_SEARCH_BASE="",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_single_user_error_does_not_stop_other_users(self):
        """1人の処理で例外が起きても他のユーザーの所属更新は完了し、失敗した人が報告されること。"""
        dept_old = Department.objects.create(name="旧", auth_source=AuthSource.LDAP)
        dept_new = Department.objects.create(name="新", auth_source=AuthSource.LDAP)
        u_bad = CustomUser.objects.create_user(
            username="bad_user", password="x", auth_source=AuthSource.LDAP, department=dept_old
        )
        u_good = CustomUser.objects.create_user(
            username="good_user", password="x", auth_source=AuthSource.LDAP, department=dept_old
        )
        records = [
            LdapUserRecord(dn="uid=bad_user,dc=example,dc=com", username="bad_user", ldap_uid="u-b", attrs={"department": ["新"]}),
            LdapUserRecord(dn="uid=good_user,dc=example,dc=com", username="good_user", ldap_uid="u-g", attrs={"department": ["新"]}),
        ]

        from accounts.ldap_nightly_sync import _sync_single_matched_user as real_sync

        def fail_only_bad(user, record, *, dry_run, result):
            if user.username == "bad_user":
                raise ValueError("個別DBエラーシミュレート")
            return real_sync(user, record, dry_run=dry_run, result=result)

        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=records):
                with patch("accounts.ldap_nightly_sync._sync_single_matched_user", side_effect=fail_only_bad):
                    with self.assertRaises(CommandError):
                        call_command("sync_ldap", stdout=out)

        u_bad.refresh_from_db()
        u_good.refresh_from_db()
        self.assertEqual(u_bad.department, dept_old)
        self.assertEqual(u_good.department, dept_new)
        self.assertIn("bad_user", out.getvalue())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("bad_user", mail.outbox[0].body)

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="ou",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
        DEFAULT_FROM_EMAIL="noreply@example.com",
    )
    def test_mail_not_sent_for_manual_dept_or_existing_duplicate_alone_but_sent_with_other_reason(self):
        """手動部署への所属や既存重複だけではメールせず、出力と別理由送信時の本文には載ること。"""
        manual_dept = Department.objects.create(code="M1", name="企画部", auth_source=AuthSource.LOCAL)
        ldap_plan = Department.objects.create(
            name="企画部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=企画部,dc=example,dc=com",
            ldap_uid="ou-plan",
        )
        u_manual_dept = CustomUser.objects.create_user(
            username="u_manual_dept",
            password="x",
            auth_source=AuthSource.LDAP,
            ldap_uid="uid-man",
            department=manual_dept,
        )
        # 属性モードで u_manual_dept がコード一致等で手動部署のまま維持されるケース、または ou モードで手動重複がある場合を検証
        ous = [LdapOuEntry(dn="ou=企画部,dc=example,dc=com", name="企画部", ldap_uid="ou-plan")]
        # 1回目で新しい重複が検知される（ただし u_manual_dept は ou=企画部 に行かず企画部(manual)に一致させるため attribute に切替）
        with override_settings(LDAP_DEPARTMENT_SOURCE="attribute"):
            records = [
                LdapUserRecord(
                    dn="uid=u_manual_dept,ou=企画部,dc=example,dc=com",
                    username="u_manual_dept",
                    ldap_uid="uid-man",
                    attrs={"departmentNumber": ["M1"]},
                )
            ]
            # まず1回目実行：ou=企画部 は既存のため added でも renamed でもないが、
            # 初回 ActionLog の duplicate_dns に記録がないため「新規重複」として初回は通知対象
            with self.captureOnCommitCallbacks(execute=True):
                with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=ous):
                    with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=records):
                        call_command("sync_ldap")
            self.assertEqual(len(mail.outbox), 1)
            mail.outbox.clear()

            # 2回目実行：同じ重複＆同じ手動部署所属のユーザーのみ → メールは飛ばないが出力には出る
            out2 = StringIO()
            with self.captureOnCommitCallbacks(execute=True):
                with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=ous):
                    with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=records):
                        call_command("sync_ldap", stdout=out2)
            self.assertEqual(mail.outbox, [])
            self.assertIn("手動の部署との重複（全体）: 1件", out2.getvalue())
            self.assertIn("手動の部署に所属する LDAP ユーザー: 1件", out2.getvalue())

            # 3回目：別の理由（LDAP側無効ユーザー）があれば 1 通メールが飛び、その本文に手動部署重複と所属者が載る
            records_disabled = [
                LdapUserRecord(
                    dn="uid=u_manual_dept,ou=企画部,dc=example,dc=com",
                    username="u_manual_dept",
                    ldap_uid="uid-man",
                    attrs={"departmentNumber": ["M1"], "userAccountControl": ["514"]},
                )
            ]
            with self.captureOnCommitCallbacks(execute=True):
                with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=ous):
                    with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=records_disabled):
                        call_command("sync_ldap")
            self.assertEqual(len(mail.outbox), 1)
            self.assertIn("手動部署との同名重複", mail.outbox[0].body)
            self.assertIn("手動の部署に所属している LDAP ユーザー", mail.outbox[0].body)
            self.assertEqual(ldap_plan.auth_source, AuthSource.LDAP)
            u_manual_dept.refresh_from_db()
            self.assertEqual(u_manual_dept.department, manual_dept)

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_DEPARTMENT_SOURCE="attribute",
        LDAP_OU_SEARCH_BASE="",
        LDAP_USER_SEARCH_BASE="ou=Users,dc=example,dc=com",
        DEFAULT_FROM_EMAIL="",
    )
    def test_empty_default_from_email_or_send_error_does_not_abort(self):
        """差出人未設定・送信失敗時でも同期処理を止めないこと。"""
        CustomUser.objects.create_user(
            username="u_mail_skip", password="x", auth_source=AuthSource.LDAP
        )
        rec = [
            LdapUserRecord(
                dn="uid=u_mail_skip,dc=example,dc=com",
                username="u_mail_skip",
                ldap_uid="uid-ms",
                attrs={"department": ["総務部"]},
            )
        ]
        with self.captureOnCommitCallbacks(execute=True):
            with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=rec):
                res = run_nightly_ldap_sync()
        self.assertEqual(res.status, "success")
        self.assertFalse(res.mail_sent)
        self.assertEqual(mail.outbox, [])

        with override_settings(DEFAULT_FROM_EMAIL="noreply@example.com"):
            with patch(
                "accounts.login_security.notifications.get_connection",
                side_effect=OSError("SMTP down"),
            ):
                with self.captureOnCommitCallbacks(execute=True):
                    with patch("accounts.ldap_nightly_sync.fetch_ldap_users", return_value=rec):
                        res_err = run_nightly_ldap_sync()
                self.assertEqual(res_err.status, "success")

    @override_settings(AUTH_BACKEND="local")
    def test_local_backend_does_nothing(self):
        """AUTH_BACKEND=local の場合は何もせず終了すること。"""
        out = StringIO()
        with patch("accounts.ldap_ou_sync.fetch_ldap_ous") as mock_ou:
            with patch("accounts.ldap_nightly_sync.fetch_ldap_users") as mock_user:
                call_command("sync_ldap", stdout=out)
                mock_ou.assert_not_called()
                mock_user.assert_not_called()
        self.assertEqual(ActionLog.objects.filter(action=LDAP_SYNC_EXECUTED_ACTION).count(), 0)
        self.assertEqual(mail.outbox, [])
        self.assertIn("ローカル認証のみ", out.getvalue())

    def test_python_ldap_not_imported_at_module_level(self):
        from django.conf import settings

        if settings.AUTH_BACKEND == "local":
            self.assertNotIn("ldap", sys.modules)
