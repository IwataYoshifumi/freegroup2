"""LDAP ユーザー・部署の夜間同期処理（ACL設計方針 v1.28 §6.6 / 指示書 1-3b）。

実行順序：
  1. 部署の読み込み（1-2 の処理を呼び出し。ou 検索起点未設定かつ attribute モード時はスキップ）
  2. FG2 にいる有効な LDAP ユーザーの所属確認（固定ID優先→ログイン名）
  3. 必要な場合のみ管理者へサマリーメールを 1 通送信し、ActionLog に記録する。

本モジュールはトップレベルで python-ldap を import しない（fetch_ldap_users 内部のみ）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from typing import Callable, Iterable, Sequence

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from actionlogs.models import ActionLog
from contacts.models import Contact
from persons.models import Person

from .constants import AuthSource
from .ldap_ou_sync import (
    DEFAULT_OU_PAGE_SIZE,
    LdapOuEntry,
    LdapOuImportError,
    OuImportResult,
    dn_match_key,
    get_ldap_ou_search_base,
    is_ldap_backend_enabled,
    parse_ldap_uid,
    run_ldap_ou_import,
)
from .ldap_sync import (
    _extract_attr_str,
    _get_ldap_active_state,
    get_ldap_department_source,
    has_successful_ldap_ou_import,
    resolve_ldap_user_department,
)
from .login_security.notifications import _format_jst, notify_ldap_sync_summary
from .models import CustomUser

logger = logging.getLogger(__name__)

LDAP_SYNC_EXECUTED_ACTION = "ldap_sync_executed"


class LdapNightlySyncError(Exception):
    """夜間 LDAP 確認で安全のため全体処理を中止すべきときの例外。"""


@dataclass(frozen=True)
class LdapUserRecord:
    """LDAP から取得した 1 名分のユーザー情報。"""

    dn: str
    username: str
    ldap_uid: str | None
    attrs: dict


@dataclass
class NightlyLdapSyncResult:
    """夜間 LDAP 同期（部署読み込み + ユーザー確認）の結果。"""

    dry_run: bool = False
    skipped_local: bool = False
    department_source: str = "attribute"

    # 部署読み込み側
    ou_import_skipped: bool = False
    ou_import_error: str = ""
    ou_result: OuImportResult | None = None
    newly_missing_ous: list[dict] = field(default_factory=list)
    newly_created_duplicates: list[dict] = field(default_factory=list)

    # ユーザー確認側
    user_sync_skipped_reason: str = ""
    user_sync_error: str = ""
    user_target_count: int = 0
    user_found_count: int = 0
    uid_linked_users: list[dict] = field(default_factory=list)
    department_changed: list[dict] = field(default_factory=list)
    department_cleared: list[dict] = field(default_factory=list)
    missing_users: list[dict] = field(default_factory=list)
    uid_mismatch_users: list[dict] = field(default_factory=list)
    ldap_disabled_users: list[dict] = field(default_factory=list)
    manual_dept_users: list[dict] = field(default_factory=list)
    user_errors: list[dict] = field(default_factory=list)

    # 通知・ステータス
    mail_sent: bool = False
    mail_should_send: bool = False
    status: str = "success"

    def to_actionlog_data(self) -> dict:
        ou_missing = self.ou_result.missing if self.ou_result else []
        ou_dups = self.ou_result.duplicates if self.ou_result else []
        return {
            "status": self.status,
            "success": self.status == "success",
            "dry_run": self.dry_run,
            "department_source": self.department_source,
            "ou_import_skipped": self.ou_import_skipped,
            "ou_import_error": self.ou_import_error,
            "ou_added_count": len(self.ou_result.added) if self.ou_result else 0,
            "ou_renamed_count": len(self.ou_result.renamed) if self.ou_result else 0,
            "ou_moved_count": len(self.ou_result.moved) if self.ou_result else 0,
            "ou_missing_count": len(ou_missing),
            "ou_duplicate_count": len(ou_dups),
            "missing_department_ids": [item["department_id"] for item in ou_missing],
            "duplicate_dns": [dn_match_key(item["dn"]) for item in ou_dups],
            "user_sync_skipped_reason": self.user_sync_skipped_reason,
            "user_sync_error": self.user_sync_error,
            "user_target_count": self.user_target_count,
            "user_found_count": self.user_found_count,
            "uid_linked_count": len(self.uid_linked_users),
            "department_changed_count": len(self.department_changed),
            "department_cleared_count": len(self.department_cleared),
            "missing_user_count": len(self.missing_users),
            "uid_mismatch_count": len(self.uid_mismatch_users),
            "ldap_disabled_count": len(self.ldap_disabled_users),
            "manual_dept_user_count": len(self.manual_dept_users),
            "user_error_count": len(self.user_errors),
            "mail_sent": self.mail_sent,
            "error": self.ou_import_error or self.user_sync_error or "",
        }


# ======================================================================
# 設定・LDAP ユーザー取得（python-ldap の import は本関数内に限定）
# ======================================================================


def get_ldap_user_search_base() -> str:
    """LDAP ユーザー検索のベース DN を取得する。"""
    val = getattr(settings, "LDAP_USER_SEARCH_BASE", None)
    if val is None:
        val = os.getenv("LDAP_USER_SEARCH_BASE", "")
    return str(val).strip()


def get_ldap_username_attr() -> str:
    """LDAP ユーザー名突合属性（sAMAccountName / uid 等）を取得する。"""
    val = getattr(settings, "LDAP_USER_USERNAME_ATTR", None)
    if val is None:
        val = os.getenv("LDAP_USER_USERNAME_ATTR", "sAMAccountName")
    return str(val).strip() or "sAMAccountName"


def fetch_ldap_users(
    search_base: str | None = None,
    *,
    username_attr: str | None = None,
    server_uri: str | None = None,
    bind_dn: str | None = None,
    bind_password: str | None = None,
    page_size: int = DEFAULT_OU_PAGE_SIZE,
) -> list[LdapUserRecord]:
    """LDAP から search_base 配下のユーザーをページングで全件取得する。

    途中でエラーが発生した場合は例外（LdapNightlySyncError）を送出し、部分結果を返さない。
    """
    base = (search_base if search_base is not None else get_ldap_user_search_base()).strip()
    if not base:
        raise LdapNightlySyncError("LDAP ユーザー検索ベース（LDAP_USER_SEARCH_BASE）が設定されていません。")

    u_attr = (username_attr if username_attr is not None else get_ldap_username_attr()).strip()

    uri = (
        server_uri
        if server_uri is not None
        else (getattr(settings, "AUTH_LDAP_SERVER_URI", None) or os.getenv("LDAP_SERVER_URI", ""))
    ).strip()
    if not uri:
        raise LdapNightlySyncError("LDAP サーバー URI（LDAP_SERVER_URI）が設定されていません。")

    b_dn = (
        bind_dn
        if bind_dn is not None
        else (getattr(settings, "AUTH_LDAP_BIND_DN", None) or os.getenv("LDAP_BIND_DN", ""))
    )
    b_pw = (
        bind_password
        if bind_password is not None
        else (getattr(settings, "AUTH_LDAP_BIND_PASSWORD", None) or os.getenv("LDAP_BIND_PASSWORD", ""))
    )

    if page_size <= 0:
        raise LdapNightlySyncError("page_size は 1 以上を指定してください。")

    try:
        import ldap
        from ldap.controls.libldap import SimplePagedResultsControl
    except ImportError as exc:
        raise LdapNightlySyncError(
            "python-ldap がインストールされていないため LDAP に接続できません。"
        ) from exc

    conn = None
    records: list[LdapUserRecord] = []
    try:
        conn = ldap.initialize(uri)
        conn.set_option(ldap.OPT_PROTOCOL_VERSION, ldap.VERSION3)
        conn.set_option(ldap.OPT_REFERRALS, 0)
        if b_dn:
            conn.simple_bind_s(b_dn, b_pw or "")
        else:
            conn.simple_bind_s("", "")

        cookie: bytes | str = b""
        seen_cookies: set[bytes | str] = set()
        attrs_to_fetch = [
            u_attr,
            "entryUUID",
            "objectGUID",
            "department",
            "departmentNumber",
            "userAccountControl",
            "nsAccountLock",
        ]
        ldap_filter = f"(&({u_attr}=*)(!(objectClass=computer)))"

        while True:
            page_control = SimplePagedResultsControl(True, size=page_size, cookie=cookie)
            msgid = conn.search_ext(
                base,
                ldap.SCOPE_SUBTREE,
                ldap_filter,
                attrlist=attrs_to_fetch,
                serverctrls=[page_control],
            )
            _, result_data, _, serverctrls = conn.result3(msgid)

            for dn, attrs in result_data:
                if dn is None:
                    continue
                attrs_dict = attrs or {}
                uname = _extract_attr_str(attrs_dict, u_attr)
                if not uname:
                    continue
                uid = parse_ldap_uid(attrs_dict)
                records.append(
                    LdapUserRecord(
                        dn=dn.strip(),
                        username=uname,
                        ldap_uid=uid,
                        attrs=attrs_dict,
                    )
                )

            pctrls = [
                ctrl
                for ctrl in (serverctrls or [])
                if ctrl.controlType == SimplePagedResultsControl.controlType
            ]
            if not pctrls:
                break
            cookie = pctrls[0].cookie
            if not cookie:
                break
            if cookie in seen_cookies:
                raise LdapNightlySyncError("LDAP ユーザーページング制御の cookie が重複し中断しました。")
            seen_cookies.add(cookie)
    except LdapNightlySyncError:
        raise
    except ldap.LDAPError as exc:
        raise LdapNightlySyncError(f"LDAP ユーザー検索に失敗しました: {exc}") from exc
    except Exception as exc:
        raise LdapNightlySyncError(f"LDAP ユーザー取得中に予期しないエラーが発生しました: {exc}") from exc
    finally:
        if conn is not None:
            try:
                conn.unbind_s()
            except Exception:
                pass

    return records


# ======================================================================
# ユーザー確認ロジック（LDAP 非依存で単体テスト可能）
# ======================================================================


def _get_previous_success_snapshot() -> tuple[set[int], set[str]]:
    """直近の夜間同期成功ログから、既知の消えた部署IDと重複DN集合を取得する。"""
    prev = (
        ActionLog.objects.filter(
            action=LDAP_SYNC_EXECUTED_ACTION,
            data__status="success",
        )
        .order_by("-created_at")
        .first()
    )
    if not prev or not isinstance(prev.data, dict):
        return set(), set()
    prev_missing_ids = {
        int(x) for x in prev.data.get("missing_department_ids", []) if isinstance(x, int)
    }
    prev_dup_dns = {
        str(x) for x in prev.data.get("duplicate_dns", []) if isinstance(x, str)
    }
    return prev_missing_ids, prev_dup_dns


def _collect_managed_counts(user_ids: Sequence[int]) -> tuple[dict[int, int], dict[int, int]]:
    """対象ユーザーの担当 Person（persons_managed）と Contact（contacts_managed）件数を集計する。"""
    if not user_ids:
        return {}, {}
    person_counts = {
        row["managed_by_id"]: row["cnt"]
        for row in (
            Person.objects.filter(managed_by_id__in=user_ids)
            .values("managed_by_id")
            .annotate(cnt=Count("id"))
        )
    }
    contact_counts = {
        row["managed_by_id"]: row["cnt"]
        for row in (
            Contact.objects.filter(managed_by_id__in=user_ids)
            .values("managed_by_id")
            .annotate(cnt=Count("id"))
        )
    }
    return person_counts, contact_counts


def _classify_new_ou_events(result: NightlyLdapSyncResult) -> None:
    """今回の部署読み込み結果から「今回新たに消えた ou」「今回新しくできた重複」を抽出する。"""
    if not result.ou_result:
        return
    prev_missing_ids, prev_dup_dns = _get_previous_success_snapshot()

    result.newly_missing_ous = [
        item
        for item in result.ou_result.missing
        if item["department_id"] not in prev_missing_ids
    ]

    added_or_renamed_keys = {
        dn_match_key(item["dn"])
        for item in (result.ou_result.added + result.ou_result.renamed)
    }
    result.newly_created_duplicates = [
        item
        for item in result.ou_result.duplicates
        if (
            dn_match_key(item["dn"]) in added_or_renamed_keys
            or dn_match_key(item["dn"]) not in prev_dup_dns
        )
    ]


def _should_send_admin_mail(result: NightlyLdapSyncResult) -> bool:
    """指示書 §4 のメール送信条件（いずれか該当時のみ True）。"""
    return bool(
        result.ou_import_error
        or result.user_sync_error
        or result.user_errors
        or result.missing_users
        or result.uid_mismatch_users
        or result.ldap_disabled_users
        or result.department_changed
        or result.newly_missing_ous
        or result.newly_created_duplicates
    )


def _format_sync_mail_body(result: NightlyLdapSyncResult, *, executed_at=None) -> str:
    """管理者宛通知メールの本文を組み立てる。"""
    lines = [
        "管理者各位",
        "",
        "夜間 LDAP 確認（sync_ldap）が実行されました。",
        f"・実行日時: {_format_jst(executed_at)}",
        f"・所属決定方式: {result.department_source}",
        "",
    ]

    if result.ou_import_error:
        lines.append(f"【部署読み込み失敗】\n  - {result.ou_import_error}\n")
    if result.user_sync_error:
        lines.append(f"【ユーザー検索エラー】\n  - {result.user_sync_error}\n")
    if result.user_errors:
        lines.append(f"【個別処理失敗 ({len(result.user_errors)}件)】")
        for err in result.user_errors:
            lines.append(f"  - {err['username']}: {err['error']}")
        lines.append("")

    if result.newly_missing_ous:
        lines.append(f"【今回消えた ou ({len(result.newly_missing_ous)}件)】")
        for item in result.newly_missing_ous:
            lines.append(f"  - {item['name']} (DN={item['dn'] or '空'})")
        lines.append("")

    if result.newly_created_duplicates:
        lines.append(f"【今回新しくできた手動部署との重複 ({len(result.newly_created_duplicates)}件)】")
        for item in result.newly_created_duplicates:
            lines.append(f"  - {item['name']} (LDAP DN={item['dn']})")
        lines.append("")

    if result.missing_users:
        lines.append(f"【LDAP から見つからないユーザー ({len(result.missing_users)}名)】")
        for u in result.missing_users:
            lines.append(
                f"  - {u['username']} ({u['display_name']}): "
                f"所属={u['department_name'] or 'なし'} / "
                f"担当パーソン={u['persons_managed_count']}件, "
                f"担当コンタクト={u['contacts_managed_count']}件"
            )
        lines.append("")

    if result.uid_mismatch_users:
        lines.append(f"【ログイン名は同じで固定IDが異なるユーザー ({len(result.uid_mismatch_users)}名)】")
        for u in result.uid_mismatch_users:
            lines.append(
                f"  - {u['username']}: 記録ID={u['recorded_uid']} / LDAP側ID={u['incoming_uid']}"
            )
        lines.append("")

    if result.ldap_disabled_users:
        lines.append(f"【LDAP 側で無効になっているユーザー ({len(result.ldap_disabled_users)}名)】")
        for u in result.ldap_disabled_users:
            lines.append(
                f"  - {u['username']} ({u['display_name']}): 所属={u['department_name'] or 'なし'}"
            )
        lines.append("")

    if result.department_changed:
        lines.append(
            f"【所属が変わったユーザー ({len(result.department_changed)}名 / "
            f"うち空欄化 {len(result.department_cleared)}名)】"
        )
        for u in result.department_changed:
            new_label = u["new_department_name"] or "（空欄）"
            lines.append(
                f"  - {u['username']} ({u['display_name']}): "
                f"{u['old_department_name'] or '（空欄）'} -> {new_label}"
            )
        lines.append("")

    # 重複・手動部署所属ユーザーはメール本文にも参考として記載
    all_duplicates = result.ou_result.duplicates if result.ou_result else []
    if all_duplicates:
        lines.append(f"【手動部署との同名重複 ({len(all_duplicates)}件)】")
        for item in all_duplicates:
            lines.append(f"  - {item['name']} (LDAP DN={item['dn']})")
        lines.append("")

    if result.manual_dept_users:
        lines.append(f"【手動の部署に所属している LDAP ユーザー ({len(result.manual_dept_users)}名)】")
        for u in result.manual_dept_users:
            lines.append(f"  - {u['username']} ({u['display_name']}): {u['department_name']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _sync_single_matched_user(
    user: CustomUser,
    record: LdapUserRecord,
    *,
    dry_run: bool,
    result: NightlyLdapSyncResult,
) -> None:
    """1 名の一致ユーザーについて ldap_uid 初回保存・無効確認・所属決定を反映する。"""
    # 1. LDAP 側無効フラグの検出（FG2 の is_active は変えない）
    ldap_active = _get_ldap_active_state(record, default=None)
    is_ldap_disabled = ldap_active is False

    # 2. 所属の決定（1-3a の共通処理のみを使用）
    old_dept = user.department
    old_dept_id = user.department_id
    dept_res = resolve_ldap_user_department(
        user,
        dn=record.dn,
        attrs=record.attrs,
        create_missing=not dry_run,
    )

    new_dept = old_dept
    planned_name = dept_res.planned_department_name
    dept_changed = False
    if dept_res.should_update:
        if planned_name is not None:
            # dry-run で未存在部署を新規作成する予定だったケース
            dept_changed = (old_dept.name if old_dept else None) != planned_name
            new_dept = None
        else:
            new_dept = dept_res.department
            new_dept_id = new_dept.pk if new_dept else None
            dept_changed = old_dept_id != new_dept_id

    # 3. 固定IDが空で、今回取得できた値が他ユーザーと重複しなければ保存
    uid_changed = False
    new_uid = user.ldap_uid
    recorded_uid = (user.ldap_uid or "").strip() or None
    if recorded_uid is None and record.ldap_uid:
        dup_exists = (
            CustomUser.objects.filter(ldap_uid=record.ldap_uid)
            .exclude(pk=user.pk)
            .exists()
        )
        if dup_exists:
            logger.warning(
                "Skipped assigning ldap_uid='%s' to username='%s' in nightly sync: "
                "already assigned to another user.",
                record.ldap_uid,
                user.username,
            )
        else:
            new_uid = record.ldap_uid
            uid_changed = True

    if not dry_run and (dept_changed or uid_changed):
        update_fields: list[str] = []
        if dept_changed:
            user.department = new_dept
            update_fields.append("department")
        if uid_changed:
            user.ldap_uid = new_uid
            update_fields.append("ldap_uid")
        if update_fields:
            user.save(update_fields=update_fields)

    if uid_changed:
        result.uid_linked_users.append(
            {"user_id": user.pk, "username": user.username, "ldap_uid": new_uid}
        )

    effective_dept = new_dept if dept_res.should_update and planned_name is None else old_dept
    if is_ldap_disabled:
        result.ldap_disabled_users.append(
            {
                "user_id": user.pk,
                "username": user.username,
                "display_name": user.display_name,
                "department_name": (
                    planned_name
                    if planned_name is not None
                    else (effective_dept.name if effective_dept else None)
                ),
            }
        )

    if dept_changed:
        cleared = new_dept is None and planned_name is None
        change_item = {
            "user_id": user.pk,
            "username": user.username,
            "display_name": user.display_name,
            "old_department_name": old_dept.name if old_dept else None,
            "new_department_name": (
                f"{planned_name}（新規作成予定）"
                if planned_name is not None
                else (new_dept.name if new_dept else None)
            ),
            "cleared": cleared,
        }
        result.department_changed.append(change_item)
        if cleared:
            result.department_cleared.append(change_item)

    if effective_dept is not None and effective_dept.auth_source == AuthSource.LOCAL and planned_name is None:
        result.manual_dept_users.append(
            {
                "user_id": user.pk,
                "username": user.username,
                "display_name": user.display_name,
                "department_name": effective_dept.name,
            }
        )


def _process_ldap_users(
    *,
    dry_run: bool,
    page_size: int,
    user_fetcher: Callable[..., Sequence[LdapUserRecord]],
    result: NightlyLdapSyncResult,
) -> None:
    """有効な LDAP ユーザーの所属・存在・固定IDを確認して反映する。"""
    if result.department_source == "ou":
        if result.ou_import_error:
            result.user_sync_skipped_reason = "ou_import_failed"
            return
        if not has_successful_ldap_ou_import():
            result.user_sync_skipped_reason = "no_successful_ou_import"
            return

    targets = list(
        CustomUser.objects.filter(auth_source=AuthSource.LDAP, is_active=True)
        .select_related("department")
        .order_by("id")
    )
    result.user_target_count = len(targets)

    # 手動部署に現在所属しているユーザーも、0名検索・早期終了前に集計できるよう後段でも把握
    if not targets:
        result.user_sync_skipped_reason = "no_target_users"
        return

    try:
        records = list(user_fetcher(page_size=page_size))
    except Exception as exc:
        result.user_sync_error = str(exc)
        result.status = "failed"
        return

    if not records:
        result.user_sync_error = "LDAP からユーザー情報が 0 件しか取得できなかったため、安全のため所属を変更しませんでした。"
        result.status = "failed"
        person_counts, contact_counts = _collect_managed_counts([u.pk for u in targets])
        for u in targets:
            result.missing_users.append(
                {
                    "user_id": u.pk,
                    "username": u.username,
                    "display_name": u.display_name,
                    "department_name": u.department.name if u.department else None,
                    "persons_managed_count": person_counts.get(u.pk, 0),
                    "contacts_managed_count": contact_counts.get(u.pk, 0),
                }
            )
            if u.department is not None and u.department.auth_source == AuthSource.LOCAL:
                result.manual_dept_users.append(
                    {
                        "user_id": u.pk,
                        "username": u.username,
                        "display_name": u.display_name,
                        "department_name": u.department.name,
                    }
                )
        return

    by_uid: dict[str, LdapUserRecord] = {
        rec.ldap_uid: rec for rec in records if rec.ldap_uid
    }
    by_username: dict[str, LdapUserRecord] = {
        rec.username: rec for rec in records if rec.username
    }

    matched_pairs: list[tuple[CustomUser, LdapUserRecord]] = []
    missing_targets: list[CustomUser] = []

    for u in targets:
        recorded_uid = (u.ldap_uid or "").strip() or None
        if recorded_uid is not None:
            rec = by_uid.get(recorded_uid)
            if rec is not None:
                matched_pairs.append((u, rec))
                continue
            by_name_rec = by_username.get(u.username)
            if by_name_rec is not None and by_name_rec.ldap_uid and by_name_rec.ldap_uid != recorded_uid:
                result.uid_mismatch_users.append(
                    {
                        "user_id": u.pk,
                        "username": u.username,
                        "display_name": u.display_name,
                        "recorded_uid": recorded_uid,
                        "incoming_uid": by_name_rec.ldap_uid,
                    }
                )
                if u.department is not None and u.department.auth_source == AuthSource.LOCAL:
                    result.manual_dept_users.append(
                        {
                            "user_id": u.pk,
                            "username": u.username,
                            "display_name": u.display_name,
                            "department_name": u.department.name,
                        }
                    )
                continue
            missing_targets.append(u)
        else:
            rec = by_username.get(u.username)
            if rec is not None:
                matched_pairs.append((u, rec))
            else:
                missing_targets.append(u)

    person_counts, contact_counts = _collect_managed_counts([u.pk for u in missing_targets])
    for u in missing_targets:
        result.missing_users.append(
            {
                "user_id": u.pk,
                "username": u.username,
                "display_name": u.display_name,
                "department_name": u.department.name if u.department else None,
                "persons_managed_count": person_counts.get(u.pk, 0),
                "contacts_managed_count": contact_counts.get(u.pk, 0),
            }
        )
        if u.department is not None and u.department.auth_source == AuthSource.LOCAL:
            result.manual_dept_users.append(
                {
                    "user_id": u.pk,
                    "username": u.username,
                    "display_name": u.display_name,
                    "department_name": u.department.name,
                }
            )

    result.user_found_count = len(matched_pairs)

    # 対象が 1 人も見つからない場合は、誰の所属も ldap_uid も変えない
    if result.user_found_count == 0:
        result.user_sync_error = "対象ユーザーが LDAP から 1 名も見つからなかったため、全員の所属を変更しませんでした。"
        result.status = "failed"
        return

    # 1人単位の失敗で全体を止めず、失敗した人のみ記録して次へ進む
    from permissions.services import AccessListService

    for u, rec in matched_pairs:
        try:
            if dry_run:
                _sync_single_matched_user(u, rec, dry_run=True, result=result)
            else:
                with AccessListService.defer_rebuild(
                    non_blocking=True,
                    source="ldap_nightly_sync",
                ):
                    with transaction.atomic():
                        _sync_single_matched_user(u, rec, dry_run=False, result=result)
        except Exception as exc:
            logger.exception("Nightly LDAP user sync failed for username='%s'.", u.username)
            result.user_errors.append(
                {
                    "user_id": u.pk,
                    "username": u.username,
                    "error": str(exc),
                }
            )
            result.status = "failed"


def run_nightly_ldap_sync(
    *,
    dry_run: bool = False,
    page_size: int = DEFAULT_OU_PAGE_SIZE,
    ou_fetcher: Callable[..., list[LdapOuEntry]] | None = None,
    user_fetcher: Callable[..., Sequence[LdapUserRecord]] | None = None,
) -> NightlyLdapSyncResult:
    """部署の読み込み（1-2）→ LDAP ユーザーの確認（1-3b）を順に実行する。

    - AUTH_BACKEND が ldap / both 以外では何もせず skipped_local=True を返す。
    - dry_run=True の場合、部署・ユーザー・ActionLog の更新もメール送信も行わない。
    - 本実行では条件該当時のみ管理者通知メールを最大 1 通送り、結果を ActionLog に残す。
    """
    if not is_ldap_backend_enabled():
        return NightlyLdapSyncResult(dry_run=dry_run, skipped_local=True)

    result = NightlyLdapSyncResult(dry_run=dry_run)
    try:
        result.department_source = get_ldap_department_source()
    except Exception as exc:
        result.user_sync_error = str(exc)
        result.status = "failed"
        if not dry_run:
            result.mail_should_send = True
            result.mail_sent = notify_ldap_sync_summary(
                subject="【FreeGroup2】LDAP 同期結果通知（設定エラー）",
                body=_format_sync_mail_body(result, executed_at=timezone.now()),
            )
            ActionLog.record(
                None,
                LDAP_SYNC_EXECUTED_ACTION,
                object_repr="sync_ldap",
                data=result.to_actionlog_data(),
                note=str(exc),
            )
        raise LdapNightlySyncError(str(exc)) from exc

    from permissions.services import AccessListService

    with AccessListService.defer_rebuild(
        non_blocking=True,
        suppress_only=dry_run,
        source="ldap_nightly_sync",
    ):
        # 1. 部署の読み込み（1-2）
        ou_base = get_ldap_ou_search_base()
        if not ou_base and result.department_source == "attribute":
            result.ou_import_skipped = True
        else:
            try:
                result.ou_result = run_ldap_ou_import(
                    dry_run=dry_run,
                    page_size=page_size,
                    fetcher=ou_fetcher,
                )
                _classify_new_ou_events(result)
            except Exception as exc:
                result.ou_import_error = str(exc)
                result.status = "failed"

        # 2. 既存の有効な LDAP ユーザー確認（1-3b）
        read_users = user_fetcher or fetch_ldap_users
        _process_ldap_users(
            dry_run=dry_run,
            page_size=page_size,
            user_fetcher=read_users,
            result=result,
        )

    # 3. 通知メール判定・ActionLog 記録（本実行のみ）
    result.mail_should_send = _should_send_admin_mail(result)
    if not dry_run:
        if result.mail_should_send:
            result.mail_sent = notify_ldap_sync_summary(
                subject="【FreeGroup2】LDAP 同期結果通知",
                body=_format_sync_mail_body(result, executed_at=timezone.now()),
            )

        summary_note = (
            f"status={result.status}, 対象={result.user_target_count}名, "
            f"一致={result.user_found_count}名, 所属変更={len(result.department_changed)}名"
            f"(空欄={len(result.department_cleared)}名), "
            f"未発見={len(result.missing_users)}名, UID不一致={len(result.uid_mismatch_users)}名, "
            f"LDAP無効={len(result.ldap_disabled_users)}名"
        )
        ActionLog.record(
            None,
            LDAP_SYNC_EXECUTED_ACTION,
            object_repr="sync_ldap",
            data=result.to_actionlog_data(),
            note=summary_note,
        )

    return result
