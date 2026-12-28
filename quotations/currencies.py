"""通貨一覧と小数桁定義（仕様書 §5.7 / 付録A.11）。"""

from dataclasses import dataclass
from decimal import Decimal
from django.conf import settings


@dataclass(frozen=True)
class CurrencySpec:
    """ISO 4217 通貨仕様。"""

    code: str
    name: str
    symbol: str
    decimal_places: int

    @property
    def quantum(self) -> Decimal:
        """Decimal.quantize() 用の最小単位（0桁なら '1'、2桁なら '0.01'）。"""
        if self.decimal_places <= 0:
            return Decimal("1")
        return Decimal("1").scaleb(-self.decimal_places)


CURRENCIES: dict[str, CurrencySpec] = {
    "JPY": CurrencySpec(code="JPY", name="日本円 (JPY)", symbol="¥", decimal_places=0),
    "USD": CurrencySpec(code="USD", name="米ドル (USD)", symbol="$", decimal_places=2),
    "EUR": CurrencySpec(code="EUR", name="ユーロ (EUR)", symbol="€", decimal_places=2),
    "GBP": CurrencySpec(code="GBP", name="英ポンド (GBP)", symbol="£", decimal_places=2),
}


def get_currency_spec(code: str) -> CurrencySpec:
    """通貨コードに対応する CurrencySpec を返す。未定義時は ValueError。"""
    normalized = (code or "").strip().upper()
    if normalized not in CURRENCIES:
        raise ValueError(f"未対応の通貨コードです: {code!r}")
    return CURRENCIES[normalized]


def get_currency_decimal_places(code: str) -> int:
    """通貨の小数桁数を返す（JPY -> 0、USD -> 2 等）。"""
    return get_currency_spec(code).decimal_places


def get_enabled_currency_codes() -> list[str]:
    """settings.ENABLED_CURRENCIES で有効化された通貨コード一覧を返す（既定 ['JPY']）。"""
    raw = getattr(settings, "ENABLED_CURRENCIES", ["JPY"])
    if isinstance(raw, str):
        codes = [c.strip().upper() for c in raw.split(",") if c.strip()]
    else:
        codes = [str(c).strip().upper() for c in raw if str(c).strip()]
    return codes or ["JPY"]


def get_enabled_currency_choices() -> list[tuple[str, str]]:
    """有効通貨の選択肢タプル一覧を返す。"""
    result = []
    for code in get_enabled_currency_codes():
        if code in CURRENCIES:
            spec = CURRENCIES[code]
            result.append((spec.code, spec.name))
    return result


def validate_decimal_precision_for_currency(value: Decimal | None, currency_code: str) -> bool:
    """値が通貨の小数桁以内に収まっているか検証する（§5.5 / §5.9 / §14-25）。"""
    if value is None:
        return True
    spec = get_currency_spec(currency_code)
    quantized = value.quantize(spec.quantum)
    return value == quantized


def format_currency_amount(amount: Decimal | None, currency_code: str) -> str:
    """金額を通貨記号・桁区切り・小数桁付きで整形して返す（None は '—'、負数は '-¥1,000' 形式）。"""
    if amount is None:
        return "—"
    spec = CURRENCIES.get((currency_code or "").strip().upper())
    if spec is None:
        return f"{amount:,}"
    quantized = Decimal(amount).quantize(spec.quantum)
    sign = "-" if quantized < Decimal("0") else ""
    abs_val = abs(quantized)
    if spec.decimal_places <= 0:
        return f"{sign}{spec.symbol}{abs_val:,.0f}"
    return f"{sign}{spec.symbol}{abs_val:,.{spec.decimal_places}f}"
