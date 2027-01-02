"""予定から「活動報告を書く」（仕様書 §12.3）。

活動の登録画面に入れる値は URL に積まず、予定の ID（?from_event=）からサーバーが読む。
予定と活動は結びつけない。相手と同席者は、活動を保存するときに登録する。
"""

import uuid

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.utils import timezone

from activities.permissions import can_add_activity_participant
from activities.services import add_activity_person, add_activity_user
from deals.models import PersonRole, UserRole
from deals.permissions import can_edit_deal
from persons.models import Person
from schedules.models import Event
from schedules.permissions import can_view_event
from schedules.services import get_visible_event_persons


def get_report_source_event(user, raw_id) -> Event:
    """?from_event= の予定。画面を開くときも保存のときも、閲覧できることを確かめる。

    [性質] 準関数（DB読み取り。Http404・PermissionDenied を raise）
    [入力] user, raw_id: str
    [出力] Event
    """
    try:
        event_id = uuid.UUID(str(raw_id))
    except ValueError:
        raise Http404
    event = Event.objects.select_related("calendar", "deal").filter(pk=event_id).first()
    if event is None:
        raise Http404
    if not can_view_event(user, event):
        raise PermissionDenied
    return event


def find_report_deal(user, event):
    """活動に入れる案件と、入れないときの理由。

    活動の登録画面は、編集できない案件・アーカイブ済みの案件を受け付けないので、その場合は空にする。

    [性質] 準関数（DB読み取り）
    [出力] (Deal | None, 理由の文。理由がなければ空)
    """
    deal = event.deal
    if deal is None:
        return None, ""
    if not can_edit_deal(user, deal):
        return None, "予定の案件は編集できないため、案件は入れていません。"
    if deal.is_archived:
        return None, "予定の案件はアーカイブ済みのため、案件は入れていません。"
    return deal, ""


def get_report_initial(user, event) -> dict:
    """活動の登録画面の初期値（実施日時＝予定の開始、場所、件名、メモ、入れられる案件）。

    [性質] 準関数（DB読み取り）
    """
    initial = {
        "title": event.title,
        "place": event.place,
        "memo": event.memo,
        "occurred_at": timezone.localtime(event.start_at).strftime("%Y-%m-%dT%H:%M"),
    }
    deal, _reason = find_report_deal(user, event)
    if deal is not None:
        initial["deal"] = deal.pk
    return initial


def get_report_notes(user, event) -> list:
    """活動の登録画面に出す注意書き（案件を入れない理由、開始が未来の予定）。

    [性質] 準関数（DB読み取り）
    """
    notes = []
    _deal, reason = find_report_deal(user, event)
    if reason:
        notes.append(reason)
    if event.start_at > timezone.now():
        notes.append(
            "予定の開始がまだ先です。活動日時に未来は入れられないので、直してから進んでください。"
        )
    return notes


def create_activity_members_from_event(activity, event, operator) -> list:
    """予定の社外の相手を活動の相手に、社内の参加者を同席者に登録する。

    案件からの自動引き継ぎのあとで呼ぶ。すでに入っている人は、そのままにする（役割を残す）。
    実施者本人は、同席者にしない。transaction の中で呼ぶ。

    [性質] 副作用あり（DB書き込み）
    [入力] activity: 保存した Activity, event: 閲覧を確かめた Event, operator: User
    [出力] list[str]（入れなかった人と、その理由）
    """
    warnings = []

    persons = get_visible_event_persons(operator, event)
    hidden_count = len(set(event.event_persons.values_list("person_id", flat=True))) - len(persons)
    if hidden_count:
        warnings.append(
            f"予定の関係者のうち{hidden_count}名は、あなたが見られないパーソンのため入れていません。"
        )
    inactive_names = []
    for person in persons:
        if activity.activity_persons.filter(person=person).exists():
            continue
        if person.status != Person.Status.ACTIVE:
            inactive_names.append(str(person))
            continue
        add_activity_person(activity, person, role=PersonRole.ATTENDEE)
    if inactive_names:
        warnings.append(
            f"{'、'.join(inactive_names)}は、有効なパーソンではないため関係者に入れていません。"
        )

    refused_names = []
    for row in event.event_users.select_related("user"):
        user = row.user
        if user.pk == activity.user_id or activity.activity_users.filter(user=user).exists():
            continue
        if not user.is_active or not can_add_activity_participant(activity, user):
            refused_names.append(user.display_name or user.username)
            continue
        add_activity_user(activity, user, role=UserRole.SUPPORT)
    if refused_names:
        warnings.append(
            f"{'、'.join(refused_names)}さんは、この活動の閲覧権限がないか無効なユーザーのため、"
            "社内関係者に入れていません。"
        )
    return warnings
