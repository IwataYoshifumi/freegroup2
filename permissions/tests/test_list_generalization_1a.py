"""段階1a（共通部品の一般化）のテスト。

スケジュール・タスク・施設予約 仕様書 v1.02 §17「段階1aの内容」・§5.6。
旗②③を「あり」にしたときに列へ保存する結合テストは、モデルができる1bで行う。
"""

from dataclasses import replace
from unittest import mock

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import resolve, reverse

from accounts.models import Role
from actionlogs.models import ActionLog
from common.list_colors import (
    FALLBACK_BACKGROUND_COLOR,
    FALLBACK_TEXT_COLOR,
    LIST_COLOR_PALETTE,
    calc_effective_list_colors,
    calc_next_list_color,
)
from companies.models import Company
from deals.models import Deal, DealList, DealListPreference
from permissions import list_services
from permissions.admin import (
    AccessScopedAdminMixin,
    BaseAccessScopedListAdmin,
    _can_change_scoped_admin_obj,
    _can_delete_scoped_admin_obj,
    _filter_known_admin_queryset,
    _filter_related_admin_queryset,
    _filter_scoped_admin_queryset,
)
from permissions.list_forms import EntityListForm
from permissions.list_pref_services import (
    ListPrefColorNameForm,
    build_all_editable_hidden_warning,
    normalize_display_name,
    save_list_colors,
)
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.list_views import EntityListCreateView, EntityListIndexView
from permissions.models import validate_color_pair
from permissions.services import AccessListService
from permissions.test_helpers import get_or_create_test_deal_list

User = get_user_model()


def _patch_spec(key: str, **flags):
    """指定したリスト種別の旗を一時的に差し替える。"""
    return mock.patch.dict(
        LIST_SPEC_BY_KEY, {key: replace(LIST_SPEC_BY_KEY[key], **flags)}
    )


def _contrast_ratio(color_a: str, color_b: str) -> float:
    def _luminance(value: str) -> float:
        channels = []
        for index in (1, 3, 5):
            c = int(value[index : index + 2], 16) / 255
            channels.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
        r, g, b = channels
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    high, low = sorted((_luminance(color_a), _luminance(color_b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


class ListColorTests(SimpleTestCase):
    def test_palette_matches_spec_table(self):
        """§4.1.1 の表の24組と、表に載っているコントラスト比が一致する。"""
        expected = [
            12.6, 12.3, 14.0, 11.2, 11.2, 10.9, 10.7, 11.6, 12.5, 10.7, 10.4, 12.0,
            6.7, 5.0, 6.5, 5.2, 7.0, 6.0, 5.4, 6.9, 5.0, 10.4, 11.3, 14.7,
        ]  # fmt: skip
        actual = [
            round(_contrast_ratio(c.background_color, c.text_color), 1)
            for c in LIST_COLOR_PALETTE
        ]
        self.assertEqual(actual, expected)
        pairs = {(c.background_color, c.text_color) for c in LIST_COLOR_PALETTE}
        self.assertEqual(len(pairs), 24)

    def test_next_color_takes_least_used_in_table_order(self):
        pairs = [(c.background_color, c.text_color) for c in LIST_COLOR_PALETTE]
        self.assertEqual(calc_next_list_color([]), pairs[0])
        self.assertEqual(calc_next_list_color(pairs[:1]), pairs[1])
        # 大文字で保存されていても同じ組として数える
        self.assertEqual(
            calc_next_list_color([(pairs[0][0].upper(), pairs[0][1].upper())]), pairs[1]
        )
        # 表にない色は数えない
        self.assertEqual(calc_next_list_color([("#000000", "#ffffff")]), pairs[0])
        # 使い切ったら先頭から重ねる
        self.assertEqual(calc_next_list_color(pairs), pairs[0])
        # 空きができた色が先に戻る
        self.assertEqual(calc_next_list_color(pairs[:4] + pairs[5:]), pairs[4])

    def test_effective_colors_are_decided_as_a_pair(self):
        self.assertEqual(
            calc_effective_list_colors("#111111", "#222222", "#333333", "#444444"),
            ("#111111", "#222222"),
        )
        self.assertEqual(
            calc_effective_list_colors("#111111", "", "#333333", "#444444"),
            ("#333333", "#444444"),
        )
        self.assertEqual(
            calc_effective_list_colors("", ""),
            (FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR),
        )

    def test_validate_color_pair(self):
        self.assertEqual(
            validate_color_pair(" #ABCDEF ", "#000000"), ("#abcdef", "#000000")
        )
        self.assertEqual(validate_color_pair(None, ""), ("", ""))
        for bg, fg in (("#abcdef", ""), ("", "#000000"), ("red", "#000000")):
            with self.assertRaises(ValidationError):
                validate_color_pair(bg, fg)

    def test_display_name_is_stripped(self):
        self.assertEqual(normalize_display_name("　 自分の予定 "), "自分の予定")
        self.assertEqual(normalize_display_name(" 　 "), "")
        self.assertEqual(normalize_display_name(None), "")

        form = ListPrefColorNameForm({"display_name": " a "})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["display_name"], "a")
        self.assertFalse(ListPrefColorNameForm({"display_name": "a" * 101}).is_valid())


class ListFlagTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.su = User.objects.create_superuser(
            username="flag1a_su", email="su1a@example.jp", password="pw"
        )
        cls.deal_list = get_or_create_test_deal_list(created_by=cls.su)
        cls.spec = LIST_SPEC_BY_KEY["deal_list"]

    def _request(self, url_name):
        path = reverse(url_name)
        request = RequestFactory().get(path)
        request.user = self.su
        request.session = self.client.session
        request.resolver_match = resolve(path)
        return request

    def test_existing_five_lists_keep_current_flags(self):
        current_keys = (
            "deal_list",
            "person_list",
            "quotation_list",
            "campaign_list",
            "activity_list",
        )
        for spec in (LIST_SPEC_BY_KEY[key] for key in current_keys):
            self.assertTrue(spec.has_edit_scope, spec.key)
            self.assertFalse(spec.has_default_color, spec.key)
            self.assertFalse(spec.has_display_name, spec.key)
            self.assertFalse(spec.has_sort_order, spec.key)

    def test_form_and_screens_without_edit_scope(self):
        spec = replace(self.spec, has_edit_scope=False)
        self.assertNotIn("edit_scope", EntityListForm(spec=spec, user=self.su).fields)
        self.assertIn("edit_scope", EntityListForm(spec=self.spec, user=self.su).fields)

        for view_class, url_name in (
            (EntityListIndexView, self.spec.list_url_name),
            (EntityListCreateView, self.spec.create_url_name),
        ):
            with_scope = view_class.as_view(list_spec=self.spec)(
                self._request(url_name)
            )
            without = view_class.as_view(list_spec=spec)(self._request(url_name))
            self.assertIn("編集範囲", with_scope.content.decode())
            self.assertNotIn("編集範囲", without.content.decode())

    def test_services_without_edit_scope(self):
        spec = replace(self.spec, has_edit_scope=False)
        acl = self.deal_list.access_list
        obj = list_services.create_entity_list(
            spec, name="範囲なし", access_list=acl, operator=self.su
        )
        list_services.update_entity_list(
            spec, obj, name="範囲なし2", access_list=acl, operator=self.su
        )
        created = ActionLog.objects.get(action="deal_list_created")
        updated = ActionLog.objects.get(action="deal_list_updated")
        self.assertNotIn("edit_scope", created.data)
        self.assertNotIn("edit_scope", updated.data["before"])
        self.assertNotIn("edit_scope", updated.data["after"])

    def test_setup_skips_list_kinds_without_table(self):
        tables = [
            name
            for name in connection.introspection.table_names()
            if name != DealList._meta.db_table
        ]
        DealList.objects.all().delete()
        with mock.patch.object(
            connection.introspection, "table_names", return_value=tables
        ):
            result = AccessListService.setup_initial_acls(superuser=self.su)
        self.assertNotIn("deal_list", result.default_lists)
        self.assertIn("person_list", result.default_lists)
        self.assertFalse(DealList.objects.exists())

    def test_default_color_is_assigned_only_when_both_empty(self):
        model_cls = mock.Mock()
        first = LIST_COLOR_PALETTE[0]
        model_cls.objects.values_list.return_value = [
            (first.background_color, first.text_color)
        ]
        second = LIST_COLOR_PALETTE[1]
        self.assertEqual(
            list_services._default_color_values(model_cls, None, None),
            {
                "default_background_color": second.background_color,
                "default_text_color": second.text_color,
            },
        )
        self.assertEqual(
            list_services._default_color_values(model_cls, "#000000", "#FFFFFF"),
            {"default_background_color": "#000000", "default_text_color": "#ffffff"},
        )
        with self.assertRaises(ValidationError):
            list_services._default_color_values(model_cls, "#000000", "")

    def test_model_clean_checks_default_color_pair(self):
        obj = DealList.objects.get(pk=self.deal_list.pk)
        obj.default_background_color = "#000000"
        obj.default_text_color = ""
        obj.clean()  # 旗なしの種類は見ない
        with _patch_spec("deal_list", has_default_color=True):
            with self.assertRaises(ValidationError):
                obj.clean()

    def test_hidden_warning_differs_for_display_name_kinds(self):
        self.assertIn(
            "「非表示のリストも含める」", build_all_editable_hidden_warning("deal_list")
        )
        with _patch_spec("deal_list", has_display_name=True):
            message = build_all_editable_hidden_warning("deal_list")
        self.assertIn("一覧・検索には出ます", message)
        self.assertNotIn("「非表示のリストも含める」", message)

    def test_user_colors_must_be_a_pair_only_for_display_name_kinds(self):
        save_list_colors(
            user=self.su,
            kind="deal_list",
            target_list=self.deal_list,
            background_color="#000000",
        )
        with _patch_spec("deal_list", has_display_name=True):
            with self.assertRaises(ValidationError):
                save_list_colors(
                    user=self.su,
                    kind="deal_list",
                    target_list=self.deal_list,
                    background_color="#000000",
                )
            save_list_colors(
                user=self.su,
                kind="deal_list",
                target_list=self.deal_list,
                background_color="#000000",
                text_color="#FFFFFF",
            )
        pref = DealListPreference.objects.get(user=self.su)
        self.assertEqual(pref.text_color, "#ffffff")

    def test_management_list_keeps_hidden_rows_for_display_name_kinds(self):
        hidden = {self.deal_list.pk: {"is_hidden": True}}
        with mock.patch(
            "permissions.list_pref_services.get_list_pref_map", return_value=hidden
        ):
            view = EntityListIndexView.as_view(list_spec=self.spec)
            current = view(self._request(self.spec.list_url_name)).content.decode()
            spec = replace(self.spec, has_display_name=True)
            view = EntityListIndexView.as_view(list_spec=spec)
            flagged = view(self._request(self.spec.list_url_name)).content.decode()
        self.assertNotIn(self.deal_list.name, current)
        self.assertIn("非表示のリストも含める", current)
        self.assertIn(self.deal_list.name, flagged)
        self.assertNotIn("非表示のリストも含める", flagged)

    def test_preference_screen_is_unchanged_without_flags(self):
        self.client.force_login(self.su)
        html = self.client.get(reverse("permissions:list_pref_index")).content.decode()
        # 案件リストの行のボタンには、表示名・既定の色の属性が付かない
        start = html.index(f'data-list-id="{self.deal_list.pk}"')
        button = html[start : html.index("</button>", start)]
        for marker in ("data-has-display-name", "data-default-bg", "色・表示名"):
            self.assertNotIn(marker, button)
        self.assertIn("<span>色</span>", button)

    def test_preference_screen_with_flags(self):
        self.client.force_login(self.su)
        with (
            _patch_spec("deal_list", has_default_color=True, has_display_name=True),
            mock.patch.object(DealList, "default_background_color", "", create=True),
            mock.patch.object(DealList, "default_text_color", "", create=True),
            mock.patch(
                "permissions.list_pref_views.get_list_pref_map",
                side_effect=lambda user, kind: (
                    {self.deal_list.pk: {"display_name": "自分の案件"}}
                    if kind == "deal_list"
                    else {}
                ),
            ),
        ):
            response = self.client.get(reverse("permissions:list_pref_index"))
        html = response.content.decode()
        self.assertIn('id="jsDisplayNameRow"', html)
        self.assertIn('id="jsListDefaultRow"', html)
        self.assertIn('data-display-name="自分の案件"', html)
        self.assertIn(f'data-default-bg="{FALLBACK_BACKGROUND_COLOR}"', html)
        self.assertIn(f"元の名前：{self.deal_list.name}", html)
        self.assertIn(">自分の案件</span>", html)


class AdminUnknownModelTests(TestCase):
    """§5.6：そのAdmin自身のモデルは、分岐がなければ 0件・変更不可・削除不可。"""

    @classmethod
    def setUpTestData(cls):
        role, _ = Role.objects.get_or_create(code="sales", defaults={"name": "営業"})
        cls.su = User.objects.create_superuser(
            username="adm1a_su", email="adm1a_su@example.jp", password="pw"
        )
        cls.staff = User.objects.create_user(
            username="adm1a_staff",
            email="adm1a@example.jp",
            password="pw",
            role=role,
            is_staff=True,
        )
        cls.staff.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label__in=["companies", "deals", "activities"]
            )
        )
        cls.company = Company.objects.create(organization="テスト会社")

    def _request(self, user):
        request = RequestFactory().get("/admin/")
        request.user = User.objects.get(pk=user.pk)
        return request

    def test_unknown_model_is_empty_and_read_only(self):
        model_admin = type(
            "UnknownAdmin", (AccessScopedAdminMixin, admin.ModelAdmin), {}
        )(Company, admin.site)
        staff = self._request(self.staff)
        su = self._request(self.su)

        self.assertFalse(model_admin.get_queryset(staff).exists())
        found, _ = model_admin.get_search_results(staff, Company.objects.all(), "")
        self.assertFalse(found.exists())
        self.assertFalse(model_admin.has_change_permission(staff, self.company))
        self.assertFalse(model_admin.has_delete_permission(staff, self.company))
        self.assertFalse(
            _can_change_scoped_admin_obj(Company, self.staff, self.company)
        )
        self.assertFalse(
            _can_delete_scoped_admin_obj(Company, self.staff, self.company)
        )

        self.assertTrue(model_admin.get_queryset(su).exists())
        self.assertTrue(model_admin.has_change_permission(su, self.company))
        self.assertTrue(model_admin.has_delete_permission(su, self.company))

        qs = Company.objects.all()
        self.assertFalse(
            _filter_scoped_admin_queryset(Company, self.staff, qs).exists()
        )
        self.assertTrue(
            _filter_related_admin_queryset(Company, self.staff, qs).exists()
        )

    def test_user_and_company_choices_are_not_emptied_for_staff(self):
        request = self._request(self.staff)
        deal_admin = admin.site._registry[Deal]
        for field_name in ("owner", "company"):
            field = deal_admin.formfield_for_foreignkey(
                Deal._meta.get_field(field_name), request
            )
            self.assertTrue(field.queryset.exists(), field_name)

    def test_every_scoped_admin_model_has_a_branch(self):
        checked = 0
        for model, model_admin in admin.site._registry.items():
            if not isinstance(model_admin, AccessScopedAdminMixin):
                continue
            checked += 1
            self.assertIsNotNone(
                _filter_known_admin_queryset(
                    model, self.staff, model._default_manager.all()
                ),
                f"{model._meta.label} に Admin の絞り込みの分岐がありません。",
            )
        self.assertGreaterEqual(checked, 23)

    def test_list_admin_without_edit_scope_drops_the_column(self):
        with _patch_spec("deal_list", has_edit_scope=False):
            flagged = BaseAccessScopedListAdmin(DealList, admin.site)
        current = BaseAccessScopedListAdmin(DealList, admin.site)
        self.assertNotIn("edit_scope", flagged.list_display)
        self.assertNotIn("edit_scope", flagged.list_filter)
        self.assertIn("edit_scope", current.list_display)
        self.assertIn("edit_scope", current.list_filter)
