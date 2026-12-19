"""PostgreSQL 専用の並行処理テスト（仕様書 §17 / §14）。

SQLite では行ロック（SELECT ... FOR UPDATE）による直列化検証ができないためスキップし、
PostgreSQL 環境（TransactionTestCase）でのみ実行する。
"""

from datetime import date
from decimal import Decimal
import threading
import time
import unittest
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.transaction import TransactionManagementError
from django.test import Client, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from attachments.models import Attachment
from companies.models import Company
from quotations.models import (
    BankAccount,
    BankAccountType,
    DocumentItemType,
    DocumentType,
    Invoice,
    InvoiceStatus,
    OrderChannel,
    Quotation,
    QuotationStatus,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.services import (
    add_invoice_item,
    add_quotation_item,
    cancel_invoice,
    create_invoice,
    create_quotation,
    finalize_invoice,
    finalize_quotation,
    issue_document_number,
    lose_quotation,
    mark_invoice_issued,
    mark_invoice_paid,
    regenerate_order_receipt_pdf,
    register_internal_quotation_order,
    register_web_quotation_order,
    reissue_invoice,
    revise_quotation,
    send_invoice_email,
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

    serialized_rollback = True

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

    def test_concurrent_web_and_internal_order_only_one_succeeds(self):
        """Web 発注と社内受注登録が同時に起きても、受注になるのは 1 回だけであること（§8.1）。"""
        quotation = create_quotation(
            self.user,
            company=self.company,
            title="同時受注テスト",
            issued_on=date(2026, 12, 13),
        )
        add_quotation_item(
            quotation,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        quotation = finalize_quotation(quotation.pk, self.user)

        barrier = threading.Barrier(2)
        successes: list[str] = []
        val_errors: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _web_worker():
            try:
                barrier.wait(timeout=10)
                register_web_quotation_order(
                    quotation.pk,
                    orderer_name="Web顧客",
                    orderer_email="web@example.jp",
                    order_ip="203.0.113.10",
                )
                with lock:
                    successes.append("web")
            except ValidationError as exc:
                with lock:
                    val_errors.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        def _internal_worker():
            try:
                barrier.wait(timeout=10)
                register_internal_quotation_order(
                    quotation.pk,
                    self.user,
                    order_channel=OrderChannel.FAX,
                    orderer_name="社内担当",
                )
                with lock:
                    successes.append("internal")
            except ValidationError as exc:
                with lock:
                    val_errors.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_web_worker)
        t2 = threading.Thread(target=_internal_worker)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(val_errors), 1)

    def test_concurrent_regenerate_order_receipt_creates_only_one(self):
        """発注受付記録 PDF の作り直しを並行実行しても 1 件しか作られないこと（§8.5）。"""
        quotation = create_quotation(
            self.user,
            company=self.company,
            title="同時受付記録再生成テスト",
            issued_on=date(2026, 12, 13),
        )
        add_quotation_item(
            quotation,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        quotation = finalize_quotation(quotation.pk, self.user)
        Quotation.objects.filter(pk=quotation.pk).update(
            status=QuotationStatus.WON,
            order_channel=OrderChannel.WEB,
            closed_at=timezone.now(),
            orderer_name="顧客",
            orderer_email="c@example.jp",
        )

        barrier = threading.Barrier(2)
        success_ids: list = []
        val_errors: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                att = regenerate_order_receipt_pdf(quotation.pk, self.user)
                with lock:
                    success_ids.append(att.pk)
            except ValidationError as exc:
                with lock:
                    val_errors.append(exc)
            except BaseException as exc:  # pragma: no cover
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
        self.assertEqual(len(success_ids), 1)
        self.assertEqual(len(val_errors), 1)
        self.assertEqual(
            Attachment.objects.filter(
                quotation=quotation,
                auto_generated_kind=Attachment.AutoGeneratedKind.ORDER_RECEIPT,
            ).count(),
            1,
        )

    def test_concurrent_public_web_confirm_posts_only_one_orders(self):
        """公開確認ページへの二重 POST が並行実行されても、受注は 1 回だけであること（§8.1 / §8.2）。"""
        quotation = create_quotation(
            self.user,
            company=self.company,
            title="公開同時送信テスト",
            issued_on=date(2026, 12, 13),
        )
        add_quotation_item(
            quotation,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("40000"),
            tax_category=self.tax10,
        )
        quotation = finalize_quotation(quotation.pk, self.user)
        confirm_url = reverse(
            "quotations:public_quotation_order_confirm",
            kwargs={"token": quotation.order_token},
        )

        barrier = threading.Barrier(2)
        status_codes: list[int] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _post_worker(idx: int):
            try:
                cli = Client()
                barrier.wait(timeout=10)
                resp = cli.post(
                    confirm_url,
                    {
                        "orderer_name": f"顧客{idx}",
                        "orderer_email": f"cust{idx}@example.jp",
                        "confirm_checked": "on",
                    },
                )
                with lock:
                    status_codes.append(resp.status_code)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    errors.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_post_worker, args=(1,))
        t2 = threading.Thread(target=_post_worker, args=(2,))
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(errors, [])
        self.assertEqual(sorted(status_codes), [200, 302])
        quotation.refresh_from_db()
        self.assertEqual(quotation.status, QuotationStatus.WON)

    def test_concurrent_issue_invoice_number_has_no_duplicates(self):
        """並行スレッドで請求番号を同時採番しても重複しないこと（§10.2 / §14-11）。"""
        worker_count = 6
        barrier = threading.Barrier(worker_count)
        results: list[str] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                num = issue_document_number(
                    DocumentType.INVOICE, target_date=date(2026, 12, 13)
                )
                with lock:
                    results.append(num)
            except BaseException as exc:  # pragma: no cover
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

    def test_concurrent_finalize_invoice_allows_only_one_success(self):
        """同一の下書き請求書を同時に確定しても 1 回だけ成功し、他方は状態エラーになること（§10.3 / §14-12）。"""
        bank = BankAccount.objects.create(
            bank_name="並行銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="9998888",
            account_holder="カ）並行テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.user,
            company=self.company,
            title="請求同時確定テスト",
            issued_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[bank],
        )
        add_invoice_item(
            inv,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="作業費",
            quantity=Decimal("1"),
            unit_price=Decimal("50000"),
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
                res = finalize_invoice(inv.pk, self.user)
                with lock:
                    successes.append(res.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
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
        self.assertEqual(successes, [InvoiceStatus.FINALIZED])
        self.assertEqual(len(rejected), 1)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.FINALIZED)

    def test_concurrent_reissue_invoice_allows_only_one_success(self):
        """同一の発行済請求書を同時に訂正再発行しても、再発行請求書は 1 件だけ作られること（§10.3 / §14-12）。"""
        bank = BankAccount.objects.create(
            bank_name="再発行銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="1112222",
            account_holder="カ）並行テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.user,
            company=self.company,
            title="同時再発行テスト",
            issued_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[bank],
        )
        add_invoice_item(
            inv,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("20000"),
            tax_category=self.tax10,
        )
        inv = finalize_invoice(inv.pk, self.user)
        Invoice.objects.filter(pk=inv.pk).update(
            status=InvoiceStatus.ISSUED, issued_at=timezone.now()
        )

        barrier = threading.Barrier(2)
        created_ids: list = []
        rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _worker():
            try:
                barrier.wait(timeout=10)
                new_inv = reissue_invoice(inv.pk, self.user)
                with lock:
                    created_ids.append(new_inv.pk)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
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
        self.assertEqual(len(created_ids), 1)
        self.assertEqual(len(rejected), 1)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.CANCELLED)
        self.assertEqual(inv.corrections.count(), 1)

    def test_concurrent_mark_paid_and_cancel_invoice_stays_consistent(self):
        """発行済請求書への同時「入金済にする」と「取消」で片方のみ成功し矛盾しないこと（§10.3 / §14-12）。"""
        bank = BankAccount.objects.create(
            bank_name="入金競合銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="3334444",
            account_holder="カ）並行テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.user,
            company=self.company,
            title="入金取消競合テスト",
            issued_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[bank],
        )
        add_invoice_item(
            inv,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="機器",
            quantity=Decimal("1"),
            unit_price=Decimal("25000"),
            tax_category=self.tax10,
        )
        inv = finalize_invoice(inv.pk, self.user)
        Invoice.objects.filter(pk=inv.pk).update(
            status=InvoiceStatus.ISSUED, issued_at=timezone.now()
        )

        barrier = threading.Barrier(2)
        successes: list[str] = []
        rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _pay():
            try:
                barrier.wait(timeout=10)
                res = mark_invoice_paid(inv.pk, self.user, paid_on=date(2026, 12, 20))
                with lock:
                    successes.append(res.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        def _cancel():
            try:
                barrier.wait(timeout=10)
                res = cancel_invoice(inv.pk, self.user, cancel_reason="競合取消")
                with lock:
                    successes.append(res.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_pay)
        t2 = threading.Thread(target=_cancel)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(rejected), 1)
        inv.refresh_from_db()
        self.assertIn(inv.status, {InvoiceStatus.PAID, InvoiceStatus.CANCELLED})

    def test_concurrent_send_invoice_email_rejects_duplicate_send(self):
        """請求書の同時メール送信で mail_sending_at により二重送信が拒否されること（§10.3 / §14）。"""
        bank = BankAccount.objects.create(
            bank_name="送信競合銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="4445555",
            account_holder="カ）送信テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.user,
            company=self.company,
            title="メール同時送信テスト",
            issued_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[bank],
        )
        add_invoice_item(
            inv,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="保守",
            quantity=Decimal("1"),
            unit_price=Decimal("15000"),
            tax_category=self.tax10,
        )
        inv = finalize_invoice(inv.pk, self.user)

        barrier = threading.Barrier(2)
        successes: list[str] = []
        rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _slow_send_mail(**kwargs):
            time.sleep(0.25)
            return True

        def _worker():
            try:
                barrier.wait(timeout=10)
                res = send_invoice_email(
                    inv.pk,
                    self.user,
                    to_email="dup@client.example.com",
                    subject="二重送信確認",
                    body="本文です。",
                )
                with lock:
                    successes.append(res.invoice.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        with patch(
            "quotations.services.invoice_mail.send_mail_safely",
            side_effect=_slow_send_mail,
        ):
            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(rejected), 1)
        inv.refresh_from_db()
        self.assertEqual(inv.status, InvoiceStatus.ISSUED)
        self.assertIsNone(inv.mail_sending_at)

    def test_concurrent_mark_invoice_issued_and_cancel_only_one_succeeds(self):
        """確定請求書への同時「発行済にする」と「取消」で片方のみ成功すること（§10.3 / §14）。"""
        bank = BankAccount.objects.create(
            bank_name="発行競合銀行",
            branch_name="本店",
            account_type=BankAccountType.ORDINARY,
            account_number="5556666",
            account_holder="カ）発行テスト",
            is_default=True,
            is_active=True,
        )
        inv = create_invoice(
            self.user,
            company=self.company,
            title="発行取消競合テスト",
            issued_on=date(2026, 12, 13),
            due_on=date(2027, 1, 31),
            bank_accounts=[bank],
        )
        add_invoice_item(
            inv,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="設定費",
            quantity=Decimal("1"),
            unit_price=Decimal("30000"),
            tax_category=self.tax10,
        )
        inv = finalize_invoice(inv.pk, self.user)

        barrier = threading.Barrier(2)
        successes: list[str] = []
        rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _issue():
            try:
                barrier.wait(timeout=10)
                res = mark_invoice_issued(inv.pk, self.user)
                with lock:
                    successes.append(res.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        def _cancel():
            try:
                barrier.wait(timeout=10)
                res = cancel_invoice(inv.pk, self.user)
                with lock:
                    successes.append(res.status)
            except ValidationError as exc:
                with lock:
                    rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_issue)
        t2 = threading.Thread(target=_cancel)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(rejected), 1)
        inv.refresh_from_db()
        self.assertIn(inv.status, {InvoiceStatus.ISSUED, InvoiceStatus.CANCELLED})

    def test_concurrent_deal_archive_vs_change_stage_lock_rechecks_archive(self):
        """案件のアーカイブとステージ変更の同時実行で、ロック後の再確認により矛盾が起きないこと。"""
        from django.contrib.auth.models import Permission
        from deals.models import Deal, Stage
        from deals.services import archive_deal, change_deal_stage

        change_deal_perm = Permission.objects.get(
            content_type__app_label="deals", codename="change_deal"
        )
        self.user.user_permissions.add(change_deal_perm)
        self.user = User.objects.get(pk=self.user.pk)

        deal = Deal.objects.create(
            name="並行アーカイブ案件",
            company=self.company,
            owner=self.user,
        )
        barrier = threading.Barrier(2)
        stage_ok: list[str] = []
        stage_rejected: list[ValidationError] = []
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _archive():
            try:
                barrier.wait(timeout=10)
                archive_deal(deal, self.user)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        def _change_stage():
            try:
                barrier.wait(timeout=10)
                updated = change_deal_stage(deal, Stage.NEGOTIATION, self.user)
                with lock:
                    stage_ok.append(updated.stage)
            except ValidationError as exc:
                with lock:
                    stage_rejected.append(exc)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_archive)
        t2 = threading.Thread(target=_change_stage)
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        deal.refresh_from_db()
        self.assertTrue(deal.is_archived)
        self.assertEqual(len(stage_ok) + len(stage_rejected), 1)

    def test_concurrent_revision_cancel_reverts_source_once(self):
        """2本の有効改訂版を同時に取消したとき、最後の1本が消えた時点で改訂元が1回だけ戻ること。"""
        from actionlogs.models import ActionLog
        from quotations.services.quotation_status import cancel_quotation

        src = create_quotation(
            self.user,
            title="改訂元並行復帰",
            company=self.company,
        )
        add_quotation_item(
            src,
            self.user,
            item_type=DocumentItemType.DETAIL,
            name="品目",
            quantity=Decimal("1"),
            unit_price=Decimal("10000"),
            tax_category=self.tax10,
        )
        src = finalize_quotation(src.pk, self.user)

        rev1 = Quotation.objects.create(
            deal=src.deal,
            number=src.number,
            branch_no=2,
            revised_from=src,
            company=src.company,
            person=src.person,
            title=src.title,
            issued_on=src.issued_on,
            status=QuotationStatus.FINALIZED,
            created_by=self.user,
            updated_by=self.user,
        )
        rev2 = Quotation.objects.create(
            deal=src.deal,
            number=src.number,
            branch_no=3,
            revised_from=src,
            company=src.company,
            person=src.person,
            title=src.title,
            issued_on=src.issued_on,
            status=QuotationStatus.FINALIZED,
            created_by=self.user,
            updated_by=self.user,
        )
        src.status = QuotationStatus.REVISED
        src.save(update_fields=["status"])

        barrier = threading.Barrier(2)
        unexpected: list[BaseException] = []
        lock = threading.Lock()

        def _cancel(q_pk):
            try:
                barrier.wait(timeout=10)
                cancel_quotation(q_pk, self.user)
            except BaseException as exc:  # pragma: no cover
                with lock:
                    unexpected.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=_cancel, args=(rev1.pk,))
        t2 = threading.Thread(target=_cancel, args=(rev2.pk,))
        t1.start()
        t2.start()
        t1.join(timeout=20)
        t2.join(timeout=20)

        self.assertEqual(unexpected, [])
        src.refresh_from_db()
        self.assertEqual(src.status, QuotationStatus.FINALIZED)
        self.assertEqual(
            ActionLog.objects.filter(
                action="quotation_revision_reverted", object_id=str(src.pk)
            ).count(),
            1,
        )
