"""予約表のサイドバー「表示する施設」（仕様書 §10.3）。

施設リストの表示・非表示は表示設定に、施設ごとの表示・非表示はブラウザ（Cookie）に持つ。
"""

from django.urls import reverse

from facilities import board
from facilities.models import FacilityListPreference
from facilities.tests.test_reservations_5a import FacilitySetupMixin, furl
from schedules.tests.base import at
from schedules.tests.test_views_2a import EventViewTestBase

PERIOD = {"date": "2027-01-10"}


class BoardSidebarTests(FacilitySetupMixin, EventViewTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.editor)
        self.reserve(title="会議の予約", start=at(10, 9), end=at(10, 10))
        self.reserve(self.car, title="車の予約", start=at(10, 9), end=at(10, 10))

    def hide(self, *facilities, user=None):
        name = board.calc_hidden_cookie_name(user or self.editor)
        self.client.cookies[name] = ".".join(facility.pk.hex for facility in facilities)

    def sidebar(self, response):
        return [
            (
                group["facility_list"].name,
                group["state"],
                [(row["facility"].name, row["shown"]) for row in group["facilities"]],
            )
            for group in response.context["facility_sidebar"]
        ]

    def shown_on_board(self, name):
        """その画面の表に出ている施設の名前。"""
        context = self.client.get(furl(name), PERIOD).context
        if name == "reservation_week":
            return {row["facility"].name for row in context["rows"]}
        if name == "reservation_day":
            return {row["facility"].name for group in context["groups"] for row in group["rows"]}
        return {
            band.item.reservation.facility.name
            for week in context["weeks"]
            for band in week["bands"]
        }

    def test_sidebar_lists_facilities_under_each_list(self):
        for name in ("reservation_month", "reservation_week", "reservation_day"):
            response = self.client.get(furl(name), PERIOD)
            self.assertEqual(
                self.sidebar(response),
                [
                    ("会議室", "all", [("社用車", True), ("第1会議室", True)]),
                    ("役員室", "all", [("応接室", True)]),
                ],
                name,
            )
            self.assertContains(
                response,
                reverse("permissions:facility_list_pref_colors", args=[self.facility_list.pk]),
            )

    def test_hidden_facility_is_not_on_month_week_day(self):
        self.hide(self.car)
        self.assertEqual(self.shown_on_board("reservation_month"), {"第1会議室"})
        self.assertEqual(self.shown_on_board("reservation_week"), {"第1会議室", "応接室"})
        self.assertEqual(self.shown_on_board("reservation_day"), {"第1会議室", "応接室"})
        response = self.client.get(furl("reservation_week"), PERIOD)
        self.assertEqual(
            self.sidebar(response)[0],
            ("会議室", "some", [("社用車", False), ("第1会議室", True)]),
        )

    def test_board_is_not_cached(self):
        """「戻る」で、切り替える前の画面をブラウザに使わせない。"""
        for name in ("reservation_month", "reservation_week", "reservation_day"):
            response = self.client.get(furl(name), PERIOD)
            self.assertIn("no-store", response["Cache-Control"], name)

    def test_another_users_choice_is_not_used(self):
        self.hide(self.car, user=self.viewer)
        self.assertIn("社用車", self.shown_on_board("reservation_week"))

    def test_hidden_list_stays_in_the_sidebar_unchecked(self):
        FacilityListPreference.objects.create(
            user=self.editor, facility_list=self.facility_list, is_hidden=True
        )
        response = self.client.get(furl("reservation_week"), PERIOD)
        self.assertEqual(
            self.sidebar(response)[0],
            ("会議室", "none", [("社用車", False), ("第1会議室", False)]),
        )
        self.assertEqual(self.shown_on_board("reservation_week"), {"応接室"})

    def test_own_color_is_used_in_the_sidebar(self):
        FacilityListPreference.objects.create(
            user=self.editor,
            facility_list=self.facility_list,
            background_color="#bbf7d0",
            text_color="#052e16",
        )
        group = self.client.get(furl("reservation_week"), PERIOD).context["facility_sidebar"][0]
        self.assertEqual(
            (group["background_color"], group["own_background_color"]), ("#bbf7d0", "#bbf7d0")
        )

    def test_list_check_is_saved_to_the_preference(self):
        url = reverse("facilities:reservation_visibility")
        data = {"facility_list": str(self.facility_list.pk), "shown": "0"}
        for _ in range(2):  # 同じ内容を2回送っても、反転しない
            self.assertEqual(self.client.post(url, data).json(), {"ok": True})
            pref = FacilityListPreference.objects.get(user=self.editor)
            self.assertTrue(pref.is_hidden)
        self.client.post(url, {**data, "shown": "1"})
        pref.refresh_from_db()
        self.assertFalse(pref.is_hidden)

    def test_list_check_rejects_bad_requests(self):
        url = reverse("facilities:reservation_visibility")
        data = {"facility_list": str(self.facility_list.pk), "shown": "0"}
        self.assertEqual(self.client.post(url, {**data, "shown": "x"}).status_code, 400)
        self.assertEqual(
            self.client.post(url, {**data, "facility_list": "abc"}).status_code, 404
        )
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.force_login(self.outsider)
        self.assertIn(self.client.post(url, data).status_code, (403, 404))
        self.assertFalse(FacilityListPreference.objects.exists())
