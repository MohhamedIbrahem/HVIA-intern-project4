# tests/test_diagnoser_reporter.py
"""
Tests for P2-T06: Pre-Repair Data Quality Diagnoser & Baseline Report Generator.

Unit tests (no DB):
- DQIssue schema validation
- Extraction helpers (arabic, duplicates, referential, completeness, outliers)
- DiagnosisReport model population and count sync
- Markdown rendering structure
- Excel file creation and sheet verification
- Export path collision detection
- Error isolation when one rule module fails

Integration tests (-m integration):
- End-to-end diagnoser runs against live `raw` schema
- Exported reports exist, are non-empty, and Excel opens with openpyxl
- CLI smoke test with `-W error::RuntimeWarning`
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from data_quality.diagnoser import (
    DiagnosisReport,
    DQIssue,
    _extract_arabic_issues,
    _extract_completeness_issues,
    _extract_duplicate_issues,
    _extract_outlier_issues,
    _extract_referential_issues,
    _sort_issues,
    run_diagnosis,
)
from data_quality.reporter import (
    export_diagnosis_artifacts,
    render_diagnosis_markdown,
    write_diagnosis_excel,
)
from data_quality.rules.arabic_text import (
    ArabicScanReport,
    ArabicTextIssue,
    ColumnArabicScanResult,
    NumeralInconsistencyGroup,
)
from data_quality.rules.completeness import (
    CodeVariantGroup,
    ColumnCompletenessMetric,
    CompletenessScanReport,
    ConditionalNullViolation,
    RangeRuleViolation,
    TemporalBoundsViolation,
)
from data_quality.rules.duplicates import (
    DirtyIdentifierIssue,
    DuplicateCluster,
    DuplicateScanReport,
    ManualCatalogMatchCandidate,
    OrphanReferenceFinding,
)
from data_quality.rules.outliers import (
    OutlierRecordFinding,
    OutlierScanReport,
)
from data_quality.rules.referential import (
    ArithmeticDiscrepancy,
    CancelledOrderFinding,
    ReferentialOrphanFinding,
    ReferentialScanReport,
    TreasuryAmountAnomaly,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _make_arabic_report(**kwargs) -> ArabicScanReport:
    defaults = {"schema_name": "test"}
    defaults.update(kwargs)
    return ArabicScanReport(**defaults)


def _make_completeness_report(**kwargs) -> CompletenessScanReport:
    defaults = {"schema_name": "test"}
    defaults.update(kwargs)
    return CompletenessScanReport(**defaults)


def _make_referential_report(**kwargs) -> ReferentialScanReport:
    defaults = {"schema_name": "test"}
    defaults.update(kwargs)
    return ReferentialScanReport(**defaults)


def _make_duplicates_report(**kwargs) -> DuplicateScanReport:
    defaults = {"schema_name": "test"}
    defaults.update(kwargs)
    return DuplicateScanReport(**defaults)


def _make_outlier_report(**kwargs) -> OutlierScanReport:
    defaults = {"schema_name": "test"}
    defaults.update(kwargs)
    return OutlierScanReport(**defaults)


# ---------------------------------------------------------------------------
# Unit Tests — DQIssue & DiagnosisReport Models
# ---------------------------------------------------------------------------
class TestDQIssueModel:
    """DQIssue Pydantic model validation."""

    def test_valid_dq_issue(self):
        issue = DQIssue(
            dimension="COMPLETENESS",
            issue_code="NULL_BLANK_MANDATORY",
            table_name="invoices",
            column_name="total",
            severity="HIGH",
            repair_tier="Tier 1 Auto",
            diagnostic_summary="invoices.total has 5 null values",
            source_module="completeness",
        )
        assert issue.dimension == "COMPLETENESS"
        assert issue.severity == "HIGH"
        assert issue.repair_tier == "Tier 1 Auto"

    def test_dq_issue_optional_fields(self):
        issue = DQIssue(
            dimension="ARABIC_TEXT",
            issue_code="UNICODE_CONTROL",
            severity="MEDIUM",
            repair_tier="Tier 2 AI-Assist",
            diagnostic_summary="detected control char",
            source_module="arabic_text",
        )
        assert issue.table_name is None
        assert issue.column_name is None
        assert issue.record_id is None

    def test_dq_issue_invalid_dimension_rejected(self):
        with pytest.raises(ValidationError):
            DQIssue(
                dimension="INVALID",  # type: ignore[arg-type]
                issue_code="X",
                severity="HIGH",
                repair_tier="Tier 1 Auto",
                diagnostic_summary="bad",
                source_module="x",
            )


class TestDiagnosisReportModel:
    """DiagnosisReport auto-sync and aggregation."""

    def test_empty_report_has_zero_counts(self):
        report = DiagnosisReport(schema_name="test")
        assert report.total_issues == 0
        assert report.counts_by_dimension == {}
        assert report.counts_by_severity == {}
        assert report.counts_by_tier == {}
        assert report.counts_by_table == {}

    def test_counts_auto_sync_from_issues(self):
        issues = [
            DQIssue(
                dimension="COMPLETENESS",
                issue_code="X",
                table_name="invoices",
                severity="HIGH",
                repair_tier="Tier 1 Auto",
                diagnostic_summary="a",
                source_module="completeness",
            ),
            DQIssue(
                dimension="COMPLETENESS",
                issue_code="Y",
                table_name="invoices",
                severity="MEDIUM",
                repair_tier="Tier 2 AI-Assist",
                diagnostic_summary="b",
                source_module="completeness",
            ),
            DQIssue(
                dimension="OUTLIERS",
                issue_code="Z",
                table_name="expenses",
                severity="HIGH",
                repair_tier="Tier 3 Human",
                diagnostic_summary="c",
                source_module="outliers",
            ),
        ]
        report = DiagnosisReport(schema_name="test", issues=issues)
        assert report.total_issues == 3
        assert report.counts_by_dimension == {"COMPLETENESS": 2, "OUTLIERS": 1}
        assert report.counts_by_severity == {"HIGH": 2, "MEDIUM": 1}
        assert report.counts_by_tier == {
            "Tier 1 Auto": 1,
            "Tier 2 AI-Assist": 1,
            "Tier 3 Human": 1,
        }
        assert report.counts_by_table == {"expenses": 1, "invoices": 2}

    def test_errors_field_preserved(self):
        report = DiagnosisReport(
            schema_name="test",
            errors=["arabic_text: RuntimeError: boom"],
        )
        assert len(report.errors) == 1


# ---------------------------------------------------------------------------
# Unit Tests — Extraction Helpers
# ---------------------------------------------------------------------------
class TestExtractionHelpers:
    """Flatten each report type into DQIssue lists."""

    def test_extract_arabic_issues_from_findings(self):
        report = _make_arabic_report(
            columns=[
                ColumnArabicScanResult(
                    table_name="customers",
                    column_name="name",
                    rows_scanned=100,
                    affected_rows=2,
                    issues=[
                        ArabicTextIssue(
                            table_name="customers",
                            column_name="name",
                            record_id=1,
                            issue_code="ZERO_WIDTH_OR_BIDI",
                            severity="HIGH",
                            repair_tier="Tier 1 Auto",
                            diagnostic_summary="control char U+200B",
                        ),
                    ],
                    numeral_inconsistencies=[
                        NumeralInconsistencyGroup(
                            table_name="customers",
                            column_name="name",
                            canonical_key_hash="abc123",
                            numeral_styles=["WESTERN", "EASTERN"],
                            record_ids=[1, 2, 3],
                            diagnostic_summary="numeral mismatch",
                        ),
                    ],
                )
            ]
        )
        issues = _extract_arabic_issues(report)
        assert len(issues) == 2
        assert issues[0].dimension == "ARABIC_TEXT"
        assert issues[0].issue_code == "ZERO_WIDTH_OR_BIDI"
        assert issues[1].issue_code == "NUMERAL_INCONSISTENCY"

    def test_extract_duplicate_issues_includes_all_types(self):
        report = _make_duplicates_report(
            duplicate_clusters=[
                DuplicateCluster(
                    cluster_id="c1",
                    table_name="customers",
                    column_name="name",
                    record_ids=[1, 2],
                    similarity_score=0.95,
                    match_rule="exact_normalized_arabic",
                    repair_tier="Tier 1 Auto",
                    canonical_key_hash="abc",
                    diagnostic_summary="2 exact duplicates",
                ),
            ],
            dirty_phones=[
                DirtyIdentifierIssue(
                    table_name="customers",
                    column_name="phone",
                    record_id=5,
                    issue_code="PLACEHOLDER_STRING",
                    severity="MEDIUM",
                    repair_tier="Tier 3 Human",
                    digit_count=3,
                    diagnostic_summary="placeholder phone",
                ),
            ],
            manual_catalog_matches=[
                ManualCatalogMatchCandidate(
                    source_table="manual_product_suggestions",
                    source_record_id=10,
                    candidate_product_id=20,
                    candidate_product_ids=[20],
                    similarity_score=0.88,
                    match_rule="exact_normalized_catalog",
                    repair_tier="Tier 1 Auto",
                    source_key_hash="xyz",
                    diagnostic_summary="exact match to product#20",
                ),
            ],
            orphan_references=[
                OrphanReferenceFinding(
                    child_table="invoices",
                    child_column="customer_id",
                    child_record_id=99,
                    parent_table="customers",
                    parent_column="id",
                    orphan_value=999,
                    severity="HIGH",
                    diagnostic_summary="orphan ref",
                ),
            ],
        )
        issues = _extract_duplicate_issues(report)
        assert len(issues) == 4
        dims = {i.dimension for i in issues}
        assert "DUPLICATES" in dims
        assert "REFERENTIAL" in dims

    def test_extract_referential_issues_all_types(self):
        report = _make_referential_report(
            orphan_findings=[
                ReferentialOrphanFinding(
                    child_table="invoices",
                    child_columns=["branch_id"],
                    child_record_id=1,
                    parent_table="branches",
                    parent_columns=["id"],
                    orphan_value=999,
                    severity="HIGH",
                    diagnostic_summary="orphan branch",
                ),
            ],
            arithmetic_discrepancies=[
                ArithmeticDiscrepancy(
                    invoice_id=10,
                    check_code="LINE_TOTAL_MISMATCH",
                    expected_value=100.0,
                    actual_value=90.0,
                    variance=-10.0,
                    severity="HIGH",
                    diagnostic_summary="line total mismatch",
                ),
            ],
            cancelled_order_findings=[
                CancelledOrderFinding(
                    invoice_id=20,
                    issue_code="CANCELLED_MISSING_TIMESTAMP",
                    severity="HIGH",
                    repair_tier="Tier 3 Human",
                    diagnostic_summary="missing cancelled_at",
                ),
            ],
            treasury_amount_anomalies=[
                TreasuryAmountAnomaly(
                    table_name="expenses",
                    record_id=5,
                    issue_code="NEGATIVE_AMOUNT",
                    amount=-50.0,
                    severity="HIGH",
                    diagnostic_summary="negative expense",
                ),
            ],
        )
        issues = _extract_referential_issues(report)
        assert len(issues) == 4
        dims = {i.dimension for i in issues}
        assert dims == {"REFERENTIAL", "CONSISTENCY", "TREASURY"}

    def test_extract_completeness_issues_all_types(self):
        report = _make_completeness_report(
            column_metrics=[
                ColumnCompletenessMetric(
                    table_name="invoices",
                    column_name="total",
                    requirement_level="mandatory",
                    is_nullable_in_db=False,
                    row_count=100,
                    null_count=5,
                    blank_count=0,
                    missing_pct=5.0,
                    status="VIOLATION",
                    diagnostic_summary="5 nulls in mandatory column",
                ),
                ColumnCompletenessMetric(
                    table_name="invoices",
                    column_name="notes",
                    requirement_level="optional",
                    is_nullable_in_db=True,
                    row_count=100,
                    null_count=50,
                    blank_count=0,
                    missing_pct=50.0,
                    status="OK",
                    diagnostic_summary="50 nulls in optional column",
                ),
            ],
            conditional_violations=[
                ConditionalNullViolation(
                    table_name="invoices",
                    record_id=1,
                    column_name="cancelled_at",
                    rule_name="cancelled_requires_timestamp",
                    severity="HIGH",
                    repair_tier="Tier 3 Human",
                    diagnostic_summary="cancelled but no timestamp",
                ),
            ],
            temporal_violations=[
                TemporalBoundsViolation(
                    table_name="customers",
                    record_id=2,
                    issue_code="UPDATED_BEFORE_CREATED",
                    column_pair="updated_at < created_at",
                    severity="MEDIUM",
                    repair_tier="Tier 1 Auto",
                    diagnostic_summary="updated before created",
                ),
            ],
            code_variant_groups=[
                CodeVariantGroup(
                    table_name="invoices",
                    column_name="status",
                    canonical_group="paid",
                    variants={"PAID": 50, "paid": 2},
                    variant_count=2,
                    total_rows=52,
                    diagnostic_summary="2 variants of 'paid'",
                ),
            ],
            range_violations=[
                RangeRuleViolation(
                    table_name="invoice_items",
                    column_name="quantity",
                    record_id=3,
                    rule_name="quantity > 0",
                    issue_code="NON_POSITIVE_QUANTITY",
                    observed_value=0.0,
                    severity="HIGH",
                    repair_tier="Tier 3 Human",
                    diagnostic_summary="zero quantity",
                ),
            ],
        )
        issues = _extract_completeness_issues(report)
        # 1 violation metric + 1 conditional + 1 temporal + 1 variant + 1 range = 5
        assert len(issues) == 5
        dims = {i.dimension for i in issues}
        assert "COMPLETENESS" in dims
        assert "TEMPORAL" in dims
        assert "CONSISTENCY" in dims

    def test_extract_outlier_issues(self):
        report = _make_outlier_report(
            findings=[
                OutlierRecordFinding(
                    table_name="expenses",
                    column_name="amount",
                    record_id=1,
                    metric_value=99999.99,
                    iqr_flagged=True,
                    zscore_flagged=True,
                    z_score=5.5,
                    direction="HIGH",
                    severity="HIGH",
                    repair_tier="Tier 3 Human",
                    diagnostic_summary="extreme expense",
                ),
            ]
        )
        issues = _extract_outlier_issues(report)
        assert len(issues) == 1
        assert issues[0].dimension == "OUTLIERS"
        assert issues[0].issue_code == "STATISTICAL_OUTLIER"

    def test_ok_metrics_not_extracted(self):
        """OK status metrics should NOT produce DQIssues."""
        report = _make_completeness_report(
            column_metrics=[
                ColumnCompletenessMetric(
                    table_name="invoices",
                    column_name="id",
                    requirement_level="mandatory",
                    is_nullable_in_db=False,
                    row_count=100,
                    null_count=0,
                    blank_count=0,
                    missing_pct=0.0,
                    status="OK",
                    diagnostic_summary="all good",
                ),
            ],
        )
        issues = _extract_completeness_issues(report)
        assert len(issues) == 0


# ---------------------------------------------------------------------------
# Unit Tests — Sorting
# ---------------------------------------------------------------------------
class TestIssueSorting:
    """Issues sort by (dimension, severity_rank, table, column, code)."""

    def test_sort_by_dimension_then_severity(self):
        issues = [
            DQIssue(
                dimension="OUTLIERS",
                issue_code="X",
                severity="MEDIUM",
                repair_tier="Tier 2 AI-Assist",
                diagnostic_summary="b",
                source_module="outliers",
            ),
            DQIssue(
                dimension="ARABIC_TEXT",
                issue_code="Y",
                severity="HIGH",
                repair_tier="Tier 1 Auto",
                diagnostic_summary="a",
                source_module="arabic_text",
            ),
        ]
        sorted_issues = _sort_issues(issues)
        assert sorted_issues[0].dimension == "ARABIC_TEXT"
        assert sorted_issues[1].dimension == "OUTLIERS"


# ---------------------------------------------------------------------------
# Unit Tests — Markdown Rendering
# ---------------------------------------------------------------------------
class TestMarkdownRendering:
    """Markdown report rendering produces valid structure."""

    def test_render_empty_report(self):
        report = DiagnosisReport(schema_name="test")
        md = render_diagnosis_markdown(report)
        assert "# Pre-Repair Data Quality Baseline" in md
        assert "`test`" in md
        assert "Total Issues" in md

    def test_render_report_with_issues(self):
        issues = [
            DQIssue(
                dimension="COMPLETENESS",
                issue_code="NULL_BLANK_MANDATORY",
                table_name="invoices",
                column_name="total",
                severity="HIGH",
                repair_tier="Tier 1 Auto",
                diagnostic_summary="5 nulls",
                source_module="completeness",
            ),
        ]
        report = DiagnosisReport(schema_name="raw", issues=issues)
        md = render_diagnosis_markdown(report)
        assert "COMPLETENESS" in md
        assert "Tier 1 Auto" in md
        assert "HIGH Severity Issues" in md
        assert "invoices" in md

    def test_render_errors_section(self):
        report = DiagnosisReport(
            schema_name="test",
            errors=["arabic_text: RuntimeError: boom"],
        )
        md = render_diagnosis_markdown(report)
        assert "Diagnosis Errors" in md
        assert "boom" in md


# ---------------------------------------------------------------------------
# Unit Tests — Excel Writing
# ---------------------------------------------------------------------------
class TestExcelWriting:
    """Excel workbook generation and content verification."""

    def test_write_empty_report(self, tmp_path: Path):
        report = DiagnosisReport(schema_name="test")
        xlsx = tmp_path / "test.xlsx"
        result = write_diagnosis_excel(report, xlsx)
        assert result.exists()
        assert result.stat().st_size > 0

        import openpyxl

        wb = openpyxl.load_workbook(result)
        assert "Overview" in wb.sheetnames
        assert "Issues" in wb.sheetnames
        assert "Tier Breakdown" in wb.sheetnames
        assert "Tables" in wb.sheetnames

    def test_write_report_with_issues(self, tmp_path: Path):
        issues = [
            DQIssue(
                dimension="COMPLETENESS",
                issue_code="X",
                table_name="invoices",
                severity="HIGH",
                repair_tier="Tier 1 Auto",
                diagnostic_summary="test",
                source_module="completeness",
            ),
        ]
        report = DiagnosisReport(schema_name="test", issues=issues)
        xlsx = tmp_path / "test.xlsx"
        write_diagnosis_excel(report, xlsx)

        import openpyxl

        wb = openpyxl.load_workbook(xlsx)
        ws = wb["Issues"]
        # Header + 1 data row
        assert ws.max_row == 2

    def test_write_report_with_errors_sheet(self, tmp_path: Path):
        report = DiagnosisReport(
            schema_name="test",
            errors=["some_rule: failed"],
        )
        xlsx = tmp_path / "test.xlsx"
        write_diagnosis_excel(report, xlsx)

        import openpyxl

        wb = openpyxl.load_workbook(xlsx)
        assert "Errors" in wb.sheetnames


# ---------------------------------------------------------------------------
# Unit Tests — Export Facade
# ---------------------------------------------------------------------------
class TestExportArtifacts:
    """Export produces all three files correctly."""

    def test_export_creates_all_files(self, tmp_path: Path):
        report = DiagnosisReport(schema_name="test")
        j = tmp_path / "out.json"
        m = tmp_path / "out.md"
        x = tmp_path / "out.xlsx"
        jp, mp, xp = export_diagnosis_artifacts(
            report, json_path=j, markdown_path=m, xlsx_path=x
        )
        assert jp.exists()
        assert mp.exists()
        assert xp.exists()
        # JSON is valid
        data = json.loads(jp.read_text(encoding="utf-8"))
        assert data["schema_name"] == "test"
        assert data["total_issues"] == 0

    def test_export_same_json_md_path_raises(self, tmp_path: Path):
        report = DiagnosisReport(schema_name="test")
        same = tmp_path / "out.json"
        with pytest.raises(ValueError, match="must resolve to distinct files"):
            export_diagnosis_artifacts(
                report, json_path=same, markdown_path=same, xlsx_path=tmp_path / "x.xlsx"
            )


# ---------------------------------------------------------------------------
# Unit Tests — Invalid Schema
# ---------------------------------------------------------------------------
class TestInvalidSchema:
    """Invalid schema names produce error reports without DB hit."""

    def test_invalid_schema_returns_error_report(self):
        report = run_diagnosis(schema="bad;schema")
        assert report.schema_name == "bad;schema"
        assert len(report.errors) > 0
        assert report.total_issues == 0


class TestErrorIsolation:
    """If one rule raises an exception, diagnoser records it and continues."""

    def test_single_rule_failure_does_not_abort_diagnosis(self, monkeypatch):
        from unittest.mock import MagicMock

        from data_quality import diagnoser

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated arabic failure")

        monkeypatch.setattr(diagnoser, "scan_schema_arabic_text", _boom)
        monkeypatch.setattr(
            diagnoser,
            "scan_schema_duplicates",
            lambda **kw: _make_duplicates_report(),
        )
        monkeypatch.setattr(
            diagnoser,
            "scan_schema_referential",
            lambda **kw: _make_referential_report(),
        )
        monkeypatch.setattr(
            diagnoser,
            "scan_schema_completeness",
            lambda **kw: _make_completeness_report(),
        )
        monkeypatch.setattr(
            diagnoser,
            "scan_schema_outliers",
            lambda **kw: _make_outlier_report(),
        )

        report = run_diagnosis(session=MagicMock(), schema="raw")
        assert report.arabic_report is None
        assert report.duplicates_report is not None
        assert report.referential_report is not None
        assert report.completeness_report is not None
        assert report.outliers_report is not None
        assert len(report.errors) == 1
        assert "arabic_text: RuntimeError: simulated arabic failure" in report.errors[0]


# ---------------------------------------------------------------------------
# Integration Tests
# ---------------------------------------------------------------------------
@pytest.mark.integration
class TestDiagnoserIntegration:
    """Live `raw` schema end-to-end diagnosis."""

    def test_live_diagnosis_raw(self, db_app_session):
        """Full diagnosis completes on `raw` schema with valid DQIssue records."""
        report = run_diagnosis(session=db_app_session, schema="raw")
        assert report.schema_name == "raw"
        assert report.total_issues > 0
        assert report.duration_seconds > 0
        # Every issue has valid schema
        for issue in report.issues:
            assert issue.dimension in {
                "ARABIC_TEXT",
                "COMPLETENESS",
                "CONSISTENCY",
                "DUPLICATES",
                "OUTLIERS",
                "REFERENTIAL",
                "TEMPORAL",
                "TREASURY",
            }
            assert issue.severity in {"HIGH", "MEDIUM", "LOW"}
            assert issue.repair_tier in {"Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"}
            assert issue.diagnostic_summary
            assert issue.source_module
        # Sub-reports populated
        assert report.arabic_report is not None
        assert report.duplicates_report is not None
        assert report.referential_report is not None
        assert report.completeness_report is not None
        assert report.outliers_report is not None

    def test_diagnosis_export_round_trip(self, db_app_session, tmp_path: Path):
        """Scan → export JSON + MD + XLSX → files exist and are non-empty."""
        report = run_diagnosis(session=db_app_session, schema="raw")
        j = tmp_path / "diag.json"
        m = tmp_path / "diag.md"
        x = tmp_path / "diag.xlsx"
        export_diagnosis_artifacts(report, json_path=j, markdown_path=m, xlsx_path=x)
        assert j.exists() and j.stat().st_size > 100
        assert m.exists() and m.stat().st_size > 100
        assert x.exists() and x.stat().st_size > 100
        # Excel opens cleanly
        import openpyxl

        wb = openpyxl.load_workbook(x)
        assert "Overview" in wb.sheetnames
        assert wb["Issues"].max_row > 1

    def test_cli_diagnoser_no_runtime_warning(self, tmp_path: Path):
        """CLI `-W error::RuntimeWarning` exits cleanly with code 0."""
        j = tmp_path / "diag.json"
        m = tmp_path / "diag.md"
        x = tmp_path / "diag.xlsx"
        result = subprocess.run(
            [
                sys.executable,
                "-W",
                "error::RuntimeWarning",
                "-m",
                "data_quality.diagnoser",
                "--schema",
                "raw",
                "--json-out",
                str(j),
                "--md-out",
                str(m),
                "--xlsx-out",
                str(x),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(Path(__file__).resolve().parent.parent),
            env={
                **__import__("os").environ,
                "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
            },
        )
        assert result.returncode == 0, result.stderr
        assert j.exists()
        assert m.exists()
        assert x.exists()


class TestCodeRabbitFixesUnit:
    """Regression tests for PR #9 CodeRabbit findings."""

    def test_in_place_issue_mutation_syncs_counts_on_render(self):
        report = DiagnosisReport(schema_name="test")
        report.issues.append(
            DQIssue(
                dimension="COMPLETENESS",
                issue_code="X",
                table_name="invoices",
                severity="HIGH",
                repair_tier="Tier 1 Auto",
                diagnostic_summary="expected A | observed B",
                source_module="completeness",
            )
        )
        md = render_diagnosis_markdown(report)
        assert report.total_issues == 1
        assert report.counts_by_severity == {"HIGH": 1}
        assert "**1**" in md
        assert r"expected A \| observed B" in md

    def test_invoice_item_id_and_altered_treasury_preserved(self):
        from data_quality.rules.referential import AlteredTreasuryMovement

        report = _make_referential_report(
            arithmetic_discrepancies=[
                ArithmeticDiscrepancy(
                    invoice_id=10,
                    invoice_item_id=77,
                    check_code="LINE_TOTAL_MISMATCH",
                    expected_value=100.0,
                    actual_value=90.0,
                    variance=-10.0,
                    severity="HIGH",
                    diagnostic_summary="item mismatch",
                ),
            ],
            altered_treasury_movements=[
                AlteredTreasuryMovement(
                    entity_type="expense",
                    action="DELETE",
                    event_count=2,
                    still_existing_count=0,
                    deleted_or_missing_count=2,
                    diagnostic_summary="2 deleted expenses",
                ),
            ],
        )
        issues = _extract_referential_issues(report)
        item_issue = next(i for i in issues if i.issue_code == "LINE_TOTAL_MISMATCH")
        assert item_issue.table_name == "invoice_items"
        assert item_issue.record_id == 77
        treasury_issue = next(i for i in issues if i.issue_code == "ALTERED_EXPENSE_DELETE")
        assert treasury_issue.dimension == "TREASURY"
        assert treasury_issue.severity == "HIGH"

    def test_temporal_issue_preserves_column_pair(self):
        report = _make_completeness_report(
            temporal_violations=[
                TemporalBoundsViolation(
                    table_name="customers",
                    record_id=2,
                    issue_code="UPDATED_BEFORE_CREATED",
                    column_pair="updated_at < created_at",
                    severity="MEDIUM",
                    repair_tier="Tier 1 Auto",
                    diagnostic_summary="updated before created",
                ),
            ],
        )
        issues = _extract_completeness_issues(report)
        assert issues[0].column_name == "updated_at < created_at"

    def test_export_xlsx_collision_raises_before_writing(self, tmp_path: Path):
        report = DiagnosisReport(schema_name="test")
        j = tmp_path / "out.json"
        m = tmp_path / "out.md"
        with pytest.raises(ValueError, match="distinct file"):
            export_diagnosis_artifacts(report, json_path=j, markdown_path=m, xlsx_path=j)
        assert not j.exists()
        assert not m.exists()

        with pytest.raises(ValueError, match="distinct file"):
            export_diagnosis_artifacts(report, json_path=j, markdown_path=m, xlsx_path=m)
        assert not j.exists()
        assert not m.exists()

    def test_subreport_errors_propagated(self, monkeypatch):
        from unittest.mock import MagicMock

        from data_quality import diagnoser

        monkeypatch.setattr(
            diagnoser,
            "scan_schema_arabic_text",
            lambda **kw: _make_arabic_report(errors=["customers.name: SQL_QUERY_FAILED"]),
        )
        monkeypatch.setattr(diagnoser, "scan_schema_duplicates", lambda **kw: _make_duplicates_report())
        monkeypatch.setattr(diagnoser, "scan_schema_referential", lambda **kw: _make_referential_report())
        monkeypatch.setattr(diagnoser, "scan_schema_completeness", lambda **kw: _make_completeness_report())
        monkeypatch.setattr(diagnoser, "scan_schema_outliers", lambda **kw: _make_outlier_report())

        rep = run_diagnosis(session=MagicMock(), schema="raw")
        assert rep.errors == ["arabic_text: customers.name: SQL_QUERY_FAILED"]
