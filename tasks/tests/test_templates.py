"""タスクのテンプレート（仕様書 §5.4・§5.6・§11.5・§16）。"""

import datetime
import uuid
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse

from actionlogs.models import ActionLog
from permissions.admin import (
    _can_change_scoped_admin_obj,
    _can_delete_scoped_admin_obj,
    _filter_known_admin_queryset,
)
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.list_services import get_entity_list_delete_block_reason
from tasks import permissions, template_services
from tasks.models import Task, TaskTemplate, TaskTemplateItem, TaskUser
from tasks.tests.base import WINDOW, TaskTestBase, url

START = datetime.date(2027, 3, 30)


class TemplateTestBase(TaskTestBase):
    def make_template(self, name="入社手続き", *, task_list=None, operator=None):
        return template_services.create_template(
            operator=operator or self.editor, name=name, task_list=task_list or self.task_list
        )

    def add(self, template, title, *, parent=None, **fields):
        return template_services.add_item(
            template.pk,
            operator=self.editor,
            title=title,
            parent_id=parent.pk if parent else None,
            **fields,
        )

    def use(self, template, *, operator=None, task_list=None, token=None, version=None, deal=None):
        task_list = task_list or self.task_list
        if version is None:
            version = template_services.build_plan(template, task_list, START).version
        return template_services.create_tasks_from_template(
            template.pk,
            operator=operator or self.editor,
            task_list=task_list,
            deal=deal,
            start_date=START,
            token=token or uuid.uuid4(),
            version=version,
        )

    def sample(self):
        """根1（順番どおり）＞子2、根2。担当者は editor2。"""
        template = self.make_template()
        root = self.add(template, "準備", is_sequential=True, due_offset_days=0)
        first = self.add(
            template, "机", parent=root, assignee=self.editor2, due_offset_days=3
        )
        second = self.add(template, "PC", parent=root, assignee=self.editor2)
        other = self.add(template, "挨拶", due_offset_days=10)
        return template, root, first, second, other


class TemplatePermissionTests(TemplateTestBase):
    def test_view_and_edit_follow_the_task_list_and_function_permissions(self):
        template = self.make_template()
        for user, view, edit in (
            (self.editor, True, True),
            (self.editor2, True, True),
            (self.admin_user, True, True),
            (self.viewer, True, False),
            (self.outsider, False, False),
            (self.roleless, False, False),
            (self.superuser, True, True),
        ):
            with self.subTest(user=user.username):
                self.assertIs(permissions.can_view_template(user, template), view)
                self.assertIs(permissions.can_edit_template(user, template), edit)
                self.assertIs(permissions.can_delete_template(user, template), edit)

    def test_creating_requires_editor_on_the_task_list(self):
        with self.assertRaises(PermissionDenied):
            self.make_template(operator=self.viewer)
        with self.assertRaises(PermissionDenied):
            self.make_template(operator=self.outsider)
        self.assertEqual(TaskTemplate.objects.count(), 0)

    def test_using_requires_editor_on_the_destination(self):
        acl = self.make_acl(
            "閲覧だけ", admins=[self.admin_user], viewers=[self.editor]
        )
        readonly = self.make_task_list("閲覧だけのリスト", acl)
        template, *_ = self.sample()
        with self.assertRaises(PermissionDenied):
            self.use(template, task_list=readonly)
        with self.assertRaises(PermissionDenied):
            self.use(template, operator=self.viewer)
        self.assertEqual(Task.objects.count(), 0)

    def test_task_list_with_a_template_cannot_be_deleted(self):
        self.make_template()
        reason = get_entity_list_delete_block_reason(
            LIST_SPEC_BY_KEY["task_list"], self.task_list
        )
        self.assertIn("タスクのテンプレート", reason)

    def test_admin_branches(self):
        template, root, *_ = self.sample()
        for user, visible, change in (
            (self.editor, True, True),
            (self.viewer, True, False),
            (self.outsider, False, False),
        ):
            with self.subTest(user=user.username):
                for model, obj in ((TaskTemplate, template), (TaskTemplateItem, root)):
                    queryset = _filter_known_admin_queryset(model, user, model.objects.all())
                    self.assertIs(queryset.filter(pk=obj.pk).exists(), visible)
                    self.assertIs(_can_change_scoped_admin_obj(model, user, obj), change)
                    self.assertFalse(_can_delete_scoped_admin_obj(model, user, obj))
        self.client.force_login(self.superuser)
        for path in (
            reverse("admin:tasks_tasktemplate_changelist"),
            reverse("admin:tasks_tasktemplate_change", args=[template.pk]),
        ):
            self.assertContains(self.client.get(path), "入社手続き")


class TemplateItemTests(TemplateTestBase):
    def test_depth_is_limited_to_five(self):
        template = self.make_template()
        node = None
        for number in range(5):
            node = self.add(template, f"{number}段", parent=node)
        with self.assertRaises(ValidationError):
            self.add(template, "6段", parent=node)
        other = self.add(template, "別")
        self.add(template, "別の子", parent=other)
        fourth = TaskTemplateItem.objects.get(title="3段")
        with self.assertRaises(ValidationError):
            template_services.update_item(
                other.pk, operator=self.editor, title="別", parent_id=fourth.pk
            )

    def test_an_item_cannot_move_under_itself(self):
        template, root, first, *_ = self.sample()
        with self.assertRaises(ValidationError):
            template_services.update_item(
                root.pk, operator=self.editor, title="準備", parent_id=first.pk
            )

    def test_deleting_an_item_deletes_the_items_below(self):
        template, root, *_ = self.sample()
        _template, title, count = template_services.delete_item(root.pk, operator=self.editor)
        self.assertEqual((title, count), ("準備", 2))
        self.assertEqual(list(template.items.values_list("title", flat=True)), ["挨拶"])


class TemplateUseTests(TemplateTestBase):
    def test_creates_the_whole_tree(self):
        template, root, first, second, other = self.sample()
        _template, plan, tasks = self.use(template)
        self.assertEqual([task.title for task in tasks], ["準備", "机", "PC", "挨拶"])
        top, desk, pc, greet = [Task.objects.get(pk=task.pk) for task in tasks]
        self.assertEqual((top.task_list, top.owner, top.root_id), (self.task_list, self.editor, top.pk))
        self.assertEqual((desk.parent_id, desk.root_id, desk.task_list, desk.owner), (top.pk, top.pk, None, None))
        self.assertEqual((desk.sort_order, pc.sort_order), (1, 2))
        self.assertTrue(top.is_sequential)
        self.assertEqual(top.due_date, START)
        self.assertEqual(desk.due_date, datetime.date(2027, 4, 2))
        self.assertIsNone(pc.due_date)
        self.assertEqual(greet.due_date, datetime.date(2027, 4, 9))
        self.assertEqual(greet.created_by, self.editor)
        self.assertEqual(
            sorted(TaskUser.objects.values_list("task__title", "user__username")),
            [("PC", "s_editor2"), ("机", "s_editor2")],
        )
        log = ActionLog.objects.get(action="task_template_used")
        self.assertEqual(log.data["count"], 4)

    def test_inactive_and_blank_assignees_are_skipped(self):
        template, root, first, *_ = self.sample()
        get_user_model().objects.filter(pk=self.editor2.pk).update(is_active=False)
        plan = template_services.build_plan(template, self.task_list, START)
        self.assertEqual([row.assignee for row in plan.rows], [None, None, None, None])
        self.assertEqual([row.skipped is not None for row in plan.rows], [False, True, True, False])
        self.use(template)
        self.assertEqual(Task.objects.count(), 4)
        self.assertEqual(TaskUser.objects.count(), 0)

    def test_a_failure_in_the_middle_creates_nothing(self):
        template, *_ = self.sample()
        with mock.patch.object(TaskUser.objects, "bulk_create", side_effect=RuntimeError("失敗")):
            with self.assertRaises(RuntimeError):
                self.use(template)
        self.assertEqual(Task.objects.count(), 0)
        self.assertFalse(ActionLog.objects.filter(action="task_template_used").exists())

    def test_the_same_confirmation_creates_only_once(self):
        template, *_ = self.sample()
        token = uuid.uuid4()
        self.use(template, token=token)
        with self.assertRaises(template_services.AlreadyCreated):
            self.use(template, token=token)
        self.assertEqual(Task.objects.count(), 4)

    def test_a_change_after_the_confirmation_stops_the_creation(self):
        template, *_ = self.sample()
        version = template_services.build_plan(template, self.task_list, START).version
        self.add(template, "追加")
        with self.assertRaises(template_services.PlanChanged):
            self.use(template, version=version)
        self.assertEqual(Task.objects.count(), 0)

    def test_a_template_without_items_cannot_be_used(self):
        with self.assertRaises(ValidationError):
            self.use(self.make_template())


class TemplateViewTests(TemplateTestBase):
    def setUp(self):
        self.client.force_login(self.editor)

    def use_url(self, template):
        return url("template_use", pk=template.pk)

    def data(self, **changes):
        data = {"start_date": "2027-03-30", "task_list": str(self.task_list.pk)}
        data.update(changes)
        return data

    def test_register_add_items_and_edit_in_the_window(self):
        response = self.client.get(url("template_create"), **WINDOW)
        self.assertContains(response, 'data-window-input="create"')
        response = self.client.post(
            url("template_create"),
            {"title": "画面から", "task_list": str(self.task_list.pk), "description": ""},
            follow=True,
            **WINDOW,
        )
        self.assertContains(response, 'data-window-title="タスクテンプレートの詳細"')
        template = TaskTemplate.objects.get()
        create_url = url("template_item_create", pk=template.pk)
        response = self.client.get(create_url, **WINDOW)
        self.assertContains(response, "親の項目")
        response = self.client.post(
            create_url, {"title": "根", "parent": "", "due_offset_days": "2"}, follow=True, **WINDOW
        )
        self.assertContains(response, "2日後")
        root = template.items.get()
        response = self.client.get(f"{create_url}?parent={root.pk}", **WINDOW)
        self.assertContains(response, f'<option value="{root.pk}" selected')
        response = self.client.post(
            url("template_item_update", pk=root.pk),
            {"title": "根（直した）", "parent": "", "due_offset_days": ""},
            follow=True,
            **WINDOW,
        )
        self.assertContains(response, "根（直した）")
        response = self.client.post(
            url("template_update", pk=template.pk),
            {"title": "新しい名前", "task_list": str(self.task_list.pk), "description": "説明"},
            **WINDOW,
        )
        self.assertTrue(response.json()["ok"])
        response = self.client.get(url("template_detail", pk=template.pk))
        self.assertContains(response, "新しい名前")
        self.assertContains(response, f'id="itemDeleteModal-{root.pk}"')
        self.assertContains(response, 'id="eventDeleteModal"')

    def test_reorder_and_delete(self):
        template, root, first, second, other = self.sample()
        self.client.post(url("template_item_reorder", pk=second.pk), {"direction": "up"})
        tree = template_services.load_item_tree(template.pk)
        self.assertEqual([item.title for item, _ in tree.walk()], ["準備", "PC", "机", "挨拶"])
        self.client.post(url("template_item_delete", pk=root.pk))
        self.assertEqual(template.items.count(), 1)
        response = self.client.post(url("template_delete", pk=template.pk), **WINDOW)
        self.assertEqual(response.json(), {"ok": True})
        self.assertFalse(TaskTemplate.objects.exists())

    def test_list_shows_visible_templates_and_the_sidebar_link(self):
        self.make_template()
        response = self.client.get(url("template_list"))
        self.assertContains(response, "入社手続き")
        self.assertContains(response, "新規タスクテンプレート")
        self.assertContains(self.client.get(url("task_list")), url("template_list"))
        self.client.force_login(self.outsider)
        self.assertNotContains(self.client.get(url("template_list")), "入社手続き")
        # 機能の権限がない人には、画面もサイドバーのリンクも出さない
        self.editor2.groups.clear()
        self.client.force_login(self.editor2)
        self.assertEqual(self.client.get(url("template_list")).status_code, 403)

    def test_viewer_sees_but_cannot_change_and_outsider_sees_nothing(self):
        template, root, *_ = self.sample()
        self.client.force_login(self.viewer)
        response = self.client.get(url("template_detail", pk=template.pk))
        self.assertContains(response, "入社手続き")
        self.assertNotContains(response, "タスクテンプレートを編集")
        self.assertNotContains(response, "このタスクテンプレートからタスクを作る")
        self.assertNotContains(response, "eventDeleteModal")
        for path in (
            url("template_update", pk=template.pk),
            url("template_delete", pk=template.pk),
            url("template_item_create", pk=template.pk),
            url("template_item_delete", pk=root.pk),
            self.use_url(template),
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path).status_code, 403)
        self.client.force_login(self.outsider)
        for path in (url("template_detail", pk=template.pk), self.use_url(template)):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_confirm_then_create_and_mail_each_assignee_once(self):
        self.editor2.email = "editor2@example.com"
        self.editor2.save(update_fields=["email"])
        template, root, first, second, other = self.sample()
        template_services.update_item(
            other.pk, operator=self.editor, title="挨拶", assignee=self.editor
        )
        form = self.client.get(self.use_url(template), **WINDOW)
        self.assertContains(form, "作るタスクを確認する")
        response = self.client.post(self.use_url(template), self.data(notify="on"), **WINDOW)
        self.assertContains(response, "4件のタスクを作る")
        # 担当者は作る人（子の行も同じ）、参加者は項目の担当者
        self.assertContains(response, '<td data-label="担当者" style="white-space:nowrap;">s_editor</td>', count=4)
        self.assertContains(response, "2027-04-02")
        self.assertContains(response, "1人にメールを送ります")
        self.assertEqual(Task.objects.count(), 0)
        confirm = self.data(
            notify="on",
            confirm="1",
            token=str(response.context["token"]),
            version=response.context["plan"].version,
        )
        back = self.client.post(self.use_url(template), {**confirm, "back": "1"}, **WINDOW)
        self.assertContains(back, "作るタスクを確認する")
        self.assertEqual(Task.objects.count(), 0)
        done = self.client.post(self.use_url(template), confirm, **WINDOW)
        self.assertContains(done, "4件のタスクを作りました")
        self.assertEqual(Task.objects.count(), 4)
        self.assertEqual([message.to for message in mail.outbox], [["editor2@example.com"]])
        self.assertIn("（2件）", mail.outbox[0].subject)
        again = self.client.post(self.use_url(template), confirm, **WINDOW)
        self.assertContains(again, template_services.ALREADY_CREATED_MESSAGE)
        self.assertEqual(Task.objects.count(), 4)
        self.assertEqual(len(mail.outbox), 1)

    def test_create_from_the_page_goes_to_the_task_list(self):
        template, *_ = self.sample()
        response = self.client.post(self.use_url(template), self.data())
        response = self.client.post(
            self.use_url(template),
            self.data(
                confirm="1",
                token=str(response.context["token"]),
                version=response.context["plan"].version,
            ),
        )
        self.assertRedirects(response, f"{url('task_list')}?task_list={self.task_list.pk}")
        self.assertEqual(len(mail.outbox), 0)
