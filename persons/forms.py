"""persons アプリのフォーム定義。"""

from __future__ import annotations

from django import forms

from permissions.services import AccessListService
from persons.models import PersonList


class PersonReassignListForm(forms.Form):
    """パーソンの所属パーソンリスト付け替えフォーム（ACL §4.6 / §4.10）。"""

    new_person_list = forms.ModelChoiceField(
        queryset=PersonList.objects.none(),
        widget=forms.Select(attrs={"class": "app-select app-input"}),
        label="新しいパーソンリスト",
        empty_label="選択してください",
    )

    def __init__(self, *args, user=None, person=None, **kwargs):
        super().__init__(*args, **kwargs)
        editable_ids = (
            set(AccessListService.editable_person_list_ids(user))
            if user is not None
            else set()
        )
        qs = PersonList.objects.filter(pk__in=editable_ids, is_disabled=False)
        if person is not None and getattr(person, "person_list_id", None) is not None:
            qs = qs.exclude(pk=person.person_list_id)
        qs = qs.order_by("name")
        self.fields["new_person_list"].queryset = qs
        self.has_choices = qs.exists()
