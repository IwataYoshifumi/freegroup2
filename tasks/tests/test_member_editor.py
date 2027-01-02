"""タスクの詳細の「参加者」「関係者（社外）」の小窓：保存・権限・通知。"""

from django.core import mail
from django.urls import reverse

from actionlogs.models import ActionLog
from tasks.models import TaskPerson, TaskUser
from tasks.tests.base import WINDOW, TaskTestBase, url


def member_url(task, kind, search=False):
    return url(f"task_{kind}_modal" + ("_search" if search else ""), task.pk)


def payload(*, add=(), remove=(), notify=False):
    data = {
        "row": [str(row.pk) for row in remove],
        "remove": [str(row.pk) for row in remove],
        "add": [str(target.pk) for target in add],
    }
    if notify:
        data["notify"] = "1"
    return data


class TaskMemberModalTests(TaskTestBase):
    def setUp(self):
        self.member = self.make_user("s_member")
        self.guest = self.make_user("s_guest")
        for user in (self.member, self.guest):
            user.email = f"{user.username}@example.com"
            user.save(update_fields=["email"])
        self.partner = self.make_person("相手方太郎")
        self.task = self.make_task(
            participants=[self.member], persons=[self.partner], memo="持ち物"
        )
        self.child = self.make_task("子の作業", parent=self.task)
        self.client.force_login(self.editor)

    def participants(self, task=None):
        return set((task or self.task).task_users.values_list("user_id", flat=True))

    def persons(self, task=None):
        return set((task or self.task).task_persons.values_list("person_id", flat=True))

    def test_modal_contents(self):
        users = self.client.get(member_url(self.task, "users"))
        self.assertContains(users, 'data-title="参加者"')
        self.assertContains(users, "このタスクを含む木の全部")
        self.assertContains(users, "参加者にメールで知らせる")
        self.assertNotContains(users, "この予定だけ")
        persons = self.client.get(member_url(self.task, "persons"))
        self.assertContains(persons, "相手方太郎")

    def test_add_and_remove_members_of_one_task(self):
        row = TaskUser.objects.get(task=self.task, user=self.member)
        response = self.client.post(
            member_url(self.task, "users"), payload(add=[self.guest], remove=[row])
        )
        self.assertEqual(
            response.json(), {"ok": True, "refresh": True, "message": "タスク「作業」を保存しました。"}
        )
        self.assertEqual(self.participants(), {self.guest.pk})
        self.assertEqual(self.persons(), {self.partner.pk})
        self.assertEqual(self.participants(self.child), set())
        task = self.fresh(self.task)
        self.assertEqual((task.title, task.memo), ("作業", "持ち物"))
        self.assertEqual(
            ActionLog.objects.get(action="task_updated").data["participants_added"], [self.guest.pk]
        )

        row = TaskPerson.objects.get(task=self.task, person=self.partner)
        self.assertTrue(
            self.client.post(member_url(self.task, "persons"), payload(remove=[row])).json()["ok"]
        )
        self.assertEqual(self.persons(), set())
        self.assertEqual(self.participants(), {self.guest.pk})

    def test_child_task_members(self):
        self.assertTrue(
            self.client.post(member_url(self.child, "users"), payload(add=[self.guest])).json()["ok"]
        )
        self.assertEqual(self.participants(self.child), {self.guest.pk})
        self.assertEqual(self.participants(), {self.member.pk})

    def test_person_search_by_full_name(self):
        person = self.make_person("山田 太郎")
        search = member_url(self.task, "persons", search=True)
        found = self.client.get(search, {"q": "山田太郎"}).json()["results"]
        self.assertEqual([row["id"] for row in found], [str(person.pk)])

    def test_input_field_person_search_by_full_name(self):
        person = self.make_person("山田 太郎")
        for q in ("山田太郎", "山田 太郎", "山田\u3000太郎"):
            with self.subTest(q=q):
                found = self.client.get(url("person_search"), {"q": q}).json()["results"]
                self.assertEqual([row["id"] for row in found], [str(person.pk)])

    def test_candidates_are_all_active_users(self):
        search = member_url(self.task, "users", search=True)
        found = self.client.get(search, {"q": "s_roleless"}).json()["results"]
        self.assertEqual([row["id"] for row in found], [str(self.roleless.pk)])

    def test_only_editors_can_open_and_save(self):
        """参加しているだけの人は、見られるが、直せない。"""
        for user in (self.viewer, self.member, self.outsider):
            self.client.force_login(user)
            for kind in ("users", "persons"):
                with self.subTest(user=user.username, kind=kind):
                    self.assertEqual(self.client.get(member_url(self.task, kind)).status_code, 403)
                    self.assertEqual(
                        self.client.post(member_url(self.task, kind), payload()).status_code, 403
                    )
        self.client.force_login(self.member)
        detail = self.client.get(url("task_detail", self.task.pk))
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, "data-picker=")
        self.assertNotContains(detail, 'id="pickerModal"')

    def test_mail(self):
        response = self.client.post(
            member_url(self.task, "users"), payload(add=[self.guest], notify=True)
        )
        self.assertEqual(
            response.json()["message"], "タスク「作業」を保存しました。2人にメールを送りました。"
        )
        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox), ["s_guest@example.com", "s_member@example.com"]
        )
        self.assertIn("・参加者が変わりました", mail.outbox[0].body)

    def test_screens(self):
        responses = (
            self.client.get(url("task_detail", self.task.pk)),
            self.client.get(url("task_detail", self.task.pk), **WINDOW),
        )
        for response in responses:
            for kind in ("users", "persons"):
                self.assertContains(response, f'data-picker="{member_url(self.task, kind)}"')
        self.assertContains(responses[0], "data-page-body")
        self.assertContains(responses[0], 'id="pickerModal"', count=1)
        self.assertNotContains(responses[1], 'id="pickerModal"')
        self.assertContains(self.client.get(url("task_list")), 'id="pickerModal"', count=1)
        self.assertContains(
            self.client.get(reverse("facilities:facility_list")), 'id="pickerModal"', count=1
        )
