"""見積書DB の権限・閲覧範囲・原価表示の判定関数（仕様書 §13.1 / §14-3〜5）。

判定関数はすべて権限とデータ範囲（案件・作成者・グループ）のみを判定し、
帳票の状態（下書き・確定など）は見ない（§13.1 / v0.6.10）。
"""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q

from deals.permissions import can_edit_deal, can_view_deal, visible_deals_for
from permissions.models import AclRole
from quotations.models import Invoice, Quotation, QuotationList

DOCUMENT_ADMIN_GROUP_NAME = "document_admin"


def accessible_quotation_list_ids(user):
    """閲覧可能な QuotationList の ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§4.12.5 / §6.2）。"""
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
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
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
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
    """一覧表示用に、複数帳票（select_related('deal')済み）の編集可否を返す（§6.2 / §13.1）。"""
    docs_list = list(docs)
    if not docs_list or not user or not user.is_authenticated:
        return set()
    if is_document_admin(user):
        return {doc.pk for doc in docs_list}
    if not user.has_perm(perm_name):
        return set()

    editable_ids = set()
    deal_edit_cache: dict = {}
    for doc in docs_list:
        if doc.deal_id is None:
            if doc.created_by_id == user.id:
                editable_ids.add(doc.pk)
        else:
            if doc.deal_id not in deal_edit_cache:
                deal_edit_cache[doc.deal_id] = can_edit_deal(user, doc.deal)
            if deal_edit_cache[doc.deal_id]:
                editable_ids.add(doc.pk)
    return editable_ids
