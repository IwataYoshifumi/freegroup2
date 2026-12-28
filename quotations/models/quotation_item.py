"""見積項目モデル（仕様書 §7.1 / 付録A.3）。"""

from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from quotations.currencies import validate_decimal_precision_for_currency
from quotations.models.choices import DocumentItemType
from quotations.models.document_base import DocumentItemBase


class QuotationItem(DocumentItemBase):
    """見積書の明細・見出し・値引き・メモ行。"""

    quotation = models.ForeignKey(
        "quotations.Quotation",
        on_delete=models.CASCADE,
        related_name="items",
        verbose_name="見積書",
    )
    cost_unit_price = models.DecimalField(
        "仕入れ単価",
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    item_cost_unit_price = models.DecimalField(
        "品目の仕入れ単価（写し）",
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    margin_rate = models.DecimalField(
        "粗利率",
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
    )
    is_overhead = models.BooleanField("諸経費行", default=False)
    overhead_meta = models.JSONField("諸経費計算元データ", default=dict, blank=True)

    class Meta:
        ordering = ["parent_id", "sort_order", "id"]
        verbose_name = "見積項目"
        verbose_name_plural = "見積項目"

    def clean(self):
        super().clean()
        errors = {}
        if self.item_type != DocumentItemType.DETAIL:
            for forbidden, label in (
                ("cost_unit_price", "仕入れ単価"),
                ("item_cost_unit_price", "品目の仕入れ単価（写し）"),
                ("margin_rate", "粗利率"),
            ):
                if getattr(self, forbidden) is not None:
                    errors[forbidden] = f"{self.get_item_type_display()}行に{label}は指定できません。"

        if self.cost_unit_price is not None and self.quotation_id:
            if not validate_decimal_precision_for_currency(
                self.cost_unit_price, self.quotation.currency
            ):
                errors["cost_unit_price"] = (
                    f"仕入れ単価の小数桁が通貨（{self.quotation.currency}）の仕様を超えています。"
                )

        if errors:
            raise ValidationError(errors)
