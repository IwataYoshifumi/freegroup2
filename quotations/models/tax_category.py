"""税区分モデル（仕様書 §5.3 / 付録A.2）。"""

import uuid

from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from decimal import Decimal

from quotations.models.choices import TaxCategoryKind


class TaxCategory(models.Model):
    """税区分（標準税率・軽減税率・非課税・免税）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("名称", max_length=100)
    kind = models.CharField("種類", max_length=20, choices=TaxCategoryKind.choices)
    rate = models.DecimalField(
        "税率",
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    print_label = models.CharField("印字名", max_length=50)
    is_default = models.BooleanField("既定", default=False)
    is_reduced = models.BooleanField("軽減税率", default=False)
    sort_order = models.IntegerField("並び順", default=0)
    is_active = models.BooleanField("有効", default=True)

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = "税区分"
        verbose_name_plural = "税区分"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True, is_active=True),
                name="unique_active_default_tax_category",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(is_default=False, is_reduced=False)
                    | models.Q(kind=TaxCategoryKind.TAXABLE)
                ),
                name="tax_category_default_or_reduced_only_taxable",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        kind=TaxCategoryKind.TAXABLE,
                        rate__isnull=False,
                        rate__gte=Decimal("0.00"),
                    )
                    | (~models.Q(kind=TaxCategoryKind.TAXABLE) & models.Q(rate__isnull=True))
                ),
                name="tax_category_rate_matches_kind",
            ),
            models.CheckConstraint(
                condition=models.Q(is_default=False) | models.Q(is_active=True),
                name="tax_category_default_must_be_active",
            ),
        ]

    def is_used(self) -> bool:
        """見積項目・請求項目・品目（既定の税区分）のいずれかで参照済みか返す（§5.3）。"""
        if not self.pk:
            return False
        return (
            self.quotationitem_items.exists()
            or self.invoiceitem_items.exists()
            or self.items.exists()
        )

    def clean(self):
        super().clean()
        errors = {}

        if self.kind == TaxCategoryKind.TAXABLE:
            if self.rate is None:
                errors["rate"] = "課税の税区分には税率が必須です。"
            elif self.rate < Decimal("0.00"):
                errors["rate"] = "税率は 0 以上を指定してください。"
        else:
            if self.rate is not None:
                errors["rate"] = "非課税・免税の税区分に税率は設定できません。"
            if self.is_default:
                errors["is_default"] = "既定にできるのは課税の税区分だけです。"
            if self.is_reduced:
                errors["is_reduced"] = "軽減税率にできるのは課税の税区分だけです。"

        if self.is_default and not self.is_active:
            errors["is_active"] = "既定の税区分は無効にできません。"

        if self.pk and TaxCategory.objects.filter(pk=self.pk).exists():
            orig = TaxCategory.objects.get(pk=self.pk)
            if orig.is_used():
                if self.kind != orig.kind:
                    errors["kind"] = "使用済みの税区分は種類を変更できません。"
                if self.rate != orig.rate:
                    errors["rate"] = "使用済みの税区分は税率を変更できません。"
                if self.is_reduced != orig.is_reduced:
                    errors["is_reduced"] = (
                        "使用済みの税区分は軽減税率の設定を変更できません。"
                    )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.name
