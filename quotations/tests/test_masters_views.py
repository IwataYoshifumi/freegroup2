"""マスタ画面（自社設定・品目・品目カテゴリー）とフォント資産の検証テスト（仕様書 §5.1 / §5.9 / §5.10）。"""

import base64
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

from actionlogs.models import ActionLog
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
        cls.no_perm_user = User.objects.create_user(username="no_perm", password="pw")
        cls.invoice_viewer = User.objects.create_user(username="inv_viewer", password="pw")
        cls.quote_viewer = User.objects.create_user(username="q_viewer", password="pw")
        cls.manager = User.objects.create_user(username="master_mgr", password="pw")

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
                logo_resp.close()
                seal_resp = self.client.get(seal_img_url)
                self.assertEqual(seal_resp.status_code, 200)
                seal_resp.close()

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

        # 別親の子を混ぜた並び替えはエラー
        with self.assertRaises(ValidationError):
            reorder_item_categories(self.manager, parent_id=p1.pk, ordered_ids=[c1.pk, p2.pk])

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
