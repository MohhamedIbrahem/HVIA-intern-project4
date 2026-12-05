# dashboard/components/filters.py
"""
P5-T01: Persistent sidebar filter controls and deterministic DataFrame slicing.

Maps Streamlit sidebar selections into immutable `DashboardFilterState` objects
compatible with Phase 4 analytics modules (`analytics/kpis.py`, `pricing.py`,
`customer.py`, `treasury.py`, `forecasting.py`, `anomaly.py`).
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any

import pandas as pd
import streamlit as st
from pydantic import BaseModel, Field, field_validator, model_validator

from analytics._common import (
    is_missing_scalar,
    normalize_id_tuple,
    normalize_str_tuple,
    to_optional_date,
    to_optional_int,
)
from dashboard.components.arabic import bilingual_label, normalize_arabic_display

DEFAULT_BRANCH_LABEL = "All Branches"

_KEY_DATE_RANGE = "hvia_filter_date_range"
_KEY_BRANCHES = "hvia_filter_branches"
_KEY_SALES_REPS = "hvia_filter_sales_reps"
_KEY_METHODS = "hvia_filter_methods"
_KEY_INCLUDE_CANCELLED = "hvia_filter_include_cancelled"

_PERSIST_DATE_RANGE = "_hvia_persist_date_range"
_PERSIST_BRANCHES = "_hvia_persist_branches"
_PERSIST_SALES_REPS = "_hvia_persist_sales_reps"
_PERSIST_METHODS = "_hvia_persist_methods"
_PERSIST_INCLUDE_CANCELLED = "_hvia_persist_include_cancelled"
_PERSIST_LAST_PAGE = "_hvia_persist_last_page"

_HAS_PERSIST_STATE: bool = "persist_state" in inspect.signature(st.multiselect).parameters
_PERSIST_KWARG: dict[str, Any] = {"persist_state": "session"} if _HAS_PERSIST_STATE else {}

_FILTER_PERSIST_PAIRS: tuple[tuple[str, str], ...] = (
    (_KEY_DATE_RANGE, _PERSIST_DATE_RANGE),
    (_KEY_BRANCHES, _PERSIST_BRANCHES),
    (_KEY_SALES_REPS, _PERSIST_SALES_REPS),
    (_KEY_METHODS, _PERSIST_METHODS),
    (_KEY_INCLUDE_CANCELLED, _PERSIST_INCLUDE_CANCELLED),
)


class DashboardFilterState(BaseModel):
    """Validated filter state shared across BI dashboards and analytics calls."""

    date_from: date | None = None
    date_to: date | None = None
    branch_ids: tuple[int, ...] | None = None
    sales_person_ids: tuple[int, ...] | None = None
    methods: tuple[str, ...] | None = None
    include_cancelled: bool = False

    @field_validator("branch_ids", "sales_person_ids", mode="before")
    @classmethod
    def _coerce_ids(cls, value: Any) -> tuple[int, ...] | None:
        return normalize_id_tuple(value)

    @field_validator("methods", mode="before")
    @classmethod
    def _coerce_methods(cls, value: Any) -> tuple[str, ...] | None:
        return normalize_str_tuple(value)

    @model_validator(mode="after")
    def _validate_dates(self) -> DashboardFilterState:
        if self.date_from is not None and self.date_to is not None and self.date_from > self.date_to:
            raise ValueError(
                f"date_from must be <= date_to (got {self.date_from} > {self.date_to})"
            )
        return self

    def has_active_filters(self) -> bool:
        return any(
            (
                self.date_from is not None,
                self.date_to is not None,
                self.branch_ids is not None,
                self.sales_person_ids is not None,
                self.methods is not None,
                self.include_cancelled,
            )
        )

    def to_date_branch_kwargs(self) -> dict[str, Any]:
        return {
            "date_from": self.date_from,
            "date_to": self.date_to,
            "branch_ids": self.branch_ids,
            "include_cancelled": self.include_cancelled,
        }

    def to_kpi_kwargs(self) -> dict[str, Any]:
        return {
            **self.to_date_branch_kwargs(),
            "sales_person_ids": self.sales_person_ids,
        }

    def to_treasury_kwargs(self) -> dict[str, Any]:
        return {
            **self.to_date_branch_kwargs(),
            "methods": self.methods,
        }


class BranchOption(BaseModel):
    """Display option pair for branch filter selectors."""

    branch_id: int
    name: str
    active: bool = True

    @property
    def label(self) -> str:
        clean = normalize_arabic_display(self.name) or f"Branch #{self.branch_id}"
        return f"{clean} (#{self.branch_id})"


class SalesRepOption(BaseModel):
    """Display option pair for sales representative selectors."""

    sales_person_id: int
    label_text: str = Field(default="")

    @property
    def label(self) -> str:
        clean = normalize_arabic_display(self.label_text)
        return f"{clean} (#{self.sales_person_id})" if clean else f"Rep #{self.sales_person_id}"


def resolve_multiselect_ids(
    selected_labels: Sequence[str],
    label_to_id: Mapping[str, int],
) -> tuple[int, ...] | None:
    """
    Convert multiselect labels into an ID filter tuple (`None` = All, when empty or all multi-options chosen).
    """
    if not selected_labels:
        return None
    if not label_to_id:
        return ()
    seen: list[int] = []
    for lbl in selected_labels:
        if lbl in label_to_id:
            val = int(label_to_id[lbl])
            if val not in seen:
                seen.append(val)
    if not seen:
        return ()
    all_ids = set(label_to_id.values())
    if len(all_ids) > 1 and set(seen) == all_ids:
        return None
    return tuple(seen)


def resolve_multiselect_strings(
    selected_values: Sequence[str],
    all_values: Sequence[str],
) -> tuple[str, ...] | None:
    """Convert multiselect strings into a tuple (`None` = All, when empty or all multi-options chosen)."""
    if not selected_values:
        return None
    valid_set = {s for v in all_values if (s := str(v).strip())}
    if not valid_set:
        return ()
    clean: list[str] = []
    for v in selected_values:
        s = str(v).strip()
        if s in valid_set and s not in clean:
            clean.append(s)
    if not clean:
        return ()
    if len(valid_set) > 1 and set(clean) == valid_set:
        return None
    return tuple(clean)


def apply_filter_to_dataframe(
    df: pd.DataFrame,
    flt: DashboardFilterState,
    *,
    date_col: str | None = "cairo_date",
    branch_col: str | None = "branch_id",
    sales_person_col: str | None = "sales_person_id",
    method_col: str | None = None,
    valid_col: str | None = "is_valid_order",
) -> pd.DataFrame:
    """
    Filter a DataFrame deterministically using `DashboardFilterState` rules.

    Safe on empty DataFrames and `pd.NA` / `pd.Timestamp` / ISO date strings.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=list(df.columns) if df is not None else [])

    mask = pd.Series(True, index=df.index, dtype=bool)

    if not flt.include_cancelled and valid_col and valid_col in df.columns:
        valid_series = df[valid_col].map(lambda v: True if is_missing_scalar(v) else bool(v))
        mask &= valid_series

    if (flt.date_from is not None or flt.date_to is not None) and date_col and date_col in df.columns:
        parsed_dates = df[date_col].map(to_optional_date)
        date_ok = parsed_dates.notna()
        if flt.date_from is not None:
            date_ok &= parsed_dates.map(lambda d: d is not None and d >= flt.date_from)
        if flt.date_to is not None:
            date_ok &= parsed_dates.map(lambda d: d is not None and d <= flt.date_to)
        mask &= date_ok

    if flt.branch_ids is not None and branch_col and branch_col in df.columns:
        allowed_branches = set(flt.branch_ids)
        if not allowed_branches:
            return df.iloc[0:0].copy()
        parsed_branches = df[branch_col].map(to_optional_int)
        mask &= parsed_branches.map(lambda b: b is not None and b in allowed_branches)

    if flt.sales_person_ids is not None and sales_person_col and sales_person_col in df.columns:
        allowed_reps = set(flt.sales_person_ids)
        if not allowed_reps:
            return df.iloc[0:0].copy()
        parsed_reps = df[sales_person_col].map(to_optional_int)
        mask &= parsed_reps.map(lambda s: s is not None and s in allowed_reps)

    if flt.methods is not None and method_col and method_col in df.columns:
        allowed_methods = {m.lower() for m in flt.methods}
        if not allowed_methods:
            return df.iloc[0:0].copy()
        mask &= df[method_col].map(
            lambda m: not is_missing_scalar(m) and str(m).strip().lower() in allowed_methods
        )

    return df.loc[mask].copy()


def _parse_date_input(raw_val: Any) -> tuple[date | None, date | None]:
    if raw_val is None:
        return None, None
    if isinstance(raw_val, (tuple, list)):
        if len(raw_val) == 0:
            return None, None
        if len(raw_val) == 1:
            d0 = to_optional_date(raw_val[0])
            return d0, d0
        return to_optional_date(raw_val[0]), to_optional_date(raw_val[1])
    d_single = to_optional_date(raw_val)
    return d_single, d_single


def init_filter_session_state(
    *,
    default_date_from: date | None = None,
    default_date_to: date | None = None,
) -> None:
    """Initialize and rehydrate persistent sidebar filter keys in `st.session_state`."""
    default_range: tuple[date, date] | tuple[()] = (
        (default_date_from, default_date_to)
        if default_date_from is not None and default_date_to is not None
        else ()
    )
    defaults: dict[str, Any] = {
        _KEY_DATE_RANGE: default_range,
        _KEY_BRANCHES: [],
        _KEY_SALES_REPS: [],
        _KEY_METHODS: [],
        _KEY_INCLUDE_CANCELLED: False,
    }
    for widget_key, persist_key in _FILTER_PERSIST_PAIRS:
        if widget_key not in st.session_state:
            st.session_state[widget_key] = (
                st.session_state[persist_key]
                if persist_key in st.session_state
                else defaults[widget_key]
            )
        st.session_state.setdefault(persist_key, st.session_state[widget_key])


def reset_filter_state(
    default_date_from: date | None,
    default_date_to: date | None,
) -> None:
    """Restore shared sidebar filter keys and persistent backups to their initial defaults."""
    default_range: tuple[date, date] | tuple[()] = (
        (default_date_from, default_date_to)
        if default_date_from is not None and default_date_to is not None
        else ()
    )
    reset_vals: dict[str, Any] = {
        _KEY_DATE_RANGE: default_range,
        _KEY_BRANCHES: [],
        _KEY_SALES_REPS: [],
        _KEY_METHODS: [],
        _KEY_INCLUDE_CANCELLED: False,
    }
    for widget_key, persist_key in _FILTER_PERSIST_PAIRS:
        val = list(reset_vals[widget_key]) if isinstance(reset_vals[widget_key], list) else reset_vals[widget_key]
        st.session_state[widget_key] = val
        st.session_state[persist_key] = list(val) if isinstance(val, list) else val


_reset_filter_state = reset_filter_state


def render_sidebar_filters(
    *,
    min_date: date | None = None,
    max_date: date | None = None,
    default_date_from: date | None = None,
    default_date_to: date | None = None,
    branches: Sequence[BranchOption | Mapping[str, Any]] = (),
    sales_reps: Sequence[SalesRepOption | Mapping[str, Any]] = (),
    payment_methods: Sequence[str] = (),
    show_sales_reps: bool = True,
    show_methods: bool = False,
    show_include_cancelled: bool = True,
    key_prefix: str = "hvia",
    on_reset: Callable[[], None] | None = None,
) -> DashboardFilterState:
    """
    Render persistent sidebar filters and return a validated `DashboardFilterState`.
    """
    init_filter_session_state(
        default_date_from=default_date_from or min_date,
        default_date_to=default_date_to or max_date,
    )
    if st.session_state.get(_PERSIST_LAST_PAGE) != key_prefix:
        for widget_key, persist_key in _FILTER_PERSIST_PAIRS:
            if persist_key in st.session_state:
                persisted = st.session_state[persist_key]
                st.session_state[widget_key] = list(persisted) if isinstance(persisted, list) else persisted
        st.session_state[_PERSIST_LAST_PAGE] = key_prefix

    branch_map: dict[str, int] = {}
    for br in branches:
        opt = (
            br
            if isinstance(br, BranchOption)
            else BranchOption(
                branch_id=int(br.get("branch_id", br.get("id", 0))),
                name=str(br.get("name") or ""),
                active=bool(br.get("active", True)),
            )
        )
        branch_map[opt.label] = opt.branch_id

    rep_map: dict[str, int] = {}
    for rep in sales_reps:
        opt = (
            rep
            if isinstance(rep, SalesRepOption)
            else SalesRepOption(
                sales_person_id=int(rep["sales_person_id"]),
                label_text=str(rep.get("label") or rep.get("name") or ""),
            )
        )
        rep_map[opt.label] = opt.sales_person_id

    clean_methods = [str(m).strip() for m in payment_methods if str(m).strip()]

    with st.sidebar:
        st.header(bilingual_label("Filters", "عوامل التصفية"), divider=True)

        d_start = default_date_from or min_date
        d_end = default_date_to or max_date
        raw_range = st.date_input(
            bilingual_label("Date range", "الفترة الزمنية"),
            min_value=min_date,
            max_value=max_date,
            key=_KEY_DATE_RANGE,
            help="Filter analytics metrics within this Cairo calendar date range.",
            **_PERSIST_KWARG,
        )
        date_from, date_to = _parse_date_input(raw_range)
        if date_from is not None and date_to is not None and date_from > date_to:
            date_from, date_to = date_to, date_from

        selected_branch_labels = st.multiselect(
            bilingual_label("Branches", "الفروع"),
            options=list(branch_map),
            placeholder=DEFAULT_BRANCH_LABEL,
            key=_KEY_BRANCHES,
            **_PERSIST_KWARG,
        )
        branch_ids = resolve_multiselect_ids(selected_branch_labels, branch_map)

        sales_person_ids: tuple[int, ...] | None = None
        if show_sales_reps and rep_map:
            selected_rep_labels = st.multiselect(
                bilingual_label("Sales representatives", "مناديب المبيعات"),
                options=list(rep_map),
                placeholder="All Sales Reps",
                key=_KEY_SALES_REPS,
                **_PERSIST_KWARG,
            )
            sales_person_ids = resolve_multiselect_ids(selected_rep_labels, rep_map)

        methods: tuple[str, ...] | None = None
        if show_methods and clean_methods:
            selected_methods = st.multiselect(
                bilingual_label("Payment methods", "طرق الدفع"),
                options=clean_methods,
                placeholder="All Methods",
                key=_KEY_METHODS,
                **_PERSIST_KWARG,
            )
            methods = resolve_multiselect_strings(selected_methods, clean_methods)

        include_cancelled = False
        if show_include_cancelled:
            include_cancelled = st.toggle(
                bilingual_label("Include cancelled & draft", "تضمين الملغي والمسودات"),
                key=_KEY_INCLUDE_CANCELLED,
                **_PERSIST_KWARG,
            )

        st.button(
            bilingual_label("Reset filters", "إعادة ضبط الفلاتر"),
            key=f"{key_prefix}_reset_filters_btn",
            icon=":material/restart_alt:",
            width="stretch",
            on_click=on_reset or _reset_filter_state,
            args=() if on_reset else (d_start, d_end),
        )

        st.session_state[_PERSIST_DATE_RANGE] = raw_range
        st.session_state[_PERSIST_BRANCHES] = list(selected_branch_labels)
        if show_sales_reps and rep_map:
            st.session_state[_PERSIST_SALES_REPS] = list(selected_rep_labels)
        if show_methods and clean_methods:
            st.session_state[_PERSIST_METHODS] = list(selected_methods)
        if show_include_cancelled:
            st.session_state[_PERSIST_INCLUDE_CANCELLED] = bool(include_cancelled)

    return DashboardFilterState(
        date_from=date_from,
        date_to=date_to,
        branch_ids=branch_ids,
        sales_person_ids=sales_person_ids,
        methods=methods,
        include_cancelled=include_cancelled,
    )
