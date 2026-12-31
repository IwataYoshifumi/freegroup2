"""cards アプリの Form 層。

- UploadForm（仕様書 v1.1.0 §3.1.2）：services.image_processor.validate_image を
  clean_image() で呼び出し、拡張子・サイズ検証をフォームレベルで実施する。
- BusinessCardEditForm（v1.7）：名刺編集画面（CardEditView）用。orientation /
  error_message の手動編集に使う ModelForm。
"""

from django import forms
from django.contrib.auth import get_user_model

from permissions.services import AccessListService
from persons.models import PersonList

from .models import BusinessCard
from .services.image_processor import validate_image


class UploadForm(forms.Form):
    image = forms.ImageField(required=True, label="名刺画像")

    def clean_image(self):
        uploaded_file = self.cleaned_data["image"]
        validate_image(uploaded_file)
        return uploaded_file


class OriginalImageUploadForm(forms.Form):
    """名刺画像アップロード時のパーソンリスト選択フォーム（設計方針 §8.3.5）。"""

    person_list = forms.ModelChoiceField(
        label="登録先パーソンリスト",
        queryset=PersonList.objects.none(),
        required=True,
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        editable_ids = AccessListService.editable_person_list_ids(user)
        qs = PersonList.objects.filter(
            pk__in=editable_ids, is_disabled=False
        ).order_by("name")
        self.fields["person_list"].queryset = qs
        self.has_editable_person_lists = qs.exists()


class BusinessCardEditForm(forms.ModelForm):
    """名刺（BusinessCard）編集フォーム（v1.7、CardEditView 用）。

    [性質] presentation 層クラス（DB 操作なし・副作用なし）

    編集対象は orientation（別表 C.2 の 5 値）と error_message のみ。ocr_result /
    ocr_status / claimed_at の終端化は View 側（「名刺でない」設定）の責務で本フォームは
    扱わない。widget には既存 BEM クラス app-input を付与する（CLAUDE.md §7）。
    """

    class Meta:
        model = BusinessCard
        fields = ["orientation", "error_message"]
        widgets = {
            "orientation": forms.Select(attrs={"class": "app-input"}),
            "error_message": forms.Textarea(attrs={"class": "app-input", "rows": 3}),
        }
        labels = {
            "orientation": "向き（OSD/OCR 判定）",
            "error_message": "エラーメッセージ（メモ）",
        }


class OriginalReassignOwnerForm(forms.Form):
    """元画像の担当者（owner）変更フォーム（ACL 設計方針 §4.14.1 / §8.3.3）。"""

    new_owner = forms.ModelChoiceField(
        label="新しい担当者",
        queryset=get_user_model().objects.none(),
        required=True,
        empty_label="--- 選択してください ---",
        error_messages={"required": "新しい担当者を選択してください。"},
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, original, **kwargs):
        from permissions.migration_audit import eligible_active_user_q

        super().__init__(*args, **kwargs)
        self.original = original
        qs = (
            get_user_model()
            .objects.filter(eligible_active_user_q())
            .exclude(pk=original.owner_id)
            .order_by("username")
        )
        self.fields["new_owner"].queryset = qs
        self.has_target_choices = qs.exists()

    def clean_new_owner(self):
        new_owner = self.cleaned_data.get("new_owner")
        if new_owner is not None and new_owner.pk == self.original.owner_id:
            raise forms.ValidationError("現在と同じ担当者は選択できません。")
        return new_owner
