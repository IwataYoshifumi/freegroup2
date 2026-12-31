from decimal import Decimal

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.utils import timezone

from deals.models import Deal, DealList, DealPerson, DealUser, LeadSource, PersonRole, Stage, UserRole
from permissions.services import AccessListService
from persons.models import Person

User = get_user_model()


class CommaDecimalField(forms.DecimalField):
    """カンマ付き数値を許容するDecimalField。"""

    def to_python(self, value):
        if isinstance(value, str):
            value = value.replace(",", "").strip()
        return super().to_python(value)


class DealAmountCleanMixin:
    """金額フィールドのカンマ除去およびDecimal正規化を行うMixin。"""

    def clean_amount(self):
        amount = self.cleaned_data.get("amount")
        if isinstance(amount, str):
            amount = amount.replace(",", "").strip()
            if not amount:
                return None
            return Decimal(amount)
        return amount


class SafeDealModelFormMixin:
    """Deal用ModelFormの安全処理Mixin。
    1. stage 選択肢をアクティブステージに限定する（クローズ済みの場合は既存ステージを維持）。
    2. Model.clean() がフォームに存在しないフィールド（closed_at, lost_reason等）のエラーを
       返した際に ValueError でクラッシュするのを防ぎ、stage またはノンフィールドエラーへ安全にマッピングする。
    """

    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        if "source_campaign" in self.fields and user is not None:
            from django.db.models import Q
            from mailings.models import Campaign
            from mailings.services.permissions import visible_campaigns_for

            visible_camp_qs = visible_campaigns_for(
                user, Campaign.objects.filter(is_archived=False)
            )
            instance = getattr(self, "instance", None)
            if instance and instance.pk and instance.source_campaign_id:
                camp_q = Q(pk__in=visible_camp_qs.values("pk")) | Q(
                    pk=instance.source_campaign_id
                )
                self.fields["source_campaign"].queryset = Campaign.objects.filter(
                    camp_q
                ).order_by("-created_at")
            else:
                self.fields["source_campaign"].queryset = visible_camp_qs.order_by(
                    "-created_at"
                )
        if "deal_list" in self.fields:
            editable_ids = AccessListService.editable_deal_list_ids(user)
            qs = DealList.objects.filter(
                pk__in=editable_ids, is_disabled=False
            ).order_by("name")
            self.fields["deal_list"].queryset = qs
            self.fields["deal_list"].empty_label = "--- 選択してください ---"
            self.fields["deal_list"].required = True
            self.has_editable_deal_lists = qs.exists()
        if "owner" in self.fields:
            from django.db.models import Q
            from permissions.migration_audit import eligible_active_user_q

            owner_q = eligible_active_user_q()
            instance = getattr(self, "instance", None)
            if instance and instance.pk and instance.owner_id:
                owner_q = owner_q | Q(pk=instance.owner_id)
            self.fields["owner"].queryset = User.objects.filter(owner_q).order_by(
                "username"
            )
        if "stage" in self.fields:
            active_choices = Stage.active_choices()
            instance = getattr(self, "instance", None)
            if instance and instance.pk and instance.stage in [Stage.WON, Stage.LOST]:
                # すでにクローズ済みの案件の場合は、既存ステージを選択肢に含める
                self.fields["stage"].choices = [
                    (instance.stage, instance.get_stage_display())
                ] + [c for c in active_choices if c[0] != instance.stage]
            else:
                self.fields["stage"].choices = active_choices

    def clean_stage(self):
        stage = self.cleaned_data.get("stage")
        instance = getattr(self, "instance", None)
        # クローズ済みでステージを変更していない場合は許可
        if instance and instance.pk and instance.stage in [Stage.WON, Stage.LOST] and stage == instance.stage:
            return stage
        if stage in [Stage.WON, Stage.LOST]:
            raise ValidationError("受注・失注への変更は「案件クローズ」画面から行ってください。")
        return stage

    def _post_clean(self):
        opts = self._meta
        from django.forms.models import construct_instance
        try:
            self.instance = construct_instance(self, self.instance, opts.fields, opts.exclude)
        except ValidationError as e:
            self._update_errors(e)

        exclude = self._get_validation_exclusions()
        try:
            self.instance.full_clean(exclude=exclude, validate_unique=False)
        except ValidationError as e:
            # フォームに含まれないフィールドのエラーを安全にハンドリング
            cleaned_errors = {}
            for field, messages in e.message_dict.items():
                if field in self.fields:
                    cleaned_errors.setdefault(field, []).extend(messages)
                else:
                    # フォームにないフィールド（closed_at, lost_reason 等）のエラーは stage またはノンフィールドエラーへ
                    if field in ["closed_at", "lost_reason"] and "stage" in self.fields:
                        cleaned_errors.setdefault("stage", []).extend(messages)
                    else:
                        for msg in messages:
                            self.add_error(None, msg)
            if cleaned_errors:
                self._update_errors(ValidationError(cleaned_errors))

        if getattr(self, "_validate_unique", True):
            self.validate_unique()


class DealForm(SafeDealModelFormMixin, DealAmountCleanMixin, forms.ModelForm):
    """案件新規作成用フォーム（仕様書 v1.5 §2.1, §0.16）。"""

    amount = CommaDecimalField(
        required=False,
        max_digits=12,
        decimal_places=0,
        min_value=0,
        label="金額（円）",
        widget=forms.TextInput(attrs={"class": "app-input", "inputmode": "numeric", "placeholder": "金額（円）"}),
    )

    class Meta:
        model = Deal
        fields = [
            "name",
            "deal_list",
            "company",
            "owner",
            "stage",
            "probability",
            "deal_type",
            "amount",
            "expected_close_date",
            "lead_source",
            "source_campaign",
            "memo",
        ]
        labels = {
            "name": "案件名",
            "deal_list": "案件リスト",
            "company": "会社名",
            "owner": "社内担当者",
            "stage": "ステージ",
            "probability": "確度（%）",
            "deal_type": "商談種別",
            "amount": "金額（円）",
            "expected_close_date": "成約目標日",
            "lead_source": "流入経路",
            "source_campaign": "流入元キャンペーン",
            "memo": "メモ",
        }
        widgets = {
            "name": forms.TextInput(attrs={"class": "app-input", "placeholder": "案件名を入力"}),
            "deal_list": forms.Select(attrs={"class": "app-select app-input"}),
            "company": forms.Select(attrs={"class": "app-select app-input"}),
            "owner": forms.Select(attrs={"class": "app-select app-input"}),
            "stage": forms.Select(attrs={"class": "app-select app-input"}),
            "probability": forms.NumberInput(attrs={"class": "app-input", "min": 0, "max": 100, "placeholder": "0〜100"}),
            "deal_type": forms.Select(attrs={"class": "app-select app-input"}),
            "amount": forms.NumberInput(attrs={"class": "app-input", "min": 0, "placeholder": "金額（円）"}),
            "expected_close_date": forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
            "lead_source": forms.Select(attrs={"class": "app-select app-input"}),
            "source_campaign": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 4}),
        }

    def clean(self):
        cleaned_data = super().clean()
        source_campaign = cleaned_data.get("source_campaign")
        lead_source = cleaned_data.get("lead_source")

        # source_campaign指定時、lead_sourceが空ならCAMPAIGNを自動補完
        if source_campaign and not lead_source:
            cleaned_data["lead_source"] = LeadSource.CAMPAIGN

        return cleaned_data


class DealCreateForm(SafeDealModelFormMixin, DealAmountCleanMixin, forms.ModelForm):
    """案件新規起票専用フォーム（スリム化：10項目）。"""

    amount = CommaDecimalField(
        required=False,
        max_digits=12,
        decimal_places=0,
        min_value=0,
        label="金額（円）",
        widget=forms.TextInput(attrs={"class": "app-input", "inputmode": "numeric", "placeholder": "金額（円）"}),
    )

    class Meta:
        model = Deal
        fields = [
            "name",
            "deal_list",
            "company",
            "owner",
            "stage",
            "amount",
            "expected_close_date",
            "probability",
            "deal_type",
            "lead_source",
            "source_campaign",
            "memo",
        ]
        labels = {
            "name": "案件名",
            "deal_list": "案件リスト",
            "company": "会社名",
            "owner": "社内担当者",
            "stage": "ステージ",
            "amount": "金額（円）",
            "expected_close_date": "成約目標日",
            "probability": "確度（%）",
            "deal_type": "商談種別",
            "lead_source": "流入経路",
            "source_campaign": "流入元キャンペーン",
            "memo": "メモ",
        }
        widgets = {
            "name": forms.TextInput(attrs={"class": "app-input", "placeholder": "案件名を入力"}),
            "deal_list": forms.Select(attrs={"class": "app-select app-input"}),
            "company": forms.HiddenInput(),
            "owner": forms.Select(attrs={"class": "app-select app-input"}),
            "stage": forms.Select(attrs={"class": "app-select app-input"}),
            "expected_close_date": forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
            "probability": forms.NumberInput(attrs={"class": "app-input", "min": 0, "max": 100, "placeholder": "0〜100"}),
            "deal_type": forms.Select(attrs={"class": "app-select app-input"}),
            "lead_source": forms.Select(attrs={"class": "app-select app-input"}),
            "source_campaign": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 4}),
        }

    def clean(self):
        cleaned_data = super().clean()
        source_campaign = cleaned_data.get("source_campaign")
        lead_source = cleaned_data.get("lead_source")
        if source_campaign and not lead_source:
            cleaned_data["lead_source"] = LeadSource.CAMPAIGN
        return cleaned_data


class DealUpdateForm(SafeDealModelFormMixin, DealAmountCleanMixin, forms.ModelForm):
    """案件通常編集用フォーム（仕様書 v1.5 §2.6, §0.15）。
    ※ owner, is_archived は除外。
    """

    amount = CommaDecimalField(
        required=False,
        max_digits=12,
        decimal_places=0,
        min_value=0,
        label="金額（円）",
        widget=forms.TextInput(attrs={"class": "app-input", "inputmode": "numeric", "placeholder": "金額（円）"}),
    )

    class Meta:
        model = Deal
        fields = [
            "name",
            "company",
            "stage",
            "probability",
            "deal_type",
            "amount",
            "expected_close_date",
            "lead_source",
            "source_campaign",
            "memo",
        ]
        labels = {
            "name": "案件名",
            "company": "会社名",
            "stage": "ステージ",
            "probability": "確度（%）",
            "deal_type": "商談種別",
            "amount": "金額（円）",
            "expected_close_date": "成約目標日",
            "lead_source": "流入経路",
            "source_campaign": "流入元キャンペーン",
            "memo": "メモ",
        }
        widgets = {
            "name": forms.TextInput(attrs={"class": "app-input"}),
            "company": forms.HiddenInput(),
            "stage": forms.Select(attrs={"class": "app-select app-input"}),
            "probability": forms.NumberInput(attrs={"class": "app-input", "min": 0, "max": 100}),
            "deal_type": forms.Select(attrs={"class": "app-select app-input"}),
            "expected_close_date": forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
            "lead_source": forms.Select(attrs={"class": "app-select app-input"}),
            "source_campaign": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 4}),
        }

    def clean(self):
        cleaned_data = super().clean()
        source_campaign = cleaned_data.get("source_campaign")
        lead_source = cleaned_data.get("lead_source")

        if source_campaign and not lead_source:
            cleaned_data["lead_source"] = LeadSource.CAMPAIGN

        return cleaned_data


class DealCloseForm(forms.Form):
    """案件クローズ（受注/失注）専用フォーム（仕様書 v1.5 §2.5）。"""

    stage = forms.ChoiceField(
        choices=[(Stage.WON, "受注"), (Stage.LOST, "失注")],
        widget=forms.Select(attrs={"class": "app-select app-input"}),
        label="クローズ種別",
    )
    closed_at = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"class": "app-input app-input--date", "type": "date"}),
        label="成約・失注確定日",
        help_text="空欄の場合は本日の日付が設定されます",
    )
    lost_reason = forms.CharField(
        required=False,
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input", "placeholder": "失注理由を入力（失注時は必須）"}),
        label="失注理由",
    )

    def clean(self):
        cleaned_data = super().clean()
        stage = cleaned_data.get("stage")
        closed_at = cleaned_data.get("closed_at")
        lost_reason = cleaned_data.get("lost_reason")

        if not closed_at:
            cleaned_data["closed_at"] = timezone.localdate()
        elif closed_at > timezone.localdate():
            self.add_error("closed_at", "成約確定日に未来日は指定できません。")

        if stage == Stage.LOST and not (lost_reason and lost_reason.strip()):
            self.add_error("lost_reason", "失注時は失注理由の入力が必須です。")
        elif stage == Stage.WON:
            cleaned_data["lost_reason"] = ""

        return cleaned_data


class DealReassignOwnerForm(forms.Form):
    """案件担当者（owner）付け替えフォーム（仕様書 v1.5 §2.6, ACL §4.14.1）。"""

    from permissions.migration_audit import eligible_active_user_q

    new_owner = forms.ModelChoiceField(
        queryset=User.objects.filter(eligible_active_user_q()),
        widget=forms.HiddenInput(),
        label="新担当者（社内）",
    )

    def __init__(self, *args, deal=None, **kwargs):
        from permissions.migration_audit import eligible_active_user_q

        super().__init__(*args, **kwargs)
        if deal is not None and getattr(deal, "deal_list_id", None) is not None:
            allowed_ids = AccessListService.deal_list_editor_user_ids(deal.deal_list)
            self.fields["new_owner"].queryset = User.objects.filter(
                eligible_active_user_q(), pk__in=allowed_ids
            )


class DealReassignListForm(forms.Form):
    """案件の所属案件リスト付け替えフォーム（ACL §4.5 / §4.10）。"""

    new_deal_list = forms.ModelChoiceField(
        queryset=DealList.objects.none(),
        widget=forms.Select(attrs={"class": "app-select app-input"}),
        label="新しい案件リスト",
        empty_label="選択してください",
    )

    def __init__(self, *args, user=None, deal=None, **kwargs):
        super().__init__(*args, **kwargs)
        editable_ids = (
            set(AccessListService.editable_deal_list_ids(user))
            if user is not None
            else set()
        )
        qs = DealList.objects.filter(pk__in=editable_ids, is_disabled=False)
        if deal is not None and getattr(deal, "deal_list_id", None) is not None:
            qs = qs.exclude(pk=deal.deal_list_id)
        qs = qs.order_by("name")
        self.fields["new_deal_list"].queryset = qs
        self.has_choices = qs.exists()


class DealReassignPrimaryPersonForm(forms.Form):
    """案件主担当者（相手方Person）付け替えフォーム（仕様書 v1.5 §2.6.1 / §5.2）。"""

    new_person = forms.ModelChoiceField(
        queryset=Person.objects.filter(status=Person.Status.ACTIVE),
        widget=forms.Select(attrs={"class": "app-select app-input"}),
        label="新主担当者（相手方）",
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.fields["new_person"].queryset = Person.objects.visible_for(user).filter(
                status=Person.Status.ACTIVE
            )


class DealPersonForm(forms.ModelForm):
    """案件関係者（社外）追加フォーム（previous_person を問わず全行重複チェック、active 限定）。"""

    def __init__(self, *args, deal=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.deal = deal
        base_qs = (
            Person.objects.visible_for(user)
            if user is not None
            else Person.objects.all()
        )
        self.fields["person"].queryset = base_qs.filter(
            status=Person.Status.ACTIVE
        )

    def clean(self):
        cleaned_data = super().clean()
        person = cleaned_data.get("person")
        if person is not None and person.status != Person.Status.ACTIVE:
            raise ValidationError("有効（通常）状態のパーソン以外は追加できません。")
        target_deal = self.deal or getattr(self.instance, "deal", None)
        if target_deal is not None and person is not None:
            if DealPerson.objects.filter(deal=target_deal, person=person).exists():
                raise ValidationError("この相手方はすでに登録されています。")
        return cleaned_data

    class Meta:
        model = DealPerson
        fields = ["person", "role", "memo"]
        labels = {
            "person": "相手方関係者（パーソン）",
            "role": "役割",
            "memo": "関係メモ",
        }
        widgets = {
            "person": forms.Select(attrs={"class": "app-select app-input"}),
            "role": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.TextInput(attrs={"class": "app-input", "placeholder": "関係性・役割メモ"}),
        }


class DealUserForm(forms.ModelForm):
    """案件担当者（社内）追加フォーム。"""

    def __init__(self, *args, **kwargs):
        from django.db.models import Q
        from permissions.migration_audit import eligible_active_user_q

        super().__init__(*args, **kwargs)
        user_q = eligible_active_user_q()
        if getattr(self.instance, "pk", None) and getattr(self.instance, "user_id", None):
            user_q = user_q | Q(pk=self.instance.user_id)
        self.fields["user"].queryset = User.objects.filter(user_q).order_by("username")

    can_edit = forms.BooleanField(
        required=False,
        initial=True,
        label="編集を許可する",
        widget=forms.CheckboxInput(attrs={"class": "app-radio-toggle"}),
    )

    class Meta:
        model = DealUser
        fields = ["user", "role", "can_edit", "memo"]
        labels = {
            "user": "社内担当者",
            "role": "担当役割",
            "can_edit": "編集を許可する",
            "memo": "担当メモ",
        }
        widgets = {
            "user": forms.Select(attrs={"class": "app-select app-input"}),
            "role": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.TextInput(attrs={"class": "app-input", "placeholder": "社内役割・担当メモ"}),
        }

