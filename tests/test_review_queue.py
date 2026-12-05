# tests/test_review_queue.py
"""
Tests for P3-T05: Financial Discrepancy Flagging & Human Review Queue (`dq_audit`).

Unit tests:
- `REVIEW_QUEUE_DDL` creates `financial_discrepancies`, `duplicate_clusters`, `review_queue`
- Strict review state machine (`PENDING`/`DEFERRED` <-> `APPROVED`/`REJECTED`) rejects invalid transitions
- Strict financial discrepancy transitions (`OPEN` -> `EXPLAINED` -> `RESOLVED`)
- Blank reviewer/rationale validation & PII-free AI payload sanitization
- CLI error handling (`_cli_main` returns 2 on invalid schema or missing import file)

Integration tests (`-m integration`, savepoint-isolated `db_session`):
- Live `raw` financial variance & duplicate cluster counts match Phase 2 baseline (`dq_referential.md`,
  `dq_completeness.md`, `dq_duplicates.md`) with zero raw PII exposed
- Full synthetic pipeline (`staging` + `ai_suggestions` + arithmetic mismatches):
  - `decide_review_item` updates status, `reviewed_by`, `rationale`, `reviewed_at` and links downstream tables
  - Invalid transitions (`APPROVED -> REJECTED`, `REJECTED -> APPROVED`, `RESOLVED -> EXPLAINED`) raise `ValueError`
- `export_decisions` / `import_decisions` JSON round-trip with atomic error handling
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from ai.advisor import AIAdvisor
from ai.client import OllamaClient
from data_quality.repairer import RepairLogger
from data_quality.review_queue import (
    REVIEW_QUEUE_DDL,
    IncompleteScanError,
    ReviewQueueManager,
    _cli_main,
    _sanitize_ai_payload,
    decide_review_item,
    populate_review_queue,
    validate_discrepancy_transition,
    validate_review_transition,
)
from data_quality.transform_rules import run_repairs


# ---------------------------------------------------------------------------
# Unit Tests
# ---------------------------------------------------------------------------
class TestReviewQueueUnit:
    """DDL, state-machine transition validation, PII sanitization, and CLI guards."""

    def test_ddl_defines_all_three_review_tables(self):
        joined = "\n".join(REVIEW_QUEUE_DDL)
        assert "dq_audit.financial_discrepancies" in joined
        assert "dq_audit.duplicate_clusters" in joined
        assert "dq_audit.review_queue" in joined

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            ("PENDING", "APPROVED"),
            ("PENDING", "REJECTED"),
            ("PENDING", "DEFERRED"),
            ("DEFERRED", "APPROVED"),
            ("DEFERRED", "REJECTED"),
            ("DEFERRED", "PENDING"),
        ],
    )
    def test_valid_review_transitions(self, current: str, target: str):
        assert validate_review_transition(current, target) == target

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            ("PENDING", "PENDING"),
            ("DEFERRED", "DEFERRED"),
            ("APPROVED", "REJECTED"),
            ("APPROVED", "DEFERRED"),
            ("APPROVED", "APPROVED"),
            ("REJECTED", "APPROVED"),
            ("REJECTED", "PENDING"),
            ("PENDING", "UNKNOWN_STATE"),
        ],
    )
    def test_invalid_review_transitions_raise_value_error(self, current: str, target: str):
        with pytest.raises(ValueError, match="Invalid review transition|Unsupported review status"):
            validate_review_transition(current, target)

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            ("OPEN", "EXPLAINED"),
            ("OPEN", "RESOLVED"),
            ("EXPLAINED", "RESOLVED"),
        ],
    )
    def test_valid_discrepancy_transitions(self, current: str, target: str):
        assert validate_discrepancy_transition(current, target) == target

    @pytest.mark.parametrize(
        ("current", "target"),
        [
            ("EXPLAINED", "OPEN"),
            ("EXPLAINED", "EXPLAINED"),
            ("RESOLVED", "OPEN"),
            ("RESOLVED", "EXPLAINED"),
            ("OPEN", "BOGUS"),
        ],
    )
    def test_invalid_discrepancy_transitions_raise_value_error(self, current: str, target: str):
        with pytest.raises(ValueError, match="Invalid discrepancy transition|Unsupported discrepancy status"):
            validate_discrepancy_transition(current, target)

    def test_blank_reviewer_or_rationale_raises_value_error(self):
        with pytest.raises(ValueError, match="Reviewer"):
            decide_review_item(1, status="APPROVED", reviewed_by="   ", session=object())  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="rationale"):
            decide_review_item(
                1, status="APPROVED", reviewed_by="mohamed", rationale="   ", session=object()  # type: ignore[arg-type]
            )

    def test_sanitize_ai_payload_strips_customer_group_details(self):
        raw_payload = {
            "status": "ACCEPTED",
            "groups": [{"canonical": "أحمد علي", "members": ["أحمد علي", "احمد على"], "confidence": 0.91}],
        }
        cust_sanitized = _sanitize_ai_payload(raw_payload, table_hint="customers")
        assert cust_sanitized == {"status": "ACCEPTED", "group_count": 1}

        prod_sanitized = _sanitize_ai_payload(raw_payload, table_hint="products")
        assert prod_sanitized["group_count"] == 1
        assert prod_sanitized["groups"][0]["canonical"] == "أحمد علي"

    def test_cli_main_returns_2_on_bad_schema_or_missing_import_file(self, monkeypatch, tmp_path: Path):
        monkeypatch.setattr(sys, "argv", ["data_quality.review_queue", "populate", "--schema", "bad_schema"])
        assert _cli_main() == 2

        missing_json = tmp_path / "does_not_exist.json"
        monkeypatch.setattr(sys, "argv", ["data_quality.review_queue", "import", "--in", str(missing_json)])
        assert _cli_main() == 2


# ---------------------------------------------------------------------------
# Integration Tests (Savepoint-Isolated PostgreSQL `db_session`)
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestReviewQueueIntegration:
    """PostgreSQL integration tests matching Phase 2 variances and review workflows."""

    def test_live_raw_variance_and_duplicate_counts_match_phase2_baseline(self, db_session):
        """
        Verify P3-T05 `flag_financial_discrepancies` and `populate_review_queue`
        reproduce exact Phase 2 baseline counts on `raw` with zero PII leakage.
        """
        summary = populate_review_queue(
            source_schema="raw",
            session=db_session,
            include_tier3_staging=False,
        )

        # Matches Phase 2 `dq_referential.md` & `dq_completeness.md`
        assert summary.arithmetic_discrepancies_count == 0
        assert summary.cancelled_payment_count == 3
        assert summary.treasury_anomalies_count == 11  # 4 negative + 7 zero
        assert summary.range_violations_count == 103
        # Deduplicated union: 3 cancelled + 11 treasury + 11 neg_cost + 11 neg_sale + 63 prod_sbc + 14 item_sbc = 113
        assert summary.financial_discrepancies_total == 113
        assert summary.financial_counts_by_code == {
            "CANCELLED_WITH_POSITIVE_PAYMENT": 3,
            "NEGATIVE_AMOUNT": 4,
            "NEGATIVE_COST_PRICE": 11,
            "NEGATIVE_SALE_PRICE": 11,
            "SALE_BELOW_COST": 77,  # 63 products + 14 invoice_items
            "ZERO_AMOUNT": 7,
        }

        # Matches Phase 2 `dq_duplicates.md` (110 clusters: 36 customers, 40 expenses, 33 products, 1 sales_people)
        assert summary.duplicate_clusters_total == 110
        assert summary.review_queue_total >= 223  # 113 financial + 110 duplicates (+ any existing ai_suggestions)

        # Verify latest active CANCELLED_WITH_POSITIVE_PAYMENT rows (exclude superseded versions)
        cancelled_rows = (
            db_session.execute(
                text(
                    "SELECT DISTINCT ON (base_key) table_name, record_pk, computed_value, stored_value, variance, status "
                    "FROM dq_audit.financial_discrepancies "
                    "WHERE source_schema = 'raw' AND check_code = 'CANCELLED_WITH_POSITIVE_PAYMENT' "
                    "ORDER BY base_key, id DESC"
                )
            )
            .mappings()
            .all()
        )
        assert len(cancelled_rows) == 3
        for r in cancelled_rows:
            assert r["computed_value"] == Decimal("0.0000")
            assert r["stored_value"] > Decimal(0)
            assert r["variance"] == r["stored_value"]
            assert r["status"] in {"OPEN", "EXPLAINED", "RESOLVED"}

        # Verify latest active customer duplicate clusters never store raw PII names in `ai_suggestion_json`
        cust_clusters = (
            db_session.execute(
                text(
                    "SELECT DISTINCT ON (base_key) member_pks, ai_suggestion_json "
                    "FROM dq_audit.duplicate_clusters "
                    "WHERE source_schema = 'raw' AND table_name = 'customers' "
                    "ORDER BY base_key, id DESC"
                )
            )
            .mappings()
            .all()
        )
        assert len(cust_clusters) == 36
        for cc in cust_clusters:
            assert isinstance(cc["member_pks"], list) and len(cc["member_pks"]) >= 2
            assert cc["ai_suggestion_json"]["action"] == "FLAG_ONLY_HUMAN_REVIEW"

    @pytest.mark.reset_tables("analytics")
    def test_review_lifecycle_transitions_and_linked_audit_updates(self, db_session):
        """
        Verify Tier-2 AI suggestions, financial arithmetic mismatches, and Tier-3 records
        populate `review_queue`, propagate approvals/rejections with `reviewed_by` + timestamp,
        and reject invalid transitions with `ValueError`.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        for tbl in ("payments", "manual_product_suggestions", "invoice_items", "invoices", "products", "customers"):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))

        db_session.execute(
            text(
                "CREATE TABLE analytics.customers ("
                "id integer PRIMARY KEY, name varchar(120), phone varchar(40), "
                "created_at timestamptz, updated_at timestamptz)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.customers VALUES "
                "(1, 'أحمد محمد علي', '01001234567', NOW(), NOW()),"
                "(2, 'احمد محمد على', '01001234567', NOW(), NOW())"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.products ("
                "id integer PRIMARY KEY, name varchar(120), category_id integer, "
                "sale_price numeric(12,2), cost_price numeric(12,2), "
                "created_at timestamptz, updated_at timestamptz)"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.products VALUES "
                "(10, 'عرض 6 قطع', NULL, 100.00, 60.00, NOW(), NOW()),"
                "(20, 'عرض ست قطع', NULL, 100.00, 60.00, NOW(), NOW())"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.invoices ("
                "id integer PRIMARY KEY, subtotal numeric(12,2), discount_amount numeric(12,2), "
                "shipping_price numeric(12,2), total numeric(12,2), "
                "paid_amount numeric(12,2), remaining_amount numeric(12,2), "
                "payment_status varchar(32), status varchar(32), shipping_receiver_phone varchar(40), "
                "cancelled_at timestamptz, cancelled_by_id integer, cancel_reason text)"
            )
        )
        # Arithmetic mismatch on invoice #500: total stored 999.00 vs computed 200.00 (variance +799.00)
        db_session.execute(
            text(
                "INSERT INTO analytics.invoices VALUES "
                "(500, 200.00, 0.00, 0.00, 999.00, 200.00, 799.00, 'PAID', 'CONFIRMED', '01001234567', NULL, NULL, NULL)"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.invoice_items ("
                "id integer PRIMARY KEY, invoice_id integer, product_id integer, product_name varchar(120), "
                "manual_product boolean, unit_sale_price numeric(12,2), unit_cost_price numeric(12,2), "
                "quantity numeric(12,2), line_total numeric(12,2))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.invoice_items VALUES "
                "(1000, 500, 10, 'عرض 6 قطع', TRUE, 100.00, 60.00, 2.00, 200.00)"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.payments ("
                "id integer PRIMARY KEY, invoice_id integer, amount numeric(12,2), method varchar(32))"
            )
        )
        db_session.execute(text("INSERT INTO analytics.payments VALUES (1, 500, 200.00, 'cash')"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.manual_product_suggestions ("
                "id integer PRIMARY KEY, name varchar(120), unit_price numeric(12,2), quantity numeric(12,2))"
            )
        )
        db_session.execute(
            text("INSERT INTO analytics.manual_product_suggestions VALUES (1, 'عرض ال ٦ قطع', 100.00, 2.00)")
        )

        mock_client = MagicMock(spec=OllamaClient)
        mock_client.is_available.return_value = True

        def _fake_gen(prompt: str, **kwargs):
            if "Group these Arabic product names" in prompt:
                return {"groups": [{"canonical": "عرض 6 قطع", "members": ["عرض 6 قطع", "عرض ست قطع"], "confidence": 0.95}]}
            if "Manual entry:" in prompt:
                return {"matched_candidate": "عرض 6 قطع", "confidence": 0.92}
            return None

        mock_client.generate_json.side_effect = _fake_gen
        run_repairs(
            session=db_session,
            source_schema="analytics",
            target_schema="staging",
            advisor=AIAdvisor(client=mock_client),
            executed_by="pytest_t05",
        )

        # Also add a rejected AI suggestion row to exercise high-severity AI queue review
        RepairLogger(session=db_session).record_ai_suggestion(
            prompt_hash="hash_rejected_test_t05",
            input_summary="synthetic rejected category test",
            suggestion_json={"category": "InventedCategory", "confidence": 0.4},
            validator_result="REJECTED: not in taxonomy",
            status="REJECTED_BY_VALIDATOR",
        )

        mgr = ReviewQueueManager(session=db_session)
        summary = mgr.populate_review_queue(source_schema="staging")
        assert summary.arithmetic_discrepancies_count >= 1  # TOTAL_MISMATCH + PAYMENT_STATUS_INCONSISTENT
        assert summary.duplicate_clusters_total >= 1
        assert summary.ai_suggestions_queued >= 2

        fin_items = mgr.list_review_items(item_type="FINANCIAL_DISCREPANCY", source_schema="staging")
        total_mismatch = next(i for i in fin_items if i.issue_code == "TOTAL_MISMATCH")
        assert total_mismatch.financial_discrepancy_id is not None

        # Approve financial discrepancy queue item -> updates queue + financial_discrepancies
        approved = mgr.decide_review_item(
            total_mismatch.id,
            status="APPROVED",
            reviewed_by="finance_lead",
            rationale="Confirmed total variance against receipt",
        )
        assert approved.status == "APPROVED"
        assert approved.reviewed_by == "finance_lead"
        assert approved.rationale == "Confirmed total variance against receipt"
        assert approved.reviewed_at is not None

        disc_status = db_session.execute(
            text("SELECT status, resolved_by FROM dq_audit.financial_discrepancies WHERE id = :fid"),
            {"fid": total_mismatch.financial_discrepancy_id},
        ).mappings().one()
        assert disc_status["status"] == "RESOLVED"
        assert disc_status["resolved_by"] == "finance_lead"

        # Invalid transition from APPROVED -> ValueError
        with pytest.raises(ValueError, match="Invalid review transition"):
            mgr.decide_review_item(approved.id, status="REJECTED", reviewed_by="finance_lead")

        # Invalid discrepancy transition from RESOLVED -> ValueError
        with pytest.raises(ValueError, match="Invalid discrepancy transition"):
            mgr.resolve_financial_discrepancy(
                total_mismatch.financial_discrepancy_id,
                status="EXPLAINED",
                resolved_by="finance_lead",
            )

        # Defer then reject AI suggestion -> updates ai_suggestions.reviewed_by & reviewed_at
        ai_items = mgr.list_review_items(item_type="AI_SUGGESTION", source_schema="staging")
        rejected_ai = next(i for i in ai_items if i.queue_key == "ai:staging:hash_rejected_test_t05")
        deferred = mgr.decide_review_item(
            rejected_ai.id, status="DEFERRED", reviewed_by="qa_analyst", rationale="Need catalog check"
        )
        assert deferred.status == "DEFERRED"

        rejected = mgr.decide_review_item(
            rejected_ai.id, status="REJECTED", reviewed_by="qa_lead", rationale="Hallucinated category"
        )
        assert rejected.status == "REJECTED"
        assert rejected.reviewed_by == "qa_lead"
        assert rejected.reviewed_at is not None

        ai_row = db_session.execute(
            text("SELECT reviewed_by, reviewed_at FROM dq_audit.ai_suggestions WHERE id = :aid"),
            {"aid": rejected_ai.ai_suggestion_id},
        ).mappings().one()
        assert ai_row["reviewed_by"] == "qa_lead"
        assert ai_row["reviewed_at"] is not None

        with pytest.raises(ValueError, match="Invalid review transition"):
            mgr.decide_review_item(rejected.id, status="APPROVED", reviewed_by="qa_lead")

    def test_evidence_immutability_versioning_rationale_and_discrepancy_guards(self, db_session):
        """
        Verify:
        - Fresh items default to OPEN and preserve RESOLVED when evidence is unchanged
        - Changed variance on a RESOLVED discrepancy inserts a new OPEN version (:v2)
        - Re-deciding with omitted rationale clears old rationale rather than attributing it
        - Rejecting a queue item whose discrepancy is already EXPLAINED preserves existing explanation
        - ID + queue_key or source_schema mismatches raise ValueError
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.treasury_additions CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.treasury_additions ("
                "id integer PRIMARY KEY, amount numeric(12,2), method varchar(32))"
            )
        )
        db_session.execute(
            text("INSERT INTO analytics.treasury_additions VALUES (1, -20.00, 'cash'), (2, 0.00, 'cash')")
        )

        mgr = ReviewQueueManager(session=db_session)
        summary1 = mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)
        assert summary1.financial_discrepancies_total == 2

        items = [i for i in mgr.list_review_items(source_schema="analytics") if i.financial_discrepancy_id is not None]
        assert len(items) == 2
        assert all(i.status == "PENDING" for i in items)
        neg_item = next(i for i in items if i.issue_code == "NEGATIVE_AMOUNT")
        zero_item = next(i for i in items if i.issue_code == "ZERO_AMOUNT")
        assert neg_item.financial_discrepancy_id is not None

        # Identity mismatch (id from item1 + queue_key from item2) or schema mismatch -> ValueError
        with pytest.raises(ValueError, match="identity mismatch"):
            mgr.decide_review_item(
                neg_item.id, queue_key=zero_item.queue_key, status="APPROVED", reviewed_by="alice"
            )
        with pytest.raises(ValueError, match="schema mismatch"):
            mgr.decide_review_item(
                neg_item.id, source_schema="raw", status="APPROVED", reviewed_by="alice"
            )

        # Defer then approve without rationale -> must NOT inherit Alice's deferral rationale
        mgr.decide_review_item(
            neg_item.id, status="DEFERRED", reviewed_by="alice", rationale="Checking bank slip"
        )
        approved_neg = mgr.decide_review_item(
            neg_item.id, status="APPROVED", reviewed_by="bob", rationale=None
        )
        assert approved_neg.rationale is None
        assert approved_neg.reviewed_by == "bob"

        # Rescan with UNCHANGED amount -> preserves RESOLVED and APPROVED
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)
        fin_v1 = db_session.execute(
            text("SELECT status, resolved_by, variance FROM dq_audit.financial_discrepancies WHERE id = :fid"),
            {"fid": neg_item.financial_discrepancy_id},
        ).mappings().one()
        assert fin_v1["status"] == "RESOLVED"
        assert fin_v1["resolved_by"] == "bob"
        assert fin_v1["variance"] == Decimal("-20.0000")

        # Update underlying amount to -200.00 -> preserves v1 at -20 RESOLVED, creates :v2 OPEN
        db_session.execute(text("UPDATE analytics.treasury_additions SET amount = -200.00 WHERE id = 1"))
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)
        versions = (
            db_session.execute(
                text(
                    "SELECT discrepancy_key, variance, status "
                    "FROM dq_audit.financial_discrepancies "
                    "WHERE source_schema = 'analytics' AND record_pk = '1' ORDER BY id"
                )
            )
            .mappings()
            .all()
        )
        assert len(versions) == 2
        assert versions[0]["variance"] == Decimal("-20.0000") and versions[0]["status"] == "RESOLVED"
        assert versions[1]["discrepancy_key"].endswith(":v2")
        assert versions[1]["variance"] == Decimal("-200.0000") and versions[1]["status"] == "OPEN"

        # Rejecting queue item whose discrepancy is already EXPLAINED must preserve existing explanation
        assert zero_item.financial_discrepancy_id is not None
        mgr.resolve_financial_discrepancy(
            zero_item.financial_discrepancy_id,
            status="EXPLAINED",
            resolved_by="controller",
            resolution_note="Zero placeholder validated",
        )
        mgr.decide_review_item(
            zero_item.id, status="REJECTED", reviewed_by="junior_reviewer", rationale="Should not clobber"
        )
        zero_disc = db_session.execute(
            text(
                "SELECT status, resolved_by, resolution_note FROM dq_audit.financial_discrepancies WHERE id = :fid"
            ),
            {"fid": zero_item.financial_discrepancy_id},
        ).mappings().one()
        assert zero_disc["status"] == "EXPLAINED"
        assert zero_disc["resolved_by"] == "controller"
        assert zero_disc["resolution_note"] == "Zero placeholder validated"

    def test_composite_pk_tier3_keys_and_scan_errors_surfaced(self, db_session, monkeypatch):
        """
        Composite PK tables produce distinct Tier-3 review items and scan errors propagate
        into `ReviewQueueSummary.scan_errors` + CLI exit code `1`.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.composite_lines CASCADE"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.compositexlines CASCADE"))
        for tbl in ("composite_lines", "compositexlines"):
            db_session.execute(
                text(
                    f"CREATE TABLE analytics.{tbl} ("
                    "invoice_id integer NOT NULL, line_no integer NOT NULL, "
                    "_dq_status text, _dq_flags text, PRIMARY KEY (invoice_id, line_no))"
                )
            )
        db_session.execute(
            text(
                "INSERT INTO analytics.composite_lines VALUES "
                "(42, 1, 'TIER3_REVIEW', 'TEMPORAL_ANOMALY'),"
                "(42, 2, 'TIER3_REVIEW', 'TIER2_UNMATCHED')"
            )
        )
        # Ensure '_' in 'composite_lines' never acts as SQL LIKE wildcard against 'compositexlines'
        db_session.execute(
            text(
                "INSERT INTO analytics.compositexlines VALUES "
                "(42, 1, 'TIER3_REVIEW', 'OTHER_FLAG')"
            )
        )

        mgr = ReviewQueueManager(session=db_session)
        from data_quality import review_queue
        from data_quality.rules.duplicates import DuplicateScanReport
        from data_quality.rules.referential import ReferentialScanReport

        monkeypatch.setattr(
            review_queue,
            "scan_schema_referential",
            lambda **kw: ReferentialScanReport(schema_name=kw["schema"], errors=["arithmetic: SQL_FAILED"]),
        )
        summary = mgr.populate_review_queue(source_schema="analytics")
        assert summary.tier3_records_queued == 3
        assert "arithmetic: SQL_FAILED" in summary.scan_errors

        tier3_items = mgr.list_review_items(item_type="TIER3_RECORD", source_schema="analytics")
        assert len(tier3_items) == 3
        assert {i.record_pk for i in tier3_items if i.table_name == "composite_lines"} == {"[42,1]", "[42,2]"}
        xline = next(i for i in tier3_items if i.table_name == "compositexlines")
        assert xline.issue_code == "OTHER_FLAG"

        # Standalone scan methods raise IncompleteScanError rather than returning silent []
        with pytest.raises(IncompleteScanError, match="arithmetic: SQL_FAILED"):
            mgr.flag_financial_discrepancies(source_schema="analytics")

        monkeypatch.setattr(
            review_queue,
            "scan_schema_duplicates",
            lambda **kw: DuplicateScanReport(
                schema_name=kw["schema"],
                duplicate_threshold=88.0,
                catalog_match_threshold=85.0,
                errors=["duplicates: SQL_FAILED"],
            ),
        )
        with pytest.raises(IncompleteScanError, match="duplicates: SQL_FAILED"):
            mgr.capture_duplicate_clusters(source_schema="analytics")

    def test_export_and_import_decisions_json_roundtrip(self, db_session, tmp_path: Path):
        """
        Verify export/import JSON round-trip, full prefix rollback under `stop_on_error=True`
        without discarding prior caller work, and continued processing on malformed fields.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        db_session.execute(text("DROP TABLE IF EXISTS analytics.treasury_additions CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.treasury_additions ("
                "id integer PRIMARY KEY, amount numeric(12,2), method varchar(32))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.treasury_additions VALUES "
                "(1, -50.00, 'cash'), (2, 0.00, 'cash'), (3, -10.00, 'cash'), (4, -5.00, 'cash')"
            )
        )

        mgr = ReviewQueueManager(session=db_session)
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)

        export_path = tmp_path / "decisions_out.json"
        count = mgr.export_decisions(export_path, status="PENDING", source_schema="analytics")
        assert count >= 4

        doc = json.loads(export_path.read_text(encoding="utf-8"))
        assert doc["count"] == count

        # Fail-fast rollback test: unrelated work in session + 1 valid entry followed by invalid entry
        db_session.execute(
            text("INSERT INTO analytics.treasury_additions VALUES (99, 100.00, 'cash')")
        )
        fail_doc = {
            "decisions": [
                {
                    "queue_id": doc["decisions"][2]["queue_id"],
                    "queue_key": doc["decisions"][2]["queue_key"],
                    "source_schema": "analytics",
                    "status": "APPROVED",
                    "reviewed_by": "auditor_pref",
                    "rationale": "Should roll back",
                },
                {
                    "queue_id": doc["decisions"][3]["queue_id"],
                    "queue_key": doc["decisions"][3]["queue_key"],
                    "source_schema": "analytics",
                    "status": "INVALID_STATE",
                    "reviewed_by": "auditor_pref",
                },
            ]
        }
        fail_path = tmp_path / "fail_fast.json"
        fail_path.write_text(json.dumps(fail_doc, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(ValueError, match="invalid status"):
            mgr.import_decisions(fail_path, stop_on_error=True)

        # Prefix entry #2 must remain PENDING and unrelated row #99 must remain intact
        pref_status = db_session.execute(
            text("SELECT status FROM dq_audit.review_queue WHERE id = :qid"),
            {"qid": doc["decisions"][2]["queue_id"]},
        ).scalar_one()
        assert pref_status == "PENDING"
        assert (
            db_session.execute(
                text("SELECT COUNT(*) FROM analytics.treasury_additions WHERE id = 99")
            ).scalar_one()
            == 1
        )

        # Normal import with untouched PENDING entries skipped cleanly
        doc["decisions"][0]["status"] = "APPROVED"
        doc["decisions"][0]["reviewed_by"] = "auditor_1"
        doc["decisions"][0]["rationale"] = "Reversal confirmed"
        doc["decisions"][1]["status"] = "REJECTED"
        doc["decisions"][1]["reviewed_by"] = "auditor_2"
        doc["decisions"][1]["rationale"] = "Test data entry"

        import_path = tmp_path / "decisions_in.json"
        import_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

        res = mgr.import_decisions(import_path)
        assert res.applied == 2
        assert res.skipped == count - 2
        assert res.errors == []

        # Continue-on-error collects malformed types (list status, int rationale, NUL char) and applies later valid entry
        bad_then_good = {
            "decisions": [
                {
                    "queue_id": doc["decisions"][2]["queue_id"],
                    "status": ["APPROVED"],
                    "reviewed_by": "auditor_x",
                },
                {
                    "queue_id": doc["decisions"][2]["queue_id"],
                    "status": "APPROVED",
                    "reviewed_by": "auditor_x",
                    "rationale": 12345,
                },
                {
                    "queue_id": doc["decisions"][2]["queue_id"],
                    "status": "APPROVED",
                    "reviewed_by": "auditor_x",
                    "rationale": "bad\x00note",
                },
                {
                    "queue_id": doc["decisions"][3]["queue_id"],
                    "queue_key": doc["decisions"][3]["queue_key"],
                    "source_schema": "analytics",
                    "evidence_revision": doc["decisions"][3]["evidence_revision"],
                    "status": "APPROVED",
                    "reviewed_by": "auditor_3",
                    "rationale": "Verified",
                },
            ]
        }
        mixed_path = tmp_path / "mixed.json"
        mixed_path.write_text(json.dumps(bad_then_good, ensure_ascii=False), encoding="utf-8")
        mixed_res = mgr.import_decisions(mixed_path, stop_on_error=False)
        assert mixed_res.applied == 1
        assert len(mixed_res.errors) == 3

    def test_deferred_discrepancy_cluster_versioning_and_stale_revision_import(
        self, db_session, monkeypatch, tmp_path: Path
    ):
        """
        Verify:
        - Deferred financial queue items keep their original discrepancy intact when variance changes;
          a new discrepancy & queue version (:v2) are created cleanly.
        - Duplicate cluster evidence changes after approval create a new PENDING cluster version.
        - Importing an exported decision whose evidence changed since export fails with ValueError.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        for tbl in ("treasury_additions", "products"):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.treasury_additions ("
                "id integer PRIMARY KEY, amount numeric(12,2), method varchar(32))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.treasury_additions VALUES "
                "(1, -20.00, 'cash'), (2, -50.00, 'cash')"
            )
        )
        db_session.execute(
            text(
                "CREATE TABLE analytics.products ("
                "id integer PRIMARY KEY, name varchar(120))"
            )
        )
        db_session.execute(
            text(
                "INSERT INTO analytics.products VALUES "
                "(10, 'عرض 6 قطع'), (11, 'عرض ست قطع')"
            )
        )

        mgr = ReviewQueueManager(session=db_session)
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)

        # 1. Defer id=1 (-20) and approve duplicate cluster
        fin_items = mgr.list_review_items(item_type="FINANCIAL_DISCREPANCY", source_schema="analytics")
        item1 = next(i for i in fin_items if i.record_pk == "1")
        item2 = next(i for i in fin_items if i.record_pk == "2")
        mgr.decide_review_item(item1.id, status="DEFERRED", reviewed_by="alice", rationale="Need voucher")

        dup_items = mgr.list_review_items(item_type="DUPLICATE_CLUSTER", source_schema="analytics")
        assert len(dup_items) == 1
        dup_v1 = dup_items[0]
        mgr.decide_review_item(dup_v1.id, status="APPROVED", reviewed_by="alice", rationale="Merged")

        # 2. Export pending item2 (-50) BEFORE updating amount to -500
        stale_export = tmp_path / "stale_export.json"
        mgr.export_decisions(stale_export, status="PENDING", source_schema="analytics")
        stale_doc = json.loads(stale_export.read_text(encoding="utf-8"))
        target_entry = next(e for e in stale_doc["decisions"] if e["queue_id"] == item2.id)
        target_entry["status"] = "APPROVED"
        target_entry["reviewed_by"] = "bob"
        stale_import = tmp_path / "stale_import.json"
        stale_import.write_text(json.dumps({"decisions": [target_entry]}), encoding="utf-8")

        # 3. Mutate row 1 (-20 -> -200) and row 2 (-50 -> -500) + cluster similarity score (90 -> 96)
        db_session.execute(
            text(
                "UPDATE analytics.treasury_additions "
                "SET amount = CASE id WHEN 1 THEN -200.00 ELSE -500.00 END"
            )
        )
        from data_quality import review_queue
        from data_quality.rules.duplicates import DuplicateCluster, DuplicateScanReport

        monkeypatch.setattr(
            review_queue,
            "scan_schema_duplicates",
            lambda **kw: DuplicateScanReport(
                schema_name=kw["schema"],
                duplicate_threshold=88.0,
                catalog_match_threshold=85.0,
                duplicate_clusters=[
                    DuplicateCluster(
                        cluster_id="products_99",
                        table_name="products",
                        column_name="name",
                        record_ids=[10, 11],
                        similarity_score=96.0,
                        match_rule="fuzzy_arabic_token_sort",
                        repair_tier="Tier 2 AI-Assist",
                        canonical_key_hash="abc123",
                        diagnostic_summary="updated score cluster",
                    )
                ],
            ),
        )
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)

        # Deferred v1 discrepancy stays -20; new :v2 discrepancy created at -200
        v1_disc = db_session.execute(
            text("SELECT variance, status FROM dq_audit.financial_discrepancies WHERE id = :fid"),
            {"fid": item1.financial_discrepancy_id},
        ).mappings().one()
        assert v1_disc["variance"] == Decimal("-20.0000")
        assert v1_disc["status"] == "OPEN"

        fin_items_after = mgr.list_review_items(item_type="FINANCIAL_DISCREPANCY", source_schema="analytics")
        item1_v2 = next(i for i in fin_items_after if i.record_pk == "1" and i.id != item1.id)
        assert item1_v2.financial_discrepancy_id != item1.financial_discrepancy_id
        assert item1_v2.payload_json["variance"] == "-200.0000"

        # Changed cluster similarity score created a fresh PENDING cluster & queue item
        clusters_after = (
            db_session.execute(
                text(
                    "SELECT cluster_key, similarity_score, review_status "
                    "FROM dq_audit.duplicate_clusters "
                    "WHERE source_schema = 'analytics' AND table_name = 'products' ORDER BY id"
                )
            )
            .mappings()
            .all()
        )
        assert len(clusters_after) == 2
        assert clusters_after[0]["review_status"] == "APPROVED"
        assert clusters_after[1]["cluster_key"].endswith(":v2")
        assert float(clusters_after[1]["similarity_score"]) == 96.0
        assert clusters_after[1]["review_status"] == "PENDING"

        # Stale import rejected because item2 evidence changed (-50 -> -500)
        with pytest.raises(ValueError, match="Evidence changed since export"):
            mgr.import_decisions(stale_import, stop_on_error=True)

    def test_reopened_deferred_evidence_standalone_rollback_and_cluster_sync(
        self, db_session, monkeypatch, tmp_path: Path
    ):
        """
        Verify:
        - `[21]` Reopening a DEFERRED discrepancy (`DEFERRED -> PENDING`) keeps `reviewed_at` so a
          later changed scan creates `:v2` instead of overwriting the deferred evidence.
        - `[22]` Partial standalone scan failures on caller-owned sessions roll back partial writes.
        - `[23]` Standalone `capture_duplicate_clusters()` refreshes linked pending `review_queue`
          evidence so stale exported revisions fail import.
        """
        db_session.execute(text("CREATE SCHEMA IF NOT EXISTS analytics"))
        for tbl in ("treasury_additions", "products"):
            db_session.execute(text(f"DROP TABLE IF EXISTS analytics.{tbl} CASCADE"))
        db_session.execute(
            text(
                "CREATE TABLE analytics.treasury_additions ("
                "id integer PRIMARY KEY, amount numeric(12,2), method varchar(32))"
            )
        )
        db_session.execute(text("INSERT INTO analytics.treasury_additions VALUES (1, -20.00, 'cash')"))
        db_session.execute(text("CREATE TABLE analytics.products (id integer PRIMARY KEY, name varchar(120))"))
        db_session.execute(text("INSERT INTO analytics.products VALUES (10, 'عرض 6 قطع'), (11, 'عرض ست قطع')"))

        mgr = ReviewQueueManager(session=db_session)
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)

        # [21] Defer then reopen (`DEFERRED -> PENDING`) at -20, then rescan at -200 -> preserves -20 and adds :v2
        fin_item = next(
            i for i in mgr.list_review_items(item_type="FINANCIAL_DISCREPANCY", source_schema="analytics")
        )
        mgr.decide_review_item(fin_item.id, status="DEFERRED", reviewed_by="alice", rationale="Need receipt")
        reopened = mgr.decide_review_item(
            fin_item.id, status="PENDING", reviewed_by="alice", rationale="Reopened"
        )
        assert reopened.status == "PENDING" and reopened.reviewed_at is not None

        db_session.execute(text("UPDATE analytics.treasury_additions SET amount = -200.00 WHERE id = 1"))
        mgr.populate_review_queue(source_schema="analytics", include_tier3_staging=False)
        fin_versions = (
            db_session.execute(
                text(
                    "SELECT discrepancy_key, variance FROM dq_audit.financial_discrepancies "
                    "WHERE source_schema = 'analytics' AND record_pk = '1' ORDER BY id"
                )
            )
            .mappings()
            .all()
        )
        assert len(fin_versions) == 2
        assert fin_versions[0]["variance"] == Decimal("-20.0000")
        assert fin_versions[1]["discrepancy_key"].endswith(":v2") and fin_versions[1]["variance"] == Decimal("-200.0000")

        # [23] Export pending duplicate cluster BEFORE standalone capture updates score 90 -> 97
        dup_item = next(
            i for i in mgr.list_review_items(item_type="DUPLICATE_CLUSTER", source_schema="analytics")
        )
        exp = tmp_path / "dup_export.json"
        mgr.export_decisions(exp, item_type="DUPLICATE_CLUSTER", source_schema="analytics")
        dup_doc = json.loads(exp.read_text(encoding="utf-8"))
        dup_entry = next(e for e in dup_doc["decisions"] if e["queue_id"] == dup_item.id)
        dup_entry["status"] = "APPROVED"
        dup_entry["reviewed_by"] = "bob"
        imp = tmp_path / "dup_import.json"
        imp.write_text(json.dumps({"decisions": [dup_entry]}), encoding="utf-8")

        from data_quality import review_queue
        from data_quality.rules.completeness import CompletenessScanReport
        from data_quality.rules.duplicates import DuplicateCluster, DuplicateScanReport

        monkeypatch.setattr(
            review_queue,
            "scan_schema_duplicates",
            lambda **kw: DuplicateScanReport(
                schema_name=kw["schema"],
                duplicate_threshold=88.0,
                catalog_match_threshold=85.0,
                duplicate_clusters=[
                    DuplicateCluster(
                        cluster_id="products_1",
                        table_name="products",
                        column_name="name",
                        record_ids=[10, 11],
                        similarity_score=97.0,
                        match_rule="fuzzy_arabic_token_sort",
                        repair_tier="Tier 2 AI-Assist",
                        canonical_key_hash="abc123",
                        diagnostic_summary="standalone score update",
                    )
                ],
            ),
        )
        mgr.capture_duplicate_clusters(source_schema="analytics")
        with pytest.raises(ValueError, match="Evidence changed since export"):
            mgr.import_decisions(imp, stop_on_error=True)

        # [22] Partial standalone scan rollback on caller-owned session preserves prior caller writes
        db_session.execute(text("INSERT INTO analytics.treasury_additions VALUES (77, 100.00, 'cash')"))
        db_session.execute(text("INSERT INTO analytics.treasury_additions VALUES (88, -88.00, 'cash')"))
        monkeypatch.setattr(
            review_queue,
            "scan_schema_completeness",
            lambda **kw: CompletenessScanReport(schema_name=kw["schema"], errors=["range: SQL_FAILED"]),
        )
        with pytest.raises(IncompleteScanError, match="range: SQL_FAILED"):
            mgr.flag_financial_discrepancies(source_schema="analytics")

        assert (
            db_session.execute(
                text(
                    "SELECT COUNT(*) FROM dq_audit.financial_discrepancies "
                    "WHERE source_schema = 'analytics' AND record_pk = '88'"
                )
            ).scalar_one()
            == 0
        )
        assert (
            db_session.execute(
                text("SELECT COUNT(*) FROM analytics.treasury_additions WHERE id = 77")
            ).scalar_one()
            == 1
        )
