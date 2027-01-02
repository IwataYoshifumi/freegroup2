"""段階1b（カレンダー・施設リスト・タスクリスト）のテスト。

スケジュール・タスク・施設予約 仕様書 v1.02 §4.1・§4.3・§5.4・§5.6・§16・§17。
段階1aの旗（編集範囲・既定の色・表示名・並び順）を、実際の列を使って確かめる。
"""

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.template import Context, Template
from django.test import RequestFactory, TestCase
from django.urls import reverse

from accounts.models import Role
from actionlogs.models import ActionLog
from common.list_colors import LIST_COLOR_PALETTE
from permissions import list_services
from permissions.list_registry import LIST_SPEC_BY_KEY, LIST_SPECS
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_acl,
    get_or_create_test_acl,
    get_or_create_test_calendar,
    get_or_create_test_deal_list,
    get_or_create_test_facility_list,
    get_or_create_test_task_list,
)
from facilities.models import FacilityList, FacilityListPreference
from schedules.models import Calendar, CalendarPreference
from tasks.models import TaskList, TaskListPreference

User = get_user_model()

NEW_KINDS = ("calendar_list", "facility_list", "task_list")


def _pair(index: int) -> tuple[str, str]:
    color = LIST_COLOR_PALETTE[index]
    return color.background_color, color.text_color


def _colors(obj) -> tuple[str, str]:
    return obj.default_background_color, obj.default_text_color


def _user(username: str, **extra):
    role, _ = Role.objects.get_or_create(code="sales", defaults={"name": "営業"})
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.jp",
        password="pw",
        role=role,
        **extra,
    )


def _grant(user, app_label: str, *codenames: str) -> None:
    user.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label=app_label, codename__in=codenames
        )
    )


class _Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.su = User.objects.create_superuser(
            username="b1_su", email="b1_su@example.jp", password="pw"
        )
        cls.acl = get_or_create_test_acl(created_by=cls.su)

    def _create(self, key: str, name: str, **kwargs):
        kwargs.setdefault("access_list", self.acl)
        if LIST_SPEC_BY_KEY[key].has_edit_scope:
            kwargs.setdefault("edit_scope", "all_editors")
        return list_services.create_entity_list(
            LIST_SPEC_BY_KEY[key], name=name, operator=self.su, **kwargs
        )


class RegistryTests(TestCase):
    def test_new_kinds_have_the_flags_of_the_spec(self):
        self.assertEqual(len(LIST_SPECS), 8)
        calendar, facility, task = (LIST_SPEC_BY_KEY[key] for key in NEW_KINDS)
        for spec in (calendar, task):
            self.assertTrue(spec.has_edit_scope, spec.key)
            self.assertTrue(spec.has_default_color, spec.key)
            self.assertTrue(spec.has_display_name, spec.key)
            self.assertTrue(spec.has_sort_order, spec.key)
        self.assertFalse(facility.has_edit_scope)
        self.assertFalse(facility.has_default_color)
        self.assertFalse(facility.has_display_name)
        self.assertFalse(facility.has_sort_order)

    def test_edit_scope_has_two_steps_and_facility_list_has_none(self):
        for model in (Calendar, TaskList):
            field = model._meta.get_field("edit_scope")
            self.assertEqual(
                [value for value, _ in field.choices], ["creator_only", "all_editors"]
            )
            self.assertEqual(field.default, "all_editors")
        names = {field.name for field in FacilityList._meta.get_fields()}
        self.assertNotIn("edit_scope", names)
        self.assertNotIn("default_background_color", names)


class DefaultColorTests(_Base):
    def test_new_lists_take_the_next_unused_color_per_kind(self):
        first = self._create("calendar_list", "予定A")
        second = self._create("calendar_list", "予定B")
        task = self._create("task_list", "作業A")
        self.assertEqual(_colors(first), _pair(0))
        self.assertEqual(_colors(second), _pair(1))
        # カレンダーとタスクリストは別々に数える
        self.assertEqual(_colors(task), _pair(0))

        # 削除で空いた色が先に戻る
        list_services.delete_entity_list(
            LIST_SPEC_BY_KEY["calendar_list"], first, operator=self.su
        )
        self.assertEqual(_colors(self._create("calendar_list", "予定C")), _pair(0))

    def test_chosen_color_is_kept_and_half_pair_is_rejected(self):
        obj = self._create(
            "calendar_list",
            "色指定",
            default_background_color="#ABCDEF",
            default_text_color="#000000",
        )
        self.assertEqual(_colors(obj), ("#abcdef", "#000000"))
        with self.assertRaises(ValidationError):
            self._create("calendar_list", "片方", default_background_color="#000000")
        self.assertFalse(Calendar.objects.filter(name="片方").exists())

    def test_update_keeps_or_clears_colors_and_logs_them(self):
        spec = LIST_SPEC_BY_KEY["task_list"]
        obj = self._create("task_list", "色の変更")

        def update(**colors):
            return list_services.update_entity_list(
                spec,
                obj,
                name="色の変更",
                access_list=self.acl,
                edit_scope="creator_only",
                operator=self.su,
                **colors,
            )

        self.assertEqual(_colors(update()), _pair(0))
        with self.assertRaises(ValidationError):
            update(default_background_color="", default_text_color="#000000")
        cleared = update(default_background_color="", default_text_color="")
        self.assertEqual(_colors(cleared), ("", ""))

        log = ActionLog.objects.filter(action="task_list_updated").latest("created_at")
        self.assertEqual(
            (
                log.data["before"]["default_background_color"],
                log.data["after"]["default_background_color"],
            ),
            (_pair(0)[0], ""),
        )

    def test_admin_add_assigns_a_color(self):
        obj = Calendar(name="管理画面から", access_list=self.acl)
        request = RequestFactory().post("/admin/")
        request.user = self.su
        admin.site._registry[Calendar].save_model(request, obj, None, change=False)
        self.assertEqual(_colors(obj), _pair(0))

    def test_setup_creates_the_three_default_lists_once(self):
        result = AccessListService.setup_initial_acls(superuser=self.su)
        for key in NEW_KINDS:
            self.assertTrue(result.default_lists[key]["created"], key)
        calendar = Calendar.objects.get(is_default=True)
        task_list = TaskList.objects.get(is_default=True)
        facility = FacilityList.objects.get(is_default=True)
        self.assertEqual(calendar.name, "デフォルトカレンダー")
        self.assertEqual(task_list.name, "デフォルトタスクリスト")
        self.assertEqual(facility.name, "デフォルト施設リスト")
        self.assertEqual(calendar.edit_scope, "all_editors")
        self.assertEqual(_colors(calendar), _pair(0))
        self.assertEqual(_colors(task_list), _pair(0))
        self.assertEqual(
            {calendar.access_list_id, task_list.access_list_id, facility.access_list_id},
            {result.default_acl.pk},
        )

        again = AccessListService.setup_initial_acls(superuser=self.su)
        for key in NEW_KINDS:
            self.assertFalse(again.default_lists[key]["created"], key)
        self.assertEqual(Calendar.objects.filter(is_default=True).count(), 1)

    def test_default_list_constraints(self):
        for model in (Calendar, FacilityList, TaskList):
            common = {"access_list": self.acl, "created_by": self.su}
            default = model.objects.create(name="既定", is_default=True, **common)
            with self.assertRaises(IntegrityError), transaction.atomic():
                model.objects.create(name="既定2", is_default=True, **common)
            with self.assertRaises(IntegrityError), transaction.atomic():
                model.objects.filter(pk=default.pk).update(is_disabled=True)
            with self.assertRaises(ValidationError):
                default.delete()


class ManagementScreenTests(_Base):
    def test_screens_render_by_flags(self):
        self.client.force_login(self.su)
        for key in NEW_KINDS:
            spec = LIST_SPEC_BY_KEY[key]
            for url_name in (spec.list_url_name, spec.create_url_name):
                self.assertEqual(
                    self.client.get(reverse(url_name)).status_code, 200, url_name
                )

        for key in ("calendar_list", "task_list"):
            html = self.client.get(
                reverse(LIST_SPEC_BY_KEY[key].create_url_name)
            ).content.decode()
            self.assertIn('id="jsListColorPreview"', html)
            self.assertEqual(html.count('data-bg="#'), 24)
            # 24色は共通部品のモーダルの中にあり、入力例は空欄のときの灰色
            self.assertIn(
                'data-target="colorPalette-id_default_background_color"', html
            )
            self.assertIn('id="colorPalette-id_default_background_color"', html)
            self.assertEqual(html.count('js-color-palette-swatch"'), 24)
            self.assertIn('placeholder="#e5e7eb"', html)
            self.assertIn('placeholder="#111827"', html)
            self.assertIn('name="edit_scope"', html)

        for key in ("facility_list", "deal_list"):
            html = self.client.get(
                reverse(LIST_SPEC_BY_KEY[key].create_url_name)
            ).content.decode()
            self.assertNotIn('id="jsListColorPreview"', html)
            self.assertNotIn('name="default_background_color"', html)
            self.assertNotIn("colorPalette-", html)
        facility_html = self.client.get(
            reverse(LIST_SPEC_BY_KEY["facility_list"].create_url_name)
        ).content.decode()
        self.assertNotIn("編集範囲", facility_html)

    def test_color_palette_part_can_be_placed_twice(self):
        html = Template(
            "{% load color_picker_tags %}"
            '{% color_palette_picker "a_bg" "a_fg" %}'
            '{% color_palette_picker "b_bg" "b_fg" clearable=True %}'
        ).render(Context())
        for modal_id in ("colorPalette-a_bg", "colorPalette-b_bg"):
            self.assertEqual(html.count(f'id="{modal_id}"'), 1)
            self.assertEqual(html.count(f'data-target="{modal_id}"'), 1)
        self.assertEqual(html.count('js-color-palette-swatch"'), 48)
        self.assertEqual(html.count('js-color-palette-clear"'), 1)

    def test_create_and_edit_from_screen(self):
        self.client.force_login(self.su)
        spec = LIST_SPEC_BY_KEY["calendar_list"]
        data = {
            "name": "画面から",
            "description": "",
            "access_list": str(self.acl.pk),
            "edit_scope": "all_editors",
            "default_background_color": "",
            "default_text_color": "",
        }
        response = self.client.post(reverse(spec.create_url_name), data)
        self.assertEqual(response.status_code, 302)
        obj = Calendar.objects.get(name="画面から")
        self.assertEqual(_colors(obj), _pair(0))

        edit_url = reverse(spec.update_url_name, kwargs={"pk": obj.pk})
        self.assertIn(f'value="{_pair(0)[0]}"', self.client.get(edit_url).content.decode())
        data.update(default_background_color="#111111", default_text_color="#EEEEEE")
        self.assertEqual(self.client.post(edit_url, data).status_code, 302)
        obj.refresh_from_db()
        self.assertEqual(_colors(obj), ("#111111", "#eeeeee"))

        data.update(default_background_color="#222222", default_text_color="")
        response = self.client.post(edit_url, data)
        self.assertEqual(response.status_code, 200)
        self.assertIn("両方とも指定するか", response.content.decode())
        obj.refresh_from_db()
        self.assertEqual(_colors(obj), ("#111111", "#eeeeee"))

        # 色の項目が送られてこなければ、今の色を変えない
        del data["default_background_color"], data["default_text_color"]
        self.assertEqual(self.client.post(edit_url, data).status_code, 302)
        obj.refresh_from_db()
        self.assertEqual(_colors(obj), ("#111111", "#eeeeee"))

    def test_facility_list_is_created_from_screen(self):
        self.client.force_login(self.su)
        spec = LIST_SPEC_BY_KEY["facility_list"]
        response = self.client.post(
            reverse(spec.create_url_name),
            {"name": "会議室", "description": "", "access_list": str(self.acl.pk)},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(FacilityList.objects.filter(name="会議室").exists())

    def test_users_without_permission_are_refused_until_granted(self):
        user = _user("b1_plain")
        self.client.force_login(user)
        for key in NEW_KINDS:
            spec = LIST_SPEC_BY_KEY[key]
            self.assertEqual(
                self.client.get(reverse(spec.list_url_name)).status_code, 403
            )
            self.assertEqual(
                self.client.get(reverse(spec.create_url_name)).status_code, 403
            )

        _grant(user, "schedules", "view_calendar", "add_calendar", "change_calendar")
        # ユーザーは全ユーザー行で編集者なので、ACL の管理者ではない
        calendar = get_or_create_test_calendar(created_by=self.su)
        spec = LIST_SPEC_BY_KEY["calendar_list"]
        self.assertEqual(self.client.get(reverse(spec.create_url_name)).status_code, 200)
        self.assertEqual(
            self.client.get(
                reverse(spec.update_url_name, kwargs={"pk": calendar.pk})
            ).status_code,
            403,
        )

    def test_list_screen_shows_original_name_and_keeps_hidden_calendars(self):
        calendar = get_or_create_test_calendar(
            name="営業の予定",
            created_by=self.su,
            default_background_color="#bfdbfe",
            default_text_color="#0f172a",
        )
        CalendarPreference.objects.create(
            user=self.su, calendar=calendar, display_name="自分の呼び名", is_hidden=True
        )
        facility = get_or_create_test_facility_list(name="隠す施設", created_by=self.su)
        FacilityListPreference.objects.create(
            user=self.su, facility_list=facility, is_hidden=True
        )
        self.client.force_login(self.su)

        html = self.client.get(
            reverse(LIST_SPEC_BY_KEY["calendar_list"].list_url_name)
        ).content.decode()
        self.assertIn("営業の予定", html)
        self.assertNotIn("自分の呼び名", html)
        self.assertIn("background-color: #bfdbfe", html)
        self.assertNotIn("非表示のリストも含める", html)

        facility_url = reverse(LIST_SPEC_BY_KEY["facility_list"].list_url_name)
        self.assertNotIn("隠す施設", self.client.get(facility_url).content.decode())
        self.assertIn(
            "隠す施設",
            self.client.get(facility_url, {"include_hidden": "1"}).content.decode(),
        )

    def test_access_list_in_use_is_listed_and_cannot_be_deleted(self):
        acl = create_restricted_acl(self.su, name="予定専用ACL")
        get_or_create_test_calendar(name="使用中", created_by=self.su, access_list=acl)
        usage = list_services.get_access_list_list_usage(acl, viewer=self.su)
        self.assertEqual(
            [item["kind_label"] for item in usage["visible_items"]], ["カレンダー"]
        )
        self.client.force_login(self.su)
        self.client.post(reverse("permissions:access_list_delete", kwargs={"pk": acl.pk}))
        self.assertTrue(type(acl).objects.filter(pk=acl.pk).exists())


class PreferenceTests(_Base):
    def setUp(self):
        self.user = _user("b1_pref")
        self.calendar = get_or_create_test_calendar(
            name="全社の予定",
            created_by=self.su,
            default_background_color="#bfdbfe",
            default_text_color="#0f172a",
        )
        self.facility = get_or_create_test_facility_list(created_by=self.su)
        self.task_list = get_or_create_test_task_list(created_by=self.su)
        self.client.force_login(self.user)

    def _post_colors(self, kind: str, list_obj, **data):
        return self.client.post(
            reverse(f"permissions:{kind}_pref_colors", kwargs={"list_pk": list_obj.pk}),
            data,
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )

    def test_preference_screen_has_the_new_sections(self):
        response = self.client.get(reverse("permissions:list_pref_index"))
        sections = {s["spec"].kind: s for s in response.context["sections"]}
        for kind in ("calendar_list", "task_list"):
            self.assertTrue(sections[kind]["has_display_name"], kind)
            self.assertTrue(sections[kind]["has_default_color"], kind)
        self.assertFalse(sections["facility_list"]["has_display_name"])
        self.assertFalse(sections["facility_list"]["has_default_color"])
        self.assertIn(
            self.facility.pk,
            [row["obj"].pk for row in sections["facility_list"]["rows"]],
        )
        html = response.content.decode()
        self.assertIn(f'data-original-name="{self.calendar.name}"', html)
        self.assertIn('data-default-bg="#bfdbfe"', html)
        # 色の画面は1つを全種類で使うので、24色の部品も1つだけ
        self.assertEqual(html.count('id="colorPalette-jsBgHexInput"'), 1)
        self.assertEqual(html.count('js-color-palette-swatch"'), 24)

    def test_save_colors_and_display_name(self):
        for kind, list_obj, model, fk in (
            ("calendar_list", self.calendar, CalendarPreference, "calendar"),
            ("task_list", self.task_list, TaskListPreference, "task_list"),
        ):
            response = self._post_colors(
                kind,
                list_obj,
                background_color="#111111",
                text_color="#EEEEEE",
                display_name="　 自分用 ",
            )
            self.assertEqual(response.status_code, 200, kind)
            self.assertEqual(response.json()["label"], "自分用")
            pref = model.objects.get(user=self.user, **{fk: list_obj})
            self.assertEqual(pref.display_name, "自分用")
            self.assertEqual(pref.text_color, "#eeeeee")
            self.assertIsNone(pref.sort_order)

            # 片方だけの色と、101文字の表示名は保存しない
            response = self._post_colors(kind, list_obj, background_color="#222222")
            self.assertEqual(response.status_code, 400)
            response = self._post_colors(kind, list_obj, display_name="あ" * 101)
            self.assertEqual(response.status_code, 400)

            # 両方空は「既定に戻す」。表示名は空白だけなら空
            response = self._post_colors(
                kind, list_obj, background_color="", text_color="", display_name="　"
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["label"], list_obj.name)
            pref.refresh_from_db()
            self.assertEqual(
                (pref.background_color, pref.text_color, pref.display_name),
                ("", "", ""),
            )

    def test_facility_list_keeps_single_color_and_has_no_display_name(self):
        response = self._post_colors(
            "facility_list", self.facility, background_color="#111111"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("display_name", response.json())

    def test_inaccessible_list_is_not_found(self):
        acl = create_restricted_acl(self.su, name="限定ACL1b")
        hidden = get_or_create_test_calendar(
            name="見えない予定", created_by=self.su, access_list=acl
        )
        self.assertEqual(self._post_colors("calendar_list", hidden).status_code, 404)
        self.assertNotIn(
            hidden.pk, AccessListService.get_calendar_list_pref_map(self.user)
        )

    def test_toggle_visibility_warns_for_calendar(self):
        url = reverse(
            "permissions:calendar_list_pref_toggle_visibility",
            kwargs={"list_pk": self.calendar.pk},
        )
        response = self.client.post(url, follow=True)
        self.assertIn("一覧・検索には出ます", response.content.decode())
        self.assertTrue(
            CalendarPreference.objects.get(
                user=self.user, calendar=self.calendar
            ).is_hidden
        )

    def test_pref_map_is_one_query_with_names_and_colors(self):
        plain = get_or_create_test_calendar(name="色なし", created_by=self.su)
        own = get_or_create_test_calendar(
            name="自分の色",
            created_by=self.su,
            default_background_color="#bbf7d0",
            default_text_color="#052e16",
        )
        CalendarPreference.objects.create(
            user=self.user,
            calendar=own,
            display_name="呼び名",
            background_color="#111111",
            text_color="#eeeeee",
        )
        # 他の人の表示名は混ざらない
        CalendarPreference.objects.create(
            user=self.su, calendar=self.calendar, display_name="他人の呼び名"
        )

        with self.assertNumQueries(1):
            result = AccessListService.get_calendar_list_pref_map(self.user)

        def effective(obj):
            item = result[obj.pk]
            return item["effective_background_color"], item["effective_text_color"]

        self.assertEqual(result[own.pk]["label"], "呼び名")
        self.assertEqual(effective(own), ("#111111", "#eeeeee"))
        self.assertEqual(result[self.calendar.pk]["label"], self.calendar.name)
        self.assertEqual(effective(self.calendar), ("#bfdbfe", "#0f172a"))
        self.assertEqual(result[self.calendar.pk]["background_color"], "")
        self.assertEqual(effective(plain), ("#e5e7eb", "#111827"))

        # 既定の色を変えても、自分の色を持つ人は変わらない
        Calendar.objects.filter(pk=own.pk).update(
            default_background_color="#fde68a", default_text_color="#1c1917"
        )
        result = AccessListService.get_calendar_list_pref_map(self.user)
        self.assertEqual(effective(own), ("#111111", "#eeeeee"))

        with self.assertNumQueries(1):
            tasks = AccessListService.get_task_list_pref_map(self.user)
        self.assertIn(self.task_list.pk, tasks)

    def test_accessible_and_editable_ids(self):
        viewer = _user("b1_viewer")
        acl = create_restricted_acl(self.su, name="閲覧のみACL", extra_viewers=(viewer,))
        for getter_name, factory in (
            ("calendar_list", get_or_create_test_calendar),
            ("facility_list", get_or_create_test_facility_list),
            ("task_list", get_or_create_test_task_list),
        ):
            accessible = getattr(AccessListService, f"accessible_{getter_name}_ids")
            editable = getattr(AccessListService, f"editable_{getter_name}_ids")
            view_only = factory(name="閲覧のみ", created_by=self.su, access_list=acl)
            disabled = factory(name="無効", created_by=self.su, is_disabled=True)
            active = factory(name="有効", created_by=self.su)

            self.assertIn(view_only.pk, accessible(viewer), getter_name)
            self.assertNotIn(view_only.pk, editable(viewer), getter_name)
            self.assertIn(disabled.pk, accessible(viewer), getter_name)
            self.assertNotIn(disabled.pk, editable(viewer), getter_name)
            self.assertIn(active.pk, editable(viewer), getter_name)
            self.assertNotIn(view_only.pk, accessible(self.user), getter_name)
            self.assertEqual(list(accessible(None)), [])

    def test_deal_list_badge_and_sections_stay_without_display_name(self):
        deal_list = get_or_create_test_deal_list(created_by=self.su)
        response = self.client.get(reverse("permissions:list_pref_index"))
        sections = {s["spec"].kind: s for s in response.context["sections"]}
        self.assertFalse(sections["deal_list"]["has_display_name"])
        row = next(
            r for r in sections["deal_list"]["rows"] if r["obj"].pk == deal_list.pk
        )
        self.assertEqual(row["default_background_color"], "")


class AdminTests(_Base):
    def test_staff_sees_only_accessible_lists_and_changes_only_as_acl_admin(self):
        staff = _user("b1_staff", is_staff=True)
        _grant(staff, "schedules", "view_calendar", "change_calendar", "delete_calendar")
        _grant(staff, "facilities", "view_facilitylist")
        _grant(staff, "tasks", "view_tasklist")
        manager_acl = create_restricted_acl(staff, name="staff管理ACL")
        closed_acl = create_restricted_acl(self.su, name="su限定ACL")

        for factory, model in (
            (get_or_create_test_calendar, Calendar),
            (get_or_create_test_facility_list, FacilityList),
            (get_or_create_test_task_list, TaskList),
        ):
            visible = factory(name="全社", created_by=self.su)
            factory(name="限定", created_by=self.su, access_list=closed_acl)
            request = RequestFactory().get("/admin/")
            request.user = User.objects.get(pk=staff.pk)
            queryset = admin.site._registry[model].get_queryset(request)
            self.assertEqual([o.pk for o in queryset], [visible.pk], model.__name__)

        calendar_admin = admin.site._registry[Calendar]
        managed = get_or_create_test_calendar(
            name="管理できる", created_by=self.su, access_list=manager_acl
        )
        request = RequestFactory().get("/admin/")
        request.user = User.objects.get(pk=staff.pk)
        self.assertTrue(calendar_admin.has_change_permission(request, managed))
        self.assertTrue(calendar_admin.has_delete_permission(request, managed))
        shared = Calendar.objects.get(name="全社")
        self.assertFalse(calendar_admin.has_change_permission(request, shared))
        self.assertFalse(calendar_admin.has_delete_permission(request, shared))

        self.assertNotIn("edit_scope", admin.site._registry[FacilityList].list_display)
        self.assertIn("edit_scope", calendar_admin.list_display)

    def test_admin_pages_open_for_superuser(self):
        self.client.force_login(self.su)
        for path in (
            "schedules/calendar",
            "facilities/facilitylist",
            "tasks/tasklist",
        ):
            for suffix in ("", "add/"):
                response = self.client.get(f"/admin/{path}/{suffix}", follow=True)
                self.assertEqual(response.status_code, 200, path + suffix)
