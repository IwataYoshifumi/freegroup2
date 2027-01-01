import uuid
from pathlib import Path
from urllib.parse import quote

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View

from actionlogs.models import ActionLog
from activities.models import Activity
from activities.permissions import can_edit_activity
from attachments.forms import (
    BLOCKED_EXTENSIONS,
    MAX_ATTACHMENT_SIZE,
    AttachmentMemoUpdateForm,
    AttachmentUploadForm,
)
from attachments.models import Attachment
from attachments.permissions import (
    can_delete_attachment,
    can_edit_attachment,
    can_view_attachment,
)
from attachments.services import (
    delete_attachment,
    ensure_attachment_not_archived,
    ensure_attachment_target_not_archived,
    lock_and_ensure_attachment_target_not_archived,
)
from common.archive import format_validation_error
from common.urls import resolve_safe_next_url
from back_navigator.back_navigator import BackNavigator
from deals.models import Deal
from deals.permissions import can_edit_deal
from schedules.models import Event
from schedules.permissions import can_edit_event
from tasks.models import Task
from tasks.permissions import can_edit_task

MODEL_REGISTRY = {
    "attachments": (Attachment, "attachments.view_attachment"),
}


def get_registry_entry(model_name):
    entry = MODEL_REGISTRY.get(model_name)
    if entry is None:
        raise Http404
    return entry


class ProtectedFileDownloadView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """保護ストレージからの権限チェック付きファイル配信View（仕様書 v1.5 §4.3）。"""

    def get_permission_required(self):
        model_name = self.kwargs.get("model_name", "attachments")
        _model, permission = get_registry_entry(model_name)
        return (permission,)

    def get(self, request, pk, model_name="attachments"):
        model, _permission = get_registry_entry(model_name)
        if model is Attachment:
            qs = model.objects.select_related(
                "quotation_item__quotation",
                "quotation",
                "invoice",
                "deal",
                "activity",
                "event__calendar",
                "task__task_list",
            )
            obj = get_object_or_404(qs, pk=pk)
        else:
            obj = get_object_or_404(model, pk=pk)

        if not can_view_attachment(request.user, obj):
            raise PermissionDenied

        import mimetypes
        from pathlib import Path
        quoted_filename = quote(obj.original_filename)
        ext = Path(obj.original_filename).suffix
        ascii_fallback = f"attachment{ext}"
        mime_type, _ = mimetypes.guess_type(obj.original_filename)
        allow_inline = (
            request.GET.get("inline") == "1"
            and mime_type is not None
            and (mime_type == "application/pdf" or mime_type.startswith("image/"))
        )
        disposition_type = "inline" if allow_inline else "attachment"
        response = FileResponse(
            obj.file.open("rb"),
            as_attachment=not allow_inline,
            content_type=mime_type or "application/octet-stream",
        )
        response["Content-Disposition"] = (
            f'{disposition_type}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{quoted_filename}'
        )
        return response


class AttachmentUploadView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """添付ファイルアップロードView（仕様書 v1.5 §4.4.1）。"""

    permission_required = "attachments.add_attachment"

    def post(self, request, *args, **kwargs):
        deal_id = request.POST.get("deal_id") or request.GET.get("deal_id")
        activity_id = request.POST.get("activity_id") or request.GET.get("activity_id")
        quotation_id = request.POST.get("quotation_id") or request.GET.get("quotation_id")
        invoice_id = request.POST.get("invoice_id") or request.GET.get("invoice_id")
        quotation_item_id = (
            request.POST.get("quotation_item_id") or request.GET.get("quotation_item_id")
        )
        event_id = request.POST.get("event_id") or request.GET.get("event_id")
        task_id = request.POST.get("task_id") or request.GET.get("task_id")

        provided = [
            x
            for x in (
                deal_id,
                activity_id,
                quotation_id,
                invoice_id,
                quotation_item_id,
                event_id,
                task_id,
            )
            if x
        ]
        redirect_url = reverse("home")
        if len(provided) == 0:
            messages.error(request, "添付先の案件・活動・帳票・見積項目・予定・タスクが指定されていません。")
            return redirect(redirect_url)
        if len(provided) > 1:
            messages.error(request, "添付先は 1 つだけ指定してください。")
            return redirect(redirect_url)

        deal = None
        activity = None
        quotation = None
        invoice = None
        quotation_item = None
        event = None
        task = None

        if deal_id:
            deal = get_object_or_404(Deal, pk=deal_id)
            if not can_edit_deal(request.user, deal):
                raise PermissionDenied
            redirect_url = reverse("deals:deal_detail", kwargs={"pk": deal.pk})
        elif activity_id:
            activity = get_object_or_404(Activity, pk=activity_id)
            if not can_edit_activity(request.user, activity):
                raise PermissionDenied
            redirect_url = reverse("activities:activity_detail", kwargs={"pk": activity.pk})
        elif quotation_id:
            from quotations.models import Quotation
            from quotations.permissions import can_edit_quotation

            quotation = get_object_or_404(Quotation, pk=quotation_id)
            if not can_edit_quotation(request.user, quotation):
                raise PermissionDenied
            redirect_url = reverse("quotations:quotation_detail", kwargs={"pk": quotation.pk})
        elif invoice_id:
            from quotations.models import Invoice
            from quotations.permissions import can_edit_invoice

            invoice = get_object_or_404(Invoice, pk=invoice_id)
            if not can_edit_invoice(request.user, invoice):
                raise PermissionDenied
            redirect_url = reverse("quotations:invoice_detail", kwargs={"pk": invoice.pk})
        elif quotation_item_id:
            from quotations.models import QuotationItem
            from quotations.permissions import can_edit_quotation

            probe = get_object_or_404(QuotationItem, pk=quotation_item_id)
            if not can_edit_quotation(request.user, probe.quotation):
                raise PermissionDenied
            if probe.item_type != "heading":
                messages.error(request, "見積項目に添付できるのは見出し行だけです。")
                return redirect(request.POST.get("next") or request.GET.get("next") or redirect_url)
            quotation_item = probe
            redirect_url = reverse("quotations:quotation_detail", kwargs={"pk": quotation_item.quotation_id})
        elif event_id:
            try:
                event_id = uuid.UUID(str(event_id))
            except ValueError:
                raise Http404
            event = get_object_or_404(Event.objects.select_related("calendar"), pk=event_id)
            if not can_edit_event(request.user, event):
                raise PermissionDenied
            redirect_url = reverse("schedules:event_detail", kwargs={"pk": event.pk})
        elif task_id:
            try:
                task_id = uuid.UUID(str(task_id))
            except ValueError:
                raise Http404
            task = get_object_or_404(Task, pk=task_id)
            if not can_edit_task(request.user, task):
                raise PermissionDenied
            redirect_url = reverse("tasks:task_detail", kwargs={"pk": task.pk})

        redirect_url = resolve_safe_next_url(request, redirect_url)

        try:
            ensure_attachment_target_not_archived(
                deal=deal,
                activity=activity,
                quotation=quotation,
                invoice=invoice,
                quotation_item=quotation_item,
            )
        except ValidationError as exc:
            messages.error(request, format_validation_error(exc))
            return redirect(redirect_url)

        files = request.FILES.getlist("files") or request.FILES.getlist("file")
        if not files:
            messages.error(request, "ファイルが選択されていません。")
            return redirect(redirect_url)

        memo = request.POST.get("memo", "").strip()

        # 各ファイルの検証
        errors = []
        for f in files:
            if f.size > MAX_ATTACHMENT_SIZE:
                errors.append(f"「{f.name}」: ファイルサイズは15MB以下にしてください。")
            ext = Path(f.name).suffix.lower()
            if ext in BLOCKED_EXTENSIONS:
                errors.append(f"「{f.name}」: このファイル形式はセキュリティ上の理由によりアップロードできません。")

        if errors:
            for error in errors:
                messages.error(request, error)
            return redirect(redirect_url)

        created_attachments = []
        try:
            with transaction.atomic():
                lock_and_ensure_attachment_target_not_archived(
                    deal_id=deal.pk if deal else None,
                    activity_id=activity.pk if activity else None,
                    quotation_id=quotation.pk if quotation else None,
                    invoice_id=invoice.pk if invoice else None,
                    quotation_item_id=quotation_item_id or None,
                    event_id=event.pk if event else None,
                    task_id=task.pk if task else None,
                )
                if quotation_item_id:
                    from quotations.models import Quotation, QuotationItem

                    locked_q = Quotation.objects.select_for_update(of=("self",)).get(
                        pk=quotation_item.quotation_id
                    )
                    quotation_item = QuotationItem.objects.filter(
                        pk=quotation_item_id, quotation=locked_q
                    ).first()
                    if quotation_item is None or quotation_item.item_type != "heading":
                        raise ValueError("添付先の見出し行が見つからないか種別が変更されています。")

                if deal:
                    target_type, target_id = "deal", str(deal.id)
                elif activity:
                    target_type, target_id = "activity", str(activity.id)
                elif quotation:
                    target_type, target_id = "quotation", str(quotation.id)
                elif invoice:
                    target_type, target_id = "invoice", str(invoice.id)
                elif event:
                    target_type, target_id = "event", str(event.id)
                elif task:
                    target_type, target_id = "task", str(task.id)
                else:
                    target_type, target_id = "quotation_item", str(quotation_item.id)

                for f in files:
                    attachment = Attachment(
                        file=f,
                        memo=memo,
                        uploaded_by=request.user,
                        original_filename=f.name,
                    )
                    if deal:
                        attachment.deal = deal
                    elif activity:
                        attachment.activity = activity
                    elif quotation:
                        attachment.quotation = quotation
                    elif invoice:
                        attachment.invoice = invoice
                    elif quotation_item:
                        attachment.quotation_item = quotation_item
                    elif event:
                        attachment.event = event
                    elif task:
                        attachment.task = task
                    attachment.save()
                    created_attachments.append(attachment)

                    ActionLog.record(
                        user=request.user,
                        action="attachment_uploaded",
                        content_object=attachment,
                        data={
                            "original_filename": attachment.original_filename,
                            "target_type": target_type,
                            "target_id": target_id,
                        },
                    )
        except Exception as e:
            messages.error(request, f"ファイルのアップロード中にエラーが発生しました: {format_validation_error(e)}")
            return redirect(redirect_url)

        if len(created_attachments) == 1:
            messages.success(request, "ファイルをアップロードしました。")
        else:
            messages.success(request, f"{len(created_attachments)}件のファイルをアップロードしました。")

        return redirect(redirect_url)


class AttachmentDeleteView(LoginRequiredMixin, View):
    """添付ファイル削除View（仕様書 v1.5 §4.4.2, ACL 3-2b §4.15）。"""

    def dispatch(self, request, *args, **kwargs):
        self.attachment = get_object_or_404(Attachment, pk=kwargs["pk"])
        if not can_delete_attachment(request.user, self.attachment):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_redirect_url(self):
        if self.attachment.deal_id:
            fallback = reverse("deals:deal_detail", kwargs={"pk": self.attachment.deal_id})
        elif self.attachment.activity_id:
            fallback = reverse("activities:activity_detail", kwargs={"pk": self.attachment.activity_id})
        elif self.attachment.quotation_id:
            fallback = reverse("quotations:quotation_detail", kwargs={"pk": self.attachment.quotation_id})
        elif self.attachment.invoice_id:
            fallback = reverse("quotations:invoice_detail", kwargs={"pk": self.attachment.invoice_id})
        elif self.attachment.quotation_item_id:
            fallback = reverse("quotations:quotation_detail", kwargs={"pk": self.attachment.quotation_item.quotation_id})
        elif self.attachment.event_id:
            fallback = reverse("schedules:event_detail", kwargs={"pk": self.attachment.event_id})
        elif self.attachment.task_id:
            fallback = reverse("tasks:task_detail", kwargs={"pk": self.attachment.task_id})
        else:
            fallback = reverse("home")
        return resolve_safe_next_url(self.request, fallback)

    def get(self, request, *args, **kwargs):
        return render(
            request,
            "attachments/attachment_confirm_delete.html",
            {
                "attachment": self.attachment,
                "back": BackNavigator(request),
            },
        )

    def post(self, request, *args, **kwargs):
        redirect_url = self.get_redirect_url()
        filename = self.attachment.original_filename
        try:
            delete_attachment(self.attachment, user=request.user)
            messages.success(request, f"ファイル「{filename}」を削除しました。")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect(redirect_url)

class AttachmentMemoUpdateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """添付ファイルメモ更新View（仕様書 v1.5 §4.4.4）。"""

    permission_required = "attachments.change_attachment"

    def post(self, request, pk):
        attachment = get_object_or_404(Attachment, pk=pk)
        if not can_edit_attachment(request.user, attachment):
            raise PermissionDenied

        is_ajax = (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or request.headers.get("Accept") == "application/json"
            or request.content_type == "application/json"
        )

        try:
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
        except ValidationError as exc:
            msg = format_validation_error(exc)
            if is_ajax:
                return JsonResponse({"status": "error", "message": msg}, status=400)
            messages.error(request, msg)
            if attachment.deal_id:
                return redirect("deals:deal_detail", pk=attachment.deal_id)
            if attachment.activity_id:
                return redirect("activities:activity_detail", pk=attachment.activity_id)
            if attachment.quotation_id:
                return redirect("quotations:quotation_detail", pk=attachment.quotation_id)
            if attachment.invoice_id:
                return redirect("quotations:invoice_detail", pk=attachment.invoice_id)
            if attachment.quotation_item_id:
                return redirect("quotations:quotation_detail", pk=attachment.quotation_item.quotation_id)
            if attachment.event_id:
                return redirect("schedules:event_detail", pk=attachment.event_id)
            if attachment.task_id:
                return redirect("tasks:task_detail", pk=attachment.task_id)
            return redirect("home")

        form = AttachmentMemoUpdateForm(request.POST, instance=attachment)
        if form.is_valid():
            form.save()
            if is_ajax:
                return JsonResponse({"status": "success", "memo": attachment.memo})
            messages.success(request, "添付メモを更新しました。")
        else:
            if is_ajax:
                return JsonResponse({"status": "error", "errors": form.errors.get_json_data()}, status=400)
            messages.error(request, "メモの更新に失敗しました。")

        if attachment.deal_id:
            return redirect("deals:deal_detail", pk=attachment.deal_id)
        elif attachment.activity_id:
            return redirect("activities:activity_detail", pk=attachment.activity_id)
        elif attachment.quotation_id:
            return redirect("quotations:quotation_detail", pk=attachment.quotation_id)
        elif attachment.invoice_id:
            return redirect("quotations:invoice_detail", pk=attachment.invoice_id)
        elif attachment.quotation_item_id:
            return redirect("quotations:quotation_detail", pk=attachment.quotation_item.quotation_id)
        elif attachment.event_id:
            return redirect("schedules:event_detail", pk=attachment.event_id)
        elif attachment.task_id:
            return redirect("tasks:task_detail", pk=attachment.task_id)
        return redirect("home")

