# analytics/rfm.py
"""
P4-T03 (Part 1): Customer RFM Segmentation & KMeans Clustering Validation.

Read-only analytics module operating strictly on the `analytics` star schema
(`dim_customers`, `fact_invoices`) or equivalent in-memory record sequences / DataFrames.

Non-Negotiable Guarantees:
- Strictly queries only the `analytics` schema (`PermissionError` otherwise).
- Excludes cancelled/draft invoices by default (`is_valid_order IS TRUE`).
- Tie-safe 1..5 RFM quantile scoring with deterministic fallback when heavy ties
  collapse `pandas.qcut` bin edges.
- Standardized KMeans clustering with bounded `k` and finite `silhouette_score` guard.
- Zero personal PII selected or emitted (uses pseudonymous `Customer #<id>` labels).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator
from sklearn.cluster import KMeans
from sklearn.metrics import silhouette_score
from sklearn.preprocessing import StandardScaler
from sqlalchemy.orm import Session

from analytics._common import (
    MONEY_SCALE,
    SHARE_SCALE,
    df_from_models,
    execute_in_readonly_snapshot,
    filter_customer_invoices,
    load_customer_and_invoice_tables,
    normalize_customer_metadata,
    normalize_id_tuple,
    validate_analytics_schema,
)
from config.logging_config import get_logger, log_execution

logger = get_logger("analytics.rfm")

RFMSegment = Literal[
    "Champions",
    "Loyal",
    "Potential Loyalist",
    "New Customers",
    "At Risk",
    "Hibernating",
]

RFM_SEGMENT_ORDER: tuple[RFMSegment, ...] = (
    "Champions",
    "Loyal",
    "Potential Loyalist",
    "New Customers",
    "At Risk",
    "Hibernating",
)


# ---------------------------------------------------------------------------
# Pydantic Filters & Output Models
# ---------------------------------------------------------------------------
class CustomerRFMFilter(BaseModel):
    """Validated filter and clustering configuration for customer RFM analysis."""

    date_from: date | None = None
    date_to: date | None = None
    as_of_date: date | None = None
    branch_ids: tuple[int, ...] | None = None
    include_cancelled: bool = False
    include_archived: bool = False
    n_clusters: int = Field(default=4, ge=2, le=8)

    @field_validator("branch_ids", mode="before")
    @classmethod
    def _coerce_branch_ids(cls, value: Any) -> tuple[int, ...] | None:
        return normalize_id_tuple(value)

    @model_validator(mode="after")
    def _validate_dates(self) -> CustomerRFMFilter:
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


class CustomerRFMRecord(BaseModel):
    """Per-customer RFM metrics, 1–5 scores, rule segment, and KMeans cluster."""

    customer_id: int
    customer_label: str
    is_duplicate_suspect: bool = False
    archived: bool = False
    first_purchase_date: date
    last_purchase_date: date
    recency_days: int
    frequency: int
    monetary: Decimal
    r_score: int
    f_score: int
    m_score: int
    rfm_code: str
    rfm_score_sum: int
    segment: RFMSegment
    kmeans_cluster: int | None = None


class SegmentSummary(BaseModel):
    """Aggregate KPI breakdown by RFM customer segment."""

    segment: RFMSegment
    customer_count: int
    share_pct: Decimal
    avg_recency_days: float
    avg_frequency: float
    total_monetary: Decimal
    revenue_share_pct: Decimal


class ClusterSummary(BaseModel):
    """Summary of each KMeans cluster ordered by descending mean spend."""

    cluster_id: int
    customer_count: int
    avg_recency_days: float
    avg_frequency: float
    avg_monetary: Decimal
    dominant_segment: RFMSegment


class RFMAnalysisReport(BaseModel):
    """Complete P4-T03 RFM scoring, segmentation, and KMeans clustering report."""

    analytics_schema: str = "analytics"
    filters: CustomerRFMFilter
    as_of_date: date | None = None
    total_catalog_customers: int = 0
    scored_customer_count: int = 0
    excluded_no_orders_count: int = 0
    kmeans_k: int | None = None
    silhouette_score: float | None = None
    kmeans_note: str | None = None
    customers: list[CustomerRFMRecord] = Field(default_factory=list)
    segment_summary: list[SegmentSummary] = Field(default_factory=list)
    cluster_summary: list[ClusterSummary] = Field(default_factory=list)

    def customers_df(self) -> pd.DataFrame:
        return df_from_models(self.customers, CustomerRFMRecord)

    def segment_summary_df(self) -> pd.DataFrame:
        return df_from_models(self.segment_summary, SegmentSummary)

    def cluster_summary_df(self) -> pd.DataFrame:
        return df_from_models(self.cluster_summary, ClusterSummary)


# ---------------------------------------------------------------------------
# Pure Deterministic Scoring & Segmentation Helpers
# ---------------------------------------------------------------------------
def score_rfm_dimension(
    values: Sequence[float | int],
    *,
    higher_is_better: bool = True,
) -> list[int]:
    """
    Assign deterministic integer scores in `[1, 5]` without raising on heavy ties.

    Uses `pandas.qcut(..., duplicates="drop")` first; when ties collapse bin edges
    below 2 bins, falls back to tie-preserving average percentile ranking so
    identical values always receive identical scores and monotonicity holds.
    """
    n = len(values)
    if n == 0:
        return []

    series = pd.Series(values, dtype="float64")
    n_unique = int(series.nunique(dropna=True))
    if n_unique <= 1:
        return [3] * n

    bins = pd.qcut(series, q=min(5, n_unique), labels=False, duplicates="drop")
    max_bin = bins.max()
    n_bins = int(max_bin) + 1 if pd.notna(max_bin) else 0

    if n_bins >= 2:
        raw_scores = [1 + round(int(b) * 4 / (n_bins - 1)) for b in bins.tolist()]
    else:
        pct_ranks = series.rank(method="average", pct=True)
        min_pct = float(pct_ranks.min())
        max_pct = float(pct_ranks.max())
        span = max_pct - min_pct
        if span <= 0.0:
            raw_scores = [3] * n
        else:
            raw_scores = [
                1 + round(((float(p) - min_pct) / span) * 4)
                for p in pct_ranks.tolist()
            ]

    if higher_is_better:
        return [min(5, max(1, s)) for s in raw_scores]
    return [min(5, max(1, 6 - s)) for s in raw_scores]


def classify_rfm_segment(r_score: int, f_score: int, m_score: int) -> RFMSegment:
    """Map discrete `(R, F, M)` quintile scores in `1..5` to canonical RFM segments."""
    if r_score >= 4 and f_score >= 4 and m_score >= 4:
        return "Champions"
    if r_score >= 3 and f_score >= 3:
        return "Loyal"
    if r_score >= 4 and f_score == 1:
        return "New Customers"
    if r_score >= 3 and f_score <= 2:
        return "Potential Loyalist"
    if r_score <= 2 and (f_score >= 3 or m_score >= 3):
        return "At Risk"
    return "Hibernating"


def _fit_kmeans_clusters(
    rows: list[dict[str, Any]],
    requested_k: int,
) -> tuple[list[int | None], int | None, float | None, str | None]:
    """Fit scaled KMeans on `log1p(R, F, M)` with finite `silhouette_score` guarantees."""
    n_samples = len(rows)
    if n_samples < 3:
        return (
            [None] * n_samples,
            None,
            None,
            "KMeans skipped: requires at least 3 active customers for bounded silhouette validation.",
        )

    features = np.array(
        [
            [
                float(np.log1p(max(0, row["recency_days"]))),
                float(np.log1p(max(0, row["frequency"]))),
                float(np.log1p(max(0.0, float(row["monetary"])))),
            ]
            for row in rows
        ],
        dtype=np.float64,
    )
    n_distinct = len(np.unique(features, axis=0))
    if n_distinct < 2:
        return (
            [None] * n_samples,
            None,
            None,
            "KMeans skipped: fewer than 2 distinct customer RFM feature vectors.",
        )

    effective_k = min(requested_k, n_distinct, n_samples - 1)
    if effective_k < 2:
        return (
            [None] * n_samples,
            None,
            None,
            "KMeans skipped: effective cluster count < 2.",
        )

    scaled = StandardScaler().fit_transform(features)
    model = KMeans(n_clusters=effective_k, random_state=42, n_init="auto")
    raw_labels = model.fit_predict(scaled)
    unique_labels = np.unique(raw_labels)
    if len(unique_labels) < 2 or len(unique_labels) >= n_samples:
        return (
            [None] * n_samples,
            None,
            None,
            "KMeans produced a single degenerate cluster; silhouette_score unavailable.",
        )

    silhouette_sample_limit = 2000
    note: str | None = None
    if n_samples <= silhouette_sample_limit:
        sil_raw = float(silhouette_score(scaled, raw_labels))
        sil: float | None = round(sil_raw, 6) if np.isfinite(sil_raw) else None
    else:
        rng = np.random.default_rng(42)
        chosen: list[int] = []
        used: set[int] = set()
        per_cluster_seed = max(1, min(10, silhouette_sample_limit // max(2, len(unique_labels))))
        for lbl in unique_labels:
            idx_for_lbl = np.flatnonzero(raw_labels == lbl)
            take = min(len(idx_for_lbl), per_cluster_seed)
            picks = rng.choice(idx_for_lbl, size=take, replace=False).tolist()
            chosen.extend(picks)
            used.update(picks)
        remaining_need = silhouette_sample_limit - len(chosen)
        if remaining_need > 0:
            pool = np.array([i for i in range(n_samples) if i not in used], dtype=np.intp)
            extra = rng.choice(pool, size=min(remaining_need, len(pool)), replace=False).tolist()
            chosen.extend(extra)
        sample_idx = np.sort(np.array(chosen[:silhouette_sample_limit], dtype=np.intp))
        sample_labels = raw_labels[sample_idx]
        n_sample_clusters = len(np.unique(sample_labels))
        if n_sample_clusters < 2 or n_sample_clusters >= len(sample_idx):
            sil = None
            note = "Silhouette sample lacked >= 2 distinct populated clusters."
        else:
            sil_raw = float(silhouette_score(scaled[sample_idx], sample_labels))
            sil = round(sil_raw, 6) if np.isfinite(sil_raw) else None
            note = (
                f"Bounded silhouette computed on {len(sample_idx)} stratified samples "
                f"(out of {n_samples} customers)."
            )

    # Deterministic relabeling: cluster 0 has highest mean monetary spend.
    by_label_spend: dict[int, list[Decimal]] = defaultdict(list)
    for row, lbl in zip(rows, raw_labels.tolist(), strict=True):
        by_label_spend[int(lbl)].append(row["monetary"])

    ordered_old_labels = sorted(
        by_label_spend,
        key=lambda lbl: (
            -(sum(by_label_spend[lbl], Decimal(0)) / Decimal(len(by_label_spend[lbl]))),
            lbl,
        ),
    )
    remap = {old_lbl: new_idx for new_idx, old_lbl in enumerate(ordered_old_labels)}
    mapped_labels: list[int | None] = [remap[int(lbl)] for lbl in raw_labels.tolist()]
    return mapped_labels, effective_k, sil, note


# ---------------------------------------------------------------------------
# Public API — Record & Database Entry Points
# ---------------------------------------------------------------------------
def analyze_rfm_from_records(
    customers: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    *,
    rfm_filter: CustomerRFMFilter | None = None,
    analytics_schema: str = "analytics",
) -> RFMAnalysisReport:
    """Compute customer RFM scores, rule segments, and KMeans clusters from records."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = rfm_filter or CustomerRFMFilter()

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

    if flt.include_archived:
        eligible_catalog_count = len(cust_meta)
    else:
        eligible_catalog_count = sum(1 for m in cust_meta.values() if not m["archived"])

    if not scoped_invoices:
        return RFMAnalysisReport(
            analytics_schema=safe_schema,
            filters=flt,
            as_of_date=flt.as_of_date or flt.date_to,
            total_catalog_customers=eligible_catalog_count,
            scored_customer_count=0,
            excluded_no_orders_count=eligible_catalog_count,
            kmeans_note="No matching valid invoices found for RFM scoring.",
        )

    ref_date = flt.as_of_date or flt.date_to or max(inv["cairo_date"] for inv in scoped_invoices)

    by_customer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for inv in scoped_invoices:
        by_customer[inv["customer_id"]].append(inv)

    agg_rows: list[dict[str, Any]] = []
    for cid in sorted(by_customer):
        cust_invs = by_customer[cid]
        dates = [inv["cairo_date"] for inv in cust_invs]
        first_d = min(dates)
        last_d = max(dates)
        recency = max(0, (ref_date - last_d).days)
        freq = len(cust_invs)
        monetary = sum((inv["total"] for inv in cust_invs), Decimal("0.00")).quantize(MONEY_SCALE)
        meta = cust_meta.get(cid, {})
        agg_rows.append(
            {
                "customer_id": cid,
                "is_duplicate_suspect": bool(meta.get("is_duplicate_suspect", False)),
                "archived": bool(meta.get("archived", False)),
                "first_purchase_date": first_d,
                "last_purchase_date": last_d,
                "recency_days": recency,
                "frequency": freq,
                "monetary": monetary,
            }
        )

    r_scores = score_rfm_dimension(
        [r["recency_days"] for r in agg_rows],
        higher_is_better=False,
    )
    f_scores = score_rfm_dimension(
        [r["frequency"] for r in agg_rows],
        higher_is_better=True,
    )
    m_scores = score_rfm_dimension(
        [float(r["monetary"]) for r in agg_rows],
        higher_is_better=True,
    )

    clusters, kmeans_k, sil_score, kmeans_note = _fit_kmeans_clusters(agg_rows, flt.n_clusters)

    scored_records: list[CustomerRFMRecord] = []
    for row, r_s, f_s, m_s, clus in zip(
        agg_rows, r_scores, f_scores, m_scores, clusters, strict=True
    ):
        seg = classify_rfm_segment(r_s, f_s, m_s)
        row["segment"] = seg
        row["kmeans_cluster"] = clus
        scored_records.append(
            CustomerRFMRecord(
                customer_id=row["customer_id"],
                customer_label=f"Customer #{row['customer_id']}",
                is_duplicate_suspect=row["is_duplicate_suspect"],
                archived=row["archived"],
                first_purchase_date=row["first_purchase_date"],
                last_purchase_date=row["last_purchase_date"],
                recency_days=row["recency_days"],
                frequency=row["frequency"],
                monetary=row["monetary"],
                r_score=r_s,
                f_score=f_s,
                m_score=m_s,
                rfm_code=f"{r_s}{f_s}{m_s}",
                rfm_score_sum=r_s + f_s + m_s,
                segment=seg,
                kmeans_cluster=clus,
            )
        )

    scored_records.sort(key=lambda r: (-r.rfm_score_sum, -r.monetary, r.customer_id))

    total_scored = len(scored_records)
    total_monetary_all = sum((r.monetary for r in scored_records), Decimal("0.00")).quantize(
        MONEY_SCALE
    )
    by_segment: dict[RFMSegment, list[CustomerRFMRecord]] = defaultdict(list)
    for rec in scored_records:
        by_segment[rec.segment].append(rec)

    segment_summary: list[SegmentSummary] = []
    for seg in RFM_SEGMENT_ORDER:
        members = by_segment.get(seg, [])
        cnt = len(members)
        if cnt == 0:
            continue
        seg_mon = sum((m.monetary for m in members), Decimal("0.00")).quantize(MONEY_SCALE)
        share_pct = (Decimal(cnt) / Decimal(total_scored) * Decimal(100)).quantize(SHARE_SCALE)
        rev_share_pct = (
            (seg_mon / total_monetary_all * Decimal(100)).quantize(SHARE_SCALE)
            if total_monetary_all > Decimal("0.00")
            else Decimal("0.00")
        )
        segment_summary.append(
            SegmentSummary(
                segment=seg,
                customer_count=cnt,
                share_pct=share_pct,
                avg_recency_days=round(sum(m.recency_days for m in members) / cnt, 2),
                avg_frequency=round(sum(m.frequency for m in members) / cnt, 2),
                total_monetary=seg_mon,
                revenue_share_pct=rev_share_pct,
            )
        )

    cluster_summary: list[ClusterSummary] = []
    if kmeans_k is not None:
        by_cluster: dict[int, list[CustomerRFMRecord]] = defaultdict(list)
        for rec in scored_records:
            if rec.kmeans_cluster is not None:
                by_cluster[rec.kmeans_cluster].append(rec)
        for cid_k in sorted(by_cluster):
            members = by_cluster[cid_k]
            cnt = len(members)
            seg_counts = Counter(m.segment for m in members)
            dominant = max(
                seg_counts,
                key=lambda s: (seg_counts[s], -RFM_SEGMENT_ORDER.index(s)),
            )
            avg_mon = (
                sum((m.monetary for m in members), Decimal("0.00")) / Decimal(cnt)
            ).quantize(MONEY_SCALE)
            cluster_summary.append(
                ClusterSummary(
                    cluster_id=cid_k,
                    customer_count=cnt,
                    avg_recency_days=round(sum(m.recency_days for m in members) / cnt, 2),
                    avg_frequency=round(sum(m.frequency for m in members) / cnt, 2),
                    avg_monetary=avg_mon,
                    dominant_segment=dominant,
                )
            )

    excluded_no_orders = max(0, eligible_catalog_count - sum(1 for r in scored_records if r.customer_id in cust_meta))
    return RFMAnalysisReport(
        analytics_schema=safe_schema,
        filters=flt,
        as_of_date=ref_date,
        total_catalog_customers=eligible_catalog_count,
        scored_customer_count=total_scored,
        excluded_no_orders_count=excluded_no_orders,
        kmeans_k=kmeans_k,
        silhouette_score=sil_score,
        kmeans_note=kmeans_note,
        customers=scored_records,
        segment_summary=segment_summary,
        cluster_summary=cluster_summary,
    )


@log_execution("analytics.rfm")
def analyze_rfm(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    as_of_date: date | None = None,
    branch_ids: Sequence[int] | None = None,
    include_cancelled: bool = False,
    include_archived: bool = False,
    n_clusters: int = 4,
    require_consistent_snapshot: bool = True,
) -> RFMAnalysisReport:
    """Query `analytics` in a read-only `REPEATABLE READ` snapshot and compute RFM + KMeans."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = CustomerRFMFilter(
        date_from=date_from,
        date_to=date_to,
        as_of_date=as_of_date,
        branch_ids=branch_ids,
        include_cancelled=include_cancelled,
        include_archived=include_archived,
        n_clusters=n_clusters,
    )

    def _run(active_session: Session) -> RFMAnalysisReport:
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
        report = analyze_rfm_from_records(
            customers=customers,
            invoices=invoices,
            rfm_filter=flt,
            analytics_schema=safe_schema,
        )
        logger.info(
            "RFM analysis complete: schema=%s, scored=%d, kmeans_k=%s, silhouette=%s",
            safe_schema,
            report.scored_customer_count,
            report.kmeans_k,
            report.silhouette_score,
        )
        return report

    return execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )
