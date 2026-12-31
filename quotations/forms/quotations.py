"""見積書（ウィザード・ヘッダ編集・失注・コピー・案件操作）のフォーム（仕様書 §6 / Step 3a-2）。"""

from datetime import timedelta
from pathlib import Path

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from attachments.forms import BLOCKED_EXTENSIONS, MAX_ATTACHMENT_SIZE
from companies.models import Company
from deals.models import Deal, Stage
from deals.permissions import can_edit_deal, visible_deals_for
from persons.models import Person
from quotations.currencies import get_enabled_currency_choices
from quotations.models import CompanyProfile, OrderChannel, Quotation, QuotationList
from quotations.permissions import (
    _can_edit_via_quotation_list,
    editable_quotation_list_ids,
)


def configure_quotation_list_field(
    form: forms.Form,
    *,
    user,
    show_field: bool,
    required: bool,
    initial_list: QuotationList | None = None,
    empty_label: str = "--- 選択してください ---",
    exclude_list_id=None,
) -> None:
    """フォーム上の quotation_list 欄を有効・編集可能な見積リストに絞り込み、表示/必須設定を行う（§4.12.4）。"""
    form.show_quotation_list_field = show_field
    form.has_editable_quotation_lists = True
    if not show_field:
        form.fields.pop("quotation_list", None)
        return

    qs = QuotationList.objects.filter(
        pk__in=editable_quotation_list_ids(user),
        is_disabled=False,
    )
    if exclude_list_id is not None:
        qs = qs.exclude(pk=exclude_list_id)
    qs = qs.order_by("name")
    field = form.fields["quotation_list"]
    field.queryset = qs
    field.empty_label = empty_label
    field.required = required
    field.error_messages["required"] = "見積リストを選択してください。"
    form.has_editable_quotation_lists = qs.exists()
    if not form.is_bound and initial_list is not None:
        if qs.filter(pk=initial_list.pk).exists():
            form.initial.setdefault("quotation_list", initial_list.pk)


def get_selectable_deals_queryset(
    user,
    *,
    require_edit: bool = False,
    exclude_deal_id=None,
):
    """見積作成・コピー・案件変更で選択可能な案件の QuerySet を返す（§6.3 / §6.7 / §8.5）。"""
    qs = visible_deals_for(user).filter(is_archived=False).select_related("company")
    if exclude_deal_id is not None:
        qs = qs.exclude(pk=exclude_deal_id)
    if require_edit:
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
    """見積作成ウィザード ステップ 3「内容と確認」フォーム（§6.3 / §4.12.4 / Step 3a-2）。"""

    quotation_list = forms.ModelChoiceField(
        label="見積リスト",
        queryset=QuotationList.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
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

    def __init__(self, *args, user=None, deal=None, **kwargs):
        super().__init__(*args, **kwargs)
        has_deal = deal is not None
        configure_quotation_list_field(
            self,
            user=user,
            show_field=True,
            required=(not has_deal),
            empty_label=(
                "案件と同じアクセス権（案件に連動）"
                if has_deal
                else "--- 選択してください ---"
            ),
            initial_list=None,
        )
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

    def __init__(self, *args, quotation: Quotation, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.quotation = quotation

        company_q = Q(status=Company.Status.ACTIVE)
        if quotation.company_id and quotation.company.status != Company.Status.MERGED:
            company_q |= Q(pk=quotation.company_id)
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
    """別の案件（または案件なし）へ同じ内容で見積書を作成するフォーム（§6.7 / §4.12.4 / 検索画面選択対応）。"""

    target_deal = forms.ModelChoiceField(
        label="作成先の案件",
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

    def __init__(self, *args, user, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.quotation = quotation
        qs = get_selectable_deals_queryset(user, require_edit=True)
        self.fields["target_deal"].queryset = qs
        if (
            not self.is_bound
            and "target_deal" not in self.initial
            and quotation.deal_id
            and qs.filter(pk=quotation.deal_id).exists()
        ):
            self.initial.setdefault("target_deal", quotation.deal_id)

        if self.is_bound:
            has_target_deal = bool((self.data.get("target_deal") or "").strip())
        else:
            has_target_deal = bool(self.initial.get("target_deal"))
        configure_quotation_list_field(
            self,
            user=user,
            show_field=not has_target_deal,
            required=not has_target_deal,
            initial_list=(quotation.quotation_list if not has_target_deal else None),
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("target_deal") is None and "quotation_list" in self.fields:
            if cleaned.get("quotation_list") is None:
                self.add_error("quotation_list", "見積リストを選択してください。")
        return cleaned


class QuotationReassignDealForm(forms.Form):
    """下書き見積書の案件を付け替え・案件なしにするフォーム（§6.7 / §4.12.4 / 検索画面選択対応）。"""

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

    def __init__(self, *args, user, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.quotation = quotation
        self.fields["new_deal"].queryset = get_selectable_deals_queryset(
            user,
            require_edit=True,
            exclude_deal_id=quotation.deal_id,
        )
        if self.is_bound:
            has_new_deal = bool((self.data.get("new_deal") or "").strip())
        else:
            has_new_deal = bool(self.initial.get("new_deal"))
        needs_ql = (not has_new_deal) and (quotation.quotation_list_id is None)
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
            and self.quotation.quotation_list_id is None
            and "quotation_list" in self.fields
            and cleaned.get("quotation_list") is None
        ):
            self.add_error("quotation_list", "見積リストを選択してください。")
        return cleaned


class QuotationLinkDealForm(forms.Form):
    """案件なしの見積書に後から案件を紐づけるフォーム（§6.7 / §4.12.4 / 検索画面選択対応）。"""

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

    def __init__(self, *args, user, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.quotation = quotation
        self.fields["deal"].queryset = get_selectable_deals_queryset(
            user,
            require_edit=True,
        )
        ql_name = quotation.quotation_list.name if quotation.quotation_list_id else "-"
        self.fields["access_mode"].choices = [
            ("link_deal", "案件に連動する"),
            ("keep_list", f"今の見積リストのまま（{ql_name}）"),
        ]
        if not self.is_bound:
            self.initial.setdefault("access_mode", "link_deal")


class DocumentAccessRightForm(forms.Form):
    """既存帳票のアクセス権（案件に連動／見積リスト）を選び直すフォーム（§4.12.4）。"""

    quotation_list = forms.ModelChoiceField(
        label="新しいアクセス権",
        queryset=QuotationList.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user, document, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.document = document
        has_deal = getattr(document, "deal_id", None) is not None
        current_ql_id = getattr(document, "quotation_list_id", None)
        can_relink = has_deal and current_ql_id is not None
        self.can_relink = can_relink
        configure_quotation_list_field(
            self,
            user=user,
            show_field=True,
            required=(not can_relink),
            empty_label=(
                "案件と同じアクセス権（案件に連動）"
                if can_relink
                else "--- 選択してください ---"
            ),
            exclude_list_id=current_ql_id,
        )
        self.has_target_choices = bool(can_relink or self.has_editable_quotation_lists)

    def clean(self):
        cleaned = super().clean()
        target_ql = cleaned.get("quotation_list")
        has_deal = getattr(self.document, "deal_id", None) is not None
        current_ql_id = getattr(self.document, "quotation_list_id", None)

        if target_ql is None:
            if not has_deal:
                self.add_error("quotation_list", "見積リストを選択してください。")
            elif current_ql_id is None:
                self.add_error("quotation_list", "別のアクセス権（見積リスト）を選択してください。")
            return cleaned

        if current_ql_id is not None and target_ql.pk == current_ql_id:
            self.add_error("quotation_list", "現在と同じ見積リストは選択できません。")
            return cleaned

        if (
            not getattr(self.user, "is_superuser", False)
            and not _can_edit_via_quotation_list(self.user, target_ql, self.document.owner_id)
        ):
            self.add_error(
                "quotation_list",
                "この見積リストの編集範囲が「作成者のみ」のため、変更後にご自身が編集できなくなるリストは選択できません。",
            )
        return cleaned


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


class QuotationRegisterOrderForm(forms.Form):
    """社内の受注登録フォーム（§8.3）。"""

    order_channel = forms.ChoiceField(
        label="発注受付経路",
        choices=[
            (OrderChannel.FAX.value, OrderChannel.FAX.label),
            (OrderChannel.EMAIL.value, OrderChannel.EMAIL.label),
            (OrderChannel.PHONE.value, OrderChannel.PHONE.label),
            (OrderChannel.OTHER.value, OrderChannel.OTHER.label),
        ],
        required=True,
        error_messages={"required": "発注受付経路を選択してください。"},
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    closed_at = forms.DateTimeField(
        label="受注日時",
        required=True,
        error_messages={"required": "受注日時を入力してください。"},
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"],
        widget=forms.DateTimeInput(
            attrs={"class": "app-input app-input--date", "type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
    )
    orderer_name = forms.CharField(
        label="発注者氏名",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 鈴木 一郎"}),
    )
    customer_order_number = forms.CharField(
        label="先方注文番号",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: PO-2026-001"}),
    )
    attachment = forms.FileField(
        label="注文書等の添付（任意・15MB以下）",
        required=False,
        widget=forms.FileInput(attrs={"class": "app-input"}),
    )

    def __init__(self, *args, quotation: Quotation, **kwargs):
        super().__init__(*args, **kwargs)
        self.quotation = quotation
        if not self.is_bound:
            now_local = timezone.localtime().replace(second=0, microsecond=0)
            self.initial.setdefault("closed_at", now_local.strftime("%Y-%m-%dT%H:%M"))
            if quotation.person_id is not None:
                self.initial.setdefault("orderer_name", quotation.person.display_name)

    def clean_closed_at(self):
        dt = self.cleaned_data.get("closed_at")
        if dt is not None:
            now_min = timezone.now().replace(second=0, microsecond=0)
            if dt.replace(second=0, microsecond=0) > now_min:
                raise ValidationError("受注日時に未来の日時は指定できません。")
        return dt

    def clean_orderer_name(self):
        return (self.cleaned_data.get("orderer_name") or "").strip()

    def clean_customer_order_number(self):
        return (self.cleaned_data.get("customer_order_number") or "").strip()

    def clean_attachment(self):
        f = self.cleaned_data.get("attachment")
        if not f:
            return f
        if f.size > MAX_ATTACHMENT_SIZE:
            raise ValidationError("ファイルサイズは15MB以下にしてください。")
        ext = Path(f.name).suffix.lower()
        if ext in BLOCKED_EXTENSIONS:
            raise ValidationError("このファイル形式はセキュリティ上の理由によりアップロードできません。")
        return f


class QuotationCancelOrderForm(forms.Form):
    """受注の取り消しフォーム（§6.2）。"""

    reason = forms.CharField(
        label="取り消し理由",
        max_length=500,
        required=True,
        error_messages={"required": "取り消し理由は必須です。"},
        widget=forms.Textarea(
            attrs={
                "class": "app-textarea app-input",
                "rows": 3,
                "placeholder": "例: 誤登録のため取り消し（別の見積で再受注など）",
            }
        ),
    )

    def clean_reason(self):
        val = (self.cleaned_data.get("reason") or "").strip()
        if not val:
            raise ValidationError("取り消し理由は必須です。")
        return val


class PublicWebOrderForm(forms.Form):
    """公開発注確認ページからの Web 発注入力フォーム（§8.2）。"""

    orderer_name = forms.CharField(
        label="発注者氏名",
        max_length=255,
        required=True,
        error_messages={"required": "発注者氏名を入力してください。"},
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 山田 太郎"}),
    )
    orderer_organization = forms.CharField(
        label="会社名・部署",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 株式会社〇〇 開発部"}),
    )
    orderer_email = forms.EmailField(
        label="メールアドレス",
        max_length=255,
        required=True,
        error_messages={
            "required": "メールアドレスを入力してください。",
            "invalid": "正しいメールアドレス形式で入力してください。",
        },
        widget=forms.EmailInput(
            attrs={"class": "app-input", "placeholder": "例: order@example.co.jp"}
        ),
    )
    orderer_phone = forms.CharField(
        label="電話番号",
        max_length=50,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: 03-1234-5678"}),
    )
    customer_order_number = forms.CharField(
        label="先方注文番号",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "例: PO-2026-001"}),
    )
    orderer_comment = forms.CharField(
        label="コメント",
        required=False,
        widget=forms.Textarea(
            attrs={"class": "app-textarea app-input", "rows": 3, "placeholder": "連絡事項があればご入力ください"}
        ),
    )
    confirm_checked = forms.BooleanField(
        label="見積内容で発注します",
        required=True,
        error_messages={"required": "「見積内容で発注します」にチェックを入れてください。"},
        widget=forms.CheckboxInput(attrs={"class": "qpub-checkbox__input"}),
    )

    def __init__(self, *args, quotation: Quotation | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound and quotation is not None:
            if quotation.company_id is not None:
                default_org = (
                    quotation.recipient_name or quotation.company.organization or ""
                ).strip()
            else:
                default_org = ""
            self.initial.setdefault("orderer_organization", default_org)

    def clean_orderer_name(self):
        val = (self.cleaned_data.get("orderer_name") or "").strip()
        if not val:
            raise ValidationError("発注者氏名を入力してください。")
        return val

    def clean_orderer_organization(self):
        return (self.cleaned_data.get("orderer_organization") or "").strip()

    def clean_orderer_email(self):
        return (self.cleaned_data.get("orderer_email") or "").strip()

    def clean_orderer_phone(self):
        return (self.cleaned_data.get("orderer_phone") or "").strip()

    def clean_customer_order_number(self):
        return (self.cleaned_data.get("customer_order_number") or "").strip()

    def clean_orderer_comment(self):
        return (self.cleaned_data.get("orderer_comment") or "").strip()
