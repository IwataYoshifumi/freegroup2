"""戻るの履歴を落とさないためのリンクの組み立て。BackNavigator の仕組みは変えずに使う。"""

from urllib.parse import parse_qs, urlencode, urlparse

from back_navigator.back_navigator import BackNavigator


def is_wizard_entry(entry) -> bool:
    """履歴の 1 件が、登録手順（?wizard=1）の画面かどうか。"""
    if not isinstance(entry, dict):
        return False
    return "wizard" in parse_qs(urlparse(entry.get("url", "")).query)


def is_return_visit(back: BackNavigator) -> bool:
    """
    今の画面に「戻る」で戻ってきたかどうか。

    直前の画面（Referer）の戻るの履歴にこの画面があるか、直前の画面がこの画面自身
    （送信のあとの読み直しなど）なら真。一覧などから開き直したときは偽。

    [性質] 純関数
    """
    request = back.request
    referer = urlparse(request.META.get("HTTP_REFERER", ""))
    if referer.netloc != request.get_host():
        return False
    if referer.path == request.path:
        return True
    raw = parse_qs(referer.query).get(BackNavigator.PARAM_NAME, [""])[0]
    return any(urlparse(entry["url"]).path == request.path for entry in back._decode_stack(raw))


def get_url_before_wizard(back: BackNavigator, url: str) -> str:
    """
    登録手順の前の段へ戻るリンク。手順の画面を除いた履歴を付ける。

    今の画面を履歴に付けて前の段へ戻ると、前の段の「戻る」が今の画面を指し、
    2 つの画面を行き来して抜けられなくなる。

    [性質] 純関数
    """
    stack = [entry for entry in back.back_stack if not is_wizard_entry(entry)]
    if not stack:
        return url
    separator = "&" if "?" in url else "?"
    encoded = back._calc_encode_stack(stack)
    return f"{url}{separator}{BackNavigator.PARAM_NAME}={encoded}"


def get_manage_links(back: BackNavigator, path: str, *, wizard: bool, q: str) -> dict:
    """
    管理画面の中で自分を開き直すリンク（一括編集・キャンセル・クリア）。履歴を引き継ぐ。

    [性質] 純関数
    """

    def link(**params):
        query = urlencode({key: value for key, value in params.items() if value})
        return back.append_url(f"{path}?{query}" if query else path)

    wizard_value = "1" if wizard else ""
    return {
        "edit_url": link(wizard=wizard_value, q=q, edit="1"),
        "cancel_url": link(wizard=wizard_value, q=q),
        "clear_url": link(wizard=wizard_value),
    }
