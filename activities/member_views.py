"""活動報告詳細の「相手方関係者（社外）」「社内関係者」の追加・編集の小窓の設定。

小窓の作りは共通の部品（common/picker_base.py・person_picker.py・user_picker.py）。
ここでは、活動報告の候補の条件・編集できる人・役割と、保存の呼び先を決める。
主担当と閲覧／編集可はない。
"""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.urls import reverse

from activities import member_services
from activities.member_section import get_member_section_context
from activities.models import Activity
from activities.permissions import can_edit_activity, can_view_activity
from back_navigator.back_navigator import BackNavigator
from common.person_picker import PersonPickerModalView, PersonPickerSearchView
from common.picker_base import redirect_response, reload_response, section_response
from common.user_picker import UserPickerModalView, UserPickerSearchView
from deals.models import PersonRole, UserRole
from permissions.services import AccessListService


def _activities():
    return Activity.objects.select_related(
        "user",
        "activity_list__access_list",
        "deal__deal_list__access_list",
        "campaign__campaign_list__access_list",
    )


class _ActivityPickerMixin:
    """活動報告を編集できる人だけが、開く・探す・保存する（アーカイブ中は不可）。"""

    def get_target(self, pk) -> Activity:
        activity = get_object_or_404(_activities(), pk=pk)
        if not can_edit_activity(self.request.user, activity) or activity.is_archived:
            raise PermissionDenied
        return activity


class _ActivityMemberSavedMixin(_ActivityPickerMixin):
    """保存のあと、活動報告詳細の関係者の部分を書き換える。"""

    def saved_response(self, activity: Activity):
        user = self.request.user
        activity = _activities().get(pk=activity.pk)
        if not can_view_activity(user, activity):
            # 自分を外して活動が見られなくなったときは、一覧へ移る
            messages.success(self.request, self.saved_message)
            return redirect_response(reverse("activities:activity_list"))
        if not can_edit_activity(user, activity):
            # 自分を外して編集できなくなったときは、鉛筆などを出し直すために読み直す
            return reload_response(self.request, self.saved_message)
        context = get_member_section_context(user, activity)
        context.update(
            activity=activity,
            back=BackNavigator(self.request),  # 詳細画面の履歴を、小窓のフォームが持ってくる
            can_edit=True,
        )
        return section_response(
            self.request,
            "activityMemberSection",
            "activities/_activity_member_section.html",
            context,
            self.saved_message,
        )


class ActivityPersonModalView(_ActivityMemberSavedMixin, PersonPickerModalView):
    title = "相手方関係者（社外）"
    saved_message = "相手方関係者（社外）を保存しました。"
    role_choices = PersonRole.choices
    default_role = PersonRole.ATTENDEE
    save_url_name = "activities:activity_persons_modal"
    search_url_name = "activities:activity_persons_modal_search"

    def get_rows(self, activity: Activity):
        return activity.activity_persons.select_related("person__primary_contact__company").all()

    def apply(self, activity: Activity, changes) -> None:
        member_services.apply_activity_person_changes(activity, self.request.user, changes)


class ActivityPersonModalSearchView(_ActivityPickerMixin, PersonPickerSearchView):
    pass


class ActivityUserModalView(_ActivityMemberSavedMixin, UserPickerModalView):
    title = "社内関係者"
    saved_message = "社内関係者を保存しました。"
    role_choices = UserRole.choices
    default_role = UserRole.SUPPORT
    save_url_name = "activities:activity_users_modal"
    search_url_name = "activities:activity_users_modal_search"

    def get_rows(self, activity: Activity):
        return activity.activity_users.select_related("user", "user__department").all()

    def owner_banner(self, activity: Activity) -> dict:
        return {"label": "実施者", "user": activity.user}

    def search_note(self, activity: Activity) -> dict:
        return {
            "list_label": member_services.get_effective_list_label(activity) or "この活動の実効リスト",
            "acl_admins": AccessListService.get_activity_effective_acl_admins(activity),
        }

    def apply(self, activity: Activity, changes) -> None:
        member_services.apply_activity_user_changes(activity, changes)


class ActivityUserModalSearchView(_ActivityPickerMixin, UserPickerSearchView):
    def candidate_ids(self, activity: Activity):
        return AccessListService.activity_effective_viewer_user_ids(activity)

    def disabled_labels(self, activity: Activity) -> dict:
        # 実施者は候補に出すが、選べない
        return {activity.user_id: "実施者"} if activity.user_id else {}
