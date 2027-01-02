"""AccessList 権限展開・影響範囲特定の一元化サービス（ACL設計方針 v1.29 §5 / §6.2 / §6.5 / §7.3）。"""

from __future__ import annotations

from datetime import datetime
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import threading
from typing import Iterable
import uuid

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from accounts.models import CustomUser, Department, UserGroup

from .models import (
    ALLOWED_ACL_TARGET_MODELS,
    AccessList,
    AccessListUserRole,
    ACLEntry,
    AclPermissionLevel,
    AclRole,
)

logger = logging.getLogger(__name__)

ACL_REBUILD_FAILED_ACTION = "acl_rebuild_failed"
ACL_ANOMALY_ALERT_ACTION = "acl_anomaly_detected"

INITIAL_ADMIN_GROUP_ACL_NAME = "管理者用グループのACL"
INITIAL_ADMIN_GROUP_NAME = "管理者用グループ"
INITIAL_DEFAULT_ACL_NAME = "デフォルトアクセスリスト"

_VALID_ROLE_VALUES = frozenset({choice.value for choice in AclRole})
_acl_rebuild_state = threading.local()


class SelfAdminLossConfirmationRequired(ValidationError):
    """保存の結果、操作者本人が管理者でなくなる場合の確認要求例外（§4.2.1）。"""


@dataclass
class AccessListPreviewResult:
    """ACL 保存前の試算結果（§4.2.1）。"""

    effective_admin_user_ids: set[int] = field(default_factory=set)
    was_operator_admin: bool = False
    is_operator_admin: bool = False
    operator_lost_admin: bool = False


@dataclass
class AccessListSaveResult:
    """ACL 作成・保存の結果。"""

    access_list: AccessList
    entries: list[ACLEntry] = field(default_factory=list)
    was_operator_admin: bool = False
    is_operator_admin: bool = False
    operator_lost_admin: bool = False


@dataclass
class InitialAclSetupResult:
    """初期設定コマンド（§9.1 (a)〜(c)）の実行結果。"""

    admin_group_acl: AccessList
    admin_group: UserGroup
    default_acl: AccessList
    created_group_acl: bool = False
    created_group: bool = False
    created_default_acl: bool = False
    default_lists: dict[str, dict] = field(default_factory=dict)


@dataclass
class AclAnomalyDetectionResult:
    """ACL 整合性検出結果（§4.2.1 / §6.3）。"""

    zero_effective_admins: list[dict] = field(default_factory=list)
    no_changeable_admins: list[dict] = field(default_factory=list)

    @property
    def has_anomalies(self) -> bool:
        return bool(self.zero_effective_admins or self.no_changeable_admins)


@dataclass
class NightlyAclMaintenanceResult:
    """夜間処理（LDAP 読み込み → 全 ACL 再計算 → 検出と通知）の統合結果（§6.6）。"""

    ldap_result: object | None = None
    ldap_error: str = ""
    rebuild_result: RebuildAllResult = field(default_factory=lambda: RebuildAllResult())
    anomaly_result: AclAnomalyDetectionResult = field(
        default_factory=lambda: AclAnomalyDetectionResult()
    )
    mail_sent: bool = False


def _get_rebuild_stack() -> list[dict]:
    stack = getattr(_acl_rebuild_state, "stack", None)
    if stack is None:
        stack = []
        _acl_rebuild_state.stack = stack
    return stack


@dataclass
class RebuildAllResult:
    """rebuild_all_access_lists の実行結果。"""

    total: int = 0
    succeeded_count: int = 0
    failed: list[dict] = field(default_factory=list)


def _parse_int_id(raw: str | int | None) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def _parse_uuid_id(raw: str | uuid.UUID | None) -> uuid.UUID | None:
    if raw is None:
        return None
    if isinstance(raw, uuid.UUID):
        return raw
    s = str(raw).strip()
    if not s:
        return None
    try:
        return uuid.UUID(s)
    except (TypeError, ValueError, AttributeError):
        return None


def _load_department_tree() -> tuple[dict[int, int | None], dict[int, list[int]]]:
    """部署ツリー（id -> parent_id, parent_id -> [child_id, ...]）を 1 クエリで読み込む（§7.3）。"""
    parent_by_id: dict[int, int | None] = {}
    children_by_parent: dict[int, list[int]] = {}
    for dept_id, parent_id in Department.objects.values_list("id", "parent_id"):
        parent_by_id[dept_id] = parent_id
        if parent_id is not None:
            children_by_parent.setdefault(parent_id, []).append(dept_id)
    return parent_by_id, children_by_parent


def _collect_descendant_dept_ids(
    root_dept_id: int,
    parent_by_id: dict[int, int | None],
    children_by_parent: dict[int, list[int]],
) -> list[int]:
    """指定部署自身＋全子孫部署 ID をメモリ上の辞書から収集する（循環安全）。"""
    if root_dept_id not in parent_by_id:
        return []
    visited: set[int] = set()
    queue: deque[int] = deque([root_dept_id])
    result: list[int] = []
    while queue:
        cur = queue.popleft()
        if cur in visited:
            continue
        visited.add(cur)
        result.append(cur)
        for child_id in children_by_parent.get(cur, ()):
            if child_id not in visited:
                queue.append(child_id)
    return result


def _collect_ancestor_and_self_dept_ids(
    dept_id: int,
    parent_by_id: dict[int, int | None],
) -> list[int]:
    """指定部署自身を先頭に含め、親・祖父…の部署 ID 一覧を収集する（§6.2）。"""
    if dept_id not in parent_by_id:
        return [dept_id]
    visited: set[int] = set()
    cur: int | None = dept_id
    result: list[int] = []
    while cur is not None and cur not in visited:
        visited.add(cur)
        result.append(cur)
        cur = parent_by_id.get(cur)
    return result


def _to_acl_uuid(access_list_or_id: AccessList | uuid.UUID | str) -> uuid.UUID:
    if isinstance(access_list_or_id, AccessList):
        return access_list_or_id.pk
    parsed = _parse_uuid_id(access_list_or_id)
    if parsed is None:
        raise ValueError(f"不正な AccessList ID です: {access_list_or_id!r}")
    return parsed


class AccessListService:
    """AccessListUserRole の再計算および影響 ACL 特定を担うサービスクラス（§6.2）。"""

    # ------------------------------------------------------------------
    # アクセスリスト自身の閲覧・作成・変更・削除・再計算の認可（§2.3.1 / §3.4 / §4.2.1 / §6.2 / §6.5）
    # ------------------------------------------------------------------

    @classmethod
    def accessible_access_list_ids(cls, user) -> set[uuid.UUID]:
        """閲覧可能な AccessList の ID 集合を返す（スーパーユーザーは全件、その他は権限保持のみ）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return set()
        if getattr(user, "is_superuser", False):
            return set(AccessList.objects.values_list("id", flat=True))
        return set(
            AccessListUserRole.objects.filter(user_id=user.pk).values_list(
                "access_list_id", flat=True
            )
        )

    @classmethod
    def administrable_access_list_ids(cls, user) -> set[uuid.UUID]:
        """自分が管理者である AccessList の ID 集合を返す（スーパーユーザーは全件）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return set()
        if getattr(user, "is_superuser", False):
            return set(AccessList.objects.values_list("id", flat=True))
        return set(
            AccessListUserRole.objects.filter(
                user_id=user.pk, role=AclRole.ADMIN
            ).values_list("access_list_id", flat=True)
        )

    @classmethod
    def accessible_deal_list_ids(cls, user):
        """閲覧可能な DealList の ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§6.2）。"""
        from permissions.list_registry import LIST_SPEC_BY_KEY

        DealList = LIST_SPEC_BY_KEY["deal_list"].get_model()
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
        ):
            return DealList.objects.none().values_list("id", flat=True)
        if getattr(user, "is_superuser", False):
            return DealList.objects.values_list("id", flat=True)
        return (
            DealList.objects.filter(access_list__user_roles__user_id=user.pk)
            .distinct()
            .values_list("id", flat=True)
        )

    @classmethod
    def accessible_person_list_ids(cls, user):
        """閲覧可能な PersonList の ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§6.2）。"""
        from permissions.list_registry import LIST_SPEC_BY_KEY

        PersonList = LIST_SPEC_BY_KEY["person_list"].get_model()
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
        ):
            return PersonList.objects.none().values_list("id", flat=True)
        if getattr(user, "is_superuser", False):
            return PersonList.objects.values_list("id", flat=True)
        return (
            PersonList.objects.filter(access_list__user_roles__user_id=user.pk)
            .distinct()
            .values_list("id", flat=True)
        )

    @classmethod
    def editable_deal_list_ids(cls, user):
        """新規 Deal 作成等で選択可能な編集者以上の有効な DealList ID 集合（§4.5 / §6.2）。"""
        from permissions.list_registry import LIST_SPEC_BY_KEY

        DealList = LIST_SPEC_BY_KEY["deal_list"].get_model()
        active = DealList.objects.filter(is_disabled=False)
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
        ):
            return DealList.objects.none().values_list("id", flat=True)
        if getattr(user, "is_superuser", False):
            return active.values_list("id", flat=True)
        return (
            active.filter(
                access_list__user_roles__user_id=user.pk,
                access_list__user_roles__role__in=[AclRole.EDITOR, AclRole.ADMIN],
            )
            .distinct()
            .values_list("id", flat=True)
        )

    @classmethod
    def editable_person_list_ids(cls, user):
        """新規 Person 作成・画像アップロード・CSV インポートで選択可能な編集者以上の有効な PersonList ID 集合（§4.6 / §6.2）。"""
        from permissions.list_registry import LIST_SPEC_BY_KEY

        PersonList = LIST_SPEC_BY_KEY["person_list"].get_model()
        active = PersonList.objects.filter(is_disabled=False)
        if (
            user is None
            or not getattr(user, "is_authenticated", False)
            or not getattr(user, "is_active", False)
        ):
            return PersonList.objects.none().values_list("id", flat=True)
        if getattr(user, "is_superuser", False):
            return active.values_list("id", flat=True)
        return (
            active.filter(
                access_list__user_roles__user_id=user.pk,
                access_list__user_roles__role__in=[AclRole.EDITOR, AclRole.ADMIN],
            )
            .distinct()
            .values_list("id", flat=True)
        )

    @classmethod
    def accessible_calendar_list_ids(cls, user):
        """閲覧可能な Calendar の ID 集合（無効含む、スーパーユーザー全件）。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_registry import LIST_SPEC_BY_KEY
        from permissions.list_services import accessible_entity_list_ids

        model = LIST_SPEC_BY_KEY["calendar_list"].get_model()
        return accessible_entity_list_ids(model, user)

    @classmethod
    def editable_calendar_list_ids(cls, user):
        """編集者以上の有効な Calendar の ID 集合（予定を登録できる）。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_registry import LIST_SPEC_BY_KEY
        from permissions.list_services import editable_entity_list_ids

        model = LIST_SPEC_BY_KEY["calendar_list"].get_model()
        return editable_entity_list_ids(model, user)

    @classmethod
    def accessible_facility_list_ids(cls, user):
        """閲覧可能な FacilityList の ID 集合（無効含む、スーパーユーザー全件）。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_registry import LIST_SPEC_BY_KEY
        from permissions.list_services import accessible_entity_list_ids

        model = LIST_SPEC_BY_KEY["facility_list"].get_model()
        return accessible_entity_list_ids(model, user)

    @classmethod
    def editable_facility_list_ids(cls, user):
        """編集者以上の有効な FacilityList の ID 集合（施設を予約できる）。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_registry import LIST_SPEC_BY_KEY
        from permissions.list_services import editable_entity_list_ids

        model = LIST_SPEC_BY_KEY["facility_list"].get_model()
        return editable_entity_list_ids(model, user)

    @classmethod
    def accessible_task_list_ids(cls, user):
        """閲覧可能な TaskList の ID 集合（無効含む、スーパーユーザー全件）。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_registry import LIST_SPEC_BY_KEY
        from permissions.list_services import accessible_entity_list_ids

        model = LIST_SPEC_BY_KEY["task_list"].get_model()
        return accessible_entity_list_ids(model, user)

    @classmethod
    def editable_task_list_ids(cls, user):
        """編集者以上の有効な TaskList の ID 集合（タスクを登録できる）。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_registry import LIST_SPEC_BY_KEY
        from permissions.list_services import editable_entity_list_ids

        model = LIST_SPEC_BY_KEY["task_list"].get_model()
        return editable_entity_list_ids(model, user)

    @classmethod
    def get_calendar_list_pref_map(cls, user) -> dict[uuid.UUID, dict]:
        """閲覧できる Calendar の表示情報（表示名・既定の色を含む）を 1 クエリで返す。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_pref_services import get_named_list_pref_map

        return get_named_list_pref_map(user, "calendar_list")

    @classmethod
    def get_task_list_pref_map(cls, user) -> dict[uuid.UUID, dict]:
        """閲覧できる TaskList の表示情報（表示名・既定の色を含む）を 1 クエリで返す。

        [性質] 準関数（DB読み取り）
        """
        from permissions.list_pref_services import get_named_list_pref_map

        return get_named_list_pref_map(user, "task_list")

    @staticmethod
    def _is_active_authenticated(user) -> bool:
        return bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and getattr(user, "is_active", False)
        )

    @classmethod
    def _get_user_acl_role(cls, user, access_list_id) -> str | None:
        if not cls._is_active_authenticated(user) or access_list_id is None:
            return None
        return (
            AccessListUserRole.objects.filter(
                access_list_id=access_list_id,
                user_id=user.pk,
            )
            .values_list("role", flat=True)
            .first()
        )

    @classmethod
    def can_edit_deal(cls, user, deal) -> bool:
        """データレベル権限として案件を編集できるか判定する（§6.2 / 機能権限は呼び出し側で AND）。"""
        if not cls._is_active_authenticated(user) or deal is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if getattr(deal, "deal_list_id", None) is None:
            return False
        role = cls._get_user_acl_role(user, deal.deal_list.access_list_id)
        if role not in (AclRole.EDITOR, AclRole.ADMIN):
            return False
        if role == AclRole.ADMIN:
            return True
        scope = deal.deal_list.edit_scope
        if scope == "creator_only":
            return deal.owner_id == user.pk
        if scope == "creator_and_participants":
            return (
                deal.owner_id == user.pk
                or deal.deal_users.filter(user_id=user.pk, can_edit=True).exists()
            )
        return True

    @classmethod
    def can_delete_deal(cls, user, deal) -> bool:
        """データレベル権限として案件を削除できるか判定する（§4.15）。"""
        if not cls._is_active_authenticated(user) or deal is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if getattr(deal, "deal_list_id", None) is None:
            return False
        role = cls._get_user_acl_role(user, deal.deal_list.access_list_id)
        if role == AclRole.ADMIN:
            return True
        if role == AclRole.EDITOR:
            return deal.owner_id == user.pk
        return False

    @classmethod
    def can_reassign_deal_owner(cls, user, deal) -> bool:
        """データレベル権限として案件担当者(owner)を付け替えられるか判定する（§4.14.1）。"""
        return cls.can_delete_deal(user, deal)

    @classmethod
    def can_user_access_list_as_viewer(cls, access_list_id, target_user) -> bool:
        """対象ユーザーが指定 AccessList で閲覧者以上か判定する（§4.16）。"""
        if not cls._is_active_authenticated(target_user) or access_list_id is None:
            return False
        if getattr(target_user, "is_superuser", False):
            return True
        role = cls._get_user_acl_role(target_user, access_list_id)
        return role in (AclRole.VIEWER, AclRole.EDITOR, AclRole.ADMIN)

    @classmethod
    def can_add_deal_participant(cls, deal, target_user) -> bool:
        """対象ユーザーが案件リストで閲覧者以上（参加者として追加可能）か判定する（§4.16）。"""
        from permissions.migration_audit import is_roleless_active_user

        if is_roleless_active_user(target_user):
            return False
        if deal is None or getattr(deal, "deal_list_id", None) is None:
            return False
        return cls.can_user_access_list_as_viewer(
            deal.deal_list.access_list_id, target_user
        )

    @classmethod
    def can_add_activity_participant(cls, activity, target_user) -> bool:
        """対象ユーザーが活動の実効リストで閲覧者以上（同席者として追加可能）か判定する（§4.16）。"""
        from permissions.migration_audit import is_roleless_active_user

        if is_roleless_active_user(target_user):
            return False
        if activity is None:
            return False
        acl = activity.effective_access_list
        if acl is None:
            return False
        return cls.can_user_access_list_as_viewer(acl.pk, target_user)

    @classmethod
    def _can_edit_via_scoped_list(
        cls,
        user,
        *,
        access_list_id,
        edit_scope: str,
        owner_id,
        participant_exists_fn=None,
    ) -> bool:
        """リストの ACL（編集者以上）と edit_scope に基づくデータレベル編集可否を判定する（§6.2）。"""
        if not cls._is_active_authenticated(user):
            return False
        if getattr(user, "is_superuser", False):
            return True
        if access_list_id is None:
            return False
        role = cls._get_user_acl_role(user, access_list_id)
        if role == AclRole.ADMIN:
            return True
        if role != AclRole.EDITOR:
            return False
        if edit_scope == "creator_only":
            return owner_id == user.pk
        if edit_scope == "creator_and_participants":
            return owner_id == user.pk or bool(
                participant_exists_fn is not None and participant_exists_fn()
            )
        return True

    @classmethod
    def _is_owner_editor_or_acl_admin(cls, user, *, access_list_id, owner_id) -> bool:
        """現 owner（今も編集者以上）または ACL 管理者・スーパーユーザーかを判定する（§4.15）。"""
        if not cls._is_active_authenticated(user):
            return False
        if getattr(user, "is_superuser", False):
            return True
        if access_list_id is None:
            return False
        role = cls._get_user_acl_role(user, access_list_id)
        if role == AclRole.ADMIN:
            return True
        if role == AclRole.EDITOR:
            return owner_id == user.pk
        return False

    @classmethod
    def can_edit_campaign(cls, user, campaign) -> bool:
        """データレベル権限としてキャンペーンを編集できるか判定する（§4.13.1 / §6.2.1）。"""
        if not cls._is_active_authenticated(user) or campaign is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if getattr(campaign, "campaign_list_id", None) is None:
            return False
        return cls._can_edit_via_scoped_list(
            user,
            access_list_id=campaign.campaign_list.access_list_id,
            edit_scope=campaign.campaign_list.edit_scope,
            owner_id=campaign.owner_id,
        )

    @classmethod
    def can_delete_campaign(cls, user, campaign) -> bool:
        """データレベル権限としてキャンペーンを削除できるか判定する（§4.15）。"""
        if not cls._is_active_authenticated(user) or campaign is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if getattr(campaign, "campaign_list_id", None) is None:
            return False
        return cls._is_owner_editor_or_acl_admin(
            user,
            access_list_id=campaign.campaign_list.access_list_id,
            owner_id=campaign.owner_id,
        )

    @classmethod
    def can_edit_activity(cls, user, activity) -> bool:
        """データレベル権限として活動記録を編集できるか判定する（§4.13.3 / §6.2.1）。"""
        if not cls._is_active_authenticated(user) or activity is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        participant_fn = lambda: activity.activity_users.filter(user_id=user.pk).exists()
        if getattr(activity, "activity_list_id", None) is not None:
            return cls._can_edit_via_scoped_list(
                user,
                access_list_id=activity.activity_list.access_list_id,
                edit_scope=activity.activity_list.edit_scope,
                owner_id=activity.owner_id,
                participant_exists_fn=participant_fn,
            )
        acl = activity.effective_access_list
        if acl is None:
            return False
        return cls._can_edit_via_scoped_list(
            user,
            access_list_id=acl.pk,
            edit_scope="creator_and_participants",
            owner_id=activity.owner_id,
            participant_exists_fn=participant_fn,
        )

    @classmethod
    def is_user_access_list_editor_or_admin(cls, access_list_id, target_user) -> bool:
        """対象ユーザーが指定 AccessList で編集者以上か判定する（無効ユーザーでもACLロールを検査）。"""
        if target_user is None or access_list_id is None:
            return False
        if getattr(target_user, "is_superuser", False):
            return True
        role = cls._get_user_acl_role(target_user, access_list_id)
        return role in (AclRole.EDITOR, AclRole.ADMIN)

    @classmethod
    def would_user_edit_campaign_with_list(cls, user, campaign, target_cl) -> bool:
        """指定キャンペーンリストへ変更した後も操作者が編集できるか判定する（§4.13.1 / §4.12.4）。"""
        if not cls._is_active_authenticated(user) or campaign is None or target_cl is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        return cls._can_edit_via_scoped_list(
            user,
            access_list_id=target_cl.access_list_id,
            edit_scope=target_cl.edit_scope,
            owner_id=campaign.owner_id,
        )

    @classmethod
    def would_user_edit_activity_with_target(cls, user, activity, target_al) -> bool:
        """指定活動リスト（None は案件/CP連動）へ変更した後も操作者が編集できるか判定する（§4.13.3）。"""
        if not cls._is_active_authenticated(user) or activity is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        participant_fn = lambda: activity.activity_users.filter(user_id=user.pk).exists()
        if target_al is not None:
            return cls._can_edit_via_scoped_list(
                user,
                access_list_id=target_al.access_list_id,
                edit_scope=target_al.edit_scope,
                owner_id=activity.owner_id,
                participant_exists_fn=participant_fn,
            )
        acl = None
        if getattr(activity, "deal_id", None) is not None and activity.deal.deal_list_id is not None:
            acl = activity.deal.deal_list.access_list
        elif getattr(activity, "campaign_id", None) is not None and activity.campaign.campaign_list_id is not None:
            acl = activity.campaign.campaign_list.access_list
        if acl is None:
            return False
        return cls._can_edit_via_scoped_list(
            user,
            access_list_id=acl.pk,
            edit_scope="creator_and_participants",
            owner_id=activity.owner_id,
            participant_exists_fn=participant_fn,
        )

    @classmethod
    def can_archive_or_delete_activity(cls, user, activity) -> bool:
        """データレベル権限として活動のアーカイブ/解除・削除を行えるか判定する（§4.13.3 / §4.15）。"""
        if not cls._is_active_authenticated(user) or activity is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        acl = activity.effective_access_list
        if acl is None:
            return False
        return cls._is_owner_editor_or_acl_admin(
            user,
            access_list_id=acl.pk,
            owner_id=activity.owner_id,
        )

    @classmethod
    def is_user_deal_list_editor_or_admin(cls, deal_list, target_user) -> bool:
        """対象ユーザーが指定案件リストで実効の編集者以上か判定する（§4.14.1）。"""
        if not cls._is_active_authenticated(target_user) or deal_list is None:
            return False
        if getattr(target_user, "is_superuser", False):
            return True
        role = cls._get_user_acl_role(target_user, deal_list.access_list_id)
        return role in (AclRole.EDITOR, AclRole.ADMIN)

    @classmethod
    def access_list_viewer_user_ids(cls, access_list_id) -> set[int]:
        """指定 AccessList で閲覧者以上の有効ユーザー ID 集合（スーパーユーザー含む）を返す。"""
        if access_list_id is None:
            return set()
        role_user_ids = set(
            AccessListUserRole.objects.filter(
                access_list_id=access_list_id,
                role__in=[AclRole.VIEWER, AclRole.EDITOR, AclRole.ADMIN],
                user__is_active=True,
            ).values_list("user_id", flat=True)
        )
        superuser_ids = set(
            CustomUser.objects.filter(is_active=True, is_superuser=True).values_list("pk", flat=True)
        )
        return role_user_ids | superuser_ids

    @classmethod
    def get_acl_admins(cls, access_list_id) -> list[CustomUser]:
        """指定 AccessList の ACL 管理者（有効ユーザー）の一覧を返す（§4.16 依頼案内用）。"""
        if access_list_id is None:
            return []
        admin_user_ids = list(
            AccessListUserRole.objects.filter(
                access_list_id=access_list_id,
                role=AclRole.ADMIN,
                user__is_active=True,
            ).values_list("user_id", flat=True)
        )
        if not admin_user_ids:
            return []
        return list(
            CustomUser.objects.filter(pk__in=admin_user_ids, is_active=True).order_by(
                "last_name", "first_name", "username"
            )
        )

    @classmethod
    def deal_list_viewer_user_ids(cls, deal_list) -> set[int]:
        """指定案件リストで閲覧者以上の有効ユーザー ID 集合（スーパーユーザー含む）を返す。"""
        if deal_list is None:
            return set()
        return cls.access_list_viewer_user_ids(deal_list.access_list_id)

    @classmethod
    def activity_effective_viewer_user_ids(cls, activity) -> set[int]:
        """活動の実効アクセスリストで閲覧者以上の有効ユーザー ID 集合を返す（§4.16）。"""
        if activity is None:
            return set()
        acl = activity.effective_access_list
        if acl is None:
            return set()
        return cls.access_list_viewer_user_ids(acl.pk)

    @classmethod
    def get_activity_effective_acl_admins(cls, activity) -> list[CustomUser]:
        """活動の実効アクセスリストの ACL 管理者一覧を返す（§4.16 依頼案内用）。"""
        if activity is None:
            return []
        acl = activity.effective_access_list
        if acl is None:
            return []
        return cls.get_acl_admins(acl.pk)

    @classmethod
    def deal_list_editor_user_ids(cls, deal_list) -> set[int]:
        """指定案件リストで実効の編集者以上の有効ユーザー ID 集合（スーパーユーザー含む）を返す。"""
        if deal_list is None:
            return set()
        role_user_ids = set(
            AccessListUserRole.objects.filter(
                access_list_id=deal_list.access_list_id,
                role__in=[AclRole.EDITOR, AclRole.ADMIN],
                user__is_active=True,
            ).values_list("user_id", flat=True)
        )
        superuser_ids = set(
            CustomUser.objects.filter(is_active=True, is_superuser=True).values_list("pk", flat=True)
        )
        return role_user_ids | superuser_ids

    @classmethod
    def get_deal_list_acl_admins(cls, deal_list) -> list[CustomUser]:
        """指定案件リストの ACL 管理者（有効ユーザー）の一覧を返す（§4.16 依頼案内用）。"""
        if deal_list is None:
            return []
        return cls.get_acl_admins(deal_list.access_list_id)

    @classmethod
    def can_edit_person(cls, user, person) -> bool:
        """データレベル権限として Person 本体を編集できるか判定する（§6.2 / 機能権限は呼び出し側で AND）。"""
        if not cls._is_active_authenticated(user) or person is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if getattr(person, "person_list_id", None) is None:
            return False
        role = cls._get_user_acl_role(user, person.person_list.access_list_id)
        if role == AclRole.ADMIN:
            return True
        if role == AclRole.EDITOR:
            return person.person_list.edit_scope == "all_editors"
        return False

    @classmethod
    def can_delete_person_or_contact(cls, user, person) -> bool:
        """データレベル権限として Person・Contact・コンタクト付き名刺を削除できるか判定する（§4.15）。"""
        if not cls._is_active_authenticated(user) or person is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if getattr(person, "person_list_id", None) is None:
            return False
        return (
            cls._get_user_acl_role(user, person.person_list.access_list_id)
            == AclRole.ADMIN
        )

    @classmethod
    def can_edit_contact(cls, user, contact) -> bool:
        """データレベル権限として単一 Contact を編集できるか判定する（§6.2 / §8.3.4 作成者特例）。"""
        if not cls._is_active_authenticated(user) or contact is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if contact.created_by_id == user.pk:
            return True
        if contact.person_id is None:
            return False
        return cls.can_edit_person(user, contact.person)

    @classmethod
    def can_merge_person_acl(cls, user, person_a, person_b) -> bool:
        """両方のパーソンリストで編集者以上か判定する（§10.3 マージ実行データ権限）。"""
        if not cls._is_active_authenticated(user) or person_a is None or person_b is None:
            return False
        if getattr(user, "is_superuser", False):
            return True
        if (
            getattr(person_a, "person_list_id", None) is None
            or getattr(person_b, "person_list_id", None) is None
        ):
            return False
        allowed = (AclRole.EDITOR, AclRole.ADMIN)
        role_a = cls._get_user_acl_role(user, person_a.person_list.access_list_id)
        if role_a not in allowed:
            return False
        if person_a.person_list_id == person_b.person_list_id:
            return True
        role_b = cls._get_user_acl_role(user, person_b.person_list.access_list_id)
        return role_b in allowed

    @classmethod
    def can_reassign_deal_list(cls, user, deal) -> bool:
        """案件の所属案件リストを付け替えできるか判定する（§4.5 / §4.10：change_deallist AND 付け替え元ACL管理者、アーカイブ不可）。"""
        if (
            not cls._is_active_authenticated(user)
            or deal is None
            or getattr(deal, "is_archived", False)
        ):
            return False
        if getattr(user, "is_superuser", False):
            return True
        if (
            not user.has_perm("deals.change_deallist")
            or getattr(deal, "deal_list_id", None) is None
        ):
            return False
        return deal.deal_list.access_list_id in set(cls.administrable_access_list_ids(user))

    @classmethod
    def can_reassign_person_list(cls, user, person) -> bool:
        """パーソンの所属パーソンリストを付け替えできるか判定する（§4.6 / §4.10：change_personlist AND 付け替え元ACL管理者、activeのみ）。"""
        if not cls._is_active_authenticated(user) or person is None:
            return False
        if getattr(person, "status", None) != "active":
            return False
        if getattr(user, "is_superuser", False):
            return True
        if (
            not user.has_perm("persons.change_personlist")
            or getattr(person, "person_list_id", None) is None
        ):
            return False
        return person.person_list.access_list_id in set(cls.administrable_access_list_ids(user))

    @classmethod
    def compute_person_list_transfer_diff(
        cls,
        *,
        source_person_list,
        dest_person_list,
        operator_user=None,
    ) -> dict:
        """連絡先が source_person_list から dest_person_list へ移る際のデータ閲覧範囲の差分を算出する（§10.1 / §4.12.4）。

        スーパーユーザーおよび操作実行者本人（operator_user）は一覧から除外する。
        Contact.created_by 特例で見え続ける人も別経路のため対象外（画面注記で案内）。
        """
        if (
            source_person_list is None
            or dest_person_list is None
            or source_person_list.pk == dest_person_list.pk
        ):
            return {
                "has_diff": False,
                "gained_viewers": [],
                "lost_viewers": [],
                "role_changes": [],
            }

        operator_pk = (
            getattr(operator_user, "pk", None)
            if operator_user is not None and getattr(operator_user, "is_authenticated", False)
            else None
        )
        base_qs = AccessListUserRole.objects.filter(
            user__is_active=True,
            user__is_superuser=False,
        ).select_related("user", "user__department")
        if operator_pk is not None:
            base_qs = base_qs.exclude(user_id=operator_pk)

        source_map = {
            row.user_id: row
            for row in base_qs.filter(access_list_id=source_person_list.access_list_id)
        }
        dest_map = {
            row.user_id: row
            for row in base_qs.filter(access_list_id=dest_person_list.access_list_id)
        }

        role_labels = dict(AclRole.choices)

        def _row_meta(role_row):
            u = role_row.user
            dept = getattr(u, "department", None)
            return {
                "user": u,
                "display_name": u.display_name,
                "username": u.username,
                "department_name": dept.name if dept is not None else "-",
            }

        gained_viewers = []
        lost_viewers = []
        role_changes = []

        for uid, dest_row in dest_map.items():
            if uid not in source_map:
                info = _row_meta(dest_row)
                info["role"] = dest_row.role
                info["role_label"] = role_labels.get(dest_row.role, dest_row.role)
                info["note"] = ""
                gained_viewers.append(info)
            else:
                src_row = source_map[uid]
                if src_row.role != dest_row.role:
                    info = _row_meta(dest_row)
                    old_label = role_labels.get(src_row.role, src_row.role)
                    new_label = role_labels.get(dest_row.role, dest_row.role)
                    info["old_role"] = src_row.role
                    info["new_role"] = dest_row.role
                    info["old_role_label"] = old_label
                    info["new_role_label"] = new_label
                    info["note"] = f"{old_label} → {new_label}"
                    role_changes.append(info)

        for uid, src_row in source_map.items():
            if uid not in dest_map:
                info = _row_meta(src_row)
                info["role"] = src_row.role
                info["role_label"] = role_labels.get(src_row.role, src_row.role)
                info["note"] = ""
                lost_viewers.append(info)

        sort_key = lambda item: (item["display_name"], item["username"])
        gained_viewers.sort(key=sort_key)
        lost_viewers.sort(key=sort_key)
        role_changes.sort(key=sort_key)

        return {
            "has_diff": True,
            "gained_viewers": gained_viewers,
            "lost_viewers": lost_viewers,
            "role_changes": role_changes,
        }

    @classmethod
    def can_use_access_list_menu(cls, user) -> bool:
        """ACL 管理メニュー・一覧画面に入場可能か判定する。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        if user.has_perm("permissions.add_accesslist") or user.has_perm(
            "permissions.change_accesslist"
        ):
            return True
        return AccessListUserRole.objects.filter(user_id=user.pk).exists()

    @classmethod
    def can_create_access_list(cls, user) -> bool:
        """AccessList を新規作成できるか判定する（permissions.add_accesslist またはスーパーユーザー）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        return bool(
            getattr(user, "is_superuser", False)
            or user.has_perm("permissions.add_accesslist")
        )

    @classmethod
    def can_view_access_list(cls, user, access_list_or_id: AccessList | uuid.UUID | str) -> bool:
        """該当 AccessList（詳細・展開結果）を閲覧できるか判定する（そのACLの閲覧者以上 or スーパーユーザー）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        acl_id = _to_acl_uuid(access_list_or_id)
        return AccessListUserRole.objects.filter(
            access_list_id=acl_id, user_id=user.pk
        ).exists()

    @classmethod
    def can_edit_access_list(cls, user, access_list_or_id: AccessList | uuid.UUID | str) -> bool:
        """該当 AccessList を変更できるか判定する（そのACLの管理者 かつ change_accesslist、またはスーパーユーザー）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        if not user.has_perm("permissions.change_accesslist"):
            return False
        acl_id = _to_acl_uuid(access_list_or_id)
        return AccessListUserRole.objects.filter(
            access_list_id=acl_id, user_id=user.pk, role=AclRole.ADMIN
        ).exists()

    @classmethod
    def can_delete_access_list(cls, user, access_list_or_id: AccessList | uuid.UUID | str) -> bool:
        """該当 AccessList を削除できるか判定する（permissions.delete_accesslist は使わず change_accesslist + 管理者 or スーパーユーザー）。"""
        return cls.can_edit_access_list(user, access_list_or_id)

    @classmethod
    def can_rebuild_access_list(cls, user, access_list_or_id: AccessList | uuid.UUID | str) -> bool:
        """該当 AccessList を手動再計算できるか判定する（そのACLの管理者 or スーパーユーザー）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        acl_id = _to_acl_uuid(access_list_or_id)
        return AccessListUserRole.objects.filter(
            access_list_id=acl_id, user_id=user.pk, role=AclRole.ADMIN
        ).exists()

    @classmethod
    def can_rebuild_all_access_lists(cls, user) -> bool:
        """全 AccessList を手動再計算できるか判定する（スーパーユーザーのみ）。"""
        return bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and getattr(user, "is_active", False)
            and getattr(user, "is_superuser", False)
        )

    # ------------------------------------------------------------------
    # UserGroup の閲覧・作成・変更・メンバー編集・削除の認可（§2.3.2 / §3.4 / §4.4）
    # ------------------------------------------------------------------

    @classmethod
    def accessible_user_group_ids(cls, user) -> set[uuid.UUID]:
        """自分が閲覧できる UserGroup（グループ自身のACLの閲覧者以上、またはスーパーユーザー）の ID 集合を返す。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return set()
        if getattr(user, "is_superuser", False):
            return set(UserGroup.objects.values_list("id", flat=True))
        acl_ids = cls.accessible_access_list_ids(user)
        if not acl_ids:
            return set()
        return set(
            UserGroup.objects.filter(access_list_id__in=acl_ids).values_list("id", flat=True)
        )

    @classmethod
    def can_use_user_group_menu(cls, user) -> bool:
        """UserGroup 管理メニュー・一覧画面に入場できるか判定する。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False) or user.has_perm("accounts.add_usergroup"):
            return True
        acl_ids = cls.accessible_access_list_ids(user)
        if not acl_ids:
            return False
        return UserGroup.objects.filter(access_list_id__in=acl_ids).exists()

    @classmethod
    def can_create_user_group(cls, user) -> bool:
        """UserGroup を新規作成できるか判定する（accounts.add_usergroup またはスーパーユーザー）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        return bool(
            getattr(user, "is_superuser", False)
            or user.has_perm("accounts.add_usergroup")
        )

    @classmethod
    def can_view_user_group(cls, user, user_group_or_id: UserGroup | uuid.UUID | str) -> bool:
        """該当 UserGroup を閲覧できるか判定する（そのグループの ACL 閲覧者以上またはスーパーユーザー）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        ug = (
            user_group_or_id
            if isinstance(user_group_or_id, UserGroup)
            else UserGroup.objects.filter(pk=_parse_uuid_id(user_group_or_id)).first()
        )
        if ug is None:
            return False
        return cls.can_view_access_list(user, ug.access_list_id)

    @classmethod
    def can_manage_user_group(cls, user, user_group_or_id: UserGroup | uuid.UUID | str) -> bool:
        """該当 UserGroup を変更・メンバー編集・削除できるか判定する（そのグループの ACL 管理者またはスーパーユーザー。機能権限不要）。"""
        if user is None or not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", False):
            return False
        if getattr(user, "is_superuser", False):
            return True
        ug = (
            user_group_or_id
            if isinstance(user_group_or_id, UserGroup)
            else UserGroup.objects.filter(pk=_parse_uuid_id(user_group_or_id)).first()
        )
        if ug is None:
            return False
        return AccessListUserRole.objects.filter(
            access_list_id=ug.access_list_id,
            user_id=user.pk,
            role=AclRole.ADMIN,
        ).exists()

    @classmethod
    def get_user_group_acl_usage(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        *,
        viewer: CustomUser | None = None,
    ) -> dict:
        """UserGroup が使われている ACL 一覧と権限レベルを集計する（§2.3.2 / §4.4 / 閲覧不可は件数のみ）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        if ug_id is None:
            return {
                "total_count": 0,
                "visible_usages": [],
                "hidden_count": 0,
                "used_as_admin": False,
                "has_unset_in_visible": False,
                "has_unset_anywhere": False,
                "all_usages_for_log": [],
            }

        ug_ct = ContentType.objects.get_for_model(UserGroup)
        entries = list(
            ACLEntry.objects.filter(
                is_all_users=False,
                target_content_type=ug_ct,
                target_object_id=str(ug_id),
            )
            .select_related("access_list")
            .order_by("access_list__name", "order")
        )
        accessible_ids = cls.accessible_access_list_ids(viewer) if viewer is not None else set()

        seen_acl_ids: set[uuid.UUID] = set()
        visible_usages: list[dict] = []
        hidden_count = 0
        used_as_admin = False
        has_unset_in_visible = False
        has_unset_anywhere = False
        all_usages_for_log: list[dict] = []

        for entry in entries:
            acl = entry.access_list
            if acl.pk in seen_acl_ids:
                continue
            seen_acl_ids.add(acl.pk)
            if entry.permission_level == AclPermissionLevel.ADMIN:
                used_as_admin = True
            if entry.permission_level == AclPermissionLevel.UNSET:
                has_unset_anywhere = True

            all_usages_for_log.append(
                {
                    "access_list_id": str(acl.pk),
                    "access_list_name": acl.name,
                    "permission_level": entry.permission_level,
                }
            )
            if acl.pk in accessible_ids:
                if entry.permission_level == AclPermissionLevel.UNSET:
                    has_unset_in_visible = True
                visible_usages.append(
                    {
                        "access_list": acl,
                        "permission_level": entry.permission_level,
                        "level_label": entry.get_permission_level_display(),
                    }
                )
            else:
                hidden_count += 1

        return {
            "total_count": len(seen_acl_ids),
            "visible_usages": visible_usages,
            "hidden_count": hidden_count,
            "used_as_admin": used_as_admin,
            "has_unset_in_visible": has_unset_in_visible,
            "has_unset_anywhere": has_unset_anywhere,
            "all_usages_for_log": all_usages_for_log,
        }

    @classmethod
    def find_admins_without_change_accesslist(
        cls, user_ids: Iterable[int]
    ) -> list[CustomUser]:
        """実効管理者 ID 集合のうち permissions.change_accesslist を持たない有効ユーザーを返す（§4.2.1）。"""
        ids = {uid for uid in user_ids if uid is not None}
        if not ids:
            return []
        users = (
            CustomUser.objects.filter(pk__in=ids, is_active=True)
            .prefetch_related("groups__permissions", "user_permissions")
            .order_by("username")
        )
        return [
            u
            for u in users
            if not u.is_superuser and not u.has_perm("permissions.change_accesslist")
        ]

    @classmethod
    def find_admins_without_change_accesslist_for_entries(
        cls, entries: Iterable[ACLEntry]
    ) -> list[CustomUser]:
        """未保存を含むエントリ群から実効管理者を展開し、change_accesslist 未所持ユーザーを返す（§4.2.1）。"""
        admin_ids = cls._effective_admin_user_ids(list(entries))
        return cls.find_admins_without_change_accesslist(admin_ids)

    @staticmethod
    def _target_content_types() -> dict[str, ContentType]:
        cts = ContentType.objects.get_for_models(CustomUser, Department, UserGroup)
        return {
            "user": cts[CustomUser],
            "department": cts[Department],
            "user_group": cts[UserGroup],
        }

    @classmethod
    def get_acl_ids_for_user(cls, user_or_id: CustomUser | int | str) -> set[uuid.UUID]:
        """特定ユーザーが直接対象として指定されている AccessList ID の集合を返す（§6.2）。"""
        uid = user_or_id.pk if isinstance(user_or_id, CustomUser) else _parse_int_id(user_or_id)
        if uid is None:
            return set()
        user_ct = ContentType.objects.get_for_model(CustomUser)
        return set(
            ACLEntry.objects.filter(
                is_all_users=False,
                target_content_type=user_ct,
                target_object_id=str(uid),
            ).values_list("access_list_id", flat=True)
        )

    @classmethod
    def get_acl_ids_for_department(
        cls,
        department_or_id: Department | int | str,
        *,
        dept_tree: tuple[dict[int, int | None], dict[int, list[int]]] | None = None,
    ) -> set[uuid.UUID]:
        """指定 Department 自身またはその祖先を対象とする AccessList ID の集合を返す（§6.2）。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        if dept_id is None:
            return set()

        parent_by_id, _ = dept_tree if dept_tree is not None else _load_department_tree()
        ancestor_and_self_ids = _collect_ancestor_and_self_dept_ids(dept_id, parent_by_id)
        str_ids = [str(pk) for pk in ancestor_and_self_ids]
        dept_ct = ContentType.objects.get_for_model(Department)
        return set(
            ACLEntry.objects.filter(
                is_all_users=False,
                target_content_type=dept_ct,
                target_object_id__in=str_ids,
            ).values_list("access_list_id", flat=True)
        )

    @classmethod
    def get_acl_ids_for_user_group(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
    ) -> set[uuid.UUID]:
        """指定 UserGroup を対象とする AccessList ID の集合を返す（§6.2）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        if ug_id is None:
            return set()
        ug_ct = ContentType.objects.get_for_model(UserGroup)
        return set(
            ACLEntry.objects.filter(
                is_all_users=False,
                target_content_type=ug_ct,
                target_object_id=str(ug_id),
            ).values_list("access_list_id", flat=True)
        )

    @classmethod
    def get_acl_ids_for_all_users(cls) -> set[uuid.UUID]:
        """「全ユーザー」の行を持つ AccessList ID の集合を返す（§6.2）。"""
        return set(
            ACLEntry.objects.filter(is_all_users=True).values_list(
                "access_list_id", flat=True
            )
        )

    @classmethod
    def get_acl_ids_for_user_status_change(cls, user: CustomUser) -> set[uuid.UUID]:
        """ユーザーの有効化・無効化・新規作成で影響する全 AccessList ID の集合を返す（§6.2）。"""
        target_acl_ids = set(cls.get_acl_ids_for_user(user))
        if user.department_id is not None:
            target_acl_ids.update(cls.get_acl_ids_for_department(user.department_id))
        for ug_id in user.user_groups.values_list("id", flat=True):
            target_acl_ids.update(cls.get_acl_ids_for_user_group(ug_id))
        target_acl_ids.update(cls.get_acl_ids_for_all_users())
        return target_acl_ids

    @classmethod
    def rebuild_for_access_list(cls, access_list: AccessList) -> None:
        """指定 AccessList の AccessListUserRole を全再計算する（§4.3 / §5.1 / §6.5）。"""
        cls.rebuild_for_access_list_id(access_list.pk)

    @classmethod
    def rebuild_for_access_list_id(
        cls,
        access_list_id: AccessList | uuid.UUID | str,
        *,
        dept_tree: tuple[dict[int, int | None], dict[int, list[int]]] | None = None,
    ) -> None:
        """ID 指定で 1 つの AccessList を 1 transaction 内でロック・再計算する（§6.5）。"""
        acl_uuid = _to_acl_uuid(access_list_id)

        with transaction.atomic():
            # ACL 本体の行だけをロックし、ロック取得後に最新データを読み直す（§6.5）
            acl = (
                AccessList.objects.select_for_update(of=("self",))
                .filter(pk=acl_uuid)
                .first()
            )
            if acl is None:
                return

            entries = list(
                ACLEntry.objects.filter(access_list_id=acl.pk).order_by(
                    "order", "created_at", "id"
                )
            )
            cts = cls._target_content_types()
            resolved_levels = cls._evaluate_entries_roles(
                entries,
                cts=cts,
                dept_tree=dept_tree,
            )

            # 「未設定」は行を作らない（§4.2 / §5.1）。全削除 → 全挿入（§4.3）
            to_insert = [
                AccessListUserRole(
                    access_list=acl,
                    user_id=uid,
                    role=level,
                )
                for uid, level in resolved_levels.items()
                if level != AclPermissionLevel.UNSET and level in _VALID_ROLE_VALUES
            ]

            AccessListUserRole.objects.filter(access_list_id=acl.pk).delete()
            if to_insert:
                AccessListUserRole.objects.bulk_create(to_insert)

    @classmethod
    def _evaluate_entries_roles(
        cls,
        entries: Iterable[ACLEntry],
        *,
        cts: dict[str, ContentType] | None = None,
        dept_tree: tuple[dict[int, int | None], dict[int, list[int]]] | None = None,
        active_users_override: list[tuple[int, int | None]] | None = None,
        ug_members_override: dict[uuid.UUID, list[int]] | None = None,
    ) -> dict[int, str]:
        """エントリ列からユーザーごとの確定権限レベル辞書を評価する純・準評価エンジン（§5.1）。"""
        entry_list = list(entries)
        resolved_cts = cts if cts is not None else cls._target_content_types()
        user_ct_id = resolved_cts["user"].pk
        dept_ct_id = resolved_cts["department"].pk
        ug_ct_id = resolved_cts["user_group"].pk

        # 有効ユーザーと所属部署（無効ユーザー除外）
        active_user_ids: set[int] = set()
        ordered_active_user_ids: list[int] = []
        users_by_dept_id: dict[int, list[int]] = {}
        user_rows = (
            active_users_override
            if active_users_override is not None
            else CustomUser.objects.filter(is_active=True).values_list("id", "department_id")
        )
        for uid, dept_id in user_rows:
            active_user_ids.add(uid)
            ordered_active_user_ids.append(uid)
            if dept_id is not None:
                users_by_dept_id.setdefault(dept_id, []).append(uid)

        has_dept_entry = any(
            not e.is_all_users and e.target_content_type_id == dept_ct_id
            for e in entry_list
        )
        parent_by_id: dict[int, int | None] = {}
        children_by_parent: dict[int, list[int]] = {}
        if has_dept_entry:
            parent_by_id, children_by_parent = (
                dept_tree if dept_tree is not None else _load_department_tree()
            )

        ug_uuids = []
        for e in entry_list:
            if not e.is_all_users and e.target_content_type_id == ug_ct_id:
                parsed_ug = _parse_uuid_id(e.target_object_id)
                if parsed_ug is not None:
                    ug_uuids.append(parsed_ug)

        members_by_ug_id: dict[uuid.UUID, list[int]] = {}
        if ug_uuids:
            if ug_members_override is not None:
                for ug_id in ug_uuids:
                    members_by_ug_id[ug_id] = [
                        uid
                        for uid in ug_members_override.get(ug_id, ())
                        if uid in active_user_ids
                    ]
            else:
                through_model = UserGroup.members.through
                for ug_id, member_uid in through_model.objects.filter(
                    usergroup_id__in=ug_uuids,
                    customuser__is_active=True,
                ).values_list("usergroup_id", "customuser_id"):
                    members_by_ug_id.setdefault(ug_id, []).append(member_uid)

        resolved_levels: dict[int, str] = {}
        for entry in entry_list:
            if entry.is_all_users:
                target_uids: Iterable[int] = ordered_active_user_ids
            elif entry.target_content_type_id == user_ct_id:
                parsed_uid = _parse_int_id(entry.target_object_id)
                if parsed_uid is not None and parsed_uid in active_user_ids:
                    target_uids = (parsed_uid,)
                else:
                    target_uids = ()
            elif entry.target_content_type_id == dept_ct_id:
                parsed_dept_id = _parse_int_id(entry.target_object_id)
                if parsed_dept_id is None:
                    target_uids = ()
                else:
                    dept_ids = _collect_descendant_dept_ids(
                        parsed_dept_id,
                        parent_by_id,
                        children_by_parent,
                    )
                    uids_from_dept: list[int] = []
                    for d_id in dept_ids:
                        uids_from_dept.extend(users_by_dept_id.get(d_id, ()))
                    target_uids = uids_from_dept
            elif entry.target_content_type_id == ug_ct_id:
                parsed_ug = _parse_uuid_id(entry.target_object_id)
                if parsed_ug is None:
                    target_uids = ()
                else:
                    target_uids = members_by_ug_id.get(parsed_ug, ())
            else:
                target_uids = ()

            for uid in target_uids:
                if uid not in resolved_levels:
                    resolved_levels[uid] = entry.permission_level

        return resolved_levels

    @classmethod
    def _effective_admin_user_ids(
        cls,
        entries: Iterable[ACLEntry],
        *,
        cts: dict[str, ContentType] | None = None,
        dept_tree: tuple[dict[int, int | None], dict[int, list[int]]] | None = None,
        active_users_override: list[tuple[int, int | None]] | None = None,
        ug_members_override: dict[uuid.UUID, list[int]] | None = None,
    ) -> set[int]:
        resolved = cls._evaluate_entries_roles(
            entries,
            cts=cts,
            dept_tree=dept_tree,
            active_users_override=active_users_override,
            ug_members_override=ug_members_override,
        )
        return {
            uid
            for uid, level in resolved.items()
            if level == AclRole.ADMIN.value
        }

    @classmethod
    def _entry_sort_key(cls, entry: ACLEntry, seq: int) -> tuple:
        created = getattr(entry, "created_at", None) or datetime.max.replace(tzinfo=timezone.get_current_timezone())
        eid = str(getattr(entry, "id", None) or uuid.UUID(int=0))
        return (int(entry.order), created, seq, eid)

    @classmethod
    def _coerce_entry_objects(
        cls,
        access_list: AccessList | None,
        entries_specs: Iterable[ACLEntry | dict],
    ) -> list[ACLEntry]:
        result: list[ACLEntry] = []
        for spec in entries_specs:
            if isinstance(spec, ACLEntry):
                obj = ACLEntry(
                    id=spec.id or uuid.uuid4(),
                    access_list=access_list,
                    order=spec.order,
                    permission_level=spec.permission_level,
                    is_all_users=spec.is_all_users,
                    target_content_type=spec.target_content_type,
                    target_object_id=spec.target_object_id or "",
                )
                if spec.created_at is not None:
                    obj.created_at = spec.created_at
                result.append(obj)
                continue

            if not isinstance(spec, dict):
                raise ValidationError("エントリの形式が不正です。")

            is_all_users = bool(spec.get("is_all_users", False))
            target = spec.get("target")
            target_ct = spec.get("target_content_type")
            target_oid = spec.get("target_object_id", "")

            if target is not None and not is_all_users:
                target_ct = ContentType.objects.get_for_model(target.__class__)
                target_oid = str(target.pk)

            result.append(
                ACLEntry(
                    access_list=access_list,
                    order=spec["order"],
                    permission_level=spec["permission_level"],
                    is_all_users=is_all_users,
                    target_content_type=None if is_all_users else target_ct,
                    target_object_id="" if is_all_users else str(target_oid or ""),
                )
            )
        return result

    @classmethod
    def manual_rebuild_access_list(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> None:
        """単一 AccessList を手動で再計算し、成否とも ActionLog に記録する（§6.5）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_rebuild_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを再計算する権限がありません。")

        acl = AccessList.objects.get(pk=acl_uuid)
        from actionlogs.models import ActionLog

        try:
            with transaction.atomic():
                cls.rebuild_for_access_list_id(acl.pk)
        except Exception as exc:
            ActionLog.record(
                user=operator,
                action="acl_manual_rebuild",
                content_object=acl,
                object_repr=acl.name,
                data={
                    "scope": "single",
                    "access_list_id": str(acl.pk),
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                note=f"アクセスリスト「{acl.name}」の手動再計算に失敗しました",
            )
            raise

        ActionLog.record(
            user=operator,
            action="acl_manual_rebuild",
            content_object=acl,
            object_repr=acl.name,
            data={
                "scope": "single",
                "access_list_id": str(acl.pk),
                "status": "success",
            },
            note=f"アクセスリスト「{acl.name}」を手動で再計算しました",
        )

    @classmethod
    def manual_rebuild_all_access_lists(
        cls,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> RebuildAllResult:
        """全 AccessList を手動で再計算し、結果を ActionLog に記録する（§6.5・スーパーユーザー専用）。"""
        if enforce_permissions and not cls.can_rebuild_all_access_lists(operator):
            raise PermissionDenied("全アクセスリストを手動再計算する権限がありません。")

        from actionlogs.models import ActionLog

        result = cls.rebuild_all_access_lists()
        status_str = "failed" if result.failed else "success"
        ActionLog.record(
            user=operator,
            action="acl_manual_rebuild",
            content_object=None,
            object_repr="all_access_lists",
            data={
                "scope": "all",
                "total": result.total,
                "succeeded_count": result.succeeded_count,
                "failed": result.failed,
                "status": status_str,
            },
            note=(
                f"全アクセスリスト手動再計算: 成功={result.succeeded_count}/{result.total}件, "
                f"失敗={len(result.failed)}件"
            ),
        )
        return result

    @classmethod
    def validate_single_entry_fields(cls, entry: ACLEntry) -> None:
        """1 行の ACLEntry の項目整合性を検証する（§4.2）。"""
        if entry.order is None or int(entry.order) < 0:
            raise ValidationError("並び順には 0 以上の整数を指定してください。")
        if entry.permission_level not in {choice.value for choice in AclPermissionLevel}:
            raise ValidationError("権限レベルの値が不正です。")
        raw_oid = "" if entry.target_object_id is None else str(entry.target_object_id)
        if entry.is_all_users:
            if entry.target_content_type_id is not None or raw_oid != "":
                raise ValidationError(
                    "「全ユーザー」の行では対象種別と対象IDを空にしてください。"
                )
            if entry.permission_level == AclPermissionLevel.ADMIN:
                raise ValidationError(
                    "「全ユーザー」の行では権限レベルに管理者を選べません。"
                )
        else:
            clean_oid = raw_oid.strip()
            if entry.target_content_type_id is None or not clean_oid:
                raise ValidationError(
                    "「全ユーザー」以外では対象種別と対象IDの両方を指定してください。"
                )
            entry.target_object_id = clean_oid
            ct = entry.target_content_type
            if (ct.app_label, ct.model) not in ALLOWED_ACL_TARGET_MODELS:
                raise ValidationError(
                    "対象の種類はユーザー、部署、UserGroup のいずれかを指定してください。"
                )

    @classmethod
    def validate_entries_structure(
        cls,
        entries: Iterable[ACLEntry],
        *,
        created_by: CustomUser | None = None,
        require_creator_first: bool = False,
        user_group_ids_using_this_acl: Iterable[uuid.UUID] = (),
        cts: dict[str, ContentType] | None = None,
        dept_tree: tuple[dict[int, int | None], dict[int, list[int]]] | None = None,
        active_users_override: list[tuple[int, int | None]] | None = None,
        ug_members_override: dict[uuid.UUID, list[int]] | None = None,
    ) -> set[int]:
        """ACL エントリ全体の業務ルール（§4.2.1 / §4.4）を検証し、実効管理者ID集合を返す。"""
        raw_list = list(entries)
        if not raw_list:
            raise ValidationError("空のアクセスリストは保存できません（1行以上必要です）。")

        seen_all_users = False
        seen_orders: set[int] = set()
        seen_targets: set[tuple[int, str]] = set()
        for entry in raw_list:
            cls.validate_single_entry_fields(entry)
            if entry.order in seen_orders:
                raise ValidationError(
                    f"並び順 {entry.order} が重複しています（同順位は指定できません）。"
                )
            seen_orders.add(entry.order)
            if entry.is_all_users:
                if seen_all_users:
                    raise ValidationError("「全ユーザー」の行は 1 つのアクセスリストに 1 行までです。")
                seen_all_users = True
            else:
                key = (entry.target_content_type_id, entry.target_object_id)
                if key in seen_targets:
                    raise ValidationError("同じ対象を重複して登録することはできません。")
                seen_targets.add(key)

        sorted_entries = [
            e
            for _, e in sorted(
                enumerate(raw_list),
                key=lambda pair: cls._entry_sort_key(pair[1], pair[0]),
            )
        ]

        # 管理者の行を先頭にまとめる（§4.2.1）
        if sorted_entries[0].permission_level != AclPermissionLevel.ADMIN:
            raise ValidationError(
                "管理者の行を先頭にまとめてください（1行目は管理者である必要があります）。"
            )
        seen_non_admin = False
        max_admin_order: int | None = None
        min_non_admin_order: int | None = None
        for entry in sorted_entries:
            is_admin = entry.permission_level == AclPermissionLevel.ADMIN
            if is_admin:
                if seen_non_admin:
                    raise ValidationError(
                        "管理者の行を先頭にまとめてください（編集者・閲覧者・未設定より後ろに置けません）。"
                    )
                max_admin_order = (
                    entry.order if max_admin_order is None else max(max_admin_order, entry.order)
                )
            else:
                seen_non_admin = True
                min_non_admin_order = (
                    entry.order
                    if min_non_admin_order is None
                    else min(min_non_admin_order, entry.order)
                )
        if (
            max_admin_order is not None
            and min_non_admin_order is not None
            and max_admin_order >= min_non_admin_order
        ):
            raise ValidationError(
                "管理者の行と他の権限レベルの行に同じ並び順は指定できません（管理者を先頭にしてください）。"
            )

        resolved_cts = cts if cts is not None else cls._target_content_types()
        if require_creator_first:
            if created_by is None:
                raise ValidationError("作成者が指定されていません。")
            first = sorted_entries[0]
            user_ct_id = resolved_cts["user"].pk
            if (
                first.is_all_users
                or first.target_content_type_id != user_ct_id
                or first.target_object_id != str(created_by.pk)
                or first.permission_level != AclPermissionLevel.ADMIN
            ):
                raise ValidationError("作成時は作成者を 1 行目の管理者として設定してください。")

        effective_admins = cls._effective_admin_user_ids(
            sorted_entries,
            cts=resolved_cts,
            dept_tree=dept_tree,
            active_users_override=active_users_override,
            ug_members_override=ug_members_override,
        )
        if not effective_admins:
            raise ValidationError(
                "実効の管理者が 1 人以上必要です（空の部署やメンバーが 0 人のグループだけでは管理者にできません）。"
            )

        # UserGroup 自身の ACL では、そのグループ自身を除く管理者が 1 人以上必須（§4.2.1 / §4.4）
        ug_ct_id = resolved_cts["user_group"].pk
        for ug_id in user_group_ids_using_this_acl:
            ug_str = str(ug_id)
            other_entries = [
                e
                for e in sorted_entries
                if not (
                    not e.is_all_users
                    and e.target_content_type_id == ug_ct_id
                    and e.target_object_id == ug_str
                )
            ]
            external_admins = cls._effective_admin_user_ids(
                other_entries,
                cts=resolved_cts,
                dept_tree=dept_tree,
                active_users_override=active_users_override,
                ug_members_override=ug_members_override,
            )
            if not external_admins:
                raise ValidationError(
                    "ユーザーグループ自身のアクセスリストには、そのグループ以外の管理者が 1 人以上残る必要があります。"
                )

        return effective_admins

    # ------------------------------------------------------------------
    # ACL / ACLEntry 保存・削除サービス（§4.2.1）
    # ------------------------------------------------------------------

    @classmethod
    def create_access_list(
        cls,
        *,
        name: str,
        created_by: CustomUser,
        description: str = "",
        entries: Iterable[ACLEntry | dict] | None = None,
        enforce_permissions: bool = False,
        template_code: str | None = None,
    ) -> AccessListSaveResult:
        """新規 AccessList と初期エントリを同一トランザクションで検証・保存する（§4.2.1）。"""
        if enforce_permissions and not cls.can_create_access_list(created_by):
            raise PermissionDenied("アクセスリストを作成する権限がありません。")

        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("アクセスリスト名を入力してください。")

        with transaction.atomic():
            acl = AccessList.objects.create(
                name=clean_name,
                description=description or "",
                created_by=created_by,
            )
            locked_acl = AccessList.objects.select_for_update(of=("self",)).get(pk=acl.pk)
            if entries is None:
                entry_specs: Iterable[ACLEntry | dict] = [
                    {
                        "order": 1,
                        "permission_level": AclPermissionLevel.ADMIN,
                        "target": created_by,
                    }
                ]
            else:
                entry_specs = list(entries)

            coerced = cls._coerce_entry_objects(locked_acl, entry_specs)
            after_admins = cls.validate_entries_structure(
                coerced,
                created_by=created_by,
                require_creator_first=True,
            )

            with cls.defer_rebuild(non_blocking=False):
                created_entries = []
                for entry in coerced:
                    entry.access_list = locked_acl
                    entry.save()
                    created_entries.append(entry)
                cls.handle_signal_acl_ids([locked_acl.pk])

            if enforce_permissions:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=created_by,
                    action="access_list_created",
                    content_object=locked_acl,
                    object_repr=locked_acl.name,
                    data={
                        "access_list_id": str(locked_acl.pk),
                        "name": locked_acl.name,
                        "entry_count": len(created_entries),
                        "template": template_code or "none",
                    },
                    note=f"アクセスリスト「{locked_acl.name}」を作成しました",
                )

            is_op_admin = created_by.pk in after_admins
            return AccessListSaveResult(
                access_list=locked_acl,
                entries=created_entries,
                was_operator_admin=False,
                is_operator_admin=is_op_admin,
                operator_lost_admin=False,
            )

    @classmethod
    def create_access_list_from_template(
        cls,
        *,
        name: str,
        description: str = "",
        created_by: CustomUser,
        template_code: str = "none",
        department: Department | None = None,
        company_edit_group: UserGroup | None = None,
        company_view_group: UserGroup | None = None,
        enforce_permissions: bool = True,
    ) -> AccessListSaveResult:
        """ひな形（§5.4 (a)(b)(c) / なし）および全社グループ指定から AccessList を作成する。"""
        if enforce_permissions and not cls.can_create_access_list(created_by):
            raise PermissionDenied("アクセスリストを作成する権限がありません。")

        code = (template_code or "none").strip().lower()
        if code not in ("none", "a", "b", "c"):
            raise ValidationError("不正なひな形が指定されました。")
        if code in ("a", "c") and department is None:
            raise ValidationError("このひな形では「自部署」を選択してください。")
        if (
            company_edit_group is not None
            and company_view_group is not None
            and company_edit_group.pk == company_view_group.pk
        ):
            raise ValidationError(
                "全社グループ（編集者）と全社グループ（閲覧者）に同じグループは指定できません。"
            )

        entry_specs: list[dict] = []
        next_order = 1

        # 1. 作成者本人は必ず 1 行目の管理者（§4.2.1）
        entry_specs.append(
            {
                "order": next_order,
                "permission_level": AclPermissionLevel.ADMIN,
                "target": created_by,
            }
        )
        next_order += 1

        # 2. 全社編集グループは管理者の行の次（§5.4）
        if company_edit_group is not None:
            entry_specs.append(
                {
                    "order": next_order,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": company_edit_group,
                }
            )
            next_order += 1

        # 3. ひな形ごとの中段行（自部署）
        if code == "a":
            entry_specs.append(
                {
                    "order": next_order,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "target": department,
                }
            )
            next_order += 1
        elif code == "c":
            entry_specs.append(
                {
                    "order": next_order,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": department,
                }
            )
            next_order += 1

        # 4. 全社閲覧グループは末尾（自部署の編集行より後ろ、全社の行の直前）
        if company_view_group is not None:
            entry_specs.append(
                {
                    "order": next_order,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": company_view_group,
                }
            )
            next_order += 1

        # 5. 全ユーザー行は常に一番下（§4.2 / §5.4）
        if code == "a":
            entry_specs.append(
                {
                    "order": next_order,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "is_all_users": True,
                }
            )
        elif code == "b":
            entry_specs.append(
                {
                    "order": next_order,
                    "permission_level": AclPermissionLevel.EDITOR,
                    "is_all_users": True,
                }
            )

        return cls.create_access_list(
            name=name,
            description=description,
            created_by=created_by,
            entries=entry_specs,
            enforce_permissions=enforce_permissions,
            template_code=code,
        )

    @classmethod
    def update_access_list_metadata(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        name: str,
        description: str = "",
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> AccessList:
        """AccessList の名前・説明をロック下で更新し ActionLog に記録する。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_edit_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("アクセスリスト名を入力してください。")

        with transaction.atomic():
            acl = AccessList.objects.select_for_update(of=("self",)).get(pk=acl_uuid)
            acl.name = clean_name
            acl.description = description or ""
            acl.save(update_fields=["name", "description", "updated_at"])

            if operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="access_list_updated",
                    content_object=acl,
                    object_repr=acl.name,
                    data={
                        "access_list_id": str(acl.pk),
                        "operation": "metadata_update",
                        "name": acl.name,
                    },
                    note=f"アクセスリスト「{acl.name}」の基本情報を更新しました",
                )
            return acl

    @classmethod
    def get_access_list_usage(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        viewer: CustomUser | None = None,
    ) -> dict:
        """AccessList を参照している 5 リストの使用先一覧（閲覧不可は件数のみ）を返す（§2.3.1.1 (2)）。"""
        from permissions.list_services import get_access_list_list_usage

        return get_access_list_list_usage(access_list_or_id, viewer=viewer)

    @classmethod
    def record_default_list_rejection(
        cls,
        obj,
        *,
        operator: CustomUser | None,
        attempted_action: str,
    ) -> None:
        """デフォルトリストへの禁止操作（無効化・削除）の拒否記録を ActionLog に残す。"""
        from permissions.list_services import record_default_list_rejection

        record_default_list_rejection(
            obj, operator=operator, attempted_action=attempted_action
        )

    @classmethod
    def delete_access_list(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> None:
        """AccessList を削除する（§3.4 認可・UserGroup / 5リスト PROTECT 確認・ActionLog 記録）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_delete_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを削除する権限がありません。")

        with transaction.atomic():
            acl = AccessList.objects.select_for_update(of=("self",)).get(pk=acl_uuid)
            ug_count = UserGroup.objects.filter(access_list_id=acl.pk).count()
            list_count = cls.get_access_list_usage(acl.pk, viewer=None)["total_count"]
            if ug_count > 0 and list_count > 0:
                raise ValidationError(
                    f"このアクセスリストは {ug_count} 件のユーザーグループおよび {list_count} 件のリストから参照されているため、削除できません。"
                )
            if ug_count > 0:
                raise ValidationError(
                    f"このアクセスリストは {ug_count} 件のユーザーグループから参照されているため、削除できません。"
                )
            if list_count > 0:
                raise ValidationError(
                    f"このアクセスリストは {list_count} 件のリストから参照されているため、削除できません。"
                )

            acl_id_str = str(acl.pk)
            acl_name = acl.name
            try:
                acl.delete()
            except ProtectedError as exc:
                raise ValidationError(
                    "このアクセスリストは他のデータから参照されているため、削除できません。"
                ) from exc

            from actionlogs.models import ActionLog

            ActionLog.record(
                user=operator,
                action="access_list_deleted",
                content_object=None,
                object_repr=acl_name,
                data={
                    "access_list_id": acl_id_str,
                    "name": acl_name,
                },
                note=f"アクセスリスト「{acl_name}」を削除しました",
            )

    @classmethod
    def preview_access_list_save(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        entries: Iterable[ACLEntry | dict],
        *,
        operator: CustomUser | None = None,
    ) -> AccessListPreviewResult:
        """保存前の検証と、操作者が管理者から外れるかの試算を行う（DB 書込なし）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        acl = AccessList.objects.get(pk=acl_uuid)
        existing_entries = list(ACLEntry.objects.filter(access_list_id=acl.pk))
        before_admins = cls._effective_admin_user_ids(existing_entries)
        ug_ids = list(UserGroup.objects.filter(access_list_id=acl.pk).values_list("id", flat=True))
        coerced = cls._coerce_entry_objects(acl, entries)
        after_admins = cls.validate_entries_structure(
            coerced,
            user_group_ids_using_this_acl=ug_ids,
        )
        was_op = bool(operator is not None and operator.pk in before_admins)
        is_op = bool(operator is not None and operator.pk in after_admins)
        return AccessListPreviewResult(
            effective_admin_user_ids=after_admins,
            was_operator_admin=was_op,
            is_operator_admin=is_op,
            operator_lost_admin=was_op and not is_op,
        )

    @classmethod
    def save_access_list(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        name: str | None = None,
        description: str | None = None,
        entries: Iterable[ACLEntry | dict],
        operator: CustomUser | None = None,
        confirm_self_demote: bool = True,
        enforce_permissions: bool = False,
    ) -> AccessListSaveResult:
        """既存 AccessList とエントリ群をロック下で検証・保存・再計算する（§4.2.1）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_edit_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        with transaction.atomic():
            acl = AccessList.objects.select_for_update(of=("self",)).get(pk=acl_uuid)
            existing_entries = list(ACLEntry.objects.filter(access_list_id=acl.pk))
            before_admins = cls._effective_admin_user_ids(existing_entries)
            ug_ids = list(
                UserGroup.objects.filter(access_list_id=acl.pk).values_list("id", flat=True)
            )

            coerced = cls._coerce_entry_objects(acl, entries)
            after_admins = cls.validate_entries_structure(
                coerced,
                user_group_ids_using_this_acl=ug_ids,
            )

            was_op = bool(operator is not None and operator.pk in before_admins)
            is_op = bool(operator is not None and operator.pk in after_admins)
            lost_admin = was_op and not is_op
            if lost_admin and not confirm_self_demote:
                raise SelfAdminLossConfirmationRequired(
                    "操作の結果、あなた自身がこのアクセスリストの管理者でなくなります。確認してください。"
                )

            with cls.defer_rebuild(non_blocking=False):
                update_fields = []
                if name is not None:
                    clean_name = name.strip()
                    if not clean_name:
                        raise ValidationError("アクセスリスト名を入力してください。")
                    acl.name = clean_name
                    update_fields.append("name")
                if description is not None:
                    acl.description = description
                    update_fields.append("description")
                if update_fields:
                    update_fields.append("updated_at")
                    acl.save(update_fields=update_fields)

                ACLEntry.objects.filter(access_list_id=acl.pk).delete()
                saved_entries = []
                for entry in coerced:
                    entry.access_list = acl
                    entry.save()
                    saved_entries.append(entry)
                cls.handle_signal_acl_ids([acl.pk])

            if enforce_permissions and operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="access_list_updated",
                    content_object=acl,
                    object_repr=acl.name,
                    data={
                        "access_list_id": str(acl.pk),
                        "operation": "save_entries",
                        "entry_count": len(saved_entries),
                    },
                    note=f"アクセスリスト「{acl.name}」の行を更新しました",
                )

            return AccessListSaveResult(
                access_list=acl,
                entries=saved_entries,
                was_operator_admin=was_op,
                is_operator_admin=is_op,
                operator_lost_admin=lost_admin,
            )

    @classmethod
    def save_acl_entry(
        cls,
        entry: ACLEntry,
        *,
        operator: CustomUser | None = None,
        confirm_self_demote: bool = True,
        enforce_permissions: bool = False,
    ) -> AccessListSaveResult:
        """単一 ACLEntry の追加・更新をロック下で検証・保存・再計算する（§4.2.1）。"""
        if entry.access_list_id is None:
            raise ValidationError("アクセスリストが指定されていません。")
        if enforce_permissions and not cls.can_edit_access_list(
            operator, entry.access_list_id
        ):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        with transaction.atomic():
            acl = AccessList.objects.select_for_update(of=("self",)).get(
                pk=entry.access_list_id
            )
            existing = list(ACLEntry.objects.filter(access_list_id=acl.pk))
            before_admins = cls._effective_admin_user_ids(existing)
            ug_ids = list(
                UserGroup.objects.filter(access_list_id=acl.pk).values_list("id", flat=True)
            )
            is_new = not any(e.pk == entry.pk for e in existing)
            proposed = [e for e in existing if e.pk != entry.pk] + [entry]
            after_admins = cls.validate_entries_structure(
                proposed,
                user_group_ids_using_this_acl=ug_ids,
            )

            was_op = bool(operator is not None and operator.pk in before_admins)
            is_op = bool(operator is not None and operator.pk in after_admins)
            lost_admin = was_op and not is_op
            if lost_admin and not confirm_self_demote:
                raise SelfAdminLossConfirmationRequired(
                    "操作の結果、あなた自身がこのアクセスリストの管理者でなくなります。確認してください。"
                )

            with cls.defer_rebuild(non_blocking=False):
                entry.save()
                cls.handle_signal_acl_ids([acl.pk])

            if enforce_permissions and operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="access_list_updated",
                    content_object=acl,
                    object_repr=acl.name,
                    data={
                        "access_list_id": str(acl.pk),
                        "operation": "entry_create" if is_new else "entry_update",
                        "entry_id": str(entry.pk),
                        "permission_level": entry.permission_level,
                        "order": entry.order,
                    },
                    note=f"アクセスリスト「{acl.name}」の行を{'追加' if is_new else '更新'}しました",
                )

            return AccessListSaveResult(
                access_list=acl,
                entries=list(ACLEntry.objects.filter(access_list_id=acl.pk)),
                was_operator_admin=was_op,
                is_operator_admin=is_op,
                operator_lost_admin=lost_admin,
            )

    @classmethod
    def delete_acl_entry(
        cls,
        entry_or_id: ACLEntry | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
        confirm_self_demote: bool = True,
        enforce_permissions: bool = False,
    ) -> AccessListSaveResult:
        """単一 ACLEntry の削除をロック下で検証・実行する（最後の管理者の削除は拒否）。"""
        entry_id = entry_or_id.pk if isinstance(entry_or_id, ACLEntry) else _parse_uuid_id(entry_or_id)
        if entry_id is None:
            raise ValidationError("不正な ACLEntry ID です。")

        with transaction.atomic():
            target_entry = ACLEntry.objects.get(pk=entry_id)
            if enforce_permissions and not cls.can_edit_access_list(
                operator, target_entry.access_list_id
            ):
                raise PermissionDenied("このアクセスリストを変更する権限がありません。")
            acl = AccessList.objects.select_for_update(of=("self",)).get(
                pk=target_entry.access_list_id
            )
            existing = list(ACLEntry.objects.filter(access_list_id=acl.pk))
            before_admins = cls._effective_admin_user_ids(existing)
            ug_ids = list(
                UserGroup.objects.filter(access_list_id=acl.pk).values_list("id", flat=True)
            )
            remaining = [e for e in existing if e.pk != target_entry.pk]
            after_admins = cls.validate_entries_structure(
                remaining,
                user_group_ids_using_this_acl=ug_ids,
            )

            was_op = bool(operator is not None and operator.pk in before_admins)
            is_op = bool(operator is not None and operator.pk in after_admins)
            lost_admin = was_op and not is_op
            if lost_admin and not confirm_self_demote:
                raise SelfAdminLossConfirmationRequired(
                    "操作の結果、あなた自身がこのアクセスリストの管理者でなくなります。確認してください。"
                )

            deleted_entry_id = str(target_entry.pk)
            with cls.defer_rebuild(non_blocking=False):
                target_entry.delete()
                cls.handle_signal_acl_ids([acl.pk])

            if enforce_permissions and operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="access_list_updated",
                    content_object=acl,
                    object_repr=acl.name,
                    data={
                        "access_list_id": str(acl.pk),
                        "operation": "entry_delete",
                        "entry_id": deleted_entry_id,
                    },
                    note=f"アクセスリスト「{acl.name}」から行を削除しました",
                )

            return AccessListSaveResult(
                access_list=acl,
                entries=remaining,
                was_operator_admin=was_op,
                is_operator_admin=is_op,
                operator_lost_admin=lost_admin,
            )

    @classmethod
    def _build_reordered_entry_copies(
        cls,
        acl: AccessList,
        existing_entries: list[ACLEntry],
        ordered_entry_ids: Iterable[uuid.UUID | str],
    ) -> list[ACLEntry]:
        parsed_ids: list[uuid.UUID] = []
        for raw in ordered_entry_ids:
            u = _parse_uuid_id(raw)
            if u is None:
                raise ValidationError("並び替え対象の行 ID が不正です。")
            parsed_ids.append(u)

        by_id = {e.pk: e for e in existing_entries}
        if len(parsed_ids) != len(by_id) or set(parsed_ids) != set(by_id.keys()):
            raise ValidationError(
                "行の構成が変更された可能性があります。画面を再読み込みしてやり直してください。"
            )

        copies: list[ACLEntry] = []
        for new_order, eid in enumerate(parsed_ids, start=1):
            src = by_id[eid]
            copies.append(
                ACLEntry(
                    id=src.id,
                    access_list=acl,
                    order=new_order,
                    permission_level=src.permission_level,
                    is_all_users=src.is_all_users,
                    target_content_type_id=src.target_content_type_id,
                    target_object_id=src.target_object_id,
                )
            )
        return copies

    @classmethod
    def preview_reorder_acl_entries(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        ordered_entry_ids: Iterable[uuid.UUID | str],
        *,
        operator: CustomUser | None = None,
    ) -> AccessListPreviewResult:
        """並び替え保存前の業務検証と自己降格有無の試算を行う（DB 書込なし）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        acl = AccessList.objects.get(pk=acl_uuid)
        existing_entries = list(
            ACLEntry.objects.filter(access_list_id=acl.pk).order_by("order", "created_at", "id")
        )
        before_admins = cls._effective_admin_user_ids(existing_entries)
        ug_ids = list(
            UserGroup.objects.filter(access_list_id=acl.pk).values_list("id", flat=True)
        )
        copies = cls._build_reordered_entry_copies(acl, existing_entries, ordered_entry_ids)
        after_admins = cls.validate_entries_structure(
            copies,
            user_group_ids_using_this_acl=ug_ids,
        )
        was_op = bool(operator is not None and operator.pk in before_admins)
        is_op = bool(operator is not None and operator.pk in after_admins)
        return AccessListPreviewResult(
            effective_admin_user_ids=after_admins,
            was_operator_admin=was_op,
            is_operator_admin=is_op,
            operator_lost_admin=was_op and not is_op,
        )

    @classmethod
    def reorder_acl_entries(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        ordered_entry_ids: Iterable[uuid.UUID | str],
        *,
        operator: CustomUser | None = None,
        confirm_self_demote: bool = True,
        enforce_permissions: bool = True,
    ) -> AccessListSaveResult:
        """ACL 行の並び順をロック下で検証・更新・再計算する（§2.3.1 No.9 / §4.2.1）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_edit_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを変更する権限がありません。")

        with transaction.atomic():
            acl = AccessList.objects.select_for_update(of=("self",)).get(pk=acl_uuid)
            existing_entries = list(
                ACLEntry.objects.filter(access_list_id=acl.pk).order_by("order", "created_at", "id")
            )
            before_admins = cls._effective_admin_user_ids(existing_entries)
            ug_ids = list(
                UserGroup.objects.filter(access_list_id=acl.pk).values_list("id", flat=True)
            )
            copies = cls._build_reordered_entry_copies(acl, existing_entries, ordered_entry_ids)
            after_admins = cls.validate_entries_structure(
                copies,
                user_group_ids_using_this_acl=ug_ids,
            )

            was_op = bool(operator is not None and operator.pk in before_admins)
            is_op = bool(operator is not None and operator.pk in after_admins)
            lost_admin = was_op and not is_op
            if lost_admin and not confirm_self_demote:
                raise SelfAdminLossConfirmationRequired(
                    "並び替えの結果、あなた自身がこのアクセスリストの管理者でなくなります。確認してください。"
                )

            order_by_id = {c.pk: c.order for c in copies}
            with cls.defer_rebuild(non_blocking=False):
                for entry in existing_entries:
                    new_order = order_by_id[entry.pk]
                    if entry.order != new_order:
                        entry.order = new_order
                        entry.save(update_fields=["order", "updated_at"])
                cls.handle_signal_acl_ids([acl.pk])

            if enforce_permissions and operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="access_list_updated",
                    content_object=acl,
                    object_repr=acl.name,
                    data={
                        "access_list_id": str(acl.pk),
                        "operation": "entry_reorder",
                        "ordered_entry_ids": [str(c.pk) for c in copies],
                    },
                    note=f"アクセスリスト「{acl.name}」の並び順を変更しました",
                )

            updated_entries = list(
                ACLEntry.objects.filter(access_list_id=acl.pk).order_by("order", "created_at", "id")
            )
            return AccessListSaveResult(
                access_list=acl,
                entries=updated_entries,
                was_operator_admin=was_op,
                is_operator_admin=is_op,
                operator_lost_admin=lost_admin,
            )

    # ------------------------------------------------------------------
    # 最後の管理者保護・部署変更試算・削除拒否（§4.2.1 / §4.4 / §4.19）
    # ------------------------------------------------------------------

    @classmethod
    def _format_zero_admin_error(
        cls,
        action_label: str,
        zero_acls: list[AccessList],
        *,
        operator: CustomUser | None = None,
    ) -> str:
        if operator is None:
            names = "、".join(acl.name for acl in zero_acls)
            return (
                f"{action_label}できません。次のアクセスリストの実効管理者が 0 人になります: {names}"
            )

        if operator.is_superuser:
            viewable_names = [acl.name for acl in zero_acls]
            hidden_count = 0
        else:
            viewable_ids = set(
                AccessListUserRole.objects.filter(
                    user=operator,
                    access_list_id__in=[acl.pk for acl in zero_acls],
                ).values_list("access_list_id", flat=True)
            )
            viewable_names = [acl.name for acl in zero_acls if acl.pk in viewable_ids]
            hidden_count = len(zero_acls) - len(viewable_names)

        parts = list(viewable_names)
        if hidden_count > 0:
            parts.append(f"閲覧権限のないACL {hidden_count}件")
        detail = "、".join(parts)
        return (
            f"{action_label}できません。次のアクセスリストの実効管理者が 0 人になります: {detail}"
        )

    @classmethod
    def _check_zero_admin_after_simulation(
        cls,
        candidate_acl_ids: Iterable[uuid.UUID],
        *,
        action_label: str,
        operator: CustomUser | None = None,
        dept_tree_after: tuple[dict[int, int | None], dict[int, list[int]]] | None = None,
        active_users_after: list[tuple[int, int | None]] | None = None,
        ug_members_after: dict[uuid.UUID, list[int]] | None = None,
    ) -> None:
        """候補 ACL を ID 昇順でロックし、変更前後で実効管理者が 0 人になる ACL があれば拒否する。"""
        sorted_ids = sorted(set(candidate_acl_ids))
        if not sorted_ids:
            return

        with transaction.atomic():
            locked_acls = list(
                AccessList.objects.select_for_update(of=("self",))
                .filter(pk__in=sorted_ids)
                .order_by("id")
            )
            if not locked_acls:
                return

            cts = cls._target_content_types()
            dept_tree_before = _load_department_tree()
            active_users_before = list(
                CustomUser.objects.filter(is_active=True).values_list("id", "department_id")
            )

            eff_dept_after = dept_tree_after if dept_tree_after is not None else dept_tree_before
            eff_users_after = (
                active_users_after if active_users_after is not None else active_users_before
            )

            ug_ids_by_acl: dict[uuid.UUID, list[uuid.UUID]] = {}
            for ug_id, acl_id in UserGroup.objects.filter(
                access_list_id__in=[a.pk for a in locked_acls]
            ).values_list("id", "access_list_id"):
                ug_ids_by_acl.setdefault(acl_id, []).append(ug_id)

            ug_ct_id = cts["user_group"].pk
            zero_acls: list[AccessList] = []

            for acl in locked_acls:
                entries = list(
                    ACLEntry.objects.filter(access_list_id=acl.pk).order_by(
                        "order", "created_at", "id"
                    )
                )
                if not entries:
                    continue
                before_admins = cls._effective_admin_user_ids(
                    entries,
                    cts=cts,
                    dept_tree=dept_tree_before,
                    active_users_override=active_users_before,
                )
                after_admins = cls._effective_admin_user_ids(
                    entries,
                    cts=cts,
                    dept_tree=eff_dept_after,
                    active_users_override=eff_users_after,
                    ug_members_override=ug_members_after,
                )
                if before_admins and not after_admins:
                    zero_acls.append(acl)
                    continue

                # UserGroup 自身の ACL ではグループ以外の管理者が 0 人になる場合も拒否
                for ug_id in ug_ids_by_acl.get(acl.pk, ()):
                    ug_str = str(ug_id)
                    ext_entries = [
                        e
                        for e in entries
                        if not (
                            not e.is_all_users
                            and e.target_content_type_id == ug_ct_id
                            and e.target_object_id == ug_str
                        )
                    ]
                    before_ext = cls._effective_admin_user_ids(
                        ext_entries,
                        cts=cts,
                        dept_tree=dept_tree_before,
                        active_users_override=active_users_before,
                    )
                    after_ext = cls._effective_admin_user_ids(
                        ext_entries,
                        cts=cts,
                        dept_tree=eff_dept_after,
                        active_users_override=eff_users_after,
                        ug_members_override=ug_members_after,
                    )
                    if before_ext and not after_ext:
                        zero_acls.append(acl)
                        break

            if zero_acls:
                raise ValidationError(
                    cls._format_zero_admin_error(action_label, zero_acls, operator=operator)
                )

    @classmethod
    def validate_user_deactivation(
        cls,
        user_or_id: CustomUser | int | str,
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """ユーザー無効化・退職で実効管理者が 0 人になる ACL があれば拒否する（§4.2.1 / §4.14）。"""
        uid = user_or_id.pk if isinstance(user_or_id, CustomUser) else _parse_int_id(user_or_id)
        if uid is None:
            return
        user_obj = (
            user_or_id
            if isinstance(user_or_id, CustomUser)
            else CustomUser.objects.filter(pk=uid).first()
        )
        if user_obj is None:
            return

        candidate_acl_ids = set(
            ACLEntry.objects.filter(permission_level=AclPermissionLevel.ADMIN).values_list(
                "access_list_id", flat=True
            )
        )
        if not candidate_acl_ids:
            return

        active_users_after = [
            (u_id, d_id)
            for u_id, d_id in CustomUser.objects.filter(is_active=True).values_list(
                "id", "department_id"
            )
            if u_id != uid
        ]
        cls._check_zero_admin_after_simulation(
            candidate_acl_ids,
            action_label="このユーザーを無効化",
            operator=operator,
            active_users_after=active_users_after,
        )

    @classmethod
    def validate_user_department_change(
        cls,
        user_or_id: CustomUser | int | str,
        new_department_or_id: Department | int | None,
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """ユーザーの部署変更で実効管理者が 0 人になる ACL があれば拒否する。"""
        uid = (
            user_or_id.pk
            if isinstance(user_or_id, CustomUser)
            else _parse_int_id(user_or_id)
        )
        if uid is None:
            return
        new_dept_id = (
            new_department_or_id.pk
            if isinstance(new_department_or_id, Department)
            else _parse_int_id(new_department_or_id)
        )
        user_obj = (
            user_or_id
            if isinstance(user_or_id, CustomUser)
            else CustomUser.objects.filter(pk=uid).first()
        )
        if user_obj is None or not user_obj.is_active:
            return
        if user_obj.department_id == new_dept_id:
            return

        candidate_acl_ids = set(
            ACLEntry.objects.filter(permission_level=AclPermissionLevel.ADMIN).values_list(
                "access_list_id", flat=True
            )
        )
        if not candidate_acl_ids:
            return

        active_users_after = [
            (u_id, new_dept_id if u_id == uid else d_id)
            for u_id, d_id in CustomUser.objects.filter(is_active=True).values_list(
                "id", "department_id"
            )
        ]
        cls._check_zero_admin_after_simulation(
            candidate_acl_ids,
            action_label="ユーザーの部署を変更",
            operator=operator,
            active_users_after=active_users_after,
        )

    @classmethod
    def validate_user_group_member_removal(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        removed_user_ids: Iterable[int],
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """UserGroup からメンバーを外す前に、グループ自身と他 ACL の最後の管理者を確認する（§4.2.1 / §4.4）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        removed_set = {int(uid) for uid in removed_user_ids if uid is not None}
        if ug_id is None or not removed_set:
            return

        ug = (
            user_group_or_id
            if isinstance(user_group_or_id, UserGroup)
            else UserGroup.objects.filter(pk=ug_id).first()
        )
        if ug is None:
            return

        candidate_acl_ids = cls.get_acl_ids_for_user_group(ug_id) | {ug.access_list_id}
        if not candidate_acl_ids:
            return

        # 候補 ACL 内の全 UserGroup エントリのメンバーをロードし、対象 ug のみ除外後の状態にする
        ug_ct = ContentType.objects.get_for_model(UserGroup)
        referenced_ug_ids = {ug_id}
        for raw_oid in ACLEntry.objects.filter(
            access_list_id__in=candidate_acl_ids,
            is_all_users=False,
            target_content_type=ug_ct,
        ).values_list("target_object_id", flat=True):
            parsed = _parse_uuid_id(raw_oid)
            if parsed is not None:
                referenced_ug_ids.add(parsed)

        ug_members_after: dict[uuid.UUID, list[int]] = {gid: [] for gid in referenced_ug_ids}
        through_model = UserGroup.members.through
        for gid, member_uid in through_model.objects.filter(
            usergroup_id__in=referenced_ug_ids,
            customuser__is_active=True,
        ).values_list("usergroup_id", "customuser_id"):
            if gid == ug_id and member_uid in removed_set:
                continue
            ug_members_after.setdefault(gid, []).append(member_uid)

        cls._check_zero_admin_after_simulation(
            candidate_acl_ids,
            action_label="このメンバーをユーザーグループから除外",
            operator=operator,
            ug_members_after=ug_members_after,
        )

    @classmethod
    def _will_lose_own_admin_after_user_group_member_removal(
        cls,
        ug: UserGroup,
        removed_user_ids: Iterable[int],
        *,
        operator: CustomUser | None,
    ) -> bool:
        """UserGroup からメンバーを外すと operator 自身がそのグループの ACL 管理者でなくなるか試算する。"""
        if operator is None or getattr(operator, "is_superuser", False):
            return False
        removed_set = {int(uid) for uid in removed_user_ids if uid is not None}
        if not removed_set:
            return False

        acl_entries = list(ACLEntry.objects.filter(access_list_id=ug.access_list_id))
        if not acl_entries:
            return False
        cts = cls._target_content_types()
        ug_ct_id = cts["user_group"].pk
        referenced_ug_ids = {ug.pk}
        for e in acl_entries:
            if not e.is_all_users and e.target_content_type_id == ug_ct_id:
                parsed = _parse_uuid_id(e.target_object_id)
                if parsed is not None:
                    referenced_ug_ids.add(parsed)

        before_map: dict[uuid.UUID, list[int]] = {gid: [] for gid in referenced_ug_ids}
        after_map: dict[uuid.UUID, list[int]] = {gid: [] for gid in referenced_ug_ids}
        for gid, uid in UserGroup.members.through.objects.filter(
            usergroup_id__in=referenced_ug_ids, customuser__is_active=True
        ).values_list("usergroup_id", "customuser_id"):
            before_map.setdefault(gid, []).append(uid)
            if not (gid == ug.pk and uid in removed_set):
                after_map.setdefault(gid, []).append(uid)

        before_admins = cls._effective_admin_user_ids(
            acl_entries, cts=cts, ug_members_override=before_map
        )
        after_admins = cls._effective_admin_user_ids(
            acl_entries, cts=cts, ug_members_override=after_map
        )
        return operator.pk in before_admins and operator.pk not in after_admins

    @classmethod
    def create_user_group(
        cls,
        *,
        name: str,
        description: str = "",
        created_by: CustomUser,
        access_list: AccessList | None = None,
        create_new_acl: bool = False,
        new_acl_name: str = "",
        enforce_permissions: bool = True,
    ) -> UserGroup:
        """UserGroup を新規作成する（必要に応じて専用 ACL も同一トランザクションで作成、§2.3.2 No.11 / §4.4）。"""
        if enforce_permissions and not cls.can_create_user_group(created_by):
            raise PermissionDenied("ユーザーグループを作成する権限がありません。")

        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("グループ名を入力してください。")

        if create_new_acl:
            if enforce_permissions and not cls.can_create_access_list(created_by):
                raise PermissionDenied("新しいアクセスリストを同時に作成する権限がありません。")
            acl_title = (new_acl_name or "").strip() or f"{clean_name}のACL"
        else:
            if access_list is None:
                raise ValidationError("アクセスリストを選択してください。")
            if (
                enforce_permissions
                and access_list.pk not in cls.administrable_access_list_ids(created_by)
            ):
                raise PermissionDenied(
                    "自分が管理者でないアクセスリストは選択できません。"
                )

        with transaction.atomic():
            if create_new_acl:
                acl_res = cls.create_access_list(
                    name=acl_title,
                    description=f"ユーザーグループ「{clean_name}」専用のアクセスリスト",
                    created_by=created_by,
                    enforce_permissions=enforce_permissions,
                )
                target_acl = acl_res.access_list
            else:
                target_acl = AccessList.objects.select_for_update(of=("self",)).get(
                    pk=access_list.pk
                )
                existing_entries = list(
                    ACLEntry.objects.filter(access_list_id=target_acl.pk)
                )
                cls.validate_entries_structure(existing_entries)

            ug = UserGroup.objects.create(
                name=clean_name,
                description=description or "",
                created_by=created_by,
                access_list=target_acl,
            )

            from actionlogs.models import ActionLog

            ActionLog.record(
                user=created_by,
                action="user_group_created",
                content_object=ug,
                object_repr=ug.name,
                data={
                    "user_group_id": str(ug.pk),
                    "name": ug.name,
                    "access_list_id": str(target_acl.pk),
                    "created_new_acl": bool(create_new_acl),
                },
                note=f"ユーザーグループ「{ug.name}」を作成しました",
            )
            return ug

    @classmethod
    def update_user_group(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        *,
        name: str,
        description: str = "",
        access_list: AccessList,
        operator: CustomUser | None = None,
        confirm_self_demote: bool = True,
        enforce_permissions: bool = True,
    ) -> UserGroup:
        """UserGroup の基本情報・ACL 差し替えを更新し ActionLog に記録する（§2.3.2 No.13 / §4.4 / §4.9）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        ug = UserGroup.objects.get(pk=ug_id)
        if enforce_permissions and not cls.can_manage_user_group(operator, ug):
            raise PermissionDenied("このユーザーグループを編集する権限がありません。")

        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("グループ名を入力してください。")

        acl_changed = access_list.pk != ug.access_list_id
        if acl_changed and enforce_permissions:
            if (
                operator is not None
                and not getattr(operator, "is_superuser", False)
                and access_list.pk not in cls.administrable_access_list_ids(operator)
            ):
                raise PermissionDenied(
                    "差し替え先には自分が管理者のアクセスリストのみ指定できます。"
                )

        with transaction.atomic():
            locked_ug = UserGroup.objects.select_for_update(of=("self",)).get(pk=ug.pk)
            old_acl_id = locked_ug.access_list_id

            if acl_changed:
                new_acl = AccessList.objects.select_for_update(of=("self",)).get(
                    pk=access_list.pk
                )
                new_entries = list(ACLEntry.objects.filter(access_list_id=new_acl.pk))
                after_admins = cls.validate_entries_structure(
                    new_entries,
                    user_group_ids_using_this_acl=[locked_ug.pk],
                )
                if (
                    not confirm_self_demote
                    and operator is not None
                    and not getattr(operator, "is_superuser", False)
                    and operator.pk not in after_admins
                ):
                    raise SelfAdminLossConfirmationRequired(
                        "アクセスリストを差し替えると、あなた自身がこのグループの管理者でなくなります。確認してください。"
                    )
            else:
                new_acl = AccessList.objects.get(pk=old_acl_id)

            locked_ug.name = clean_name
            locked_ug.description = description or ""
            locked_ug.access_list = new_acl
            locked_ug.save(update_fields=["name", "description", "access_list", "updated_at"])

            if operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="user_group_updated",
                    content_object=locked_ug,
                    object_repr=locked_ug.name,
                    data={
                        "user_group_id": str(locked_ug.pk),
                        "name": locked_ug.name,
                        "acl_changed": acl_changed,
                        "old_access_list_id": str(old_acl_id),
                        "new_access_list_id": str(new_acl.pk),
                    },
                    note=(
                        f"ユーザーグループ「{locked_ug.name}」のアクセスリストを差し替えました"
                        if acl_changed
                        else f"ユーザーグループ「{locked_ug.name}」を更新しました"
                    ),
                )
            return locked_ug

    @classmethod
    def add_user_group_members(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        users: Iterable[CustomUser | int],
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> list[CustomUser]:
        """UserGroup にメンバーを追加し、使用先 ACL 情報付きで ActionLog に記録する（§2.3.2 No.15 / §4.4 / §4.9）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        ug = UserGroup.objects.get(pk=ug_id)
        if enforce_permissions and not cls.can_manage_user_group(operator, ug):
            raise PermissionDenied("このユーザーグループのメンバーを変更する権限がありません。")

        user_objs = [
            u if isinstance(u, CustomUser) else CustomUser.objects.get(pk=u)
            for u in users
        ]
        if not user_objs:
            raise ValidationError("追加するユーザーを選択してください。")
        inactive_names = [u.username for u in user_objs if not u.is_active]
        if inactive_names:
            raise ValidationError(
                f"無効または退職済みのユーザーは追加できません: {', '.join(inactive_names)}"
            )

        usage = cls.get_user_group_acl_usage(ug, viewer=operator)
        with transaction.atomic():
            ug.members.add(*user_objs)
            if operator is not None or enforce_permissions:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="user_group_member_changed",
                    content_object=ug,
                    object_repr=ug.name,
                    data={
                        "user_group_id": str(ug.pk),
                        "operation": "add",
                        "user_ids": [u.pk for u in user_objs],
                        "usernames": [u.username for u in user_objs],
                        "used_acls": usage["all_usages_for_log"],
                        "was_warning_target": bool(usage["used_as_admin"]),
                    },
                    note=(
                        f"ユーザーグループ「{ug.name}」にメンバー {len(user_objs)} 名を追加しました"
                    ),
                )
        return user_objs

    @classmethod
    def remove_user_group_members(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        users: Iterable[CustomUser | int],
        *,
        operator: CustomUser | None = None,
        confirm_self_demote: bool = True,
        enforce_permissions: bool = False,
    ) -> None:
        """最後の管理者保護付きで UserGroup からメンバーを外し、ActionLog に記録する（§2.3.2 No.16 / §4.4 / §4.9）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        ug = UserGroup.objects.get(pk=ug_id)
        if enforce_permissions and not cls.can_manage_user_group(operator, ug):
            raise PermissionDenied("このユーザーグループのメンバーを変更する権限がありません。")

        user_objs = [
            u if isinstance(u, CustomUser) else CustomUser.objects.get(pk=u)
            for u in users
        ]
        if not user_objs:
            return
        removed_ids = [u.pk for u in user_objs]
        usage = cls.get_user_group_acl_usage(ug, viewer=operator)
        with transaction.atomic():
            cls.validate_user_group_member_removal(
                ug, removed_ids, operator=operator
            )
            if (
                not confirm_self_demote
                and cls._will_lose_own_admin_after_user_group_member_removal(
                    ug, removed_ids, operator=operator
                )
            ):
                raise SelfAdminLossConfirmationRequired(
                    "この操作を実行すると、あなた自身がこのグループの管理者でなくなります。確認してください。"
                )
            ug.members.remove(*user_objs)

            if enforce_permissions or operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="user_group_member_changed",
                    content_object=ug,
                    object_repr=ug.name,
                    data={
                        "user_group_id": str(ug.pk),
                        "operation": "remove",
                        "user_ids": removed_ids,
                        "usernames": [u.username for u in user_objs],
                        "used_acls": usage["all_usages_for_log"],
                        "was_warning_target": bool(usage["total_count"] > 0),
                    },
                    note=(
                        f"ユーザーグループ「{ug.name}」からメンバー {len(user_objs)} 名を除外しました"
                    ),
                )

    @classmethod
    def clear_user_group_members(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """最後の管理者保護付きで UserGroup の全メンバーを解除する。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        ug = UserGroup.objects.get(pk=ug_id)
        with transaction.atomic():
            member_ids = list(ug.members.values_list("pk", flat=True))
            cls.validate_user_group_member_removal(ug, member_ids, operator=operator)
            ug.members.clear()

    @classmethod
    def get_used_acl_count_for_department(
        cls,
        department_or_id: Department | int | str,
    ) -> int:
        """部署が直接指定されている ACL の件数（重複なし）を返す（§4.2.1）。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        if dept_id is None:
            return 0
        dept_ct = ContentType.objects.get_for_model(Department)
        return (
            ACLEntry.objects.filter(
                is_all_users=False,
                target_content_type=dept_ct,
                target_object_id=str(dept_id),
            )
            .values("access_list_id")
            .distinct()
            .count()
        )

    @classmethod
    def get_used_acl_count_for_user_group(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
    ) -> int:
        """UserGroup が指定されている ACL の件数（重複なし）を返す（§4.4）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        if ug_id is None:
            return 0
        ug_ct = ContentType.objects.get_for_model(UserGroup)
        return (
            ACLEntry.objects.filter(
                is_all_users=False,
                target_content_type=ug_ct,
                target_object_id=str(ug_id),
            )
            .values("access_list_id")
            .distinct()
            .count()
        )

    @classmethod
    def validate_department_deletion(
        cls,
        department_or_id: Department | int | str,
    ) -> None:
        """ACL で使われている部署および削除により管理者が 0 人になる部署の削除を拒否する（§4.2.1）。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        if dept_id is None:
            return

        used_count = cls.get_used_acl_count_for_department(dept_id)
        if used_count > 0:
            raise ValidationError(
                f"この部署は {used_count} 件のACLで使われているため、削除できません。"
            )

        dept = (
            department_or_id
            if isinstance(department_or_id, Department)
            else Department.objects.filter(pk=dept_id).first()
        )
        if dept is None:
            return

        candidate_acl_ids = cls.get_acl_ids_for_department(dept_id)
        if not candidate_acl_ids:
            return

        # 削除後の状態を模擬（当該部署消滅・配下部署の parent=None・所属ユーザーの department=None）
        parent_by_id, _ = _load_department_tree()
        parent_by_id_after: dict[int, int | None] = {}
        children_after: dict[int, list[int]] = {}
        for d_id, p_id in parent_by_id.items():
            if d_id == dept_id:
                continue
            new_p = None if p_id == dept_id else p_id
            parent_by_id_after[d_id] = new_p
            if new_p is not None:
                children_after.setdefault(new_p, []).append(d_id)

        active_users_after = [
            (uid, None if d_id == dept_id else d_id)
            for uid, d_id in CustomUser.objects.filter(is_active=True).values_list(
                "id", "department_id"
            )
        ]

        try:
            cls._check_zero_admin_after_simulation(
                candidate_acl_ids,
                action_label="この部署を削除",
                operator=None,
                dept_tree_after=(parent_by_id_after, children_after),
                active_users_after=active_users_after,
            )
        except ValidationError:
            # 削除を断るときは ACL 名を出さず件数のみ伝える（§4.2.1）
            raise ValidationError(
                f"この部署は {len(candidate_acl_ids)} 件のACLに影響するため、削除できません。"
            )

    @classmethod
    def delete_department(cls, department_or_id: Department | int | str) -> None:
        """ACL 参照検査を通して部署を削除する。"""
        dept = (
            department_or_id
            if isinstance(department_or_id, Department)
            else Department.objects.get(pk=_parse_int_id(department_or_id))
        )
        with transaction.atomic():
            cls.validate_department_deletion(dept)
            dept.delete()

    @classmethod
    def validate_user_group_deletion(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
    ) -> None:
        """ACL の行で使われている UserGroup の削除を拒否し、件数のみを伝える（§4.4）。"""
        used_count = cls.get_used_acl_count_for_user_group(user_group_or_id)
        if used_count > 0:
            raise ValidationError(
                f"このユーザーグループは {used_count} 件のACLで使われているため、削除できません。"
            )

    @classmethod
    def delete_user_group(
        cls,
        user_group_or_id: UserGroup | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = False,
    ) -> None:
        """ACL 参照検査を通して UserGroup を削除し ActionLog に記録する（§2.3.2 No.14 / §4.4 / §4.9）。"""
        ug_id = (
            user_group_or_id.pk
            if isinstance(user_group_or_id, UserGroup)
            else _parse_uuid_id(user_group_or_id)
        )
        ug = UserGroup.objects.get(pk=ug_id)
        if enforce_permissions and not cls.can_manage_user_group(operator, ug):
            raise PermissionDenied("このユーザーグループを削除する権限がありません。")

        ug_id_str = str(ug.pk)
        ug_name = ug.name
        with transaction.atomic():
            cls.validate_user_group_deletion(ug)
            ug.delete()
            if enforce_permissions or operator is not None:
                from actionlogs.models import ActionLog

                ActionLog.record(
                    user=operator,
                    action="user_group_deleted",
                    content_object=None,
                    object_repr=ug_name,
                    data={
                        "user_group_id": ug_id_str,
                        "name": ug_name,
                    },
                    note=f"ユーザーグループ「{ug_name}」を削除しました",
                )

    @classmethod
    def validate_department_deactivation(
        cls,
        department_or_id: Department | int | str,
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """部署の無効化前検査：所属ユーザー（有効）がいれば拒否し、ACL 管理者0人も検査する。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        if dept_id is None:
            return
        if CustomUser.objects.filter(department_id=dept_id, is_active=True).exists():
            raise ValidationError(
                "この部署には有効なユーザーが所属しているため、無効化できません。"
            )
        candidate_acl_ids = cls.get_acl_ids_for_department(dept_id)
        if candidate_acl_ids:
            cls._check_zero_admin_after_simulation(
                candidate_acl_ids,
                action_label="この部署を無効化",
                operator=operator,
            )

    @classmethod
    def deactivate_department(
        cls,
        department_or_id: Department | int | str,
        *,
        operator: CustomUser | None = None,
    ) -> Department:
        """無効化前検査を通して部署を無効化する。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        with transaction.atomic():
            dept = Department.objects.select_for_update().get(pk=dept_id)
            if not dept.is_active:
                return dept
            cls.validate_department_deactivation(dept, operator=operator)
            dept.is_active = False
            dept.save(update_fields=["is_active", "updated_at"])
            return dept

    @classmethod
    def validate_department_parent_change(
        cls,
        department_or_id: Department | int | str,
        new_parent: Department | int | None,
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """部署の親変更前に循環参照と変更後 ACL 実効管理者数を試算・検証する（§4.2.1）。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        if dept_id is None:
            return
        new_parent_id = (
            new_parent.pk
            if isinstance(new_parent, Department)
            else _parse_int_id(new_parent)
        )

        parent_by_id, _ = _load_department_tree()
        if dept_id not in parent_by_id:
            return
        old_parent_id = parent_by_id.get(dept_id)
        if old_parent_id == new_parent_id:
            return

        # 循環参照チェック
        cur = new_parent_id
        visited: set[int] = set()
        while cur is not None:
            if cur == dept_id:
                raise ValidationError("循環参照は禁止です。")
            if cur in visited:
                break
            visited.add(cur)
            cur = parent_by_id.get(cur)

        candidate_acl_ids: set[uuid.UUID] = set()
        if old_parent_id is not None:
            candidate_acl_ids |= cls.get_acl_ids_for_department(
                old_parent_id, dept_tree=(parent_by_id, {})
            )
        if new_parent_id is not None:
            candidate_acl_ids |= cls.get_acl_ids_for_department(
                new_parent_id, dept_tree=(parent_by_id, {})
            )
        if not candidate_acl_ids:
            return

        parent_by_id_after = dict(parent_by_id)
        parent_by_id_after[dept_id] = new_parent_id
        children_after: dict[int, list[int]] = {}
        for d_id, p_id in parent_by_id_after.items():
            if p_id is not None:
                children_after.setdefault(p_id, []).append(d_id)

        cls._check_zero_admin_after_simulation(
            candidate_acl_ids,
            action_label="部署の親を変更",
            operator=operator,
            dept_tree_after=(parent_by_id_after, children_after),
        )

    @classmethod
    def change_department_parent(
        cls,
        department_or_id: Department | int | str,
        new_parent: Department | int | None,
        *,
        operator: CustomUser | None = None,
    ) -> Department:
        """親変更前検査を通して部署の親を変更する。"""
        dept_id = (
            department_or_id.pk
            if isinstance(department_or_id, Department)
            else _parse_int_id(department_or_id)
        )
        new_parent_obj = (
            new_parent
            if isinstance(new_parent, Department) or new_parent is None
            else Department.objects.get(pk=_parse_int_id(new_parent))
        )
        with transaction.atomic():
            dept = Department.objects.select_for_update().get(pk=dept_id)
            cls.validate_department_parent_change(
                dept, new_parent_obj, operator=operator
            )
            dept.parent = new_parent_obj
            dept.save(update_fields=["parent", "updated_at"])
            return dept

    @classmethod
    def validate_department_merge(
        cls,
        source_department_or_id: Department | int | str,
        target_department_or_id: Department | int | str,
        *,
        operator: CustomUser | None = None,
    ) -> None:
        """部署の統合前に、統合後の姿で実効管理者が 0 人になる ACL がないか試算・検証する（§4.2.1）。"""
        source_id = (
            source_department_or_id.pk
            if isinstance(source_department_or_id, Department)
            else _parse_int_id(source_department_or_id)
        )
        target_id = (
            target_department_or_id.pk
            if isinstance(target_department_or_id, Department)
            else _parse_int_id(target_department_or_id)
        )
        if source_id is None or target_id is None:
            return
        if source_id == target_id:
            raise ValidationError("統合元と統合先に同じ部署は指定できません。")

        parent_by_id, _ = _load_department_tree()
        candidate_acl_ids = (
            cls.get_acl_ids_for_department(source_id, dept_tree=(parent_by_id, {}))
            | cls.get_acl_ids_for_department(target_id, dept_tree=(parent_by_id, {}))
        )
        if not candidate_acl_ids:
            return

        parent_by_id_after: dict[int, int | None] = {}
        children_after: dict[int, list[int]] = {}
        for d_id, p_id in parent_by_id.items():
            if d_id == source_id:
                continue
            new_p = target_id if p_id == source_id else p_id
            if new_p == d_id:
                new_p = parent_by_id.get(source_id)
            parent_by_id_after[d_id] = new_p
            if new_p is not None:
                children_after.setdefault(new_p, []).append(d_id)

        active_users_after = [
            (uid, target_id if d_id == source_id else d_id)
            for uid, d_id in CustomUser.objects.filter(is_active=True).values_list(
                "id", "department_id"
            )
        ]

        cls._check_zero_admin_after_simulation(
            candidate_acl_ids,
            action_label="部署を統合",
            operator=operator,
            dept_tree_after=(parent_by_id_after, children_after),
            active_users_after=active_users_after,
        )

    # ------------------------------------------------------------------
    # 初期設定（§9.1 (a)〜(c)）および夜間検出・通知（§4.2.1 / §6.3 / §6.6）
    # ------------------------------------------------------------------

    @classmethod
    def setup_initial_acls(
        cls,
        *,
        superuser: CustomUser | None = None,
    ) -> InitialAclSetupResult:
        """立ち上げ時の初期 ACL / 管理者用 UserGroup を冪等に作成する（§9.1 (a)〜(c)）。"""
        su = superuser
        if su is None:
            su = (
                CustomUser.objects.filter(is_superuser=True, is_active=True)
                .order_by("id")
                .first()
            )
        if su is None or not su.is_superuser or not su.is_active:
            raise ValidationError(
                "有効なスーパーユーザーが存在しないため、初期設定を実行できません。"
                "先に `python manage.py createsuperuser` でスーパーユーザーを作成してください。"
            )

        with transaction.atomic():
            # (a) 管理者用グループの ACL（作成者本人を 1 行目の管理者）
            group_acl = AccessList.objects.filter(
                name=INITIAL_ADMIN_GROUP_ACL_NAME
            ).first()
            created_group_acl = False
            if group_acl is None:
                res_group_acl = cls.create_access_list(
                    name=INITIAL_ADMIN_GROUP_ACL_NAME,
                    created_by=su,
                    description="管理者用ユーザーグループの管理権限を制御するアクセスリスト",
                )
                group_acl = res_group_acl.access_list
                created_group_acl = True

            # (b) 管理者用 UserGroup（access_list=(a)、スーパーユーザーをメンバー）
            admin_group = UserGroup.objects.filter(name=INITIAL_ADMIN_GROUP_NAME).first()
            created_group = False
            if admin_group is None:
                admin_group = UserGroup.objects.create(
                    name=INITIAL_ADMIN_GROUP_NAME,
                    description="初期設定のシステム管理者グループ",
                    created_by=su,
                    access_list=group_acl,
                )
                created_group = True
            if not admin_group.members.filter(pk=su.pk).exists():
                admin_group.members.add(su)

            # (c) 既定の ACL（1: 個人=管理者, 2: 管理者用UserGroup=管理者, 3: 全ユーザー=編集者）
            default_acl = AccessList.objects.filter(name=INITIAL_DEFAULT_ACL_NAME).first()
            created_default_acl = False
            if default_acl is None:
                res_default = cls.create_access_list(
                    name=INITIAL_DEFAULT_ACL_NAME,
                    created_by=su,
                    description="初期設定のアクセスリスト（全社公開）",
                    entries=[
                        {
                            "order": 1,
                            "permission_level": AclPermissionLevel.ADMIN,
                            "target": su,
                        },
                        {
                            "order": 2,
                            "permission_level": AclPermissionLevel.ADMIN,
                            "target": admin_group,
                        },
                        {
                            "order": 3,
                            "permission_level": AclPermissionLevel.EDITOR,
                            "is_all_users": True,
                        },
                    ],
                )
                default_acl = res_default.access_list
                created_default_acl = True
            else:
                cls.rebuild_for_access_list_ids([group_acl.pk, default_acl.pk])

            from permissions.list_services import setup_default_lists_for_initial_acls

            default_lists = setup_default_lists_for_initial_acls(
                superuser=su, default_acl=default_acl
            )

            return InitialAclSetupResult(
                admin_group_acl=group_acl,
                admin_group=admin_group,
                default_acl=default_acl,
                created_group_acl=created_group_acl,
                created_group=created_group,
                created_default_acl=created_default_acl,
                default_lists=default_lists,
            )

    @classmethod
    def detect_access_list_anomalies(
        cls,
        acl_ids: Iterable[uuid.UUID] | None = None,
    ) -> AclAnomalyDetectionResult:
        """実効管理者 0 人、および change_accesslist 保持管理者が 0 人の ACL を検出する（§4.2.1 / §6.3）。"""
        qs = AccessList.objects.order_by("id")
        if acl_ids is not None:
            id_list = sorted({_to_acl_uuid(item) for item in acl_ids})
            if not id_list:
                return AclAnomalyDetectionResult()
            qs = qs.filter(pk__in=id_list)

        acls = list(qs)
        if not acls:
            return AclAnomalyDetectionResult()

        admin_roles = (
            AccessListUserRole.objects.filter(
                access_list_id__in=[acl.pk for acl in acls],
                role=AclRole.ADMIN,
                user__is_active=True,
            )
            .select_related("user")
            .prefetch_related(
                "user__groups__permissions__content_type",
                "user__user_permissions__content_type",
            )
        )
        admins_by_acl: dict[uuid.UUID, list[CustomUser]] = {}
        for role_row in admin_roles:
            admins_by_acl.setdefault(role_row.access_list_id, []).append(role_row.user)

        result = AclAnomalyDetectionResult()
        for acl in acls:
            admins = admins_by_acl.get(acl.pk, [])
            if not admins:
                result.zero_effective_admins.append(
                    {"id": str(acl.pk), "name": acl.name}
                )
                continue
            has_changeable = any(
                u.is_superuser or u.has_perm("permissions.change_accesslist")
                for u in admins
            )
            if not has_changeable:
                result.no_changeable_admins.append(
                    {
                        "id": str(acl.pk),
                        "name": acl.name,
                        "admin_usernames": [u.username for u in admins],
                    }
                )
        return result

    @classmethod
    def manual_rebuild_access_list(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> None:
        """単一 AccessList を手動で再計算し、成否とも ActionLog に記録する（§6.5）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_rebuild_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを再計算する権限がありません。")

        acl = AccessList.objects.get(pk=acl_uuid)
        from actionlogs.models import ActionLog

        try:
            with transaction.atomic():
                cls.rebuild_for_access_list_id(acl.pk)
        except Exception as exc:
            ActionLog.record(
                user=operator,
                action="acl_manual_rebuild",
                content_object=acl,
                object_repr=acl.name,
                data={
                    "scope": "single",
                    "access_list_id": str(acl.pk),
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                note=f"アクセスリスト「{acl.name}」の手動再計算に失敗しました",
            )
            raise

        ActionLog.record(
            user=operator,
            action="acl_manual_rebuild",
            content_object=acl,
            object_repr=acl.name,
            data={
                "scope": "single",
                "access_list_id": str(acl.pk),
                "status": "success",
            },
            note=f"アクセスリスト「{acl.name}」を手動で再計算しました",
        )

    @classmethod
    def manual_rebuild_all_access_lists(
        cls,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> RebuildAllResult:
        """全 AccessList を手動で再計算し、結果を ActionLog に記録する（§6.5・スーパーユーザー専用）。"""
        if enforce_permissions and not cls.can_rebuild_all_access_lists(operator):
            raise PermissionDenied("全アクセスリストを手動再計算する権限がありません。")

        from actionlogs.models import ActionLog

        result = cls.rebuild_all_access_lists()
        status_str = "failed" if result.failed else "success"
        ActionLog.record(
            user=operator,
            action="acl_manual_rebuild",
            content_object=None,
            object_repr="all_access_lists",
            data={
                "scope": "all",
                "total": result.total,
                "succeeded_count": result.succeeded_count,
                "failed": result.failed,
                "status": status_str,
            },
            note=(
                f"全アクセスリスト手動再計算: 成功={result.succeeded_count}/{result.total}件, "
                f"失敗={len(result.failed)}件"
            ),
        )
        return result

    @classmethod
    def detect_and_notify_zero_admin_acls(
        cls,
        *,
        acl_ids: Iterable[uuid.UUID] | None = None,
        source: str = "ldap_ou_import",
    ) -> list[dict]:
        """実効管理者 0 人の ACL を検査し、検出時は ActionLog 記録・管理者通知を行う（§4.2.1）。"""
        anomalies = cls.detect_access_list_anomalies(acl_ids=acl_ids)
        zero_list = anomalies.zero_effective_admins
        if not zero_list:
            return []

        from actionlogs.models import ActionLog
        from accounts.login_security.notifications import (
            _format_jst,
            notify_acl_anomaly_alert,
        )

        try:
            ActionLog.record(
                None,
                ACL_ANOMALY_ALERT_ACTION,
                object_repr=source,
                data={
                    "source": source,
                    "zero_effective_admins": zero_list,
                    "no_changeable_admins": [],
                },
                note=f"[{source}] 実効管理者0人のACLを {len(zero_list)} 件検出しました",
            )
        except Exception:
            logger.exception("管理者0人ACL検出の ActionLog 記録に失敗しました (source=%s)", source)

        lines = [
            "管理者各位",
            "",
            "LDAP 部署読み込み直後の整合性検査で、実効の管理者が 0 人のアクセスリストが検出されました。",
            f"・検出日時: {_format_jst()}",
            f"・処理経路: {source}",
            f"・該当件数: {len(zero_list)}件",
            "",
            "【実効の管理者が 0 人のアクセスリスト】",
        ]
        for item in zero_list:
            lines.append(f"  - {item['name']} (ID={item['id']})")
        lines.extend(["", "早急に別の管理者を追加してください。"])

        try:
            notify_acl_anomaly_alert(
                subject="【FreeGroup2】【要対応】実効管理者0人のアクセスリスト検出通知",
                body="\n".join(lines) + "\n",
                notification_type="acl_zero_admin_alert",
            )
        except Exception:
            logger.exception("管理者0人ACL通知メール予約に失敗しました (source=%s)", source)

        return zero_list

    @classmethod
    def run_nightly_acl_maintenance(
        cls,
        *,
        dry_run: bool = False,
        page_size: int = 500,
        ou_fetcher=None,
        user_fetcher=None,
    ) -> NightlyAclMaintenanceResult:
        """夜間バッチを「1. LDAP読み込み → 2. 全ACL再計算 → 3. 検出と通知」の順で実行する（§6.3 / §6.6）。"""
        from accounts.ldap_nightly_sync import run_nightly_ldap_sync
        from actionlogs.models import ActionLog
        from accounts.login_security.notifications import (
            _format_jst,
            notify_acl_anomaly_alert,
        )

        maint_result = NightlyAclMaintenanceResult()

        # 1. LDAP 読み込み（AUTH_BACKEND=local 時は skipped_local=True。失敗しても 2・3 は継続）
        _acl_rebuild_state.in_nightly_maintenance = True
        try:
            maint_result.ldap_result = run_nightly_ldap_sync(
                dry_run=dry_run,
                page_size=page_size,
                ou_fetcher=ou_fetcher,
                user_fetcher=user_fetcher,
            )
            if (
                maint_result.ldap_result is not None
                and getattr(maint_result.ldap_result, "status", "success") == "failed"
            ):
                maint_result.ldap_error = (
                    getattr(maint_result.ldap_result, "ou_import_error", "")
                    or getattr(maint_result.ldap_result, "user_sync_error", "")
                    or "LDAP 同期で一部エラーが発生しました。"
                )
        except Exception as exc:
            logger.exception("夜間 ACL 保守中の LDAP 読み込みでエラーが発生しました。")
            maint_result.ldap_error = str(exc)
        finally:
            _acl_rebuild_state.in_nightly_maintenance = False

        if dry_run:
            return maint_result

        # 2. 全 ACL 再計算（LDAP 成否やバックエンド設定に関わらず実行）
        maint_result.rebuild_result = cls.rebuild_all_access_lists()
        if maint_result.rebuild_result.failed:
            cls._record_and_notify_rebuild_failures_log_only(
                maint_result.rebuild_result.failed,
                source="nightly_acl_maintenance",
            )

        # 3. 検出と通知（0人・change_accesslist なし・再計算失敗）
        maint_result.anomaly_result = cls.detect_access_list_anomalies()
        has_rebuild_failures = bool(maint_result.rebuild_result.failed)

        if maint_result.anomaly_result.has_anomalies or has_rebuild_failures:
            try:
                ActionLog.record(
                    None,
                    ACL_ANOMALY_ALERT_ACTION,
                    object_repr="nightly_acl_maintenance",
                    data={
                        "source": "nightly_acl_maintenance",
                        "zero_effective_admins": maint_result.anomaly_result.zero_effective_admins,
                        "no_changeable_admins": maint_result.anomaly_result.no_changeable_admins,
                        "rebuild_failed": maint_result.rebuild_result.failed,
                    },
                    note=(
                        f"管理者0人={len(maint_result.anomaly_result.zero_effective_admins)}件, "
                        f"change_accesslistなし={len(maint_result.anomaly_result.no_changeable_admins)}件, "
                        f"再計算失敗={len(maint_result.rebuild_result.failed)}件"
                    ),
                )
            except Exception:
                logger.exception("夜間 ACL 異常検出の ActionLog 記録に失敗しました。")

            lines = [
                "管理者各位",
                "",
                "夜間 ACL 整合性検査で要確認事項が検出されました。",
                f"・実行日時: {_format_jst()}",
                "",
            ]
            if maint_result.anomaly_result.zero_effective_admins:
                lines.append(
                    f"【実効の管理者が 0 人のアクセスリスト ({len(maint_result.anomaly_result.zero_effective_admins)}件)】"
                )
                for item in maint_result.anomaly_result.zero_effective_admins:
                    lines.append(f"  - {item['name']} (ID={item['id']})")
                lines.append("")
            if maint_result.anomaly_result.no_changeable_admins:
                lines.append(
                    f"【change_accesslist 権限を持つ管理者が 0 人のアクセスリスト ({len(maint_result.anomaly_result.no_changeable_admins)}件)】"
                )
                for item in maint_result.anomaly_result.no_changeable_admins:
                    lines.append(
                        f"  - {item['name']} (ID={item['id']}, 管理者={', '.join(item['admin_usernames'])})"
                    )
                lines.append("")
            if maint_result.rebuild_result.failed:
                lines.append(
                    f"【全 ACL 再計算に失敗したアクセスリスト ({len(maint_result.rebuild_result.failed)}件)】"
                )
                for item in maint_result.rebuild_result.failed:
                    lines.append(f"  - {item['name']} (ID={item['id']}): {item['error']}")
                lines.append("")

            try:
                maint_result.mail_sent = notify_acl_anomaly_alert(
                    subject="【FreeGroup2】【要確認】夜間アクセスリスト検査通知",
                    body="\n".join(lines).rstrip() + "\n",
                    notification_type="nightly_acl_anomalies",
                )
            except Exception:
                logger.exception("夜間 ACL 異常通知メールの送信予約に失敗しました。")

        return maint_result

    @classmethod
    def _record_and_notify_rebuild_failures_log_only(
        cls,
        failed: list[dict],
        *,
        source: str,
    ) -> None:
        """再計算失敗分を ActionLog に記録する（夜間統合メールと重複させないための補助）。"""
        from actionlogs.models import ActionLog

        failed_uuids = [_parse_uuid_id(item["id"]) for item in failed]
        acl_by_id = {
            acl.pk: acl
            for acl in AccessList.objects.filter(
                pk__in=[uid for uid in failed_uuids if uid is not None]
            )
        }
        for item in failed:
            acl_uid = _parse_uuid_id(item["id"])
            acl_name = item["name"] or item["id"]
            try:
                ActionLog.record(
                    None,
                    ACL_REBUILD_FAILED_ACTION,
                    content_object=acl_by_id.get(acl_uid) if acl_uid else None,
                    object_repr=acl_name,
                    data={
                        "status": "failed",
                        "success": False,
                        "access_list_id": item["id"],
                        "access_list_name": item["name"],
                        "source": source,
                        "error": item["error"],
                    },
                    note=f"[{source}] ACL再計算失敗: {acl_name} ({item['error']})",
                )
            except Exception:
                logger.exception(
                    "夜間 ACL 再計算失敗の ActionLog 記録に失敗しました: access_list_id=%s",
                    item["id"],
                )

    @classmethod
    def rebuild_for_access_list_ids(
        cls,
        access_list_ids: Iterable[AccessList | uuid.UUID | str],
    ) -> None:
        """複数の AccessList をデッドロック防止のため ID 昇順で再計算する（§6.5）。"""
        sorted_ids = sorted({_to_acl_uuid(item) for item in access_list_ids})
        for acl_id in sorted_ids:
            cls.rebuild_for_access_list_id(acl_id)

    @classmethod
    def rebuild_for_user(cls, user_or_id: CustomUser | int | str) -> None:
        """ユーザーが直接指定された AccessList を再計算する（§6.2）。"""
        cls.rebuild_for_access_list_ids(cls.get_acl_ids_for_user(user_or_id))

    @classmethod
    def rebuild_for_department(cls, department_or_id: Department | int | str) -> None:
        """部署または祖先を対象とする AccessList を再計算する（§6.2）。"""
        cls.rebuild_for_access_list_ids(cls.get_acl_ids_for_department(department_or_id))

    @classmethod
    def rebuild_for_user_group(
        cls, user_group_or_id: UserGroup | uuid.UUID | str
    ) -> None:
        """UserGroup を対象とする AccessList を再計算する（§6.2）。"""
        cls.rebuild_for_access_list_ids(cls.get_acl_ids_for_user_group(user_group_or_id))

    @classmethod
    def rebuild_for_user_status_change(cls, user: CustomUser) -> None:
        """ユーザーの有効状態変更時に影響 ACL を重複排除・ID 昇順で再計算する（§6.2）。"""
        cls.rebuild_for_access_list_ids(cls.get_acl_ids_for_user_status_change(user))

    @classmethod
    @contextmanager
    def defer_rebuild(
        cls,
        *,
        non_blocking: bool = False,
        suppress_only: bool = False,
        source: str = "signal",
    ):
        """再計算をまとめて 1 回に集約するコンテキストマネージャ（§6.4 / §6.5）。

        ネストされた場合は内側の対象 ACL ID を外側のフレームへ統合し、
        最外フレームの正常終了時に重複排除・ID 昇順で 1 回ずつ再計算する。
        """
        stack = _get_rebuild_stack()
        frame = {
            "pending_ids": set(),
            "non_blocking": non_blocking,
            "suppress_only": suppress_only,
            "source": source,
        }
        stack.append(frame)
        try:
            yield frame
        except Exception:
            # 例外発生時はこのフレームで集めた未確定の再計算対象を破棄する
            stack.pop()
            raise
        else:
            stack.pop()
            if frame["suppress_only"] or not frame["pending_ids"]:
                return
            if stack:
                stack[-1]["pending_ids"].update(frame["pending_ids"])
                return
            if frame["non_blocking"]:
                cls._rebuild_access_list_ids_non_blocking(
                    frame["pending_ids"],
                    source=frame["source"],
                )
            else:
                cls.rebuild_for_access_list_ids(frame["pending_ids"])

    @classmethod
    def has_active_defer_batch(cls) -> bool:
        """現在 defer_rebuild の内側で実行中かを返す。"""
        return bool(_get_rebuild_stack())

    @classmethod
    def handle_signal_acl_ids(
        cls,
        access_list_ids: Iterable[AccessList | uuid.UUID | str],
    ) -> None:
        """シグナル等から通知された ACL ID 群を、即時またはまとめ実行へ振り分ける。"""
        normalized = {_to_acl_uuid(item) for item in access_list_ids if item is not None}
        if not normalized:
            return
        stack = _get_rebuild_stack()
        if stack:
            stack[-1]["pending_ids"].update(normalized)
            return
        cls.rebuild_for_access_list_ids(normalized)

    @classmethod
    def _rebuild_access_list_ids_non_blocking(
        cls,
        access_list_ids: Iterable[AccessList | uuid.UUID | str],
        *,
        source: str,
    ) -> list[dict]:
        """処理を止めずに ID 昇順で再計算し、失敗分のみ ActionLog 記録・管理者通知を行う（§6.5）。"""
        sorted_ids = sorted({_to_acl_uuid(item) for item in access_list_ids})
        if not sorted_ids:
            return []

        acl_names = dict(
            AccessList.objects.filter(pk__in=sorted_ids).values_list("id", "name")
        )
        failed: list[dict] = []
        for acl_id in sorted_ids:
            try:
                cls.rebuild_for_access_list_id(acl_id)
            except Exception as exc:
                acl_name = acl_names.get(acl_id, "")
                logger.exception(
                    "ACL 自動再計算に失敗しました (source=%s, access_list_id=%s (%s))",
                    source,
                    acl_id,
                    acl_name,
                )
                failed.append(
                    {
                        "access_list_id": acl_id,
                        "access_list_name": acl_name,
                        "error": str(exc),
                    }
                )

        if failed:
            cls._record_and_notify_rebuild_failures(failed, source=source)

        return failed

    @classmethod
    def _record_and_notify_rebuild_failures(
        cls,
        failed: list[dict],
        *,
        source: str,
    ) -> None:
        """失敗した ACL を ActionLog に記録し、1-3b の仕組みで管理者へ通知する（ロールバック外）。"""
        from actionlogs.models import ActionLog
        from accounts.login_security.notifications import (
            _format_jst,
            notify_acl_rebuild_failure,
        )

        failed_ids = [item["access_list_id"] for item in failed]
        acl_by_id = {
            acl.pk: acl for acl in AccessList.objects.filter(pk__in=failed_ids)
        }

        for item in failed:
            acl_id = item["access_list_id"]
            acl_name = item["access_list_name"] or str(acl_id)
            error_msg = item["error"]
            try:
                ActionLog.record(
                    None,
                    ACL_REBUILD_FAILED_ACTION,
                    content_object=acl_by_id.get(acl_id),
                    object_repr=acl_name,
                    data={
                        "status": "failed",
                        "success": False,
                        "access_list_id": str(acl_id),
                        "access_list_name": item["access_list_name"],
                        "source": source,
                        "error": error_msg,
                    },
                    note=f"[{source}] ACL再計算失敗: {acl_name} ({error_msg})",
                )
            except Exception:
                logger.exception(
                    "ACL 再計算失敗の ActionLog 記録に失敗しました: access_list_id=%s",
                    acl_id,
                )

        lines = [
            "管理者各位",
            "",
            "アクセスリストの権限自動再計算で失敗が発生しました。",
            f"・発生日時: {_format_jst()}",
            f"・処理経路: {source}",
            f"・失敗件数: {len(failed)}件",
            "",
            "【失敗したアクセスリスト】",
        ]
        for item in failed:
            name_label = item["access_list_name"] or "（名称不明）"
            lines.append(
                f"  - {name_label} (ID={item['access_list_id']}): {item['error']}"
            )
        lines.extend(
            [
                "",
                "該当のアクセスリストは夜間バッチ（rebuild_all_access_lists）等で再計算してください。",
            ]
        )
        try:
            notify_acl_rebuild_failure(
                subject="【FreeGroup2】アクセスリスト権限再計算失敗通知",
                body="\n".join(lines) + "\n",
            )
        except Exception:
            logger.exception("ACL 再計算失敗の管理者通知予約に失敗しました (source=%s)", source)

    @classmethod
    def rebuild_all_access_lists(cls) -> RebuildAllResult:
        """全 AccessList を ID 昇順で再計算する（§6.3 / §7.3）。

        部署ツリーを最初に 1 クエリだけ取得して全 ACL で使い回し、1 件が失敗しても
        残りの ACL の再計算を継続して失敗一覧を返す。
        """
        dept_tree = _load_department_tree()
        acls = list(AccessList.objects.order_by("id").values_list("id", "name"))
        result = RebuildAllResult(total=len(acls))

        for acl_id, acl_name in acls:
            try:
                cls.rebuild_for_access_list_id(acl_id, dept_tree=dept_tree)
                result.succeeded_count += 1
            except Exception as exc:
                logger.exception(
                    "AccessList 再計算に失敗しました: access_list_id=%s (%s)",
                    acl_id,
                    acl_name,
                )
                result.failed.append(
                    {
                        "id": str(acl_id),
                        "name": acl_name,
                        "error": str(exc),
                    }
                )

        return result

    @classmethod
    def manual_rebuild_access_list(
        cls,
        access_list_or_id: AccessList | uuid.UUID | str,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> None:
        """単一 AccessList を手動で再計算し、成否とも ActionLog に記録する（§6.5）。"""
        acl_uuid = _to_acl_uuid(access_list_or_id)
        if enforce_permissions and not cls.can_rebuild_access_list(operator, acl_uuid):
            raise PermissionDenied("このアクセスリストを再計算する権限がありません。")

        acl = AccessList.objects.get(pk=acl_uuid)
        from actionlogs.models import ActionLog

        try:
            with transaction.atomic():
                cls.rebuild_for_access_list_id(acl.pk)
        except Exception as exc:
            ActionLog.record(
                user=operator,
                action="acl_manual_rebuild",
                content_object=acl,
                object_repr=acl.name,
                data={
                    "scope": "single",
                    "access_list_id": str(acl.pk),
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                note=f"アクセスリスト「{acl.name}」の手動再計算に失敗しました",
            )
            raise

        ActionLog.record(
            user=operator,
            action="acl_manual_rebuild",
            content_object=acl,
            object_repr=acl.name,
            data={
                "scope": "single",
                "access_list_id": str(acl.pk),
                "status": "success",
            },
            note=f"アクセスリスト「{acl.name}」を手動で再計算しました",
        )

    @classmethod
    def manual_rebuild_all_access_lists(
        cls,
        *,
        operator: CustomUser | None = None,
        enforce_permissions: bool = True,
    ) -> RebuildAllResult:
        """全 AccessList を手動で再計算し、結果を ActionLog に記録する（§6.5・スーパーユーザー専用）。"""
        if enforce_permissions and not cls.can_rebuild_all_access_lists(operator):
            raise PermissionDenied("全アクセスリストを手動再計算する権限がありません。")

        from actionlogs.models import ActionLog

        result = cls.rebuild_all_access_lists()
        status_str = "failed" if result.failed else "success"
        ActionLog.record(
            user=operator,
            action="acl_manual_rebuild",
            content_object=None,
            object_repr="all_access_lists",
            data={
                "scope": "all",
                "total": result.total,
                "succeeded_count": result.succeeded_count,
                "failed": result.failed,
                "status": status_str,
            },
            note=(
                f"全アクセスリスト手動再計算: 成功={result.succeeded_count}/{result.total}件, "
                f"失敗={len(result.failed)}件"
            ),
        )
        return result

    # ------------------------------------------------------------------
    # ユーザー別リスト表示設定（色・非表示、§4.11。権限判定には使わない）
    # ------------------------------------------------------------------

    @classmethod
    def hidden_deal_list_ids(cls, user) -> set[uuid.UUID]:
        """本人が非表示設定にしている DealList ID 集合を返す（§4.11.4）。"""
        from permissions.list_pref_services import hidden_list_ids

        return hidden_list_ids(user, "deal_list")

    @classmethod
    def hidden_person_list_ids(cls, user) -> set[uuid.UUID]:
        """本人が非表示設定にしている PersonList ID 集合を返す（§4.11.4）。"""
        from permissions.list_pref_services import hidden_list_ids

        return hidden_list_ids(user, "person_list")

    @classmethod
    def get_deal_list_pref_map(cls, user) -> dict[uuid.UUID, dict]:
        """本人の DealList 表示設定辞書（色・非表示）を 1 クエリで返す（§4.11.3）。"""
        from permissions.list_pref_services import get_list_pref_map

        return get_list_pref_map(user, "deal_list")

    @classmethod
    def get_person_list_pref_map(cls, user) -> dict[uuid.UUID, dict]:
        """本人の PersonList 表示設定辞書（色・非表示）を 1 クエリで返す（§4.11.3）。"""
        from permissions.list_pref_services import get_list_pref_map

        return get_list_pref_map(user, "person_list")

    @classmethod
    def hidden_campaign_list_ids(cls, user) -> set[uuid.UUID]:
        """本人が非表示設定にしている CampaignList ID 集合を返す（§4.11.4 / §4.13.4）。"""
        from permissions.list_pref_services import hidden_list_ids

        return hidden_list_ids(user, "campaign_list")

    @classmethod
    def hidden_activity_list_ids(cls, user) -> set[uuid.UUID]:
        """本人が非表示設定にしている ActivityList ID 集合を返す（§4.11.4 / §4.13.4）。"""
        from permissions.list_pref_services import hidden_list_ids

        return hidden_list_ids(user, "activity_list")

    @classmethod
    def get_campaign_list_pref_map(cls, user) -> dict[uuid.UUID, dict]:
        """本人の CampaignList 表示設定辞書（色・非表示）を 1 クエリで返す（§4.11.3 / §4.13.4）。"""
        from permissions.list_pref_services import get_list_pref_map

        return get_list_pref_map(user, "campaign_list")

    @classmethod
    def get_activity_list_pref_map(cls, user) -> dict[uuid.UUID, dict]:
        """本人の ActivityList 表示設定辞書（色・非表示）を 1 クエリで返す（§4.11.3 / §4.13.4）。"""
        from permissions.list_pref_services import get_list_pref_map

        return get_list_pref_map(user, "activity_list")
