# dashboard/components/arabic.py
"""
P5-T01: Arabic display normalization, EGP currency formatting, and delta helpers.

Distinguishes browser/HTML/Plotly rendering (logical Unicode NFC with bidi-auto direction,
since Chromium/Plotly natively shape and reorder Arabic glyphs) from optional offline
static raster plots (`reshape_arabic_for_plot` using `arabic_reshaper` + `python-bidi`).
"""

from __future__ import annotations

import html
import math
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import pandas as pd

ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
BIDI_CONTROL_RE = re.compile(r"[\u200B-\u200F\u202A-\u202E\u2066-\u2069\uFEFF]")
_WHITESPACE_RE = re.compile(r"\s+")

_MISSING_PLACEHOLDER = "—"


def _to_finite_decimal(value: Any) -> Decimal | None:
    """Safely convert numeric inputs to finite `Decimal`, returning `None` on missing/NaN/inf."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    text = str(value).strip().replace(",", "")
    if not text or text.lower() in {"nan", "inf", "-inf", "none", "null", "na"}:
        return None
    try:
        dec = Decimal(text)
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _normalize_zero(dec: Decimal, quant: Decimal) -> Decimal:
    q = dec.quantize(quant, rounding=ROUND_HALF_UP)
    return Decimal(0).quantize(quant) if q == 0 else q


def format_egp(
    value: Any,
    *,
    compact: bool = False,
    include_currency: bool = True,
    arabic_currency: bool = False,
    decimals: int = 2,
) -> str:
    """
    Format an Egyptian Pound (EGP) figure consistently for BI cards, tables, and tooltips.

    Examples:
        `format_egp(52340750)` -> `"52,340,750.00 EGP"`
        `format_egp(52340750, compact=True)` -> `"52.34M EGP"`
        `format_egp(1250, arabic_currency=True)` -> `"1,250.00 ج.م."`
    """
    dec = _to_finite_decimal(value)
    if dec is None:
        return _MISSING_PLACEHOLDER

    if decimals < 0 or decimals > 6:
        raise ValueError(f"decimals must be in 0..6, got {decimals!r}")

    suffix = ""
    if include_currency:
        suffix = " ج.م." if arabic_currency else " EGP"

    if compact:
        abs_val = abs(dec)
        sign = "-" if dec < 0 else ""
        for threshold, unit in (
            (Decimal(1000000000), "B"),
            (Decimal(1000000), "M"),
            (Decimal(1000), "K"),
        ):
            if abs_val >= threshold:
                scaled = _normalize_zero(abs_val / threshold, Decimal("0.01"))
                num_str = f"{sign}{scaled:,.2f}"
                if num_str == "-0.00":
                    num_str = "0.00"
                return f"{num_str}{unit}{suffix}"

    quant = Decimal(1) if decimals == 0 else Decimal(f"1e-{decimals}")
    rounded = _normalize_zero(dec, quant)
    return f"{rounded:,.{decimals}f}{suffix}"


def format_pct(
    value: Any,
    *,
    signed: bool = False,
    decimals: int = 1,
) -> str:
    """Format a percentage point value (e.g. `12.5` -> `'12.5%'`, `'+12.5%'`)."""
    dec = _to_finite_decimal(value)
    if dec is None:
        return _MISSING_PLACEHOLDER
    if decimals < 0 or decimals > 4:
        raise ValueError(f"decimals must be in 0..4, got {decimals!r}")
    quant = Decimal(1) if decimals == 0 else Decimal(f"1e-{decimals}")
    rounded = _normalize_zero(dec, quant)
    prefix = "+" if signed and rounded > 0 else ""
    return f"{prefix}{rounded:,.{decimals}f}%"


def format_count(value: Any) -> str:
    """Format an integer counter with thousand separators (`409` or `12,340`)."""
    dec = _to_finite_decimal(value)
    if dec is None:
        return _MISSING_PLACEHOLDER
    rounded = _normalize_zero(dec, Decimal(1))
    return f"{int(rounded):,}"


def format_delta(
    current: Any,
    previous: Any,
    *,
    as_percent: bool = True,
    currency: bool = False,
    delta_description: str | None = None,
) -> tuple[str | int | None, str | None]:
    """
    Compute a clean Streamlit `st.metric` `(delta, delta_description)` pair.

    Returns numeric `0` when current equals previous so Streamlit renders a neutral
    gray flat delta with no misleading green up-arrow.
    """
    cur = _to_finite_decimal(current)
    prev = _to_finite_decimal(previous)
    if cur is None or prev is None:
        return None, None

    diff = cur - prev
    if diff == 0:
        return 0, delta_description

    if as_percent:
        if prev <= 0:
            return None, None
        pct_change = (diff / prev) * Decimal(100)
        rounded_pct = _normalize_zero(pct_change, Decimal("0.1"))
        if rounded_pct == 0:
            return 0, delta_description
        sign = "+" if rounded_pct > 0 else ""
        return f"{sign}{rounded_pct:.1f}%", delta_description

    if currency:
        rounded_diff = _normalize_zero(diff, Decimal("0.01"))
        if rounded_diff == 0:
            return 0, delta_description
        sign = "+" if rounded_diff > 0 else ""
        return f"{sign}{rounded_diff:,.2f} EGP", delta_description

    rounded_num = _normalize_zero(diff, Decimal("0.01"))
    if rounded_num == 0:
        return 0, delta_description
    sign = "+" if rounded_num > 0 else ""
    return f"{sign}{rounded_num:,.2f}", delta_description


def contains_arabic(text: str | None) -> bool:
    """Return True if `text` contains at least one Arabic script character."""
    if not text:
        return False
    return bool(ARABIC_CHAR_RE.search(text))


def normalize_arabic_display(
    text: str | None,
    *,
    strip_bidi_controls: bool = True,
) -> str:
    """Normalize Arabic/mixed labels cleanly to Unicode NFC for browser & Plotly display."""
    if text is None:
        return ""
    cleaned = unicodedata.normalize("NFC", str(text))
    if strip_bidi_controls:
        cleaned = BIDI_CONTROL_RE.sub("", cleaned)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def reshape_arabic_for_plot(text: str | None) -> str:
    """
    Reshape and reorder Arabic glyphs strictly for static raster renderers (Matplotlib).

    Do NOT apply to browser HTML or Plotly labels—web engines natively shape logical NFC text.
    """
    normalized = normalize_arabic_display(text)
    if not normalized or not contains_arabic(normalized):
        return normalized
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
    except ImportError:
        return normalized
    reshaped = arabic_reshaper.reshape(normalized)
    return str(get_display(reshaped))


def bilingual_label(en: str, ar: str | None = None, *, sep: str = " · ") -> str:
    """Combine English and optional Arabic labels cleanly without duplicate whitespace."""
    en_clean = normalize_arabic_display(en)
    ar_clean = normalize_arabic_display(ar)
    if ar_clean:
        return f"{en_clean}{sep}{ar_clean}" if en_clean else ar_clean
    return en_clean


def html_rtl_span(text: str | None) -> str:
    """Escape text for HTML and wrap with `dir='auto'` so mixed Arabic/English flows cleanly."""
    clean = normalize_arabic_display(text)
    escaped = html.escape(clean, quote=True)
    cls = "hvia-rtl" if contains_arabic(clean) else "hvia-bilingual"
    return f'<span dir="auto" class="{cls}">{escaped}</span>'
