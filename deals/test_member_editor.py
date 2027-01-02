"""案件詳細の「案件関係者（社外・社内）」の追加・編集の小窓：保存と権限。"""

from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from accounts.models import Role
from contacts.models import Contact
from deals.models import Deal, DealPerson, DealUser, PersonRole, UserRole
from permissions.test_helpers import (
    create_restricted_acl,
    create_restricted_deal_list,
    create_test_deal,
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


class _EditorTestBase(TestCase):
    def setUp(self):
        self.owner = _user("editor", "view_deal", "change_deal", "view_person")
        self.member = _user("member", "view_deal")
        self.viewer = _user("reader", "view_deal")
        self.outsider = _user("outsider", "view_deal")
        # member と viewer は案件リストの閲覧者。outsider は載っていない
        self.deal_list = create_restricted_deal_list(
            self.owner, extra_viewers=(self.member, self.viewer)
        )
        self.deal = create_test_deal(name="小窓の案件", owner=self.owner, deal_list=self.deal_list)
        self.main = _person("主担当")
        self.sub = _person("副担当")
        self.main_row = DealPerson.objects.create(
            deal=self.deal, person=self.main, role=PersonRole.CONTACT_WINDOW, is_primary=True
        )
        self.sub_row = DealPerson.objects.create(
            deal=self.deal, person=self.sub, role=PersonRole.ATTENDEE, memo="前のメモ"
        )
        self.persons_url = reverse("deals:deal_persons_modal", args=[self.deal.pk])
        self.users_url = reverse("deals:deal_users_modal", args=[self.deal.pk])
        self.client.force_login(self.owner)

    # 小窓が送るのと同じ形を組み立てる -------------------------------

    def person_payload(self, *rows, add=(), remove=(), primary=None):
        """rows: (行, {変える項目}) の並び。渡さない行は送らない（開いたあとに増えた行と同じ）。"""
        orig_primary = str(self.main.pk)
        data = {"orig_primary": orig_primary, "primary": str(primary.pk) if primary else orig_primary}
        data["row"] = []
        for row, changed in rows:
            key = str(row.pk)
            data["row"].append(key)
            data[f"row_{key}_orig_role"] = row.role
            data[f"row_{key}_orig_memo"] = row.memo
            data[f"row_{key}_role"] = changed.get("role", row.role)
            data[f"row_{key}_memo"] = changed.get("memo", row.memo)
        data["add"] = []
        for person, values in add:
            key = str(person.pk)
            data["add"].append(key)
            data[f"add_{key}_role"] = values.get("role", PersonRole.CONTACT_WINDOW)
            data[f"add_{key}_memo"] = values.get("memo", "")
        data["remove"] = [str(row.pk) for row in remove]
        return data

    def user_payload(self, *rows, add=(), remove=()):
        data = {"row": [], "add": [], "remove": [str(row.pk) for row in remove]}
        for row, changed in rows:
            key = str(row.pk)
            data["row"].append(key)
            original = {"role": row.role, "memo": row.memo, "can_edit": "1" if row.can_edit else "0"}
            for name, value in original.items():
                data[f"row_{key}_orig_{name}"] = value
                data[f"row_{key}_{name}"] = changed.get(name, value)
        for user, values in add:
            key = str(user.pk)
            data["add"].append(key)
            data[f"add_{key}_role"] = values.get("role", UserRole.SUPPORT)
            data[f"add_{key}_memo"] = values.get("memo", "")
            data[f"add_{key}_can_edit"] = values.get("can_edit", "1")
        return data

    def snapshot(self):
        return (
            sorted(
                (str(r.person_id), r.role, r.memo, r.is_primary)
                for r in DealPerson.objects.filter(deal=self.deal)
            ),
            sorted(
                (r.user_id, r.role, r.memo, r.can_edit)
                for r in DealUser.objects.filter(deal=self.deal)
            ),
        )


class DealPersonModalTests(_EditorTestBase):
    def test_open_shows_members_and_disables_primary_removal(self):
        response = self.client.get(self.persons_url)
        self.assertEqual(response.status_code, 200)
        members = {m["candidate_id"]: m for m in response.context["members"]}
        self.assertTrue(members[str(self.main.pk)]["is_primary"])
        self.assertFalse(members[str(self.sub.pk)]["is_primary"])
        self.assertContains(response, 'title="主担当は外せません" disabled')
        self.assertContains(response, "主担当にする")

    def test_search_returns_only_visible_persons(self):
        new = _person("候補")
        hidden_list = get_or_create_test_person_list(
            name="見えないリスト", access_list=create_restricted_acl(self.outsider)
        )
        _person("候補隠し", person_list=hidden_list)
        url = reverse("deals:deal_persons_modal_search", args=[self.deal.pk])
        results = self.client.get(url, {"q": "候補"}).json()["results"]
        self.assertEqual([r["id"] for r in results], [str(new.pk)])

    def test_search_tells_namesakes_apart_by_company_department_and_email(self):
        full, bare = _person("同名"), _person("同名")
        Contact.objects.filter(pk=full.primary_contact_id).update(
            organization="株式会社見分け", department="営業部", email="full@example.com"
        )
        hidden_list = get_or_create_test_person_list(
            name="見えないリスト", access_list=create_restricted_acl(self.outsider)
        )
        hidden = _person("同名", person_list=hidden_list)
        Contact.objects.filter(pk=hidden.primary_contact_id).update(email="hidden@example.com")
        url = reverse("deals:deal_persons_modal_search", args=[self.deal.pk])

        response = self.client.get(url, {"q": "同名"})

        found = {r["id"]: (r["affiliation"], r["email"]) for r in response.json()["results"]}
        self.assertEqual(
            found,
            {
                str(full.pk): ("株式会社見分け / 営業部", "full@example.com"),
                str(bare.pk): ("", ""),  # ない項目は出さない
            },
        )
        self.assertNotIn("hidden@example.com", response.content.decode())

    def test_search_shows_nothing_without_the_person_permission(self):
        person = _person("権限なし")
        Contact.objects.filter(pk=person.primary_contact_id).update(email="secret@example.com")
        # 案件は編集できるが、パーソンは見られない
        self.owner.user_permissions.remove(Permission.objects.get(codename="view_person"))
        url = reverse("deals:deal_persons_modal_search", args=[self.deal.pk])

        response = self.client.get(url, {"q": "権限なし"})

        self.assertEqual(response.json()["results"], [])
        self.assertNotIn("secret@example.com", response.content.decode())

    def test_add_update_remove_are_saved_together(self):
        new = _person("新規")
        third = _person("三人目")
        third_row = DealPerson.objects.create(deal=self.deal, person=third, role=PersonRole.OTHER)
        response = self.client.post(
            self.persons_url,
            self.person_payload(
                (self.sub_row, {"role": PersonRole.TECHNICAL, "memo": "新しいメモ"}),
                (third_row, {}),
                add=[(new, {"role": PersonRole.DECISION_MAKER, "memo": "追加"})],
                remove=[third_row],
            ),
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.sub_row.refresh_from_db()
        self.assertEqual((self.sub_row.role, self.sub_row.memo), (PersonRole.TECHNICAL, "新しいメモ"))
        self.assertTrue(
            DealPerson.objects.filter(deal=self.deal, person=new, role=PersonRole.DECISION_MAKER).exists()
        )
        self.assertFalse(DealPerson.objects.filter(pk=third_row.pk).exists())
        body = response.json()
        self.assertEqual(body["section_id"], "dealMemberSection")
        self.assertIn("新規", body["html"])
        self.assertNotIn("<html", body["html"])

    def test_one_invalid_entry_saves_nothing(self):
        new = _person("新規")
        before = self.snapshot()
        data = self.person_payload(
            (self.sub_row, {"memo": "変わらないはず"}),
            add=[(new, {}), (_person("役割違い"), {"role": "unknown"})],
        )
        response = self.client.post(self.persons_url, data)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), before)

    def test_invisible_person_cannot_be_added(self):
        hidden_list = get_or_create_test_person_list(
            name="見えないリスト2", access_list=create_restricted_acl(self.outsider)
        )
        hidden = _person("秘密", person_list=hidden_list)
        before = self.snapshot()
        response = self.client.post(self.persons_url, self.person_payload(add=[(hidden, {})]))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), before)

    def test_rows_changed_by_others_are_not_overwritten_or_deleted(self):
        for remove in (False, True):
            with self.subTest(remove=remove):
                data = self.person_payload(
                    (self.sub_row, {"memo": "自分の変更"}),
                    remove=[self.sub_row] if remove else [],
                )
                DealPerson.objects.filter(pk=self.sub_row.pk).update(memo="別の人の変更")
                response = self.client.post(self.persons_url, data)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(DealPerson.objects.get(pk=self.sub_row.pk).memo, "別の人の変更")
                DealPerson.objects.filter(pk=self.sub_row.pk).update(memo="前のメモ")

    def test_row_added_by_others_is_kept(self):
        data = self.person_payload((self.main_row, {}), (self.sub_row, {}), remove=[self.sub_row])
        other = _person("別の人が追加")
        DealPerson.objects.create(deal=self.deal, person=other, role=PersonRole.OTHER)
        response = self.client.post(self.persons_url, data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(DealPerson.objects.filter(deal=self.deal, person=other).exists())
        self.assertFalse(DealPerson.objects.filter(pk=self.sub_row.pk).exists())

    def test_primary_moves_and_old_primary_can_be_removed_in_the_same_save(self):
        data = self.person_payload(
            (self.main_row, {}), (self.sub_row, {}), primary=self.sub, remove=[self.main_row]
        )
        response = self.client.post(self.persons_url, data)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            list(DealPerson.objects.filter(deal=self.deal, is_primary=True).values_list("person_id", flat=True)),
            [self.sub.pk],
        )
        self.assertFalse(DealPerson.objects.filter(pk=self.main_row.pk).exists())

    def test_added_person_can_become_primary(self):
        new = _person("次の主担当")
        response = self.client.post(self.persons_url, self.person_payload(add=[(new, {})], primary=new))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            list(DealPerson.objects.filter(deal=self.deal, is_primary=True).values_list("person_id", flat=True)),
            [new.pk],
        )

    def test_primary_row_cannot_be_removed(self):
        before = self.snapshot()
        response = self.client.post(
            self.persons_url, self.person_payload((self.main_row, {}), remove=[self.main_row])
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), before)

    def test_primary_requires_reassign_permission(self):
        before = self.snapshot()
        with mock.patch("deals.member_views.can_reassign_deal_primary_person", return_value=False):
            response = self.client.get(self.persons_url)
            self.assertNotContains(response, "js-picker-make-primary")
        with mock.patch("deals.member_services.can_reassign_deal_primary_person", return_value=False):
            response = self.client.post(
                self.persons_url, self.person_payload((self.sub_row, {"memo": "x"}), primary=self.sub)
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.snapshot(), before)


class DealUserModalTests(_EditorTestBase):
    def test_search_returns_only_list_viewers(self):
        url = reverse("deals:deal_users_modal_search", args=[self.deal.pk])
        self.assertEqual(
            [r["id"] for r in self.client.get(url, {"q": "member"}).json()["results"]],
            [str(self.member.pk)],
        )
        self.assertEqual(self.client.get(url, {"q": "outsider"}).json()["results"], [])

    def test_open_shows_owner_and_acl_admin(self):
        response = self.client.get(self.users_url)
        self.assertContains(response, "案件オーナー")
        self.assertContains(response, "リストのACL管理者")

    def test_add_update_remove_are_saved_together(self):
        row = DealUser.objects.create(deal=self.deal, user=self.viewer, role=UserRole.OBSERVER)
        response = self.client.post(
            self.users_url,
            self.user_payload(add=[(self.member, {"can_edit": "0", "memo": "手伝い"})]),
        )
        self.assertEqual(response.status_code, 200, response.content)
        added = DealUser.objects.get(deal=self.deal, user=self.member)
        self.assertEqual((added.can_edit, added.memo, added.role), (False, "手伝い", UserRole.SUPPORT))

        response = self.client.post(
            self.users_url,
            self.user_payload((row, {"can_edit": "0"}), (added, {}), remove=[added]),
        )
        self.assertEqual(response.status_code, 200, response.content)
        row.refresh_from_db()
        self.assertFalse(row.can_edit)
        self.assertFalse(DealUser.objects.filter(pk=added.pk).exists())

    def test_user_without_list_access_saves_nothing(self):
        before = self.snapshot()
        response = self.client.post(
            self.users_url, self.user_payload(add=[(self.member, {}), (self.outsider, {})])
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), before)

    def test_row_removed_by_others_is_a_conflict(self):
        row = DealUser.objects.create(deal=self.deal, user=self.viewer, role=UserRole.OBSERVER)
        data = self.user_payload((row, {"memo": "x"}), add=[(self.member, {})])
        row.delete()
        before = self.snapshot()
        response = self.client.post(self.users_url, data)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.snapshot(), before)


class DealOwnerAsMemberTests(_EditorTestBase):
    """社内の小窓では、案件オーナーを追加できない。登録済みの行は今のまま扱う。"""

    def test_search_marks_the_owner_as_not_selectable(self):
        url = reverse("deals:deal_users_modal_search", args=[self.deal.pk])
        labels = {r["id"]: r["disabled_label"] for r in self.client.get(url, {"q": "e"}).json()["results"]}
        self.assertEqual(labels[str(self.owner.pk)], "オーナー")
        self.assertEqual(labels[str(self.member.pk)], "")

    def test_adding_the_owner_saves_nothing(self):
        before = self.snapshot()
        response = self.client.post(
            self.users_url, self.user_payload(add=[(self.member, {}), (self.owner, {})])
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("案件オーナーは", response.json()["errors"][0])
        self.assertEqual(self.snapshot(), before)

    def test_owner_already_registered_stays_until_someone_removes_it(self):
        row = DealUser.objects.create(deal=self.deal, user=self.owner, role=UserRole.SUPPORT)
        self.assertContains(self.client.get(self.users_url), f'data-candidate="{self.owner.pk}"')

        response = self.client.post(
            self.users_url, self.user_payload((row, {"memo": "直した"}), add=[(self.member, {})])
        )
        self.assertEqual(response.status_code, 200, response.content)
        row.refresh_from_db()
        self.assertEqual(row.memo, "直した")

        response = self.client.post(self.users_url, self.user_payload((row, {}), remove=[row]))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(DealUser.objects.filter(pk=row.pk).exists())


class DealMemberModalAccessTests(_EditorTestBase):
    def urls(self):
        return [
            self.persons_url,
            self.users_url,
            reverse("deals:deal_persons_modal_search", args=[self.deal.pk]) + "?q=a",
            reverse("deals:deal_users_modal_search", args=[self.deal.pk]) + "?q=a",
        ]

    def test_user_who_cannot_edit_is_refused(self):
        self.client.force_login(self.viewer)
        for url in self.urls():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        before = self.snapshot()
        new = _person("新規")
        self.assertEqual(
            self.client.post(self.persons_url, self.person_payload(add=[(new, {})])).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.users_url, self.user_payload(add=[(self.member, {})])).status_code, 403
        )
        self.assertEqual(self.snapshot(), before)

    def test_archived_deal_is_refused(self):
        Deal.objects.filter(pk=self.deal.pk).update(is_archived=True)
        for url in self.urls():
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)

    def test_detail_page_has_the_window_only_for_editors(self):
        url = reverse("deals:deal_detail", args=[self.deal.pk])
        response = self.client.get(url)
        self.assertContains(response, 'id="pickerModal"')
        self.assertContains(response, f'data-picker="{self.persons_url}"')
        self.assertContains(response, f'data-picker="{self.users_url}"')
        self.client.force_login(self.viewer)
        response = self.client.get(url)
        self.assertNotContains(response, 'id="pickerModal"')
        self.assertNotContains(response, "data-picker=")

    def test_requests_of_the_window_do_not_add_back_history(self):
        with mock.patch("back_navigator.back_navigator.BackNavigator.push_current") as push:
            for url in self.urls():
                self.client.get(url)
            self.client.post(self.persons_url, self.person_payload())
        push.assert_not_called()


class DealPersonNameSearchTests(_EditorTestBase):
    def test_person_search_by_full_name(self):
        person = _person("山田")
        url = reverse("deals:deal_persons_modal_search", args=[self.deal.pk])
        for q in ("山田太郎", "山田 太郎"):
            with self.subTest(q=q):
                found = self.client.get(url, {"q": q}).json()["results"]
                self.assertEqual([row["id"] for row in found], [str(person.pk)])
