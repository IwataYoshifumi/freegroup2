from django.core.exceptions import ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from attachments.models import Attachment
from attachments.permissions import (
    can_delete_attachment,
    can_edit_attachment,
    can_view_attachment,
)
from common.archive import ARCHIVED_OPERATION_ERROR, ensure_not_archived


def ensure_attachment_target_not_archived(
    *,
    deal=None,
    activity=None,
    quotation=None,
    invoice=None,
    quotation_item=None,
) -> None:
    """添付先の案件・活動・見積書・請求書がアーカイブ済みなら操作を拒否する（予定はアーカイブがない）。"""
    ensure_not_archived(deal)
    ensure_not_archived(activity)
    ensure_not_archived(quotation)
    ensure_not_archived(invoice)
    if quotation_item is not None:
        ensure_not_archived(quotation_item.quotation)


def lock_and_ensure_attachment_target_not_archived(
    *,
    deal_id=None,
    activity_id=None,
    quotation_id=None,
    invoice_id=None,
    quotation_item_id=None,
    event_id=None,
    task_id=None,
) -> None:
    """トランザクション内で対象行をロックし、最新のアーカイブ状態を再確認する。

    予定はアーカイブがないので、行をロックして、残っていることだけを確かめる。
    """
    if event_id:
        from schedules.models import Event
        from schedules.services import lock_event_for_write

        try:
            lock_event_for_write(event_id)
        except Event.DoesNotExist:
            raise ValidationError("対象の予定はすでに削除されています。")
    if task_id:
        from tasks.models import Task
        from tasks.services import lock_task_for_write

        try:
            lock_task_for_write(task_id)
        except Task.DoesNotExist:
            raise ValidationError("対象のタスクはすでに削除されています。")
    if deal_id:
        from deals.models import Deal

        ensure_not_archived(Deal.objects.select_for_update(of=("self",)).get(pk=deal_id))
    if activity_id:
        from activities.models import Activity

        ensure_not_archived(
            Activity.objects.select_for_update(of=("self",)).get(pk=activity_id)
        )
    if quotation_id:
        from quotations.models import Quotation

        ensure_not_archived(
            Quotation.objects.select_for_update(of=("self",)).get(pk=quotation_id)
        )
    if invoice_id:
        from quotations.models import Invoice

        ensure_not_archived(
            Invoice.objects.select_for_update(of=("self",)).get(pk=invoice_id)
        )
    if quotation_item_id:
        from quotations.models import Quotation, QuotationItem

        q_id = (
            QuotationItem.objects.filter(pk=quotation_item_id)
            .values_list("quotation_id", flat=True)
            .first()
        )
        if q_id:
            ensure_not_archived(
                Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
            )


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
    if attachment.event_id:
        return ("event", str(attachment.event_id), str(attachment.event))
    if attachment.task_id:
        return ("task", str(attachment.task_id), str(attachment.task))
    return ("unknown", "", "")


def delete_attachment(attachment: Attachment, user):
    """添付ファイルを物理削除する（仕様書 §4.4.2 / §12.2）。実ファイル削除は post_delete シグナルに委譲。"""
    if attachment.auto_generated_kind:
        raise ValidationError("システムが自動保存した添付ファイルは削除できません。")

    target_type, target_id, target_name = _get_attachment_target_meta(attachment)

    with transaction.atomic():
        lock_and_ensure_attachment_target_not_archived(
            deal_id=attachment.deal_id,
            activity_id=attachment.activity_id,
            quotation_id=attachment.quotation_id,
            invoice_id=attachment.invoice_id,
            quotation_item_id=attachment.quotation_item_id,
            event_id=attachment.event_id,
            task_id=attachment.task_id,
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
