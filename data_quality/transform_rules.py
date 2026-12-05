# data_quality/transform_rules.py
"""
P3-T04: Deterministic Tier-1 & AI-Assisted Tier-2 Repairs (`raw` -> `staging`).

Executes a 4-step auditable repair pipeline into `staging` (never mutating `raw`):
1. Clone: Copy all `raw` tables into `staging` with DQ metadata columns
   (`_dq_status`, `_dq_flags`, `_is_duplicate_suspect`, `_phone_valid`) and
   enrichment columns (`name_normalized`, `_canonical_product_name`,
   `_matched_product_id`, `_matched_product_name`, `_suggested_category`).
2. Deterministic Tier-1 Repairs (logged to `dq_audit.repair_log`):
   - Arabic text cleaning (NFC, control-char stripping, presentation forms,
     whitespace collapse) + `name_normalized` search keys
   - Payment method standardization (`cash`, `instapay`, `wallet`, `cod`, `bank_transfer`)
   - Egyptian mobile normalization (`01xxxxxxxxx`) or `NULL` + `_phone_valid=False`
   - Temporal impossibility flagging (`updated_at < created_at`, future dates -> `TIER3_REVIEW`)
3. AI-Assisted Tier-2 Repairs (via `ai.advisor.AIAdvisor` + `dq_audit.ai_suggestions`):
   - Product name cluster adjudication (`_canonical_product_name`)
   - Manual-product-to-catalog matching (`manual_product_suggestions` &
     `invoice_items` where `manual_product=TRUE`) — NEVER modifies historical prices
   - Customer duplicate suspect flagging (`_is_duplicate_suspect=TRUE`, never merges)
   - Taxonomy-gated category inference (skipped cleanly if no approved taxonomy)
4. Unresolved & Parity Verification:
   - Unresolved / rejected / AI-offline Tier-2 items flagged as `TIER3_REVIEW`
   - Verifies `staging` row counts == `raw` row counts and financial totals
     (`SUM(unit_sale_price * quantity)`, `SUM(total)`) match identically.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field
from rapidfuzz import fuzz, process
from sqlalchemy import text
from sqlalchemy.orm import Session

from ai.advisor import (
    AIAdvisor,
    compute_catalog_match_hash,
    compute_cluster_hash,
    deterministic_payment_fallback,
)
from ai.sanitizer import sanitize_text
from config.logging_config import get_logger, log_execution
from data_quality.repairer import (
    RepairLogger,
    assert_mutable_schema,
    ensure_dq_audit_schema,
)
from data_quality.rules._audit_common import quote_ident
from data_quality.rules.arabic_text import normalize_arabic_for_matching
from data_quality.rules.duplicates import (
    _NUMERAL_TRANS,
    _PHONE_STRIP_RE,
    _normalize_egyptian_digits,
    analyze_phone_number,
    cluster_duplicate_records,
)
from db.connection import get_session
from db.inspector import SchemaMetadata, inspect_schema
from db.queries import validate_schema_name

logger = get_logger(__name__)

# Zero-width & directional formatting chars stripped during Tier-1 cleaning
_RE_CONTROL_CHARS = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
# Arabic Presentation Forms-A/B normalized back to standard Arabic characters
_RE_PRES_FORMS = re.compile(r"[\ufb50-\ufdff\ufe70-\ufeff]")
_RE_HSPACE_RUN = re.compile(r"[ \t\u00a0\u202f\u205f\u3000\u2000-\u200a]+")

# Business-column Tier-1 Arabic text targets `(table, column, multiline_allowed)`
TIER1_ARABIC_TEXT_TARGETS: tuple[tuple[str, str, bool], ...] = (
    ("customers", "name", False),
    ("products", "name", False),
    ("sales_people", "name", False),
    ("branches", "name", False),
    ("partners", "name", False),
    ("categories", "name", False),
    ("expenses", "reason", True),
    ("manual_product_suggestions", "name", False),
    ("invoice_items", "product_name", False),
)

# Tables that receive a `name_normalized` search key column in `staging`
NORMALIZED_KEY_TARGETS: dict[str, str] = {
    "customers": "name",
    "products": "name",
    "sales_people": "name",
    "manual_product_suggestions": "name",
}

# Pipeline-owned target schemas permitted for destructive clone/repair writes
REPAIR_TARGET_SCHEMAS: frozenset[str] = frozenset({"staging"})


def _validate_repair_target(target_schema: str) -> str:
    """Ensure destructive repair writes only target a pipeline-owned mutable schema."""
    dst = assert_mutable_schema(target_schema)
    if dst not in REPAIR_TARGET_SCHEMAS:
        raise PermissionError(
            f"Repair pipeline target schema must be one of {sorted(REPAIR_TARGET_SCHEMAS)}, got {dst!r}"
        )
    return dst

TIER1_PHONE_TARGETS: tuple[tuple[str, str], ...] = (
    ("customers", "phone"),
    ("branches", "phone"),
    ("partners", "phone"),
    ("sales_people", "phone"),
    ("supplier_importers", "phone"),
    ("users", "phone"),
    ("invoices", "shipping_receiver_phone"),
)


# ---------------------------------------------------------------------------
# Output Summary Model
# ---------------------------------------------------------------------------
class ParityCheckSummary(BaseModel):
    """Row-count and financial-sum parity between `raw` and `staging`."""

    tables_checked: int
    row_count_mismatches: dict[str, tuple[int, int]] = Field(default_factory=dict)
    raw_line_total_sum: Decimal = Decimal(0)
    staging_line_total_sum: Decimal = Decimal(0)
    raw_invoice_total_sum: Decimal = Decimal(0)
    staging_invoice_total_sum: Decimal = Decimal(0)
    all_parity_ok: bool = True


class RepairPipelineReport(BaseModel):
    """Structured execution report returned by `run_repairs`."""

    batch_id: str
    source_schema: str
    target_schema: str
    duration_seconds: float = 0.0
    tables_cloned: int = 0
    tier1_arabic_repairs: int = 0
    tier1_payment_repairs: int = 0
    tier1_phone_repairs: int = 0
    tier1_phone_nulled: int = 0
    tier1_temporal_flagged: int = 0
    tier1_product_clusters_canonicalized: int = 0
    tier2_product_clusters_resolved: int = 0
    tier2_manual_matches_applied: int = 0
    tier2_duplicate_customers_flagged: int = 0
    tier2_categories_inferred: int = 0
    tier3_flagged_unresolved: int = 0
    ai_offline_fallback: bool = False
    category_inference_skipped_reason: str | None = None
    parity: ParityCheckSummary | None = None


# ---------------------------------------------------------------------------
# Pure Deterministic Transformation Helpers
# ---------------------------------------------------------------------------
def clean_arabic_text_tier1(value: str, *, multiline_allowed: bool = False) -> str:
    """Apply lossless Tier-1 Arabic Unicode NFC, presentation-form, control-char, and whitespace cleaning."""
    cleaned = unicodedata.normalize("NFC", value)
    cleaned = _RE_CONTROL_CHARS.sub("", cleaned)
    if _RE_PRES_FORMS.search(cleaned):
        cleaned = _RE_PRES_FORMS.sub(lambda m: unicodedata.normalize("NFKC", m.group(0)), cleaned)
        cleaned = unicodedata.normalize("NFC", cleaned)
    if not multiline_allowed:
        cleaned = cleaned.replace("\r", " ").replace("\n", " ")
        cleaned = _RE_HSPACE_RUN.sub(" ", cleaned).strip()
    else:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
        cleaned = "\n".join(_RE_HSPACE_RUN.sub(" ", line).strip() for line in cleaned.split("\n"))
    return cleaned


def normalize_phone_tier1(raw_phone: Any) -> tuple[str | None, bool, str | None]:
    """
    Validate and normalize an Egyptian mobile number for Tier-1 repair.

    Returns `(normalized_value, is_valid, issue_code)`:
    - Valid Egyptian mobile -> `("01xxxxxxxxx", True, None)`
    - Invalid / placeholder / null -> `(None, False, issue_code)`
    """
    issue = analyze_phone_number(raw_phone)
    if issue is not None:
        return None, False, issue.issue_code
    cleaned = str(raw_phone).translate(_NUMERAL_TRANS).strip()
    compact = _PHONE_STRIP_RE.sub("", cleaned).removeprefix("+")
    return _normalize_egyptian_digits(compact), True, None


# ---------------------------------------------------------------------------
# Internal SQL Metadata Helpers
# ---------------------------------------------------------------------------
def _append_dq_flag(
    session: Session,
    schema: str,
    table: str,
    pk_val: int | str,
    flag: str,
    *,
    status: str | None = None,
    pk_col: str = "id",
) -> None:
    q_s, q_t, q_pk = quote_ident(schema), quote_ident(table), quote_ident(pk_col)
    row = session.execute(
        text(f"SELECT _dq_flags, _dq_status FROM {q_s}.{q_t} WHERE {q_pk} = :pk"),
        {"pk": pk_val},
    ).mappings().first()
    if row is None:
        return
    try:
        flags = json.loads(row["_dq_flags"] or "[]")
        if not isinstance(flags, list):
            flags = []
    except json.JSONDecodeError:
        flags = []
    if flag not in flags:
        flags.append(flag)
    new_flags = json.dumps(flags, ensure_ascii=False)
    cur_status = str(row["_dq_status"] or "")
    # Never downgrade an existing TIER3_REVIEW status while another review flag remains
    effective_status = status if (status is not None and (status == "TIER3_REVIEW" or cur_status != "TIER3_REVIEW")) else None
    if effective_status is not None:
        session.execute(
            text(
                f"UPDATE {q_s}.{q_t} SET _dq_flags = :flags, _dq_status = :status WHERE {q_pk} = :pk"
            ),
            {"flags": new_flags, "status": effective_status, "pk": pk_val},
        )
    else:
        session.execute(
            text(f"UPDATE {q_s}.{q_t} SET _dq_flags = :flags WHERE {q_pk} = :pk"),
            {"flags": new_flags, "pk": pk_val},
        )


def _top_catalog_candidates(
    manual_text: str,
    catalog_products: Sequence[tuple[int, str, str]],
    *,
    limit: int = 5,
) -> tuple[list[str], dict[str, int]]:
    """Return top deterministic catalog product names and `{name: product_id}` lookup."""
    m_norm = normalize_arabic_for_matching(manual_text)
    if not m_norm or not catalog_products:
        return [], {}
    norm_choices = [c_norm for _, _, c_norm in catalog_products]
    matches = process.extract(m_norm, norm_choices, scorer=fuzz.token_sort_ratio, limit=limit)
    cands: list[str] = []
    name_to_id: dict[str, int] = {}
    for _, _, idx in matches:
        pid, cname, _ = catalog_products[idx]
        if cname not in name_to_id:
            name_to_id[cname] = pid
            cands.append(cname)
    return cands, name_to_id


# ---------------------------------------------------------------------------
# Step 1: Clone `raw` -> `staging`
# ---------------------------------------------------------------------------
def clone_raw_to_staging(
    session: Session,
    *,
    source_schema: str = "raw",
    target_schema: str = "staging",
    metadata: SchemaMetadata | None = None,
) -> int:
    """
    Clone every table from `source_schema` (`raw`) into `target_schema` (`staging`),
    adding DQ metadata and search/match columns.
    """
    src = validate_schema_name(source_schema)
    dst = _validate_repair_target(target_schema)
    if src == dst:
        raise ValueError(f"Source and target schemas must be distinct, got {src!r}")
    meta = metadata or inspect_schema(schema=src, session=session)
    if not meta.tables:
        raise ValueError(f"Source schema {src!r} does not exist or contains no tables.")
    ensure_dq_audit_schema(session)
    session.execute(text(f"CREATE SCHEMA IF NOT EXISTS {quote_ident(dst)}"))
    q_src = quote_ident(src)
    q_dst = quote_ident(dst)

    cloned = 0
    for tbl_name in sorted(meta.tables):
        q_tbl = quote_ident(tbl_name)
        session.execute(text(f"DROP TABLE IF EXISTS {q_dst}.{q_tbl} CASCADE"))
        session.execute(
            text(
                f"CREATE TABLE {q_dst}.{q_tbl} "
                f"(LIKE {q_src}.{q_tbl} INCLUDING DEFAULTS INCLUDING CONSTRAINTS INCLUDING INDEXES)"
            )
        )
        session.execute(text(f"INSERT INTO {q_dst}.{q_tbl} SELECT * FROM {q_src}.{q_tbl}"))
        session.execute(
            text(
                f"ALTER TABLE {q_dst}.{q_tbl} "
                "ADD COLUMN _dq_status TEXT NOT NULL DEFAULT 'CLEAN', "
                "ADD COLUMN _dq_flags TEXT NOT NULL DEFAULT '[]', "
                "ADD COLUMN _is_duplicate_suspect BOOLEAN NOT NULL DEFAULT FALSE, "
                "ADD COLUMN _phone_valid BOOLEAN"
            )
        )
        if tbl_name in NORMALIZED_KEY_TARGETS:
            session.execute(
                text(f"ALTER TABLE {q_dst}.{q_tbl} ADD COLUMN name_normalized TEXT")
            )
        if tbl_name == "products":
            session.execute(
                text(
                    f"ALTER TABLE {q_dst}.{q_tbl} "
                    "ADD COLUMN _canonical_product_name TEXT, "
                    "ADD COLUMN _suggested_category TEXT"
                )
            )
        if tbl_name in {"manual_product_suggestions", "invoice_items"}:
            session.execute(
                text(
                    f"ALTER TABLE {q_dst}.{q_tbl} "
                    "ADD COLUMN _matched_product_id INTEGER, "
                    "ADD COLUMN _matched_product_name TEXT"
                )
            )
        # Allow dirty phones to be nulled cleanly in `staging` even if `raw` had NOT NULL
        tbl_col_names = {c.name for c in meta.tables[tbl_name].columns}
        for p_tbl, p_col in TIER1_PHONE_TARGETS:
            if p_tbl == tbl_name and p_col in tbl_col_names:
                session.execute(
                    text(
                        f"ALTER TABLE {q_dst}.{q_tbl} ALTER COLUMN {quote_ident(p_col)} DROP NOT NULL"
                    )
                )
        cloned += 1

    session.flush()
    logger.info("Cloned %d tables from '%s' to '%s'", cloned, src, dst)
    return cloned


# ---------------------------------------------------------------------------
# Step 4 Helper: Parity Verification
# ---------------------------------------------------------------------------
def verify_staging_parity(
    session: Session,
    *,
    source_schema: str = "raw",
    target_schema: str = "staging",
    metadata: SchemaMetadata | None = None,
) -> ParityCheckSummary:
    """Verify row counts for every table and historical invoice/line financial sums."""
    src = validate_schema_name(source_schema)
    dst = validate_schema_name(target_schema)
    meta = metadata or inspect_schema(schema=src, session=session)
    q_src, q_dst = quote_ident(src), quote_ident(dst)

    mismatches: dict[str, tuple[int, int]] = {}
    for tbl_name in sorted(meta.tables):
        q_tbl = quote_ident(tbl_name)
        src_cnt = int(session.execute(text(f"SELECT COUNT(*) FROM {q_src}.{q_tbl}")).scalar_one())
        dst_cnt = int(session.execute(text(f"SELECT COUNT(*) FROM {q_dst}.{q_tbl}")).scalar_one())
        if src_cnt != dst_cnt:
            mismatches[tbl_name] = (src_cnt, dst_cnt)

    raw_line = Decimal(0)
    stg_line = Decimal(0)
    if "invoice_items" in meta.tables:
        raw_line = Decimal(
            session.execute(
                text(f"SELECT COALESCE(SUM(unit_sale_price * quantity), 0) FROM {q_src}.invoice_items")
            ).scalar_one()
        )
        stg_line = Decimal(
            session.execute(
                text(f"SELECT COALESCE(SUM(unit_sale_price * quantity), 0) FROM {q_dst}.invoice_items")
            ).scalar_one()
        )

    raw_inv = Decimal(0)
    stg_inv = Decimal(0)
    if "invoices" in meta.tables:
        raw_inv = Decimal(
            session.execute(
                text(f"SELECT COALESCE(SUM(total), 0) FROM {q_src}.invoices")
            ).scalar_one()
        )
        stg_inv = Decimal(
            session.execute(
                text(f"SELECT COALESCE(SUM(total), 0) FROM {q_dst}.invoices")
            ).scalar_one()
        )

    ok = (not mismatches) and (raw_line == stg_line) and (raw_inv == stg_inv)
    return ParityCheckSummary(
        tables_checked=len(meta.tables),
        row_count_mismatches=mismatches,
        raw_line_total_sum=raw_line,
        staging_line_total_sum=stg_line,
        raw_invoice_total_sum=raw_inv,
        staging_invoice_total_sum=stg_inv,
        all_parity_ok=ok,
    )


# ---------------------------------------------------------------------------
# Full Pipeline Runner
# ---------------------------------------------------------------------------
@log_execution("data_quality.transform_rules")
def run_repairs(
    session: Session | None = None,
    *,
    source_schema: str = "raw",
    target_schema: str = "staging",
    advisor: AIAdvisor | None = None,
    approved_taxonomy: Sequence[str] = (),
    executed_by: str = "transform_rules",
    check_ai_availability: bool = True,
) -> RepairPipelineReport:
    """
    Execute the complete P3-T04 repair pipeline (`raw` -> `staging`):
    Step 1: Clone `raw` -> `staging`
    Step 2: Deterministic Tier-1 repairs (Arabic, payment methods, phones, dates)
    Step 3: AI-assisted Tier-2 repairs (product clusters, manual->catalog, dup suspects, category)
    Step 4: Unresolved flagging & row/financial parity verification
    """
    src = validate_schema_name(source_schema)
    dst = _validate_repair_target(target_schema)
    if src == dst:
        raise ValueError(f"Source and target schemas must be distinct, got {src!r}")
    t0 = time.monotonic()

    def _execute(active_session: Session) -> RepairPipelineReport:
        meta = inspect_schema(schema=src, session=active_session)
        if not meta.tables:
            raise ValueError(f"Source schema {src!r} does not exist or contains no tables.")

        repairer = RepairLogger(session=active_session, executed_by=executed_by)
        adv = advisor if advisor is not None else AIAdvisor()

        tier1_arabic = 0
        tier1_payment = 0
        tier1_phone = 0
        tier1_phone_nulled = 0
        tier1_temporal = 0
        tier1_prod_canonical = 0
        tier2_clusters = 0
        tier2_manual = 0
        tier2_dup_cust = 0
        tier2_cat = 0
        tier3_unresolved = 0
        ai_offline = False
        cat_skip_reason: str | None = None

        q_dst = quote_ident(dst)
        batch_id = repairer.start_batch(notes=f"P3-T04 Tier-1 & Tier-2 repairs ({src} -> {dst})")

        sp = active_session.begin_nested()
        try:
            cloned = clone_raw_to_staging(
                active_session, source_schema=src, target_schema=dst, metadata=meta
            )
            # --- Step 2a: Deterministic Tier-1 Arabic text cleaning ---
            for tbl_name, col_name, multiline in TIER1_ARABIC_TEXT_TARGETS:
                if tbl_name not in meta.tables:
                    continue
                q_tbl, q_col = quote_ident(tbl_name), quote_ident(col_name)
                rows = active_session.execute(
                    text(
                        f"SELECT id, {q_col} AS val FROM {q_dst}.{q_tbl} "
                        f"WHERE {q_col} IS NOT NULL ORDER BY id"
                    )
                ).mappings().all()
                for row in rows:
                    raw_val = str(row["val"])
                    cleaned = clean_arabic_text_tier1(raw_val, multiline_allowed=multiline)
                    if cleaned != raw_val:
                        repairer.apply_repair(
                            batch_id=batch_id,
                            schema_name=dst,
                            table_name=tbl_name,
                            record_pk=int(row["id"]),
                            column_name=col_name,
                            new_value=cleaned,
                            rule_id="TIER1_ARABIC_NFC_CLEAN",
                            reason="NFC + control-char + presentation-form + whitespace normalization",
                            tier="Tier 1 Auto",
                            raw_pk=int(row["id"]),
                            entity_type=tbl_name,
                        )
                        _append_dq_flag(
                            active_session, dst, tbl_name, int(row["id"]),
                            "TIER1_ARABIC_CLEANED", status="TIER1_REPAIRED",
                        )
                        tier1_arabic += 1

            # --- Step 2a-bis: Populate `name_normalized` search keys ---
            for tbl_name, src_col in NORMALIZED_KEY_TARGETS.items():
                if tbl_name not in meta.tables:
                    continue
                q_tbl, q_col = quote_ident(tbl_name), quote_ident(src_col)
                rows = active_session.execute(
                    text(f"SELECT id, {q_col} AS val FROM {q_dst}.{q_tbl} ORDER BY id")
                ).mappings().all()
                for row in rows:
                    val = row["val"]
                    norm = normalize_arabic_for_matching(str(val)) if val is not None else None
                    active_session.execute(
                        text(f"UPDATE {q_dst}.{q_tbl} SET name_normalized = :norm WHERE id = :id"),
                        {"norm": norm, "id": int(row["id"])},
                    )

            # --- Step 2b: Deterministic Tier-1 payment method canonicalization ---
            if "payments" in meta.tables:
                pay_rows = active_session.execute(
                    text(f"SELECT id, method FROM {q_dst}.payments WHERE method IS NOT NULL ORDER BY id")
                ).mappings().all()
                for row in pay_rows:
                    raw_method = str(row["method"])
                    canonical = deterministic_payment_fallback(raw_method)
                    if canonical is not None and canonical != raw_method:
                        repairer.apply_repair(
                            batch_id=batch_id,
                            schema_name=dst,
                            table_name="payments",
                            record_pk=int(row["id"]),
                            column_name="method",
                            new_value=canonical,
                            rule_id="TIER1_PAYMENT_METHOD",
                            reason=f"Canonicalize payment method to '{canonical}'",
                            tier="Tier 1 Auto",
                            raw_pk=int(row["id"]),
                            entity_type="payments",
                        )
                        _append_dq_flag(
                            active_session, dst, "payments", int(row["id"]),
                            "TIER1_PAYMENT_METHOD", status="TIER1_REPAIRED",
                        )
                        tier1_payment += 1

            # --- Step 2c: Deterministic Tier-1 dirty phone normalization ---
            for tbl_name, col_name in TIER1_PHONE_TARGETS:
                if tbl_name not in meta.tables:
                    continue
                q_tbl, q_col = quote_ident(tbl_name), quote_ident(col_name)
                rows = active_session.execute(
                    text(f"SELECT id, {q_col} AS phone FROM {q_dst}.{q_tbl} ORDER BY id")
                ).mappings().all()
                for row in rows:
                    rid = int(row["id"])
                    cur_phone = row["phone"]
                    norm_phone, is_valid, issue_code = normalize_phone_tier1(cur_phone)
                    active_session.execute(
                        text(f"UPDATE {q_dst}.{q_tbl} SET _phone_valid = :valid WHERE id = :id"),
                        {"valid": is_valid, "id": rid},
                    )
                    if is_valid:
                        if norm_phone != cur_phone:
                            repairer.apply_repair(
                                batch_id=batch_id,
                                schema_name=dst,
                                table_name=tbl_name,
                                record_pk=rid,
                                column_name=col_name,
                                new_value=norm_phone,
                                rule_id="TIER1_PHONE_NORMALIZE",
                                reason="Normalize valid Egyptian mobile to 01xxxxxxxxx",
                                tier="Tier 1 Auto",
                                raw_pk=rid,
                                entity_type=tbl_name,
                            )
                            _append_dq_flag(
                                active_session, dst, tbl_name, rid,
                                "TIER1_PHONE_NORMALIZED", status="TIER1_REPAIRED",
                            )
                            tier1_phone += 1
                    else:
                        if cur_phone is not None:
                            repairer.apply_repair(
                                batch_id=batch_id,
                                schema_name=dst,
                                table_name=tbl_name,
                                record_pk=rid,
                                column_name=col_name,
                                new_value=None,
                                rule_id="TIER1_DIRTY_PHONE_NULL",
                                reason=f"Nullify invalid phone ({issue_code})",
                                tier="Tier 1 Auto",
                                raw_pk=rid,
                                entity_type=tbl_name,
                            )
                            tier1_phone_nulled += 1
                        _append_dq_flag(
                            active_session, dst, tbl_name, rid,
                            f"PHONE_INVALID_{issue_code}", status="TIER1_REPAIRED",
                        )

            # --- Step 2d: Temporal bounds flagging (`updated_at < created_at` or future) ---
            now_utc = datetime.now(UTC)
            for tbl_name, t_meta in sorted(meta.tables.items()):
                col_names = {c.name for c in t_meta.columns}
                # Only `id`-keyed tables are processed; analytics dimensions use
                # surrogate keys (e.g. `customer_id`) and must not be assumed to
                # have an `id` column if a caller ever uses them as a source.
                if {"id", "created_at", "updated_at"} <= col_names:
                    q_tbl = quote_ident(tbl_name)
                    bad_rows = active_session.execute(
                        text(
                            f"SELECT id FROM {q_dst}.{q_tbl} "
                            "WHERE (updated_at IS NOT NULL AND created_at IS NOT NULL AND updated_at < created_at) "
                            "OR created_at > :now_utc OR updated_at > :now_utc ORDER BY id"
                        ),
                        {"now_utc": now_utc},
                    ).mappings().all()
                    for row in bad_rows:
                        _append_dq_flag(
                            active_session, dst, tbl_name, int(row["id"]),
                            "TEMPORAL_ANOMALY", status="TIER3_REVIEW",
                        )
                        tier1_temporal += 1

            # --- Step 3: Check AI availability once before Tier-2 ---
            ai_ready = True
            if check_ai_availability:
                ai_ready = adv.client.is_available()
                if not ai_ready:
                    ai_offline = True
                    logger.warning("Local Ollama offline — Tier-2 items will be flagged TIER3_REVIEW")

            # --- Step 3a: AI Product Name Cluster Adjudication (`products`) ---
            catalog_products: list[tuple[int, str, str]] = []
            if "products" in meta.tables:
                prod_rows = active_session.execute(
                    text(
                        f"SELECT id, name, COALESCE(name_normalized, '') AS nnorm "
                        f"FROM {q_dst}.products WHERE name IS NOT NULL ORDER BY id"
                    )
                ).mappings().all()
                catalog_products = [
                    (int(r["id"]), str(r["name"]), str(r["nnorm"])) for r in prod_rows
                ]
                prod_pairs = [(pid, pname) for pid, pname, _ in catalog_products]
                clusters = cluster_duplicate_records(
                    prod_pairs, table_name="products", column_name="name", threshold=85.0
                )
                pid_to_name = {pid: pname for pid, pname, _ in catalog_products}

                for cl in clusters:
                    cand_names = list(
                        dict.fromkeys(
                            pid_to_name[pid] for pid in cl.record_ids if int(pid) in pid_to_name
                        )
                    )
                    if len(cand_names) < 2:
                        # Tier-1 Arabic normalization can collapse every member of a
                        # cluster to one identical name. Canonicalize deterministically
                        # and flag the rows so these duplicates are never silently
                        # dropped from the repair report.
                        if len(cl.record_ids) >= 2 and cand_names:
                            canonical = cand_names[0]
                            for pid in cl.record_ids:
                                pid_int = int(pid)
                                if pid_int not in pid_to_name:
                                    continue
                                repairer.apply_repair(
                                    batch_id=batch_id,
                                    schema_name=dst,
                                    table_name="products",
                                    record_pk=pid_int,
                                    column_name="_canonical_product_name",
                                    new_value=canonical,
                                    rule_id="TIER1_CANONICAL_PRODUCT_IDENTICAL",
                                    reason="Canonicalize identical normalized product names",
                                    tier="Tier 1 Auto",
                                    raw_pk=pid_int,
                                    entity_type="products",
                                )
                                _append_dq_flag(
                                    active_session, dst, "products", pid_int,
                                    "DUPLICATE_PRODUCT_IDENTICAL_NAME",
                                    status="TIER1_REPAIRED",
                                )
                            tier1_prod_canonical += 1
                        continue
                    c_hash = compute_cluster_hash(cand_names)
                    if not ai_ready:
                        for pid in cl.record_ids:
                            _append_dq_flag(
                                active_session, dst, "products", int(pid),
                                "TIER2_AI_OFFLINE_PRODUCT_CLUSTER", status="TIER3_REVIEW",
                            )
                            tier3_unresolved += 1
                        continue

                    # Map sanitized form -> cluster product IDs so redacted variants remain mapped
                    sanitized_to_pids: dict[str, list[int]] = defaultdict(list)
                    raw_to_pids: dict[str, list[int]] = defaultdict(list)
                    for pid in cl.record_ids:
                        pid_int = int(pid)
                        raw_name = pid_to_name.get(pid_int)
                        if raw_name is None:
                            continue
                        raw_to_pids[raw_name].append(pid_int)
                        sanitized_to_pids[sanitize_text(raw_name)].append(pid_int)

                    adj = adv.adjudicate_cluster(cand_names)
                    repairer.record_ai_suggestion(
                        prompt_hash=c_hash,
                        input_summary=f"products cluster ({len(cand_names)} variants)",
                        suggestion_json=adj.model_dump(mode="json"),
                        validator_result=adj.validator_reason or "PASS",
                        status=adj.status,
                        batch_id=batch_id,
                    )
                    if adj.status in {"ACCEPTED", "CACHE_HIT"}:
                        applied_pids: set[int] = set()
                        for grp in adj.groups:
                            for member in grp.members:
                                target_pids = sanitized_to_pids.get(member) or raw_to_pids.get(member, [])
                                for pid in target_pids:
                                    applied_pids.add(pid)
                                    repairer.apply_repair(
                                        batch_id=batch_id,
                                        schema_name=dst,
                                        table_name="products",
                                        record_pk=pid,
                                        column_name="_canonical_product_name",
                                        new_value=grp.canonical,
                                        rule_id="TIER2_AI_PRODUCT_CLUSTER",
                                        reason=f"AI cluster canonicalization (conf={grp.confidence:.2f})",
                                        tier="Tier 2 AI-Assist",
                                        raw_pk=pid,
                                        entity_type="products",
                                    )
                                    _append_dq_flag(
                                        active_session, dst, "products", pid,
                                        "TIER2_AI_CANONICAL_PRODUCT", status="TIER2_AI_RESOLVED",
                                    )
                        for pid in cl.record_ids:
                            if int(pid) not in applied_pids:
                                _append_dq_flag(
                                    active_session, dst, "products", int(pid),
                                    "TIER2_CLUSTER_MEMBER_UNMAPPED", status="TIER3_REVIEW",
                                )
                                tier3_unresolved += 1
                        tier2_clusters += 1
                    else:
                        for pid in cl.record_ids:
                            _append_dq_flag(
                                active_session, dst, "products", int(pid),
                                f"TIER2_{adj.status}", status="TIER3_REVIEW",
                            )
                            tier3_unresolved += 1

            # --- Step 3b: Manual Product -> Catalog Matching ---
            catalog_entries_by_name: dict[str, list[tuple[int, str]]] = defaultdict(list)
            sanitized_catalog_entries: dict[str, list[tuple[int, str]]] = defaultdict(list)
            for pid, pname, _ in catalog_products:
                entry = (pid, pname)
                catalog_entries_by_name[pname].append(entry)
                sanitized_catalog_entries[sanitize_text(pname)].append(entry)

            for tbl_name, name_col, where_extra in (
                ("manual_product_suggestions", "name", "WHERE name IS NOT NULL"),
                ("invoice_items", "product_name", "WHERE manual_product = TRUE AND product_name IS NOT NULL"),
            ):
                if tbl_name not in meta.tables:
                    continue
                q_tbl, q_col = quote_ident(tbl_name), quote_ident(name_col)
                m_rows = active_session.execute(
                    text(f"SELECT id, {q_col} AS mtext FROM {q_dst}.{q_tbl} {where_extra} ORDER BY id")
                ).mappings().all()

                # Group row IDs by identical manual string so each unique string prompts once
                grouped_ids: dict[str, list[int]] = defaultdict(list)
                for r in m_rows:
                    grouped_ids[str(r["mtext"])].append(int(r["id"]))

                for mtext, rids in grouped_ids.items():
                    top_cands, _ = _top_catalog_candidates(mtext, catalog_products, limit=5)
                    if not top_cands:
                        for rid in rids:
                            _append_dq_flag(
                                active_session, dst, tbl_name, rid,
                                "TIER2_NO_CATALOG_CANDIDATES", status="TIER3_REVIEW",
                            )
                            tier3_unresolved += 1
                        continue
                    if not ai_ready:
                        for rid in rids:
                            _append_dq_flag(
                                active_session, dst, tbl_name, rid,
                                "TIER2_AI_OFFLINE_CATALOG_MATCH", status="TIER3_REVIEW",
                            )
                            tier3_unresolved += 1
                        continue

                    m_hash = compute_catalog_match_hash(mtext, top_cands)
                    match_res = adv.match_manual_to_catalog(mtext, top_cands)
                    repairer.record_ai_suggestion(
                        prompt_hash=m_hash,
                        input_summary=f"{tbl_name} manual match ({len(rids)} rows)",
                        suggestion_json=match_res.model_dump(mode="json"),
                        validator_result=match_res.validator_reason or "PASS",
                        status=match_res.status,
                        batch_id=batch_id,
                    )
                    matches = (
                        sanitized_catalog_entries.get(match_res.matched_candidate)
                        or catalog_entries_by_name.get(match_res.matched_candidate, [])
                        if match_res.matched_candidate is not None
                        else []
                    )
                    if match_res.status == "ACCEPTED" and len(matches) == 1:
                        matched_pid, matched_name = matches[0]
                        for rid in rids:
                            repairer.apply_repair(
                                batch_id=batch_id,
                                schema_name=dst,
                                table_name=tbl_name,
                                record_pk=rid,
                                column_name="_matched_product_id",
                                new_value=matched_pid,
                                rule_id="TIER2_AI_CATALOG_MATCH",
                                reason=f"Matched manual text to product#{matched_pid}",
                                tier="Tier 2 AI-Assist",
                                raw_pk=rid,
                                entity_type=tbl_name,
                            )
                            repairer.apply_repair(
                                batch_id=batch_id,
                                schema_name=dst,
                                table_name=tbl_name,
                                record_pk=rid,
                                column_name="_matched_product_name",
                                new_value=matched_name,
                                rule_id="TIER2_AI_CATALOG_MATCH",
                                reason=f"Matched manual text to product#{matched_pid}",
                                tier="Tier 2 AI-Assist",
                            )
                            _append_dq_flag(
                                active_session, dst, tbl_name, rid,
                                "TIER2_AI_CATALOG_MATCHED", status="TIER2_AI_RESOLVED",
                            )
                            tier2_manual += 1
                    else:
                        flag_code = (
                            "TIER2_AMBIGUOUS_CATALOG_PRODUCT_ID"
                            if match_res.status == "ACCEPTED" and len(matches) > 1
                            else f"TIER2_UNMATCHED_{match_res.status}"
                        )
                        for rid in rids:
                            _append_dq_flag(
                                active_session, dst, tbl_name, rid,
                                flag_code, status="TIER3_REVIEW",
                            )
                            tier3_unresolved += 1

            # --- Step 3c: Duplicate Customer Detection (Flag-only, NEVER auto-merge) ---
            if "customers" in meta.tables:
                cust_rows = active_session.execute(
                    text(f"SELECT id, name FROM {q_dst}.customers WHERE name IS NOT NULL ORDER BY id")
                ).mappings().all()
                cust_pairs = [(int(r["id"]), str(r["name"])) for r in cust_rows]
                dup_clusters = cluster_duplicate_records(
                    cust_pairs, table_name="customers", column_name="name", threshold=88.0
                )
                flagged_cust_ids: set[int] = set()
                for dc in dup_clusters:
                    for cid in dc.record_ids:
                        flagged_cust_ids.add(int(cid))
                for cid in sorted(flagged_cust_ids):
                    active_session.execute(
                        text(
                            f"UPDATE {q_dst}.customers SET _is_duplicate_suspect = TRUE WHERE id = :id"
                        ),
                        {"id": cid},
                    )
                    _append_dq_flag(
                        active_session, dst, "customers", cid, "DUPLICATE_CUSTOMER_SUSPECT"
                    )
                tier2_dup_cust = len(flagged_cust_ids)

            # --- Step 3d: Taxonomy-Gated Category Inference ---
            if not approved_taxonomy:
                cat_skip_reason = "no_approved_taxonomy"
            elif "products" in meta.tables:
                uncat = active_session.execute(
                    text(
                        f"SELECT id, name FROM {q_dst}.products "
                        "WHERE category_id IS NULL AND name IS NOT NULL ORDER BY id"
                    )
                ).mappings().all()
                if not ai_ready:
                    for r in uncat:
                        _append_dq_flag(
                            active_session, dst, "products", int(r["id"]),
                            "TIER2_AI_OFFLINE_CATEGORY", status="TIER3_REVIEW",
                        )
                        tier3_unresolved += 1
                else:
                    for r in uncat:
                        pid = int(r["id"])
                        pname = str(r["name"])
                        cat_res = adv.infer_category(pname, approved_taxonomy)
                        cat_hash = compute_catalog_match_hash(f"cat:{pid}:{pname}", approved_taxonomy)
                        repairer.record_ai_suggestion(
                            prompt_hash=cat_hash,
                            input_summary=f"products#{pid} category inference",
                            suggestion_json=cat_res.model_dump(mode="json"),
                            validator_result=cat_res.validator_reason or "PASS",
                            status=cat_res.status,
                            batch_id=batch_id,
                        )
                        if cat_res.status == "ACCEPTED" and cat_res.category is not None:
                            repairer.apply_repair(
                                batch_id=batch_id,
                                schema_name=dst,
                                table_name="products",
                                record_pk=pid,
                                column_name="_suggested_category",
                                new_value=cat_res.category,
                                rule_id="TIER2_AI_CATEGORY_INFER",
                                reason=f"Taxonomy-gated inference (conf={cat_res.confidence:.2f})",
                                tier="Tier 2 AI-Assist",
                                raw_pk=pid,
                                entity_type="products",
                            )
                            _append_dq_flag(
                                active_session, dst, "products", pid,
                                "TIER2_AI_CATEGORY_INFERRED", status="TIER2_AI_RESOLVED",
                            )
                            tier2_cat += 1
                        else:
                            _append_dq_flag(
                                active_session, dst, "products", pid,
                                f"TIER2_CATEGORY_{cat_res.status}", status="TIER3_REVIEW",
                            )
                            tier3_unresolved += 1

            # --- Step 4: Verify Row & Financial Parity inside rollback scope ---
            parity = verify_staging_parity(
                active_session, source_schema=src, target_schema=dst, metadata=meta
            )
            if not parity.all_parity_ok:
                sp.rollback()
                repairer.complete_batch(batch_id, status="FAILED", notes="Staging parity mismatch")
                return RepairPipelineReport(
                    batch_id=batch_id,
                    source_schema=src,
                    target_schema=dst,
                    duration_seconds=round(time.monotonic() - t0, 2),
                    tables_cloned=cloned,
                    tier1_arabic_repairs=tier1_arabic,
                    tier1_payment_repairs=tier1_payment,
                    tier1_phone_repairs=tier1_phone,
                    tier1_phone_nulled=tier1_phone_nulled,
                    tier1_temporal_flagged=tier1_temporal,
                    tier1_product_clusters_canonicalized=tier1_prod_canonical,
                    tier2_product_clusters_resolved=tier2_clusters,
                    tier2_manual_matches_applied=tier2_manual,
                    tier2_duplicate_customers_flagged=tier2_dup_cust,
                    tier2_categories_inferred=tier2_cat,
                    tier3_flagged_unresolved=tier3_unresolved,
                    ai_offline_fallback=ai_offline,
                    category_inference_skipped_reason=cat_skip_reason,
                    parity=parity,
                )
            sp.commit()
        except Exception:
            if sp.is_active:
                sp.rollback()
            try:
                with active_session.begin_nested():
                    repairer.complete_batch(batch_id, status="FAILED")
            except Exception:
                logger.exception("Could not record FAILED batch status: batch_id=%s", batch_id)
            raise

        repairer.complete_batch(batch_id, status="COMPLETED")
        duration = round(time.monotonic() - t0, 2)
        report = RepairPipelineReport(
            batch_id=batch_id,
            source_schema=src,
            target_schema=dst,
            duration_seconds=duration,
            tables_cloned=cloned,
            tier1_arabic_repairs=tier1_arabic,
            tier1_payment_repairs=tier1_payment,
            tier1_phone_repairs=tier1_phone,
            tier1_phone_nulled=tier1_phone_nulled,
            tier1_temporal_flagged=tier1_temporal,
            tier1_product_clusters_canonicalized=tier1_prod_canonical,
            tier2_product_clusters_resolved=tier2_clusters,
            tier2_manual_matches_applied=tier2_manual,
            tier2_duplicate_customers_flagged=tier2_dup_cust,
            tier2_categories_inferred=tier2_cat,
            tier3_flagged_unresolved=tier3_unresolved,
            ai_offline_fallback=ai_offline,
            category_inference_skipped_reason=cat_skip_reason,
            parity=parity,
        )
        logger.info(
            "P3-T04 repairs complete (batch=%s): %d tables, arabic=%d, pay=%d, phone=%d (nulled=%d), "
            "clusters=%d, manual=%d, dup_cust=%d, tier3=%d, parity_ok=%s in %.2fs",
            batch_id,
            cloned,
            tier1_arabic,
            tier1_payment,
            tier1_phone,
            tier1_phone_nulled,
            tier2_clusters,
            tier2_manual,
            tier2_dup_cust,
            tier3_unresolved,
            parity.all_parity_ok,
            duration,
        )
        return report

    if session is None:
        with get_session() as admin_session:
            return _execute(admin_session)
    return _execute(session)


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------
def _cli_main() -> int:
    from config.logging_config import setup_logging
    from config.settings import PROJECT_ROOT
    from db.inspector import atomic_write_text

    setup_logging()
    parser = argparse.ArgumentParser(
        description="P3-T04: Run deterministic Tier-1 and AI-assisted Tier-2 repairs into staging.",
    )
    parser.add_argument("--source", default="raw", help="Immutable source schema (default: raw)")
    parser.add_argument("--target", default="staging", help="Target staging schema (default: staging)")
    parser.add_argument(
        "--json-out",
        default=str(PROJECT_ROOT / "reports" / "dq_repair_pipeline.json"),
        help="Path to write JSON repair pipeline summary",
    )
    args = parser.parse_args()

    from pathlib import Path

    try:
        src = validate_schema_name(args.source)
        dst = _validate_repair_target(args.target)
        if src == dst:
            raise ValueError(f"Source and target schemas must be distinct, got {src!r}")
        report = run_repairs(source_schema=src, target_schema=dst)
    except (ValueError, PermissionError) as exc:
        logger.error("Invalid schema configuration: %s", exc)
        return 2

    atomic_write_text(Path(args.json_out).resolve(), report.model_dump_json(indent=2))
    return 0 if (report.parity and report.parity.all_parity_ok) else 1


if __name__ == "__main__":
    sys.exit(_cli_main())
