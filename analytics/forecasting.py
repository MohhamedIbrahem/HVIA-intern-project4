# analytics/forecasting.py
"""
P4-T05: Time-Series Forecasting & Expanding-Window Walk-Forward Validation.

Read-only analytics module operating strictly on `analytics` (`dim_dates`,
`fact_invoices`, `fact_treasury_movements`) or supplied in-memory daily series.

Non-Negotiable Guarantees:
- Strictly queries only the `analytics` schema (`PermissionError` otherwise).
- Fills zero-order/zero-revenue days on a continuous daily calendar index.
- Uses strict leak-free expanding-window walk-forward validation (`max(train_dates) < min(test_dates)`).
- Evaluates Seasonal-Naive baseline, ExponentialSmoothing, and ARIMA/SARIMAX using MAE,
  RMSE, zero-safe sMAPE, and 95% prediction interval coverage.
- Enforces `trust_level="low"` baseline fallback when history < 14 days and emits an
  explicit `< 90 days` trust disclaimer whenever history < 90 days.
- Zero personal PII emitted or logged.
"""

from __future__ import annotations

import math
import warnings
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy.orm import Session
from statsmodels.tsa.arima.model import ARIMA
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from statsmodels.tsa.seasonal import seasonal_decompose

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
from config.logging_config import get_logger, log_execution
from etl.transform import compute_is_valid_order

logger = get_logger("analytics.forecasting")

ForecastMetric = Literal["net_sales", "invoiced_total", "order_count"]
ForecastModelName = Literal["seasonal_naive", "exponential_smoothing", "arima"]
TrustLevel = Literal["low", "medium", "high"]


# ---------------------------------------------------------------------------
# Pydantic Filters & Output Models
# ---------------------------------------------------------------------------
class ForecastFilter(BaseModel):
    """Validated filter and horizon specification for daily time-series forecasting."""

    date_from: date | None = None
    date_to: date | None = None
    branch_ids: tuple[int, ...] | None = None
    metric: ForecastMetric = "net_sales"
    horizon_days: int = Field(default=7, ge=1, le=90)
    include_cancelled: bool = False
    clamp_non_negative: bool = True

    @field_validator("branch_ids", mode="before")
    @classmethod
    def _coerce_branch_ids(cls, value: Any) -> tuple[int, ...] | None:
        return normalize_id_tuple(value)

    @model_validator(mode="after")
    def _validate_dates(self) -> ForecastFilter:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from must be <= date_to (got {self.date_from} > {self.date_to})"
            )
        return self


class DecompositionPoint(BaseModel):
    """Single day of additive trend/seasonal/residual decomposition."""

    point_date: date
    observed: float
    trend: float
    seasonal: float
    residual: float


class WalkForwardFold(BaseModel):
    """Strict non-overlapping train/test boundary and error summary for one CV fold."""

    model_name: ForecastModelName
    fold_index: int
    train_start: date
    train_end: date
    test_start: date
    test_end: date
    train_size: int
    test_size: int
    mae: float
    rmse: float
    smape: float
    pi_coverage_95: float


class ModelBacktestSummary(BaseModel):
    """Aggregated out-of-sample walk-forward metrics per candidate forecasting model."""

    model_name: ForecastModelName
    folds_evaluated: int
    mae: float
    rmse: float
    smape: float
    pi_coverage_95: float


class ForecastPoint(BaseModel):
    """Single out-of-sample future prediction with 95% prediction interval."""

    forecast_date: date
    yhat: float
    lower_95: float
    upper_95: float


class ForecastReport(BaseModel):
    """Complete P4-T05 decomposition, walk-forward backtest, selection, and forecast output."""

    analytics_schema: str = "analytics"
    filters: ForecastFilter
    history_days: int = 0
    history_start: date | None = None
    history_end: date | None = None
    selected_model: ForecastModelName = "seasonal_naive"
    fallback_used: bool = False
    trust_level: TrustLevel = "low"
    trust_disclaimer: str = ""
    decomposition: list[DecompositionPoint] = Field(default_factory=list)
    backtest_summary: list[ModelBacktestSummary] = Field(default_factory=list)
    walk_forward_folds: list[WalkForwardFold] = Field(default_factory=list)
    forecast: list[ForecastPoint] = Field(default_factory=list)

    def decomposition_df(self) -> pd.DataFrame:
        return df_from_models(self.decomposition, DecompositionPoint)

    def backtest_summary_df(self) -> pd.DataFrame:
        return df_from_models(self.backtest_summary, ModelBacktestSummary)

    def walk_forward_folds_df(self) -> pd.DataFrame:
        return df_from_models(self.walk_forward_folds, WalkForwardFold)

    def forecast_df(self) -> pd.DataFrame:
        return df_from_models(self.forecast, ForecastPoint)


# ---------------------------------------------------------------------------
# Pure Deterministic Calendar & Metric Helpers
# ---------------------------------------------------------------------------
def _extract_invoice_parent_meta(raw_inv: Mapping[str, Any]) -> tuple[int | None, bool, int | None]:
    inv_id = to_optional_int(raw_inv.get("invoice_id"))
    if inv_id is None:
        inv_id = to_optional_int(raw_inv.get("id"))
    is_valid_raw = raw_inv.get("is_valid_order")
    if not is_missing_scalar(is_valid_raw):
        is_valid = bool(is_valid_raw)
    else:
        st = None if is_missing_scalar(raw_inv.get("status")) else raw_inv.get("status")
        dr = False if is_missing_scalar(raw_inv.get("is_draft")) else raw_inv.get("is_draft")
        is_valid = compute_is_valid_order(st, dr)
    bid = to_optional_int(raw_inv.get("branch_id"))
    return inv_id, is_valid, bid


def build_continuous_daily_series(
    *,
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    movements: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    calendar_dates: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    daily_series: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    parent_invoices: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    metric: ForecastMetric = "net_sales",
    include_cancelled: bool = False,
) -> list[tuple[date, float]]:
    """
    Aggregate daily series onto a gap-free continuous calendar index (`[(date, float), ...]`).
    """
    if daily_series is not None:
        raw_pts = records_from_input(daily_series)
        by_date: dict[date, float] = defaultdict(float)
        for row in raw_pts:
            d: date | None = None
            for dk in ("date", "cairo_date", "point_date"):
                d = to_optional_date(row.get(dk))
                if d is not None:
                    break
            if d is None:
                continue
            if date_from is not None and d < date_from:
                continue
            if date_to is not None and d > date_to:
                continue
            val = row.get(metric)
            if is_missing_scalar(val):
                val = row.get("value")
            if is_missing_scalar(val):
                val = row.get("observed")
            if is_missing_scalar(val):
                continue
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"Non-finite value in daily_series at {d}: {val!r}")
            by_date[d] += fval

        if not by_date:
            return []
        start_d = date_from or min(by_date)
        end_d = date_to or max(by_date)
        return _fill_calendar_window(start_d, end_d, by_date)

    branch_set = set(branch_ids) if branch_ids is not None else None
    all_inv_meta: dict[int, tuple[bool, int | None]] = {}
    if parent_invoices is not None:
        for raw_parent in records_from_input(parent_invoices):
            inv_id, is_valid, bid = _extract_invoice_parent_meta(raw_parent)
            if inv_id is not None:
                all_inv_meta[inv_id] = (is_valid, bid)

    daily_vals: dict[date, float] = defaultdict(float)
    seen_inv_ids: set[int] = set()

    for raw_inv in records_from_input(invoices):
        inv_id, is_valid, bid = _extract_invoice_parent_meta(raw_inv)
        if inv_id is not None:
            all_inv_meta[inv_id] = (is_valid, bid)
            if inv_id in seen_inv_ids:
                continue

        if not include_cancelled and not is_valid:
            continue
        cdate = to_optional_date(raw_inv.get("cairo_date"))
        if cdate is None:
            continue
        if date_from is not None and cdate < date_from:
            continue
        if date_to is not None and cdate > date_to:
            continue
        if branch_set is not None and (bid is None or bid not in branch_set):
            continue

        if inv_id is not None:
            seen_inv_ids.add(inv_id)
        if metric == "order_count":
            daily_vals[cdate] += 1.0
        else:
            daily_vals[cdate] += float(to_clean_decimal(raw_inv.get("total")))

    if metric == "net_sales":
        for raw_mv in records_from_input(movements):
            src = str(raw_mv.get("source_table") or "").strip()
            if src and src != "refunds":
                continue
            inv_id = to_optional_int(raw_mv.get("invoice_id"))
            parent = all_inv_meta.get(inv_id) if inv_id is not None else None
            if not include_cancelled and parent is not None and not parent[0]:
                continue
            bid = to_optional_int(raw_mv.get("branch_id"))
            if bid is None and parent is not None:
                bid = parent[1]
            cdate = to_optional_date(raw_mv.get("cairo_date"))
            if cdate is None:
                continue
            if date_from is not None and cdate < date_from:
                continue
            if date_to is not None and cdate > date_to:
                continue
            if branch_set is not None and (bid is None or bid not in branch_set):
                continue
            daily_vals[cdate] -= float(to_clean_decimal(raw_mv.get("amount")))

    cal_days = [
        d
        for row in records_from_input(calendar_dates)
        if (d := to_optional_date(row.get("calendar_date"))) is not None
        and (date_from is None or d >= date_from)
        and (date_to is None or d <= date_to)
    ]

    if not daily_vals and not cal_days:
        return []
    candidates = list(daily_vals.keys()) or cal_days
    start_d = date_from or min(candidates)
    end_d = date_to or (
        max(max(daily_vals), max(cal_days))
        if (daily_vals and cal_days)
        else max(candidates)
    )
    return _fill_calendar_window(start_d, end_d, daily_vals)


def _fill_calendar_window(
    start_d: date,
    end_d: date,
    values_by_date: Mapping[date, float],
) -> list[tuple[date, float]]:
    if start_d > end_d:
        return []
    out: list[tuple[date, float]] = []
    cur = start_d
    while True:
        out.append((cur, round(float(values_by_date.get(cur, 0.0)), 4)))
        if cur >= end_d:
            break
        cur += timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# Decomposition, Candidate Models & Walk-Forward Validation
# ---------------------------------------------------------------------------
def _safe_smape(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    denom = np.asarray(np.abs(y_true) + np.abs(y_pred), dtype=np.float64)
    numer = np.asarray(200.0 * np.abs(y_true - y_pred), dtype=np.float64)
    ratios = np.divide(numer, denom, out=np.zeros_like(denom, dtype=np.float64), where=denom > 0.0)
    return float(np.mean(ratios))


def _compute_decomposition(dates: list[date], values: np.ndarray) -> list[DecompositionPoint]:
    n = len(values)
    if n == 0:
        return []
    if n >= 14:
        idx = pd.DatetimeIndex(pd.to_datetime(dates))
        series = pd.Series(values, index=idx, dtype="float64")
        decomp = seasonal_decompose(
            series,
            model="additive",
            period=7,
            extrapolate_trend="period",
        )
        trends = np.asarray(decomp.trend, dtype=np.float64)
        seasonals = np.asarray(decomp.seasonal, dtype=np.float64)
        resids = np.asarray(decomp.resid, dtype=np.float64)
    else:
        win = min(3, n)
        trend_s = pd.Series(values, dtype="float64").rolling(window=win, min_periods=1).mean()
        trends = trend_s.to_numpy(dtype=np.float64)
        seasonals = np.zeros(n, dtype=np.float64)
        resids = values - trends

    out: list[DecompositionPoint] = []
    for d, obs, tr, se, re in zip(dates, values, trends, seasonals, resids, strict=True):
        out.append(
            DecompositionPoint(
                point_date=d,
                observed=round(float(obs), 4),
                trend=round(float(tr), 4),
                seasonal=round(float(se), 4),
                residual=round(float(re), 4),
            )
        )
    return out


def _predict_seasonal_naive(
    train: np.ndarray,
    steps: int,
    *,
    clamp_non_negative: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    n = len(train)
    period = 7 if n >= 7 else 1
    yhat = np.empty(steps, dtype=np.float64)
    for h in range(steps):
        yhat[h] = float(train[-period + (h % period)])

    if n > period:
        in_sample_err = train[period:] - train[:-period]
        sigma = float(np.std(in_sample_err, ddof=1)) if len(in_sample_err) > 1 else float(np.abs(in_sample_err[0]))
    elif n > 1:
        sigma = float(np.std(np.diff(train), ddof=1))
    else:
        sigma = max(1.0, abs(float(train[-1])) * 0.2)

    horizon_scale = np.sqrt(1.0 + np.arange(steps) // max(1, period))
    margin = 1.96 * max(sigma, 1e-6) * horizon_scale
    lower = yhat - margin
    upper = yhat + margin
    return _normalize_interval(yhat, lower, upper, clamp_non_negative=clamp_non_negative)


def _predict_exponential_smoothing(
    train: np.ndarray,
    steps: int,
    *,
    clamp_non_negative: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        if len(train) >= 14:
            fit = ExponentialSmoothing(
                train,
                trend="add",
                seasonal="add",
                seasonal_periods=7,
                initialization_method="estimated",
            ).fit(optimized=True)
        elif len(train) >= 6:
            fit = ExponentialSmoothing(
                train,
                trend="add",
                seasonal=None,
                initialization_method="estimated",
            ).fit(optimized=True)
        else:
            fit = ExponentialSmoothing(train, initialization_method="estimated").fit(optimized=True)
        yhat = np.asarray(fit.forecast(steps), dtype=np.float64)
        resid = np.asarray(fit.resid, dtype=np.float64)

    sigma = float(np.std(resid, ddof=1)) if len(resid) > 1 else float(np.std(train))
    margin = 1.96 * max(sigma, 1e-6) * np.sqrt(np.arange(1, steps + 1, dtype=np.float64))
    lower = yhat - margin
    upper = yhat + margin
    return _normalize_interval(yhat, lower, upper, clamp_non_negative=clamp_non_negative)


def _predict_arima(
    train: np.ndarray,
    steps: int,
    *,
    clamp_non_negative: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        order = (1, 1, 1) if len(train) >= 14 else (1, 0, 0)
        fit = ARIMA(train, order=order).fit()
        frame = fit.get_forecast(steps=steps).summary_frame(alpha=0.05)

    yhat = np.asarray(frame["mean"], dtype=np.float64)
    lower = np.asarray(frame["mean_ci_lower"], dtype=np.float64)
    upper = np.asarray(frame["mean_ci_upper"], dtype=np.float64)
    return _normalize_interval(yhat, lower, upper, clamp_non_negative=clamp_non_negative)


def _normalize_interval(
    yhat: np.ndarray,
    lower: np.ndarray,
    upper: np.ndarray,
    *,
    clamp_non_negative: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    if not (np.all(np.isfinite(yhat)) and np.all(np.isfinite(lower)) and np.all(np.isfinite(upper))):
        raise ValueError("Forecast candidate emitted non-finite prediction values.")
    if clamp_non_negative:
        yhat = np.maximum(0.0, yhat)
        lower = np.maximum(0.0, lower)
        upper = np.maximum(yhat, upper)
    lower = np.minimum(lower, yhat)
    upper = np.maximum(upper, yhat)
    return yhat, lower, upper


_MODEL_FITTERS: dict[
    ForecastModelName,
    Callable[..., tuple[np.ndarray, np.ndarray, np.ndarray]],
] = {
    "seasonal_naive": _predict_seasonal_naive,
    "exponential_smoothing": _predict_exponential_smoothing,
    "arima": _predict_arima,
}


def _run_walk_forward(
    dates: list[date],
    values: np.ndarray,
    horizon_days: int,
    *,
    clamp_non_negative: bool,
) -> tuple[ForecastModelName, list[ModelBacktestSummary], list[WalkForwardFold]]:
    n = len(values)
    eval_step = min(horizon_days, max(1, (n - 14) // 2))
    min_train = max(14, n - eval_step * 4)
    if min_train >= n:
        min_train = max(14, n - eval_step)

    split_indices = [i for i in range(min_train, n, eval_step) if i >= 14][:5]
    if not split_indices:
        return "seasonal_naive", [], []

    all_folds: list[WalkForwardFold] = []
    summaries: list[ModelBacktestSummary] = []

    for model_name, fitter in _MODEL_FITTERS.items():
        candidate_folds: list[WalkForwardFold] = []
        pooled_true: list[float] = []
        pooled_pred: list[float] = []
        pooled_low: list[float] = []
        pooled_high: list[float] = []
        candidate_failed = False

        for fold_idx, split_at in enumerate(split_indices, 1):
            train_vals = values[:split_at]
            test_vals = values[split_at : split_at + eval_step]
            train_dates = dates[:split_at]
            test_dates = dates[split_at : split_at + eval_step]
            if len(test_vals) == 0:
                continue
            # Enforce zero future leakage invariant strictly
            if max(train_dates) >= min(test_dates):
                raise RuntimeError("Walk-forward leakage detected: train_end >= test_start")

            try:
                yhat, lower, upper = fitter(
                    train_vals,
                    len(test_vals),
                    clamp_non_negative=clamp_non_negative,
                )
            except (
                ValueError,
                RuntimeError,
                ArithmeticError,
                KeyError,
                IndexError,
                np.linalg.LinAlgError,
            ) as exc:
                logger.warning(
                    "Candidate %s failed walk-forward fold %d (train_size=%d): %s",
                    model_name,
                    fold_idx,
                    len(train_vals),
                    exc,
                )
                candidate_failed = True
                break

            errs = test_vals - yhat
            mae = float(np.mean(np.abs(errs)))
            rmse = float(np.sqrt(np.mean(errs**2)))
            smape = _safe_smape(test_vals, yhat)
            cov = float(np.mean((test_vals >= lower) & (test_vals <= upper)))

            pooled_true.extend(test_vals.tolist())
            pooled_pred.extend(np.asarray(yhat, dtype=np.float64).tolist())
            pooled_low.extend(np.asarray(lower, dtype=np.float64).tolist())
            pooled_high.extend(np.asarray(upper, dtype=np.float64).tolist())

            candidate_folds.append(
                WalkForwardFold(
                    model_name=model_name,
                    fold_index=fold_idx,
                    train_start=train_dates[0],
                    train_end=train_dates[-1],
                    test_start=test_dates[0],
                    test_end=test_dates[-1],
                    train_size=len(train_vals),
                    test_size=len(test_vals),
                    mae=round(mae, 4),
                    rmse=round(rmse, 4),
                    smape=round(smape, 4),
                    pi_coverage_95=round(cov, 4),
                )
            )

        if not candidate_failed and candidate_folds:
            all_folds.extend(candidate_folds)
            y_true_arr = np.asarray(pooled_true, dtype=np.float64)
            y_pred_arr = np.asarray(pooled_pred, dtype=np.float64)
            low_arr = np.asarray(pooled_low, dtype=np.float64)
            high_arr = np.asarray(pooled_high, dtype=np.float64)
            abs_errs = np.abs(y_true_arr - y_pred_arr)
            sq_errs = (y_true_arr - y_pred_arr) ** 2
            summaries.append(
                ModelBacktestSummary(
                    model_name=model_name,
                    folds_evaluated=len(candidate_folds),
                    mae=round(float(np.mean(abs_errs)), 4),
                    rmse=round(float(np.sqrt(np.mean(sq_errs))), 4),
                    smape=round(_safe_smape(y_true_arr, y_pred_arr), 4),
                    pi_coverage_95=round(
                        float(np.mean((y_true_arr >= low_arr) & (y_true_arr <= high_arr))),
                        4,
                    ),
                )
            )

    summaries.sort(key=lambda s: (s.rmse, s.mae, 0 if s.model_name == "seasonal_naive" else 1))
    best_model = summaries[0].model_name if summaries else "seasonal_naive"
    return best_model, summaries, all_folds


# ---------------------------------------------------------------------------
# Public API — Record & Database Entry Points
# ---------------------------------------------------------------------------
def forecast_from_records(
    *,
    invoices: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    movements: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    calendar_dates: Sequence[Mapping[str, Any]] | pd.DataFrame = (),
    daily_series: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    parent_invoices: Sequence[Mapping[str, Any]] | pd.DataFrame | None = None,
    forecast_filter: ForecastFilter | None = None,
    analytics_schema: str = "analytics",
) -> ForecastReport:
    """Run continuous-calendar decomposition, walk-forward backtest, and future forecast."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = forecast_filter or ForecastFilter()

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
    if not points:
        return ForecastReport(
            analytics_schema=safe_schema,
            filters=flt,
            history_days=0,
            fallback_used=True,
            trust_level="low",
            trust_disclaimer=(
                "Low trust: 0 days of history (< 90 days recommended baseline; "
                "< 14 days minimum); forecast unavailable."
            ),
        )

    dates = [p[0] for p in points]
    values = np.array([p[1] for p in points], dtype=np.float64)
    n_days = len(dates)

    decomposition = _compute_decomposition(dates, values)

    if n_days < 14:
        selected_model: ForecastModelName = "seasonal_naive"
        fallback_used = True
        trust_level: TrustLevel = "low"
        disclaimer = (
            f"Low trust: only {n_days} days of history (< 14 days minimum; "
            "< 90 days recommended baseline for seasonal decomposition or walk-forward ETS/ARIMA). "
            "Using Seasonal-Naive baseline fallback."
        )
        backtest_summary: list[ModelBacktestSummary] = []
        folds: list[WalkForwardFold] = []
    else:
        selected_model, backtest_summary, folds = _run_walk_forward(
            dates,
            values,
            flt.horizon_days,
            clamp_non_negative=flt.clamp_non_negative,
        )
        fallback_used = not backtest_summary
        if n_days < 90:
            trust_level = "medium"
            disclaimer = (
                f"Limited history ({n_days} days < 90 days recommended baseline): seasonality and "
                "long-horizon prediction intervals may understate regime shifts."
            )
            if fallback_used:
                disclaimer += " Walk-forward CV skipped without a >= 14-day training fold."
        else:
            trust_level = "high"
            disclaimer = (
                f"History length ({n_days} days >= 90 days) supports seasonal decomposition and "
                "walk-forward validation."
            )

    fitter = _MODEL_FITTERS[selected_model]
    try:
        yhat, lower, upper = fitter(
            values,
            flt.horizon_days,
            clamp_non_negative=flt.clamp_non_negative,
        )
    except (ValueError, RuntimeError, ArithmeticError, KeyError, IndexError, np.linalg.LinAlgError):
        selected_model = "seasonal_naive"
        fallback_used = True
        yhat, lower, upper = _predict_seasonal_naive(
            values,
            flt.horizon_days,
            clamp_non_negative=flt.clamp_non_negative,
        )

    last_date = dates[-1]
    future_points: list[ForecastPoint] = []
    for h in range(1, flt.horizon_days + 1):
        f_date = last_date + timedelta(days=h)
        future_points.append(
            ForecastPoint(
                forecast_date=f_date,
                yhat=round(float(yhat[h - 1]), 4),
                lower_95=round(float(lower[h - 1]), 4),
                upper_95=round(float(upper[h - 1]), 4),
            )
        )

    return ForecastReport(
        analytics_schema=safe_schema,
        filters=flt,
        history_days=n_days,
        history_start=dates[0],
        history_end=last_date,
        selected_model=selected_model,
        fallback_used=fallback_used,
        trust_level=trust_level,
        trust_disclaimer=disclaimer,
        decomposition=decomposition,
        backtest_summary=backtest_summary,
        walk_forward_folds=folds,
        forecast=future_points,
    )


@log_execution("analytics.forecasting")
def generate_forecast(
    *,
    session: Session | None = None,
    analytics_schema: str = "analytics",
    date_from: date | None = None,
    date_to: date | None = None,
    branch_ids: Sequence[int] | None = None,
    metric: ForecastMetric = "net_sales",
    horizon_days: int = 7,
    include_cancelled: bool = False,
    clamp_non_negative: bool = True,
    require_consistent_snapshot: bool = True,
) -> ForecastReport:
    """Query `analytics` in a read-only `REPEATABLE READ` snapshot and forecast `horizon_days`."""
    safe_schema = validate_analytics_schema(analytics_schema)
    flt = ForecastFilter(
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        metric=metric,
        horizon_days=horizon_days,
        include_cancelled=include_cancelled,
        clamp_non_negative=clamp_non_negative,
    )

    def _run(active_session: Session) -> ForecastReport:
        cal_dates, invoices, movements, parent_invoices = load_time_series_tables(
            active_session,
            safe_schema,
            date_from=flt.date_from,
            effective_to=flt.date_to,
            branch_ids=flt.branch_ids,
        )
        report = forecast_from_records(
            invoices=invoices,
            movements=movements,
            calendar_dates=cal_dates,
            parent_invoices=parent_invoices,
            forecast_filter=flt,
            analytics_schema=safe_schema,
        )
        logger.info(
            "Forecast complete: schema=%s, history_days=%d, model=%s, trust=%s, horizon=%d",
            safe_schema,
            report.history_days,
            report.selected_model,
            report.trust_level,
            len(report.forecast),
        )
        return report

    return execute_in_readonly_snapshot(
        session,
        require_consistent_snapshot=require_consistent_snapshot,
        fn=_run,
    )
