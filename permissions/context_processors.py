"""ACL ナビゲーション表示用のコンテキストプロセッサ。"""

from permissions.services import AccessListService


def acl_navigation(request):
    """ログインユーザーが ACL / UserGroup 管理画面を開ける場合のみメニュー入口を表示するためのフラグを返す。"""
    user = getattr(request, "user", None)
    return {
        "can_access_acl_menu": AccessListService.can_use_access_list_menu(user),
        "can_access_user_group_menu": AccessListService.can_use_user_group_menu(user),
    }
