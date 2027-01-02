"""予定の画面・添付・Django Admin（仕様書 §5.6・§6・§13.3・§16）。"""

import shutil
import tempfile

from django.contrib import admin
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, override_settings
from django.urls import reverse

from actionlogs.models import ActionLog
from attachments.models import Attachment
from permissions.admin import AccessScopedAdminMixin
from permissions.test_helpers import (
    close_response,
    create_restricted_deal_list,
    create_test_deal,
)
from schedules.models import Event, EventPerson, EventUser
from schedules.tests.base import ScheduleTestBase, at

_MEDIA = tempfile.mkdtemp(prefix="fg2-event-test-")


def tearDownModule():
    shutil.rmtree(_MEDIA, ignore_errors=True)


def url(name, event=None):
    return reverse(f"schedules:{name}", kwargs={"pk": event.pk} if event else None)


class EventViewTestBase(ScheduleTestBase):
    def post_data(self, **kwargs):
        data = {
            "calendar": str(self.calendar.pk),
            "title": "訪問",
            "start_date": "2027-01-10",
            "start_time": "09:00",
            "end_date": "2027-01-10",
            "end_time": "10:00",
            "participants": [str(self.editor.pk)],
        }
        data.update(kwargs)
        return data


class EventListViewTests(EventViewTestBase):
    def setUp(self):
        self.mine = self.make_event(title="定例会議", place="本社", participants=[self.viewer])
        self.other_calendar = self.make_calendar(
            "よそのカレンダー", self.make_acl("よそACL", admins=[self.superuser])
        )
        self.secret = self.make_event(
            title="秘密の会議", calendar=self.other_calendar, owner=self.superuser
        )

    def titles(self, params=None, user=None):
        self.client.force_login(user or self.editor)
        response = self.client.get(url("event_list"), params or {})
        self.assertEqual(response.status_code, 200)
        return [event.title for event in response.context["events"]]

    def test_shows_only_visible_events(self):
        self.assertEqual(self.titles(), ["定例会議"])
        self.assertEqual(self.titles(user=self.outsider), [])
        self.assertEqual(len(self.titles(user=self.superuser)), 2)

    def test_filters(self):
        self.assertEqual(self.titles({"q": "本社"}), ["定例会議"])
        self.assertEqual(self.titles({"q": "s_viewer"}), ["定例会議"])
        self.assertEqual(self.titles({"q": "なし"}), [])
        self.assertEqual(self.titles({"participant": self.viewer.pk}), ["定例会議"])
        self.assertEqual(self.titles({"participant": self.outsider.pk}), [])
        self.assertEqual(self.titles({"date_from": "2027-01-10", "date_to": "2027-01-10"}), ["定例会議"])
        self.assertEqual(self.titles({"date_from": "2027-01-11"}), [])
        self.assertEqual(self.titles({"date_to": "2027-01-09"}), [])
        self.assertEqual(self.titles({"calendar": str(self.other_calendar.pk)}), [])
        self.assertEqual(
            self.titles({"calendar": "x", "participant": "y", "deal": "z", "person": "w", "date_from": "?"}),
            ["定例会議"],
        )

    def test_invisible_person_cannot_be_used_to_filter(self):
        hidden = self.make_hidden_person("秘密 花子")
        EventPerson.objects.create(event=self.mine, person=hidden)
        self.assertEqual(self.titles({"person": str(hidden.pk)}), [])

    def test_requires_function_permission(self):
        self.client.force_login(self.roleless)
        # ロールのない利用者は、今の仕組み（承認待ちの画面）へ移る
        response = self.client.get(url("event_list"))
        self.assertRedirects(
            response, "/accounts/pending-approval/", fetch_redirect_response=False
        )
        no_perm = self.make_user("s_no_perm", role=None)
        no_perm.role = self.editor.role
        no_perm.save(update_fields=["role"])
        no_perm.groups.clear()
        self.client.force_login(no_perm)
        self.assertEqual(self.client.get(url("event_list")).status_code, 403)

    def test_app_switcher_link_opens_the_month_view(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_list"))
        self.assertContains(response, f'href="{url("month")}" class="is-active active">スケジュール・タスク</a>')
        self.assertContains(response, url("event_create"))


class EventDetailViewTests(EventViewTestBase):
    def test_hides_names_the_viewer_may_not_see(self):
        hidden = self.make_hidden_person("秘密 花子")
        shown = self.make_person("山田 太郎")
        deal_list = create_restricted_deal_list(self.superuser, name="秘密の案件リスト")
        deal = create_test_deal(name="秘密案件", owner=self.superuser, deal_list=deal_list)
        event = self.make_event(
            persons=[hidden, shown], deal=deal, participants=[self.outsider]
        )
        for user in (self.outsider, self.editor):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(url("event_detail", event))
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "秘密 花子")
                self.assertNotContains(response, "秘密案件")
        self.assertContains(response, "山田 太郎")

    def test_participant_gets_no_edit_buttons(self):
        event = self.make_event(participants=[self.outsider])
        self.client.force_login(self.outsider)
        response = self.client.get(url("event_detail", event))
        self.assertNotContains(response, url("event_update", event))
        self.assertNotContains(response, url("event_delete", event))
        for name in ("event_update", "event_delete", "event_change_owner"):
            with self.subTest(name=name):
                method = self.client.get if name == "event_update" else self.client.post
                self.assertEqual(method(url(name, event)).status_code, 403)

    def test_outsider_gets_403_everywhere(self):
        event = self.make_event()
        self.client.force_login(self.outsider)
        for name in ("event_detail", "event_update", "event_duplicate"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(url(name, event)).status_code, 403)


class EventEditViewTests(EventViewTestBase):
    def test_create(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("event_create"), {"date": "2027-03-05"})
        self.assertContains(response, 'value="2027-03-05"')
        response = self.client.post(url("event_create"), self.post_data(place="本社"))
        event = Event.objects.get()
        self.assertRedirects(response, url("event_detail", event))
        self.assertEqual(event.place, "本社")
        self.assertEqual(event.owner, self.editor)

    def test_create_with_errors_shows_form_again(self):
        self.client.force_login(self.editor)
        response = self.client.post(url("event_create"), self.post_data(end_time="08:00"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("end_date", response.context["form"].errors)
        self.assertFalse(Event.objects.exists())

    def test_viewer_cannot_open_create(self):
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url("event_create")).status_code, 403)
        self.client.force_login(self.outsider)
        self.assertRedirects(self.client.get(url("event_create")), url("event_list"))

    def test_update_without_calendar_change(self):
        event = self.make_event()
        self.client.force_login(self.editor)
        self.assertContains(self.client.get(url("event_update", event)), "打ち合わせ")
        response = self.client.post(url("event_update", event), self.post_data(title="直した"))
        self.assertRedirects(response, url("event_detail", event))
        event.refresh_from_db()
        self.assertEqual(event.title, "直した")

    def test_calendar_move_needs_confirmation(self):
        event = self.make_event()
        target = self.make_calendar(
            "移せる先",
            self.make_acl("移せる先ACL", admins=[self.admin_user], editors=[self.editor]),
        )
        self.client.force_login(self.editor)
        data = self.post_data(calendar=str(target.pk), memo="1行目\n2行目")
        response = self.client.post(url("event_update", event), data)
        self.assertTemplateUsed(response, "schedules/event_calendar_confirm.html")
        self.assertIn(("memo", "1行目\n2行目"), response.context["hidden_values"])
        event.refresh_from_db()
        self.assertEqual(event.calendar, self.calendar)

        back = self.client.post(url("event_update", event), {**data, "return_to_form": "1"})
        self.assertTemplateUsed(back, "schedules/event_form.html")

        response = self.client.post(
            url("event_update", event), {**data, "confirm_calendar_change": str(target.pk)}
        )
        self.assertRedirects(response, url("event_detail", event))
        event.refresh_from_db()
        self.assertEqual(event.calendar, target)

    def test_delete(self):
        event = self.make_event()
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(url("event_delete", event)).status_code, 405)
        response = self.client.post(url("event_delete", event))
        self.assertRedirects(response, url("event_list"))
        self.assertFalse(Event.objects.exists())

    def test_change_owner(self):
        event = self.make_event()
        self.client.force_login(self.editor)
        self.client.post(url("event_change_owner", event), {"new_owner": self.viewer.pk})
        event.refresh_from_db()
        self.assertEqual(event.owner, self.editor)
        self.client.post(url("event_change_owner", event), {"new_owner": self.editor2.pk})
        event.refresh_from_db()
        self.assertEqual(event.owner, self.editor2)

    def test_duplicate_creates_nothing_until_saved(self):
        event = self.make_event(title="定例", place="本社", participants=[self.viewer])
        self.client.force_login(self.editor)
        response = self.client.get(url("event_duplicate", event))
        self.assertContains(response, "定例")
        self.assertEqual(Event.objects.count(), 1)
        self.client.post(
            url("event_duplicate", event),
            self.post_data(title="定例", participants=[str(self.viewer.pk)]),
        )
        self.assertEqual(Event.objects.count(), 2)

    def test_person_search_returns_only_visible_persons(self):
        self.make_hidden_person("検索 秘密")
        shown = self.make_person("検索 太郎")
        self.client.force_login(self.editor)
        response = self.client.get(reverse("schedules:person_search"), {"q": "検索"})
        self.assertEqual([row["id"] for row in response.json()["results"]], [str(shown.pk)])


@override_settings(PROTECTED_MEDIA_ROOT=_MEDIA, MEDIA_ROOT=_MEDIA)
class EventAttachmentTests(EventViewTestBase):
    def upload(self, event, user, name="資料.txt"):
        self.client.force_login(user)
        return self.client.post(
            reverse("attachments:attachment_upload"),
            {"event_id": str(event.pk), "files": SimpleUploadedFile(name, b"data")},
        )

    def test_create_with_file(self):
        self.client.force_login(self.editor)
        data = self.post_data(attachment_memo="地図")
        data["files"] = SimpleUploadedFile("map.txt", b"data")
        response = self.client.post(url("event_create"), data)
        self.assertEqual(response.status_code, 302)
        attachment = Attachment.objects.get()
        self.assertEqual(attachment.event, Event.objects.get())
        self.assertEqual(attachment.memo, "地図")
        log = ActionLog.objects.get(action="attachment_uploaded")
        self.assertEqual(log.data["target_type"], "event")

    def test_upload_view_delete_follow_event_permissions(self):
        event = self.make_event(participants=[self.outsider])
        self.assertEqual(self.upload(event, self.viewer).status_code, 403)
        self.assertEqual(self.upload(event, self.outsider).status_code, 403)
        response = self.upload(event, self.editor)
        self.assertRedirects(response, url("event_detail", event))
        attachment = Attachment.objects.get()

        download = reverse("attachments:attachment_download", kwargs={"pk": attachment.pk})
        stranger = self.make_user("s_stranger")
        for user, status in ((self.viewer, 200), (self.outsider, 200), (stranger, 403)):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(download)
                self.assertEqual(response.status_code, status)
                close_response(response)

        delete = reverse("attachments:attachment_delete", kwargs={"pk": attachment.pk})
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(delete).status_code, 403)
        self.client.force_login(self.editor)
        self.assertEqual(self.client.post(delete).status_code, 302)
        self.assertFalse(Attachment.objects.filter(pk=attachment.pk).exists())

    def test_attachments_are_removed_with_the_event(self):
        event = self.make_event()
        self.upload(event, self.editor)
        self.client.post(url("event_delete", event))
        self.assertFalse(Attachment.objects.exists())
        data = ActionLog.objects.get(action="event_deleted").data
        self.assertEqual(data["attachment_filenames"], ["資料.txt"])

    def test_bad_event_id(self):
        self.client.force_login(self.editor)
        response = self.client.post(reverse("attachments:attachment_upload"), {"event_id": "abc"})
        self.assertEqual(response.status_code, 404)


class EventAdminTests(EventViewTestBase):
    def setUp(self):
        self.event = self.make_event()
        self.editor.is_staff = True
        self.editor.save(update_fields=["is_staff"])
        self.outsider.is_staff = True
        self.outsider.save(update_fields=["is_staff"])
        self.model_admin = admin.site._registry[Event]

    def request(self, user):
        request = RequestFactory().get("/admin/")
        request.user = user
        return request

    def test_scope_and_permissions(self):
        self.assertIsInstance(self.model_admin, AccessScopedAdminMixin)
        editor = self.request(self.editor)
        outsider = self.request(self.outsider)
        self.assertEqual(list(self.model_admin.get_queryset(editor)), [self.event])
        self.assertEqual(list(self.model_admin.get_queryset(outsider)), [])
        self.assertTrue(self.model_admin.has_change_permission(editor, self.event))
        self.assertFalse(self.model_admin.has_change_permission(outsider, self.event))
        self.assertFalse(self.model_admin.has_add_permission(self.request(self.superuser)))
        self.assertFalse(self.model_admin.has_delete_permission(editor, self.event))
        self.assertTrue(
            self.model_admin.has_delete_permission(self.request(self.superuser), self.event)
        )
        for name in ("owner", "repeat_group"):
            self.assertIn(name, self.model_admin.get_readonly_fields(editor, self.event))

    def test_change_goes_through_the_service(self):
        hidden = self.make_hidden_person("秘密 花子")
        EventPerson.objects.create(event=self.event, person=hidden)
        EventUser.objects.create(event=self.event, user=self.viewer)
        self.client.force_login(self.editor)
        change = reverse("admin:schedules_event_change", args=[self.event.pk])
        response = self.client.get(change)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "秘密 花子")

        data = {
            "calendar": str(self.calendar.pk),
            "title": "Admin で直した",
            "start_at_0": "2027-01-10",
            "start_at_1": "09:00",
            "end_at_0": "2027-01-10",
            "end_at_1": "10:00",
            "place": "",
            "memo": "",
            "deal": "",
        }
        for prefix in ("event_users", "event_persons"):
            data[f"{prefix}-TOTAL_FORMS"] = "0"
            data[f"{prefix}-INITIAL_FORMS"] = "0"
        response = self.client.post(change, data)
        self.assertEqual(response.status_code, 302)
        self.event.refresh_from_db()
        self.assertEqual(self.event.title, "Admin で直した")
        self.assertEqual(self.event.updated_by, self.editor)
        self.assertEqual(EventUser.objects.filter(event=self.event).count(), 1)
        self.assertEqual(EventPerson.objects.filter(event=self.event).count(), 1)
        self.assertTrue(ActionLog.objects.filter(action="event_updated").exists())
