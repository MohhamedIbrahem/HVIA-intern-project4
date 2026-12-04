# analytics/retention.py
"""
P4-T03 (Part 2): Repeat Purchase, Cohort Retention & Next Best Action Engine.

Read-only analytics module operating strictly on the `analytics` star schema
(`dim_customers`, `fact_invoices`) or equivalent in-memory record sequences / DataFrames.

Non-Negotiable Guarantees:
- Strictly queries only the `analytics` schema (`PermissionError` otherwise).
- Excludes cancelled/draft invoices by default (`is_valid_order IS TRUE`).
- Reuses `analytics.rfm.analyze_rfm_from_records` for Next Best Action alignment.
- Preserves `NaN` (`None` in JSON / `np.nan` in DataFrames) for 1-purchase customers'
  `inter_purchase_days`.
- Zero personal PII emitted (pseudonymous `Customer #<id>` labels only).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session

from analytics._common import (
    MONEY_SCALE,
    PCT_SCALE,
    SHARE_SCALE,
    df_from_models,
    execute_in_readonly_snapshot,
    filter_customer_invoices,
    load_customer_and_invoice_tables,
    normalize_customer_metadata,
    normalize_id_tuple,
    validate_analytics_schema,
)
from analytics.rfm import (
    CustomerRFMFilter,
    RFMAnalysisReport,
    RFMSegment,
    analyze_rfm_from_records,
)
from config.logging_config import get_logger, log_execution

logger = get_logger("analytics.retention")

CohortGranularity = Literal["monthly", "weekly"]

NextBestActionTag = Literal[
    "VIP Loyalty & Early Access",
    "Cross-Sell & Bundle Upsell",
    "Second-Purchase Welcome Offer",
    "Frequency Nudge & Tier Incentive",
    "Targeted Win-Back Campaign",
    "Re-Engagement Discount",
]


# ---------------------------------------------------------------------------
# Pydantic Filters & Output Models
# ---------------------------------------------------------------------------
class RetentionFilter(BaseModel):
    """Validated filter specification for customer repeat & cohort retention analytics."""

    date_from: date | None = None
    date_to: date | None = None
    as_of_date: date | None = None
    branch_ids: tuple[int, ...] | None = None
    include_cancelled: bool = False
    include_archived: bool = False

    @field_validator("branch_ids", mode="before")
    @classmethod
    def _coerce_branch_ids(cls, value: Any) -> tuple[int, ...] | None:
        return normalize_id_tuple(value)

    @model_validator(mode="after")
    def _validate_dates(self) -> RetentionFilter:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from must be <= date_to (got {self.date_from} > {self.date_to})"
            )
        if (
            self.as_of_date is not None
            and self.date_from is not None
            and self.as_of_date < self.date_from
        ):
            raise ValueError(
                f"as_of_date must be >= date_from (got {self.as_of_date} < {self.date_from})"
            )
        return self


class CustomerRetentionRecord(BaseModel):
    """Per-customer repeat status, inter-purchase cadence, and Next Best Action tag."""

    customer_id: int
    customer_label: str
    valid_order_count: int
    is_repeat_customer: bool
    first_purchase_date: date
    last_purchase_date: date
    recency_days: int
    total_spend: Decimal
    inter_purchase_days: float | None = None
    rfm_segment: RFMSegment
    next_best_action: NextBestActionTag
    action_reason: str


class CohortRetentionRow(BaseModel):
    """Single acquisition cohort row across sequential retention periods `0..k`."""

    granularity: CohortGranularity
    cohort_label: str
    cohort_start: date
    cohort_size: int
    period_counts: dict[int, int]
    retention_pct_by_period: dict[int, Decimal]


class RetentionAnalysisReport(BaseModel):
    """Complete P4-T03 repeat rate, inter-purchase cadence, cohort matrix & NBA report."""

    analytics_schema: str = "analytics"
    filters: RetentionFilter
    as_of_date: date | None = None
    total_active_customers: int = 0
    repeat_customer_count: int = 0
    single_purchase_customer_count: int = 0
    repeat_purchase_rate: Decimal = Decimal("0.0000")
    repeat_purchase_rate_pct: Decimal = Decimal("0.00")
    avg_inter_purchase_days: float | None = None
    median_inter_purchase_days: float | None = None
    customers: list[CustomerRetentionRecord] = Field(default_factory=list)
    monthly_cohorts: list[CohortRetentionRow] = Field(default_factory=list)
    weekly_cohorts: list[CohortRetentionRow] = Field(default_factory=list)
    next_best_action_counts: dict[str, int] = Field(default_factory=dict)

    def customer_retention_df(self) -> pd.DataFrame:
        df = df_from_models(self.customers, CustomerRetentionRecord)
        df["inter_purchase_days"] = pd.to_numeric(df["inter_purchase_days"], errors="coerce")
        return df

    @staticmethod
    def _cohort_matrix_df(
        rows: list[CohortRetentionRow],
        *,
        use_pct: bool,
    ) -> pd.DataFrame:
        if not rows:
            return pd.DataFrame()
        max_period = max(
            (max(r.period_counts.keys()) for r in rows if r.period_counts),
            default=0,
        )
        records: list[dict[str, Any]] = []
        for row in rows:
            rec: dict[str, Any] = {
                "cohort_label": row.cohort_label,
                "cohort_size": row.cohort_size,
            }
            for p in range(max_period + 1):
                if use_pct:
                    val = row.retention_pct_by_period.get(p)
                    rec[f"period_{p}"] = float(val) if val is not None else np.nan
                else:
                    cnt = row.period_counts.get(p)
                    rec[f"period_{p}"] = float(cnt) if cnt is not None else np.nan
            records.append(rec)
        return pd.DataFrame(records).set_index("cohort_label")

    def monthly_cohort_counts_df(self) -> pd.DataFrame:
        return self._cohort_matrix_df(self.monthly_cohorts, use_pct=False)

    def monthly_cohort_retention_df(self) -> pd.DataFrame:
        return self._cohort_matrix_df(self.monthly_cohorts, use_pct=True)

    def weekly_cohort_counts_df(self) -> pd.DataFrame:
        return self._cohort_matrix_df(self.weekly_cohorts, use_pct=False)

    def weekly_cohort_retention_df(self) -> pd.DataFrame:
        return self._cohort_matrix_df(self.weekly_cohorts, use_pct=True)

    def next_best_action_summary_df(self) -> pd.DataFrame:
        if not self.next_best_action_counts:
            return pd.DataFrame(columns=["next_best_action", "customer_count"])
        rows = [
            {"next_best_action": tag, "customer_count": count}
            for tag, count in sorted(
                self.next_best_action_counts.items(),
                key=lambda kv: (-kv[1], kv[0]),
            )
        ]
        return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Pure Deterministic Cohort & Next Best Action Helpers
# ---------------------------------------------------------------------------
def _period_start_and_label(d: date, granularity: CohortGranularity) -> tuple[date, str]:
    if granularity == "monthly":
        start = date(d.year, d.month, 1)
        return start, f"{d.year:04d}-{d.month:02d}"
    start = d - timedelta(days=d.weekday())
    iso_year, iso_week, _ = start.isocalendar()
    return start, f"{iso_year:04d}-W{iso_week:02d}"


def _period_offset(cohort_start: date, order_start: date, granularity: CohortGranularity) -> int:
    if granularity == "monthly":
        return (order_start.year - cohort_start.year) * 12 + (order_start.month - cohort_start.month)
    return (order_start - cohort_start).days // 7


def _build_cohort_rows(
    orders_by_customer: dict[int, list[dict[str, Any]]],
    *,
    ref_date: date,
    granularity: CohortGranularity,
) -> list[CohortRetentionRow]:
    if not orders_by_customer:
        return []

    ref_period_start, _ = _period_start_and_label(ref_date, granularity)
    cohort_members: dict[date, set[int]] = defaultdict(set)
    cohort_labels: dict[date, str] = {}
    cohort_period_active: dict[date, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))

    for cid, cust_orders in orders_by_customer.items():
        first_d = min(inv["cairo_date"] for inv in cust_orders)
        c_start, c_label = _period_start_and_label(first_d, granularity)
        cohort_members[c_start].add(cid)
        cohort_labels[c_start] = c_label
        for inv in cust_orders:
            o_start, _ = _period_start_and_label(inv["cairo_date"], granularity)
            offset = _period_offset(c_start, o_start, granularity)
            if offset >= 0:
                cohort_period_active[c_start][offset].add(cid)

    rows: list[CohortRetentionRow] = []
    for c_start in sorted(cohort_members):
        size = len(cohort_members[c_start])
        max_reachable = max(0, _period_offset(c_start, ref_period_start, granularity))
        period_counts: dict[int, int] = {}
        retention_pct: dict[int, Decimal] = {}
        active_map = cohort_period_active[c_start]
        for k in range(max_reachable + 1):
            cnt = len(active_map.get(k, set()))
            period_counts[k] = cnt
            retention_pct[k] = (Decimal(cnt) / Decimal(size) * Decimal(100)).quantize(SHARE_SCALE)
        rows.append(
            CohortRetentionRow(
                granularity=granularity,
                cohort_label=cohort_labels[c_start],
                cohort_start=c_start,
                cohort_size=size,
                period_counts=period_counts,
                retention_pct_by_period=retention_pct,
            )
        )
    return rows


def assign_next_best_action(
    segment: RFMSegment,
    *,
    is_repeat_customer: bool,
    recency_days: int,
    inter_purchase_days: float | None,
    global_avg_gap: float | None,
) -> tuple[NextBestActionTag, str]:
    """Deterministically select a Next Best Action recommendation from RFM + purchase cadence."""
    expected_gap = inter_purchase_days if inter_purchase_days is not None else global_avg_gap
    is_overdue = expected_gap is not None and recency_days > max(7.0, expected_gap * 1.5)

    if segment == "Champions":
        if not is_repeat_customer:
            return (
                "Second-Purchase Welcome Offer",
                "High-spend recent first-time buyer; incentivize conversion into a repeat customer.",
            )
        return (
            "VIP Loyalty & Early Access",
            "High recency, frequency, and spend qualify customer for VIP perks and early drops.",
        )
    if segment == "Loyal":
        if not is_repeat_customer:
            return (
                "Second-Purchase Welcome Offer",
                "Recent first-time buyer; incentivize conversion into a repeat customer.",
            )
        if is_overdue:
            return (
                "Frequency Nudge & Tier Incentive",
                "Loyal repeat buyer past typical repurchase window; prompt next order with tier perk.",
            )
        return (
            "Cross-Sell & Bundle Upsell",
            "Consistent repeat buyer; recommend complementary seasonal bundles.",
        )
    if segment == "New Customers":
        if is_repeat_customer:
            if is_overdue:
                return (
                    "Frequency Nudge & Tier Incentive",
                    "Recent repeat buyer showing longer gap; prompt next order with tier perk.",
                )
            return (
                "Cross-Sell & Bundle Upsell",
                "Recent repeat buyer; recommend complementary product bundles.",
            )
        return (
            "Second-Purchase Welcome Offer",
            "Recent first-time buyer; incentivize conversion into a repeat customer.",
        )
    if segment == "Potential Loyalist":
        if not is_repeat_customer:
            return (
                "Second-Purchase Welcome Offer",
                "Single-order customer within recent window; target second-order conversion.",
            )
        return (
            "Frequency Nudge & Tier Incentive",
            "Growing repeat cadence; encourage higher order frequency toward Loyal tier.",
        )
    if segment == "At Risk":
        return (
            "Targeted Win-Back Campaign",
            f"Previously active buyer inactive for {recency_days} days; prioritize win-back outreach.",
        )
    return (
        "Re-Engagement Discount",
        f"Low engagement and {recency_days} days since last order; test reactivation incentive.",
    )


# ---------------------------------------------------------------------------
# Public API — Record & Database Entry Points
# ---------------------------------------------------------------------------
def analyze_retention_from_records(
    customers: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    *,
    retention_filter: RetentionFilter | None = None,
    rfm_report: RFMAnalysisReport | None = None,
    analytics_schema: str = "analytics",
) -> RetentionAnalysisReport:
    """
    Compute repeat purchase rate, inter-purchase cadence, cohort matrices, and NBA tags.

    When `rfm_report` is supplied, its schema, scope filters, and effective
    `as_of_date` must match the retention analysis scope (raises `ValueError` otherwise).
    """
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = retention_filter or RetentionFilter()

    cust_meta = normalize_customer_metadata(customers)
    scoped_invoices = filter_customer_invoices(
        invoices,
        cust_meta,
        date_from=flt.date_from,
        date_to=flt.date_to,
        as_of_date=flt.as_of_date,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
        include_archived=flt.include_archived,
    )

    if not scoped_invoices:
        return RetentionAnalysisReport(
            analytics_schema=safe_schema,
            filters=flt,
            as_of_date=flt.as_of_date or flt.date_to,
        )

    ref_date = flt.as_of_date or flt.date_to or max(inv["cairo_date"] for inv in scoped_invoices)

    expected_rfm_filter = CustomerRFMFilter(
        date_from=flt.date_from,
        date_to=flt.date_to,
        as_of_date=ref_date,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
        include_archived=flt.include_archived,
    )
    if rfm_report is not None:
        rfm_effective_as_of = rfm_report.filters.as_of_date or rfm_report.as_of_date
        if (
            rfm_report.analytics_schema != safe_schema
            or rfm_report.filters.date_from != expected_rfm_filter.date_from
            or rfm_report.filters.date_to != expected_rfm_filter.date_to
            or rfm_report.filters.branch_ids != expected_rfm_filter.branch_ids
            or rfm_report.filters.include_cancelled != expected_rfm_filter.include_cancelled
            or rfm_report.filters.include_archived != expected_rfm_filter.include_archived
            or rfm_effective_as_of != ref_date
        ):
            raise ValueError(
                "Supplied `rfm_report` scope/filters/effective as_of_date must match the "
                "retention analysis scope."
            )
        rfm = rfm_report
    else:
        rfm = analyze_rfm_from_records(
            customers=customers,
            invoices=invoices,
            rfm_filter=expected_rfm_filter,
            analytics_schema=safe_schema,
        )
    segment_by_cid: dict[int, RFMSegment] = {r.customer_id: r.segment for r in rfm.customers}

    orders_by_customer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for inv in scoped_invoices:
        orders_by_customer[inv["customer_id"]].append(inv)

    cadence_rows: list[dict[str, Any]] = []
    all_customer_gaps: list[float] = []

    for cid in sorted(orders_by_customer):
        cust_invs = sorted(
            orders_by_customer[cid],
            key=lambda x: (x["cairo_date"], x["invoice_id"]),
        )
        dates = [inv["cairo_date"] for inv in cust_invs]
        order_count = len(cust_invs)
        is_repeat = order_count >= 2
        if is_repeat:
            gaps = [(dates[i] - dates[i - 1]).days for i in range(1, order_count)]
            avg_gap = round(sum(gaps) / len(gaps), 2)
            all_customer_gaps.append(avg_gap)
        else:
            avg_gap = None

        first_d = dates[0]
        last_d = dates[-1]
        recency = max(0, (ref_date - last_d).days)
        total_spend = sum((inv["total"] for inv in cust_invs), Decimal("0.00")).quantize(MONEY_SCALE)
        cadence_rows.append(
            {
                "customer_id": cid,
                "order_count": order_count,
                "is_repeat": is_repeat,
                "first_d": first_d,
                "last_d": last_d,
                "recency": recency,
                "total_spend": total_spend,
                "avg_gap": avg_gap,
                "segment": segment_by_cid.get(cid, "New Customers"),
            }
        )

    global_avg_gap = (
        round(sum(all_customer_gaps) / len(all_customer_gaps), 2) if all_customer_gaps else None
    )
    global_median_gap = round(float(np.median(all_customer_gaps)), 2) if all_customer_gaps else None

    retention_records: list[CustomerRetentionRecord] = []
    nba_counter: Counter[str] = Counter()
    for row in cadence_rows:
        nba_tag, reason = assign_next_best_action(
            row["segment"],
            is_repeat_customer=row["is_repeat"],
            recency_days=row["recency"],
            inter_purchase_days=row["avg_gap"],
            global_avg_gap=global_avg_gap,
        )
        nba_counter[nba_tag] += 1
        retention_records.append(
            CustomerRetentionRecord(
                customer_id=row["customer_id"],
                customer_label=f"Customer #{row['customer_id']}",
                valid_order_count=row["order_count"],
                is_repeat_customer=row["is_repeat"],
                first_purchase_date=row["first_d"],
                last_purchase_date=row["last_d"],
                recency_days=row["recency"],
                total_spend=row["total_spend"],
                inter_purchase_days=row["avg_gap"],
                rfm_segment=row["segment"],
                next_best_action=nba_tag,
                action_reason=reason,
            )
        )

    retention_records.sort(key=lambda r: (-r.valid_order_count, -r.total_spend, r.customer_id))

    total_active = len(retention_records)
    repeat_cnt = sum(1 for r in retention_records if r.is_repeat_customer)
    single_cnt = total_active - repeat_cnt
    repeat_rate = (
        (Decimal(repeat_cnt) / Decimal(total_active)).quantize(PCT_SCALE)
        if total_active > 0
        else Decimal("0.0000")
    )
    repeat_rate_pct = (
        (Decimal(repeat_cnt) / Decimal(total_active) * Decimal(100)).quantize(SHARE_SCALE)
        if total_active > 0
        else Decimal("0.00")
    )

    observed_through = min(flt.date_to, ref_date) if flt.date_to is not None else ref_date
    monthly_cohorts = _build_cohort_rows(
        orders_by_customer,
        ref_date=observed_through,
        granularity="monthly",
    )
    weekly_cohorts = _build_cohort_rows(
        orders_by_customer,
        ref_date=observed_through,
        granularity="weekly",
    )

    return RetentionAnalysisReport(
        analytics_schema=safe_schema,
        filters=flt,
        as_of_date=ref_date,
        total_active_customers=total_active,
        repeat_customer_count=repeat_cnt,
        single_purchase_customer_count=single_cnt,
        repeat_purchase_rate=repeat_rate,
        repeat_purchase_rate_pct=repeat_rate_pct,
        avg_inter_purchase_days=global_avg_gap,
        median_inter_purchase_days=global_median_gap,
        customers=retention_records,
        monthly_cohorts=monthly_cohorts,
        weekly_cohorts=weekly_cohorts,
        next_best_action_counts=dict(nba_counter),
    )


@log_execution("analytics.retention")
def analyze_retention(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    as_of_date: date | None = None,
    branch_ids: Sequence[int] | None = None,
    include_cancelled: bool = False,
    include_archived: bool = False,
    require_consistent_snapshot: bool = True,
) -> RetentionAnalysisReport:
    """Query `analytics` in a read-only `REPEATABLE READ` snapshot for retention & cohorts."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = RetentionFilter(
        date_from=date_from,
        date_to=date_to,
        as_of_date=as_of_date,
        branch_ids=branch_ids,
        include_cancelled=include_cancelled,
        include_archived=include_archived,
    )

    def _run(active_session: Session) -> RetentionAnalysisReport:
        effective_to = (
            min(flt.date_to, flt.as_of_date)
            if flt.date_to is not None and flt.as_of_date is not None
            else (flt.as_of_date if flt.as_of_date is not None else flt.date_to)
        )
        customers, invoices = load_customer_and_invoice_tables(
            active_session,
            safe_schema,
            date_from=flt.date_from,
            effective_to=effective_to,
            branch_ids=flt.branch_ids,
        )
        report = analyze_retention_from_records(
            customers=customers,
            invoices=invoices,
            retention_filter=flt,
            analytics_schema=safe_schema,
        )
        logger.info(
            "Retention analysis complete: schema=%s, active=%d, repeat_pct=%s, monthly_cohorts=%d",
            safe_schema,
            report.total_active_customers,
            report.repeat_purchase_rate_pct,
            len(report.monthly_cohorts),
        )
        return report

    return execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )
