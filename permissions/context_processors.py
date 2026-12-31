"""ACL ナビゲーション表示用のコンテキストプロセッサ。"""

from django.utils.functional import SimpleLazyObject

from permissions.list_registry import LIST_SPECS
from permissions.list_services import can_use_list_menu
from permissions.services import AccessListService


def acl_navigation(request):
    """ログインユーザーが ACL / UserGroup / 5リスト管理画面を開ける場合のみメニュー入口を表示するためのフラグを返す。"""
    from permissions.owner_migration_services import can_user_access_owner_migration_menu

    user = getattr(request, "user", None)
    can_acl = AccessListService.can_use_access_list_menu(user)
    can_owner_migration = SimpleLazyObject(
        lambda: can_user_access_owner_migration_menu(user)
    )
    list_nav_items = [
        {
            "key": spec.key,
            "label": spec.kind_label,
            "url_name": spec.list_url_name,
        }
        for spec in LIST_SPECS
        if can_use_list_menu(user, spec)
    ]
    can_data_access = True if (can_acl or list_nav_items) else can_owner_migration
    return {
        "can_access_acl_menu": can_acl,
        "can_access_user_group_menu": AccessListService.can_use_user_group_menu(user),
        "list_nav_items": list_nav_items,
        "can_access_any_list_menu": bool(list_nav_items),
        "can_access_owner_migration_menu": can_owner_migration,
        "can_access_data_access_section": can_data_access,
    }
