"""帳票番号の採番サービス（仕様書 §5.4 / §14-11 / 付録A.11）。"""

from datetime import date

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from quotations.models.choices import DocumentType
from quotations.models.company_profile import CompanyProfile
from quotations.models.numbering import DocumentNumberSequence


def _get_prefix(profile: CompanyProfile, doc_type: str) -> str:
    if doc_type == DocumentType.QUOTATION:
        return (profile.quotation_prefix or "Q").strip() or "Q"
    if doc_type == DocumentType.INVOICE:
        return (profile.invoice_prefix or "INV").strip() or "INV"
    raise ValueError(f"未対応の帳票種別です: {doc_type!r}")


def format_document_number(prefix: str, year: int, seq: int) -> str:
    """接頭辞-年-4桁以上の連番 形式でフォーマットする（9999超は桁拡張）。"""
    return f"{prefix}-{year}-{seq:04d}"


def issue_document_number(doc_type: str, target_date: date | None = None) -> str:
    """DB 側の加算式（F 式）と内側のセーブポイントで次の帳票番号を発番する（§5.4）。"""
    if doc_type not in (DocumentType.QUOTATION, DocumentType.INVOICE):
        raise ValueError(f"未対応の帳票種別です: {doc_type!r}")

    jst_date = target_date if target_date is not None else timezone.localdate()
    year = jst_date.year
    profile = CompanyProfile.load()
    prefix = _get_prefix(profile, doc_type)

    with transaction.atomic():
        updated = DocumentNumberSequence.objects.filter(
            doc_type=doc_type,
            year=year,
        ).update(last_number=F("last_number") + 1)

        if updated == 0:
            try:
                with transaction.atomic():
                    seq_obj = DocumentNumberSequence.objects.create(
                        doc_type=doc_type,
                        year=year,
                        last_number=1,
                    )
                    next_number = seq_obj.last_number
                    return format_document_number(prefix, year, next_number)
            except IntegrityError:
                DocumentNumberSequence.objects.filter(
                    doc_type=doc_type,
                    year=year,
                ).update(last_number=F("last_number") + 1)

        next_number = (
            DocumentNumberSequence.objects.filter(doc_type=doc_type, year=year)
            .values_list("last_number", flat=True)
            .get()
        )
        return format_document_number(prefix, year, next_number)
