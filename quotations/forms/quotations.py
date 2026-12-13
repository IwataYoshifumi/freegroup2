"""見積書（ウィザード・ヘッダ編集・失注・コピー・案件操作）のフォーム（仕様書 §6 / Step 3a-2）。"""

from datetime import timedelta

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from companies.models import Company
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal, visible_deals_for
from persons.models import Person
from quotations.currencies import get_enabled_currency_choices
from quotations.models import CompanyProfile, Quotation
from quotations.permissions import is_document_admin


def get_selectable_deals_queryset(
    user,
    *,
    require_edit: bool = False,
    exclude_deal_id=None,
):
    """見積作成・コピー・案件変更で選択可能な案件の QuerySet を返す（§6.3 / §6.7 / §13.1）。

    帳票管理者はアーカイブ済み以外の全案件、一般利用者は visible_deals_for() の範囲から選ぶ。
    """
    qs = Deal.objects.all() if is_document_admin(user) else visible_deals_for(user)
    qs = qs.filter(is_archived=False).select_related("company")
    if exclude_deal_id is not None:
        qs = qs.exclude(pk=exclude_deal_id)
    if require_edit and not is_document_admin(user):
        editable_ids = [d.pk for d in qs if can_edit_deal(user, d)]
        qs = Deal.objects.filter(pk__in=editable_ids).select_related("company")
    return qs.order_by("-created_at", "name")


class _DealWithStageLabelField(forms.ModelChoiceField):
    """受注・失注済みの案件をラベルで分かりやすく表示する選択欄（§6.7）。"""

    def label_from_instance(self, obj):
        base = str(obj)
        if obj.stage in (Stage.WON, Stage.LOST):
            return f"{base}（{obj.get_stage_display()}）"
        return base


class QuotationWizardContentForm(forms.Form):
    """見積作成ウィザード ステップ 3「内容と確認」フォーム（§6.3 / Step 3a-2）。"""

    title = forms.CharField(
        label="件名",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "見積書の件名を入力"}),
    )
    issued_on = forms.DateField(
        label="見積日",
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    valid_until = forms.DateField(
        label="有効期限",
        required=False,
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    delivery_term = forms.CharField(
        label="納期",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    payment_terms = forms.CharField(
        label="支払条件",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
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

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["currency"].choices = get_enabled_currency_choices()
        if not self.is_bound:
            profile = CompanyProfile.load()
            today = timezone.localdate()
            self.initial.setdefault("issued_on", today)
            if "valid_until" not in self.initial and profile.quotation_valid_days > 0:
                self.initial["valid_until"] = today + timedelta(
                    days=profile.quotation_valid_days
                )
            self.initial.setdefault("payment_terms", profile.default_payment_terms)
            self.initial.setdefault("currency", profile.default_currency)
            self.initial.setdefault("note", profile.quotation_default_note)

    def clean(self):
        cleaned = super().clean()
        issued_on = cleaned.get("issued_on")
        valid_until = cleaned.get("valid_until")
        if issued_on and valid_until and valid_until < issued_on:
            self.add_error("valid_until", "有効期限は見積日以降の日付を指定してください。")
        return cleaned


class QuotationHeaderForm(forms.Form):
    """下書き見積書のヘッダ編集フォーム（§6.4 / 検索画面選択対応）。"""

    company = forms.ModelChoiceField(
        label="宛先会社",
        queryset=Company.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )
    person = forms.ModelChoiceField(
        label="相手先担当者",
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
        label="見積日",
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    valid_until = forms.DateField(
        label="有効期限",
        required=False,
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
    )
    delivery_term = forms.CharField(
        label="納期",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    payment_terms = forms.CharField(
        label="支払条件",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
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

    def __init__(self, *args, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.quotation = quotation

        company_q = Q(status=Company.Status.ACTIVE)
        if quotation.company_id and quotation.company.status != Company.Status.MERGED:
            company_q |= Q(pk=quotation.company_id)
        self.fields["company"].queryset = Company.objects.filter(company_q).order_by(
            "organization"
        )

        person_q = Q(status=Person.Status.ACTIVE)
        if quotation.person_id and quotation.person.status != Person.Status.MERGED:
            person_q |= Q(pk=quotation.person_id)
        self.fields["person"].queryset = Person.objects.filter(person_q).select_related(
            "primary_contact"
        )

        if not self.is_bound:
            defaults = {
                "company": quotation.company_id,
                "person": quotation.person_id,
                "title": quotation.title,
                "issued_on": quotation.issued_on,
                "valid_until": quotation.valid_until,
                "delivery_term": quotation.delivery_term,
                "payment_terms": quotation.payment_terms,
                "note": quotation.note,
                "memo": quotation.memo,
            }
            for key, val in defaults.items():
                self.initial.setdefault(key, val)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("company") is None and cleaned.get("person") is None:
            raise ValidationError("会社または相手先担当者のどちらかを指定してください。")
        issued_on = cleaned.get("issued_on")
        valid_until = cleaned.get("valid_until")
        if issued_on and valid_until and valid_until < issued_on:
            self.add_error("valid_until", "有効期限は見積日以降の日付を指定してください。")
        return cleaned


class QuotationLoseForm(forms.Form):
    """見積書の失注登録フォーム（§6.2）。"""

    lost_reason = forms.CharField(
        label="失注理由",
        max_length=255,
        required=True,
        error_messages={"required": "失注理由は必須です。"},
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 他社採用、予算見送り"}),
    )
    closed_at = forms.DateTimeField(
        label="失注日時",
        required=False,
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"],
        widget=forms.DateTimeInput(
            attrs={"class": "app-input app-input--date", "type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
    )

    def clean_lost_reason(self):
        reason = (self.cleaned_data.get("lost_reason") or "").strip()
        if not reason:
            raise ValidationError("失注理由は必須です。")
        return reason

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            now_local = timezone.localtime().replace(second=0, microsecond=0)
            self.initial.setdefault("closed_at", now_local.strftime("%Y-%m-%dT%H:%M"))


class QuotationCopyForm(forms.Form):
    """別の案件（または案件なし）へ見積書をコピーするフォーム（§6.7 / 検索画面選択対応）。"""

    target_deal = forms.ModelChoiceField(
        label="コピー先の案件",
        queryset=Deal.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )

    def __init__(self, *args, user, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        qs = get_selectable_deals_queryset(user)
        self.fields["target_deal"].queryset = qs
        if not self.is_bound and quotation.deal_id and qs.filter(pk=quotation.deal_id).exists():
            self.initial.setdefault("target_deal", quotation.deal_id)


class QuotationReassignDealForm(forms.Form):
    """下書き見積書の案件を付け替え・案件なしにするフォーム（§6.7 / 検索画面選択対応）。"""

    new_deal = forms.ModelChoiceField(
        label="新しい案件（未選択で「案件なしにする」）",
        queryset=Deal.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )

    def __init__(self, *args, user, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_deal"].queryset = get_selectable_deals_queryset(
            user,
            require_edit=True,
            exclude_deal_id=quotation.deal_id,
        )


class QuotationLinkDealForm(forms.Form):
    """案件なしの見積書に後から案件を紐づけるフォーム（§6.7 / 検索画面選択対応）。"""

    deal = _DealWithStageLabelField(
        label="紐づけ先の案件",
        queryset=Deal.objects.none(),
        required=True,
        error_messages={"required": "紐づける案件を検索画面から選択してください。"},
        widget=forms.HiddenInput,
    )

    def __init__(self, *args, user, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.quotation = quotation
        self.fields["deal"].queryset = get_selectable_deals_queryset(
            user,
            require_edit=True,
        )


class QuotationSendMailForm(forms.Form):
    """見積書メール送付フォーム（§6.5 / §15.2）。"""

    to_email = forms.EmailField(
        label="宛先メールアドレス",
        max_length=255,
        required=True,
        error_messages={
            "required": "宛先メールアドレスを入力してください。",
            "invalid": "正しいメールアドレス形式で入力してください。",
        },
        widget=forms.EmailInput(
            attrs={"class": "app-input", "placeholder": "例: client@example.com"}
        ),
    )
    subject = forms.CharField(
        label="件名",
        max_length=255,
        required=True,
        error_messages={"required": "件名を入力してください。"},
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    body = forms.CharField(
        label="本文",
        required=True,
        error_messages={"required": "本文を入力してください。"},
        widget=forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 14}),
    )

    def clean_to_email(self):
        return (self.cleaned_data.get("to_email") or "").strip()

    def clean_subject(self):
        val = (self.cleaned_data.get("subject") or "").strip()
        if not val:
            raise ValidationError("件名を入力してください。")
        return val

    def clean_body(self):
        val = (self.cleaned_data.get("body") or "").strip()
        if not val:
            raise ValidationError("本文を入力してください。")
        return val
