"""予定の登録・変更フォーム（スケジュール・タスク仕様書 §6.1）。"""

import datetime
import uuid
from pathlib import Path

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from attachments.forms import BLOCKED_EXTENSIONS, MAX_ATTACHMENT_SIZE
from contacts.services.permissions import can_view_person
from deals.models import Deal
from deals.permissions import visible_deals_for
from permissions.services import AccessListService
from persons.models import Person
from schedules import notifications, ordering, recurrence
from schedules.models import Calendar
from schedules.permissions import editable_calendar_list_ids
from schedules.services import get_facility_services, get_visible_event_persons

DEFAULT_START_TIME = datetime.time(9, 0)
DEFAULT_END_TIME = datetime.time(10, 0)


def _midnight(date):
    return timezone.make_aware(datetime.datetime.combine(date, datetime.time(0, 0)))


def to_period(is_all_day, start_date, start_time, end_date, end_time):
    """画面の日付・時刻を、保存する開始・終了にする。終日の終了は最終日の翌日の 0 時。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] is_all_day: bool, 開始日・開始時刻・終了日・終了時刻
    [出力] (start_at, end_at)
    """
    if is_all_day:
        return _midnight(start_date), _midnight(end_date + datetime.timedelta(days=1))
    return (
        timezone.make_aware(datetime.datetime.combine(start_date, start_time)),
        timezone.make_aware(datetime.datetime.combine(end_date, end_time)),
    )


def to_form_period(start_at, end_at, is_all_day) -> dict:
    """保存している開始・終了を、画面の日付・時刻にする。

    [性質] 純関数（DB操作なし・副作用なし）
    [出力] {start_date, start_time, end_date, end_time}
    """
    start = timezone.localtime(start_at)
    end = timezone.localtime(end_at)
    if is_all_day:
        return {
            "start_date": start.date(),
            "start_time": DEFAULT_START_TIME,
            "end_date": end.date() - datetime.timedelta(days=1),
            "end_time": DEFAULT_END_TIME,
        }
    return {
        "start_date": start.date(),
        "start_time": start.time(),
        "end_date": end.date(),
        "end_time": end.time(),
    }


def get_selectable_deals(user, include_ids=()):
    """予定に付けられる案件。見られるアーカイブしていない案件と、include_ids の案件。

    入力欄の検証と、案件の検索が、同じ範囲を使う。include_ids には、呼ぶ側で見られることを
    確かめた案件（今選んである案件）だけを渡す。

    [性質] 準関数（DB読み取り）
    """
    query = Q(pk__in=visible_deals_for(user).filter(is_archived=False).values("pk"))
    for deal_id in include_ids:
        if deal_id is not None:
            query |= Q(pk=deal_id)
    return Deal.objects.filter(query)


def deal_label(deal) -> str:
    """選んだ案件の名札の表示。

    [性質] 準関数（会社を読むことがある）
    """
    return f"{deal.name}（{deal.company.organization}）" if deal.company_id else deal.name


class _LabeledModelMultipleChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        return str(obj)


class EventForm(forms.Form):
    """予定の登録・変更・複製で使うフォーム。"""

    calendar = forms.ModelChoiceField(
        label="カレンダー",
        queryset=Calendar.objects.none(),
        empty_label="--- 選択してください ---",
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    title = forms.CharField(
        label="件名",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "app-input", "autofocus": True}),
    )
    is_all_day = forms.BooleanField(label="終日", required=False)
    start_date = forms.DateField(
        label="開始日",
        widget=forms.DateInput(
            attrs={"class": "app-input", "type": "date", "aria-label": "開始日"},
            format="%Y-%m-%d",
        ),
    )
    start_time = forms.TimeField(
        label="開始時刻",
        required=False,
        widget=forms.TimeInput(
            attrs={"class": "app-input", "type": "time", "aria-label": "開始時刻"},
            format="%H:%M",
        ),
    )
    end_date = forms.DateField(
        label="終了日",
        widget=forms.DateInput(
            attrs={"class": "app-input", "type": "date", "aria-label": "終了日"},
            format="%Y-%m-%d",
        ),
    )
    end_time = forms.TimeField(
        label="終了時刻",
        required=False,
        widget=forms.TimeInput(
            attrs={"class": "app-input", "type": "time", "aria-label": "終了時刻"},
            format="%H:%M",
        ),
    )
    place = forms.CharField(
        label="場所",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )
    memo = forms.CharField(
        label="メモ",
        required=False,
        widget=forms.Textarea(attrs={"class": "app-textarea app-input app-textarea--event-memo", "rows": 3}),
    )
    deal = forms.ModelChoiceField(
        label="案件",
        queryset=Deal.objects.none(),
        required=False,
        widget=forms.HiddenInput,  # 画面の欄は _deal_picker.html（検索して選ぶ）
    )
    participants = _LabeledModelMultipleChoiceField(
        label="参加者（社内）",
        queryset=get_user_model().objects.none(),
        required=False,
        widget=forms.MultipleHiddenInput,
    )
    persons = _LabeledModelMultipleChoiceField(
        label="相手（社外）",
        queryset=Person.objects.none(),
        required=False,
        widget=forms.MultipleHiddenInput,
    )
    attachment_memo = forms.CharField(
        label="添付のメモ",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"class": "app-input"}),
    )

    repeat_type = forms.ChoiceField(
        label="繰り返し",
        required=False,
        choices=recurrence.REPEAT_CHOICES,
        widget=forms.Select(attrs={"class": "app-select app-input"}),
    )
    repeat_interval = forms.IntegerField(
        label="繰り返しの間隔",
        required=False,
        min_value=1,
        max_value=999,
        initial=1,
        widget=forms.NumberInput(attrs={"class": "app-input", "aria-label": "繰り返しの間隔"}),
    )
    repeat_until = forms.DateField(
        label="繰り返しの終了日",
        required=False,
        widget=forms.DateInput(
            attrs={"class": "app-input", "type": "date", "aria-label": "繰り返しの終了日"},
            format="%Y-%m-%d",
        ),
    )
    notify = forms.BooleanField(label="参加者にメールで知らせる", required=False)
    facilities = forms.MultipleChoiceField(
        label="施設",
        required=False,
        widget=forms.MultipleHiddenInput,  # 画面の欄は _facility_picker.html
        error_messages={"invalid_choice": "この施設は予約できません。"},
    )

    def __init__(
        self, *args, user, event=None, allow_files=False, allow_repeat=False, **kwargs
    ):
        self.user = user
        self.event = event
        self.allow_files = allow_files and user.has_perm("attachments.add_attachment")
        self.uploads = []
        super().__init__(*args, **kwargs)
        # 繰り返しは、新しく登録する画面だけ（§7）
        if not allow_repeat:
            for name in ("repeat_type", "repeat_interval", "repeat_until"):
                del self.fields[name]
        self._setup_calendar()
        self._setup_deal()
        self._setup_participants()
        self._setup_persons()
        self._setup_facilities()

    def _setup_calendar(self):
        query = Q(pk__in=editable_calendar_list_ids(self.user))
        if self.event is not None:
            query |= Q(pk=self.event.calendar_id)
        pref_map = AccessListService.get_calendar_list_pref_map(self.user)

        def label(calendar):
            return pref_map.get(calendar.pk, {}).get("label") or calendar.name

        field = self.fields["calendar"]
        field.queryset = Calendar.objects.filter(query)
        field.label_from_instance = label

        def order_key(calendar):
            return ordering.calc_calendar_sort_key(calendar.pk, pref_map, label(calendar))

        field.choices = [("", field.empty_label)] + [
            (calendar.pk, label(calendar))
            for calendar in sorted(field.queryset, key=order_key)
        ]

    def _setup_deal(self):
        # 今の案件が見えない利用者には、欄を出さない（サービス層で、そのまま残す）
        self.deal_locked = False
        if self.event is not None and self.event.deal_id is not None:
            if not visible_deals_for(self.user).filter(pk=self.event.deal_id).exists():
                self.deal_locked = True
                del self.fields["deal"]
                return
        include_ids = (
            self.event.deal_id if self.event is not None else None,
            getattr(self.initial.get("deal"), "pk", None),
        )
        self.fields["deal"].queryset = (
            get_selectable_deals(self.user, include_ids)
            .select_related("company")
            .order_by("name", "pk")
        )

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

    def _setup_participants(self):
        query = Q(is_active=True)
        if self.event is not None:
            query |= Q(
                pk__in=self.event.event_users.values("user_id")
            )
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
        if self.event is not None:
            query |= Q(
                pk__in=[person.pk for person in get_visible_event_persons(self.user, self.event)]
            )
        self.fields["persons"].queryset = Person.objects.filter(query).select_related(
            "primary_contact__company"
        )

    def _setup_facilities(self):
        """施設の欄（施設予約アプリがあるときだけ。§3.1・§6.1）。

        選べる施設も、外せない予約もないときは、欄を出さない。外せない予約（操作者が
        その施設リストの編集者以上でない）があるときは、日時の欄を変えられなくする。
        """
        self.facility_options, self.locked_facilities = [], []
        facility_services = get_facility_services()
        if facility_services is not None:
            self.facility_options, locked = facility_services.get_event_form_facilities(
                self.user, self.event
            )
            self.locked_facilities = locked
        if not self.facility_options and not self.locked_facilities:
            del self.fields["facilities"]
            return
        self.fields["facilities"].choices = [
            (str(f.pk), f.name) for f in self.facility_options
        ]
        if self.event is not None:
            reserved = {
                str(pk)
                for pk in self.event.reservations.values_list("facility_id", flat=True)
            }
            self.initial.setdefault(
                "facilities",
                [str(f.pk) for f in self.facility_options if str(f.pk) in reserved],
            )
        if self.locked_facilities:
            # 送られた値は使わず、今の日時のままにする
            for name, value in to_form_period(
                self.event.start_at, self.event.end_at, self.event.is_all_day
            ).items():
                self.initial[name] = value
                self.fields[name].disabled = True
            self.initial["is_all_day"] = self.event.is_all_day
            self.fields["is_all_day"].disabled = True

    @property
    def facility_locked(self) -> bool:
        return bool(getattr(self, "locked_facilities", None))

    def locked_facility_labels(self) -> list:
        """[性質] 準関数（DB読み取り）"""
        if not self.facility_locked:
            return []
        return get_facility_services().calc_facility_labels(self.user, self.locked_facilities)

    def facility_locked_message(self) -> str:
        """[性質] 純関数（DB操作なし・副作用なし）"""
        return get_facility_services().LOCKED_MESSAGE if self.facility_locked else ""

    def facility_choices(self) -> list:
        """施設の選択の一覧（施設, 選ばれているか）。

        [性質] 純関数（DB操作なし・副作用なし）
        """
        ids = self.selected_values("facilities")
        return [(f, str(f.pk) in ids) for f in self.facility_options]

    def selected_values(self, name) -> set[str]:
        """今の画面で選ばれている参加者・相手の ID（文字列）。

        [性質] 純関数（DB操作なし・副作用なし）
        """
        if self.is_bound:
            raw = self.data.getlist(self.add_prefix(name))
        else:
            raw = self.initial.get(name) or []
        return {str(getattr(value, "pk", value)) for value in raw if value}

    def selected_persons(self) -> list:
        """画面に並べる、選ばれている相手。選べないパーソンは含めない。

        [性質] 準関数（DB読み取り）
        """
        ids = self.selected_values("persons")
        if not ids:
            return []
        persons = []
        for person in self.fields["persons"].queryset:
            if str(person.pk) in ids and can_view_person(self.user, person):
                persons.append(person)
        return sorted(persons, key=lambda p: (p.display_name, str(p.pk)))

    def participant_choices(self) -> list:
        """参加者の選択の一覧（ユーザー, 選ばれているか）。

        [性質] 準関数（DB読み取り）
        """
        ids = self.selected_values("participants")
        return [
            (user, str(user.pk) in ids) for user in self.fields["participants"].queryset
        ]

    def clean(self):
        cleaned = super().clean()
        self._clean_period(cleaned)
        if self.allow_files:
            self._clean_files()
        if "repeat_type" in self.fields:
            self._clean_repeat(cleaned)
            # 繰り返しの予定には、施設をまとめて予約しない。画面で選んだ内容は残るので、
            # 「繰り返さない」に戻せばそのまま予約できる
            if cleaned.get("repeat_type") and "facilities" in cleaned:
                cleaned["facilities"] = []
        return cleaned

    def _clean_repeat(self, cleaned):
        """繰り返しの入力を確かめ、作る予定の日時を cleaned["repeat_periods"] に入れる。"""
        repeat_type = cleaned.get("repeat_type")
        if not repeat_type:
            # 繰り返さないときは、隠れている欄の内容は見ない
            for name in ("repeat_interval", "repeat_until"):
                self.errors.pop(name, None)
            return
        interval = cleaned.get("repeat_interval")
        until = cleaned.get("repeat_until")
        if interval is None and "repeat_interval" not in self.errors:
            self.add_error("repeat_interval", "繰り返しの間隔を入力してください。")
        if until is None and "repeat_until" not in self.errors:
            self.add_error("repeat_until", "繰り返しの終了日を入力してください。")
        if self.files and self.files.getlist("files"):
            self.add_error(
                None,
                "繰り返しの予定には、添付ファイルを付けられません。登録のあとで、1件ずつ追加してください。",
            )
        start_date = cleaned.get("start_date")
        if interval is None or until is None or "start_at" not in cleaned:
            return
        if until < start_date:
            self.add_error("repeat_until", "繰り返しの終了日は、開始日と同じか後の日にしてください。")
            return
        dates = recurrence.calc_repeat_dates(start_date, repeat_type, interval, until)
        if len(dates) > recurrence.REPEAT_LIMIT:
            self.add_error(
                "repeat_until",
                f"作られる予定が{recurrence.REPEAT_LIMIT}件を超えるため、登録できません。"
                "終了日を早くするか、間隔を広げてください。",
            )
            return
        length = cleaned["end_date"] - start_date
        try:
            cleaned["repeat_periods"] = [
                to_period(
                    cleaned.get("is_all_day", False),
                    date,
                    cleaned.get("start_time"),
                    date + length,
                    cleaned.get("end_time"),
                )
                for date in dates
            ]
        except OverflowError:
            self.add_error("repeat_until", "繰り返しの終了日が正しくありません。")

    def mailable_ids_text(self) -> str:
        """画面で「N人にメールを送ります」を数えるための、送れる相手の ID。

        [性質] 準関数（DB読み取り）
        """
        return ",".join(
            str(pk) for pk in sorted(notifications.get_mailable_user_ids(self.user))
        )

    def _clean_period(self, cleaned):
        start_date = cleaned.get("start_date")
        end_date = cleaned.get("end_date")
        if start_date is None or end_date is None:
            return
        is_all_day = cleaned.get("is_all_day", False)
        start_time = cleaned.get("start_time")
        end_time = cleaned.get("end_time")
        if is_all_day:
            if end_date < start_date:
                self.add_error("end_date", "終了日は、開始日と同じか後の日にしてください。")
                return
        else:
            if start_time is None:
                if "start_time" not in self.errors:
                    self.add_error("start_time", "開始時刻を入力してください。")
                return
            if end_time is None:
                if "end_time" not in self.errors:
                    self.add_error("end_time", "終了時刻を入力してください。")
                return
        try:
            start_at, end_at = to_period(
                is_all_day, start_date, start_time, end_date, end_time
            )
        except OverflowError:
            self.add_error("end_date", "日付が正しくありません。")
            return
        if end_at <= start_at:
            self.add_error("end_date", "終了は、開始より後にしてください。")
            return
        cleaned["start_at"] = start_at
        cleaned["end_at"] = end_at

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

    def event_values(self) -> dict:
        """サービス層に渡す値（検証のあとで使う）。

        [性質] 純関数（DB操作なし・副作用なし）
        """
        data = self.cleaned_data
        facility_ids = None  # 欄がないときは、今の予約を変えない
        if "facilities" in self.fields:
            facility_ids = [uuid.UUID(value) for value in data["facilities"]]
            facility_ids += [f.pk for f in self.locked_facilities]
        return {
            "facility_ids": facility_ids,
            "calendar": data["calendar"],
            "title": data["title"],
            "start_at": data["start_at"],
            "end_at": data["end_at"],
            "is_all_day": data["is_all_day"],
            "place": data["place"],
            "memo": data["memo"],
            "deal": data.get("deal"),
            "participants": list(data["participants"]),
            "persons": list(data["persons"]),
        }
