"""案件詳細の「案件関係者（社外・社内）」の追加・編集の小窓の設定。

小窓の作りは共通の部品（common/picker_base.py・person_picker.py・user_picker.py）。
ここでは、案件の候補の条件・編集できる人・役割・主担当・閲覧／編集可と、保存の呼び先を決める。
"""

from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.urls import reverse

from back_navigator.back_navigator import BackNavigator
from common.person_picker import PersonPickerModalView, PersonPickerSearchView
from common.picker_base import redirect_response, section_response
from common.user_picker import UserPickerModalView, UserPickerSearchView
from deals import member_services
from deals.member_section import get_member_section_context
from deals.models import Deal, PersonRole, UserRole
from deals.permissions import can_edit_deal, can_reassign_deal_primary_person, can_view_deal
from permissions.services import AccessListService


class _DealPickerMixin:
    """案件を編集できる人だけが、開く・探す・保存する。"""

    def get_target(self, pk) -> Deal:
        deal = get_object_or_404(
            Deal.objects.select_related("deal_list", "company", "owner"), pk=pk
        )
        if not can_edit_deal(self.request.user, deal) or deal.is_archived:
            raise PermissionDenied
        return deal


class _DealMemberSavedMixin(_DealPickerMixin):
    """保存のあと、案件詳細の関係者の部分を書き換える。"""

    def saved_response(self, deal: Deal):
        deal = (
            Deal.objects.select_related("deal_list", "company", "owner", "created_by")
            .prefetch_related(Deal.primary_partner_prefetch())
            .get(pk=deal.pk)
        )
        if not can_view_deal(self.request.user, deal):
            # 自分を外して案件が見られなくなったときだけ、一覧へ移る
            return redirect_response(reverse("deals:deal_list"))
        context = get_member_section_context(self.request.user, deal)
        context.update(
            deal=deal,
            back=BackNavigator(self.request),  # 案件詳細の履歴を、小窓のフォームが持ってくる
            can_edit=can_edit_deal(self.request.user, deal) and not deal.is_archived,
        )
        return section_response(
            self.request,
            "dealMemberSection",
            "deals/_deal_member_section.html",
            context,
            self.saved_message,
        )


class DealPersonModalView(_DealMemberSavedMixin, PersonPickerModalView):
    title = "案件関係者（社外）"
    saved_message = "案件関係者（社外）を保存しました。"
    role_choices = PersonRole.choices
    default_role = PersonRole.CONTACT_WINDOW
    save_url_name = "deals:deal_persons_modal"
    search_url_name = "deals:deal_persons_modal_search"

    def get_rows(self, deal: Deal):
        return deal.deal_persons.select_related("person__primary_contact__company").all()

    def can_choose_primary(self, deal: Deal) -> bool:
        return can_reassign_deal_primary_person(self.request.user, deal)

    def apply(self, deal: Deal, changes) -> None:
        member_services.apply_deal_person_changes(deal, self.request.user, changes)


class DealPersonModalSearchView(_DealPickerMixin, PersonPickerSearchView):
    pass


class DealUserModalView(_DealMemberSavedMixin, UserPickerModalView):
    title = "案件関係者（社内）"
    saved_message = "案件関係者（社内）を保存しました。"
    role_choices = UserRole.choices
    default_role = UserRole.SUPPORT
    has_permission = True
    save_url_name = "deals:deal_users_modal"
    search_url_name = "deals:deal_users_modal_search"

    def get_rows(self, deal: Deal):
        return deal.deal_users.select_related("user", "user__department").all()

    def owner_banner(self, deal: Deal) -> dict:
        return {"label": "案件オーナー", "user": deal.owner}

    def search_note(self, deal: Deal) -> dict:
        return {
            "list_label": f"案件リスト「{deal.deal_list.name}」",
            "acl_admins": AccessListService.get_deal_list_acl_admins(deal.deal_list),
        }

    def apply(self, deal: Deal, changes) -> None:
        member_services.apply_deal_user_changes(deal, changes)


class DealUserModalSearchView(_DealPickerMixin, UserPickerSearchView):
    def candidate_ids(self, deal: Deal):
        return AccessListService.deal_list_viewer_user_ids(deal.deal_list)

    def disabled_labels(self, deal: Deal) -> dict:
        # 案件オーナーは候補に出すが、選べない
        return {deal.owner_id: "オーナー"}
