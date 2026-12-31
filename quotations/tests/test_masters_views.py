"""マスタ画面（自社設定・品目・品目カテゴリー）とフォント資産の検証テスト（仕様書 §5.1 / §5.9 / §5.10）。"""

import base64
from decimal import Decimal
import json
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from reportlab.pdfbase.ttfonts import TTFont

from accounts.models import Role
from actionlogs.models import ActionLog
from permissions.test_helpers import close_response
from quotations.models import CompanyProfile, Item, ItemCategory
from quotations.services.masters import (
    delete_item_category,
    reorder_item_categories,
    save_item_category,
)

User = get_user_model()


class BundledAssetsTests(TestCase):
    def test_bundled_biz_udgothic_fonts_and_ofl_exist(self):
        font_dir = Path(settings.BASE_DIR) / "quotations" / "assets" / "fonts"
        reg = font_dir / "BIZUDGothic-Regular.ttf"
        bold = font_dir / "BIZUDGothic-Bold.ttf"
        ofl = font_dir / "OFL.txt"
        self.assertTrue(reg.is_file())
        self.assertTrue(bold.is_file())
        self.assertTrue(ofl.is_file())
        self.assertIn("SIL OPEN FONT LICENSE Version 1.1", ofl.read_text(encoding="utf-8"))

        rl_reg = TTFont("TestBIZR", str(reg))
        rl_bold = TTFont("TestBIZB", str(bold))
        self.assertEqual(rl_reg.face.fullName, b"BIZ UDGothic")
        self.assertEqual(rl_bold.face.fullName, b"BIZ UDGothic Bold")


class MasterViewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        cls.no_perm_user = User.objects.create_user(username="no_perm", password="pw", role=viewer_role)
        cls.invoice_viewer = User.objects.create_user(username="inv_viewer", password="pw", role=viewer_role)
        cls.quote_viewer = User.objects.create_user(username="q_viewer", password="pw", role=viewer_role)
        cls.manager = User.objects.create_user(username="master_mgr", password="pw", role=viewer_role)

        cls.invoice_viewer.user_permissions.add(
            Permission.objects.get(codename="view_invoice", content_type__app_label="quotations")
        )
        cls.quote_viewer.user_permissions.add(
            Permission.objects.get(codename="view_quotation", content_type__app_label="quotations")
        )
        cls.manager.user_permissions.add(
            Permission.objects.get(codename="manage_company_profile", content_type__app_label="quotations"),
            Permission.objects.get(codename="manage_item", content_type__app_label="quotations"),
        )

    def test_company_profile_edit_permissions_warning_and_actionlog(self):
        url = reverse("quotations:company_profile")
        self.client.force_login(self.no_perm_user)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_login(self.manager)
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Web 受注の通知先がない場合があります")

        res_post = self.client.post(
            url,
            {
                "company_name": "株式会社検証",
                "postal_code": "460-0001",
                "address": "名古屋市中区1-2-3",
                "email": "info@example.com",
                "registration_number": "T1234567890123",
                "default_currency": "JPY",
                "amount_rounding": "floor",
                "tax_rounding": "floor",
                "quotation_valid_days": "30",
                "quotation_prefix": "Q",
                "invoice_prefix": "INV",
            },
        )
        self.assertRedirects(res_post, url)
        profile = CompanyProfile.load()
        self.assertEqual(profile.company_name, "株式会社検証")
        self.assertEqual(profile.updated_by, self.manager)
        self.assertTrue(
            ActionLog.objects.filter(
                user=self.manager, action="company_profile_updated"
            ).exists()
        )

    def test_company_profile_image_thumbnails_and_clear(self):
        png_bytes = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        url = reverse("quotations:company_profile")
        logo_img_url = reverse("quotations:company_profile_image", kwargs={"kind": "logo"})
        seal_img_url = reverse("quotations:company_profile_image", kwargs={"kind": "seal"})

        with tempfile.TemporaryDirectory() as tmpdir:
            with override_settings(PROTECTED_MEDIA_ROOT=tmpdir):
                self.client.force_login(self.manager)

                # 未登録時：「未登録」が出て、ファイル名や「画像を削除する」が出ない
                res_empty = self.client.get(url)
                self.assertEqual(res_empty.status_code, 200)
                self.assertContains(res_empty, "未登録")
                self.assertContains(res_empty, 'alt="ロゴ"')
                self.assertContains(res_empty, 'alt="角印"')
                self.assertNotContains(res_empty, "画像を削除する")
                self.assertNotContains(res_empty, "現在:")
                self.assertEqual(self.client.get(logo_img_url).status_code, 404)
                self.assertEqual(self.client.get(seal_img_url).status_code, 404)

                # 画像をアップロードして保存
                res_upload = self.client.post(
                    url,
                    {
                        "company_name": "株式会社画像検証",
                        "default_currency": "JPY",
                        "amount_rounding": "floor",
                        "tax_rounding": "floor",
                        "quotation_valid_days": "30",
                        "quotation_prefix": "Q",
                        "invoice_prefix": "INV",
                        "logo": SimpleUploadedFile("my_logo.png", png_bytes, content_type="image/png"),
                        "seal_image": SimpleUploadedFile("my_seal.png", png_bytes, content_type="image/png"),
                    },
                )
                self.assertRedirects(res_upload, url)
                profile = CompanyProfile.load()
                self.assertTrue(profile.logo.name)
                self.assertTrue(profile.seal_image.name)

                # 登録済み時：ファイル名文字は出ず、画像URLと「画像を削除する」が出る
                res_saved = self.client.get(url)
                self.assertEqual(res_saved.status_code, 200)
                self.assertNotContains(res_saved, profile.logo.name)
                self.assertNotContains(res_saved, profile.seal_image.name)
                self.assertNotContains(res_saved, "現在:")
                self.assertContains(res_saved, f'src="{logo_img_url}"')
                self.assertContains(res_saved, f'src="{seal_img_url}"')
                self.assertContains(res_saved, "画像を削除する")

                # 配信エンドポイントで画像が取得できる
                logo_resp = self.client.get(logo_img_url)
                self.assertEqual(logo_resp.status_code, 200)
                close_response(logo_resp)
                seal_resp = self.client.get(seal_img_url)
                self.assertEqual(seal_resp.status_code, 200)
                close_response(seal_resp)

                # 「画像を削除する」チェックでクリアできる
                res_clear = self.client.post(
                    url,
                    {
                        "company_name": "株式会社画像検証",
                        "default_currency": "JPY",
                        "amount_rounding": "floor",
                        "tax_rounding": "floor",
                        "quotation_valid_days": "30",
                        "quotation_prefix": "Q",
                        "invoice_prefix": "INV",
                        "logo-clear": "on",
                        "seal_image-clear": "on",
                    },
                )
                self.assertRedirects(res_clear, url)
                profile = CompanyProfile.load()
                self.assertFalse(bool(profile.logo))
                self.assertFalse(bool(profile.seal_image))

    def test_item_category_and_item_crud_and_cost_visibility(self):
        self.client.force_login(self.manager)

        # カテゴリー登録（インライン）
        res_cat = self.client.post(
            reverse("quotations:item_category_inline_create"),
            data=json.dumps({"name": "ネットワーク機器", "parent_id": None}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_cat.status_code, 200)
        cat = ItemCategory.objects.get(name="ネットワーク機器")
        self.assertTrue(
            ActionLog.objects.filter(action="item_category_updated").exists()
        )

        # 品目登録
        res_item = self.client.post(
            reverse("quotations:item_create"),
            {
                "name": "VPN ルーター",
                "maker_name": "ヤマハ",
                "model_number": "RTX-TEST-1",
                "category": str(cat.pk),
                "unit": "台",
                "currency": "JPY",
                "standard_unit_price": "98000",
                "standard_cost_unit_price": "65432",
                "sort_order": "1",
                "is_active": "on",
                "memo": "原価秘匿メモ",
            },
        )
        item = Item.objects.get(model_number="RTX-TEST-1")
        self.assertRedirects(
            res_item, reverse("quotations:item_detail", kwargs={"pk": item.pk})
        )
        self.assertTrue(
            ActionLog.objects.filter(
                action="item_updated",
                content_type=ContentType.objects.get_for_model(Item),
            ).exists()
        )

        # 請求書のみ閲覧権限: 一覧・詳細は見られるが標準仕入れ単価・社内メモは非表示
        self.client.force_login(self.invoice_viewer)
        list_res = self.client.get(reverse("quotations:item_list"), {"q": "RTX-TEST-1"})
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, "VPN ルーター")
        self.assertNotContains(list_res, "65432")
        detail_res = self.client.get(
            reverse("quotations:item_detail", kwargs={"pk": item.pk})
        )
        self.assertEqual(detail_res.status_code, 200)
        self.assertNotContains(detail_res, "65432")
        self.assertNotContains(detail_res, "原価秘匿メモ")

        # 見積閲覧権限: 標準仕入れ単価・社内メモも表示
        self.client.force_login(self.quote_viewer)
        detail_res_q = self.client.get(
            reverse("quotations:item_detail", kwargs={"pk": item.pk})
        )
        self.assertContains(detail_res_q, "65432")
        self.assertContains(detail_res_q, "原価秘匿メモ")

    def test_item_category_hierarchy_validation_and_cascade_deactivation(self):
        self.client.force_login(self.manager)
        parent = save_item_category(ItemCategory(name="設備工事", is_active=True), self.manager)
        other_top = save_item_category(ItemCategory(name="保守", is_active=True), self.manager)
        inactive_top = save_item_category(ItemCategory(name="旧区分", is_active=False), self.manager)

        # 子カテゴリー作成
        res_post = self.client.post(
            reverse("quotations:item_category_inline_create"),
            data=json.dumps({"parent_id": str(parent.pk), "name": "カメラ設置"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_post.status_code, 200)
        child = ItemCategory.objects.get(name="カメラ設置")
        self.assertEqual(child.parent_id, parent.pk)
        self.assertEqual(child.display_hierarchy_name, "設備工事 / カメラ設置")

        # 3段目は不可
        grandchild = ItemCategory(name="屋外カメラ", parent=child, is_active=True)
        with self.assertRaises(ValidationError) as cm_depth:
            grandchild.full_clean()
        self.assertIn("カテゴリは2段までです。", str(cm_depth.exception))
        with self.assertRaises(ValidationError):
            save_item_category(grandchild, self.manager)

        # 子を持つカテゴリーを別カテゴリーの子にすることは不可（モデル・インラインAPIとも）
        parent.parent = other_top
        with self.assertRaises(ValidationError):
            parent.full_clean()
        parent.parent = None
        reparent_parent_res = self.client.post(
            reverse("quotations:item_category_inline_rename", kwargs={"pk": parent.pk}),
            data=json.dumps({"name": "設備工事", "parent_id": str(other_top.pk)}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(reparent_parent_res.status_code, 400)
        self.assertEqual(reparent_parent_res.json()["error"], "子があるカテゴリは、別のカテゴリの子にできません。")

        # 無効な親は不可
        with self.assertRaises(ValidationError) as cm_inactive:
            save_item_category(ItemCategory(name="無効親の子", parent=inactive_top, is_active=True), self.manager)
        self.assertIn("無効なカテゴリは親にできません。", str(cm_inactive.exception))

        # 自分自身を親にするのは不可
        other_top.parent = other_top
        with self.assertRaises(ValidationError):
            other_top.full_clean()
        other_top.parent = None

        # 一覧画面では子を持つ親の行に注意書きも親選択も出ず、子や子を持たない行には「親:」選択が出ること
        list_res = self.client.get(reverse("quotations:item_category_list"))
        self.assertEqual(list_res.status_code, 200)
        self.assertNotContains(list_res, "子カテゴリーを持つため、親カテゴリーは変更できません。")
        self.assertContains(list_res, "<span>親:</span>")
        self.assertContains(list_res, "なし（最上位）")
        list_html = list_res.content.decode("utf-8")
        parent_row_start = list_html.index(f'data-category-id="{parent.pk}"')
        parent_row_end = list_html.index("</tr>", parent_row_start)
        self.assertNotIn("js-rename-parent", list_html[parent_row_start:parent_row_end])
        child_row_start = list_html.index(f'data-category-id="{child.pk}"')
        child_row_end = list_html.index("</tr>", child_row_start)
        self.assertIn("js-rename-parent", list_html[child_row_start:child_row_end])

        # その場編集で子の親を付け替えられる
        reparent_child_res = self.client.post(
            reverse("quotations:item_category_inline_rename", kwargs={"pk": child.pk}),
            data=json.dumps({"name": "カメラ設置", "parent_id": str(other_top.pk)}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(reparent_child_res.status_code, 200)
        child.refresh_from_db()
        self.assertEqual(child.parent_id, other_top.pk)

        # 親を無効化すると子も無効化される
        toggle_res = self.client.post(
            reverse("quotations:item_category_toggle_active", kwargs={"pk": other_top.pk}),
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(toggle_res.status_code, 200)
        other_top.refresh_from_db()
        child.refresh_from_db()
        self.assertFalse(other_top.is_active)
        self.assertFalse(child.is_active)

    def test_item_category_reordering_and_list_ui(self):
        self.client.force_login(self.manager)
        p1 = save_item_category(ItemCategory(name="親A", is_active=True), self.manager)
        p2 = save_item_category(ItemCategory(name="親B", is_active=True), self.manager)
        c1 = save_item_category(ItemCategory(name="子1", parent=p1, is_active=True), self.manager)
        c2 = save_item_category(ItemCategory(name="子2", parent=p1, is_active=True), self.manager)

        list_res = self.client.get(reverse("quotations:item_category_list"))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, "bi-folder-fill")
        self.assertContains(list_res, "bi-arrow-return-right")
        self.assertContains(list_res, "bi-grip-vertical")
        self.assertContains(list_res, "bi-plus-lg")
        self.assertContains(list_res, "bi-archive-fill")
        self.assertContains(list_res, "bi-trash-fill")
        self.assertContains(list_res, "category-actions-grid")
        self.assertContains(list_res, "category-icon-slot")
        self.assertContains(list_res, "bi-check-lg")
        self.assertContains(list_res, "bi-x-lg")
        self.assertContains(list_res, "js-category-name-btn")
        self.assertContains(list_res, 'title="押して編集"')
        self.assertContains(list_res, "js-drag-handle")
        self.assertContains(list_res, "prefers-reduced-motion")
        self.assertContains(list_res, "category-row-saved")
        self.assertContains(list_res, "category-row-reordered")
        self.assertContains(list_res, "js-toggle-children-btn")
        self.assertContains(list_res, 'aria-expanded="true"')
        self.assertContains(list_res, "category-toggle-spacer")
        self.assertContains(list_res, 'id="toggle-all-children-btn"')
        self.assertContains(list_res, "すべて閉じる")
        self.assertContains(list_res, "fg2_item_category_collapsed_parents")
        self.assertContains(list_res, "extractRowIdsFromHtml")
        self.assertContains(list_res, "expandParent")
        self.assertContains(list_res, "category-child-hidden")
        # 子を持つ親(p1)には▼ボタン、子を持たない親(p2)にはスペーサーが出ること
        list_html = list_res.content.decode("utf-8")
        p1_start = list_html.index(f'data-category-id="{p1.pk}"')
        p1_end = list_html.index("</tr>", p1_start)
        self.assertIn("js-toggle-children-btn", list_html[p1_start:p1_end])
        p2_start = list_html.index(f'data-category-id="{p2.pk}"')
        p2_end = list_html.index("</tr>", p2_start)
        self.assertNotIn("js-toggle-children-btn", list_html[p2_start:p2_end])
        self.assertIn("category-toggle-spacer", list_html[p2_start:p2_end])
        # 最下部追加行に確定(check, 初期disabled)と取りやめ(x)が入力欄の隣にあること
        add_row_start = list_html.index('id="top-category-add-row"')
        add_row_end = list_html.index("</tr>", add_row_start)
        add_row_html = list_html[add_row_start:add_row_end]
        self.assertIn('id="top-category-add-btn"', add_row_html)
        self.assertIn('id="top-category-add-cancel-btn"', add_row_html)
        self.assertIn("disabled", add_row_html)
        self.assertIn("bi-check-lg", add_row_html)
        self.assertIn("bi-x-lg", add_row_html)
        self.assertNotIn("bi-plus-lg", add_row_html)
        self.assertNotContains(list_res, "bi-pencil-fill")
        self.assertNotContains(list_res, "並び順")
        self.assertNotContains(list_res, "新規カテゴリー")
        self.assertNotContains(list_res, ">詳細<")
        self.assertNotContains(list_res, ">追加<")
        self.assertNotContains(list_res, ">保存<")
        self.assertNotContains(list_res, ">やめる<")
        self.assertNotContains(list_res, "↑")
        self.assertNotContains(list_res, "↓")

        # 保存失敗（重複・空）時は 400 と分かりやすいエラー文言が返り、元の名前が保たれること
        fail_rename = self.client.post(
            reverse("quotations:item_category_inline_rename", kwargs={"pk": p1.pk}),
            data=json.dumps({"name": "親B"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(fail_rename.status_code, 400)
        self.assertFalse(fail_rename.json()["ok"])
        self.assertEqual(fail_rename.json()["error"], "同じ名前のカテゴリがあります。")
        p1.refresh_from_db()
        self.assertEqual(p1.name, "親A")

        fail_empty = self.client.post(
            reverse("quotations:item_category_inline_rename", kwargs={"pk": p1.pk}),
            data=json.dumps({"name": "  "}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(fail_empty.status_code, 400)
        self.assertEqual(fail_empty.json()["error"], "カテゴリ名を入力してください。")

        # ドラッグ＆ドロップ用 JSON API で親の順を入れ替える
        reorder_res = self.client.post(
            reverse("quotations:item_category_reorder"),
            data=json.dumps({"parent_id": None, "ordered_ids": [str(p2.pk), str(p1.pk)]}),
            content_type="application/json",
        )
        self.assertEqual(reorder_res.status_code, 200)
        top_ids_after = list(
            ItemCategory.objects.filter(parent__isnull=True)
            .order_by("sort_order", "id")
            .values_list("pk", flat=True)
        )
        self.assertEqual(top_ids_after, [p2.pk, p1.pk])

        # 子のみの並び替え
        reorder_children = self.client.post(
            reverse("quotations:item_category_reorder"),
            data=json.dumps({"parent_id": str(p1.pk), "ordered_ids": [str(c2.pk), str(c1.pk)]}),
            content_type="application/json",
        )
        self.assertEqual(reorder_children.status_code, 200)
        child_ids = list(
            ItemCategory.objects.filter(parent=p1)
            .order_by("sort_order", "id")
            .values_list("pk", flat=True)
        )
        self.assertEqual(child_ids, [c2.pk, c1.pk])

        # 別親の子を混ぜた並び替えはエラー（moved_category_id 未指定時）
        with self.assertRaises(ValidationError):
            reorder_item_categories(self.manager, parent_id=p1.pk, ordered_ids=[c1.pk, p2.pk])

    def test_item_category_drag_reorder_with_inactive_siblings_and_cross_parent_move(self):
        self.client.force_login(self.manager)
        p1 = save_item_category(ItemCategory(name="親1", is_active=True), self.manager)
        p2 = save_item_category(ItemCategory(name="親2", is_active=True), self.manager)
        p_inactive = save_item_category(ItemCategory(name="無効親", is_active=False), self.manager)
        c1 = save_item_category(ItemCategory(name="子1-1", parent=p1, is_active=True), self.manager)
        c2 = save_item_category(ItemCategory(name="子1-2", parent=p1, is_active=True), self.manager)
        c_inactive = save_item_category(ItemCategory(name="無効子", parent=p1, is_active=False), self.manager)
        c3 = save_item_category(ItemCategory(name="子2-1", parent=p2, is_active=True), self.manager)

        list_url = reverse("quotations:item_category_list")
        res = self.client.get(list_url)
        self.assertEqual(res.status_code, 200)
        html = res.content.decode("utf-8")

        # dragover で isFlipping より前に preventDefault し、エラー領域とクロス親属性を備えること
        self.assertIn('id="item-category-reorder-error"', html)
        self.assertIn("moved_category_id", html)
        self.assertIn("data-is-active=", html)
        self.assertIn("data-has-children=", html)
        self.assertIn("restoreInitialDomOrder", html)
        self.assertLess(
            html.index("e.preventDefault();"),
            html.index("if (isFlipping) return;"),
        )

        reorder_url = reverse("quotations:item_category_reorder")

        # 1. 無効カテゴリーを隠した状態（有効IDのみ送信）でも親・子の並び替えが成功し、無効カテゴリーは末尾に維持されること
        res_top = self.client.post(
            reorder_url,
            data=json.dumps(
                {
                    "parent_id": None,
                    "ordered_ids": [str(p2.pk), str(p1.pk)],
                    "show_inactive": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_top.status_code, 200)
        self.assertTrue(res_top.json()["ok"])
        self.assertEqual(
            list(ItemCategory.objects.filter(parent__isnull=True).order_by("sort_order", "id").values_list("pk", flat=True)),
            [p2.pk, p1.pk, p_inactive.pk],
        )

        res_child = self.client.post(
            reorder_url,
            data=json.dumps(
                {
                    "parent_id": str(p1.pk),
                    "ordered_ids": [str(c2.pk), str(c1.pk)],
                    "show_inactive": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_child.status_code, 200)
        self.assertTrue(res_child.json()["ok"])
        self.assertEqual(
            list(ItemCategory.objects.filter(parent=p1).order_by("sort_order", "id").values_list("pk", flat=True)),
            [c2.pk, c1.pk, c_inactive.pk],
        )

        # 2. 親カテゴリーを跨いだ子の移動（c1 を p1 から p2 の先頭へ D&D 移動）
        res_cross = self.client.post(
            reorder_url,
            data=json.dumps(
                {
                    "parent_id": str(p2.pk),
                    "moved_category_id": str(c1.pk),
                    "ordered_ids": [str(c1.pk), str(c3.pk)],
                    "show_inactive": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_cross.status_code, 200)
        cross_json = res_cross.json()
        self.assertTrue(cross_json["ok"])
        c1.refresh_from_db()
        c2.refresh_from_db()
        c3.refresh_from_db()
        self.assertEqual(c1.parent_id, p2.pk)
        self.assertEqual(c1.sort_order, 1)
        self.assertEqual(c3.sort_order, 2)
        self.assertEqual(c2.parent_id, p1.pk)
        self.assertEqual(c2.sort_order, 1)
        self.assertIn(f'data-category-id="{c1.pk}"', cross_json["rows_html"])
        self.assertIn(f'data-parent-id="{p2.pk}"', cross_json["rows_html"])
        self.assertTrue(
            ActionLog.objects.filter(action="item_category_reordered").exists()
        )

        # 3. 子のいる親 p2 を p1 の子へ移動・または無効親 p_inactive の下への移動は 400 で拒否されること
        res_bad_parent = self.client.post(
            reorder_url,
            data=json.dumps(
                {
                    "parent_id": str(p1.pk),
                    "moved_category_id": str(p2.pk),
                    "ordered_ids": [str(c2.pk), str(p2.pk)],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_bad_parent.status_code, 400)
        self.assertFalse(res_bad_parent.json()["ok"])
        p2.refresh_from_db()
        self.assertIsNone(p2.parent_id)

        res_bad_inactive = self.client.post(
            reorder_url,
            data=json.dumps(
                {
                    "parent_id": str(p_inactive.pk),
                    "moved_category_id": str(c1.pk),
                    "ordered_ids": [str(c1.pk)],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_bad_inactive.status_code, 400)
        self.assertFalse(res_bad_inactive.json()["ok"])
        c1.refresh_from_db()
        self.assertEqual(c1.parent_id, p2.pk)

    def test_parent_category_filter_includes_child_items_and_displays_hierarchy(self):
        self.client.force_login(self.manager)
        parent = save_item_category(ItemCategory(name="通信機器", is_active=True), self.manager)
        child = save_item_category(ItemCategory(name="スイッチ", parent=parent, is_active=True), self.manager)
        other = save_item_category(ItemCategory(name="ケーブル", is_active=True), self.manager)

        Item.objects.create(name="親直下ルータ", category=parent, is_active=True)
        Item.objects.create(name="L2スイッチ", category=child, is_active=True)
        Item.objects.create(name="LANケーブル", category=other, is_active=True)

        # 品目一覧で親カテゴリー絞り込み -> 親直下と子の両方がヒット、表示は「親 / 子」
        list_res = self.client.get(reverse("quotations:item_list"), {"category": str(parent.pk)})
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, "親直下ルータ")
        self.assertContains(list_res, "L2スイッチ")
        self.assertContains(list_res, "通信機器 / スイッチ")
        self.assertNotContains(list_res, "LANケーブル")

        # 品目から選ぶ画面でも親カテゴリー絞り込みで子の品目が出る
        search_res = self.client.get(reverse("quotations:item_search"), {"category": str(parent.pk)})
        self.assertEqual(search_res.status_code, 200)
        self.assertContains(search_res, "親直下ルータ")
        self.assertContains(search_res, "L2スイッチ")
        self.assertContains(search_res, "通信機器 / スイッチ")
        self.assertNotContains(search_res, "LANケーブル")

    def test_item_category_list_inline_add_rename_inactive_toggle_and_delete(self):
        self.client.force_login(self.manager)

        # 最上位カテゴリーをインライン追加
        top_res = self.client.post(
            reverse("quotations:item_category_inline_create"),
            data=json.dumps({"name": "照明設備", "parent_id": None}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(top_res.status_code, 200)
        parent = ItemCategory.objects.get(pk=top_res.json()["category_id"])

        # 子カテゴリーをインライン追加
        child_res = self.client.post(
            reverse("quotations:item_category_inline_create"),
            data=json.dumps({"name": "LED照明", "parent_id": str(parent.pk)}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(child_res.status_code, 200)
        child = ItemCategory.objects.get(pk=child_res.json()["category_id"])

        # 無効トグル：初期は無効を隠す
        toggle_off = self.client.post(
            reverse("quotations:item_category_toggle_active", kwargs={"pk": child.pk}),
            {"show_inactive": "0"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(toggle_off.status_code, 200)
        self.assertNotIn("LED照明", toggle_off.json()["rows_html"])

        # 初期表示では無効カテゴリーが隠れ、「無効を表示 ▼」が出ること
        list_hidden = self.client.get(reverse("quotations:item_category_list"))
        self.assertNotContains(list_hidden, "LED照明")
        self.assertContains(list_hidden, "無効を表示 ▼")

        # ?show_inactive=1 で無効カテゴリーが表示され、「無効を隠す ▲」と「無効」札が出ること
        list_shown = self.client.get(f"{reverse('quotations:item_category_list')}?show_inactive=1")
        self.assertContains(list_shown, "LED照明")
        self.assertContains(list_shown, "無効を隠す ▲")
        self.assertContains(list_shown, "無効")

        # 削除ボタン（ゴミ箱）の出し分け：
        # 子を持つ親（parent）にはゴミ箱が出ず、品目0件かつ子0件の子（child）にはゴミ箱が出る
        parent_del_url = reverse("quotations:item_category_delete", kwargs={"pk": parent.pk})
        child_del_url = reverse("quotations:item_category_delete", kwargs={"pk": child.pk})
        self.assertNotContains(list_shown, parent_del_url)
        self.assertContains(list_shown, child_del_url)

        # 子がいる親を直接削除しようとすると拒否される
        del_parent_res = self.client.post(parent_del_url)
        self.assertEqual(del_parent_res.status_code, 400)
        self.assertContains(del_parent_res, "子があるカテゴリは削除できません。", status_code=400)
        self.assertTrue(ItemCategory.objects.filter(pk=parent.pk).exists())

        # 品目が付いたカテゴリーはゴミ箱が出ず、直接削除も拒否される
        used_cat = save_item_category(ItemCategory(name="使用中カテゴリ", is_active=True), self.manager)
        Item.objects.create(name="テスト品目", category=used_cat, is_active=True)
        list_with_item = self.client.get(reverse("quotations:item_category_list"))
        used_del_url = reverse("quotations:item_category_delete", kwargs={"pk": used_cat.pk})
        self.assertNotContains(list_with_item, used_del_url)
        del_used_res = self.client.post(used_del_url)
        self.assertEqual(del_used_res.status_code, 400)
        self.assertContains(del_used_res, "品目が登録されているカテゴリは削除できません。", status_code=400)
        with self.assertRaises(ValidationError):
            delete_item_category(used_cat.pk, self.manager)

        # 未使用の子カテゴリーは確認画面経由で物理削除でき、操作ログに残る
        confirm_res = self.client.get(child_del_url)
        self.assertEqual(confirm_res.status_code, 200)
        self.assertContains(confirm_res, "元に戻せません")
        self.assertContains(confirm_res, "app-btn--danger")
        del_ok_res = self.client.post(child_del_url)
        self.assertRedirects(del_ok_res, reverse("quotations:item_category_list"))
        self.assertFalse(ItemCategory.objects.filter(pk=child.pk).exists())
        self.assertTrue(
            ActionLog.objects.filter(action="item_category_deleted", object_repr="LED照明").exists()
        )

    def test_item_search_suggest_permissions_and_cost_hiding(self):
        from quotations.models import TaxCategory
        from quotations.services.masters import save_item

        tax10 = TaxCategory.objects.filter(is_active=True, kind="taxable").first() or TaxCategory.objects.create(
            name="標準税率10%", kind="taxable", rate="10.00", is_active=True
        )
        save_item(
            Item(
                name="防犯カメラ本体",
                model_number="CAM-2026",
                maker_name="東海電子",
                unit="台",
                currency="JPY",
                standard_unit_price="50000",
                standard_cost_unit_price="30000",
                default_tax_category=tax10,
                is_active=True,
            ),
            self.manager,
        )
        save_item(
            Item(
                name="無効カメラ",
                model_number="CAM-OLD",
                currency="JPY",
                standard_unit_price="10000",
                standard_cost_unit_price="5000",
                is_active=False,
            ),
            self.manager,
        )

        url = reverse("quotations:item_search_suggest")
        # 権限なしは 403
        self.client.force_login(self.no_perm_user)
        self.assertEqual(self.client.get(url, {"q": "CAM"}).status_code, 403)

        # 原価権限なし（invoice_viewer）は仕入れ単価を含まない
        self.client.force_login(self.invoice_viewer)
        res_no_cost = self.client.get(url, {"q": "CAM-2026"})
        self.assertEqual(res_no_cost.status_code, 200)
        body_no_cost = res_no_cost.json()
        self.assertTrue(body_no_cost["ok"])
        self.assertEqual(len(body_no_cost["items"]), 1)
        row_no_cost = body_no_cost["items"][0]
        self.assertEqual(row_no_cost["name"], "防犯カメラ本体")
        self.assertEqual(row_no_cost["unit"], "台")
        self.assertEqual(row_no_cost["unit_price"], "50000")
        self.assertEqual(row_no_cost["tax_category"], str(tax10.pk))
        self.assertNotIn("cost_unit_price", row_no_cost)
        self.assertNotIn("cost_unit_price_display", row_no_cost)

        # 原価権限あり（manager）は仕入れ単価を含み、無効品目は出ない
        self.client.force_login(self.manager)
        res_with_cost = self.client.get(url, {"q": "CAM"})
        self.assertEqual(res_with_cost.status_code, 200)
        body_with_cost = res_with_cost.json()
        self.assertEqual(len(body_with_cost["items"]), 1)
        self.assertEqual(body_with_cost["items"][0]["cost_unit_price"], "30000")

    def test_item_search_suggest_category_hierarchy_and_permissions(self):
        from quotations.services.masters import save_item

        parent_cat = save_item_category(ItemCategory(name="ネットワーク機器", is_active=True), self.manager)
        child_cat = save_item_category(
            ItemCategory(name="スイッチ", parent=parent_cat, is_active=True),
            self.manager,
        )
        other_cat = save_item_category(ItemCategory(name="配線部材", is_active=True), self.manager)

        save_item(
            Item(
                name="L2スイッチ",
                category=child_cat,
                currency="JPY",
                standard_unit_price="20000",
                standard_cost_unit_price="12000",
                is_active=True,
            ),
            self.manager,
        )
        save_item(
            Item(
                name="LANケーブル",
                category=other_cat,
                currency="JPY",
                standard_unit_price="1000",
                standard_cost_unit_price="500",
                is_active=True,
            ),
            self.manager,
        )

        url = reverse("quotations:item_search_suggest")

        # キーワード空でも親カテゴリー指定で子カテゴリー配下の品目が出る（原価権限なしは仕入れ単価非露出）
        self.client.force_login(self.invoice_viewer)
        res_cat = self.client.get(url, {"category": str(parent_cat.pk)})
        self.assertEqual(res_cat.status_code, 200)
        body_cat = res_cat.json()
        self.assertEqual([it["name"] for it in body_cat["items"]], ["L2スイッチ"])
        self.assertFalse(body_cat["has_more"])
        self.assertNotIn("cost_unit_price", body_cat["items"][0])

        # 原価権限ありでは仕入れ単価を含む
        self.client.force_login(self.manager)
        res_mgr = self.client.get(url, {"category": str(parent_cat.pk), "q": "スイッチ"})
        self.assertEqual(res_mgr.status_code, 200)
        self.assertEqual(res_mgr.json()["items"][0]["cost_unit_price"], "12000")

    def test_item_list_default_sort_category_then_name_and_sort_switching(self):
        cat_a = save_item_category(ItemCategory(name="A機器", is_active=True), self.manager)
        cat_a_sub = save_item_category(
            ItemCategory(name="Z子分類", parent=cat_a, is_active=True), self.manager
        )
        cat_b = save_item_category(ItemCategory(name="B部材", is_active=True), self.manager)

        # sort_order をあえて逆にして、Meta.ordering ではなく カテゴリー昇順→品名昇順 になることを確認
        Item.objects.create(
            name="未分類品", category=None, sort_order=1, standard_unit_price=Decimal("500"), is_active=True
        )
        Item.objects.create(
            name="B品目",
            category=cat_b,
            maker_name="メーカーX",
            sort_order=2,
            standard_unit_price=Decimal("3000"),
            standard_cost_unit_price=Decimal("1000"),
            is_active=True,
        )
        Item.objects.create(
            name="A子品目",
            category=cat_a_sub,
            maker_name="メーカーA",
            sort_order=3,
            standard_unit_price=Decimal("2000"),
            standard_cost_unit_price=Decimal("1500"),
            is_active=True,
        )
        Item.objects.create(
            name="A親-い品目",
            category=cat_a,
            maker_name="メーカーZ",
            sort_order=4,
            standard_unit_price=Decimal("1000"),
            standard_cost_unit_price=Decimal("500"),
            is_active=True,
        )
        Item.objects.create(
            name="A親-あ品目",
            category=cat_a,
            maker_name="メーカーA",
            sort_order=5,
            standard_unit_price=Decimal("4000"),
            standard_cost_unit_price=Decimal("2500"),
            is_active=True,
        )

        self.client.force_login(self.manager)
        url = reverse("quotations:item_list")

        # 1. デフォルト並び順：カテゴリー昇順（A機器 → A機器 / Z子分類 → B部材 → 未分類）→ 同カテゴリー内は品名昇順
        res_default = self.client.get(url)
        self.assertEqual(res_default.status_code, 200)
        self.assertEqual(
            [it.name for it in res_default.context["items"]],
            ["A親-あ品目", "A親-い品目", "A子品目", "B品目", "未分類品"],
        )

        # ▼ 折りたたみトグルが初期状態では閉じており（open なし）、テーブルラッパー・列幅設定が存在すること
        html = res_default.content.decode("utf-8")
        self.assertIn('<details class="item-sort-details">', html)
        self.assertNotIn('<details class="item-sort-details" open', html)
        self.assertIn("▼", html)
        self.assertIn("現在の並び順：カテゴリー（昇順） → 品名（昇順）", html)
        self.assertIn('class="app-table-wrapper item-table-wrapper"', html)
        self.assertIn("white-space: nowrap;", html)
        self.assertIn("min-width: 160px;", html)
        self.assertIn("min-width: 164px;", html)
        # カテゴリー列ヘッダのクリックリンクは昇順中なので降順 (?sort=-category) へ切り替わる
        self.assertEqual(res_default.context["sort_headers"]["category"]["indicator"], "▴")
        self.assertIn("sort=-category", res_default.context["sort_headers"]["category"]["url"])

        # 2. 降順切替（?sort=-name および ?sort=name&dir=desc の両形式）
        res_name_desc = self.client.get(url, {"sort": "-name"})
        self.assertEqual(res_name_desc.status_code, 200)
        self.assertEqual(
            [it.name for it in res_name_desc.context["items"]],
            ["未分類品", "B品目", "A親-い品目", "A親-あ品目", "A子品目"],
        )
        res_name_dir_desc = self.client.get(url, {"sort": "name", "dir": "desc"})
        self.assertEqual(
            [it.name for it in res_name_dir_desc.context["items"]],
            ["未分類品", "B品目", "A親-い品目", "A親-あ品目", "A子品目"],
        )

        # 3. 複数キー（メーカー昇順 → 標準単価降順）と絞り込み条件の引き継ぎ
        res_multi = self.client.get(url, {"sort": "maker_name,-standard_unit_price", "active": "active"})
        self.assertEqual(res_multi.status_code, 200)
        self.assertIn("active=active", res_multi.context["sort_headers"]["maker_name"]["url"])
        self.assertEqual(
            [it.name for it in res_multi.context["items"]],
            ["未分類品", "A親-あ品目", "A子品目", "B品目", "A親-い品目"],
        )

        # 4. 原価権限ありでは標準仕入れ単価ソートが効くが、原価権限なし（invoice_viewer）では無視され既定順になる
        res_cost_mgr = self.client.get(url, {"sort": "-standard_cost_unit_price"})
        self.assertEqual(
            [it.name for it in res_cost_mgr.context["items"]],
            ["A親-あ品目", "A子品目", "B品目", "A親-い品目", "未分類品"],
        )
        self.client.force_login(self.invoice_viewer)
        res_cost_denied = self.client.get(url, {"sort": "-standard_cost_unit_price"})
        self.assertEqual(
            [it.name for it in res_cost_denied.context["items"]],
            ["A親-あ品目", "A親-い品目", "A子品目", "B品目", "未分類品"],
        )

        # 5. カテゴリーソートが名称順ではなくカテゴリー階層 sort_order 順であること
        self.client.force_login(self.manager)
        cat_a_sub2 = save_item_category(
            ItemCategory(name="A子分類2", parent=cat_a, is_active=True), self.manager
        )
        Item.objects.create(
            name="A子2品目",
            category=cat_a_sub2,
            maker_name="メーカーA",
            sort_order=6,
            standard_unit_price=Decimal("1500"),
            is_active=True,
        )
        # 親順を B部材(sort_order=1) → A機器(sort_order=2) に変更し、A機器配下の子順も A子分類2(1) → Z子分類(2) に変更
        reorder_item_categories(self.manager, parent_id=None, ordered_ids=[cat_b.pk, cat_a.pk])
        reorder_item_categories(self.manager, parent_id=cat_a.pk, ordered_ids=[cat_a_sub2.pk, cat_a_sub.pk])

        res_reordered = self.client.get(url)
        self.assertEqual(
            [it.name for it in res_reordered.context["items"]],
            ["B品目", "A親-あ品目", "A親-い品目", "A子2品目", "A子品目", "未分類品"],
        )
        res_cat_desc = self.client.get(url, {"sort": "-category"})
        self.assertEqual(
            [it.name for it in res_cat_desc.context["items"]],
            ["A子品目", "A子2品目", "A親-あ品目", "A親-い品目", "B品目", "未分類品"],
        )
        # 多段ソート（メーカー昇順 → カテゴリー順序昇順）と BackNavigator での sort 保持
        res_multi_cat = self.client.get(url, {"sort": "maker_name,category"})
        self.assertEqual(
            [it.name for it in res_multi_cat.context["items"]],
            ["未分類品", "A親-あ品目", "A子2品目", "A子品目", "B品目", "A親-い品目"],
        )
        back_url = res_multi_cat.context["back"].back_stack[-1]["url"]
        self.assertIn("sort=maker_name%2Ccategory", back_url)

    @override_settings(ENABLED_CURRENCIES=["JPY", "USD"])
    def test_item_list_currency_formatting_column_widths_and_permissions(self):
        cat = ItemCategory.objects.create(name="機器", sort_order=1, is_active=True)
        jpy_item = Item.objects.create(
            name="JPY機器",
            model_number="JPY-001",
            maker_name="メーカーA",
            category=cat,
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("1200.00"),
            standard_cost_unit_price=Decimal("800.00"),
            is_active=True,
        )
        usd_item = Item.objects.create(
            name="USD機器",
            model_number="USD-001",
            maker_name="MakerB",
            category=cat,
            unit="pcs",
            currency="USD",
            standard_unit_price=Decimal("100.00"),
            standard_cost_unit_price=Decimal("65.50"),
            is_active=True,
        )

        url = reverse("quotations:item_list")

        # 管理者（原価閲覧・品目管理あり）: JPY小数なし+¥+カンマ / USD小数2桁 / 列幅CSS / 鉛筆・確定・キャンセルボタン
        self.client.force_login(self.manager)
        res_mgr = self.client.get(url)
        self.assertEqual(res_mgr.status_code, 200)
        html_mgr = res_mgr.content.decode("utf-8")

        self.assertContains(res_mgr, "<td>¥1,200</td>", html=True)
        self.assertContains(res_mgr, '<td class="item-col-cost">¥800</td>', html=True)
        self.assertContains(res_mgr, "<td>$100.00</td>", html=True)
        self.assertContains(res_mgr, '<td class="item-col-cost">$65.50</td>', html=True)
        self.assertNotIn("¥1,200.00", html_mgr)
        self.assertIn('data-unit-price-input="1200"', html_mgr)
        self.assertIn('data-cost-unit-price-input="800"', html_mgr)
        self.assertIn('data-unit-price-input="100.00"', html_mgr)
        self.assertIn('data-cost-unit-price-input="65.50"', html_mgr)

        self.assertNotIn("max-width: 1040px;", html_mgr)
        self.assertNotIn("min-width: 1320px;", html_mgr)
        for css_fragment in (
            "max-width: 100%;",
            "min-width: 0;",
            "overflow-x: auto;",
            "table-layout: fixed;",
            "min-width: 1062px;",
            "min-width: 160px;",
            "min-width: 130px;",
            "min-width: 96px;",
            "min-width: 108px;",
            "min-width: 128px;",
            "min-width: 164px;",
            "text-overflow: ellipsis;",
        ):
            self.assertIn(css_fragment, html_mgr)

        self.assertIn("js-item-edit-start", html_mgr)
        self.assertIn("bi-pencil-fill", html_mgr)
        self.assertContains(
            res_mgr,
            '<button type="button" class="app-btn app-btn--success app-btn--sm js-item-edit-confirm">確定</button>',
            html=True,
        )
        self.assertContains(
            res_mgr,
            '<button type="button" class="app-btn app-btn--secondary app-btn--sm js-item-edit-cancel">キャンセル</button>',
            html=True,
        )

        # 見積閲覧者（原価閲覧あり・品目管理なし）: 原価は見えるが操作列の編集ボタンは出ず、APIも403
        self.client.force_login(self.quote_viewer)
        res_qv = self.client.get(url)
        self.assertEqual(res_qv.status_code, 200)
        html_qv = res_qv.content.decode("utf-8")
        self.assertContains(res_qv, '<td class="item-col-cost">¥800</td>', html=True)
        self.assertNotIn('class="item-inline-icon-btn js-item-edit-start"', html_qv)
        self.assertNotIn('js-item-edit-confirm', html_qv.split("<script>")[0])
        self.assertNotIn('id="itemListCategoriesJson"', html_qv)

        inline_url = reverse("quotations:item_inline_edit", kwargs={"pk": jpy_item.pk})
        res_qv_post = self.client.post(
            inline_url,
            data=json.dumps({"name": "不正更新"}),
            content_type="application/json",
        )
        self.assertEqual(res_qv_post.status_code, 403)

        # 請求閲覧者（原価閲覧なし・品目管理なし）: 標準仕入れ単価列とdata属性が出ず、APIも403
        self.client.force_login(self.invoice_viewer)
        res_iv = self.client.get(url)
        self.assertEqual(res_iv.status_code, 200)
        html_iv = res_iv.content.decode("utf-8")
        self.assertNotIn("標準仕入れ単価", html_iv)
        self.assertNotIn('class="item-col-cost"', html_iv)
        self.assertNotIn("data-cost-unit-price-input", html_iv)
        self.assertNotIn('class="item-inline-icon-btn js-item-edit-start"', html_iv)
        self.assertNotIn('id="itemListCategoriesJson"', html_iv)
        res_iv_post = self.client.post(
            inline_url,
            data=json.dumps({"name": "不正更新2"}),
            content_type="application/json",
        )
        self.assertEqual(res_iv_post.status_code, 403)
        usd_item.refresh_from_db()
        self.assertEqual(usd_item.name, "USD機器")

    @override_settings(ENABLED_CURRENCIES=["JPY", "USD"])
    def test_item_inline_edit_success_and_validation_errors(self):
        cat1 = ItemCategory.objects.create(name="機器1", sort_order=1, is_active=True)
        cat2 = ItemCategory.objects.create(name="機器2", sort_order=2, is_active=True)
        other_item = Item.objects.create(
            name="他品目",
            model_number="EXIST-999",
            category=cat1,
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("500"),
            standard_cost_unit_price=Decimal("300"),
            is_active=True,
        )
        target = Item.objects.create(
            name="編集前品目",
            model_number="OLD-001",
            maker_name="旧メーカー",
            category=cat1,
            unit="式",
            currency="JPY",
            standard_unit_price=Decimal("1200"),
            standard_cost_unit_price=Decimal("700"),
            is_active=True,
        )

        self.client.force_login(self.manager)
        inline_url = reverse("quotations:item_inline_edit", kwargs={"pk": target.pk})

        # 1. 正常更新（JPY整数 + カテゴリー・状態変更 + ActionLog記録）
        res_ok = self.client.post(
            inline_url,
            data=json.dumps(
                {
                    "name": "編集後品目",
                    "model_number": "NEW-002",
                    "maker_name": "新メーカー",
                    "category_id": str(cat2.pk),
                    "unit": "台",
                    "currency": "JPY",
                    "standard_unit_price": "2500",
                    "standard_cost_unit_price": "1500",
                    "is_active": False,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_ok.status_code, 200)
        body_ok = res_ok.json()
        self.assertTrue(body_ok["ok"])
        self.assertEqual(body_ok["item"]["name"], "編集後品目")
        self.assertEqual(body_ok["item"]["unit_price_display"], "¥2,500")
        self.assertEqual(body_ok["item"]["unit_price_input"], "2500")
        self.assertEqual(body_ok["item"]["cost_unit_price_display"], "¥1,500")
        self.assertEqual(body_ok["item"]["cost_unit_price_input"], "1500")
        self.assertEqual(body_ok["item"]["status_display"], "無効")

        target.refresh_from_db()
        self.assertEqual(target.name, "編集後品目")
        self.assertEqual(target.model_number, "NEW-002")
        self.assertEqual(target.maker_name, "新メーカー")
        self.assertEqual(target.category_id, cat2.pk)
        self.assertEqual(target.unit, "台")
        self.assertEqual(target.standard_unit_price, Decimal("2500"))
        self.assertEqual(target.standard_cost_unit_price, Decimal("1500"))
        self.assertFalse(target.is_active)
        self.assertTrue(
            ActionLog.objects.filter(
                object_id=str(target.pk),
                action="item_updated",
            ).exists()
        )

        # 2. 正常更新（USD 小数2桁）
        res_usd = self.client.post(
            inline_url,
            data=json.dumps(
                {
                    "name": "編集後品目",
                    "model_number": "NEW-002",
                    "maker_name": "新メーカー",
                    "category_id": str(cat2.pk),
                    "unit": "台",
                    "currency": "USD",
                    "standard_unit_price": "199.50",
                    "standard_cost_unit_price": "120.25",
                    "is_active": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_usd.status_code, 200)
        body_usd = res_usd.json()
        self.assertEqual(body_usd["item"]["unit_price_display"], "$199.50")
        self.assertEqual(body_usd["item"]["unit_price_input"], "199.50")
        self.assertEqual(body_usd["item"]["cost_unit_price_display"], "$120.25")

        # 3. 入力エラー各種（DBが変更されないことも検証）
        base_payload = {
            "name": "編集後品目",
            "model_number": "NEW-002",
            "maker_name": "新メーカー",
            "category_id": str(cat2.pk),
            "unit": "台",
            "currency": "JPY",
            "standard_unit_price": "2500",
            "standard_cost_unit_price": "1500",
            "is_active": True,
        }
        invalid_cases = [
            {**base_payload, "name": "   "},
            {**base_payload, "model_number": other_item.model_number},
            {**base_payload, "standard_unit_price": "-100"},
            {**base_payload, "standard_unit_price": "abc"},
            {**base_payload, "currency": "JPY", "standard_unit_price": "1200.50"},
            {**base_payload, "category_id": "not-a-uuid"},
        ]
        for payload in invalid_cases:
            res_err = self.client.post(
                inline_url,
                data=json.dumps(payload),
                content_type="application/json",
            )
            self.assertEqual(res_err.status_code, 400)
            self.assertFalse(res_err.json()["ok"])
            self.assertTrue(res_err.json()["error"])

        with override_settings(ENABLED_CURRENCIES=["JPY"]):
            res_cur_err = self.client.post(
                inline_url,
                data=json.dumps({**base_payload, "currency": "USD", "standard_unit_price": "10.00"}),
                content_type="application/json",
            )
            self.assertEqual(res_cur_err.status_code, 400)
            self.assertFalse(res_cur_err.json()["ok"])

        target.refresh_from_db()
        self.assertEqual(target.name, "編集後品目")
        self.assertEqual(target.model_number, "NEW-002")
        self.assertEqual(target.currency, "USD")
        self.assertEqual(target.standard_unit_price, Decimal("199.50"))

    def test_item_list_pagination_per_page_count_and_back_navigation(self):
        from urllib.parse import parse_qs, urlparse

        cat = ItemCategory.objects.create(name="機器", sort_order=1, is_active=True)
        for i in range(1, 56):
            Item.objects.create(
                name=f"品目-{i:03d}",
                model_number=f"MDL-{i:03d}",
                maker_name="メーカーA" if i <= 30 else "メーカーB",
                category=cat,
                unit="個",
                currency="JPY",
                standard_unit_price=Decimal("1000"),
                is_active=True,
            )
        Item.objects.create(
            name="無効品目-999",
            model_number="MDL-999",
            maker_name="メーカーA",
            category=cat,
            unit="個",
            currency="JPY",
            standard_unit_price=Decimal("1000"),
            is_active=False,
        )

        self.client.force_login(self.manager)
        url = reverse("quotations:item_list")

        # 1. 既定（50件）と不正値フォールバック
        res_default = self.client.get(url)
        self.assertEqual(res_default.status_code, 200)
        self.assertEqual(res_default.context["per_page"], 50)
        self.assertEqual(res_default.context["per_page_choices"], [20, 50, 100])
        self.assertEqual(len(res_default.context["items"]), 50)
        self.assertTrue(res_default.context["is_paginated"])
        self.assertContains(res_default, "全 55 件中 1〜50 件を表示")
        self.assertContains(res_default, 'name="per_page"')

        res_invalid = self.client.get(url, {"per_page": "30"})
        self.assertEqual(res_invalid.context["per_page"], 50)
        self.assertEqual(len(res_invalid.context["items"]), 50)

        res_non_int = self.client.get(url, {"per_page": "abc"})
        self.assertEqual(res_non_int.context["per_page"], 50)

        # 2. per_page=20, sort=-name, page=2（件数表示・前後ページ・パラメータ引き継ぎ・BackNavigator）
        res_p2 = self.client.get(url, {"per_page": "20", "sort": "-name", "page": "2"})
        self.assertEqual(res_p2.status_code, 200)
        self.assertEqual(res_p2.context["per_page"], 20)
        self.assertEqual(len(res_p2.context["items"]), 20)
        items_p2 = list(res_p2.context["items"])
        self.assertEqual(items_p2[0].name, "品目-035")
        self.assertEqual(items_p2[-1].name, "品目-016")
        self.assertContains(res_p2, "全 55 件中 21〜40 件を表示")

        html_p2 = res_p2.content.decode("utf-8")
        # ページネーションリンクが per_page=20 と sort=-name を維持し、前へ/次へがプレーンテキストであること
        self.assertIn(">前へ</a>", html_p2)
        self.assertIn(">次へ</a>", html_p2)
        self.assertNotIn("‹", html_p2)
        self.assertNotIn("›", html_p2)
        self.assertIn("per_page=20", res_p2.context["sort_headers"]["name"]["url"])
        self.assertIn("per_page=20", res_p2.context["reset_sort_url"])
        self.assertIn('<input type="hidden" name="per_page" value="20">', html_p2)

        # BackNavigator のスタックに per_page / page / sort が含まれること
        back_url = res_p2.context["back"].back_stack[-1]["url"]
        self.assertIn("per_page=20", back_url)
        self.assertIn("page=2", back_url)
        self.assertIn("sort=-name", back_url)
        first_item = items_p2[0]
        expected_detail_prefix = reverse("quotations:item_detail", kwargs={"pk": first_item.pk})
        marker = f'href="{expected_detail_prefix}?back_stack='
        self.assertIn(marker, html_p2)
        start_idx = html_p2.index(f'href="{expected_detail_prefix}') + len('href="')
        end_idx = html_p2.index('"', start_idx)
        href = html_p2[start_idx:end_idx]
        back_token = parse_qs(urlparse(href).query)["back_stack"][0]
        padded = back_token + "=" * (-len(back_token) % 4)
        stack = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        self.assertEqual(stack[-1]["url"], back_url)

        # 3. 最終ページ（page=3）の件数表示と次へボタン無効化
        res_p3 = self.client.get(url, {"per_page": "20", "sort": "-name", "page": "3"})
        self.assertEqual(res_p3.status_code, 200)
        self.assertEqual(len(res_p3.context["items"]), 15)
        self.assertContains(res_p3, "全 55 件中 41〜55 件を表示")
        self.assertContains(
            res_p3,
            '<button type="button" class="app-pagination__button" disabled>次へ</button>',
            html=True,
        )

        # 4. per_page=100 で 1 ページに収まっても件数表示と表示件数セレクトが残ること
        res_100 = self.client.get(url, {"per_page": "100"})
        self.assertEqual(res_100.status_code, 200)
        self.assertFalse(res_100.context["is_paginated"])
        self.assertEqual(len(res_100.context["items"]), 55)
        self.assertContains(res_100, "全 55 件中 1〜55 件を表示")
        self.assertContains(res_100, 'id="itemPerPageSelect"')

        # 5. 絞り込み + ソート + per_page の併用（メーカーA=有効30+無効1=31件 -> per_page=20で2ページ）
        res_filtered = self.client.get(
            url,
            {"q": "品目-", "maker": "メーカーA", "active": "all", "sort": "name", "per_page": "20"},
        )
        self.assertEqual(res_filtered.status_code, 200)
        self.assertContains(res_filtered, "全 31 件中 1〜20 件を表示")
        html_filtered = res_filtered.content.decode("utf-8")
        self.assertIn('<input type="hidden" name="maker" value="メーカーA">', html_filtered)
        self.assertIn('<input type="hidden" name="active" value="all">', html_filtered)
        self.assertIn('<input type="hidden" name="sort" value="name">', html_filtered)

        # 6. 0件時は「全 0 件」が表示されること
        res_empty = self.client.get(url, {"q": "該当なしキーワードXYZ"})
        self.assertEqual(res_empty.status_code, 200)
        self.assertContains(res_empty, "全 0 件")
        self.assertNotContains(res_empty, "件中")

    def test_item_inline_edit_csrf_reedit_resilience_and_hig_button_colors(self):
        import re
        from django.test import Client

        cat = ItemCategory.objects.create(name="機器", sort_order=1, is_active=True)
        item = Item.objects.create(
            name="CSRF検証品目",
            model_number="CSRF-001",
            maker_name="メーカーA",
            category=cat,
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("1000"),
            standard_cost_unit_price=Decimal("600"),
            is_active=True,
        )

        # 1. enforce_csrf_checks=True で一覧内の CSRF トークンを取得して 2 回連続インライン更新できること
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.manager)
        list_url = reverse("quotations:item_list")
        res_list = csrf_client.get(list_url)
        self.assertEqual(res_list.status_code, 200)
        html_list = res_list.content.decode("utf-8")

        m = re.search(
            r'id="itemInlineCsrfForm"[^>]*>\s*<input[^>]*name="csrfmiddlewaretoken"\s+value="([^"]+)"',
            html_list,
        )
        self.assertIsNotNone(m)
        csrf_token = m.group(1)

        inline_url = reverse("quotations:item_inline_edit", kwargs={"pk": item.pk})

        # CSRF トークンなしでは 403 JSON（message 付き）が返り、クライアントが message を拾えること
        res_no_csrf = csrf_client.post(
            inline_url,
            data=json.dumps({"name": "失敗するはず"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(res_no_csrf.status_code, 403)
        err_json = res_no_csrf.json()
        self.assertFalse(err_json["ok"])
        self.assertEqual(err_json["error"], "csrf_failed")
        self.assertTrue(err_json["message"])

        # 正しい CSRF トークンで 1 回目更新 → 連続して 2 回目更新が成功すること
        for idx, new_price in enumerate(("1500", "2200"), start=1):
            res_post = csrf_client.post(
                inline_url,
                data=json.dumps(
                    {
                        "name": f"CSRF検証品目-{idx}",
                        "model_number": "CSRF-001",
                        "maker_name": "メーカーA",
                        "category_id": str(cat.pk),
                        "unit": "台",
                        "currency": "JPY",
                        "standard_unit_price": new_price,
                        "standard_cost_unit_price": "600",
                        "is_active": True,
                    }
                ),
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf_token,
                HTTP_X_REQUESTED_WITH="XMLHttpRequest",
            )
            self.assertEqual(res_post.status_code, 200)
            self.assertTrue(res_post.json()["ok"])

        item.refresh_from_db()
        self.assertEqual(item.name, "CSRF検証品目-2")
        self.assertEqual(item.standard_unit_price, Decimal("2200"))

        # 2. JS 側の確定ボタン復旧・二重送信防止・CSRF/エラー表示処理の確認
        self.assertIn("setRowButtonsDisabled(tr, false);", html_list)
        self.assertIn("credentials: 'same-origin'", html_list)
        self.assertIn("res.data.message || res.data.error", html_list)
        self.assertIn("tr.dataset.saving === '1'", html_list)
        self.assertIn(".item-inline-alert[hidden]", html_list)

        # 3. HIG ボタン色整合（編集・変更・既存行の確定＝緑 / 新規作成＝青）
        self.assertContains(
            res_list,
            '<button type="button" class="app-btn app-btn--success app-btn--sm js-item-edit-confirm">確定</button>',
            html=True,
        )
        self.assertContains(
            res_list,
            '<button type="button" class="app-btn app-btn--secondary app-btn--sm js-item-edit-cancel">キャンセル</button>',
            html=True,
        )
        self.assertContains(
            res_list,
            '<button type="submit" class="app-btn app-btn--success app-btn--sm">変更</button>',
            html=True,
        )

        res_detail = csrf_client.get(reverse("quotations:item_detail", kwargs={"pk": item.pk}))
        self.assertEqual(res_detail.status_code, 200)
        self.assertContains(res_detail, 'class="app-btn app-btn--success">編集する</a>')

        res_create = csrf_client.get(reverse("quotations:item_create"))
        self.assertEqual(res_create.status_code, 200)
        self.assertContains(
            res_create,
            '<button type="submit" class="app-btn app-btn--primary">保存する</button>',
            html=True,
        )

        res_edit = csrf_client.get(reverse("quotations:item_edit", kwargs={"pk": item.pk}))
        self.assertEqual(res_edit.status_code, 200)
        self.assertContains(
            res_edit,
            '<button type="submit" class="app-btn app-btn--success">保存する</button>',
            html=True,
        )

    def test_item_list_spin_buttons_hidden_and_internal_memo_column_toggle_and_inline_edit(self):
        cat = ItemCategory.objects.create(name="機器", sort_order=1, is_active=True)
        long_memo = "仕入先A向けの特別条件メモ：最低発注数量10台以上で5%値引対象、納期通常2週間。"
        item = Item.objects.create(
            name="メモ検証品目",
            model_number="MEMO-001",
            maker_name="メーカーA",
            category=cat,
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("3000"),
            standard_cost_unit_price=Decimal("1800"),
            memo=long_memo,
            is_active=True,
        )

        url = reverse("quotations:item_list")

        # 1. 原価・管理権限あり：スピンボタン非表示CSS・緑色の確定ボタン・社内メモ列と表示切替・title属性
        self.client.force_login(self.manager)
        res_mgr = self.client.get(url)
        self.assertEqual(res_mgr.status_code, 200)
        html_mgr = res_mgr.content.decode("utf-8")

        for css_rule in (
            "::-webkit-outer-spin-button",
            "::-webkit-inner-spin-button",
            "-webkit-appearance: none;",
            "-moz-appearance: textfield;",
            "appearance: textfield;",
            ".item-col-memo",
            ".item-list-table.item-memo-hidden .item-col-memo",
            "quotation_item_list_show_memo",
        ):
            self.assertIn(css_rule, html_mgr)

        self.assertContains(
            res_mgr,
            '<button type="button" class="app-btn app-btn--success app-btn--sm js-item-edit-confirm">確定</button>',
            html=True,
        )
        self.assertContains(
            res_mgr,
            '<button type="button" class="app-btn app-btn--secondary app-btn--sm js-item-edit-cancel">キャンセル</button>',
            html=True,
        )
        self.assertContains(res_mgr, 'id="itemMemoColumnToggle"')
        self.assertContains(res_mgr, "社内メモを表示")
        self.assertIn("item-memo-hidden", html_mgr)
        self.assertContains(
            res_mgr,
            f'<td class="item-col-memo js-item-memo-cell" title="{long_memo}">{long_memo}</td>',
            html=True,
        )
        self.assertIn(f'data-memo="{long_memo}"', html_mgr)
        self.assertIn("memoTd.title = memoVal;", html_mgr)

        # 左端トグル（app-radio-toggle・justify-content: flex-start）、モーダル要素、操作列左端の詳細ボタン
        self.assertIn("justify-content: flex-start;", html_mgr)
        self.assertIn('class="app-radio-toggle item-memo-toggle"', html_mgr)
        self.assertIn('id="itemMemoModal"', html_mgr)
        self.assertIn('id="itemMemoModalTextarea"', html_mgr)
        self.assertContains(
            res_mgr,
            '<button type="button" class="app-btn app-btn--success js-item-memo-save">確定</button>',
            html=True,
        )
        self.assertContains(
            res_mgr,
            '<button type="button" class="app-btn app-btn--secondary js-item-memo-cancel">キャンセル</button>',
            html=True,
        )
        self.assertIn('title="詳細"', html_mgr)
        self.assertIn('aria-label="詳細"', html_mgr)
        self.assertIn("bi-search", html_mgr)
        detail_pos = html_mgr.index('title="詳細"')
        edit_pos = html_mgr.index('class="item-inline-icon-btn js-item-edit-start"')
        self.assertLess(detail_pos, edit_pos)

        # 列順が カテゴリー → メーカー → 品名 → 型番 → ... → 社内メモ → 通貨 → 状態 の順に並んでいること
        thead_html = html_mgr[html_mgr.index("<thead>") : html_mgr.index("</thead>")]
        self.assertLess(thead_html.index('class="item-col-category"'), thead_html.index('class="item-col-maker"'))
        self.assertLess(thead_html.index('class="item-col-maker"'), thead_html.index('class="item-col-name"'))
        self.assertLess(thead_html.index('class="item-col-name"'), thead_html.index('class="item-col-model"'))
        self.assertLess(thead_html.index('class="item-col-memo"'), thead_html.index('class="item-col-currency"'))
        self.assertLess(thead_html.index('class="item-col-currency"'), thead_html.index('class="item-col-status"'))

        # 2. 見積閲覧者（原価閲覧あり・品目管理なし）：社内メモ列とトグルが表示され、モーダルは読み取り専用、操作列に詳細リンクはあること
        self.client.force_login(self.quote_viewer)
        res_qv = self.client.get(url)
        self.assertEqual(res_qv.status_code, 200)
        html_qv = res_qv.content.decode("utf-8")
        self.assertContains(res_qv, 'id="itemMemoColumnToggle"')
        self.assertContains(res_qv, f'title="{long_memo}"')
        self.assertIn('id="itemMemoModal"', html_qv)
        self.assertNotIn("js-item-memo-save", html_qv.split("<script>")[0])
        self.assertIn('title="詳細"', html_qv)
        self.assertIn("bi-search", html_qv)
        self.assertLess(
            html_qv.index("applyMemoVisibility"),
            html_qv.index("if (!table || !catDataEl || !curDataEl) return;"),
        )

        # 3. 請求閲覧者（原価閲覧なし）：社内メモ列・トグル・モーダル・メモ本文が出ないこと、操作列の詳細リンクはあること
        self.client.force_login(self.invoice_viewer)
        res_iv = self.client.get(url)
        self.assertEqual(res_iv.status_code, 200)
        html_iv = res_iv.content.decode("utf-8")
        self.assertNotIn('id="itemMemoColumnToggle"', html_iv)
        self.assertNotIn('id="itemMemoModal"', html_iv)
        self.assertNotIn('class="item-col-memo', html_iv)
        self.assertNotIn("data-memo=", html_iv)
        self.assertNotIn(long_memo, html_iv)
        self.assertIn('title="詳細"', html_iv)

        # 4. モーダル保存と同じ部分ペイロード（name + memo）でも他項目を維持したまま社内メモを更新できること
        self.client.force_login(self.manager)
        inline_url = reverse("quotations:item_inline_edit", kwargs={"pk": item.pk})
        modal_memo = "モーダルから保存された社内メモ全文。"
        res_modal_post = self.client.post(
            inline_url,
            data=json.dumps({"name": item.name, "memo": f"  {modal_memo}  "}),
            content_type="application/json",
        )
        self.assertEqual(res_modal_post.status_code, 200)
        self.assertEqual(res_modal_post.json()["item"]["memo"], modal_memo)
        item.refresh_from_db()
        self.assertEqual(item.memo, modal_memo)
        self.assertEqual(item.standard_unit_price, Decimal("3000"))
        self.assertEqual(item.standard_cost_unit_price, Decimal("1800"))

        # 5. インライン行編集 API でも社内メモを更新し、レスポンスと DB が同期されること
        self.client.force_login(self.manager)
        inline_url = reverse("quotations:item_inline_edit", kwargs={"pk": item.pk})
        updated_memo = "更新後社内メモ：2027年価格改定予定、別紙価格表を参照。"
        res_post = self.client.post(
            inline_url,
            data=json.dumps(
                {
                    "name": item.name,
                    "model_number": item.model_number,
                    "maker_name": item.maker_name,
                    "category_id": str(cat.pk),
                    "unit": item.unit,
                    "currency": item.currency,
                    "standard_unit_price": "3000",
                    "standard_cost_unit_price": "1800",
                    "memo": f"  {updated_memo}  ",
                    "is_active": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res_post.status_code, 200)
        body = res_post.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["item"]["memo"], updated_memo)
        item.refresh_from_db()
        self.assertEqual(item.memo, updated_memo)
