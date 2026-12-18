from django.core.exceptions import ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from attachments.models import Attachment
from attachments.permissions import (
    can_delete_attachment,
    can_edit_attachment,
    can_view_attachment,
)

ARCHIVED_OPERATION_ERROR = (
    "アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。"
)


def ensure_attachment_target_not_archived(
    *,
    deal=None,
    activity=None,
    quotation=None,
    invoice=None,
    quotation_item=None,
) -> None:
    """添付先の案件・活動・見積書・請求書がアーカイブ済みなら操作を拒否する。"""
    if deal is not None and deal.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)
    if activity is not None and activity.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)
    if quotation is not None and quotation.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)
    if invoice is not None and invoice.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)
    if quotation_item is not None and quotation_item.quotation.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)


def ensure_attachment_not_archived(attachment: Attachment) -> None:
    """添付ファイルの親オブジェクトがアーカイブ済みなら操作を拒否する。"""
    ensure_attachment_target_not_archived(
        deal=attachment.deal if attachment.deal_id else None,
        activity=attachment.activity if attachment.activity_id else None,
        quotation=attachment.quotation if attachment.quotation_id else None,
        invoice=attachment.invoice if attachment.invoice_id else None,
        quotation_item=attachment.quotation_item if attachment.quotation_item_id else None,
    )


def _get_attachment_target_meta(attachment: Attachment) -> tuple[str, str, str]:
    if attachment.deal_id:
        return ("deal", str(attachment.deal_id), attachment.deal.name)
    if attachment.activity_id:
        return ("activity", str(attachment.activity_id), str(attachment.activity))
    if attachment.quotation_id:
        return ("quotation", str(attachment.quotation_id), str(attachment.quotation))
    if attachment.invoice_id:
        return ("invoice", str(attachment.invoice_id), str(attachment.invoice))
    if attachment.quotation_item_id:
        return (
            "quotation_item",
            str(attachment.quotation_item_id),
            str(attachment.quotation_item),
        )
    return ("unknown", "", "")


def delete_attachment(attachment: Attachment, user):
    """添付ファイルを物理削除する（仕様書 §4.4.2 / §12.2）。実ファイル削除は post_delete シグナルに委譲。"""
    ensure_attachment_not_archived(attachment)
    if attachment.auto_generated_kind:
        raise ValidationError("システムが自動保存した添付ファイルは削除できません。")

    target_type, target_id, target_name = _get_attachment_target_meta(attachment)

    with transaction.atomic():
        if attachment.quotation_item_id:
            from quotations.models import Quotation

            Quotation.objects.select_for_update(of=("self",)).get(
                pk=attachment.quotation_item.quotation_id
            )
            if not Attachment.objects.filter(pk=attachment.pk).exists():
                raise ValidationError("対象の添付ファイルはすでに削除されています。")
        ActionLog.record(
            user=user,
            action="attachment_deleted",
            content_object=attachment,
            object_repr=attachment.original_filename,
            data={
                "original_filename": attachment.original_filename,
                "target_type": target_type,
                "target_id": target_id,
                "target_name": target_name,
            },
        )
        attachment.delete()
