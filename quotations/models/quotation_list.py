"""見積リストモデル（ACL設計方針 v1.29 §4.12.2 / §4.10 / 別表F）。"""

from django.db import models
from django.db.models import Q

from permissions.models import BaseAccessScopedList


class QuotationList(BaseAccessScopedList):
    """見積リスト（見積書・請求書共通、ACL設計方針 v1.29 §4.12.2）。"""

    class EditScope(models.TextChoices):
        CREATOR_ONLY = "creator_only", "作成者のみ"
        ALL_EDITORS = "all_editors", "編集者全員"

    access_list = models.ForeignKey(
        "permissions.AccessList",
        on_delete=models.PROTECT,
        related_name="quotation_lists",
        verbose_name="アクセスリスト",
    )
    edit_scope = models.CharField(
        "編集範囲",
        max_length=32,
        choices=EditScope.choices,
        default=EditScope.ALL_EDITORS,
    )

    class Meta:
        ordering = ["name"]
        verbose_name = "見積リスト"
        verbose_name_plural = "見積リスト"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="quotations_quotationlist_single_default",
            ),
            models.CheckConstraint(
                condition=Q(is_default=False) | Q(is_disabled=False),
                name="quotations_quotationlist_default_not_disabled",
            ),
        ]


def get_document_effective_access_list(document):
    """帳票の実効 AccessList を返す（見積リスト優先、空なら案件の案件リスト、§4.12.3）。"""
    if getattr(document, "quotation_list_id", None) is not None:
        return document.quotation_list.access_list
    if getattr(document, "deal_id", None) is not None:
        deal = document.deal
        if getattr(deal, "deal_list_id", None) is not None:
            return deal.deal_list.access_list
    return None


def get_document_access_right_display(document) -> str:
    """帳票詳細の基本情報に出す「アクセス権」表示文字列を返す。"""
    if getattr(document, "quotation_list_id", None) is not None:
        return document.quotation_list.name
    if getattr(document, "deal_id", None) is not None:
        return "案件に連動"
    return "-"

