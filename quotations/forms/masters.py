"""マスタ系フォーム（自社設定・品目・カテゴリー、仕様書 §5.1 / §5.9 / §5.10）。"""

from django import forms
from django.db.models import Q

from quotations.currencies import get_enabled_currency_choices
from quotations.models import BankAccount, CompanyProfile, Item, ItemCategory, TaxCategory


class CompanyProfileForm(forms.ModelForm):
    """自社設定の編集フォーム。"""

    default_currency = forms.ChoiceField(
        label="既定通貨",
        choices=(),
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    class Meta:
        model = CompanyProfile
        fields = [
            "company_name",
            "postal_code",
            "address",
            "phone",
            "fax",
            "email",
            "website",
            "logo",
            "seal_image",
            "registration_number",
            "default_currency",
            "amount_rounding",
            "tax_rounding",
            "quotation_valid_days",
            "default_payment_terms",
            "quotation_default_note",
            "invoice_default_note",
            "quotation_prefix",
            "invoice_prefix",
            "email_signature",
        ]
        widgets = {
            "company_name": forms.TextInput(attrs={"class": "app-input"}),
            "postal_code": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 460-0001"}),
            "address": forms.TextInput(attrs={"class": "app-input"}),
            "phone": forms.TextInput(attrs={"class": "app-input"}),
            "fax": forms.TextInput(attrs={"class": "app-input"}),
            "email": forms.EmailInput(attrs={"class": "app-input"}),
            "website": forms.TextInput(attrs={"class": "app-input"}),
            "logo": forms.ClearableFileInput(attrs={"class": "app-input"}),
            "seal_image": forms.ClearableFileInput(attrs={"class": "app-input"}),
            "registration_number": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: T1234567890123"}),
            "amount_rounding": forms.Select(attrs={"class": "app-select app-input"}),
            "tax_rounding": forms.Select(attrs={"class": "app-select app-input"}),
            "quotation_valid_days": forms.NumberInput(attrs={"class": "app-input", "min": 0, "max": 3650}),
            "default_payment_terms": forms.TextInput(attrs={"class": "app-input"}),
            "quotation_default_note": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
            "invoice_default_note": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
            "quotation_prefix": forms.TextInput(attrs={"class": "app-input"}),
            "invoice_prefix": forms.TextInput(attrs={"class": "app-input"}),
            "email_signature": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["default_currency"].choices = get_enabled_currency_choices()


class ItemCategoryForm(forms.ModelForm):
    """品目カテゴリーの登録・編集フォーム。"""

    class Meta:
        model = ItemCategory
        fields = ["name", "sort_order", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "app-input"}),
            "sort_order": forms.NumberInput(attrs={"class": "app-input"}),
        }


class ItemForm(forms.ModelForm):
    """品目の登録・編集フォーム。"""

    currency = forms.ChoiceField(
        label="通貨",
        choices=(),
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    class Meta:
        model = Item
        fields = [
            "name",
            "maker_name",
            "model_number",
            "category",
            "unit",
            "currency",
            "standard_unit_price",
            "standard_cost_unit_price",
            "default_tax_category",
            "sort_order",
            "is_active",
            "memo",
        ]
        widgets = {
            "name": forms.TextInput(attrs={"class": "app-input"}),
            "maker_name": forms.TextInput(attrs={"class": "app-input"}),
            "model_number": forms.TextInput(attrs={"class": "app-input"}),
            "category": forms.Select(attrs={"class": "app-select app-input"}),
            "unit": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 台、式、時間"}),
            "standard_unit_price": forms.NumberInput(attrs={"class": "app-input", "step": "any", "min": 0}),
            "standard_cost_unit_price": forms.NumberInput(attrs={"class": "app-input", "step": "any", "min": 0}),
            "default_tax_category": forms.Select(attrs={"class": "app-select app-input"}),
            "sort_order": forms.NumberInput(attrs={"class": "app-input"}),
            "memo": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["currency"].choices = get_enabled_currency_choices()
        if not self.instance.pk and not self.is_bound:
            profile = CompanyProfile.load()
            self.initial.setdefault("currency", profile.default_currency)

        # カテゴリー・税区分は有効なものを選べるようにする（編集時は既存の選択値を維持）
        cat_filter = Q(is_active=True)
        if self.instance.pk and self.instance.category_id:
            cat_filter |= Q(pk=self.instance.category_id)
        self.fields["category"].queryset = ItemCategory.objects.filter(cat_filter)
        self.fields["category"].required = False

        tax_filter = Q(is_active=True)
        if self.instance.pk and self.instance.default_tax_category_id:
            tax_filter |= Q(pk=self.instance.default_tax_category_id)
        self.fields["default_tax_category"].queryset = TaxCategory.objects.filter(tax_filter)
        self.fields["default_tax_category"].required = False


class BankAccountForm(forms.ModelForm):
    """自社口座の登録・編集フォーム（無効化・削除は別操作/禁止、§5.2）。"""

    class Meta:
        model = BankAccount
        fields = [
            "bank_name",
            "branch_name",
            "account_type",
            "account_number",
            "account_holder",
            "is_default",
            "sort_order",
        ]
        widgets = {
            "bank_name": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: みずほ銀行"}),
            "branch_name": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 東京営業部"}),
            "account_type": forms.Select(attrs={"class": "app-select app-input"}),
            "account_number": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 1234567"}),
            "account_holder": forms.TextInput(attrs={"class": "app-input", "placeholder": "例: カ）フリーグループ"}),
            "sort_order": forms.NumberInput(attrs={"class": "app-input"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.instance.is_active:
            self.fields["is_default"].disabled = True
            self.fields["is_default"].help_text = "無効な口座は既定に設定できません。"
