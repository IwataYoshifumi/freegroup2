"""ACL 6-1: 画像の保護配信・元画像の担当者（owner）・退職引継ぎ・ファイル移行のテスト。"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
from datetime import date
from pathlib import Path

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from accounts.models import Role
from accounts.services import retire_user
from actionlogs.models import ActionLog
from activities.models import Activity, ActivityType
from cards.admin import BusinessCardAdmin, OriginalImageAdmin
from cards.models import BusinessCard, DebugMask, OriginalImage
from cards.permissions import (
    can_delete_original_image,
    can_edit_original_image,
    can_reassign_original_owner,
    can_view_original_image,
)
from companies.models import Company
from contacts.models import Contact
from permissions.test_helpers import (
    close_response,
    create_restricted_person_list,
    create_test_activity,
    create_test_campaign,
    create_test_deal,
    create_test_person,
    get_or_create_test_person_list,
)
from quotations.models import Invoice, Quotation

User = get_user_model()


def _grant(user, *perm_strings: str):
    for p in perm_strings:
        app_label, codename = p.split(".", 1)
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        user.user_permissions.add(perm)
    return user


def _make_user(username: str, *perm_strings: str, is_active: bool = True, **extra):
    viewer_role, _ = Role.objects.get_or_create(
        code="viewer",
        defaults={"name": "閲覧者"},
    )
    user = User.objects.create_user(
        username=username,
        password="p",
        role=viewer_role,
        is_active=is_active,
        **extra,
    )
    return _grant(user, *perm_strings)


def _make_jpeg_bytes(color: str = "white", size: tuple[int, int] = (200, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _make_png_bytes(color: str = "blue", size: tuple[int, int] = (40, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


class OriginalImageOwnerAndReassignTests(TestCase):
    """OriginalImage.owner の初期値・手動付け替え・ActionLog 記録。"""

    def setUp(self):
        self.tmp_protected = tempfile.mkdtemp(prefix="fg2_acl61_owner_")
        self.override = override_settings(PROTECTED_MEDIA_ROOT=self.tmp_protected)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(lambda: shutil.rmtree(self.tmp_protected, ignore_errors=True))

        self.uploader = _make_user(
            "u61_up",
            "cards.add_originalimage",
            "cards.view_originalimage",
            "cards.change_originalimage",
            "cards.delete_originalimage",
            last_name="太郎",
        )
        self.successor = _make_user(
            "u61_succ",
            "cards.view_originalimage",
            "cards.change_originalimage",
            "cards.delete_originalimage",
            "cards.add_businesscard",
            last_name="花子",
        )
        self.stranger = _make_user(
            "u61_str",
            "cards.view_originalimage",
            last_name="他人",
        )
        self.inactive = _make_user(
            "u61_inact",
            is_active=False,
            last_name="退職",
        )
        self.superuser = User.objects.create_superuser(
            username="u61_su", email="su@example.com", password="p"
        )
        self.person_list = get_or_create_test_person_list(created_by=self.superuser)

    def test_default_owner_set_on_model_and_upload_view(self):
        oi = OriginalImage.objects.create(
            user=self.uploader,
            status=OriginalImage.STATUS_PENDING,
        )
        self.assertEqual(oi.owner, self.uploader)

        client = Client()
        client.force_login(self.uploader)
        upload = SimpleUploadedFile(
            "upload_test.jpg",
            _make_jpeg_bytes(),
            content_type="image/jpeg",
        )
        resp = client.post(
            reverse("cards:card_upload"),
            data={
                "person_list": str(self.person_list.pk),
                "images": [upload],
            },
        )
        self.assertEqual(resp.status_code, 302)
        uploaded_oi = (
            OriginalImage.objects.exclude(pk=oi.pk).order_by("-created_at").first()
        )
        self.assertIsNotNone(uploaded_oi)
        self.assertEqual(uploaded_oi.user, self.uploader)
        self.assertEqual(uploaded_oi.owner, self.uploader)

    def test_reassign_owner_permissions_validation_and_actionlog(self):
        oi = OriginalImage.objects.create(
            user=self.uploader,
            status=OriginalImage.STATUS_CARDS_EXTRACTED,
        )
        oi.image_file.save("orig.jpg", ContentFile(_make_jpeg_bytes()), save=True)
        url = reverse("originals:original_reassign_owner", kwargs={"pk": oi.pk})

        # 他人は GET/POST とも 403
        c_str = Client()
        c_str.force_login(self.stranger)
        self.assertEqual(c_str.get(url).status_code, 403)
        self.assertEqual(
            c_str.post(url, {"new_owner": str(self.stranger.pk)}).status_code,
            403,
        )

        # 現 owner（uploader）は GET 可・無効ユーザーや同一ユーザーは拒否
        c_up = Client()
        c_up.force_login(self.uploader)
        self.assertEqual(c_up.get(url).status_code, 200)
        resp_same = c_up.post(url, {"new_owner": str(self.uploader.pk)})
        self.assertEqual(resp_same.status_code, 200)
        oi.refresh_from_db()
        self.assertEqual(oi.owner, self.uploader)

        resp_inactive = c_up.post(url, {"new_owner": str(self.inactive.pk)})
        self.assertEqual(resp_inactive.status_code, 200)
        oi.refresh_from_db()
        self.assertEqual(oi.owner, self.uploader)

        # 有効な successor に変更成功 → ActionLog 記録・user は不変
        resp_ok = c_up.post(url, {"new_owner": str(self.successor.pk)})
        self.assertEqual(resp_ok.status_code, 302)
        oi.refresh_from_db()
        self.assertEqual(oi.user, self.uploader)
        self.assertEqual(oi.owner, self.successor)

        log = (
            ActionLog.objects.filter(
                action="owner_changed",
                object_id=str(oi.pk),
            )
            .order_by("-created_at")
            .first()
        )
        self.assertIsNotNone(log)
        self.assertEqual(log.data.get("target_type"), "original_image")
        self.assertEqual(log.data.get("old_owner_id"), str(self.uploader.pk))
        self.assertEqual(log.data.get("new_owner_id"), str(self.successor.pk))

        # 付け替え後、旧 owner（元アップロード者）は view/edit 可だが reassign/delete は不可
        self.assertTrue(can_view_original_image(self.uploader, oi))
        self.assertTrue(can_edit_original_image(self.uploader, oi))
        self.assertFalse(can_reassign_original_owner(self.uploader, oi))
        self.assertFalse(can_delete_original_image(self.uploader, oi))
        self.assertEqual(c_up.get(url).status_code, 403)

        # 新 owner（successor）は view/edit/reassign 可
        self.assertTrue(can_view_original_image(self.successor, oi))
        self.assertTrue(can_edit_original_image(self.successor, oi))
        self.assertTrue(can_reassign_original_owner(self.successor, oi))
        c_succ = Client()
        c_succ.force_login(self.successor)
        self.assertEqual(c_succ.get(url).status_code, 200)

        # スーパーユーザーは他人の owner でも変更可能
        c_su = Client()
        c_su.force_login(self.superuser)
        resp_su = c_su.post(url, {"new_owner": str(self.uploader.pk)})
        self.assertEqual(resp_su.status_code, 302)
        oi.refresh_from_db()
        self.assertEqual(oi.owner, self.uploader)


class RetireUserAllOwnerHandoverTests(TestCase):
    """retire_user が全モデルの owner（Deal/Activity/Quotation/Invoice/Campaign/OriginalImage）を引き継ぐ。"""

    def setUp(self):
        self.retiring = _make_user("retire_u")
        self.successor = _make_user("succ_u")
        self.operator = User.objects.create_superuser(
            username="op_su", email="op@example.com", password="p"
        )
        self.company = Company.objects.create(organization="引継会社")

    def test_retire_user_hands_over_all_owners_and_preserves_history(self):
        person = create_test_person(
            managed_by=self.retiring,
        )
        contact = Contact.objects.create(
            person=person,
            company=self.company,
            full_name="鈴木 一郎",
            email="suzuki@example.com",
            managed_by=self.retiring,
            created_by=self.retiring,
        )
        deal = create_test_deal(
            name="引継案件",
            owner=self.retiring,
            created_by=self.retiring,
        )
        activity = create_test_activity(
            title="引継活動",
            deal=deal,
            activity_type=ActivityType.EMAIL,
            occurred_at=timezone.now(),
            owner=self.retiring,
            created_by=self.retiring,
            user=self.retiring,
        )
        quotation = Quotation.objects.create(
            number="Q-RET-001",
            branch_no=1,
            deal=deal,
            company=self.company,
            title="引継見積",
            issued_on=date(2026, 12, 1),
            owner=self.retiring,
            created_by=self.retiring,
        )
        invoice = Invoice.objects.create(
            number="INV-RET-001",
            deal=deal,
            company=self.company,
            title="引継請求",
            issued_on=date(2026, 12, 1),
            transaction_on=date(2026, 12, 1),
            owner=self.retiring,
            created_by=self.retiring,
        )
        campaign = create_test_campaign(
            name="引継キャンペーン",
            owner=self.retiring,
            created_by=self.retiring,
        )
        original = OriginalImage.objects.create(
            user=self.retiring,
            owner=self.retiring,
            status=OriginalImage.STATUS_PENDING,
        )

        retire_user(self.retiring, self.successor, operator=self.operator)
        self.retiring.refresh_from_db()
        self.assertFalse(self.retiring.is_active)

        for obj in (deal, activity, quotation, invoice, campaign, original):
            obj.refresh_from_db()
            self.assertEqual(obj.owner, self.successor)

        person.refresh_from_db()
        contact.refresh_from_db()
        self.assertEqual(person.managed_by, self.successor)
        self.assertEqual(contact.managed_by, self.successor)

        # created_by / user（事実の記録）は保持される
        self.assertEqual(original.user, self.retiring)
        self.assertEqual(deal.created_by, self.retiring)
        self.assertEqual(quotation.created_by, self.retiring)
        self.assertEqual(campaign.created_by, self.retiring)

        # 新 owner に元画像の権限が移っている
        _grant(self.successor, "cards.view_originalimage", "cards.change_originalimage")
        self.assertTrue(can_view_original_image(self.successor, original))
        self.assertTrue(can_edit_original_image(self.successor, original))
        self.assertTrue(can_reassign_original_owner(self.successor, original))

        # ActionLog に引き継ぎ件数が記録される
        log = (
            ActionLog.objects.filter(
                object_id=str(self.retiring.pk),
                action="retire_user",
            )
            .order_by("-created_at")
            .first()
        )
        self.assertIsNotNone(log)
        handover = log.data.get("handover_counts") or {}
        self.assertEqual(handover.get("persons_managed"), 1)
        self.assertEqual(handover.get("contacts_managed"), 1)
        self.assertEqual(handover.get("deals_owned"), 1)
        self.assertEqual(handover.get("activities_owned"), 1)
        self.assertEqual(handover.get("quotations_owned"), 1)
        self.assertEqual(handover.get("invoices_owned"), 1)
        self.assertEqual(handover.get("campaigns_owned"), 1)
        self.assertEqual(handover.get("original_images_owned"), 1)


class ProtectedMediaDeliveryAndMaskingTests(TestCase):
    """保護配信エンドポイント、Contact連動切り抜き画像判定、OCR JSON/詳細/Admin マスク、/media/ 無効化。"""

    def setUp(self):
        self.tmp_protected = tempfile.mkdtemp(prefix="fg2_acl61_prot_")
        self.override = override_settings(PROTECTED_MEDIA_ROOT=self.tmp_protected)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(lambda: shutil.rmtree(self.tmp_protected, ignore_errors=True))

        self.uploader = _make_user(
            "p61_up",
            "cards.view_originalimage",
            "cards.view_businesscard",
            "cards.add_businesscard",
            "contacts.view_contact",
        )
        self.reassigned_owner = _make_user(
            "p61_own",
            "cards.view_originalimage",
            "cards.view_businesscard",
            "cards.add_businesscard",
        )
        # PersonList 閲覧者だが cards.view_businesscard / view_originalimage は持たないユーザー
        self.contact_viewer_only = _make_user(
            "p61_cview",
            "contacts.view_contact",
        )
        # PersonList 閲覧者＋card詳細閲覧者（ただし元画像・OCR JSON の当事者ではない）
        self.card_viewer = _make_user(
            "p61_bview",
            "cards.view_businesscard",
            "cards.view_originalimage",
            "contacts.view_contact",
        )
        # 権限なし・他社ユーザー
        self.stranger = _make_user(
            "p61_str",
            "cards.view_originalimage",
            "cards.view_businesscard",
            "contacts.view_contact",
        )
        self.no_perm_user = _make_user("p61_noperm")
        self.superuser = User.objects.create_superuser(
            username="p61_su", email="su61@example.com", password="p"
        )

        # 限定 PersonList（uploader, contact_viewer_only, card_viewer は閲覧可、stranger は不可）
        self.person_list = create_restricted_person_list(
            self.uploader,
            name="限定Pリスト61",
            extra_viewers=(self.contact_viewer_only, self.card_viewer),
        )
        self.company = Company.objects.create(organization="保護株式会社")
        self.person = create_test_person(
            person_list=self.person_list,
        )
        # 元画像 + DebugMask + 紐付きカード + 兄弟未紐付けカード + OCR JSON
        self.original = OriginalImage.objects.create(
            user=self.uploader,
            owner=self.reassigned_owner,
            uploaded_person_list=self.person_list,
            status=OriginalImage.STATUS_CARDS_EXTRACTED,
        )
        self.original.image_file.save(
            "orig_main.jpg", ContentFile(_make_jpeg_bytes("red")), save=True
        )
        self.mask = DebugMask.objects.create(
            original_image=self.original,
            attempt_no=1,
            mask_type=DebugMask.MaskType.DIFF,
        )
        self.mask.mask_image.save(
            "mask_1.png", ContentFile(_make_png_bytes()), save=True
        )

        self.linked_card = BusinessCard.objects.create(
            original_image=self.original,
            card_index=0,
            raw_json_1={"secret": "RAW_JSON_SECRET_1", "email": "yamada@example.com"},
            raw_json_2={"secret": "RAW_JSON_SECRET_2"},
            osd_json={"rotate": 90, "script": "Latin"},
        )
        self.linked_card.card_image.save(
            "card0.jpg", ContentFile(_make_jpeg_bytes("green")), save=True
        )
        self.contact = Contact.objects.create(
            person=self.person,
            company=self.company,
            business_card=self.linked_card,
            full_name="山田 保護",
            email="yamada@example.com",
            created_by=self.uploader,
        )

        self.unlinked_card = BusinessCard.objects.create(
            original_image=self.original,
            card_index=1,
            raw_json_1={"secret": "UNLINKED_SECRET"},
        )
        self.unlinked_card.card_image.save(
            "card1.jpg", ContentFile(_make_jpeg_bytes("blue")), save=True
        )

        ocr_dir = Path(self.tmp_protected) / "ocr_json"
        ocr_dir.mkdir(parents=True, exist_ok=True)
        (ocr_dir / f"{self.original.id}-0.json").write_text(
            json.dumps({"ocr_file": "FILE_SECRET"}),
            encoding="utf-8",
        )

        # stranger が created_by の別コンタクト（作成者特例の切り抜き画像テスト用）
        self.hidden_person_list = create_restricted_person_list(
            self.uploader,
            name="完全非公開リスト61",
        )
        self.hidden_person = create_test_person(
            person_list=self.hidden_person_list,
        )
        self.creator_card = BusinessCard.objects.create(
            original_image=self.original,
            card_index=2,
        )
        self.creator_card.card_image.save(
            "card2.jpg", ContentFile(_make_jpeg_bytes("yellow")), save=True
        )
        self.creator_contact = Contact.objects.create(
            person=self.hidden_person,
            company=self.company,
            business_card=self.creator_card,
            full_name="秘密 作成者",
            email="creator@example.com",
            created_by=self.stranger,
        )

    def test_protected_urls_auth_and_x_accel_redirect(self):
        orig_url = reverse("originals:original_image_file", kwargs={"pk": self.original.pk})
        mask_url = reverse(
            "originals:debug_mask_image",
            kwargs={"pk": self.original.pk, "mask_id": self.mask.pk},
        )
        linked_img_url = reverse("cards:card_image", kwargs={"pk": self.linked_card.pk})
        unlinked_img_url = reverse("cards:card_image", kwargs={"pk": self.unlinked_card.pk})
        ocr_url = reverse("cards:card_ocr_json", kwargs={"pk": self.linked_card.pk})

        # 未ログインは全て 302
        anon = Client()
        for url in (orig_url, mask_url, linked_img_url, unlinked_img_url, ocr_url):
            self.assertEqual(anon.get(url).status_code, 302, url)

        # 他人（権限文字列はあるが対象外）は全て 403
        c_str = Client()
        c_str.force_login(self.stranger)
        for url in (orig_url, mask_url, linked_img_url, unlinked_img_url, ocr_url):
            self.assertEqual(c_str.get(url).status_code, 403, url)

        # Contact 作成者特例: stranger でも自分が created_by の Contact 切り抜き画像は 200
        creator_img_url = reverse("cards:card_image", kwargs={"pk": self.creator_card.pk})
        resp_creator = c_str.get(creator_img_url)
        self.assertEqual(resp_creator.status_code, 200)
        close_response(resp_creator)

        # 機能権限なし（contacts.view_contact も view_originalimage もなし）→ 403
        c_noperm = Client()
        c_noperm.force_login(self.no_perm_user)
        for url in (orig_url, mask_url, linked_img_url, unlinked_img_url, ocr_url):
            self.assertEqual(c_noperm.get(url).status_code, 403, url)

        # Contact 閲覧者（cards.view_businesscard なし）:
        # Contact 連動切り抜き画像は 200、未紐付け/元画像/マスク/OCR JSON は 403
        c_cview = Client()
        c_cview.force_login(self.contact_viewer_only)
        resp_cv = c_cview.get(linked_img_url)
        self.assertEqual(resp_cv.status_code, 200)
        close_response(resp_cv)
        for url in (orig_url, mask_url, unlinked_img_url, ocr_url):
            self.assertEqual(c_cview.get(url).status_code, 403, url)

        # 現 owner（付け替え後・uploader ではない）:
        # 元画像・マスク・未紐付け切り抜き画像・OCR JSON は 200。
        # Contact 紐付き切り抜き画像は Contact 閲覧権がないため 403（仕様どおり Contact 基準）
        c_own = Client()
        c_own.force_login(self.reassigned_owner)
        for url in (orig_url, mask_url, unlinked_img_url, ocr_url):
            resp = c_own.get(url)
            self.assertEqual(resp.status_code, 200, url)
            close_response(resp)
        self.assertEqual(c_own.get(linked_img_url).status_code, 403)

        # uploader（user）も全て 200（USE_X_ACCEL_REDIRECT=False → FileResponse で実体配信）
        c_up = Client()
        c_up.force_login(self.uploader)
        with override_settings(USE_X_ACCEL_REDIRECT=False):
            resp = c_up.get(linked_img_url)
            self.assertEqual(resp.status_code, 200)
            body = b"".join(resp.streaming_content)
            close_response(resp)
            self.assertGreater(len(body), 0)

        # USE_X_ACCEL_REDIRECT=True → X-Accel-Redirect ヘッダのみ返し Django は本文を読まない
        with override_settings(USE_X_ACCEL_REDIRECT=True):
            resp_orig = c_up.get(orig_url)
            self.assertEqual(resp_orig.status_code, 200)
            self.assertEqual(
                resp_orig["X-Accel-Redirect"],
                f"/_protected_media/{self.original.image_file.name}",
            )
            self.assertEqual(resp_orig.content, b"")

            resp_ocr = c_up.get(ocr_url)
            self.assertEqual(resp_ocr.status_code, 200)
            self.assertEqual(
                resp_ocr["X-Accel-Redirect"],
                f"/_protected_media/ocr_json/{self.original.id}-0.json",
            )
            self.assertEqual(resp_ocr.content, b"")

    def test_legacy_media_url_returns_404_even_when_debug_true(self):
        c_su = Client()
        c_su.force_login(self.superuser)
        with override_settings(DEBUG=True):
            resp = c_su.get(f"/media/{self.original.image_file.name}")
            self.assertEqual(resp.status_code, 404)

    def test_original_detail_displays_visible_business_cards_even_when_cards_extracted(self):
        """cards_extracted でも紐づく名刺が見え、「処理中です。」にならず状態も日本語表示になる（A3/B9）。"""
        detail_url = reverse("originals:original_detail", kwargs={"pk": self.original.pk})

        # uploader がアクセスできないパーソンリストに紐付く名刺はテーブルに出ない
        stranger_only_pl = create_restricted_person_list(
            self.stranger,
            name="他者専用リスト61",
        )
        stranger_person = create_test_person(person_list=stranger_only_pl)
        inaccessible_card = BusinessCard.objects.create(
            original_image=self.original,
            card_index=3,
        )
        Contact.objects.create(
            person=stranger_person,
            company=self.company,
            business_card=inaccessible_card,
            full_name="他者 秘密",
            email="secret61@example.com",
            created_by=self.stranger,
        )

        # uploader は自分が見られる名刺（linked_card・unlinked_card）が表示され、
        # アクセス不能な別リスト Contact の名刺（inaccessible_card）は表示されない
        c_up = Client()
        c_up.force_login(self.uploader)
        resp_up = c_up.get(detail_url)
        self.assertEqual(resp_up.status_code, 200)
        html_up = resp_up.content.decode("utf-8")
        self.assertIn("OpenCV完了・OCR待ち", html_up)
        self.assertNotIn("cards_extracted", html_up)
        self.assertNotIn("処理中です。", html_up)
        self.assertIn(str(self.linked_card.pk), html_up)
        self.assertIn(str(self.unlinked_card.pk), html_up)
        self.assertNotIn(str(inaccessible_card.pk), html_up)

        # reassigned_owner（linked_card の PersonList 閲覧権なし）は unlinked_card のみ表示される
        c_own = Client()
        c_own.force_login(self.reassigned_owner)
        resp_own = c_own.get(detail_url)
        self.assertEqual(resp_own.status_code, 200)
        html_own = resp_own.content.decode("utf-8")
        self.assertNotIn("処理中です。", html_own)
        self.assertIn(str(self.unlinked_card.pk), html_own)
        self.assertNotIn(str(self.linked_card.pk), html_own)

    def test_card_detail_and_admin_mask_original_and_ocr_json(self):
        card_url = reverse("cards:card_detail", kwargs={"pk": self.linked_card.pk})

        # 非当事者カード閲覧者は DEBUG=True でもカード詳細で切り抜き画像URLは出るが、
        # 元画像・兄弟カード・raw_json_1/2・osd_json は一切漏れない
        with override_settings(DEBUG=True):
            c_bv = Client()
            c_bv.force_login(self.card_viewer)
            resp = c_bv.get(card_url)
            self.assertEqual(resp.status_code, 200)
            html = resp.content.decode("utf-8")
            self.assertIn(self.linked_card.get_card_image_url(), html)
            self.assertNotIn("RAW_JSON_SECRET_1", html)
            self.assertNotIn("RAW_JSON_SECRET_2", html)
            self.assertNotIn(str(self.original.pk), html)
            self.assertNotIn(str(self.unlinked_card.pk), html)
            self.assertFalse(resp.context["can_view_original"])
            self.assertIsNone(resp.context["raw_json_1"])
            self.assertIsNone(resp.context["raw_json_2"])
            self.assertIsNone(resp.context["osd"])
            self.assertEqual(resp.context["sibling_cards"], [])

            # uploader には紐付きカードでも元画像・OCR JSON が表示され、
            # 現 owner（付け替え後）には未紐付けカードでも元画像・OCR JSON が表示される
            c_up = Client()
            c_up.force_login(self.uploader)
            resp_up = c_up.get(card_url)
            self.assertEqual(resp_up.status_code, 200)
            html_up = resp_up.content.decode("utf-8")
            self.assertTrue(resp_up.context["can_view_original"])
            self.assertIn("RAW_JSON_SECRET_1", html_up)
            self.assertIn("RAW_JSON_SECRET_2", html_up)
            self.assertIn(str(self.original.pk), html_up)

            c_own = Client()
            c_own.force_login(self.reassigned_owner)
            resp_own = c_own.get(reverse("cards:card_detail", kwargs={"pk": self.unlinked_card.pk}))
            self.assertEqual(resp_own.status_code, 200)
            html_own = resp_own.content.decode("utf-8")
            self.assertTrue(resp_own.context["can_view_original"])
            self.assertIn("UNLINKED_SECRET", html_own)
            self.assertIn(str(self.original.pk), html_own)

        # BusinessCardAdmin でも非当事者にはマスクフィールドへ差し替え
        rf = RequestFactory()
        req_bv = rf.get("/")
        req_bv.user = self.card_viewer
        bc_admin = BusinessCardAdmin(BusinessCard, AdminSite())
        fields_bv = bc_admin.get_fields(req_bv, self.linked_card)
        self.assertIn("masked_original_image", fields_bv)
        self.assertIn("masked_raw_json_1", fields_bv)
        self.assertIn("masked_raw_json_2", fields_bv)
        self.assertIn("masked_osd_json", fields_bv)
        self.assertNotIn("raw_json_1", fields_bv)
        self.assertNotIn("osd_json", fields_bv)

        # OriginalImageAdmin: 非 owner 編集時は owner と user が readonly、owner 本人は user のみ readonly
        oi_admin = OriginalImageAdmin(OriginalImage, AdminSite())
        req_up = rf.get("/")
        req_up.user = self.uploader
        ro_up = oi_admin.get_readonly_fields(req_up, self.original)
        self.assertIn("user", ro_up)
        self.assertIn("owner", ro_up)

        req_own = rf.get("/")
        req_own.user = self.reassigned_owner
        ro_own = oi_admin.get_readonly_fields(req_own, self.original)
        self.assertIn("user", ro_own)
        self.assertNotIn("owner", ro_own)

    def test_manual_crop_preview_and_recalc_debug_allow_owner_and_block_stranger(self):
        crop_url = reverse("originals:manual_crop", kwargs={"pk": self.original.pk})
        preview_url = reverse("originals:manual_crop_preview", kwargs={"pk": self.original.pk})
        recalc_url = reverse("originals:recalc_debug", kwargs={"pk": self.original.pk})

        # 権限付き owner（付け替え後・uploader ではない）はゲートを通過（入力不足で 400）
        c_own = Client()
        c_own.force_login(self.reassigned_owner)
        self.assertEqual(
            c_own.post(crop_url, data=json.dumps({"points": None}), content_type="application/json").status_code,
            400,
        )
        self.assertEqual(
            c_own.post(preview_url, data=json.dumps({"points": None}), content_type="application/json").status_code,
            400,
        )
        with override_settings(DEBUG=True):
            self.assertIn(c_own.post(recalc_url).status_code, (200, 302))

        # 他人（cards.add_businesscard / view_originalimage を持っていても当事者でない）は 404
        non_owner_cropper = _make_user(
            "p61_nocrop",
            "cards.add_businesscard",
            "cards.view_originalimage",
        )
        c_bv = Client()
        c_bv.force_login(non_owner_cropper)
        self.assertEqual(
            c_bv.post(crop_url, data=json.dumps({"points": []}), content_type="application/json").status_code,
            404,
        )
        self.assertEqual(
            c_bv.post(preview_url, data=json.dumps({"points": []}), content_type="application/json").status_code,
            404,
        )
        with override_settings(DEBUG=True):
            self.assertEqual(c_bv.post(recalc_url).status_code, 404)


class MigrateCardsToProtectedMediaTests(TestCase):
    """migrate_cards_to_protected_media 管理コマンド（--dry-run・移動・SHA-256・べき等性・競合スキップ）。"""

    def setUp(self):
        self.tmp_media = tempfile.mkdtemp(prefix="fg2_acl61_mig_src_")
        self.tmp_prot = tempfile.mkdtemp(prefix="fg2_acl61_mig_dst_")
        self.override = override_settings(
            MEDIA_ROOT=self.tmp_media,
            PROTECTED_MEDIA_ROOT=self.tmp_prot,
        )
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.addCleanup(lambda: shutil.rmtree(self.tmp_media, ignore_errors=True))
        self.addCleanup(lambda: shutil.rmtree(self.tmp_prot, ignore_errors=True))

    def _write_file(self, base: str, rel: str, content: bytes) -> Path:
        p = Path(base) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        return p

    def test_dry_run_and_idempotent_migration_with_conflict_skip(self):
        orig_bytes = _make_jpeg_bytes("purple")
        card_bytes = _make_jpeg_bytes("orange")
        ocr_bytes = b'{"ok": true}'
        mask_bytes = _make_png_bytes("gray")
        debug_bytes = _make_jpeg_bytes("cyan")
        corr_bytes = _make_jpeg_bytes("pink")
        tmp_csv = b"col1,col2\na,b\n"

        src_orig = self._write_file(self.tmp_media, "originals/2026/12/a.jpg", orig_bytes)
        src_card = self._write_file(self.tmp_media, "cards/2026/12/b.jpg", card_bytes)
        src_ocr = self._write_file(self.tmp_media, "ocr_json/1-0.json", ocr_bytes)
        src_mask = self._write_file(self.tmp_media, "debug_masks/1/m.png", mask_bytes)
        src_dbg = self._write_file(self.tmp_media, "debug/1/d.jpg", debug_bytes)
        src_corr = self._write_file(self.tmp_media, "corrected/c.jpg", corr_bytes)
        src_tmp = self._write_file(self.tmp_media, "tmp/import.csv", tmp_csv)

        # 既存メディアと同内容・別内容の競合先を用意
        self._write_file(self.tmp_media, "cards/same.jpg", b"SAME")
        self._write_file(self.tmp_prot, "cards/same.jpg", b"SAME")
        self._write_file(self.tmp_media, "cards/conflict.jpg", b"SRC_DIFF")
        dst_conflict = self._write_file(self.tmp_prot, "cards/conflict.jpg", b"DST_KEEP")

        # 1. --dry-run は件数表示のみでファイル移動しない
        out_dry = io.StringIO()
        call_command("migrate_cards_to_protected_media", dry_run=True, stdout=out_dry)
        dry_text = out_dry.getvalue()
        self.assertIn("新規移行: 6 件", dry_text)
        self.assertIn("移行済み重複整理: 1 件", dry_text)
        self.assertIn("競合スキップ: 1 件", dry_text)
        self.assertTrue(src_orig.exists())
        self.assertFalse((Path(self.tmp_prot) / "originals/2026/12/a.jpg").exists())

        # 2. 本実行：SHA-256 検証付きで移動し、同一重複を削除、競合は上書きせず残し、tmp は触らない
        out_run = io.StringIO()
        call_command("migrate_cards_to_protected_media", stdout=out_run)
        run_text = out_run.getvalue()
        self.assertIn("新規移行: 6 件", run_text)
        self.assertIn("移行済み重複整理: 1 件", run_text)
        self.assertIn("競合スキップ: 1 件", run_text)

        self.assertFalse(src_orig.exists())
        self.assertFalse(src_card.exists())
        self.assertFalse(src_ocr.exists())
        self.assertFalse(src_mask.exists())
        self.assertFalse(src_dbg.exists())
        self.assertFalse(src_corr.exists())
        self.assertFalse((Path(self.tmp_media) / "cards/same.jpg").exists())

        # 移行先の整合確認
        dst_orig = Path(self.tmp_prot) / "originals/2026/12/a.jpg"
        self.assertTrue(dst_orig.is_file())
        self.assertEqual(
            hashlib.sha256(dst_orig.read_bytes()).hexdigest(),
            hashlib.sha256(orig_bytes).hexdigest(),
        )
        # 競合ファイルは宛先を保護
        self.assertEqual(dst_conflict.read_bytes(), b"DST_KEEP")
        self.assertTrue((Path(self.tmp_media) / "cards/conflict.jpg").exists())
        # CSV tmp/ は対象外で維持
        self.assertTrue(src_tmp.is_file())

        # 3. 2回目実行（べき等性確認：新規移行 0、競合のみ 1）
        out_rerun = io.StringIO()
        call_command("migrate_cards_to_protected_media", stdout=out_rerun)
        rerun_text = out_rerun.getvalue()
        self.assertIn("新規移行: 0 件", rerun_text)
        self.assertIn("移行済み重複整理: 0 件", rerun_text)
        self.assertIn("競合スキップ: 1 件", rerun_text)
