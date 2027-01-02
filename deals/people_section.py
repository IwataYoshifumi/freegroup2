"""案件詳細の関係者の部分（相手方主担当と、社外・社内の開閉）に必要な値。

案件詳細の表示と、小窓で保存したあとの書き換えで同じものを使う。
"""

from deals.models import Deal
from deals.services import group_persons_for_display
from persons.models import Person


def get_people_section_context(user, deal: Deal) -> dict:
    """
    [性質] 準関数（DB読み取り）
    [出力] deal_persons・can_view_primary_partner・deal_users
    """
    raw_deal_persons = list(
        deal.deal_persons.filter(person__status=Person.Status.ACTIVE)
        .select_related("person__primary_contact__company")
        .all()
    )
    grouped_deal_persons = group_persons_for_display(raw_deal_persons)
    person_ids_to_check = {dp.person.effective_person.id for dp in grouped_deal_persons}
    primary_partner = deal.primary_partner
    if primary_partner is not None:
        person_ids_to_check.add(primary_partner.effective_person.id)
    visible_person_ids = (
        set(
            Person.objects.visible_for(user)
            .filter(pk__in=person_ids_to_check)
            .values_list("pk", flat=True)
        )
        if person_ids_to_check
        else set()
    )
    for dp in grouped_deal_persons:
        dp.can_view_person = dp.person.effective_person.id in visible_person_ids
    return {
        "deal_persons": grouped_deal_persons,
        "can_view_primary_partner": bool(
            primary_partner is not None
            and primary_partner.effective_person.id in visible_person_ids
        ),
        "deal_users": deal.deal_users.select_related("user", "user__department").all(),
    }
