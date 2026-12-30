from activities.permissions import can_edit_activity, can_view_activity
from attachments.models import Attachment
from deals.permissions import can_edit_deal, can_view_deal


def can_view_attachment(user, attachment: Attachment) -> bool:
    """添付ファイルの閲覧権限判定（仕様書 §7.4 / 見積書DB §12.2・§14-35）。親オブジェクトに委譲。"""
    if attachment.deal_id is not None:
        return can_view_deal(user, attachment.deal)
    if attachment.activity_id is not None:
        return can_view_activity(user, attachment.activity)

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

    from quotations.permissions import can_edit_invoice, can_edit_quotation

    if attachment.quotation_id is not None:
        return can_edit_quotation(user, attachment.quotation)
    if attachment.invoice_id is not None:
        return can_edit_invoice(user, attachment.invoice)
    if attachment.quotation_item_id is not None:
        return can_edit_quotation(user, attachment.quotation_item.quotation)
    return False


def can_delete_attachment(user, attachment: Attachment) -> bool:
    """添付ファイルの削除権限判定（仕様書 §7.4 / 見積書DB §12.2・§7.8）。

    - auto_generated_kind が空でない自動保存 PDF は誰も削除できない（§12.2）。
    - 親が見積項目の添付は、その見積書を編集できる人なら誰でも削除できる（§7.8）。
    - 親が見積書・請求書で手動アップロードされたファイルは、アップロード者本人または
      帳票管理者、親案件オーナー／案件なし作成者（編集権限付き）が削除できる。
    """
    if attachment.auto_generated_kind:
        return False
    if not can_view_attachment(user, attachment):
        return False

    if attachment.quotation_item_id is not None:
        from quotations.permissions import can_edit_quotation

        return can_edit_quotation(user, attachment.quotation_item.quotation)

    if attachment.uploaded_by_id == user.id:
        return True
    if attachment.deal_id is not None:
        if user.has_perm("deals.edit_all_deals"):
            return True
        return attachment.deal.owner_id == user.id
    if attachment.activity_id is not None:
        if user.has_perm("activities.edit_all_activities"):
            return True
        return (
            attachment.activity.user_id == user.id
            or attachment.activity.created_by_id == user.id
        )

    from quotations.permissions import can_edit_invoice, can_edit_quotation, is_document_admin

    if is_document_admin(user):
        return True
    if attachment.quotation_id is not None:
        q = attachment.quotation
        if not can_edit_quotation(user, q):
            return False
        if q.deal_id is not None:
            return q.deal.owner_id == user.id or user.has_perm("deals.edit_all_deals")
        return q.created_by_id == user.id
    if attachment.invoice_id is not None:
        inv = attachment.invoice
        if not can_edit_invoice(user, inv):
            return False
        if inv.deal_id is not None:
            return inv.deal.owner_id == user.id or user.has_perm("deals.edit_all_deals")
        return inv.created_by_id == user.id
    return False
