# data_quality/review_queue.py
"""
P3-T05: Financial Discrepancy Flagging & Human Review Queue (`dq_audit` schema).

Captures Phase 2/3 financial discrepancies, duplicate clusters, Tier-2 AI
suggestions, and unresolved Tier-3 records into three auditable `dq_audit`
tables without ever mutating `raw` or storing raw PII:

- `dq_audit.financial_discrepancies`: computed vs stored monetary values,
  variances, severity, and `OPEN` / `EXPLAINED` / `RESOLVED` lifecycle.
- `dq_audit.duplicate_clusters`: stable membership-keyed clusters, similarity
  scores, non-PII AI advisory metadata, and review status.
- `dq_audit.review_queue`: unified Tier-2/Tier-3 human review queue linking
  AI suggestions, financial discrepancies, duplicate clusters, and Tier-3 rows
  with validated state transitions, reviewer attribution, rationale, and timestamps.

Immutability & Concurrency Guarantees:
- Once a discrepancy, duplicate cluster, or review queue entry leaves `OPEN` /
  `PENDING`, its reviewed evidence is never mutated in place; changed evidence on
  a subsequent scan creates a new version (`:v2`, `:v3`, ...) instead.
- All audit writes follow one canonical lock order
  (`financial_discrepancies` -> `duplicate_clusters` -> `review_queue`) inside a
  single transaction/savepoint.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.repairer import ensure_dq_audit_schema
from data_quality.rules._utils import (
    classify_scan_error,
    execute_in_savepoint,
    extract_record_id,
    quote_ident,
    resolve_row_key_columns,
)
from data_quality.rules.completeness import scan_schema_completeness
from data_quality.rules.duplicates import scan_schema_duplicates
from data_quality.rules.referential import scan_schema_referential
from db.connection import get_session
from db.inspector import SchemaMetadata, inspect_schema
from db.io import atomic_write_text
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

ReviewStatus = Literal["PENDING", "APPROVED", "REJECTED", "DEFERRED"]
DiscrepancyStatus = Literal["OPEN", "EXPLAINED", "RESOLVED"]
ReviewItemType = Literal[
    "AI_SUGGESTION",
    "FINANCIAL_DISCREPANCY",
    "DUPLICATE_CLUSTER",
    "TIER3_RECORD",
]
SeverityLevel = Literal["HIGH", "MEDIUM", "LOW"]
ReviewTier = Literal["Tier 2 AI-Assist", "Tier 3 Human"]

VALID_REVIEW_STATUSES: frozenset[str] = frozenset({"PENDING", "APPROVED", "REJECTED", "DEFERRED"})
VALID_DISCREPANCY_STATUSES: frozenset[str] = frozenset({"OPEN", "EXPLAINED", "RESOLVED"})
VALID_ITEM_TYPES: frozenset[str] = frozenset(
    {"AI_SUGGESTION", "FINANCIAL_DISCREPANCY", "DUPLICATE_CLUSTER", "TIER3_RECORD"}
)

# Strict state machines: terminal outcomes (APPROVED/REJECTED, RESOLVED) reject further edits
VALID_REVIEW_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"APPROVED", "REJECTED", "DEFERRED"}),
    "DEFERRED": frozenset({"APPROVED", "REJECTED", "PENDING"}),
    "APPROVED": frozenset(),
    "REJECTED": frozenset(),
}

VALID_DISCREPANCY_TRANSITIONS: dict[str, frozenset[str]] = {
    "OPEN": frozenset({"EXPLAINED", "RESOLVED"}),
    "EXPLAINED": frozenset({"RESOLVED"}),
    "RESOLVED": frozenset(),
}

DEFAULT_QUEUE_SUMMARY_PATH = PROJECT_ROOT / "reports" / "review_queue_summary.json"
DEFAULT_EXPORT_PATH = PROJECT_ROOT / "reports" / "review_decisions_export.json"


class IncompleteScanError(RuntimeError):
    """Raised when a standalone discrepancy or duplicate scan encounters probe errors."""

    def __init__(self, message: str, *, errors: list[str]) -> None:
        super().__init__(message)
        self.errors = errors


# ---------------------------------------------------------------------------
# Idempotent DDL for `dq_audit` Review Tables
# ---------------------------------------------------------------------------
REVIEW_QUEUE_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS dq_audit.financial_discrepancies (
        id BIGSERIAL PRIMARY KEY,
        discrepancy_key TEXT NOT NULL UNIQUE,
        base_key TEXT,
        source_schema TEXT NOT NULL,
        table_name TEXT NOT NULL,
        record_pk TEXT NOT NULL,
        check_code TEXT NOT NULL,
        computed_value NUMERIC(18, 4),
        stored_value NUMERIC(18, 4),
        variance NUMERIC(18, 4) NOT NULL DEFAULT 0,
        severity TEXT NOT NULL CHECK (severity IN ('HIGH', 'MEDIUM', 'LOW')),
        status TEXT NOT NULL DEFAULT 'OPEN'
            CHECK (status IN ('OPEN', 'EXPLAINED', 'RESOLVED')),
        diagnostic_summary TEXT NOT NULL,
        resolution_note TEXT,
        resolved_by TEXT,
        resolved_at TIMESTAMPTZ,
        detected_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "ALTER TABLE dq_audit.financial_discrepancies ADD COLUMN IF NOT EXISTS base_key TEXT",
    "UPDATE dq_audit.financial_discrepancies SET base_key = regexp_replace(discrepancy_key, concat(chr(58), 'v[0-9]+$'), '') WHERE base_key IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_fin_disc_base_key ON dq_audit.financial_discrepancies(base_key)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_fin_disc_status ON dq_audit.financial_discrepancies(status)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_fin_disc_schema_code ON dq_audit.financial_discrepancies(source_schema, check_code)",
    """
    CREATE TABLE IF NOT EXISTS dq_audit.duplicate_clusters (
        id BIGSERIAL PRIMARY KEY,
        cluster_key TEXT NOT NULL UNIQUE,
        base_key TEXT,
        source_schema TEXT NOT NULL,
        table_name TEXT NOT NULL,
        column_name TEXT NOT NULL,
        member_pks JSONB NOT NULL,
        member_count INTEGER NOT NULL CHECK (member_count >= 2),
        similarity_score NUMERIC(6, 2) NOT NULL,
        match_rule TEXT NOT NULL,
        canonical_key_hash TEXT NOT NULL,
        ai_suggestion_id BIGINT REFERENCES dq_audit.ai_suggestions(id),
        ai_suggestion_json JSONB,
        review_status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (review_status IN ('PENDING', 'APPROVED', 'REJECTED', 'DEFERRED')),
        reviewed_by TEXT,
        review_rationale TEXT,
        reviewed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "ALTER TABLE dq_audit.duplicate_clusters ADD COLUMN IF NOT EXISTS base_key TEXT",
    "UPDATE dq_audit.duplicate_clusters SET base_key = regexp_replace(cluster_key, concat(chr(58), 'v[0-9]+$'), '') WHERE base_key IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_dup_clusters_base_key ON dq_audit.duplicate_clusters(base_key)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_dup_clusters_status ON dq_audit.duplicate_clusters(review_status)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_dup_clusters_table ON dq_audit.duplicate_clusters(source_schema, table_name)",
    """
    CREATE TABLE IF NOT EXISTS dq_audit.review_queue (
        id BIGSERIAL PRIMARY KEY,
        queue_key TEXT NOT NULL UNIQUE,
        base_key TEXT,
        item_type TEXT NOT NULL
            CHECK (item_type IN ('AI_SUGGESTION', 'FINANCIAL_DISCREPANCY', 'DUPLICATE_CLUSTER', 'TIER3_RECORD')),
        tier TEXT NOT NULL CHECK (tier IN ('Tier 2 AI-Assist', 'Tier 3 Human')),
        source_schema TEXT NOT NULL,
        table_name TEXT,
        record_pk TEXT,
        issue_code TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT 'MEDIUM' CHECK (severity IN ('HIGH', 'MEDIUM', 'LOW')),
        summary TEXT NOT NULL,
        payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
        ai_suggestion_id BIGINT REFERENCES dq_audit.ai_suggestions(id),
        financial_discrepancy_id BIGINT REFERENCES dq_audit.financial_discrepancies(id),
        duplicate_cluster_id BIGINT REFERENCES dq_audit.duplicate_clusters(id),
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'DEFERRED')),
        reviewed_by TEXT,
        rationale TEXT,
        reviewed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "ALTER TABLE dq_audit.review_queue ADD COLUMN IF NOT EXISTS base_key TEXT",
    "UPDATE dq_audit.review_queue SET base_key = regexp_replace(queue_key, concat(chr(58), 'v[0-9]+$'), '') WHERE base_key IS NULL",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_review_queue_base_key ON dq_audit.review_queue(base_key)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_review_queue_status ON dq_audit.review_queue(status)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_review_queue_type_tier ON dq_audit.review_queue(item_type, tier)",
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_review_queue_schema ON dq_audit.review_queue(source_schema)",
)


def ensure_review_queue_schema(session: Session) -> None:
    """Create `dq_audit` base tables and the three P3-T05 review tables idempotently."""
    ensure_dq_audit_schema(session)
    for stmt in REVIEW_QUEUE_DDL:
        session.execute(text(stmt))
    session.flush()


# ---------------------------------------------------------------------------
# Typed Output Models
# ---------------------------------------------------------------------------
class FinancialDiscrepancyRecord(BaseModel):
    """Persisted financial variance or range invariant finding."""

    id: int | None = None
    discrepancy_key: str
    source_schema: str
    table_name: str
    record_pk: str
    check_code: str
    computed_value: Decimal | None = None
    stored_value: Decimal | None = None
    variance: Decimal = Decimal(0)
    severity: SeverityLevel
    status: DiscrepancyStatus = "OPEN"
    diagnostic_summary: str
    resolution_note: str | None = None
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    detected_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class DuplicateClusterRecord(BaseModel):
    """Persisted candidate duplicate cluster linked to optional AI suggestion."""

    id: int | None = None
    cluster_key: str
    source_schema: str
    table_name: str
    column_name: str
    member_pks: list[int | str]
    member_count: int
    similarity_score: float
    match_rule: str
    canonical_key_hash: str
    ai_suggestion_id: int | None = None
    ai_suggestion_json: dict[str, Any] | None = None
    review_status: ReviewStatus = "PENDING"
    reviewed_by: str | None = None
    review_rationale: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ReviewQueueItem(BaseModel):
    """Single item in the Tier-2/Tier-3 human review queue."""

    id: int
    queue_key: str
    item_type: ReviewItemType
    tier: ReviewTier
    source_schema: str
    table_name: str | None = None
    record_pk: str | None = None
    issue_code: str
    severity: SeverityLevel = "MEDIUM"
    summary: str
    payload_json: dict[str, Any] = Field(default_factory=dict)
    ai_suggestion_id: int | None = None
    financial_discrepancy_id: int | None = None
    duplicate_cluster_id: int | None = None
    status: ReviewStatus = "PENDING"
    reviewed_by: str | None = None
    rationale: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    evidence_revision: str = ""


class ReviewQueueSummary(BaseModel):
    """Aggregate summary returned by `populate_review_queue`."""

    source_schema: str
    financial_discrepancies_total: int = 0
    arithmetic_discrepancies_count: int = 0
    cancelled_payment_count: int = 0
    treasury_anomalies_count: int = 0
    range_violations_count: int = 0
    duplicate_clusters_total: int = 0
    ai_suggestions_queued: int = 0
    tier3_records_queued: int = 0
    review_queue_total: int = 0
    counts_by_status: dict[str, int] = Field(default_factory=dict)
    counts_by_item_type: dict[str, int] = Field(default_factory=dict)
    counts_by_tier: dict[str, int] = Field(default_factory=dict)
    financial_counts_by_code: dict[str, int] = Field(default_factory=dict)
    scan_errors: list[str] = Field(default_factory=list)


class DecisionImportResult(BaseModel):
    """Summary of JSON decision import into `dq_audit.review_queue`."""

    total_entries: int = 0
    applied: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Internal Helpers (Validation, Snapshot Reads, Stable Keys & Conversions)
# ---------------------------------------------------------------------------
def _to_dec(val: Any) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def _quant4(val: Decimal | None) -> Decimal | None:
    return val.quantize(Decimal("0.0001")) if val is not None else None


def _validate_reviewer(name: Any) -> str:
    if not isinstance(name, str) or "\x00" in name or not name.strip():
        raise ValueError("Reviewer/resolver identifier must be a non-empty string without NUL bytes.")
    return name.strip()


def _validate_optional_text(text_val: Any, field_name: str) -> str | None:
    if text_val is None:
        return None
    if not isinstance(text_val, str):
        raise TypeError(f"{field_name} must be a string or None, got {type(text_val).__name__}.")
    if "\x00" in text_val:
        raise ValueError(f"{field_name} cannot contain NUL characters.")
    cleaned = text_val.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be blank whitespace when provided.")
    return cleaned


def _compute_evidence_revision(issue_code: str, payload_json: dict[str, Any]) -> str:
    """Compute a deterministic digest of the reviewable evidence for stale-import detection."""
    canonical = json.dumps(
        {"issue_code": issue_code, "payload_json": payload_json},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _stable_cluster_membership_key(
    schema: str,
    table_name: str,
    column_name: str,
    member_pks: list[int | str],
) -> str:
    """Compute a membership-bound deterministic cluster key independent of scan component order."""
    canonical_members = sorted(str(pk) for pk in member_pks)
    digest = hashlib.sha256(
        json.dumps([table_name, column_name, canonical_members], ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]
    return f"{schema}:{table_name}:{column_name}:{digest}"


def validate_review_transition(current_status: str, new_status: str) -> ReviewStatus:
    """Validate and return `new_status` or raise `ValueError` on invalid transition."""
    if new_status not in VALID_REVIEW_STATUSES:
        raise ValueError(
            f"Unsupported review status {new_status!r}; expected one of {sorted(VALID_REVIEW_STATUSES)}."
        )
    allowed = VALID_REVIEW_TRANSITIONS.get(current_status, frozenset())
    if new_status not in allowed:
        raise ValueError(
            f"Invalid review transition: {current_status!r} -> {new_status!r} "
            f"(allowed: {sorted(allowed)})."
        )
    return new_status  # type: ignore[return-value]


def validate_discrepancy_transition(current_status: str, new_status: str) -> DiscrepancyStatus:
    """Validate financial discrepancy status transition (`OPEN` -> `EXPLAINED` -> `RESOLVED`)."""
    if new_status not in VALID_DISCREPANCY_STATUSES:
        raise ValueError(
            f"Unsupported discrepancy status {new_status!r}; expected one of {sorted(VALID_DISCREPANCY_STATUSES)}."
        )
    allowed = VALID_DISCREPANCY_TRANSITIONS.get(current_status, frozenset())
    if new_status not in allowed:
        raise ValueError(
            f"Invalid discrepancy transition: {current_status!r} -> {new_status!r} "
            f"(allowed: {sorted(allowed)})."
        )
    return new_status  # type: ignore[return-value]


def _scan_cancelled_payments_once(
    session: Session,
    schema: str,
    meta: SchemaMetadata,
    tolerance: float,
    errors: list[str],
) -> list[tuple[int, Decimal]]:
    """Detect and capture `paid_amount` for `CANCELLED_WITH_POSITIVE_PAYMENT` in one query."""
    inv_meta = meta.tables.get("invoices")
    if inv_meta is None:
        return []
    cols = {c.name for c in inv_meta.columns}
    if not {"id", "status", "paid_amount"} <= cols:
        return []
    q_schema = quote_ident(schema)
    try:
        rows = execute_in_savepoint(
            session,
            lambda ex: ex.execute(
                text(
                    f"SELECT id, paid_amount FROM {q_schema}.invoices "
                    "WHERE UPPER(TRIM(COALESCE(status::text, ''))) = 'CANCELLED' "
                    "AND paid_amount IS NOT NULL AND paid_amount > :tol ORDER BY id"
                ),
                {"tol": Decimal(str(tolerance))},
            )
            .mappings()
            .all(),
        )
    except Exception as exc:  # noqa: BLE001
        code = classify_scan_error(exc)
        logger.error("Cancelled positive payment probe failed on %r (%s)", schema, code)
        errors.append(f"cancelled_payments.{schema}: {code}")
        return []
    return [(int(r["id"]), Decimal(str(r["paid_amount"])).quantize(Decimal("0.0001"))) for r in rows]


def _scan_sale_below_cost_once(
    session: Session,
    schema: str,
    meta: SchemaMetadata,
    table_name: str,
    sale_col: str,
    cost_col: str,
    errors: list[str],
) -> list[tuple[str, Decimal, Decimal]]:
    """Detect and capture `(record_pk, sale_val, cost_val)` for `SALE_BELOW_COST` in one query."""
    t_meta = meta.tables.get(table_name)
    if t_meta is None:
        return []
    cols = {c.name for c in t_meta.columns}
    if not {sale_col, cost_col} <= cols:
        return []
    pk_cols = resolve_row_key_columns(t_meta)
    pk_select = ", ".join(quote_ident(c) for c in pk_cols)
    select_head = f"{pk_select}, " if pk_cols else ""
    order_sql = f" ORDER BY {', '.join(quote_ident(c) for c in pk_cols)}" if pk_cols else ""
    q_schema = quote_ident(schema)
    q_tbl = quote_ident(table_name)
    q_sale = quote_ident(sale_col)
    q_cost = quote_ident(cost_col)
    try:
        rows = execute_in_savepoint(
            session,
            lambda ex: ex.execute(
                text(
                    f"SELECT {select_head}{q_sale} AS sale_val, {q_cost} AS cost_val "
                    f"FROM {q_schema}.{q_tbl} "
                    f"WHERE {q_sale} IS NOT NULL AND {q_cost} IS NOT NULL AND {q_sale} < {q_cost}{order_sql}"
                )
            )
            .mappings()
            .all(),
        )
    except Exception as exc:  # noqa: BLE001
        code = classify_scan_error(exc)
        logger.error("Sale-below-cost probe failed on %r.%r (%s)", schema, table_name, code)
        errors.append(f"sale_below_cost.{table_name}: {code}")
        return []

    results: list[tuple[str, Decimal, Decimal]] = []
    for idx, r in enumerate(rows, start=1):
        pk_str = str(extract_record_id(r, pk_cols, idx))
        sale_dec = Decimal(str(r["sale_val"])).quantize(Decimal("0.0001"))
        cost_dec = Decimal(str(r["cost_val"])).quantize(Decimal("0.0001"))
        results.append((pk_str, sale_dec, cost_dec))
    return results


def _row_to_discrepancy(row: Any) -> FinancialDiscrepancyRecord:
    return FinancialDiscrepancyRecord(
        id=int(row["id"]),
        discrepancy_key=str(row["discrepancy_key"]),
        source_schema=str(row["source_schema"]),
        table_name=str(row["table_name"]),
        record_pk=str(row["record_pk"]),
        check_code=str(row["check_code"]),
        computed_value=_to_dec(row["computed_value"]),
        stored_value=_to_dec(row["stored_value"]),
        variance=_to_dec(row["variance"]) or Decimal(0),
        severity=row["severity"],
        status=row["status"],
        diagnostic_summary=str(row["diagnostic_summary"]),
        resolution_note=row["resolution_note"],
        resolved_by=row["resolved_by"],
        resolved_at=row["resolved_at"],
        detected_at=row["detected_at"],
    )


def _row_to_cluster(row: Any) -> DuplicateClusterRecord:
    members = row["member_pks"] if isinstance(row["member_pks"], list) else json.loads(row["member_pks"])
    ai_json = row["ai_suggestion_json"]
    if isinstance(ai_json, str):
        ai_json = json.loads(ai_json)
    return DuplicateClusterRecord(
        id=int(row["id"]),
        cluster_key=str(row["cluster_key"]),
        source_schema=str(row["source_schema"]),
        table_name=str(row["table_name"]),
        column_name=str(row["column_name"]),
        member_pks=members,
        member_count=int(row["member_count"]),
        similarity_score=float(row["similarity_score"]),
        match_rule=str(row["match_rule"]),
        canonical_key_hash=str(row["canonical_key_hash"]),
        ai_suggestion_id=int(row["ai_suggestion_id"]) if row["ai_suggestion_id"] is not None else None,
        ai_suggestion_json=ai_json,
        review_status=row["review_status"],
        reviewed_by=row["reviewed_by"],
        review_rationale=row["review_rationale"],
        reviewed_at=row["reviewed_at"],
        created_at=row["created_at"],
    )


def _row_to_queue_item(row: Any) -> ReviewQueueItem:
    payload = row["payload_json"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    payload_dict = payload or {}
    issue_code = str(row["issue_code"])
    return ReviewQueueItem(
        id=int(row["id"]),
        queue_key=str(row["queue_key"]),
        item_type=row["item_type"],
        tier=row["tier"],
        source_schema=str(row["source_schema"]),
        table_name=row["table_name"],
        record_pk=row["record_pk"],
        issue_code=issue_code,
        severity=row["severity"],
        summary=str(row["summary"]),
        payload_json=payload_dict,
        ai_suggestion_id=int(row["ai_suggestion_id"]) if row["ai_suggestion_id"] is not None else None,
        financial_discrepancy_id=(
            int(row["financial_discrepancy_id"]) if row["financial_discrepancy_id"] is not None else None
        ),
        duplicate_cluster_id=(
            int(row["duplicate_cluster_id"]) if row["duplicate_cluster_id"] is not None else None
        ),
        status=row["status"],
        reviewed_by=row["reviewed_by"],
        rationale=row["rationale"],
        reviewed_at=row["reviewed_at"],
        created_at=row["created_at"],
        evidence_revision=_compute_evidence_revision(issue_code, payload_dict),
    )


def _sanitize_ai_payload(suggestion_json: Any, table_hint: str | None = None) -> dict[str, Any]:
    """Build non-PII JSON payload from an `ai_suggestions` row."""
    parsed = suggestion_json if isinstance(suggestion_json, dict) else {}
    out: dict[str, Any] = {}
    for key in ("status", "validator_reason", "cluster_hash", "category", "confidence", "matched_candidate"):
        if key in parsed and parsed[key] is not None:
            out[key] = parsed[key]
    if "groups" in parsed and isinstance(parsed["groups"], list):
        out["group_count"] = len(parsed["groups"])
        if table_hint != "customers":
            out["groups"] = [
                {
                    "canonical": g.get("canonical"),
                    "member_count": len(g.get("members", [])),
                    "confidence": g.get("confidence"),
                }
                for g in parsed["groups"]
                if isinstance(g, dict)
            ]
    return out


# ---------------------------------------------------------------------------
# ReviewQueueManager
# ---------------------------------------------------------------------------
class ReviewQueueManager:
    """
    Transactional manager for financial discrepancy flagging, duplicate cluster
    capture, and Tier-2/Tier-3 human review decisions in `dq_audit`.
    """

    def __init__(
        self,
        session: Session | None = None,
        *,
        ensure_schema: bool = True,
    ) -> None:
        self._external_session = session
        self._ensure_schema = ensure_schema

    @contextmanager
    def _session_scope(self, *, repeatable_read: bool = False) -> Generator[Session, None, None]:
        def _maybe_init(sess: Session) -> None:
            if not self._ensure_schema:
                return
            has_col = sess.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema = 'dq_audit' AND table_name = 'review_queue' AND column_name = 'base_key'"
                )
            ).scalar()
            if has_col is None:
                ensure_review_queue_schema(sess)

        if self._external_session is not None:
            _maybe_init(self._external_session)
            yield self._external_session
        else:
            with get_session() as admin_session:
                if repeatable_read:
                    begin_repeatable_read_sync(admin_session)
                _maybe_init(admin_session)
                yield admin_session

    def _persist_versioned_discrepancy(
        self,
        session: Session,
        *,
        base_key: str,
        source_schema: str,
        table_name: str,
        record_pk: str,
        check_code: str,
        computed_value: Decimal | None,
        stored_value: Decimal | None,
        variance: Decimal,
        severity: SeverityLevel,
        diagnostic_summary: str,
    ) -> tuple[int, str]:
        """
        Persist a financial discrepancy while preserving reviewed evidence immutably.

        - `OPEN` row: updates values in place.
        - `EXPLAINED` / `RESOLVED` row with identical evidence: preserves row unchanged.
        - `EXPLAINED` / `RESOLVED` row with changed evidence: inserts a new version
          (`{base_key}:v2`, ...) with `OPEN` status.
        """
        existing = (
            session.execute(
                text(
                    "SELECT id, discrepancy_key, computed_value, stored_value, variance, status, resolved_at "
                    "FROM dq_audit.financial_discrepancies "
                    "WHERE base_key = :base_key "
                    "ORDER BY id DESC FOR UPDATE"
                ),
                {"base_key": base_key},
            )
            .mappings()
            .all()
        )
        new_comp = _quant4(computed_value)
        new_stor = _quant4(stored_value)
        new_var = variance.quantize(Decimal("0.0001"))

        if not existing:
            disc_key = base_key
            row_id = session.execute(
                text(
                    "INSERT INTO dq_audit.financial_discrepancies ("
                    "  discrepancy_key, base_key, source_schema, table_name, record_pk, check_code, "
                    "  computed_value, stored_value, variance, severity, status, diagnostic_summary"
                    ") VALUES ("
                    "  :discrepancy_key, :base_key, :source_schema, :table_name, :record_pk, :check_code, "
                    "  :computed_value, :stored_value, :variance, :severity, 'OPEN', :diagnostic_summary"
                    ") RETURNING id"
                ),
                {
                    "discrepancy_key": disc_key,
                    "base_key": base_key,
                    "source_schema": source_schema,
                    "table_name": table_name,
                    "record_pk": record_pk,
                    "check_code": check_code,
                    "computed_value": new_comp,
                    "stored_value": new_stor,
                    "variance": new_var,
                    "severity": severity,
                    "diagnostic_summary": diagnostic_summary,
                },
            ).scalar_one()
            return int(row_id), disc_key

        latest = existing[0]
        latest_id = int(latest["id"])
        latest_key = str(latest["discrepancy_key"])

        has_reviewed_queue = (
            session.execute(
                text(
                    "SELECT 1 FROM dq_audit.review_queue "
                    "WHERE financial_discrepancy_id = :fid "
                    "AND (status <> 'PENDING' OR reviewed_at IS NOT NULL) LIMIT 1"
                ),
                {"fid": latest_id},
            ).scalar()
            is not None
        )

        if latest["status"] == "OPEN" and latest["resolved_at"] is None and not has_reviewed_queue:
            session.execute(
                text(
                    "UPDATE dq_audit.financial_discrepancies "
                    "SET computed_value = :computed_value, stored_value = :stored_value, "
                    "    variance = :variance, severity = :severity, "
                    "    diagnostic_summary = :diagnostic_summary "
                    "WHERE id = :id"
                ),
                {
                    "id": latest_id,
                    "computed_value": new_comp,
                    "stored_value": new_stor,
                    "variance": new_var,
                    "severity": severity,
                    "diagnostic_summary": diagnostic_summary,
                },
            )
            return latest_id, latest_key

        old_comp = _quant4(_to_dec(latest["computed_value"]))
        old_stor = _quant4(_to_dec(latest["stored_value"]))
        old_var = _quant4(_to_dec(latest["variance"]))
        if old_comp == new_comp and old_stor == new_stor and old_var == new_var:
            return latest_id, latest_key

        next_key = f"{base_key}:v{len(existing) + 1}"
        new_id = session.execute(
            text(
                "INSERT INTO dq_audit.financial_discrepancies ("
                "  discrepancy_key, base_key, source_schema, table_name, record_pk, check_code, "
                "  computed_value, stored_value, variance, severity, status, diagnostic_summary"
                ") VALUES ("
                "  :discrepancy_key, :base_key, :source_schema, :table_name, :record_pk, :check_code, "
                "  :computed_value, :stored_value, :variance, :severity, 'OPEN', :diagnostic_summary"
                ") RETURNING id"
            ),
            {
                "discrepancy_key": next_key,
                "base_key": base_key,
                "source_schema": source_schema,
                "table_name": table_name,
                "record_pk": record_pk,
                "check_code": check_code,
                "computed_value": new_comp,
                "stored_value": new_stor,
                "variance": new_var,
                "severity": severity,
                "diagnostic_summary": diagnostic_summary,
            },
        ).scalar_one()
        return int(new_id), next_key

    def _extract_and_persist_financial(
        self,
        session: Session,
        *,
        source_schema: str,
        tolerance: float,
    ) -> tuple[list[FinancialDiscrepancyRecord], dict[str, int], list[str]]:
        schema = validate_schema_name(source_schema)
        meta = inspect_schema(schema=schema, session=session)
        ref_report = scan_schema_referential(schema=schema, tolerance=tolerance, session=session)
        comp_report = scan_schema_completeness(schema=schema, session=session)
        scan_errors: list[str] = [*ref_report.errors, *comp_report.errors]

        # Deduplicate uniformly by `(table_name, record_pk, check_code)`.
        staged: dict[tuple[str, str, str], dict[str, Any]] = {}

        # 1. Invoice / item / payment arithmetic discrepancies
        for arith in ref_report.arithmetic_discrepancies:
            is_item = arith.invoice_item_id is not None
            tbl = "invoice_items" if is_item else "invoices"
            pk = str(arith.invoice_item_id if is_item else arith.invoice_id)
            staged[(tbl, pk, arith.check_code)] = {
                "table_name": tbl,
                "record_pk": pk,
                "check_code": arith.check_code,
                "computed_value": Decimal(str(arith.expected_value)).quantize(Decimal("0.0001")),
                "stored_value": Decimal(str(arith.actual_value)).quantize(Decimal("0.0001")),
                "variance": Decimal(str(arith.variance)).quantize(Decimal("0.0001")),
                "severity": arith.severity,
                "diagnostic_summary": arith.diagnostic_summary,
            }

        # 2. Cancelled invoices retaining positive paid_amount (single-query detection + value capture)
        cancelled_paid = _scan_cancelled_payments_once(session, schema, meta, tolerance, scan_errors)
        for inv_id, paid_dec in cancelled_paid:
            pk = str(inv_id)
            staged[("invoices", pk, "CANCELLED_WITH_POSITIVE_PAYMENT")] = {
                "table_name": "invoices",
                "record_pk": pk,
                "check_code": "CANCELLED_WITH_POSITIVE_PAYMENT",
                "computed_value": Decimal("0.0000"),
                "stored_value": paid_dec,
                "variance": paid_dec,
                "severity": "HIGH",
                "diagnostic_summary": f"invoices#{inv_id} is CANCELLED yet still retains paid_amount={paid_dec:.2f}",
            }

        # 3. Treasury & monetary anomalies (<= 0)
        for tr in ref_report.treasury_amount_anomalies:
            pk = str(tr.record_id)
            amt_dec = Decimal(str(tr.amount)).quantize(Decimal("0.0001"))
            staged[(tr.table_name, pk, tr.issue_code)] = {
                "table_name": tr.table_name,
                "record_pk": pk,
                "check_code": tr.issue_code,
                "computed_value": Decimal("0.0000"),
                "stored_value": amt_dec,
                "variance": amt_dec,
                "severity": tr.severity,
                "diagnostic_summary": tr.diagnostic_summary,
            }

        # 4. SALE_BELOW_COST (single-query detection + paired sale/cost capture)
        for tbl_name, sale_col, cost_col in (
            ("products", "sale_price", "cost_price"),
            ("invoice_items", "unit_sale_price", "unit_cost_price"),
        ):
            for pk_str, sale_dec, cost_dec in _scan_sale_below_cost_once(
                session, schema, meta, tbl_name, sale_col, cost_col, scan_errors
            ):
                staged[(tbl_name, pk_str, "SALE_BELOW_COST")] = {
                    "table_name": tbl_name,
                    "record_pk": pk_str,
                    "check_code": "SALE_BELOW_COST",
                    "computed_value": cost_dec,
                    "stored_value": sale_dec,
                    "variance": (sale_dec - cost_dec).quantize(Decimal("0.0001")),
                    "severity": "MEDIUM",
                    "diagnostic_summary": (
                        f"{tbl_name}#{pk_str}.{sale_col}={sale_dec:.2f} violates {sale_col} >= {cost_col}"
                    ),
                }

        # 5. Remaining numeric range violations (`NEGATIVE_COST_PRICE`, `NEGATIVE_SALE_PRICE`, etc.)
        for rv in comp_report.range_violations:
            if rv.issue_code == "SALE_BELOW_COST":
                continue
            pk = str(rv.record_id)
            key = (rv.table_name, pk, rv.issue_code)
            if key in staged:
                continue
            stored_dec = Decimal(str(rv.observed_value)).quantize(Decimal("0.0001"))
            staged[key] = {
                "table_name": rv.table_name,
                "record_pk": pk,
                "check_code": rv.issue_code,
                "computed_value": Decimal("0.0000"),
                "stored_value": stored_dec,
                "variance": stored_dec,
                "severity": rv.severity,
                "diagnostic_summary": rv.diagnostic_summary,
            }

        active_ids: list[int] = []
        for (tbl, pk, code), payload in sorted(staged.items()):
            base_key = f"{schema}:{tbl}:{pk}:{code}"
            disc_id, _ = self._persist_versioned_discrepancy(
                session,
                base_key=base_key,
                source_schema=schema,
                table_name=tbl,
                record_pk=pk,
                check_code=code,
                computed_value=payload["computed_value"],
                stored_value=payload["stored_value"],
                variance=payload["variance"],
                severity=payload["severity"],
                diagnostic_summary=payload["diagnostic_summary"],
            )
            active_ids.append(disc_id)
        session.flush()

        if not active_ids:
            records: list[FinancialDiscrepancyRecord] = []
        else:
            rows = (
                session.execute(
                    text(
                        "SELECT * FROM dq_audit.financial_discrepancies "
                        "WHERE id = ANY(:ids) ORDER BY id"
                    ),
                    {"ids": active_ids},
                )
                .mappings()
                .all()
            )
            records = [_row_to_discrepancy(r) for r in rows]

        metrics = {
            "arithmetic": len(ref_report.arithmetic_discrepancies),
            "cancelled_payment": len(cancelled_paid),
            "treasury": len(ref_report.treasury_amount_anomalies),
            "range_violations": len(comp_report.range_violations),
        }
        return records, metrics, scan_errors

    @log_execution("data_quality.review_queue")
    def flag_financial_discrepancies(
        self,
        source_schema: str = "staging",
        *,
        tolerance: float = 0.01,
    ) -> list[FinancialDiscrepancyRecord]:
        """
        Scan `source_schema` and persist financial discrepancies to `dq_audit.financial_discrepancies`.
        Raises `IncompleteScanError` if any underlying probe fails so errors are never masked as clean.
        """
        with (
            self._session_scope(repeatable_read=True) as session,
            session.begin_nested() if self._external_session is not None else nullcontext(),
        ):
            records, _, scan_errors = self._extract_and_persist_financial(
                session, source_schema=source_schema, tolerance=tolerance
            )
            if scan_errors:
                raise IncompleteScanError(
                    f"Financial discrepancy scan failed on {source_schema!r}: {'; '.join(scan_errors)}",
                    errors=scan_errors,
                )
            return records

    def _capture_duplicate_clusters_in_session(
        self,
        session: Session,
        *,
        source_schema: str,
        threshold: float,
    ) -> tuple[list[DuplicateClusterRecord], list[str]]:
        schema = validate_schema_name(source_schema)
        dup_report = scan_schema_duplicates(
            session=session, schema=schema, duplicate_threshold=threshold
        )

        ai_rows = (
            session.execute(
                text(
                    "SELECT id, prompt_hash, input_summary, suggestion_json, status "
                    "FROM dq_audit.ai_suggestions ORDER BY id DESC"
                )
            )
            .mappings()
            .all()
        )
        ai_by_hash = {str(r["prompt_hash"]): r for r in ai_rows}

        active_cluster_ids: list[int] = []
        for cl in dup_report.duplicate_clusters:
            tbl = cl.table_name or "unknown"
            base_cluster_key = _stable_cluster_membership_key(schema, tbl, cl.column_name, cl.record_ids)
            ai_id: int | None = None
            ai_payload: dict[str, Any] | None = None

            if tbl == "customers":
                ai_payload = {
                    "action": "FLAG_ONLY_HUMAN_REVIEW",
                    "reason": "customer_records_never_auto_merged",
                    "match_rule": cl.match_rule,
                }
            elif cl.canonical_key_hash in ai_by_hash:
                ai_row = ai_by_hash[cl.canonical_key_hash]
                ai_id = int(ai_row["id"])
                ai_payload = _sanitize_ai_payload(ai_row["suggestion_json"], table_hint=tbl)
            else:
                ai_payload = {
                    "action": "MANUAL_OR_AI_CLUSTER_ADJUDICATION",
                    "match_rule": cl.match_rule,
                    "recommended_tier": cl.repair_tier,
                }

            sim_score = Decimal(str(round(cl.similarity_score, 2))).quantize(Decimal("0.01"))
            existing = (
                session.execute(
                    text(
                        "SELECT id, cluster_key, review_status, reviewed_at, similarity_score, match_rule, ai_suggestion_json "
                        "FROM dq_audit.duplicate_clusters "
                        "WHERE base_key = :bk ORDER BY id DESC FOR UPDATE"
                    ),
                    {"bk": base_cluster_key},
                )
                .mappings()
                .all()
            )
            if not existing:
                cid = session.execute(
                    text(
                        "INSERT INTO dq_audit.duplicate_clusters ("
                        "  cluster_key, base_key, source_schema, table_name, column_name, "
                        "  member_pks, member_count, similarity_score, match_rule, "
                        "  canonical_key_hash, ai_suggestion_id, ai_suggestion_json, review_status"
                        ") VALUES ("
                        "  :cluster_key, :base_key, :source_schema, :table_name, :column_name, "
                        "  CAST(:member_pks AS jsonb), :member_count, :similarity_score, :match_rule, "
                        "  :canonical_key_hash, :ai_suggestion_id, CAST(:ai_suggestion_json AS jsonb), 'PENDING'"
                        ") RETURNING id"
                    ),
                    {
                        "cluster_key": base_cluster_key,
                        "base_key": base_cluster_key,
                        "source_schema": schema,
                        "table_name": tbl,
                        "column_name": cl.column_name,
                        "member_pks": json.dumps(cl.record_ids, ensure_ascii=False),
                        "member_count": len(cl.record_ids),
                        "similarity_score": sim_score,
                        "match_rule": cl.match_rule,
                        "canonical_key_hash": cl.canonical_key_hash,
                        "ai_suggestion_id": ai_id,
                        "ai_suggestion_json": json.dumps(ai_payload, ensure_ascii=False),
                    },
                ).scalar_one()
                active_cluster_ids.append(int(cid))
            else:
                latest = existing[0]
                cid = int(latest["id"])
                has_reviewed_queue = (
                    session.execute(
                        text(
                            "SELECT 1 FROM dq_audit.review_queue "
                            "WHERE duplicate_cluster_id = :cid "
                            "AND (status <> 'PENDING' OR reviewed_at IS NOT NULL) LIMIT 1"
                        ),
                        {"cid": cid},
                    ).scalar()
                    is not None
                )
                if latest["review_status"] == "PENDING" and latest["reviewed_at"] is None and not has_reviewed_queue:
                    session.execute(
                        text(
                            "UPDATE dq_audit.duplicate_clusters "
                            "SET similarity_score = :similarity_score, "
                            "    match_rule = :match_rule, "
                            "    ai_suggestion_id = COALESCE(:ai_suggestion_id, ai_suggestion_id), "
                            "    ai_suggestion_json = :ai_suggestion_json "
                            "WHERE id = :id"
                        ),
                        {
                            "id": cid,
                            "similarity_score": sim_score,
                            "match_rule": cl.match_rule,
                            "ai_suggestion_id": ai_id,
                            "ai_suggestion_json": json.dumps(ai_payload, ensure_ascii=False),
                        },
                    )
                    # Keep any linked unreviewed PENDING queue row consistent on standalone rescans
                    session.execute(
                        text(
                            "UPDATE dq_audit.review_queue "
                            "SET issue_code = :issue_code, summary = :summary, "
                            "    payload_json = CAST(:payload_json AS jsonb), "
                            "    ai_suggestion_id = COALESCE(:ai_suggestion_id, ai_suggestion_id) "
                            "WHERE duplicate_cluster_id = :cid AND status = 'PENDING' AND reviewed_at IS NULL"
                        ),
                        {
                            "cid": cid,
                            "issue_code": f"DUPLICATE_CLUSTER_{cl.match_rule.upper()}",
                            "summary": (
                                f"{tbl}.{cl.column_name} cluster ({len(cl.record_ids)} members, "
                                f"similarity={float(sim_score):.1f}%)"
                            ),
                            "payload_json": json.dumps(
                                {
                                    "member_pks": cl.record_ids,
                                    "similarity_score": float(sim_score),
                                    "canonical_key_hash": cl.canonical_key_hash,
                                    "ai_suggestion": ai_payload,
                                },
                                ensure_ascii=False,
                            ),
                            "ai_suggestion_id": ai_id,
                        },
                    )
                    active_cluster_ids.append(cid)
                else:
                    old_score = Decimal(str(latest["similarity_score"])).quantize(Decimal("0.01"))
                    old_ai = latest["ai_suggestion_json"]
                    if isinstance(old_ai, str):
                        old_ai = json.loads(old_ai)
                    if (
                        old_score == sim_score
                        and str(latest["match_rule"]) == cl.match_rule
                        and old_ai == ai_payload
                    ):
                        active_cluster_ids.append(cid)
                    else:
                        next_ck = f"{base_cluster_key}:v{len(existing) + 1}"
                        new_cid = session.execute(
                            text(
                                "INSERT INTO dq_audit.duplicate_clusters ("
                                "  cluster_key, base_key, source_schema, table_name, column_name, "
                                "  member_pks, member_count, similarity_score, match_rule, "
                                "  canonical_key_hash, ai_suggestion_id, ai_suggestion_json, review_status"
                                ") VALUES ("
                                "  :cluster_key, :base_key, :source_schema, :table_name, :column_name, "
                                "  CAST(:member_pks AS jsonb), :member_count, :similarity_score, :match_rule, "
                                "  :canonical_key_hash, :ai_suggestion_id, CAST(:ai_suggestion_json AS jsonb), 'PENDING'"
                                ") RETURNING id"
                            ),
                            {
                                "cluster_key": next_ck,
                                "base_key": base_cluster_key,
                                "source_schema": schema,
                                "table_name": tbl,
                                "column_name": cl.column_name,
                                "member_pks": json.dumps(cl.record_ids, ensure_ascii=False),
                                "member_count": len(cl.record_ids),
                                "similarity_score": sim_score,
                                "match_rule": cl.match_rule,
                                "canonical_key_hash": cl.canonical_key_hash,
                                "ai_suggestion_id": ai_id,
                                "ai_suggestion_json": json.dumps(ai_payload, ensure_ascii=False),
                            },
                        ).scalar_one()
                        active_cluster_ids.append(int(new_cid))

        session.flush()
        if not active_cluster_ids:
            return [], list(dup_report.errors)

        rows = (
            session.execute(
                text(
                    "SELECT * FROM dq_audit.duplicate_clusters "
                    "WHERE id = ANY(:ids) ORDER BY id"
                ),
                {"ids": active_cluster_ids},
            )
            .mappings()
            .all()
        )
        return [_row_to_cluster(r) for r in rows], list(dup_report.errors)

    @log_execution("data_quality.review_queue")
    def capture_duplicate_clusters(
        self,
        source_schema: str = "staging",
        *,
        threshold: float = 88.0,
    ) -> list[DuplicateClusterRecord]:
        """
        Scan duplicate clusters in `source_schema` and persist into `dq_audit.duplicate_clusters`.
        Raises `IncompleteScanError` if the duplicate scan encounters errors.
        """
        with (
            self._session_scope(repeatable_read=True) as session,
            session.begin_nested() if self._external_session is not None else nullcontext(),
        ):
            clusters, scan_errors = self._capture_duplicate_clusters_in_session(
                session, source_schema=source_schema, threshold=threshold
            )
            if scan_errors:
                raise IncompleteScanError(
                    f"Duplicate cluster scan failed on {source_schema!r}: {'; '.join(scan_errors)}",
                    errors=scan_errors,
                )
            return clusters

    def _upsert_queue_entry(
        self,
        session: Session,
        *,
        base_queue_key: str,
        item_type: ReviewItemType,
        tier: ReviewTier,
        source_schema: str,
        table_name: str | None,
        record_pk: str | None,
        issue_code: str,
        severity: SeverityLevel,
        summary: str,
        payload_json: dict[str, Any],
        ai_suggestion_id: int | None = None,
        financial_discrepancy_id: int | None = None,
        duplicate_cluster_id: int | None = None,
    ) -> None:
        """
        Persist a review queue entry without overwriting evidence behind decided items.
        """
        existing = (
            session.execute(
                text(
                    "SELECT id, queue_key, status, reviewed_at, issue_code, payload_json "
                    "FROM dq_audit.review_queue "
                    "WHERE base_key = :base_key "
                    "ORDER BY id DESC FOR UPDATE"
                ),
                {"base_key": base_queue_key},
            )
            .mappings()
            .all()
        )
        payload_serialized = json.dumps(payload_json, ensure_ascii=False)

        if not existing:
            session.execute(
                text(
                    "INSERT INTO dq_audit.review_queue ("
                    "  queue_key, base_key, item_type, tier, source_schema, table_name, record_pk, "
                    "  issue_code, severity, summary, payload_json, "
                    "  ai_suggestion_id, financial_discrepancy_id, duplicate_cluster_id, status"
                    ") VALUES ("
                    "  :queue_key, :base_key, :item_type, :tier, :source_schema, :table_name, :record_pk, "
                    "  :issue_code, :severity, :summary, CAST(:payload_json AS jsonb), "
                    "  :ai_suggestion_id, :financial_discrepancy_id, :duplicate_cluster_id, 'PENDING'"
                    ")"
                ),
                {
                    "queue_key": base_queue_key,
                    "base_key": base_queue_key,
                    "item_type": item_type,
                    "tier": tier,
                    "source_schema": source_schema,
                    "table_name": table_name,
                    "record_pk": record_pk,
                    "issue_code": issue_code,
                    "severity": severity,
                    "summary": summary,
                    "payload_json": payload_serialized,
                    "ai_suggestion_id": ai_suggestion_id,
                    "financial_discrepancy_id": financial_discrepancy_id,
                    "duplicate_cluster_id": duplicate_cluster_id,
                },
            )
            return

        latest = existing[0]
        if latest["status"] == "PENDING" and latest["reviewed_at"] is None:
            session.execute(
                text(
                    "UPDATE dq_audit.review_queue "
                    "SET tier = :tier, severity = :severity, summary = :summary, "
                    "    payload_json = CAST(:payload_json AS jsonb), "
                    "    ai_suggestion_id = COALESCE(:ai_suggestion_id, ai_suggestion_id), "
                    "    financial_discrepancy_id = COALESCE(:financial_discrepancy_id, financial_discrepancy_id), "
                    "    duplicate_cluster_id = COALESCE(:duplicate_cluster_id, duplicate_cluster_id) "
                    "WHERE id = :id"
                ),
                {
                    "id": int(latest["id"]),
                    "tier": tier,
                    "severity": severity,
                    "summary": summary,
                    "payload_json": payload_serialized,
                    "ai_suggestion_id": ai_suggestion_id,
                    "financial_discrepancy_id": financial_discrepancy_id,
                    "duplicate_cluster_id": duplicate_cluster_id,
                },
            )
            return

        # Decided row (APPROVED/REJECTED/DEFERRED): preserve if evidence unchanged; version if changed
        old_payload = (
            latest["payload_json"]
            if isinstance(latest["payload_json"], dict)
            else json.loads(latest["payload_json"] or "{}")
        )
        if str(latest["issue_code"]) == issue_code and old_payload == payload_json:
            return

        next_key = f"{base_queue_key}:v{len(existing) + 1}"
        session.execute(
            text(
                "INSERT INTO dq_audit.review_queue ("
                "  queue_key, base_key, item_type, tier, source_schema, table_name, record_pk, "
                "  issue_code, severity, summary, payload_json, "
                "  ai_suggestion_id, financial_discrepancy_id, duplicate_cluster_id, status"
                ") VALUES ("
                "  :queue_key, :base_key, :item_type, :tier, :source_schema, :table_name, :record_pk, "
                "  :issue_code, :severity, :summary, CAST(:payload_json AS jsonb), "
                "  :ai_suggestion_id, :financial_discrepancy_id, :duplicate_cluster_id, 'PENDING'"
                ")"
            ),
            {
                "queue_key": next_key,
                "base_key": base_queue_key,
                "item_type": item_type,
                "tier": tier,
                "source_schema": source_schema,
                "table_name": table_name,
                "record_pk": record_pk,
                "issue_code": issue_code,
                "severity": severity,
                "summary": summary,
                "payload_json": payload_serialized,
                "ai_suggestion_id": ai_suggestion_id,
                "financial_discrepancy_id": financial_discrepancy_id,
                "duplicate_cluster_id": duplicate_cluster_id,
            },
        )

    @log_execution("data_quality.review_queue")
    def populate_review_queue(
        self,
        source_schema: str = "staging",
        *,
        tolerance: float = 0.01,
        duplicate_threshold: float = 88.0,
        include_tier3_staging: bool = True,
    ) -> ReviewQueueSummary:
        """
        Populate `dq_audit.financial_discrepancies`, `dq_audit.duplicate_clusters`,
        and `dq_audit.review_queue` atomically in a single transaction/savepoint.
        """
        schema = validate_schema_name(source_schema)
        with (
            self._session_scope(repeatable_read=True) as session,
            session.begin_nested() if self._external_session is not None else nullcontext(),
        ):
            discrepancies, fin_metrics, fin_errors = self._extract_and_persist_financial(
                session, source_schema=schema, tolerance=tolerance
            )
            clusters, dup_errors = self._capture_duplicate_clusters_in_session(
                session, source_schema=schema, threshold=duplicate_threshold
            )
            all_scan_errors = [*fin_errors, *dup_errors]

            # 1. Enqueue financial discrepancies (financial_discrepancies locked before review_queue)
            for disc in discrepancies:
                self._upsert_queue_entry(
                    session,
                    base_queue_key=f"fin:{disc.discrepancy_key}",
                    item_type="FINANCIAL_DISCREPANCY",
                    tier="Tier 3 Human",
                    source_schema=schema,
                    table_name=disc.table_name,
                    record_pk=disc.record_pk,
                    issue_code=disc.check_code,
                    severity=disc.severity,
                    summary=disc.diagnostic_summary,
                    payload_json={
                        "computed_value": str(disc.computed_value) if disc.computed_value is not None else None,
                        "stored_value": str(disc.stored_value) if disc.stored_value is not None else None,
                        "variance": str(disc.variance),
                    },
                    financial_discrepancy_id=disc.id,
                )

            # 2. Enqueue duplicate clusters
            for cl in clusters:
                cl_tier: ReviewTier = "Tier 3 Human" if cl.table_name == "customers" else "Tier 2 AI-Assist"
                self._upsert_queue_entry(
                    session,
                    base_queue_key=f"dup:{cl.cluster_key}",
                    item_type="DUPLICATE_CLUSTER",
                    tier=cl_tier,
                    source_schema=schema,
                    table_name=cl.table_name,
                    record_pk=",".join(str(x) for x in cl.member_pks),
                    issue_code=f"DUPLICATE_CLUSTER_{cl.match_rule.upper()}",
                    severity="MEDIUM",
                    summary=(
                        f"{cl.table_name}.{cl.column_name} cluster ({cl.member_count} members, "
                        f"similarity={cl.similarity_score:.1f}%)"
                    ),
                    payload_json={
                        "member_pks": cl.member_pks,
                        "similarity_score": cl.similarity_score,
                        "canonical_key_hash": cl.canonical_key_hash,
                        "ai_suggestion": cl.ai_suggestion_json,
                    },
                    ai_suggestion_id=cl.ai_suggestion_id,
                    duplicate_cluster_id=cl.id,
                )

            # 3. Enqueue schema-scoped Tier-2 AI suggestions worklist items
            ai_rows = (
                session.execute(
                    text(
                        "SELECT id, prompt_hash, input_summary, suggestion_json, validator_result, status "
                        "FROM dq_audit.ai_suggestions ORDER BY id"
                    )
                )
                .mappings()
                .all()
            )
            for ai_row in ai_rows:
                ai_status = str(ai_row["status"])
                ai_sev: SeverityLevel = (
                    "HIGH" if "REJECTED" in ai_status else ("LOW" if ai_status == "ACCEPTED" else "MEDIUM")
                )
                self._upsert_queue_entry(
                    session,
                    base_queue_key=f"ai:{schema}:{ai_row['prompt_hash']}",
                    item_type="AI_SUGGESTION",
                    tier="Tier 2 AI-Assist",
                    source_schema=schema,
                    table_name=None,
                    record_pk=str(ai_row["id"]),
                    issue_code=f"AI_SUGGESTION_{ai_status}",
                    severity=ai_sev,
                    summary=str(ai_row["input_summary"]),
                    payload_json={
                        "prompt_hash": str(ai_row["prompt_hash"]),
                        "validator_result": str(ai_row["validator_result"]),
                        "ai_status": ai_status,
                        "suggestion": _sanitize_ai_payload(ai_row["suggestion_json"]),
                    },
                    ai_suggestion_id=int(ai_row["id"]),
                )

            # 4. Enqueue `staging` records flagged `TIER3_REVIEW` using full primary keys
            tier3_count = 0
            if include_tier3_staging:
                meta = inspect_schema(schema=schema, session=session)
                q_schema = quote_ident(schema)
                for tbl_name, t_meta in sorted(meta.tables.items()):
                    col_names = {c.name for c in t_meta.columns}
                    if not {"_dq_status", "_dq_flags"} <= col_names:
                        continue
                    pk_cols = resolve_row_key_columns(t_meta)
                    if not pk_cols:
                        continue
                    q_tbl = quote_ident(tbl_name)
                    pk_select = ", ".join(quote_ident(c) for c in pk_cols)
                    order_sql = ", ".join(quote_ident(c) for c in pk_cols)
                    flagged_rows = (
                        session.execute(
                            text(
                                f"SELECT {pk_select}, _dq_flags FROM {q_schema}.{q_tbl} "
                                f"WHERE _dq_status = 'TIER3_REVIEW' ORDER BY {order_sql}"
                            )
                        )
                        .mappings()
                        .all()
                    )
                    for idx, r in enumerate(flagged_rows, start=1):
                        pk_str = str(extract_record_id(r, pk_cols, idx))
                        flags_str = str(r["_dq_flags"] or "TIER3_REVIEW")
                        self._upsert_queue_entry(
                            session,
                            base_queue_key=f"tier3:{schema}:{tbl_name}:{pk_str}",
                            item_type="TIER3_RECORD",
                            tier="Tier 3 Human",
                            source_schema=schema,
                            table_name=tbl_name,
                            record_pk=pk_str,
                            issue_code=flags_str.split(",")[0].strip() or "TIER3_REVIEW",
                            severity="MEDIUM",
                            summary=f"{schema}.{tbl_name}#{pk_str} requires Tier 3 human review ({flags_str})",
                            payload_json={"flags": flags_str},
                        )
                        tier3_count += 1

            session.flush()

            # Summarize strictly for `source_schema`
            queue_rows = (
                session.execute(
                    text(
                        "SELECT status, item_type, tier FROM dq_audit.review_queue "
                        "WHERE source_schema = :schema ORDER BY id"
                    ),
                    {"schema": schema},
                )
                .mappings()
                .all()
            )
            fin_code_ctr = Counter(d.check_code for d in discrepancies)
            return ReviewQueueSummary(
                source_schema=schema,
                financial_discrepancies_total=len(discrepancies),
                arithmetic_discrepancies_count=fin_metrics["arithmetic"],
                cancelled_payment_count=fin_metrics["cancelled_payment"],
                treasury_anomalies_count=fin_metrics["treasury"],
                range_violations_count=fin_metrics["range_violations"],
                duplicate_clusters_total=len(clusters),
                ai_suggestions_queued=len(ai_rows),
                tier3_records_queued=tier3_count,
                review_queue_total=len(queue_rows),
                counts_by_status=dict(sorted(Counter(str(r["status"]) for r in queue_rows).items())),
                counts_by_item_type=dict(sorted(Counter(str(r["item_type"]) for r in queue_rows).items())),
                counts_by_tier=dict(sorted(Counter(str(r["tier"]) for r in queue_rows).items())),
                financial_counts_by_code=dict(sorted(fin_code_ctr.items())),
                scan_errors=all_scan_errors,
            )

    def list_review_items(
        self,
        *,
        status: ReviewStatus | None = None,
        item_type: ReviewItemType | None = None,
        source_schema: str | None = None,
        limit: int | None = None,
    ) -> list[ReviewQueueItem]:
        """Query `dq_audit.review_queue` with optional filters."""
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if status is not None:
            if status not in VALID_REVIEW_STATUSES:
                raise ValueError(f"Unsupported review status filter: {status!r}")
            clauses.append("status = :status")
            params["status"] = status
        if item_type is not None:
            if item_type not in VALID_ITEM_TYPES:
                raise ValueError(f"Unsupported item_type filter: {item_type!r}")
            clauses.append("item_type = :item_type")
            params["item_type"] = item_type
        if source_schema is not None:
            clauses.append("source_schema = :source_schema")
            params["source_schema"] = validate_schema_name(source_schema)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM dq_audit.review_queue {where_sql} ORDER BY id"
        if limit is not None:
            if limit <= 0:
                raise ValueError(f"limit must be positive when provided, got {limit!r}")
            sql += " LIMIT :limit"
            params["limit"] = int(limit)

        with self._session_scope() as session:
            rows = session.execute(text(sql), params).mappings().all()
            return [_row_to_queue_item(r) for r in rows]

    def decide_review_item(
        self,
        queue_id: int | None = None,
        *,
        queue_key: str | None = None,
        source_schema: str | None = None,
        expected_evidence_revision: str | None = None,
        status: ReviewStatus,
        reviewed_by: str,
        rationale: str | None = None,
    ) -> ReviewQueueItem:
        """
        Approve, reject, or defer a review queue item, enforcing:
        - ID + key (+ optional source_schema + optional evidence_revision) consistency
        - Canonical lock order (`financial_discrepancies` -> `duplicate_clusters` -> `review_queue`)
        - Exact transition rules + reviewer & rationale attribution without inheriting old rationale
        """
        if queue_id is None and not queue_key:
            raise ValueError("Provide either `queue_id` or `queue_key` to decide a review item.")
        reviewer = _validate_reviewer(reviewed_by)
        clean_rationale = _validate_optional_text(rationale, "rationale")
        clean_key = _validate_optional_text(queue_key, "queue_key") if queue_key is not None else None
        clean_rev = (
            _validate_optional_text(expected_evidence_revision, "evidence_revision")
            if expected_evidence_revision is not None
            else None
        )
        expected_schema = validate_schema_name(source_schema) if source_schema is not None else None

        with (
            self._session_scope() as session,
            session.begin_nested() if self._external_session is not None else nullcontext(),
        ):
            where_clause = "id = :qid" if queue_id is not None else "queue_key = :qkey"
            ref_row = (
                session.execute(
                    text(
                        f"SELECT id, queue_key, source_schema, financial_discrepancy_id, duplicate_cluster_id "
                        f"FROM dq_audit.review_queue WHERE {where_clause}"
                    ),
                    {"qid": queue_id, "qkey": clean_key},
                )
                .mappings()
                .first()
            )
            if ref_row is None:
                ident = f"id={queue_id}" if queue_id is not None else f"queue_key={clean_key!r}"
                raise LookupError(f"Review queue item not found: {ident}")

            if queue_id is not None and clean_key is not None and str(ref_row["queue_key"]) != clean_key:
                raise ValueError(
                    f"Review item identity mismatch: id={queue_id} has queue_key={ref_row['queue_key']!r}, "
                    f"expected {clean_key!r}."
                )
            if expected_schema is not None and str(ref_row["source_schema"]) != expected_schema:
                raise ValueError(
                    f"Review item schema mismatch: expected {expected_schema!r}, "
                    f"got {ref_row['source_schema']!r}."
                )

            # Lock linked entity rows BEFORE review_queue to match populate_review_queue lock hierarchy
            fin_id = (
                int(ref_row["financial_discrepancy_id"])
                if ref_row["financial_discrepancy_id"] is not None
                else None
            )
            dup_id = (
                int(ref_row["duplicate_cluster_id"])
                if ref_row["duplicate_cluster_id"] is not None
                else None
            )
            fin_row = None
            if fin_id is not None:
                fin_row = (
                    session.execute(
                        text("SELECT id, status FROM dq_audit.financial_discrepancies WHERE id = :fid FOR UPDATE"),
                        {"fid": fin_id},
                    )
                    .mappings()
                    .first()
                )
            if dup_id is not None:
                session.execute(
                    text("SELECT id FROM dq_audit.duplicate_clusters WHERE id = :cid FOR UPDATE"),
                    {"cid": dup_id},
                ).first()

            row = (
                session.execute(
                    text("SELECT * FROM dq_audit.review_queue WHERE id = :qid FOR UPDATE"),
                    {"qid": int(ref_row["id"])},
                )
                .mappings()
                .one()
            )
            if queue_key is not None and str(row["queue_key"]) != clean_key:
                raise ValueError(
                    f"Review item identity mismatch: id={row['id']} has queue_key={row['queue_key']!r}, "
                    f"expected {clean_key!r}."
                )
            if expected_schema is not None and str(row["source_schema"]) != expected_schema:
                raise ValueError(
                    f"Review item schema mismatch: expected {expected_schema!r}, "
                    f"got {row['source_schema']!r}."
                )
            if clean_rev is not None:
                locked_payload = row["payload_json"]
                if isinstance(locked_payload, str):
                    locked_payload = json.loads(locked_payload)
                actual_rev = _compute_evidence_revision(str(row["issue_code"]), locked_payload or {})
                if actual_rev != clean_rev:
                    raise ValueError(
                        f"Evidence changed since export for queue item id={row['id']}: "
                        f"expected revision {clean_rev!r}, found {actual_rev!r}."
                    )

            validate_review_transition(str(row["status"]), status)

            updated = (
                session.execute(
                    text(
                        "UPDATE dq_audit.review_queue "
                        "SET status = :status, reviewed_by = :reviewed_by, "
                        "    rationale = :rationale, "
                        "    reviewed_at = NOW() "
                        "WHERE id = :id "
                        "RETURNING *"
                    ),
                    {
                        "id": int(row["id"]),
                        "status": status,
                        "reviewed_by": reviewer,
                        "rationale": clean_rationale,
                    },
                )
                .mappings()
                .one()
            )

            if row["ai_suggestion_id"] is not None:
                session.execute(
                    text(
                        "UPDATE dq_audit.ai_suggestions "
                        "SET reviewed_by = :reviewed_by, reviewed_at = NOW() "
                        "WHERE id = :aid"
                    ),
                    {"reviewed_by": reviewer, "aid": int(row["ai_suggestion_id"])},
                )

            if dup_id is not None:
                session.execute(
                    text(
                        "UPDATE dq_audit.duplicate_clusters "
                        "SET review_status = :status, reviewed_by = :reviewed_by, "
                        "    review_rationale = :rationale, "
                        "    reviewed_at = NOW() "
                        "WHERE id = :cid"
                    ),
                    {
                        "status": status,
                        "reviewed_by": reviewer,
                        "rationale": clean_rationale,
                        "cid": dup_id,
                    },
                )

            if fin_id is not None and fin_row is not None and status in {"APPROVED", "REJECTED"}:
                cur_fin = str(fin_row["status"])
                if status == "APPROVED" and cur_fin in {"OPEN", "EXPLAINED"}:
                    session.execute(
                        text(
                            "UPDATE dq_audit.financial_discrepancies "
                            "SET status = 'RESOLVED', resolved_by = :reviewed_by, "
                            "    resolution_note = :rationale, resolved_at = NOW() "
                            "WHERE id = :fid"
                        ),
                        {"reviewed_by": reviewer, "rationale": clean_rationale, "fid": fin_id},
                    )
                elif status == "REJECTED" and cur_fin == "OPEN":
                    # Only transition OPEN -> EXPLAINED; never re-explain an existing EXPLAINED/RESOLVED row
                    session.execute(
                        text(
                            "UPDATE dq_audit.financial_discrepancies "
                            "SET status = 'EXPLAINED', resolved_by = :reviewed_by, "
                            "    resolution_note = :rationale, resolved_at = NOW() "
                            "WHERE id = :fid"
                        ),
                        {"reviewed_by": reviewer, "rationale": clean_rationale, "fid": fin_id},
                    )

            session.flush()
            logger.info(
                "Review item decided: id=%d status=%s reviewed_by=%s",
                int(updated["id"]),
                status,
                reviewer,
            )
            return _row_to_queue_item(updated)

    def resolve_financial_discrepancy(
        self,
        discrepancy_id: int,
        *,
        status: DiscrepancyStatus,
        resolved_by: str,
        resolution_note: str | None = None,
    ) -> FinancialDiscrepancyRecord:
        """Transition a financial discrepancy (`OPEN` -> `EXPLAINED` -> `RESOLVED`)."""
        resolver = _validate_reviewer(resolved_by)
        clean_note = _validate_optional_text(resolution_note, "resolution_note")

        with (
            self._session_scope() as session,
            session.begin_nested() if self._external_session is not None else nullcontext(),
        ):
            row = (
                session.execute(
                    text("SELECT * FROM dq_audit.financial_discrepancies WHERE id = :id FOR UPDATE"),
                    {"id": discrepancy_id},
                )
                .mappings()
                .first()
            )
            if row is None:
                raise LookupError(f"Financial discrepancy not found: id={discrepancy_id}")

            validate_discrepancy_transition(str(row["status"]), status)
            updated = (
                session.execute(
                    text(
                        "UPDATE dq_audit.financial_discrepancies "
                        "SET status = :status, resolved_by = :resolved_by, "
                        "    resolution_note = :note, "
                        "    resolved_at = NOW() "
                        "WHERE id = :id "
                        "RETURNING *"
                    ),
                    {
                        "id": discrepancy_id,
                        "status": status,
                        "resolved_by": resolver,
                        "note": clean_note,
                    },
                )
                .mappings()
                .one()
            )
            session.flush()
            return _row_to_discrepancy(updated)

    def export_decisions(
        self,
        out_path: Path | str,
        *,
        status: ReviewStatus | None = None,
        item_type: ReviewItemType | None = None,
        source_schema: str | None = None,
    ) -> int:
        """Export review queue items (decisions & pending worklist) to JSON atomically."""
        items = self.list_review_items(
            status=status, item_type=item_type, source_schema=source_schema
        )
        payload = {
            "exported_at": datetime.now(UTC).isoformat(),
            "count": len(items),
            "decisions": [
                {
                    "queue_id": item.id,
                    "queue_key": item.queue_key,
                    "item_type": item.item_type,
                    "tier": item.tier,
                    "source_schema": item.source_schema,
                    "table_name": item.table_name,
                    "record_pk": item.record_pk,
                    "issue_code": item.issue_code,
                    "severity": item.severity,
                    "summary": item.summary,
                    "status": item.status,
                    "reviewed_by": item.reviewed_by,
                    "rationale": item.rationale,
                    "reviewed_at": item.reviewed_at.isoformat() if item.reviewed_at else None,
                    "evidence_revision": item.evidence_revision,
                }
                for item in items
            ],
        }
        atomic_write_text(Path(out_path).resolve(), json.dumps(payload, indent=2, ensure_ascii=False))
        return len(items)

    def import_decisions(
        self,
        in_path: Path | str,
        *,
        default_reviewer: str | None = None,
        stop_on_error: bool = True,
    ) -> DecisionImportResult:
        """
        Import human review decisions from JSON atomically when `stop_on_error=True`,
        or isolate per-entry errors under `stop_on_error=False`.
        """
        raw_text = Path(in_path).resolve().read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
        entries = parsed["decisions"] if isinstance(parsed, dict) and "decisions" in parsed else parsed
        if not isinstance(entries, list):
            raise TypeError("Decision import JSON must be a list or an object containing a 'decisions' list.")

        applied = 0
        skipped = 0
        errors: list[str] = []

        with (
            self._session_scope() as session,
            session.begin_nested()
            if (stop_on_error and self._external_session is not None)
            else nullcontext(),
        ):
            mgr = ReviewQueueManager(session=session, ensure_schema=False)
            for idx, entry in enumerate(entries, start=1):
                try:
                    if not isinstance(entry, dict):
                        raise TypeError("expected JSON object")

                    raw_status = entry.get("status")
                    raw_reviewer = entry.get("reviewed_by")
                    if raw_status == "PENDING" and raw_reviewer is None:
                        skipped += 1
                        continue

                    if not isinstance(raw_status, str) or raw_status not in VALID_REVIEW_STATUSES:
                        raise ValueError(f"invalid status {raw_status!r}")

                    effective_reviewer = raw_reviewer if raw_reviewer is not None else default_reviewer
                    reviewer = _validate_reviewer(effective_reviewer)

                    raw_qid = entry.get("queue_id")
                    if raw_qid is None:
                        qid: int | None = None
                    elif isinstance(raw_qid, bool) or not isinstance(raw_qid, (int, str)):
                        raise TypeError(f"invalid queue_id type: {type(raw_qid).__name__}")
                    else:
                        qid = int(raw_qid)

                    raw_qkey = entry.get("queue_key")
                    if raw_qkey is not None and not isinstance(raw_qkey, str):
                        raise TypeError(f"invalid queue_key type: {type(raw_qkey).__name__}")

                    raw_schema = entry.get("source_schema")
                    if raw_schema is not None and not isinstance(raw_schema, str):
                        raise TypeError(f"invalid source_schema type: {type(raw_schema).__name__}")

                    raw_rev = entry.get("evidence_revision")
                    if raw_rev is not None and not isinstance(raw_rev, str):
                        raise TypeError(f"invalid evidence_revision type: {type(raw_rev).__name__}")

                    mgr.decide_review_item(
                        queue_id=qid,
                        queue_key=raw_qkey or None,
                        source_schema=raw_schema,
                        expected_evidence_revision=raw_rev,
                        status=raw_status,  # type: ignore[arg-type]
                        reviewed_by=reviewer,
                        rationale=entry.get("rationale"),
                    )
                    applied += 1
                except (ValueError, TypeError, LookupError) as exc:
                    msg = f"Entry #{idx}: {exc}"
                    if stop_on_error:
                        raise
                    errors.append(msg)

        return DecisionImportResult(
            total_entries=len(entries),
            applied=applied,
            skipped=skipped,
            errors=errors,
        )


# ---------------------------------------------------------------------------
# Module-Level Convenience Functions
# ---------------------------------------------------------------------------
def populate_review_queue(
    source_schema: str = "staging",
    *,
    session: Session | None = None,
    tolerance: float = 0.01,
    duplicate_threshold: float = 88.0,
    include_tier3_staging: bool = True,
) -> ReviewQueueSummary:
    """Populate `dq_audit` review tables from `source_schema` and `dq_audit.ai_suggestions`."""
    return ReviewQueueManager(session=session).populate_review_queue(
        source_schema=source_schema,
        tolerance=tolerance,
        duplicate_threshold=duplicate_threshold,
        include_tier3_staging=include_tier3_staging,
    )


def decide_review_item(
    queue_id: int | None = None,
    *,
    queue_key: str | None = None,
    source_schema: str | None = None,
    expected_evidence_revision: str | None = None,
    status: ReviewStatus,
    reviewed_by: str,
    rationale: str | None = None,
    session: Session | None = None,
) -> ReviewQueueItem:
    """Approve, reject, or defer a single `dq_audit.review_queue` entry."""
    return ReviewQueueManager(session=session).decide_review_item(
        queue_id=queue_id,
        queue_key=queue_key,
        source_schema=source_schema,
        expected_evidence_revision=expected_evidence_revision,
        status=status,
        reviewed_by=reviewed_by,
        rationale=rationale,
    )


# ---------------------------------------------------------------------------
# CLI Helper (`python -m data_quality.review_queue ...`)
# ---------------------------------------------------------------------------
def _cli_main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(
        description="P3-T05: Flag financial discrepancies and manage the human review queue."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pop = sub.add_parser("populate", help="Scan schema and populate dq_audit review tables.")
    p_pop.add_argument("--schema", default="staging", help="Source schema to scan (default: staging)")
    p_pop.add_argument("--tolerance", type=float, default=0.01, help="Financial tolerance (default: 0.01)")
    p_pop.add_argument("--json-out", default=str(DEFAULT_QUEUE_SUMMARY_PATH), help="Summary JSON path")

    p_exp = sub.add_parser("export", help="Export review queue decisions/worklist to JSON.")
    p_exp.add_argument("--out", default=str(DEFAULT_EXPORT_PATH), help="Output JSON file path")
    p_exp.add_argument("--status", choices=sorted(VALID_REVIEW_STATUSES), default=None)
    p_exp.add_argument("--item-type", choices=sorted(VALID_ITEM_TYPES), default=None)
    p_exp.add_argument("--schema", default=None)

    p_imp = sub.add_parser("import", help="Import human review decisions from JSON.")
    p_imp.add_argument("--in", dest="in_path", required=True, help="Input decisions JSON file path")
    p_imp.add_argument("--default-reviewer", default=None, help="Fallback reviewer name")
    p_imp.add_argument("--continue-on-error", action="store_true", help="Continue on invalid entries")

    p_dec = sub.add_parser("decide", help="Approve, reject, or defer a single review item.")
    p_dec.add_argument("--id", type=int, default=None, help="Review queue numeric ID")
    p_dec.add_argument("--queue-key", default=None, help="Review queue deterministic key")
    p_dec.add_argument("--schema", default=None, help="Optional expected source_schema guard")
    p_dec.add_argument("--status", required=True, choices=["APPROVED", "REJECTED", "DEFERRED", "PENDING"])
    p_dec.add_argument("--reviewer", required=True, help="Human reviewer identifier")
    p_dec.add_argument("--rationale", default=None, help="Decision rationale")

    args = parser.parse_args()
    mgr = ReviewQueueManager()

    try:
        if args.command == "populate":
            validate_schema_name(args.schema)
            summary = mgr.populate_review_queue(source_schema=args.schema, tolerance=args.tolerance)
            atomic_write_text(Path(args.json_out).resolve(), summary.model_dump_json(indent=2))
            if summary.scan_errors:
                logger.error("Populate completed with scan errors: %s", summary.scan_errors)
                return 1
            return 0

        if args.command == "export":
            if args.schema is not None:
                validate_schema_name(args.schema)
            mgr.export_decisions(
                args.out, status=args.status, item_type=args.item_type, source_schema=args.schema
            )
            return 0

        if args.command == "import":
            res = mgr.import_decisions(
                args.in_path,
                default_reviewer=args.default_reviewer,
                stop_on_error=not args.continue_on_error,
            )
            print(res.model_dump_json(indent=2))
            return 1 if res.errors else 0

        if args.command == "decide":
            item = mgr.decide_review_item(
                queue_id=args.id,
                queue_key=args.queue_key,
                source_schema=args.schema,
                status=args.status,
                reviewed_by=args.reviewer,
                rationale=args.rationale,
            )
            print(item.model_dump_json(indent=2))
            return 0
    except (ValueError, TypeError, PermissionError, LookupError, FileNotFoundError, json.JSONDecodeError) as exc:
        logger.error("Review queue command failed: %s", exc)
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(_cli_main())
