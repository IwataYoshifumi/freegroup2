from activities.permissions import can_edit_activity, can_view_activity
from attachments.models import Attachment
from deals.permissions import can_edit_deal, can_view_deal
from schedules.permissions import can_edit_event, can_view_event
from tasks.permissions import can_edit_task, can_view_task


def can_view_attachment(user, attachment: Attachment) -> bool:
    """添付ファイルの閲覧権限判定（仕様書 §7.4 / 見積書DB §12.2・§14-35）。親オブジェクトに委譲。"""
    if attachment.deal_id is not None:
        return can_view_deal(user, attachment.deal)
    if attachment.activity_id is not None:
        return can_view_activity(user, attachment.activity)
    if attachment.event_id is not None:
        return can_view_event(user, attachment.event)
    if attachment.task_id is not None:
        # 木の参加者は、木の全部のタスクの添付を見られる（仕様書 §14.4）
        return can_view_task(user, attachment.task)

    from quotations.permissions import (
        can_view_cost,
        can_view_invoice,
        can_view_quotation,
    )

    if attachment.quotation_id is not None:
        return can_view_quotation(user, attachment.quotation)
    if attachment.invoice_id is not None:
        return can_view_invoice(user, attachment.invoice)
    if attachment.quotation_item_id is not None:
        return can_view_cost(user, attachment.quotation_item.quotation)
    return False


def can_edit_attachment(user, attachment: Attachment) -> bool:
    """添付ファイル（メモ等）の編集権限判定（仕様書 §7.4 / 見積書DB §12.2）。親オブジェクトに委譲。"""
    if not can_view_attachment(user, attachment):
        return False
    if attachment.deal_id is not None:
        return can_edit_deal(user, attachment.deal)
    if attachment.activity_id is not None:
        return can_edit_activity(user, attachment.activity)
    if attachment.event_id is not None:
        return can_edit_event(user, attachment.event)
    if attachment.task_id is not None:
        return can_edit_task(user, attachment.task)

    from quotations.permissions import can_edit_invoice, can_edit_quotation

    if attachment.quotation_id is not None:
        return can_edit_quotation(user, attachment.quotation)
    if attachment.invoice_id is not None:
        return can_edit_invoice(user, attachment.invoice)
    if attachment.quotation_item_id is not None:
        return can_edit_quotation(user, attachment.quotation_item.quotation)
    return False


def can_delete_attachment(user, attachment: Attachment) -> bool:
    """添付ファイルの削除権限判定（ACL 3-2b §4.15：自動生成 PDF 以外は親レコードを直せる人、attachments.delete_attachment 不要）。"""
    if attachment.auto_generated_kind:
        return False
    return can_edit_attachment(user, attachment)
