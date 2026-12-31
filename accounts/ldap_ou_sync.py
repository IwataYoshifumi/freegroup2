"""LDAP の組織（ou）を読み込み、Department に反映する処理（ACL設計方針 v1.28 §6.6）。

- 本モジュールはモジュールトップレベルで python-ldap を import しない。
  実 LDAP 読み取り関数（fetch_ldap_ous）の内部でのみ import するため、
  AUTH_BACKEND=local や python-ldap 未導入環境でも起動・DB反映テストが可能。
- ユーザーの所属や ACL 再計算・通知は扱わない（1-2 スコープ：部署のみ）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import os
from typing import Callable, Iterable, Sequence
import uuid

from django.conf import settings
from django.db import transaction

from actionlogs.models import ActionLog

from .constants import AuthSource
from .models import Department

logger = logging.getLogger(__name__)

LDAP_OU_IMPORTED_ACTION = "ldap_ou_imported"
DEFAULT_OU_PAGE_SIZE = 500


class LdapOuImportError(Exception):
    """LDAP の ou 読み込み・反映を安全に中止すべきときの例外。"""


@dataclass(frozen=True)
class LdapOuEntry:
    """LDAP から取得した 1 件の organizationalUnit エントリ。"""

    dn: str
    name: str
    ldap_uid: str | None = None


@dataclass
class OuImportResult:
    """ou 読み込み・反映（または dry-run）の実行結果。"""

    dry_run: bool = False
    skipped_local: bool = False
    search_base: str = ""
    total_fetched: int = 0
    excluded_count: int = 0
    target_count: int = 0
    unchanged_count: int = 0
    added: list[dict] = field(default_factory=list)
    renamed: list[dict] = field(default_factory=list)
    moved: list[dict] = field(default_factory=list)
    linked: list[dict] = field(default_factory=list)
    ambiguous: list[dict] = field(default_factory=list)
    missing: list[dict] = field(default_factory=list)
    duplicates: list[dict] = field(default_factory=list)

    def to_actionlog_data(self) -> dict:
        return {
            "status": "success",
            "success": True,
            "dry_run": self.dry_run,
            "search_base": self.search_base,
            "total_fetched": self.total_fetched,
            "excluded_count": self.excluded_count,
            "target_count": self.target_count,
            "added_count": len(self.added),
            "renamed_count": len(self.renamed),
            "moved_count": len(self.moved),
            "linked_count": len(self.linked),
            "ambiguous_count": len(self.ambiguous),
            "missing_count": len(self.missing),
            "duplicate_count": len(self.duplicates),
            "unchanged_count": self.unchanged_count,
            "error": "",
        }


# ======================================================================
# 設定読み取りヘルパー
# ======================================================================


def is_ldap_backend_enabled() -> bool:
    """現在の設定が LDAP 連携対象（ldap / both）かを返す。"""
    backend = getattr(settings, "AUTH_BACKEND", None)
    if backend is None:
        backend = os.getenv("AUTH_BACKEND", "local")
    return backend in ("ldap", "both")


def get_ldap_ou_search_base() -> str:
    """部署（ou）検索の起点 DN を取得する（ユーザー検索ベースとは別）。"""
    val = getattr(settings, "LDAP_OU_SEARCH_BASE", None)
    if val is None:
        val = os.getenv("LDAP_OU_SEARCH_BASE", "")
    return str(val).strip()


def parse_dn_list_setting(raw_value: str | Sequence[str] | None) -> list[str]:
    """DN リスト設定を配列へ正規化する。DN 内のカンマを壊さないようセミコロン区切りを使う。"""
    if raw_value is None:
        return []
    if isinstance(raw_value, str):
        return [item.strip() for item in raw_value.split(";") if item.strip()]
    return [str(item).strip() for item in raw_value if str(item).strip()]


def get_ldap_excluded_ou_dns() -> list[str]:
    """部署にしない ou の DN 一覧を取得する。"""
    raw = getattr(settings, "LDAP_EXCLUDED_OU_DNS", None)
    if raw is None:
        raw = os.getenv("LDAP_EXCLUDED_OU_DNS", "")
    return parse_dn_list_setting(raw)


# ======================================================================
# DN 解析・正規化・UID パース（python-ldap 非依存の純関数）
# ======================================================================


def _split_unquoted_unescaped(text: str, delimiter: str) -> list[str]:
    """バックスラッシュエスケープおよびダブルクォートを考慮して delimiter で分割する。"""
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    escaped = False

    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            buf.append(ch)
            escaped = True
            continue
        if ch == '"':
            buf.append(ch)
            in_quotes = not in_quotes
            continue
        if ch == delimiter and not in_quotes:
            parts.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)

    parts.append("".join(buf).strip())
    return parts


def _unescape_dn_value(raw: str) -> str:
    """RFC 4514 の簡易アンクォート・アンエスケープを行い、比較・表示用の値を得る。"""
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]

    out: list[str] = []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            # 2桁の hex エスケープ（\xx）は UTF-8 バイト列としてデコード
            if (
                i + 2 < len(s)
                and nxt in "0123456789abcdefABCDEF"
                and s[i + 2] in "0123456789abcdefABCDEF"
            ):
                hex_bytes = bytearray()
                j = i
                while (
                    j + 2 < len(s)
                    and s[j] == "\\"
                    and s[j + 1] in "0123456789abcdefABCDEF"
                    and s[j + 2] in "0123456789abcdefABCDEF"
                ):
                    hex_bytes.append(int(s[j + 1 : j + 3], 16))
                    j += 3
                out.append(bytes(hex_bytes).decode("utf-8", errors="replace"))
                i = j
                continue
            out.append(nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out).strip()


def split_dn_rdns(dn: str) -> tuple[str, ...]:
    """DN を RDN 文字列のタプルへ分割する（空白 DN の場合は空タプル）。"""
    cleaned = (dn or "").strip()
    if not cleaned:
        return ()
    return tuple(part for part in _split_unquoted_unescaped(cleaned, ",") if part)


def _normalize_rdn_key(rdn: str) -> str:
    """単一 RDN（例: 'OU=Sales' / 'cn=A+ou=B'）の比較用正規化キーを返す。"""
    avas = _split_unquoted_unescaped(rdn, "+")
    norm_avas: list[str] = []
    for ava in avas:
        if "=" in ava:
            attr, val = ava.split("=", 1)
            norm_attr = attr.strip().lower()
            norm_val = _unescape_dn_value(val).casefold()
            norm_avas.append(f"{norm_attr}={norm_val}")
        else:
            norm_avas.append(ava.strip().casefold())
    norm_avas.sort()
    return "+".join(norm_avas)


def dn_match_key(dn: str | None) -> str:
    """DN の大文字小文字・カンマ前後空白差を吸収した比較キーを返す。"""
    if not dn:
        return ""
    rdns = split_dn_rdns(dn)
    return ",".join(_normalize_rdn_key(rdn) for rdn in rdns)


def dn_parent_key(dn: str | None) -> str:
    """DN の直接の親 DN（1つ上）の比較キーを返す。ルート直下なら空文字。"""
    if not dn:
        return ""
    rdns = split_dn_rdns(dn)
    if len(rdns) <= 1:
        return ""
    return ",".join(_normalize_rdn_key(rdn) for rdn in rdns[1:])


def extract_ou_name_from_dn(dn: str) -> str:
    """DN の先頭 RDN から組織名を抽出する（ou 属性がない場合のフォールバック）。"""
    rdns = split_dn_rdns(dn)
    if not rdns:
        return ""
    first_ava = _split_unquoted_unescaped(rdns[0], "+")[0]
    if "=" in first_ava:
        _, raw_val = first_ava.split("=", 1)
        return _unescape_dn_value(raw_val)
    return _unescape_dn_value(first_ava)


def resolve_nearest_parent_key(
    dn: str,
    active_by_key: dict[str, object],
) -> str | None:
    """DN から親を順に辿り、除外されずに取り込まれる一番近い上位 ou の比較キーを返す。"""
    rdns = split_dn_rdns(dn)
    for start in range(1, len(rdns)):
        ancestor_key = ",".join(_normalize_rdn_key(r) for r in rdns[start:])
        if ancestor_key in active_by_key:
            return ancestor_key
    return None


def _get_attr_ci(attrs: dict, attr_name: str):
    """LDAP 属性辞書から大文字小文字を区別せず最初の属性値リストを取得する。"""
    target = attr_name.lower()
    for key, val in attrs.items():
        if str(key).lower() == target:
            return val
    return None


def parse_ldap_uid(attrs: dict) -> str | None:
    """entryUUID（OpenLDAP）または objectGUID（AD）を正規化文字列に変換する。

    優先順：entryUUID -> objectGUID。いずれも無ければ None。
    AD の objectGUID は 16 バイトの little-endian GUID として解釈する。
    """
    entry_uuid_vals = _get_attr_ci(attrs, "entryUUID")
    if entry_uuid_vals:
        raw = entry_uuid_vals[0]
        if isinstance(raw, bytes):
            if len(raw) == 16:
                try:
                    raw.decode("ascii")
                except UnicodeDecodeError:
                    return str(uuid.UUID(bytes=raw))
            text = raw.decode("utf-8", errors="replace").strip()
        else:
            text = str(raw).strip()
        if text:
            try:
                return str(uuid.UUID(text))
            except ValueError:
                return text

    obj_guid_vals = _get_attr_ci(attrs, "objectGUID")
    if obj_guid_vals:
        raw = obj_guid_vals[0]
        if isinstance(raw, bytes):
            if len(raw) == 16:
                # Active Directory の objectGUID は little-endian 16 バイトバイナリ
                try:
                    return str(uuid.UUID(bytes_le=raw))
                except ValueError:
                    return raw.hex()
            try:
                text = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                return raw.hex()
        else:
            text = str(raw).strip()
        if text:
            try:
                return str(uuid.UUID(text))
            except ValueError:
                return text

    return None


def _extract_ou_name(dn: str, attrs: dict) -> str:
    """LDAP エントリの属性または DN から部署名を取得する。"""
    ou_vals = _get_attr_ci(attrs, "ou")
    if ou_vals:
        raw = ou_vals[0]
        text = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if text:
            return text
    return extract_ou_name_from_dn(dn)


# ======================================================================
# LDAP 読み取り（python-ldap の import は本関数内に限定）
# ======================================================================


def fetch_ldap_ous(
    search_base: str | None = None,
    *,
    server_uri: str | None = None,
    bind_dn: str | None = None,
    bind_password: str | None = None,
    page_size: int = DEFAULT_OU_PAGE_SIZE,
) -> list[LdapOuEntry]:
    """LDAP から search_base 配下の organizationalUnit をページングで全件取得する。

    件数上限による打ち切りを防ぐため SimplePagedResultsControl を使用し、
    cookie が空になるまで繰り返す。途中でエラーが発生した場合は全件未取得として
    LdapOuImportError を送出する。
    """
    base = (search_base if search_base is not None else get_ldap_ou_search_base()).strip()
    if not base:
        raise LdapOuImportError("部署検索ベース（LDAP_OU_SEARCH_BASE）が設定されていません。")

    uri = (
        server_uri
        if server_uri is not None
        else (getattr(settings, "AUTH_LDAP_SERVER_URI", None) or os.getenv("LDAP_SERVER_URI", ""))
    ).strip()
    if not uri:
        raise LdapOuImportError("LDAP サーバー URI（LDAP_SERVER_URI）が設定されていません。")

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
        raise LdapOuImportError("page_size は 1 以上を指定してください。")

    try:
        import ldap
        from ldap.controls.libldap import SimplePagedResultsControl
    except ImportError as exc:
        raise LdapOuImportError(
            "python-ldap がインストールされていないため LDAP に接続できません。"
        ) from exc

    conn = None
    entries: list[LdapOuEntry] = []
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
        attrs_to_fetch = ["ou", "entryUUID", "objectGUID"]

        while True:
            page_control = SimplePagedResultsControl(True, size=page_size, cookie=cookie)
            msgid = conn.search_ext(
                base,
                ldap.SCOPE_SUBTREE,
                "(objectClass=organizationalUnit)",
                attrlist=attrs_to_fetch,
                serverctrls=[page_control],
            )
            _, result_data, _, serverctrls = conn.result3(msgid)

            for dn, attrs in result_data:
                if dn is None:
                    # 検索参照（referral）はスキップ
                    continue
                name = _extract_ou_name(dn, attrs or {})
                if not name:
                    continue
                uid = parse_ldap_uid(attrs or {})
                entries.append(LdapOuEntry(dn=dn.strip(), name=name, ldap_uid=uid))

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
                raise LdapOuImportError("LDAP ページング制御の cookie が重複し中断しました。")
            seen_cookies.add(cookie)
    except LdapOuImportError:
        raise
    except ldap.LDAPError as exc:
        raise LdapOuImportError(f"LDAP の接続または検索に失敗しました: {exc}") from exc
    except Exception as exc:
        raise LdapOuImportError(f"LDAP 読み取り中に予期しないエラーが発生しました: {exc}") from exc
    finally:
        if conn is not None:
            try:
                conn.unbind_s()
            except Exception:
                pass

    return entries


# ======================================================================
# DB 反映（LDAP 接続不要で単体テスト可能）
# ======================================================================


def _validate_and_filter_ous(
    ous: Sequence[LdapOuEntry],
    excluded_dns: Sequence[str],
) -> tuple[list[LdapOuEntry], dict[str, LdapOuEntry], int]:
    """取得結果を検証・除外フィルタし、(有効エントリ一覧, 正規化DNマップ, 除文件数) を返す。"""
    if not ous:
        raise LdapOuImportError("LDAP から取得した ou が 0 件のため、処理を中止しました。")

    excluded_keys = {dn_match_key(d) for d in excluded_dns if dn_match_key(d)}

    active_entries: list[LdapOuEntry] = []
    active_by_key: dict[str, LdapOuEntry] = {}
    seen_uids: set[str] = set()
    excluded_count = 0

    for entry in ous:
        clean_dn = (entry.dn or "").strip()
        clean_name = (entry.name or "").strip()
        clean_uid = (entry.ldap_uid or "").strip() or None
        if not clean_dn or not clean_name:
            raise LdapOuImportError("DN または名前が空の ou エントリが含まれているため中止しました。")

        key = dn_match_key(clean_dn)
        if key in excluded_keys:
            excluded_count += 1
            continue

        if key in active_by_key:
            raise LdapOuImportError(f"取得結果内で DN が重複しています: {clean_dn}")
        if clean_uid:
            if clean_uid in seen_uids:
                raise LdapOuImportError(f"取得結果内で固定IDが重複しています: {clean_uid}")
            seen_uids.add(clean_uid)

        normalized_entry = LdapOuEntry(dn=clean_dn, name=clean_name, ldap_uid=clean_uid)
        active_entries.append(normalized_entry)
        active_by_key[key] = normalized_entry

    if not active_entries:
        raise LdapOuImportError("除外設定を適用した結果、取り込み対象の ou が 0 件になったため中止しました。")

    return active_entries, active_by_key, excluded_count


def _build_sync_plan(
    active_entries: list[LdapOuEntry],
    active_by_key: dict[str, LdapOuEntry],
    *,
    excluded_count: int,
    total_fetched: int,
    search_base: str,
    dry_run: bool,
) -> tuple[OuImportResult, dict]:
    """現在の DB 状態と取得 OU を突き合わせ、変更計画を構築する（副作用なし）。"""
    ldap_depts = list(Department.objects.filter(auth_source=AuthSource.LDAP).select_related("parent"))
    local_depts = list(Department.objects.filter(auth_source=AuthSource.LOCAL))

    # 既存 LDAP 部署の索引
    by_uid: dict[str, Department] = {d.ldap_uid: d for d in ldap_depts if d.ldap_uid}
    by_dn_key: dict[str, Department] = {}
    for d in ldap_depts:
        if d.ldap_dn:
            by_dn_key[dn_match_key(d.ldap_dn)] = d

    # 1. uid 優先、次に dn で既存 LDAP 部署とマッチ
    entry_to_dept: dict[str, Department] = {}
    matched_dept_pks: set[int] = set()
    uid_matched_keys: set[str] = set()

    for entry in active_entries:
        key = dn_match_key(entry.dn)
        if entry.ldap_uid and entry.ldap_uid in by_uid:
            dept = by_uid[entry.ldap_uid]
            entry_to_dept[key] = dept
            matched_dept_pks.add(dept.pk)
            uid_matched_keys.add(key)

    for entry in active_entries:
        key = dn_match_key(entry.dn)
        if key in entry_to_dept:
            continue
        dept = by_dn_key.get(key)
        if dept is not None and dept.pk not in matched_dept_pks:
            entry_to_dept[key] = dept
            matched_dept_pks.add(dept.pk)

    # 2. ldap_dn が空の既存 LDAP 部署と未マッチ OU を名前で 1 対 1 結び付け
    dn_empty_by_name: dict[str, list[Department]] = {}
    for d in ldap_depts:
        if not d.ldap_dn and d.pk not in matched_dept_pks:
            dn_empty_by_name.setdefault(d.name, []).append(d)

    unmatched_by_name: dict[str, list[LdapOuEntry]] = {}
    for entry in active_entries:
        key = dn_match_key(entry.dn)
        if key not in entry_to_dept:
            unmatched_by_name.setdefault(entry.name, []).append(entry)

    linked_keys: set[str] = set()
    ambiguous_keys: set[str] = set()
    ambiguous_dept_pks: set[int] = set()
    ambiguous_items: list[dict] = []

    for name, db_cands in sorted(dn_empty_by_name.items()):
        ou_cands = unmatched_by_name.get(name, [])
        if not ou_cands:
            continue
        if len(db_cands) == 1 and len(ou_cands) == 1:
            dept = db_cands[0]
            entry = ou_cands[0]
            key = dn_match_key(entry.dn)
            entry_to_dept[key] = dept
            matched_dept_pks.add(dept.pk)
            linked_keys.add(key)
        else:
            for d in db_cands:
                ambiguous_dept_pks.add(d.pk)
            for e in ou_cands:
                ambiguous_keys.add(dn_match_key(e.dn))
            ambiguous_items.append(
                {
                    "name": name,
                    "db_department_ids": [d.pk for d in db_cands],
                    "ou_dns": [e.dn for e in ou_cands],
                }
            )

    # 対象 OU（複数候補保留の OU は二重登録防止のため取り込みスキップ）
    effective_entries = [
        e for e in active_entries if dn_match_key(e.dn) not in ambiguous_keys
    ]
    effective_by_key = {dn_match_key(e.dn): e for e in effective_entries}

    # 3. 手動部署との同名重複（手動部署は一切書き換えない）
    local_by_name: dict[str, list[Department]] = {}
    for ld in local_depts:
        local_by_name.setdefault(ld.name, []).append(ld)

    duplicates: list[dict] = []
    for entry in effective_entries:
        if entry.name in local_by_name:
            duplicates.append(
                {
                    "name": entry.name,
                    "dn": entry.dn,
                    "manual_department_ids": [ld.pk for ld in local_by_name[entry.name]],
                }
            )

    # 4. 各エントリの目標親（比較キー）を解決（除外された親 OU はスキップ）
    target_parent_key_by_key: dict[str, str | None] = {}
    for entry in effective_entries:
        key = dn_match_key(entry.dn)
        target_parent_key_by_key[key] = resolve_nearest_parent_key(entry.dn, effective_by_key)

    # 5. 追加 / 改名 / 移動 / 結び付け / 変化なしの分類
    result = OuImportResult(
        dry_run=dry_run,
        search_base=search_base,
        total_fetched=total_fetched,
        excluded_count=excluded_count,
        target_count=len(active_entries),
        ambiguous=ambiguous_items,
        duplicates=duplicates,
    )

    to_create: list[LdapOuEntry] = []
    to_update: list[dict] = []

    # 既存ノードの親比較用に「最終状態がどのオブジェクトになるか」のトークンを用意
    # 既存は ("existing", dept.pk), 新規は ("new", key)
    final_token_by_key: dict[str, tuple[str, int | str]] = {}
    for entry in effective_entries:
        key = dn_match_key(entry.dn)
        dept = entry_to_dept.get(key)
        if dept is None:
            final_token_by_key[key] = ("new", key)
        else:
            final_token_by_key[key] = ("existing", dept.pk)

    for entry in effective_entries:
        key = dn_match_key(entry.dn)
        parent_key = target_parent_key_by_key[key]
        parent_token = final_token_by_key.get(parent_key) if parent_key else None
        dept = entry_to_dept.get(key)

        if dept is None:
            to_create.append(entry)
            parent_entry = effective_by_key.get(parent_key) if parent_key else None
            result.added.append(
                {
                    "name": entry.name,
                    "dn": entry.dn,
                    "parent_name": parent_entry.name if parent_entry else None,
                    "ldap_uid": entry.ldap_uid,
                }
            )
            continue

        old_name = dept.name
        old_dn = dept.ldap_dn
        old_uid = dept.ldap_uid
        old_parent_id = dept.parent_id
        old_parent_name = dept.parent.name if dept.parent else None

        new_uid = entry.ldap_uid if entry.ldap_uid else old_uid
        new_parent_name = (
            effective_by_key[parent_key].name if parent_key else None
        )

        # 親が既存で同じ pk のままか判定
        old_parent_token = ("existing", old_parent_id) if old_parent_id is not None else None
        parent_changed = old_parent_token != parent_token

        name_changed = old_name != entry.name
        dn_changed = (old_dn or "") != entry.dn
        uid_changed = (old_uid or "") != (new_uid or "")

        is_linked = key in linked_keys
        if is_linked:
            result.linked.append(
                {
                    "department_id": dept.pk,
                    "name": dept.name,
                    "dn": entry.dn,
                    "ldap_uid": new_uid,
                    "parent_name": new_parent_name,
                }
            )
        else:
            if name_changed:
                result.renamed.append(
                    {
                        "department_id": dept.pk,
                        "old_name": old_name,
                        "new_name": entry.name,
                        "dn": entry.dn,
                    }
                )
            # 親オブジェクト変更、または親なし同士で親 DN 階層が変わった場合は移動
            old_p_dn_key = dn_parent_key(old_dn)
            new_p_dn_key = dn_parent_key(entry.dn)
            container_moved = (
                old_parent_token is None
                and parent_token is None
                and bool(old_p_dn_key)
                and old_p_dn_key != new_p_dn_key
            )
            if parent_changed or container_moved:
                result.moved.append(
                    {
                        "department_id": dept.pk,
                        "name": entry.name,
                        "old_parent_name": old_parent_name,
                        "new_parent_name": new_parent_name,
                        "old_dn": old_dn,
                        "new_dn": entry.dn,
                    }
                )

        if name_changed or dn_changed or uid_changed or parent_changed:
            to_update.append(
                {
                    "dept": dept,
                    "entry": entry,
                    "new_uid": new_uid,
                    "name_changed": name_changed,
                    "dn_changed": dn_changed,
                    "uid_changed": uid_changed,
                    "parent_changed": parent_changed,
                }
            )
        else:
            result.unchanged_count += 1

    # 6. LDAP から消えた部署（削除も無効化もしない）
    for d in ldap_depts:
        if d.pk in matched_dept_pks or d.pk in ambiguous_dept_pks:
            continue
        result.missing.append(
            {
                "department_id": d.pk,
                "name": d.name,
                "dn": d.ldap_dn or "",
                "ldap_uid": d.ldap_uid or "",
                "is_active": d.is_active,
            }
        )

    plan = {
        "to_create": to_create,
        "to_update": to_update,
        "entry_to_dept": entry_to_dept,
        "effective_entries": effective_entries,
        "target_parent_key_by_key": target_parent_key_by_key,
    }
    return result, plan


def sync_ldap_departments(
    ous: Sequence[LdapOuEntry],
    excluded_dns: Iterable[str] = (),
    *,
    dry_run: bool = False,
    search_base: str = "",
) -> OuImportResult:
    """取得済みの ou 一覧を検証・計画し、本実行時は 1 トランザクションで DB へ反映する。

    - dry_run=True の場合、DB には一切書き込まない。
    - 手動部署（auth_source='local'）は一切変更しない。
    - LDAP から消えた部署は削除・無効化しない。
    - ユーザーは一切変更しない。
    """
    excluded_list = list(excluded_dns)
    active_entries, active_by_key, excluded_count = _validate_and_filter_ous(
        list(ous),
        excluded_list,
    )
    result, plan = _build_sync_plan(
        active_entries,
        active_by_key,
        excluded_count=excluded_count,
        total_fetched=len(ous),
        search_base=search_base,
        dry_run=dry_run,
    )

    if dry_run:
        return result

    to_create: list[LdapOuEntry] = plan["to_create"]
    to_update: list[dict] = plan["to_update"]
    entry_to_dept: dict[str, Department] = plan["entry_to_dept"]
    effective_entries: list[LdapOuEntry] = plan["effective_entries"]
    target_parent_key_by_key: dict[str, str | None] = plan["target_parent_key_by_key"]

    if not to_create and not to_update:
        return result

    from permissions.services import AccessListService

    with AccessListService.defer_rebuild(
        non_blocking=True,
        source="ldap_ou_import",
    ):
        with transaction.atomic():
            # Pass 0: DN / UID が変わる既存部署がある場合、同トランザクション内のスワップ等で
            # unique 制約衝突が起きないよう一時退避（None 化）する。
            dn_swap_pks = [item["dept"].pk for item in to_update if item["dn_changed"]]
            if dn_swap_pks:
                Department.objects.filter(pk__in=dn_swap_pks).update(ldap_dn=None)

            uid_swap_pks = [item["dept"].pk for item in to_update if item["uid_changed"]]
            if uid_swap_pks:
                Department.objects.filter(pk__in=uid_swap_pks).update(ldap_uid=None)

            resolved_by_key: dict[str, Department] = dict(entry_to_dept)

            # Pass 1: 新規作成 & スカラー項目更新（親のリンクは Pass 2 で設定）
            for entry in to_create:
                key = dn_match_key(entry.dn)
                dept = Department.objects.create(
                    code=None,
                    name=entry.name,
                    parent=None,
                    auth_source=AuthSource.LDAP,
                    ldap_dn=entry.dn,
                    ldap_uid=entry.ldap_uid,
                    is_active=True,
                )
                resolved_by_key[key] = dept

            for item in to_update:
                dept: Department = item["dept"]
                entry: LdapOuEntry = item["entry"]
                new_uid: str | None = item["new_uid"]
                update_fields: list[str] = []
                if item["name_changed"]:
                    dept.name = entry.name
                    update_fields.append("name")
                if item["dn_changed"]:
                    dept.ldap_dn = entry.dn
                    update_fields.append("ldap_dn")
                if item["uid_changed"]:
                    dept.ldap_uid = new_uid
                    update_fields.append("ldap_uid")
                if update_fields:
                    update_fields.append("updated_at")
                    dept.save(update_fields=update_fields)

            # Pass 2: 親部署（parent）を設定・更新
            for entry in effective_entries:
                key = dn_match_key(entry.dn)
                dept = resolved_by_key[key]
                parent_key = target_parent_key_by_key[key]
                parent_dept = resolved_by_key.get(parent_key) if parent_key else None
                target_parent_id = parent_dept.pk if parent_dept else None
                if dept.parent_id != target_parent_id:
                    dept.parent = parent_dept
                    dept.save(update_fields=["parent", "updated_at"])

    return result


def run_ldap_ou_import(
    *,
    dry_run: bool = False,
    page_size: int = DEFAULT_OU_PAGE_SIZE,
    fetcher: Callable[..., list[LdapOuEntry]] | None = None,
    search_base: str | None = None,
    excluded_dns: Iterable[str] | None = None,
) -> OuImportResult:
    """LDAP の ou 読み込みと Department 反映を実行するエントリーポイント。

    - AUTH_BACKEND が ldap / both 以外（local 等）では何もせず skipped_local=True を返す。
    - dry_run=True の場合は DB も ActionLog も書き込まない。
    - dry_run=False の場合は、成功・失敗いずれも ActionLog('ldap_ou_imported') を記録する。
    """
    if not is_ldap_backend_enabled():
        return OuImportResult(dry_run=dry_run, skipped_local=True)

    resolved_base = (search_base if search_base is not None else get_ldap_ou_search_base()).strip()
    resolved_excluded = (
        list(excluded_dns) if excluded_dns is not None else get_ldap_excluded_ou_dns()
    )
    read_fn = fetcher or fetch_ldap_ous

    from permissions.services import AccessListService

    try:
        ous = read_fn(resolved_base, page_size=page_size)
        with AccessListService.defer_rebuild(
            non_blocking=True,
            suppress_only=dry_run,
            source="ldap_ou_import",
        ):
            result = sync_ldap_departments(
                ous,
                resolved_excluded,
                dry_run=dry_run,
                search_base=resolved_base,
            )
    except Exception as exc:
        if not dry_run:
            ActionLog.record(
                None,
                LDAP_OU_IMPORTED_ACTION,
                object_repr="import_ldap_departments",
                data={
                    "status": "failed",
                    "success": False,
                    "dry_run": False,
                    "search_base": resolved_base,
                    "total_fetched": 0,
                    "excluded_count": 0,
                    "target_count": 0,
                    "added_count": 0,
                    "renamed_count": 0,
                    "moved_count": 0,
                    "linked_count": 0,
                    "ambiguous_count": 0,
                    "missing_count": 0,
                    "duplicate_count": 0,
                    "unchanged_count": 0,
                    "error": str(exc),
                },
                note=str(exc),
            )
        raise

    if not dry_run:
        # 単独実行時（まとめバッチが外側になければ）直後に実効管理者 0 人の ACL を検査・通知（§4.2.1）
        if not AccessListService.has_active_defer_batch():
            AccessListService.detect_and_notify_zero_admin_acls(source="ldap_ou_import")

        summary_note = (
            f"追加={len(result.added)}, 改名={len(result.renamed)}, 移動={len(result.moved)}, "
            f"結び付け={len(result.linked)}, 複数候補={len(result.ambiguous)}, "
            f"消えたou={len(result.missing)}, 重複={len(result.duplicates)}, "
            f"変更なし={result.unchanged_count}"
        )
        ActionLog.record(
            None,
            LDAP_OU_IMPORTED_ACTION,
            object_repr="import_ldap_departments",
            data=result.to_actionlog_data(),
            note=summary_note,
        )

    return result
