"""品目モデル（仕様書 §5.9 / 付録A.2-2）。"""

import uuid
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models

from quotations.currencies import CURRENCIES, validate_decimal_precision_for_currency


class Item(models.Model):
    """品目マスタ（明細作成時にコピーする雛形、自動連動なし）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("品名", max_length=255)
    maker_name = models.CharField("メーカー名", max_length=100, blank=True, default="")
    model_number = models.CharField(
        "型番",
        max_length=100,
        blank=True,
        default="",
    )
    category = models.ForeignKey(
        "quotations.ItemCategory",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="items",
        verbose_name="カテゴリー",
    )
    unit = models.CharField("単位", max_length=20, blank=True, default="")
    currency = models.CharField("通貨", max_length=3, default="JPY")
    standard_unit_price = models.DecimalField(
        "標準単価",
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    standard_cost_unit_price = models.DecimalField(
        "標準仕入れ単価",
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.00"))],
    )
    default_tax_category = models.ForeignKey(
        "quotations.TaxCategory",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="items",
        verbose_name="既定の税区分",
    )
    sort_order = models.IntegerField("並び順", default=0)
    is_active = models.BooleanField("有効", default=True)
    memo = models.TextField("社内メモ", blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="作成者",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="更新者",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = "品目"
        verbose_name_plural = "品目"
        constraints = [
            models.UniqueConstraint(
                fields=["model_number"],
                condition=~models.Q(model_number=""),
                name="unique_non_empty_item_model_number",
            ),
        ]
        permissions = [
            ("manage_item", "品目を管理できる"),
        ]

    def clean(self):
        super().clean()
        errors = {}
        currency = (self.currency or "").strip().upper()
        self.currency = currency

        if currency not in CURRENCIES:
            errors["currency"] = f"未対応の通貨コードです: {currency}"
        else:
            if (
                self.standard_unit_price is not None
                and not validate_decimal_precision_for_currency(
                    self.standard_unit_price, currency
                )
            ):
                errors["standard_unit_price"] = (
                    f"標準単価の小数桁が通貨（{currency}）の仕様を超えています。"
                )
            if (
                self.standard_cost_unit_price is not None
                and not validate_decimal_precision_for_currency(
                    self.standard_cost_unit_price, currency
                )
            ):
                errors["standard_cost_unit_price"] = (
                    f"標準仕入れ単価の小数桁が通貨（{currency}）の仕様を超えています。"
                )

        if self.standard_unit_price is not None and self.standard_unit_price < Decimal("0"):
            errors["standard_unit_price"] = "標準単価は 0 以上で入力してください。"
        if (
            self.standard_cost_unit_price is not None
            and self.standard_cost_unit_price < Decimal("0")
        ):
            errors["standard_cost_unit_price"] = (
                "標準仕入れ単価は 0 以上で入力してください。"
            )

        if self.default_tax_category_id and not self.default_tax_category.is_active:
            orig_tax_id = None
            if self.pk:
                orig_tax_id = (
                    Item.objects.filter(pk=self.pk)
                    .values_list("default_tax_category_id", flat=True)
                    .first()
                )
            if orig_tax_id != self.default_tax_category_id:
                errors["default_tax_category"] = (
                    "無効な税区分は既定の税区分に設定できません。"
                )

        if errors:
            raise ValidationError(errors)

    @property
    def currency_display(self) -> str:
        """フォームと同じ通貨表示名（例: '日本円 (JPY)'）を返す。"""
        spec = CURRENCIES.get(self.currency)
        return spec.name if spec is not None else self.currency

    def validate_constraints(self, exclude=None):
        """型番の一意制約違反時に制約名を露出せず利用者向け文言を返す。"""
        try:
            super().validate_constraints(exclude=exclude)
        except ValidationError as exc:
            error_dict = getattr(exc, "error_dict", None)
            if error_dict:
                replaced = False
                new_dict = {}
                for field, errs in error_dict.items():
                    kept = []
                    for err in errs:
                        if "unique_non_empty_item_model_number" in "".join(err.messages):
                            replaced = True
                        else:
                            kept.append(err)
                    if kept:
                        new_dict[field] = kept
                if replaced:
                    new_dict.setdefault("model_number", []).append(
                        ValidationError(
                            "この型番の品目はすでに登録されています。",
                            code="unique",
                        )
                    )
                    raise ValidationError(new_dict)
            raise

    def __str__(self):
        if self.model_number:
            return f"{self.name} ({self.model_number})"
        return self.name
