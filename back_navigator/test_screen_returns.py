"""編集画面で追加・削除・検索・保存をしたあと、「戻る」1 回で開く前の画面に戻ること。

画面に実際に出ているリンクとフォームをたどって確かめる。
"""

from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import Department, UserGroup
from activities.models import ActivityPerson
from back_navigator.back_navigator import BackNavigator
from contacts.models import Contact
from deals.models import DealPerson, PersonRole
from permissions.test_helpers import (
    create_restricted_acl,
    create_test_activity,
    create_test_deal,
    create_test_person,
)
from tags.models import TagCategory


class _Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.links, self.forms = [], []
        self._link = self._form = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            self._link = [attrs.get("href"), ""]
        elif tag == "form":
            self._form = {
                "action": attrs.get("action") or "",
                "method": (attrs.get("method") or "get").lower(),
                "data": {},
            }
            self.forms.append(self._form)
        elif tag == "input" and self._form is not None and attrs.get("name"):
            if attrs.get("type") != "checkbox" or "checked" in attrs:
                self._form["data"][attrs["name"]] = attrs.get("value") or ""

    def handle_data(self, data):
        if self._link is not None:
            self._link[1] += data

    def handle_endtag(self, tag):
        if tag == "a" and self._link is not None:
            self.links.append((self._link[0], " ".join(self._link[1].split())))
            self._link = None
        elif tag == "form":
            self._form = None


class _ScreenTestCase(TestCase):
    ORIGIN = "/deals/"

    def setUp(self):
        self.user = get_user_model().objects.create_superuser("returns", "r@example.com", "x")
        self.client.force_login(self.user)
        self.person = self.make_person("戻り先一郎")
        self.other = self.make_person("戻り先二郎")
        self.deal = create_test_deal(name="戻り先の案件", owner=self.user)
        DealPerson.objects.create(
            deal=self.deal, person=self.person, role=PersonRole.CONTACT_WINDOW, is_primary=True
        )
        self.activity = create_test_activity(user=self.user)
        ActivityPerson.objects.create(
            activity=self.activity, person=self.person, role=PersonRole.CONTACT_WINDOW
        )

    def make_person(self, last_name):
        person = create_test_person()
        contact = Contact.objects.create(
            person=person, last_name=last_name, first_name="テスト", status=Contact.Status.PRIMARY
        )
        person.primary_contact = contact
        person.save(update_fields=["primary_contact"])
        return person

    # 画面をたどる道具 ---------------------------------------------

    def stack_for(self, url, view_name):
        navigator = BackNavigator.__new__(BackNavigator)
        return navigator._calc_encode_stack(
            [{"title": "元", "url": url, "view_name": view_name, "view_kwargs": {}}]
        )

    def _load(self, response):
        self.assertEqual(response.status_code, 200)
        self.url = (
            response.redirect_chain[-1][0]
            if response.redirect_chain
            else response.wsgi_request.get_full_path()
        )
        self.page = _Page(response.content.decode())

    def open(self, href):
        self._load(self.client.get(urljoin(getattr(self, "url", "/"), href), follow=True))

    def submit(self, form, **values):
        target = urljoin(self.url, form["action"] or self.url.split("?")[0])
        data = dict(form["data"], **values)
        if form["method"] == "get":
            self.open(target.split("?")[0] + "?" + urlencode(data))
        else:
            self._load(self.client.post(target, data, follow=True))

    def find_form(self, predicate):
        return next(f for f in self.page.forms if predicate(f))

    def search(self, word="戻り先"):
        self.submit(
            self.find_form(lambda f: f["method"] == "get" and ("q" in f["data"] or not f["action"])),
            q=word,
        )

    def click(self, text):
        self.open(next(href for href, label in self.page.links if label == text))

    def back_hrefs(self):
        return [href for href, label in self.page.links if label == "戻る"]

    def assertBackTo(self, path, step=""):
        hrefs = self.back_hrefs()
        self.assertTrue(hrefs, f"{step}: 「戻る」がない")
        self.assertEqual({(href or "").split("?")[0] for href in hrefs}, {path}, step)

    def press_back(self):
        self.open(self.back_hrefs()[0])


class MemberManageScreenReturnTests(_ScreenTestCase):
    def test_every_operation_keeps_the_screen_to_return_to(self):
        cases = (
            ("deals:deal_persons_manage", "deals:deal_detail", self.deal.pk),
            ("deals:deal_users_manage", "deals:deal_detail", self.deal.pk),
            ("activities:activity_persons_manage", "activities:activity_detail", self.activity.pk),
            ("activities:activity_users_manage", "activities:activity_detail", self.activity.pk),
        )
        for view, origin_view, pk in cases:
            with self.subTest(view=view):
                self.url = "/"
                origin = reverse(origin_view, args=[pk])
                base = reverse(view, args=[pk])
                self.open(f"{base}?back_stack={self.stack_for(origin, origin_view)}")
                self.assertBackTo(origin, "開く")
                self.search()
                self.assertBackTo(origin, "検索")
                if "persons" in view:
                    self.submit(self.find_form(lambda f: "/add" in f["action"]))
                    self.assertBackTo(origin, "追加")
                    self.submit(self.find_form(lambda f: "/delete/" in f["action"]))
                    self.assertBackTo(origin, "削除")
                    self.click("一括編集")
                    self.assertBackTo(origin, "一括編集")
                    self.submit(
                        self.find_form(
                            lambda f: f["method"] == "post" and any(k.endswith("_exists") for k in f["data"])
                        )
                    )
                    self.assertBackTo(origin, "適用")
                    self.click("一括編集")
                    self.click("キャンセル")
                    self.assertBackTo(origin, "キャンセル")
                self.click("クリア")
                self.assertBackTo(origin, "クリア")
                self.search()
                self.assertBackTo(origin, "クリア後の検索")
                self.press_back()
                self.assertEqual(self.url.split("?")[0], origin)


class WizardReturnTests(_ScreenTestCase):
    def test_back_walks_the_steps_once_each_and_leaves_the_wizard(self):
        cases = (
            ("deals", "deal", self.deal.pk, "deals:deal_list"),
            ("activities", "activity", self.activity.pk, "activities:activity_list"),
        )
        for app, name, pk, origin_view in cases:
            with self.subTest(app=app):
                self.url = "/"
                origin = reverse(origin_view)
                step1 = reverse(f"{app}:{name}_update", args=[pk])
                step2 = reverse(f"{app}:{name}_persons_manage", args=[pk])
                step3 = reverse(f"{app}:{name}_users_manage", args=[pk])
                self.open(f"{step2}?wizard=1&back_stack={self.stack_for(origin, origin_view)}")
                self.search()
                self.assertBackTo(step1, "手順2の検索後")
                self.click("次へ")
                self.search()
                self.click("クリア")
                self.search()
                self.assertBackTo(step2, "手順3の検索・クリア後")
                for expected in (step2, step1, origin):
                    self.press_back()
                    self.assertEqual(self.url.split("?")[0], expected)


class OtherEditScreenReturnTests(_ScreenTestCase):
    def test_search_keeps_the_screen_to_return_to(self):
        department = Department.objects.create(name="戻り先部")
        self.user.department = department
        self.user.save(update_fields=["department"])
        group = UserGroup.objects.create(
            name="戻り先グループ",
            created_by=self.user,
            access_list=create_restricted_acl(self.user, name="戻り先グループACL"),
        )
        group.members.add(self.user)
        acl = create_restricted_acl(self.user, name="戻り先ACL")
        category = TagCategory.objects.create(name="戻り先分類")
        screens = {
            "部署": reverse("accounts:department_detail", args=[department.pk]),
            "ユーザーグループ": reverse("user_groups:user_group_detail", args=[group.pk]),
            "アクセスリスト": reverse("permissions:access_list_detail", args=[acl.pk]),
            "タグ分類": reverse("tags:tag_category_detail", args=[category.pk]),
            "相手先担当者の選択": reverse("quotations:search_persons") + "?next=/quotations/",
            "会社の選択": reverse("quotations:search_companies") + "?next=/quotations/",
            "品目の検索": reverse("quotations:item_search"),
        }
        stack = self.stack_for(self.ORIGIN, "deals:deal_list")
        for name, path in screens.items():
            with self.subTest(screen=name):
                self.url = "/"
                separator = "&" if "?" in path else "?"
                self.open(f"{path}{separator}back_stack={stack}")
                self.assertBackTo(self.ORIGIN, "開く")
                for step in ("検索", "もう一度検索"):
                    self.search()
                    self.assertBackTo(self.ORIGIN, step)

    def test_screen_opened_directly_never_has_an_empty_back_link(self):
        """履歴なしで開いた画面でも、押して同じ画面に戻るだけの「戻る」を出さない。"""
        group = UserGroup.objects.create(
            name="直接開くグループ",
            created_by=self.user,
            access_list=create_restricted_acl(self.user, name="直接開くACL"),
        )
        group.members.add(self.user)
        for path in (
            reverse("user_groups:user_group_detail", args=[group.pk]),
            reverse("deals:deal_users_manage", args=[self.deal.pk]),
            reverse("quotations:search_persons") + "?next=/quotations/",
        ):
            with self.subTest(path=path):
                self.url = "/"
                self.open(path)
                for _ in range(2):
                    self.search()
                    self.assertNotIn("", self.back_hrefs())
