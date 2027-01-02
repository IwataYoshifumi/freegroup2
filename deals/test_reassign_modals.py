"""案件詳細の「案件オーナーの変更」「案件リストの付け替え」の小窓：保存と権限。"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role
from actionlogs.models import ActionLog
from deals.models import Deal, DealUser, UserRole
from permissions.models import AclPermissionLevel, ACLEntry
from permissions.services import AccessListService
from permissions.test_helpers import (
    create_restricted_deal_list,
    create_test_deal,
)

User = get_user_model()


def _user(username, *codenames):
    role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
    user = User.objects.create_user(
        username=username, password="password", role=role, last_name=username
    )
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


class _WindowTestBase(TestCase):
    def setUp(self):
        # owner：案件オーナーの編集者。editor：オーナーでない編集者。reader：閲覧者
        self.owner = _user("owner", "view_deal", "change_deal")
        self.editor = _user("editor2", "view_deal", "change_deal")
        self.reader = _user("reader", "view_deal")
        # lister：今のリストの管理者で、付け替えの権限を持つ
        self.lister = _user("lister", "view_deal", "change_deal", "change_deallist")
        self.deal_list = create_restricted_deal_list(
            self.lister,
            name="今の案件リスト",
            extra_viewers=(self.reader,),
        )
        for order, user in enumerate((self.owner, self.editor), start=50):
            ACLEntry.objects.create(
                access_list=self.deal_list.access_list,
                order=order,
                permission_level=AclPermissionLevel.EDITOR,
                target_content_type=ContentType.objects.get_for_model(User),
                target_object_id=str(user.pk),
            )
        AccessListService.rebuild_for_access_list(self.deal_list.access_list)
        self.next_list = create_restricted_deal_list(self.lister, name="移す先の案件リスト")
        self.closed_list = create_restricted_deal_list(self.owner, name="他人の案件リスト")
        self.deal = create_test_deal(name="小窓の案件", owner=self.owner, deal_list=self.deal_list)
        self.detail_url = reverse("deals:deal_detail", args=[self.deal.pk])
        self.owner_url = reverse("deals:deal_reassign_owner_modal", args=[self.deal.pk])
        self.search_url = reverse("deals:deal_reassign_owner_modal_search", args=[self.deal.pk])
        self.list_url = reverse("deals:deal_reassign_list_modal", args=[self.deal.pk])

    def current(self):
        return Deal.objects.values_list("owner_id", "deal_list_id").get(pk=self.deal.pk)


class OwnerWindowTests(_WindowTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def test_candidates_are_editors_and_the_current_owner_is_marked(self):
        found = {row["id"]: row for row in self.client.get(self.search_url, {"q": "e"}).json()["results"]}
        self.assertIn(str(self.editor.pk), found)
        self.assertNotIn(str(self.reader.pk), found)
        self.assertEqual(found[str(self.owner.pk)]["label"], "案件オーナー")
        self.assertEqual(found[str(self.editor.pk)]["label"], "")

    def test_save_changes_the_owner_and_tells_the_page_to_redraw(self):
        DealUser.objects.create(deal=self.deal, user=self.editor, role=UserRole.SUPPORT)

        response = self.client.post(self.owner_url, {"new_owner": str(self.editor.pk)})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["refresh"])
        self.assertIn("案件オーナー", body["message"])
        self.assertEqual(self.current()[0], self.editor.pk)
        self.assertFalse(DealUser.objects.filter(deal=self.deal, user=self.editor).exists())
        self.assertTrue(ActionLog.objects.filter(action="owner_changed").exists())
        # 譲った人の画面には、オーナー変更の鉛筆が残らない
        self.assertNotContains(self.client.get(self.detail_url), self.owner_url)

    def test_invalid_choice_is_not_saved(self):
        before = self.current()
        for value in ("", str(self.reader.pk)):
            with self.subTest(value=value):
                response = self.client.post(self.owner_url, {"new_owner": value})
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json()["errors"])
        self.assertEqual(self.current(), before)

    def test_only_those_who_may_change_the_owner_are_accepted(self):
        before = self.current()
        for user in (self.editor, self.reader):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.owner_url).status_code, 403)
                self.assertEqual(self.client.get(self.search_url, {"q": "e"}).status_code, 403)
                self.assertEqual(
                    self.client.post(self.owner_url, {"new_owner": str(user.pk)}).status_code, 403
                )
                self.assertNotContains(self.client.get(self.detail_url), self.owner_url)
        self.assertEqual(self.current(), before)

    def test_archived_deal_is_refused(self):
        Deal.objects.filter(pk=self.deal.pk).update(is_archived=True)
        self.assertEqual(self.client.get(self.owner_url).status_code, 403)
        self.assertEqual(self.client.get(self.search_url, {"q": "e"}).status_code, 403)
        response = self.client.post(self.owner_url, {"new_owner": str(self.editor.pk)})
        self.assertEqual(response.status_code, 403)


class ListWindowTests(_WindowTestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.lister)

    def test_detail_has_a_pencil_instead_of_the_button(self):
        response = self.client.get(self.detail_url)
        self.assertContains(response, f'data-people-editor="{self.list_url}"')
        self.assertContains(response, 'aria-label="案件リストを付け替え"')
        self.assertNotContains(response, ">案件リストを付け替え</a>")
        self.assertContains(response, 'id="peopleEditorModal"')

    def test_window_offers_only_lists_the_user_can_edit(self):
        response = self.client.get(self.list_url)
        self.assertContains(response, "新しい案件リストに従って変わります")
        choices = response.context["form"].fields["new_deal_list"].queryset
        self.assertIn(self.next_list, choices)
        self.assertNotIn(self.deal_list, choices)
        self.assertNotIn(self.closed_list, choices)

    def test_save_moves_the_deal_and_tells_the_page_to_redraw(self):
        response = self.client.post(self.list_url, {"new_deal_list": str(self.next_list.pk)})

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertTrue(body["refresh"])
        self.assertIn(self.next_list.name, body["message"])
        self.assertEqual(self.current()[1], self.next_list.pk)
        self.assertTrue(ActionLog.objects.filter(action="deal_list_changed").exists())
        self.assertContains(self.client.get(self.detail_url), self.next_list.name)

    def test_invalid_choice_is_not_saved(self):
        before = self.current()
        for value in ("", str(self.closed_list.pk), str(self.deal_list.pk)):
            with self.subTest(value=value):
                response = self.client.post(self.list_url, {"new_deal_list": value})
                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.json()["errors"][0].startswith("新しい案件リスト: "))
        self.assertEqual(self.current(), before)

    def test_only_list_admins_are_accepted(self):
        before = self.current()
        for user in (self.owner, self.editor, self.reader):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.list_url).status_code, 403)
                response = self.client.post(self.list_url, {"new_deal_list": str(self.next_list.pk)})
                self.assertEqual(response.status_code, 403)
                self.assertNotContains(self.client.get(self.detail_url), self.list_url)
        self.assertEqual(self.current(), before)

    def test_archived_deal_is_refused(self):
        Deal.objects.filter(pk=self.deal.pk).update(is_archived=True)
        self.assertEqual(self.client.get(self.list_url).status_code, 403)
        response = self.client.post(self.list_url, {"new_deal_list": str(self.next_list.pk)})
        self.assertEqual(response.status_code, 403)

    def test_requests_of_the_windows_do_not_add_back_history(self):
        with mock.patch("back_navigator.back_navigator.BackNavigator.push_current") as push:
            for url in (self.list_url, self.owner_url, f"{self.search_url}?q=e"):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 200)
            self.client.post(self.list_url, {"new_deal_list": str(self.next_list.pk)})
        push.assert_not_called()
