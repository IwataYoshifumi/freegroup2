"""予定の画面で使う並び順（スケジュール・タスク仕様書 §4.8・§13.1）。

部署・社員・カレンダーの並びは、ここだけで決める。利用者ごとの順番と非表示（段階2d）は、
このファイルの関数に足す。
"""

from __future__ import annotations


def calc_user_sort_key(user) -> tuple:
    """社員の並びのキー。氏名の読みの順（読みがなければ表示名、同じなら ID）。

    [性質] 純関数（DB操作なし・副作用なし）。user.person.primary_contact は読み込み済みにする。
    """
    person = getattr(user, "person", None) if user.person_id else None
    contact = getattr(person, "primary_contact", None) if person is not None else None
    reading = (getattr(contact, "phonetic_name", "") or "").strip()
    return (reading or user.display_name or user.username, user.pk)


def calc_department_sort_key(department) -> tuple:
    """部署の並びのキー。管理者が決めた順、同じなら名前。「所属なし」は最後。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    if department is None:
        return (1, 0, "", 0)
    return (0, department.sort_order, department.name, department.pk)


def calc_grouped_users(users) -> list:
    """社員を部署ごとにまとめ、部署の順・部署の中の社員の順に並べる。

    [性質] 純関数（DB操作なし・副作用なし）。department と person は読み込み済みにする。
    [入力] users: User の並び
    [出力] [(Department | None, [User, ...]), ...]
    """
    groups: dict = {}
    for user in users:
        department = user.department if user.department_id else None
        groups.setdefault(department, []).append(user)
    return [
        (department, sorted(members, key=calc_user_sort_key))
        for department, members in sorted(
            groups.items(), key=lambda item: calc_department_sort_key(item[0])
        )
    ]


def calc_calendar_sort_key(calendar_id, pref_map: dict, label: str) -> tuple:
    """カレンダーの並びのキー。利用者の順番があるものが前、ないものは名前順。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    sort_order = pref_map.get(calendar_id, {}).get("sort_order")
    return (sort_order is None, sort_order or 0, label, str(calendar_id))
