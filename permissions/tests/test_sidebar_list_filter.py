"""一覧画面のサイドバーの、アクセスリストの絞り込み（チェック・色・歯車）。

案件一覧の分は deals/tests.py の DealListSidebarTests が見る。
"""

from __future__ import annotations

from datetime import date

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from accounts.models import CustomUser, Role
from companies.models import Company
from contacts.models import Contact
from permissions.list_pref_services import (
    LIST_PREF_SPEC_BY_KIND,
    hidden_list_ids,
    set_list_visibility,
)
from permissions.test_helpers import (
    create_restricted_activity_list,
    create_restricted_campaign_list,
    create_restricted_person_list,
    create_restricted_quotation_list,
    create_test_activity,
    create_test_campaign,
    create_test_invoice,
    create_test_person,
    create_test_quotation,
)


def _make_user(username: str, *perms: tuple[str, str]) -> CustomUser:
    role, _ = Role.objects.get_or_create(code="viewer", defaults={"name": "閲覧者"})
    user = CustomUser.objects.create_user(username=username, password="password", role=role)
    for app_label, codename in perms:
        user.user_permissions.add(
            Permission.objects.get(codename=codename, content_type__app_label=app_label)
        )
    return user


def _create_person_in(person_list, *, last_name: str, user: CustomUser):
    """パーソン一覧・コンタクト一覧の両方に出る、代表コンタクト付きのパーソンを作る。"""
    person = create_test_person(person_list=person_list)
    contact = Contact.objects.create(
        person=person,
        last_name=last_name,
        status=Contact.Status.PRIMARY,
        created_by=user,
    )
    person.primary_contact = contact
    person.save(update_fields=["primary_contact"])
    return person


def _document_fields(user: CustomUser) -> dict:
    """見積書・請求書に共通の必須項目。"""
    return {
        "company": Company.objects.create(organization="絞り込み確認株式会社"),
        "issued_on": date(2027, 1, 2),
        "owner": user,
        "created_by": user,
    }


class ListSidebarFilterTestMixin:
    """一覧ごとに同じ確認をする。サブクラスは kind・perm・url_name・make_list・make_record を持つ。"""

    kind = ""
    perm: tuple[str, str] = ("", "")
    url_name = ""

    def setUp(self):
        self.user = _make_user("filter_user", self.perm)
        self.other = _make_user("filter_other")
        self.mine = self.make_list(self.user, "自分のリスト")
        self.theirs = self.make_list(self.other, "他人のリスト")
        self.make_record(self.mine, "絞り込み確認の行")
        self.client.force_login(self.user)

    def _items(self, response):
        return response.context["sidebar_list_filter"]["items"]

    def _records(self, response):
        return len(response.context["page_obj"].object_list)

    def test_sidebar_has_only_viewable_lists(self):
        response = self.client.get(reverse(self.url_name))
        self.assertEqual([item["pk"] for item in self._items(response)], [self.mine.pk])
        self.assertTrue(self._items(response)[0]["checked"])
        self.assertNotContains(response, "他人のリスト")
        self.assertContains(response, "js-list-filter-toggle")
        self.assertContains(response, 'data-target="calendarPrefModal"')
        self.assertContains(response, 'id="calendarPrefModal"')

    def test_unchecked_list_is_hidden_until_include_hidden(self):
        url = reverse(self.url_name)
        self.assertEqual(self._records(self.client.get(url)), 1)
        set_list_visibility(user=self.user, kind=self.kind, target_list=self.mine, is_hidden=True)

        response = self.client.get(url)
        self.assertEqual(self._records(response), 0)
        # サイドバーには、チェックを外した状態で残る
        self.assertEqual([item["pk"] for item in self._items(response)], [self.mine.pk])
        self.assertFalse(self._items(response)[0]["checked"])

        # 「非表示のリストも含める」は案件一覧と同じで、行は出るがチェックは外れたまま
        response = self.client.get(url, {"include_hidden": "1"})
        self.assertEqual(self._records(response), 1)
        self.assertFalse(self._items(response)[0]["checked"])

    def test_sidebar_check_is_saved(self):
        save_url = reverse("permissions:list_pref_set_visibility", args=[self.kind])
        response = self.client.get(reverse(self.url_name))
        self.assertEqual(response.context["sidebar_list_filter"]["visibility_url"], save_url)
        self.assertEqual(
            self._items(response)[0]["save_url"],
            reverse(LIST_PREF_SPEC_BY_KIND[self.kind].colors_url_name, args=[self.mine.pk]),
        )

        res = self.client.post(save_url, {"list": str(self.mine.pk), "shown": "0"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(hidden_list_ids(self.user, self.kind), {self.mine.pk})
        res = self.client.post(save_url, {"list": str(self.mine.pk), "shown": "1"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(hidden_list_ids(self.user, self.kind), set())

    def test_cannot_save_list_without_access(self):
        save_url = reverse("permissions:list_pref_set_visibility", args=[self.kind])
        res = self.client.post(save_url, {"list": str(self.theirs.pk), "shown": "0"})
        self.assertEqual(res.status_code, 404)
        self.assertEqual(hidden_list_ids(self.user, self.kind), set())


class ActivityListSidebarFilterTests(ListSidebarFilterTestMixin, TestCase):
    kind = "activity_list"
    perm = ("activities", "view_activity")
    url_name = "activities:activity_list"

    def make_list(self, owner, name):
        return create_restricted_activity_list(owner, name=name)

    def make_record(self, target_list, title):
        create_test_activity(
            activity_list=target_list, title=title, user=self.user, owner=self.user
        )


class QuotationListSidebarFilterTests(ListSidebarFilterTestMixin, TestCase):
    kind = "quotation_list"
    perm = ("quotations", "view_quotation")
    url_name = "quotations:quotation_list"

    def make_list(self, owner, name):
        return create_restricted_quotation_list(owner, name=name)

    def make_record(self, target_list, title):
        create_test_quotation(
            quotation_list=target_list, title=title, **_document_fields(self.user)
        )


class InvoiceListSidebarFilterTests(ListSidebarFilterTestMixin, TestCase):
    kind = "quotation_list"
    perm = ("quotations", "view_invoice")
    url_name = "quotations:invoice_list"

    def make_list(self, owner, name):
        return create_restricted_quotation_list(owner, name=name)

    def make_record(self, target_list, title):
        create_test_invoice(
            quotation_list=target_list,
            title=title,
            transaction_on=date(2027, 1, 2),
            **_document_fields(self.user),
        )


class CampaignListSidebarFilterTests(ListSidebarFilterTestMixin, TestCase):
    kind = "campaign_list"
    perm = ("mailings", "view_campaign")
    url_name = "mailings:campaign_list"

    def make_list(self, owner, name):
        return create_restricted_campaign_list(owner, name=name)

    def make_record(self, target_list, title):
        create_test_campaign(campaign_list=target_list, name=title, owner=self.user)


class PersonListSidebarFilterTests(ListSidebarFilterTestMixin, TestCase):
    kind = "person_list"
    perm = ("persons", "view_person")
    url_name = "persons:person_list"

    def make_list(self, owner, name):
        return create_restricted_person_list(owner, name=name)

    def make_record(self, target_list, title):
        _create_person_in(target_list, last_name=title, user=self.user)


class ContactListSidebarFilterTests(ListSidebarFilterTestMixin, TestCase):
    kind = "person_list"
    perm = ("contacts", "view_contact")
    url_name = "contacts:contact_list"

    def make_list(self, owner, name):
        return create_restricted_person_list(owner, name=name)

    def make_record(self, target_list, title):
        _create_person_in(target_list, last_name=title, user=self.user)


class ListPrefSetVisibilityRequestTests(TestCase):
    """チェックの保存先の、リクエストの形の確認。"""

    def setUp(self):
        self.user = _make_user("visibility_user")
        self.mine = create_restricted_activity_list(self.user, name="自分の活動リスト")
        self.url = reverse("permissions:list_pref_set_visibility", args=["activity_list"])
        self.client.force_login(self.user)

    def test_bad_requests(self):
        list_id = str(self.mine.pk)
        self.assertEqual(self.client.post(self.url, {"list": list_id, "shown": "x"}).status_code, 400)
        self.assertEqual(self.client.post(self.url, {"list": list_id}).status_code, 400)
        self.assertEqual(
            self.client.post(self.url, {"list": "not-a-uuid", "shown": "0"}).status_code, 404
        )
        unknown = reverse("permissions:list_pref_set_visibility", args=["no_such_kind"])
        self.assertEqual(
            self.client.post(unknown, {"list": list_id, "shown": "0"}).status_code, 404
        )
        self.assertEqual(hidden_list_ids(self.user, "activity_list"), set())

    def test_requires_login_and_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.logout()
        res = self.client.post(self.url, {"list": str(self.mine.pk), "shown": "0"})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(hidden_list_ids(self.user, "activity_list"), set())
