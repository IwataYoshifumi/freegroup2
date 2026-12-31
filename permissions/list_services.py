"""5つのアクセス範囲リスト（DealList/PersonList/QuotationList/CampaignList/ActivityList）の共通サービス。"""

from __future__ import annotations

import uuid
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, models, transaction
from django.db.models.deletion import ProtectedError

from accounts.models import CustomUser
from common.list_colors import calc_next_list_color

from .list_registry import LIST_SPEC_BY_KEY, LIST_SPECS, AccessScopedListSpec
from .models import AccessList, validate_color_pair


def _parse_uuid(value: Any) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value).strip())
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"不正な ID です: {value!r}") from exc


def get_next_default_list_colors(model_cls) -> tuple[str, str]:
    """
    同じ種類のリスト（無効を含む）で使われている数がいちばん少ない色の組を返す。

    [性質] 準関数（DB読み取り）
    [入力] model_cls: 既定の色を持つリストのモデル
    [出力] (背景色, 文字色)
    """
    return calc_next_list_color(
        model_cls.objects.values_list("default_background_color", "default_text_color")
    )


def _default_color_values(model_cls, background_color, text_color) -> dict[str, str]:
    """[性質] 準関数（DB読み取り、ValidationError を raise）。作成時の色（両方空なら自動割り当て）。"""
    bg, fg = validate_color_pair(background_color, text_color)
    if not bg:
        bg, fg = get_next_default_list_colors(model_cls)
    return {"default_background_color": bg, "default_text_color": fg}


def _list_setting_values(spec: AccessScopedListSpec, obj) -> dict[str, str]:
    """[性質] 純関数。操作ログに残す、旗で有無が変わる項目の値。"""
    values: dict[str, str] = {}
    if spec.has_edit_scope:
        values["edit_scope"] = obj.edit_scope
    if spec.has_default_color:
        values["default_background_color"] = obj.default_background_color
        values["default_text_color"] = obj.default_text_color
    return values


def can_use_list_menu(user, spec: AccessScopedListSpec) -> bool:
    """対象のリスト管理一覧画面・サイドバーを表示・入場できるか判定する。"""
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return any(
        user.has_perm(p)
        for p in (spec.view_perm, spec.add_perm, spec.change_perm, spec.delete_perm)
    )


def can_create_entity_list(user, spec: AccessScopedListSpec) -> bool:
    """リスト新規作成権限（<app>.add_*list またはスーパーユーザー）を判定する。"""
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return False
    return bool(getattr(user, "is_superuser", False) or user.has_perm(spec.add_perm))


def can_edit_entity_list(user, spec: AccessScopedListSpec, obj) -> bool:
    """リスト変更・無効化・有効化権限（change_* かつ対象リストの ACL 管理者、またはスーパーユーザー）を判定する。"""
    from permissions.services import AccessListService

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
        or obj is None
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not user.has_perm(spec.change_perm):
        return False
    return obj.access_list_id in AccessListService.administrable_access_list_ids(user)


def can_delete_entity_list(user, spec: AccessScopedListSpec, obj) -> bool:
    """リスト削除権限（delete_* かつ対象リストの ACL 管理者、またはスーパーユーザー）を判定する。"""
    from permissions.services import AccessListService

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
        or obj is None
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if not user.has_perm(spec.delete_perm):
        return False
    return obj.access_list_id in AccessListService.administrable_access_list_ids(user)


def record_default_list_rejection(
    obj,
    *,
    operator: CustomUser | None,
    attempted_action: str,
) -> None:
    """デフォルトリストの無効化・削除拒否を ActionLog に記録する（§4.9 / §4.10）。"""
    from actionlogs.models import ActionLog

    action_label = "無効化" if attempted_action == "disable" else "削除"
    ActionLog.record(
        user=operator,
        action="list_default_action_rejected",
        content_object=obj,
        object_repr=obj.name,
        data={
            "model": obj._meta.label_lower,
            "list_id": str(obj.pk),
            "name": obj.name,
            "attempted_action": attempted_action,
            "is_default": True,
        },
        note=f"デフォルトリスト「{obj.name}」の{action_label}を拒否しました",
    )


def create_entity_list(
    spec: AccessScopedListSpec,
    *,
    name: str,
    description: str = "",
    access_list: AccessList,
    edit_scope: str | None = None,
    default_background_color: str | None = None,
    default_text_color: str | None = None,
    operator: CustomUser,
    enforce_permissions: bool = True,
):
    """5リストの共通新規作成処理（権限・ACL管理者検証・ActionLog記録）。

    edit_scope は編集範囲を持つ種類だけ、既定の色は既定の色を持つ種類だけで使う。
    既定の色が両方空なら、使用の少ない組を自動で割り当てる。
    """
    from actionlogs.models import ActionLog
    from permissions.services import AccessListService

    if enforce_permissions and not can_create_entity_list(operator, spec):
        raise PermissionDenied(f"{spec.kind_label}を作成する権限がありません。")

    clean_name = (name or "").strip()
    if not clean_name:
        raise ValidationError("名前を入力してください。")

    admin_acl_ids = AccessListService.administrable_access_list_ids(operator)
    if access_list is None or access_list.pk not in admin_acl_ids:
        raise ValidationError("選択したアクセスリストの管理者ではありません。")

    model_cls = spec.get_model()
    with transaction.atomic():
        flag_values = {}
        if spec.has_edit_scope:
            flag_values["edit_scope"] = edit_scope
        if spec.has_default_color:
            flag_values.update(
                _default_color_values(
                    model_cls, default_background_color, default_text_color
                )
            )
        obj = model_cls(
            name=clean_name,
            description=description or "",
            access_list=access_list,
            is_disabled=False,
            is_default=False,
            created_by=operator,
            **flag_values,
        )
        obj.full_clean()
        obj.save()

        ActionLog.record(
            user=operator,
            action=f"{spec.key}_created",
            content_object=obj,
            object_repr=obj.name,
            data={
                "list_kind": spec.key,
                "list_id": str(obj.pk),
                "name": obj.name,
                "access_list_id": str(obj.access_list_id),
                **_list_setting_values(spec, obj),
            },
            note=f"{spec.kind_label}「{obj.name}」を作成しました",
        )
        return obj


def update_entity_list(
    spec: AccessScopedListSpec,
    obj_or_id,
    *,
    name: str,
    description: str = "",
    access_list: AccessList,
    edit_scope: str | None = None,
    default_background_color: str | None = None,
    default_text_color: str | None = None,
    operator: CustomUser,
    enforce_permissions: bool = True,
):
    """5リストの共通更新処理（変更権限・前後ACL管理者検証・ActionLog記録）。

    既定の色は None なら今の値のまま。両方空文字なら既定の色なしにする。
    """
    from actionlogs.models import ActionLog
    from permissions.services import AccessListService

    model_cls = spec.get_model()
    obj_uuid = obj_or_id.pk if isinstance(obj_or_id, model_cls) else _parse_uuid(obj_or_id)

    with transaction.atomic():
        locked = model_cls.objects.select_for_update().get(pk=obj_uuid)
        if enforce_permissions and not can_edit_entity_list(operator, spec, locked):
            raise PermissionDenied(f"この{spec.kind_label}を変更する権限がありません。")

        admin_acl_ids = AccessListService.administrable_access_list_ids(operator)
        if access_list is None or access_list.pk not in admin_acl_ids:
            raise ValidationError("変更先のアクセスリストの管理者ではありません。")

        clean_name = (name or "").strip()
        if not clean_name:
            raise ValidationError("名前を入力してください。")

        before = {
            "name": locked.name,
            "access_list_id": str(locked.access_list_id),
            **_list_setting_values(spec, locked),
        }
        locked.name = clean_name
        locked.description = description or ""
        locked.access_list = access_list
        if spec.has_edit_scope:
            locked.edit_scope = edit_scope
        if spec.has_default_color:
            if default_background_color is not None:
                locked.default_background_color = default_background_color
            if default_text_color is not None:
                locked.default_text_color = default_text_color
        locked.full_clean()
        locked.save()

        ActionLog.record(
            user=operator,
            action=f"{spec.key}_updated",
            content_object=locked,
            object_repr=locked.name,
            data={
                "list_kind": spec.key,
                "list_id": str(locked.pk),
                "before": before,
                "after": {
                    "name": locked.name,
                    "access_list_id": str(locked.access_list_id),
                    **_list_setting_values(spec, locked),
                },
            },
            note=f"{spec.kind_label}「{locked.name}」を更新しました",
        )
        return locked


def disable_entity_list(
    spec: AccessScopedListSpec,
    obj_or_id,
    *,
    operator: CustomUser,
    enforce_permissions: bool = True,
):
    """5リストの共通無効化処理（デフォルト保護・ActionLog記録）。"""
    from actionlogs.models import ActionLog

    model_cls = spec.get_model()
    obj_uuid = obj_or_id.pk if isinstance(obj_or_id, model_cls) else _parse_uuid(obj_or_id)

    rejected_default_obj = None
    with transaction.atomic():
        locked = model_cls.objects.select_for_update().get(pk=obj_uuid)
        if enforce_permissions and not can_edit_entity_list(operator, spec, locked):
            raise PermissionDenied(f"この{spec.kind_label}を無効化する権限がありません。")
        if locked.is_default:
            rejected_default_obj = locked
        else:
            if locked.is_disabled:
                raise ValidationError(f"この{spec.kind_label}はすでに無効化されています。")

            locked.is_disabled = True
            locked.full_clean()
            locked.save(update_fields=["is_disabled", "updated_at"])

            ActionLog.record(
                user=operator,
                action=f"{spec.key}_disabled",
                content_object=locked,
                object_repr=locked.name,
                data={
                    "list_kind": spec.key,
                    "list_id": str(locked.pk),
                    "name": locked.name,
                },
                note=f"{spec.kind_label}「{locked.name}」を無効化しました",
            )
            return locked

    record_default_list_rejection(
        rejected_default_obj, operator=operator, attempted_action="disable"
    )
    raise ValidationError("デフォルトのリストは無効化できません。")


def enable_entity_list(
    spec: AccessScopedListSpec,
    obj_or_id,
    *,
    operator: CustomUser,
    enforce_permissions: bool = True,
):
    """5リストの共通有効化処理（ActionLog記録）。"""
    from actionlogs.models import ActionLog

    model_cls = spec.get_model()
    obj_uuid = obj_or_id.pk if isinstance(obj_or_id, model_cls) else _parse_uuid(obj_or_id)

    with transaction.atomic():
        locked = model_cls.objects.select_for_update().get(pk=obj_uuid)
        if enforce_permissions and not can_edit_entity_list(operator, spec, locked):
            raise PermissionDenied(f"この{spec.kind_label}を有効化する権限がありません。")
        if not locked.is_disabled:
            raise ValidationError(f"この{spec.kind_label}はすでに有効です。")

        locked.is_disabled = False
        locked.full_clean()
        locked.save(update_fields=["is_disabled", "updated_at"])

        ActionLog.record(
            user=operator,
            action=f"{spec.key}_enabled",
            content_object=locked,
            object_repr=locked.name,
            data={
                "list_kind": spec.key,
                "list_id": str(locked.pk),
                "name": locked.name,
            },
            note=f"{spec.kind_label}「{locked.name}」を有効化しました",
        )
        return locked


def get_entity_list_delete_block_reason(spec: AccessScopedListSpec, obj) -> str:
    """削除を拒否する理由（デフォルト保護・他モデル PROTECT 参照）を返す。削除可なら空文字。"""
    if obj.is_default:
        return "デフォルトのリストは削除できません。"
    model_cls = spec.get_model()
    ref_parts: list[str] = []
    for rel in model_cls._meta.related_objects:
        if not rel.one_to_many:
            continue
        if rel.on_delete is models.PROTECT:
            rel_model = rel.related_model
            field_name = rel.field.name
            count = rel_model._default_manager.filter(**{f"{field_name}_id": obj.pk}).count()
            if count > 0:
                verbose = getattr(rel_model._meta, "verbose_name", rel_model.__name__)
                ref_parts.append(f"{count} 件の{verbose}")
    if ref_parts:
        joined = "、".join(ref_parts)
        return f"この{spec.kind_label}は {joined}から使用されているため、削除できません。"
    return ""


def delete_entity_list(
    spec: AccessScopedListSpec,
    obj_or_id,
    *,
    operator: CustomUser,
    enforce_permissions: bool = True,
) -> None:
    """5リストの共通削除処理（デフォルト保護・参照保護・ActionLog記録）。"""
    from actionlogs.models import ActionLog

    model_cls = spec.get_model()
    obj_uuid = obj_or_id.pk if isinstance(obj_or_id, model_cls) else _parse_uuid(obj_or_id)

    rejected_default_obj = None
    with transaction.atomic():
        locked = model_cls.objects.select_for_update().get(pk=obj_uuid)
        if enforce_permissions and not can_delete_entity_list(operator, spec, locked):
            raise PermissionDenied(f"この{spec.kind_label}を削除する権限がありません。")
        if locked.is_default:
            rejected_default_obj = locked
        else:
            block_reason = get_entity_list_delete_block_reason(spec, locked)
            if block_reason:
                raise ValidationError(block_reason)
            obj_id_str = str(locked.pk)
            obj_name = locked.name
            acl_id_str = str(locked.access_list_id)
            try:
                locked.delete()
            except ProtectedError as exc:
                raise ValidationError(
                    f"この{spec.kind_label}は他のデータから参照されているため、削除できません。"
                ) from exc

            ActionLog.record(
                user=operator,
                action=f"{spec.key}_deleted",
                content_object=None,
                object_repr=obj_name,
                data={
                    "list_kind": spec.key,
                    "list_id": obj_id_str,
                    "name": obj_name,
                    "access_list_id": acl_id_str,
                },
                note=f"{spec.kind_label}「{obj_name}」を削除しました",
            )
            return

    record_default_list_rejection(
        rejected_default_obj, operator=operator, attempted_action="delete"
    )
    raise ValidationError("デフォルトのリストは削除できません。")


def get_access_list_list_usage(
    access_list_or_id: AccessList | uuid.UUID | str,
    *,
    viewer: CustomUser | None = None,
) -> dict:
    """指定 AccessList を参照している 5 リストの使用先一覧と閲覧不可件数を返す（§2.3.1.1 (2)）。"""
    from permissions.services import AccessListService, _to_acl_uuid

    acl_uuid = _to_acl_uuid(access_list_or_id)
    accessible_acl_ids = (
        AccessListService.accessible_access_list_ids(viewer)
        if viewer is not None
        else None
    )

    visible_items: list[dict] = []
    hidden_count = 0
    total_count = 0

    for spec in LIST_SPECS:
        model_cls = spec.get_model()
        rows = list(model_cls.objects.filter(access_list_id=acl_uuid).order_by("name"))
        total_count += len(rows)
        for obj in rows:
            is_visible = (
                accessible_acl_ids is None or obj.access_list_id in accessible_acl_ids
            )
            if not is_visible:
                hidden_count += 1
                continue
            visible_items.append(
                {
                    "spec": spec,
                    "obj": obj,
                    "kind_label": spec.kind_label,
                    "name": obj.name,
                    "is_disabled": obj.is_disabled,
                    "is_default": obj.is_default,
                    "can_edit": can_edit_entity_list(viewer, spec, obj)
                    if viewer is not None
                    else False,
                }
            )

    return {
        "total_count": total_count,
        "visible_items": visible_items,
        "hidden_count": hidden_count,
    }


def setup_default_lists_for_initial_acls(
    *,
    superuser: CustomUser,
    default_acl: AccessList,
) -> dict[str, dict]:
    """初期設定コマンド用に 5 種類のデフォルトリストを冪等に作成する（§9.1 (d)）。

    表がまだない種類のリストは飛ばす（過去の移行が初期設定を呼ぶため）。
    """
    results: dict[str, dict] = {}
    table_names = set(connection.introspection.table_names())
    for spec in LIST_SPECS:
        model_cls = spec.get_model()
        if model_cls._meta.db_table not in table_names:
            continue
        obj = model_cls.objects.filter(is_default=True).first()
        created = False
        if obj is None:
            flag_values = {}
            if spec.has_edit_scope:
                flag_values["edit_scope"] = spec.default_edit_scope
            if spec.has_default_color:
                flag_values.update(_default_color_values(model_cls, "", ""))
            obj = model_cls.objects.create(
                name=spec.default_name,
                description=spec.default_description,
                access_list=default_acl,
                is_disabled=False,
                is_default=True,
                created_by=superuser,
                **flag_values,
            )
            created = True
        results[spec.key] = {
            "spec": spec,
            "object": obj,
            "created": created,
        }
    return results


def backfill_default_entity_list(
    apps,
    *,
    app_label: str,
    model_name: str,
    fk_field: str,
    list_key: str,
    extra_filters: dict | None = None,
) -> None:
    """データマイグレーション共通処理：未設定レコードがあればデフォルトリストを作成・設定する（§9.1 / §9.2）。"""
    from permissions.services import AccessListService

    spec = LIST_SPEC_BY_KEY[list_key]
    target_model = apps.get_model(app_label, model_name)
    filters = {f"{fk_field}__isnull": True}
    if extra_filters:
        filters.update(extra_filters)
    null_qs = target_model.objects.filter(**filters)
    if not null_qs.exists():
        # データのない（または移行済み）DB では何もせず正常終了
        return

    list_model = apps.get_model(spec.app_label, spec.model_name)
    default_list = list_model.objects.filter(is_default=True).first()
    if default_list is None:
        custom_user_model = apps.get_model("accounts", "CustomUser")
        has_su = custom_user_model.objects.filter(
            is_superuser=True, is_active=True
        ).exists()
        if not has_su:
            raise ValidationError(
                f"既存の {model_name} レコードをデフォルトの{spec.kind_label}へ登録するために"
                "有効なスーパーユーザーが必要です。"
                "先に `python manage.py createsuperuser` でスーパーユーザーを作成してから "
                "`python manage.py migrate` を再実行してください。"
            )
        result = AccessListService.setup_initial_acls()
        default_list = result.default_lists[list_key]["object"]

    null_qs.update(**{f"{fk_field}_id": default_list.pk})


def resolve_default_person_list(*, operator=None):
    """デフォルト PersonList を取得する。未作成時は初期設定を実行して返す（管理コマンド等用）。"""
    from permissions.services import AccessListService

    person_list_model = LIST_SPEC_BY_KEY["person_list"].get_model()
    default_pl = person_list_model.objects.filter(is_default=True).first()
    if default_pl is not None:
        return default_pl
    result = AccessListService.setup_initial_acls(superuser=operator)
    return result.default_lists["person_list"]["object"]


def _is_active_authenticated(user) -> bool:
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def accessible_entity_list_ids(list_model, user):
    """閲覧可能なリストの ID 集合（values_list QuerySet、無効含む、スーパーユーザー全件・§4.10 / §6.2）。"""
    if not _is_active_authenticated(user):
        return list_model.objects.none().values_list("id", flat=True)
    if getattr(user, "is_superuser", False):
        return list_model.objects.values_list("id", flat=True)
    return (
        list_model.objects.filter(access_list__user_roles__user_id=user.pk)
        .distinct()
        .values_list("id", flat=True)
    )


def editable_entity_list_ids(list_model, user):
    """編集者以上の有効なリストの ID 集合（無効除外、スーパーユーザーは有効全件・§4.10 / §6.2）。"""
    from permissions.models import AclRole

    active = list_model.objects.filter(is_disabled=False)
    if not _is_active_authenticated(user):
        return list_model.objects.none().values_list("id", flat=True)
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


def validate_editable_entity_list(
    list_model,
    user,
    list_obj,
    *,
    field_name: str,
    label: str,
    required: bool = False,
):
    """対象リストが有効かつ user に編集権限があることを検証する（§4.10 / §4.13）。"""
    if list_obj is None:
        if required:
            raise ValidationError({field_name: f"{label}を選択してください。"})
        return None
    if list_obj.is_disabled:
        raise ValidationError({field_name: f"無効化された{label}は選択できません。"})
    if not editable_entity_list_ids(list_model, user).filter(pk=list_obj.pk).exists():
        raise PermissionDenied(f"選択した{label}に編集権限がありません。")
    return list_obj
