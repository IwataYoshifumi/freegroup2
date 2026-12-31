"""アクセス範囲リスト共通フォーム（§2.3.3 / §2.3.7 / §2.3.8 / §4.10）。"""

from __future__ import annotations

from django import forms

from common.list_colors import FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR

from .list_registry import AccessScopedListSpec
from .models import AccessList
from .services import AccessListService


class EntityListForm(forms.Form):
    """アクセス範囲リストの作成・変更共通フォーム。"""

    name = forms.CharField(
        label="名前",
        max_length=100,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "例: 全社共通・営業部限定"}
        ),
    )
    description = forms.CharField(
        label="説明",
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "app-input",
                "rows": 3,
                "placeholder": "このリストの用途や対象範囲",
            }
        ),
    )
    access_list = forms.ModelChoiceField(
        label="アクセスリスト",
        queryset=AccessList.objects.none(),
        required=True,
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-input"}),
    )
    edit_scope = forms.ChoiceField(
        label="編集範囲",
        choices=(),
        required=True,
        widget=forms.RadioSelect,
    )
    default_background_color = forms.CharField(
        label="背景色",
        max_length=7,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "app-input js-hex-color-input",
                "placeholder": FALLBACK_BACKGROUND_COLOR,
                "autocomplete": "off",
            }
        ),
    )
    default_text_color = forms.CharField(
        label="文字色",
        max_length=7,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "app-input js-hex-color-input",
                "placeholder": FALLBACK_TEXT_COLOR,
                "autocomplete": "off",
            }
        ),
    )

    def __init__(self, *args, spec: AccessScopedListSpec, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.spec = spec
        self.user = user
        admin_ids = AccessListService.administrable_access_list_ids(user)
        self.fields["access_list"].queryset = AccessList.objects.filter(
            pk__in=admin_ids
        ).order_by("name")
        # 既定の色の入力欄は、既定の色を持つ種類だけ
        if not spec.has_default_color:
            del self.fields["default_background_color"]
            del self.fields["default_text_color"]
        if not spec.has_edit_scope:
            del self.fields["edit_scope"]
            return
        model_cls = spec.get_model()
        scope_field = model_cls._meta.get_field("edit_scope")
        self.fields["edit_scope"].choices = list(scope_field.choices)
        if not self.is_bound and "edit_scope" not in self.initial:
            self.initial["edit_scope"] = scope_field.default
