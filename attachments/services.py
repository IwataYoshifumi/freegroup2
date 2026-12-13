from django.core.exceptions import ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from attachments.models import Attachment
from attachments.permissions import (
    can_delete_attachment,
    can_edit_attachment,
    can_view_attachment,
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
