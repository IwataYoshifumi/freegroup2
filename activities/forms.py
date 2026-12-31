from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.utils import timezone

from activities.models import Activity, ActivityList, ActivityPerson, ActivityUser
from activities.permissions import (
    editable_activity_list_ids,
    validate_editable_activity_list,
)
from persons.models import Person


class ActivityForm(forms.ModelForm):
    """活動記録フォーム（仕様書 v1.5 第3章 / §4.13.2）。"""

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
            "activity_list",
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
            "activity_list": "活動リスト",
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
            "activity_list": forms.Select(attrs={"class": "app-select app-input"}),
        }

    def __init__(self, *args, company=None, user=None, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)
        self._initial_activity_list_id = (
            self.instance.activity_list_id if self.instance.pk else None
        )
        self._initial_deal_id = self.instance.deal_id if self.instance.pk else None
        self._initial_campaign_id = (
            self.instance.campaign_id if self.instance.pk else None
        )
        if not self.instance.pk and "occurred_at" not in self.initial:
            self.initial["occurred_at"] = timezone.localtime().strftime("%Y-%m-%dT%H:%M")

        editable_qs = ActivityList.objects.filter(
            pk__in=editable_activity_list_ids(user),
            is_disabled=False,
        )
        self.has_editable_activity_lists = editable_qs.exists()
        al_qs = editable_qs
        if self.instance.pk and self.instance.activity_list_id:
            al_qs = (
                editable_qs
                | ActivityList.objects.filter(pk=self.instance.activity_list_id)
            ).distinct()
        self.fields["activity_list"].queryset = al_qs.order_by("name")
        self.fields["activity_list"].empty_label = "--- 選択してください ---"
        self.fields["activity_list"].required = False

        if user is not None:
            from deals.permissions import editable_deals_for
            from mailings.models import Campaign
            from mailings.services.permissions import editable_campaigns_for

            editable_deal_qs = editable_deals_for(
                user, self.fields["deal"].queryset.filter(is_archived=False)
            )
            if self.instance.pk and self.instance.deal_id:
                deal_q = Q(pk__in=editable_deal_qs.values("pk")) | Q(
                    pk=self.instance.deal_id
                )
                self.fields["deal"].queryset = self.fields["deal"].queryset.filter(
                    deal_q
                )
            else:
                self.fields["deal"].queryset = editable_deal_qs

            editable_camp_qs = editable_campaigns_for(
                user, Campaign.objects.filter(is_archived=False)
            )
            if self.instance.pk and self.instance.campaign_id:
                camp_q = Q(pk__in=editable_camp_qs.values("pk")) | Q(
                    pk=self.instance.campaign_id
                )
                camp_qs = Campaign.objects.filter(camp_q)
            else:
                camp_qs = editable_camp_qs
            self.fields["campaign"].queryset = camp_qs.order_by("-created_at")
        if company:
            base_qs = self.fields["deal"].queryset
            if self.instance.pk and self.instance.deal_id:
                qs = base_qs.filter(
                    Q(company=company, is_archived=False) | Q(pk=self.instance.deal_id)
                )
            else:
                qs = base_qs.filter(company=company, is_archived=False)
            self.fields["deal"].queryset = qs

    def clean_occurred_at(self):
        occurred_at = self.cleaned_data.get("occurred_at")
        if occurred_at and occurred_at > timezone.now():
            raise ValidationError("未来日時の活動は記録できません。")
        return occurred_at

    def clean(self):
        cleaned_data = super().clean()
        deal = cleaned_data.get("deal")
        campaign = cleaned_data.get("campaign")
        activity_list = cleaned_data.get("activity_list")

        if deal is not None and campaign is not None:
            # ModelForm._post_clean() が Activity.clean() で重複登録しないようここでは追加せず任せる
            return cleaned_data

        if self.user is not None and deal is not None:
            deal_changed = not self.instance.pk or deal.pk != self._initial_deal_id
            if deal_changed:
                from deals.permissions import can_edit_deal

                if deal.is_archived or not can_edit_deal(self.user, deal):
                    self.add_error("deal", "選択した案件を編集する権限がありません。")

        if self.user is not None and campaign is not None:
            camp_changed = (
                not self.instance.pk or campaign.pk != self._initial_campaign_id
            )
            if camp_changed:
                from mailings.services.permissions import can_edit_campaign

                if campaign.is_archived or not can_edit_campaign(self.user, campaign):
                    self.add_error(
                        "campaign", "選択したキャンペーンを編集する権限がありません。"
                    )

        if deal is not None or campaign is not None:
            # 案件またはキャンペーンがある場合は連動（空）にする
            cleaned_data["activity_list"] = None
            return cleaned_data

        if activity_list is None:
            # ModelForm._post_clean() が Activity.clean() で 1 回だけ必須エラーを付与する
            return cleaned_data

        is_changed = (
            not self.instance.pk
            or activity_list.pk != self._initial_activity_list_id
        )
        if self.user is not None and is_changed:
            try:
                validate_editable_activity_list(
                    self.user, activity_list, required=True
                )
            except ValidationError as exc:
                for field, msgs in exc.message_dict.items():
                    for msg in msgs:
                        self.add_error(field, msg)
            except PermissionDenied as exc:
                self.add_error("activity_list", str(exc))
        return cleaned_data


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

    def __init__(self, *args, **kwargs):
        from django.contrib.auth import get_user_model
        from permissions.migration_audit import eligible_active_user_q

        super().__init__(*args, **kwargs)
        user_q = eligible_active_user_q()
        if getattr(self.instance, "pk", None) and getattr(self.instance, "user_id", None):
            user_q = user_q | Q(pk=self.instance.user_id)
        self.fields["user"].queryset = (
            get_user_model().objects.filter(user_q).order_by("username")
        )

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


class ActivityAccessRightForm(forms.Form):
    """活動のアクセス権選び直し・連動戻しフォーム（ACL設計方針 v1.29 §4.13.3）。"""

    activity_list = forms.ModelChoiceField(
        label="新しいアクセス権",
        queryset=ActivityList.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user, activity, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.activity = activity
        has_deal = getattr(activity, "deal_id", None) is not None
        has_campaign = getattr(activity, "campaign_id", None) is not None
        related_archived = bool(
            (has_deal and activity.deal.is_archived)
            or (has_campaign and activity.campaign.is_archived)
        )
        current_al_id = getattr(activity, "activity_list_id", None)
        can_relink = (
            (has_deal or has_campaign)
            and current_al_id is not None
            and not related_archived
        )
        self.can_relink = can_relink
        self.related_archived = related_archived

        qs = ActivityList.objects.filter(
            pk__in=editable_activity_list_ids(user),
            is_disabled=False,
        )
        if current_al_id is not None:
            qs = qs.exclude(pk=current_al_id)
        qs = qs.order_by("name")

        field = self.fields["activity_list"]
        field.queryset = qs
        field.required = not can_relink
        if can_relink:
            if has_deal:
                field.empty_label = (
                    f"案件と同じアクセス権（案件に連動：{activity.deal.name}）"
                )
            else:
                field.empty_label = (
                    f"キャンペーンと同じアクセス権（キャンペーンに連動：{activity.campaign.name}）"
                )
        else:
            field.empty_label = "--- 選択してください ---"

        self.has_editable_activity_lists = qs.exists()
        self.has_target_choices = bool(can_relink or self.has_editable_activity_lists)

    def clean(self):
        from activities.services_access_right import validate_activity_list_reassignment

        cleaned = super().clean()
        target_al = cleaned.get("activity_list")
        has_related = (
            getattr(self.activity, "deal_id", None) is not None
            or getattr(self.activity, "campaign_id", None) is not None
        )
        current_al_id = getattr(self.activity, "activity_list_id", None)
        if target_al is None:
            if not has_related:
                self.add_error("activity_list", "活動リストを選択してください。")
                return cleaned
            if current_al_id is None:
                self.add_error(
                    "activity_list", "別のアクセス権（活動リスト）を選択してください。"
                )
                return cleaned

        try:
            validate_activity_list_reassignment(self.user, self.activity, target_al)
        except ValidationError as exc:
            if hasattr(exc, "message_dict"):
                for fld, msgs in exc.message_dict.items():
                    target_field = fld if fld in self.fields else None
                    for msg in msgs:
                        self.add_error(target_field, msg)
            else:
                for msg in exc.messages:
                    self.add_error("activity_list", msg)
        except PermissionDenied as exc:
            self.add_error(
                "activity_list", str(exc) or "このアクセス権には変更できません。"
            )
        return cleaned
