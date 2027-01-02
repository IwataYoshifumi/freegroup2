"""活動報告詳細の関係者の部分（社外・社内の開閉）に必要な値。

活動報告詳細の表示と、小窓で保存したあとの書き換えで同じものを使う。
"""

from activities.models import Activity
from deals.services import group_persons_for_display
from persons.models import Person


def get_member_section_context(user, activity: Activity) -> dict:
    """
    [性質] 準関数（DB読み取り）
    [出力] activity_persons（1 人にまとめた行。can_view_person 付き）・activity_users
    """
    rows = list(
        activity.activity_persons.filter(person__status=Person.Status.ACTIVE)
        .select_related("person__primary_contact__company")
        .all()
    )
    grouped = group_persons_for_display(rows)
    effective_person_ids = [row.person.effective_person.id for row in grouped]
    visible_person_ids = (
        set(
            Person.objects.visible_for(user)
            .filter(pk__in=effective_person_ids)
            .values_list("pk", flat=True)
        )
        if effective_person_ids
        else set()
    )
    for row in grouped:
        row.can_view_person = row.person.effective_person.id in visible_person_ids
    return {
        "activity_persons": grouped,
        "activity_users": activity.activity_users.select_related("user", "user__department").all(),
    }
