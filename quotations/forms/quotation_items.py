"""見積項目（明細の追加・編集・種別変更）のフォーム定義（仕様書 §5.5 / §7.1〜7.4）。"""

from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError

from quotations.currencies import get_currency_decimal_places
from quotations.models import DocumentItemType, QuotationItem, TaxCategory


def format_decimal_for_input(value: Decimal | None, decimal_places: int | None = None) -> str:
    """Decimal 値を入力欄の初期表示用に整形する（円は整数、数量は不要な末尾0を除く）。"""
    if value is None:
        return ""
    dec = Decimal(value)
    if decimal_places is not None:
        quantum = Decimal("1") if decimal_places <= 0 else Decimal("1").scaleb(-decimal_places)
        return str(dec.quantize(quantum))
    normalized = dec.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


class QuotationItemForm(forms.Form):
    """見積項目 1 行分の追加・編集・種別変更フォーム（行種別ごとに項目を制御）。"""

    item_type = forms.ChoiceField(
        label="行種別",
        choices=DocumentItemType.choices,
        widget=forms.Select(attrs={"class": "app-select app-input", "data-role": "item-type"}),
    )
    parent = forms.ModelChoiceField(
        label="親項目（見出し行）",
        queryset=QuotationItem.objects.none(),
        required=False,
        empty_label="（最上位 / 親なし）",
        widget=forms.Select(attrs={"class": "app-select app-input", "data-role": "item-parent"}),
    )
    name = forms.CharField(
        label="名称・内容",
        max_length=255,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "品名・見出し名・値引き名・メモ内容"}
        ),
    )
    quantity = forms.DecimalField(
        label="数量",
        max_digits=12,
        decimal_places=3,
        required=False,
        widget=forms.NumberInput(
            attrs={"class": "app-input", "step": "any", "min": "0"}
        ),
    )
    unit = forms.CharField(
        label="単位",
        max_length=20,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "式・台"}
        ),
    )
    unit_price = forms.DecimalField(
        label="単価",
        max_digits=15,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"class": "app-input", "step": "any", "min": "0"}
        ),
    )
    amount = forms.DecimalField(
        label="金額（値引き：負の値）",
        max_digits=15,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"class": "app-input", "step": "any", "placeholder": "-10000"}
        ),
    )
    tax_category = forms.ModelChoiceField(
        label="税区分",
        queryset=TaxCategory.objects.none(),
        required=False,
        empty_label="---------",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    cost_unit_price = forms.DecimalField(
        label="仕入れ単価",
        max_digits=15,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"class": "app-input", "step": "any", "min": "0", "data-role": "cost-unit-price"}
        ),
    )
    margin_rate = forms.DecimalField(
        label="粗利率（%）",
        max_digits=7,
        decimal_places=2,
        required=False,
        widget=forms.NumberInput(
            attrs={"class": "app-input", "step": "0.01", "data-role": "margin-rate"}
        ),
    )
    note = forms.CharField(
        label="備考（社外向け）",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "備考（社外向け）"}
        ),
    )

    def __init__(
        self,
        *args,
        quotation,
        instance: QuotationItem | None = None,
        can_view_cost: bool = True,
        default_margin_rate: Decimal | None = None,
        edited_field: str = "",
        **kwargs,
    ):
        self.quotation = quotation
        self.instance = instance
        self.can_view_cost = can_view_cost
        self.edited_field = edited_field
        decimal_places = get_currency_decimal_places(quotation.currency)

        super().__init__(*args, **kwargs)

        self.fields["parent"].queryset = quotation.items.filter(
            item_type=DocumentItemType.HEADING
        ).order_by("sort_order", "id")

        active_taxes = TaxCategory.objects.filter(is_active=True).order_by("sort_order", "id")
        self.fields["tax_category"].queryset = active_taxes

        if decimal_places <= 0:
            self.fields["unit_price"].widget.attrs["step"] = "1"
            self.fields["cost_unit_price"].widget.attrs["step"] = "1"
            self.fields["amount"].widget.attrs["step"] = "1"

        if instance is not None:
            self.fields["item_type"].initial = instance.item_type
            self.fields["parent"].initial = instance.parent_id
            self.fields["name"].initial = instance.name
            self.fields["quantity"].initial = format_decimal_for_input(instance.quantity)
            self.fields["unit"].initial = instance.unit
            self.fields["unit_price"].initial = format_decimal_for_input(
                instance.unit_price, decimal_places
            )
            self.fields["amount"].initial = (
                format_decimal_for_input(instance.amount, decimal_places)
                if instance.item_type == DocumentItemType.DISCOUNT
                else ""
            )
            self.fields["tax_category"].initial = instance.tax_category_id
            if can_view_cost:
                self.fields["cost_unit_price"].initial = format_decimal_for_input(
                    instance.cost_unit_price, decimal_places
                )
                self.fields["margin_rate"].initial = (
                    format_decimal_for_input(instance.margin_rate)
                    if instance.margin_rate is not None
                    else (
                        format_decimal_for_input(default_margin_rate)
                        if default_margin_rate is not None
                        else ""
                    )
                )
            self.fields["note"].initial = instance.note
        else:
            default_tax = active_taxes.filter(is_default=True).first()
            self.fields["item_type"].initial = DocumentItemType.DETAIL
            if default_tax is not None:
                self.fields["tax_category"].initial = default_tax.pk
            self.fields["quantity"].initial = "1"
            if default_margin_rate is not None:
                self.fields["margin_rate"].initial = format_decimal_for_input(
                    default_margin_rate
                )

    def clean(self):
        cleaned = super().clean()
        item_type = cleaned.get("item_type")

        if item_type in (DocumentItemType.HEADING, DocumentItemType.NOTE):
            cleaned["quantity"] = None
            cleaned["unit"] = ""
            cleaned["unit_price"] = None
            cleaned["amount"] = None
            cleaned["tax_category"] = None
            cleaned["cost_unit_price"] = None
            cleaned["margin_rate"] = None
            return cleaned

        if item_type == DocumentItemType.DISCOUNT:
            cleaned["quantity"] = None
            cleaned["unit"] = ""
            cleaned["unit_price"] = None
            cleaned["cost_unit_price"] = None
            cleaned["margin_rate"] = None
            if cleaned.get("amount") is None:
                self.add_error("amount", "値引き行の金額（負の値）を入力してください。")
            elif cleaned["amount"] >= Decimal("0"):
                self.add_error("amount", "値引き行の金額は 0 未満の負の値を入力してください。")
            if cleaned.get("tax_category") is None:
                self.add_error("tax_category", "値引き行には税区分が必須です。")
            return cleaned

        if item_type == DocumentItemType.DETAIL:
            cleaned["amount"] = None
            if cleaned.get("quantity") is None or cleaned["quantity"] <= Decimal("0"):
                self.add_error("quantity", "明細行の数量は 0 より大きい値を入力してください。")
            if cleaned.get("tax_category") is None:
                self.add_error("tax_category", "明細行には税区分が必須です。")

            unit_price = cleaned.get("unit_price")
            cost_unit_price = cleaned.get("cost_unit_price")
            margin_rate = cleaned.get("margin_rate")

            if unit_price is None and (cost_unit_price is None or margin_rate is None):
                self.add_error(
                    "unit_price",
                    "単価を入力してください（仕入れ単価と粗利率の両方を入力すると単価を自動計算します）。",
                )
            elif unit_price is not None and unit_price < Decimal("0"):
                self.add_error("unit_price", "単価は 0 以上を入力してください。")

        return cleaned

    def compute_recalc_from_margin(self) -> bool:
        """粗利率入力から単価を再計算すべきかどうかを判定する（§7.2）。"""
        cd = self.cleaned_data
        if cd.get("item_type") != DocumentItemType.DETAIL:
            return False
        unit_price = cd.get("unit_price")
        cost_unit_price = cd.get("cost_unit_price")
        margin_rate = cd.get("margin_rate")
        if cost_unit_price is None or margin_rate is None:
            return False
        if unit_price is None:
            return True
        if self.edited_field == "margin_rate":
            return True
        if self.instance is not None:
            unit_unchanged = unit_price == self.instance.unit_price
            margin_changed = margin_rate != self.instance.margin_rate
            if unit_unchanged and margin_changed:
                return True
        return False


def apply_validation_error_to_form(form: forms.Form, exc: ValidationError) -> None:
    """サービス層・モデル層の ValidationError をフォームエラーへ転記する。"""
    if hasattr(exc, "message_dict"):
        for field, msgs in exc.message_dict.items():
            target = field if field in form.fields else None
            for msg in msgs:
                form.add_error(target, msg)
    else:
        for msg in exc.messages:
            form.add_error(None, msg)


class QuotationOverheadForm(forms.Form):
    """諸経費計算フォーム（§7.5）。"""

    rate_percent = forms.DecimalField(
        label="諸経費料率（%）",
        max_digits=7,
        decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(
            attrs={"class": "app-input", "step": "0.01", "min": "0", "placeholder": "例: 10"}
        ),
    )
    parent = forms.ModelChoiceField(
        label="対象範囲",
        queryset=QuotationItem.objects.none(),
        required=False,
        empty_label="見積全体の明細行（最上位末尾に追加）",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    name = forms.CharField(
        label="明細名称",
        max_length=255,
        initial="諸経費",
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )

    def __init__(self, *args, quotation, **kwargs):
        self.quotation = quotation
        super().__init__(*args, **kwargs)
        self.fields["parent"].queryset = quotation.items.filter(
            item_type=DocumentItemType.HEADING
        ).order_by("sort_order", "id")


class QuotationBulkMarginForm(forms.Form):
    """粗利率一括変更フォーム（§7.2）。"""

    margin_rate = forms.DecimalField(
        label="新しい粗利率（%）",
        max_digits=7,
        decimal_places=2,
        widget=forms.NumberInput(
            attrs={
                "class": "app-input",
                "step": "0.01",
                "min": "0",
                "max": "99.99",
                "placeholder": "0 以上 100 未満",
            }
        ),
    )

