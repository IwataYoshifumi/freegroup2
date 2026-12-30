"""請求書（ウィザード・ヘッダ編集・状態遷移・案件操作）のフォーム（仕様書 §10 / Step 6a）。"""

from datetime import date

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date

from companies.models import Company
from deals.models import Deal
from deals.permissions import can_edit_deal
from persons.models import Person
from quotations.currencies import get_currency_spec, get_enabled_currency_choices
from quotations.forms.quotations import (
    QuotationSendMailForm,
    _DealWithStageLabelField,
    configure_quotation_list_field,
    get_selectable_deals_queryset,
)
from quotations.models import BankAccount, CompanyProfile, Invoice, InvoiceStatus, QuotationList
from quotations.services.invoice_status import end_of_next_month


class InvoiceWizardContentForm(forms.Form):
    """請求書作成ウィザード ステップ 2「内容と確認」フォーム（§10.2 / §4.12.4 / §20-4）。"""

    quotation_list = forms.ModelChoiceField(
        label="見積リスト",
        queryset=QuotationList.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    title = forms.CharField(
        label="件名",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "請求書の件名を入力"}),
    )
    issued_on = forms.DateField(
        label="請求日",
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    transaction_on = forms.DateField(
        label="取引日",
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    due_on = forms.DateField(
        label="支払期限",
        required=False,
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    bank_accounts = forms.ModelMultipleChoiceField(
        label="振込先口座（最大5件）",
        queryset=BankAccount.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "js-bank-account-checkbox"}),
    )
    currency = forms.ChoiceField(
        label="通貨",
        choices=(),
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    note = forms.CharField(
        label="備考（社外向け）",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
    )
    memo = forms.CharField(
        label="社内メモ",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
    )

    def __init__(
        self,
        *args,
        fixed_currency: str | None = None,
        user=None,
        deal=None,
        source_quotation=None,
        **kwargs,
    ):
        self.fixed_currency = fixed_currency
        super().__init__(*args, **kwargs)

        has_deal = deal is not None
        can_link_deal = bool(has_deal and user is not None and can_edit_deal(user, deal))
        initial_ql = (
            source_quotation.quotation_list
            if (
                source_quotation is not None
                and source_quotation.quotation_list_id is not None
            )
            else None
        )
        configure_quotation_list_field(
            self,
            user=user,
            show_field=True,
            required=(not has_deal or not can_link_deal),
            empty_label=(
                "案件と同じアクセス権（案件に連動）"
                if can_link_deal
                else "--- 選択してください ---"
            ),
            initial_list=initial_ql,
        )

        active_accounts = BankAccount.objects.filter(is_active=True).order_by(
            "sort_order", "id"
        )
        self.fields["bank_accounts"].queryset = active_accounts

        if fixed_currency:
            spec = get_currency_spec(fixed_currency)
            self.fields["currency"].choices = [(fixed_currency, spec.name)]
            self.fields["currency"].required = False
            self.initial["currency"] = fixed_currency
        else:
            self.fields["currency"].choices = get_enabled_currency_choices()

        if not self.is_bound:
            profile = CompanyProfile.load()
            today = timezone.localdate()
            self.initial.setdefault("issued_on", today)
            self.initial.setdefault("transaction_on", today)
            raw_issued_on = self.initial.get("issued_on")
            if isinstance(raw_issued_on, date):
                base_issued_on = raw_issued_on
            elif isinstance(raw_issued_on, str):
                base_issued_on = parse_date(raw_issued_on) or today
            else:
                base_issued_on = today
            if "due_on" not in self.initial:
                self.initial["due_on"] = end_of_next_month(base_issued_on)
            default_banks = list(
                active_accounts.filter(is_default=True).values_list("pk", flat=True)[:5]
            )
            if default_banks:
                self.initial.setdefault("bank_accounts", default_banks)
            if not fixed_currency:
                self.initial.setdefault("currency", profile.default_currency)
            self.initial.setdefault("note", profile.invoice_default_note)

    def clean_currency(self):
        if self.fixed_currency:
            return self.fixed_currency
        return self.cleaned_data.get("currency")

    def clean_bank_accounts(self):
        accounts = list(self.cleaned_data.get("bank_accounts") or [])
        if len(accounts) > 5:
            raise ValidationError("振込先口座は最大5件まで選択できます。")
        return accounts

    def clean(self):
        cleaned = super().clean()
        issued_on = cleaned.get("issued_on")
        due_on = cleaned.get("due_on")
        if due_on is not None and issued_on is not None and due_on < issued_on:
            self.add_error("due_on", "支払期限は請求日以降の日付を指定してください。")
        return cleaned


class InvoiceHeaderForm(forms.Form):
    """下書き請求書のヘッダ編集フォーム（§10.1 / 検索画面選択対応）。"""

    company = forms.ModelChoiceField(
        label="宛先会社",
        queryset=Company.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )
    person = forms.ModelChoiceField(
        label="請求先担当者",
        queryset=Person.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )
    title = forms.CharField(
        label="件名",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    issued_on = forms.DateField(
        label="請求日",
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    transaction_on = forms.DateField(
        label="取引日",
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    due_on = forms.DateField(
        label="支払期限",
        required=False,
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    bank_accounts = forms.ModelMultipleChoiceField(
        label="振込先口座（最大5件）",
        queryset=BankAccount.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "js-bank-account-checkbox"}),
    )
    note = forms.CharField(
        label="備考（社外向け）",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
    )
    memo = forms.CharField(
        label="社内メモ",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
    )

    def __init__(self, *args, invoice: Invoice, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.invoice = invoice

        company_q = Q(status=Company.Status.ACTIVE)
        if invoice.company_id and invoice.company.status != Company.Status.MERGED:
            company_q |= Q(pk=invoice.company_id)
        self.fields["company"].queryset = Company.objects.filter(company_q).order_by(
            "organization"
        )

        visible_person_qs = (
            Person.objects.visible_for(user)
            if user is not None
            else Person.objects.all()
        )
        person_q = Q(
            pk__in=visible_person_qs.filter(status=Person.Status.ACTIVE).values("pk")
        )
        if invoice.person_id and invoice.person.status != Person.Status.MERGED:
            person_q |= Q(pk=invoice.person_id)
        self.fields["person"].queryset = Person.objects.filter(person_q).select_related(
            "primary_contact"
        )

        existing_bank_ids = list(invoice.bank_accounts.values_list("pk", flat=True))
        bank_q = Q(is_active=True)
        if existing_bank_ids:
            bank_q |= Q(pk__in=existing_bank_ids)
        self.fields["bank_accounts"].queryset = BankAccount.objects.filter(bank_q).order_by(
            "sort_order", "id"
        )

        if not self.is_bound:
            default_bank_ids = existing_bank_ids or list(
                BankAccount.objects.filter(is_active=True, is_default=True)
                .order_by("sort_order", "id")
                .values_list("pk", flat=True)[:5]
            )
            defaults = {
                "company": invoice.company_id,
                "person": invoice.person_id,
                "title": invoice.title,
                "issued_on": invoice.issued_on,
                "transaction_on": invoice.transaction_on,
                "due_on": invoice.due_on,
                "bank_accounts": default_bank_ids,
                "note": invoice.note,
                "memo": invoice.memo,
            }
            for key, val in defaults.items():
                self.initial.setdefault(key, val)

    def clean_bank_accounts(self):
        accounts = list(self.cleaned_data.get("bank_accounts") or [])
        if len(accounts) > 5:
            raise ValidationError("振込先口座は最大5件まで選択できます。")
        return accounts

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("company") is None and cleaned.get("person") is None:
            raise ValidationError("会社または請求先担当者のどちらかを指定してください。")
        issued_on = cleaned.get("issued_on")
        due_on = cleaned.get("due_on")
        if due_on is not None and issued_on is not None and due_on < issued_on:
            self.add_error("due_on", "支払期限は請求日以降の日付を指定してください。")
        return cleaned


class InvoiceMarkPaidForm(forms.Form):
    """請求書の入金済登録フォーム（§10.3）。"""

    paid_on = forms.DateField(
        label="入金日",
        required=True,
        error_messages={"required": "入金日を入力してください。"},
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial.setdefault("paid_on", timezone.localdate())


class InvoiceCancelForm(forms.Form):
    """請求書の取消フォーム（発行済は取消理由必須、§10.3）。"""

    cancel_reason = forms.CharField(
        label="取消理由",
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "例: 案件中止のため"}
        ),
    )

    def __init__(self, *args, invoice: Invoice, **kwargs):
        self.require_reason = invoice.status == InvoiceStatus.ISSUED
        super().__init__(*args, **kwargs)
        if self.require_reason:
            self.fields["cancel_reason"].required = True
            self.fields["cancel_reason"].error_messages["required"] = (
                "発行済の請求書を取り消す場合は取消理由が必須です。"
            )

    def clean_cancel_reason(self):
        reason = (self.cleaned_data.get("cancel_reason") or "").strip()
        if self.require_reason and not reason:
            raise ValidationError("発行済の請求書を取り消す場合は取消理由が必須です。")
        return reason


class InvoiceReissueForm(forms.Form):
    """発行済請求書の訂正再発行フォーム（取消理由の初期値「訂正のため」、§10.3）。"""

    cancel_reason = forms.CharField(
        label="元の請求書の取消理由",
        max_length=255,
        required=True,
        initial="訂正のため",
        error_messages={"required": "取消理由を入力してください。"},
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )

    def clean_cancel_reason(self):
        reason = (self.cleaned_data.get("cancel_reason") or "").strip()
        if not reason:
            raise ValidationError("取消理由は必須です。")
        return reason


class InvoiceReassignDealForm(forms.Form):
    """下書き請求書の案件を付け替え・案件なしにするフォーム（§10.5 / §4.12.4）。"""

    new_deal = forms.ModelChoiceField(
        label="新しい案件（未選択で「案件なしにする」）",
        queryset=Deal.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )
    quotation_list = forms.ModelChoiceField(
        label="見積リスト",
        queryset=QuotationList.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user, invoice: Invoice, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.invoice = invoice
        self.fields["new_deal"].queryset = get_selectable_deals_queryset(
            user,
            require_edit=True,
            exclude_deal_id=invoice.deal_id,
        )
        if self.is_bound:
            has_new_deal = bool((self.data.get("new_deal") or "").strip())
        else:
            has_new_deal = bool(self.initial.get("new_deal"))
        needs_ql = (not has_new_deal) and (invoice.quotation_list_id is None)
        configure_quotation_list_field(
            self,
            user=user,
            show_field=needs_ql,
            required=needs_ql,
            initial_list=None,
        )

    def clean(self):
        cleaned = super().clean()
        if (
            cleaned.get("new_deal") is None
            and self.invoice.quotation_list_id is None
            and "quotation_list" in self.fields
            and cleaned.get("quotation_list") is None
        ):
            self.add_error("quotation_list", "見積リストを選択してください。")
        return cleaned


class InvoiceLinkDealForm(forms.Form):
    """案件なしの請求書に後から案件を紐づけるフォーム（§10.5 / §4.12.4）。"""

    deal = _DealWithStageLabelField(
        label="紐づけ先の案件",
        queryset=Deal.objects.none(),
        required=True,
        error_messages={"required": "紐づける案件を検索画面から選択してください。"},
        widget=forms.HiddenInput,
    )
    access_mode = forms.ChoiceField(
        label="紐づけ後のアクセス権",
        choices=(),
        required=True,
        widget=forms.RadioSelect,
    )

    def __init__(self, *args, user, invoice: Invoice, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.invoice = invoice
        self.fields["deal"].queryset = get_selectable_deals_queryset(
            user,
            require_edit=True,
        )
        ql_name = invoice.quotation_list.name if invoice.quotation_list_id else "-"
        self.fields["access_mode"].choices = [
            ("link_deal", "案件に連動する"),
            ("keep_list", f"今の見積リストのまま（{ql_name}）"),
        ]
        if not self.is_bound:
            self.initial.setdefault("access_mode", "link_deal")


class InvoiceSendMailForm(QuotationSendMailForm):
    """請求書メール送付フォーム（§10.3 / §6.5 / §15.2）。"""

    pass
