from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from actionlogs.models import ActionLog
from quotations.currencies import CURRENCIES, format_currency_amount
from quotations.models.choices import OrderChannel

ORDER_DETAIL_ACTION_KEYS = (
    "quotation_web_ordered",
    "quotation_won",
    "quotation_order_cancelled",
)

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
    "quotation_revision_reverted": "改訂元を元の状態に戻す",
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
    "quotation_list_changed": "アクセス権を変更",
}


@dataclass(frozen=True)
class DocumentHistoryRow:
    created_at: datetime
    actor_display: str
    action_label: str
    summary: str
    detail_items: tuple[tuple[str, str], ...] = ()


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

    if log.action == "quotation_list_changed":
        from_name = data.get("from_quotation_list_name") or "案件に連動"
        to_name = data.get("to_quotation_list_name") or "案件に連動"
        parts.append(f"{from_name} → {to_name}")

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

    if log.note and str(log.note) != str(reason or ""):
        parts.append(str(log.note))

    if parts:
        return " / ".join(parts)
    return "-"


def _format_datetime_iso(raw: Any) -> str:
    if not raw:
        return "-"
    dt = parse_datetime(str(raw))
    if dt is None:
        return str(raw)
    if timezone.is_aware(dt):
        dt = timezone.localtime(dt)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _format_order_channel(raw: Any) -> str:
    val = (str(raw) if raw is not None else "").strip()
    if not val:
        return "-"
    try:
        return OrderChannel(val).label
    except ValueError:
        return val


def _format_money(raw: Any, currency: str) -> str:
    if raw is None or raw == "":
        return "-"
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return str(raw)
    return format_currency_amount(dec, currency or "JPY")


def _format_order_detail_items(
    log: ActionLog, *, include_sensitive_order_fields: bool = False
) -> tuple[tuple[str, str], ...]:
    if log.action not in ORDER_DETAIL_ACTION_KEYS:
        return ()
    data = log.data if isinstance(log.data, dict) else {}
    currency = (str(data.get("currency") or "")).strip().upper()
    spec = CURRENCIES.get(currency)
    currency_disp = spec.name if spec is not None else (currency or "-")
    closed_raw = data.get("closed_at") or data.get("previous_closed_at")
    channel_raw = data.get("order_channel") or data.get("previous_order_channel")
    rows: list[tuple[str, str]] = [
        ("受注日時", _format_datetime_iso(closed_raw)),
        ("受付経路", _format_order_channel(channel_raw)),
        ("発注者氏名", (data.get("orderer_name") or "").strip() or "-"),
        ("会社名・部署", (data.get("orderer_organization") or "").strip() or "-"),
    ]
    if include_sensitive_order_fields:
        rows.extend(
            [
                ("発注者メール", (data.get("orderer_email") or "").strip() or "-"),
                ("発注者電話", (data.get("orderer_phone") or "").strip() or "-"),
            ]
        )
    rows.extend(
        [
            ("先方注文番号", (data.get("customer_order_number") or "").strip() or "-"),
            ("発注者コメント", (data.get("orderer_comment") or "").strip() or "-"),
        ]
    )
    if include_sensitive_order_fields:
        rows.append(("接続元IP", (data.get("order_ip") or "").strip() or "-"))
    rows.extend(
        [
            ("宛先（名称）", (data.get("recipient_name") or "").strip() or "-"),
            ("宛先（住所）", (data.get("recipient_address") or "").strip() or "-"),
            ("宛先（敬称）", (data.get("recipient_title") or "").strip() or "-"),
            ("小計（税抜）", _format_money(data.get("subtotal"), currency)),
            ("消費税額", _format_money(data.get("tax_amount"), currency)),
            ("合計（税込）", _format_money(data.get("total"), currency)),
            ("通貨", currency_disp),
        ]
    )
    if log.action == "quotation_order_cancelled":
        reason_disp = (
            (data.get("reason") or log.note or "").strip() or "-"
        )
        rows.append(("取消理由", reason_disp))
    return tuple(rows)


def format_action_log_row(
    log: ActionLog, *, include_sensitive_order_fields: bool = False
) -> DocumentHistoryRow:
    return DocumentHistoryRow(
        created_at=log.created_at,
        actor_display=_format_actor(log),
        action_label=ACTION_LABELS.get(log.action, log.action),
        summary=_format_summary(log),
        detail_items=_format_order_detail_items(
            log, include_sensitive_order_fields=include_sensitive_order_fields
        ),
    )


def get_document_history_queryset(obj: Any) -> QuerySet[ActionLog]:
    ct = ContentType.objects.get_for_model(obj)
    return (
        ActionLog.objects.filter(content_type=ct, object_id=str(obj.pk))
        .select_related("user")
        .order_by("-created_at", "-id")
    )


def get_document_history_rows(
    obj: Any,
    *,
    limit: int | None = None,
    include_sensitive_order_fields: bool = False,
) -> tuple[list[DocumentHistoryRow], int]:
    qs = get_document_history_queryset(obj)
    total = qs.count()
    logs = qs[:limit] if limit is not None else qs
    return [
        format_action_log_row(
            log, include_sensitive_order_fields=include_sensitive_order_fields
        )
        for log in logs
    ], total
