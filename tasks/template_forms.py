"""テンプレートの登録・変更、項目の登録・変更、テンプレートからの作成のフォーム（仕様書 §11.5）。"""

import uuid

from django import forms
from django.contrib.auth import get_user_model
from django.utils import timezone

from permissions.services import AccessListService
from schedules import notifications
from schedules.forms import get_selectable_deals
from tasks import template_services
from tasks.forms import SelectedDealMixin, build_deal_field, sorted_task_lists
from tasks.models import TaskList, TaskTemplateItem
from tasks.permissions import editable_task_list_ids

TEXT = {"class": "app-input"}
SELECT = {"class": "app-select app-input"}
TEXTAREA = {"class": "app-textarea app-input app-textarea--event-memo", "rows": 3}


def _setup_task_list(field, user, *, keep_id=None):
    """タスクリストの選択欄。編集者以上のリストを、利用者の順番・表示名で並べる。

    keep_id は、今の置き場（無効になっていても、そのままにできるように出す）。
    """
    pref_map = AccessListService.get_task_list_pref_map(user)
    ids = set(editable_task_list_ids(user))
    if keep_id is not None:
        ids.add(keep_id)
    field.queryset = TaskList.objects.filter(pk__in=ids)
    field.label_from_instance = (
        lambda item: pref_map.get(item.pk, {}).get("label") or item.name
    )
    field.choices = [("", field.empty_label)] + [
        (item.pk, label) for item, label in sorted_task_lists(field.queryset, pref_map)
    ]


def _task_list_field(label):
    return forms.ModelChoiceField(
        label=label,
        queryset=TaskList.objects.none(),
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs=SELECT),
    )


class TemplateForm(forms.Form):
    # 欄の名前を title にすると、ウインドウを開いたときに、この欄へ移る
    title = forms.CharField(
        label="タスクテンプレート名", max_length=255, widget=forms.TextInput(attrs=TEXT)
    )
    task_list = _task_list_field("タスクリスト（置き場）")
    description = forms.CharField(
        label="説明", required=False, widget=forms.Textarea(attrs=TEXTAREA)
    )

    def __init__(self, *args, user, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        _setup_task_list(
            self.fields["task_list"],
            user,
            keep_id=template.task_list_id if template else None,
        )


def _assignee_label(user) -> str:
    label = user.display_name or user.username
    if user.department:
        label += f"（{user.department.name}）"
    return label if user.is_active else f"{label}（無効）"


class ItemForm(forms.Form):
    title = forms.CharField(label="件名", max_length=255, widget=forms.TextInput(attrs=TEXT))
    parent = forms.ChoiceField(label="親の項目", required=False, choices=())
    due_offset_days = forms.IntegerField(
        label="開始日から○日後（期限）",
        required=False,
        min_value=0,
        max_value=TaskTemplateItem.MAX_DUE_OFFSET_DAYS,
        widget=forms.NumberInput(attrs={**TEXT, "inputmode": "numeric", "min": 0}),
    )
    assignee = forms.ModelChoiceField(
        label="参加者",
        queryset=get_user_model().objects.none(),
        required=False,
        empty_label="（なし）",
        widget=forms.Select(attrs=SELECT),
    )
    is_sequential = forms.BooleanField(label="下の項目を順番どおりに行う", required=False)
    memo = forms.CharField(label="メモ", required=False, widget=forms.Textarea(attrs=TEXTAREA))

    def __init__(self, *args, tree, item=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.parent_rows = tree.parent_candidates(item)
        self.fields["parent"].choices = [("", "（最上位）")] + [
            (str(node.pk), node.title) for node, _depth, _reason in self.parent_rows
        ]
        field = self.fields["assignee"]
        field.queryset = template_services.get_assignee_candidates(item)
        field.label_from_instance = _assignee_label

    def parent_options(self) -> list:
        """親の項目の選択欄に並べる内容。

        [性質] 純関数（DB操作なし・副作用なし）
        """
        selected = str(self["parent"].value() or "")
        return [
            {
                "value": str(node.pk),
                "label": "　" * (depth - 1) + node.title,
                "reason": reason,
                "selected": str(node.pk) == selected,
            }
            for node, depth, reason in self.parent_rows
        ]

    def parent_id(self):
        value = self.cleaned_data.get("parent")
        return uuid.UUID(value) if value else None


class UseTemplateForm(SelectedDealMixin, forms.Form):
    start_date = forms.DateField(
        label="開始日",
        widget=forms.DateInput(attrs={**TEXT, "type": "date"}, format="%Y-%m-%d"),
    )
    deal = build_deal_field()
    task_list = _task_list_field("作り先のタスクリスト")
    notify = forms.BooleanField(label="参加者にメールで知らせる", required=False)

    def __init__(self, *args, user, template, **kwargs):
        initial = kwargs.setdefault("initial", {})
        initial.setdefault("start_date", timezone.localdate())
        if editable_task_list_ids(user).filter(pk=template.task_list_id).exists():
            initial.setdefault("task_list", template.task_list_id)
        self.user = user
        super().__init__(*args, **kwargs)
        _setup_task_list(self.fields["task_list"], user)
        # 選べるのは、タスクの入力と同じ（見られる、アーカイブしていない案件）
        self.fields["deal"].queryset = (
            get_selectable_deals(user).select_related("company").order_by("name", "pk")
        )

    def mail_count(self, tree) -> int:
        """知らせると、メールが届く人数（項目の参加者のうち、送れる人）。

        [性質] 準関数（DB読み取り）
        """
        assignees = {
            item.assignee_id for item in tree.by_id.values() if item.assignee_id is not None
        }
        return len(notifications.get_mailable_user_ids(self.user) & assignees)
