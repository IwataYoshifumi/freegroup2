"""見積書のメール送付サービス（同期送付・二重クリック防止・活動記録・操作ログ、§6.5 / §12.1 / §15.2）。"""

from dataclasses import dataclass
from datetime import timedelta
import logging
import os

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from activities.models import Activity
from common.mail import send_mail_safely
from config.constants import MAILING_SITE_URL
from quotations.models import CompanyProfile, Quotation, QuotationStatus
from quotations.permissions import can_finalize_quotation
from quotations.services.pdf import (
    build_quotation_pdf_filename,
    get_canonical_quotation_pdf_attachment,
)

logger = logging.getLogger(__name__)

MAIL_SENDING_LOCK_TIMEOUT = timedelta(minutes=5)


@dataclass(frozen=True)
class QuotationSendResult:
    """見積書メール送付の結果。"""

    quotation: Quotation
    activity: Activity | None
    activity_error: bool
    status_changed_concurrently: bool
    is_resend: bool


def build_quotation_public_order_url_text(quotation: Quotation | None) -> str:
    """発注確認ページの案内文（URL）を組み立てる（§6.5 / §8.2）。

    トークンがあり、確定または提出済みの見積書のみ URL を返す。
    """
    if quotation is None:
        return ""
    token = (quotation.order_token or "").strip()
    if not token or quotation.status not in (
        QuotationStatus.FINALIZED,
        QuotationStatus.SUBMITTED,
    ):
        return ""
    base_url = (
        getattr(settings, "SITE_URL", "")
        or os.getenv("SITE_URL", "")
        or MAILING_SITE_URL
    ).rstrip("/")
    path = reverse("quotations:public_quotation_detail", kwargs={"token": token})
    return f"発注確認ページ（Web 発注・PDF ダウンロード）：\n{base_url}{path}"


def resolve_quotation_recipient_email(quotation: Quotation) -> str:
    """見積書の相手先担当者から宛先メールアドレスの初期値を返す（§6.5 / §15.2）。"""
    if quotation.person_id is None:
        return ""
    person = quotation.person
    contact = person.primary_contact or person.effective_contact
    if contact is None:
        return ""
    return (contact.email or "").strip()


def build_quotation_email_defaults(quotation: Quotation) -> dict[str, str]:
    """見積書送付メールの初期宛先・件名・本文をテンプレートから組み立てる（§6.5 / §15.2）。"""
    profile = CompanyProfile.load()
    to_email = resolve_quotation_recipient_email(quotation)
    subject = f"お見積書送付のご案内（{quotation.display_number}：{quotation.title}）"

    recipient_line = " ".join(
        part
        for part in (
            (quotation.recipient_name or quotation.display_recipient or "").strip(),
            (quotation.recipient_title or "").strip(),
        )
        if part
    )
    valid_until_str = (
        quotation.valid_until.strftime("%Y年%m月%d日")
        if quotation.valid_until
        else "記載なし"
    )
    total_str = quotation.formatted_total

    lines = []
    if recipient_line:
        lines.append(recipient_line)
        lines.append("")
    lines.extend(
        [
            "平素より大変お世話になっております。",
            "下記の通りお見積書を送付いたしますので、添付のPDFをご確認くださいますようお願いいたします。",
            "",
            f"見積番号：{quotation.display_number}",
            f"件名：{quotation.title}",
            f"お見積金額（税込）：{total_str}",
            f"有効期限：{valid_until_str}",
        ]
    )

    public_url_section = build_quotation_public_order_url_text(quotation).strip()
    if public_url_section:
        lines.append("")
        lines.append(public_url_section)

    signature = (profile.email_signature or "").strip()
    if signature:
        lines.append("")
        lines.append("--")
        lines.append(signature)

    return {
        "to_email": to_email,
        "subject": subject,
        "body": "\n".join(lines),
    }


def _resolve_activity_performer(quotation: Quotation, acting_user):
    """自動作成する活動の実施者を「案件オーナー → 見積作成者 → 操作者」の順で解決する（§6.5）。"""
    if quotation.deal_id is not None and quotation.deal.owner_id is not None:
        return quotation.deal.owner
    if quotation.created_by_id is not None:
        return quotation.created_by
    return acting_user


def send_quotation_email(
    quotation_or_id,
    user,
    *,
    to_email: str,
    subject: str,
    body: str,
) -> QuotationSendResult:
    """見積書メールを同期送付し、状態更新・活動記録・操作ログを行う（§6.5 / §14-14 / 付録A.10）。

    注意:
      - 呼び出し元のビューは transaction.non_atomic_requests にし、
        関数内の短いトランザクション2回で送付中の印（mail_sending_at）を制御する。
      - 送付自体はトランザクションの外で同期実行する。
      - 送信後の活動作成が失敗しても状態更新は戻さず、エラーログに例外の種類を記録する。
    """
    clean_to = (to_email or "").strip()
    clean_subject = (subject or "").strip()
    clean_body = (body or "").strip()
    if not clean_to:
        raise ValidationError("宛先メールアドレスを入力してください。")
    if not clean_subject:
        raise ValidationError("件名を入力してください。")
    if not clean_body:
        raise ValidationError("本文を入力してください。")

    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    # 1. 短トランザクション：排他取得＋二重防止の印（mail_sending_at）を立てて確定する
    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書をメールで送付する権限がありません。")
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            raise ValidationError("確定済みまたは提出済みの見積書のみメール送付できます。")

        now = timezone.now()
        if (
            quotation.mail_sending_at is not None
            and quotation.mail_sending_at >= now - MAIL_SENDING_LOCK_TIMEOUT
        ):
            raise ValidationError(
                "現在メールを送付中です。送信完了までしばらくお待ちください。"
            )

        canonical_att = get_canonical_quotation_pdf_attachment(quotation)
        if (
            canonical_att is None
            or not canonical_att.file
            or not canonical_att.file.storage.exists(canonical_att.file.name)
        ):
            raise ValidationError(
                "確定済みの見積書PDFが見つからないため送付できません。管理者にお問い合わせください。"
            )
        with canonical_att.file.open("rb") as fp:
            pdf_bytes = fp.read()
        pdf_filename = build_quotation_pdf_filename(quotation)

        initial_status = quotation.status
        is_resend = initial_status == QuotationStatus.SUBMITTED

        quotation.mail_sending_at = now
        quotation.save(update_fields=["mail_sending_at"])

    # 2. トランザクション外で同期メール送信し、成功・失敗を問わず再ロックして印を解除する
    sent = False
    try:
        sent = send_mail_safely(
            to=clean_to,
            subject=clean_subject,
            body=clean_body,
            attachments=[(pdf_filename, pdf_bytes, "application/pdf")],
        )
    except Exception as mail_exc:
        logger.error(
            "見積書メール送信中に予期しない例外が発生しました: quotation_id=%s exception_type=%s",
            q_id,
            type(mail_exc).__name__,
        )
        sent = False
    finally:
        status_changed_concurrently = False
        transitioned_to_submitted = False
        with transaction.atomic():
            quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
            quotation.mail_sending_at = None

            if not sent:
                quotation.save(update_fields=["mail_sending_at"])
            else:
                status_changed_concurrently = quotation.status != initial_status
                transitioned_to_submitted = (
                    not status_changed_concurrently
                    and initial_status == QuotationStatus.FINALIZED
                )
                if transitioned_to_submitted:
                    quotation.status = QuotationStatus.SUBMITTED
                    quotation.submitted_at = timezone.now()
                    quotation.updated_by = user
                    quotation.save(
                        update_fields=[
                            "mail_sending_at",
                            "status",
                            "submitted_at",
                            "updated_by",
                            "updated_at",
                        ]
                    )
                else:
                    quotation.updated_by = user
                    quotation.save(
                        update_fields=["mail_sending_at", "updated_by", "updated_at"]
                    )

                ActionLog.record(
                    user=user,
                    action="quotation_sent",
                    content_object=quotation,
                    object_repr=quotation.display_number,
                    data={
                        "status": quotation.status,
                        "resend": is_resend,
                        "concurrent_status_change": status_changed_concurrently,
                    },
                )
                if transitioned_to_submitted:
                    ActionLog.record(
                        user=user,
                        action="quotation_submitted",
                        content_object=quotation,
                        object_repr=quotation.display_number,
                        data={
                            "from_status": QuotationStatus.FINALIZED,
                            "to_status": QuotationStatus.SUBMITTED,
                            "via": "email",
                        },
                    )

    if not sent:
        logger.error(
            "見積書メールの送付に失敗しました: quotation_id=%s",
            quotation.pk,
        )
        raise ValidationError(
            "メールの送信に失敗しました。送信設定や宛先メールアドレスをご確認のうえ、再度お試しください。"
        )

    # 3. 送信成功後の活動記録（失敗しても状態更新は戻さずエラーログに残す、§6.5）
    created_activity: Activity | None = None
    activity_error = False
    try:
        performer = _resolve_activity_performer(quotation, user)
        act = Activity(
            deal=quotation.deal,
            quotation=quotation,
            activity_type=Activity.ActivityType.EMAIL,
            direction=Activity.Direction.OUTGOING,
            occurred_at=timezone.now(),
            user=performer,
            created_by=user,
            title=f"見積書送付 {quotation.display_number}",
        )
        act.full_clean()
        act.save()
        created_activity = act
    except Exception as act_exc:
        activity_error = True
        logger.exception(
            "見積書メール送信後の活動記録作成に失敗しました: quotation_id=%s exception_type=%s",
            quotation.pk,
            type(act_exc).__name__,
        )

    return QuotationSendResult(
        quotation=quotation,
        activity=created_activity,
        activity_error=activity_error,
        status_changed_concurrently=status_changed_concurrently,
        is_resend=is_resend,
    )
