"""ACL 導入前後の件数差分試算・移行ブロッカー検査・ロール未設定ユーザー検出（§9.2〜§9.2.2）。

本モジュールの処理はすべて読み取り専用で、DB を変更しない。
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import Q
from django.utils import timezone

SNAPSHOT_FORMAT_VERSION = 1

ENTITY_KINDS: tuple[tuple[str, str], ...] = (
    ("deals", "案件"),
    ("persons", "パーソン"),
    ("quotations", "見積書"),
    ("invoices", "請求書"),
    ("activities", "活動"),
    ("campaigns", "キャンペーン"),
)

LEGACY_BYPASS_PERMS: tuple[tuple[str, str], ...] = (
    ("deals", "view_all_deals"),
    ("deals", "edit_all_deals"),
    ("contacts", "edit_all_contacts"),
    ("mailings", "view_all_campaigns"),
    ("activities", "view_all_activities"),
    ("activities", "edit_all_activities"),
)


def _norm_id(val: Any) -> str:
    """UUID / 整数 PK をハイフンあり UUID または文字列へ正規化する（SQLite/PG 両対応）。"""
    if val is None:
        return ""
    if isinstance(val, uuid.UUID):
        return str(val)
    raw = str(val).strip()
    if len(raw) in (32, 36):
        try:
            return str(uuid.UUID(raw))
        except (ValueError, TypeError):
            pass
    return raw


def _display_name_from_row(username: str, last_name: str, first_name: str) -> str:
    full = f"{(last_name or '').strip()} {(first_name or '').strip()}".strip()
    return full or username


@dataclass
class PreMigrationAuditResult:
    generated_at: str
    active_superuser_count: int
    blockers: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[dict[str, Any]] = field(default_factory=list)
    roleless_active_users: list[dict[str, Any]] = field(default_factory=list)
    legacy_bypass_holders: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    problematic_owner_summary: dict[str, int] = field(default_factory=dict)
    user_rows: list[dict[str, Any]] = field(default_factory=list)

    def to_snapshot_dict(self) -> dict[str, Any]:
        return {
            "format_version": SNAPSHOT_FORMAT_VERSION,
            "generated_at": self.generated_at,
            "active_superuser_count": self.active_superuser_count,
            "blockers": self.blockers,
            "warnings": self.warnings,
            "roleless_active_users": self.roleless_active_users,
            "legacy_bypass_holders": self.legacy_bypass_holders,
            "problematic_owner_summary": self.problematic_owner_summary,
            "users": {
                str(row["user_id"]): {
                    "user_id": row["user_id"],
                    "username": row["username"],
                    "display_name": row["display_name"],
                    "is_superuser": row["is_superuser"],
                    "role_id": row["role_id"],
                    "visible_ids": row["visible_ids"],
                    "counts": row["counts"],
                }
                for row in self.user_rows
            },
        }


def collect_pre_migration_audit() -> PreMigrationAuditResult:
    """移行前（main の DB 構造のみ）を生 SQL で読み取り、今の件数・停止要因・ロール未設定者を返す。"""
    generated_at = timezone.now().isoformat()

    with connection.cursor() as cursor:
        # 1. ユーザー
        cursor.execute(
            """
            SELECT id, username, is_active, is_superuser, role_id, last_name, first_name
            FROM accounts_customuser
            ORDER BY username, id
            """
        )
        all_users: dict[int, dict[str, Any]] = {}
        active_users: list[dict[str, Any]] = []
        active_superuser_count = 0
        roleless_active_users: list[dict[str, Any]] = []

        for uid, username, is_active, is_su, role_id, last_name, first_name in cursor.fetchall():
            is_active_b = bool(is_active)
            is_su_b = bool(is_su)
            uinfo = {
                "id": int(uid),
                "username": username,
                "display_name": _display_name_from_row(username, last_name, first_name),
                "is_active": is_active_b,
                "is_superuser": is_su_b,
                "role_id": role_id,
            }
            all_users[int(uid)] = uinfo
            if is_active_b:
                active_users.append(uinfo)
                if is_su_b:
                    active_superuser_count += 1
                elif role_id is None:
                    roleless_active_users.append(
                        {
                            "user_id": int(uid),
                            "username": username,
                            "display_name": uinfo["display_name"],
                        }
                    )

        # 2. グループ・権限
        cursor.execute(
            """
            SELECT p.id, ct.app_label, p.codename
            FROM auth_permission p
            INNER JOIN django_content_type ct ON ct.id = p.content_type_id
            """
        )
        perm_by_id: dict[int, tuple[str, str]] = {
            int(pid): (app_label, codename) for pid, app_label, codename in cursor.fetchall()
        }

        cursor.execute("SELECT id, name FROM auth_group")
        group_name_by_id: dict[int, str] = {int(gid): name for gid, name in cursor.fetchall()}

        cursor.execute("SELECT group_id, permission_id FROM auth_group_permissions")
        group_perms: dict[int, set[tuple[str, str]]] = {}
        for gid, pid in cursor.fetchall():
            if int(pid) in perm_by_id:
                group_perms.setdefault(int(gid), set()).add(perm_by_id[int(pid)])

        cursor.execute("SELECT customuser_id, group_id FROM accounts_customuser_groups")
        user_groups: dict[int, set[int]] = {}
        for uid, gid in cursor.fetchall():
            user_groups.setdefault(int(uid), set()).add(int(gid))

        cursor.execute("SELECT customuser_id, permission_id FROM accounts_customuser_user_permissions")
        user_direct_perms: dict[int, set[tuple[str, str]]] = {}
        for uid, pid in cursor.fetchall():
            if int(pid) in perm_by_id:
                user_direct_perms.setdefault(int(uid), set()).add(perm_by_id[int(pid)])

        # 3. 業務データ（main 互換列のみ参照）
        cursor.execute("SELECT id, owner_id FROM deals_deal")
        deals: list[tuple[str, int | None]] = [
            (_norm_id(did), int(oid) if oid is not None else None)
            for did, oid in cursor.fetchall()
        ]
        deal_owner_by_id: dict[str, int | None] = dict(deals)
        all_deal_ids = {did for did, _ in deals}

        cursor.execute("SELECT deal_id, user_id FROM deals_dealuser WHERE user_id IS NOT NULL")
        deal_users_by_user: dict[int, set[str]] = {}
        for did, uid in cursor.fetchall():
            deal_users_by_user.setdefault(int(uid), set()).add(_norm_id(did))

        cursor.execute("SELECT id FROM persons_person")
        all_person_ids = {_norm_id(pid) for (pid,) in cursor.fetchall()}

        cursor.execute("SELECT id, deal_id, created_by_id FROM quotations_quotation")
        quotations: list[tuple[str, str | None, int | None]] = [
            (
                _norm_id(qid),
                _norm_id(did) if did is not None else None,
                int(cby) if cby is not None else None,
            )
            for qid, did, cby in cursor.fetchall()
        ]
        all_quotation_ids = {qid for qid, _, _ in quotations}

        cursor.execute("SELECT id, deal_id, created_by_id FROM quotations_invoice")
        invoices: list[tuple[str, str | None, int | None]] = [
            (
                _norm_id(iid),
                _norm_id(did) if did is not None else None,
                int(cby) if cby is not None else None,
            )
            for iid, did, cby in cursor.fetchall()
        ]
        all_invoice_ids = {iid for iid, _, _ in invoices}

        cursor.execute("SELECT id, created_by_id FROM mailings_campaign")
        campaigns: list[tuple[str, int | None]] = [
            (_norm_id(cid), int(cby) if cby is not None else None)
            for cid, cby in cursor.fetchall()
        ]
        all_campaign_ids = {cid for cid, _ in campaigns}

        cursor.execute(
            "SELECT id, deal_id, campaign_id, created_by_id, user_id FROM activities_activity"
        )
        activities: list[tuple[str, str | None, str | None, int | None, int | None]] = [
            (
                _norm_id(aid),
                _norm_id(did) if did is not None else None,
                _norm_id(cid) if cid is not None else None,
                int(cby) if cby is not None else None,
                int(uid) if uid is not None else None,
            )
            for aid, did, cid, cby, uid in cursor.fetchall()
        ]
        all_activity_ids = {aid for aid, _, _, _, _ in activities}

        cursor.execute(
            "SELECT activity_id, user_id FROM activities_activityuser WHERE user_id IS NOT NULL"
        )
        activity_users_by_user: dict[int, set[str]] = {}
        for aid, uid in cursor.fetchall():
            activity_users_by_user.setdefault(int(uid), set()).add(_norm_id(aid))

        cursor.execute("SELECT id, user_id FROM cards_originalimage")
        originals: list[tuple[str, int | None]] = [
            (_norm_id(oid), int(uid) if uid is not None else None)
            for oid, uid in cursor.fetchall()
        ]

    # 4. 移行停止要因（ブロッカー）と警告の収集
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    needs_default_setup = bool(
        deals
        or all_person_ids
        or any(did is None for _, did, _ in quotations)
        or any(iid is None for _, iid, _ in invoices)
        or campaigns
        or any(did is None and cid is None for _, did, cid, _, _ in activities)
    )
    if needs_default_setup and active_superuser_count == 0:
        blockers.append(
            {
                "code": "no_active_superuser",
                "title": "有効なスーパーユーザーが 0 人",
                "count": 0,
                "ids": [],
                "detail": "初期 ACL・デフォルトリスト作成を伴うデータ移行で migrate が停止します。",
            }
        )

    both_target_act_ids = [
        aid for aid, did, cid, _, _ in activities if did is not None and cid is not None
    ]
    if both_target_act_ids:
        blockers.append(
            {
                "code": "activity_both_deal_and_campaign",
                "title": "案件とキャンペーンの両方を持つ活動（activities 0009 停止要因）",
                "count": len(both_target_act_ids),
                "ids": both_target_act_ids,
                "detail": "どちらかの紐付けを事前に解除する必要があります。",
            }
        )

    missing_act_owner_ids: list[str] = []
    retired_act_owner_count = 0
    for aid, did, _cid, cby_id, uid in activities:
        deal_owner_id = deal_owner_by_id.get(did) if did is not None else None
        resolved_id = cby_id or uid or deal_owner_id
        if resolved_id is None:
            missing_act_owner_ids.append(aid)
        else:
            u = all_users.get(resolved_id)
            if u is None or not u["is_active"]:
                retired_act_owner_count += 1

    if missing_act_owner_ids:
        blockers.append(
            {
                "code": "activity_no_owner_candidate",
                "title": "作成者・実施者・案件担当者のすべてが空の活動（activities 0009 停止要因）",
                "count": len(missing_act_owner_ids),
                "ids": missing_act_owner_ids,
                "detail": "移行前に実施者または作成者（あるいは案件担当者）を設定する必要があります。",
            }
        )

    missing_camp_cby_ids = [cid for cid, cby_id in campaigns if cby_id is None]
    if missing_camp_cby_ids:
        blockers.append(
            {
                "code": "campaign_no_created_by",
                "title": "作成者(created_by)が空のキャンペーン（mailings 0014 停止要因）",
                "count": len(missing_camp_cby_ids),
                "ids": missing_camp_cby_ids,
                "detail": "移行前に created_by を設定する必要があります。",
            }
        )

    null_cby_q = sum(1 for _, _, cby_id in quotations if cby_id is None)
    null_cby_i = sum(1 for _, _, cby_id in invoices if cby_id is None)
    if null_cby_q or null_cby_i:
        warnings.append(
            {
                "code": "documents_null_created_by",
                "title": "作成者(created_by)が空の見積書・請求書（移行時にスーパーユーザー仮設定）",
                "count": null_cby_q + null_cby_i,
                "detail": f"見積書 {null_cby_q} 件・請求書 {null_cby_i} 件。移行後に一覧から正式な担当者へ付け替えてください。",
            }
        )

    deal_empty_owner = sum(1 for _, oid in deals if oid is None)
    deal_retired_owner = sum(
        1 for _, oid in deals if oid is not None and not all_users.get(oid, {}).get("is_active", False)
    )
    quot_retired_cby = sum(
        1 for _, _, cby_id in quotations if cby_id is not None and not all_users.get(cby_id, {}).get("is_active", False)
    )
    inv_retired_cby = sum(
        1 for _, _, cby_id in invoices if cby_id is not None and not all_users.get(cby_id, {}).get("is_active", False)
    )
    camp_retired_cby = sum(
        1 for _, cby_id in campaigns if cby_id is not None and not all_users.get(cby_id, {}).get("is_active", False)
    )
    orig_retired_user = sum(
        1 for _, uid in originals if uid is None or not all_users.get(uid, {}).get("is_active", False)
    )

    problematic_owner_summary = {
        "deal_empty_owner": deal_empty_owner,
        "deal_retired_owner": deal_retired_owner,
        "quotation_null_or_retired_creator": null_cby_q + quot_retired_cby,
        "invoice_null_or_retired_creator": null_cby_i + inv_retired_cby,
        "campaign_null_or_retired_creator": len(missing_camp_cby_ids) + camp_retired_cby,
        "activity_missing_or_retired_owner": len(missing_act_owner_ids) + retired_act_owner_count,
        "original_image_retired_or_missing_user": orig_retired_user,
    }

    # 5. 旧全件バイパス権限保持者と各ユーザーの「今の件数」計算
    legacy_bypass_holders: dict[str, list[dict[str, Any]]] = {
        f"{app}.{code}": [] for app, code in LEGACY_BYPASS_PERMS
    }
    legacy_bypass_holders["group:document_admin"] = []

    deals_by_owner: dict[int, set[str]] = {}
    for did, oid in deals:
        if oid is not None:
            deals_by_owner.setdefault(oid, set()).add(did)

    quots_by_cby_no_deal: dict[int, set[str]] = {}
    for qid, did, cby_id in quotations:
        if did is None and cby_id is not None:
            quots_by_cby_no_deal.setdefault(cby_id, set()).add(qid)

    invs_by_cby_no_deal: dict[int, set[str]] = {}
    for iid, did, cby_id in invoices:
        if did is None and cby_id is not None:
            invs_by_cby_no_deal.setdefault(cby_id, set()).add(iid)

    camps_by_cby: dict[int, set[str]] = {}
    for cid, cby_id in campaigns:
        if cby_id is not None:
            camps_by_cby.setdefault(cby_id, set()).add(cid)

    acts_by_user: dict[int, set[str]] = {}
    acts_by_deal: dict[str, set[str]] = {}
    acts_by_campaign: dict[str, set[str]] = {}
    for aid, did, cid, _cby_id, uid in activities:
        if uid is not None:
            acts_by_user.setdefault(uid, set()).add(aid)
        if did is not None:
            acts_by_deal.setdefault(did, set()).add(aid)
        if cid is not None:
            acts_by_campaign.setdefault(cid, set()).add(aid)

    quots_by_deal: dict[str, set[str]] = {}
    for qid, did, _ in quotations:
        if did is not None:
            quots_by_deal.setdefault(did, set()).add(qid)

    invs_by_deal: dict[str, set[str]] = {}
    for iid, did, _ in invoices:
        if did is not None:
            invs_by_deal.setdefault(did, set()).add(iid)

    user_rows: list[dict[str, Any]] = []
    for u in active_users:
        uid = u["id"]
        gids = user_groups.get(uid, set())
        gnames = {group_name_by_id[gid] for gid in gids if gid in group_name_by_id}
        perms: set[tuple[str, str]] = set(user_direct_perms.get(uid, set()))
        for gid in gids:
            perms.update(group_perms.get(gid, set()))

        for app, code in LEGACY_BYPASS_PERMS:
            if u["is_superuser"] or (app, code) in perms:
                legacy_bypass_holders[f"{app}.{code}"].append(
                    {"user_id": uid, "username": u["username"], "display_name": u["display_name"]}
                )
        if u["is_superuser"] or "document_admin" in gnames:
            legacy_bypass_holders["group:document_admin"].append(
                {"user_id": uid, "username": u["username"], "display_name": u["display_name"]}
            )

        def has_perm(app: str, code: str) -> bool:
            return u["is_superuser"] or (app, code) in perms

        # main の visible_deals_for(user)（view_all_deals OR owner OR deal_users）
        if has_perm("deals", "view_all_deals"):
            raw_deal_ids = set(all_deal_ids)
        else:
            raw_deal_ids = set(deals_by_owner.get(uid, set())) | set(deal_users_by_user.get(uid, set()))

        visible_deals = set(raw_deal_ids) if has_perm("deals", "view_deal") else set()
        visible_persons = set(all_person_ids) if has_perm("persons", "view_person") else set()

        is_doc_admin = u["is_superuser"] or ("document_admin" in gnames)
        if is_doc_admin:
            visible_quotations = set(all_quotation_ids)
            visible_invoices = set(all_invoice_ids)
        else:
            if has_perm("quotations", "view_quotation"):
                visible_quotations = set(quots_by_cby_no_deal.get(uid, set()))
                for did in raw_deal_ids:
                    visible_quotations.update(quots_by_deal.get(did, set()))
            else:
                visible_quotations = set()

            if has_perm("quotations", "view_invoice"):
                visible_invoices = set(invs_by_cby_no_deal.get(uid, set()))
                for did in raw_deal_ids:
                    visible_invoices.update(invs_by_deal.get(did, set()))
            else:
                visible_invoices = set()

        # main の visible_campaigns_for(user)
        if has_perm("mailings", "view_all_campaigns"):
            raw_campaign_ids = set(all_campaign_ids)
        else:
            raw_campaign_ids = set(camps_by_cby.get(uid, set()))
        visible_campaigns = set(raw_campaign_ids) if has_perm("mailings", "view_campaign") else set()

        # main の visible_activities_for(user)
        if not has_perm("activities", "view_activity"):
            visible_activities = set()
        elif has_perm("activities", "view_all_activities"):
            visible_activities = set(all_activity_ids)
        else:
            visible_activities = set(acts_by_user.get(uid, set())) | set(
                activity_users_by_user.get(uid, set())
            )
            for did in raw_deal_ids:
                visible_activities.update(acts_by_deal.get(did, set()))
            for cid in raw_campaign_ids:
                visible_activities.update(acts_by_campaign.get(cid, set()))

        visible_ids = {
            "deals": sorted(visible_deals),
            "persons": sorted(visible_persons),
            "quotations": sorted(visible_quotations),
            "invoices": sorted(visible_invoices),
            "activities": sorted(visible_activities),
            "campaigns": sorted(visible_campaigns),
        }
        counts = {k: len(v) for k, v in visible_ids.items()}
        user_rows.append(
            {
                "user_id": uid,
                "username": u["username"],
                "display_name": u["display_name"],
                "is_superuser": u["is_superuser"],
                "role_id": u["role_id"],
                "visible_ids": visible_ids,
                "counts": counts,
            }
        )

    return PreMigrationAuditResult(
        generated_at=generated_at,
        active_superuser_count=active_superuser_count,
        blockers=blockers,
        warnings=warnings,
        roleless_active_users=roleless_active_users,
        legacy_bypass_holders=legacy_bypass_holders,
        problematic_owner_summary=problematic_owner_summary,
        user_rows=user_rows,
    )


def save_pre_migration_snapshot(result: PreMigrationAuditResult, output_path: str | Path) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result.to_snapshot_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def load_pre_migration_snapshot(snapshot_path: str | Path) -> dict[str, Any]:
    path = Path(snapshot_path)
    if not path.is_file():
        raise ValidationError(f"移行前スナップショットファイルが見つかりません: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValidationError(f"スナップショットファイルの読み込みに失敗しました: {exc}") from exc
    if not isinstance(data, dict) or data.get("format_version") != SNAPSHOT_FORMAT_VERSION:
        raise ValidationError("スナップショットファイルの形式が不正です。")
    if not isinstance(data.get("users"), dict):
        raise ValidationError("スナップショットファイルに users データがありません。")
    return data


def _current_visible_ids_for_user(user) -> dict[str, set[str]]:
    """移行後（現行 ACL ロジック）におけるユーザーの閲覧可能 ID 集合を返す。"""
    from activities.permissions import visible_activities_for
    from deals.models import Deal
    from mailings.models import Campaign
    from mailings.services.permissions import visible_campaigns_for
    from persons.models import Person
    from quotations.permissions import visible_invoices_for, visible_quotations_for

    if not user or not getattr(user, "is_active", False):
        return {k: set() for k, _ in ENTITY_KINDS}

    return {
        "deals": {str(pk) for pk in Deal.objects.visible_for(user).values_list("pk", flat=True)},
        "persons": {str(pk) for pk in Person.objects.visible_for(user).values_list("pk", flat=True)},
        "quotations": {str(pk) for pk in visible_quotations_for(user).values_list("pk", flat=True)},
        "invoices": {str(pk) for pk in visible_invoices_for(user).values_list("pk", flat=True)},
        "activities": {str(pk) for pk in visible_activities_for(user).values_list("pk", flat=True)},
        "campaigns": {
            str(pk)
            for pk in visible_campaigns_for(user, Campaign.objects.all()).values_list("pk", flat=True)
        },
    }


def roleless_active_user_q() -> Q:
    """承認待ちになる有効ユーザー（非スーパーユーザーかつロール未設定）の共通条件（§9.2.1(4)(c)）。"""
    return Q(is_active=True, is_superuser=False, role__isnull=True)


def eligible_active_user_q() -> Q:
    """担当者候補に選べる有効ユーザー（スーパーユーザーまたはロール設定済み）の共通条件。"""
    return Q(is_active=True) & (Q(is_superuser=True) | Q(role__isnull=False))


def is_roleless_active_user(user) -> bool:
    """user がロール未設定の有効非スーパーユーザーか判定する（roleless_active_user_q と同義）。"""
    if user is None or not getattr(user, "is_active", False):
        return False
    if getattr(user, "is_superuser", False):
        return False
    return getattr(user, "role_id", None) is None


def list_roleless_active_users() -> list[dict[str, Any]]:
    """ロール未設定の有効な非スーパーユーザー一覧を返す（§9.2.1(4)(c)）。"""
    User = get_user_model()
    qs = (
        User.objects.filter(roleless_active_user_q())
        .select_related("department")
        .order_by("username", "id")
    )
    return [
        {
            "user_id": u.pk,
            "username": u.username,
            "display_name": u.display_name,
            "email": u.email,
            "department_name": u.department.name if u.department else "-",
        }
        for u in qs
    ]


@dataclass
class PostMigrationDiffResult:
    snapshot_generated_at: str
    evaluated_at: str
    user_diffs: list[dict[str, Any]]
    problematic_owner_summary: dict[str, int]
    roleless_active_users: list[dict[str, Any]]


def compare_with_pre_migration_snapshot(
    snapshot_data: dict[str, Any],
) -> PostMigrationDiffResult:
    """移行前スナップショットと現行 ACL 判定結果をユーザー別に比較する（読み取り専用）。"""
    from permissions.owner_migration_services import get_problematic_owner_counts

    User = get_user_model()
    snapshot_users: dict[str, dict[str, Any]] = snapshot_data.get("users") or {}

    current_users_by_id: dict[int, Any] = {
        u.pk: u
        for u in User.objects.select_related("role", "department").order_by("username", "id")
    }

    target_ids: list[int] = sorted(
        {int(k) for k in snapshot_users.keys() if str(k).isdigit()}
        | {uid for uid, u in current_users_by_id.items() if u.is_active}
    )

    user_diffs: list[dict[str, Any]] = []
    for uid in target_ids:
        snap_entry = snapshot_users.get(str(uid))
        user_obj = current_users_by_id.get(uid)
        if user_obj is not None:
            username = user_obj.username
            display_name = user_obj.display_name
            is_active = bool(user_obj.is_active)
            is_superuser = bool(user_obj.is_superuser)
            role_name = user_obj.role.name if user_obj.role else ("スーパーユーザー" if is_superuser else "未設定")
        elif snap_entry is not None:
            username = snap_entry.get("username", f"id:{uid}")
            display_name = snap_entry.get("display_name", username)
            is_active = False
            is_superuser = bool(snap_entry.get("is_superuser", False))
            role_name = "削除/不在"
        else:
            continue

        snap_visible = (snap_entry or {}).get("visible_ids") or {}
        after_sets = _current_visible_ids_for_user(user_obj)

        metrics: dict[str, dict[str, int]] = {}
        for kind_key, _kind_label in ENTITY_KINDS:
            before_set = {_norm_id(x) for x in (snap_visible.get(kind_key) or [])}
            after_set = {_norm_id(x) for x in (after_sets.get(kind_key) or set())}
            metrics[kind_key] = {
                "before": len(before_set),
                "after": len(after_set),
                "lost": len(before_set - after_set),
                "gained": len(after_set - before_set),
            }

        user_diffs.append(
            {
                "user_id": uid,
                "username": username,
                "display_name": display_name,
                "is_active": is_active,
                "is_superuser": is_superuser,
                "role_name": role_name,
                "in_snapshot": snap_entry is not None,
                "metrics": metrics,
            }
        )

    user_diffs.sort(key=lambda r: (r["username"], r["user_id"]))

    return PostMigrationDiffResult(
        snapshot_generated_at=str(snapshot_data.get("generated_at", "")),
        evaluated_at=timezone.now().isoformat(),
        user_diffs=user_diffs,
        problematic_owner_summary=get_problematic_owner_counts(),
        roleless_active_users=list_roleless_active_users(),
    )
