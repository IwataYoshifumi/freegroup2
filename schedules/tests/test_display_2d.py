"""表示の順番と非表示（仕様書 §4.8・§13.6・§16、段階 2d）。"""

from django.urls import reverse

from accounts.models import Department
from schedules import ordering
from schedules.models import CalendarPreference, DepartmentPreference, UserDisplayPreference
from schedules.tests.base import at
from schedules.tests.test_views_2b import BoardTestBase, url

HIDDEN_NOTICE = "非表示にしている社員は、表示していません。"


class DisplayTestBase(BoardTestBase):
    """営業（順 1）に editor と editor2、総務（順 2）に viewer。ほかは所属なし。"""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.sales_dept = Department.objects.create(name="営業部", sort_order=1)
        cls.general_dept = Department.objects.create(name="総務部", sort_order=2)
        for user, department, name in (
            (cls.editor, cls.sales_dept, "あおき"),
            (cls.editor2, cls.sales_dept, "いとう"),
            (cls.viewer, cls.general_dept, "うえだ"),
        ):
            user.department = department
            user.last_name = name
            user.save(update_fields=["department", "last_name"])

    def week_users(self, user=None, selected=None):
        """週の画面の行の社員（参加者のいる行だけ）。"""
        selected = selected or [self.editor, self.editor2, self.viewer]
        response = self.get(
            "week",
            {"f": "1", "calendar": self.calendar.pk, "user": [u.pk for u in selected]},
            user=user,
        )
        return [row["user"] for row in response.context["rows"] if row["user"]]

    def day_users(self):
        response = self.get(
            "day",
            {
                "f": "1",
                "calendar": self.calendar.pk,
                "user": [self.editor.pk, self.editor2.pk, self.viewer.pk],
            },
        )
        return [
            row["user"]
            for department in response.context["departments"]
            for row in department["rows"]
        ]

    def picker_users(self, response):
        return [u for _department, members in response.context["staff_groups"] for u, _ in members]

    def save(self, user=None, **data):
        self.client.force_login(user or self.editor)
        response = self.client.post(url("display_settings"), data)
        self.assertEqual(response.status_code, 302)
        return response

    def pref_rows(self, model, field, user=None):
        return {
            getattr(row, field): (row.sort_order, row.is_hidden)
            for row in model.objects.filter(user=user or self.editor)
        }


class DepartmentAndUserOrderTests(DisplayTestBase):
    def test_without_settings_the_order_is_admin_order_then_name(self):
        self.assertEqual(self.week_users(), [self.editor, self.editor2, self.viewer])

    def test_saved_order_is_used_in_week_day_and_picker(self):
        self.save(
            department_order=[self.general_dept.pk, self.sales_dept.pk],
            user_order=[self.viewer.pk, self.editor2.pk, self.editor.pk],
        )
        expected = [self.viewer, self.editor2, self.editor]
        self.assertEqual(self.week_users(), expected)
        self.assertEqual(self.day_users(), expected)
        picker = self.picker_users(self.get("week"))
        self.assertEqual([u for u in picker if u in expected], expected)
        # 所属なしは、いつも最後
        self.assertEqual(picker[:3], expected)

    def test_decided_ones_come_first_and_newcomers_follow(self):
        UserDisplayPreference.objects.create(
            user=self.editor, target_user=self.editor2, sort_order=1
        )
        DepartmentPreference.objects.create(
            user=self.editor, department=self.general_dept, sort_order=1
        )
        self.assertEqual(self.week_users(), [self.viewer, self.editor2, self.editor])

    def test_same_number_is_ordered_by_name_then_id(self):
        for target in (self.editor2, self.editor):
            UserDisplayPreference.objects.create(user=self.editor, target_user=target, sort_order=1)
        self.assertEqual(self.week_users()[:2], [self.editor, self.editor2])

        prefs = ordering.DisplayPreferences({}, {self.editor.pk: (1, False), self.editor2.pk: (1, False)})
        self.editor.last_name = self.editor2.last_name = "おなじ"
        self.assertEqual(
            sorted([self.editor2, self.editor], key=lambda u: ordering.calc_user_sort_key(u, prefs)),
            sorted([self.editor, self.editor2], key=lambda u: u.pk),
        )

    def test_save_renumbers_everything_from_one(self):
        # 1 件だけ送っても、画面に並ぶ全体に番号が付く
        self.save(user_order=[self.editor2.pk], department_order=[self.general_dept.pk])
        users = self.pref_rows(UserDisplayPreference, "target_user_id")
        self.assertEqual(users[self.editor2.pk][0], 1)
        self.assertEqual(sorted(n for n, _ in users.values()), list(range(1, len(users) + 1)))
        departments = self.pref_rows(DepartmentPreference, "department_id")
        self.assertEqual(departments[self.general_dept.pk], (1, False))
        self.assertEqual(departments[self.sales_dept.pk], (2, False))


class HiddenTests(DisplayTestBase):
    def test_hidden_user_is_not_in_rows_or_picker_and_url_is_noticed(self):
        self.save(user_hidden=[self.editor2.pk])
        self.assertEqual(self.week_users(), [self.editor, self.viewer])
        self.assertEqual(self.day_users(), [self.editor, self.viewer])
        response = self.get(
            "week", {"f": "1", "calendar": self.calendar.pk, "user": [self.editor2.pk]}
        )
        self.assertContains(response, HIDDEN_NOTICE)
        self.assertNotIn(self.editor2, self.picker_users(response))
        self.assertNotIn(self.editor2, [row["user"] for row in response.context["rows"]])

    def test_hidden_department_hides_its_users(self):
        self.save(department_hidden=[self.general_dept.pk])
        self.assertEqual(self.week_users(), [self.editor, self.editor2])
        self.assertNotIn(self.viewer, self.picker_users(self.get("week")))

    def test_own_row_and_own_department_cannot_be_hidden(self):
        for data in (
            {"user_hidden": [self.editor.pk]},
            {"department_hidden": [self.sales_dept.pk]},
        ):
            self.save(**data, user_order=[self.editor2.pk])
            self.assertFalse(DepartmentPreference.objects.exists())
            self.assertFalse(UserDisplayPreference.objects.exists())

    def test_hidden_department_becoming_own_is_shown_and_the_setting_stays(self):
        self.save(department_hidden=[self.general_dept.pk])
        self.editor.department = self.general_dept
        self.editor.save(update_fields=["department"])
        self.assertIn(self.viewer, self.week_users())

        # 画面から保存し直しても、残っている非表示の設定は消えない
        self.save(department_order=[self.general_dept.pk])
        departments = self.pref_rows(DepartmentPreference, "department_id")
        self.assertTrue(departments[self.general_dept.pk][1])

        self.editor.department = self.sales_dept
        self.editor.save(update_fields=["department"])
        self.assertNotIn(self.viewer, self.week_users())

    def test_hiding_does_not_change_permissions_or_participant_selection(self):
        event = self.make_event(title="相手の予定", participants=[self.editor2], owner=self.editor2)
        self.save(user_hidden=[self.editor2.pk])
        self.client.force_login(self.editor)
        detail = self.client.get(reverse("schedules:event_detail", kwargs={"pk": event.pk}))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(self.client.get(url("event_list")), "相手の予定")
        create = self.client.get(url("event_create"))
        self.assertContains(create, f'value="{self.editor2.pk}"')


class DisplaySettingsScreenTests(DisplayTestBase):
    def open(self, user=None):
        self.client.force_login(user or self.editor)
        response = self.client.get(url("display_settings"))
        self.assertEqual(response.status_code, 200)
        return response

    def test_screen_shows_departments_and_users_with_own_ones_locked(self):
        response = self.open()
        self.assertEqual(
            [(row["department"], row["is_own"]) for row in response.context["departments"]],
            [(self.sales_dept, True), (self.general_dept, False)],
        )
        self.assertContains(response, "自分の所属部署は隠せません")
        self.assertContains(response, "自分は隠せません")
        for move in ("top", "up", "down", "bottom"):
            self.assertContains(response, f'data-move="{move}"')

    def test_retired_users_and_disabled_departments_are_not_shown_but_rows_stay(self):
        self.save(user_hidden=[self.viewer.pk], department_hidden=[self.general_dept.pk])
        self.viewer.is_active = False
        self.viewer.save(update_fields=["is_active"])
        self.general_dept.is_active = False
        self.general_dept.save(update_fields=["is_active"])

        response = self.open()
        self.assertEqual(
            [row["department"] for row in response.context["departments"]], [self.sales_dept]
        )
        listed = [row["user"] for group in response.context["groups"] for row in group["rows"]]
        self.assertNotIn(self.viewer, listed)

        self.save(user_order=[self.editor2.pk])
        self.assertTrue(self.pref_rows(UserDisplayPreference, "target_user_id")[self.viewer.pk][1])
        self.assertTrue(
            self.pref_rows(DepartmentPreference, "department_id")[self.general_dept.pk][1]
        )

    def test_reset_deletes_only_my_rows(self):
        self.save(user_hidden=[self.viewer.pk])
        self.save(user=self.editor2, user_hidden=[self.viewer.pk])
        self.save(action="reset")
        self.assertFalse(DepartmentPreference.objects.filter(user=self.editor).exists())
        self.assertFalse(UserDisplayPreference.objects.filter(user=self.editor).exists())
        self.assertTrue(UserDisplayPreference.objects.filter(user=self.editor2).exists())

    def test_settings_of_others_do_not_show_up(self):
        self.save(user=self.editor2, user_hidden=[self.viewer.pk])
        self.assertIn(self.viewer, self.week_users())
        rows = [row for group in self.open().context["groups"] for row in group["rows"]]
        self.assertFalse(any(row["is_hidden"] for row in rows))

    def test_entry_is_next_to_the_staff_picker(self):
        response = self.get("month")
        self.assertContains(response, url("display_settings"))
        self.assertContains(response, 'title="部署・社員の順番と非表示"')

    def test_requires_login_and_permission(self):
        self.assertEqual(self.client.get(url("display_settings")).status_code, 302)
        self.client.force_login(self.roleless)
        self.assertNotEqual(self.client.get(url("display_settings")).status_code, 200)
        self.assertNotEqual(self.client.post(url("calendar_order")).status_code, 200)
        self.assertNotEqual(
            self.client.post(
                url("calendar_visibility"), {"calendar": self.calendar.pk, "shown": "0"}
            ).status_code,
            200,
        )
        self.assertFalse(CalendarPreference.objects.exists())


class CalendarOrderTests(DisplayTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.first = cls.make_calendar("あ営業カレンダー", cls.acl)
        cls.second = cls.make_calendar("い工事カレンダー", cls.acl)
        cls.other = cls.make_calendar(
            "よその予定", cls.make_acl("よそACL", admins=[cls.superuser])
        )

    def post(self, **data):
        self.client.force_login(self.editor)
        response = self.client.post(url("calendar_order"), data)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def show(self, calendar, shown, status=200):
        self.client.force_login(self.editor)
        response = self.client.post(
            url("calendar_visibility"), {"calendar": calendar.pk, "shown": shown}
        )
        self.assertEqual(response.status_code, status)

    def prefs(self, user=None):
        return {
            p.calendar_id: p
            for p in CalendarPreference.objects.filter(user=user or self.editor)
        }

    def sidebar(self, response):
        """サイドバーのカレンダー（ID, チェック）。"""
        return [(c["pk"], c["checked"]) for c in response.context["calendar_choices"]]

    def order(self, response):
        return [pk for pk, _checked in self.sidebar(response)]

    def test_default_order_is_by_name_and_saved_order_is_used(self):
        self.assertEqual(
            self.order(self.get("month")), [self.first.pk, self.second.pk, self.calendar.pk]
        )
        expected = [self.calendar.pk, self.second.pk, self.first.pk]
        self.assertEqual(self.post(order=expected), {"ok": True})
        self.assertEqual(self.order(self.get("month")), expected)

        form = self.client.get(url("event_create")).context["form"]
        self.assertEqual(
            [pk for pk, _label in form.fields["calendar"].choices if pk], expected
        )

        response = self.client.get(url("event_list"))
        content = response.content.decode()
        self.assertLess(content.index("予定テストカレンダー"), content.index("あ営業カレンダー"))

    def test_bars_follow_the_calendar_order_when_the_time_does_not_decide(self):
        for calendar, title in ((self.first, "ああ"), (self.second, "いい")):
            self.make_event(
                calendar=calendar, title=title, participants=[self.editor],
                start_at=at(11, 9), end_at=at(11, 10),
            )
        # 時刻が先の予定は、カレンダーの順番が後ろでも上のまま
        self.make_event(
            calendar=self.first, title="朝一", participants=[self.editor],
            start_at=at(11, 8), end_at=at(11, 9),
        )

        def titles():
            response = self.get("month")
            bands = [b for week in response.context["weeks"] for b in week["bands"]]
            return [b.item.event.title for b in sorted(bands, key=lambda b: b.lane)]

        self.assertEqual(titles(), ["朝一", "ああ", "いい"])
        self.post(order=[self.second.pk, self.first.pk, self.calendar.pk])
        self.assertEqual(titles(), ["朝一", "いい", "ああ"])

    def test_save_numbers_all_and_skips_unknown_ids(self):
        self.post(order=[self.other.pk, self.second.pk, "abc", self.second.pk])
        prefs = self.prefs()
        self.assertNotIn(self.other.pk, prefs)
        self.assertEqual(
            {pk: p.sort_order for pk, p in prefs.items()},
            {self.second.pk: 1, self.first.pk: 2, self.calendar.pk: 3},
        )

    def test_order_does_not_change_visibility_or_name(self):
        self.set_pref(is_hidden=True, display_name="私の呼び名", background_color="#123456")
        self.post(order=[self.second.pk, self.calendar.pk, self.first.pk])
        pref = self.prefs()[self.calendar.pk]
        self.assertEqual(
            (pref.sort_order, pref.is_hidden, pref.display_name, pref.background_color),
            (2, True, "私の呼び名", "#123456"),
        )

    def test_unchecked_calendar_is_saved_and_stays_in_the_sidebar(self):
        self.set_pref(display_name="私の呼び名", background_color="#123456", sort_order=3)
        self.make_event(title="定例", participants=[self.editor])
        self.show(self.calendar, "0")
        # 次に開いても、外したまま。URL で指定しても出ない
        for params in (None, {"f": "1", "calendar": self.calendar.pk, "user": self.editor.pk}):
            response = self.get("month", params)
            self.assertIn((self.calendar.pk, False), self.sidebar(response))
            self.assertNotContains(response, "定例")

        self.show(self.calendar, "1")
        response = self.get("month")
        self.assertIn((self.calendar.pk, True), self.sidebar(response))
        self.assertContains(response, "定例")
        pref = self.prefs()[self.calendar.pk]
        self.assertEqual(
            (pref.sort_order, pref.display_name, pref.background_color),
            (3, "私の呼び名", "#123456"),
        )

    def test_checkbox_and_list_preference_screen_share_the_setting(self):
        self.show(self.first, "0")
        self.client.post(
            reverse(
                "permissions:calendar_list_pref_toggle_visibility",
                kwargs={"list_pk": self.first.pk},
            )
        )
        self.assertFalse(self.prefs()[self.first.pk].is_hidden)
        self.assertIn((self.first.pk, True), self.sidebar(self.get("month")))

    def test_visibility_rejects_unviewable_and_bad_values(self):
        self.show(self.other, "0", status=404)
        self.show(self.first, "x", status=400)
        response = self.client.post(url("calendar_visibility"), {"calendar": "abc", "shown": "0"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(CalendarPreference.objects.exists())

    def test_get_is_not_allowed(self):
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(url("calendar_order")).status_code, 405)
        self.assertEqual(self.client.get(url("calendar_visibility")).status_code, 405)

    def test_sidebar_has_no_order_dialog(self):
        response = self.get("month")
        self.assertNotContains(response, "calendarOrderModal")
        # サイドバーは通常の列と引き出しの 2 か所に出る
        self.assertContains(response, f'data-order-url="{url("calendar_order")}"', count=2)
        self.assertContains(
            response, f'data-visibility-url="{url("calendar_visibility")}"', count=2
        )
