# data_quality/repairer.py
"""
P3-T03: Repair Log, Lineage & Rollback Engine (`dq_audit` schema).

Provides full traceability and reversibility for every data correction applied
to `staging` (never `raw`):
- `dq_audit.repair_batches`: batch lifecycle tracking
- `dq_audit.repair_log`: row-level old/new JSON-encoded values, rule_id, tier, reason
- `dq_audit.lineage_links`: `raw` -> `staging` primary-key provenance
- `dq_audit.ai_suggestions`: cached AI suggestions keyed by normalized cluster hash

Immutability Guarantee:
- Targeting `raw` (in `apply_repair`, `rollback_batch`, or `assert_mutable_schema`)
  unconditionally raises `PermissionError`.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from config.logging_config import get_logger
from data_quality.rules._audit_common import quote_ident
from db.connection import get_session
from db.queries import validate_schema_name

logger = get_logger(__name__)

IMMUTABLE_SCHEMAS: frozenset[str] = frozenset({"raw", "dq_audit"})
BatchStatus = Literal["RUNNING", "COMPLETED", "FAILED", "ROLLED_BACK"]
RepairTier = Literal["Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"]

# ---------------------------------------------------------------------------
# dq_audit Schema DDL (Idempotent)
# ---------------------------------------------------------------------------
DQ_AUDIT_DDL: tuple[str, ...] = (
    "CREATE SCHEMA IF NOT EXISTS dq_audit",
    """
    CREATE TABLE IF NOT EXISTS dq_audit.repair_batches (
        batch_id TEXT PRIMARY KEY,
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        completed_at TIMESTAMPTZ,
        executed_by TEXT NOT NULL,
        status TEXT NOT NULL,
        notes TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dq_audit.repair_log (
        id BIGSERIAL PRIMARY KEY,
        batch_id TEXT NOT NULL REFERENCES dq_audit.repair_batches(batch_id),
        schema_name TEXT NOT NULL,
        table_name TEXT NOT NULL,
        pk_column TEXT NOT NULL DEFAULT 'id',
        record_pk TEXT NOT NULL,
        column_name TEXT NOT NULL,
        old_value TEXT,
        new_value TEXT,
        rule_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        tier TEXT NOT NULL,
        approved_by TEXT,
        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        rolled_back BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_repair_log_batch ON dq_audit.repair_log(batch_id)",
    """
    CREATE TABLE IF NOT EXISTS dq_audit.lineage_links (
        id BIGSERIAL PRIMARY KEY,
        entity_type TEXT NOT NULL,
        raw_pk TEXT NOT NULL,
        staging_pk TEXT NOT NULL,
        batch_id TEXT NOT NULL REFERENCES dq_audit.repair_batches(batch_id),
        transform_version TEXT NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_dq_audit_lineage_batch ON dq_audit.lineage_links(batch_id)",
    """
    CREATE TABLE IF NOT EXISTS dq_audit.ai_suggestions (
        id BIGSERIAL PRIMARY KEY,
        batch_id TEXT REFERENCES dq_audit.repair_batches(batch_id),
        prompt_hash TEXT NOT NULL UNIQUE,
        input_summary TEXT NOT NULL,
        suggestion_json JSONB NOT NULL,
        validator_result TEXT NOT NULL,
        status TEXT NOT NULL,
        reviewed_by TEXT,
        reviewed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
)


def ensure_dq_audit_schema(session: Session) -> None:
    """Create `dq_audit` schema and all 4 audit tables idempotently."""
    for stmt in DQ_AUDIT_DDL:
        session.execute(text(stmt))
    session.flush()


# ---------------------------------------------------------------------------
# Immutability Guard & Serialization Helpers
# ---------------------------------------------------------------------------
def assert_mutable_schema(schema_name: str) -> str:
    """
    Validate `schema_name` and raise `PermissionError` if it targets `raw`.
    """
    normalized = schema_name.strip()
    if normalized.lower() in IMMUTABLE_SCHEMAS:
        raise PermissionError(
            f"IMMUTABILITY GUARD: Schema '{normalized}' is read-only and cannot be modified."
        )
    return validate_schema_name(normalized)


_TAG_KEY = "__dq_type__"


def _encode_audit_value(val: Any) -> str:
    """Encode a Python/SQL scalar as JSON, preserving Decimal, date, and datetime."""
    if isinstance(val, Decimal):
        return json.dumps({_TAG_KEY: "decimal", "value": str(val)}, ensure_ascii=False)
    if isinstance(val, datetime):
        return json.dumps({_TAG_KEY: "datetime", "value": val.isoformat()}, ensure_ascii=False)
    if isinstance(val, date):
        return json.dumps({_TAG_KEY: "date", "value": val.isoformat()}, ensure_ascii=False)
    return json.dumps(val, ensure_ascii=False)


def _decode_audit_value(encoded: str | None) -> Any:
    """Decode a JSON-encoded audit value back into its exact Python scalar."""
    if encoded is None:
        return None
    parsed = json.loads(encoded)
    if isinstance(parsed, dict) and _TAG_KEY in parsed:
        kind = parsed[_TAG_KEY]
        raw = parsed["value"]
        if kind == "decimal":
            return Decimal(raw)
        if kind == "datetime":
            return datetime.fromisoformat(raw)
        if kind == "date":
            return date.fromisoformat(raw)
    return parsed


def _encode_pk_value(pk: int | str) -> str:
    """Encode an int or str primary key as JSON to preserve exact type across rollback."""
    return json.dumps(pk, ensure_ascii=False)


def _decode_pk_value(encoded_pk: str) -> int | str:
    """Decode a JSON-encoded primary key (preserving `str` like '001' vs `int` 1)."""
    try:
        val = json.loads(encoded_pk)
        if isinstance(val, (int, str)) and not isinstance(val, bool):
            return val
    except json.JSONDecodeError:
        pass
    return encoded_pk


# ---------------------------------------------------------------------------
# Typed Output Models
# ---------------------------------------------------------------------------
class RepairBatch(BaseModel):
    """Metadata record for a repair execution batch."""

    batch_id: str
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    executed_by: str
    status: BatchStatus
    notes: str | None = None


class RepairLogEntry(BaseModel):
    """Single row-level repair audit record."""

    id: int | None = None
    batch_id: str
    schema_name: str
    table_name: str
    pk_column: str = "id"
    record_pk: str
    column_name: str
    old_value: Any = None
    new_value: Any = None
    rule_id: str
    reason: str
    tier: RepairTier
    approved_by: str | None = None
    applied_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    rolled_back: bool = False


class LineageLinkRecord(BaseModel):
    """Lineage link connecting a `raw` PK to a `staging` PK."""

    entity_type: str
    raw_pk: str
    staging_pk: str
    batch_id: str
    transform_version: str


class RollbackSummary(BaseModel):
    """Result of rolling back a repair batch."""

    batch_id: str
    reverted_count: int
    status: Literal["ROLLED_BACK"] = "ROLLED_BACK"


# ---------------------------------------------------------------------------
# RepairLogger
# ---------------------------------------------------------------------------
class RepairLogger:
    """
    Transactional repair logger with lineage tracking and batch rollback.

    All target mutations enforce `assert_mutable_schema(...)` so `raw` can
    never be modified.
    """

    def __init__(
        self,
        session: Session | None = None,
        *,
        executed_by: str = "system",
        ensure_schema: bool = True,
    ) -> None:
        self._external_session = session
        self.executed_by = executed_by
        self._ensure_schema = ensure_schema

    @contextmanager
    def _session_scope(self) -> Generator[Session, None, None]:
        if self._external_session is not None:
            if self._ensure_schema:
                exists = self._external_session.execute(
                    text("SELECT to_regclass('dq_audit.ai_suggestions')")
                ).scalar()
                if exists is None:
                    ensure_dq_audit_schema(self._external_session)
            yield self._external_session
        else:
            with get_session() as admin_session:
                if self._ensure_schema:
                    exists = admin_session.execute(
                        text("SELECT to_regclass('dq_audit.ai_suggestions')")
                    ).scalar()
                    if exists is None:
                        ensure_dq_audit_schema(admin_session)
                yield admin_session

    def start_batch(self, *, notes: str | None = None, batch_id: str | None = None) -> str:
        """Create a new `RUNNING` batch in `dq_audit.repair_batches` and return `batch_id`."""
        bid = batch_id or f"batch_{uuid.uuid4().hex[:16]}"
        with self._session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO dq_audit.repair_batches (batch_id, executed_by, status, notes) "
                    "VALUES (:batch_id, :executed_by, 'RUNNING', :notes)"
                ),
                {"batch_id": bid, "executed_by": self.executed_by, "notes": notes},
            )
            session.flush()
        logger.info("Repair batch started: batch_id=%s executed_by=%s", bid, self.executed_by)
        return bid

    def complete_batch(
        self,
        batch_id: str,
        *,
        status: Literal["COMPLETED", "FAILED"] = "COMPLETED",
        notes: str | None = None,
    ) -> None:
        """Finalize a repair batch with `COMPLETED` or `FAILED` status."""
        with self._session_scope() as session:
            session.execute(
                text(
                    "UPDATE dq_audit.repair_batches "
                    "SET status = :status, completed_at = NOW(), "
                    "    notes = COALESCE(:notes, notes) "
                    "WHERE batch_id = :batch_id AND status = 'RUNNING'"
                ),
                {"batch_id": batch_id, "status": status, "notes": notes},
            )
            session.flush()
        logger.info("Repair batch finalized: batch_id=%s status=%s", batch_id, status)

    @contextmanager
    def batch(self, *, notes: str | None = None) -> Generator[str, None, None]:
        """Context manager that starts a batch and marks it COMPLETED or FAILED."""
        bid = self.start_batch(notes=notes)
        try:
            if self._external_session is not None:
                with self._external_session.begin_nested():
                    yield bid
            else:
                yield bid
        except Exception:
            try:
                # A failed status write must not abort the caller's transaction.
                with (
                    self._external_session.begin_nested()
                    if self._external_session is not None
                    else nullcontext()
                ):
                    self.complete_batch(bid, status="FAILED")
            except Exception:
                logger.exception("Could not record failed repair batch: batch_id=%s", bid)
            raise
        else:
            self.complete_batch(bid, status="COMPLETED")

    def apply_repair(
        self,
        *,
        batch_id: str,
        schema_name: str,
        table_name: str,
        record_pk: int | str,
        column_name: str,
        new_value: Any,
        rule_id: str,
        reason: str,
        tier: RepairTier = "Tier 1 Auto",
        pk_column: str = "id",
        approved_by: str | None = None,
        raw_pk: int | str | None = None,
        entity_type: str | None = None,
        transform_version: str = "1.0.0",
    ) -> RepairLogEntry:
        """
        Update a single column in `schema_name.table_name` (never `raw`),
        log old/new values to `dq_audit.repair_log`, and optionally write a
        `dq_audit.lineage_links` record.
        """
        safe_schema = assert_mutable_schema(schema_name)
        if column_name == pk_column:
            raise ValueError(
                f"Cannot repair primary-key column {pk_column!r} directly; key mutation breaks rollback."
            )
        encoded_new = _encode_audit_value(new_value)
        encoded_pk = _encode_pk_value(record_pk)

        q_schema = quote_ident(safe_schema)
        q_table = quote_ident(table_name)
        q_col = quote_ident(column_name)
        q_pk = quote_ident(pk_column)

        with self._session_scope() as session, session.begin_nested():
            batch_row = session.execute(
                text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid FOR UPDATE"),
                {"bid": batch_id},
            ).mappings().first()
            if batch_row is None:
                raise LookupError(f"Repair batch not found: {batch_id!r}")
            if batch_row["status"] != "RUNNING":
                raise RuntimeError(
                    f"Cannot apply repair to batch {batch_id!r} with status {batch_row['status']!r}."
                )

            row = session.execute(
                text(
                    f"SELECT {q_col} AS cur_val FROM {q_schema}.{q_table} "
                    f"WHERE {q_pk} = :pk FOR UPDATE"
                ),
                {"pk": record_pk},
            ).mappings().first()
            if row is None:
                raise LookupError(
                    f"Target row not found: {safe_schema}.{table_name}({pk_column}={record_pk!r})"
                )
            old_val = row["cur_val"]
            encoded_old = _encode_audit_value(old_val)

            upd = session.execute(
                text(f"UPDATE {q_schema}.{q_table} SET {q_col} = :new_val WHERE {q_pk} = :pk"),
                {"new_val": new_value, "pk": record_pk},
            )
            if upd.rowcount != 1:
                raise LookupError(
                    f"Expected 1 row updated for {safe_schema}.{table_name}({pk_column}={record_pk!r}), "
                    f"got {upd.rowcount}"
                )

            inserted = session.execute(
                text(
                    "INSERT INTO dq_audit.repair_log "
                    "(batch_id, schema_name, table_name, pk_column, record_pk, column_name, "
                    " old_value, new_value, rule_id, reason, tier, approved_by) "
                    "VALUES (:batch_id, :schema_name, :table_name, :pk_column, :record_pk, :column_name, "
                    " :old_value, :new_value, :rule_id, :reason, :tier, :approved_by) "
                    "RETURNING id, applied_at"
                ),
                {
                    "batch_id": batch_id,
                    "schema_name": safe_schema,
                    "table_name": table_name,
                    "pk_column": pk_column,
                    "record_pk": encoded_pk,
                    "column_name": column_name,
                    "old_value": encoded_old,
                    "new_value": encoded_new,
                    "rule_id": rule_id,
                    "reason": reason,
                    "tier": tier,
                    "approved_by": approved_by,
                },
            ).mappings().one()

            if raw_pk is not None:
                session.execute(
                    text(
                        "INSERT INTO dq_audit.lineage_links "
                        "(entity_type, raw_pk, staging_pk, batch_id, transform_version) "
                        "VALUES (:entity_type, :raw_pk, :staging_pk, :batch_id, :transform_version)"
                    ),
                    {
                        "entity_type": entity_type or table_name,
                        "raw_pk": str(raw_pk),
                        "staging_pk": str(record_pk),
                        "batch_id": batch_id,
                        "transform_version": transform_version,
                    },
                )
            session.flush()

        return RepairLogEntry(
            id=int(inserted["id"]),
            batch_id=batch_id,
            schema_name=safe_schema,
            table_name=table_name,
            pk_column=pk_column,
            record_pk=str(record_pk),
            column_name=column_name,
            old_value=old_val,
            new_value=new_value,
            rule_id=rule_id,
            reason=reason,
            tier=tier,
            approved_by=approved_by,
            applied_at=inserted["applied_at"],
        )

    def record_lineage(
        self,
        *,
        batch_id: str,
        entity_type: str,
        raw_pk: int | str,
        staging_pk: int | str,
        transform_version: str = "1.0.0",
    ) -> LineageLinkRecord:
        """Insert a `raw` -> `staging` provenance record into `dq_audit.lineage_links`."""
        with self._session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO dq_audit.lineage_links "
                    "(entity_type, raw_pk, staging_pk, batch_id, transform_version) "
                    "VALUES (:entity_type, :raw_pk, :staging_pk, :batch_id, :transform_version)"
                ),
                {
                    "entity_type": entity_type,
                    "raw_pk": str(raw_pk),
                    "staging_pk": str(staging_pk),
                    "batch_id": batch_id,
                    "transform_version": transform_version,
                },
            )
            session.flush()
        return LineageLinkRecord(
            entity_type=entity_type,
            raw_pk=str(raw_pk),
            staging_pk=str(staging_pk),
            batch_id=batch_id,
            transform_version=transform_version,
        )

    def record_ai_suggestion(
        self,
        *,
        prompt_hash: str,
        input_summary: str,
        suggestion_json: dict[str, Any],
        validator_result: str,
        status: str,
        batch_id: str | None = None,
        reviewed_by: str | None = None,
    ) -> None:
        """Upsert an AI advisory suggestion into `dq_audit.ai_suggestions` keyed by `prompt_hash`."""
        with self._session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO dq_audit.ai_suggestions "
                    "(batch_id, prompt_hash, input_summary, suggestion_json, validator_result, status, "
                    " reviewed_by, reviewed_at) "
                    "VALUES (:batch_id, :prompt_hash, :input_summary, CAST(:suggestion_json AS jsonb), "
                    "        :validator_result, :status, :reviewed_by, "
                    "        CASE WHEN :reviewed_by IS NOT NULL THEN NOW() ELSE NULL END) "
                    "ON CONFLICT (prompt_hash) DO UPDATE SET "
                    "  suggestion_json = EXCLUDED.suggestion_json, "
                    "  validator_result = EXCLUDED.validator_result, "
                    "  status = EXCLUDED.status, "
                    "  reviewed_by = EXCLUDED.reviewed_by, "
                    "  reviewed_at = EXCLUDED.reviewed_at"
                ),
                {
                    "batch_id": batch_id,
                    "prompt_hash": prompt_hash,
                    "input_summary": input_summary,
                    "suggestion_json": json.dumps(suggestion_json, ensure_ascii=False),
                    "validator_result": validator_result,
                    "status": status,
                    "reviewed_by": reviewed_by,
                },
            )
            session.flush()

    def rollback_batch(self, batch_id: str) -> RollbackSummary:
        """
        Revert all non-rolled-back repairs in `batch_id` in reverse order (`id DESC`),
        restore `old_value`, and mark the batch `ROLLED_BACK`.
        If a restoration fails, undo the rollback's changes within a savepoint.
        """
        reverted = 0
        with self._session_scope() as session, session.begin_nested():
            batch_row = session.execute(
                text("SELECT status FROM dq_audit.repair_batches WHERE batch_id = :bid FOR UPDATE"),
                {"bid": batch_id},
            ).mappings().first()
            if batch_row is None:
                raise LookupError(f"Repair batch not found: {batch_id!r}")
            if batch_row["status"] == "ROLLED_BACK":
                return RollbackSummary(batch_id=batch_id, reverted_count=0)

            entries = (
                session.execute(
                    text(
                        "SELECT id, schema_name, table_name, pk_column, record_pk, column_name, old_value "
                        "FROM dq_audit.repair_log "
                        "WHERE batch_id = :batch_id AND rolled_back = FALSE "
                        "ORDER BY id DESC FOR UPDATE"
                    ),
                    {"batch_id": batch_id},
                )
                .mappings()
                .all()
            )

            for entry in entries:
                safe_schema = assert_mutable_schema(entry["schema_name"])
                q_schema = quote_ident(safe_schema)
                q_table = quote_ident(entry["table_name"])
                q_col = quote_ident(entry["column_name"])
                q_pk = quote_ident(entry["pk_column"])
                old_val = _decode_audit_value(entry["old_value"])
                pk_val = _decode_pk_value(entry["record_pk"])

                res = session.execute(
                    text(f"UPDATE {q_schema}.{q_table} SET {q_col} = :old_val WHERE {q_pk} = :pk"),
                    {"old_val": old_val, "pk": pk_val},
                )
                if res.rowcount != 1:
                    raise LookupError(
                        f"Rollback target row missing or ambiguous: "
                        f"{safe_schema}.{entry['table_name']}({entry['pk_column']}={pk_val!r}), "
                        f"rowcount={res.rowcount}"
                    )
                session.execute(
                    text("UPDATE dq_audit.repair_log SET rolled_back = TRUE WHERE id = :id"),
                    {"id": entry["id"]},
                )
                reverted += 1

            session.execute(
                text(
                    "UPDATE dq_audit.repair_batches "
                    "SET status = 'ROLLED_BACK', completed_at = NOW() "
                    "WHERE batch_id = :batch_id"
                ),
                {"batch_id": batch_id},
            )
            session.flush()

        logger.info("Repair batch rolled back: batch_id=%s reverted=%d", batch_id, reverted)
        return RollbackSummary(batch_id=batch_id, reverted_count=reverted)
