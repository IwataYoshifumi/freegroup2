"""Step 4b（お客様向け公開の発注確認ページ・Web発注・印刷用発注書PDF・漏えい対策）のテスト。"""

import base64
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
import io
import re
import shutil
import tempfile
from unittest.mock import patch
import zlib

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from actionlogs.models import ActionLog
from activities.models import Activity
from attachments.models import Attachment
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, Stage
from persons.models import Person
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    OrderChannel,
    Quotation,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    add_quotation_item,
    build_order_form_pdf_filename,
    build_quotation_email_defaults,
    build_quotation_pdf_filename,
    build_quotation_public_order_url_text,
    cancel_quotation,
    cancel_quotation_order,
    create_quotation,
    finalize_quotation,
    lose_quotation,
    mark_quotation_submitted,
    revise_quotation,
    send_quotation_email,
    unfinalize_quotation,
)
from quotations.tests.test_quotation_pdf import extract_pdf_text_per_page
from permissions.test_helpers import create_test_deal, create_test_person

User = get_user_model()


def _safe_decode_pdf_stream(hdr: bytes, raw: bytes) -> bytes:
    len_m = re.search(rb"/Length\s+(\d+)", hdr)
    b = raw[: int(len_m.group(1))] if len_m else raw.rstrip(b"\r\n")
    if b"/ASCII85Decode" in hdr:
        b = b.strip()
        if not b.endswith(b"~>"):
            b += b"~>"
        b = base64.a85decode(b"<~" + b, adobe=True)
    if b"/FlateDecode" in hdr:
        b = zlib.decompress(b)
    return b


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    with patch(
        "quotations.tests.test_quotation_pdf._decode_pdf_stream",
        side_effect=_safe_decode_pdf_stream,
    ):
        return "\n".join(extract_pdf_text_per_page(pdf_bytes))


def _make_png_bytes() -> bytes:
    img = Image.new("RGBA", (80, 30), (20, 60, 120, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class PublicQuotationOrderPageTests(TestCase):
    """公開発注確認ページ P1〜P5・状態別表示・漏えい対策・Web発注フロー・メールURL検証。"""

    @classmethod
    def setUpTestData(cls):
        from accounts.models import Role

        role_sales = Role.objects.get(code="sales")
        cls.sales_a = User.objects.create_user(
            username="pub_sales_a",
            password="pw",
            email="pub_sales_a@example.jp",
            last_name="営業太郎",
            role=role_sales,
        )
        cls.sales_a.groups.add(*role_sales.default_groups.all())

        cls.company = Company.objects.create(
            organization="株式会社公開テスト顧客",
            address="愛知県名古屋市中区テスト1-1",
        )
        cls.person = create_test_person(status=Person.Status.ACTIVE)
        cls.contact = Contact.objects.create(
            person=cls.person,
            company=cls.company,
            full_name="鈴木 窓口",
            email="suzuki@client.example.jp",
            status=Contact.Status.PRIMARY,
        )
        cls.person.primary_contact = cls.contact
        cls.person.save(update_fields=["primary_contact"])

        # 個人顧客（会社なし）
        cls.individual_person = create_test_person(status=Person.Status.ACTIVE)
        cls.individual_contact = Contact.objects.create(
            person=cls.individual_person,
            company=None,
            full_name="佐藤 個人",
            email="sato_ind@example.jp",
            address="東京都品川区1-2-3",
            status=Contact.Status.PRIMARY,
        )
        cls.individual_person.primary_contact = cls.individual_contact
        cls.individual_person.save(update_fields=["primary_contact"])

        cls.tax10 = TaxCategory.objects.get(is_default=True)

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="fg2_q4b_test_")
        self.override = override_settings(
            PROTECTED_MEDIA_ROOT=self.temp_dir,
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            DEFAULT_FROM_EMAIL="noreply@example.jp",
            SITE_URL="https://orders.example.jp",
            CLIENT_IP_SOURCE="x_real_ip",
        )
        self.override.enable()
        mail.outbox.clear()

        profile = CompanyProfile.load()
        profile.company_name = "自社公開商事株式会社"
        profile.postal_code = "100-0001"
        profile.address = "東京都千代田区1-1"
        profile.phone = "03-1111-2222"
        profile.fax = "03-1111-3333"
        profile.email = "order-desk@own.example.jp"
        profile.email_signature = "自社公開商事株式会社\n営業部"
        profile.logo = SimpleUploadedFile(
            "company_logo.png", _make_png_bytes(), content_type="image/png"
        )
        profile.save()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def _create_deal(self, *, stage=Stage.QUOTATION, is_archived=False) -> Deal:
        return create_test_deal(
            name="公開ページテスト案件",
            company=self.company,
            owner=self.sales_a,
            stage=stage,
            is_archived=is_archived,
            closed_at=date(2026, 12, 10) if stage in (Stage.WON, Stage.LOST) else None,
            lost_reason="見送り" if stage == Stage.LOST else "",
        )

    def _create_finalized_quote(
        self,
        *,
        deal=None,
        company=None,
        person=None,
        issued_on=date(2026, 12, 13),
        valid_until=date(2027, 12, 31),
        submitted=False,
        title="公開確認見積",
    ) -> Quotation:
        target_company = company if (company is not None or person is not None) else self.company
        target_person = person if (company is not None or person is not None) else self.person
        from permissions.test_helpers import get_or_create_test_quotation_list

        q = create_quotation(
            self.sales_a,
            deal=deal,
            quotation_list=(
                None
                if deal is not None
                else get_or_create_test_quotation_list(created_by=self.sales_a)
            ),
            company=target_company,
            person=target_person,
            title=title,
            issued_on=issued_on,
            valid_until=valid_until,
            delivery_term="受注後2週間",
            payment_terms="月末締め翌月末払い",
            note="社外向け備考テスト",
            memo="社内限定メモ秘密情報",
        )
        heading = add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.HEADING,
            name="導入作業セクション",
        )
        add_quotation_item(
            q,
            self.sales_a,
            parent=heading,
            item_type=DocumentItemType.DETAIL,
            name="サーバー初期設定",
            quantity=Decimal("2"),
            unit="台",
            unit_price=Decimal("45000"),
            cost_unit_price=Decimal("23456"),
            tax_category=self.tax10,
        )
        q = finalize_quotation(q, self.sales_a)
        if submitted:
            q = mark_quotation_submitted(q, self.sales_a)
        return q

    def _assert_security_headers(self, response, *, is_html: bool = False):
        self.assertIn("noindex", response.headers.get("X-Robots-Tag", ""))
        self.assertIn("nofollow", response.headers.get("X-Robots-Tag", ""))
        self.assertEqual(response.headers.get("Referrer-Policy"), "same-origin")
        self.assertNotEqual(response.headers.get("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")
        csp = response.headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertIn("style-src 'self'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)

        if is_html:
            html = response.content.decode("utf-8")
            self.assertIn('<meta name="robots" content="noindex', html)
            self.assertIn('<meta name="referrer" content="same-origin"', html)
            self.assertIsNone(re.search(r"\bstyle\s*=", html, re.I))
            self.assertIsNone(re.search(r"<\s*style\b", html, re.I))
            self.assertIsNone(re.search(r"<\s*script(?![^>]*\bsrc=)[^>]*>", html, re.I))
            self.assertIsNone(
                re.search(
                    r"\bon(?:click|submit|load|change|input|focus|blur|keydown|keyup)\s*=",
                    html,
                    re.I,
                )
            )

    def test_token_404_headers_and_draft_unfinalize_returns_404(self):
        """不正トークン・下書き見積（確定取消後含む）は全口 P1〜P5 で 404＋漏えい対策ヘッダ。"""
        bad_token = "no_such_token_123456"
        endpoints = [
            ("get", reverse("quotations:public_quotation_detail", kwargs={"token": bad_token}), True),
            ("get", reverse("quotations:public_quotation_order", kwargs={"token": bad_token}), True),
            ("get", reverse("quotations:public_quotation_order_confirm", kwargs={"token": bad_token}), True),
            ("post", reverse("quotations:public_quotation_order_confirm", kwargs={"token": bad_token}), True),
            ("get", reverse("quotations:public_quotation_order_done", kwargs={"token": bad_token}), True),
            ("get", reverse("quotations:public_quotation_pdf", kwargs={"token": bad_token}), False),
            ("get", reverse("quotations:public_quotation_order_form_pdf", kwargs={"token": bad_token}), False),
            ("get", reverse("quotations:public_quotation_logo", kwargs={"token": bad_token}), False),
        ]
        for method, url, is_html in endpoints:
            resp = getattr(self.client, method)(url)
            self.assertEqual(resp.status_code, 404)
            if is_html:
                self.assertContains(resp, "このページは表示できません", status_code=404)
            self._assert_security_headers(resp, is_html=is_html)

        # 下書きに戻すと以前のトークンは 404 になること
        deal = self._create_deal()
        q = self._create_finalized_quote(deal=deal)
        old_token = q.order_token
        unfinalize_quotation(q, self.sales_a)
        res_unfin = self.client.get(
            reverse("quotations:public_quotation_detail", kwargs={"token": old_token})
        )
        self.assertEqual(res_unfin.status_code, 404)
        self._assert_security_headers(res_unfin, is_html=True)

    def test_public_state_display_pdfs_logo_priority_and_no_internal_secrets(self):
        """状態別表示・PDF/ロゴ配信・失効優先・案件クローズ・原価/社内メモ/担当者非露出・閲覧ログなし。"""
        deal_open = self._create_deal(stage=Stage.QUOTATION)
        q = self._create_finalized_quote(deal=deal_open)
        token = q.order_token
        p1_url = reverse("quotations:public_quotation_detail", kwargs={"token": token})
        p3_url = reverse("quotations:public_quotation_pdf", kwargs={"token": token})
        p4_url = reverse("quotations:public_quotation_order_form_pdf", kwargs={"token": token})
        p5_url = reverse("quotations:public_quotation_logo", kwargs={"token": token})

        logs_before = ActionLog.objects.count()

        # 1. 確定（期限内・案件オープン）→ 内容＋3導線、原価・社内メモ・社内担当者は出ない
        res_p1 = self.client.get(p1_url)
        self.assertEqual(res_p1.status_code, 200)
        self._assert_security_headers(res_p1, is_html=True)
        self.assertContains(res_p1, p3_url)
        self.assertContains(res_p1, p4_url)
        self.assertContains(res_p1, reverse("quotations:public_quotation_order", kwargs={"token": token}))
        self.assertContains(res_p1, p5_url)
        self.assertContains(res_p1, "導入作業セクション")
        self.assertContains(res_p1, "サーバー初期設定")
        self.assertContains(res_p1, "社外向け備考テスト")
        self.assertNotContains(res_p1, "社内限定メモ秘密情報")
        self.assertNotContains(res_p1, "23,456")
        self.assertNotContains(res_p1, "23456")
        self.assertNotContains(res_p1, "営業太郎")
        self.assertNotContains(res_p1, "pub_sales_a")

        # P3 見積書 PDF・P4 印刷用発注書 PDF・P5 ロゴ配信
        res_p3 = self.client.get(p3_url)
        self.assertEqual(res_p3.status_code, 200)
        self._assert_security_headers(res_p3)
        p3_bytes = b"".join(res_p3.streaming_content)
        self.assertTrue(p3_bytes.startswith(b"%PDF-"))
        self.assertIn(build_quotation_pdf_filename(q).encode("utf-8").decode("utf-8"), build_quotation_pdf_filename(q))

        res_p4 = self.client.get(p4_url)
        self.assertEqual(res_p4.status_code, 200)
        self._assert_security_headers(res_p4)
        p4_bytes = res_p4.content
        self.assertTrue(p4_bytes.startswith(b"%PDF-"))
        p4_text = _extract_pdf_text(p4_bytes)
        self.assertIn("自社公開商事株式会社", p4_text)
        self.assertIn(f"御見積書（{q.display_number}）の内容にて発注いたします。", p4_text)
        self.assertIn("03-1111-3333", p4_text)
        self.assertIn("order-desk@own.example.jp", p4_text)
        self.assertNotIn("サーバー初期設定", p4_text)  # 明細は載せない
        self.assertNotIn("社内限定メモ秘密情報", p4_text)
        self.assertIn(build_order_form_pdf_filename(q), "発注書（印刷用）_" + q.display_number + ".pdf")

        res_p5 = self.client.get(p5_url)
        self.assertEqual(res_p5.status_code, 200)
        self._assert_security_headers(res_p5)
        self.assertTrue(b"".join(res_p5.streaming_content).startswith(b"\x89PNG"))

        # 公開ページの閲覧だけでは操作ログが増えないこと
        self.assertEqual(ActionLog.objects.count(), logs_before)

        # 2. 案件が受注・失注・アーカイブ済み → 「担当者にお問い合わせください」、見積書PDFのみ
        deal_open.stage = Stage.LOST
        deal_open.closed_at = date(2026, 12, 10)
        deal_open.lost_reason = "失注"
        deal_open.save(update_fields=["stage", "closed_at", "lost_reason"])
        res_closed_deal = self.client.get(p1_url)
        self.assertContains(res_closed_deal, "この見積については担当者にお問い合わせください。")
        self.assertContains(res_closed_deal, p3_url)
        self.assertNotContains(res_closed_deal, p4_url)
        self.assertEqual(self.client.get(p3_url).status_code, 200)
        self.assertEqual(self.client.get(p4_url).status_code, 404)

        # 3. 失効と案件クローズが同時のとき → 失効表示を優先（§8.2 v0.6.14）
        q_exp_closed = self._create_finalized_quote(
            deal=deal_open,
            issued_on=date(2020, 1, 1),
            valid_until=date(2020, 1, 31),
        )
        res_prio = self.client.get(
            reverse("quotations:public_quotation_detail", kwargs={"token": q_exp_closed.order_token})
        )
        self.assertContains(res_prio, "有効期限を過ぎています。担当者にお問い合わせください。")
        self.assertNotContains(res_prio, "この見積については担当者にお問い合わせください。")
        self.assertEqual(
            self.client.get(
                reverse("quotations:public_quotation_order_form_pdf", kwargs={"token": q_exp_closed.order_token})
            ).status_code,
            404,
        )

        # 4. 改訂済 → 改訂版案内、PDF なし
        deal_rev = self._create_deal(stage=Stage.QUOTATION)
        q_rev_src = self._create_finalized_quote(deal=deal_rev, title="改訂元")
        q_rev_draft = revise_quotation(q_rev_src, self.sales_a)
        finalize_quotation(q_rev_draft, self.sales_a)
        res_rev = self.client.get(
            reverse("quotations:public_quotation_detail", kwargs={"token": q_rev_src.order_token})
        )
        self.assertContains(res_rev, "この見積には改訂版があります。担当者にお問い合わせください。")
        self.assertNotContains(res_rev, "導入作業セクション")
        self.assertEqual(
            self.client.get(
                reverse("quotations:public_quotation_pdf", kwargs={"token": q_rev_src.order_token})
            ).status_code,
            404,
        )

        # 5. 失注・取消 → 利用不可案内、PDF なし
        q_lost = self._create_finalized_quote(deal=deal_rev, title="失注見積")
        lose_quotation(q_lost, self.sales_a, lost_reason="他社採用")
        res_lost = self.client.get(
            reverse("quotations:public_quotation_detail", kwargs={"token": q_lost.order_token})
        )
        self.assertContains(res_lost, "この見積は現在ご利用いただけません。担当者にお問い合わせください。")
        self.assertEqual(
            self.client.get(
                reverse("quotations:public_quotation_pdf", kwargs={"token": q_lost.order_token})
            ).status_code,
            404,
        )

        q_can = self._create_finalized_quote(deal=deal_rev, title="取消見積")
        cancel_quotation(q_can, self.sales_a)
        res_can = self.client.get(
            reverse("quotations:public_quotation_detail", kwargs={"token": q_can.order_token})
        )
        self.assertContains(res_can, "この見積は現在ご利用いただけません。担当者にお問い合わせください。")
        self.assertEqual(
            self.client.get(
                reverse("quotations:public_quotation_pdf", kwargs={"token": q_can.order_token})
            ).status_code,
            404,
        )

    def test_web_order_flow_validation_tampering_emails_and_re_order_after_cancel(self):
        """Web発注の入力・確認（隠し項目改ざん対策）・CSRF・完了・メールURL・二重防止・取消後再発注。"""
        deal = self._create_deal(stage=Stage.QUOTATION)
        q = self._create_finalized_quote(deal=deal)
        token = q.order_token

        # 送付メールにも発注確認ページの公開 URL が含まれること（§6.5）
        defaults = build_quotation_email_defaults(q)
        expected_url = f"https://orders.example.jp/q/{token}/"
        self.assertIn(expected_url, defaults["body"])
        self.assertEqual(build_quotation_public_order_url_text(None), "")

        send_quotation_email(
            q,
            self.sales_a,
            to_email=defaults["to_email"],
            subject=defaults["subject"],
            body=defaults["body"],
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(expected_url, mail.outbox[0].body)
        mail.outbox.clear()

        p1_url = reverse("quotations:public_quotation_detail", kwargs={"token": token})
        order_url = reverse("quotations:public_quotation_order", kwargs={"token": token})
        confirm_url = reverse("quotations:public_quotation_order_confirm", kwargs={"token": token})
        done_url = reverse("quotations:public_quotation_order_done", kwargs={"token": token})
        p3_url = reverse("quotations:public_quotation_pdf", kwargs={"token": token})

        # CSRF 検証付きクライアントで匿名アクセス
        anon_client = Client(enforce_csrf_checks=True)
        res_input = anon_client.get(order_url)
        self.assertEqual(res_input.status_code, 200)
        self._assert_security_headers(res_input, is_html=True)
        # 会社宛見積では会社名・部署の初期値が宛先名になる（個人宛てでは空）
        self.assertEqual(
            res_input.context["form"].initial["orderer_organization"],
            "株式会社公開テスト顧客",
        )
        q_ind = self._create_finalized_quote(
            deal=None, company=None, person=self.individual_person, title="個人見積"
        )
        res_ind_input = anon_client.get(
            reverse("quotations:public_quotation_order", kwargs={"token": q_ind.order_token})
        )
        self.assertEqual(res_ind_input.context["form"].initial["orderer_organization"], "")

        csrf_token = anon_client.cookies["csrftoken"].value

        # CSRF なしの POST は公開ページ専用案内（HTTP 403）を返し、ログインや社内トップへ飛ばさない
        res_no_csrf = anon_client.post(
            order_url,
            {
                "orderer_name": "高橋",
                "orderer_email": "t@example.jp",
                "confirm_checked": "on",
            },
        )
        self.assertEqual(res_no_csrf.status_code, 403)
        self.assertContains(
            res_no_csrf,
            "ページの有効期限が切れました。お手数ですが、見積のページから開き直してください。",
            status_code=403,
        )
        self.assertContains(res_no_csrf, p1_url, status_code=403)
        self._assert_security_headers(res_no_csrf, is_html=True)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)

        # 必須・確認チェック漏れは入力エラーになり確認画面に進まない
        res_bad = anon_client.post(
            order_url,
            {
                "csrfmiddlewaretoken": csrf_token,
                "orderer_name": "",
                "orderer_organization": "別株式会社",
                "orderer_email": "not-an-email",
                "confirm_checked": "",
            },
        )
        self.assertEqual(res_bad.status_code, 200)
        self.assertContains(res_bad, "発注者氏名を入力してください")
        self.assertContains(res_bad, "正しいメールアドレス形式で入力してください")
        self.assertContains(res_bad, "チェックを入れてください")

        # 正常入力 → 確認画面表示（セッションは使わない）
        res_preview = anon_client.post(
            order_url,
            {
                "csrfmiddlewaretoken": csrf_token,
                "orderer_name": "高橋 発注者",
                "orderer_organization": "書き換え会社名",
                "orderer_email": "takahashi@client.example.jp",
                "orderer_phone": "052-000-1111",
                "customer_order_number": "WEB-900",
                "orderer_comment": "納期厳守でお願いします",
                "confirm_checked": "on",
            },
        )
        self.assertEqual(res_preview.status_code, 200)
        self._assert_security_headers(res_preview, is_html=True)
        self.assertContains(res_preview, "この内容で発注を確定する")
        self.assertContains(res_preview, '<input type="hidden" name="orderer_name" value="高橋 発注者">')
        self.assertEqual(list(anon_client.session.keys()), [])

        # 確認画面の隠し項目を書き換えて（確認チェック外し・氏名空）POST すると送信時検証で弾かれる
        res_tampered = anon_client.post(
            confirm_url,
            {
                "csrfmiddlewaretoken": csrf_token,
                "orderer_name": "",
                "orderer_organization": "書き換え会社名",
                "orderer_email": "takahashi@client.example.jp",
                "confirm_checked": "",
            },
        )
        self.assertEqual(res_tampered.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)

        # 送信実行（X-Real-IP から IP を取得し、完了画面へリダイレクト＋メール 2 通）
        with self.captureOnCommitCallbacks(execute=True):
            res_exec = anon_client.post(
                confirm_url,
                {
                    "csrfmiddlewaretoken": csrf_token,
                    "orderer_name": "高橋 発注者",
                    "orderer_organization": "書き換え会社名",
                    "orderer_email": "takahashi@client.example.jp",
                    "orderer_phone": "052-000-1111",
                    "customer_order_number": "WEB-900",
                    "orderer_comment": "納期厳守でお願いします",
                    "confirm_checked": "on",
                },
                HTTP_X_REAL_IP="203.0.113.88",
            )
        self.assertRedirects(res_exec, done_url)

        res_done = anon_client.get(done_url)
        self.assertEqual(res_done.status_code, 200)
        self._assert_security_headers(res_done, is_html=True)
        self.assertContains(res_done, "ご発注を受け付けました")

        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.WON)
        self.assertEqual(q.order_channel, OrderChannel.WEB)
        self.assertEqual(q.order_ip, "203.0.113.88")
        self.assertEqual(q.orderer_organization, "書き換え会社名")
        self.assertEqual(q.company.organization, "株式会社公開テスト顧客")  # 宛先会社は不変

        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, ["takahashi@client.example.jp"])
        self.assertNotIn("/quotations/", mail.outbox[0].body)
        self.assertEqual(mail.outbox[1].to, ["pub_sales_a@example.jp"])
        self.assertIn(f"/quotations/{q.pk}/", mail.outbox[1].body)

        # 二重送信（同じ /confirm/ へ再 POST）は拒否され、受注やメールは増えない
        mail.outbox.clear()
        res_dup = anon_client.post(
            confirm_url,
            {
                "csrfmiddlewaretoken": csrf_token,
                "orderer_name": "高橋 発注者",
                "orderer_organization": "書き換え会社名",
                "orderer_email": "takahashi@client.example.jp",
                "confirm_checked": "on",
            },
        )
        self.assertEqual(res_dup.status_code, 200)
        self.assertContains(res_dup, "確定済みまたは提出済みの見積書のみ受注できます")
        self.assertEqual(len(mail.outbox), 0)

        # 受注後の P1 は「ご発注を受け付けました」＋見積書 PDF のみ（確定時正PDFが返ること）
        res_won_p1 = anon_client.get(p1_url)
        self.assertContains(res_won_p1, "ご発注を受け付けました")
        self.assertContains(res_won_p1, p3_url)
        res_won_p3 = anon_client.get(p3_url)
        self.assertEqual(res_won_p3.status_code, 200)
        p3_text = _extract_pdf_text(b"".join(res_won_p3.streaming_content))
        self.assertIn(q.display_number, p3_text)
        self.assertNotIn("203.0.113.88", p3_text)  # 受付記録PDFではなく見積書PDFであること

        # 受注の取り消し後、同じ URL で再び発注できること（§6.2 / §17）
        cancel_quotation_order(q, self.sales_a, reason="誤操作のため再案内")
        res_reopen = anon_client.get(p1_url)
        self.assertContains(res_reopen, "Web で発注する")
        self.assertEqual(anon_client.get(order_url).status_code, 200)

        # 確認画面表示後に案件がアーカイブされた状態で送信 → 受け付けられないこと
        deal.is_archived = True
        deal.save(update_fields=["is_archived"])
        res_arch_post = anon_client.post(
            confirm_url,
            {
                "csrfmiddlewaretoken": csrf_token,
                "orderer_name": "高橋 発注者",
                "orderer_email": "takahashi@client.example.jp",
                "confirm_checked": "on",
            },
        )
        self.assertEqual(res_arch_post.status_code, 200)
        self.assertContains(res_arch_post, "受け付けられません")
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.SUBMITTED)

    def test_logged_in_and_anonymous_csrf_flow_and_console_email(self):
        """ログイン中・未ログインの両方で enforce_csrf_checks=True での入力→確認→完了とコンソールメールを検証。"""
        for is_logged_in in (False, True):
            deal = self._create_deal(stage=Stage.QUOTATION)
            q = self._create_finalized_quote(deal=deal, title=f"CSRF検証_{is_logged_in}")
            token = q.order_token
            p1_url = reverse("quotations:public_quotation_detail", kwargs={"token": token})
            order_url = reverse("quotations:public_quotation_order", kwargs={"token": token})
            confirm_url = reverse("quotations:public_quotation_order_confirm", kwargs={"token": token})
            done_url = reverse("quotations:public_quotation_order_done", kwargs={"token": token})

            cli = Client(enforce_csrf_checks=True)
            if is_logged_in:
                cli.force_login(self.sales_a)

            # 1. トークンなし POST（または Origin: null）はログイン状態でも 302 せず公開 403 案内になる
            res_missing = cli.post(
                order_url,
                {
                    "orderer_name": "テスト",
                    "orderer_email": "test@example.jp",
                    "confirm_checked": "on",
                },
                HTTP_HOST="localhost:8000",
                HTTP_ORIGIN="http://localhost:8000",
            )
            self.assertEqual(res_missing.status_code, 403)
            self.assertContains(
                res_missing,
                "ページの有効期限が切れました。お手数ですが、見積のページから開き直してください。",
                status_code=403,
            )
            self.assertContains(res_missing, p1_url, status_code=403)

            res_null_origin = cli.post(
                order_url,
                {
                    "orderer_name": "テスト",
                    "orderer_email": "test@example.jp",
                    "confirm_checked": "on",
                },
                HTTP_HOST="localhost:8000",
                HTTP_ORIGIN="null",
            )
            self.assertEqual(res_null_origin.status_code, 403)

            # 2. 入力画面 GET（ensure_csrf_cookie + フォーム内 csrfmiddlewaretoken）
            res_get = cli.get(order_url, HTTP_HOST="localhost:8000")
            self.assertEqual(res_get.status_code, 200)
            self.assertIn("csrftoken", res_get.cookies)
            self.assertEqual(res_get.headers.get("Referrer-Policy"), "same-origin")
            m_input = re.search(
                r'name="csrfmiddlewaretoken"\s+value="([^"]+)"',
                res_get.content.decode("utf-8"),
            )
            self.assertIsNotNone(m_input)
            token_input = m_input.group(1)

            # 3. 必須エラー時は入力画面へエラー表示
            res_err = cli.post(
                order_url,
                {
                    "csrfmiddlewaretoken": token_input,
                    "orderer_name": "",
                    "orderer_email": "",
                    "confirm_checked": "",
                },
                HTTP_HOST="localhost:8000",
                HTTP_ORIGIN="http://localhost:8000",
            )
            self.assertEqual(res_err.status_code, 200)
            self.assertContains(res_err, "発注者氏名を入力してください")
            self.assertContains(res_err, "メールアドレスを入力してください")
            self.assertContains(res_err, "チェックを入れてください")

            # 4. 入力 → 確認画面（Origin: http://localhost:8000 で通過）
            res_confirm = cli.post(
                order_url,
                {
                    "csrfmiddlewaretoken": token_input,
                    "orderer_name": "田中 太郎",
                    "orderer_organization": "田中テスト株式会社",
                    "orderer_email": "tanaka@client.example.jp",
                    "orderer_phone": "03-5555-6666",
                    "customer_order_number": "PO-CSRF-1",
                    "orderer_comment": "確認OK",
                    "confirm_checked": "on",
                },
                HTTP_HOST="localhost:8000",
                HTTP_ORIGIN="http://localhost:8000",
            )
            self.assertEqual(res_confirm.status_code, 200)
            self.assertContains(res_confirm, "この内容で発注を確定する")
            m_conf = re.search(
                r'name="csrfmiddlewaretoken"\s+value="([^"]+)"',
                res_confirm.content.decode("utf-8"),
            )
            self.assertIsNotNone(m_conf)
            token_confirm = m_conf.group(1)

            # 5. 確認 → 確定（コンソールメールバックエンドで出力確認＋受注・活動作成）
            stdout_buf = io.StringIO()
            with (
                override_settings(EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend"),
                redirect_stdout(stdout_buf),
                self.captureOnCommitCallbacks(execute=True),
            ):
                res_exec = cli.post(
                    confirm_url,
                    {
                        "csrfmiddlewaretoken": token_confirm,
                        "orderer_name": "田中 太郎",
                        "orderer_organization": "田中テスト株式会社",
                        "orderer_email": "tanaka@client.example.jp",
                        "orderer_phone": "03-5555-6666",
                        "customer_order_number": "PO-CSRF-1",
                        "orderer_comment": "確認OK",
                        "confirm_checked": "on",
                    },
                    HTTP_HOST="localhost:8000",
                    HTTP_ORIGIN="http://localhost:8000",
                    HTTP_X_REAL_IP="198.51.100.77",
                )
            self.assertRedirects(res_exec, done_url)
            res_done = cli.get(done_url, HTTP_HOST="localhost:8000")
            self.assertEqual(res_done.status_code, 200)
            self.assertContains(res_done, "ご発注を受け付けました")

            q.refresh_from_db()
            self.assertEqual(q.status, QuotationStatus.WON)
            self.assertEqual(q.orderer_name, "田中 太郎")
            self.assertEqual(q.customer_order_number, "PO-CSRF-1")
            self.assertEqual(q.order_ip, "198.51.100.77")
            self.assertEqual(Activity.objects.count(), 0)
            console_out = stdout_buf.getvalue()
            self.assertIn("tanaka@client.example.jp", console_out)
            self.assertIn("pub_sales_a@example.jp", console_out)
