"""帳票のアクセス権差分算出・変更・操作履歴記録サービス（ACL設計方針 v1.29 §4.9 / §4.12.4）。"""

from __future__ import annotations

from dataclasses import dataclass

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from common.archive import ensure_not_archived
from deals.models import Deal, DealUser
from deals.permissions import can_edit_deal
from permissions.models import AccessListUserRole, AclRole
from quotations.models import (
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationList,
    QuotationStatus,
)
from quotations.permissions import (
    can_edit_invoice,
    can_edit_quotation,
    can_finalize_invoice,
    can_finalize_quotation,
    validate_operator_editable_quotation_list,
)


@dataclass(frozen=True)
class AccessDiffViewerRow:
    """アクセス権変更の確認画面に表示する 1 ユーザー行（§4.12.4）。"""

    user: object
    display_name: str
    username: str
    department_name: str
    role_label: str


@dataclass(frozen=True)
class DocumentAccessDiff:
    """変更前後で閲覧可能ユーザーが変わる一覧（§4.12.4）。"""

    before_label: str
    after_label: str
    lost_viewers: tuple[AccessDiffViewerRow, ...]
    gained_viewers: tuple[AccessDiffViewerRow, ...]


def _make_viewer_row(user, role_label: str) -> AccessDiffViewerRow:
    dept = getattr(user, "department", None)
    return AccessDiffViewerRow(
        user=user,
        display_name=getattr(user, "display_name", "") or str(user),
        username=getattr(user, "username", ""),
        department_name=dept.name if dept is not None else "-",
        role_label=role_label,
    )


def _quotation_list_viewer_map(
    quotation_list: QuotationList,
) -> dict:
    """見積リストの ACL でデータ閲覧可能な有効非スーパーユーザーを {user_id: AccessDiffViewerRow} で返す。"""
    role_labels = dict(AclRole.choices)
    rows = AccessListUserRole.objects.filter(
        access_list_id=quotation_list.access_list_id,
        user__is_active=True,
        user__is_superuser=False,
    ).select_related("user", "user__department")
    return {
        row.user_id: _make_viewer_row(
            row.user, role_labels.get(row.role, row.role)
        )
        for row in rows
    }


def _deal_viewer_map(deal: Deal) -> dict:
    """案件（連動時）でデータ閲覧可能な有効非スーパーユーザーを {user_id: AccessDiffViewerRow} で返す。"""
    role_labels = dict(AclRole.choices)
    result: dict = {}
    if deal.deal_list_id is not None:
        acl_rows = AccessListUserRole.objects.filter(
            access_list_id=deal.deal_list.access_list_id,
            user__is_active=True,
            user__is_superuser=False,
        ).select_related("user", "user__department")
        for row in acl_rows:
            result[row.user_id] = _make_viewer_row(
                row.user, role_labels.get(row.role, row.role)
            )

    if (
        deal.owner_id is not None
        and deal.owner_id not in result
        and deal.owner.is_active
        and not deal.owner.is_superuser
    ):
        owner = (
            Deal.objects.filter(pk=deal.pk)
            .select_related("owner", "owner__department")
            .get()
            .owner
        )
        result[owner.pk] = _make_viewer_row(owner, "案件オーナー（権限設定なし）")

    deal_users = DealUser.objects.filter(
        deal=deal,
        user__is_active=True,
        user__is_superuser=False,
    ).select_related("user", "user__department")
    for du in deal_users:
        if du.user_id not in result:
            result[du.user_id] = _make_viewer_row(
                du.user, f"案件関係者（社内・{du.get_role_display()}）"
            )
    return result


def _side_viewer_map_and_label(
    *,
    deal: Deal | None,
    quotation_list: QuotationList | None,
) -> tuple[dict, str]:
    if quotation_list is not None:
        return _quotation_list_viewer_map(quotation_list), quotation_list.name
    if deal is not None:
        deal_list_name = (
            deal.deal_list.name if getattr(deal, "deal_list_id", None) else "-"
        )
        return _deal_viewer_map(deal), f"案件に連動（{deal_list_name}）"
    return {}, "-"


def compute_document_access_diff(
    *,
    deal: Deal | None,
    current_quotation_list: QuotationList | None,
    target_quotation_list: QuotationList | None,
    created_by_id=None,
) -> DocumentAccessDiff:
    """変更前後の閲覧範囲差分を算出する（作成者閲覧特例の除外、スーパーユーザー除外、§4.12.4）。"""
    before_map, before_label = _side_viewer_map_and_label(
        deal=deal,
        quotation_list=current_quotation_list,
    )
    after_map, after_label = _side_viewer_map_and_label(
        deal=deal,
        quotation_list=target_quotation_list,
    )

    lost_viewers = [
        row
        for uid, row in before_map.items()
        if uid not in after_map and uid != created_by_id
    ]
    gained_viewers = [
        row for uid, row in after_map.items() if uid not in before_map
    ]

    sort_key = lambda r: (r.display_name, r.username)
    lost_viewers.sort(key=sort_key)
    gained_viewers.sort(key=sort_key)

    return DocumentAccessDiff(
        before_label=before_label,
        after_label=after_label,
        lost_viewers=tuple(lost_viewers),
        gained_viewers=tuple(gained_viewers),
    )


def record_quotation_list_changed_log(
    *,
    user,
    document,
    from_quotation_list: QuotationList | None,
    to_quotation_list: QuotationList | None,
    diff: DocumentAccessDiff | None = None,
) -> None:
    """帳票の見積リスト／連動変更を ActionLog（quotation_list_changed）へ記録する（§4.9）。"""
    if from_quotation_list is None and to_quotation_list is not None:
        kind = "detach"
    elif from_quotation_list is not None and to_quotation_list is None:
        kind = "relink"
    else:
        kind = "reselect"

    if diff is None:
        diff = compute_document_access_diff(
            deal=getattr(document, "deal", None),
            current_quotation_list=from_quotation_list,
            target_quotation_list=to_quotation_list,
            created_by_id=getattr(document, "created_by_id", None),
        )

    object_repr = (
        document.display_number
        if hasattr(document, "display_number")
        else document.number
    )
    ActionLog.record(
        user=user,
        action="quotation_list_changed",
        content_object=document,
        object_repr=object_repr,
        data={
            "kind": kind,
            "from_quotation_list_id": (
                str(from_quotation_list.pk) if from_quotation_list is not None else None
            ),
            "from_quotation_list_name": (
                from_quotation_list.name if from_quotation_list is not None else None
            ),
            "to_quotation_list_id": (
                str(to_quotation_list.pk) if to_quotation_list is not None else None
            ),
            "to_quotation_list_name": (
                to_quotation_list.name if to_quotation_list is not None else None
            ),
            "deal_id": (
                str(document.deal_id) if getattr(document, "deal_id", None) else None
            ),
            "lost_viewer_count": len(diff.lost_viewers),
            "gained_viewer_count": len(diff.gained_viewers),
        },
    )


def _change_document_access_right(
    doc_or_id,
    user,
    *,
    model_cls,
    target_quotation_list: QuotationList | None = None,
    can_edit_func,
    can_finalize_func,
    allowed_statuses: tuple[str, ...],
    status_error_msg: str,
):
    doc_id = doc_or_id.id if isinstance(doc_or_id, model_cls) else doc_or_id

    with transaction.atomic():
        doc = model_cls.objects.select_for_update(of=("self",)).get(pk=doc_id)
        is_draft = doc.status == QuotationStatus.DRAFT
        has_doc_perm = (
            can_edit_func(user, doc) if is_draft else can_finalize_func(user, doc)
        )
        if not has_doc_perm:
            raise PermissionDenied("この帳票のアクセス権を変更する権限がありません。")
        ensure_not_archived(doc)
        if doc.status not in allowed_statuses:
            raise ValidationError(status_error_msg)
        if doc.deal_id is not None and not can_edit_deal(user, doc.deal):
            raise PermissionDenied("関連する案件を編集する権限がありません。")

        if doc.deal_id is None and target_quotation_list is None:
            raise ValidationError("案件のない帳票は「案件に連動」に変更できません。")

        target_ql_id = (
            target_quotation_list.pk if target_quotation_list is not None else None
        )
        if doc.quotation_list_id == target_ql_id:
            raise ValidationError("現在と同じアクセス権は指定できません。")

        validated_ql = validate_operator_editable_quotation_list(
            user,
            target_quotation_list,
            owner_id=doc.owner_id,
            required=(doc.deal_id is None),
        )

        old_ql = doc.quotation_list
        diff = compute_document_access_diff(
            deal=doc.deal,
            current_quotation_list=old_ql,
            target_quotation_list=validated_ql,
            created_by_id=doc.created_by_id,
        )

        doc.quotation_list = validated_ql
        doc.updated_by = user
        doc.save(update_fields=["quotation_list", "updated_by", "updated_at"])

        record_quotation_list_changed_log(
            user=user,
            document=doc,
            from_quotation_list=old_ql,
            to_quotation_list=validated_ql,
            diff=diff,
        )
        return doc


def change_quotation_access_right(
    quotation_or_id,
    user,
    *,
    target_quotation_list: QuotationList | None = None,
) -> Quotation:
    """見積書のアクセス権（見積リスト／案件に連動）を変更し、ActionLog を記録する（§4.12.4）。"""
    return _change_document_access_right(
        quotation_or_id,
        user,
        model_cls=Quotation,
        target_quotation_list=target_quotation_list,
        can_edit_func=can_edit_quotation,
        can_finalize_func=can_finalize_quotation,
        allowed_statuses=(
            QuotationStatus.DRAFT,
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
            QuotationStatus.WON,
        ),
        status_error_msg="この状態の見積書はアクセス権を変更できません。",
    )


def change_invoice_access_right(
    invoice_or_id,
    user,
    *,
    target_quotation_list: QuotationList | None = None,
) -> Invoice:
    """請求書のアクセス権（見積リスト／案件に連動）を変更し、ActionLog を記録する（§4.12.4）。"""
    return _change_document_access_right(
        invoice_or_id,
        user,
        model_cls=Invoice,
        target_quotation_list=target_quotation_list,
        can_edit_func=can_edit_invoice,
        can_finalize_func=can_finalize_invoice,
        allowed_statuses=(
            InvoiceStatus.DRAFT,
            InvoiceStatus.FINALIZED,
            InvoiceStatus.ISSUED,
            InvoiceStatus.PAID,
        ),
        status_error_msg="取消状態の請求書はアクセス権を変更できません。",
    )
