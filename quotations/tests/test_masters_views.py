"""マスタ画面（自社設定・品目・品目カテゴリー）とフォント資産の検証テスト（仕様書 §5.1 / §5.9 / §5.10）。"""

from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse
from reportlab.pdfbase.ttfonts import TTFont

from actionlogs.models import ActionLog
from quotations.models import CompanyProfile, Item, ItemCategory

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

    def test_item_category_and_item_crud_and_cost_visibility(self):
        self.client.force_login(self.manager)

        # カテゴリー登録・一覧
        res_cat = self.client.post(
            reverse("quotations:item_category_create"),
            {"name": "ネットワーク機器", "sort_order": "1", "is_active": "on"},
        )
        self.assertRedirects(res_cat, reverse("quotations:item_category_list"))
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
