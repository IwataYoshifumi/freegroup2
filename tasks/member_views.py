"""タスクの詳細の「参加者」「関係者（社外）」の追加・編集の小窓の設定。

小窓の作りは共通の部品（common/picker_base.py・person_picker.py・user_picker.py）。
ここでは、タスクの候補の条件・編集できる人と、保存の呼び先を決める。役割・権限・メモ・主担当はない。
保存のあとの通知と、小窓の中身は、予定の小窓と同じ（schedules/member_views.py）。
"""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404

from common.person_picker import PersonPickerModalView, PersonPickerSearchView
from common.user_picker import UserPickerModalView, UserPickerSearchView
from schedules.member_views import MemberSavedMixin, ParticipantNotifyContext, PersonNotifyContext
from tasks import member_services, notifications
from tasks.models import Task
from tasks.permissions import can_edit_task, can_view_task

TASK_PARTICIPANT_NOTE = (
    "参加者は、このタスクリストを見られない人でも、このタスクを含む木の全部（メモと添付を含む）を見られ、"
    "参加しているタスクを完了にできます。"
)


class _TaskPickerMixin:
    """タスクを編集できる人だけが、開く・探す・保存する。"""

    def get_target(self, pk) -> Task:
        task = get_object_or_404(Task.objects.select_related("task_list", "owner"), pk=pk)
        user = self.request.user
        if not can_view_task(user, task) or not can_edit_task(user, task):
            raise PermissionDenied
        return task


class _TaskMemberSavedMixin(_TaskPickerMixin, MemberSavedMixin):
    def get_saved_message(self, task) -> str:
        return f"タスク「{self.result.target.title}」を保存しました。"

    def send_mail(self, before, after):
        return notifications.send_task_updated(self.request.user, before, after)


class TaskPersonModalView(_TaskMemberSavedMixin, PersonNotifyContext, PersonPickerModalView):
    title = "関係者（社外）"
    save_url_name = "tasks:task_persons_modal"
    search_url_name = "tasks:task_persons_modal_search"

    def get_rows(self, task):
        return member_services.get_task_person_rows(self.request.user, task)

    def participant_ids(self, task):
        return task.task_users.values_list("user_id", flat=True)

    def apply(self, task, changes) -> None:
        self.result = member_services.save_task_persons(
            task.pk, operator=self.request.user, changes=changes
        )


class TaskPersonModalSearchView(_TaskPickerMixin, PersonPickerSearchView):
    pass


class TaskUserModalView(_TaskMemberSavedMixin, ParticipantNotifyContext, UserPickerModalView):
    title = "参加者"
    participant_note = TASK_PARTICIPANT_NOTE
    save_url_name = "tasks:task_users_modal"
    search_url_name = "tasks:task_users_modal_search"

    def get_rows(self, task):
        return task.task_users.select_related("user__department").all()

    def apply(self, task, changes) -> None:
        self.result = member_services.save_task_participants(
            task.pk, operator=self.request.user, changes=changes
        )


class TaskUserModalSearchView(_TaskPickerMixin, UserPickerSearchView):
    candidate_condition = member_services.PARTICIPANT_CONDITION

    def candidate_ids(self, task):
        return get_user_model().objects.values("pk")
