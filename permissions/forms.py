"""AccessList / ACLEntry 管理画面のフォーム定義（設計書 §2.3.1 / §4.2 / §5.4 / HIG v1.6.3）。"""

from django import forms
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Q

from accounts.models import CustomUser, Department, UserGroup

from .models import ACLEntry, AclPermissionLevel, AclRole


TEMPLATE_CHOICES = [
    ("none", "ひな形なし（自分のみ管理者）"),
    ("a", "自部署は編集、全社は閲覧"),
    ("b", "全社は編集"),
    ("c", "本人のみ管理者＋自部署は閲覧"),
]

TARGET_TYPE_CHOICES = [
    ("user", "ユーザー"),
    ("department", "部署"),
    ("user_group", "ユーザーグループ"),
    ("all_users", "全ユーザー"),
]


class AccessListCreateForm(forms.Form):
    """AccessList 新規作成フォーム（§2.3.1 No.2 / §5.4 ひな形＋全社グループ指定）。"""

    name = forms.CharField(
        label="アクセスリスト名",
        max_length=100,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "例: 営業部と社長"}
        ),
    )
    description = forms.CharField(
        label="説明",
        required=False,
        widget=forms.Textarea(
            attrs={
                "class": "app-input",
                "rows": 3,
                "placeholder": "このアクセスリストの用途や対象範囲",
            }
        ),
    )
    template = forms.ChoiceField(
        label="ひな形",
        choices=TEMPLATE_CHOICES,
        initial="none",
        required=False,
        widget=forms.RadioSelect,
    )
    department = forms.ModelChoiceField(
        label="自部署",
        queryset=Department.objects.none(),
        required=False,
        empty_label="部署を選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    company_edit_group = forms.ModelChoiceField(
        label="全社グループ（編集者）",
        queryset=UserGroup.objects.none(),
        required=False,
        empty_label="指定しない",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    company_view_group = forms.ModelChoiceField(
        label="全社グループ（閲覧者）",
        queryset=UserGroup.objects.none(),
        required=False,
        empty_label="指定しない",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user: CustomUser | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = Department.objects.filter(
            is_active=True
        ).order_by("name")
        ug_qs = UserGroup.objects.order_by("name")
        self.fields["company_edit_group"].queryset = ug_qs
        self.fields["company_view_group"].queryset = ug_qs

        if (
            not self.is_bound
            and user is not None
            and getattr(user, "department_id", None) is not None
        ):
            active_dept = Department.objects.filter(
                pk=user.department_id, is_active=True
            ).first()
            if active_dept is not None:
                self.fields["department"].initial = active_dept.pk

    def clean(self):
        cleaned = super().clean()
        template_code = cleaned.get("template") or "none"
        cleaned["template"] = template_code
        dept = cleaned.get("department")
        edit_ug = cleaned.get("company_edit_group")
        view_ug = cleaned.get("company_view_group")

        if template_code in ("a", "c") and dept is None:
            self.add_error(
                "department",
                "このひな形を選んだ場合は「自部署」を選択してください。",
            )
        if edit_ug is not None and view_ug is not None and edit_ug.pk == view_ug.pk:
            raise ValidationError(
                "全社グループ（編集者）と全社グループ（閲覧者）に同じグループは指定できません。"
            )
        return cleaned


class AccessListUpdateForm(forms.Form):
    """AccessList 名前・説明編集フォーム（§2.3.1 No.4）。"""

    name = forms.CharField(
        label="アクセスリスト名",
        max_length=100,
        required=True,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    description = forms.CharField(
        label="説明",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-input", "rows": 3}),
    )


class ACLEntryForm(forms.Form):
    """ACLEntry 追加・編集フォーム（§2.3.1 No.6〜7）。業務検証はサービス層へ委譲する。"""

    target_type = forms.ChoiceField(
        label="対象種別",
        choices=TARGET_TYPE_CHOICES,
        initial="user",
        widget=forms.RadioSelect,
    )
    target_user = forms.ModelChoiceField(
        label="ユーザー",
        queryset=CustomUser.objects.none(),
        required=False,
        empty_label="ユーザーを選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    target_department = forms.ModelChoiceField(
        label="部署",
        queryset=Department.objects.none(),
        required=False,
        empty_label="部署を選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    target_user_group = forms.ModelChoiceField(
        label="ユーザーグループ",
        queryset=UserGroup.objects.none(),
        required=False,
        empty_label="ユーザーグループを選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    permission_level = forms.ChoiceField(
        label="権限レベル",
        choices=AclPermissionLevel.choices,
        initial=AclPermissionLevel.VIEWER,
        widget=forms.RadioSelect,
    )
    order = forms.IntegerField(
        label="並び順",
        min_value=1,
        required=True,
        widget=forms.NumberInput(attrs={"class": "app-input app-input--number", "min": 1}),
    )

    def __init__(self, *args, instance: ACLEntry | None = None, **kwargs):
        self.instance = instance
        super().__init__(*args, **kwargs)

        user_filter = Q(is_active=True)
        dept_filter = Q(is_active=True)
        if instance is not None and not instance.is_all_users and instance.target_content_type_id:
            model_name = instance.target_content_type.model
            if model_name == "customuser" and instance.target_object_id.isdigit():
                user_filter |= Q(pk=int(instance.target_object_id))
            elif model_name == "department" and instance.target_object_id.isdigit():
                dept_filter |= Q(pk=int(instance.target_object_id))

        user_qs = (
            CustomUser.objects.filter(user_filter)
            .select_related("person__primary_contact")
            .order_by("username")
        )
        dept_qs = (
            Department.objects.filter(dept_filter)
            .select_related("parent")
            .order_by("name")
        )
        ug_qs = UserGroup.objects.order_by("name")

        self.fields["target_user"].queryset = user_qs
        self.fields["target_user"].label_from_instance = (
            lambda u: f"{u.display_name}（{u.username}）"
            if getattr(u, "display_name", "") and u.display_name != u.username
            else u.username
        )
        self.fields["target_department"].queryset = dept_qs
        self.fields["target_user_group"].queryset = ug_qs

        if not self.is_bound and instance is not None:
            self.fields["permission_level"].initial = instance.permission_level
            self.fields["order"].initial = instance.order
            if instance.is_all_users:
                self.fields["target_type"].initial = "all_users"
            elif instance.target_content_type_id:
                m = instance.target_content_type.model
                if m == "customuser" and instance.target_object_id.isdigit():
                    self.fields["target_type"].initial = "user"
                    self.fields["target_user"].initial = int(instance.target_object_id)
                elif m == "department" and instance.target_object_id.isdigit():
                    self.fields["target_type"].initial = "department"
                    self.fields["target_department"].initial = int(instance.target_object_id)
                elif m == "usergroup":
                    self.fields["target_type"].initial = "user_group"
                    self.fields["target_user_group"].initial = instance.target_object_id

    def build_entry(self, *, access_list) -> ACLEntry:
        """フォーム入力から未保存または編集済みの ACLEntry インスタンスを組み立てる。"""
        cleaned = self.cleaned_data
        entry = self.instance if self.instance is not None else ACLEntry(access_list=access_list)
        entry.access_list = access_list
        entry.order = cleaned["order"]
        entry.permission_level = cleaned["permission_level"]

        t_type = cleaned["target_type"]
        if t_type == "all_users":
            entry.is_all_users = True
            entry.target_content_type = None
            entry.target_object_id = ""
        elif t_type == "user":
            user_obj = cleaned["target_user"]
            entry.is_all_users = False
            entry.target_content_type = ContentType.objects.get_for_model(CustomUser)
            entry.target_object_id = str(user_obj.pk)
        elif t_type == "department":
            dept_obj = cleaned["target_department"]
            entry.is_all_users = False
            entry.target_content_type = ContentType.objects.get_for_model(Department)
            entry.target_object_id = str(dept_obj.pk)
        elif t_type == "user_group":
            ug_obj = cleaned["target_user_group"]
            entry.is_all_users = False
            entry.target_content_type = ContentType.objects.get_for_model(UserGroup)
            entry.target_object_id = str(ug_obj.pk)
        return entry

    def clean(self):
        cleaned = super().clean()
        t_type = cleaned.get("target_type")
        if t_type == "user" and cleaned.get("target_user") is None:
            self.add_error("target_user", "ユーザーを選択してください。")
        elif t_type == "department" and cleaned.get("target_department") is None:
            self.add_error("target_department", "部署を選択してください。")
        elif t_type == "user_group" and cleaned.get("target_user_group") is None:
            self.add_error("target_user_group", "ユーザーグループを選択してください。")
        return cleaned


ROLE_FILTER_CHOICES = [("", "すべて")] + list(AclRole.choices)
