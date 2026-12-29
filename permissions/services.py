"""AccessList 権限展開・影響範囲特定の一元化サービス（ACL設計方針 v1.29 §5 / §6.2 / §6.5 / §7.3）。"""

from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
import logging
import threading
from typing import Iterable
import uuid

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from accounts.models import CustomUser, Department, UserGroup

from .models import AccessList, AccessListUserRole, ACLEntry, AclPermissionLevel, AclRole

logger = logging.getLogger(__name__)

ACL_REBUILD_FAILED_ACTION = "acl_rebuild_failed"
_VALID_ROLE_VALUES = frozenset({choice.value for choice in AclRole})
_acl_rebuild_state = threading.local()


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
            user_ct_id = cts["user"].pk
            dept_ct_id = cts["department"].pk
            ug_ct_id = cts["user_group"].pk

            # 有効ユーザーを 1 クエリで読み込み、所属部署ごとに索引化（無効ユーザーは除外）
            active_user_ids: set[int] = set()
            ordered_active_user_ids: list[int] = []
            users_by_dept_id: dict[int, list[int]] = {}
            for uid, dept_id in CustomUser.objects.filter(is_active=True).values_list(
                "id", "department_id"
            ):
                active_user_ids.add(uid)
                ordered_active_user_ids.append(uid)
                if dept_id is not None:
                    users_by_dept_id.setdefault(dept_id, []).append(uid)

            # 部署エントリが存在する場合のみ部署ツリーを読み込む（descendants() は使わない）
            has_dept_entry = any(
                not e.is_all_users and e.target_content_type_id == dept_ct_id
                for e in entries
            )
            parent_by_id: dict[int, int | None] = {}
            children_by_parent: dict[int, list[int]] = {}
            if has_dept_entry:
                parent_by_id, children_by_parent = (
                    dept_tree if dept_tree is not None else _load_department_tree()
                )

            # UserGroup エントリがある場合は有効メンバーを 1 クエリで一括取得
            ug_uuids = []
            for e in entries:
                if not e.is_all_users and e.target_content_type_id == ug_ct_id:
                    parsed_ug = _parse_uuid_id(e.target_object_id)
                    if parsed_ug is not None:
                        ug_uuids.append(parsed_ug)

            members_by_ug_id: dict[uuid.UUID, list[int]] = {}
            if ug_uuids:
                through_model = UserGroup.members.through
                for ug_id, member_uid in through_model.objects.filter(
                    usergroup_id__in=ug_uuids,
                    customuser__is_active=True,
                ).values_list("usergroup_id", "customuser_id"):
                    members_by_ug_id.setdefault(ug_id, []).append(member_uid)

            # 並び順昇順・先勝ちでユーザーごとの権限レベルを評価（§5.1）
            resolved_levels: dict[int, str] = {}
            for entry in entries:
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
