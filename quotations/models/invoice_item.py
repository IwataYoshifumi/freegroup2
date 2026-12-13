"""請求項目モデル（仕様書 §10.1 / 付録A.3）。"""

from django.db import models

from quotations.models.document_base import DocumentItemBase


class InvoiceItem(DocumentItemBase):
    """請求書の明細・見出し・値引き・メモ行（原価項目は持たない）。"""

    invoice = models.ForeignKey(
        "quotations.Invoice",
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="請求書",
    )

    class Meta:
        ordering = ["parent_id", "sort_order", "id"]
        verbose_name = "請求項目"
        verbose_name_plural = "請求項目"
