"""PostgreSQL 専用の AccessList 再計算・並行処理テスト（ACL設計方針 v1.29 §6.5）。

SQLite では行ロック（SELECT ... FOR UPDATE）による直列化検証ができないためスキップし、
PostgreSQL 環境（TransactionTestCase）でのみ実行する。
"""

import threading
import unittest

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TransactionTestCase

from accounts.models import CustomUser, Department
from permissions.models import (
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)
from permissions.services import AccessListService


@unittest.skipUnless(
    connection.vendor == "postgresql",
    "PostgreSQL 専用の並行処理テストのため SQLite ではスキップします。",
)
class AccessListPostgresConcurrencyTests(TransactionTestCase):
    """同一 AccessList に対する同時再計算で整合性が保たれることを検証する。"""

    # serialized_rollback は使わない。同じワーカーで先に別の TransactionTestCase が走ると
    # flush 後に作り直された content type と復元データが衝突する。必要なデータは setUp で作る。

    def setUp(self):
        self.owner = CustomUser.objects.create_user(username="pg_acl_owner", password="x")
        self.dept_a = Department.objects.create(name="PG営業部")
        self.dept_b = Department.objects.create(name="PG開発部")
        self.u1 = CustomUser.objects.create_user(
            username="pg_u1", password="x", department=self.dept_a
        )
        self.u2 = CustomUser.objects.create_user(
            username="pg_u2", password="x", department=self.dept_b
        )
        self.acl = AccessList.objects.create(name="PG並行ACL", created_by=self.owner)

        dept_ct = ContentType.objects.get_for_model(Department)
        ACLEntry.objects.create(
            access_list=self.acl,
            order=1,
            permission_level=AclPermissionLevel.ADMIN,
            is_all_users=False,
            target_content_type=dept_ct,
            target_object_id=str(self.dept_a.pk),
        )
        ACLEntry.objects.create(
            access_list=self.acl,
            order=2,
            permission_level=AclPermissionLevel.VIEWER,
            is_all_users=False,
            target_content_type=dept_ct,
            target_object_id=str(self.dept_b.pk),
        )

    def test_concurrent_rebuild_same_access_list_converges_cleanly(self):
        """同一 ACL を複数スレッドから同時に再計算しても例外なく逐次と同じ結果になること。"""
        worker_count = 6
        barrier = threading.Barrier(worker_count)
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                AccessListService.rebuild_for_access_list_id(self.acl.pk)
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                with lock:
                    errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=_worker) for _ in range(worker_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [])
        roles = dict(
            AccessListUserRole.objects.filter(access_list=self.acl).values_list(
                "user_id", "role"
            )
        )
        self.assertEqual(
            roles,
            {
                self.u1.pk: AclRole.ADMIN,
                self.u2.pk: AclRole.VIEWER,
            },
        )

    def test_concurrent_remove_two_admins_rejects_second_writer(self):
        """2人の管理者の行を同時に削除しても §4.2.1 行ロックにより最後の1人は削除拒否されること。"""
        user_ct = ContentType.objects.get_for_model(CustomUser)
        acl = AccessList.objects.create(name="同時削除防止ACL", created_by=self.owner)
        e_owner = ACLEntry.objects.create(
            access_list=acl,
            order=1,
            permission_level=AclPermissionLevel.ADMIN,
            is_all_users=False,
            target_content_type=user_ct,
            target_object_id=str(self.owner.pk),
        )
        e_u1 = ACLEntry.objects.create(
            access_list=acl,
            order=2,
            permission_level=AclPermissionLevel.ADMIN,
            is_all_users=False,
            target_content_type=user_ct,
            target_object_id=str(self.u1.pk),
        )

        barrier = threading.Barrier(2)
        results: list[str] = []
        unexpected_errors: list[BaseException] = []
        lock = threading.Lock()

        def _delete_entry(entry_id):
            try:
                barrier.wait(timeout=10)
                AccessListService.delete_acl_entry(entry_id, operator=self.owner)
                with lock:
                    results.append("ok")
            except ValidationError:
                with lock:
                    results.append("validation_error")
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                with lock:
                    unexpected_errors.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_delete_entry, args=(e_owner.pk,))
        t2 = threading.Thread(target=_delete_entry, args=(e_u1.pk,))
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)

        self.assertEqual(unexpected_errors, [])
        self.assertEqual(sorted(results), ["ok", "validation_error"])
        remaining_admins = AccessListUserRole.objects.filter(
            access_list=acl, role=AclRole.ADMIN
        ).count()
        self.assertEqual(remaining_admins, 1)
