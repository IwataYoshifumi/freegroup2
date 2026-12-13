"""採番管理サービスの単体テスト（仕様書 §5.4 / §14-11）。"""

from datetime import date
from unittest.mock import patch

from django.db import IntegrityError
from django.test import TestCase
from django.utils import timezone

from quotations.models import CompanyProfile, DocumentNumberSequence, DocumentType
from quotations.services import issue_document_number


class DocumentNumberingTests(TestCase):
    def test_issue_sequence_format_increment_and_over_9999(self):
        target = date(2026, 12, 13)
        self.assertEqual(
            issue_document_number(DocumentType.QUOTATION, target_date=target),
            "Q-2026-0001",
        )
        self.assertEqual(
            issue_document_number(DocumentType.QUOTATION, target_date=target),
            "Q-2026-0002",
        )
        self.assertEqual(
            issue_document_number(DocumentType.INVOICE, target_date=target),
            "INV-2026-0001",
        )

        seq = DocumentNumberSequence.objects.get(
            doc_type=DocumentType.QUOTATION, year=2026
        )
        seq.last_number = 9999
        seq.save(update_fields=["last_number"])

        self.assertEqual(
            issue_document_number(DocumentType.QUOTATION, target_date=target),
            "Q-2026-10000",
        )

    def test_prefix_change_preserves_sequence_and_year_separation(self):
        self.assertEqual(
            issue_document_number(DocumentType.QUOTATION, target_date=date(2026, 1, 10)),
            "Q-2026-0001",
        )
        profile = CompanyProfile.load()
        profile.quotation_prefix = "EST"
        profile.save(update_fields=["quotation_prefix"])

        self.assertEqual(
            issue_document_number(DocumentType.QUOTATION, target_date=date(2026, 5, 1)),
            "EST-2026-0002",
        )
        self.assertEqual(
            issue_document_number(DocumentType.QUOTATION, target_date=date(2027, 1, 1)),
            "EST-2027-0001",
        )

    def test_uses_jst_localdate_when_target_date_omitted(self):
        fixed_utc = timezone.make_aware(
            timezone.datetime(2026, 12, 31, 16, 0, 0),
            timezone.get_fixed_timezone(0),
        )
        # UTC 2026-12-31 16:00 は JST 2027-01-01 01:00
        with patch("quotations.services.numbering.timezone.now", return_value=fixed_utc):
            self.assertEqual(
                issue_document_number(DocumentType.QUOTATION),
                "Q-2027-0001",
            )

    def test_concurrent_create_integrity_error_recovers_via_savepoint(self):
        """初回行作成が競合して IntegrityError になった場合も内側の savepoint で回復する。"""
        target = date(2028, 4, 1)
        DocumentNumberSequence.objects.create(
            doc_type=DocumentType.QUOTATION, year=2028, last_number=1
        )
        orig_filter = DocumentNumberSequence.objects.filter
        call_count = {"n": 0}

        def fake_filter(*args, **kwargs):
            qs = orig_filter(*args, **kwargs)
            call_count["n"] += 1
            if call_count["n"] == 1:
                orig_update = qs.update

                def return_zero_once(**ukwargs):
                    return 0

                qs.update = return_zero_once
            return qs

        with patch.object(
            DocumentNumberSequence.objects, "filter", side_effect=fake_filter
        ):
            num = issue_document_number(DocumentType.QUOTATION, target_date=target)

        self.assertEqual(num, "Q-2028-0002")
