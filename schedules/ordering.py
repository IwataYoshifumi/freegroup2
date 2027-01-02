"""予定の画面で使う並び順と非表示（スケジュール・タスク仕様書 §4.8・§13.1）。

部署・社員・カレンダーの並びは、ここだけで決める。利用者ごとの順番と非表示は、
DisplayPreferences にまとめて渡す（読み書きは display_services）。
"""

from __future__ import annotations

from typing import NamedTuple


class DisplayPreferences(NamedTuple):
    """利用者の部署・社員の表示設定。

    departments: {部署ID: (順番, 非表示)}、users: {ユーザーID: (順番, 非表示)}。行のないものは入れない。
    """

    departments: dict
    users: dict


NO_PREFERENCES = DisplayPreferences({}, {})


def calc_user_name_key(user) -> str:
    """社員の名前の並び順に使う文字。氏名の読み（なければ表示名）。

    [性質] 純関数（DB操作なし・副作用なし）。user.person.primary_contact は読み込み済みにする。
    """
    person = getattr(user, "person", None) if user.person_id else None
    contact = getattr(person, "primary_contact", None) if person is not None else None
    reading = (getattr(contact, "phonetic_name", "") or "").strip()
    return reading or user.display_name or user.username


def calc_user_sort_key(user, prefs: DisplayPreferences = NO_PREFERENCES) -> tuple:
    """社員の並びのキー。順番を決めた人が前、ほかは名前の順（同じなら ID）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    pref = prefs.users.get(user.pk)
    name = calc_user_name_key(user)
    if pref is None:
        return (1, 0, name, user.pk)
    return (0, pref[0], name, user.pk)


def calc_department_sort_key(department, prefs: DisplayPreferences = NO_PREFERENCES) -> tuple:
    """部署の並びのキー。順番を決めた部署が前、ほかは管理者が決めた順。「所属なし」は最後。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    if department is None:
        return (2, 0, "", 0)
    pref = prefs.departments.get(department.pk)
    if pref is None:
        return (1, department.sort_order, department.name, department.pk)
    return (0, pref[0], department.name, department.pk)


def is_own_department(department_id, me) -> bool:
    """自分が今所属している部署か（隠せない部署）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    return department_id is not None and department_id == me.department_id


def calc_visible_users(users, me, prefs: DisplayPreferences) -> list:
    """非表示の社員と、非表示の部署の社員を除く。

    自分は常に残す。自分の今の所属部署は、非表示の設定があっても無視する（§4.8）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    visible = []
    for user in users:
        if user.pk != me.pk:
            pref = prefs.users.get(user.pk)
            if pref is not None and pref[1]:
                continue
            department_pref = prefs.departments.get(user.department_id)
            if (
                department_pref is not None
                and department_pref[1]
                and not is_own_department(user.department_id, me)
            ):
                continue
        visible.append(user)
    return visible


def calc_grouped_users(users, prefs: DisplayPreferences = NO_PREFERENCES) -> list:
    """社員を部署ごとにまとめ、部署の順・部署の中の社員の順に並べる。

    [性質] 純関数（DB操作なし・副作用なし）。department と person は読み込み済みにする。
    [入力] users: User の並び / prefs: 利用者の表示設定
    [出力] [(Department | None, [User, ...]), ...]
    """
    groups: dict = {}
    for user in users:
        department = user.department if user.department_id else None
        groups.setdefault(department, []).append(user)
    return [
        (department, sorted(members, key=lambda u: calc_user_sort_key(u, prefs)))
        for department, members in sorted(
            groups.items(), key=lambda item: calc_department_sort_key(item[0], prefs)
        )
    ]


def calc_calendar_sort_key(calendar_id, pref_map: dict, label: str) -> tuple:
    """カレンダーの並びのキー。利用者の順番があるものが前、ないものは名前順。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    sort_order = pref_map.get(calendar_id, {}).get("sort_order")
    return (sort_order is None, sort_order or 0, label, str(calendar_id))
