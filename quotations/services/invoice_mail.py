"""請求書メール送付・自動発行済遷移・活動記録のサービス（仕様書 §10.3 / §6.5 / §12.1 / §14）。"""

from dataclasses import dataclass
from datetime import timedelta
import logging
import os

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from activities.models import Activity
from common.mail import send_mail_safely
from config.constants import MAILING_SITE_URL
from quotations.currencies import format_currency_amount
from quotations.models import CompanyProfile, Invoice, InvoiceStatus
from quotations.permissions import can_finalize_invoice
from quotations.services.pdf import (
    build_invoice_pdf_filename,
    get_canonical_invoice_pdf_attachment,
)

logger = logging.getLogger(__name__)

MAIL_SENDING_LOCK_TIMEOUT = timedelta(minutes=5)


@dataclass(frozen=True)
class InvoiceSendResult:
    """請求書メール送付の結果。"""

    invoice: Invoice
    activity: Activity | None
    activity_error: bool
    status_changed_concurrently: bool
    is_resend: bool


def build_invoice_detail_url_text(invoice: Invoice) -> str:
    """請求書詳細画面の URL を組み立てる（送付後の活動メモ用、§10.3）。"""
    base_url = (
        getattr(settings, "SITE_URL", "")
        or os.getenv("SITE_URL", "")
        or MAILING_SITE_URL
    ).rstrip("/")
    path = reverse("quotations:invoice_detail", kwargs={"pk": invoice.pk})
    return f"{base_url}{path}" if base_url else path


def resolve_invoice_recipient_email(invoice: Invoice) -> str:
    """請求書の請求先担当者から宛先メールアドレスの初期値を返す（§10.3 / §6.5）。"""
    if invoice.person_id is None:
        return ""
    person = invoice.person
    contact = person.primary_contact or person.effective_contact
    if contact is None:
        return ""
    return (contact.email or "").strip()


def build_invoice_email_defaults(invoice: Invoice) -> dict[str, str]:
    """請求書送付メールの初期宛先・件名・本文をテンプレートから組み立てる（§10.3 / §6.5）。

    - 社内メモ（invoice.memo）や原価情報は一切含めない。
    - 請求書には公開確認ページがないため公開 URL は含めない。
    """
    profile = CompanyProfile.load()
    to_email = resolve_invoice_recipient_email(invoice)
    subject = f"ご請求書送付のご案内（{invoice.display_number}：{invoice.title}）"

    recipient_line = " ".join(
        part
        for part in (
            (invoice.recipient_name or invoice.display_recipient or "").strip(),
            (invoice.recipient_title or "").strip(),
        )
        if part
    )
    if (
        invoice.company_id is not None
        and invoice.person_id is not None
        and invoice.person.display_name
    ):
        person_line = f"{invoice.person.display_name} 様"
    else:
        person_line = ""

    total_val = (
        invoice.total if invoice.total is not None else invoice.calculate_totals().total
    )
    total_str = format_currency_amount(total_val, invoice.currency)
    due_str = f"{invoice.due_on.year}年{invoice.due_on.month}月{invoice.due_on.day}日"

    lines: list[str] = []
    if recipient_line:
        lines.append(recipient_line)
    if person_line:
        lines.append(person_line)
    if lines:
        lines.append("")

    lines.extend(
        [
            "いつも大変お世話になっております。",
            "",
            "下記の請求書を添付にてお送りいたします。内容をご確認くださいますようお願い申し上げます。",
            "",
            f"請求番号：{invoice.display_number}",
            f"件名：{invoice.title}",
            f"ご請求金額（税込）：{total_str}",
            f"お支払期限：{due_str}",
        ]
    )

    sig = (profile.email_signature or "").strip()
    if sig:
        lines.append("")
        lines.append(sig)

    return {
        "to_email": to_email,
        "subject": subject,
        "body": "\n".join(lines),
    }


def _read_canonical_invoice_pdf_bytes(invoice: Invoice) -> tuple[str, bytes]:
    """「正」の確定請求書 PDF 添付を取得してバイト列を返す（§10.3 / §12.2）。"""
    att = get_canonical_invoice_pdf_attachment(invoice)
    if att is None:
        raise ValidationError(
            "確定時の請求書PDFが見つかりません。確定を取り消して再度確定するか、添付を確認してください。"
        )
    filename = (att.original_filename or "").strip() or build_invoice_pdf_filename(invoice)
    try:
        with att.file.open("rb") as fp:
            pdf_bytes = fp.read()
    except Exception as exc:
        logger.exception(
            "確定時請求書PDFの読み込みに失敗しました: invoice_id=%s attachment_id=%s exception_type=%s",
            invoice.pk,
            att.pk,
            type(exc).__name__,
        )
        raise ValidationError(
            "確定時の請求書PDFを読み込めませんでした。時間をおいて再度お試しください。"
        ) from exc
    if not pdf_bytes:
        raise ValidationError("確定時の請求書PDFが空のため送信できません。")
    return filename, pdf_bytes


def send_invoice_email(
    invoice_or_id,
    user,
    *,
    to_email: str,
    subject: str,
    body: str,
) -> InvoiceSendResult:
    """請求書を同期メール送信し、確定状態なら発行済へ更新して活動を記録する（§10.3 / §6.5 / §14）。

    - DB 接続を占有しないため、送信前の印付け・送信後の状態確定を別々の短いトランザクションで行う。
    - 呼び出し側のビューは transaction.non_atomic_requests にする。
    """
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    clean_to = (to_email or "").strip()
    clean_subject = (subject or "").strip()
    clean_body = (body or "").strip()
    if not clean_to:
        raise ValidationError("宛先メールアドレスを入力してください。")
    validate_email(clean_to)
    if not clean_subject:
        raise ValidationError("件名を入力してください。")
    if not clean_body:
        raise ValidationError("本文を入力してください。")

    # 1. 送付前の検証と送付中の印（mail_sending_at）の取得
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書をメール送付する権限がありません。")
        if invoice.status not in (InvoiceStatus.FINALIZED, InvoiceStatus.ISSUED):
            raise ValidationError("確定または発行済の請求書のみメール送付できます。")

        now = timezone.now()
        if (
            invoice.mail_sending_at is not None
            and (now - invoice.mail_sending_at) < MAIL_SENDING_LOCK_TIMEOUT
        ):
            raise ValidationError(
                "現在メールを送信中です。二重送信を防ぐため、しばらくお待ちください。"
            )

        pdf_filename, pdf_bytes = _read_canonical_invoice_pdf_bytes(invoice)
        initial_status = invoice.status
        is_resend = initial_status == InvoiceStatus.ISSUED
        lock_time = now

        invoice.mail_sending_at = lock_time
        invoice.save(update_fields=["mail_sending_at", "updated_at"])

    # 2. トランザクション外で同期メール送信し、必ず印を解除する
    sent = False
    status_changed_concurrently = False
    transitioned_to_issued = False
    try:
        sent = send_mail_safely(
            to=clean_to,
            subject=clean_subject,
            body=clean_body,
            attachments=[(pdf_filename, pdf_bytes, "application/pdf")],
        )
    except Exception:
        logger.exception("請求書メール送信中に予期せぬ例外が発生しました: invoice_id=%s", inv_id)
        sent = False
    finally:
        with transaction.atomic():
            invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
            update_fields = ["updated_at"]
            if invoice.mail_sending_at == lock_time or sent:
                invoice.mail_sending_at = None
                update_fields.append("mail_sending_at")

            if sent:
                invoice.updated_by = user
                update_fields.append("updated_by")
                if (
                    initial_status == InvoiceStatus.FINALIZED
                    and invoice.status == InvoiceStatus.FINALIZED
                ):
                    invoice.status = InvoiceStatus.ISSUED
                    invoice.issued_at = timezone.now()
                    update_fields.extend(["status", "issued_at"])
                    transitioned_to_issued = True
                elif invoice.status != initial_status:
                    status_changed_concurrently = True

            invoice.save(update_fields=update_fields)

            if sent:
                ActionLog.record(
                    user=user,
                    action="invoice_sent",
                    content_object=invoice,
                    object_repr=invoice.display_number,
                    data={
                        "status": invoice.status,
                        "is_resend": is_resend,
                        "status_changed_concurrently": status_changed_concurrently,
                    },
                )
                if transitioned_to_issued:
                    ActionLog.record(
                        user=user,
                        action="invoice_issued",
                        content_object=invoice,
                        object_repr=invoice.display_number,
                        data={
                            "from_status": InvoiceStatus.FINALIZED,
                            "to_status": InvoiceStatus.ISSUED,
                            "method": "mail",
                        },
                    )

    if not sent:
        logger.error(
            "請求書メールの送付に失敗しました: invoice_id=%s",
            invoice.pk,
        )
        raise ValidationError(
            "メールの送信に失敗しました。送信設定や宛先メールアドレスをご確認のうえ、再度お試しください。"
        )

    # 3. 送信成功後の活動記録（失敗しても状態更新は戻さずエラーログに残す、§10.3 / §12.1）
    created_activity: Activity | None = None
    activity_error = False
    try:
        detail_url = build_invoice_detail_url_text(invoice)
        act_memo = "\n".join(
            [
                f"件名：{invoice.title}",
                f"請求書詳細：{detail_url}",
            ]
        )
        act = Activity(
            deal=invoice.deal,
            quotation=None,
            activity_type=Activity.ActivityType.EMAIL,
            direction=Activity.Direction.OUTGOING,
            occurred_at=timezone.now(),
            user=user,
            created_by=user,
            title=f"請求書送付 {invoice.display_number}",
            memo=act_memo,
        )
        act.full_clean()
        act.save()
        created_activity = act
    except Exception as act_exc:
        activity_error = True
        logger.exception(
            "請求書メール送信後の活動記録作成に失敗しました: invoice_id=%s exception_type=%s",
            invoice.pk,
            type(act_exc).__name__,
        )

    return InvoiceSendResult(
        invoice=invoice,
        activity=created_activity,
        activity_error=activity_error,
        status_changed_concurrently=status_changed_concurrently,
        is_resend=is_resend,
    )
