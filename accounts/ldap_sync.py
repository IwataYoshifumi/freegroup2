"""LDAP 同期処理本体（仕様書 §5.4 / ACL設計方針 v1.28 §6.6）。

django-auth-ldap の populate_user シグナル経由、および夜間の所属確認から呼ばれる関数群。
DB 書き込み・判定のみで認証ネットワーク通信には関与しない（責務分離）。
"""

from dataclasses import dataclass
import logging
import os

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError

from actionlogs.models import ActionLog

from .constants import AuthSource
from .ldap_ou_sync import (
    LDAP_OU_IMPORTED_ACTION,
    dn_match_key,
    get_ldap_excluded_ou_dns,
    parse_ldap_uid,
    split_dn_rdns,
)
from .models import CustomUser, Department, LdapGroup

logger = logging.getLogger(__name__)

VALID_LDAP_DEPARTMENT_SOURCES = ("attribute", "ou")


@dataclass(frozen=True)
class DepartmentResolution:
    """LDAP ユーザーの所属部署決定結果。"""

    department: Department | None
    should_update: bool
    reason: str = ""
    planned_department_name: str | None = None


def get_ldap_department_source() -> str:
    """LDAP 部署決定方式設定（attribute / ou）を取得・検証する。"""
    raw = getattr(settings, "LDAP_DEPARTMENT_SOURCE", None)
    if raw is None:
        raw = os.getenv("LDAP_DEPARTMENT_SOURCE", "attribute")
    value = str(raw).strip()
    if value not in VALID_LDAP_DEPARTMENT_SOURCES:
        raise ImproperlyConfigured(
            f"LDAP_DEPARTMENT_SOURCE に不正な値 {value!r} が設定されています。"
            f"許可されている値は {', '.join(VALID_LDAP_DEPARTMENT_SOURCES)} です。"
        )
    return value


def has_successful_ldap_ou_import() -> bool:
    """1-2 の LDAP ou 読み込みコマンドが 1 回以上成功しているかを返す。"""
    return ActionLog.objects.filter(
        action=LDAP_OU_IMPORTED_ACTION,
        data__status="success",
    ).exists()


def _extract_attr_str(attrs: dict, attr_name: str) -> str | None:
    """LDAP 属性辞書から先頭値を文字列（bytes 含む・空白除去・空文字は None）として取得する。"""
    if not attrs:
        return None
    target = attr_name.lower()
    for key, vals in attrs.items():
        if str(key).lower() == target:
            if not vals:
                return None
            raw = vals[0]
            if raw is None:
                return None
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            text = text.strip()
            return text or None
    return None


def resolve_ldap_user_department(
    user: CustomUser | None,
    *,
    dn: str,
    attrs: dict,
    create_missing: bool = True,
) -> DepartmentResolution:
    """設定（attribute / ou）に従い、LDAP ユーザーの所属先 Department を決定する。

    ログイン時と夜間の確認（1-3b）の両方から利用する共通処理。
    - ローカルユーザー（auth_source='local' かつ既存）の所属は変更しない。
    - 'attribute' モード: departmentNumber → department の順で探す。手動部署は書き換えず、
      名前のみで複数候補に当たる場合・属性がない場合は空欄にする。
    - 'ou' モード: 部署を作らず、本人の DN から読み込み済み部署を引く（除外 ou はスキップ）。
      1-2 の成功記録が 1 度もない間は既存ユーザーの所属を変えず、新規は空欄のままにする。
    """
    if user is not None and not user._state.adding and user.auth_source == AuthSource.LOCAL:
        return DepartmentResolution(
            department=user.department,
            should_update=False,
            reason="local_user",
        )

    source = get_ldap_department_source()
    if source == "ou":
        return _resolve_department_by_ou(user, dn=dn)
    return _resolve_department_by_attribute(attrs, create_missing=create_missing)


def _resolve_department_by_attribute(
    attrs: dict,
    *,
    create_missing: bool = True,
) -> DepartmentResolution:
    """属性（departmentNumber / department）で所属先 Department を決める。"""
    dept_name = _extract_attr_str(attrs, "department")
    dept_code = _extract_attr_str(attrs, "departmentNumber")

    if dept_name is None and dept_code is None:
        return DepartmentResolution(
            department=None,
            should_update=True,
            reason="no_department_attribute",
        )

    if dept_code:
        existing = Department.objects.filter(code=dept_code).first()
        if existing is not None:
            if existing.auth_source == AuthSource.LDAP and dept_name and existing.name != dept_name:
                existing.name = dept_name
                existing.save(update_fields=["name", "updated_at"])
            # 手動の部署（auth_source=local）に当たった場合もそのまま入れ、部署自体は書き換えない
            return DepartmentResolution(
                department=existing,
                should_update=True,
                reason="matched_by_code",
            )
        if not create_missing:
            return DepartmentResolution(
                department=None,
                should_update=True,
                reason="would_create_by_code",
                planned_department_name=dept_name or dept_code,
            )
        created = Department.objects.create(
            code=dept_code,
            name=dept_name or dept_code,
            auth_source=AuthSource.LDAP,
        )
        return DepartmentResolution(
            department=created,
            should_update=True,
            reason="created_by_code",
        )

    # 番号がなく名前だけで探す場合
    matches = list(Department.objects.filter(name=dept_name))
    if len(matches) >= 2:
        logger.warning(
            "Department resolution left blank: multiple departments matched name='%s' (%d matches).",
            dept_name,
            len(matches),
        )
        return DepartmentResolution(
            department=None,
            should_update=True,
            reason="ambiguous_name",
        )
    if len(matches) == 1:
        return DepartmentResolution(
            department=matches[0],
            should_update=True,
            reason="matched_by_name",
        )
    if not create_missing:
        return DepartmentResolution(
            department=None,
            should_update=True,
            reason="would_create_by_name",
            planned_department_name=dept_name,
        )
    created = Department.objects.create(
        name=dept_name,
        auth_source=AuthSource.LDAP,
    )
    return DepartmentResolution(
        department=created,
        should_update=True,
        reason="created_by_name",
    )


def _resolve_department_by_ou(
    user: CustomUser | None,
    *,
    dn: str,
) -> DepartmentResolution:
    """読み込み済みの ou（DN 階層）から所属先 Department を引く。部署の新規作成は行わない。"""
    if not has_successful_ldap_ou_import():
        current_dept = (
            user.department if (user is not None and not user._state.adding) else None
        )
        return DepartmentResolution(
            department=current_dept,
            should_update=False,
            reason="ou_import_not_completed",
        )

    rdns = split_dn_rdns(dn or "")
    if len(rdns) <= 1:
        return DepartmentResolution(
            department=None,
            should_update=True,
            reason="no_ou_in_dn",
        )

    ldap_depts = (
        Department.objects.filter(auth_source=AuthSource.LDAP)
        .exclude(ldap_dn__isnull=True)
        .exclude(ldap_dn="")
    )
    dept_by_dn_key = {dn_match_key(d.ldap_dn): d for d in ldap_depts}
    excluded_keys = {dn_match_key(x) for x in get_ldap_excluded_ou_dns() if dn_match_key(x)}

    # 本人自身の先頭 RDN（uid=... / cn=...）を除いた祖先を近い順に辿る
    for start in range(1, len(rdns)):
        ancestor_dn = ",".join(rdns[start:])
        ancestor_key = dn_match_key(ancestor_dn)
        if ancestor_key in excluded_keys:
            continue
        matched = dept_by_dn_key.get(ancestor_key)
        if matched is not None:
            return DepartmentResolution(
                department=matched,
                should_update=True,
                reason="matched_by_ou_dn",
            )

    return DepartmentResolution(
        department=None,
        should_update=True,
        reason="no_matching_ou",
    )


def _sync_ldap_uid_on_login(user: CustomUser, ldap_user_info, *, is_new: bool) -> None:
    """固定ID（ldap_uid）の照合・初回保存を行う。

    - 既存ユーザーに ldap_uid が記録済みで、今回の値が異なり取得できている場合は
      サーバーログへ記録した上で PermissionDenied を送出し、ログインを拒否する。
    - 記録が空のとき、今回取得できた値が他ユーザーに未割当なら保存する。
      他ユーザーに割り当て済みの場合は保存せずそのまま進める（エラーにしない）。
    """
    attrs = getattr(ldap_user_info, "attrs", {}) or {}
    incoming_uid = parse_ldap_uid(attrs)
    recorded_uid = (user.ldap_uid or "").strip() or None

    if not is_new and recorded_uid is not None:
        if incoming_uid is not None and incoming_uid != recorded_uid:
            logger.warning(
                "LDAP login rejected due to ldap_uid mismatch: username='%s', "
                "recorded_ldap_uid='%s', incoming_ldap_uid='%s'.",
                user.username,
                recorded_uid,
                incoming_uid,
            )
            raise PermissionDenied(
                f"LDAP 固定識別子（ldap_uid）が一致しないためログインを拒否しました: {user.username}"
            )
        # 同一値または今回未取得（None）：既存の記録を上書きせず維持
        return

    if not recorded_uid and incoming_uid:
        dup_qs = CustomUser.objects.filter(ldap_uid=incoming_uid)
        if user.pk is not None:
            dup_qs = dup_qs.exclude(pk=user.pk)
        if dup_qs.exists():
            logger.warning(
                "Skipped assigning ldap_uid='%s' to username='%s': already assigned to another user.",
                incoming_uid,
                user.username,
            )
            return
        user.ldap_uid = incoming_uid


def sync_ldap_user(user, ldap_user_info):
    """LDAP 認証成功時に呼ばれ、CustomUser の各フィールドを同期する（仕様書 §5.4 / §6.6）。

    [性質] 副作用あり（DB 書込：CustomUser / Department を同期、user.save）
    [入力] user: CustomUser（django-auth-ldap が既に作成・取得済み、未 save の状態）
           ldap_user_info: django_auth_ldap.backend._LDAPUser（属性取得用）
    [出力] None
    [例外] ValidationError（同名 local ユーザが既存の場合）
           PermissionDenied（記録済みの ldap_uid と不一致の場合）
    """
    _check_username_collision(user)

    is_new = user._state.adding
    _sync_ldap_uid_on_login(user, ldap_user_info, is_new=is_new)

    attrs = getattr(ldap_user_info, "attrs", {}) or {}
    dn = getattr(ldap_user_info, "dn", "") or ""

    if is_new:
        # 新規作成時のみ初期化
        user.auth_source = AuthSource.LDAP
        user.role = None  # 管理者承認待ち
        user.ldap_dn = dn
        user.set_unusable_password()  # ローカル認証経由のログインを防止（セキュリティ）
        # is_active は ldap_user_info の disabled 属性から判定
        user.is_active = _get_ldap_active_state(ldap_user_info, default=True)
    else:
        # 既存更新時: is_active は disabled 方向のみ同期（仕様書 §5.4）
        ldap_active = _get_ldap_active_state(ldap_user_info, default=None)
        if ldap_active is False:
            user.is_active = False
        # ldap_active is True / None なら user.is_active は触らない（退職処理を尊重）

    # email / name / department は新規・既存とも LDAP から反映（仕様書 §5.3 / §5.4 / §6.6）
    user.email = _extract_attr_str(attrs, "mail") or ""
    user.first_name = _extract_attr_str(attrs, "givenName") or ""
    user.last_name = _extract_attr_str(attrs, "sn") or ""

    from permissions.services import AccessListService

    with AccessListService.defer_rebuild(non_blocking=True, source="ldap_login"):
        dept_resolution = resolve_ldap_user_department(user, dn=dn, attrs=attrs)
        if dept_resolution.should_update:
            user.department = dept_resolution.department

        user.save()


def sync_ldap_department(ldap_user_info):
    """LDAP user 情報から所属 Department を決定する後方互換ラッパー（仕様書 §5.4 / §6.6）。"""
    attrs = getattr(ldap_user_info, "attrs", {}) or {}
    dn = getattr(ldap_user_info, "dn", "") or ""
    resolution = resolve_ldap_user_department(None, dn=dn, attrs=attrs)
    return resolution.department


def sync_ldap_groups(user, ldap_user_info):
    """LDAP user の memberOf 属性から LdapGroup を upsert し M2M に反映（仕様書 §5.4）。

    [性質] 副作用あり（DB 書込：LdapGroup upsert + user.ldap_groups M2M set）
    [入力] user: CustomUser（既に save 済み）
           ldap_user_info: django_auth_ldap.backend._LDAPUser
    [出力] None

    auth.Group には触らない（v1.5.0 では memberOf は LdapGroup として独自管理、
    auth.Group は管理者が手動運用する、仕様書 §5.4）。
    """
    member_of = ldap_user_info.attrs.get("memberOf", [])
    ug_ids = []
    for dn in member_of:
        ug, _ = LdapGroup.objects.update_or_create(
            ldap_dn=dn,
            defaults={
                "name": _extract_cn_from_dn(dn),
                "auth_source": AuthSource.LDAP,
            },
        )
        ug_ids.append(ug.pk)
    user.ldap_groups.set(ug_ids)


def _check_username_collision(user):
    """[性質] 副作用あり（例外）／同名の auth_source='local' ユーザが既存なら ValidationError。"""
    if user._state.adding:
        if CustomUser.objects.filter(
            username=user.username,
            auth_source=AuthSource.LOCAL,
        ).exists():
            logger.error(
                "LDAP user creation blocked: username '%s' already exists as a local user.",
                user.username,
            )
            raise ValidationError(
                f"同名のローカルユーザが既に存在します: {user.username}"
            )


def _get_ldap_active_state(ldap_user_info, default=True):
    """[性質] 純関数／LDAP 属性から is_active 相当を判定。

    AD: userAccountControl の 0x2 (ACCOUNTDISABLE) ビット
    389DS: nsAccountLock = 'true' なら無効
    取得不可なら default を返す。
    """
    attrs = ldap_user_info.attrs
    uac_str = _extract_attr_str(attrs, "userAccountControl")
    if uac_str is not None:
        uac = int(uac_str)
        return not bool(uac & 0x2)
    ns_lock = _extract_attr_str(attrs, "nsAccountLock")
    if ns_lock is not None:
        return ns_lock.lower() != "true"
    return default


def _extract_cn_from_dn(dn):
    """[性質] 純関数／LDAP DN から CN 値を抽出（'cn=foo,ou=bar' → 'foo'）。"""
    for part in dn.split(","):
        if part.strip().lower().startswith("cn="):
            return part.split("=", 1)[1].strip()
    return dn
