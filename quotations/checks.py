"""見積書DB アプリの起動時システムチェック（仕様書 §5.5 / §18 Step 1 / 付録A.11）。"""

from django.conf import settings
from django.core.checks import Error, register

from quotations.currencies import CURRENCIES

MIN_DOCUMENT_ITEM_MAX_DEPTH = 1
ABSOLUTE_MAX_DOCUMENT_ITEM_DEPTH = 10


def get_document_item_max_depth() -> int:
    """明細の最大段数を整数で返す（取得不能または範囲外時は ValueError）。"""
    raw = getattr(settings, "DOCUMENT_ITEM_MAX_DEPTH", 5)
    if isinstance(raw, bool):
        raise ValueError(f"DOCUMENT_ITEM_MAX_DEPTH に真偽値は設定できません: {raw!r}")
    if isinstance(raw, int):
        depth = raw
    elif isinstance(raw, str):
        depth = int(raw.strip())
    else:
        raise ValueError(f"DOCUMENT_ITEM_MAX_DEPTH が整数ではありません: {raw!r}")
    if depth < MIN_DOCUMENT_ITEM_MAX_DEPTH or depth > ABSOLUTE_MAX_DOCUMENT_ITEM_DEPTH:
        raise ValueError(
            f"DOCUMENT_ITEM_MAX_DEPTH は {MIN_DOCUMENT_ITEM_MAX_DEPTH} 以上 "
            f"{ABSOLUTE_MAX_DOCUMENT_ITEM_DEPTH} 以下である必要があります（現在値: {depth}）。"
        )
    return depth


@register()
def check_quotation_settings(app_configs, **kwargs):
    """DOCUMENT_ITEM_MAX_DEPTH および ENABLED_CURRENCIES の設定値を起動時に検証する。"""
    errors = []

    raw_depth = getattr(settings, "DOCUMENT_ITEM_MAX_DEPTH", 5)
    try:
        get_document_item_max_depth()
    except (TypeError, ValueError) as exc:
        errors.append(
            Error(
                f"DOCUMENT_ITEM_MAX_DEPTH の設定値が不正です（現在値: {raw_depth!r}）。",
                hint=(
                    f"{MIN_DOCUMENT_ITEM_MAX_DEPTH}〜{ABSOLUTE_MAX_DOCUMENT_ITEM_DEPTH} の整数を"
                    "設定してください（初期値 5）。"
                ),
                id="quotations.E001",
            )
        )

    raw_currencies = getattr(settings, "ENABLED_CURRENCIES", ["JPY"])
    if isinstance(raw_currencies, str):
        codes = [c.strip().upper() for c in raw_currencies.split(",") if c.strip()]
    elif isinstance(raw_currencies, (list, tuple, set)):
        codes = [str(c).strip().upper() for c in raw_currencies if str(c).strip()]
    else:
        codes = []

    if not codes:
        errors.append(
            Error(
                "ENABLED_CURRENCIES に有効な通貨が 1 つも指定されていません。",
                hint="少なくとも 'JPY' などの対応通貨コードを設定してください。",
                id="quotations.E002",
            )
        )
    else:
        unknown = [c for c in codes if c not in CURRENCIES]
        if unknown:
            errors.append(
                Error(
                    f"ENABLED_CURRENCIES に未対応の通貨コードが含まれています: {', '.join(unknown)}",
                    hint=f"対応通貨: {', '.join(CURRENCIES.keys())}",
                    id="quotations.E003",
                )
            )

    return errors
