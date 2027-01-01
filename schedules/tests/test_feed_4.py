"""購読URL（段階4）。仕様書 §4.4・§9・§16。"""

import io
import logging
import shutil
import tempfile

from django.contrib import admin
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import SecuritySetting
from actionlogs.models import ActionLog
from permissions.test_helpers import create_test_deal
from schedules import feed_services, ics
from schedules.models import CalendarFeedToken, CalendarPreference
from schedules.tests.base import ScheduleTestBase

_MEDIA = tempfile.mkdtemp(prefix="fg2-feed-test-")


def tearDownModule():
    shutil.rmtree(_MEDIA, ignore_errors=True)


def unfold(text):
    return text.replace("\r\n ", "")


def settings_url():
    return reverse("schedules:feed_settings")


class FeedTestBase(ScheduleTestBase):
    def issue(self, user):
        """画面から発行して、表示された URL のパスを返す。"""
        self.client.force_login(user)
        record = feed_services.get_feed_token(user)
        response = self.client.post(
            settings_url(), {"version": feed_services.calc_token_version(record)}
        )
        self.assertEqual(response.status_code, 200)
        url = response.context["feed_url"]
        self.client.logout()
        return url.removeprefix("http://testserver")

    def text(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return unfold(response.content.decode("utf-8"))

    def event_in(self, days, *, hours=1, **fields):
        start = timezone.now() + timezone.timedelta(days=days)
        return self.make_event(start_at=start, end_at=start + timezone.timedelta(hours=hours), **fields)


class FeedSettingsTests(FeedTestBase):
    def test_url_is_shown_once_and_only_the_hash_is_stored(self):
        path = self.issue(self.editor)
        token = path.removeprefix("/cal/").removesuffix(".ics")
        self.assertGreaterEqual(len(token), 40)
        record = CalendarFeedToken.objects.get(user=self.editor)
        self.assertEqual(len(record.token_hash), 64)
        self.assertNotIn(token, record.token_hash + str(record))
        self.client.force_login(self.editor)
        response = self.client.get(settings_url())
        self.assertNotContains(response, token)
        self.assertContains(response, "URL を再発行")
        self.assertIn("no-store", response["Cache-Control"])
        # 操作ログに、トークンもハッシュも残らない
        log = ActionLog.objects.get(action="feed_token_issued")
        stored = f"{log.object_repr} {log.data} {log.note}"
        self.assertNotIn(token, stored)
        self.assertNotIn(record.token_hash, stored)

    def test_screen_explains_the_risk_and_the_steps(self):
        self.client.force_login(self.editor)
        response = self.client.get(settings_url())
        for text in ("サーバーを通ります", "照会カレンダーを追加", "URL で追加"):
            self.assertContains(response, text)

    def test_reissue_disables_the_old_url(self):
        old = self.issue(self.editor)
        new = self.issue(self.editor)
        self.assertEqual(self.client.get(old).status_code, 404)
        self.assertEqual(self.client.get(new).status_code, 200)
        self.assertEqual(CalendarFeedToken.objects.filter(user=self.editor).count(), 1)
        self.assertTrue(ActionLog.objects.filter(action="feed_token_reissued").exists())

    def test_sending_the_same_form_twice_does_not_reissue(self):
        self.client.force_login(self.editor)
        first = self.client.post(settings_url(), {"version": ""})
        path = first.context["feed_url"].removeprefix("http://testserver")
        second = self.client.post(settings_url(), {"version": ""})
        self.assertEqual(second.status_code, 302)
        self.assertEqual(self.client.get(path).status_code, 200)

    def test_needs_login_role_and_permission(self):
        response = self.client.post(settings_url(), {"version": ""})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])
        self.client.force_login(self.roleless)
        response = self.client.get(settings_url())
        self.assertRedirects(response, reverse("accounts:pending_approval"), fetch_redirect_response=False)
        self.assertFalse(CalendarFeedToken.objects.exists())

    def test_not_in_the_admin(self):
        self.assertFalse(admin.site.is_registered(CalendarFeedToken))


class FeedAccessTests(FeedTestBase):
    def test_works_without_login_and_uses_no_cookie(self):
        path = self.issue(self.editor)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/calendar; charset=utf-8")
        self.assertEqual(response["Content-Disposition"], 'inline; filename="freegroup2.ics"')
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("noindex", response["X-Robots-Tag"])
        self.assertEqual(response["Referrer-Policy"], "no-referrer")
        self.assertFalse(response.cookies)
        # ほかのページは、ログインしないと見えないまま
        self.assertEqual(self.client.get(reverse("schedules:month")).status_code, 302)

    def test_signed_in_browser_is_not_redirected(self):
        path = self.issue(self.editor)
        SecuritySetting.objects.update_or_create(
            id=1, defaults={"two_factor_enforcement": SecuritySetting.TwoFactorEnforcement.ALL}
        )
        for user in (self.viewer, self.roleless):  # 二段階認証が未登録／承認待ち
            self.client.force_login(user)
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.cookies)
            self.assertNotIn("Cookie", response.get("Vary", ""))

    def test_wrong_retired_and_roleless_get_the_same_404(self):
        path = self.issue(self.editor)
        wrong = self.client.get("/cal/" + "x" * 43 + ".ics")
        self.editor.__class__.objects.filter(pk=self.editor.pk).update(is_active=False)
        retired = self.client.get(path)
        self.editor.__class__.objects.filter(pk=self.editor.pk).update(is_active=True, role=None)
        roleless = self.client.get(path)
        for response in (wrong, retired, roleless):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.content, wrong.content)
            self.assertEqual(response["Content-Type"], wrong["Content-Type"])
            self.assertEqual(response["Cache-Control"], "private, no-store")

    def test_only_reading_is_allowed(self):
        path = self.issue(self.editor)
        self.assertEqual(self.client.head(path).status_code, 200)
        self.assertEqual(self.client.post(path).status_code, 405)

    def test_token_does_not_reach_the_logs(self):
        path = self.issue(self.editor)
        token = path.removeprefix("/cal/").removesuffix(".ics")
        stream = io.StringIO()
        # 設定（LOGGING）で作った出力先を、そのまま使う（pytest が足すものは除く）
        handlers = []
        for name in ("django", "django.request", "django.server"):
            own = [h for h in logging.getLogger(name).handlers if type(h) is logging.StreamHandler]
            self.assertTrue(own, name)
            handlers += own
        previous = [(h, h.setStream(stream)) for h in handlers]
        try:
            self.client.post(path)  # 405 は警告のログになる
            CalendarFeedToken.objects.all().delete()
            self.client.get(path)  # 404 も同じ
            logging.getLogger("django.server").info('"GET %s HTTP/1.1" %s', path, 200)
            try:
                raise RuntimeError(f"failed at {path}")
            except RuntimeError:
                logging.getLogger("django.request").error("Internal Server Error: %s", path, exc_info=True)
        finally:
            for handler, old in previous:
                handler.setStream(old)
        output = stream.getvalue()
        self.assertIn("/cal/[非表示]", output)
        self.assertNotIn(token, output)


@override_settings(MEDIA_ROOT=_MEDIA, PROTECTED_MEDIA_ROOT=_MEDIA)
class FeedContentTests(FeedTestBase):
    def test_only_the_listed_items_are_included(self):
        person = self.make_person("相手 花子")
        deal = create_test_deal(name="載せない案件", owner=self.editor)
        event = self.event_in(
            1, title="定例会", place="第1会議室", memo="持ち物：資料", deal=deal,
            participants=[self.editor2], persons=[person],
        )
        event.attachments.create(
            file=SimpleUploadedFile("secret.txt", b"x"),
            original_filename="載せない添付.txt",
            uploaded_by=self.editor,
        )
        CalendarPreference.objects.create(user=self.editor, calendar=self.calendar, display_name="私の呼び名")
        text = self.text(self.issue(self.editor))
        self.assertIn("SUMMARY:定例会", text)
        self.assertIn("LOCATION:第1会議室", text)
        self.assertIn(
            "DESCRIPTION:カレンダー：私の呼び名\\n持ち物：資料\\nFG2：http://testserver"
            f"{reverse('schedules:event_detail', kwargs={'pk': event.pk})}",
            text,
        )
        self.assertIn(f"UID:{event.pk}@testserver", text)
        self.assertRegex(text, r"DTSTART:\d{8}T\d{6}Z\r\n")
        for hidden in ("相手 花子", "載せない案件", "載せない添付", self.editor2.username, "VALARM", "ATTENDEE"):
            self.assertNotIn(hidden, text)

    def test_follows_the_owners_permission_and_hidden_calendars(self):
        other_acl = self.make_acl("別のACL", admins=[self.admin_user])
        other = self.make_calendar("別のカレンダー", other_acl)
        self.event_in(1, title="見られる予定")
        self.event_in(1, title="見られない予定", calendar=other, owner=self.admin_user)
        joined = self.event_in(
            1, title="参加している予定", calendar=other, owner=self.admin_user,
            participants=[self.editor2],
        )
        path = self.issue(self.editor2)
        text = self.text(path)
        self.assertIn("見られる予定", text)
        self.assertIn("参加している予定", text)
        self.assertNotIn("見られない予定", text)
        # 参加から外れたら消える
        joined.event_users.all().delete()
        self.assertNotIn("参加している予定", self.text(path))
        # 非表示にしたカレンダーは出さない
        CalendarPreference.objects.create(user=self.editor2, calendar=self.calendar, is_hidden=True)
        self.assertNotIn("BEGIN:VEVENT", self.text(path))

    def test_period_is_counted_by_overlap(self):
        self.event_in(-32, title="古すぎる")
        self.event_in(-29, title="29日前")
        self.event_in(364, title="364日後")
        self.event_in(368, title="先すぎる")
        self.event_in(-100, hours=24 * 600, title="長くまたぐ")
        text = self.text(self.issue(self.editor))
        for title in ("29日前", "364日後", "長くまたぐ"):
            self.assertIn(title, text)
        for title in ("古すぎる", "先すぎる"):
            self.assertNotIn(title, text)

    def test_all_day_event_uses_japanese_dates(self):
        today = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
        self.make_event(
            title="終日", is_all_day=True, start_at=today, end_at=today + timezone.timedelta(days=2)
        )
        text = self.text(self.issue(self.editor))
        self.assertIn(f"DTSTART;VALUE=DATE:{today:%Y%m%d}\r\n", text)
        self.assertIn(f"DTEND;VALUE=DATE:{today + timezone.timedelta(days=2):%Y%m%d}\r\n", text)

    def test_text_cannot_add_items_and_lines_are_folded(self):
        attack = "打合せ\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:偽の予定"
        memo = "あ" * 100 + "; , \\ \u2028ATTENDEE:x\rURL:y\x01"
        self.event_in(1, title=attack, place="A\nB", memo=memo)
        path = self.issue(self.editor)
        raw = self.client.get(path).content
        lines = raw.split(b"\r\n")
        self.assertTrue(all(len(line) <= 75 for line in lines))
        for line in lines:
            line.decode("utf-8")  # 文字の途中で切れていない
            self.assertNotIn(b"\n", line)
            self.assertNotIn(b"\r", line)
        text = unfold(raw.decode("utf-8"))
        rows = text.split("\r\n")
        self.assertEqual(rows.count("BEGIN:VEVENT"), 1)
        self.assertEqual(sum(row.startswith("SUMMARY:") for row in rows), 1)
        self.assertFalse([row for row in rows if row.startswith(("ATTENDEE", "URL:"))])
        self.assertIn("SUMMARY:打合せ\\nEND:VEVENT\\nBEGIN:VEVENT\\nSUMMARY:偽の予定", rows)
        self.assertIn("LOCATION:A\\nB", rows)
        self.assertIn("あ" * 100 + "\\; \\, \\\\ \\nATTENDEE:x\\nURL:y\\n", text)

    def test_empty_calendar(self):
        text = self.text(self.issue(self.editor))
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        self.assertEqual(ics.to_ics_text(None), "")


class FeedSettingsTextTests(FeedTestBase):
    def test_the_screen_says_that_tasks_are_included(self):
        self.client.force_login(self.editor)
        response = self.client.get(settings_url())
        self.assertContains(response, "FG2 の予定とタスクを見られます")
        self.assertContains(response, "タスクは、自分が参加者で、未完で、期限が30日前から1年先までのものが載ります。")
        self.assertContains(response, "ログインしなくても予定とタスクを読めます。")
