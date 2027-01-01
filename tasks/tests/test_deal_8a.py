"""タスクの案件と、案件の詳細の「予定・タスク」の欄のタスク（仕様書 §4.5・§12.1・§13.2）。"""

import datetime

from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone

from permissions.test_helpers import create_restricted_deal_list, create_test_deal
from tasks import notifications, services
from tasks.models import Task, TaskListPreference
from tasks.tests.base import WINDOW, TaskTestBase, url
from tasks.tests.test_templates import START, TemplateTestBase


class DealTestBase(TaskTestBase):
    def setUp(self):
        self.deal = create_test_deal(name="新工場の案件", owner=self.editor)
        self.hidden_deal = create_test_deal(
            name="秘密の案件",
            owner=self.superuser,
            deal_list=create_restricted_deal_list(self.superuser),
        )

    def form_data(self, **changes):
        data = {
            "title": "作業",
            "task_list": str(self.task_list.pk),
            "due_date": "",
            "memo": "",
            "participants": [],
            "persons": [],
            "deal": "",
        }
        data.update(changes)
        return data


class TaskDealServiceTests(DealTestBase):
    def test_create_and_change_the_deal(self):
        task = self.make_task(deal=self.deal)
        self.assertEqual(self.fresh(task).deal, self.deal)
        self.save(task, deal=None)
        self.assertIsNone(self.fresh(task).deal)

    def test_saving_without_deal_keeps_it(self):
        task = self.make_task(deal=self.deal)
        self.save(task, title="直した")
        self.assertEqual(self.fresh(task).deal, self.deal)

    def test_unviewable_or_archived_deal_cannot_be_added(self):
        with self.assertRaises(ValidationError):
            self.make_task(deal=self.hidden_deal)
        task = self.make_task()
        with self.assertRaises(ValidationError):
            self.save(task, deal=self.hidden_deal)
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])
        with self.assertRaises(ValidationError):
            self.save(task, deal=self.deal)

    def test_attached_deal_survives_saves_by_people_who_cannot_see_it(self):
        task = self.make_task()
        Task.objects.filter(pk=task.pk).update(deal=self.hidden_deal)
        self.save(task, deal=None, title="直した")
        self.assertEqual(self.fresh(task).deal, self.hidden_deal)

    def test_already_attached_archived_deal_stays(self):
        task = self.make_task(deal=self.deal)
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])
        self.save(task, title="直した", deal=self.deal)
        self.assertEqual(self.fresh(task).deal, self.deal)

    def test_deleting_the_deal_keeps_the_task(self):
        task = self.make_task(deal=self.deal)
        self.deal.delete()
        self.assertIsNone(self.fresh(task).deal)

    def test_mail_says_something_changed_without_the_deal_name(self):
        task = self.make_task()
        before = services.build_task_snapshot(self.fresh(task))
        self.save(task, deal=self.deal)
        after = services.build_task_snapshot(self.fresh(task))
        lines = notifications.calc_change_lines(before, after)
        self.assertEqual(lines, ["・そのほかの項目が変わりました"])


class TaskDealViewTests(DealTestBase):
    def test_create_from_the_deal_page(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("task_create"), {"deal": str(self.deal.pk)})
        self.assertEqual(response.context["form"].initial["deal"], self.deal)
        self.assertContains(response, "新工場の案件")
        self.assertContains(response, url("deal_search"))
        self.client.post(url("task_create"), self.form_data(deal=str(self.deal.pk)))
        self.assertEqual(Task.objects.get().deal, self.deal)

    def test_create_ignores_unviewable_deal(self):
        self.client.force_login(self.editor)
        response = self.client.get(url("task_create"), {"deal": str(self.hidden_deal.pk)})
        self.assertIsNone(response.context["form"].initial["deal"])
        self.assertNotContains(response, "秘密の案件")

    def test_update_can_remove_the_deal(self):
        task = self.make_task(deal=self.deal)
        self.client.force_login(self.editor)
        self.assertContains(self.client.get(url("task_update", task.pk)), "新工場の案件")
        data = self.form_data()
        del data["task_list"]
        self.client.post(url("task_update", task.pk), data)
        self.assertIsNone(self.fresh(task).deal)

    def test_update_by_someone_who_cannot_see_the_deal_keeps_it(self):
        task = self.make_task()
        Task.objects.filter(pk=task.pk).update(deal=self.hidden_deal)
        self.client.force_login(self.editor)
        response = self.client.get(url("task_update", task.pk))
        self.assertNotIn("deal", response.context["form"].fields)
        data = self.form_data(title="直した")
        del data["task_list"]
        del data["deal"]
        self.client.post(url("task_update", task.pk), data)
        self.assertEqual(self.fresh(task).deal, self.hidden_deal)
        self.assertNotContains(
            self.client.get(url("task_detail", task.pk)), "秘密の案件"
        )

    def test_detail_links_the_deal(self):
        task = self.make_task(deal=self.deal)
        self.client.force_login(self.editor)
        response = self.client.get(url("task_detail", task.pk))
        self.assertContains(response, reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))

    def test_deal_search_returns_only_selectable_deals(self):
        self.client.force_login(self.editor)
        names = [r["name"] for r in self.client.get(url("deal_search")).json()["results"]]
        self.assertEqual(names, ["新工場の案件"])
        task = self.make_task(deal=self.deal)
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])
        self.assertEqual(self.client.get(url("deal_search")).json()["results"], [])
        found = self.client.get(url("deal_search"), {"task": str(task.pk)}).json()["results"]
        self.assertEqual([r["name"] for r in found], ["新工場の案件"])

    def test_list_filters_by_deal_including_unchecked_lists(self):
        self.make_task("案件の作業", deal=self.deal)
        self.make_task("ほかの作業")
        TaskListPreference.objects.create(
            user=self.editor, task_list=self.task_list, is_hidden=True
        )
        self.client.force_login(self.editor)
        response = self.client.get(url("task_list"), {"deal": str(self.deal.pk)})
        self.assertEqual([row["task"].title for row in response.context["rows"]], ["案件の作業"])

    def test_list_does_not_filter_by_unviewable_deal(self):
        task = self.make_task()
        Task.objects.filter(pk=task.pk).update(deal=self.hidden_deal)
        self.client.force_login(self.editor)
        response = self.client.get(url("task_list"), {"deal": str(self.hidden_deal.pk)})
        self.assertEqual(response.context["rows"], [])
        self.assertNotContains(response, "秘密の案件")


class DealCardTaskTests(DealTestBase):
    def detail(self, user=None):
        self.client.force_login(user or self.editor)
        return self.client.get(reverse("deals:deal_detail", kwargs={"pk": self.deal.pk}))

    def create_url(self):
        return f"{url('task_create')}?deal={self.deal.pk}"

    def test_shows_unfinished_tasks_in_due_order(self):
        today = timezone.localdate()
        self.make_task("期限なしの作業", deal=self.deal)
        self.make_task("期限切れの作業", deal=self.deal, due_date=today - datetime.timedelta(days=1))
        done = self.make_task("終わった作業", deal=self.deal)
        services.complete_task(done.pk, operator=self.editor)
        root = self.make_task("親の作業")
        self.make_task("子の作業", parent=root, deal=self.deal, due_date=today)
        TaskListPreference.objects.create(
            user=self.editor, task_list=self.task_list, display_name="私の呼び名"
        )
        response = self.detail()
        self.assertEqual(
            [row["task"].title for row in response.context["task_rows"]],
            ["期限切れの作業", "子の作業", "期限なしの作業"],
        )
        self.assertContains(response, "期限切れ")
        self.assertContains(response, "私の呼び名")
        self.assertContains(response, self.create_url())
        self.assertContains(response, "この案件でタスクを作る")

    def test_only_viewable_tasks(self):
        acl = self.make_acl("秘密のタスクACL", admins=[self.superuser])
        hidden_list = self.make_task_list("秘密のタスクリスト", acl)
        self.make_task("見えない作業", operator=self.superuser, task_list=hidden_list, deal=self.deal)
        response = self.detail()
        self.assertNotContains(response, "見えない作業")
        self.assertContains(response, "未完のタスクはありません。")

    def test_more_link_after_ten(self):
        for number in range(11):
            self.make_task(f"作業{number:02d}", deal=self.deal)
        response = self.detail()
        self.assertEqual(len(response.context["task_rows"]), 10)
        self.assertContains(response, f"{url('task_list')}?deal={self.deal.pk}")

    def test_archived_deal_has_no_create_button(self):
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])
        self.assertNotContains(self.detail(), self.create_url())


class TemplateDealTests(TemplateTestBase):
    """テンプレートから「タスクを作る」ときの案件（§11.5）。"""

    def setUp(self):
        self.deal = create_test_deal(name="新工場の案件", owner=self.editor)
        self.hidden_deal = create_test_deal(
            name="秘密の案件",
            owner=self.superuser,
            deal_list=create_restricted_deal_list(self.superuser),
        )
        self.template, *_ = self.sample()
        self.use_url = url("template_use", pk=self.template.pk)
        self.client.force_login(self.editor)

    def data(self, **changes):
        data = {
            "start_date": START.isoformat(),
            "task_list": str(self.task_list.pk),
            "deal": str(self.deal.pk),
        }
        data.update(changes)
        return data

    def confirm(self, **changes):
        response = self.client.post(self.use_url, self.data(**changes), **WINDOW)
        context = response.context
        return response, self.data(
            confirm="1",
            token=str(context["token"]),
            version=context["plan"].version,
            **changes,
        )

    def test_input_has_the_deal_search_on_the_page_and_in_the_window(self):
        for headers in ({}, WINDOW):
            with self.subTest(window=bool(headers)):
                response = self.client.get(self.use_url, **headers)
                self.assertContains(response, "js-deal-picker")
                self.assertContains(response, url("deal_search"))
        # 画面として開いたときも、検索の欄の動きを読み込む
        self.assertContains(self.client.get(self.use_url), "initDealPicker")

    def test_deal_is_shown_on_the_confirmation_and_put_on_every_task(self):
        response, data = self.confirm()
        self.assertContains(response, "新工場の案件")
        self.assertContains(response, "すべてのタスクに付けます")
        self.assertContains(response, f'name="deal" value="{self.deal.pk}"')
        self.assertFalse(Task.objects.exists())
        self.client.post(self.use_url, data, **WINDOW)
        self.assertEqual(
            list(Task.objects.values_list("deal_id", flat=True)), [self.deal.pk] * 4
        )

    def test_without_a_deal(self):
        response, data = self.confirm(deal="")
        self.assertContains(response, "案件：なし")
        self.client.post(self.use_url, data, **WINDOW)
        self.assertEqual(Task.objects.filter(deal__isnull=True).count(), 4)

    def test_going_back_keeps_the_deal(self):
        response = self.client.post(self.use_url, self.data(confirm="1", back="1"), **WINDOW)
        self.assertEqual(response.context["form"].selected_deal()["pk"], self.deal.pk)
        self.assertFalse(Task.objects.exists())

    def test_unviewable_deal_is_refused(self):
        response = self.client.post(
            self.use_url, self.data(deal=str(self.hidden_deal.pk)), **WINDOW
        )
        self.assertTrue(response.context["form"].errors["deal"])
        self.assertNotContains(response, "秘密の案件")
        with self.assertRaises(ValidationError):
            self.use(self.template, deal=self.hidden_deal)
        self.assertFalse(Task.objects.exists())

    def test_deal_archived_after_the_confirmation_creates_nothing(self):
        _response, data = self.confirm()
        self.deal.is_archived = True
        self.deal.save(update_fields=["is_archived"])
        response = self.client.post(self.use_url, data, **WINDOW)
        self.assertTrue(response.context["form"].errors["deal"])
        self.assertFalse(Task.objects.exists())
