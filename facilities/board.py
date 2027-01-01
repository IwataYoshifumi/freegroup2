"""予約表（月・週・日）に出す内容の組み立て。帯の段の割り当ては schedules.board を使う。"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from types import SimpleNamespace

from django.utils import timezone

from common.list_colors import FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR
from facilities.permissions import visible_facilities_for, visible_reservations_for
from permissions.list_pref_services import get_list_pref_map
from schedules.board import BoardItem, calc_day_span
from schedules.permissions import visible_events_for

HIDDEN_TITLE = "予約済み"


@dataclass
class ReservationItem(BoardItem):
    """予約表の帯 1 本。event の欄には、帯の表示に使う値（件名を伏せた後のもの）を入れる。"""

    reservation: object = None
    facility_id: object = None


def calc_owner_name(user) -> str:
    """[性質] 純関数（DB操作なし・副作用なし）"""
    return user.display_name or user.username


def find_visible_event_ids(user, reservations) -> set:
    """件名を出してよい予定の ID（§5.3）。

    [性質] 準関数（DB読み取り）
    """
    ids = [r.event_id for r in reservations if r.event_id]
    if not ids:
        return set()
    return set(visible_events_for(user).filter(pk__in=ids).values_list("pk", flat=True))


def calc_reservation_title(reservation, visible_event_ids) -> str:
    """帯と一覧に出す件名。予定を見られない人には「予約済み（予約者名）」だけ（§5.3）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    owner = calc_owner_name(reservation.owner)
    if reservation.event_id and reservation.event_id not in visible_event_ids:
        return f"{HIDDEN_TITLE}（{owner}）"
    return f"{reservation.title}（{owner}）"


def calc_range_parts(item, starts_here) -> list:
    """週の帯に出す時刻。開始と終了で分けて返す（狭い列では、その間で折り返す）。

    日をまたぐ予約の終了には日付を付ける。前の週から続く帯には、終了だけを出す。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    if item.event.is_all_day:
        return ["終日"]
    end = timezone.localtime(item.event.end_at)
    # 0 時ちょうどの終了は、前の日の 24:00 と書く
    at_midnight = end.time() == datetime.time(0, 0)
    end_text = "24:00" if at_midnight else f"{end.hour}:{end.minute:02d}"
    if item.is_multi_day:
        end_text = f"{item.last_day.month}/{item.last_day.day} {end_text}"
    if not starts_here:
        return [f"〜{end_text}"]
    return [f"{item.start_text}〜", end_text]


def calc_is_all_day(start_at, end_at) -> bool:
    """0 時から 0 時までの予約は、終日として出す。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    midnight = datetime.time(0, 0)
    return (
        timezone.localtime(start_at).time() == midnight
        and timezone.localtime(end_at).time() == midnight
    )


def find_board_facilities(user, pref_map) -> list:
    """予約表に並べる施設（見られるもののうち、非表示にしていない施設リストの分）。

    [性質] 準関数（DB読み取り）
    """
    hidden = [pk for pk, pref in pref_map.items() if pref["is_hidden"]]
    return list(
        visible_facilities_for(user)
        .exclude(facility_list_id__in=hidden)
        .select_related("facility_list")
        .order_by("facility_list__name", "name", "id")
    )


def get_facility_list_pref_map(user) -> dict:
    """利用者の施設リストの表示設定（色・非表示。リストに既定の色はない）。

    [性質] 準関数（DB読み取り）
    """
    return get_list_pref_map(user, "facility_list")


def find_reservation_items(user, facilities, pref_map, *, first_day, last_day) -> list:
    """期間にかかる予約を、帯の形にして返す。

    [性質] 準関数（DB読み取り）
    """
    start = timezone.make_aware(datetime.datetime.combine(first_day, datetime.time(0, 0)))
    end = timezone.make_aware(
        datetime.datetime.combine(last_day + datetime.timedelta(days=1), datetime.time(0, 0))
    )
    reservations = list(
        visible_reservations_for(user)
        .filter(facility__in=facilities, start_at__lt=end, end_at__gt=start)
        .select_related("facility", "owner")
    )
    visible_event_ids = find_visible_event_ids(user, reservations)
    ranks = {facility.pk: rank for rank, facility in enumerate(facilities)}
    items = []
    for reservation in reservations:
        facility = reservation.facility
        first, last = calc_day_span(reservation.start_at, reservation.end_at)
        pref = pref_map.get(facility.facility_list_id) or {}
        items.append(
            ReservationItem(
                event=SimpleNamespace(
                    pk=reservation.pk,
                    start_at=reservation.start_at,
                    end_at=reservation.end_at,
                    is_all_day=calc_is_all_day(reservation.start_at, reservation.end_at),
                    title=calc_reservation_title(reservation, visible_event_ids),
                    calendar_id=facility.facility_list_id,
                ),
                first_day=first,
                last_day=last,
                participant_ids=frozenset(),
                calendar_rank=ranks.get(facility.pk, len(ranks)),
                background_color=pref.get("background_color") or FALLBACK_BACKGROUND_COLOR,
                text_color=pref.get("text_color") or FALLBACK_TEXT_COLOR,
                reservation=reservation,
                facility_id=facility.pk,
            )
        )
    return items
