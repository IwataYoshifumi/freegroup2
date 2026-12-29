"""UserGroup 管理画面のフォーム定義（設計書 §2.3.2 No.10〜16 / §4.4 / HIG v1.6.3）。"""

from django import forms
from django.core.exceptions import ValidationError

from accounts.models import CustomUser
from permissions.models import AccessList
from permissions.services import AccessListService


class UserGroupCreateForm(forms.Form):
    """UserGroup 新規作成フォーム（既存ACL選択 または add_accesslist 所持時は新規専用ACL同時作成）。"""

    name = forms.CharField(
        label="グループ名",
        max_length=100,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "app-input", "placeholder": "例: 全社監査メンバー"}
        ),
    )
    description = forms.CharField(
        label="説明",
        required=False,
        widget=forms.Textarea(
            attrs={"class": "app-input", "rows": 3, "placeholder": "グループの用途や対象者"}
        ),
    )
    acl_mode = forms.ChoiceField(
        label="アクセスリストの指定方法",
        choices=[("existing", "既存のアクセスリストを使う")],
        initial="existing",
        required=False,
        widget=forms.RadioSelect,
    )
    access_list = forms.ModelChoiceField(
        label="管理用のアクセスリスト",
        queryset=AccessList.objects.none(),
        required=False,
        empty_label="アクセスリストを選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    new_acl_name = forms.CharField(
        label="新しい専用アクセスリスト名",
        max_length=100,
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "app-input",
                "placeholder": "省略時は「<グループ名>のACL」で作成",
            }
        ),
    )

    def __init__(self, *args, user: CustomUser | None = None, **kwargs):
        self.user = user
        self.can_create_new_acl = AccessListService.can_create_access_list(user)
        super().__init__(*args, **kwargs)

        admin_acl_ids = AccessListService.administrable_access_list_ids(user)
        self.fields["access_list"].queryset = AccessList.objects.filter(
            pk__in=admin_acl_ids
        ).order_by("name")

        if self.can_create_new_acl:
            self.fields["acl_mode"].choices = [
                ("existing", "既存のアクセスリストを使う"),
                ("create_new", "新しい専用アクセスリストを同時に作成"),
            ]
        else:
            self.fields["acl_mode"].choices = [
                ("existing", "既存のアクセスリストを使う"),
            ]

    def clean(self):
        cleaned = super().clean()
        mode = cleaned.get("acl_mode") or "existing"
        cleaned["acl_mode"] = mode
        if mode == "create_new":
            if not self.can_create_new_acl:
                raise ValidationError(
                    "新しいアクセスリストを同時に作成する権限がありません。"
                )
        elif mode == "existing":
            if cleaned.get("access_list") is None:
                self.add_error(
                    "access_list",
                    "このグループを管理するアクセスリストを選択してください。",
                )
        else:
            raise ValidationError("アクセスリストの指定方法が不正です。")
        return cleaned


class UserGroupUpdateForm(forms.Form):
    """UserGroup 編集フォーム（名前・説明・管理用 ACL 差し替え、§2.3.2 No.13 / §4.4）。"""

    name = forms.CharField(
        label="グループ名",
        max_length=100,
        required=True,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    description = forms.CharField(
        label="説明",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-input", "rows": 3}),
    )
    access_list = forms.ModelChoiceField(
        label="管理用のアクセスリスト",
        queryset=AccessList.objects.none(),
        required=True,
        empty_label="アクセスリストを選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user: CustomUser | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        admin_acl_ids = AccessListService.administrable_access_list_ids(user)
        self.fields["access_list"].queryset = AccessList.objects.filter(
            pk__in=admin_acl_ids
        ).order_by("name")


class UserGroupAddMemberForm(forms.Form):
    """UserGroup メンバー追加フォーム（§2.3.2 No.15）。"""

    user = forms.ModelChoiceField(
        label="追加するユーザー",
        queryset=CustomUser.objects.none(),
        required=True,
        empty_label="ユーザーを選択してください",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )

    def __init__(self, *args, user_group=None, **kwargs):
        super().__init__(*args, **kwargs)
        qs = (
            CustomUser.objects.filter(is_active=True)
            .select_related("person__primary_contact", "department")
            .order_by("username")
        )
        if user_group is not None:
            existing_ids = user_group.members.values_list("id", flat=True)
            qs = qs.exclude(pk__in=existing_ids)
        self.fields["user"].queryset = qs
        self.fields["user"].label_from_instance = (
            lambda u: f"{u.display_name}（{u.username}）"
            if getattr(u, "display_name", "") and u.display_name != u.username
            else u.username
        )
