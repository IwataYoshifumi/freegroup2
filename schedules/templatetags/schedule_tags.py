"""他のアプリの画面に、予定を出すためのテンプレートタグ（§3.1・§12.1）。"""

from django.template import Library
from django.urls import reverse
from django.utils import timezone

from back_navigator.back_navigator import BackNavigator
from permissions.services import AccessListService
from schedules.permissions import can_create_event, visible_events_for

register = Library()

DEAL_EVENTS_LIMIT = 10


@register.inclusion_tag("schedules/_deal_events_card.html", takes_context=True)
def deal_events_card(context, deal):
    """案件の詳細に出す「予定・タスク」の欄。その案件の、これからの予定のうち、見られるものだけ。

    案件を見られることは、呼ぶ画面の側で確かめていること。
    """
    user = context["request"].user
    if not user.has_perm("schedules.view_event"):
        return {"show": False}
    upcoming = (
        visible_events_for(user)
        .filter(deal=deal, end_at__gt=timezone.now())
        .select_related("calendar")
        .order_by("start_at", "end_at", "id")
    )
    events = list(upcoming[: DEAL_EVENTS_LIMIT + 1])
    return {
        "show": True,
        "deal": deal,
        "back": context.get("back") or BackNavigator(context["request"]),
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
