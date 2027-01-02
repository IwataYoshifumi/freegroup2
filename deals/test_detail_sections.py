"""案件詳細の区画の開閉を、「戻る」で戻ったときだけ元に戻すための判定。

開閉そのものはブラウザ（app.js）が覚える。ここでは、サーバーが「戻ってきた」と知らせる条件と、
画面の区画に名前が付いていることを確かめる。
"""

import re
from html import unescape
from urllib.parse import urlparse

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from permissions.test_helpers import create_test_deal

User = get_user_model()


class DealDetailReturnTests(TestCase):
    def setUp(self):
        user = User.objects.create_superuser("sections", "sections@example.com", "password")
        user.user_permissions.add(*Permission.objects.filter(codename__in=["view_deal"]))
        self.client.force_login(user)
        self.deal = create_test_deal(name="開閉の案件", owner=user)
        self.other = create_test_deal(name="別の案件", owner=user)
        self.url = reverse("deals:deal_detail", args=[self.deal.pk])

    def get(self, url, referer=None):
        extra = {"HTTP_REFERER": f"http://testserver{referer}"} if referer else {}
        response = self.client.get(url, **extra)
        self.assertEqual(response.status_code, 200)
        return response

    def child_url(self, detail_response):
        """案件詳細にある、別の画面への（戻るの履歴を引き継ぐ）リンク。"""
        html = unescape(detail_response.content.decode())
        target = reverse("deals:deal_users_manage", args=[self.deal.pk])
        return re.search(rf'href="({target}\?back_stack=[^"]+)"', html).group(1)

    def test_sections_have_names_to_remember(self):
        response = self.get(self.url)
        self.assertContains(response, "data-keeps-open")
        for key in ("activities", "attachments"):
            self.assertContains(response, f'data-section-key="{key}"')
        # Referer に戻るの履歴（クエリ）まで入る設定であること
        self.assertEqual(response["Referrer-Policy"], "same-origin")

    def test_returning_from_a_screen_opened_here_restores(self):
        child = self.child_url(self.get(self.url, referer=reverse("deals:deal_list")))
        back_link = self.get(child).context["back"].back_url
        self.assertEqual(urlparse(back_link).path, self.url)

        response = self.get(back_link, referer=child)
        self.assertTrue(response.context["restore_open_sections"])
        self.assertContains(response, "data-restore-open")

    def test_reload_on_the_same_screen_restores(self):
        response = self.get(self.url, referer=f"{self.url}?show_archived_docs=1")
        self.assertTrue(response.context["restore_open_sections"])

    def test_opening_afresh_does_not_restore(self):
        other_child = self.client.get(reverse("deals:deal_detail", args=[self.other.pk]))
        html = unescape(other_child.content.decode())
        other_screen = re.search(r'href="(/deals/[^"]+/users/manage/\?back_stack=[^"]+)"', html).group(1)
        for referer in (None, reverse("deals:deal_list"), other_screen):
            with self.subTest(referer=referer):
                response = self.get(self.url, referer=referer)
                self.assertFalse(response.context["restore_open_sections"])
                self.assertNotContains(response, "data-restore-open")

    def test_another_site_is_ignored(self):
        response = self.client.get(self.url, HTTP_REFERER=f"http://example.com{self.url}")
        self.assertFalse(response.context["restore_open_sections"])
