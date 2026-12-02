"""Versioned currency metadata and strict monetary helpers for domain rules."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re


CURRENCY_METADATA_VERSION = "p0-iso-4217-snapshot-v1"
"""The explicit P0 ISO-4217 supported-currency snapshot revision."""


@dataclass(frozen=True)
class CurrencyMetadata:
    code: str
    minor_units: int

    @property
    def quantum(self) -> Decimal:
        return Decimal(1).scaleb(-self.minor_units)


# This is an explicit P0 ISO-4217 supported-currency snapshot, not a claim of
# complete ISO coverage. Adding currencies is a metadata change rather than an
# implicit acceptance of arbitrary strings.
_CURRENCIES = {
    "AED": 2,
    "AUD": 2,
    "BRL": 2,
    "CAD": 2,
    "CHF": 2,
    "CNY": 2,
    "DKK": 2,
    "EUR": 2,
    "GBP": 2,
    "HKD": 2,
    "INR": 2,
    "JPY": 0,
    "KRW": 0,
    "KWD": 3,
    "MXN": 2,
    "NOK": 2,
    "NZD": 2,
    "PLN": 2,
    "SEK": 2,
    "SGD": 2,
    "THB": 2,
    "TRY": 2,
    "USD": 2,
    "ZAR": 2,
}


class CurrencyValueError(ValueError):
    """Raised when a currency code or decimal is not valid for the domain."""


_DECIMAL_PATTERN = re.compile(r"^-?(0|[1-9][0-9]*)(?:\.[0-9]+)?$")


def currency_metadata(value: str) -> CurrencyMetadata:
    """Return metadata for an accepted ISO-4217 code, or raise a stable error."""
    if not isinstance(value, str):
        raise CurrencyValueError("currency must be a string")
    if value != value.upper():
        raise CurrencyValueError("currency must be an uppercase ISO-4217 code")
    minor_units = _CURRENCIES.get(value)
    if minor_units is None:
        raise CurrencyValueError("currency is not in the configured metadata")
    return CurrencyMetadata(code=value, minor_units=minor_units)


def parse_decimal(value: Decimal | str | int) -> Decimal:
    """Parse only the frozen dot-decimal representation used by the contract."""
    if isinstance(value, bool):
        raise CurrencyValueError("boolean is not a decimal amount")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str) and _DECIMAL_PATTERN.fullmatch(value):
        result = Decimal(value)
    else:
        raise CurrencyValueError("amount must be a normal dot decimal")
    if not result.is_finite():
        raise CurrencyValueError("amount must be finite")
    return result


def is_valid_scale(amount: Decimal, metadata: CurrencyMetadata) -> bool:
    """Return whether the amount has no precision beyond the currency scale."""
    return amount.as_tuple().exponent >= -metadata.minor_units


def require_currency_amount(value: Decimal | str | int, currency: str) -> Decimal:
    """Parse an amount and require the exact scale permitted by its currency."""
    amount = parse_decimal(value)
    metadata = currency_metadata(currency)
    if not is_valid_scale(amount, metadata):
        raise CurrencyValueError("amount exceeds the currency minor-unit scale")
    return amount


def reconcile_amounts(subtotal: Decimal, tax: Decimal, total: Decimal, currency: str) -> bool:
    """Check subtotal plus tax against total at the frozen currency precision."""
    metadata = currency_metadata(currency)
    if not all(is_valid_scale(value, metadata) for value in (subtotal, tax, total)):
        return False
    try:
        expected = (subtotal + tax).quantize(metadata.quantum)
    except InvalidOperation:
        return False
    return expected == total
