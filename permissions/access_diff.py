"""アクセス権変更確認画面用の閲覧差分算出・ページ分割の共通ヘルパー（ACL設計方針 v1.29 §4.12.4 / §4.13）。"""

from __future__ import annotations

from dataclasses import dataclass

from django.core.paginator import Paginator

from permissions.models import AccessListUserRole, AclRole

ACCESS_DIFF_PER_PAGE = 30


@dataclass(frozen=True)
class AccessDiffViewerRow:
    """アクセス権変更の確認画面に表示する 1 ユーザー行（§4.12.4）。"""

    user: object
    display_name: str
    username: str
    department_name: str
    role_label: str


@dataclass(frozen=True)
class AccessDiffResult:
    """変更前後で閲覧可能ユーザーが変わる一覧（§4.12.4）。"""

    before_label: str
    after_label: str
    lost_viewers: tuple[AccessDiffViewerRow, ...]
    gained_viewers: tuple[AccessDiffViewerRow, ...]


def make_diff_viewer_row(user, role_label: str) -> AccessDiffViewerRow:
    """確認画面の 1 行分の表示情報を組み立てる。"""
    dept = getattr(user, "department", None)
    return AccessDiffViewerRow(
        user=user,
        display_name=getattr(user, "display_name", "") or str(user),
        username=getattr(user, "username", ""),
        department_name=dept.name if dept is not None else "-",
        role_label=role_label,
    )


def viewer_map_for_access_list(access_list_id) -> dict:
    """指定 AccessList の ACL で閲覧可能な有効非スーパーユーザーを {user_id: AccessDiffViewerRow} で返す。"""
    if access_list_id is None:
        return {}
    role_labels = dict(AclRole.choices)
    rows = AccessListUserRole.objects.filter(
        access_list_id=access_list_id,
        user__is_active=True,
        user__is_superuser=False,
    ).select_related("user", "user__department")
    return {
        row.user_id: make_diff_viewer_row(
            row.user, role_labels.get(row.role, row.role)
        )
        for row in rows
    }


def compute_access_diff(
    *,
    before_map: dict,
    before_label: str,
    after_map: dict,
    after_label: str,
    protected_user_ids=(),
) -> AccessDiffResult:
    """変更前後の閲覧範囲差分を算出する（特例除外ユーザー・スーパーユーザー除外）。"""
    protected = set(protected_user_ids or ())
    lost_viewers = [
        row
        for uid, row in before_map.items()
        if uid not in after_map and uid not in protected
    ]
    gained_viewers = [
        row for uid, row in after_map.items() if uid not in before_map
    ]

    sort_key = lambda r: (r.display_name, r.username)
    lost_viewers.sort(key=sort_key)
    gained_viewers.sort(key=sort_key)

    return AccessDiffResult(
        before_label=before_label,
        after_label=after_label,
        lost_viewers=tuple(lost_viewers),
        gained_viewers=tuple(gained_viewers),
    )


def paginate_access_diff(
    request, diff: AccessDiffResult, *, per_page: int = ACCESS_DIFF_PER_PAGE
) -> dict:
    """確認画面の閲覧差分一覧（失う人・得る人）をページ分割してコンテキスト辞書を返す。"""
    lost_paginator = Paginator(diff.lost_viewers, per_page)
    gained_paginator = Paginator(diff.gained_viewers, per_page)
    lost_page = lost_paginator.get_page(request.GET.get("page_lost"))
    gained_page = gained_paginator.get_page(request.GET.get("page_gained"))
    return {
        "diff": diff,
        "lost_page": lost_page,
        "gained_page": gained_page,
        "lost_count": len(diff.lost_viewers),
        "gained_count": len(diff.gained_viewers),
    }
