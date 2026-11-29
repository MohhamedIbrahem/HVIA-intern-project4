# data_quality/rules/arabic_text.py
"""
P2-T03: Arabic Text, Unicode Encoding & Numeral Diagnostics.

Non-mutating read-only diagnostic rule engine scanning PostgreSQL VARCHAR/TEXT
columns (and standalone Python strings) for:
- Non-NFC Unicode normalization forms
- Zero-width and bidirectional directional control characters (`U+200B`..`U+200F`, `U+202A`..`U+202E`, `U+2066`..`U+2069`, `U+FEFF`)
- Arabic presentation forms (`U+FB50`..`U+FDFF`, `U+FE70`..`U+FEFC`)
- Mojibake, replacement characters (`U+FFFD`), and stray control characters
- Alef variants (`أ`, `إ`, `آ`, `ٱ`), Ya/Alef-Maksura & Persian variants (`ى`, `ی`, `ک`),
  and word-final Ta-Marbuta/Ha confusion (`ة` vs non-stopword final `ه`)
- Tatweel (`U+0640`) and Arabic diacritics/harakat
- Redundant or mixed whitespace (leading/trailing, repeated spaces, NBSP, tabs/control newlines)
- Arabic numeral script & lexical variants (`٦` vs `6` vs `ست`)

Strictly emits record IDs, table/column names, issue codes, Unicode codepoint metadata,
and non-PII diagnostic summaries — never leaks raw PII values into outputs or logs.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from config.logging_config import (
    get_logger,
    log_execution,
    setup_logging,
)
from config.settings import PROJECT_ROOT
from db.connection import get_app_session
from db.inspector import SchemaMetadata, atomic_write_text, inspect_schema
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

DEFAULT_ARABIC_JSON_PATH = PROJECT_ROOT / "reports" / "dq_arabic_text.json"
DEFAULT_ARABIC_MD_PATH = PROJECT_ROOT / "reports" / "dq_arabic_text.md"

ArabicIssueCode = Literal[
    "NON_NFC",
    "ZERO_WIDTH_OR_BIDI",
    "ARABIC_PRESENTATION_FORM",
    "MOJIBAKE_OR_REPLACEMENT",
    "ALEF_VARIANT",
    "YA_VARIANT",
    "TA_MARBUTA_HA_CONFUSION",
    "TATWEEL",
    "INCONSISTENT_DIACRITICS",
    "REDUNDANT_WHITESPACE",
    "EASTERN_ARABIC_NUMERAL",
    "MIXED_NUMERAL_SCRIPTS",
    "ARABIC_SPELLED_NUMERAL",
    "NUMERAL_INCONSISTENCY",
]

SeverityLevel = Literal["HIGH", "MEDIUM", "LOW", "INFO"]
RepairTier = Literal["Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"]

# Technical hashes, URLs, paths, MIME types, and contact phone/email fields excluded by default
_DEFAULT_EXCLUDED_COLUMNS = frozenset(
    {
        "password_hash",
        "phone",
        "mobile",
        "email",
        "gmail",
        "shipping_receiver_phone",
        "image_url",
        "avatar_url",
        "file_url",
        "path",
        "mime",
        "destination",
    }
)

# Text columns where single interior LF newlines are intentional prose formatting
_MULTILINE_OK_COLUMNS = frozenset(
    {"content", "message", "notes", "note", "running_summary", "description", "address"}
)

# Genuine Arabic words/pronouns legitimately ending in Ha (not Ta-Marbuta confusion)
_GENUINE_FINAL_HA_WORDS = frozenset(
    {
        "الله",
        "لله",
        "بالله",
        "هذه",
        "عليه",
        "اليه",
        "إليه",
        "لديه",
        "معه",
        "منه",
        "عنه",
        "فيه",
        "له",
        "به",
        "وجه",
        "اتجاه",
        "شبه",
        "جنيه",
        "مياه",
        "فواكه",
        "انتباه",
        "مكروه",
        "رفاه",
    }
)

# Eastern & Extended Arabic-Indic digit translation -> Western ASCII
_NUMERAL_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# Canonical word-to-digit mapping for common Arabic spelled-out numbers
_ARABIC_NUMBER_WORDS: dict[str, str] = {
    "واحد": "1",
    "واحدة": "1",
    "واحده": "1",
    "اثنين": "2",
    "اتنين": "2",
    "اثنان": "2",
    "ثلاث": "3",
    "ثلاثة": "3",
    "ثلاثه": "3",
    "تلات": "3",
    "تلاتة": "3",
    "تلاته": "3",
    "اربع": "4",
    "أربع": "4",
    "اربعة": "4",
    "أربعة": "4",
    "اربعه": "4",
    "خمس": "5",
    "خمسة": "5",
    "خمسه": "5",
    "ست": "6",
    "ستة": "6",
    "سته": "6",
    "سبع": "7",
    "سبعة": "7",
    "سبعه": "7",
    "ثمان": "8",
    "تمان": "8",
    "ثمانية": "8",
    "ثمانيه": "8",
    "تمانية": "8",
    "تمانيه": "8",
    "تسع": "9",
    "تسعة": "9",
    "تسعه": "9",
    "عشر": "10",
    "عشرة": "10",
    "عشره": "10",
}

_NUMBER_WORD_ALT = "|".join(sorted(_ARABIC_NUMBER_WORDS, key=len, reverse=True))

_RE_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06ff\u0750-\u077f\u08a0-\u08ff]")
_RE_ZERO_WIDTH_BIDI = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_RE_PRESENTATION_FORM = re.compile(r"[\ufb50-\ufdff\ufe70-\ufefc]")
_RE_MOJIBAKE = re.compile(
    r"[\ufffd\x00-\x08\x0b\x0c\x0e-\x1f\x7f]|[\u00c2\u00c3\u00d8\u00d9][\u0080-\u00bf]"
)
_RE_ALEF_VARIANT = re.compile(r"[أإآٱ]")
_RE_YA_VARIANT = re.compile(r"[ىی\u06d2ک]")
_RE_ARABIC_WORD_TOKEN = re.compile(r"[\u0621-\u064a]+")
_RE_TATWEEL = re.compile(r"\u0640")
_RE_HARAKAT = re.compile(r"[\u064b-\u0652\u0670]")
_RE_EASTERN_DIGITS = re.compile(r"[\u0660-\u0669\u06f0-\u06f9]")
_RE_WESTERN_DIGITS = re.compile(r"[0-9]")
_RE_SPELLED_NUMERAL = re.compile(
    rf"(?:(?<=^)|(?<=[\s/(\-]))({_NUMBER_WORD_ALT})(?=$|[\s/)\-،.!])"
)
_RE_EXOTIC_SPACE_OR_RUN = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000\t\r]| {2,}")
_RE_CONTROL_NEWLINE = re.compile(r"[\n\v\f]")

# Canonical matching normalizer patterns (used by cross-row diagnostics and downstream tasks)
_RE_NORM_ALEF = re.compile(r"[أإآٱ]")
_RE_NORM_YA = re.compile(r"[ىی\u06d2]")
_RE_NORM_REMOVE = re.compile(r"[\u0640\u064b-\u065f\u0670\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_RE_MULTI_SPACE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Typed Output Models (Strictly Metadata / Record IDs — Zero Raw PII)
# ---------------------------------------------------------------------------
class ArabicTextIssue(BaseModel):
    """Single non-PII Arabic text or encoding diagnostic finding."""

    table_name: str | None = None
    column_name: str | None = None
    record_id: int | str | None = None
    issue_code: ArabicIssueCode
    severity: SeverityLevel
    repair_tier: RepairTier
    codepoints: list[str] = Field(default_factory=list)
    diagnostic_summary: str


class NumeralInconsistencyGroup(BaseModel):
    """Cross-row group where records share a canonical phrase with differing numeral forms."""

    table_name: str | None = None
    column_name: str | None = None
    canonical_key_hash: str
    numeral_styles: list[str]
    record_ids: list[int | str]
    diagnostic_summary: str


class ColumnArabicScanResult(BaseModel):
    """Summary and findings for one scanned schema column."""

    table_name: str
    column_name: str
    rows_scanned: int = 0
    affected_rows: int = 0
    issue_counts: dict[str, int] = Field(default_factory=dict)
    issues: list[ArabicTextIssue] = Field(default_factory=list)
    numeral_inconsistencies: list[NumeralInconsistencyGroup] = Field(default_factory=list)


class ArabicScanReport(BaseModel):
    """Complete non-PII Arabic text diagnostic report for a PostgreSQL schema."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    tables_scanned: int = 0
    columns_scanned: int = 0
    total_rows_scanned: int = 0
    total_issues: int = 0
    issue_counts_by_code: dict[str, int] = Field(default_factory=dict)
    issue_counts_by_table: dict[str, int] = Field(default_factory=dict)
    numeral_inconsistency_count: int = 0
    columns: list[ColumnArabicScanResult] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------
def _quote_ident(ident: str) -> str:
    """Escape and double-quote a validated PostgreSQL identifier."""
    if not ident or "\x00" in ident:
        raise ValueError(f"Invalid PostgreSQL identifier: {ident!r}")
    return '"' + ident.replace('"', '""') + '"'


def _hex_codepoints(chars: Sequence[str]) -> list[str]:
    """Return sorted unique `U+XXXX` hex codepoints for matched characters."""
    return sorted({f"U+{ord(ch):04X}" for ch in chars})


def _make_issue(
    *,
    table_name: str | None,
    column_name: str | None,
    record_id: int | str | None,
    issue_code: ArabicIssueCode,
    severity: SeverityLevel,
    repair_tier: RepairTier,
    codepoints: list[str],
    diagnostic_summary: str,
) -> ArabicTextIssue:
    return ArabicTextIssue(
        table_name=table_name,
        column_name=column_name,
        record_id=record_id,
        issue_code=issue_code,
        severity=severity,
        repair_tier=repair_tier,
        codepoints=codepoints,
        diagnostic_summary=diagnostic_summary,
    )


_PROCLITIC_PREFIXES = frozenset({"و", "ف", "ب", "ل", "ك"})


def _has_ta_marbuta_confusion(text_val: str) -> bool:
    """Return True if `text_val` contains word-final `ه` not in standard Ha allowlist."""
    for token in _RE_ARABIC_WORD_TOKEN.findall(text_val):
        if len(token) < 3 or not token.endswith("ه"):
            continue
        if token in _GENUINE_FINAL_HA_WORDS:
            continue
        if len(token) >= 4 and token[0] in _PROCLITIC_PREFIXES and token[1:] in _GENUINE_FINAL_HA_WORDS:
            continue
        return True
    return False


def _has_redundant_whitespace(text_val: str, *, multiline_allowed: bool) -> bool:
    """Return True when leading/trailing, repeated, exotic, or unexpected newline spaces exist."""
    if text_val != text_val.strip():
        return True
    if _RE_EXOTIC_SPACE_OR_RUN.search(text_val):
        return True
    if not multiline_allowed and _RE_CONTROL_NEWLINE.search(text_val):
        return True
    return bool(multiline_allowed and "\n\n\n" in text_val)


def _whitespace_codepoints(text_val: str) -> list[str]:
    found = [
        ch
        for ch in text_val
        if ch in {"\t", "\r", "\n", "\v", "\f", "\u00a0", "\u202f", "\u205f", "\u3000"}
        or ("\u2000" <= ch <= "\u200a")
        or ch == " "
    ]
    return _hex_codepoints(found) if found else ["U+0020"]


def _find_spelled_numerals(text_val: str) -> list[str]:
    """Strip Arabic diacritics/tatweel and match spelled-out Arabic number words."""
    if not _RE_ARABIC_SCRIPT.search(text_val):
        return []
    cleaned = _RE_TATWEEL.sub("", _RE_HARAKAT.sub("", unicodedata.normalize("NFC", text_val)))
    return _RE_SPELLED_NUMERAL.findall(cleaned)


def _detect_numeral_styles(text_val: str) -> set[str]:
    """Classify which numeral representations appear in `text_val`."""
    styles: set[str] = set()
    if _RE_WESTERN_DIGITS.search(text_val):
        styles.add("western_ascii")
    if _RE_EASTERN_DIGITS.search(text_val):
        styles.add("eastern_arabic")
    if _find_spelled_numerals(text_val):
        styles.add("spelled_arabic")
    return styles


# ---------------------------------------------------------------------------
# Public Normalization & Per-Value / Cross-Row Analysis API
# ---------------------------------------------------------------------------
def normalize_arabic_for_matching(value: Any, *, fold_numerals: bool = True) -> str:
    """
    Produce a deterministic comparison key for Arabic text matching (non-mutating).

    Applies NFKC/NFC cleanup, strips tatweel/harakat/zero-width controls, unifies
    Alef (`أ إ آ ٱ` -> `ا`), Ya (`ى ی ے` -> `ي`), Persian Kaf (`ک` -> `ك`),
    word-final `ة` -> `ه`, collapses whitespace, and optionally normalizes Eastern
    Arabic digits and Arabic number words (`٦` / `ست` -> `6`).
    """
    if not isinstance(value, str):
        return ""
    norm = unicodedata.normalize("NFKC", value)
    norm = _RE_NORM_REMOVE.sub("", norm)
    norm = _RE_NORM_ALEF.sub("ا", norm)
    norm = _RE_NORM_YA.sub("ي", norm)
    norm = norm.replace("ک", "ك")
    norm = re.sub(r"ة(?=$|[\s\W])", "ه", norm)
    if fold_numerals:
        norm = norm.translate(_NUMERAL_TRANS)
        norm = _RE_SPELLED_NUMERAL.sub(lambda m: _ARABIC_NUMBER_WORDS[m.group(1)], norm)
    norm = _RE_MULTI_SPACE.sub(" ", norm).strip().casefold()
    return norm


def analyze_arabic_text(
    value: Any,
    *,
    table_name: str | None = None,
    column_name: str | None = None,
    record_id: int | str | None = None,
    multiline_allowed: bool = False,
) -> list[ArabicTextIssue]:
    """
    Inspect a single value for Arabic text, Unicode encoding, whitespace, and numeral issues.

    Safely returns `[]` for `None`, `""`, non-string values (e.g. numbers/booleans),
    and clean canonical NFC Arabic text without raising exceptions or exposing raw text.
    """
    if not isinstance(value, str) or not value:
        return []

    issues: list[ArabicTextIssue] = []
    char_len = len(value)
    has_arabic = bool(_RE_ARABIC_SCRIPT.search(value) or _RE_PRESENTATION_FORM.search(value))

    def _emit(
        code: ArabicIssueCode,
        severity: SeverityLevel,
        tier: RepairTier,
        cps: list[str],
        msg: str,
    ) -> None:
        issues.append(
            _make_issue(
                table_name=table_name,
                column_name=column_name,
                record_id=record_id,
                issue_code=code,
                severity=severity,
                repair_tier=tier,
                codepoints=cps,
                diagnostic_summary=f"{msg} (char_len={char_len})",
            )
        )

    # 1. Unicode / encoding hygiene checks (apply regardless of script)
    nfc_value = unicodedata.normalize("NFC", value)
    if nfc_value != value:
        diff_chars = list((Counter(value) - Counter(nfc_value)).elements())
        diff_cps = _hex_codepoints(diff_chars) if diff_chars else _hex_codepoints([ch for ch in value if ord(ch) > 127])
        _emit(
            "NON_NFC",
            "MEDIUM",
            "Tier 1 Auto",
            diff_cps,
            "String is not in Unicode NFC canonical form",
        )

    zw_matches = _RE_ZERO_WIDTH_BIDI.findall(value)
    if zw_matches:
        _emit(
            "ZERO_WIDTH_OR_BIDI",
            "HIGH",
            "Tier 1 Auto",
            _hex_codepoints(zw_matches),
            f"Detected {len(zw_matches)} zero-width or directional control character(s)",
        )

    pres_matches = _RE_PRESENTATION_FORM.findall(value)
    if pres_matches:
        _emit(
            "ARABIC_PRESENTATION_FORM",
            "MEDIUM",
            "Tier 1 Auto",
            _hex_codepoints(pres_matches),
            f"Detected {len(pres_matches)} Arabic presentation-form glyph(s)",
        )

    moj_matches = _RE_MOJIBAKE.findall(value)
    if moj_matches:
        cps = _hex_codepoints([ch for item in moj_matches for ch in item])
        _emit(
            "MOJIBAKE_OR_REPLACEMENT",
            "HIGH",
            "Tier 2 AI-Assist",
            cps,
            f"Detected {len(moj_matches)} replacement/control or mojibake sequence(s)",
        )

    if _has_redundant_whitespace(value, multiline_allowed=multiline_allowed):
        _emit(
            "REDUNDANT_WHITESPACE",
            "LOW",
            "Tier 1 Auto",
            _whitespace_codepoints(value),
            "Detected leading/trailing, repeated, exotic, or control whitespace",
        )

    # 2. Arabic script & numeral checks (skipped cleanly for pure English/numeric strings)
    if not has_arabic:
        return issues

    alef_matches = _RE_ALEF_VARIANT.findall(nfc_value)
    if alef_matches:
        _emit(
            "ALEF_VARIANT",
            "LOW",
            "Tier 1 Auto",
            _hex_codepoints(alef_matches),
            f"Detected {len(alef_matches)} unnormalized Alef hamza/madda/wasla variant(s)",
        )

    ya_matches = _RE_YA_VARIANT.findall(nfc_value)
    if ya_matches:
        _emit(
            "YA_VARIANT",
            "LOW",
            "Tier 1 Auto",
            _hex_codepoints(ya_matches),
            f"Detected {len(ya_matches)} Alef-Maksura/Persian Ya/Kaf variant(s)",
        )

    if _has_ta_marbuta_confusion(nfc_value):
        _emit(
            "TA_MARBUTA_HA_CONFUSION",
            "LOW",
            "Tier 2 AI-Assist",
            ["U+0647"],
            "Detected non-stopword Arabic word ending in Ha (potential Ta-Marbuta U+0629 confusion)",
        )

    tatweel_matches = _RE_TATWEEL.findall(nfc_value)
    if tatweel_matches:
        _emit(
            "TATWEEL",
            "LOW",
            "Tier 1 Auto",
            ["U+0640"],
            f"Detected {len(tatweel_matches)} tatweel/kashida elongation character(s)",
        )

    harakat_matches = _RE_HARAKAT.findall(nfc_value)
    if harakat_matches:
        _emit(
            "INCONSISTENT_DIACRITICS",
            "LOW",
            "Tier 1 Auto",
            _hex_codepoints(harakat_matches),
            f"Detected {len(harakat_matches)} Arabic diacritic/harakat mark(s)",
        )

    e_digits = _RE_EASTERN_DIGITS.findall(value)
    w_digits = _RE_WESTERN_DIGITS.findall(value)
    spelled_nums = _find_spelled_numerals(nfc_value)

    if e_digits:
        _emit(
            "EASTERN_ARABIC_NUMERAL",
            "MEDIUM",
            "Tier 1 Auto",
            _hex_codepoints(e_digits),
            f"Detected {len(e_digits)} Eastern/Extended Arabic-Indic digit(s)",
        )
    if e_digits and w_digits:
        _emit(
            "MIXED_NUMERAL_SCRIPTS",
            "MEDIUM",
            "Tier 1 Auto",
            _hex_codepoints(e_digits + w_digits),
            "Mixed Eastern Arabic and Western ASCII digits within same value",
        )
    if spelled_nums:
        _emit(
            "ARABIC_SPELLED_NUMERAL",
            "LOW",
            "Tier 2 AI-Assist",
            [],
            f"Detected {len(spelled_nums)} spelled-out Arabic number word(s) alongside Arabic text",
        )

    return issues


def detect_numeral_inconsistencies(
    records: Sequence[tuple[int | str, Any]],
    *,
    table_name: str | None = None,
    column_name: str | None = None,
) -> list[NumeralInconsistencyGroup]:
    """
    Detect cross-row numeral representation inconsistencies across `(record_id, text)`.

    Groups rows whose canonical Arabic key (`fold_numerals=True`) matches identically
    while using more than one numeral style (`western_ascii`, `eastern_arabic`,
    or `spelled_arabic` — e.g. `6` vs `٦` vs `ست`), returning hashes instead of raw values.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for rec_id, raw_val in records:
        if not isinstance(raw_val, str) or not raw_val.strip():
            continue
        styles = _detect_numeral_styles(raw_val)
        if not styles:
            continue
        key = normalize_arabic_for_matching(raw_val, fold_numerals=True)
        if not key:
            continue
        entry = buckets.setdefault(key, {"styles": set(), "record_ids": [], "seen_ids": set()})
        entry["styles"].update(styles)
        if rec_id not in entry["seen_ids"]:
            entry["seen_ids"].add(rec_id)
            entry["record_ids"].append(rec_id)

    groups: list[NumeralInconsistencyGroup] = []
    for key, info in buckets.items():
        rec_ids = info["record_ids"]
        if len(info["styles"]) < 2 or len(rec_ids) < 2:
            continue
        sorted_styles = sorted(info["styles"])
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        groups.append(
            NumeralInconsistencyGroup(
                table_name=table_name,
                column_name=column_name,
                canonical_key_hash=key_hash,
                numeral_styles=sorted_styles,
                record_ids=rec_ids,
                diagnostic_summary=(
                    f"{len(rec_ids)} records share canonical key hash {key_hash} "
                    f"using mixed numeral representations: {', '.join(sorted_styles)}"
                ),
            )
        )

    return sorted(groups, key=lambda g: g.canonical_key_hash)


# ---------------------------------------------------------------------------
# Schema-Wide Scanner & Non-PII Reports
# ---------------------------------------------------------------------------
_SENSITIVE_PK_TOKENS = ("phone", "mobile", "email", "gmail", "password", "secret", "token")


def _is_sensitive_pk_column(col_name: str) -> bool:
    """Return True when a primary key column name could carry sensitive PII/secrets."""
    lower = col_name.lower()
    return lower in _DEFAULT_EXCLUDED_COLUMNS or any(tok in lower for tok in _SENSITIVE_PK_TOKENS)


def _redact_pk_value(col: str, val: Any) -> str:
    """Return a deterministic opaque identifier for a sensitive PK component."""
    digest = hashlib.sha256(f"{col}:{val}".encode()).hexdigest()[:12]
    return f"redacted:{digest}"


def _format_safe_record_id(row: Mapping[str, Any], pk_cols: list[str], row_idx: int) -> int | str:
    """Extract row identifier while hashing sensitive PK columns/components."""
    if not pk_cols:
        return row_idx

    if len(pk_cols) == 1:
        col = pk_cols[0]
        raw_pk = row[col]
        if _is_sensitive_pk_column(col) and raw_pk is not None:
            return _redact_pk_value(col, raw_pk)
        return raw_pk

    parts: list[str] = []
    for col in pk_cols:
        raw_val = row[col]
        if _is_sensitive_pk_column(col) and raw_val is not None:
            parts.append(_redact_pk_value(col, raw_val))
        else:
            parts.append(str(raw_val))
    return ":".join(parts)


def _classify_scan_error(exc: Exception) -> str:
    """Map an exception onto a fixed allowlisted error code without leaking payload details."""
    if isinstance(exc, SQLAlchemyError):
        return "SQL_QUERY_FAILED"
    if isinstance(exc, ValueError):
        return "INVALID_IDENTIFIER"
    return "SCAN_FAILED"


def _scan_table_columns_sync(
    executable: Connection | Session,
    schema: str,
    table_name: str,
    pk_cols: list[str],
    text_cols: list[str],
) -> tuple[list[ColumnArabicScanResult], int]:
    """Scan selected text columns of one populated table and return `(results, rows_fetched)`."""
    select_cols = [_quote_ident(col) for col in pk_cols]
    select_cols.extend(_quote_ident(col) for col in text_cols)

    q_schema = _quote_ident(schema)
    q_table = _quote_ident(table_name)
    order_clause = (
        f" ORDER BY {', '.join(_quote_ident(col) for col in pk_cols)}"
        if pk_cols
        else ""
    )
    sql = f"SELECT {', '.join(select_cols)} FROM {q_schema}.{q_table}{order_clause}"

    rows = executable.execute(text(sql)).mappings().all()
    results: list[ColumnArabicScanResult] = []

    for col_name in text_cols:
        multiline_ok = col_name in _MULTILINE_OK_COLUMNS
        col_issues: list[ArabicTextIssue] = []
        affected_ids: set[int | str] = set()
        numeral_records: list[tuple[int | str, Any]] = []
        issue_counter: Counter[str] = Counter()

        for row_idx, row in enumerate(rows, start=1):
            rec_id = _format_safe_record_id(row, pk_cols, row_idx)
            val = row[col_name]
            numeral_records.append((rec_id, val))
            row_issues = analyze_arabic_text(
                val,
                table_name=table_name,
                column_name=col_name,
                record_id=rec_id,
                multiline_allowed=multiline_ok,
            )
            if row_issues:
                affected_ids.add(rec_id)
                for iss in row_issues:
                    col_issues.append(iss)
                    issue_counter[iss.issue_code] += 1

        inconsistency_groups = detect_numeral_inconsistencies(
            numeral_records,
            table_name=table_name,
            column_name=col_name,
        )
        if inconsistency_groups:
            issue_counter["NUMERAL_INCONSISTENCY"] = len(inconsistency_groups)

        results.append(
            ColumnArabicScanResult(
                table_name=table_name,
                column_name=col_name,
                rows_scanned=len(rows),
                affected_rows=len(affected_ids),
                issue_counts=dict(sorted(issue_counter.items())),
                issues=col_issues,
                numeral_inconsistencies=inconsistency_groups,
            )
        )

    return results, len(rows)


@log_execution("data_quality.rules.arabic_text")
def scan_schema_arabic_text(
    session: Session | None = None,
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    tables: Sequence[str] | None = None,
    include_excluded_columns: bool = False,
) -> ArabicScanReport:
    """
    Scan all relevant VARCHAR/TEXT columns across `schema` for Arabic & encoding issues.

    Uses read-only `get_app_session()` by default when `session` is omitted, skips
    empty tables cleanly, isolates per-table queries via connection-level savepoints
    without flushing pending ORM changes on `Session` callers, and returns strictly
    non-PII diagnostic summaries.
    """
    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for Arabic scan (%s) — returning empty report", exc)
        return ArabicScanReport(schema_name=schema)

    def _run(active_session: Any) -> ArabicScanReport:
        if isinstance(active_session, Session):
            with active_session.no_autoflush:
                return _run_with_no_flush(active_session)
        return _run_with_no_flush(active_session)

    def _run_with_no_flush(active_session: Any) -> ArabicScanReport:
        meta = schema_metadata or inspect_schema(session=active_session, schema=schema)
        if meta.table_count == 0:
            return ArabicScanReport(schema_name=schema)

        target_filter = set(tables) if tables is not None else None
        excluded = frozenset() if include_excluded_columns else _DEFAULT_EXCLUDED_COLUMNS

        col_results: list[ColumnArabicScanResult] = []
        errors: list[str] = []
        tables_scanned = 0
        total_rows_scanned = 0
        overall_codes: Counter[str] = Counter()
        by_table: defaultdict[str, int] = defaultdict(int)
        is_orm_session = isinstance(active_session, Session)
        conn = active_session.connection() if is_orm_session else None

        for tbl_name, tbl in sorted(meta.tables.items()):
            if target_filter is not None and tbl_name not in target_filter:
                continue
            if tbl.is_empty:
                continue

            text_cols = [
                c.name
                for c in tbl.columns
                if (c.data_type in {"character varying", "text", "character"} or c.udt_name in {"varchar", "text", "bpchar"})
                and c.name not in excluded
            ]
            if not text_cols:
                continue

            try:
                if conn is not None:
                    with conn.begin_nested():
                        tbl_cols_res, rows_fetched = _scan_table_columns_sync(
                            conn,
                            schema,
                            tbl_name,
                            tbl.primary_key,
                            text_cols,
                        )
                else:
                    with active_session.begin_nested():
                        tbl_cols_res, rows_fetched = _scan_table_columns_sync(
                            active_session,
                            schema,
                            tbl_name,
                            tbl.primary_key,
                            text_cols,
                        )
            except Exception as exc:  # noqa: BLE001
                error_code = _classify_scan_error(exc)
                logger.error("Arabic text scan failed on table %r (%s)", tbl_name, error_code)
                errors.append(f"{tbl_name}: {error_code}")
                continue

            tables_scanned += 1
            total_rows_scanned += rows_fetched
            for cr in tbl_cols_res:
                col_results.append(cr)
                for code, cnt in cr.issue_counts.items():
                    overall_codes[code] += cnt
                    by_table[tbl_name] += cnt

        total_issues = sum(overall_codes.values())
        total_inconsistencies = overall_codes.get("NUMERAL_INCONSISTENCY", 0)
        return ArabicScanReport(
            schema_name=schema,
            tables_scanned=tables_scanned,
            columns_scanned=len(col_results),
            total_rows_scanned=total_rows_scanned,
            total_issues=total_issues,
            issue_counts_by_code=dict(sorted(overall_codes.items())),
            issue_counts_by_table=dict(sorted(by_table.items())),
            numeral_inconsistency_count=total_inconsistencies,
            columns=col_results,
            errors=errors,
        )

    if session is None:
        with get_app_session() as app_session:
            begin_repeatable_read_sync(app_session)
            report = _run(app_session)
    else:
        begin_repeatable_read_sync(session)
        report = _run(session)

    logger.info(
        "Arabic text scan completed on '%s': %d tables, %d columns, %d total issues (%d cross-row numeral groups)",
        schema,
        report.tables_scanned,
        report.columns_scanned,
        report.total_issues,
        report.numeral_inconsistency_count,
    )
    return report


def render_arabic_diagnostics_markdown(report: ArabicScanReport) -> str:
    """Render non-PII Markdown diagnostic summary for `ArabicScanReport`."""
    lines: list[str] = [
        f"# Arabic Text & Encoding Diagnostics (`{report.schema_name}`)",
        "",
        f"*Generated by `data_quality/rules/arabic_text.py` on `{report.generated_at.isoformat()}` — issue codes and record IDs only, zero raw PII.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{report.schema_name}` |",
        f"| Populated Tables Scanned | {report.tables_scanned} |",
        f"| Text Columns Scanned | {report.columns_scanned} |",
        f"| Total Issues Detected | {report.total_issues:,} |",
        f"| Cross-Row Numeral Inconsistency Groups | {report.numeral_inconsistency_count:,} |",
        "",
        "## Issue Counts by Code",
        "",
    ]

    if report.issue_counts_by_code:
        lines.extend(["| Issue Code | Count |", "|---|---:|"])
        for code, cnt in report.issue_counts_by_code.items():
            lines.append(f"| `{code}` | {cnt:,} |")
    else:
        lines.append("_No Arabic text or encoding issues detected._")

    if report.errors:
        lines.extend(["", "## Scan Errors", ""])
        for err in report.errors:
            safe_err = err.replace("\n", " ")
            lines.append(f"- `{safe_err}`")

    if report.columns:
        flagged_cols = [c for c in report.columns if c.issue_counts]
        lines.extend(["", "## Flagged Columns Breakdown", ""])
        if flagged_cols:
            lines.extend(["| Table | Column | Rows | Affected Rows | Issue Breakdown |", "|---|---|---:|---:|---|"])
            for c in flagged_cols:
                breakdown = ", ".join(f"`{k}`={v}" for k, v in c.issue_counts.items())
                lines.append(
                    f"| `{c.table_name}` | `{c.column_name}` | {c.rows_scanned:,} | "
                    f"{c.affected_rows:,} | {breakdown} |"
                )
        else:
            lines.append("_No flagged columns._")

    return "\n".join(lines).rstrip() + "\n"


def export_arabic_diagnostics_artifacts(
    report: ArabicScanReport | None = None,
    *,
    schema: str = "raw",
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[ArabicScanReport, Path, Path]:
    """Run Arabic diagnostics (if `report` not supplied) and write non-PII JSON + Markdown reports."""
    json_target = (json_path or DEFAULT_ARABIC_JSON_PATH).resolve()
    md_target = (markdown_path or DEFAULT_ARABIC_MD_PATH).resolve()
    if json_target == md_target:
        raise ValueError(f"json_path and markdown_path must be distinct files: {json_target}")

    resolved = report or scan_schema_arabic_text(schema=schema)
    atomic_write_text(json_target, resolved.model_dump_json(indent=2))
    atomic_write_text(md_target, render_arabic_diagnostics_markdown(resolved))
    logger.info("Wrote Arabic diagnostics -> %s, %s", json_target, md_target)
    return resolved, json_target, md_target


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run read-only Arabic text & encoding diagnostics.")
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to scan (default: raw)")
    parser.add_argument("--json-out", type=Path, default=None, help="Output JSON report path")
    parser.add_argument("--md-out", type=Path, default=None, help="Output Markdown report path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint validating schema & output paths before scanning and exporting."""
    setup_logging()
    args = _parse_args(argv)
    try:
        validate_schema_name(args.schema)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        rep, j_out, m_out = export_arabic_diagnostics_artifacts(
            schema=args.schema,
            json_path=args.json_out,
            markdown_path=args.md_out,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"Arabic scan '{rep.schema_name}': {rep.tables_scanned} tables, "
        f"{rep.columns_scanned} columns, {rep.total_issues} issues -> {j_out}, {m_out}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
