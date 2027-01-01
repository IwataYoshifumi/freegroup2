"""完了・取り消しを同時に操作した場合（仕様書 §11.2・§16）。PostgreSQL の行ロックで確かめる。"""

import threading

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.test import TransactionTestCase

from actionlogs.models import ActionLog
from tasks import services, tree
from tasks.models import Task
from tasks.tests.base import TaskTestBase

User = get_user_model()


class ConcurrentCompletionTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("行ロックの確認は PostgreSQL で行う")
        self.admin_user = User.objects.create_superuser(username="tc_admin", email="", password="x")
        acl = TaskTestBase.make_acl("同時ACL", admins=[self.admin_user])
        task_list = TaskTestBase.make_task_list("同時タスクリスト", acl)
        self.root = services.create_task(operator=self.admin_user, title="親", task_list=task_list)
        self.child = services.create_task(
            operator=self.admin_user, title="子", parent_id=self.root.pk
        )

    def race(self, first, second):
        """first を transaction の中で実行し、確定する前に second を始める。

        second が first の確定を待っていたかと、second の結果・例外を返す。
        """
        first_done = threading.Event()
        second_done = threading.Event()
        errors = []
        result = {}

        def run_first():
            try:
                with transaction.atomic():
                    first()
                    first_done.set()
                    result["waited"] = not second_done.wait(1.5)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
                first_done.set()
            finally:
                connection.close()

        def run_second():
            try:
                first_done.wait(10)
                result["value"] = second()
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                second_done.set()
                connection.close()

        threads = [threading.Thread(target=run_first), threading.Thread(target=run_second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(errors, [])
        return result

    def complete(self, task):
        return services.complete_task(task.pk, operator=self.admin_user)

    def test_completing_the_parent_blocks_reopening_the_child(self):
        self.complete(self.child)
        result = self.race(
            lambda: self.complete(self.root),
            lambda: services.reopen_task(self.child.pk, operator=self.admin_user),
        )
        self.assertTrue(result["waited"])
        self.assertIsInstance(result["error"], ValidationError)
        self.assertIn(tree.PARENT_DONE_REOPEN_MESSAGE, result["error"].messages)
        self.assertIsNotNone(Task.objects.get(pk=self.child.pk).completed_at)

    def test_two_completions_record_once(self):
        result = self.race(lambda: self.complete(self.child), lambda: self.complete(self.child))
        self.assertTrue(result["waited"])
        self.assertFalse(result["value"])
        self.assertEqual(ActionLog.objects.filter(action="task_completed").count(), 1)
