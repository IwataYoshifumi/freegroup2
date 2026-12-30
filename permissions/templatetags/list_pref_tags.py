"""ユーザー別リスト表示設定（色付きリスト名札）のテンプレートタグ（§4.11.5）。"""

from django.template import Library
from django.utils.html import format_html

from permissions.list_pref_services import sanitize_hex_color

register = Library()


@register.simple_tag
def list_badge(list_obj, pref_map=None):
    """リスト名を表示色付き札として描画する。色は #RRGGBB のみを反映し、名前は省略せず文字で出す。"""
    if list_obj is None:
        return ""
    name = getattr(list_obj, "name", "") or str(list_obj)
    pref = {}
    if isinstance(pref_map, dict):
        pref = pref_map.get(getattr(list_obj, "pk", None), {}) or {}
    bg = sanitize_hex_color(pref.get("background_color"))
    fg = sanitize_hex_color(pref.get("text_color"))

    style_parts = []
    if bg:
        style_parts.append(f"background-color: {bg}")
        style_parts.append("border-color: rgba(15, 23, 42, 0.22)")
    if fg:
        style_parts.append(f"color: {fg}")

    if style_parts:
        return format_html(
            '<span class="app-list-badge" data-list-badge="{}" style="{}">{}</span>',
            getattr(list_obj, "pk", ""),
            "; ".join(style_parts) + ";",
            name,
        )
    return format_html(
        '<span class="app-list-badge" data-list-badge="{}">{}</span>',
        getattr(list_obj, "pk", ""),
        name,
    )
