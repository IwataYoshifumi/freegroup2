"""予定の詳細の「参加者」「関係者（社外）」の追加・編集の小窓の設定。

小窓の作りは共通の部品（common/picker_base.py・person_picker.py・user_picker.py）。
ここでは、予定の候補の条件・編集できる人と、保存の呼び先を決める。役割・権限・メモ・主担当はない。
タスクの小窓（tasks/member_views.py）も、ここの SavedMixin と中身の部分テンプレートを使う。
"""

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404

from common.person_picker import PersonPickerModalView, PersonPickerSearchView
from common.picker_base import refresh_response
from common.user_picker import UserPickerModalView, UserPickerSearchView
from schedules import member_services, notifications
from schedules.models import Event
from schedules.permissions import can_edit_event, can_view_event

EVENT_PARTICIPANT_NOTE = (
    "参加者は、このカレンダーを見られない人でも、この予定の内容（メモと添付を含む）を見られます。"
)


class MemberSavedMixin:
    """保存のあと、チェックがあれば参加者にメールで知らせて、詳細を取り直させる。

    使う側は apply で self.result（member_services.MemberSaveResult）を入れ、
    send_mail(before, after) と get_saved_message(target) を決める。
    """

    has_role = False
    has_memo = False

    def saved_response(self, target):
        message = self.get_saved_message(target)
        if self.request.POST.get("notify"):
            # 保存が確定したあとで送る
            result = self.send_mail(self.result.before, self.result.after)
            for level, text in notifications.calc_mail_report(result):
                if level == "warning":  # 送れなかった知らせは、消えないように画面にも出す
                    messages.warning(self.request, text)
                message += text
        return refresh_response(message)


class ParticipantNotifyContext:
    """参加者の小窓の中身に足す値。participant_note と only_this は使う側で決める。"""

    template_name = "schedules/picker_user_body.html"
    participant_note = ""

    def only_this(self, target) -> bool:
        return False

    def get_picker_context(self, target) -> dict:
        context = super().get_picker_context(target)
        context.update(
            only_this=self.only_this(target),
            participant_note=self.participant_note,
            mailable_ids_text=",".join(
                str(pk) for pk in sorted(notifications.get_mailable_user_ids(self.request.user))
            ),
        )
        return context


class PersonNotifyContext:
    """関係者の小窓の中身に足す値。participant_ids と only_this は使う側で決める。"""

    template_name = "schedules/picker_person_body.html"

    def only_this(self, target) -> bool:
        return False

    def get_picker_context(self, target) -> dict:
        context = super().get_picker_context(target)
        mailable = notifications.get_mailable_user_ids(self.request.user)
        context.update(
            only_this=self.only_this(target),
            mail_count=len(mailable & set(self.participant_ids(target))),
        )
        return context


class _EventPickerMixin:
    """予定を編集できる人だけが、開く・探す・保存する。"""

    def get_target(self, pk) -> Event:
        event = get_object_or_404(Event.objects.select_related("calendar", "deal", "owner"), pk=pk)
        user = self.request.user
        if not can_view_event(user, event) or not can_edit_event(user, event):
            raise PermissionDenied
        return event


class _EventMemberSavedMixin(_EventPickerMixin, MemberSavedMixin):
    def get_saved_message(self, event) -> str:
        return "予定を更新しました。"

    def send_mail(self, before, after):
        return notifications.send_event_updated(self.request.user, before, after)

    def only_this(self, event) -> bool:
        return event.repeat_group is not None


class EventPersonModalView(_EventMemberSavedMixin, PersonNotifyContext, PersonPickerModalView):
    title = "関係者（社外）"
    save_url_name = "schedules:event_persons_modal"
    search_url_name = "schedules:event_persons_modal_search"

    def get_rows(self, event):
        return member_services.get_event_person_rows(self.request.user, event)

    def participant_ids(self, event):
        return event.event_users.values_list("user_id", flat=True)

    def apply(self, event, changes) -> None:
        self.result = member_services.save_event_persons(
            event.pk, operator=self.request.user, changes=changes
        )


class EventPersonModalSearchView(_EventPickerMixin, PersonPickerSearchView):
    pass


class EventUserModalView(_EventMemberSavedMixin, ParticipantNotifyContext, UserPickerModalView):
    title = "参加者"
    participant_note = EVENT_PARTICIPANT_NOTE
    save_url_name = "schedules:event_users_modal"
    search_url_name = "schedules:event_users_modal_search"

    def get_rows(self, event):
        return event.event_users.select_related("user__department").all()

    def apply(self, event, changes) -> None:
        self.result = member_services.save_event_participants(
            event.pk, operator=self.request.user, changes=changes
        )


class EventUserModalSearchView(_EventPickerMixin, UserPickerSearchView):
    candidate_condition = member_services.PARTICIPANT_CONDITION

    def candidate_ids(self, event):
        return get_user_model().objects.values("pk")
