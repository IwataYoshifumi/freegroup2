"""部署（Department）管理画面のフォーム定義（指示書 2-2c / HIG v1.6.3）。"""

from __future__ import annotations

from django import forms
from django.core.exceptions import ValidationError

from .models import Department
from .services import build_department_tree_rows, get_department_descendant_ids


class _OrderedDepartmentChoiceIterator(forms.models.ModelChoiceIterator):
    def __iter__(self):
        if self.field.empty_label is not None:
            yield ("", self.field.empty_label)
        for row in self.field._ordered_rows:
            dept = row["dept"]
            depth = row["depth"]
            prefix = f"{'　' * depth}{'└ ' if depth else ''}"
            suffix = "（無効）" if not dept.is_active else ""
            yield (
                forms.models.ModelChoiceIteratorValue(dept.pk, dept),
                f"{prefix}{dept.name}{suffix}",
            )


class TreeDepartmentChoiceField(forms.ModelChoiceField):
    """親子階層順に字下げ表示する親部署選択フィールド。"""

    iterator = _OrderedDepartmentChoiceIterator

    def __init__(self, *args, ordered_rows: list[dict] | None = None, **kwargs):
        self._ordered_rows = ordered_rows or []
        super().__init__(*args, **kwargs)


class DepartmentCreateForm(forms.Form):
    """部署作成フォーム（名前・コード・親部署）。"""

    name = forms.CharField(
        label="部署名",
        max_length=200,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "例: 第一営業課"}
        ),
    )
    code = forms.CharField(
        label="部署コード",
        max_length=64,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "任意（例: SALES-01）"}
        ),
    )
    parent = TreeDepartmentChoiceField(
        label="親部署",
        queryset=Department.objects.none(),
        required=False,
        empty_label="（最上位部署）",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        allowed_qs = Department.objects.all().order_by("sort_order", "name", "pk")
        ordered_rows = build_department_tree_rows(list(allowed_qs))
        self.fields["parent"]._ordered_rows = ordered_rows
        self.fields["parent"].queryset = allowed_qs

    def clean_name(self) -> str:
        val = (self.cleaned_data.get("name") or "").strip()
        if not val:
            raise ValidationError("部署名を入力してください。")
        return val

    def clean_code(self) -> str | None:
        val = (self.cleaned_data.get("code") or "").strip() or None
        if val is not None and Department.objects.filter(code=val).exists():
            raise ValidationError("この部署コードはすでに使われています。")
        return val


class DepartmentUpdateForm(forms.Form):
    """部署基本情報編集フォーム（部署名・部署コード）。"""

    name = forms.CharField(
        label="部署名",
        max_length=200,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "例: 第一営業課"}
        ),
    )
    code = forms.CharField(
        label="部署コード",
        max_length=64,
        required=False,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "任意（例: SALES-01）"}
        ),
    )

    def __init__(self, *args, instance: Department, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)

    def clean_name(self) -> str:
        val = (self.cleaned_data.get("name") or "").strip()
        if not val:
            raise ValidationError("部署名を入力してください。")
        return val

    def clean_code(self) -> str | None:
        val = (self.cleaned_data.get("code") or "").strip() or None
        if val is not None:
            if (
                Department.objects.filter(code=val)
                .exclude(pk=self.instance.pk)
                .exists()
            ):
                raise ValidationError("この部署コードはすでに使われています。")
        return val


class DepartmentChangeParentForm(forms.Form):
    """親部署変更フォーム（自分自身と下の部署を除外・循環防止）。"""

    parent = TreeDepartmentChoiceField(
        label="変更後の親部署",
        queryset=Department.objects.none(),
        required=False,
        empty_label="（最上位部署）",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, instance: Department, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)

        excluded_ids = {instance.pk} | get_department_descendant_ids(instance.pk)
        allowed_qs = Department.objects.exclude(pk__in=excluded_ids).order_by(
            "sort_order", "name", "pk"
        )
        ordered_rows = build_department_tree_rows(list(allowed_qs))
        self.fields["parent"]._ordered_rows = ordered_rows
        self.fields["parent"].queryset = allowed_qs

    def clean_parent(self) -> Department | None:
        parent = self.cleaned_data.get("parent")
        if parent is not None:
            descendant_ids = get_department_descendant_ids(self.instance.pk)
            if parent.pk == self.instance.pk or parent.pk in descendant_ids:
                raise ValidationError("親部署に自分自身や下の部署は選べません。")
        new_parent_id = parent.pk if parent is not None else None
        if new_parent_id == self.instance.parent_id:
            raise ValidationError("現在と同じ親部署が選択されています。")
        return parent


class UserDepartmentChangeForm(forms.Form):
    """ユーザー所属部署変更フォーム（有効な部署を階層順で選択・未設定可）。"""

    department = TreeDepartmentChoiceField(
        label="新しい部署",
        queryset=Department.objects.none(),
        required=False,
        empty_label="未設定",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        active_qs = Department.objects.filter(is_active=True).order_by(
            "sort_order", "name", "pk"
        )
        ordered_rows = build_department_tree_rows(list(active_qs))
        self.fields["department"]._ordered_rows = ordered_rows
        self.fields["department"].queryset = active_qs

    def clean_department(self) -> Department | None:
        dept = self.cleaned_data.get("department")
        if dept is not None and not dept.is_active:
            raise ValidationError("無効化された部署は選択できません。")
        return dept
