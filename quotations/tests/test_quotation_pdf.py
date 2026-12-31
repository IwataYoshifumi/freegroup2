"""見積書 PDF 生成・確定時自動保存・ロールバック後始末・配信画面のテスト（Step 3c）。"""

import base64
from datetime import date, timedelta
from decimal import Decimal
import io
import re
import shutil
import tempfile
from unittest.mock import patch
from urllib.parse import quote
import zlib

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageDraw

from accounts.models import Role
from attachments.models import Attachment
from attachments.services import delete_attachment
from companies.models import Company
from contacts.models import Contact
from deals.models import Deal, DealUser, Stage
from persons.models import Person
from permissions.test_helpers import close_response, get_or_create_test_quotation_list
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    Item,
    QuotationStatus,
    TaxCategory,
)
from quotations.services import (
    build_quotation_pdf_filename,
    create_quotation,
    finalize_quotation,
    generate_quotation_pdf_bytes,
    get_canonical_quotation_pdf_attachment,
    mark_quotation_submitted,
    revise_quotation,
    unfinalize_quotation,
)
from quotations.services.quotation_items import add_quotation_item
from permissions.test_helpers import create_restricted_deal_list, create_test_deal, create_test_person

User = get_user_model()


def _decode_pdf_stream(hdr: bytes, raw: bytes) -> bytes:
    """PDF ストリーム（ASCII85Decode / FlateDecode）を復号して返すテスト補助関数。"""
    b = raw.strip()
    if b"/ASCII85Decode" in hdr:
        if not b.endswith(b"~>"):
            b += b"~>"
        b = base64.a85decode(b"<~" + b, adobe=True)
    if b"/FlateDecode" in hdr:
        b = zlib.decompress(b)
    return b


def _decode_pdf_literal(raw_bytes: bytes) -> bytes:
    """PDF の (...) リテラル文字列中の 8進数エスケープ等をバイト列へ復元する。"""
    out = bytearray()
    i = 0
    n = len(raw_bytes)
    while i < n:
        ch = raw_bytes[i]
        if ch != 92:  # '\\'
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            break
        esc = raw_bytes[i]
        if 48 <= esc <= 55:  # octal \ddd
            oct_digits = [esc]
            j = 1
            while j < 3 and i + j < n and 48 <= raw_bytes[i + j] <= 55:
                oct_digits.append(raw_bytes[i + j])
                j += 1
            out.append(int(bytes(oct_digits), 8))
            i += j
        elif esc == ord("n"):
            out.append(10)
            i += 1
        elif esc == ord("r"):
            out.append(13)
            i += 1
        elif esc == ord("t"):
            out.append(9)
            i += 1
        elif esc == ord("b"):
            out.append(8)
            i += 1
        elif esc == ord("f"):
            out.append(12)
            i += 1
        else:
            out.append(esc)
            i += 1
    return bytes(out)


def extract_pdf_text_per_page(pdf_bytes: bytes) -> list[str]:
    """ReportLab 生成 PDF バイト列から ToUnicode CMap を使ってページごとの Unicode テキストを取り出す。"""
    objs: dict[int, tuple[bytes, bytes]] = {}
    for block in pdf_bytes.split(b"endobj"):
        b_strip = block.lstrip()
        if not b_strip:
            continue
        hdr_m = re.search(rb"(\d+)\s+0\s+obj\b", b_strip)
        if not hdr_m:
            continue
        oid = int(hdr_m.group(1))
        b_strip = b_strip[hdr_m.start() :]
        s_idx = b_strip.find(b"stream\n")
        if s_idx < 0:
            s_idx = b_strip.find(b"stream\r\n")
            s_off = 8
        else:
            s_off = 7
        if s_idx >= 0:
            e_idx = b_strip.rfind(b"endstream")
            hdr = b_strip[:s_idx]
            stream_data = _decode_pdf_stream(hdr, b_strip[s_idx + s_off : e_idx])
        else:
            hdr = b_strip
            stream_data = b""
        objs[oid] = (hdr, stream_data)

    # /ToUnicode オブジェクトごとの CMap（code_bytes -> Unicode str）を作成
    cmap_by_oid: dict[int, dict[bytes, str]] = {}
    for oid, (_hdr, body) in objs.items():
        if b"begincmap" not in body and b"beginbfchar" not in body:
            continue
        mapping: dict[bytes, str] = {}
        for bm in re.finditer(rb"beginbfchar\s*(.*?)\s*endbfchar", body, re.S):
            for src_hex, dst_hex in re.findall(
                rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", bm.group(1)
            ):
                mapping[bytes.fromhex(src_hex.decode())] = bytes.fromhex(
                    dst_hex.decode()
                ).decode("utf-16-be", errors="replace")
        for bm in re.finditer(rb"beginbfrange\s*(.*?)\s*endbfrange", body, re.S):
            for s_hex, e_hex, d_hex in re.findall(
                rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", bm.group(1)
            ):
                start = int(s_hex, 16)
                end = int(e_hex, 16)
                dst = int(d_hex, 16)
                byte_len = len(s_hex) // 2
                for idx, code in enumerate(range(start, end + 1)):
                    mapping[code.to_bytes(byte_len, "big")] = chr(dst + idx)
        cmap_by_oid[oid] = mapping

    # フォントリソース名（/F2+0 等）→ ToUnicode CMap マップを構築
    font_cmaps: dict[bytes, dict[bytes, str]] = {}
    for _oid, (hdr, _) in objs.items():
        tu_m = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", hdr)
        name_m = re.search(rb"/Name\s+/([^\s/\[\]<>]+)", hdr)
        if tu_m and name_m:
            tu_oid = int(tu_m.group(1))
            if tu_oid in cmap_by_oid:
                font_cmaps[name_m.group(1)] = cmap_by_oid[tu_oid]
        for fname, target_id_b in re.findall(rb"/([^\s/\[\]<>]+)\s+(\d+)\s+0\s+R", hdr):
            target_oid = int(target_id_b)
            if target_oid in objs and fname not in font_cmaps:
                thdr, _ = objs[target_oid]
                tu_m2 = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", thdr)
                if tu_m2:
                    tu_oid2 = int(tu_m2.group(1))
                    if tu_oid2 in cmap_by_oid:
                        font_cmaps[fname] = cmap_by_oid[tu_oid2]

    # /Type /Page ごとに /Contents を辿りテキストを抽出
    page_texts: list[str] = []
    page_objs = [
        (oid, hdr)
        for oid, (hdr, _) in sorted(objs.items())
        if re.search(rb"/Type\s+/Page\b", hdr)
    ]
    for _p_oid, p_hdr in page_objs:
        c_refs = []
        cm_single = re.search(rb"/Contents\s+(\d+)\s+0\s+R", p_hdr)
        if cm_single:
            c_refs = [int(cm_single.group(1))]
        else:
            cm_arr = re.search(rb"/Contents\s*\[(.*?)\]", p_hdr, re.S)
            if cm_arr:
                c_refs = [int(x) for x in re.findall(rb"(\d+)\s+0\s+R", cm_arr.group(1))]

        combined_stream = b"\n".join(objs[cid][1] for cid in c_refs if cid in objs)
        active_font: bytes = b"F1"
        buf: list[str] = []

        token_re = re.compile(
            rb"/([^\s/\[\]<>]+)\s+[0-9.]+\s+Tf|\((?:\\.|[^\\()])*\)\s*Tj"
        )
        for tm in token_re.finditer(combined_stream):
            tok = tm.group(0)
            if tm.group(1) is not None:
                active_font = tm.group(1)
            else:
                # "(...) Tj"
                end_paren = tok.rfind(b")")
                lit_bytes = _decode_pdf_literal(tok[1:end_paren])
                cmap = font_cmaps.get(active_font)
                if cmap:
                    for b_val in lit_bytes:
                        key = bytes([b_val])
                        if key in cmap:
                            buf.append(cmap[key])
                        else:
                            buf.append(chr(b_val))
                else:
                    buf.append(lit_bytes.decode("latin1", errors="replace"))
        page_texts.append("".join(buf))
    return page_texts


def _make_png_bytes(width: int = 80, height: int = 80, *, color=(196, 38, 38, 220)) -> bytes:
    img = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle([2, 2, width - 3, height - 3], outline=color, width=4)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


class QuotationPdfTests(TestCase):
    """見積書 PDF 生成・確定自動保存・配信画面の統合テスト。"""

    @classmethod
    def setUpTestData(cls):
        cls.sales_role = Role.objects.get(code="sales")
        cls.viewer_role = Role.objects.get(code="viewer")

        cls.sales_a = User.objects.create_user(
            username="qpdf_sales_a", password="pw", role=cls.sales_role
        )
        cls.sales_a.groups.add(*cls.sales_role.default_groups.all())

        cls.sales_b = User.objects.create_user(
            username="qpdf_sales_b", password="pw", role=cls.sales_role
        )
        cls.sales_b.groups.add(*cls.sales_role.default_groups.all())

        cls.viewer_u = User.objects.create_user(
            username="qpdf_viewer", password="pw", role=cls.viewer_role
        )
        cls.viewer_u.groups.add(*cls.viewer_role.default_groups.all())

        cls.doc_admin = User.objects.create_user(
            username="qpdf_doc_admin", password="pw", role=cls.viewer_role
        )
        cls.doc_admin.groups.add(Group.objects.get(name="document_admin"))

        cls.company = Company.objects.create(
            organization="株式会社クライアント商事",
            address="東京都千代田区架空町1-2-3",
        )
        cls.person_corp = create_test_person(status=Person.Status.ACTIVE)
        cls.contact_corp = Contact.objects.create(
            person=cls.person_corp,
            company=cls.company,
            full_name="鈴木 太郎",
            department="購買部",
            status=Contact.Status.PRIMARY,
        )
        cls.person_corp.primary_contact = cls.contact_corp
        cls.person_corp.save(update_fields=["primary_contact"])

        cls.person_solo = create_test_person(status=Person.Status.ACTIVE)
        cls.contact_solo = Contact.objects.create(
            person=cls.person_solo,
            company=None,
            full_name="佐藤 個人花子",
            postal_code="460-0001",
            address="名古屋市中区三の丸1-1-1",
            status=Contact.Status.PRIMARY,
        )
        cls.person_solo.primary_contact = cls.contact_solo
        cls.person_solo.save(update_fields=["primary_contact"])

        cls.deal_a = create_test_deal(
            name="PDFテスト案件A",
            company=cls.company,
            owner=cls.sales_a,
            stage=Stage.QUOTATION,
            deal_list=create_restricted_deal_list(cls.sales_a),
        )
        DealUser.objects.create(deal=cls.deal_a, user=cls.viewer_u, can_edit=False)

        cls.tax10 = TaxCategory.objects.get(is_default=True)
        cls.catalog_item = Item.objects.create(
            name="高性能スイッチ",
            model_number="SW-9000",
            unit="台",
            currency="JPY",
            standard_unit_price=Decimal("50000"),
            standard_cost_unit_price=Decimal("30000"),
            default_tax_category=cls.tax10,
            is_active=True,
        )

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="fg2_qpdf_test_")
        self.override = override_settings(PROTECTED_MEDIA_ROOT=self.temp_dir)
        self.override.enable()

        profile = CompanyProfile.load()
        profile.company_name = "株式会社テスト自社"
        profile.postal_code = "100-0001"
        profile.address = "東京都中央区テスト町9-9"
        profile.phone = "03-0000-1111"
        profile.registration_number = "T1234567890123"
        profile.save()

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_pdf_content_hierarchy_multipage_negative_and_no_cost_or_memo(self):
        """PDFの内容（5段階層・長文折り返し・複数ページ見出し繰返・負金額・原価/社内メモ除外・会社/個人宛先）を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="基幹刷新 & <検証>",
            issued_on=date(2026, 12, 13),
            valid_until=date(2027, 1, 12),
            delivery_term="受注後2週間",
            payment_terms="月末締め翌月末払い",
            note="社外向け備考テスト",
            memo="SECRET_INTERNAL_MEMO_XYZ",
        )
        # 5段の階層を作成
        h1 = add_quotation_item(q, self.sales_a, item_type=DocumentItemType.HEADING, name="見出し1段目")
        h2 = add_quotation_item(q, self.sales_a, parent=h1, item_type=DocumentItemType.HEADING, name="見出し2段目")
        h3 = add_quotation_item(q, self.sales_a, parent=h2, item_type=DocumentItemType.HEADING, name="見出し3段目")
        h4 = add_quotation_item(q, self.sales_a, parent=h3, item_type=DocumentItemType.HEADING, name="見出し4段目")
        add_quotation_item(
            q,
            self.sales_a,
            parent=h4,
            item_type=DocumentItemType.DETAIL,
            item=self.catalog_item,
            name="非常に長い品名の機器テスト_折り返し確認用に十分な文字数を持たせたエンタープライズ仕様の製品です",
            quantity=Decimal("2.5"),
            unit="台",
            unit_price=Decimal("10000"),
            cost_unit_price=Decimal("7654"),
            tax_category=self.tax10,
            note="明細社外備考",
        )
        # ページまたぎを確実に発生させるため複数行を追加
        for idx in range(28):
            add_quotation_item(
                q,
                self.sales_a,
                item_type=DocumentItemType.DETAIL,
                name=f"追加作業項目 No.{idx + 1}",
                quantity=Decimal("1"),
                unit="式",
                unit_price=Decimal("1000"),
                cost_unit_price=Decimal("432"),
                tax_category=self.tax10,
            )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DISCOUNT,
            name="特別出精値引き",
            amount=Decimal("-1000"),
            tax_category=self.tax10,
        )

        # 印影・ロゴ付きでも印影なしでもエラーなく生成できること
        profile = CompanyProfile.load()
        profile.logo = SimpleUploadedFile("logo.png", _make_png_bytes(160, 48, color=(37, 99, 235, 255)), content_type="image/png")
        profile.seal_image = SimpleUploadedFile("seal.png", _make_png_bytes(100, 100), content_type="image/png")
        profile.save()

        pdf_bytes = generate_quotation_pdf_bytes(q)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        self.assertGreaterEqual(len(re.findall(rb"/Subtype\s*/Image\b", pdf_bytes)), 2)

        pages = extract_pdf_text_per_page(pdf_bytes)
        self.assertGreaterEqual(len(pages), 2)
        all_text = "\n".join(pages)

        # 宛先（会社あり時は会社名＋御中のみ、担当者名は出力しない）
        self.assertIn("株式会社クライアント商事", pages[0])
        self.assertIn("御中", pages[0])
        self.assertIn("東京都千代田区架空町1-2-3", pages[0])
        self.assertNotIn("鈴木", all_text)
        self.assertNotIn("太郎", all_text)

        # 下書き透かし、5段階層、品番、数量単位、負金額、合計、自社情報、社外備考
        self.assertIn("下書き", pages[0])
        self.assertIn("下書き", pages[1])
        self.assertIn("見出し1段目", all_text)
        self.assertIn("見出し4段目", all_text)
        self.assertIn("SW-9000", all_text)
        self.assertIn("非常に長い品名の機器テスト", all_text)
        self.assertIn("2.5 台", all_text)
        self.assertIn("-¥1,000", all_text)
        self.assertIn("株式会社テスト自社", all_text)
        self.assertIn("T1234567890123", all_text)
        self.assertIn("社外向け備考テスト", all_text)

        # 2ページ目にも表ヘッダ行が繰り返されること
        self.assertIn("品番・品名", pages[0])
        self.assertIn("品番・品名", pages[1])
        self.assertIn("数量", pages[1])
        self.assertIn("金額", pages[1])

        # 原価と社内メモは含まれないこと
        self.assertNotIn("SECRET_INTERNAL_MEMO_XYZ", all_text)
        self.assertNotIn("7,654", all_text)
        self.assertNotIn("7654", all_text)
        self.assertNotIn("19,135", all_text)  # 2.5 * 7654
        self.assertNotIn("仕入れ", all_text)
        self.assertNotIn("粗利率", all_text)

        # 会社なし・個人のお客様（担当者のみ → 「様」＋代表コンタクト住所）
        q_solo = create_quotation(
            self.sales_a,
            deal=None,
            quotation_list=get_or_create_test_quotation_list(created_by=self.sales_a),
            company=None,
            person=self.person_solo,
            title="個人向け見積",
        )
        add_quotation_item(
            q_solo,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="設定作業",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("15000"),
            tax_category=self.tax10,
        )
        solo_text = "\n".join(extract_pdf_text_per_page(generate_quotation_pdf_bytes(q_solo)))
        self.assertIn("佐藤 個人花子", solo_text)
        self.assertIn("様", solo_text)
        self.assertIn("〒460-0001 名古屋市中区三の丸1-1-1", solo_text)

        # ファイル名書式（枝番あり/なし、会社名・金額を含めない）
        self.assertEqual(build_quotation_pdf_filename(q), f"見積書_{q.display_number}.pdf")
        self.assertNotIn(self.company.organization, build_quotation_pdf_filename(q))

    def test_finalize_autosaves_pdf_keeps_history_and_selects_canonical_latest(self):
        """確定時自動保存・確定取消→再確定で2件残り最新が正・削除禁止・確定後自社変更で正PDF不変を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="確定PDFテスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="サーバー",
            quantity=Decimal("1"),
            unit="台",
            unit_price=Decimal("100000"),
            tax_category=self.tax10,
        )

        finalize_quotation(q, self.sales_a)
        atts1 = list(Attachment.objects.filter(quotation=q))
        self.assertEqual(len(atts1), 1)
        att1 = atts1[0]
        self.assertEqual(att1.auto_generated_kind, Attachment.AutoGeneratedKind.QUOTATION_FINALIZED)
        self.assertEqual(att1.uploaded_by, self.sales_a)
        self.assertEqual(att1.memo, "確定時の見積書（自動保存）")
        self.assertEqual(att1.original_filename, build_quotation_pdf_filename(q))
        self.assertTrue(att1.file.storage.exists(att1.file.name))

        # 確定PDFには下書き透かしが入らないこと
        with att1.file.open("rb") as fp:
            pdf1_text = "\n".join(extract_pdf_text_per_page(fp.read()))
        self.assertNotIn("下書き", pdf1_text)
        self.assertIn("確定PDFテスト", pdf1_text)

        # 自動保存の PDF は削除できないこと
        with self.assertRaises(ValidationError):
            delete_attachment(att1, self.sales_a)

        # 手動添付や発注受付記録（新しい日時でも）があっても「正」に選ばれないこと
        manual_att = Attachment.objects.create(
            quotation=q,
            auto_generated_kind="",
            file=SimpleUploadedFile("manual.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            original_filename="manual.pdf",
            uploaded_by=self.sales_a,
            memo="手動アップロード",
        )
        receipt_att = Attachment.objects.create(
            quotation=q,
            auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT,
            file=SimpleUploadedFile("receipt.pdf", b"%PDF-1.4\n", content_type="application/pdf"),
            original_filename="発注受付記録.pdf",
            uploaded_by=self.sales_a,
            memo="発注受付記録",
        )
        self.assertEqual(get_canonical_quotation_pdf_attachment(q), att1)

        # 確定を取り消して自社名を変更後に再確定 → 前のPDFを残したまま新しいPDFを保存し、正は新しい方
        q = unfinalize_quotation(q, self.sales_a)
        profile = CompanyProfile.load()
        profile.company_name = "株式会社新社名変更後"
        profile.save()

        # 時刻差を明確にして 2 本目を作成
        past = timezone.now() - timedelta(minutes=5)
        Attachment.objects.filter(pk__in=[att1.pk, manual_att.pk, receipt_att.pk]).update(
            created_at=past
        )
        q = finalize_quotation(q, self.sales_a)
        canonical = get_canonical_quotation_pdf_attachment(q)
        self.assertIsNotNone(canonical)
        self.assertNotEqual(canonical.pk, att1.pk)
        self.assertTrue(Attachment.objects.filter(pk=att1.pk).exists())
        with canonical.file.open("rb") as fp:
            pdf2_text = "\n".join(extract_pdf_text_per_page(fp.read()))
        self.assertIn("株式会社新社名変更後", pdf2_text)

        # その後さらに自社名を変えても、確定済みの正 PDF は変わらない（再生成しない）
        profile.company_name = "株式会社さらに変更"
        profile.save()
        self.client.force_login(self.sales_a)
        res_pdf = self.client.get(reverse("quotations:quotation_pdf", kwargs={"pk": q.pk}))
        self.assertEqual(res_pdf.status_code, 200)
        streamed = b"".join(res_pdf.streaming_content)
        close_response(res_pdf)
        self.assertNotIn("株式会社さらに変更", "\n".join(extract_pdf_text_per_page(streamed)))

    def test_finalize_pdf_failure_rolls_back_and_cleans_up_orphaned_file(self):
        """PDF 生成失敗・添付保存ロールバック時に状態変更なし＆保存ファイル後始末・ログ出力を検証。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="確定失敗テスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="保守",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )

        # 1. PDF 生成自体が例外 → 確定が失敗し、ログに例外の種類が残り、状態・合計・トークンが変わらない
        with self.assertLogs("quotations.services.quotation_status", level="ERROR") as log_cm:
            with patch(
                "quotations.services.pdf.generate_quotation_pdf_bytes",
                side_effect=RuntimeError("mock pdf boom"),
            ):
                with self.assertRaises(ValidationError):
                    finalize_quotation(q, self.sales_a)

        self.assertIn("RuntimeError", "\n".join(log_cm.output))
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.DRAFT)
        self.assertIsNone(q.total)
        self.assertIsNone(q.order_token)
        self.assertEqual(Attachment.objects.filter(quotation=q).count(), 0)

        # 2. 実ファイル書き込み後・Attachment.save() 失敗でロールバック時 → 書き込んだファイルが削除される
        written_names: list[str] = []
        orig_save = Attachment.save

        def _save_write_then_fail(self_att, *args, **kwargs):
            written_names.append(self_att.file.name)
            self.assertTrue(self_att.file.storage.exists(self_att.file.name))
            raise RuntimeError("mock db failure after file write")

        with patch.object(Attachment, "save", _save_write_then_fail):
            with self.assertLogs("quotations.services.quotation_status", level="ERROR"):
                with self.assertRaises(ValidationError):
                    finalize_quotation(q, self.sales_a)

        self.assertEqual(len(written_names), 1)
        storage = Attachment._meta.get_field("file").storage
        self.assertFalse(storage.exists(written_names[0]))
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.DRAFT)
        self.assertEqual(Attachment.objects.filter(quotation=q).count(), 0)

        # 3. 後始末（削除）自体にも失敗した場合は孤立ファイルとしてエラーログに残ること
        with patch.object(Attachment, "save", side_effect=RuntimeError("mock db failure")):
            with patch.object(storage, "delete", side_effect=OSError("disk locked")):
                with self.assertLogs("quotations.services.quotation_status", level="ERROR") as orphan_cm:
                    with self.assertRaises(ValidationError):
                        finalize_quotation(q, self.sales_a)
        self.assertTrue(
            any("孤立PDFファイル" in line and "OSError" in line for line in orphan_cm.output)
        )
        # テスト終了前に掃除（storage.delete モック解除済み）
        for fn in written_names:
            if storage.exists(fn):
                storage.delete(fn)

        # orig_save の未使用警告回避
        self.assertIsNotNone(orig_save)

    @override_settings(DEBUG=True)
    def test_pdf_view_permissions_filename_branch_and_error_displays_with_debug_true(self):
        """/quotations/<ID>/pdf/ の配信（下書き/確定後/枝番）、権限制御、確認・詳細画面エラー表示、DEBUG=True 動作。"""
        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="PDF画面確認テスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="設定一式",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        pdf_url = reverse("quotations:quotation_pdf", kwargs={"pk": q.pk})
        detail_url = reverse("quotations:quotation_detail", kwargs={"pk": q.pk})
        finalize_url = reverse("quotations:quotation_finalize", kwargs={"pk": q.pk})

        # 未ログインはログイン画面へ、権限なし・他担当は 403
        self.assertEqual(self.client.get(pdf_url).status_code, 302)
        self.client.force_login(self.sales_b)
        self.assertEqual(self.client.get(pdf_url).status_code, 403)

        # 閲覧権限（viewer_u）および帳票管理者（doc_admin）は下書きプレビューを開ける
        self.client.force_login(self.viewer_u)
        res_viewer_detail = self.client.get(detail_url)
        self.assertContains(res_viewer_detail, "PDFを見る")
        self.assertContains(res_viewer_detail, 'target="_blank"')
        res_draft_pdf = self.client.get(pdf_url)
        self.assertEqual(res_draft_pdf.status_code, 200)
        self.assertEqual(res_draft_pdf["Content-Type"], "application/pdf")
        expected_fname = quote(f"見積書_{q.display_number}.pdf")
        self.assertIn("inline;", res_draft_pdf["Content-Disposition"])
        self.assertIn(f"filename*=UTF-8''{expected_fname}", res_draft_pdf["Content-Disposition"])
        self.assertIn("下書き", "\n".join(extract_pdf_text_per_page(res_draft_pdf.content)))

        # ACL 権限のない帳票管理者（doc_admin）は 403（4-2 でバイパス廃止）
        self.client.force_login(self.doc_admin)
        self.assertEqual(self.client.get(pdf_url).status_code, 403)

        # 確定確認画面 POST で PDF 生成失敗時 → 確認画面に日本語エラーが出て状態は下書きのまま（UUID等を出さない）
        self.client.force_login(self.sales_a)
        with self.assertLogs("quotations.services.quotation_status", level="ERROR"):
            with patch(
                "quotations.services.pdf.generate_quotation_pdf_bytes",
                side_effect=RuntimeError("mock ui failure"),
            ):
                res_fin_err = self.client.post(finalize_url)
        self.assertEqual(res_fin_err.status_code, 200)
        self.assertContains(res_fin_err, "見積書PDFの生成に失敗したため")
        self.assertNotContains(res_fin_err, "RuntimeError")
        for err_msg in res_fin_err.context["errors"]:
            self.assertNotIn(str(q.pk), err_msg)
            self.assertNotIn("None", err_msg)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.DRAFT)

        # 通常確定 → 改訂（枝番2）→ 確定でファイル名に「-2.pdf」が付く
        res_fin_ok = self.client.post(finalize_url, follow=True)
        self.assertEqual(res_fin_ok.status_code, 200)
        q.refresh_from_db()
        self.assertEqual(q.status, QuotationStatus.FINALIZED)

        rev = revise_quotation(q, self.sales_a)
        rev = finalize_quotation(rev, self.sales_a)
        rev_pdf_url = reverse("quotations:quotation_pdf", kwargs={"pk": rev.pk})
        res_rev_pdf = self.client.get(rev_pdf_url)
        self.assertEqual(res_rev_pdf.status_code, 200)
        rev_fname = quote(f"見積書_{rev.number}-2.pdf")
        self.assertIn(f"filename*=UTF-8''{rev_fname}", res_rev_pdf["Content-Disposition"])
        rev_bytes = b"".join(res_rev_pdf.streaming_content)
        close_response(res_rev_pdf)
        self.assertNotIn("下書き", "\n".join(extract_pdf_text_per_page(rev_bytes)))

        # 提出済状態でも正PDFが返ること（rev を提出済へ変更して確認）
        mark_quotation_submitted(rev, self.sales_a)
        res_sub_pdf = self.client.get(rev_pdf_url)
        self.assertEqual(res_sub_pdf.status_code, 200)
        _ = b"".join(res_sub_pdf.streaming_content)
        close_response(res_sub_pdf)

        # 確定後の「正」PDF 欠損時はその場で生成せず詳細画面・PDF遷移ともエラー案内を出す
        canonical = get_canonical_quotation_pdf_attachment(rev)
        Attachment.objects.filter(pk=canonical.pk).delete()
        res_detail_missing = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": rev.pk})
        )
        self.assertEqual(res_detail_missing.status_code, 200)
        self.assertContains(res_detail_missing, "確定済みの見積書PDFが見つかりません")

        with self.assertLogs("quotations.views.quotation_views", level="ERROR"):
            res_pdf_missing = self.client.get(rev_pdf_url, follow=True)
        self.assertEqual(res_pdf_missing.status_code, 200)
        self.assertContains(res_pdf_missing, "確定済みの見積書PDFが見つかりません")

    def test_unfinalized_revised_and_cancelled_quotations_do_not_warn_missing_pdf(self):
        """一度も確定していない改訂済・取消見積ではPDF欠損警告を出さず、PDF表示もエラーにならないこと。"""
        from quotations.services import cancel_quotation

        self.client.force_login(self.sales_a)

        # 1) 下書き → 改訂（元は未確定のまま REVISED に）
        q_draft = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="未確定改訂元テスト",
        )
        add_quotation_item(
            q_draft,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="設定作業",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        revise_quotation(q_draft, self.sales_a)
        q_draft.refresh_from_db()
        self.assertEqual(q_draft.status, QuotationStatus.REVISED)
        self.assertIsNone(q_draft.finalized_at)

        res_rev_detail = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_draft.pk})
        )
        self.assertEqual(res_rev_detail.status_code, 200)
        self.assertNotContains(res_rev_detail, "確定済みの見積書PDFが見つかりません")

        res_rev_pdf = self.client.get(
            reverse("quotations:quotation_pdf", kwargs={"pk": q_draft.pk})
        )
        self.assertEqual(res_rev_pdf.status_code, 200)
        self.assertEqual(res_rev_pdf["Content-Type"], "application/pdf")
        self.assertTrue(res_rev_pdf.content.startswith(b"%PDF"))

        # 2) 下書き → 取消（未確定のまま CANCELLED）
        q_cancel = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="未確定取消テスト",
        )
        cancel_quotation(q_cancel, self.sales_a)
        q_cancel.refresh_from_db()
        self.assertEqual(q_cancel.status, QuotationStatus.CANCELLED)
        self.assertIsNone(q_cancel.finalized_at)

        res_cancel_detail = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_cancel.pk})
        )
        self.assertEqual(res_cancel_detail.status_code, 200)
        self.assertNotContains(res_cancel_detail, "確定済みの見積書PDFが見つかりません")

        res_cancel_pdf = self.client.get(
            reverse("quotations:quotation_pdf", kwargs={"pk": q_cancel.pk})
        )
        self.assertEqual(res_cancel_pdf.status_code, 200)
        self.assertEqual(res_cancel_pdf["Content-Type"], "application/pdf")
        self.assertTrue(res_cancel_pdf.content.startswith(b"%PDF"))

        # 3) 確定後に改訂済になった見積は正PDF欠損時に引き続き警告する
        q_fin = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            person=self.person_corp,
            title="確定済改訂元テスト",
        )
        add_quotation_item(
            q_fin,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="機器一式",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        q_fin = finalize_quotation(q_fin, self.sales_a)
        q_fin_rev = revise_quotation(q_fin, self.sales_a)
        finalize_quotation(q_fin_rev, self.sales_a)
        q_fin.refresh_from_db()
        self.assertEqual(q_fin.status, QuotationStatus.REVISED)
        self.assertIsNotNone(q_fin.finalized_at)

        canonical_fin = get_canonical_quotation_pdf_attachment(q_fin)
        Attachment.objects.filter(pk=canonical_fin.pk).delete()

        res_fin_detail = self.client.get(
            reverse("quotations:quotation_detail", kwargs={"pk": q_fin.pk})
        )
        self.assertEqual(res_fin_detail.status_code, 200)
        self.assertContains(res_fin_detail, "確定済みの見積書PDFが見つかりません")
        with self.assertLogs("quotations.views.quotation_views", level="ERROR"):
            res_fin_pdf = self.client.get(
                reverse("quotations:quotation_pdf", kwargs={"pk": q_fin.pk}),
                follow=True,
            )
        self.assertContains(res_fin_pdf, "確定済みの見積書PDFが見つかりません")

    def test_pagination_keeps_terms_totals_and_headings_together(self):
        """改ページ制御：空の条件行を省略し、条件表の分断・見出し行の孤立を防ぐこと。"""
        # 1. 明細が多く2ページ以上にわたり、かつ有効期限と備考のみ値があるケース
        q1 = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            title="改ページ条件表テスト",
            valid_until=date(2027, 1, 15),
            delivery_term="",
            payment_terms="",
            note="社外向け備考1行目\n社外向け備考2行目",
        )
        # 1ページ目の末尾付近に見出し行が来るよう調整しつつ2ページ以上にわたる明細を追加
        for idx in range(1, 19):
            add_quotation_item(
                q1,
                self.sales_a,
                item_type=DocumentItemType.DETAIL,
                name=f"通常明細_{idx:02d}",
                quantity=Decimal("1"),
                unit="式",
                unit_price=Decimal("10000"),
                tax_category=self.tax10,
            )
        heading_boundary = add_quotation_item(
            q1,
            self.sales_a,
            item_type=DocumentItemType.HEADING,
            name="【境界見出し】",
        )
        add_quotation_item(
            q1,
            self.sales_a,
            parent=heading_boundary,
            item_type=DocumentItemType.DETAIL,
            name="境界直後明細",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("5000"),
            tax_category=self.tax10,
        )
        for idx in range(1, 12):
            add_quotation_item(
                q1,
                self.sales_a,
                parent=heading_boundary,
                item_type=DocumentItemType.DETAIL,
                name=f"後半明細_{idx:02d}",
                quantity=Decimal("1"),
                unit="式",
                unit_price=Decimal("2000"),
                tax_category=self.tax10,
            )

        pdf_bytes = generate_quotation_pdf_bytes(q1)
        pages = extract_pdf_text_per_page(pdf_bytes)
        self.assertGreaterEqual(len(pages), 2)
        all_text = "\n".join(pages)

        # 空の条件項目が出力されないこと
        self.assertNotIn("納期", all_text)
        self.assertNotIn("支払条件", all_text)

        # 値のある条件項目がすべて同じ1つのページにまとまっていること
        terms_pages = [
            i
            for i, p in enumerate(pages)
            if "有効期限" in p and "2027年1月15日" in p and "備考" in p and "社外向け備考1行目" in p
        ]
        self.assertEqual(len(terms_pages), 1, f"条件表が1ページにまとまっていません: {pages}")

        # 見出し行がページの最後の行にならず、直後の明細と同じページにあること
        heading_pages = [i for i, p in enumerate(pages) if "【境界見出し】" in p]
        self.assertEqual(len(heading_pages), 1)
        self.assertIn("境界直後明細", pages[heading_pages[0]])

        # 2. 全条件項目が空の場合は条件表のラベルを一切出力しないこと
        q2 = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            title="全条件空テスト",
            valid_until=None,
            delivery_term="",
            payment_terms="",
            note="",
        )
        add_quotation_item(
            q2,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="単体明細",
            quantity=Decimal("1"),
            unit="式",
            unit_price=Decimal("1000"),
            tax_category=self.tax10,
        )
        q2_text = "\n".join(extract_pdf_text_per_page(generate_quotation_pdf_bytes(q2)))
        for lbl in ("有効期限", "納期", "支払条件", "備考"):
            self.assertNotIn(lbl, q2_text)

    def test_order_form_pdf_return_address_order_and_omits_empty_fields(self):
        from quotations.services.pdf import generate_order_form_pdf_bytes

        profile = CompanyProfile.load()
        profile.company_name = "株式会社テスト自社"
        profile.postal_code = "460-0001"
        profile.address = "名古屋市中区1-2-3"
        profile.phone = "052-111-2222"
        profile.fax = "052-333-4444"
        profile.email = "order@example.com"
        profile.save()

        q = create_quotation(
            self.sales_a,
            deal=self.deal_a,
            company=self.company,
            title="発注書返送先テスト",
        )
        add_quotation_item(
            q,
            self.sales_a,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit="台",
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )

        pdf_bytes = generate_order_form_pdf_bytes(q)
        text = "\n".join(extract_pdf_text_per_page(pdf_bytes))
        idx_company = text.index("宛先：株式会社テスト自社")
        idx_addr = text.index("住所：〒460-0001 名古屋市中区1-2-3")
        idx_tel = text.index("TEL：052-111-2222")
        idx_fax = text.index("FAX：052-333-4444")
        idx_email = text.index("メール：order@example.com")
        self.assertLess(idx_company, idx_addr)
        self.assertLess(idx_addr, idx_tel)
        self.assertLess(idx_tel, idx_fax)
        self.assertLess(idx_fax, idx_email)

        # 未登録項目（FAX・メール）は「-」ではなく行ごと出力しない
        profile.fax = ""
        profile.email = ""
        profile.save()
        text_omitted = "\n".join(extract_pdf_text_per_page(generate_order_form_pdf_bytes(q)))
        self.assertIn("TEL：052-111-2222", text_omitted)
        self.assertNotIn("FAX：", text_omitted)
        self.assertNotIn("メール：", text_omitted)
