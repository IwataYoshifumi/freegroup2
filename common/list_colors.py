"""リストの色の組み合わせ（背景色と文字色の組）と、色を決める共通の計算。

schedules と tasks が共通に使うため common に置く
（スケジュール・タスク仕様書 §4.1.1）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import NamedTuple


class ListColor(NamedTuple):
    name: str
    background_color: str
    text_color: str


# 上から順に自動で割り当てる（1〜12番は薄い背景に濃い文字、13〜24番は濃い背景に白い文字）
LIST_COLOR_PALETTE: tuple[ListColor, ...] = (
    ListColor("青", "#bfdbfe", "#0f172a"),
    ListColor("緑", "#bbf7d0", "#052e16"),
    ListColor("黄", "#fde68a", "#1c1917"),
    ListColor("赤", "#fecaca", "#450a0a"),
    ListColor("紫", "#e9d5ff", "#2e1065"),
    ListColor("桃", "#fbcfe8", "#500724"),
    ListColor("水", "#a5f3fc", "#083344"),
    ListColor("橙", "#fed7aa", "#431407"),
    ListColor("黄緑", "#d9f99d", "#1a2e05"),
    ListColor("藍", "#c7d2fe", "#1e1b4b"),
    ListColor("茶", "#e7d3b9", "#292524"),
    ListColor("灰", "#d1d5db", "#111827"),
    ListColor("青（濃）", "#1d4ed8", "#ffffff"),
    ListColor("緑（濃）", "#15803d", "#ffffff"),
    ListColor("赤（濃）", "#b91c1c", "#ffffff"),
    ListColor("橙（濃）", "#c2410c", "#ffffff"),
    ListColor("紫（濃）", "#7e22ce", "#ffffff"),
    ListColor("桃（濃）", "#be185d", "#ffffff"),
    ListColor("青緑", "#0e7490", "#ffffff"),
    ListColor("黄土", "#854d0e", "#ffffff"),
    ListColor("黄緑（濃）", "#4d7c0f", "#ffffff"),
    ListColor("紺", "#1e3a8a", "#ffffff"),
    ListColor("茶", "#5c2e0e", "#ffffff"),
    ListColor("黒", "#1f2937", "#ffffff"),
)

# 利用者の色もリストの既定の色もないときの色
FALLBACK_BACKGROUND_COLOR = "#e5e7eb"
FALLBACK_TEXT_COLOR = "#111827"


def calc_next_list_color(used_pairs: Iterable[tuple[str, str]]) -> tuple[str, str]:
    """
    使われている数がいちばん少ない色の組を返す（同数なら表の上のほう）。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] used_pairs: 既存のリスト（無効を含む）の (背景色, 文字色)
    [出力] (背景色, 文字色)
    """
    counts = Counter(
        ((bg or "").lower(), (fg or "").lower()) for bg, fg in used_pairs
    )
    color = min(
        LIST_COLOR_PALETTE,
        key=lambda c: counts[(c.background_color, c.text_color)],
    )
    return color.background_color, color.text_color


def calc_effective_list_colors(
    background_color: str,
    text_color: str,
    default_background_color: str = "",
    default_text_color: str = "",
) -> tuple[str, str]:
    """
    実際に使う色の組を返す（利用者の色 → リストの既定の色 → 灰色。色は組で決める）。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] 利用者の背景色・文字色、リストの既定の背景色・文字色（空可）
    [出力] (背景色, 文字色)
    """
    if background_color and text_color:
        return background_color, text_color
    if default_background_color and default_text_color:
        return default_background_color, default_text_color
    return FALLBACK_BACKGROUND_COLOR, FALLBACK_TEXT_COLOR
