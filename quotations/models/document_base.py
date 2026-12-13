"""帳票明細の抽象モデル（見積項目・請求項目に共通、仕様書 §5.5 / 付録A.3）。"""

import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models

from quotations.checks import get_document_item_max_depth
from quotations.currencies import validate_decimal_precision_for_currency
from quotations.models.choices import DocumentItemType


class DocumentItemBase(models.Model):
    """見積項目と請求項目が継承する共通抽象モデル。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="親項目",
    )
    sort_order = models.IntegerField("並び順", default=0)
    item_type = models.CharField(
        "行種別",
        max_length=20,
        choices=DocumentItemType.choices,
    )
    name = models.CharField("名称", max_length=255)
    quantity = models.DecimalField(
        "数量", max_digits=12, decimal_places=3, null=True, blank=True
    )
    unit = models.CharField("単位", max_length=20, blank=True, default="")
    unit_price = models.DecimalField(
        "単価", max_digits=15, decimal_places=2, null=True, blank=True
    )
    amount = models.DecimalField(
        "金額", max_digits=15, decimal_places=2, null=True, blank=True
    )
    tax_category = models.ForeignKey(
        "quotations.TaxCategory",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="%(class)s_items",
        verbose_name="税区分",
    )
    tax_rate = models.DecimalField(
        "税率", max_digits=5, decimal_places=2, null=True, blank=True
    )
    item = models.ForeignKey(
        "quotations.Item",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="%(class)s_items",
        verbose_name="品目",
    )
    item_unit_price = models.DecimalField(
        "品目の単価（写し）",
        max_digits=15,
        decimal_places=2,
        null=True,
        blank=True,
    )
    note = models.CharField("備考（社外向け）", max_length=255, blank=True, default="")

    class Meta:
        abstract = True
        ordering = ["parent_id", "sort_order", "id"]

    def _get_parent_document(self):
        """親帳票オブジェクトを返す（サブクラスでオーバーライド可）。"""
        if hasattr(self, "quotation"):
            return self.quotation
        if hasattr(self, "invoice"):
            return self.invoice
        return None

    def _get_parent_document_id_pair(self):
        """(帳票FK名, 帳票ID) の組を返す。"""
        if hasattr(self, "quotation_id"):
            return ("quotation_id", self.quotation_id)
        if hasattr(self, "invoice_id"):
            return ("invoice_id", self.invoice_id)
        return (None, None)

    def get_depth(self) -> int:
        """自身の階層の深さを返す（親なし=1段目）。循環時は ValueError。"""
        depth = 1
        visited = {self.pk} if self.pk else set()
        curr = self.parent
        while curr is not None:
            if curr.pk in visited:
                raise ValueError("明細行の階層に循環があります。")
            visited.add(curr.pk)
            depth += 1
            curr = curr.parent
        return depth

    def _validate_item_type_fields(self, errors: dict) -> None:
        """§5.5 行種別ごとの必須・禁止項目を検証する。"""
        it = self.item_type
        if it == DocumentItemType.DETAIL:
            if self.quantity is None or self.quantity <= Decimal("0"):
                errors["quantity"] = "明細行の数量は 0 より大きい値を入力してください。"
            if self.unit_price is None or self.unit_price < Decimal("0"):
                errors["unit_price"] = "明細行の単価は 0 以上を入力してください。"
            if self.tax_category_id is None:
                errors["tax_category"] = "明細行には税区分が必須です。"
            return

        if it == DocumentItemType.DISCOUNT:
            if self.amount is None or self.amount >= Decimal("0"):
                errors["amount"] = "値引き行の金額は負の値を入力してください。"
            if self.tax_category_id is None:
                errors["tax_category"] = "値引き行には税区分が必須です。"
            for forbidden, label in (
                ("quantity", "数量"),
                ("unit_price", "単価"),
                ("item", "品目"),
                ("item_unit_price", "品目の単価（写し）"),
            ):
                if getattr(self, forbidden) is not None:
                    errors[forbidden] = f"値引き行に{label}は指定できません。"
            return

        if it in (DocumentItemType.HEADING, DocumentItemType.NOTE):
            type_label = "見出し行" if it == DocumentItemType.HEADING else "メモ行"
            for forbidden, label in (
                ("quantity", "数量"),
                ("unit_price", "単価"),
                ("amount", "金額"),
                ("tax_category", "税区分"),
                ("item", "品目"),
                ("item_unit_price", "品目の単価（写し）"),
            ):
                if getattr(self, forbidden) is not None:
                    errors[forbidden] = f"{type_label}に{label}は指定できません。"

    def _validate_hierarchy(self, errors: dict) -> None:
        """§5.5 階層のルール（同じ帳票の見出し行のみ・循環禁止・最大段数）を検証する。"""
        if self.parent_id is None:
            return
        if self.pk and self.parent_id == self.pk:
            errors["parent"] = "自分自身を親項目には指定できません。"
            return

        parent_obj = self.parent
        fk_name, doc_id = self._get_parent_document_id_pair()
        if fk_name and doc_id and getattr(parent_obj, fk_name, None) != doc_id:
            errors["parent"] = "異なる帳票の行を親項目には指定できません。"
            return

        if parent_obj.item_type != DocumentItemType.HEADING:
            errors["parent"] = "親項目に指定できるのは見出し行だけです。"
            return

        try:
            depth = self.get_depth()
        except ValueError as exc:
            errors["parent"] = str(exc)
            return

        max_depth = get_document_item_max_depth()
        if depth > max_depth:
            errors["parent"] = f"明細の階層は最大 {max_depth} 段までです。"

    def clean(self):
        super().clean()
        errors = {}
        self._validate_item_type_fields(errors)
        self._validate_hierarchy(errors)

        doc = self._get_parent_document()
        if doc is not None and getattr(doc, "currency", None):
            currency = doc.currency
            if (
                self.unit_price is not None
                and not validate_decimal_precision_for_currency(self.unit_price, currency)
            ):
                errors["unit_price"] = (
                    f"単価の小数桁が帳票の通貨（{currency}）の仕様を超えています。"
                )
            if (
                self.item_type == DocumentItemType.DISCOUNT
                and self.amount is not None
                and not validate_decimal_precision_for_currency(self.amount, currency)
            ):
                errors["amount"] = (
                    f"値引き金額の小数桁が帳票の通貨（{currency}）の仕様を超えています。"
                )

        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.name
