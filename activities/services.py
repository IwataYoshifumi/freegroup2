from django.core.exceptions import ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
from activities.models import Activity, ActivityPerson, ActivityUser
from activities.permissions import (
    can_add_activity_participant,
    can_archive_activity,
    can_edit_activity,
    can_view_activity,
    visible_activities_for,
)
from common.archive import ARCHIVED_OPERATION_ERROR, ensure_not_archived
from deals.models import PersonRole, UserRole
from deals.services import GroupedPersonDisplay, group_persons_for_display
from persons.models import Person

ensure_activity_not_archived = ensure_not_archived


def get_unfollowed_campaign_persons(campaign, *, user=None):
    """クリックしたが、まだこのキャンペーンに紐づく有効なActivityがない Person 一覧を返す（仕様書 §3.5.2）。"""
    clicked_persons = Person.objects.filter(
        tracking_links__campaign=campaign,
        tracking_links__click_logs__is_valid_click=True,
    ).select_related("merged_into").distinct()

    followed_persons = Person.objects.filter(
        activity_persons__activity__campaign=campaign,
        activity_persons__activity__is_archived=False,
    ).select_related("merged_into").distinct()

    followed_surviving_ids = {p.get_surviving_person().id for p in followed_persons}

    surviving_clicker_ids = {
        p.get_surviving_person().id for p in clicked_persons
    } - followed_surviving_ids

    base_qs = (
        Person.objects.visible_for(user)
        if user is not None
        else Person.objects.all()
    )
    return base_qs.filter(id__in=surviving_clicker_ids).select_related(
        "primary_contact"
    )


get_unfollowed_clickers = get_unfollowed_campaign_persons


def get_activity_person_row(activity: Activity, person: Person) -> ActivityPerson | None:
    """(activity, person) に一致する ActivityPerson 行を 1 件返す（仕様書 v1.16 §2.6.1）。

    Person マージで同じ人が 2 件並んでいる場合でも MultipleObjectsReturned を起こさず、
    previous_person が空の行を優先し、なければ created_at 順の先頭行を返す。
    """
    rows = activity.activity_persons.filter(person=person)
    return (
        rows.filter(previous_person__isnull=True).first()
        or rows.order_by("created_at").first()
    )


def add_activity_person(
    activity: Activity,
    person: Person,
    role: str = PersonRole.ATTENDEE,
    memo: str = "",
) -> ActivityPerson:
    """活動関係者を手動追加する（previous_person の有無を問わず全行で重複チェック、active のみ許可）。"""
    if person is None or person.status != Person.Status.ACTIVE:
        raise ValidationError("有効（通常）状態のパーソン以外は追加できません。")

    with transaction.atomic():
        locked_activity = Activity.objects.select_for_update(of=("self",)).get(pk=activity.pk)
        ensure_not_archived(locked_activity)
        if locked_activity.activity_persons.filter(person=person).exists():
            raise ValidationError("この相手方はすでに登録されています。")

        activity_person = ActivityPerson(
            activity=locked_activity,
            person=person,
            role=role,
            memo=memo,
        )
        activity_person.full_clean()
        activity_person.save()
        return activity_person


def delete_activity_person(activity_or_row, person_or_user=None, user=None) -> int:
    """活動から指定した人の ActivityPerson 行をすべて削除する（仕様書 v1.16 §8.2 / §9.2）。

    同じ人の行が複数ある場合は全行を削除する。主担当ガード・操作ログはなし。
    """
    if isinstance(activity_or_row, ActivityPerson):
        activity = activity_or_row.activity
        person_id = activity_or_row.person_id
    else:
        activity = activity_or_row
        person_id = person_or_user.id if isinstance(person_or_user, Person) else person_or_user

    with transaction.atomic():
        locked_activity = Activity.objects.select_for_update(of=("self",)).get(pk=activity.pk)
        ensure_not_archived(locked_activity)
        rows = list(locked_activity.activity_persons.filter(person_id=person_id))
        for row in rows:
            row.delete()
        return len(rows)


def add_activity_user(
    activity: Activity,
    user_obj,
    role: str = UserRole.SUPPORT,
    memo: str = "",
) -> ActivityUser:
    """活動の社内同席者を追加する（§4.16 閲覧者以上チェック・ロック後にアーカイブ状態再確認）。"""
    with transaction.atomic():
        locked_activity = Activity.objects.select_for_update(of=("self",)).get(pk=activity.pk)
        ensure_not_archived(locked_activity)
        if not can_add_activity_participant(locked_activity, user_obj):
            raise ValidationError(
                "この活動の実効リストの閲覧権限がないため追加できません。リストの管理者にACLへの追加を依頼してください。"
            )
        activity_user = ActivityUser(
            activity=locked_activity,
            user=user_obj,
            role=role,
            memo=memo,
        )
        activity_user.full_clean()
        activity_user.save()
        return activity_user


def delete_activity_user(activity: Activity, user_rel_id) -> int:
    """活動の社内同席者を削除する（ロック後にアーカイブ状態を再確認）。"""
    with transaction.atomic():
        locked_activity = Activity.objects.select_for_update(of=("self",)).get(pk=activity.pk)
        ensure_not_archived(locked_activity)
        deleted_count, _ = locked_activity.activity_users.filter(pk=user_rel_id).delete()
        return deleted_count


def archive_activity(activity: Activity, user) -> Activity:
    """活動記録をアーカイブする（仕様書 §7.3）。"""
    with transaction.atomic():
        activity.is_archived = True
        activity.save(update_fields=["is_archived", "updated_at"])

        ActionLog.record(
            user=user,
            action="activity_archived",
            content_object=activity,
            object_repr=str(activity),
            data={"activity_id": str(activity.id)},
        )
        return activity


def unarchive_activity(activity: Activity, user) -> Activity:
    """活動記録のアーカイブを解除する（archive_activity と対）。"""
    with transaction.atomic():
        activity.is_archived = False
        activity.save(update_fields=["is_archived", "updated_at"])

        ActionLog.record(
            user=user,
            action="activity_unarchived",
            content_object=activity,
            object_repr=str(activity),
            data={"activity_id": str(activity.id)},
        )
        return activity
