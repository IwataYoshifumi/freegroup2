"""色の組（背景色と文字色）を選ぶ共通部品のテンプレートタグ。

テンプレート側は {% load color_picker_tags %} で読み込み、

    {% color_palette_picker 背景色の入力欄のid 文字色の入力欄のid %}

と書くと「色を選ぶ」ボタンと24色のモーダルが出る。1ページに複数置ける。
色を押すと2つの入力欄に値が入り、各欄の input イベントが起きるので、
見本の更新は読み込む側の画面が input を受けて行う。
"""

from django.template import Library

from common.list_colors import LIST_COLOR_PALETTE

register = Library()


@register.inclusion_tag("ui_components/color_palette_picker.html")
def color_palette_picker(bg_input_id, fg_input_id, clearable=False):
    """
    「色を選ぶ」ボタンと24色のモーダルを描画する。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] bg_input_id / fg_input_id: 値を入れる入力欄の id、
           clearable: モーダルに「色を空にする」ボタンを出すか
    [出力] dict（テンプレートの context）
    """
    return {
        "modal_id": f"colorPalette-{bg_input_id}",
        "bg_input_id": bg_input_id,
        "fg_input_id": fg_input_id,
        "clearable": clearable,
        "palette": LIST_COLOR_PALETTE,
    }
