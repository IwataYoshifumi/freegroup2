"""見積書DB の権限・閲覧範囲・原価表示の判定関数（仕様書 §13.1 / §14-3〜5）。

判定関数はすべて権限とデータ範囲（案件・作成者・グループ）のみを判定し、
帳票の状態（下書き・確定など）は見ない（§13.1 / v0.6.10）。
"""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q

from deals.permissions import can_edit_deal, can_view_deal, visible_deals_for
from permissions.models import AccessListUserRole, AclRole
from quotations.models import (
    Invoice,
    InvoiceStatus,
    Quotation,
    QuotationList,
    QuotationStatus,
)

DOCUMENT_ADMIN_GROUP_NAME = "document_admin"


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def accessible_quotation_list_ids(user):
    """閲覧可能な QuotationList の ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§4.12.5 / §6.2）。"""
    if not _is_active_authenticated(user):
        return QuotationList.objects.none().values_list("id", flat=True)
    if getattr(user, "is_superuser", False):
        return QuotationList.objects.values_list("id", flat=True)
    return (
        QuotationList.objects.filter(access_list__user_roles__user_id=user.pk)
        .distinct()
        .values_list("id", flat=True)
    )


def editable_quotation_list_ids(user):
    """編集者以上の有効な QuotationList の ID 集合（無効除外、スーパーユーザーは有効全件・§4.10 / §4.12.5 / §6.2）。"""
    active = QuotationList.objects.filter(is_disabled=False)
    if not _is_active_authenticated(user):
        return QuotationList.objects.none().values_list("id", flat=True)
    if getattr(user, "is_superuser", False):
        return active.values_list("id", flat=True)
    return (
        active.filter(
            access_list__user_roles__user_id=user.pk,
            access_list__user_roles__role__in=[AclRole.EDITOR, AclRole.ADMIN],
        )
        .distinct()
        .values_list("id", flat=True)
    )


def validate_editable_quotation_list(
    user,
    quotation_list: QuotationList | None,
    *,
    required: bool = False,
) -> QuotationList | None:
    """見積リストが有効かつ user に編集権限があることを検証する（§4.12.4 / §4.12.5）。"""
    if quotation_list is None:
        if required:
            raise ValidationError({"quotation_list": "見積リストを選択してください。"})
        return None
    if quotation_list.is_disabled:
        raise ValidationError({"quotation_list": "無効化された見積リストは選択できません。"})
    if not editable_quotation_list_ids(user).filter(pk=quotation_list.pk).exists():
        raise PermissionDenied("選択した見積リストに編集権限がありません。")
    return quotation_list


def validate_operator_editable_quotation_list(
    user,
    quotation_list: QuotationList | None,
    *,
    owner_id,
    required: bool = False,
) -> QuotationList | None:
    """有効かつ編集者以上に加え、変更後も操作者自身が編集可能か検証する（§4.12.4）。"""
    validated = validate_editable_quotation_list(user, quotation_list, required=required)
    if validated is None or getattr(user, "is_superuser", False):
        return validated
    if not _can_edit_via_quotation_list(user, validated, owner_id):
        raise PermissionDenied(
            "この見積リストの編集範囲が「作成者のみ」のため、変更後に編集できなくなるリストは選択できません。"
        )
    return validated


def resolve_quotation_list_on_detach_deal(
    user,
    document,
    quotation_list: QuotationList | None = None,
) -> QuotationList:
    """「案件なしにする」時の見積リストを解決・検証する（§4.12.4）。

    すでに個別の見積リストが設定されている帳票は、未指定ならそのまま保ち、
    案件に連動していた帳票（quotation_list=None）は有効かつ編集可能な見積リストの指定を必須とする。
    """
    if quotation_list is not None:
        return validate_editable_quotation_list(user, quotation_list, required=True)
    if getattr(document, "quotation_list_id", None) is not None:
        return document.quotation_list
    return validate_editable_quotation_list(user, None, required=True)


def is_document_admin(user) -> bool:
    """利用者がスーパーユーザーまたは帳票管理者グループ（document_admin）所属か返す（後方互換参照用。データバイパスには使用しない）。"""
    if not _is_active_authenticated(user):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.groups.filter(name=DOCUMENT_ADMIN_GROUP_NAME).exists()


def _can_edit_via_quotation_list(user, quotation_list: QuotationList, owner_id) -> bool:
    """見積リストの ACL と編集範囲（§4.10 無効リストでも既存編集可、§8.5 owner 基準）を判定する。"""
    role = (
        AccessListUserRole.objects.filter(
            access_list_id=quotation_list.access_list_id,
            user_id=user.pk,
        )
        .values_list("role", flat=True)
        .first()
    )
    if role == AclRole.ADMIN:
        return True
    if role != AclRole.EDITOR:
        return False
    if quotation_list.edit_scope == QuotationList.EditScope.CREATOR_ONLY:
        return owner_id == user.pk
    return True


def _visible_documents_for(user, model, view_perm: str):
    """見積書・請求書共通の閲覧可視 QuerySet を返す（§8.5：連動／見積リスト／作成者特例の OR）。"""
    if not _is_active_authenticated(user) or not user.has_perm(view_perm):
        return model.objects.none()
    if getattr(user, "is_superuser", False):
        return model.objects.all()
    return model.objects.filter(
        Q(quotation_list__isnull=True, deal__in=visible_deals_for(user))
        | Q(quotation_list_id__in=accessible_quotation_list_ids(user))
        | Q(created_by=user)
    ).distinct()


def _can_view_document(user, document, view_perm: str) -> bool:
    """見積書・請求書共通の閲覧権限判定（§8.5）。"""
    if (
        not _is_active_authenticated(user)
        or document is None
        or not user.has_perm(view_perm)
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if document.created_by_id == user.pk:
        return True
    if document.quotation_list_id is not None:
        return (
            accessible_quotation_list_ids(user)
            .filter(pk=document.quotation_list_id)
            .exists()
        )
    if document.deal_id is not None:
        return can_view_deal(user, document.deal)
    return False


def _can_edit_document(user, document, *, view_perm: str, change_perm: str) -> bool:
    """見積書・請求書共通の編集権限判定（§8.5：作成者閲覧特例は編集不可）。"""
    if not _is_active_authenticated(user) or document is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not (user.has_perm(view_perm) and user.has_perm(change_perm)):
        return False
    if document.quotation_list_id is not None:
        return _can_edit_via_quotation_list(
            user, document.quotation_list, document.owner_id
        )
    if document.deal_id is not None:
        return can_edit_deal(user, document.deal)
    return False


def visible_quotations_for(user):
    """利用者が閲覧可能な見積書の QuerySet を返す（§8.5）。"""
    return _visible_documents_for(user, Quotation, "quotations.view_quotation")


def can_view_quotation(user, quotation: Quotation) -> bool:
    """見積書の閲覧権限判定（§8.5）。"""
    return _can_view_document(user, quotation, "quotations.view_quotation")


def can_edit_quotation(user, quotation: Quotation) -> bool:
    """見積書の編集権限判定（§8.5）。"""
    return _can_edit_document(
        user,
        quotation,
        view_perm="quotations.view_quotation",
        change_perm="quotations.change_quotation",
    )


def can_finalize_quotation(user, quotation: Quotation) -> bool:
    """見積書の確定権限判定（見積の確定権限 かつ 帳票を編集できる、§8.5）。"""
    if not _is_active_authenticated(user) or quotation is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.has_perm("quotations.finalize_quotation") and can_edit_quotation(
        user, quotation
    )


def visible_invoices_for(user):
    """利用者が閲覧可能な請求書の QuerySet を返す（§8.5）。"""
    return _visible_documents_for(user, Invoice, "quotations.view_invoice")


def can_view_invoice(user, invoice: Invoice) -> bool:
    """請求書の閲覧権限判定（§8.5）。"""
    return _can_view_document(user, invoice, "quotations.view_invoice")


def can_edit_invoice(user, invoice: Invoice) -> bool:
    """請求書の編集権限判定（§8.5）。"""
    return _can_edit_document(
        user,
        invoice,
        view_perm="quotations.view_invoice",
        change_perm="quotations.change_invoice",
    )


def can_finalize_invoice(user, invoice: Invoice) -> bool:
    """請求書の確定権限判定（請求書の確定権限 かつ 帳票を編集できる、§8.5）。"""
    if not _is_active_authenticated(user) or invoice is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    return user.has_perm("quotations.finalize_invoice") and can_edit_invoice(
        user, invoice
    )


def can_create_invoice_from_quotation(user, quotation: Quotation) -> bool:
    """受注済み見積書から請求書を作成できるか判定する（4-2：連動=can_edit_deal、リスト選択+案件=有効かつ編集者以上）。"""
    if not _is_active_authenticated(user) or quotation is None:
        return False
    if quotation.status != QuotationStatus.WON or quotation.is_archived:
        return False
    if quotation.deal_id is not None and quotation.deal.is_archived:
        return False
    if not user.has_perm("quotations.add_invoice"):
        return False
    if not can_view_quotation(user, quotation):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if quotation.deal_id is not None:
        if quotation.quotation_list_id is None:
            return can_edit_deal(user, quotation.deal)
        return (
            not quotation.quotation_list.is_disabled
            and editable_quotation_list_ids(user)
            .filter(pk=quotation.quotation_list_id)
            .exists()
        )
    return True


def can_view_cost(user, quotation: Quotation) -> bool:
    """原価は、その見積書を閲覧できる人に見える（閲覧のみの人も含む）。"""
    return can_view_quotation(user, quotation)


def can_manage_company_profile(user) -> bool:
    """自社設定・自社口座・税区分の管理権限判定（§13.1）。"""
    if not _is_active_authenticated(user):
        return False
    return user.has_perm("quotations.manage_company_profile")


def can_manage_item(user) -> bool:
    """品目・カテゴリーの登録・編集権限判定（§13.1 / §13.2）。"""
    if not _is_active_authenticated(user):
        return False
    return user.has_perm("quotations.manage_item")


def can_view_item_list(user) -> bool:
    """品目一覧の閲覧権限判定（見積または請求の閲覧権限、または品目の管理権限、§13.1）。"""
    if not _is_active_authenticated(user):
        return False
    return (
        user.has_perm("quotations.view_quotation")
        or user.has_perm("quotations.view_invoice")
        or user.has_perm("quotations.manage_item")
    )


def can_view_item_cost(user) -> bool:
    """品目の標準仕入れ単価・社内メモの表示判定（見積の閲覧権限か品目の管理の権限、§5.9 / §13.1）。"""
    if not _is_active_authenticated(user):
        return False
    return (
        user.has_perm("quotations.view_quotation")
        or user.has_perm("quotations.manage_item")
    )


def can_view_deal_cost(user, deal) -> bool:
    """案件詳細の見積粗利の表示判定（見積の閲覧権限 かつ 案件を閲覧できる、§13.1 / §13.3）。"""
    if not _is_active_authenticated(user):
        return False
    if not user.has_perm("quotations.view_quotation"):
        return False
    return can_view_deal(user, deal)


def editable_document_ids_for(user, docs, perm_name: str) -> set:
    """一覧表示用に、複数帳票（select_related('deal', 'quotation_list')推奨）の編集可否を返す（§8.5）。"""
    docs_list = list(docs)
    if not docs_list or not _is_active_authenticated(user):
        return set()
    if getattr(user, "is_superuser", False):
        return {doc.pk for doc in docs_list}
    view_perm = (
        "quotations.view_invoice"
        if perm_name.endswith("invoice")
        else "quotations.view_quotation"
    )
    if not (user.has_perm(view_perm) and user.has_perm(perm_name)):
        return set()

    acl_ids = {
        doc.quotation_list.access_list_id
        for doc in docs_list
        if doc.quotation_list_id is not None
    }
    role_map = (
        dict(
            AccessListUserRole.objects.filter(
                access_list_id__in=acl_ids,
                user_id=user.pk,
            ).values_list("access_list_id", "role")
        )
        if acl_ids
        else {}
    )

    editable_ids = set()
    deal_edit_cache: dict = {}
    for doc in docs_list:
        if doc.quotation_list_id is not None:
            role = role_map.get(doc.quotation_list.access_list_id)
            if role == AclRole.ADMIN:
                editable_ids.add(doc.pk)
            elif role == AclRole.EDITOR:
                if (
                    doc.quotation_list.edit_scope != QuotationList.EditScope.CREATOR_ONLY
                    or doc.owner_id == user.pk
                ):
                    editable_ids.add(doc.pk)
        elif doc.deal_id is not None:
            if doc.deal_id not in deal_edit_cache:
                deal_edit_cache[doc.deal_id] = can_edit_deal(user, doc.deal)
            if deal_edit_cache[doc.deal_id]:
                editable_ids.add(doc.pk)
    return editable_ids


_CHANGE_ACCESS_RIGHT_QUOTATION_STATUSES = (
    QuotationStatus.DRAFT,
    QuotationStatus.FINALIZED,
    QuotationStatus.SUBMITTED,
    QuotationStatus.WON,
)


def can_change_quotation_access_right(user, quotation: Quotation | None) -> bool:
    """見積書のアクセス権（見積リスト／案件に連動）を変更できるか判定する（§4.12.4）。"""
    if not _is_active_authenticated(user) or quotation is None:
        return False
    if quotation.is_archived or quotation.status not in _CHANGE_ACCESS_RIGHT_QUOTATION_STATUSES:
        return False
    if getattr(user, "is_superuser", False):
        return True
    if quotation.deal_id is not None and not can_edit_deal(user, quotation.deal):
        return False
    if quotation.status == QuotationStatus.DRAFT:
        return can_edit_quotation(user, quotation)
    return can_finalize_quotation(user, quotation)


def can_change_invoice_access_right(user, invoice: Invoice | None) -> bool:
    """請求書のアクセス権（見積リスト／案件に連動）を変更できるか判定する（§4.12.4）。"""
    if not _is_active_authenticated(user) or invoice is None:
        return False
    if invoice.is_archived or invoice.status == InvoiceStatus.CANCELLED:
        return False
    if getattr(user, "is_superuser", False):
        return True
    if invoice.deal_id is not None and not can_edit_deal(user, invoice.deal):
        return False
    if invoice.status == InvoiceStatus.DRAFT:
        return can_edit_invoice(user, invoice)
    return can_finalize_invoice(user, invoice)
