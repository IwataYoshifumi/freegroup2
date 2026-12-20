from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet

from actionlogs.models import ActionLog

ACTION_LABELS: dict[str, str] = {
    "quotation_created": "見積書を作成",
    "quotation_finalized": "見積書を確定",
    "quotation_unfinalized": "見積書の確定を戻す",
    "quotation_submitted": "見積書を提出済にする",
    "quotation_sent": "見積書をメールで送付",
    "quotation_web_ordered": "Web発注を受付",
    "quotation_won": "受注を登録",
    "quotation_lost": "失注を登録",
    "quotation_cancelled": "見積書を取消",
    "quotation_revised": "見積書を改訂",
    "quotation_copied": "見積書を複製",
    "quotation_archived": "見積書をアーカイブ",
    "quotation_unarchived": "見積書のアーカイブを解除",
    "quotation_deal_linked": "案件を変更",
    "quotation_order_cancelled": "受注を取り消し",
    "quotation_order_receipt_regenerated": "注文書PDFを再生成",
    "quotation_master_prices_refreshed": "マスタ価格を明細へ反映",
    "invoice_created": "請求書を作成",
    "invoice_finalized": "請求書を確定",
    "invoice_unfinalized": "請求書の確定を戻す",
    "invoice_issued": "請求書を発行済にする",
    "invoice_sent": "請求書をメールで送付",
    "invoice_paid": "入金済を登録",
    "invoice_payment_cancelled": "入金を取り消し",
    "invoice_cancelled": "請求書を取消",
    "invoice_corrected": "請求書を訂正して再発行",
    "invoice_archived": "請求書をアーカイブ",
    "invoice_unarchived": "請求書のアーカイブを解除",
    "invoice_deal_linked": "案件を変更",
}


@dataclass(frozen=True)
class DocumentHistoryRow:
    created_at: datetime
    actor_display: str
    action_label: str
    summary: str


def _format_actor(log: ActionLog) -> str:
    if log.user is not None:
        return str(log.user)
    data = log.data if isinstance(log.data, dict) else {}
    if log.action == "quotation_web_ordered" or data.get("order_channel") == "web":
        return "システム（お客様のWeb発注）"
    return "システム"


def _format_summary(log: ActionLog) -> str:
    data = log.data if isinstance(log.data, dict) else {}
    parts: list[str] = []

    to_email = data.get("to_email")
    if to_email:
        parts.append(f"宛先: {to_email}")

    orderer_name = data.get("orderer_name")
    if orderer_name:
        parts.append(f"発注者: {orderer_name}")

    customer_order_number = data.get("customer_order_number")
    if customer_order_number:
        parts.append(f"注文番号: {customer_order_number}")

    paid_on = data.get("paid_on")
    if paid_on:
        parts.append(f"入金日: {paid_on}")

    reason = data.get("reason") or data.get("cancel_reason") or data.get("lost_reason")
    if reason:
        parts.append(f"理由: {reason}")

    if log.note:
        parts.append(str(log.note))

    if parts:
        return " / ".join(parts)
    return "-"


def format_action_log_row(log: ActionLog) -> DocumentHistoryRow:
    return DocumentHistoryRow(
        created_at=log.created_at,
        actor_display=_format_actor(log),
        action_label=ACTION_LABELS.get(log.action, log.action),
        summary=_format_summary(log),
    )


def get_document_history_queryset(obj: Any) -> QuerySet[ActionLog]:
    ct = ContentType.objects.get_for_model(obj)
    return (
        ActionLog.objects.filter(content_type=ct, object_id=str(obj.pk))
        .select_related("user")
        .order_by("-created_at", "-id")
    )


def get_document_history_rows(
    obj: Any, *, limit: int | None = None
) -> tuple[list[DocumentHistoryRow], int]:
    qs = get_document_history_queryset(obj)
    total = qs.count()
    logs = qs[:limit] if limit is not None else qs
    return [format_action_log_row(log) for log in logs], total
