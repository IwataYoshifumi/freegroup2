"""他のアプリの画面に、予定とタスクを出すためのテンプレートタグ（§3.1・§12.1）。"""

from django.db.models import F
from django.template import Library
from django.urls import reverse
from django.utils import timezone

from back_navigator.back_navigator import BackNavigator
from permissions.services import AccessListService
from schedules.permissions import can_create_event, visible_events_for
from tasks.permissions import can_create_task, visible_tasks_for

register = Library()

DEAL_EVENTS_LIMIT = 10
DEAL_TASKS_LIMIT = 10


def _deal_events(user, deal) -> dict:
    """欄の「予定」の内容。

    [性質] 準関数（DB読み取り）
    """
    if not user.has_perm("schedules.view_event"):
        return {"show_events": False}
    upcoming = (
        visible_events_for(user)
        .filter(deal=deal, end_at__gt=timezone.now())
        .select_related("calendar")
        .order_by("start_at", "end_at", "id")
    )
    events = list(upcoming[: DEAL_EVENTS_LIMIT + 1])
    return {
        "show_events": True,
        "events": events[:DEAL_EVENTS_LIMIT],
        "has_more": len(events) > DEAL_EVENTS_LIMIT,
        "list_url": f"{reverse('schedules:event_list')}?deal={deal.pk}"
        f"&date_from={timezone.localdate().isoformat()}",
        "calendar_pref_map": AccessListService.get_calendar_list_pref_map(user),
        "create_url": (
            f"{reverse('schedules:event_create')}?deal={deal.pk}"
            if not deal.is_archived and can_create_event(user)
            else ""
        ),
    }


def _deal_tasks(user, deal) -> dict:
    """欄の「タスク」の内容（未完だけ。期限の早い順、期限のないものは後ろ）。

    [性質] 準関数（DB読み取り）
    """
    if not user.has_perm("tasks.view_task"):
        return {"show_tasks": False}
    unfinished = (
        visible_tasks_for(user)
        .filter(deal=deal, completed_at__isnull=True)
        .select_related("root__task_list")
        .order_by(F("due_date").asc(nulls_last=True), "created_at", "id")
    )
    tasks = list(unfinished[: DEAL_TASKS_LIMIT + 1])
    today = timezone.localdate()
    pref_map = AccessListService.get_task_list_pref_map(user)
    rows = []
    for task in tasks[:DEAL_TASKS_LIMIT]:
        task_list = task.root.task_list
        rows.append(
            {
                "task": task,
                "overdue": task.due_date is not None and task.due_date < today,
                "task_list": task_list,
                "list_label": pref_map.get(task_list.pk, {}).get("label") or task_list.name,
            }
        )
    return {
        "show_tasks": True,
        "task_rows": rows,
        "has_more_tasks": len(tasks) > DEAL_TASKS_LIMIT,
        "task_list_url": f"{reverse('tasks:task_list')}?deal={deal.pk}",
        "task_pref_map": pref_map,
        "task_create_url": (
            f"{reverse('tasks:task_create')}?deal={deal.pk}"
            if not deal.is_archived and can_create_task(user)
            else ""
        ),
    }


@register.inclusion_tag("schedules/_deal_events_card.html", takes_context=True)
def deal_events_card(context, deal):
    """案件の詳細に出す「予定・タスク」の欄。

    その案件の、これからの予定と未完のタスクのうち、見られるものだけ。
    案件を見られることは、呼ぶ画面の側で確かめていること。
    """
    user = context["request"].user
    events = _deal_events(user, deal)
    tasks = _deal_tasks(user, deal)
    if not (events["show_events"] or tasks["show_tasks"]):
        return {"show": False}
    return {
        "show": True,
        "deal": deal,
        "back": context.get("back") or BackNavigator(context["request"]),
        **events,
        **tasks,
    }
