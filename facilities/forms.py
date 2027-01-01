"""施設と単独の予約の入力フォーム（スケジュール・タスク仕様書 §10.2）。"""

import copy

from django import forms

from facilities.models import Facility, FacilityList
from facilities.permissions import get_admin_list_ids, reservable_facilities_for
from schedules.forms import EventForm, to_period

PERIOD_FIELDS = ("is_all_day", "start_date", "start_time", "end_date", "end_time")


class _FacilityChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, facility):
        return f"{facility.name}（{facility.facility_list.name}）"


class ReservationForm(forms.Form):
    """単独の予約。日時の欄は、予定の入力欄と同じ。"""

    facility = _FacilityChoiceField(
        label="施設",
        queryset=Facility.objects.none(),
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
        error_messages={"invalid_choice": "この施設は予約できません。"},
    )
    title = forms.CharField(
        label="件名",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input", "autofocus": True}),
    )

    def __init__(self, *args, user, reservation=None, **kwargs):
        super().__init__(*args, **kwargs)
        for name in PERIOD_FIELDS:
            self.fields[name] = copy.deepcopy(EventForm.base_fields[name])
        ids = set(reservable_facilities_for(user).values_list("pk", flat=True))
        if reservation is not None:
            ids.add(reservation.facility_id)
        self.fields["facility"].queryset = (
            Facility.objects.filter(pk__in=ids)
            .select_related("facility_list")
            .order_by("facility_list__name", "name", "id")
        )

    def clean(self):
        cleaned = super().clean()
        start_date = cleaned.get("start_date")
        end_date = cleaned.get("end_date")
        if start_date is None or end_date is None:
            return cleaned
        is_all_day = cleaned.get("is_all_day", False)
        start_time = cleaned.get("start_time")
        end_time = cleaned.get("end_time")
        if not is_all_day:
            for name, value, label in (
                ("start_time", start_time, "開始時刻"),
                ("end_time", end_time, "終了時刻"),
            ):
                if value is None and name not in self.errors:
                    self.add_error(name, f"{label}を入力してください。")
            if start_time is None or end_time is None:
                return cleaned
        try:
            start_at, end_at = to_period(is_all_day, start_date, start_time, end_date, end_time)
        except OverflowError:
            self.add_error("end_date", "日付が正しくありません。")
            return cleaned
        if end_at <= start_at:
            self.add_error("end_date", "終了は、開始より後にしてください。")
            return cleaned
        cleaned["start_at"] = start_at
        cleaned["end_at"] = end_at
        return cleaned

    def reservation_values(self) -> dict:
        """[性質] 純関数（DB操作なし・副作用なし）"""
        data = self.cleaned_data
        return {
            "facility_id": data["facility"].pk,
            "title": data["title"],
            "start_at": data["start_at"],
            "end_at": data["end_at"],
        }


class FacilityForm(forms.Form):
    """施設の登録・変更。入れ先は、自分が管理者の有効な施設リストから選ぶ。"""

    facility_list = forms.ModelChoiceField(
        label="施設リスト",
        queryset=FacilityList.objects.none(),
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    name = forms.CharField(
        label="名前",
        max_length=100,
        widget=forms.TextInput(attrs={"class": "app-input", "autofocus": True}),
    )
    description = forms.CharField(
        label="説明",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-textarea app-input", "rows": 3}),
    )
    is_active = forms.BooleanField(label="予約を受け付ける", required=False, initial=True)

    def __init__(self, *args, user, facility=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.facility = facility
        ids = get_admin_list_ids(user, include_disabled=False)
        if facility is not None:
            ids.add(facility.facility_list_id)
        self.fields["facility_list"].queryset = FacilityList.objects.filter(pk__in=ids).order_by(
            "name"
        )

    def clean(self):
        cleaned = super().clean()
        facility_list = cleaned.get("facility_list")
        name = cleaned.get("name")
        if facility_list is not None and name:
            same = Facility.objects.filter(facility_list=facility_list, name=name)
            if self.facility is not None:
                same = same.exclude(pk=self.facility.pk)
            if same.exists():
                self.add_error("name", "この施設リストには、同じ名前の施設があります。")
        return cleaned
