# data_quality/diagnoser.py
"""
P2-T06: Pre-Repair Data Quality Diagnoser.

Orchestrates every Phase 2 diagnostic rule module against a PostgreSQL schema
(default `raw`) and flattens the heterogeneous findings into a single typed
`DQIssue` catalogue.  Each issue carries a DQ dimension, severity, repair tier,
and human-readable summary — ready for the reporter to export.

Guarantees:
- Read-only: never mutates database state.
- Zero PII: all summaries use redacted IDs from upstream rule modules.
- Error-resilient: if one rule module raises, the error is captured and the
  diagnoser continues with remaining modules.
- Deterministic ordering: issues sorted by (dimension, severity, table, column).
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from config.logging_config import get_logger, log_execution, setup_logging
from config.settings import PROJECT_ROOT
from data_quality.rules.arabic_text import (
    ArabicScanReport,
    scan_schema_arabic_text,
)
from data_quality.rules.completeness import (
    CompletenessScanReport,
    scan_schema_completeness,
)
from data_quality.rules.duplicates import (
    DuplicateScanReport,
    scan_schema_duplicates,
)
from data_quality.rules.outliers import (
    OutlierScanReport,
    scan_schema_outliers,
)
from data_quality.rules.referential import (
    ReferentialScanReport,
    scan_schema_referential,
)
from db.connection import get_app_session
from db.queries import begin_repeatable_read_sync, validate_schema_name

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Shared Types
# ---------------------------------------------------------------------------
RepairTier = Literal["Tier 1 Auto", "Tier 2 AI-Assist", "Tier 3 Human"]
SeverityLevel = Literal["HIGH", "MEDIUM", "LOW"]
DQDimension = Literal[
    "ARABIC_TEXT",
    "COMPLETENESS",
    "CONSISTENCY",
    "DUPLICATES",
    "OUTLIERS",
    "REFERENTIAL",
    "TEMPORAL",
    "TREASURY",
]

_SEVERITY_ORDER: dict[str, int] = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}

DEFAULT_DIAGNOSIS_JSON_PATH = PROJECT_ROOT / "reports" / "dq_diagnosis_baseline.json"
DEFAULT_DIAGNOSIS_MD_PATH = PROJECT_ROOT / "reports" / "dq_diagnosis_baseline.md"
DEFAULT_DIAGNOSIS_XLSX_PATH = PROJECT_ROOT / "reports" / "dq_diagnosis_baseline.xlsx"


# ---------------------------------------------------------------------------
# DQIssue — unified issue record
# ---------------------------------------------------------------------------
class DQIssue(BaseModel):
    """Single data-quality issue flattened from any Phase 2 rule module."""

    dimension: DQDimension
    issue_code: str
    table_name: str | None = None
    column_name: str | None = None
    record_id: int | str | None = None
    severity: SeverityLevel
    repair_tier: RepairTier
    diagnostic_summary: str
    source_module: str


# ---------------------------------------------------------------------------
# DiagnosisReport — full baseline catalogue
# ---------------------------------------------------------------------------
class DiagnosisReport(BaseModel):
    """Complete pre-repair data-quality diagnosis across all Phase 2 rules."""

    schema_name: str
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    duration_seconds: float = 0.0
    total_issues: int = 0
    issues: list[DQIssue] = Field(default_factory=list)

    # Per-report references (None when that rule was skipped or errored)
    arabic_report: ArabicScanReport | None = None
    duplicates_report: DuplicateScanReport | None = None
    referential_report: ReferentialScanReport | None = None
    completeness_report: CompletenessScanReport | None = None
    outliers_report: OutlierScanReport | None = None

    # Aggregate counts
    counts_by_dimension: dict[str, int] = Field(default_factory=dict)
    counts_by_severity: dict[str, int] = Field(default_factory=dict)
    counts_by_tier: dict[str, int] = Field(default_factory=dict)
    counts_by_table: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)

    def sync_counts(self) -> DiagnosisReport:
        """Recompute aggregate count maps from `self.issues`."""
        self.total_issues = len(self.issues)
        self.counts_by_dimension = dict(
            sorted(Counter(i.dimension for i in self.issues).items())
        )
        self.counts_by_severity = dict(
            sorted(Counter(i.severity for i in self.issues).items())
        )
        self.counts_by_tier = dict(
            sorted(Counter(i.repair_tier for i in self.issues).items())
        )
        tbl_ctr: Counter[str] = Counter()
        for i in self.issues:
            if i.table_name:
                tbl_ctr[i.table_name] += 1
        self.counts_by_table = dict(sorted(tbl_ctr.items()))
        return self

    @model_validator(mode="after")
    def _sync_counts(self) -> DiagnosisReport:
        return self.sync_counts()


# ---------------------------------------------------------------------------
# Private Extraction Helpers — flatten each report into DQIssues
# ---------------------------------------------------------------------------
def _extract_arabic_issues(report: ArabicScanReport) -> list[DQIssue]:
    """Extract DQIssues from Arabic text diagnostics."""
    issues: list[DQIssue] = []
    for col_result in report.columns:
        for finding in col_result.issues:
            issues.append(
                DQIssue(
                    dimension="ARABIC_TEXT",
                    issue_code=finding.issue_code,
                    table_name=finding.table_name,
                    column_name=finding.column_name,
                    record_id=finding.record_id,
                    severity=finding.severity,
                    repair_tier=finding.repair_tier,
                    diagnostic_summary=finding.diagnostic_summary,
                    source_module="arabic_text",
                )
            )
        for group in col_result.numeral_inconsistencies:
            issues.append(
                DQIssue(
                    dimension="ARABIC_TEXT",
                    issue_code="NUMERAL_INCONSISTENCY",
                    table_name=group.table_name,
                    column_name=group.column_name,
                    severity="LOW",
                    repair_tier="Tier 1 Auto",
                    diagnostic_summary=group.diagnostic_summary,
                    source_module="arabic_text",
                )
            )
    return issues


def _extract_duplicate_issues(report: DuplicateScanReport) -> list[DQIssue]:
    """Extract DQIssues from duplicate detection diagnostics."""
    issues: list[DQIssue] = []
    for cluster in report.duplicate_clusters:
        issues.append(
            DQIssue(
                dimension="DUPLICATES",
                issue_code=f"DUPLICATE_{cluster.match_rule.upper()}",
                table_name=cluster.table_name,
                column_name=cluster.column_name,
                severity="MEDIUM",
                repair_tier=cluster.repair_tier,
                diagnostic_summary=cluster.diagnostic_summary,
                source_module="duplicates",
            )
        )
    for phone in report.dirty_phones:
        issues.append(
            DQIssue(
                dimension="DUPLICATES",
                issue_code=phone.issue_code,
                table_name=phone.table_name,
                column_name=phone.column_name,
                record_id=phone.record_id,
                severity=phone.severity,
                repair_tier=phone.repair_tier,
                diagnostic_summary=phone.diagnostic_summary,
                source_module="duplicates",
            )
        )
    for match in report.manual_catalog_matches:
        issues.append(
            DQIssue(
                dimension="DUPLICATES",
                issue_code=f"CATALOG_MATCH_{match.match_rule.upper()}",
                table_name=match.source_table,
                record_id=match.source_record_id,
                severity="MEDIUM",
                repair_tier=match.repair_tier,
                diagnostic_summary=match.diagnostic_summary,
                source_module="duplicates",
            )
        )
    for orphan in report.orphan_references:
        issues.append(
            DQIssue(
                dimension="REFERENTIAL",
                issue_code="ORPHAN_REFERENCE",
                table_name=orphan.child_table,
                column_name=orphan.child_column,
                record_id=orphan.child_record_id,
                severity=orphan.severity,
                diagnostic_summary=orphan.diagnostic_summary,
                repair_tier="Tier 3 Human",
                source_module="duplicates",
            )
        )
    return issues


def _extract_referential_issues(report: ReferentialScanReport) -> list[DQIssue]:
    """Extract DQIssues from referential integrity diagnostics."""
    issues: list[DQIssue] = []
    for orphan in report.orphan_findings:
        issues.append(
            DQIssue(
                dimension="REFERENTIAL",
                issue_code="FK_ORPHAN",
                table_name=orphan.child_table,
                column_name=", ".join(orphan.child_columns),
                record_id=orphan.child_record_id,
                severity=orphan.severity,
                repair_tier=orphan.repair_tier,
                diagnostic_summary=orphan.diagnostic_summary,
                source_module="referential",
            )
        )
    for disc in report.arithmetic_discrepancies:
        is_item = disc.invoice_item_id is not None
        issues.append(
            DQIssue(
                dimension="CONSISTENCY",
                issue_code=disc.check_code,
                table_name="invoice_items" if is_item else "invoices",
                record_id=disc.invoice_item_id if is_item else disc.invoice_id,
                severity=disc.severity,
                repair_tier=disc.repair_tier,
                diagnostic_summary=disc.diagnostic_summary,
                source_module="referential",
            )
        )
    for finding in report.cancelled_order_findings:
        issues.append(
            DQIssue(
                dimension="CONSISTENCY",
                issue_code=finding.issue_code,
                table_name="invoices",
                record_id=finding.invoice_id,
                severity=finding.severity,
                repair_tier=finding.repair_tier,
                diagnostic_summary=finding.diagnostic_summary,
                source_module="referential",
            )
        )
    for movement in report.altered_treasury_movements:
        issues.append(
            DQIssue(
                dimension="TREASURY",
                issue_code=f"ALTERED_{movement.entity_type.upper()}_{movement.action.upper()}",
                table_name="audit_logs",
                column_name=movement.entity_type,
                severity="HIGH" if movement.deleted_or_missing_count > 0 else "MEDIUM",
                repair_tier="Tier 3 Human",
                diagnostic_summary=movement.diagnostic_summary,
                source_module="referential",
            )
        )
    for anomaly in report.treasury_amount_anomalies:
        issues.append(
            DQIssue(
                dimension="TREASURY",
                issue_code=anomaly.issue_code,
                table_name=anomaly.table_name,
                record_id=anomaly.record_id,
                severity=anomaly.severity,
                repair_tier=anomaly.repair_tier,
                diagnostic_summary=anomaly.diagnostic_summary,
                source_module="referential",
            )
        )
    return issues


def _extract_completeness_issues(report: CompletenessScanReport) -> list[DQIssue]:
    """Extract DQIssues from completeness audit diagnostics."""
    issues: list[DQIssue] = []
    for metric in report.column_metrics:
        if metric.status == "VIOLATION":
            tier = metric.repair_tier or "Tier 3 Human"
            sev: SeverityLevel = "HIGH" if metric.requirement_level == "mandatory" else "MEDIUM"
            issues.append(
                DQIssue(
                    dimension="COMPLETENESS",
                    issue_code=f"NULL_BLANK_{metric.requirement_level.upper()}",
                    table_name=metric.table_name,
                    column_name=metric.column_name,
                    severity=sev,
                    repair_tier=tier,
                    diagnostic_summary=metric.diagnostic_summary,
                    source_module="completeness",
                )
            )
    for viol in report.conditional_violations:
        issues.append(
            DQIssue(
                dimension="COMPLETENESS",
                issue_code=f"CONDITIONAL_NULL_{viol.rule_name.upper()}",
                table_name=viol.table_name,
                column_name=viol.column_name,
                record_id=viol.record_id,
                severity=viol.severity,
                repair_tier=viol.repair_tier,
                diagnostic_summary=viol.diagnostic_summary,
                source_module="completeness",
            )
        )
    for tv in report.temporal_violations:
        issues.append(
            DQIssue(
                dimension="TEMPORAL",
                issue_code=tv.issue_code,
                table_name=tv.table_name,
                column_name=tv.column_pair,
                record_id=tv.record_id,
                severity=tv.severity,
                repair_tier=tv.repair_tier,
                diagnostic_summary=tv.diagnostic_summary,
                source_module="completeness",
            )
        )
    for cv in report.code_variant_groups:
        if cv.variant_count > 1:
            issues.append(
                DQIssue(
                    dimension="CONSISTENCY",
                    issue_code="CODE_VARIANT_INCONSISTENCY",
                    table_name=cv.table_name,
                    column_name=cv.column_name,
                    severity="LOW",
                    repair_tier=cv.repair_tier,
                    diagnostic_summary=cv.diagnostic_summary,
                    source_module="completeness",
                )
            )
    for rv in report.range_violations:
        issues.append(
            DQIssue(
                dimension="CONSISTENCY",
                issue_code=rv.issue_code,
                table_name=rv.table_name,
                column_name=rv.column_name,
                record_id=rv.record_id,
                severity=rv.severity,
                repair_tier=rv.repair_tier,
                diagnostic_summary=rv.diagnostic_summary,
                source_module="completeness",
            )
        )
    return issues


def _extract_outlier_issues(report: OutlierScanReport) -> list[DQIssue]:
    """Extract DQIssues from outlier detection diagnostics."""
    issues: list[DQIssue] = []
    for finding in report.findings:
        issues.append(
            DQIssue(
                dimension="OUTLIERS",
                issue_code="STATISTICAL_OUTLIER",
                table_name=finding.table_name,
                column_name=finding.column_name,
                record_id=finding.record_id,
                severity=finding.severity,
                repair_tier=finding.repair_tier,
                diagnostic_summary=finding.diagnostic_summary,
                source_module="outliers",
            )
        )
    return issues


def _sort_issues(issues: list[DQIssue]) -> list[DQIssue]:
    """Sort issues by (dimension, severity-rank, table, column, issue_code)."""
    return sorted(
        issues,
        key=lambda i: (
            i.dimension,
            _SEVERITY_ORDER.get(i.severity, 9),
            i.table_name or "",
            i.column_name or "",
            i.issue_code,
        ),
    )


# ---------------------------------------------------------------------------
# Public Diagnostic Orchestrator
# ---------------------------------------------------------------------------
@log_execution("data_quality.diagnoser")
def run_diagnosis(
    session: Session | None = None,
    *,
    schema: str = "raw",
) -> DiagnosisReport:
    """
    Run all Phase 2 rule modules against `schema` and produce a unified
    `DiagnosisReport` cataloguing every detected issue.

    Each rule module runs independently — a failure in one does not block others.
    """
    try:
        validate_schema_name(schema)
    except ValueError as exc:
        logger.warning("Invalid schema requested for diagnosis (%s)", exc)
        return DiagnosisReport(
            schema_name=schema,
            errors=[f"invalid_schema: {exc}"],
        )

    t0 = time.monotonic()
    all_issues: list[DQIssue] = []
    errors: list[str] = []

    arabic_report: ArabicScanReport | None = None
    duplicates_report: DuplicateScanReport | None = None
    referential_report: ReferentialScanReport | None = None
    completeness_report: CompletenessScanReport | None = None
    outliers_report: OutlierScanReport | None = None

    def _run_isolated(active_session: Session, fn: Any) -> Any:
        begin_nested = getattr(active_session, "begin_nested", None)
        if callable(begin_nested):
            with begin_nested():
                return fn()
        return fn()

    def _run(active_session: Session) -> None:
        nonlocal arabic_report, duplicates_report, referential_report
        nonlocal completeness_report, outliers_report

        begin_repeatable_read_sync(active_session)

        # 1. Arabic text diagnostics
        try:
            arabic_report = _run_isolated(
                active_session,
                lambda: scan_schema_arabic_text(session=active_session, schema=schema),
            )
            all_issues.extend(_extract_arabic_issues(arabic_report))
            errors.extend(f"arabic_text: {err}" for err in arabic_report.errors)
            logger.info("Arabic scan: %d issues", sum(len(c.issues) for c in arabic_report.columns))
        except Exception as exc:  # noqa: BLE001
            msg = f"arabic_text: {type(exc).__name__}: {exc}"
            logger.error("Diagnosis rule failure — %s", msg)
            errors.append(msg)

        # 2. Duplicate detection
        try:
            duplicates_report = _run_isolated(
                active_session,
                lambda: scan_schema_duplicates(session=active_session, schema=schema),
            )
            all_issues.extend(_extract_duplicate_issues(duplicates_report))
            errors.extend(f"duplicates: {err}" for err in duplicates_report.errors)
            logger.info(
                "Duplicate scan: %d clusters, %d dirty phones, %d catalog matches",
                len(duplicates_report.duplicate_clusters),
                len(duplicates_report.dirty_phones),
                len(duplicates_report.manual_catalog_matches),
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"duplicates: {type(exc).__name__}: {exc}"
            logger.error("Diagnosis rule failure — %s", msg)
            errors.append(msg)

        # 3. Referential integrity + financial audit
        try:
            referential_report = _run_isolated(
                active_session,
                lambda: scan_schema_referential(session=active_session, schema=schema),
            )
            all_issues.extend(_extract_referential_issues(referential_report))
            errors.extend(f"referential: {err}" for err in referential_report.errors)
            logger.info(
                "Referential scan: %d orphans, %d arithmetic, %d cancelled, %d treasury",
                len(referential_report.orphan_findings),
                len(referential_report.arithmetic_discrepancies),
                len(referential_report.cancelled_order_findings),
                len(referential_report.treasury_amount_anomalies),
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"referential: {type(exc).__name__}: {exc}"
            logger.error("Diagnosis rule failure — %s", msg)
            errors.append(msg)

        # 4. Completeness + temporal + range audit
        try:
            completeness_report = _run_isolated(
                active_session,
                lambda: scan_schema_completeness(session=active_session, schema=schema),
            )
            all_issues.extend(_extract_completeness_issues(completeness_report))
            errors.extend(f"completeness: {err}" for err in completeness_report.errors)
            logger.info(
                "Completeness scan: %d metric violations, %d conditional, %d temporal, %d range",
                sum(1 for m in completeness_report.column_metrics if m.status == "VIOLATION"),
                len(completeness_report.conditional_violations),
                len(completeness_report.temporal_violations),
                len(completeness_report.range_violations),
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"completeness: {type(exc).__name__}: {exc}"
            logger.error("Diagnosis rule failure — %s", msg)
            errors.append(msg)

        # 5. Statistical outlier detection
        try:
            outliers_report = _run_isolated(
                active_session,
                lambda: scan_schema_outliers(session=active_session, schema=schema),
            )
            all_issues.extend(_extract_outlier_issues(outliers_report))
            errors.extend(f"outliers: {err}" for err in outliers_report.errors)
            logger.info(
                "Outlier scan: %d findings across %d metrics",
                len(outliers_report.findings),
                len(outliers_report.summaries),
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"outliers: {type(exc).__name__}: {exc}"
            logger.error("Diagnosis rule failure — %s", msg)
            errors.append(msg)

    if session is None:
        with get_app_session() as app_session:
            _run(app_session)
    else:
        _run(session)

    duration = time.monotonic() - t0
    sorted_issues = _sort_issues(all_issues)

    report = DiagnosisReport(
        schema_name=schema,
        duration_seconds=round(duration, 2),
        issues=sorted_issues,
        arabic_report=arabic_report,
        duplicates_report=duplicates_report,
        referential_report=referential_report,
        completeness_report=completeness_report,
        outliers_report=outliers_report,
        errors=errors,
    )

    logger.info(
        "Diagnosis '%s' complete: %d total issues (%d HIGH, %d MEDIUM, %d LOW) in %.1fs — %d errors",
        schema,
        report.total_issues,
        report.counts_by_severity.get("HIGH", 0),
        report.counts_by_severity.get("MEDIUM", 0),
        report.counts_by_severity.get("LOW", 0),
        duration,
        len(errors),
    )
    return report


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------
def _cli_main() -> int:
    setup_logging()
    parser = argparse.ArgumentParser(
        description="P2-T06: Run all Phase 2 DQ rules and produce baseline diagnosis report.",
    )
    parser.add_argument("--schema", default="raw", help="PostgreSQL schema (default: raw)")
    parser.add_argument(
        "--json-out",
        type=Path,
        default=DEFAULT_DIAGNOSIS_JSON_PATH,
        help="JSON report output path",
    )
    parser.add_argument(
        "--md-out",
        type=Path,
        default=DEFAULT_DIAGNOSIS_MD_PATH,
        help="Markdown report output path",
    )
    parser.add_argument(
        "--xlsx-out",
        type=Path,
        default=DEFAULT_DIAGNOSIS_XLSX_PATH,
        help="Excel report output path",
    )
    args = parser.parse_args()

    try:
        validate_schema_name(args.schema)
    except ValueError as exc:
        logger.error("Invalid schema: %s", exc)
        return 2

    report = run_diagnosis(schema=args.schema)

    # Lazy import reporter to keep diagnoser importable without openpyxl for unit tests
    from data_quality.reporter import export_diagnosis_artifacts

    export_diagnosis_artifacts(
        report,
        json_path=args.json_out,
        markdown_path=args.md_out,
        xlsx_path=args.xlsx_out,
    )
    return 0 if not report.errors else 1


if __name__ == "__main__":
    sys.exit(_cli_main())
