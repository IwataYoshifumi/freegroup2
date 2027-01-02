"""Step 1 マスタ画面の不具合修正（BackNavigator / 重複型番文言 / 通貨表示）の再発防止テスト。"""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Role
from quotations.models import Item, ItemCategory

User = get_user_model()


class MasterScreenBugfixTests(TestCase):
    """Chrome 実機確認で見つかった Step 1 マスタ画面 4 件の修正検証。"""

    @classmethod
    def setUpTestData(cls):
        viewer_role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
        cls.user = User.objects.create_user(
            username="masters_bugfix_admin",
            password="pw",
            role=viewer_role,
        )
        cls.user.groups.add(Group.objects.get(name="document_admin"))

    def setUp(self):
        self.client.force_login(self.user)

    @override_settings(DEBUG=True)
    def test_item_category_list_and_save_redirects_return_200_under_debug(self):
        """DEBUG=True でも品目カテゴリー一覧と削除後の遷移先が 200 で開くこと。"""
        import json

        list_url = reverse("quotations:item_category_list")
        res = self.client.get(list_url)
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "品目カテゴリー一覧")

        create_res = self.client.post(
            reverse("quotations:item_category_inline_create"),
            data=json.dumps({"name": "サーバー", "parent_id": None}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(create_res.status_code, 200)
        cat = ItemCategory.objects.get(name="サーバー")

        edit_res = self.client.post(
            reverse("quotations:item_category_inline_rename", kwargs={"pk": cat.pk}),
            data=json.dumps({"name": "サーバー機器"}),
            content_type="application/json",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(edit_res.status_code, 200)

        del_res = self.client.post(
            reverse("quotations:item_category_delete", kwargs={"pk": cat.pk}),
            follow=True,
        )
        self.assertEqual(del_res.status_code, 200)
        self.assertRedirects(del_res, list_url)
        self.assertFalse(ItemCategory.objects.filter(pk=cat.pk).exists())

    @override_settings(DEBUG=True)
    def test_item_detail_and_save_redirects_return_200_under_debug(self):
        """DEBUG=True でも品目詳細と登録・編集後の遷移先が 200 で開くこと。"""
        # 登録後のリダイレクト先（品目詳細）が 200 で開く
        create_res = self.client.post(
            reverse("quotations:item_create"),
            {
                "name": "ノートPC",
                "maker_name": "ExampleTech",
                "model_number": "NB-100",
                "unit": "台",
                "currency": "JPY",
                "standard_unit_price": "150000",
                "sort_order": 1,
                "is_active": True,
            },
            follow=True,
        )
        self.assertEqual(create_res.status_code, 200)
        item = Item.objects.get(model_number="NB-100")
        detail_url = reverse("quotations:item_detail", kwargs={"pk": item.pk})
        self.assertRedirects(create_res, detail_url)
        self.assertContains(create_res, "ノートPC")

        # 一覧からの遷移（back_stack 付き）を含め、詳細画面が 200 で開く
        list_res = self.client.get(reverse("quotations:item_list"))
        self.assertEqual(list_res.status_code, 200)
        detail_res = self.client.get(detail_url)
        self.assertEqual(detail_res.status_code, 200)

        # 編集後のリダイレクト先（品目詳細）も 200 で開く
        edit_res = self.client.post(
            reverse("quotations:item_edit", kwargs={"pk": item.pk}),
            {
                "name": "ノートPC Pro",
                "maker_name": "ExampleTech",
                "model_number": "NB-100",
                "unit": "台",
                "currency": "JPY",
                "standard_unit_price": "180000",
                "sort_order": 1,
                "is_active": True,
            },
            follow=True,
        )
        self.assertEqual(edit_res.status_code, 200)
        self.assertRedirects(edit_res, detail_url)
        self.assertContains(edit_res, "ノートPC Pro")

    def test_duplicate_model_number_error_hides_constraint_name_and_allows_blank(self):
        """重複型番のエラーに内部制約名が出ず、利用者向け日本語メッセージが出ること。"""
        Item.objects.create(
            name="既存品目",
            model_number="DUP-001",
            currency="JPY",
            standard_unit_price=Decimal("1000"),
        )
        Item.objects.create(
            name="型番なし品目1",
            model_number="",
            currency="JPY",
            standard_unit_price=Decimal("1000"),
        )

        # 新規登録画面で重複型番を送信
        res = self.client.post(
            reverse("quotations:item_create"),
            {
                "name": "重複品目",
                "model_number": "DUP-001",
                "currency": "JPY",
                "standard_unit_price": "2000",
                "sort_order": 0,
                "is_active": True,
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "この型番の品目はすでに登録されています。")
        self.assertNotContains(res, "unique_non_empty_item_model_number")

        # 編集画面で別品目を既存型番に変更した場合も同様
        other = Item.objects.create(
            name="別品目",
            model_number="OTHER-001",
            currency="JPY",
            standard_unit_price=Decimal("3000"),
        )
        edit_res = self.client.post(
            reverse("quotations:item_edit", kwargs={"pk": other.pk}),
            {
                "name": "別品目",
                "model_number": "DUP-001",
                "currency": "JPY",
                "standard_unit_price": "3000",
                "sort_order": 0,
                "is_active": True,
            },
        )
        self.assertEqual(edit_res.status_code, 200)
        self.assertContains(edit_res, "この型番の品目はすでに登録されています。")
        self.assertNotContains(edit_res, "unique_non_empty_item_model_number")

        # モデル直接検証（full_clean）でも制約名は出ない
        dup_item = Item(name="直接検証", model_number="DUP-001", currency="JPY")
        with self.assertRaises(ValidationError) as cm:
            dup_item.full_clean()
        self.assertIn("この型番の品目はすでに登録されています。", str(cm.exception))
        self.assertNotIn("unique_non_empty_item_model_number", str(cm.exception))

        # 空型番は重複として拒否されないこと
        blank_res = self.client.post(
            reverse("quotations:item_create"),
            {
                "name": "型番なし品目2",
                "model_number": "",
                "currency": "JPY",
                "standard_unit_price": "1500",
                "sort_order": 0,
                "is_active": True,
            },
            follow=True,
        )
        self.assertEqual(blank_res.status_code, 200)
        self.assertTrue(Item.objects.filter(name="型番なし品目2").exists())

    def test_item_list_and_detail_display_currency_with_label(self):
        """品目一覧と品目詳細で通貨がフォームと同じ表示（日本円 (JPY) 等）になること。"""
        jpy_item = Item.objects.create(
            name="国内ライセンス",
            model_number="CUR-JPY",
            currency="JPY",
            standard_unit_price=Decimal("10000"),
        )
        usd_item = Item.objects.create(
            name="海外ライセンス",
            model_number="CUR-USD",
            currency="USD",
            standard_unit_price=Decimal("100.00"),
        )

        list_res = self.client.get(reverse("quotations:item_list"))
        self.assertEqual(list_res.status_code, 200)
        self.assertContains(list_res, '<td class="item-col-currency">日本円 (JPY)</td>', html=True)
        self.assertContains(list_res, '<td class="item-col-currency">米ドル (USD)</td>', html=True)
        self.assertNotContains(list_res, '<td class="item-col-currency">JPY</td>', html=True)
        self.assertNotContains(list_res, '<td class="item-col-currency">USD</td>', html=True)

        detail_jpy = self.client.get(
            reverse("quotations:item_detail", kwargs={"pk": jpy_item.pk})
        )
        self.assertEqual(detail_jpy.status_code, 200)
        self.assertContains(detail_jpy, "<dd>日本円 (JPY)</dd>", html=True)
        self.assertNotContains(detail_jpy, "<dd>JPY</dd>", html=True)

        detail_usd = self.client.get(
            reverse("quotations:item_detail", kwargs={"pk": usd_item.pk})
        )
        self.assertEqual(detail_usd.status_code, 200)
        self.assertContains(detail_usd, "<dd>米ドル (USD)</dd>", html=True)
        self.assertNotContains(detail_usd, "<dd>USD</dd>", html=True)
