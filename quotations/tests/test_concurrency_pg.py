"""PostgreSQL 専用の並行処理テスト（仕様書 §17 / §14）。

SQLite では行ロック（SELECT ... FOR UPDATE）による直列化検証ができないためスキップし、
PostgreSQL 環境（TransactionTestCase）でのみ実行する。
"""

from datetime import date
from decimal import Decimal
import threading
import unittest

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.transaction import TransactionManagementError
from django.test import TransactionTestCase

from companies.models import Company
from quotations.models import (
    DocumentItemType,
    DocumentType,
    Quotation,
    QuotationStatus,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    add_quotation_item,
    create_quotation,
    finalize_quotation,
    issue_document_number,
    lose_quotation,
    revise_quotation,
)

User = get_user_model()


def _ensure_default_tax_category() -> TaxCategory:
    tax = TaxCategory.objects.filter(is_default=True, is_active=True).first()
    if tax is not None:
        return tax
    return TaxCategory.objects.create(
        name="標準税率10%",
        kind=TaxCategoryKind.TAXABLE,
        rate=Decimal("10.00"),
        print_label="10%",
        is_default=True,
        is_reduced=False,
        sort_order=1,
        is_active=True,
    )


@unittest.skipUnless(
    connection.vendor == "postgresql",
    "PostgreSQL 専用の並行処理テストのため SQLite ではスキップします。",
)
class QuotationPostgresConcurrencyTests(TransactionTestCase):
    """採番重複・同時確定・改訂枝番競合・ロック順序・atomic 外拒否の並行テスト。"""

    def setUp(self):
        self.user = User.objects.create_user(username="pg_conc_user", password="pw")
        doc_admin_group, _ = Group.objects.get_or_create(name="document_admin")
        self.user.groups.add(doc_admin_group)
        self.company = Company.objects.create(organization="並行テスト株式会社")
        self.tax10 = _ensure_default_tax_category()

    def test_concurrent_issue_document_number_has_no_duplicates(self):
        """並行スレッドで同時に採番しても番号が重複しないこと。"""
        worker_count = 6
        barrier = threading.Barrier(worker_count)
        results: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                num = issue_document_number(
                    DocumentType.QUOTATION, target_date=date(2026, 12, 13)
                )
                with lock:
                    results.append(num)
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                with lock:
                    errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=_worker) for _ in range(worker_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), worker_count)
        self.assertEqual(len(set(results)), worker_count)

    def test_concurrent_finalize_quotation_allows_only_one_success(self):
        """同一の下書き見積書を同時に確定しても 1 回だけ成功し、もう片方は状態エラーになること。"""
        quotation = create_quotation(
            self.user,
            company=self.company,
            title="同時確定テスト",
            issued_on=date(2026, 12, 13),
        )
        add_quotation_item(
            quotation,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="ライセンス",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )

        barrier = threading.Barrier(2)
        successes: list[str] = []
        rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                q = finalize_quotation(quotation.pk, self.user)
                with lock:
                    successes.append(q.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        self.assertEqual(successes, [QuotationStatus.FINALIZED])
        self.assertEqual(len(rejected), 1)
        quotation.refresh_from_db()
        self.assertEqual(quotation.status, QuotationStatus.FINALIZED)

    def test_concurrent_revise_quotation_creates_single_branch_draft_without_collision(
        self,
    ):
        """同一の確定済み見積書を同時に改訂しても枝番 2 の下書きは 1 件だけ作られること。"""
        quotation = create_quotation(
            self.user,
            company=self.company,
            title="改訂競合テスト",
            issued_on=date(2026, 12, 13),
        )
        add_quotation_item(
            quotation,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="ライセンス",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        quotation = finalize_quotation(quotation.pk, self.user)

        barrier = threading.Barrier(2)
        created_branches: list[int] = []
        rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                rev = revise_quotation(quotation.pk, self.user)
                with lock:
                    created_branches.append(rev.branch_no)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        self.assertEqual(created_branches, [2])
        self.assertEqual(len(rejected), 1)
        self.assertEqual(
            Quotation.objects.filter(number=quotation.number).count(),
            2,
        )

    def test_concurrent_finalize_revision_and_lose_source_keeps_lock_order_and_consistency(
        self,
    ):
        """改訂の確定（新→元のロック順序）と元の失注が同時でも矛盾しないこと。"""
        source = create_quotation(
            self.user,
            company=self.company,
            title="ロック順序テスト",
            issued_on=date(2026, 12, 13),
        )
        add_quotation_item(
            source,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="作業費",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        source = finalize_quotation(source.pk, self.user)
        revision = revise_quotation(source.pk, self.user)

        barrier = threading.Barrier(2)
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _finalize_rev():
            try:
                barrier.wait(timeout=10)
                finalize_quotation(revision.pk, self.user)
            except ValidationError:
                pass
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        def _lose_src():
            try:
                barrier.wait(timeout=10)
                lose_quotation(source.pk, self.user, lost_reason="競合失注")
            except ValidationError:
                pass
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_finalize_rev)
        t2 = threading.Thread(target=_lose_src)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        source.refresh_from_db()
        revision.refresh_from_db()
        # 「新確定・元改訂済」か「新下書き・元失注」のどちらかの整合状態になる
        self.assertIn(
            (revision.status, source.status),
            {
                (QuotationStatus.FINALIZED, QuotationStatus.REVISED),
                (QuotationStatus.DRAFT, QuotationStatus.LOST),
            },
        )

    def test_select_for_update_outside_atomic_raises_error(self):
        """transaction.atomic() の外では行ロックが効かず TransactionManagementError になること。"""
        quotation = create_quotation(
            self.user,
            company=self.company,
            title="atomic外ロック確認",
            issued_on=date(2026, 12, 13),
        )
        with self.assertRaises(TransactionManagementError):
            Quotation.objects.select_for_update(of=("self",)).get(pk=quotation.pk)
