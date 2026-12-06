# data_quality/rules/duplicates.py
"""
P2-T04: Duplicate Clustering, Dirty Identifier & Manual-to-Catalog Diagnostics.

Non-mutating read-only diagnostic engine built on `rapidfuzz` and canonical Arabic
normalization (`normalize_arabic_for_matching`) covering:
1. Fuzzy Arabic duplicate clustering across `customers`, `products`, `sales_people`,
   and `expenses` (`rapidfuzz.fuzz.token_sort_ratio`, default threshold `>= 88.0`).
2. Dirty phone / identifier detection (empty/NULL, masked strings, placeholders such as
   `"N/A"`/`"000"`, repeated/sequential test digits `"01000000000"`, and invalid Egyptian
   mobile format vs `^01[0125][0-9]{8}$`).
3. Manual-to-catalog candidate matching linking unlinked `manual_product_suggestions` and
   manual `invoice_items` entries against `products` (`product_id`, `similarity_score`).
4. Cross-table orphan ID checks (including `invoices.customer_id` vs `customers.id`).

Strictly emits candidate clusters, IDs, similarity scores, hashes, and non-PII diagnostic
summaries — never merges, deletes, or exposes raw business rows or PII.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator
from rapidfuzz import fuzz, process
from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.rules._utils import (
    classify_scan_error,
    format_safe_record_id,
    is_sensitive_pk_column,
    quote_ident,
    redact_pk_value,
    resolve_distinct_export_paths,
)
from data_quality.rules.arabic_text import normalize_arabic_for_matching
from db.connection import get_app_session
from db.inspector import SchemaMetadata, inspect_schema
from db.io import atomic_write_text
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

DEFAULT_DUPLICATES_JSON_PATH = PROJECT_ROOT / "reports" / "dq_duplicates.json"
DEFAULT_DUPLICATES_MD_PATH = PROJECT_ROOT / "reports" / "dq_duplicates.md"

DEFAULT_DUPLICATE_THRESHOLD = 88.0
DEFAULT_CATALOG_MATCH_THRESHOLD = 85.0
_DEFAULT_FUZZY_BLOCK_SIZE = 512
_COL_SLUG_RE = re.compile(r"[^a-z0-9]+")

DuplicateMatchRule = Literal["exact_normalized_arabic", "fuzzy_arabic_token_sort"]
CatalogMatchRule = Literal["exact_normalized_catalog", "fuzzy_arabic_catalog"]
PhoneIssueCode = Literal[
    "EMPTY_OR_NULL",
    "MASKED_PLACEHOLDER",
    "PLACEHOLDER_STRING",
    "REPEATED_OR_TEST_DIGITS",
    "INVALID_EGYPTIAN_MOBILE_FORMAT",
]
RepairTier = Literal["Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"]

DEFAULT_DUPLICATE_TARGETS: tuple[tuple[str, str], ...] = (
    ("customers", "name"),
    ("products", "name"),
    ("sales_people", "name"),
    ("expenses", "reason"),
)

DEFAULT_PHONE_TARGETS: tuple[tuple[str, str], ...] = (
    ("customers", "phone"),
    ("branches", "phone"),
    ("partners", "phone"),
    ("sales_people", "phone"),
    ("supplier_importers", "phone"),
    ("users", "phone"),
    ("invoices", "shipping_receiver_phone"),
)

# `(child_table, child_col, parent_table, parent_col)`
DEFAULT_ORPHAN_CHECKS: tuple[tuple[str, str, str, str], ...] = (
    ("invoices", "customer_id", "customers", "id"),
    ("invoices", "branch_id", "branches", "id"),
    ("invoices", "sales_person_id", "sales_people", "id"),
    ("invoice_items", "product_id", "products", "id"),
    ("invoice_items", "price_reviewed_by_id", "users", "id"),
    ("manual_product_suggestions", "invoice_item_id", "invoice_items", "id"),
    ("payments", "invoice_id", "invoices", "id"),
)

_NUMERAL_TRANS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_PHONE_STRIP_RE = re.compile(r"[\s\-().]+")
_PHONE_MASK_RE = re.compile(r"\*|x{2,}", re.IGNORECASE)
_EG_MOBILE_RE = re.compile(r"^01[0125][0-9]{8}$")
_PLACEHOLDER_STRINGS = frozenset(
    {
        "n/a",
        "na",
        "none",
        "null",
        "nil",
        "unknown",
        "test",
        "-",
        "--",
        "---",
        ".",
        "0",
        "00",
        "000",
        "0000",
        "00000",
        "123",
        "1234",
        "12345",
        "123456",
        "غير متوفر",
        "لا يوجد",
        "بدون",
    }
)
_SEQUENTIAL_DIGIT_PATTERNS = ("0123456789", "9876543210")


# ---------------------------------------------------------------------------
# Typed Output Models (Strictly Cluster IDs, Scores, Hashes — Zero Raw PII)
# ---------------------------------------------------------------------------
class DuplicateCluster(BaseModel):
    """Candidate duplicate cluster without merging or deleting records."""

    cluster_id: str
    table_name: str | None = None
    column_name: str
    record_ids: list[int | str]
    similarity_score: float
    match_rule: DuplicateMatchRule
    repair_tier: RepairTier
    canonical_key_hash: str
    diagnostic_summary: str


class DirtyIdentifierIssue(BaseModel):
    """Detected invalid, missing, masked, or placeholder phone identifier."""

    table_name: str | None = None
    column_name: str
    record_id: int | str | None = None
    issue_code: PhoneIssueCode
    severity: Literal["HIGH", "MEDIUM", "LOW"]
    repair_tier: RepairTier
    digit_count: int
    diagnostic_summary: str


class ManualCatalogMatchCandidate(BaseModel):
    """Suggested product match between a manual entry and catalog `products`."""

    source_table: str
    source_record_id: int | str
    candidate_product_id: int
    candidate_product_ids: list[int]
    similarity_score: float
    match_rule: CatalogMatchRule
    repair_tier: RepairTier
    source_key_hash: str
    diagnostic_summary: str


class OrphanReferenceFinding(BaseModel):
    """Cross-table reference pointing to a missing parent ID."""

    child_table: str
    child_column: str
    child_record_id: int | str
    parent_table: str
    parent_column: str
    orphan_value: int | str
    severity: Literal["HIGH", "MEDIUM"]
    diagnostic_summary: str


class DuplicateScanReport(BaseModel):
    """Complete P2-T04 diagnostic report across duplicates, phones, catalog, and orphans."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD
    catalog_match_threshold: float = DEFAULT_CATALOG_MATCH_THRESHOLD
    duplicate_clusters: list[DuplicateCluster] = Field(default_factory=list)
    dirty_phones: list[DirtyIdentifierIssue] = Field(default_factory=list)
    manual_catalog_matches: list[ManualCatalogMatchCandidate] = Field(default_factory=list)
    orphan_references: list[OrphanReferenceFinding] = Field(default_factory=list)
    duplicate_counts_by_table: dict[str, int] = Field(default_factory=dict)
    dirty_phone_counts_by_code: dict[str, int] = Field(default_factory=dict)
    dirty_phone_counts_by_table: dict[str, int] = Field(default_factory=dict)
    orphan_counts_by_relation: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _populate_missing_count_maps(self) -> DuplicateScanReport:
        """Keep aggregate count maps aligned with finding lists."""
        dup_by_tbl, phone_by_code, phone_by_tbl, orphan_by_rel = _summarize_scan_counts(
            self.duplicate_clusters,
            self.dirty_phones,
            self.orphan_references,
        )
        self.duplicate_counts_by_table = dup_by_tbl
        self.dirty_phone_counts_by_code = phone_by_code
        self.dirty_phone_counts_by_table = phone_by_tbl
        self.orphan_counts_by_relation = orphan_by_rel
        return self


# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------
def _validate_threshold(value: float, name: str = "threshold") -> float:
    """Validate finite `[0, 100]` similarity threshold values."""
    if isinstance(value, bool) or not math.isfinite(value) or not 0.0 <= value <= 100.0:
        raise ValueError(f"{name} must be a finite number between 0 and 100, got {value!r}")
    return float(value)


def _summarize_scan_counts(
    clusters: Sequence[DuplicateCluster],
    dirty_phones: Sequence[DirtyIdentifierIssue],
    orphans: Sequence[OrphanReferenceFinding],
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
    """Aggregate finding counts by table, phone issue code, and orphan relation."""
    dup_by_table = Counter(c.table_name or "unknown" for c in clusters)
    phone_by_code = Counter(p.issue_code for p in dirty_phones)
    phone_by_table = Counter(p.table_name or "unknown" for p in dirty_phones)
    orphan_by_rel = Counter(
        f"{o.child_table}.{o.child_column} -> {o.parent_table}.{o.parent_column}"
        for o in orphans
    )
    return (
        dict(sorted(dup_by_table.items())),
        dict(sorted(phone_by_code.items())),
        dict(sorted(phone_by_table.items())),
        dict(sorted(orphan_by_rel.items())),
    )


def _iter_upper_cdist_blocks(
    keys: Sequence[str],
    *,
    score_cutoff: float | None,
    block_size: int = _DEFAULT_FUZZY_BLOCK_SIZE,
) -> Iterator[tuple[int, int, np.ndarray]]:
    """Yield `(start_i, start_j, scores_f64)` for upper-triangle bounded blocks."""
    if block_size < 1:
        raise ValueError(f"block_size must be >= 1, got {block_size}")
    n = len(keys)
    for start_i in range(0, n, block_size):
        end_i = min(start_i + block_size, n)
        block_i = keys[start_i:end_i]
        for start_j in range(start_i, n, block_size):
            end_j = min(start_j + block_size, n)
            block_j = keys[start_j:end_j]
            scores = process.cdist(
                block_i,
                block_j,
                scorer=fuzz.token_sort_ratio,
                score_cutoff=score_cutoff,
                dtype=np.float64,
            )
            yield start_i, start_j, scores


def _min_pairwise_similarity(
    keys: Sequence[str],
    *,
    block_size: int = _DEFAULT_FUZZY_BLOCK_SIZE,
) -> float:
    """Compute true minimum pairwise `token_sort_ratio` across all key pairs `i < j`."""
    if len(keys) < 2:
        return 100.0
    min_score = 100.0
    for start_i, start_j, scores in _iter_upper_cdist_blocks(
        keys,
        score_cutoff=None,
        block_size=block_size,
    ):
        if start_i == start_j:
            block_len = scores.shape[0]
            if block_len < 2:
                continue
            rows, cols = np.triu_indices(block_len, k=1)
            block_min = float(scores[rows, cols].min())
        else:
            block_min = float(scores.min())
        min_score = min(min_score, block_min)
    return min_score
def _sort_key_mixed_id(val: int | str) -> tuple[int, int, str]:
    """Sort integer PKs numerically before string PKs."""
    if isinstance(val, int) and not isinstance(val, bool):
        return (0, val, "")
    return (1, 0, str(val))


def _coerce_record_pairs(
    records: Any,
    *,
    id_column: str = "id",
    value_column: str = "name",
) -> list[tuple[int | str, Any]]:
    """
    Coerce tuples, lists of mappings, or pandas DataFrames into `(record_id, value)` pairs.
    """
    if records is None:
        return []

    # Handle pandas DataFrame / duck-typed tabular objects cleanly
    if hasattr(records, "iterrows") and hasattr(records, "columns"):
        cols = list(records.columns)
        if value_column not in cols or getattr(records, "empty", False):
            return []
        has_id = id_column in cols
        pairs: list[tuple[int | str, Any]] = []
        for idx, (_, row) in enumerate(records.iterrows(), start=1):
            rec_id_raw = row[id_column] if has_id else idx
            rec_id = rec_id_raw.item() if hasattr(rec_id_raw, "item") else rec_id_raw
            pairs.append((rec_id, row[value_column]))
        return pairs

    out: list[tuple[int | str, Any]] = []
    for idx, item in enumerate(records, start=1):
        if isinstance(item, Mapping):
            rec_id = item.get(id_column, idx)
            out.append((rec_id, item.get(value_column)))
        elif isinstance(item, tuple) and len(item) >= 2:
            out.append((item[0], item[1]))
    return out


def _execute_in_savepoint(active_session: Any, sql_fn: Any) -> Any:
    """Run read-only Core SQL inside a connection savepoint without flushing ORM state."""
    if isinstance(active_session, Session):
        with active_session.no_autoflush:
            conn: Connection = active_session.connection()
            with conn.begin_nested():
                return sql_fn(conn)
    with active_session.begin_nested():
        return sql_fn(active_session)


# ---------------------------------------------------------------------------
# 1. Fuzzy Arabic Duplicate Clustering (`rapidfuzz` >= 88)
# ---------------------------------------------------------------------------
def cluster_duplicate_records(
    records: Any,
    *,
    table_name: str | None = None,
    column_name: str = "name",
    id_column: str = "id",
    value_column: str | None = None,
    threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    block_size: int = _DEFAULT_FUZZY_BLOCK_SIZE,
) -> list[DuplicateCluster]:
    """
    Detect candidate exact-normalized and fuzzy Arabic duplicate clusters via `rapidfuzz`.

    Accepts sequences of `(record_id, value)`, sequences of dicts/mappings, or a pandas
    DataFrame. Returns `[]` for empty or single-row inputs. Never mutates records or exposes
    raw PII strings (including sensitive `id_column` values) in cluster outputs.
    """
    threshold = _validate_threshold(threshold, name="threshold")
    if block_size < 1:
        raise ValueError(f"block_size must be >= 1, got {block_size}")

    val_col = value_column or column_name
    pairs = _coerce_record_pairs(records, id_column=id_column, value_column=val_col)
    if len(pairs) < 2:
        return []

    redact_ids = is_sensitive_pk_column(id_column)
    by_key: dict[str, list[int | str]] = defaultdict(list)
    for rec_id, raw_val in pairs:
        safe_id: int | str = (
            redact_pk_value(id_column, rec_id) if (redact_ids and rec_id is not None) else rec_id
        )
        key = normalize_arabic_for_matching(raw_val, fold_numerals=True)
        if key:
            by_key[key].append(safe_id)

    unique_keys = sorted(by_key.keys())
    if not unique_keys:
        return []

    # Union-Find across unique canonical keys using bounded float64 cdist blocks
    n = len(unique_keys)
    parent = list(range(n))
    component_min_score: dict[int, float] = {i: 100.0 for i in range(n)}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int, score: float) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            component_min_score[ra] = min(component_min_score[ra], score)
            return
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        component_min_score[ra] = min(component_min_score[ra], component_min_score[rb], score)

    if n >= 2:
        for start_i, start_j, scores in _iter_upper_cdist_blocks(
            unique_keys,
            score_cutoff=threshold,
            block_size=block_size,
        ):
            loc_i, loc_j = np.nonzero(scores >= threshold)
            for li, lj in zip(loc_i.tolist(), loc_j.tolist(), strict=True):
                gi = start_i + li
                gj = start_j + lj
                if gi < gj:
                    _union(gi, gj, float(scores[li, lj]))

    comp_keys: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        comp_keys[_find(idx)].append(idx)

    raw_clusters: list[tuple[list[int | str], str, float, DuplicateMatchRule]] = []
    for root, key_indices in comp_keys.items():
        member_ids = sorted(
            {rid for idx in key_indices for rid in by_key[unique_keys[idx]]},
            key=_sort_key_mixed_id,
        )
        if len(member_ids) < 2:
            continue

        rep_key = unique_keys[key_indices[0]]
        if len(key_indices) == 1:
            sim = 100.0
            rule: DuplicateMatchRule = "exact_normalized_arabic"
        elif len(key_indices) == 2:
            sim = round(component_min_score[root], 2)
            rule = "fuzzy_arabic_token_sort"
        else:
            comp_key_strs = [unique_keys[idx] for idx in key_indices]
            sim = round(_min_pairwise_similarity(comp_key_strs, block_size=block_size), 2)
            rule = "fuzzy_arabic_token_sort"
        raw_clusters.append((member_ids, rep_key, sim, rule))

    raw_clusters.sort(key=lambda item: _sort_key_mixed_id(item[0][0]))
    prefix = table_name or "records"
    col_slug = _COL_SLUG_RE.sub("_", column_name.lower()).strip("_") or "col"

    clusters: list[DuplicateCluster] = []
    for seq_idx, (member_ids, rep_key, sim, rule) in enumerate(raw_clusters, start=1):
        key_hash = hashlib.sha256(rep_key.encode()).hexdigest()[:12]
        tier: RepairTier = "Tier 1 Auto" if rule == "exact_normalized_arabic" else "Tier 2 AI-Assist"
        clusters.append(
            DuplicateCluster(
                cluster_id=f"dup_{prefix}_{col_slug}_{seq_idx:04d}",
                table_name=table_name,
                column_name=column_name,
                record_ids=member_ids,
                similarity_score=sim,
                match_rule=rule,
                repair_tier=tier,
                canonical_key_hash=key_hash,
                diagnostic_summary=(
                    f"{len(member_ids)} records in {prefix}.{column_name} form "
                    f"{rule} cluster (min_similarity={sim:.2f}, hash={key_hash})"
                ),
            )
        )

    return clusters


# ---------------------------------------------------------------------------
# 2. Dirty Phone / Identifier Diagnostics
# ---------------------------------------------------------------------------
def _normalize_egyptian_digits(raw_digits: str) -> str:
    """Normalize `0020`/`20` country prefix to domestic leading `0` when plausible."""
    if raw_digits.startswith("0020") and len(raw_digits) >= 13:
        return "0" + raw_digits[4:]
    if raw_digits.startswith("20") and len(raw_digits) == 12 and raw_digits[2] == "1":
        return "0" + raw_digits[2:]
    return raw_digits


def _is_repeated_or_test_digits(digits: str) -> bool:
    """Detect all-repeated digits, carrier-prefix repeated digits, and trivial test runs."""
    if not digits:
        return False
    if len(set(digits)) == 1:
        return True
    if digits.startswith("01") and len(digits) >= 8 and len(set(digits[3:])) == 1:
        return True
    for seq in _SEQUENTIAL_DIGIT_PATTERNS:
        if digits in seq or seq in digits:
            return True
    return False


def analyze_phone_number(
    value: Any,
    *,
    table_name: str | None = None,
    column_name: str = "phone",
    record_id: int | str | None = None,
) -> DirtyIdentifierIssue | None:
    """
    Validate a phone identifier value cleanly without emitting the raw phone string.

    Returns `None` when the value normalizes to a valid Egyptian mobile (`010`/`011`/
    `012`/`015` 11-digit number) or a `DirtyIdentifierIssue` explaining the defect category.
    """
    loc = f"{table_name or 'record'}.{column_name}"

    if value is None or not isinstance(value, str) or not value.strip():
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="EMPTY_OR_NULL",
            severity="MEDIUM",
            repair_tier="Tier 3 Human",
            digit_count=0,
            diagnostic_summary=f"{loc} is NULL or blank",
        )

    cleaned = value.translate(_NUMERAL_TRANS).strip()
    if _PHONE_MASK_RE.search(cleaned):
        digit_cnt = sum(ch.isdigit() for ch in cleaned)
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="MASKED_PLACEHOLDER",
            severity="LOW",
            repair_tier="Tier 3 Human",
            digit_count=digit_cnt,
            diagnostic_summary=f"{loc} contains masked phone pattern (digits={digit_cnt})",
        )

    compact = _PHONE_STRIP_RE.sub("", cleaned)
    lowered = compact.casefold()
    raw_digits = "".join(ch for ch in compact if "0" <= ch <= "9")

    if lowered in _PLACEHOLDER_STRINGS or not raw_digits:
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="PLACEHOLDER_STRING",
            severity="HIGH",
            repair_tier="Tier 3 Human",
            digit_count=len(raw_digits),
            diagnostic_summary=f"{loc} holds placeholder/non-phone token (digits={len(raw_digits)})",
        )

    if any(ch.isalpha() for ch in compact):
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="INVALID_EGYPTIAN_MOBILE_FORMAT",
            severity="MEDIUM",
            repair_tier="Tier 3 Human",
            digit_count=len(raw_digits),
            diagnostic_summary=f"{loc} contains alphabetic characters (digits={len(raw_digits)})",
        )

    valid_plus = "+" not in compact or (compact.count("+") == 1 and compact.startswith("+20"))
    digit_body = compact.removeprefix("+")
    if not valid_plus or not digit_body or not all("0" <= ch <= "9" for ch in digit_body):
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="INVALID_EGYPTIAN_MOBILE_FORMAT",
            severity="MEDIUM",
            repair_tier="Tier 3 Human",
            digit_count=len(raw_digits),
            diagnostic_summary=f"{loc} contains unsupported characters or prefix (digits={len(raw_digits)})",
        )

    digits = digit_body
    norm_digits = _normalize_egyptian_digits(digits)
    if _is_repeated_or_test_digits(norm_digits):
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="REPEATED_OR_TEST_DIGITS",
            severity="HIGH",
            repair_tier="Tier 3 Human",
            digit_count=len(norm_digits),
            diagnostic_summary=f"{loc} uses repeated or sequential test digits (digits={len(norm_digits)})",
        )

    if not _EG_MOBILE_RE.match(norm_digits):
        return DirtyIdentifierIssue(
            table_name=table_name,
            column_name=column_name,
            record_id=record_id,
            issue_code="INVALID_EGYPTIAN_MOBILE_FORMAT",
            severity="MEDIUM",
            repair_tier="Tier 2 AI-Assist",
            digit_count=len(norm_digits),
            diagnostic_summary=f"{loc} fails Egyptian mobile format 01[0125]XXXXXXXX (digits={len(norm_digits)})",
        )

    return None


# ---------------------------------------------------------------------------
# 3. Manual-to-Catalog Product Matching
# ---------------------------------------------------------------------------
def match_manual_entries_to_catalog(
    manual_rows: Sequence[tuple[str, int | str, Any]],
    catalog_rows: Sequence[tuple[int, Any]],
    *,
    threshold: float = DEFAULT_CATALOG_MATCH_THRESHOLD,
) -> list[ManualCatalogMatchCandidate]:
    """
    Match unlinked manual entries `(source_table, source_record_id, name)` against
    catalog products `(product_id, name)` using normalized Arabic keys and `rapidfuzz`.
    """
    threshold = _validate_threshold(threshold, name="threshold")

    catalog_by_key: dict[str, list[int]] = defaultdict(list)
    for prod_id, prod_name in catalog_rows:
        key = normalize_arabic_for_matching(prod_name, fold_numerals=True)
        if key:
            catalog_by_key[key].append(int(prod_id))

    if not catalog_by_key or not manual_rows:
        return []

    catalog_keys = sorted(catalog_by_key.keys())
    matches: list[ManualCatalogMatchCandidate] = []

    for src_table, src_id, raw_name in manual_rows:
        src_key = normalize_arabic_for_matching(raw_name, fold_numerals=True)
        if not src_key:
            continue
        key_hash = hashlib.sha256(src_key.encode()).hexdigest()[:12]

        if src_key in catalog_by_key:
            prod_ids = sorted(set(catalog_by_key[src_key]))
            exact_tier: RepairTier = "Tier 1 Auto" if len(prod_ids) == 1 else "Tier 2 AI-Assist"
            exact_summary = (
                f"{src_table}#{src_id} matches catalog product #{prod_ids[0]} "
                f"exactly after Arabic normalization (score=100.0, hash={key_hash})"
                if len(prod_ids) == 1
                else f"{src_table}#{src_id} matches {len(prod_ids)} catalog products {prod_ids} "
                f"with identical normalized name — requires review (score=100.0, hash={key_hash})"
            )
            matches.append(
                ManualCatalogMatchCandidate(
                    source_table=src_table,
                    source_record_id=src_id,
                    candidate_product_id=prod_ids[0],
                    candidate_product_ids=prod_ids,
                    similarity_score=100.0,
                    match_rule="exact_normalized_catalog",
                    repair_tier=exact_tier,
                    source_key_hash=key_hash,
                    diagnostic_summary=exact_summary,
                )
            )
            continue

        hit = process.extractOne(
            src_key,
            catalog_keys,
            scorer=fuzz.token_sort_ratio,
            score_cutoff=threshold,
        )
        if hit is None:
            continue
        matched_key, score, _ = hit
        prod_ids = sorted(set(catalog_by_key[matched_key]))
        rounded = round(float(score), 2)
        matches.append(
            ManualCatalogMatchCandidate(
                source_table=src_table,
                source_record_id=src_id,
                candidate_product_id=prod_ids[0],
                candidate_product_ids=prod_ids,
                similarity_score=rounded,
                match_rule="fuzzy_arabic_catalog",
                repair_tier="Tier 2 AI-Assist",
                source_key_hash=key_hash,
                diagnostic_summary=(
                    f"{src_table}#{src_id} matches catalog product #{prod_ids[0]} "
                    f"fuzzily (score={rounded:.2f}, hash={key_hash})"
                ),
            )
        )

    return sorted(
        matches,
        key=lambda m: (m.source_table, _sort_key_mixed_id(m.source_record_id)),
    )


# ---------------------------------------------------------------------------
# Schema-Wide Diagnostics Orchestrator & Reports
# ---------------------------------------------------------------------------
def _fetch_table_pairs(
    executable: Any,
    schema: str,
    table_name: str,
    pk_cols: list[str],
    value_col: str,
) -> list[tuple[int | str, Any]]:
    select_cols = [quote_ident(col) for col in pk_cols] + [quote_ident(value_col)]
    order_clause = (
        f" ORDER BY {', '.join(quote_ident(col) for col in pk_cols)}"
        if pk_cols
        else ""
    )
    sql = f"SELECT {', '.join(select_cols)} FROM {quote_ident(schema)}.{quote_ident(table_name)}{order_clause}"
    rows = executable.execute(text(sql)).mappings().all()
    return [
        (format_safe_record_id(row, pk_cols, idx), row[value_col])
        for idx, row in enumerate(rows, start=1)
    ]


def _scan_orphan_relation(
    executable: Any,
    schema: str,
    child_tbl: str,
    child_col: str,
    pk_cols: list[str],
    parent_tbl: str,
    parent_col: str,
) -> list[OrphanReferenceFinding]:
    pk_select = ", ".join(f"c.{quote_ident(col)} AS {quote_ident(f'pk_{col}')}" for col in pk_cols)
    select_head = f"{pk_select}, " if pk_select else ""
    sql = (
        f"SELECT {select_head}c.{quote_ident(child_col)} AS orphan_val "
        f"FROM {quote_ident(schema)}.{quote_ident(child_tbl)} c "
        f"LEFT JOIN {quote_ident(schema)}.{quote_ident(parent_tbl)} p "
        f"ON p.{quote_ident(parent_col)} = c.{quote_ident(child_col)} "
        f"WHERE c.{quote_ident(child_col)} IS NOT NULL "
        f"AND p.{quote_ident(parent_col)} IS NULL"
    )
    rows = executable.execute(text(sql)).mappings().all()
    findings: list[OrphanReferenceFinding] = []
    for idx, row in enumerate(rows, start=1):
        pk_map = {col: row[f"pk_{col}"] for col in pk_cols}
        rec_id = format_safe_record_id(pk_map, pk_cols, idx)
        raw_orphan = row["orphan_val"]
        safe_orphan: int | str = (
            redact_pk_value(child_col, raw_orphan)
            if is_sensitive_pk_column(child_col)
            else raw_orphan
        )
        findings.append(
            OrphanReferenceFinding(
                child_table=child_tbl,
                child_column=child_col,
                child_record_id=rec_id,
                parent_table=parent_tbl,
                parent_column=parent_col,
                orphan_value=safe_orphan,
                severity="HIGH" if child_tbl in {"invoices", "invoice_items"} else "MEDIUM",
                diagnostic_summary=(
                    f"{child_tbl}.{child_col} on record {rec_id} references missing "
                    f"{parent_tbl}.{parent_col} ({safe_orphan})"
                ),
            )
        )
    return findings


@log_execution("data_quality.rules.duplicates")
def scan_schema_duplicates(
    session: Session | None = None,
    *,
    schema: str = "raw",
    schema_metadata: SchemaMetadata | None = None,
    duplicate_targets: Sequence[tuple[str, str]] = DEFAULT_DUPLICATE_TARGETS,
    phone_targets: Sequence[tuple[str, str]] = DEFAULT_PHONE_TARGETS,
    orphan_checks: Sequence[tuple[str, str, str, str]] = DEFAULT_ORPHAN_CHECKS,
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    catalog_match_threshold: float = DEFAULT_CATALOG_MATCH_THRESHOLD,
) -> DuplicateScanReport:
    """
    Run duplicate clustering, dirty phone checks, manual-to-catalog matching, and
    cross-table ID orphan checks across `schema` cleanly without mutating data.
    """
    duplicate_threshold = _validate_threshold(duplicate_threshold, name="duplicate_threshold")
    catalog_match_threshold = _validate_threshold(
        catalog_match_threshold,
        name="catalog_match_threshold",
    )

    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for duplicate scan (%s) — returning empty report", exc)
        return DuplicateScanReport(
            schema_name=schema,
            duplicate_threshold=duplicate_threshold,
            catalog_match_threshold=catalog_match_threshold,
        )

    def _run(active_session: Any) -> DuplicateScanReport:
        if isinstance(active_session, Session):
            with active_session.no_autoflush:
                return _run_no_flush(active_session)
        return _run_no_flush(active_session)

    def _run_no_flush(active_session: Any) -> DuplicateScanReport:
        meta = schema_metadata or inspect_schema(session=active_session, schema=schema)
        if meta.table_count == 0:
            return DuplicateScanReport(
                schema_name=schema,
                duplicate_threshold=duplicate_threshold,
                catalog_match_threshold=catalog_match_threshold,
            )

        clusters: list[DuplicateCluster] = []
        dirty_phones: list[DirtyIdentifierIssue] = []
        catalog_matches: list[ManualCatalogMatchCandidate] = []
        orphans: list[OrphanReferenceFinding] = []
        errors: list[str] = []

        # 1. Fuzzy Arabic duplicate clustering
        for tbl_name, col_name in duplicate_targets:
            tbl = meta.tables.get(tbl_name)
            if tbl is None or tbl.is_empty:
                continue
            if not any(c.name == col_name for c in tbl.columns):
                continue
            try:
                pairs = _execute_in_savepoint(
                    active_session,
                    lambda ex, t=tbl_name, pk=tbl.primary_key, c=col_name: _fetch_table_pairs(
                        ex, schema, t, pk, c
                    ),
                )
                clusters.extend(
                    cluster_duplicate_records(
                        pairs,
                        table_name=tbl_name,
                        column_name=col_name,
                        threshold=duplicate_threshold,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                err_code = classify_scan_error(exc)
                logger.error("Duplicate cluster scan failed on table %r (%s)", tbl_name, err_code)
                errors.append(f"duplicates.{tbl_name}: {err_code}")

        # 2. Dirty phone diagnostics
        for tbl_name, col_name in phone_targets:
            tbl = meta.tables.get(tbl_name)
            if tbl is None or tbl.is_empty:
                continue
            if not any(c.name == col_name for c in tbl.columns):
                continue
            try:
                pairs = _execute_in_savepoint(
                    active_session,
                    lambda ex, t=tbl_name, pk=tbl.primary_key, c=col_name: _fetch_table_pairs(
                        ex, schema, t, pk, c
                    ),
                )
                for rec_id, val in pairs:
                    issue = analyze_phone_number(
                        val,
                        table_name=tbl_name,
                        column_name=col_name,
                        record_id=rec_id,
                    )
                    if issue is not None:
                        dirty_phones.append(issue)
            except Exception as exc:  # noqa: BLE001
                err_code = classify_scan_error(exc)
                logger.error("Phone diagnostic scan failed on table %r (%s)", tbl_name, err_code)
                errors.append(f"phones.{tbl_name}: {err_code}")

        # 3. Manual-to-catalog matching (`manual_product_suggestions` & `invoice_items`)
        prod_tbl = meta.tables.get("products")
        if prod_tbl is not None and not prod_tbl.is_empty:
            catalog_rows: list[tuple[int, Any]] | None = None
            try:
                catalog_rows_raw = _execute_in_savepoint(
                    active_session,
                    lambda ex: ex.execute(
                        text(
                            f"SELECT id, name FROM {quote_ident(schema)}.{quote_ident('products')} "
                            "WHERE name IS NOT NULL ORDER BY id"
                        )
                    )
                    .mappings()
                    .all(),
                )
                catalog_rows = [(int(r["id"]), r["name"]) for r in catalog_rows_raw]
            except Exception as exc:  # noqa: BLE001
                err_code = classify_scan_error(exc)
                logger.error("Catalog query failed on 'products' (%s)", err_code)
                errors.append(f"catalog_match.products: {err_code}")

            if catalog_rows is not None:
                manual_inputs: list[tuple[str, int | str, Any]] = []
                manual_specs = (
                    (
                        "manual_product_suggestions",
                        "name",
                        "WHERE product_id IS NULL AND name IS NOT NULL ORDER BY id",
                    ),
                    (
                        "invoice_items",
                        "product_name",
                        "WHERE manual_product = TRUE AND product_id IS NULL AND product_name IS NOT NULL ORDER BY id",
                    ),
                )
                for src_tbl, name_col, where_sql in manual_specs:
                    src_meta = meta.tables.get(src_tbl)
                    if src_meta is None or src_meta.is_empty:
                        continue
                    try:
                        rows = _execute_in_savepoint(
                            active_session,
                            lambda ex, t=src_tbl, nc=name_col, w=where_sql: ex.execute(
                                text(
                                    f"SELECT id, {quote_ident(nc)} AS item_name "
                                    f"FROM {quote_ident(schema)}.{quote_ident(t)} {w}"
                                )
                            )
                            .mappings()
                            .all(),
                        )
                        manual_inputs.extend((src_tbl, int(r["id"]), r["item_name"]) for r in rows)
                    except Exception as exc:  # noqa: BLE001
                        err_code = classify_scan_error(exc)
                        logger.error(
                            "Manual catalog source query failed on %r (%s)", src_tbl, err_code
                        )
                        errors.append(f"catalog_match.{src_tbl}: {err_code}")

                if manual_inputs:
                    catalog_matches = match_manual_entries_to_catalog(
                        manual_inputs,
                        catalog_rows,
                        threshold=catalog_match_threshold,
                    )

        # 4. Cross-table ID orphan checks
        for child_tbl, child_col, parent_tbl, parent_col in orphan_checks:
            c_meta = meta.tables.get(child_tbl)
            p_meta = meta.tables.get(parent_tbl)
            if c_meta is None or p_meta is None or c_meta.is_empty:
                continue
            if not any(c.name == child_col for c in c_meta.columns):
                continue
            if not any(c.name == parent_col for c in p_meta.columns):
                continue
            try:
                found_orphans = _execute_in_savepoint(
                    active_session,
                    lambda ex, ct=child_tbl, cc=child_col, pk=c_meta.primary_key, pt=parent_tbl, pc=parent_col: _scan_orphan_relation(
                        ex, schema, ct, cc, pk, pt, pc
                    ),
                )
                orphans.extend(found_orphans)
            except Exception as exc:  # noqa: BLE001
                err_code = classify_scan_error(exc)
                logger.error("Orphan check failed on %r -> %r (%s)", child_tbl, parent_tbl, err_code)
                errors.append(f"orphan.{child_tbl}.{child_col}: {err_code}")

        dup_by_table, phone_by_code, phone_by_table, orphan_by_rel = _summarize_scan_counts(
            clusters, dirty_phones, orphans
        )

        return DuplicateScanReport(
            schema_name=schema,
            duplicate_threshold=duplicate_threshold,
            catalog_match_threshold=catalog_match_threshold,
            duplicate_clusters=clusters,
            dirty_phones=dirty_phones,
            manual_catalog_matches=catalog_matches,
            orphan_references=orphans,
            duplicate_counts_by_table=dup_by_table,
            dirty_phone_counts_by_code=phone_by_code,
            dirty_phone_counts_by_table=phone_by_table,
            orphan_counts_by_relation=orphan_by_rel,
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
        "Duplicate scan '%s': %d clusters, %d dirty phones, %d catalog matches, %d orphans",
        schema,
        len(report.duplicate_clusters),
        len(report.dirty_phones),
        len(report.manual_catalog_matches),
        len(report.orphan_references),
    )
    return report


def render_duplicates_markdown(report: DuplicateScanReport) -> str:
    """Render non-PII Markdown summary report for `DuplicateScanReport`."""
    dup_by_tbl, phone_by_code, phone_by_tbl, orphan_by_rel = _summarize_scan_counts(
        report.duplicate_clusters,
        report.dirty_phones,
        report.orphan_references,
    )
    dup_counts = report.duplicate_counts_by_table or dup_by_tbl
    phone_code_counts = report.dirty_phone_counts_by_code or phone_by_code
    phone_tbl_counts = report.dirty_phone_counts_by_table or phone_by_tbl
    orphan_counts = report.orphan_counts_by_relation or orphan_by_rel

    lines: list[str] = [
        f"# Duplicate, Dirty Identifier & Catalog Match Diagnostics (`{report.schema_name}`)",
        "",
        f"*Generated by `data_quality/rules/duplicates.py` on `{report.generated_at.isoformat()}` — cluster hashes, record IDs, and scores only, zero raw PII.*",
        "",
        "## Overview",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Schema | `{report.schema_name}` |",
        f"| Fuzzy Duplicate Threshold | {report.duplicate_threshold:.1f}% |",
        f"| Catalog Match Threshold | {report.catalog_match_threshold:.1f}% |",
        f"| Duplicate Clusters Detected | {len(report.duplicate_clusters):,} |",
        f"| Dirty Phone Identifiers Flagged | {len(report.dirty_phones):,} |",
        f"| Manual-to-Catalog Match Candidates | {len(report.manual_catalog_matches):,} |",
        f"| Cross-Table ID Orphans | {len(report.orphan_references):,} |",
        "",
        "## Duplicate Clusters by Table",
        "",
    ]

    if dup_counts:
        lines.extend(["| Table | Clusters |", "|---|---:|"])
        for tbl, cnt in sorted(dup_counts.items()):
            lines.append(f"| `{tbl}` | {cnt:,} |")
    else:
        lines.append("_No duplicate clusters detected._")

    lines.extend(["", "## Dirty Phone Summary", ""])
    if phone_code_counts:
        lines.extend(["| Issue Code | Count |", "|---|---:|"])
        for code, cnt in sorted(phone_code_counts.items()):
            lines.append(f"| `{code}` | {cnt:,} |")
        lines.extend(["", "| Table | Flagged Phones |", "|---|---:|"])
        for tbl, cnt in sorted(phone_tbl_counts.items()):
            lines.append(f"| `{tbl}` | {cnt:,} |")
    else:
        lines.append("_No dirty phone identifiers detected._")

    lines.extend(["", "## Manual-to-Catalog Candidate Matches", ""])
    if report.manual_catalog_matches:
        by_src = Counter(
            (m.source_table, m.match_rule, m.repair_tier)
            for m in report.manual_catalog_matches
        )
        lines.extend(["| Source Table | Match Rule | Candidates | Tier |", "|---|---|---:|---|"])
        for (src_tbl, rule, tier), cnt in sorted(by_src.items()):
            lines.append(f"| `{src_tbl}` | `{rule}` | {cnt:,} | `{tier}` |")
    else:
        lines.append("_No manual-to-catalog candidates detected._")

    lines.extend(["", "## Cross-Table ID Orphans", ""])
    if orphan_counts:
        lines.extend(["| Relation | Orphan Count |", "|---|---:|"])
        for rel, cnt in sorted(orphan_counts.items()):
            lines.append(f"| `{rel}` | {cnt:,} |")
    else:
        lines.append("_0 cross-table orphan IDs detected._")

    if report.errors:
        lines.extend(["", "## Scan Errors", ""])
        for err in report.errors:
            lines.append(f"- `{err}`")

    return "\n".join(lines).rstrip() + "\n"


def export_duplicate_artifacts(
    report: DuplicateScanReport | None = None,
    *,
    schema: str = "raw",
    duplicate_threshold: float = DEFAULT_DUPLICATE_THRESHOLD,
    catalog_match_threshold: float = DEFAULT_CATALOG_MATCH_THRESHOLD,
    json_path: Path | None = None,
    markdown_path: Path | None = None,
) -> tuple[DuplicateScanReport, Path, Path]:
    """Run duplicate diagnostics (if `report` not supplied) and write non-PII JSON + Markdown."""
    json_target, md_target = resolve_distinct_export_paths(
        json_path,
        markdown_path,
        DEFAULT_DUPLICATES_JSON_PATH,
        DEFAULT_DUPLICATES_MD_PATH,
    )
    resolved = (
        report
        if report is not None
        else scan_schema_duplicates(
            schema=schema,
            duplicate_threshold=duplicate_threshold,
            catalog_match_threshold=catalog_match_threshold,
        )
    )
    atomic_write_text(json_target, resolved.model_dump_json(indent=2))
    atomic_write_text(md_target, render_duplicates_markdown(resolved))
    logger.info("Wrote duplicate diagnostics -> %s, %s", json_target, md_target)
    return resolved, json_target, md_target


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run non-mutating duplicate, dirty phone, catalog match, and orphan checks."
    )
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema to inspect (default: raw)")
    parser.add_argument("--threshold", type=float, default=DEFAULT_DUPLICATE_THRESHOLD)
    parser.add_argument("--catalog-threshold", type=float, default=DEFAULT_CATALOG_MATCH_THRESHOLD)
    parser.add_argument("--json-out", type=Path, default=None, help="Output JSON report path")
    parser.add_argument("--md-out", type=Path, default=None, help="Output Markdown report path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint validating schema and export destinations cleanly."""
    setup_logging()
    args = _parse_args(argv)
    try:
        validate_schema_name(args.schema)
        rep, j_out, m_out = export_duplicate_artifacts(
            schema=args.schema,
            duplicate_threshold=args.threshold,
            catalog_match_threshold=args.catalog_threshold,
            json_path=args.json_out,
            markdown_path=args.md_out,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    print(
        f"Duplicate scan '{rep.schema_name}': {len(rep.duplicate_clusters)} clusters, "
        f"{len(rep.dirty_phones)} dirty phones, {len(rep.manual_catalog_matches)} catalog matches, "
        f"{len(rep.orphan_references)} orphans -> {j_out}, {m_out}"
    )
    if rep.errors:
        print(
            f"Error: Duplicate scan completed with {len(rep.errors)} partial failure(s): "
            f"{'; '.join(rep.errors)}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
