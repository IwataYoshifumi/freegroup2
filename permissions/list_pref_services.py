"""ユーザー別リスト表示設定（色・非表示）の共通サービスとフォーム（ACL 設計方針 v1.29 §2.3.6 / §4.11）。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Callable

from django import forms
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import FilteredRelation, Q
from django.urls import reverse

from common.list_colors import calc_effective_list_colors
from permissions.list_registry import LIST_SPEC_BY_KEY
from permissions.models import (
    _HEX_COLOR_RE,
    DISPLAY_NAME_MAX_LENGTH,
    validate_color_pair,
    validate_hex_color,
)


@dataclass(frozen=True)
class ListPrefSpec:
    """表示設定対象リスト種別（DealList / PersonList 等）のメタ定義。"""

    kind: str
    url_slug: str
    kind_label: str
    item_label: str
    list_app_label: str
    list_model_name: str
    pref_app_label: str
    pref_model_name: str
    fk_field_name: str
    colors_url_name: str
    toggle_visibility_url_name: str

    def get_list_model(self):
        return apps.get_model(self.list_app_label, self.list_model_name)

    def get_pref_model(self):
        return apps.get_model(self.pref_app_label, self.pref_model_name)


LIST_PREF_SPECS: tuple[ListPrefSpec, ...] = (
    ListPrefSpec(
        kind="deal_list",
        url_slug="deal-lists",
        kind_label="案件リスト",
        item_label="案件",
        list_app_label="deals",
        list_model_name="DealList",
        pref_app_label="deals",
        pref_model_name="DealListPreference",
        fk_field_name="deal_list",
        colors_url_name="permissions:deal_list_pref_colors",
        toggle_visibility_url_name="permissions:deal_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="person_list",
        url_slug="person-lists",
        kind_label="パーソンリスト",
        item_label="パーソン・コンタクト",
        list_app_label="persons",
        list_model_name="PersonList",
        pref_app_label="persons",
        pref_model_name="PersonListPreference",
        fk_field_name="person_list",
        colors_url_name="permissions:person_list_pref_colors",
        toggle_visibility_url_name="permissions:person_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="quotation_list",
        url_slug="quotation-lists",
        kind_label="見積リスト",
        item_label="見積書・請求書",
        list_app_label="quotations",
        list_model_name="QuotationList",
        pref_app_label="quotations",
        pref_model_name="QuotationListPreference",
        fk_field_name="quotation_list",
        colors_url_name="permissions:quotation_list_pref_colors",
        toggle_visibility_url_name="permissions:quotation_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="campaign_list",
        url_slug="campaign-lists",
        kind_label="キャンペーンリスト",
        item_label="キャンペーン",
        list_app_label="mailings",
        list_model_name="CampaignList",
        pref_app_label="mailings",
        pref_model_name="CampaignListPreference",
        fk_field_name="campaign_list",
        colors_url_name="permissions:campaign_list_pref_colors",
        toggle_visibility_url_name="permissions:campaign_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="activity_list",
        url_slug="activity-lists",
        kind_label="活動リスト",
        item_label="活動",
        list_app_label="activities",
        list_model_name="ActivityList",
        pref_app_label="activities",
        pref_model_name="ActivityListPreference",
        fk_field_name="activity_list",
        colors_url_name="permissions:activity_list_pref_colors",
        toggle_visibility_url_name="permissions:activity_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="calendar_list",
        url_slug="calendar-lists",
        kind_label="カレンダー",
        item_label="予定",
        list_app_label="schedules",
        list_model_name="Calendar",
        pref_app_label="schedules",
        pref_model_name="CalendarPreference",
        fk_field_name="calendar",
        colors_url_name="permissions:calendar_list_pref_colors",
        toggle_visibility_url_name="permissions:calendar_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="facility_list",
        url_slug="facility-lists",
        kind_label="施設リスト",
        item_label="施設の予約",
        list_app_label="facilities",
        list_model_name="FacilityList",
        pref_app_label="facilities",
        pref_model_name="FacilityListPreference",
        fk_field_name="facility_list",
        colors_url_name="permissions:facility_list_pref_colors",
        toggle_visibility_url_name="permissions:facility_list_pref_toggle_visibility",
    ),
    ListPrefSpec(
        kind="task_list",
        url_slug="task-lists",
        kind_label="タスクリスト",
        item_label="タスク",
        list_app_label="tasks",
        list_model_name="TaskList",
        pref_app_label="tasks",
        pref_model_name="TaskListPreference",
        fk_field_name="task_list",
        colors_url_name="permissions:task_list_pref_colors",
        toggle_visibility_url_name="permissions:task_list_pref_toggle_visibility",
    ),
)

LIST_PREF_SPEC_BY_KIND: dict[str, ListPrefSpec] = {
    spec.kind: spec for spec in LIST_PREF_SPECS
}


def sanitize_hex_color(value: str | None) -> str:
    """描画前に #RRGGBB 形式のみを通す防御的サニタイザ。"""
    if not value:
        return ""
    stripped = str(value).strip()
    if _HEX_COLOR_RE.fullmatch(stripped):
        return stripped.lower()
    return ""


def _is_active_authenticated(user) -> bool:
    return bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )


def has_display_name(kind: str) -> bool:
    """
    利用者ごとの表示名を持つ種類か（旗③）。色の組の必須と、非表示の効き方もこれで分ける。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] kind: str
    [出力] bool
    """
    spec = LIST_SPEC_BY_KEY.get(kind)
    return spec is not None and spec.has_display_name


def normalize_display_name(value: str | None) -> str:
    """
    表示名の前後の空白を取り除く（空白だけなら空）。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] value: str | None
    [出力] str
    """
    return (value or "").strip()


def _clean_colors(kind: str, background_color, text_color) -> tuple[str, str]:
    """[性質] 副作用あり（ValidationError を raise）。表示名を持つ種類は色を組で検証する。"""
    if has_display_name(kind):
        return validate_color_pair(background_color, text_color)
    bg = (background_color or "").strip()
    fg = (text_color or "").strip()
    validate_hex_color(bg)
    validate_hex_color(fg)
    return bg.lower(), fg.lower()


def _load_accessible_quotation_list_ids(user):
    from quotations.permissions import accessible_quotation_list_ids

    return accessible_quotation_list_ids(user)


def _load_editable_quotation_list_ids(user):
    from quotations.permissions import editable_quotation_list_ids

    return editable_quotation_list_ids(user)


def _load_accessible_campaign_list_ids(user):
    from mailings.services.permissions import accessible_campaign_list_ids

    return accessible_campaign_list_ids(user)


def _load_editable_campaign_list_ids(user):
    from mailings.services.permissions import editable_campaign_list_ids

    return editable_campaign_list_ids(user)


def _load_accessible_activity_list_ids(user):
    from activities.permissions import accessible_activity_list_ids

    return accessible_activity_list_ids(user)


def _load_editable_activity_list_ids(user):
    from activities.permissions import editable_activity_list_ids

    return editable_activity_list_ids(user)


def accessible_list_ids_for_kind(user, kind: str):
    """対象種別の閲覧可能リスト ID 群を返す。"""
    from permissions.services import AccessListService

    loaders: dict[str, Callable] = {
        "deal_list": AccessListService.accessible_deal_list_ids,
        "person_list": AccessListService.accessible_person_list_ids,
        "quotation_list": _load_accessible_quotation_list_ids,
        "campaign_list": _load_accessible_campaign_list_ids,
        "activity_list": _load_accessible_activity_list_ids,
        "calendar_list": AccessListService.accessible_calendar_list_ids,
        "facility_list": AccessListService.accessible_facility_list_ids,
        "task_list": AccessListService.accessible_task_list_ids,
    }
    return loaders[kind](user)


def editable_list_ids_for_kind(user, kind: str):
    """対象種別の編集可能な有効リスト ID 群を返す（無効除外）。"""
    from permissions.services import AccessListService

    loaders: dict[str, Callable] = {
        "deal_list": AccessListService.editable_deal_list_ids,
        "person_list": AccessListService.editable_person_list_ids,
        "quotation_list": _load_editable_quotation_list_ids,
        "campaign_list": _load_editable_campaign_list_ids,
        "activity_list": _load_editable_activity_list_ids,
        "calendar_list": AccessListService.editable_calendar_list_ids,
        "facility_list": AccessListService.editable_facility_list_ids,
        "task_list": AccessListService.editable_task_list_ids,
    }
    return loaders[kind](user)


def get_list_pref_map(user, kind: str) -> dict[uuid.UUID, dict]:
    """指定ユーザーの表示設定を 1 クエリで辞書化する（N+1 回避、§4.11.3）。"""
    if not _is_active_authenticated(user):
        return {}
    spec = LIST_PREF_SPEC_BY_KIND[kind]
    pref_model = spec.get_pref_model()
    fk_id_field = f"{spec.fk_field_name}_id"
    with_name = has_display_name(kind)
    fields = [fk_id_field, "background_color", "text_color", "is_hidden"]
    if with_name:
        fields.append("display_name")
    result = {}
    for row in pref_model.objects.filter(user_id=user.pk).values(*fields):
        item = {
            "background_color": sanitize_hex_color(row["background_color"]),
            "text_color": sanitize_hex_color(row["text_color"]),
            "is_hidden": bool(row["is_hidden"]),
        }
        if with_name:
            item["display_name"] = row["display_name"] or ""
        result[row[fk_id_field]] = item
    return result


def build_sidebar_list_filter(
    user, kind: str, *, visibility_url: str = "", field: str = "list"
) -> dict:
    """
    一覧画面のサイドバーに出す、リストの絞り込み（チェック・色・歯車）の内容を作る。

    対象は表示名を持たない種類（案件・パーソン・見積・キャンペーン・活動の各リスト）。
    出すのは閲覧できるリストだけで、非表示のものもチェックを外した状態で含める。

    [性質] 準関数（DB読み取り）
    [入力] user, kind,
           visibility_url: チェックの保存先（空なら共通の保存先）, field: 保存で送るリストIDの名前
    [出力] {label, visibility_url, field, items: [{pk, name, is_disabled, checked, save_url,
           background_color, text_color, own_background_color, own_text_color,
           default_background_color, default_text_color}]}
    """
    spec = LIST_PREF_SPEC_BY_KIND[kind]
    pref_map = get_list_pref_map(user, kind)
    lists = (
        spec.get_list_model()
        .objects.filter(pk__in=accessible_list_ids_for_kind(user, kind))
        .order_by("name", "pk")
    )
    items = []
    for target in lists:
        pref = pref_map.get(target.pk, {})
        own_bg = pref.get("background_color", "")
        own_fg = pref.get("text_color", "")
        default_bg = default_fg = ""
        background, text = own_bg, own_fg
        if hasattr(target, "default_background_color"):
            list_bg = sanitize_hex_color(target.default_background_color)
            list_fg = sanitize_hex_color(target.default_text_color)
            default_bg, default_fg = calc_effective_list_colors("", "", list_bg, list_fg)
            background, text = calc_effective_list_colors(own_bg, own_fg, list_bg, list_fg)
        items.append(
            {
                "pk": target.pk,
                "name": target.name,
                "is_disabled": target.is_disabled,
                "checked": not pref.get("is_hidden", False),
                "save_url": reverse(spec.colors_url_name, args=[target.pk]),
                "background_color": background,
                "text_color": text,
                "own_background_color": own_bg,
                "own_text_color": own_fg,
                "default_background_color": default_bg,
                "default_text_color": default_fg,
            }
        )
    return {
        "label": spec.kind_label,
        "visibility_url": visibility_url
        or reverse("permissions:list_pref_set_visibility", args=[kind]),
        "field": field,
        "items": items,
    }


def get_named_list_pref_map(user, kind: str) -> dict[uuid.UUID, dict]:
    """
    閲覧できるリストごとの表示情報（名前・表示名・色・非表示・順番）を1クエリで辞書にする。

    表示名と既定の色を持つ種類（カレンダー・タスクリスト）用。表示設定の行がないリストも含める。
    予定などの帯を描く画面は、これを画面ごとに1回だけ呼ぶ（仕様書 §4.1.1・§4.1.2）。

    [性質] 準関数（DB読み取り）
    [入力] user, kind: "calendar_list" | "task_list"
    [出力] {リストID: {name, label, display_name, background_color, text_color,
           default_background_color, default_text_color, effective_background_color,
           effective_text_color, is_hidden, sort_order, is_disabled}}
           background_color・text_color は利用者自身の色（未設定は空）。
    """
    if not _is_active_authenticated(user):
        return {}
    list_model = LIST_PREF_SPEC_BY_KIND[kind].get_list_model()
    rows = (
        list_model.objects.filter(pk__in=accessible_list_ids_for_kind(user, kind))
        .annotate(
            my_pref=FilteredRelation(
                "user_prefs", condition=Q(user_prefs__user_id=user.pk)
            )
        )
        .values(
            "pk",
            "name",
            "is_disabled",
            "default_background_color",
            "default_text_color",
            "my_pref__display_name",
            "my_pref__background_color",
            "my_pref__text_color",
            "my_pref__is_hidden",
            "my_pref__sort_order",
        )
        .order_by("name", "pk")
    )
    result = {}
    for row in rows:
        display_name = row["my_pref__display_name"] or ""
        bg = sanitize_hex_color(row["my_pref__background_color"])
        fg = sanitize_hex_color(row["my_pref__text_color"])
        default_bg = sanitize_hex_color(row["default_background_color"])
        default_fg = sanitize_hex_color(row["default_text_color"])
        effective_bg, effective_fg = calc_effective_list_colors(
            bg, fg, default_bg, default_fg
        )
        result[row["pk"]] = {
            "name": row["name"],
            "label": display_name or row["name"],
            "display_name": display_name,
            "background_color": bg,
            "text_color": fg,
            "default_background_color": default_bg,
            "default_text_color": default_fg,
            "effective_background_color": effective_bg,
            "effective_text_color": effective_fg,
            "is_hidden": bool(row["my_pref__is_hidden"]),
            "sort_order": row["my_pref__sort_order"],
            "is_disabled": row["is_disabled"],
        }
    return result


def hidden_list_ids(user, kind: str) -> set[uuid.UUID]:
    """指定ユーザーが非表示にしているリスト ID 集合を返す（権限判定には使わない、§4.11.4）。"""
    if not _is_active_authenticated(user):
        return set()
    spec = LIST_PREF_SPEC_BY_KIND[kind]
    pref_model = spec.get_pref_model()
    fk_id_field = f"{spec.fk_field_name}_id"
    return set(
        pref_model.objects.filter(user_id=user.pk, is_hidden=True).values_list(
            fk_id_field, flat=True
        )
    )


def build_all_editable_hidden_warning(kind: str) -> str:
    """編集できる同種の有効リストがすべて非表示になったときの警告メッセージ（§4.11.4）。"""
    spec = LIST_PREF_SPEC_BY_KIND[kind]
    if has_display_name(kind):
        # カレンダー・タスクリストの非表示は、一覧・検索には効かない（§14.1）
        return (
            f"編集できる{spec.kind_label}をすべて非表示にすると、"
            f"自分が扱う{spec.item_label}が月・週・日の画面と購読URLに出なくなります。"
            "一覧・検索には出ます。"
        )
    return (
        f"編集できる{spec.kind_label}をすべて非表示にすると、"
        f"自分が扱う{spec.item_label}が一覧に出なくなります。"
        "「非表示のリストも含める」で見られます。"
    )


def will_hiding_list_hide_all_editable(
    *,
    editable_active_ids: set[uuid.UUID],
    current_hidden_ids: set[uuid.UUID],
    target_list_id: uuid.UUID,
    currently_hidden: bool,
) -> bool:
    """指定リストを非表示に切り替えたとき、編集できる同種の有効リストがすべて非表示になるかを判定する。"""
    if currently_hidden or not editable_active_ids:
        return False
    projected_hidden = current_hidden_ids | {target_list_id}
    return editable_active_ids.issubset(projected_hidden)


def _validate_target_access(user, kind: str, target_list) -> ListPrefSpec:
    if not _is_active_authenticated(user):
        raise PermissionDenied("ログイン中の有効ユーザーのみ設定を変更できます。")

    spec = LIST_PREF_SPEC_BY_KIND[kind]
    list_model = spec.get_list_model()
    if target_list is None or not isinstance(target_list, list_model):
        raise PermissionDenied("不正なリストが指定されました。")

    accessible_ids = set(accessible_list_ids_for_kind(user, kind))
    if target_list.pk not in accessible_ids:
        raise PermissionDenied("閲覧権限のないリストの表示設定は変更できません。")
    return spec


def _upsert_preference(
    *,
    user,
    spec: ListPrefSpec,
    target_list,
    updater: Callable[[object], None],
    create_defaults: dict,
):
    """遅延作成＋一意制約競合時は更新へ切り替えて保存する共通原子処理（§4.11.3）。"""
    pref_model = spec.get_pref_model()
    fk_filter = {spec.fk_field_name: target_list}

    with transaction.atomic():
        pref = (
            pref_model.objects.select_for_update()
            .filter(user=user, **fk_filter)
            .first()
        )
        if pref is None:
            try:
                with transaction.atomic():
                    pref = pref_model.objects.create(
                        user=user,
                        **fk_filter,
                        **create_defaults,
                    )
            except IntegrityError:
                pref = (
                    pref_model.objects.select_for_update()
                    .get(user=user, **fk_filter)
                )
                updater(pref)
        else:
            updater(pref)
    return pref


def save_list_colors(
    *,
    user,
    kind: str,
    target_list,
    background_color: str = "",
    text_color: str = "",
    display_name: str | None = None,
):
    """本人用の背景色・文字色（と表示名）を保存する（非表示フラグは変更しない）。

    display_name は表示名を持つ種類だけで使い、None なら今の値のまま。
    """
    spec = _validate_target_access(user, kind, target_list)
    bg, fg = _clean_colors(kind, background_color, text_color)

    values = {"background_color": bg, "text_color": fg}
    if has_display_name(kind) and display_name is not None:
        name = normalize_display_name(display_name)
        if len(name) > DISPLAY_NAME_MAX_LENGTH:
            raise ValidationError(
                f"表示名は{DISPLAY_NAME_MAX_LENGTH}文字以内で入力してください。"
            )
        values["display_name"] = name

    def _apply_colors(pref):
        for field_name, value in values.items():
            setattr(pref, field_name, value)
        pref.save(update_fields=[*values, "updated_at"])

    return _upsert_preference(
        user=user,
        spec=spec,
        target_list=target_list,
        updater=_apply_colors,
        create_defaults={**values, "is_hidden": False},
    )


def toggle_list_visibility(*, user, kind: str, target_list) -> tuple[object, bool]:
    """本人用の表示・非表示だけを切り替える（背景色・文字色は変更しない）。

    戻り値: (保存済み Preference インスタンス, 編集可能な有効リスト全非表示の警告要否)
    """
    spec = _validate_target_access(user, kind, target_list)

    def _flip_visibility(pref):
        pref.is_hidden = not bool(pref.is_hidden)
        pref.save(update_fields=["is_hidden", "updated_at"])

    pref = _upsert_preference(
        user=user,
        spec=spec,
        target_list=target_list,
        updater=_flip_visibility,
        create_defaults={
            "background_color": "",
            "text_color": "",
            "is_hidden": True,
        },
    )

    should_warn = False
    if pref.is_hidden:
        editable_active_ids = set(editable_list_ids_for_kind(user, kind))
        if editable_active_ids:
            now_hidden_ids = hidden_list_ids(user, kind)
            if editable_active_ids.issubset(now_hidden_ids):
                should_warn = True

    return pref, should_warn


def set_list_visibility(*, user, kind: str, target_list, is_hidden: bool):
    """本人用の表示・非表示を、指定の値にする（色は変えない）。

    切り替え（反転）ではないので、画面のチェックの状態をそのまま保存できる。

    [性質] 副作用あり（DB書き込み。PermissionDenied を raise）
    [入力] user, kind, target_list, is_hidden
    [出力] 保存した表示設定
    """
    spec = _validate_target_access(user, kind, target_list)

    def _apply(pref):
        pref.is_hidden = is_hidden
        pref.save(update_fields=["is_hidden", "updated_at"])

    return _upsert_preference(
        user=user,
        spec=spec,
        target_list=target_list,
        updater=_apply,
        create_defaults={"background_color": "", "text_color": "", "is_hidden": is_hidden},
    )


def save_list_preference(
    *,
    user,
    kind: str,
    target_list,
    background_color: str = "",
    text_color: str = "",
    is_hidden: bool = False,
) -> tuple[object, bool]:
    """本人用のリスト表示設定を一括保存する（サービス層互換用）。"""
    spec = _validate_target_access(user, kind, target_list)
    bg, fg = _clean_colors(kind, background_color, text_color)
    hidden_flag = bool(is_hidden)

    def _apply_all(pref):
        pref.background_color = bg
        pref.text_color = fg
        pref.is_hidden = hidden_flag
        pref.save(
            update_fields=["background_color", "text_color", "is_hidden", "updated_at"]
        )

    pref = _upsert_preference(
        user=user,
        spec=spec,
        target_list=target_list,
        updater=_apply_all,
        create_defaults={
            "background_color": bg,
            "text_color": fg,
            "is_hidden": hidden_flag,
        },
    )

    should_warn = False
    if hidden_flag:
        editable_active_ids = set(editable_list_ids_for_kind(user, kind))
        if editable_active_ids:
            now_hidden_ids = hidden_list_ids(user, kind)
            if editable_active_ids.issubset(now_hidden_ids):
                should_warn = True

    return pref, should_warn


class ListPrefColorForm(forms.Form):
    """リスト表示色編集フォーム（#RRGGBB 形式のみ許可、非表示フラグは持たない、§4.11.5）。"""

    background_color = forms.CharField(
        label="背景色",
        max_length=7,
        required=False,
    )
    text_color = forms.CharField(
        label="文字色",
        max_length=7,
        required=False,
    )

    def _clean_hex_field(self, field_name: str) -> str:
        raw = (self.cleaned_data.get(field_name) or "").strip()
        if not raw:
            return ""
        try:
            validate_hex_color(raw)
        except ValidationError as exc:
            raise forms.ValidationError(exc.messages) from exc
        return raw.lower()

    def clean_background_color(self) -> str:
        return self._clean_hex_field("background_color")

    def clean_text_color(self) -> str:
        return self._clean_hex_field("text_color")


class ListPrefColorNameForm(ListPrefColorForm):
    """表示名を持つ種類の編集フォーム（色と表示名、旗③）。"""

    display_name = forms.CharField(
        label="表示名（空なら元の名前）",
        max_length=DISPLAY_NAME_MAX_LENGTH,
        required=False,
    )
