# analytics/anomaly.py
"""
P4-T06: Statistical & ML Anomaly Detection Engine.

Read-only analytics module operating strictly on `analytics` (`dim_dates`,
`fact_invoices`, `fact_treasury_movements`) or supplied in-memory daily series.

Non-Negotiable Guarantees:
- Strictly queries only the `analytics` schema (`PermissionError` otherwise).
- Combines three complementary detectors:
  1. Robust Rolling/LOO MAD & IQR fences (`rolling_mad_iqr`)
  2. Additive seasonal decomposition residuals (`forecast_residual`)
  3. `IsolationForest` with fixed `random_state` (`isolation_forest`, automatically
     skipped when series length < 10, falling back cleanly to MAD/IQR)
- Emits explainable `AnomalyAlert` records with `alert_date`, `metric`, `observed`,
  `expected_range`, `direction`, `severity`, and `detector_agreement`.
- Zero personal PII emitted or logged.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler
from sqlalchemy.orm import Session

from analytics._common import (
    df_from_models,
    execute_in_readonly_snapshot,
    is_missing_scalar,
    load_time_series_tables,
    normalize_id_tuple,
    records_from_input,
    to_clean_decimal,
    to_optional_date,
    to_optional_int,
    validate_analytics_schema,
)
from analytics.forecasting import (
    ForecastMetric,
    _compute_decomposition,
    build_continuous_daily_series,
)
from config.logging_config import get_logger, log_execution
from etl.transform import compute_is_valid_order

logger = get_logger("analytics.anomaly")

AnomalySeverity = Literal["critical", "high", "medium", "low"]
AnomalyDirection = Literal["spike", "drop"]


# ---------------------------------------------------------------------------
# Pydantic Filters & Output Models
# ---------------------------------------------------------------------------
class AnomalyFilter(BaseModel):
    """Validated filter and detector configuration for anomaly detection."""

    date_from: date | None = None
    date_to: date | None = None
    branch_ids: tuple[int, ...] | None = None
    metric: ForecastMetric = "net_sales"
    window_days: int = Field(default=7, ge=3, le=30)
    z_threshold: float = Field(default=3.0, ge=1.5, le=10.0)
    contamination: float | Literal["auto"] = "auto"
    random_state: int = Field(default=42, ge=0, le=2**32 - 1)
    include_cancelled: bool = False

    @field_validator("branch_ids", mode="before")
    @classmethod
    def _coerce_branch_ids(cls, value: Any) -> tuple[int, ...] | None:
        return normalize_id_tuple(value)

    @model_validator(mode="after")
    def _validate_filter(self) -> AnomalyFilter:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from must be <= date_to (got {self.date_from} > {self.date_to})"
            )
        if isinstance(self.contamination, float) and (
            not math.isfinite(self.contamination) or not (0.0 < self.contamination <= 0.5)
        ):
            raise ValueError(
                f"contamination float must be in (0, 0.5], got {self.contamination!r}"
            )
        return self


class AnomalyAlert(BaseModel):
    """Explainable time-series anomaly alert."""

    alert_date: date
    metric: str
    observed: float
    expected_low: float
    expected_high: float
    expected_range: str
    direction: AnomalyDirection
    severity: AnomalySeverity
    detector_agreement: int
    detectors_triggered: list[str]
    z_score: float
    explanation: str


class EntityAnomalyAlert(BaseModel):
    """Non-PII invoice-level statistical outlier alert (total or extreme discount rate)."""

    entity_label: str
    invoice_id: int
    metric: str
    observed: float
    expected_low: float
    expected_high: float
    expected_range: str
    severity: AnomalySeverity
    explanation: str


class AnomalyReport(BaseModel):
    """Complete P4-T06 time-series & entity anomaly detection report."""

    analytics_schema: str = "analytics"
    filters: AnomalyFilter
    series_length: int = 0
    ml_used: bool = False
    ml_note: str | None = None
    alerts: list[AnomalyAlert] = Field(default_factory=list)
    entity_alerts: list[EntityAnomalyAlert] = Field(default_factory=list)
    severity_counts: dict[str, int] = Field(default_factory=dict)

    def alerts_df(self) -> pd.DataFrame:
        return df_from_models(self.alerts, AnomalyAlert)

    def entity_alerts_df(self) -> pd.DataFrame:
        return df_from_models(self.entity_alerts, EntityAnomalyAlert)


# ---------------------------------------------------------------------------
# Pure Statistical & ML Detector Helpers
# ---------------------------------------------------------------------------
def _leave_one_out_baseline(
    values: np.ndarray,
    idx: int,
    half_window: int,
) -> tuple[float, float, float, float]:
    """
    Compute robust baseline `(median, scale_sigma, expected_low, expected_high)` for
    point `idx` using neighboring points excluding `idx` so spikes do not mask themselves.
    """
    n = len(values)
    lo = max(0, idx - half_window)
    hi = min(n, idx + half_window + 1)
    neighbors = np.concatenate((values[lo:idx], values[idx + 1 : hi]))
    if len(neighbors) < 4 and n > 2:
        neighbors = np.concatenate((values[:idx], values[idx + 1 :]))
    if len(neighbors) == 0:
        val = float(values[idx])
        return val, 1.0, val, val

    med = float(np.median(neighbors))
    abs_dev = np.abs(neighbors - med)
    mad_sigma = 1.4826 * float(np.median(abs_dev))
    q1 = float(np.percentile(neighbors, 25))
    q3 = float(np.percentile(neighbors, 75))
    iqr = q3 - q1
    iqr_sigma = iqr / 1.349

    # Global fallback scale (also exclude extreme top/bottom if n >= 6 so steady baselines stay sharp)
    global_med = float(np.median(values))
    global_mad = 1.4826 * float(np.median(np.abs(values - global_med)))
    scale = max(mad_sigma, iqr_sigma, global_mad, 0.05 * max(abs(med), 1.0), 1e-6)

    low_mad = med - 3.0 * scale
    high_mad = med + 3.0 * scale
    if iqr > 0.0:
        low_fence = min(low_mad, q1 - 1.5 * iqr)
        high_fence = max(high_mad, q3 + 1.5 * iqr)
    else:
        low_fence, high_fence = low_mad, high_mad
    return med, scale, low_fence, high_fence


def _classify_severity(agreement: int, z_score: float) -> AnomalySeverity:
    if (agreement >= 2 and z_score >= 5.0) or z_score >= 6.0 or agreement == 3:
        return "critical"
    if agreement >= 2 or z_score >= 4.0:
        return "high"
    if z_score >= 2.5:
        return "medium"
    return "low"


def _detect_entity_invoice_outliers(
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame,
    *,
    date_from: date | None,
    date_to: date | None,
    branch_ids: tuple[int, ...] | None,
    include_cancelled: bool,
    z_threshold: float,
) -> list[EntityAnomalyAlert]:
    branch_set = set(branch_ids) if branch_ids is not None else None
    totals: list[tuple[int, float]] = []
    seen: set[int] = set()
    for raw in records_from_input(invoices):
        iid = to_optional_int(raw.get("invoice_id"))
        if iid is None:
            iid = to_optional_int(raw.get("id"))
        if iid is None or iid in seen:
            continue
        is_valid_raw = raw.get("is_valid_order")
        if not is_missing_scalar(is_valid_raw):
            is_valid = bool(is_valid_raw)
        else:
            st = None if is_missing_scalar(raw.get("status")) else raw.get("status")
            dr = False if is_missing_scalar(raw.get("is_draft")) else raw.get("is_draft")
            is_valid = compute_is_valid_order(st, dr)
        if not include_cancelled and not is_valid:
            continue
        bid = to_optional_int(raw.get("branch_id"))
        if branch_set is not None and (bid is None or bid not in branch_set):
            continue
        cdate = to_optional_date(raw.get("cairo_date"))
        if (date_from is not None or date_to is not None) and (
            cdate is None
            or (date_from is not None and cdate < date_from)
            or (date_to is not None and cdate > date_to)
        ):
            continue
        seen.add(iid)
        totals.append((iid, float(to_clean_decimal(raw.get("total")))))

    if len(totals) < 10:
        return []

    arr = np.array([t[1] for t in totals], dtype=np.float64)
    med = float(np.median(arr))
    mad_sigma = 1.4826 * float(np.median(np.abs(arr - med)))
    q1 = float(np.percentile(arr, 25))
    q3 = float(np.percentile(arr, 75))
    iqr = q3 - q1
    scale = max(mad_sigma, iqr / 1.349, 0.05 * max(abs(med), 1.0), 1e-6)
    exp_low = max(0.0, med - z_threshold * scale)
    exp_high = med + z_threshold * scale

    alerts: list[EntityAnomalyAlert] = []
    for iid, val in totals:
        z = abs(val - med) / scale
        if val > exp_high and z >= z_threshold:
            sev = _classify_severity(1, z)
            alerts.append(
                EntityAnomalyAlert(
                    entity_label=f"Invoice #{iid}",
                    invoice_id=iid,
                    metric="invoice_total",
                    observed=round(val, 2),
                    expected_low=round(exp_low, 2),
                    expected_high=round(exp_high, 2),
                    expected_range=f"[{exp_low:.2f}, {exp_high:.2f}]",
                    severity=sev,
                    explanation=(
                        f"Invoice #{iid} total ({val:.2f}) exceeds MAD/IQR upper bound "
                        f"({exp_high:.2f}, z={z:.2f})."
                    ),
                )
            )
    alerts.sort(key=lambda a: (-a.observed, a.invoice_id))
    return alerts


# ---------------------------------------------------------------------------
# Public API — Record & Database Entry Points
# ---------------------------------------------------------------------------
def detect_anomalies_from_records(
    *,
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    movements: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    calendar_dates: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    daily_series: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    parent_invoices: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    anomaly_filter: AnomalyFilter | None = None,
    analytics_schema: str = "analytics",
) -> AnomalyReport:
    """
    Detect daily time-series anomalies using Rolling/LOO MAD+IQR, Forecast Residuals,
    and deterministic `IsolationForest` (automatically skipped when `len(series) < 10`).
    """
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = anomaly_filter or AnomalyFilter()

    points = build_continuous_daily_series(
        invoices=invoices,
        movements=movements,
        calendar_dates=calendar_dates,
        daily_series=daily_series,
        parent_invoices=parent_invoices,
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        metric=flt.metric,
        include_cancelled=flt.include_cancelled,
    )
    n = len(points)
    if n == 0:
        return AnomalyReport(
            analytics_schema=safe_schema,
            filters=flt,
            series_length=0,
            ml_used=False,
            ml_note="No observations in selected window.",
        )

    dates = [p[0] for p in points]
    values = np.array([p[1] for p in points], dtype=np.float64)

    # 1. Decomposition residual series (uses P4-T05 seasonal_decompose when n >= 14)
    decomp = _compute_decomposition(dates, values)
    resids = np.array([pt.residual for pt in decomp], dtype=np.float64)
    resid_med = float(np.median(resids))
    resid_mad = 1.4826 * float(np.median(np.abs(resids - resid_med)))
    resid_scale = max(resid_mad, float(np.std(resids)) * 0.5, 1e-6)

    # 2. Rolling/LOO MAD+IQR detector per day + Residual detector
    half_win = max(2, flt.window_days // 2)
    baselines: list[tuple[float, float, float, float]] = []
    mad_flags: list[bool] = []
    resid_flags: list[bool] = []
    z_scores: list[float] = []

    for i in range(n):
        med, scale, exp_low, exp_high = _leave_one_out_baseline(values, i, half_win)
        baselines.append((med, scale, exp_low, exp_high))
        val = float(values[i])
        z_stat = abs(val - med) / scale
        z_scores.append(z_stat)
        mad_flags.append(val < exp_low or val > exp_high or z_stat >= flt.z_threshold)

        # Residual check: use leave-one-out residual MAD when n >= 6
        if n >= 6:
            r_other = np.concatenate((resids[:i], resids[i + 1 :]))
            r_med = float(np.median(r_other))
            r_sigma = max(1.4826 * float(np.median(np.abs(r_other - r_med))), resid_scale)
            r_z = abs(float(resids[i]) - r_med) / r_sigma
            resid_flags.append(r_z >= flt.z_threshold and z_stat >= 2.0)
        else:
            resid_flags.append(False)

    # 3. ML IsolationForest detector (skipped strictly when < 10 points)
    ml_flags = [False] * n
    if n < 10:
        ml_used = False
        ml_note = (
            f"IsolationForest skipped: series length ({n}) < 10 points; using MAD/IQR guard."
        )
    else:
        ml_used = True
        ml_note = f"IsolationForest active (random_state={flt.random_state}, n={n})."
        feat_matrix = np.array(
            [
                [
                    float(values[i]),
                    float(values[i]) - baselines[i][0],
                    z_scores[i],
                ]
                for i in range(n)
            ],
            dtype=np.float64,
        )
        scaled_feat = StandardScaler().fit_transform(feat_matrix)
        iso = IsolationForest(
            contamination=flt.contamination,
            random_state=flt.random_state,
        )
        preds = iso.fit_predict(scaled_feat)
        # Pair ML flag with at least modest deviation (>= 1.5 sigma) to avoid flat-series noise
        ml_flags = [bool(preds[i] == -1 and z_scores[i] >= 1.5) for i in range(n)]

    alerts: list[AnomalyAlert] = []
    for i in range(n):
        triggered: list[str] = []
        if mad_flags[i]:
            triggered.append("rolling_mad_iqr")
        if resid_flags[i]:
            triggered.append("forecast_residual")
        if ml_flags[i]:
            triggered.append("isolation_forest")
        if not triggered:
            continue

        obs = float(values[i])
        med, _scale, exp_low, exp_high = baselines[i]
        # Clamp non-negative lower bound for currency/count display clarity when baseline >= 0
        disp_low = max(0.0, exp_low) if np.min(values) >= 0.0 else exp_low
        direction: AnomalyDirection = "spike" if obs >= med else "drop"
        agreement = len(triggered)
        z_val = round(z_scores[i], 3)
        severity = _classify_severity(agreement, z_val)
        disp_obs = round(obs, 2) + 0.0
        disp_low_2d = round(disp_low, 2) + 0.0
        disp_high_2d = round(exp_high, 2) + 0.0
        is_outside_display = disp_obs < disp_low_2d or disp_obs > disp_high_2d
        bound_phrase = (
            f"outside expected [{disp_low_2d:.2f}, {disp_high_2d:.2f}]"
            if is_outside_display
            else f"exceeds detector threshold within [{disp_low_2d:.2f}, {disp_high_2d:.2f}]"
        )

        alerts.append(
            AnomalyAlert(
                alert_date=dates[i],
                metric=flt.metric,
                observed=disp_obs,
                expected_low=disp_low_2d,
                expected_high=disp_high_2d,
                expected_range=f"[{disp_low_2d:.2f}, {disp_high_2d:.2f}]",
                direction=direction,
                severity=severity,
                detector_agreement=agreement,
                detectors_triggered=triggered,
                z_score=z_val,
                explanation=(
                    f"{direction.capitalize()} on {dates[i].isoformat()} for {flt.metric}: "
                    f"observed={disp_obs:.2f} {bound_phrase} "
                    f"(z={z_val:.2f}; agreed by {', '.join(triggered)})."
                ),
            )
        )

    sev_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    alerts.sort(key=lambda a: (sev_rank[a.severity], -a.detector_agreement, a.alert_date))

    entity_alerts = _detect_entity_invoice_outliers(
        invoices,
        date_from=flt.date_from,
        date_to=flt.date_to,
        branch_ids=flt.branch_ids,
        include_cancelled=flt.include_cancelled,
        z_threshold=flt.z_threshold,
    )

    sev_counts: dict[str, int] = {}
    for a in alerts:
        sev_counts[a.severity] = sev_counts.get(a.severity, 0) + 1

    return AnomalyReport(
        analytics_schema=safe_schema,
        filters=flt,
        series_length=n,
        ml_used=ml_used,
        ml_note=ml_note,
        alerts=alerts,
        entity_alerts=entity_alerts,
        severity_counts=dict(sorted(sev_counts.items())),
    )


@log_execution("analytics.anomaly")
def detect_anomalies(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    metric: ForecastMetric = "net_sales",
    window_days: int = 7,
    z_threshold: float = 3.0,
    contamination: float | Literal["auto"] = "auto",
    random_state: int = 42,
    include_cancelled: bool = False,
    require_consistent_snapshot: bool = True,
) -> AnomalyReport:
    """Query `analytics` in a read-only `REPEATABLE READ` snapshot and detect anomalies."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = AnomalyFilter(
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        metric=metric,
        window_days=window_days,
        z_threshold=z_threshold,
        contamination=contamination,
        random_state=random_state,
        include_cancelled=include_cancelled,
    )

    def _run(active_session: Session) -> AnomalyReport:
        cal_dates, invoices, movements, parent_invoices = load_time_series_tables(
            active_session,
            safe_schema,
            date_from=flt.date_from,
            effective_to=flt.date_to,
            branch_ids=flt.branch_ids,
        )
        report = detect_anomalies_from_records(
            invoices=invoices,
            movements=movements,
            calendar_dates=cal_dates,
            parent_invoices=parent_invoices,
            anomaly_filter=flt,
            analytics_schema=safe_schema,
        )
        logger.info(
            "Anomaly detection complete: schema=%s, days=%d, ml_used=%s, alerts=%d",
            safe_schema,
            report.series_length,
            report.ml_used,
            len(report.alerts),
        )
        return report

    return execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )
