"""案件詳細の「案件関係者（社外・社内）」の追加・編集の小窓。

開く（部分テンプレート）・探す（JSON）・保存する（JSON）をすべて AJAX で受ける。
画面ではないので、戻るの履歴（BackNavigator.push_current）には積まない。
"""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from common.archive import format_validation_error
from common.people_editor import MemberConflict, parse_member_changes
from deals import member_services
from deals.models import Deal, PersonRole, UserRole
from deals.people_section import get_people_section_context
from deals.permissions import can_edit_deal, can_reassign_deal_primary_person, can_view_deal
from permissions.services import AccessListService
from persons.models import Person

CANDIDATE_LIMIT = 50


def _affiliation(*parts) -> str:
    return " / ".join(part for part in parts if part)


class _DealMemberEditorView(LoginRequiredMixin, View):
    """案件を編集できる人だけが、開く・探す・保存する。"""

    def get_deal(self, pk) -> Deal:
        deal = get_object_or_404(
            Deal.objects.select_related("deal_list", "company", "owner"), pk=pk
        )
        if not can_edit_deal(self.request.user, deal) or deal.is_archived:
            raise PermissionDenied
        return deal


class _DealMemberModalView(_DealMemberEditorView):
    """GET：小窓の中身。POST：まとめて保存。"""

    title = ""
    saved_message = ""

    def get(self, request, pk):
        deal = self.get_deal(pk)
        context = self.get_editor_context(deal)
        context["editor_title"] = self.title
        context["role_choices"] = self.role_choices
        return render(request, "_people_editor/body.html", context)

    def post(self, request, pk):
        deal = self.get_deal(pk)
        try:
            self.apply(deal, request)
        except MemberConflict as exc:
            return JsonResponse({"ok": False, "errors": exc.messages}, status=409)
        except ValidationError as exc:
            return JsonResponse(
                {"ok": False, "errors": [format_validation_error(exc)]}, status=400
            )
        except PermissionDenied as exc:
            return JsonResponse({"ok": False, "errors": [str(exc)]}, status=403)

        deal = (
            Deal.objects.select_related("deal_list", "company", "owner", "created_by")
            .prefetch_related(Deal.primary_partner_prefetch())
            .get(pk=deal.pk)
        )
        if not can_view_deal(request.user, deal):
            # 自分を外して案件が見られなくなったときだけ、一覧へ移る
            return JsonResponse({"ok": True, "redirect": reverse("deals:deal_list")})
        context = get_people_section_context(request.user, deal)
        context.update(
            deal=deal,
            back=BackNavigator(request),  # 案件詳細の履歴を、小窓のフォームが持ってくる
            can_edit=can_edit_deal(request.user, deal) and not deal.is_archived,
        )
        return JsonResponse(
            {
                "ok": True,
                "section_id": "dealPeopleSection",
                "html": render_to_string(
                    "deals/_deal_people_section.html", context, request=request
                ),
                "message": self.saved_message,
            }
        )


class DealPersonModalView(_DealMemberModalView):
    title = "案件関係者（社外）"
    saved_message = "案件関係者（社外）を保存しました。"
    role_choices = PersonRole.choices

    def get_editor_context(self, deal: Deal) -> dict:
        rows = list(deal.deal_persons.select_related("person__primary_contact__company").all())
        visible_ids = set(
            Person.objects.visible_for(self.request.user)
            .filter(pk__in=[row.person_id for row in rows], status=Person.Status.ACTIVE)
            .values_list("pk", flat=True)
        )
        can_choose_primary = can_reassign_deal_primary_person(self.request.user, deal)
        members = {}
        primary_id = ""
        for row in rows:
            person = row.person
            member = members.setdefault(
                row.person_id,
                {
                    "candidate_id": str(row.person_id),
                    "name": person.display_name,
                    "affiliation": _affiliation(
                        person.effective_company_name, person.effective_department
                    ),
                    "is_inactive": person.status != Person.Status.ACTIVE,
                    "is_primary": False,
                    "can_be_primary": row.person_id in visible_ids,
                    "lines": [],
                },
            )
            if row.is_primary:
                member["is_primary"] = True
                primary_id = str(row.person_id)
            member["lines"].append({"id": str(row.pk), "role": row.role, "memo": row.memo})
        return {
            "members": list(members.values()),
            "primary_id": primary_id,
            "can_choose_primary": can_choose_primary,
            "show_permission": False,
            "default_role": PersonRole.CONTACT_WINDOW,
            "search_url": reverse("deals:deal_persons_modal_search", args=[deal.pk]),
            "save_url": reverse("deals:deal_persons_modal", args=[deal.pk]),
            "search_placeholder": "氏名・会社名・役職・メールで検索...",
        }

    def apply(self, deal: Deal, request) -> None:
        changes = parse_member_changes(request.POST, ("role", "memo"))
        member_services.apply_deal_person_changes(deal, request.user, changes)


class DealUserModalView(_DealMemberModalView):
    title = "案件関係者（社内）"
    saved_message = "案件関係者（社内）を保存しました。"
    role_choices = UserRole.choices

    def get_editor_context(self, deal: Deal) -> dict:
        members = [
            {
                "candidate_id": str(row.user_id),
                "name": row.user.display_name,
                "affiliation": _affiliation(
                    str(row.user.department) if row.user.department else ""
                ),
                "lines": [
                    {"id": str(row.pk), "role": row.role, "memo": row.memo, "can_edit": row.can_edit}
                ],
            }
            for row in deal.deal_users.select_related("user", "user__department").all()
        ]
        return {
            "members": members,
            "show_permission": True,
            "show_owner": True,
            "deal": deal,
            "acl_admins": AccessListService.get_deal_list_acl_admins(deal.deal_list),
            "default_role": UserRole.SUPPORT,
            "search_url": reverse("deals:deal_users_modal_search", args=[deal.pk]),
            "save_url": reverse("deals:deal_users_modal", args=[deal.pk]),
            "search_placeholder": "氏名・ユーザー名・メールで検索...",
        }

    def apply(self, deal: Deal, request) -> None:
        changes = parse_member_changes(request.POST, ("role", "memo", "can_edit"))
        member_services.apply_deal_user_changes(deal, changes)


class DealPersonModalSearchView(_DealMemberEditorView):
    def get(self, request, pk):
        self.get_deal(pk)
        q = request.GET.get("q", "").strip()
        found = (
            list(member_services.search_person_candidates(request.user, q)[: CANDIDATE_LIMIT + 1])
            if q
            else []
        )
        return JsonResponse(
            {
                "results": [
                    {
                        "id": str(person.pk),
                        "name": person.display_name,
                        "affiliation": _affiliation(
                            person.effective_company_name, person.effective_department
                        ),
                        # 同じ名前を見分けるためのメール。パーソンの一覧で見られる人（＝候補）の代表コンタクトの分だけ
                        "email": person.primary_contact.email if person.primary_contact else "",
                    }
                    for person in found[:CANDIDATE_LIMIT]
                ],
                "more": len(found) > CANDIDATE_LIMIT,
            }
        )


class DealUserModalSearchView(_DealMemberEditorView):
    def get(self, request, pk):
        deal = self.get_deal(pk)
        q = request.GET.get("q", "").strip()
        found = (
            list(member_services.search_user_candidates(deal, q)[: CANDIDATE_LIMIT + 1])
            if q
            else []
        )
        return JsonResponse(
            {
                "results": [
                    {
                        "id": str(user.pk),
                        "name": user.display_name,
                        "affiliation": str(user.department) if user.department else "",
                        # 案件オーナーは候補に出すが、選べない
                        "disabled_label": "オーナー" if user.pk == deal.owner_id else "",
                    }
                    for user in found[:CANDIDATE_LIMIT]
                ],
                "more": len(found) > CANDIDATE_LIMIT,
            }
        )
