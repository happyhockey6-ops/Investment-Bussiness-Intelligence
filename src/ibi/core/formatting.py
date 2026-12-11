"""Pure HTML display formatting shared by the research and updates pages."""

from __future__ import annotations

from datetime import UTC
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ibi.research.fundamentals import FiscalYear


def _exact_value(value: Decimal) -> str:
    if value.is_zero():
        return "0"
    whole, _, fraction = format(value, ",f").partition(".")
    fraction = fraction.rstrip("0")
    return f"{whole}.{fraction}" if fraction else whole


def _utc(value):
    utc = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    return utc.isoformat(sep=" ").replace("+00:00", " UTC")


def _period(year: FiscalYear | None, instant: bool = False) -> str:
    if year is None:
        return ""
    text = f"As of {year.end}" if instant else f"Fiscal year {year.start} to {year.end}"
    return f"<p class=period>{text}</p>"
