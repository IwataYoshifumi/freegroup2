"""社内の関係者・参加者（ユーザー）を選ぶ小窓。土台は common/picker_base.py。

使う側は UserPickerModalView と UserPickerSearchView を継いで、
get_target（対象と、使える人）、get_rows・apply・saved_response、候補にできる人を決める。
"""

from django.contrib.auth import get_user_model
from django.db.models import Q

from common.picker_base import PickerModalView, PickerSearchView, join_affiliation
from permissions.migration_audit import eligible_active_user_q


def search_active_users(user_ids, q: str, condition: Q | None = None):
    """
    user_ids のうち有効なユーザーを、名前・ユーザー名・メールで探す。

    condition は「有効なユーザー」の条件。省くと、有効でロールのある人とスーパーユーザー。

    [性質] 準関数（DB読み取り）
    """
    return (
        get_user_model()
        .objects.filter(eligible_active_user_q() if condition is None else condition, pk__in=user_ids)
        .select_related("person__primary_contact", "department")
        .order_by("username")
        .filter(
            Q(username__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
            | Q(email__icontains=q)
            | Q(person__primary_contact__full_name__icontains=q)
            | Q(person__primary_contact__last_name__icontains=q)
            | Q(person__primary_contact__first_name__icontains=q)
            | Q(person__contact__full_name__icontains=q)
            | Q(person__contact__last_name__icontains=q)
            | Q(person__contact__first_name__icontains=q)
        )
        .distinct()
    )


def find_eligible_user(candidate_id: str, condition: Q | None = None):
    """
    追加に指定されたユーザー。有効なユーザー（condition。省くと search_active_users と同じ）でなければ None。

    [性質] 準関数（DB読み取り）
    """
    if not candidate_id.isdecimal():
        return None
    return (
        get_user_model()
        .objects.filter(
            eligible_active_user_q() if condition is None else condition, pk=int(candidate_id)
        )
        .first()
    )


class UserPickerModalView(PickerModalView):
    template_name = "user_picker/body.html"
    search_placeholder = "氏名・ユーザー名・メールで検索..."

    def get_rows(self, target):
        """対象に登録済みの行（user・role・memo、閲覧／編集可がある場合は can_edit）。"""
        raise NotImplementedError

    def owner_banner(self, target) -> dict | None:
        """上に出す人（案件オーナー・実施者）。{"label", "user"}。出さないなら None。"""
        return None

    def search_note(self, target) -> dict | None:
        """候補の条件の説明。{"list_label", "acl_admins"}。出さないなら None。"""
        return None

    def get_picker_context(self, target) -> dict:
        members = [
            {
                "candidate_id": str(row.user_id),
                "name": row.user.display_name,
                "affiliation": join_affiliation(
                    str(row.user.department) if row.user.department else ""
                ),
                "lines": [
                    {
                        "id": str(row.pk),
                        "role": getattr(row, "role", ""),
                        "memo": getattr(row, "memo", ""),
                        "can_edit": getattr(row, "can_edit", False),
                    }
                ],
            }
            for row in self.get_rows(target)
        ]
        context = super().get_picker_context(target)
        context.update(
            members=members,
            owner_banner=self.owner_banner(target),
            search_note=self.search_note(target),
        )
        return context


class UserPickerSearchView(PickerSearchView):
    candidate_condition = None  # 有効なユーザーの条件（search_active_users）。None は既定

    def candidate_ids(self, target):
        """候補にできるユーザーの id。"""
        raise NotImplementedError

    def disabled_labels(self, target) -> dict:
        """候補に出すが選べない人。{ユーザーの id: 理由}。"""
        return {}

    def search(self, target, q: str):
        return search_active_users(self.candidate_ids(target), q, self.candidate_condition)

    def candidate_data(self, target, user) -> dict:
        return {
            "id": str(user.pk),
            "name": user.display_name,
            "affiliation": str(user.department) if user.department else "",
            "disabled_label": self.disabled_labels(target).get(user.pk, ""),
        }
