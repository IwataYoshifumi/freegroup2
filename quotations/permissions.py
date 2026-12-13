"""見積書DB の権限・閲覧範囲判定関数（仕様書 §13.1 / §14-3〜5）。

Step 1 ではマスタ系（自社設定・品目・カテゴリー）の判定を提供する。
帳票（見積書・請求書）および案件詳細用の判定は Step 2 以降で追加する。
"""

DOCUMENT_ADMIN_GROUP_NAME = "document_admin"


def is_document_admin(user) -> bool:
    """利用者がスーパーユーザーまたは帳票管理者グループ（document_admin）所属か返す。"""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return user.groups.filter(name=DOCUMENT_ADMIN_GROUP_NAME).exists()


def can_manage_company_profile(user) -> bool:
    """自社設定・自社口座・税区分の管理権限判定（§13.1）。"""
    if not user or not user.is_authenticated:
        return False
    return user.has_perm("quotations.manage_company_profile")


def can_manage_item(user) -> bool:
    """品目・カテゴリーの登録・編集権限判定（§13.1 / §13.2）。"""
    if not user or not user.is_authenticated:
        return False
    return user.has_perm("quotations.manage_item")


def can_view_item_list(user) -> bool:
    """品目一覧の閲覧権限判定（見積または請求書の閲覧権限、または品目の管理権限、§13.1）。"""
    if not user or not user.is_authenticated:
        return False
    return (
        user.has_perm("quotations.view_quotation")
        or user.has_perm("quotations.view_invoice")
        or user.has_perm("quotations.manage_item")
    )


def can_view_item_cost(user) -> bool:
    """品目の標準仕入れ単価・社内メモの表示判定（見積の閲覧権限か品目の管理の権限、§5.9 / §13.1）。"""
    if not user or not user.is_authenticated:
        return False
    return (
        user.has_perm("quotations.view_quotation")
        or user.has_perm("quotations.manage_item")
    )
