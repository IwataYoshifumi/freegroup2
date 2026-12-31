"""LDAP の組織（ou）読み込みと Department 反映の単体テスト（指示書 1-2）。

python-ldap が無い環境でも、LDAP 読み取り層を差し替えて DB 反映・コマンド出力・
ActionLog 記録・トランザクション安全性を検証できるように構成している。
"""

import builtins
from io import StringIO
import sys
from unittest.mock import patch
import uuid

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from accounts.constants import AuthSource
from accounts.ldap_ou_sync import (
    LDAP_OU_IMPORTED_ACTION,
    LdapOuEntry,
    LdapOuImportError,
    dn_match_key,
    parse_dn_list_setting,
    parse_ldap_uid,
    run_ldap_ou_import,
    sync_ldap_departments,
)
from accounts.models import CustomUser, Department
from actionlogs.models import ActionLog


class LdapOuPureHelperTests(TestCase):
    """python-ldap 非依存の純関数（DN 解析・区切り・UID パース）の検証。"""

    def test_top_level_imports_do_not_require_python_ldap(self):
        """モジュール読み込み時点で python-ldap を import しないこと。"""
        import accounts.management.commands.import_ldap_departments  # noqa: F401
        import accounts.ldap_ou_sync  # noqa: F401

        real_import = builtins.__import__

        def blocking_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "ldap" or name.startswith("ldap."):
                raise ImportError("No module named 'ldap'")
            return real_import(name, globals, locals, fromlist, level)

        with patch("builtins.__import__", side_effect=blocking_import):
            # local バックエンドならコマンド実行も python-ldap 不要で完了する
            with override_settings(AUTH_BACKEND="local"):
                out = StringIO()
                call_command("import_ldap_departments", stdout=out)
                self.assertIn("ローカル認証のみ", out.getvalue())

    def test_parse_dn_list_setting_preserves_commas_inside_dn(self):
        """DN 内のカンマを壊さずセミコロン区切りで複数 DN を分割できること。"""
        raw = " ou=Disabled,dc=example,dc=com ; OU=System,ou=Users,dc=example,dc=com ; "
        self.assertEqual(
            parse_dn_list_setting(raw),
            [
                "ou=Disabled,dc=example,dc=com",
                "OU=System,ou=Users,dc=example,dc=com",
            ],
        )

    def test_dn_match_key_normalizes_case_spacing_and_escapes(self):
        self.assertEqual(
            dn_match_key("OU=Sales, ou=Tokyo, dc=Example,dc=COM"),
            dn_match_key("ou=sales,ou=tokyo,dc=example,dc=com"),
        )
        self.assertEqual(
            dn_match_key(r"ou=A\,B,dc=example,dc=com"),
            dn_match_key('ou="A,B",dc=example,dc=com'),
        )

    def test_parse_ldap_uid_for_entry_uuid_and_object_guid_bytes(self):
        # OpenLDAP entryUUID（ASCII UUID bytes）
        uid_openldap = parse_ldap_uid({"entryUUID": [b"550e8400-e29b-41d4-a716-446655440000"]})
        self.assertEqual(uid_openldap, "550e8400-e29b-41d4-a716-446655440000")

        # Active Directory objectGUID（little-endian 16 バイト）
        expected_guid = uuid.UUID("12345678-1234-5678-1234-567812345678")
        uid_ad = parse_ldap_uid({"objectGUID": [expected_guid.bytes_le]})
        self.assertEqual(uid_ad, str(expected_guid))


class LdapDepartmentSyncTests(TestCase):
    """sync_ldap_departments および run_ldap_ou_import の DB 反映検証。"""

    def test_hierarchy_and_excluded_ou_parent_skip(self):
        """親子が DN から正しく設定され、除外した ou はスキップして一番近い上位 ou に繋がること。"""
        ous = [
            # わざと子→親の順で渡し、順序に依存しないことも検証
            LdapOuEntry(
                dn="ou=第一営業課,ou=除外中間,ou=営業部,ou=本社,dc=example,dc=com",
                name="第一営業課",
                ldap_uid="uid-sec1",
            ),
            LdapOuEntry(
                dn="ou=営業部,ou=本社,dc=example,dc=com",
                name="営業部",
                ldap_uid="uid-sales",
            ),
            LdapOuEntry(
                dn="ou=除外中間,ou=本社,dc=example,dc=com",
                name="除外中間",
                ldap_uid="uid-skip-mid",
            ),
            LdapOuEntry(
                dn="ou=本社,dc=example,dc=com",
                name="本社",
                ldap_uid="uid-hq",
            ),
            LdapOuEntry(
                dn="ou=除外トップ,dc=example,dc=com",
                name="除外トップ",
                ldap_uid="uid-skip-top",
            ),
            LdapOuEntry(
                dn="ou=独立本部,ou=除外トップ,dc=example,dc=com",
                name="独立本部",
                ldap_uid="uid-indep",
            ),
        ]
        excluded = [
            "OU=除外トップ,DC=example,DC=com",
            "ou=除外中間, ou=本社, dc=example, dc=com",
        ]

        res = sync_ldap_departments(ous, excluded)
        self.assertEqual(len(res.added), 4)
        self.assertEqual(res.excluded_count, 2)

        # 除外した ou は作成されない
        self.assertFalse(Department.objects.filter(name="除外トップ").exists())
        self.assertFalse(Department.objects.filter(name="除外中間").exists())

        hq = Department.objects.get(ldap_uid="uid-hq")
        sales = Department.objects.get(ldap_uid="uid-sales")
        sec1 = Department.objects.get(ldap_uid="uid-sec1")
        indep = Department.objects.get(ldap_uid="uid-indep")

        self.assertIsNone(hq.parent)
        self.assertEqual(sales.parent, hq)
        # 除外中間を飛ばして「営業部」が親になる
        self.assertEqual(sec1.parent, sales)
        # 除外トップより上に有効 ou がないためルートになる
        self.assertIsNone(indep.parent)
        self.assertEqual(hq.auth_source, AuthSource.LDAP)

    def test_rename_move_and_idempotency_on_second_run(self):
        """固定IDで改名・移動しても同一レコードが更新され、2回目実行時は変化なしになること。"""
        first_ous = [
            LdapOuEntry(dn="ou=本社,dc=example,dc=com", name="本社", ldap_uid="uid-hq"),
            LdapOuEntry(dn="ou=東京支社,dc=example,dc=com", name="東京支社", ldap_uid="uid-tokyo"),
            LdapOuEntry(dn="ou=開発部,ou=本社,dc=example,dc=com", name="開発部", ldap_uid="uid-dev"),
            LdapOuEntry(dn="ou=開発一課,ou=開発部,ou=本社,dc=example,dc=com", name="開発一課", ldap_uid="uid-dev1"),
        ]
        sync_ldap_departments(first_ous)

        dev_before = Department.objects.get(ldap_uid="uid-dev")
        dev1_before = Department.objects.get(ldap_uid="uid-dev1")
        hq = Department.objects.get(ldap_uid="uid-hq")
        tokyo = Department.objects.get(ldap_uid="uid-tokyo")
        self.assertEqual(dev_before.parent, hq)
        self.assertEqual(dev1_before.parent, dev_before)

        # 改名＋移動：開発部 → 技術部 かつ 親を 東京支社 へ移動。子（開発一課）も新 DN へ追従
        second_ous = [
            LdapOuEntry(dn="ou=本社,dc=example,dc=com", name="本社", ldap_uid="uid-hq"),
            LdapOuEntry(dn="ou=東京支社,dc=example,dc=com", name="東京支社", ldap_uid="uid-tokyo"),
            LdapOuEntry(dn="ou=技術部,ou=東京支社,dc=example,dc=com", name="技術部", ldap_uid="uid-dev"),
            LdapOuEntry(
                dn="ou=開発一課,ou=技術部,ou=東京支社,dc=example,dc=com",
                name="開発一課",
                ldap_uid="uid-dev1",
            ),
        ]
        res2 = sync_ldap_departments(second_ous)

        dev_after = Department.objects.get(ldap_uid="uid-dev")
        dev1_after = Department.objects.get(ldap_uid="uid-dev1")
        self.assertEqual(dev_after.pk, dev_before.pk)
        self.assertEqual(dev_after.name, "技術部")
        self.assertEqual(dev_after.ldap_dn, "ou=技術部,ou=東京支社,dc=example,dc=com")
        self.assertEqual(dev_after.parent, tokyo)
        self.assertEqual(dev1_after.pk, dev1_before.pk)
        self.assertEqual(
            dev1_after.ldap_dn,
            "ou=開発一課,ou=技術部,ou=東京支社,dc=example,dc=com",
        )
        self.assertEqual(dev1_after.parent, dev_after)

        self.assertEqual(len(res2.renamed), 1)
        self.assertEqual(res2.renamed[0]["old_name"], "開発部")
        self.assertEqual(res2.renamed[0]["new_name"], "技術部")
        # 親部署（parent）が変わった「技術部」のみが移動として集計される（親に追従した子の DN も更新済み）
        self.assertEqual([m["name"] for m in res2.moved], ["技術部"])
        self.assertEqual(res2.moved[0]["old_parent_name"], "本社")
        self.assertEqual(res2.moved[0]["new_parent_name"], "東京支社")
        self.assertEqual(res2.unchanged_count, 2)

        # 2回目（同一内容で再実行）は何も変わらない
        res3 = sync_ldap_departments(second_ous)
        self.assertEqual(len(res3.added), 0)
        self.assertEqual(len(res3.renamed), 0)
        self.assertEqual(len(res3.moved), 0)
        self.assertEqual(len(res3.linked), 0)
        self.assertEqual(res3.unchanged_count, 4)

    def test_dn_swap_in_single_transaction_succeeds(self):
        """同一実行内で 2 つの ou の DN が入れ替わっても一意制約エラーにならないこと。"""
        sync_ldap_departments([
            LdapOuEntry(dn="ou=A,dc=example,dc=com", name="A", ldap_uid="uid-a"),
            LdapOuEntry(dn="ou=B,dc=example,dc=com", name="B", ldap_uid="uid-b"),
        ])
        res = sync_ldap_departments([
            LdapOuEntry(dn="ou=B,dc=example,dc=com", name="A", ldap_uid="uid-a"),
            LdapOuEntry(dn="ou=A,dc=example,dc=com", name="B", ldap_uid="uid-b"),
        ])
        self.assertEqual(len(res.added), 0)
        self.assertEqual(
            Department.objects.get(ldap_uid="uid-a").ldap_dn,
            "ou=B,dc=example,dc=com",
        )
        self.assertEqual(
            Department.objects.get(ldap_uid="uid-b").ldap_dn,
            "ou=A,dc=example,dc=com",
        )

    def test_dn_fallback_match_fills_ldap_uid(self):
        """固定IDが未設定の既存 DN 一致レコードに次回同期で ldap_uid が補完されること。"""
        dept = Department.objects.create(
            name="人事部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=人事部,dc=example,dc=com",
            ldap_uid=None,
        )
        sync_ldap_departments([
            LdapOuEntry(dn="OU=人事部,DC=example,DC=com", name="人事部", ldap_uid="uid-hr"),
        ])
        dept.refresh_from_db()
        self.assertEqual(dept.ldap_uid, "uid-hr")

    def test_linking_dn_empty_ldap_department_one_to_one_and_ambiguous(self):
        """DN空の既存LDAP部署は1対1なら結び付き、複数候補なら結び付けず一覧に出すこと。"""
        existing_one = Department.objects.create(
            code="D001",
            name="経理部",
            auth_source=AuthSource.LDAP,
            ldap_dn=None,
        )
        existing_amb = Department.objects.create(
            code="D002",
            name="営業部",
            auth_source=AuthSource.LDAP,
            ldap_dn=None,
        )
        # DB側に同名2件のケースも検証
        existing_dup_db1 = Department.objects.create(
            code="D003",
            name="総務部",
            auth_source=AuthSource.LDAP,
            ldap_dn=None,
        )
        existing_dup_db2 = Department.objects.create(
            code="D004",
            name="総務部",
            auth_source=AuthSource.LDAP,
            ldap_dn=None,
        )

        ous = [
            LdapOuEntry(dn="ou=経理部,dc=example,dc=com", name="経理部", ldap_uid="uid-acc"),
            LdapOuEntry(dn="ou=営業部,ou=東京,dc=example,dc=com", name="営業部", ldap_uid="uid-sales-t"),
            LdapOuEntry(dn="ou=営業部,ou=大阪,dc=example,dc=com", name="営業部", ldap_uid="uid-sales-o"),
            LdapOuEntry(dn="ou=総務部,dc=example,dc=com", name="総務部", ldap_uid="uid-ga"),
        ]
        res = sync_ldap_departments(ous)

        # 経理部は 1 対 1 で結び付く
        existing_one.refresh_from_db()
        self.assertEqual(existing_one.ldap_dn, "ou=経理部,dc=example,dc=com")
        self.assertEqual(existing_one.ldap_uid, "uid-acc")
        self.assertEqual(len(res.linked), 1)
        self.assertEqual(res.linked[0]["department_id"], existing_one.pk)

        # 営業部（OU複数）・総務部（DB複数）は結び付けず、新規二重登録もしない
        existing_amb.refresh_from_db()
        existing_dup_db1.refresh_from_db()
        existing_dup_db2.refresh_from_db()
        self.assertIsNone(existing_amb.ldap_dn)
        self.assertIsNone(existing_dup_db1.ldap_dn)
        self.assertIsNone(existing_dup_db2.ldap_dn)
        self.assertEqual(Department.objects.filter(name="営業部").count(), 1)
        self.assertEqual(Department.objects.filter(name="総務部").count(), 2)

        amb_names = {item["name"] for item in res.ambiguous}
        self.assertEqual(amb_names, {"営業部", "総務部"})
        # 候補保留分は「消えた ou」に混ぜない
        self.assertEqual(res.missing, [])

    def test_manual_department_untouched_and_same_name_reported_as_duplicate(self):
        """手動部署は書き換えず、同名の LDAP 部署を別に作り重複一覧に出すこと。またユーザーは変えないこと。"""
        manual = Department.objects.create(
            code="M01",
            name="企画部",
            auth_source=AuthSource.LOCAL,
            ldap_dn=None,
            ldap_uid=None,
        )
        local_user = CustomUser.objects.create_user(
            username="manual_u",
            password="x",
            auth_source=AuthSource.LOCAL,
            department=manual,
        )

        res = sync_ldap_departments([
            LdapOuEntry(dn="ou=企画部,dc=example,dc=com", name="企画部", ldap_uid="uid-plan"),
        ])

        manual.refresh_from_db()
        self.assertEqual(manual.auth_source, AuthSource.LOCAL)
        self.assertIsNone(manual.ldap_dn)
        self.assertIsNone(manual.ldap_uid)

        ldap_dept = Department.objects.get(auth_source=AuthSource.LDAP, ldap_uid="uid-plan")
        self.assertNotEqual(ldap_dept.pk, manual.pk)
        self.assertEqual(ldap_dept.name, "企画部")

        self.assertEqual(len(res.duplicates), 1)
        self.assertEqual(res.duplicates[0]["name"], "企画部")
        self.assertEqual(res.duplicates[0]["manual_department_ids"], [manual.pk])

        local_user.refresh_from_db()
        self.assertEqual(local_user.department, manual)

    def test_missing_ldap_department_remains_active_and_listed(self):
        """LDAP から消えた部署は削除も無効化もせず、消えた ou 一覧に出すこと。"""
        stay = Department.objects.create(
            name="残存部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=残存部,dc=example,dc=com",
            ldap_uid="uid-stay",
            is_active=True,
        )
        gone = Department.objects.create(
            name="消滅部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=消滅部,dc=example,dc=com",
            ldap_uid="uid-gone",
            is_active=True,
        )

        res = sync_ldap_departments([
            LdapOuEntry(dn="ou=残存部,dc=example,dc=com", name="残存部", ldap_uid="uid-stay"),
        ])

        gone.refresh_from_db()
        self.assertTrue(gone.is_active)
        self.assertEqual(Department.objects.filter(pk=gone.pk).count(), 1)
        self.assertEqual(len(res.missing), 1)
        self.assertEqual(res.missing[0]["department_id"], gone.pk)
        self.assertEqual(res.missing[0]["name"], "消滅部")

    @override_settings(AUTH_BACKEND="ldap", LDAP_OU_SEARCH_BASE="dc=example,dc=com")
    def test_zero_results_and_fetch_failure_leave_db_untouched_and_log_failure(self):
        """取得 0 件および接続・検索失敗時に DB を変更せず、本実行なら ActionLog に失敗記録を残すこと。"""
        existing = Department.objects.create(
            name="既存部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=既存部,dc=example,dc=com",
            ldap_uid="uid-existing",
        )

        with self.assertRaises(LdapOuImportError):
            run_ldap_ou_import(dry_run=False, fetcher=lambda base, page_size=500: [])

        def broken_fetcher(base, page_size=500):
            raise LdapOuImportError("途中取得失敗")

        with self.assertRaises(LdapOuImportError):
            run_ldap_ou_import(dry_run=False, fetcher=broken_fetcher)

        self.assertEqual(Department.objects.count(), 1)
        existing.refresh_from_db()
        self.assertEqual(existing.name, "既存部")

        logs = list(ActionLog.objects.filter(action=LDAP_OU_IMPORTED_ACTION).order_by("created_at"))
        self.assertEqual(len(logs), 2)
        for log in logs:
            self.assertEqual(log.data["status"], "failed")
            self.assertFalse(log.data["success"])
            self.assertIsNone(log.user)

    @override_settings(
        AUTH_BACKEND="both",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=["ou=除外,dc=example,dc=com"],
    )
    def test_dry_run_writes_nothing_to_department_or_actionlog(self):
        """試し実行（--dry-run）では部署も ActionLog も一切書き込まないこと。"""
        fake_ous = [
            LdapOuEntry(dn="ou=新設部,dc=example,dc=com", name="新設部", ldap_uid="uid-new"),
            LdapOuEntry(dn="ou=除外,dc=example,dc=com", name="除外", ldap_uid="uid-ex"),
        ]
        out = StringIO()
        with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=fake_ous):
            call_command("import_ldap_departments", "--dry-run", stdout=out)

        self.assertEqual(Department.objects.count(), 0)
        self.assertEqual(ActionLog.objects.filter(action=LDAP_OU_IMPORTED_ACTION).count(), 0)
        stdout_text = out.getvalue()
        self.assertIn("[DRY-RUN", stdout_text)
        self.assertIn("追加: 1件", stdout_text)
        self.assertIn("新設部", stdout_text)

    @override_settings(
        AUTH_BACKEND="ldap",
        LDAP_OU_SEARCH_BASE="dc=example,dc=com",
        LDAP_EXCLUDED_OU_DNS=[],
    )
    def test_command_apply_records_actionlog_and_prints_all_sections(self):
        """本実行コマンドが一覧・件数を出力し、ActionLog('ldap_ou_imported') を残すこと。"""
        Department.objects.create(name="営業部", auth_source=AuthSource.LOCAL)
        Department.objects.create(
            name="消えた部",
            auth_source=AuthSource.LDAP,
            ldap_dn="ou=消えた部,dc=example,dc=com",
            ldap_uid="uid-gone",
        )
        Department.objects.create(
            name="結び付け部",
            auth_source=AuthSource.LDAP,
            ldap_dn=None,
        )
        fake_ous = [
            LdapOuEntry(dn="ou=営業部,dc=example,dc=com", name="営業部", ldap_uid="uid-sales"),
            LdapOuEntry(dn="ou=結び付け部,dc=example,dc=com", name="結び付け部", ldap_uid="uid-link"),
        ]
        out = StringIO()
        with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=fake_ous):
            call_command("import_ldap_departments", stdout=out)

        text = out.getvalue()
        self.assertIn("[本実行]", text)
        self.assertIn("追加: 1件", text)
        self.assertIn("結び付け: 1件", text)
        self.assertIn("消えた ou（維持）: 1件", text)
        self.assertIn("重複（手動部署と同名）: 1件", text)

        log = ActionLog.objects.filter(action=LDAP_OU_IMPORTED_ACTION).get()
        self.assertEqual(log.data["status"], "success")
        self.assertTrue(log.data["success"])
        self.assertEqual(log.data["added_count"], 1)
        self.assertEqual(log.data["linked_count"], 1)
        self.assertEqual(log.data["missing_count"], 1)
        self.assertEqual(log.data["duplicate_count"], 1)

        # 2回目実行しても変化なし、ActionLog は成功で記録される
        out2 = StringIO()
        with patch("accounts.ldap_ou_sync.fetch_ldap_ous", return_value=fake_ous):
            call_command("import_ldap_departments", stdout=out2)
        self.assertIn("変化なし=2件", out2.getvalue())
        self.assertIn("追加: 0件", out2.getvalue())

    @override_settings(AUTH_BACKEND="ldap", LDAP_OU_SEARCH_BASE="dc=example,dc=com")
    def test_command_raises_command_error_on_failure(self):
        with patch(
            "accounts.ldap_ou_sync.fetch_ldap_ous",
            side_effect=LdapOuImportError("接続失敗テスト"),
        ):
            with self.assertRaises(CommandError):
                call_command("import_ldap_departments")

        log = ActionLog.objects.filter(action=LDAP_OU_IMPORTED_ACTION).get()
        self.assertEqual(log.data["status"], "failed")
        self.assertIn("接続失敗テスト", log.data["error"])

    @override_settings(AUTH_BACKEND="local")
    def test_local_backend_does_nothing(self):
        """AUTH_BACKEND=local の場合は LDAP 読み取りも DB 変更も行わないこと。"""
        out = StringIO()
        with patch("accounts.ldap_ou_sync.fetch_ldap_ous") as mock_fetch:
            call_command("import_ldap_departments", stdout=out)
            mock_fetch.assert_not_called()
        self.assertEqual(ActionLog.objects.filter(action=LDAP_OU_IMPORTED_ACTION).count(), 0)
        self.assertIn("ローカル認証のみ", out.getvalue())

    def test_ldap_is_not_in_sys_modules_on_local_test(self):
        """AUTH_BACKEND=local の通常起動状態では ldap モジュールがロードされていないこと。"""
        from django.conf import settings

        if settings.AUTH_BACKEND == "local":
            self.assertNotIn("ldap", sys.modules)
