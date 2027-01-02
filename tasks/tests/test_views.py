"""タスクの一覧・詳細・登録・変更の画面（仕様書 §13.2・§13.3）。"""

import datetime
import shutil
import tempfile

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from attachments.models import Attachment
from permissions.models import AclPermissionLevel
from tasks import services, tree
from tasks.models import Task, TaskListPreference
from tasks.tests.base import WINDOW, TaskTestBase, url

_MEDIA = tempfile.mkdtemp(prefix="fg2-task-test-")


def tearDownModule():
    shutil.rmtree(_MEDIA, ignore_errors=True)


class ViewTestBase(TaskTestBase):
    def setUp(self):
        self.client.force_login(self.editor)

    def titles(self, **params):
        response = self.client.get(url("task_list"), params)
        self.assertEqual(response.status_code, 200)
        return [row["task"].title for row in response.context["rows"]]

    def post_data(self, **changes):
        data = {
            "title": "画面から",
            "due_date": "",
            "memo": "",
            "attachment_memo": "",
        }
        data.update(changes)
        return data


class ListTests(ViewTestBase):
    def test_tree_order_filters_and_context_rows(self):
        root = self.make_task("根")
        child = self.make_task(
            "子", parent=root, due_date=datetime.date(2000, 1, 1), participants=[self.editor]
        )
        done = self.make_task("済み")
        services.complete_task(done.pk, operator=self.editor)
        self.assertEqual(self.titles(), ["根", "子"])
        self.assertEqual(self.titles(status="done"), ["済み"])
        response = self.client.get(url("task_list"), {"due": "overdue"})
        rows = response.context["rows"]
        self.assertEqual([r["task"].pk for r in rows], [root.pk, child.pk])
        self.assertEqual([r["is_context"] for r in rows], [True, False])
        self.assertTrue(rows[1]["overdue"])
        self.assertEqual(self.titles(mine="1"), ["根", "子"])
        self.client.force_login(self.editor2)
        self.assertEqual(self.titles(mine="1"), [])

    def test_unchecked_list_is_hidden_until_it_is_chosen(self):
        self.make_task("根")
        response = self.client.post(
            url("list_visibility"), {"task_list": str(self.task_list.pk), "shown": "0"}
        )
        self.assertEqual(response.json(), {"ok": True})
        self.assertTrue(
            TaskListPreference.objects.get(user=self.editor, task_list=self.task_list).is_hidden
        )
        self.assertEqual(self.titles(), [])
        self.assertEqual(self.titles(task_list=str(self.task_list.pk)), ["根"])
        response = self.client.get(url("task_list"))
        self.assertFalse(response.context["task_list_choices"][0]["checked"])

    def test_cannot_save_visibility_of_an_unreadable_list(self):
        self.client.force_login(self.outsider)
        response = self.client.post(
            url("list_visibility"), {"task_list": str(self.task_list.pk), "shown": "0"}
        )
        self.assertEqual(response.status_code, 404)

    def test_participant_sees_the_tree_and_others_do_not(self):
        root = self.make_task("根")
        self.make_task("子", parent=root, participants=[self.outsider])
        self.client.force_login(self.outsider)
        self.assertEqual(self.titles(), ["根", "子"])
        self.client.force_login(self.make_user("t_other"))
        self.assertEqual(self.titles(), [])

    def test_viewer_has_no_add_buttons(self):
        self.make_task("根")
        self.client.force_login(self.viewer)
        response = self.client.get(url("task_list"))
        self.assertFalse(response.context["can_create"])
        self.assertNotContains(response, url("task_create"))


class CreateAndEditTests(ViewTestBase):
    def test_create_from_the_window(self):
        response = self.client.get(url("task_create"), **WINDOW)
        self.assertContains(response, "タスクリスト")
        response = self.client.post(
            url("task_create"),
            self.post_data(
                task_list=str(self.task_list.pk), participants=[str(self.editor2.pk)]
            ),
            **WINDOW,
        )
        task = Task.objects.get()
        self.assertTrue(response.json()["ok"])
        self.assertIn(url("task_detail", task.pk), response.json()["fragment_url"])
        self.assertEqual(
            list(task.task_users.values_list("user_id", flat=True)), [self.editor2.pk]
        )
        # 「知らせる」をチェックしていなければ、送らない
        self.assertEqual(mail.outbox, [])

    def test_create_child_and_depth_message(self):
        node = self.make_task("1段目")
        response = self.client.get(url("task_create") + f"?parent={node.pk}")
        self.assertContains(response, "親タスク")
        response = self.client.post(
            url("task_create") + f"?parent={node.pk}", self.post_data(parent=str(node.pk))
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Task.objects.get(title="画面から").parent_id, node.pk)
        for level in range(2, Task.MAX_DEPTH + 1):
            node = self.make_task(f"{level}段目", parent=node)
        response = self.client.get(url("task_create") + f"?parent={node.pk}", **WINDOW)
        self.assertContains(response, tree.DEPTH_MESSAGE)

    def test_viewer_and_participant_cannot_open_the_forms(self):
        task = self.make_task("根", participants=[self.outsider])
        for user in (self.viewer, self.outsider):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url("task_update", task.pk)).status_code, 403)
            self.assertEqual(
                self.client.get(url("task_create") + f"?parent={task.pk}").status_code, 403
            )
        response = self.client.get(url("task_create"), **WINDOW)
        self.assertContains(response, "タスクを登録できるタスクリストがありません")

    def test_update_keeps_hidden_persons_and_moves_parent(self):
        hidden = self.make_hidden_person("秘密 花子")
        root = self.make_task("根")
        a = self.make_task("A", parent=root)
        b = self.make_task("B", parent=root)
        a.task_persons.create(person=hidden)
        response = self.client.get(url("task_update", a.pk))
        self.assertNotContains(response, "秘密 花子")
        response = self.client.post(
            url("task_update", a.pk), self.post_data(title="A2", parent=str(b.pk))
        )
        self.assertEqual(response.status_code, 302)
        a = self.fresh(a)
        self.assertEqual((a.title, a.parent_id), ("A2", b.pk))
        self.assertEqual(list(a.task_persons.values_list("person_id", flat=True)), [hidden.pk])

    def test_detail_in_window_and_page(self):
        hidden = self.make_hidden_person("秘密 花子")
        root = self.make_task("根", memo="メモの本文")
        root.task_persons.create(person=hidden)
        self.make_task("子", parent=root)
        for extra in ({}, WINDOW):
            response = self.client.get(url("task_detail", root.pk), **extra)
            self.assertContains(response, "メモの本文")
            self.assertContains(response, '<div class="app-muted">子のタスク1件が未完です</div>')
            self.assertNotContains(response, "秘密 花子")
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url("task_detail", root.pk)).status_code, 403)

    def test_person_search(self):
        self.make_person("検索 太郎")
        self.make_hidden_person("検索 花子")
        response = self.client.get(url("person_search"), {"q": "検索"})
        names = [row["name"] for row in response.json()["results"]]
        self.assertEqual(names, ["検索 太郎"])


class ActionTests(ViewTestBase):
    def test_complete_from_the_list_returns_to_the_row(self):
        task = self.make_task("根")
        back = url("task_list") + "?status=all"
        response = self.client.post(
            url("task_complete", task.pk), {"return_to": back, "anchor": f"task-{task.pk}"}
        )
        self.assertEqual(response.url, f"{back}#task-{task.pk}")
        self.assertTrue(self.fresh(task).is_completed)
        response = self.client.post(url("task_reopen", task.pk), **WINDOW)
        self.assertIn(url("task_detail", task.pk), response.url)
        self.assertFalse(self.fresh(task).is_completed)

    def test_outside_return_address_is_ignored(self):
        task = self.make_task("根")
        response = self.client.post(
            url("task_complete", task.pk), {"return_to": "https://example.com/x"}
        )
        self.assertNotIn("example.com", response.url)

    def test_change_list_and_owner(self):
        task = self.make_task("根")
        other = self.make_task_list("別のリスト", self.acl)
        self.client.post(url("task_change_list", task.pk), {"task_list": str(other.pk)})
        self.assertEqual(self.fresh(task).task_list_id, other.pk)
        self.client.post(url("task_change_owner", task.pk), {"new_owner": str(self.editor2.pk)})
        self.assertEqual(self.fresh(task).owner_id, self.editor2.pk)

    def test_change_list_shows_why_it_was_refused(self):
        task = self.make_task("根")
        other = self.make_task_list(
            "担当者がいないリスト",
            self.make_acl("よそACL", admins=[self.admin_user], editors=[self.editor2]),
        )
        self.client.force_login(self.editor2)
        message = "現在の担当者がこのタスクリストの編集者以上ではないため移せません。"
        for extra in ({}, WINDOW):
            response = self.client.post(
                url("task_change_list", task.pk),
                {"task_list": str(other.pk)},
                follow=True,
                **extra,
            )
            self.assertContains(response, message)
            self.assertEqual(self.fresh(task).task_list_id, self.task_list.pk)

    def test_delete_from_the_window(self):
        task = self.make_task("根")
        self.make_task("子", parent=task)
        self.client.force_login(self.editor2)
        self.assertEqual(self.client.post(url("task_delete", task.pk)).status_code, 403)
        self.client.force_login(self.editor)
        response = self.client.post(url("task_delete", task.pk), **WINDOW)
        self.assertEqual(response.json(), {"ok": True})
        self.assertFalse(Task.objects.exists())


@override_settings(PROTECTED_MEDIA_ROOT=_MEDIA)
class AttachmentTests(ViewTestBase):
    def upload(self, task, name="資料.txt"):
        return self.client.post(
            reverse("attachments:attachment_upload"),
            {"task_id": str(task.pk), "files": SimpleUploadedFile(name, b"hello")},
        )

    def test_upload_download_memo_and_delete(self):
        root = self.make_task("根")
        task = self.make_task("子", parent=root, participants=[self.outsider])
        self.upload(task)
        attachment = Attachment.objects.get()
        self.assertEqual(attachment.task_id, task.pk)
        download = reverse("attachments:attachment_download", args=[attachment.pk])
        # 参加者は見られるが、添付は足せない
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(download).status_code, 200)
        self.assertEqual(self.upload(task).status_code, 403)
        self.client.force_login(self.make_user("t_other"))
        self.assertEqual(self.client.get(download).status_code, 403)
        self.client.force_login(self.editor)
        self.client.post(
            reverse("attachments:attachment_update_memo", args=[attachment.pk]), {"memo": "追記"}
        )
        self.assertEqual(Attachment.objects.get().memo, "追記")
        self.client.post(reverse("attachments:attachment_delete", args=[attachment.pk]))
        self.assertFalse(Attachment.objects.exists())

    def test_files_chosen_at_registration(self):
        response = self.client.post(
            url("task_create"),
            self.post_data(
                task_list=str(self.task_list.pk), files=SimpleUploadedFile("a.txt", b"x")
            ),
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Attachment.objects.get().task_id, Task.objects.get().pk)


@override_settings(PROTECTED_MEDIA_ROOT=_MEDIA)
class UndoAndAttachmentScreenTests(ViewTestBase):
    """完了の「元に戻す」、添付の削除の確認、編集画面の添付の追加。"""

    def complete(self, task, **extra):
        return self.client.post(
            url("task_complete", task.pk),
            {"return_to": url("task_list"), "anchor": f"task-{task.pk}"},
            follow=True,
            **extra,
        )

    def test_completion_message_has_undo_that_reopens(self):
        task = self.make_task("根", participants=[self.outsider])
        reopen = f'action="{url("task_reopen", task.pk)}"'
        # 一覧：行は未完の絞り込みから消えるが、知らせから戻せる
        response = self.complete(task)
        self.assertEqual(response.context["rows"], [])
        self.assertContains(response, "元に戻す")
        self.assertContains(response, reopen)
        self.assertContains(response, f'name="anchor" value="task-{task.pk}"')
        response = self.client.post(
            url("task_reopen", task.pk), {"return_to": url("task_list")}, follow=True
        )
        self.assertFalse(self.fresh(task).is_completed)
        self.assertNotContains(response, "元に戻す")
        # ウインドウ：編集権限のない参加者にも出る
        self.client.force_login(self.outsider)
        response = self.client.post(url("task_complete", task.pk), follow=True, **WINDOW)
        self.assertContains(response, "元に戻す")
        self.assertContains(response, reopen)

    def test_undo_follows_the_rules_of_reopen(self):
        root = self.make_task("根")
        child = self.make_task("子", parent=root)
        self.complete(child)
        self.complete(root)
        response = self.client.post(url("task_reopen", child.pk), follow=True)
        self.assertContains(response, tree.PARENT_DONE_REOPEN_MESSAGE)
        self.assertTrue(self.fresh(child).is_completed)
        self.client.force_login(self.editor2)
        services.change_task_list(
            root.pk,
            operator=self.editor,
            task_list=self.make_task_list(
                "本人だけ", self.make_acl("本人だけACL", admins=[self.editor])
            ),
        )
        self.assertIn(
            self.client.post(url("task_reopen", root.pk)).status_code, (403, 404)
        )
        self.assertTrue(self.fresh(root).is_completed)

    def test_delete_is_confirmed_by_a_dialog_in_the_app(self):
        task = self.make_task("根", files=[SimpleUploadedFile("資料.txt", b"x")])
        attachment = Attachment.objects.get()
        for extra in ({}, WINDOW):
            response = self.client.get(url("task_detail", task.pk), **extra)
            self.assertContains(response, f'data-target="attachmentDeleteModal-{attachment.pk}"')
            self.assertContains(response, f'id="attachmentDeleteModal-{attachment.pk}"')
            self.assertContains(response, "添付ファイル「資料.txt」を削除します。")
            self.assertNotContains(response, "この添付ファイルを削除しますか")

    def test_files_can_be_added_from_the_edit_screen(self):
        task = self.make_task(
            "根", participants=[self.editor], files=[SimpleUploadedFile("前.txt", b"x")]
        )
        for extra in ({}, WINDOW):
            response = self.client.get(url("task_update", task.pk), **extra)
            self.assertContains(response, 'enctype="multipart/form-data"')
            self.assertContains(response, 'name="files"')
        data = self.post_data(title="根", participants=[str(self.editor.pk)], notify="on")
        data["files"] = SimpleUploadedFile("後.txt", b"y")
        data["attachment_memo"] = "追加分"
        response = self.client.post(url("task_update", task.pk), data, follow=True)
        self.assertContains(response, "添付ファイルの追加だけなので、メールは送りませんでした。")
        self.assertEqual(
            sorted(Attachment.objects.filter(task=task).values_list("original_filename", "memo")),
            [("前.txt", ""), ("後.txt", "追加分")],
        )
        self.assertEqual(len(mail.outbox), 0)
        # 使えない形式は、何も変えずに入力へ戻る
        data = self.post_data(title="変更", files=SimpleUploadedFile("x.exe", b"z"))
        response = self.client.post(url("task_update", task.pk), data)
        self.assertContains(response, "アップロードできません")
        self.assertEqual(self.fresh(task).title, "根")
        self.assertEqual(Attachment.objects.count(), 2)
