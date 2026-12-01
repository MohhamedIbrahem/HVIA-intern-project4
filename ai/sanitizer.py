# ai/sanitizer.py
"""
P3-T02: PII Sanitizer & Leakage Guard for Local AI Prompts.

Scrubs customer names, phone numbers (Latin and Arabic-Indic digits), email
addresses, and physical addresses before any text is sent to `OllamaClient`.
Runs a post-sanitization assertion (`assert_no_pii`) that raises
`PIILeakageError` if any phone or email pattern remains.
"""

from __future__ import annotations

import re
from collections.abc import Sequence


class PIILeakageError(ValueError):
    """Raised when unredacted PII (phone, email) is detected post-sanitization."""


# Email pattern
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Arabic-Indic / Extended Arabic-Indic digit translation for phone detection
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Egyptian mobile & general phone patterns (supports +, spaces, hyphens, slashes, X masks)
_PHONE_RE = re.compile(
    r"(?<!\d)"
    r"(?:\+?20[\s\-/]?)?0?1[0125][\dXx\s\-/]{7,12}"
    r"|"
    r"(?:\+?\d{1,3}[\s\-/])?(?:\(?\d{2,4}\)?[\s\-/]?){2,4}\d{3,4}"
    r"(?!\d)"
)

# Standalone long digit runs (9-15 digits) that look like phone numbers
_LONG_DIGIT_RUN_RE = re.compile(r"(?<!\d)\d{9,15}(?!\d)")


def _contains_phone_pattern(text: str) -> bool:
    normalized = text.translate(_ARABIC_DIGITS)
    if _PHONE_RE.search(normalized):
        for m in _PHONE_RE.finditer(normalized):
            digits_or_x = sum(1 for ch in m.group(0) if ch.isdigit() or ch in "Xx")
            if digits_or_x >= 8:
                return True
    return bool(_LONG_DIGIT_RUN_RE.search(normalized))


def _replace_phones(text: str) -> str:
    """Replace Latin and Arabic-Indic phone patterns with `PHONE_***`."""
    # Translate digits only to locate match spans, then slice original text
    normalized = text.translate(_ARABIC_DIGITS)
    spans: list[tuple[int, int]] = []
    for m in _PHONE_RE.finditer(normalized):
        digits_or_x = sum(1 for ch in m.group(0) if ch.isdigit() or ch in "Xx")
        if digits_or_x >= 8:
            spans.append(m.span())
    for m in _LONG_DIGIT_RUN_RE.finditer(normalized):
        spans.append(m.span())

    if not spans:
        return text

    # Merge overlapping spans and replace right-to-left
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    out = text
    for start, end in reversed(merged):
        out = out[:start] + "PHONE_***" + out[end:]
    return out


def assert_no_pii(text: str) -> None:
    """Raise `PIILeakageError` if any email or phone pattern remains in `text`."""
    if _EMAIL_RE.search(text):
        raise PIILeakageError("SECURITY VIOLATION: Unredacted email address detected post-sanitization.")
    if _contains_phone_pattern(text):
        raise PIILeakageError("SECURITY VIOLATION: Unredacted phone number detected post-sanitization.")


def sanitize_text(
    text: str,
    *,
    customer_names: Sequence[str] = (),
    addresses: Sequence[str] = (),
) -> str:
    """
    Scrub emails, phone numbers, and any supplied customer names/addresses from `text`.
    Runs `assert_no_pii` before returning.
    """
    cleaned = text
    # 1. Explicit customer names (longest first to avoid partial prefix matches)
    for idx, name in enumerate(sorted({n.strip() for n in customer_names if n and n.strip()}, key=len, reverse=True), start=1):
        pattern = re.compile(re.escape(name), re.IGNORECASE)
        cleaned = pattern.sub(f"CUSTOMER_{idx:03d}", cleaned)

    # 2. Explicit addresses
    for addr in sorted({a.strip() for a in addresses if a and a.strip()}, key=len, reverse=True):
        pattern = re.compile(re.escape(addr), re.IGNORECASE)
        cleaned = pattern.sub("ADDRESS_***", cleaned)

    # 3. Emails and phones
    cleaned = _EMAIL_RE.sub("EMAIL_***", cleaned)
    cleaned = _replace_phones(cleaned)

    assert_no_pii(cleaned)
    return cleaned


def sanitize_prompt_inputs(
    items: Sequence[str],
    *,
    customer_names: Sequence[str] = (),
    addresses: Sequence[str] = (),
) -> list[str]:
    """Sanitize a sequence of input strings and assert zero PII leakage."""
    return [sanitize_text(item, customer_names=customer_names, addresses=addresses) for item in items]
