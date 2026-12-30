"""見積書DB の権限・閲覧範囲・原価表示の判定関数（仕様書 §13.1 / §14-3〜5）。

判定関数はすべて権限とデータ範囲（案件・作成者・グループ）のみを判定し、
帳票の状態（下書き・確定など）は見ない（§13.1 / v0.6.10）。
"""

from django.db.models import Q

from deals.permissions import can_edit_deal, can_view_deal, visible_deals_for
from quotations.models import Invoice, Quotation

DOCUMENT_ADMIN_GROUP_NAME = "document_admin"


def is_document_admin(user) -> bool:
    """利用者がスーパーユーザーまたは帳票管理者グループ（document_admin）所属か返す（§13.1）。"""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return user.groups.filter(name=DOCUMENT_ADMIN_GROUP_NAME).exists()


def visible_quotations_for(user):
    """利用者が閲覧可能な見積書の QuerySet を返す（§13.1 / §14-3）。"""
    if not user or not user.is_authenticated:
        return Quotation.objects.none()
    if is_document_admin(user):
        return Quotation.objects.all()
    if not user.has_perm("quotations.view_quotation"):
        return Quotation.objects.none()
    return Quotation.objects.filter(
        Q(deal__in=visible_deals_for(user)) | Q(deal__isnull=True, created_by=user)
    ).distinct()


def can_view_quotation(user, quotation: Quotation) -> bool:
    """見積書の閲覧権限判定（§13.1 / §14-3）。"""
    if not user or not user.is_authenticated:
        return False
    if is_document_admin(user):
        return True
    if not user.has_perm("quotations.view_quotation"):
        return False
    if quotation.deal_id is not None:
        return can_view_deal(user, quotation.deal)
    return quotation.created_by_id == user.id


def can_edit_quotation(user, quotation: Quotation) -> bool:
    """見積書の編集権限判定（§13.1 / §14-4）。"""
    if not user or not user.is_authenticated:
        return False
    if is_document_admin(user):
        return True
    if not user.has_perm("quotations.change_quotation"):
        return False
    if quotation.deal_id is not None:
        return can_edit_deal(user, quotation.deal)
    return quotation.created_by_id == user.id


def can_finalize_quotation(user, quotation: Quotation) -> bool:
    """見積書の確定権限判定（見積の確定権限 かつ 帳票を編集できる、§6.2 / §13.1）。"""
    if not user or not user.is_authenticated:
        return False
    if is_document_admin(user):
        return True
    return user.has_perm("quotations.finalize_quotation") and can_edit_quotation(
        user, quotation
    )


def visible_invoices_for(user):
    """利用者が閲覧可能な請求書の QuerySet を返す（§13.1 / §14-3）。"""
    if not user or not user.is_authenticated:
        return Invoice.objects.none()
    if is_document_admin(user):
        return Invoice.objects.all()
    if not user.has_perm("quotations.view_invoice"):
        return Invoice.objects.none()
    return Invoice.objects.filter(
        Q(deal__in=visible_deals_for(user)) | Q(deal__isnull=True, created_by=user)
    ).distinct()


def can_view_invoice(user, invoice: Invoice) -> bool:
    """請求書の閲覧権限判定（§13.1 / §14-3）。"""
    if not user or not user.is_authenticated:
        return False
    if is_document_admin(user):
        return True
    if not user.has_perm("quotations.view_invoice"):
        return False
    if invoice.deal_id is not None:
        return can_view_deal(user, invoice.deal)
    return invoice.created_by_id == user.id


def can_edit_invoice(user, invoice: Invoice) -> bool:
    """請求書の編集権限判定（§13.1 / §14-4）。"""
    if not user or not user.is_authenticated:
        return False
    if is_document_admin(user):
        return True
    if not user.has_perm("quotations.change_invoice"):
        return False
    if invoice.deal_id is not None:
        return can_edit_deal(user, invoice.deal)
    return invoice.created_by_id == user.id


def can_finalize_invoice(user, invoice: Invoice) -> bool:
    """請求書の確定権限判定（請求書の確定権限 かつ 帳票を編集できる、§10.3 / §13.1）。"""
    if not user or not user.is_authenticated:
        return False
    if is_document_admin(user):
        return True
    return user.has_perm("quotations.finalize_invoice") and can_edit_invoice(
        user, invoice
    )


def can_view_cost(user, quotation: Quotation) -> bool:
    """原価は、その見積書を閲覧できる人に見える（閲覧のみの人も含む）。

    将来 AccessList 等で原価の閲覧範囲を分けたくなった時は、この関数の中だけを差し替える（§13.1 / §14-5）。
    """
    return can_view_quotation(user, quotation)


def can_manage_company_profile(user) -> bool:
    """自社設定・自社口座・税区分の管理権限判定（§13.1）。"""
    if not user or not user.is_authenticated:
        return False
    return user.has_perm("quotations.manage_company_profile")


def can_manage_item(user) -> bool:
    """品目・カテゴリーの登録・編集権限判定（§13.1 / §13.2）。"""
    if not user or not user.is_authenticated:
        return False
    return user.has_perm("quotations.manage_item")


def can_view_item_list(user) -> bool:
    """品目一覧の閲覧権限判定（見積または請求の閲覧権限、または品目の管理権限、§13.1）。"""
    if not user or not user.is_authenticated:
        return False
    return (
        user.has_perm("quotations.view_quotation")
        or user.has_perm("quotations.view_invoice")
        or user.has_perm("quotations.manage_item")
    )


def can_view_item_cost(user) -> bool:
    """品目の標準仕入れ単価・社内メモの表示判定（見積の閲覧権限か品目の管理の権限、§5.9 / §13.1）。"""
    if not user or not user.is_authenticated:
        return False
    return (
        user.has_perm("quotations.view_quotation")
        or user.has_perm("quotations.manage_item")
    )


def can_view_deal_cost(user, deal) -> bool:
    """案件詳細の見積粗利の表示判定（見積の閲覧権限 かつ 案件を閲覧できる、§13.1 / §13.3）。

    帳票管理者であっても案件を見られない場合は False となる（§13.3）。
    """
    if not user or not user.is_authenticated:
        return False
    if not user.has_perm("quotations.view_quotation"):
        return False
    return can_view_deal(user, deal)


def editable_document_ids_for(user, docs, perm_name: str) -> set:
    """一覧表示用に、複数帳票（select_related('deal')済み）の編集可否を定数クエリで判定する。"""
    docs_list = list(docs)
    if not docs_list or not user or not user.is_authenticated:
        return set()
    if is_document_admin(user):
        return {doc.pk for doc in docs_list}
    if not user.has_perm(perm_name):
        return set()

    visible_deal_ids = (
        set(
            visible_deals_for(user)
            .filter(
                pk__in={doc.deal_id for doc in docs_list if doc.deal_id is not None}
            )
            .values_list("pk", flat=True)
        )
        if any(doc.deal_id is not None for doc in docs_list)
        else set()
    )

    edit_all_deals = user.has_perm("deals.edit_all_deals")
    change_deal = user.has_perm("deals.change_deal")
    candidate_deal_ids = {
        doc.deal_id
        for doc in docs_list
        if (
            doc.deal_id is not None
            and doc.deal_id in visible_deal_ids
            and change_deal
            and not edit_all_deals
            and doc.deal.owner_id != user.id
        )
    }
    if candidate_deal_ids:
        from deals.models import DealUser

        editable_deal_user_ids = set(
            DealUser.objects.filter(
                deal_id__in=candidate_deal_ids,
                user=user,
                can_edit=True,
            ).values_list("deal_id", flat=True)
        )
    else:
        editable_deal_user_ids = set()

    editable_ids = set()
    for doc in docs_list:
        if doc.deal_id is None:
            if doc.created_by_id == user.id:
                editable_ids.add(doc.pk)
        elif doc.deal_id in visible_deal_ids and (
            edit_all_deals
            or (
                change_deal
                and (doc.deal.owner_id == user.id or doc.deal_id in editable_deal_user_ids)
            )
        ):
            editable_ids.add(doc.pk)
    return editable_ids
