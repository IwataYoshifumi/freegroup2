"""活動報告詳細の「相手方関係者（社外）」「社内関係者」の追加・編集の小窓：保存と権限。

アーカイブ済みの活動は、小窓を含むどの経路でも保存できないことも確かめる。
"""

import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role
from activities import member_services
from activities.models import Activity, ActivityList, ActivityPerson, ActivityUser
from back_navigator.back_navigator import BackNavigator
from common.picker_base import MemberChanges
from contacts.models import Contact
from deals.models import PersonRole, UserRole
from permissions.models import ACLEntry, AclPermissionLevel
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_acl,
    create_restricted_activity_list,
    create_test_activity,
    create_test_person,
    get_or_create_test_person_list,
)

User = get_user_model()


def _user(username, *codenames):
    role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
    user = User.objects.create_user(username=username, password="password", role=role, last_name=username)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


def _person(last_name, **kwargs):
    person = create_test_person(**kwargs)
    contact = Contact.objects.create(
        person=person, last_name=last_name, first_name="太郎", status=Contact.Status.PRIMARY
    )
    person.primary_contact = contact
    person.save(update_fields=["primary_contact"])
    return person


class _ActivityEditorTestBase(TestCase):
    def setUp(self):
        self.owner = _user("act_editor", "view_activity", "change_activity", "view_person")
        self.member = _user("act_member", "view_activity")
        self.viewer = _user("act_reader", "view_activity")
        self.outsider = _user("act_outsider2", "view_activity")
        # member と viewer は活動リストの閲覧者。outsider は載っていない
        self.activity_list = create_restricted_activity_list(
            self.owner, name="小窓の活動リスト", extra_viewers=(self.member, self.viewer)
        )
        self.activity = create_test_activity(
            title="小窓の活動", activity_list=self.activity_list, owner=self.owner, user=self.owner
        )
        self.partner = _person("相手方")
        self.partner_row = ActivityPerson.objects.create(
            activity=self.activity, person=self.partner, role=PersonRole.ATTENDEE, memo="前のメモ"
        )
        self.detail_url = reverse("activities:activity_detail", args=[self.activity.pk])
        self.persons_url = reverse("activities:activity_persons_modal", args=[self.activity.pk])
        self.users_url = reverse("activities:activity_users_modal", args=[self.activity.pk])
        self.client.force_login(self.owner)

    # 小窓が送るのと同じ形を組み立てる -------------------------------

    def payload(self, *rows, add=(), remove=(), default_role=""):
        """rows: (行, {変える項目}) の並び。add: (人またはユーザー, {項目}) の並び。"""
        data = {"row": [], "add": [], "remove": [str(row.pk) for row in remove]}
        for row, changed in rows:
            key = str(row.pk)
            data["row"].append(key)
            for name in ("role", "memo"):
                original = getattr(row, name)
                data[f"row_{key}_orig_{name}"] = original
                data[f"row_{key}_{name}"] = changed.get(name, original)
        for target, values in add:
            key = str(target.pk)
            data["add"].append(key)
            data[f"add_{key}_role"] = values.get("role", default_role)
            data[f"add_{key}_memo"] = values.get("memo", "")
        return data

    def person_payload(self, *rows, **kwargs):
        return self.payload(*rows, default_role=PersonRole.ATTENDEE, **kwargs)

    def user_payload(self, *rows, **kwargs):
        return self.payload(*rows, default_role=UserRole.SUPPORT, **kwargs)

    def snapshot(self):
        return (
            sorted(
                (str(r.person_id), r.role, r.memo)
                for r in ActivityPerson.objects.filter(activity=self.activity)
            ),
            sorted(
                (r.user_id, r.role, r.memo)
                for r in ActivityUser.objects.filter(activity=self.activity)
            ),
        )

    def urls(self):
        return [
            self.persons_url,
            self.users_url,
            reverse("activities:activity_persons_modal_search", args=[self.activity.pk]) + "?q=a",
            reverse("activities:activity_users_modal_search", args=[self.activity.pk]) + "?q=a",
        ]


class ActivityPersonModalTests(_ActivityEditorTestBase):
    def test_open_has_no_primary_and_defaults_to_attendee(self):
        response = self.client.get(self.persons_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([m["candidate_id"] for m in response.context["members"]], [str(self.partner.pk)])
        self.assertContains(response, f'<option value="{PersonRole.ATTENDEE}" selected>')
        self.assertNotContains(response, "js-picker-make-primary")
        self.assertNotContains(response, "app-picker__permission")

    def test_search_returns_only_visible_persons(self):
        new = _person("候補")
        hidden_list = get_or_create_test_person_list(
            name="活動の見えないリスト", access_list=create_restricted_acl(self.outsider)
        )
        _person("候補隠し", person_list=hidden_list)
        url = reverse("activities:activity_persons_modal_search", args=[self.activity.pk])
        results = self.client.get(url, {"q": "候補"}).json()["results"]
        self.assertEqual([r["id"] for r in results], [str(new.pk)])

    def test_add_update_remove_are_saved_together(self):
        added = _person("追加")
        removed = _person("解除")
        removed_row = ActivityPerson.objects.create(
            activity=self.activity, person=removed, role=PersonRole.OTHER
        )
        response = self.client.post(
            self.persons_url,
            self.person_payload(
                (self.partner_row, {"role": PersonRole.DECISION_MAKER, "memo": "決裁者"}),
                (removed_row, {}),
                add=[(added, {"memo": "新しく同席"})],
                remove=[removed_row],
            ),
        )
        body = response.json()
        self.assertTrue(body["ok"], body)
        self.assertEqual(body["section_id"], "activityMemberSection")
        self.assertIn("追加 太郎", body["html"])
        self.assertEqual(
            self.snapshot()[0],
            sorted(
                [
                    (str(self.partner.pk), PersonRole.DECISION_MAKER, "決裁者"),
                    (str(added.pk), PersonRole.ATTENDEE, "新しく同席"),
                ]
            ),
        )

    def test_invisible_person_saves_nothing(self):
        hidden_list = get_or_create_test_person_list(
            name="活動の見えないリスト2", access_list=create_restricted_acl(self.outsider)
        )
        hidden = _person("秘密", person_list=hidden_list)
        before = self.snapshot()
        response = self.client.post(
            self.persons_url,
            self.person_payload((self.partner_row, {"memo": "変更"}), add=[(hidden, {})]),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), before)

    def test_row_changed_by_others_is_a_conflict(self):
        data = self.person_payload((self.partner_row, {"memo": "自分の変更"}))
        ActivityPerson.objects.filter(pk=self.partner_row.pk).update(memo="別の人の変更")
        response = self.client.post(self.persons_url, data)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(ActivityPerson.objects.get(pk=self.partner_row.pk).memo, "別の人の変更")

    def test_links_after_saving_keep_the_history_of_the_detail_page(self):
        """保存で書き換えた部分のリンクは、詳細画面と同じ戻り先を持つ（履歴を増やさない）。"""
        origin = reverse("activities:activity_list")
        navigator = BackNavigator.__new__(BackNavigator)
        stack = navigator._calc_encode_stack(
            [{"title": "元", "url": origin, "view_name": "activities:activity_list", "view_kwargs": {}}]
        )
        detail = self.client.get(self.detail_url, {"back_stack": stack})
        link = re.compile(rf'href="(/persons/{self.partner.pk}/[^"]*)"')
        before = link.search(detail.content.decode()).group(1)
        sent_stack = re.search(
            r'<span data-picker-back hidden>.*?value="([^"]*)"', detail.content.decode(), re.S
        ).group(1)
        data = self.person_payload((self.partner_row, {"memo": "後のメモ"}))
        data["back_stack"] = sent_stack
        html = self.client.post(self.persons_url, data).json()["html"]
        self.assertEqual(link.search(html).group(1), before)


class ActivityUserModalTests(_ActivityEditorTestBase):
    def test_open_shows_executor_and_acl_admin_without_permission_toggle(self):
        response = self.client.get(self.users_url)
        self.assertContains(response, "実施者")
        self.assertContains(response, "活動リスト「小窓の活動リスト」の閲覧権限以上")
        self.assertContains(response, "リストのACL管理者:")
        self.assertContains(response, self.owner.display_name)
        self.assertNotContains(response, "app-picker__permission")

    def test_search_returns_list_viewers_and_marks_the_executor(self):
        url = reverse("activities:activity_users_modal_search", args=[self.activity.pk])
        results = self.client.get(url, {"q": "act_"}).json()["results"]
        labels = {r["id"]: r["disabled_label"] for r in results}
        self.assertEqual(
            labels,
            {str(self.owner.pk): "実施者", str(self.member.pk): "", str(self.viewer.pk): ""},
        )

    def test_add_update_remove_are_saved_together(self):
        row = ActivityUser.objects.create(activity=self.activity, user=self.viewer, role=UserRole.OTHER)
        response = self.client.post(
            self.users_url, self.user_payload(add=[(self.member, {"memo": "同行"})])
        )
        self.assertTrue(response.json()["ok"])
        response = self.client.post(
            self.users_url, self.user_payload((row, {"role": UserRole.APPROVER, "memo": "承認"}))
        )
        self.assertEqual(response.json()["section_id"], "activityMemberSection")
        row.refresh_from_db()
        self.assertEqual((row.role, row.memo), (UserRole.APPROVER, "承認"))
        response = self.client.post(self.users_url, self.user_payload((row, {}), remove=[row]))
        self.assertTrue(response.json()["ok"])
        self.assertEqual(self.snapshot()[1], [(self.member.pk, UserRole.SUPPORT, "同行")])

    def test_executor_or_user_without_list_access_saves_nothing(self):
        before = self.snapshot()
        for user in (self.owner, self.outsider):
            with self.subTest(user=user.username):
                response = self.client.post(
                    self.users_url, self.user_payload(add=[(self.member, {}), (user, {})])
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.snapshot(), before)

    def test_removing_oneself_and_losing_edit_permission_reloads_the_page(self):
        """編集範囲が「作成者・社内関係者」の活動で、関係者の編集者が自分を外したとき。"""
        helper = _user("act_helper", "view_activity", "change_activity")
        ActivityList.objects.filter(pk=self.activity_list.pk).update(
            edit_scope=ActivityList.EditScope.CREATOR_AND_PARTICIPANTS
        )
        acl = self.activity_list.access_list
        ACLEntry.objects.create(
            access_list=acl,
            order=9,
            permission_level=AclPermissionLevel.EDITOR,
            target_content_type=ContentType.objects.get_for_model(User),
            target_object_id=str(helper.pk),
        )
        AccessListService.rebuild_for_access_list(acl)
        row = ActivityUser.objects.create(activity=self.activity, user=helper, role=UserRole.SUPPORT)
        self.client.force_login(helper)
        response = self.client.post(self.users_url, self.user_payload((row, {}), remove=[row]))
        self.assertEqual(response.json(), {"ok": True, "reload": True})
        self.assertFalse(ActivityUser.objects.filter(pk=row.pk).exists())
        self.assertEqual(self.client.get(self.users_url).status_code, 403)
        self.assertContains(self.client.get(self.detail_url), "社内関係者を保存しました。")


class ActivityPickerAccessTests(_ActivityEditorTestBase):
    def test_user_who_cannot_edit_is_refused(self):
        self.client.force_login(self.viewer)
        before = self.snapshot()
        for url in self.urls():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        new = _person("新規")
        self.assertEqual(
            self.client.post(self.persons_url, self.person_payload(add=[(new, {})])).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.users_url, self.user_payload(add=[(self.member, {})])).status_code, 403
        )
        self.assertEqual(self.snapshot(), before)

    def test_detail_page_has_the_window_only_for_editors(self):
        response = self.client.get(self.detail_url)
        self.assertContains(response, 'id="pickerModal"')
        self.assertContains(response, f'data-picker="{self.persons_url}"')
        self.assertContains(response, f'data-picker="{self.users_url}"')
        self.client.force_login(self.viewer)
        response = self.client.get(self.detail_url)
        self.assertNotContains(response, 'id="pickerModal"')
        self.assertNotContains(response, "data-picker=")

    def test_requests_of_the_window_do_not_add_back_history(self):
        with mock.patch("back_navigator.back_navigator.BackNavigator.push_current") as push:
            for url in self.urls():
                self.client.get(url)
            self.client.post(self.persons_url, self.person_payload())
        push.assert_not_called()

    def test_manage_screens_outside_the_wizard_go_back_to_the_detail(self):
        before = self.snapshot()
        for name in ("activities:activity_persons_manage", "activities:activity_users_manage"):
            url = reverse(name, args=[self.activity.pk])
            with self.subTest(name=name):
                self.assertRedirects(self.client.get(url), self.detail_url)
                self.assertRedirects(self.client.get(url + "?q=a&edit=1"), self.detail_url)
                self.assertRedirects(
                    self.client.get(url + "?back_stack=abc"),
                    self.detail_url + "?back_stack=abc",
                    fetch_redirect_response=False,
                )
                self.assertRedirects(
                    self.client.post(url, {f"person_{self.partner_row.pk}_exists": "1"}),
                    self.detail_url,
                )
                self.assertEqual(self.client.get(url + "?wizard=1").status_code, 200)
        self.assertEqual(self.snapshot(), before)

    def test_old_members_screen_is_gone(self):
        self.assertEqual(
            self.client.get(f"/activities/{self.activity.pk}/members/").status_code, 404
        )


class ArchivedActivityTests(_ActivityEditorTestBase):
    """アーカイブ済みの活動の関係者は、どの経路でも保存しない。"""

    def setUp(self):
        super().setUp()
        self.member_row = ActivityUser.objects.create(
            activity=self.activity, user=self.member, role=UserRole.SUPPORT
        )
        Activity.objects.filter(pk=self.activity.pk).update(is_archived=True)
        self.activity.refresh_from_db()
        self.before = self.snapshot()

    def test_window_is_refused(self):
        for url in self.urls():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(
            self.client.post(
                self.persons_url, self.person_payload((self.partner_row, {"memo": "変更"}))
            ).status_code,
            403,
        )
        self.assertNotContains(self.client.get(self.detail_url), "data-picker=")
        self.assertEqual(self.snapshot(), self.before)

    def test_wizard_bulk_save_of_external_persons_is_refused(self):
        url = reverse("activities:activity_persons_manage", args=[self.activity.pk]) + "?wizard=1"
        key = f"person_{self.partner_row.pk}"
        response = self.client.post(
            url,
            {
                f"{key}_exists": "1",
                f"{key}_role": PersonRole.DECISION_MAKER,
                f"{key}_memo": "アーカイブ後の変更",
            },
            follow=True,
        )
        self.assertContains(response, "アーカイブ済みのため、この操作はできません。")
        self.assertEqual(response.redirect_chain[-1][0], self.detail_url)
        self.assertEqual(self.snapshot(), self.before)

    def test_add_and_delete_of_external_persons_are_refused(self):
        new = _person("新規")
        self.client.post(
            reverse("activities:activity_add_person", args=[self.activity.pk]),
            {"person": str(new.pk), "role": PersonRole.ATTENDEE, "memo": ""},
        )
        self.client.post(
            reverse(
                "activities:activity_delete_person", args=[self.activity.pk, self.partner_row.pk]
            )
        )
        self.assertEqual(self.snapshot(), self.before)

    def test_services_refuse(self):
        key = f"person_{self.partner_row.pk}"
        calls = (
            lambda: member_services.bulk_update_activity_persons(
                self.activity, {f"{key}_exists": "1", f"{key}_memo": "変更"}
            ),
            lambda: member_services.apply_activity_person_changes(
                self.activity, self.owner, MemberChanges()
            ),
            lambda: member_services.apply_activity_user_changes(self.activity, MemberChanges()),
        )
        for index, call in enumerate(calls):
            with self.subTest(index=index), self.assertRaises(ValidationError):
                call()
        self.assertEqual(self.snapshot(), self.before)


class ActivityPersonNameSearchTests(_ActivityEditorTestBase):
    def test_person_search_by_full_name(self):
        person = _person("山田")
        url = reverse("activities:activity_persons_modal_search", args=[self.activity.pk])
        for q in ("山田太郎", "山田 太郎"):
            with self.subTest(q=q):
                found = self.client.get(url, {"q": q}).json()["results"]
                self.assertEqual([row["id"] for row in found], [str(person.pk)])
