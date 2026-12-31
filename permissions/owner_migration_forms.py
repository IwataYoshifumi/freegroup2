"""担当者に問題があるレコードの一括付け替えフォーム（§9.2.2）。"""

from __future__ import annotations

from django import forms
from django.contrib.auth import get_user_model

from permissions.migration_audit import eligible_active_user_q


class BulkOwnerReassignSelectForm(forms.Form):
    """付け替え先ユーザー選択フォーム。"""

    new_owner = forms.ModelChoiceField(
        label="新しい担当者",
        queryset=get_user_model().objects.none(),
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-input"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        User = get_user_model()
        self.fields["new_owner"].queryset = (
            User.objects.filter(eligible_active_user_q())
            .select_related("department")
            .order_by("username")
        )
        self.fields["new_owner"].label_from_instance = (
            lambda u: f"{u.display_name} (@{u.username})"
        )
