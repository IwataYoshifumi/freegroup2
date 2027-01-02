"""ACL 4-3（帳票アクセス権の選び直し・連動戻し・確認画面・紐づけ・QuotationListPreference）テスト。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import json

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse

from accounts.models import Department, Role
from actionlogs.models import ActionLog
from companies.models import Company
from deals.models import Deal, DealList, DealUser, Stage, UserRole
from permissions.list_pref_services import (
    hidden_list_ids,
    save_list_colors,
    toggle_list_visibility,
)
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from quotations.models import (
    BankAccount,
    BankAccountType,
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationList,
    QuotationListPreference,
    QuotationStatus,
    TaxCategory,
)
from quotations.permissions import (
    can_change_invoice_access_right,
    can_change_quotation_access_right,
    can_view_invoice,
    can_view_quotation,
    visible_invoices_for,
    visible_quotations_for,
)
from quotations.services import (
    add_quotation_item,
    change_invoice_access_right,
    change_quotation_access_right,
    compute_document_access_diff,
    copy_quotation,
    create_invoice,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    link_invoice_to_deal,
    link_quotation_to_deal,
    register_internal_quotation_order,
    set_invoice_archived,
    set_quotation_archived,
)

User = get_user_model()


def _create_acl(*, name: str, admin_user, editors=(), viewers=()) -> AccessList:
    entries = [
        {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": admin_user}
    ]
    order = 2
    for u in editors:
        entries.append(
            {"order": order, "permission_level": AclPermissionLevel.EDITOR, "target": u}
        )
        order += 1
    for u in viewers:
        entries.append(
            {"order": order, "permission_level": AclPermissionLevel.VIEWER, "target": u}
        )
        order += 1
    return AccessListService.create_access_list(
        name=name,
        created_by=admin_user,
        entries=entries,
        enforce_permissions=False,
    ).access_list


class AclFourThreeTests(TestCase):
    """4-3 の機能要件・画面・権限・確認画面・表示設定テスト。"""

    @classmethod
    def setUpTestData(cls):
        sales_role = Role.objects.get(code="sales")
        viewer_role = Role.objects.get(code="viewer")

        cls.dept_sales = Department.objects.create(name="第一営業部")
        cls.dept_acct = Department.objects.create(name="経理総務部")

        cls.superuser = User.objects.create_superuser(
            username="acl43_su", email="", password="pw"
        )
        cls.user_a = User.objects.create_user(
            username="acl43_a",
            password="pw",
            role=sales_role,
            department=cls.dept_sales,
            last_name="鈴木",
            first_name="一郎",
        )
        cls.user_a.groups.set(sales_role.default_groups.all())

        cls.deal_viewer_only = User.objects.create_user(
            username="acl43_deal_view",
            password="pw",
            role=viewer_role,
            department=cls.dept_sales,
            last_name="佐藤",
            first_name="花子",
        )
        cls.deal_viewer_only.groups.set(viewer_role.default_groups.all())

        cls.ql_only_user = User.objects.create_user(
            username="acl43_ql_only",
            password="pw",
            role=sales_role,
            department=cls.dept_acct,
            last_name="高橋",
            first_name="健二",
        )
        cls.ql_only_user.groups.set(sales_role.default_groups.all())

        # finalize 権限を持たない編集者（sales の既定で finalize を持つ場合は調整）
        cls.no_finalize_user = User.objects.create_user(
            username="acl43_no_fin",
            password="pw",
            role=viewer_role,
            department=cls.dept_sales,
        )
        from django.contrib.auth.models import Permission

        for app_label, codename in (
            ("deals", "view_deal"),
            ("deals", "change_deal"),
            ("quotations", "view_quotation"),
            ("quotations", "change_quotation"),
            ("quotations", "view_invoice"),
            ("quotations", "change_invoice"),
        ):
            cls.no_finalize_user.user_permissions.add(
                Permission.objects.get(
                    content_type__app_label=app_label, codename=codename
                )
            )

        cls.deal_participant = User.objects.create_user(
            username="acl43_participant",
            password="pw",
            role=viewer_role,
            department=cls.dept_sales,
            last_name="田中",
            first_name="美咲",
        )
        cls.deal_participant.groups.set(viewer_role.default_groups.all())

        cls.company = Company.objects.create(organization="4-3検証株式会社")
        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.bank = BankAccount.objects.create(
            bank_name="みずほ43銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="7654321",
            account_holder="カ）ヨンサン",
            is_default=True,
            is_active=True,
        )

        # ACL / DealList / QuotationList
        cls.acl_deal = _create_acl(
            name="ACL43_案件用",
            admin_user=cls.user_a,
            editors=[cls.no_finalize_user],
            viewers=[cls.deal_viewer_only],
        )
        cls.dl_a = DealList.objects.create(
            name="43営業案件リスト",
            access_list=cls.acl_deal,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=cls.user_a,
        )
        cls.deal_a = Deal.objects.create(
            name="43大型導入案件",
            deal_list=cls.dl_a,
            company=cls.company,
            owner=cls.user_a,
        )
        DealUser.objects.create(
            deal=cls.deal_a,
            user=cls.deal_participant,
            role=UserRole.SUPPORT,
        )

        cls.acl_deal_other = _create_acl(
            name="ACL43_別案件用",
            admin_user=cls.user_a,
        )
        cls.dl_other = DealList.objects.create(
            name="43別営業案件リスト",
            access_list=cls.acl_deal_other,
            edit_scope=DealList.EditScope.ALL_EDITORS,
            created_by=cls.user_a,
        )
        cls.deal_other = Deal.objects.create(
            name="43別案件",
            deal_list=cls.dl_other,
            company=cls.company,
            owner=cls.user_a,
        )

        cls.acl_ql_1 = _create_acl(
            name="ACL43_見積1",
            admin_user=cls.user_a,
            editors=[cls.ql_only_user, cls.no_finalize_user],
        )
        cls.ql_1 = QuotationList.objects.create(
            name="43限定見積リスト1",
            access_list=cls.acl_ql_1,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            created_by=cls.user_a,
        )

        cls.acl_ql_2 = _create_acl(
            name="ACL43_見積2",
            admin_user=cls.user_a,
            editors=[cls.ql_only_user],
        )
        cls.ql_2 = QuotationList.objects.create(
            name="43限定見積リスト2",
            access_list=cls.acl_ql_2,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            created_by=cls.user_a,
        )

        # creator_only リスト（user_a は EDITOR、owner は su → user_a が選ぶと自分が編集不可になる）
        cls.acl_creator_only = _create_acl(
            name="ACL43_作成者のみ",
            admin_user=cls.superuser,
            editors=[cls.user_a],
        )
        cls.ql_creator_only = QuotationList.objects.create(
            name="43作成者限定リスト",
            access_list=cls.acl_creator_only,
            edit_scope=QuotationList.EditScope.CREATOR_ONLY,
            created_by=cls.superuser,
        )

        cls.ql_disabled = QuotationList.objects.create(
            name="43無効見積リスト",
            access_list=cls.acl_ql_1,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            is_disabled=True,
            created_by=cls.user_a,
        )

    def _add_detail_item(self, doc, is_quotation=True):
        if is_quotation:
            add_quotation_item(
                doc,
                self.superuser,
                item_type=DocumentItemType.DETAIL,
                name="導入費",
                quantity=Decimal("1"),
                unit_price=Decimal("50000"),
                tax_category=self.tax10,
            )

    def test_access_right_permissions_status_archived_and_self_lockout(self):
        q = create_quotation(
            self.user_a,
            deal=self.deal_a,
            company=self.company,
            title="権限確認見積",
        )
        self._add_detail_item(q)

        # 案件編集可+帳票編集可なら可、閲覧のみは不可、見積リストしか触れない人も案件ありなら不可
        self.assertTrue(can_change_quotation_access_right(self.user_a, q))
        self.assertFalse(can_change_quotation_access_right(self.deal_viewer_only, q))
        self.assertFalse(can_change_quotation_access_right(self.ql_only_user, q))
        self.assertTrue(can_change_quotation_access_right(self.no_finalize_user, q))

        # 確定後は finalize 権限も必須
        q = finalize_quotation(q, self.user_a)
        self.assertFalse(can_change_quotation_access_right(self.no_finalize_user, q))
        self.assertTrue(can_change_quotation_access_right(self.user_a, q))

        # 請求書も同様
        inv = create_invoice(
            self.user_a,
            deal=self.deal_a,
            company=self.company,
            title="権限確認請求",
        )
        from quotations.services import add_invoice_item

        add_invoice_item(
            inv,
            self.user_a,
            item_type=DocumentItemType.DETAIL,
            name="費用",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        self.assertTrue(can_change_invoice_access_right(self.no_finalize_user, inv))
        inv = finalize_invoice(inv, self.user_a)
        self.assertFalse(can_change_invoice_access_right(self.no_finalize_user, inv))

        # アーカイブ済みは拒否
        q = set_quotation_archived(q, self.user_a, archived=True)
        self.assertFalse(can_change_quotation_access_right(self.user_a, q))
        with self.assertRaises(ValidationError):
            change_quotation_access_right(
                q, self.user_a, target_quotation_list=self.ql_1
            )

        # owner が他人（superuser）で、自分が EDITOR しかない CREATOR_ONLY リストへの変更は拒否（自己ロックアウト防止）
        q_owned_by_su = create_quotation(
            self.superuser,
            deal=self.deal_a,
            company=self.company,
            title="他人owner見積",
            owner=self.superuser,
        )
        with self.assertRaises(PermissionDenied):
            change_quotation_access_right(
                q_owned_by_su, self.user_a, target_quotation_list=self.ql_creator_only
            )

        # 無効リストも拒否
        with self.assertRaises(ValidationError):
            change_quotation_access_right(
                q_owned_by_su, self.user_a, target_quotation_list=self.ql_disabled
            )

        # 案件なし帳票からの「案件に連動」は拒否
        inv_no_deal = create_invoice(
            self.user_a,
            deal=None,
            quotation_list=self.ql_1,
            company=self.company,
            title="案件なし請求",
        )
        with self.assertRaises(ValidationError):
            change_invoice_access_right(
                inv_no_deal, self.user_a, target_quotation_list=None
            )

    def test_diff_and_access_right_flow_confirm_execute_and_action_logs(self):
        # deal_viewer_only が作成者（created_by）で、owner=user_a の見積
        q = create_quotation(
            self.user_a,
            deal=self.deal_a,
            company=self.company,
            title="確認画面見積",
            owner=self.user_a,
        )
        Quotation.objects.filter(pk=q.pk).update(created_by=self.deal_viewer_only)
        q.refresh_from_db()
        # 作成者が閲覧特例で落ちないこと、deal_participant が失い、ql_only_user が得ること
        diff = compute_document_access_diff(
            deal=self.deal_a,
            current_quotation_list=None,
            target_quotation_list=self.ql_1,
            created_by_id=q.created_by_id,
        )
        lost_usernames = {r.username for r in diff.lost_viewers}
        gained_usernames = {r.username for r in diff.gained_viewers}
        self.assertIn(self.deal_participant.username, lost_usernames)
        self.assertNotIn(self.deal_viewer_only.username, lost_usernames)
        self.assertEqual(gained_usernames, {self.ql_only_user.username})

        self.client.force_login(self.user_a)
        access_url = reverse("quotations:quotation_access_right", kwargs={"pk": q.pk})

        # 選択画面の注記表示確認、ヘッダ編集・その他メニューにないこと
        detail_res = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        )
        self.assertContains(detail_res, access_url)
        self.assertNotContains(self.client.get(reverse("quotations:quotation_edit", kwargs={"pk": q.pk})), "new_quotation_list")

        select_res = self.client.get(access_url)
        self.assertContains(select_res, "案件と別のアクセス権になります")

        # 選択 → 確認画面リダイレクト
        post_select = self.client.post(
            access_url,
            {"step": "select", "quotation_list": str(self.ql_1.pk)},
        )
        self.assertEqual(post_select.status_code, 302)
        confirm_res = self.client.get(post_select["Location"])
        self.assertEqual(confirm_res.status_code, 200)
        self.assertContains(confirm_res, "作成者の閲覧特例")
        self.assertContains(confirm_res, self.deal_participant.display_name)
        self.assertContains(confirm_res, self.ql_only_user.display_name)
        self.assertNotContains(confirm_res, self.deal_viewer_only.display_name)

        # 実行（detach）→ DB・ActionLog・詳細の帯・履歴確認
        exec_res = self.client.post(
            access_url,
            {"step": "execute", "target": str(self.ql_1.pk)},
        )
        self.assertEqual(exec_res.status_code, 302)
        q.refresh_from_db()
        self.assertEqual(q.quotation_list_id, self.ql_1.pk)

        log_detach = ActionLog.objects.filter(
            object_id=str(q.pk), action="quotation_list_changed"
        ).order_by("-created_at").first()
        self.assertIsNotNone(log_detach)
        self.assertEqual(log_detach.data["kind"], "detach")
        self.assertIsNone(log_detach.data["from_quotation_list_id"])
        self.assertEqual(log_detach.data["to_quotation_list_id"], str(self.ql_1.pk))

        detail_after = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        )
        self.assertContains(detail_after, "案件と別のアクセス権です")
        self.assertContains(detail_after, "案件に連動へ戻す")
        self.assertContains(detail_after, "アクセス権を変更")

        # reselect（ql_1 -> ql_2）
        self.client.post(
            access_url,
            {"step": "execute", "target": str(self.ql_2.pk)},
        )
        log_reselect = ActionLog.objects.filter(
            object_id=str(q.pk), action="quotation_list_changed"
        ).order_by("-created_at").first()
        self.assertEqual(log_reselect.data["kind"], "reselect")

        # 帯リンクから連動へ戻す（confirm画面は逆向き → 実行 relink）
        relink_confirm = self.client.get(access_url + "?confirm=1&target=relink")
        self.assertEqual(relink_confirm.status_code, 200)
        self.assertContains(relink_confirm, self.ql_only_user.display_name)
        self.assertContains(relink_confirm, self.deal_participant.display_name)

        self.client.post(access_url, {"step": "execute", "target": "relink"})
        q.refresh_from_db()
        self.assertIsNone(q.quotation_list_id)
        log_relink = ActionLog.objects.filter(
            object_id=str(q.pk), action="quotation_list_changed"
        ).order_by("-created_at").first()
        self.assertEqual(log_relink.data["kind"], "relink")

    def test_confirm_pagination_with_many_users(self):
        # 31名以上の差分でページ分割されること
        extra_users = [
            User.objects.create_user(username=f"acl43_bulk_{i}", password="pw")
            for i in range(35)
        ]
        bulk_acl = _create_acl(
            name="ACL43_大人数",
            admin_user=self.user_a,
            viewers=extra_users,
        )
        bulk_ql = QuotationList.objects.create(
            name="43大人数リスト",
            access_list=bulk_acl,
            edit_scope=QuotationList.EditScope.ALL_EDITORS,
            created_by=self.user_a,
        )
        q = create_quotation(
            self.user_a, deal=self.deal_a, company=self.company, title="ページ分割確認"
        )
        self.client.force_login(self.user_a)
        access_url = reverse("quotations:quotation_access_right", kwargs={"pk": q.pk})
        p1 = self.client.get(
            access_url,
            {"confirm": "1", "target": str(bulk_ql.pk), "from": "select"},
        )
        self.assertEqual(p1.status_code, 200)
        self.assertContains(p1, "1 / 2")
        p2 = self.client.get(
            access_url,
            {
                "confirm": "1",
                "target": str(bulk_ql.pk),
                "from": "select",
                "page_gained": "2",
            },
        )
        self.assertContains(p2, "2 / 2")

    def test_wizard_creation_confirm_rules_and_copy(self):
        self.client.force_login(self.user_a)

        # 1. 案件あり見積作成: 見積リストを選ぶと確認画面を通る
        self.client.get(
            reverse("quotations:quotation_create"),
            {"deal_id": str(self.deal_a.pk)},
        )
        step3_url = reverse("quotations:quotation_create_step3")
        post_select = self.client.post(
            step3_url,
            {
                "wizard_action": "create",
                "quotation_list": str(self.ql_1.pk),
                "title": "確認画面経由作成見積",
                "issued_on": "2026-12-20",
                "currency": "JPY",
            },
        )
        self.assertEqual(post_select.status_code, 302)
        self.assertIn("confirm=1", post_select["Location"])

        confirm_get = self.client.get(post_select["Location"])
        self.assertEqual(confirm_get.status_code, 200)
        self.assertContains(confirm_get, "この内容で見積書を作成する")
        self.assertContains(confirm_get, "確認画面経由作成見積")

        exec_res = self.client.post(
            step3_url,
            {"wizard_action": "confirm_create"},
        )
        self.assertEqual(exec_res.status_code, 302)
        created_q = Quotation.objects.get(title="確認画面経由作成見積")
        self.assertEqual(created_q.quotation_list_id, self.ql_1.pk)

        # 2. 受注見積からの請求書作成:
        # 初期値(ql_1)のままなら確認画面を通さず即作成、別リスト(ql_2)へ変えたら確認画面を通す
        self._add_detail_item(created_q)
        created_q = finalize_quotation(created_q, self.user_a)
        created_q = register_internal_quotation_order(
            created_q, self.user_a, order_channel="email"
        ).quotation

        self.client.get(
            reverse("quotations:invoice_create"),
            {"quotation_id": str(created_q.pk)},
        )
        inv_step2 = reverse("quotations:invoice_create_step2")
        res_same = self.client.post(
            inv_step2,
            {
                "wizard_action": "create",
                "quotation_list": str(self.ql_1.pk),
                "copy_mode": "all",
                "title": "初期値引継請求",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "2027-01-31",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
            },
        )
        self.assertEqual(res_same.status_code, 302)
        self.assertNotIn("confirm=1", res_same["Location"])
        inv_same = Invoice.objects.get(title="初期値引継請求")
        self.assertEqual(inv_same.quotation_list_id, self.ql_1.pk)

        # 別リスト ql_2 を新規選択 → 確認画面を通す
        self.client.get(
            reverse("quotations:invoice_create"),
            {"quotation_id": str(created_q.pk)},
        )
        res_changed = self.client.post(
            inv_step2,
            {
                "wizard_action": "create",
                "quotation_list": str(self.ql_2.pk),
                "copy_mode": "all",
                "title": "別リスト変更請求",
                "issued_on": "2026-12-20",
                "transaction_on": "2026-12-20",
                "due_on": "2027-01-31",
                "bank_accounts": [str(self.bank.pk)],
                "currency": "JPY",
            },
        )
        self.assertEqual(res_changed.status_code, 302)
        self.assertIn("confirm=1", res_changed["Location"])
        res_inv_exec = self.client.post(inv_step2, {"wizard_action": "confirm_create"})
        self.assertEqual(res_inv_exec.status_code, 302)
        self.assertEqual(
            Invoice.objects.get(title="別リスト変更請求").quotation_list_id,
            self.ql_2.pk,
        )

        # 3. 複製画面：案件ありなら選択欄を出さず連動になる
        copy_url = reverse("quotations:quotation_copy", kwargs={"pk": created_q.pk})
        copy_get = self.client.get(copy_url)
        self.assertNotIn("quotation_list", copy_get.context["form"].fields)
        self.client.post(copy_url, {"target_deal": str(self.deal_a.pk)})
        copied = Quotation.objects.filter(deal=self.deal_a).exclude(pk=created_q.pk).latest("created_at")
        self.assertIsNone(copied.quotation_list_id)

    def test_link_deal_reassign_deal_and_deal_reassign_list_warnings(self):
        self.client.force_login(self.user_a)

        # 1. 案件なし→紐づけ: 初期値は link_deal、link_deal で連動化 + 2件ログ、keep_list でリスト保持
        q1 = create_quotation(
            self.user_a,
            deal=None,
            quotation_list=self.ql_1,
            company=self.company,
            title="紐づけ連動見積",
        )
        link_url = reverse("quotations:quotation_link_deal", kwargs={"pk": q1.pk})
        link_get = self.client.get(link_url)
        self.assertEqual(link_get.context["form"].initial.get("access_mode"), "link_deal")
        self.assertContains(link_get, "閲覧・編集範囲が変わります")

        self.client.post(
            link_url,
            {"deal": str(self.deal_a.pk), "access_mode": "link_deal"},
        )
        q1.refresh_from_db()
        self.assertEqual(q1.deal_id, self.deal_a.pk)
        self.assertIsNone(q1.quotation_list_id)
        self.assertTrue(
            ActionLog.objects.filter(
                object_id=str(q1.pk), action="quotation_deal_linked"
            ).exists()
        )
        log_relink = ActionLog.objects.filter(
            object_id=str(q1.pk), action="quotation_list_changed"
        ).first()
        self.assertIsNotNone(log_relink)
        self.assertEqual(log_relink.data["kind"], "relink")

        inv_keep = create_invoice(
            self.user_a,
            deal=None,
            quotation_list=self.ql_1,
            company=self.company,
            title="紐づけ保持請求",
        )
        inv_link_url = reverse("quotations:invoice_link_deal", kwargs={"pk": inv_keep.pk})
        self.client.post(
            inv_link_url,
            {"deal": str(self.deal_a.pk), "access_mode": "keep_list"},
        )
        inv_keep.refresh_from_db()
        self.assertEqual(inv_keep.deal_id, self.deal_a.pk)
        self.assertEqual(inv_keep.quotation_list_id, self.ql_1.pk)

        # 2. 案件付け替え画面の警告（連動 vs 個別リスト）
        r1 = self.client.get(
            reverse("quotations:quotation_reassign_deal", kwargs={"pk": q1.pk})
        )
        self.assertContains(r1, "新しい案件のアクセス権に追従し")
        r2 = self.client.get(
            reverse("quotations:invoice_reassign_deal", kwargs={"pk": inv_keep.pk})
        )
        self.assertContains(r2, "案件を付け替えてもアクセス権は変わりません")

        # 3. 案件リスト付け替え画面の件数表示（アーカイブ含む／0件は非表示）
        q_arch = create_quotation(
            self.user_a,
            deal=self.deal_a,
            quotation_list=self.ql_1,
            company=self.company,
            title="非連動アーカイブ見積",
        )
        set_quotation_archived(q_arch, self.user_a, archived=True)

        self.user_a.user_permissions.add(
            __import__("django.contrib.auth.models", fromlist=["Permission"]).Permission.objects.get(
                content_type__app_label="deals", codename="change_deallist"
            )
        )
        self.client.force_login(self.user_a)
        res_deal_a = self.client.get(
            reverse("deals:deal_reassign_list_modal", kwargs={"pk": self.deal_a.pk})
        )
        # inv_keep + q_arch = 2件（見積1・請求1）
        self.assertContains(res_deal_a, "案件に連動していない帳票が 2 件あります")

        res_deal_other = self.client.get(
            reverse("deals:deal_reassign_list_modal", kwargs={"pk": self.deal_other.pk})
        )
        self.assertNotContains(res_deal_other, "案件に連動していない帳票が")

    def test_quotation_list_preferences_colors_hidden_and_permissions_untouched(self):
        # 1. リスト表示設定一覧に見積リストカードが出る・保存と権限検証
        self.client.force_login(self.user_a)
        pref_index = self.client.get(reverse("permissions:list_pref_index"))
        self.assertEqual(pref_index.status_code, 200)
        self.assertContains(pref_index, "見積リスト")
        self.assertContains(pref_index, self.ql_1.name)

        color_url = reverse(
            "permissions:quotation_list_pref_colors",
            kwargs={"list_pk": self.ql_1.pk},
        )
        color_res = self.client.post(
            color_url,
            {"background_color": "#ffeedd", "text_color": "#112233"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(color_res.status_code, 200)
        pref = QuotationListPreference.objects.get(
            user=self.user_a, quotation_list=self.ql_1
        )
        self.assertEqual(pref.background_color, "#ffeedd")
        self.assertFalse(pref.is_hidden)

        # UniqueConstraint
        from django.db import transaction

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                QuotationListPreference.objects.create(
                    user=self.user_a, quotation_list=self.ql_1
                )

        # 閲覧権限のない見積リストの設定変更は拒否（404）
        self.client.force_login(self.ql_only_user)
        forbid_url = reverse(
            "permissions:quotation_list_pref_colors",
            kwargs={"list_pk": self.ql_creator_only.pk},
        )
        self.assertEqual(
            self.client.post(forbid_url, {"background_color": "#ffffff"}).status_code,
            404,
        )

        # 2. 実効リストでの非表示と色（見積書・請求書一覧）＆「案件と別」印＆権限無影響
        self.client.force_login(self.user_a)
        q_linked = create_quotation(
            self.user_a, deal=self.deal_a, company=self.company, title="連動一覧表示見積"
        )
        q_split = create_quotation(
            self.user_a,
            deal=self.deal_a,
            quotation_list=self.ql_1,
            company=self.company,
            title="個別一覧表示見積",
        )
        inv_linked = create_invoice(
            self.user_a, deal=self.deal_a, company=self.company, title="連動一覧表示請求"
        )

        # dl_a（連動実効リスト）を非表示にし、ql_1 は表示のまま色設定 → 連動帳票だけ一覧から外れ、詳細や権限には影響しない
        toggle_list_visibility(user=self.user_a, kind="deal_list", target_list=self.dl_a)
        q_list_url = reverse("quotations:quotation_list")
        res_q_hidden = self.client.get(q_list_url)
        self.assertNotContains(res_q_hidden, "連動一覧表示見積")
        self.assertContains(res_q_hidden, "個別一覧表示見積")
        self.assertContains(res_q_hidden, "#ffeedd")
        self.assertContains(res_q_hidden, "案件と別")

        res_q_included = self.client.get(q_list_url + "?include_hidden=1")
        self.assertContains(res_q_included, "連動一覧表示見積")
        self.assertContains(res_q_included, "個別一覧表示見積")

        inv_list_url = reverse("quotations:invoice_list")
        self.assertNotContains(self.client.get(inv_list_url), "連動一覧表示請求")
        self.assertContains(
            self.client.get(inv_list_url + "?include_hidden=1"),
            "連動一覧表示請求",
        )

        # ql_1 も非表示にすると個別帳票も一覧から外れるが、詳細・判定関数は変わらない
        toggle_list_visibility(user=self.user_a, kind="quotation_list", target_list=self.ql_1)
        self.assertNotContains(self.client.get(q_list_url), "個別一覧表示見積")
        self.assertTrue(can_view_quotation(self.user_a, q_linked))
        self.assertTrue(can_view_quotation(self.user_a, q_split))
        self.assertTrue(can_view_invoice(self.user_a, inv_linked))
        self.assertTrue(visible_quotations_for(self.user_a).filter(pk=q_split.pk).exists())
        self.assertTrue(visible_invoices_for(self.user_a).filter(pk=inv_linked.pk).exists())
        self.assertEqual(
            self.client.get(
                reverse("quotations:quotation_detail", kwargs={"pk": q_split.pk})
            ).status_code,
            200,
        )

        # 管理一覧 (/quotation-lists/) にも非表示が効く
        from django.contrib.auth.models import Group

        self.user_a.groups.add(Group.objects.get(name="list_admin"))
        mgmt_url = reverse("permissions:quotation_list_list")
        self.assertNotContains(self.client.get(mgmt_url), self.ql_1.name)
        self.assertContains(self.client.get(mgmt_url + "?include_hidden=1"), self.ql_1.name)
