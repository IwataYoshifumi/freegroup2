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
