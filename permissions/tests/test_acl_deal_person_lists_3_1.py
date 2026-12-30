"""ACL 3-1（Deal.deal_list / Person.person_list / OriginalImage.uploaded_person_list）のテスト。"""

from __future__ import annotations

import io

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models.deletion import ProtectedError
from django.test import Client, RequestFactory, TestCase, TransactionTestCase
from django.urls import reverse
from PIL import Image

from accounts.models import Role
from cards.models import BusinessCard, OriginalImage
from cards.tasks.ocr_pipeline import _judge_and_persist_ocr_result
from companies.models import Company
from contacts.models import Contact
from contacts.test_phone_validation import _E, _build_card
from deals.admin import DealAdmin
from deals.models import Deal, DealList, DealType, Stage
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.list_services import create_entity_list, delete_entity_list
from permissions.models import AclPermissionLevel
from permissions.services import AccessListService
from persons.admin import PersonAdmin
from persons.models import Person, PersonList

User = get_user_model()


def _role(code: str = "sales") -> Role:
    return Role.objects.get(code=code)


def _perm(app_label: str, codename: str) -> Permission:
    return Permission.objects.get(
        content_type__app_label=app_label, codename=codename
    )


def _jpeg_upload(name: str = "card.jpg") -> SimpleUploadedFile:
    buf = io.BytesIO()
    Image.new("RGB", (100, 100), (120, 160, 200)).save(buf, format="JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")


def _empty_sns():
    return {
        "sns-TOTAL_FORMS": "0",
        "sns-INITIAL_FORMS": "0",
        "sns-MIN_NUM_FORMS": "0",
        "sns-MAX_NUM_FORMS": "1000",
    }


class AclThreeOneMigrationTests(TransactionTestCase):
    """3段階マイグレーション（NULL可 → 初期設定&一括登録 → 必須化）の検証。"""

    def test_empty_db_migrates_without_creating_default_lists(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([("deals", "0008_deallist"), ("persons", "0004_personlist")])
            # Deal / Person が空のまま最終状態まで移行してもデフォルトリストを作らず完了する
            MigrationExecutor(connection).migrate(all_leaves)
            self.assertEqual(DealList.objects.filter(is_default=True).count(), 0)
            self.assertEqual(PersonList.objects.filter(is_default=True).count(), 0)
        finally:
            MigrationExecutor(connection).migrate(all_leaves)

    def test_non_empty_db_requires_superuser_when_no_default_list_exists(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([("deals", "0009_deal_deal_list_nullable")])
            st = MigrationExecutor(connection).loader.project_state(
                [("deals", "0009_deal_deal_list_nullable")]
            )
            OldDeal = st.apps.get_model("deals", "Deal")
            OldDeal.objects.create(name="移行待ち案件")

            # スーパーユーザーなしで 0010 へ進めると createsuperuser 案内付きで停止
            with self.assertRaises(ValidationError) as ctx:
                MigrationExecutor(connection).migrate([("deals", "0010_populate_deal_default_list")])
            self.assertIn("createsuperuser", " ".join(ctx.exception.messages))
        finally:
            # クリーンアップして元の leaf 状態へ戻す（不要行を除去）
            cur_apps = MigrationExecutor(connection).loader.project_state(
                [("deals", "0009_deal_deal_list_nullable")]
            ).apps
            cur_apps.get_model("deals", "Deal").objects.all().delete()
            MigrationExecutor(connection).migrate(all_leaves)

    def test_existing_deals_and_persons_backfilled_to_default_lists(self):
        executor = MigrationExecutor(connection)
        all_leaves = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate(
                [
                    ("deals", "0009_deal_deal_list_nullable"),
                    ("persons", "0005_person_person_list_nullable"),
                ]
            )
            # スーパーユーザー作成
            su = User.objects.create_superuser(username="mig31_su", email="mig31@example.com", password="x")
            st = MigrationExecutor(connection).loader.project_state(
                [
                    ("deals", "0009_deal_deal_list_nullable"),
                    ("persons", "0005_person_person_list_nullable"),
                ]
            )
            OldDeal = st.apps.get_model("deals", "Deal")
            OldPerson = st.apps.get_model("persons", "Person")
            d = OldDeal.objects.create(name="既存移行案件")
            p = OldPerson.objects.create(status="active")

            # 最終マイグレーション（0010->0011, 0006->0007）で初期設定を自動作成して登録
            MigrationExecutor(connection).migrate(all_leaves)

            default_dl = DealList.objects.get(is_default=True)
            default_pl = PersonList.objects.get(is_default=True)
            self.assertEqual(Deal.objects.get(pk=d.pk).deal_list_id, default_dl.pk)
            self.assertEqual(Person.objects.get(pk=p.pk).person_list_id, default_pl.pk)
            self.assertEqual(DealList.objects.filter(created_by=su, is_default=True).count(), 1)
        finally:
            Deal.objects.all().delete()
            Person.objects.all().delete()
            MigrationExecutor(connection).migrate(all_leaves)


class AclThreeOneChoiceFilteringAndFlowTests(TestCase):
    """選択肢絞り込み・0件時不可・自動デフォルト無し・OCR・CSV・/admin/・使用中リスト削除拒否。"""

    def setUp(self):
        self.factory = RequestFactory()
        self.su = User.objects.create_superuser(username="acl31_su", email="su@example.com", password="x")
        self.editor = User.objects.create_user(
            username="acl31_editor",
            password="x",
            role=_role("sales"),
            is_staff=True,
        )
        self.editor.user_permissions.add(
            _perm("deals", "add_deal"),
            _perm("deals", "view_deal"),
            _perm("deals", "change_deal"),
            _perm("contacts", "add_contact"),
            _perm("contacts", "view_contact"),
            _perm("contacts", "import_contact"),
            _perm("cards", "add_originalimage"),
            _perm("cards", "view_originalimage"),
        )
        self.zero_user = User.objects.create_user(
            username="acl31_zero", password="x", role=_role("sales")
        )
        self.zero_user.user_permissions.add(
            _perm("deals", "add_deal"),
            _perm("contacts", "add_contact"),
            _perm("contacts", "import_contact"),
            _perm("cards", "add_originalimage"),
        )
        self.acl_admin_user = User.objects.create_user(
            username="acl31_admin_u",
            password="x",
            role=_role("sales"),
            is_staff=True,
        )
        self.acl_admin_user.groups.add(Group.objects.get(name="list_admin"))
        self.acl_admin_user.user_permissions.add(
            _perm("deals", "view_deal"),
            _perm("deals", "change_deal"),
            _perm("persons", "view_person"),
            _perm("persons", "change_person"),
        )

        # ACL1: editor=EDITOR, acl_admin_user=ADMIN
        acl_edit_res = AccessListService.create_access_list(
            name="編集可ACL",
            created_by=self.su,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.su},
                {"order": 2, "permission_level": AclPermissionLevel.ADMIN, "target": self.acl_admin_user},
                {"order": 3, "permission_level": AclPermissionLevel.EDITOR, "target": self.editor},
            ],
            enforce_permissions=False,
        )
        self.acl_edit = acl_edit_res.access_list

        # ACL2: editor=VIEWER（編集者未満なので選択肢に出ない）, acl_admin_user=EDITOR
        acl_view_res = AccessListService.create_access_list(
            name="閲覧のみACL",
            created_by=self.su,
            entries=[
                {"order": 1, "permission_level": AclPermissionLevel.ADMIN, "target": self.su},
                {"order": 2, "permission_level": AclPermissionLevel.EDITOR, "target": self.acl_admin_user},
                {"order": 3, "permission_level": AclPermissionLevel.VIEWER, "target": self.editor},
            ],
            enforce_permissions=False,
        )
        self.acl_view = acl_view_res.access_list

        dl_spec = LIST_SPEC_BY_KEY["deal_list"]
        pl_spec = LIST_SPEC_BY_KEY["person_list"]

        self.dl_editable = create_entity_list(
            dl_spec,
            name="選択可案件リスト",
            access_list=self.acl_edit,
            edit_scope="all_editors",
            operator=self.su,
            enforce_permissions=False,
        )
        self.dl_disabled = create_entity_list(
            dl_spec,
            name="無効案件リスト",
            access_list=self.acl_edit,
            edit_scope="all_editors",
            operator=self.su,
            enforce_permissions=False,
        )
        self.dl_disabled.is_disabled = True
        self.dl_disabled.save(update_fields=["is_disabled"])
        self.dl_viewer_only = create_entity_list(
            dl_spec,
            name="閲覧専用案件リスト",
            access_list=self.acl_view,
            edit_scope="all_editors",
            operator=self.su,
            enforce_permissions=False,
        )

        self.pl_editable = create_entity_list(
            pl_spec,
            name="選択可パーソンリスト",
            access_list=self.acl_edit,
            edit_scope="all_editors",
            operator=self.su,
            enforce_permissions=False,
        )
        self.pl_disabled = create_entity_list(
            pl_spec,
            name="無効パーソンリスト",
            access_list=self.acl_edit,
            edit_scope="all_editors",
            operator=self.su,
            enforce_permissions=False,
        )
        self.pl_disabled.is_disabled = True
        self.pl_disabled.save(update_fields=["is_disabled"])
        self.pl_viewer_only = create_entity_list(
            pl_spec,
            name="閲覧専用パーソンリスト",
            access_list=self.acl_view,
            edit_scope="all_editors",
            operator=self.su,
            enforce_permissions=False,
        )

        self.company = Company.objects.create(organization="テスト社")
        self.client = Client()

    def test_deal_create_choices_required_and_zero_list_behavior(self):
        url = reverse("deals:deal_create")
        self.client.force_login(self.editor)
        resp_get = self.client.get(url)
        self.assertEqual(resp_get.status_code, 200)
        form = resp_get.context["form"]
        # 選択肢は編集者以上の有効リストのみ・初期値なし
        self.assertEqual(list(form.fields["deal_list"].queryset), [self.dl_editable])
        self.assertIsNone(form.fields["deal_list"].initial)

        # 未指定・閲覧専用・無効リストの POST はすべて拒否される
        base = {
            "name": "テスト案件A",
            "company": str(self.company.pk),
            "stage": Stage.INITIAL_MEETING,
            "probability": 30,
            "deal_type": DealType.NEW,
        }
        for bad_val in ("", str(self.dl_viewer_only.pk), str(self.dl_disabled.pk)):
            r = self.client.post(url, data={**base, "deal_list": bad_val})
            self.assertEqual(r.status_code, 200)
            self.assertFalse(Deal.objects.filter(name="テスト案件A").exists())

        # 有効選択で作成成功
        r_ok = self.client.post(url, data={**base, "deal_list": str(self.dl_editable.pk)})
        self.assertEqual(r_ok.status_code, 302)
        self.assertEqual(Deal.objects.get(name="テスト案件A").deal_list_id, self.dl_editable.pk)

        # 0件ユーザーは案内が出て作成不可
        self.client.force_login(self.zero_user)
        r_zero_get = self.client.get(url)
        self.assertContains(r_zero_get, "選択可能な案件リストがありません")
        r_zero_post = self.client.post(
            url, data={**base, "name": "ゼロ案件", "deal_list": str(self.dl_editable.pk)}
        )
        self.assertEqual(r_zero_post.status_code, 200)
        self.assertFalse(Deal.objects.filter(name="ゼロ案件").exists())

    def test_person_manual_create_choices_required_and_zero_list_behavior(self):
        url = reverse("contacts:contact_create")
        self.client.force_login(self.editor)
        resp_get = self.client.get(url)
        self.assertEqual(resp_get.status_code, 200)
        form = resp_get.context["form"]
        self.assertEqual(list(form.fields["person_list"].queryset), [self.pl_editable])
        self.assertIsNone(form.fields["person_list"].initial)

        base = {f: "" for f in Contact.UPDATABLE_FIELDS}
        base["full_name"] = "手動検証太郎"
        base["salutation_name"] = "手動検証 様"
        base.update(_empty_sns())

        for bad_val in ("", str(self.pl_viewer_only.pk), str(self.pl_disabled.pk)):
            r = self.client.post(url, data={**base, "person_list": bad_val})
            self.assertEqual(r.status_code, 200)
            self.assertFalse(Contact.objects.filter(full_name="手動検証太郎").exists())

        r_ok = self.client.post(url, data={**base, "person_list": str(self.pl_editable.pk)})
        self.assertEqual(r_ok.status_code, 302)
        c = Contact.objects.get(full_name="手動検証太郎")
        self.assertEqual(c.person.person_list_id, self.pl_editable.pk)

        # 0件ユーザー
        self.client.force_login(self.zero_user)
        r_zero = self.client.get(url)
        self.assertContains(r_zero, "選択可能なパーソンリストがありません")

    def test_upload_and_ocr_applies_uploaded_person_list_or_default_fallback(self):
        # 1. UploadView: 選択肢絞り込み・0件時不可・OriginalImage.uploaded_person_list 保持
        upload_url = reverse("cards:card_upload")
        self.client.force_login(self.zero_user)
        r_zero = self.client.get(upload_url)
        self.assertContains(r_zero, "選択可能なパーソンリストがありません")
        r_zero_post = self.client.post(
            upload_url,
            {"images": [_jpeg_upload()], "person_list": str(self.pl_editable.pk)},
        )
        self.assertEqual(r_zero_post.status_code, 200)
        self.assertEqual(OriginalImage.objects.count(), 0)

        self.client.force_login(self.editor)
        r_get = self.client.get(upload_url)
        self.assertEqual(
            list(r_get.context["upload_form"].fields["person_list"].queryset),
            [self.pl_editable],
        )
        r_bad = self.client.post(
            upload_url,
            {"images": [_jpeg_upload()], "person_list": str(self.pl_viewer_only.pk)},
        )
        self.assertEqual(r_bad.status_code, 200)
        self.assertEqual(OriginalImage.objects.count(), 0)

        r_ok = self.client.post(
            upload_url,
            {"images": [_jpeg_upload()], "person_list": str(self.pl_editable.pk)},
        )
        self.assertEqual(r_ok.status_code, 302)
        orig_with_list = OriginalImage.objects.get()
        self.assertEqual(orig_with_list.uploaded_person_list_id, self.pl_editable.pk)

        # 2. OCR 完了時：uploaded_person_list が新設 Person に適用される
        bc1 = BusinessCard.objects.create(
            original_image=orig_with_list,
            card_index=0,
            ocr_status=BusinessCard.OcrStatus.PENDING,
        )
        card_data = _build_card(country="JP", contact_override={"email": _E("ocr1@example.com")})
        _judge_and_persist_ocr_result(
            bc1, {"cards": [card_data]}, "normal", {"cards": [card_data]}, None, []
        )
        c1 = Contact.objects.get(business_card=bc1)
        self.assertEqual(c1.person.person_list_id, self.pl_editable.pk)

        # 3. 既存画像互換（uploaded_person_list=None）→ デフォルトパーソンリストを使用
        setup_res = AccessListService.setup_initial_acls(superuser=self.su)
        default_pl = setup_res.default_lists["person_list"]["object"]
        orig_legacy = OriginalImage.objects.create(
            user=self.su,
            uploaded_person_list=None,
            status=OriginalImage.STATUS_CARDS_EXTRACTED,
        )
        bc2 = BusinessCard.objects.create(
            original_image=orig_legacy,
            card_index=0,
            ocr_status=BusinessCard.OcrStatus.PENDING,
        )
        card_data2 = _build_card(country="JP", contact_override={"email": _E("ocr2@example.com")})
        _judge_and_persist_ocr_result(
            bc2, {"cards": [card_data2]}, "normal", {"cards": [card_data2]}, None, []
        )
        c2 = Contact.objects.get(business_card=bc2)
        self.assertEqual(c2.person.person_list_id, default_pl.pk)

    def test_csv_import_requires_person_list_once_and_applies_to_all_created_persons(self):
        csv_bytes = (
            "\ufeff姓,名,メール\n"
            "吉田,一,yoshida1@example.com\n"
            "松本,二,matsumoto2@example.com\n"
        ).encode("utf-8")
        csv_file = SimpleUploadedFile("imp.csv", csv_bytes, content_type="text/csv")

        self.client.force_login(self.editor)
        up_resp = self.client.post(reverse("contacts:contact_import_upload"), {"csv_file": csv_file})
        self.assertEqual(up_resp.status_code, 302)

        preview_url = reverse("contacts:contact_import_preview")
        prev_get = self.client.get(preview_url)
        self.assertEqual(
            list(prev_get.context["import_form"].fields["person_list"].queryset),
            [self.pl_editable],
        )

        token = self.client.session["contact_import_token"]
        # 不正・未指定は拒否し、トークン・データは消さない
        bad_post = self.client.post(
            preview_url,
            {"action": "confirm", "token": token, "person_list": str(self.pl_viewer_only.pk)},
        )
        self.assertEqual(bad_post.status_code, 200)
        self.assertEqual(Person.objects.filter(person_list=self.pl_editable).count(), 0)

        # 有効選択で全件に適用される
        ok_post = self.client.post(
            preview_url,
            {"action": "confirm", "token": token, "person_list": str(self.pl_editable.pk)},
        )
        self.assertEqual(ok_post.status_code, 302)
        c1 = Contact.objects.get(email="yoshida1@example.com")
        c2 = Contact.objects.get(email="matsumoto2@example.com")
        self.assertEqual(c1.person.person_list_id, self.pl_editable.pk)
        self.assertEqual(c2.person.person_list_id, self.pl_editable.pk)

    def test_django_admin_deal_and_person_list_change_protection(self):
        deal = Deal.objects.create(name="Admin案件", deal_list=self.dl_editable, company=self.company)
        person = Person.objects.create(person_list=self.pl_editable)

        da = DealAdmin(Deal, AdminSite())
        pa = PersonAdmin(Person, AdminSite())

        # editor は change_*list なし・ACL 管理者でもない → readonly ＆ 直接保存拒否
        req_ed = self.factory.post("/admin/")
        req_ed.user = self.editor
        self.assertIn("deal_list", da.get_readonly_fields(req_ed, deal))
        self.assertIn("person_list", pa.get_readonly_fields(req_ed, person))
        deal.deal_list = self.dl_viewer_only
        with self.assertRaises(PermissionDenied):
            da.save_model(req_ed, deal, None, change=True)
        deal.refresh_from_db()
        person.person_list = self.pl_viewer_only
        with self.assertRaises(PermissionDenied):
            pa.save_model(req_ed, person, None, change=True)
        person.refresh_from_db()

        # acl_admin_user は list_admin + 元リスト ACL 管理者 + 変更先 editable → 変更可
        req_ok = self.factory.post("/admin/")
        req_ok.user = self.acl_admin_user
        self.assertNotIn("deal_list", da.get_readonly_fields(req_ok, deal))
        self.assertNotIn("person_list", pa.get_readonly_fields(req_ok, person))
        deal.deal_list = self.dl_viewer_only
        da.save_model(req_ok, deal, None, change=True)
        deal.refresh_from_db()
        self.assertEqual(deal.deal_list_id, self.dl_viewer_only.pk)

        # 変更後は acl_admin_user が dl_viewer_only の ACL で EDITOR のみ（ADMIN でない）なので再び readonly
        self.assertIn("deal_list", da.get_readonly_fields(req_ok, deal))

    def test_referenced_deal_person_original_list_cannot_be_deleted(self):
        deal = Deal.objects.create(name="削除ブロック案件", deal_list=self.dl_editable, company=self.company)
        person = Person.objects.create(person_list=self.pl_editable)
        dl_spec = LIST_SPEC_BY_KEY["deal_list"]
        pl_spec = LIST_SPEC_BY_KEY["person_list"]

        self.client.force_login(self.su)
        for spec, obj in ((dl_spec, self.dl_editable), (pl_spec, self.pl_editable)):
            del_url = reverse(spec.delete_url_name, args=[obj.pk])
            r_get = self.client.get(del_url)
            self.assertEqual(r_get.status_code, 200)
            self.assertFalse(r_get.context["can_execute"])
            self.assertContains(r_get, "使用されているため、削除できません")

            r_post = self.client.post(del_url)
            self.assertEqual(r_post.status_code, 400)
            with self.assertRaises(ValidationError):
                delete_entity_list(spec, obj, operator=self.su, enforce_permissions=True)
            with self.assertRaises(ProtectedError):
                obj.delete()

        # OriginalImage.uploaded_person_list の PROTECT も削除拒否される
        person.delete()
        orig = OriginalImage.objects.create(
            user=self.su, uploaded_person_list=self.pl_editable
        )
        with self.assertRaises(ValidationError):
            delete_entity_list(pl_spec, self.pl_editable, operator=self.su, enforce_permissions=True)
        orig.delete()
        delete_entity_list(pl_spec, self.pl_editable, operator=self.su, enforce_permissions=True)
        self.assertFalse(PersonList.objects.filter(pk=self.pl_editable.pk).exists())
        deal.delete()
