"""ACL 6-2: 導入前後の件数差分試算コマンド・問題担当者一覧・一括付け替え画面・ロール確認のテスト。"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Role
from actionlogs.models import ActionLog
from activities.models import Activity, ActivityType
from cards.models import OriginalImage
from companies.models import Company
from deals.models import Deal, DealUser, Stage, UserRole
from mailings.models import Campaign, CampaignList
from permissions.migration_audit import collect_pre_migration_audit
from permissions.models import AccessListUserRole, AclPermissionLevel, AclRole
from permissions.owner_migration_forms import BulkOwnerReassignSelectForm
from permissions.owner_migration_services import (
    _can_user_reassign_raw,
    build_bulk_reassign_plan,
    execute_bulk_reassign,
    list_problematic_owner_items,
)
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_acl,
    create_restricted_activity_list,
    create_restricted_campaign_list,
    create_restricted_deal_list,
    create_restricted_person_list,
    create_restricted_quotation_list,
    create_test_activity,
    create_test_campaign,
    create_test_deal,
    create_test_person,
    get_or_create_test_activity_list,
    get_or_create_test_campaign_list,
    get_or_create_test_deal_list,
    get_or_create_test_person_list,
    get_or_create_test_quotation_list,
)
from quotations.models import Invoice, InvoiceStatus, Quotation, QuotationStatus

User = get_user_model()


def _grant(user, *perm_strings: str):
    for p in perm_strings:
        app_label, codename = p.split(".", 1)
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        user.user_permissions.add(perm)
    return user


class MigrationAuditCommandTests(TestCase):
    """check_acl_migration（--pre-migrate スナップショット・--snapshot 差分試算・停止要因・ロールなし）テスト。"""

    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="fg2_acl62_audit_")
        self.addCleanup(lambda: shutil.rmtree(self.tmp_dir, ignore_errors=True))

        self.sales_role, _ = Role.objects.get_or_create(
            code="sales", defaults={"name": "営業"}
        )
        self.superuser = User.objects.create_superuser(
            username="m62_su", email="su62@example.com", password="p"
        )
        self.doc_admin_user = _grant(
            User.objects.create_user(
                username="m62_docadmin", password="p", role=self.sales_role, last_name="帳票管理"
            ),
            "deals.view_deal",
            "persons.view_person",
            "quotations.view_quotation",
            "quotations.view_invoice",
            "activities.view_activity",
            "mailings.view_campaign",
        )
        doc_admin_group, _ = Group.objects.get_or_create(name="document_admin")
        self.doc_admin_user.groups.add(doc_admin_group)

        self.normal_user = _grant(
            User.objects.create_user(
                username="m62_user", password="p", role=self.sales_role, last_name="一般"
            ),
            "deals.view_deal",
            "persons.view_person",
            "quotations.view_quotation",
            "quotations.view_invoice",
            "activities.view_activity",
            "mailings.view_campaign",
        )
        # ロール未設定の有効非スーパーユーザー（承認待ち対象）
        self.roleless_user = User.objects.create_user(
            username="m62_roleless", password="p", role=None, last_name="ロール無"
        )
        self.retired_user = User.objects.create_user(
            username="m62_retired", password="p", role=self.sales_role, is_active=False, last_name="退職"
        )

        # 限定リスト（doc_admin は入れない / normal_user は一部のみ閲覧可）
        self.dl_open = get_or_create_test_deal_list(created_by=self.superuser)
        self.dl_secret = create_restricted_deal_list(
            self.superuser, name="極秘案件62", extra_viewers=(self.normal_user,)
        )
        self.pl_open = get_or_create_test_person_list(created_by=self.superuser)
        self.pl_secret = create_restricted_person_list(self.superuser, name="極秘パーソン62")
        self.ql_open = get_or_create_test_quotation_list(created_by=self.superuser)
        self.ql_secret = create_restricted_quotation_list(
            self.superuser, name="極秘見積62", extra_viewers=(self.normal_user,)
        )
        self.cl_open = get_or_create_test_campaign_list(created_by=self.superuser)
        self.cl_secret = create_restricted_campaign_list(
            self.superuser, name="極秘キャンペーン62", extra_viewers=(self.normal_user,)
        )
        self.al_open = get_or_create_test_activity_list(created_by=self.superuser)
        self.al_secret = create_restricted_activity_list(
            self.superuser, name="極秘活動62", extra_viewers=(self.normal_user,)
        )

        self.company = Company.objects.create(organization="監査株式会社")
        self.person_open = create_test_person(person_list=self.pl_open)
        self.person_secret = create_test_person(person_list=self.pl_secret)

        # 案件（1つは極秘リストで normal_user のみ ACL 閲覧可、退職 owner 案件1つ）
        self.deal_secret_for_normal = create_test_deal(
            name="極秘案件A",
            deal_list=self.dl_secret,
            company=self.company,
            owner=self.superuser,
            created_by=self.superuser,
        )
        self.deal_empty_owner = create_test_deal(
            name="担当者空案件",
            deal_list=self.dl_open,
            company=self.company,
            owner=None,
            created_by=self.superuser,
        )
        self.deal_retired_owner = create_test_deal(
            name="退職者案件",
            deal_list=self.dl_open,
            company=self.company,
            owner=self.retired_user,
            created_by=self.retired_user,
        )

        # 見積書・請求書（normal_user が created_by なしで極秘リスト・退職作成者・作成者空あり）
        self.quot_secret = Quotation.objects.create(
            number="Q-62-01",
            branch_no=1,
            deal=None,
            quotation_list=self.ql_secret,
            company=self.company,
            title="極秘見積",
            issued_on=date(2026, 12, 1),
            owner=self.superuser,
            created_by=None,  # 作成者空 → 仮SU owner 対象
        )
        self.inv_retired = Invoice.objects.create(
            number="INV-62-01",
            deal=None,
            quotation_list=self.ql_open,
            company=self.company,
            title="退職作成請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.retired_user,
            created_by=self.retired_user,
        )

        self.camp_secret = create_test_campaign(
            name="極秘CP",
            campaign_list=self.cl_secret,
            owner=self.superuser,
            created_by=self.superuser,
        )
        self.act_secret = create_test_activity(
            title="極秘活動",
            activity_list=self.al_secret,
            activity_type=ActivityType.EMAIL,
            occurred_at=timezone.now(),
            owner=self.superuser,
            created_by=self.superuser,
            user=self.superuser,
        )

    def test_snapshot_required_without_pre_migrate(self):
        with self.assertRaises(CommandError):
            call_command("check_acl_migration")
        with self.assertRaises(CommandError):
            call_command(
                "check_acl_migration",
                snapshot=str(Path(self.tmp_dir) / "missing.json"),
            )

    def test_pre_migrate_snapshot_and_post_migrate_diff_readonly(self):
        snapshot_path = Path(self.tmp_dir) / "pre_snapshot.json"
        out_pre = io.StringIO()
        call_command(
            "check_acl_migration",
            pre_migrate=True,
            output=str(snapshot_path),
            stdout=out_pre,
        )
        pre_text = out_pre.getvalue()
        self.assertIn("m62_roleless", pre_text)
        self.assertIn("担当者(owner)が空の案件: 1 件", pre_text)
        self.assertIn("現担当者が退職/無効の案件: 1 件", pre_text)
        self.assertIn("group:document_admin", pre_text)
        # 移行前モードでは「導入後」の仮計算を出さない（確認回答 #1）
        self.assertNotIn("導入後の件数", pre_text)
        self.assertNotIn("新しく見える件数", pre_text)
        self.assertTrue(snapshot_path.is_file())

        snap_data = json.loads(snapshot_path.read_text(encoding="utf-8"))
        # 導入前: doc_admin は document_admin グループにより全見積・全請求を見られ、
        # normal_user は作成者なし・担当者なしの極秘見積/案件/キャンペーン/活動を見られない
        doc_admin_snap = snap_data["users"][str(self.doc_admin_user.pk)]
        self.assertEqual(doc_admin_snap["counts"]["quotations"], 1)
        self.assertEqual(doc_admin_snap["counts"]["invoices"], 1)
        self.assertEqual(doc_admin_snap["counts"]["persons"], 2)

        normal_snap = snap_data["users"][str(self.normal_user.pk)]
        self.assertEqual(normal_snap["counts"]["deals"], 0)
        self.assertEqual(normal_snap["counts"]["quotations"], 0)
        self.assertEqual(normal_snap["counts"]["invoices"], 0)
        self.assertEqual(normal_snap["counts"]["activities"], 0)
        self.assertEqual(normal_snap["counts"]["campaigns"], 0)
        self.assertEqual(normal_snap["counts"]["persons"], 2)

        # 移行後比較モード（DB は一切変化しない）
        out_post = io.StringIO()
        call_command(
            "check_acl_migration",
            snapshot=str(snapshot_path),
            stdout=out_post,
        )
        post_text = out_post.getvalue()
        # 見積書・請求書が分かれて出力される
        self.assertIn("見積書=", post_text)
        self.assertIn("請求書=", post_text)
        # doc_admin は極秘パーソン 1件・極秘見積 1件を見えなくなる (-1)
        self.assertRegex(
            post_text,
            r"m62_docadmin.*パーソン=2->1\(-1/\+0\).*見積書=1->0\(-1/\+0\).*請求書=1->1\(-0/\+0\)",
        )
        # normal_user は全社オープン案件2件+極秘案件1件、極秘見積・極秘活動・極秘CP に閲覧者追加で新しく見える (+3/+1)、極秘パーソンは見えない (-1)
        self.assertRegex(
            post_text,
            r"m62_user.*案件=0->3\(-0/\+3\).*パーソン=2->1\(-1/\+0\).*見積書=0->1\(-0/\+1\).*請求書=0->1\(-0/\+1\).*活動=0->1\(-0/\+1\).*キャンペーン=0->1\(-0/\+1\)",
        )
        self.assertIn("ロールのない有効ユーザー（承認待ちになる対象）: 1 名", post_text)
        self.assertIn("m62_roleless", post_text)
        self.assertIn("合計: 4 件", post_text)  # empty deal + retired deal + temp quot + retired inv

    def test_pre_migrate_detects_blocking_activity_and_campaign_on_main_schema(self):
        """main DB（移行前）の生 SQL で activities 0009 / mailings 0014 停止要因を検出できること。"""
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.executescript(
            """
            CREATE TABLE accounts_customuser (
                id INTEGER PRIMARY KEY, username TEXT, is_active INTEGER,
                is_superuser INTEGER, role_id INTEGER, last_name TEXT, first_name TEXT
            );
            CREATE TABLE auth_permission (id INTEGER PRIMARY KEY, content_type_id INTEGER, codename TEXT);
            CREATE TABLE django_content_type (id INTEGER PRIMARY KEY, app_label TEXT, model TEXT);
            CREATE TABLE auth_group (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE auth_group_permissions (id INTEGER PRIMARY KEY, group_id INTEGER, permission_id INTEGER);
            CREATE TABLE accounts_customuser_groups (id INTEGER PRIMARY KEY, customuser_id INTEGER, group_id INTEGER);
            CREATE TABLE accounts_customuser_user_permissions (id INTEGER PRIMARY KEY, customuser_id INTEGER, permission_id INTEGER);
            CREATE TABLE deals_deal (id TEXT PRIMARY KEY, owner_id INTEGER);
            CREATE TABLE deals_dealuser (id INTEGER PRIMARY KEY, deal_id TEXT, user_id INTEGER);
            CREATE TABLE persons_person (id TEXT PRIMARY KEY);
            CREATE TABLE quotations_quotation (id TEXT PRIMARY KEY, deal_id TEXT, created_by_id INTEGER);
            CREATE TABLE quotations_invoice (id TEXT PRIMARY KEY, deal_id TEXT, created_by_id INTEGER);
            CREATE TABLE mailings_campaign (id TEXT PRIMARY KEY, created_by_id INTEGER);
            CREATE TABLE activities_activity (id TEXT PRIMARY KEY, deal_id TEXT, campaign_id TEXT, created_by_id INTEGER, user_id INTEGER);
            CREATE TABLE activities_activityuser (id INTEGER PRIMARY KEY, activity_id TEXT, user_id INTEGER);
            CREATE TABLE cards_originalimage (id TEXT PRIMARY KEY, user_id INTEGER);

            INSERT INTO accounts_customuser VALUES (1, 'normal', 1, 0, NULL, '一般', '');
            INSERT INTO deals_deal VALUES ('d1', NULL);
            INSERT INTO mailings_campaign VALUES ('c1', NULL);
            INSERT INTO activities_activity VALUES ('a_both', 'd1', 'c1', 1, 1);
            INSERT INTO activities_activity VALUES ('a_empty', 'd1', NULL, NULL, NULL);
            """
        )

        class _CursorWrapper:
            def __init__(self, raw_cursor):
                self._c = raw_cursor

            def __enter__(self):
                return self._c

            def __exit__(self, *args):
                self._c.close()

        class _Wrapper:
            def cursor(self):
                return _CursorWrapper(conn.cursor())

        with patch("permissions.migration_audit.connection", _Wrapper()):
            res = collect_pre_migration_audit()

        blocker_codes = {b["code"] for b in res.blockers}
        self.assertIn("no_active_superuser", blocker_codes)
        self.assertIn("activity_both_deal_and_campaign", blocker_codes)
        self.assertIn("activity_no_owner_candidate", blocker_codes)
        self.assertIn("campaign_no_created_by", blocker_codes)
        self.assertEqual(len(res.roleless_active_users), 1)
        conn.close()


class ProblematicOwnerListAndBulkReassignTests(TestCase):
    """問題担当者レコード一覧・権限・ガード・確認画面・一括付け替えテスト（§9.2.2）。"""

    def setUp(self):
        self.sales_role, _ = Role.objects.get_or_create(
            code="sales", defaults={"name": "営業"}
        )
        self.superuser = User.objects.create_superuser(
            username="o62_su", email="su62o@example.com", password="p"
        )
        self.acl_admin = User.objects.create_user(
            username="o62_acladmin", password="p", role=self.sales_role, last_name="ACL管理"
        )
        self.editor_a = User.objects.create_user(
            username="o62_edita", password="p", role=self.sales_role, last_name="編集者A"
        )
        self.outsider = User.objects.create_user(
            username="o62_outsider", password="p", role=self.sales_role, last_name="権限外"
        )
        self.retired = User.objects.create_user(
            username="o62_retired", password="p", role=self.sales_role, is_active=False, last_name="退職者"
        )
        self.roleless = User.objects.create_user(
            username="o62_roleless", password="p", role=None, last_name="ロール無"
        )

        # ACL 1: acl_admin=ADMIN, editor_a=EDITOR（outsider なし）
        res_acl1 = AccessListService.create_access_list(
            name="6-2管理ACL1",
            created_by=self.superuser,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.superuser},
                {"order": 2, "permission_level": AclPermissionLevel.ADMIN, "target": self.acl_admin},
                {"order": 3, "permission_level": AclPermissionLevel.EDITOR, "target": self.editor_a},
            ],
            enforce_permissions=False,
        )
        self.acl1 = res_acl1.access_list

        # ACL 2: acl_admin=ADMIN, outsider=VIEWER（editor_a なし）
        res_acl2 = AccessListService.create_access_list(
            name="6-2別ACL2",
            created_by=self.superuser,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.superuser},
                {"order": 2, "permission_level": AclPermissionLevel.ADMIN, "target": self.acl_admin},
                {"order": 3, "permission_level": AclPermissionLevel.VIEWER, "target": self.outsider},
            ],
            enforce_permissions=False,
        )
        self.acl2 = res_acl2.access_list

        # ACL 3: superuser のみが ADMIN（acl_admin なし）、かつ「通常ユーザーとして編集者が0人」用
        # 注意: superuser が有効なので editor_ids には SU が入るため、編集者0人テストには
        # 「VIEWER のみ + ADMIN が非アクティブになる」代わりに、ACL4 に一般ADMIN(acl_admin) だけを入れず
        # VIEWER のみにするため direct DB で AccessListUserRole を 0 editor 状態にして検証する。
        res_acl_zero = AccessListService.create_access_list(
            name="6-2編集者0ACL",
            created_by=self.acl_admin,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.acl_admin},
            ],
            enforce_permissions=False,
        )
        self.acl_zero = res_acl_zero.access_list

        # 各リスト作成
        from deals.models import DealList
        from quotations.models import QuotationList
        from activities.models import ActivityList

        self.dl1 = DealList.objects.create(name="DL1", access_list=self.acl1, created_by=self.superuser)
        self.dl2 = DealList.objects.create(name="DL2", access_list=self.acl2, created_by=self.superuser)
        self.dl_zero = DealList.objects.create(name="DL_ZERO", access_list=self.acl_zero, created_by=self.superuser)
        self.ql1 = QuotationList.objects.create(name="QL1", access_list=self.acl1, created_by=self.superuser)
        self.cl1 = CampaignList.objects.create(name="CL1", access_list=self.acl1, created_by=self.superuser)
        self.al1 = ActivityList.objects.create(name="AL1", access_list=self.acl1, created_by=self.superuser)

        # SU 専用のリスト（acl_admin は見えない）
        self.dl_su_only = create_restricted_deal_list(self.superuser, name="SU専用DL")

        self.company = Company.objects.create(organization="付け替え株式会社")

        # 問題レコード（アーカイブ済みを含む）
        self.deal_empty = create_test_deal(
            name="問題案件_空_アーカイブ",
            deal_list=self.dl1,
            company=self.company,
            owner=None,
            is_archived=True,
            created_by=self.superuser,
        )
        # DealUser に editor_a が既に入っているケース（付け替え時に重複削除されることも確認）
        DealUser.objects.create(deal=self.deal_empty, user=self.editor_a, role=UserRole.SUPPORT, can_edit=True)

        self.deal_retired_dl2 = create_test_deal(
            name="問題案件_退職_DL2",
            deal_list=self.dl2,
            company=self.company,
            owner=self.retired,
            created_by=self.retired,
        )
        self.deal_su_only = create_test_deal(
            name="問題案件_SU専用",
            deal_list=self.dl_su_only,
            company=self.company,
            owner=self.retired,
            created_by=self.retired,
        )
        self.deal_normal = create_test_deal(
            name="正常案件",
            deal_list=self.dl1,
            company=self.company,
            owner=self.editor_a,
            created_by=self.editor_a,
        )

        self.quot_temp = Quotation.objects.create(
            number="Q-PROB-01",
            branch_no=1,
            deal=None,
            quotation_list=self.ql1,
            company=self.company,
            title="仮担当見積（アーカイブ）",
            issued_on=date(2026, 12, 1),
            owner=self.superuser,
            created_by=None,
            is_archived=True,
        )
        self.inv_retired = Invoice.objects.create(
            number="INV-PROB-01",
            deal=None,
            quotation_list=self.ql1,
            company=self.company,
            title="退職請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.retired,
            created_by=self.retired,
        )
        self.camp_retired = create_test_campaign(
            name="退職キャンペーン",
            campaign_list=self.cl1,
            owner=self.retired,
            created_by=self.retired,
            is_archived=True,
        )
        self.act_retired = create_test_activity(
            title="退職活動",
            activity_list=self.al1,
            activity_type=ActivityType.EMAIL,
            occurred_at=timezone.now(),
            owner=self.retired,
            created_by=self.retired,
            user=self.retired,
            is_archived=True,
        )
        self.orig_retired = OriginalImage.objects.create(
            user=self.retired,
            owner=self.retired,
            status=OriginalImage.STATUS_PENDING,
        )
        self.list_url = reverse("permissions:owner_migration_list")
        self.confirm_url = reverse("permissions:owner_migration_confirm")

    def test_visibility_scoping_sidebar_and_archived_records(self):
        # 権限外ユーザー（outsider）は 403、サイドバーに出ない
        c_out = Client()
        c_out.force_login(self.outsider)
        self.assertEqual(c_out.get(self.list_url).status_code, 403)
        self.assertEqual(
            c_out.post(self.confirm_url, {"selected_tokens": [f"deal:{self.deal_empty.pk}"], "new_owner": str(self.editor_a.pk)}).status_code,
            403,
        )
        self.assertNotContains(c_out.get(reverse("home")), "担当者移行確認")

        # ACL管理者（acl_admin）は 200 で自分が管理するリストの問題レコードのみ見え、
        # SU専用案件・元画像・正常案件は見えない。アーカイブ済みは状態表示付きで見える
        c_adm = Client()
        c_adm.force_login(self.acl_admin)
        resp = c_adm.get(self.list_url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("担当者移行確認", html)
        self.assertIn("問題案件_空_アーカイブ", html)
        self.assertIn("アーカイブ", html)
        self.assertIn("仮担当見積（アーカイブ）", html)
        self.assertIn("退職請求", html)
        self.assertIn("退職キャンペーン", html)
        self.assertIn("退職活動", html)
        self.assertNotIn("問題案件_SU専用", html)
        self.assertNotIn(str(self.orig_retired.pk)[:8], html)
        self.assertNotIn("正常案件", html)

        # スーパーユーザーは元画像と SU 専用案件も含め全件見え、ロールなしユーザーも見える
        c_su = Client()
        c_su.force_login(self.superuser)
        resp_su = c_su.get(self.list_url)
        self.assertEqual(resp_su.status_code, 200)
        html_su = resp_su.content.decode("utf-8")
        self.assertIn("問題案件_SU専用", html_su)
        self.assertIn(str(self.orig_retired.pk)[:8], html_su)
        self.assertIn("o62_roleless", html_su)

        # 退職済み owner レコードは一般ユーザーには許可されない / アクティブ owner の有効元画像は本人のみ可
        orig_active = OriginalImage.objects.create(
            user=self.outsider, owner=self.outsider, status=OriginalImage.STATUS_PENDING
        )
        self.assertFalse(
            _can_user_reassign_raw(
                self.acl_admin,
                kind="original_image",
                owner_id=orig_active.owner_id,
                owner_is_active=True,
                effective_acl_id=None,
                admin_acl_ids={self.acl1.pk},
            )
        )
        self.assertTrue(
            _can_user_reassign_raw(
                self.outsider,
                kind="original_image",
                owner_id=orig_active.owner_id,
                owner_is_active=True,
                effective_acl_id=None,
                admin_acl_ids=set(),
            )
        )

    def test_zero_editor_list_blocks_execution(self):
        deal_zero = create_test_deal(
            name="編集者0案件",
            deal_list=self.dl_zero,
            company=self.company,
            owner=None,
            created_by=self.superuser,
        )
        # テスト用に ACL ゼロリストのロールキャッシュを空（0 editor）にする
        AccessListUserRole.objects.filter(access_list=self.acl_zero).delete()

        c_su = Client()
        c_su.force_login(self.superuser)
        resp = c_su.post(
            self.confirm_url,
            {
                "selected_tokens": [f"deal:{deal_zero.pk}"],
                "new_owner": str(self.editor_a.pk),
            },
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("先にACLに編集者を追加してください", html)
        self.assertNotIn("担当者を付け替える</button>", html)

        # 直接 confirm=1 を POST しても拒否される
        resp_post = c_su.post(
            self.confirm_url,
            {
                "selected_tokens": [f"deal:{deal_zero.pk}"],
                "new_owner": str(self.editor_a.pk),
                "confirm": "1",
            },
        )
        self.assertEqual(resp_post.status_code, 200)
        deal_zero.refresh_from_db()
        self.assertIsNone(deal_zero.owner_id)

    def test_bulk_reassign_excludes_ineligible_warns_and_executes_with_single_actionlog(self):
        c_adm = Client()
        c_adm.force_login(self.acl_admin)

        tokens = [
            f"deal:{self.deal_empty.pk}",
            f"deal:{self.deal_retired_dl2.pk}",  # editor_a は DL2 で編集者ではない → 除外対象
            f"quotation:{self.quot_temp.pk}",
            f"invoice:{self.inv_retired.pk}",
            f"campaign:{self.camp_retired.pk}",
            f"activity:{self.act_retired.pk}",
        ]

        # 1. 確認画面：DL2 案件だけ警告除外（1件）、残り5件が実行対象、戻るが2箇所に出る
        resp_confirm = c_adm.post(
            self.confirm_url,
            {
                "selected_tokens": tokens,
                "new_owner": str(self.editor_a.pk),
            },
        )
        self.assertEqual(resp_confirm.status_code, 200)
        html = resp_confirm.content.decode("utf-8")
        self.assertIn("以下の 1 件は対象から外れます", html)
        self.assertIn("問題案件_退職_DL2", html)
        self.assertIn("付け替えを実行するレコード（5 件）", html)
        self.assertIn("担当者を付け替える", html)
        self.assertGreaterEqual(html.count("戻る"), 2)

        # ACL管理者が SU 専用案件を混ぜて POST したら 403
        self.assertEqual(
            c_adm.post(
                self.confirm_url,
                {
                    "selected_tokens": [f"deal:{self.deal_su_only.pk}"],
                    "new_owner": str(self.editor_a.pk),
                    "confirm": "1",
                },
            ).status_code,
            403,
        )

        # 2. 確定実行（1トランザクション・集約 ActionLog 1件）
        before_logs = ActionLog.objects.filter(action="bulk_owner_changed").count()
        resp_exec = c_adm.post(
            self.confirm_url,
            {
                "selected_tokens": tokens,
                "new_owner": str(self.editor_a.pk),
                "confirm": "1",
            },
        )
        self.assertEqual(resp_exec.status_code, 302)

        for obj in (self.deal_empty, self.quot_temp, self.inv_retired, self.camp_retired, self.act_retired):
            obj.refresh_from_db()
            self.assertEqual(obj.owner, self.editor_a)

        # DealUser 重複は解消され、DL2 案件は変わらず retired のまま
        self.assertFalse(
            DealUser.objects.filter(deal=self.deal_empty, user=self.editor_a).exists()
        )
        self.deal_retired_dl2.refresh_from_db()
        self.assertEqual(self.deal_retired_dl2.owner, self.retired)

        # ActionLog 1件に集約
        self.assertEqual(ActionLog.objects.filter(action="bulk_owner_changed").count(), before_logs + 1)
        log = ActionLog.objects.filter(action="bulk_owner_changed").order_by("-created_at").first()
        self.assertEqual(log.data["total_count"], 5)
        self.assertEqual(log.data["excluded_count"], 1)

        # 付け替え後の問題一覧からは 5 件とも消える（仮担当だった quot_temp も消える）
        remaining_tokens = {item.token for item in list_problematic_owner_items(self.acl_admin)}
        self.assertEqual(remaining_tokens, {f"deal:{self.deal_retired_dl2.pk}"})

        # 3. スーパーユーザーによる元画像の退職担当者付け替え
        c_su = Client()
        c_su.force_login(self.superuser)
        resp_oi = c_su.post(
            self.confirm_url,
            {
                "selected_tokens": [f"original_image:{self.orig_retired.pk}"],
                "new_owner": str(self.editor_a.pk),
                "confirm": "1",
            },
        )
        self.assertEqual(resp_oi.status_code, 302)
        self.orig_retired.refresh_from_db()
        self.assertEqual(self.orig_retired.owner, self.editor_a)

    def test_roleless_user_excluded_from_candidates_and_rejected_on_submit(self):
        # フォーム選択肢: ロールなし有効非SU（self.roleless）は含まれず、
        # ロールあり有効ユーザー（self.editor_a）とロールなしSU（self.superuser）は含まれる
        form = BulkOwnerReassignSelectForm()
        candidate_ids = set(form.fields["new_owner"].queryset.values_list("pk", flat=True))
        self.assertNotIn(self.roleless.pk, candidate_ids)
        self.assertNotIn(self.retired.pk, candidate_ids)
        self.assertIn(self.editor_a.pk, candidate_ids)
        self.assertIn(self.superuser.pk, candidate_ids)

        c_su = Client()
        c_su.force_login(self.superuser)
        resp_get = c_su.get(self.list_url)
        self.assertEqual(resp_get.status_code, 200)
        # select の候補（option）に self.roleless が入らない（警告表自体には表示される）
        form_qs_ids = set(
            resp_get.context["form"].fields["new_owner"].queryset.values_list("pk", flat=True)
        )
        self.assertNotIn(self.roleless.pk, form_qs_ids)

        # 直接 POST（確認画面・確定実行の両方）でロールなしユーザーを指定しても拒否される
        for extra in ({}, {"confirm": "1"}):
            payload = {
                "selected_tokens": [f"deal:{self.deal_empty.pk}"],
                "new_owner": str(self.roleless.pk),
                **extra,
            }
            resp = c_su.post(self.confirm_url, payload)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "ロールが設定された有効なユーザーを選択してください")
            self.deal_empty.refresh_from_db()
            self.assertIsNone(self.deal_empty.owner_id)

        # サービス層直接呼び出しも拒否される（スーパーユーザーは拒否されない）
        with self.assertRaises(ValidationError):
            build_bulk_reassign_plan(
                operator=self.superuser,
                tokens=[f"deal:{self.deal_empty.pk}"],
                new_owner=self.roleless,
            )
        with self.assertRaises(ValidationError):
            execute_bulk_reassign(
                operator=self.superuser,
                tokens=[f"deal:{self.deal_empty.pk}"],
                new_owner=self.roleless,
            )

        plan_su = build_bulk_reassign_plan(
            operator=self.superuser,
            tokens=[f"deal:{self.deal_empty.pk}"],
            new_owner=self.superuser,
        )
        self.assertEqual(len(plan_su.valid_items), 1)

    def test_confirm_back_preserves_selection_and_post_exec_back_does_not_loop(self):
        """確認画面の「戻る」で選択と付け替え先を保持し、完了後の「戻る」は親画面に戻る（A5）。"""
        from back_navigator.back_navigator import BackNavigator

        c_su = Client()
        c_su.force_login(self.superuser)

        # 1. Home から遷移した想定で一覧を開く
        home_url = reverse("home")
        list_with_parent = f"{self.list_url}?kind=deal&" + BackNavigator(
            c_su.get(home_url).wsgi_request
        )._calc_encode_stack(
            [{"title": "ホーム", "url": home_url, "view_name": "home", "view_kwargs": {}}]
        )
        # BackNavigator で正規に back_stack 付き URL を組み立てる
        req = c_su.get(self.list_url).wsgi_request
        bn = BackNavigator(req)
        stack_param = bn._calc_encode_stack(
            [{"title": "ホーム", "url": home_url, "view_name": "home", "view_kwargs": {}}]
        )
        resp_list = c_su.get(f"{self.list_url}?kind=deal&back_stack={stack_param}")
        self.assertEqual(resp_list.status_code, 200)
        confirm_action_stack = resp_list.context["back"]._encode_stack()

        tokens = [f"deal:{self.deal_empty.pk}"]
        resp_confirm = c_su.post(
            f"{self.confirm_url}?back_stack={confirm_action_stack}",
            {"selected_tokens": tokens, "new_owner": str(self.editor_a.pk)},
        )
        self.assertEqual(resp_confirm.status_code, 200)
        restore_url = resp_confirm.context["list_restore_url"]
        self.assertIn("kind=deal", restore_url)
        self.assertIn("restore=1", restore_url)
        confirm_html = resp_confirm.content.decode("utf-8")
        self.assertEqual(confirm_html.count(">戻る</a>"), 2)
        self.assertNotIn("owner-migration-back-form", confirm_html)

        # 確認画面の「戻る」GET リンク遷移 → 選択チェックと新担当者が維持される（1回消費）
        resp_back = c_su.get(restore_url)
        self.assertEqual(resp_back.status_code, 200)
        self.assertEqual(resp_back.context["selected_tokens"], set(tokens))
        self.assertEqual(
            str(resp_back.context["form"].initial.get("new_owner")),
            str(self.editor_a.pk),
        )
        self.assertEqual(resp_back.context["back"].back_url, home_url)

        # 実行確定後のリダイレクト先では「戻る」が親画面（ホーム）を指し自画面ループしない
        resp_exec = c_su.post(
            f"{self.confirm_url}?back_stack={confirm_action_stack}",
            {
                "selected_tokens": tokens,
                "new_owner": str(self.editor_a.pk),
                "confirm": "1",
            },
            follow=True,
        )
        self.assertEqual(resp_exec.status_code, 200)
        self.assertEqual(resp_exec.context["back"].back_url, home_url)
