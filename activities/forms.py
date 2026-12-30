from django import forms
from django.core.exceptions import ValidationError
from django.utils import timezone

from activities.models import Activity, ActivityPerson, ActivityUser
from persons.models import Person


class ActivityForm(forms.ModelForm):
    """活動記録フォーム（仕様書 v1.5 第3章）。"""

    class Meta:
        model = Activity
        fields = [
            "title",
            "activity_type",
            "direction",
            "occurred_at",
            "place",
            "memo",
            "deal",
            "campaign",
        ]
        labels = {
            "title": "タイトル",
            "activity_type": "活動種別",
            "direction": "受発信種別",
            "occurred_at": "活動日時",
            "place": "場所・会議URL",
            "memo": "活動内容メモ",
            "deal": "関連案件",
            "campaign": "関連キャンペーン",
        }
        widgets = {
            "title": forms.TextInput(attrs={"class": "app-input", "placeholder": "件名・タイトルを入力"}),
            "activity_type": forms.Select(attrs={"class": "app-select app-input"}),
            "direction": forms.Select(attrs={"class": "app-select app-input"}),
            "occurred_at": forms.DateTimeInput(
                attrs={"class": "app-input app-input--date", "type": "datetime-local"},
                format="%Y-%m-%dT%H:%M",
            ),
            "place": forms.TextInput(attrs={"class": "app-input", "placeholder": "訪問先・会議URL等"}),
            "memo": forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 4, "placeholder": "活動内容・議事録等"}),
            "deal": forms.Select(attrs={"class": "app-select app-input"}),
            "campaign": forms.Select(attrs={"class": "app-select app-input"}),
        }

    def __init__(self, *args, company=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.pk and "occurred_at" not in self.initial:
            self.initial["occurred_at"] = timezone.localtime().strftime("%Y-%m-%dT%H:%M")
        if user is not None:
            from django.db.models import Q
            from deals.permissions import visible_deals_for

            visible_qs = visible_deals_for(user)
            deal_q = Q(pk__in=visible_qs.values("pk"))
            if self.instance.pk and self.instance.deal_id:
                deal_q |= Q(pk=self.instance.deal_id)
            self.fields["deal"].queryset = self.fields["deal"].queryset.filter(deal_q)
        if company:
            qs = self.fields["deal"].queryset.filter(company=company, is_archived=False)
            if self.instance.pk and self.instance.deal_id:
                qs = (qs | self.fields["deal"].queryset.filter(pk=self.instance.deal_id)).distinct()
            self.fields["deal"].queryset = qs

    def clean_occurred_at(self):
        occurred_at = self.cleaned_data.get("occurred_at")
        if occurred_at and occurred_at > timezone.now():
            raise ValidationError("未来日時の活動は記録できません。")
        return occurred_at


class ActivityPersonForm(forms.ModelForm):
    """活動関係者（社外パーソン）追加フォーム（previous_person を問わず全行重複チェック、active 限定）。"""

    def __init__(self, *args, activity=None, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.activity = activity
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
        target_activity = self.activity or getattr(self.instance, "activity", None)
        if target_activity is not None and person is not None:
            if ActivityPerson.objects.filter(
                activity=target_activity, person=person
            ).exists():
                raise ValidationError("この相手方はすでに登録されています。")
        return cleaned_data

    class Meta:
        model = ActivityPerson
        fields = ["person", "role", "memo"]
        labels = {
            "person": "相手方関係者（パーソン）",
            "role": "役割",
            "memo": "メモ",
        }
        widgets = {
            "person": forms.Select(attrs={"class": "app-select app-input"}),
            "role": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.TextInput(attrs={"class": "app-input", "placeholder": "関係メモ"}),
        }


class ActivityUserForm(forms.ModelForm):
    """活動同席者（社内ユーザー）追加フォーム。"""

    class Meta:
        model = ActivityUser
        fields = ["user", "role", "memo"]
        labels = {
            "user": "社内同席者",
            "role": "担当役割",
            "memo": "メモ",
        }
        widgets = {
            "user": forms.Select(attrs={"class": "app-select app-input"}),
            "role": forms.Select(attrs={"class": "app-select app-input"}),
            "memo": forms.TextInput(attrs={"class": "app-input", "placeholder": "担当役割メモ"}),
        }
