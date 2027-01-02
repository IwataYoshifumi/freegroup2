"""8つのアクセス範囲リスト（案件・パーソン・見積・キャンペーン・活動・カレンダー・施設・タスク）の共通定義。"""

from __future__ import annotations

from dataclasses import dataclass
from django.apps import apps


@dataclass(frozen=True)
class AccessScopedListSpec:
    """リストのメタ定義。各アプリのモデルを疎結合（apps.get_model）で扱う。

    4つの旗の既定は、案件などの5リストの動き（旗①だけ「あり」）。共通の部品は旗で分岐する。
    """

    key: str
    app_label: str
    model_name: str
    perm_model_codename: str
    url_prefix: str
    kind_label: str
    related_name: str
    default_name: str
    default_description: str
    default_edit_scope: str = ""
    # 旗①：編集範囲（edit_scope）を持つ
    has_edit_scope: bool = True
    # 旗②：リストの既定の色（default_background_color／default_text_color）を持つ
    has_default_color: bool = False
    # 旗③：利用者ごとの表示名（display_name）を持つ。色は組で保存し、非表示は一覧・検索に効かない
    has_display_name: bool = False
    # 旗④：表示設定に順番（sort_order）を持つ（共通の表示設定画面には欄を出さない）
    has_sort_order: bool = False

    def get_model(self):
        return apps.get_model(self.app_label, self.model_name)

    @property
    def add_perm(self) -> str:
        return f"{self.app_label}.add_{self.perm_model_codename}"

    @property
    def change_perm(self) -> str:
        return f"{self.app_label}.change_{self.perm_model_codename}"

    @property
    def delete_perm(self) -> str:
        return f"{self.app_label}.delete_{self.perm_model_codename}"

    @property
    def view_perm(self) -> str:
        return f"{self.app_label}.view_{self.perm_model_codename}"

    @property
    def list_url_name(self) -> str:
        return f"permissions:{self.key}_list"

    @property
    def create_url_name(self) -> str:
        return f"permissions:{self.key}_create"

    @property
    def update_url_name(self) -> str:
        return f"permissions:{self.key}_update"

    @property
    def delete_url_name(self) -> str:
        return f"permissions:{self.key}_delete"

    @property
    def disable_url_name(self) -> str:
        return f"permissions:{self.key}_disable"

    @property
    def enable_url_name(self) -> str:
        return f"permissions:{self.key}_enable"


LIST_SPECS: tuple[AccessScopedListSpec, ...] = (
    AccessScopedListSpec(
        key="deal_list",
        app_label="deals",
        model_name="DealList",
        perm_model_codename="deallist",
        url_prefix="deal-lists",
        kind_label="案件リスト",
        related_name="deal_lists",
        default_name="デフォルト案件リスト",
        default_description="初期設定で作成されたデフォルトの案件リスト",
        default_edit_scope="creator_and_participants",
    ),
    AccessScopedListSpec(
        key="person_list",
        app_label="persons",
        model_name="PersonList",
        perm_model_codename="personlist",
        url_prefix="person-lists",
        kind_label="パーソンリスト",
        related_name="person_lists",
        default_name="デフォルトパーソンリスト",
        default_description="初期設定で作成されたデフォルトのパーソンリスト",
        default_edit_scope="all_editors",
    ),
    AccessScopedListSpec(
        key="quotation_list",
        app_label="quotations",
        model_name="QuotationList",
        perm_model_codename="quotationlist",
        url_prefix="quotation-lists",
        kind_label="見積リスト",
        related_name="quotation_lists",
        default_name="デフォルト見積リスト",
        default_description="初期設定で作成されたデフォルトの見積リスト",
        default_edit_scope="creator_only",
    ),
    AccessScopedListSpec(
        key="campaign_list",
        app_label="mailings",
        model_name="CampaignList",
        perm_model_codename="campaignlist",
        url_prefix="campaign-lists",
        kind_label="キャンペーンリスト",
        related_name="campaign_lists",
        default_name="デフォルトキャンペーンリスト",
        default_description="初期設定で作成されたデフォルトのキャンペーンリスト",
        default_edit_scope="creator_only",
    ),
    AccessScopedListSpec(
        key="activity_list",
        app_label="activities",
        model_name="ActivityList",
        perm_model_codename="activitylist",
        url_prefix="activity-lists",
        kind_label="活動リスト",
        related_name="activity_lists",
        default_name="デフォルト活動リスト",
        default_description="初期設定で作成されたデフォルトの活動リスト",
        default_edit_scope="creator_and_participants",
    ),
    AccessScopedListSpec(
        key="calendar_list",
        app_label="schedules",
        model_name="Calendar",
        perm_model_codename="calendar",
        url_prefix="calendar-lists",
        kind_label="カレンダー",
        related_name="calendars",
        default_name="デフォルトカレンダー",
        default_description="初期設定で作成されたデフォルトのカレンダー",
        default_edit_scope="all_editors",
        has_default_color=True,
        has_display_name=True,
        has_sort_order=True,
    ),
    AccessScopedListSpec(
        key="facility_list",
        app_label="facilities",
        model_name="FacilityList",
        perm_model_codename="facilitylist",
        url_prefix="facility-lists",
        kind_label="施設リスト",
        related_name="facility_lists",
        default_name="デフォルト施設リスト",
        default_description="初期設定で作成されたデフォルトの施設リスト",
        has_edit_scope=False,
    ),
    AccessScopedListSpec(
        key="task_list",
        app_label="tasks",
        model_name="TaskList",
        perm_model_codename="tasklist",
        url_prefix="task-lists",
        kind_label="タスクリスト",
        related_name="task_lists",
        default_name="デフォルトタスクリスト",
        default_description="初期設定で作成されたデフォルトのタスクリスト",
        default_edit_scope="all_editors",
        has_default_color=True,
        has_display_name=True,
        has_sort_order=True,
    ),
)

LIST_SPEC_BY_KEY: dict[str, AccessScopedListSpec] = {
    spec.key: spec for spec in LIST_SPECS
}


def get_list_spec_for_model(model) -> AccessScopedListSpec | None:
    """
    モデルクラスに対応するリストのメタ定義を返す（対象外のモデルは None）。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] model: モデルクラス
    [出力] AccessScopedListSpec | None
    """
    label = model._meta.label_lower
    for spec in LIST_SPEC_BY_KEY.values():
        if f"{spec.app_label}.{spec.model_name}".lower() == label:
            return spec
    return None
