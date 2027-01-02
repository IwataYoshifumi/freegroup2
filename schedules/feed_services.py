"""スマホのカレンダー用の購読URL（仕様書 §4.4・§9）。

URL を知っている人なら誰でも読めるので、トークンはハッシュだけを保存し、
ログ・操作ログ・管理画面・例外の文に出さない。
"""

import datetime
import hashlib
import secrets
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from actionlogs.models import ActionLog
from permissions.services import AccessListService
from schedules import ics
from schedules.models import CalendarFeedToken
from schedules.permissions import visible_events_for
from tasks.permissions import visible_tasks_for

PAST_DAYS = 30
FUTURE_DAYS = 365
CALENDAR_NAME = "FreeGroup2"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_feed_token(user):
    """利用者の購読URLの記録（未発行なら None）。

    [性質] 準関数（DB読み取り）
    """
    return CalendarFeedToken.objects.filter(user=user).first()


def calc_token_version(record) -> str:
    """画面を出したときの発行の状態。二重の送信で URL が作り直されないように、フォームに持たせる。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return record.issued_at.isoformat() if record is not None else ""


@sensitive_variables("token")
def create_feed_token(user, *, expected_version: str):
    """購読URLのトークンを発行する（発行済みなら作り直し、古いトークンは使えなくなる）。

    [性質] 副作用あり（DB書込：CalendarFeedToken、ActionLog）
    [入力] user, expected_version: 画面を出したときの calc_token_version の値
    [出力] str（トークン。保存しないので、ここでしか分からない）。
           画面を出したあとに発行されていたら、何もせず None
    """
    with transaction.atomic():
        # 同じ人の発行が重ならないように、利用者の行を先にロックする
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        record = get_feed_token(user)
        if calc_token_version(record) != expected_version:
            return None
        token = secrets.token_urlsafe(32)
        action = "feed_token_reissued" if record else "feed_token_issued"
        record, _created = CalendarFeedToken.objects.update_or_create(
            user=user, defaults={"token_hash": _hash(token), "issued_at": timezone.now()}
        )
        ActionLog.record(user, action, content_object=record, object_repr="購読URL")
    return token


@sensitive_variables("token")
def find_feed_owner(token: str):
    """トークンの持ち主。違う・無効（退職）・承認待ち（ロールなし）は、どれも None。

    [性質] 準関数（DB読み取り）
    """
    record = (
        CalendarFeedToken.objects.select_related("user").filter(token_hash=_hash(token)).first()
    )
    if record is None:
        return None
    user = record.user
    if not user.is_active or not (user.is_superuser or user.role_id):
        return None
    return user


def calc_feed_window(now: datetime.datetime):
    """購読URLに載せる期間（今日の30日前の0時から、1年先の日の終わりまで。日本時間）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    today = timezone.localtime(now).date()
    midnight = datetime.time(0, 0)
    start = datetime.datetime.combine(today - datetime.timedelta(days=PAST_DAYS), midnight)
    end = datetime.datetime.combine(today + datetime.timedelta(days=FUTURE_DAYS + 1), midnight)
    return timezone.make_aware(start), timezone.make_aware(end)


def get_feed_text(user, *, base_url: str, now: datetime.datetime | None = None) -> str:
    """購読URLの本文。持ち主が今見られる予定のうち、非表示にしていないカレンダーのものと、
    持ち主が参加者の未完のタスク（期限があり、非表示にしていないタスクリストのもの）。

    載せるのは、件名・日時・場所・カレンダー名・メモ・詳細画面へのリンクだけ。
    タスクは、件名（頭に「[タスク]」）・期限（終日）・メモ・リンクだけ。
    参加者・相手先・添付・案件は載せない。

    [性質] 準関数（DB読み取り）
    [入力] user: find_feed_owner の結果, base_url: 詳細画面のリンクと UID に使うサイトの URL
    [出力] str（iCalendar）
    """
    base = base_url.rstrip("/")
    domain = urlsplit(base).hostname or "freegroup2"
    pref_map = AccessListService.get_calendar_list_pref_map(user)
    hidden = [pk for pk, pref in pref_map.items() if pref["is_hidden"]]
    start, end = calc_feed_window(now or timezone.now())
    events = (
        visible_events_for(user)
        .filter(start_at__lt=end, end_at__gt=start)  # 期間に重なるもの
        .exclude(calendar_id__in=hidden)
        .select_related("calendar")
        .order_by("start_at", "id")
    )
    entries = []
    for event in events:
        pref = pref_map.get(event.calendar_id)
        calendar_name = pref["label"] if pref else event.calendar.name
        link = base + reverse("schedules:event_detail", kwargs={"pk": event.pk})
        description = [f"カレンダー：{calendar_name}"]
        if event.memo:
            description.append(event.memo)
        description.append(f"FG2：{link}")
        entries.append(
            {
                "uid": f"{event.pk}@{domain}",
                "updated_at": event.updated_at,
                "start_at": event.start_at,
                "end_at": event.end_at,
                "is_all_day": event.is_all_day,
                "summary": event.title,
                "location": event.place,
                "description": "\n".join(description),
            }
        )
    entries += _calc_task_entries(user, start=start, end=end, base=base, domain=domain)
    return ics.to_ics_calendar(entries, name=CALENDAR_NAME)


def _calc_task_entries(user, *, start, end, base: str, domain: str) -> list[dict]:
    """[性質] 準関数（DB読み取り）"""
    pref_map = AccessListService.get_task_list_pref_map(user)
    hidden = [pk for pk, pref in pref_map.items() if pref["is_hidden"]]
    tasks = (
        visible_tasks_for(user)
        .filter(
            task_users__user=user,
            completed_at__isnull=True,
            due_date__gte=timezone.localtime(start).date(),
            due_date__lt=timezone.localtime(end).date(),
        )
        .exclude(root__task_list_id__in=hidden)
        .order_by("due_date", "id")
    )
    entries = []
    for task in tasks:
        link = base + reverse("tasks:task_detail", kwargs={"pk": task.pk})
        due = timezone.make_aware(datetime.datetime.combine(task.due_date, datetime.time(0, 0)))
        entries.append(
            {
                "uid": f"task-{task.pk}@{domain}",
                "updated_at": task.updated_at,
                "start_at": due,
                "end_at": due + datetime.timedelta(days=1),
                "is_all_day": True,
                "summary": f"[タスク]{task.title}",
                "location": "",
                "description": "\n".join([part for part in (task.memo, f"FG2：{link}") if part]),
            }
        )
    return entries
