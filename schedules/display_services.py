"""表示の順番と非表示の読み書き（スケジュール・タスク仕様書 §4.8・§13.6）。

どれも、指定した利用者の自分の設定だけを読み書きする。権限（何が見えるか）は変えない。
見た目の設定なので、操作ログは残さない。
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction

from accounts.models import Department
from permissions.services import AccessListService
from schedules import board, ordering
from schedules.models import CalendarPreference, DepartmentPreference, UserDisplayPreference
from tasks.models import TaskListPreference

OWN_HIDDEN_MESSAGE = "自分の行と、自分の所属部署は、非表示にできません。"


def _lock_user(user) -> None:
    """同じ利用者の保存が重ならないように、利用者の行を押さえる。

    [性質] 副作用あり（行ロック）。transaction の中で呼ぶ。
    """
    get_user_model().objects.select_for_update().filter(pk=user.pk).values_list("pk").first()


def _calc_new_order(posted_ids, current_ids) -> list:
    """保存する全体の並び。送られた順のあとに、送られなかったものを今の順で続ける。

    知らない ID と、2 回目以降の ID は捨てる。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    known = {str(pk): pk for pk in current_ids}
    ordered = []
    seen = set()
    for value in posted_ids:
        pk = known.get(str(value))
        if pk is not None and pk not in seen:
            seen.add(pk)
            ordered.append(pk)
    return ordered + [pk for pk in current_ids if pk not in seen]


def get_display_preferences(user) -> ordering.DisplayPreferences:
    """利用者の部署・社員の表示設定を返す。

    [性質] 準関数（DB読み取り）
    """
    departments = {
        department_id: (sort_order, is_hidden)
        for department_id, sort_order, is_hidden in DepartmentPreference.objects.filter(
            user=user
        ).values_list("department_id", "sort_order", "is_hidden")
    }
    users = {
        target_id: (sort_order, is_hidden)
        for target_id, sort_order, is_hidden in UserDisplayPreference.objects.filter(
            user=user
        ).values_list("target_user_id", "sort_order", "is_hidden")
    }
    return ordering.DisplayPreferences(departments, users)


def find_setting_departments(prefs: ordering.DisplayPreferences) -> list:
    """順番と非表示を決められる部署（有効なもの）を、今の順で返す。

    [性質] 準関数（DB読み取り）
    """
    return sorted(
        Department.objects.filter(is_active=True),
        key=lambda d: ordering.calc_department_sort_key(d, prefs),
    )


def find_ordered_calendar_ids(pref_map: dict) -> list:
    """閲覧できるカレンダー（タスクリスト）の ID を、今の順で返す。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return sorted(
        pref_map,
        key=lambda pk: ordering.calc_calendar_sort_key(pk, pref_map, pref_map[pk]["label"]),
    )


def update_calendar_order(user, posted_ids) -> None:
    """カレンダーの順番を保存する。色・表示名・非表示は変えない。

    閲覧できる全部に 1 から番号を振り直す。画面から送られなかったものは、後ろに続ける。

    [性質] 副作用あり（DB書き込み）
    [入力] user / posted_ids: 画面の並びの ID
    """
    pref_map = AccessListService.get_calendar_list_pref_map(user)
    _update_list_order(user, posted_ids, pref_map, CalendarPreference, "calendar_id")


def update_task_list_order(user, posted_ids) -> None:
    """タスクリストの順番を保存する。色・表示名・非表示は変えない。

    閲覧できる全部に 1 から番号を振り直す。画面から送られなかったものは、後ろに続ける。

    [性質] 副作用あり（DB書き込み）
    [入力] user / posted_ids: 画面の並びの ID
    """
    pref_map = AccessListService.get_task_list_pref_map(user)
    _update_list_order(user, posted_ids, pref_map, TaskListPreference, "task_list_id")


def _update_list_order(user, posted_ids, pref_map, model, field) -> None:
    """[性質] 副作用あり（DB書き込み）"""
    current = find_ordered_calendar_ids(pref_map)
    with transaction.atomic():
        _lock_user(user)
        existing = {getattr(p, field): p for p in model.objects.filter(user=user)}
        for number, pk in enumerate(_calc_new_order(posted_ids, current), 1):
            pref = existing.get(pk) or model(user=user, **{field: pk})
            pref.sort_order = number
            pref.save()


def update_calendar_visibility(user, calendar_id, *, is_hidden: bool) -> bool:
    """カレンダー 1 つの表示・非表示を保存する。閲覧できないカレンダーは False。

    [性質] 副作用あり（DB書き込み）
    [入力] user / calendar_id: ID の文字列 / is_hidden
    [出力] bool（保存したか）
    """
    pref_map = AccessListService.get_calendar_list_pref_map(user)
    pk = next((pk for pk in pref_map if str(pk) == str(calendar_id)), None)
    if pk is None:
        return False
    with transaction.atomic():
        _lock_user(user)
        CalendarPreference.objects.update_or_create(
            user=user, calendar_id=pk, defaults={"is_hidden": is_hidden}
        )
    return True


def update_display_settings(
    user, department_ids, hidden_department_ids, user_ids, hidden_user_ids
) -> None:
    """部署・社員の順番と非表示をまとめて保存する。画面に並ぶ全体に 1 から番号を振る。

    自分の行と自分の所属部署は、非表示にできない（ValidationError）。自分の所属部署に
    前から残っている非表示の設定は、消さずに残す（別の部署へ移れば、また効く）。
    退職者・無効の部署の行は、触らない。

    [性質] 副作用あり（DB書き込み・ValidationError を raise）
    """
    hidden_departments = {str(value) for value in hidden_department_ids}
    hidden_users = {str(value) for value in hidden_user_ids}
    if str(user.pk) in hidden_users or str(user.department_id) in hidden_departments:
        raise ValidationError(OWN_HIDDEN_MESSAGE)

    with transaction.atomic():
        _lock_user(user)
        prefs = get_display_preferences(user)
        departments = [d.pk for d in find_setting_departments(prefs)]
        users = [
            member.pk
            for _department, members in ordering.calc_grouped_users(board.find_staff_users(), prefs)
            for member in members
        ]
        for number, pk in enumerate(_calc_new_order(department_ids, departments), 1):
            if ordering.is_own_department(pk, user):
                is_hidden = prefs.departments.get(pk, (0, False))[1]
            else:
                is_hidden = str(pk) in hidden_departments
            DepartmentPreference.objects.update_or_create(
                user=user,
                department_id=pk,
                defaults={"sort_order": number, "is_hidden": is_hidden},
            )
        for number, pk in enumerate(_calc_new_order(user_ids, users), 1):
            UserDisplayPreference.objects.update_or_create(
                user=user,
                target_user_id=pk,
                defaults={"sort_order": number, "is_hidden": str(pk) in hidden_users},
            )


def delete_display_settings(user) -> None:
    """部署・社員の表示設定をすべて消す（設定なしに戻す）。

    [性質] 副作用あり（DB書き込み）
    """
    with transaction.atomic():
        _lock_user(user)
        DepartmentPreference.objects.filter(user=user).delete()
        UserDisplayPreference.objects.filter(user=user).delete()
