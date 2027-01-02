"""タスクの登録・変更フォーム（仕様書 §13.2）。"""

import uuid
from pathlib import Path

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q

from attachments.forms import BLOCKED_EXTENSIONS, MAX_ATTACHMENT_SIZE
from contacts.services.permissions import can_view_person
from deals.models import Deal
from deals.permissions import visible_deals_for
from permissions.services import AccessListService
from persons.models import Person
from schedules import notifications, ordering
from schedules.forms import deal_label, get_selectable_deals
from tasks import services
from tasks.models import TaskList
from tasks.permissions import editable_task_list_ids


class _LabeledModelMultipleChoiceField(forms.ModelMultipleChoiceField):
    def clean(self, value):
        try:
            return super().clean(value)
        except (ValueError, TypeError):
            raise forms.ValidationError("選び直してください。")


def sorted_task_lists(task_lists, pref_map) -> list:
    """タスクリストを、利用者の順番・表示名の順に並べる。

    [性質] 純関数（DB操作なし・副作用なし）
    [出力] [(TaskList, 画面に出す名前)]
    """
    labelled = [
        (item, pref_map.get(item.pk, {}).get("label") or item.name) for item in task_lists
    ]
    return sorted(
        labelled,
        key=lambda pair: ordering.calc_calendar_sort_key(pair[0].pk, pref_map, pair[1]),
    )


def build_deal_field():
    """案件の欄。画面の欄は schedules/_deal_picker.html（検索して選ぶ）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return forms.ModelChoiceField(
        label="案件",
        queryset=Deal.objects.none(),
        required=False,
        widget=forms.HiddenInput,
    )


class SelectedDealMixin:
    """案件の欄があるフォームの、画面に出す「選ばれている案件」。"""

    def selected_deal(self):
        """今の画面で選ばれている案件（選べないものは含めない）。

        [性質] 準関数（DB読み取り）
        [出力] {pk, label} | None
        """
        if "deal" not in self.fields:
            return None
        value = self["deal"].value()
        if not value:
            return None
        try:
            deal = self.fields["deal"].queryset.filter(pk=value).first()
        except (ValueError, ValidationError):
            return None
        return None if deal is None else {"pk": deal.pk, "label": deal_label(deal)}


class TaskForm(SelectedDealMixin, forms.Form):
    """タスクの登録・変更。

    登録は、親がなければ「タスクリスト」を、子を足すときは「親タスク」を出す。
    変更で「親タスク」を出すのは、子・孫だけ。
    """

    title = forms.CharField(
        label="件名",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    task_list = forms.ModelChoiceField(
        label="タスクリスト",
        queryset=TaskList.objects.none(),
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    parent = forms.ChoiceField(label="親タスク", choices=())
    due_date = forms.DateField(
        label="期限",
        required=False,
        widget=forms.DateInput(attrs={"class": "app-input", "type": "date"}, format="%Y-%m-%d"),
    )
    is_sequential = forms.BooleanField(label="子のタスクを順番どおりに行う", required=False)
    memo = forms.CharField(
        label="メモ",
        required=False,
        widget=forms.Textarea(
            attrs={"class": "app-textarea app-input app-textarea--event-memo", "rows": 3}
        ),
    )
    participants = _LabeledModelMultipleChoiceField(
        label="参加者（社内）",
        queryset=get_user_model().objects.none(),
        required=False,
        widget=forms.MultipleHiddenInput,
    )
    persons = _LabeledModelMultipleChoiceField(
        label="関係者（社外）",
        queryset=Person.objects.none(),
        required=False,
        widget=forms.MultipleHiddenInput,
    )
    deal = build_deal_field()
    attachment_memo = forms.CharField(
        label="添付のメモ",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    notify = forms.BooleanField(label="参加者にメールで知らせる", required=False)

    def __init__(
        self, *args, user, task=None, parent_rows=None, allow_files=False, **kwargs
    ):
        """parent_rows は [(タスク, 段, 選べない理由)]。None なら「タスクリスト」を出す。"""
        self.user = user
        self.task = task
        self.parent_rows = parent_rows
        self.allow_files = allow_files and user.has_perm("attachments.add_attachment")
        self.uploads = []
        super().__init__(*args, **kwargs)
        if parent_rows is None:
            del self.fields["parent"]
        else:
            self.fields["parent"].choices = [
                (str(node.pk), node.title) for node, _depth, _reason in parent_rows
            ]
        if parent_rows is None and task is None:
            self._setup_task_list()
        else:
            del self.fields["task_list"]
        self._setup_participants()
        self._setup_persons()
        self._setup_deal()

    def _setup_task_list(self):
        pref_map = AccessListService.get_task_list_pref_map(self.user)
        field = self.fields["task_list"]
        field.queryset = TaskList.objects.filter(pk__in=editable_task_list_ids(self.user))
        field.label_from_instance = (
            lambda item: pref_map.get(item.pk, {}).get("label") or item.name
        )
        field.choices = [("", field.empty_label)] + [
            (item.pk, label) for item, label in sorted_task_lists(field.queryset, pref_map)
        ]

    def _setup_participants(self):
        query = Q(is_active=True)
        if self.task is not None:
            query |= Q(pk__in=self.task.task_users.values("user_id"))
        self.fields["participants"].queryset = (
            get_user_model()
            .objects.filter(query)
            .select_related("department", "person__primary_contact")
            .order_by("username")
        )

    def _setup_persons(self):
        query = Q(
            pk__in=Person.objects.visible_for(self.user)
            .filter(status=Person.Status.ACTIVE)
            .values("pk")
        )
        if self.task is not None:
            query |= Q(
                pk__in=[p.pk for p in services.get_visible_task_persons(self.user, self.task)]
            )
        self.fields["persons"].queryset = Person.objects.filter(query).select_related(
            "primary_contact__company"
        )

    def _setup_deal(self):
        # 今の案件が見えない利用者には、欄を出さない（サービス層で、そのまま残す）
        current = self.task.deal_id if self.task is not None else None
        if current is not None and not visible_deals_for(self.user).filter(pk=current).exists():
            del self.fields["deal"]
            return
        include_ids = (current, getattr(self.initial.get("deal"), "pk", None))
        self.fields["deal"].queryset = (
            get_selectable_deals(self.user, include_ids)
            .select_related("company")
            .order_by("name", "pk")
        )

    def parent_options(self) -> list:
        """親タスクの選択欄に並べる内容。

        [性質] 純関数（DB操作なし・副作用なし）
        """
        if not self.parent_rows:
            return []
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
        """選ばれた親の ID（欄がなければ None）。"""
        value = self.cleaned_data.get("parent")
        return uuid.UUID(value) if value else None

    def selected_values(self, name) -> set[str]:
        """今の画面で選ばれている参加者・相手の ID（文字列）。

        [性質] 純関数（DB操作なし・副作用なし）
        """
        if self.is_bound:
            raw = self.data.getlist(self.add_prefix(name))
        else:
            raw = self.initial.get(name) or []
        return {str(getattr(value, "pk", value)) for value in raw if value}

    def participant_choices(self) -> list:
        """参加者の選択の一覧（ユーザー, 選ばれているか）。

        [性質] 準関数（DB読み取り）
        """
        ids = self.selected_values("participants")
        return [
            (user, str(user.pk) in ids) for user in self.fields["participants"].queryset
        ]

    def selected_persons(self) -> list:
        """画面に並べる、選ばれている相手。選べないパーソンは含めない。

        [性質] 準関数（DB読み取り）
        """
        ids = self.selected_values("persons")
        if not ids:
            return []
        persons = [
            person
            for person in self.fields["persons"].queryset
            if str(person.pk) in ids and can_view_person(self.user, person)
        ]
        return sorted(persons, key=lambda p: (p.display_name, str(p.pk)))

    def mailable_ids_text(self) -> str:
        """画面で「N人にメールを送ります」を数えるための、送れる相手の ID。

        [性質] 準関数（DB読み取り）
        """
        return ",".join(
            str(pk) for pk in sorted(notifications.get_mailable_user_ids(self.user))
        )

    def clean(self):
        cleaned = super().clean()
        if self.allow_files:
            self._clean_files()
        return cleaned

    def _clean_files(self):
        errors = []
        uploads = self.files.getlist("files") if self.files else []
        for upload in uploads:
            if upload.size > MAX_ATTACHMENT_SIZE:
                errors.append(f"「{upload.name}」: ファイルサイズは15MB以下にしてください。")
            if Path(upload.name).suffix.lower() in BLOCKED_EXTENSIONS:
                errors.append(
                    f"「{upload.name}」: このファイル形式はセキュリティ上の理由によりアップロードできません。"
                )
        if errors:
            self.add_error(None, errors)
        else:
            self.uploads = uploads
