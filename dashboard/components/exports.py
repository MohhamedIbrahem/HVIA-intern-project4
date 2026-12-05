# dashboard/components/exports.py
"""
P5-T01: Safe CSV & styled multi-sheet Excel exports for BI dashboards.

Protects exports against CSV/Excel formula injection, blocks accidentally leaking
sensitive PII columns, encodes CSV with UTF-8 BOM for Microsoft Excel Arabic support,
and appends sanitized filter/schema metadata without exposing credentials or DSNs.
"""

from __future__ import annotations

import io
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import openpyxl
import pandas as pd
import streamlit as st
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from dashboard.components.arabic import bilingual_label, normalize_arabic_display

PII_EXPORT_BLOCKLIST: frozenset[str] = frozenset(
    {
        "phone",
        "mobile",
        "email",
        "address",
        "street",
        "password",
        "password_hash",
        "national_id",
        "ssn",
        "customer_phone",
        "customer_mobile",
        "raw_phone",
        "dsn",
        "database_url",
    }
)

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_INVALID_SHEET_CHARS_RE = re.compile(r"[:\\/?*\[\]]")
_HEADER_FILL = PatternFill(start_color="0F4C81", end_color="0F4C81", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True)


def sanitize_formula_text(value: Any) -> Any:
    """Neutralize spreadsheet formula triggers on string values cleanly."""
    if not isinstance(value, str):
        return value
    stripped_lead = value.lstrip()
    if value.startswith(_FORMULA_PREFIXES) or stripped_lead.startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


def sanitize_export_dataframe(
    df: pd.DataFrame | None,
    *,
    sanitize_formulas: bool = True,
    drop_pii_columns: bool = True,
) -> pd.DataFrame:
    """Drop blocked PII columns and sanitize formula triggers without mutating caller DataFrame."""
    if df is None:
        return pd.DataFrame()
    out = df.copy()
    if drop_pii_columns and not out.empty or drop_pii_columns and len(out.columns) > 0:
        keep_cols = [c for c in out.columns if str(c).strip().lower() not in PII_EXPORT_BLOCKLIST]
        out = out.loc[:, keep_cols]

    for col in out.columns:
        series = out[col]
        # Convert tz-aware datetimes cleanly for Excel compatibility
        if isinstance(series.dtype, pd.DatetimeTZDtype):
            out[col] = series.dt.tz_convert("UTC").dt.tz_localize(None)
        elif sanitize_formulas and (
            pd.api.types.is_string_dtype(series) or series.dtype == object
        ):
            out[col] = series.map(
                lambda v: sanitize_formula_text(v) if isinstance(v, str) else v
            )
    return out


def dataframe_to_csv_bytes(
    df: pd.DataFrame | None,
    *,
    sanitize_formulas: bool = True,
    drop_pii_columns: bool = True,
    include_bom: bool = True,
) -> bytes:
    """Serialize a DataFrame safely to UTF-8 CSV bytes (`utf-8-sig` BOM default for Excel)."""
    clean_df = sanitize_export_dataframe(
        df,
        sanitize_formulas=sanitize_formulas,
        drop_pii_columns=drop_pii_columns,
    )
    encoding = "utf-8-sig" if include_bom else "utf-8"
    return clean_df.to_csv(index=False).encode(encoding)


def _safe_sheet_title(raw_name: str, existing: set[str]) -> str:
    cleaned = _INVALID_SHEET_CHARS_RE.sub("-", normalize_arabic_display(raw_name)) or "Sheet"
    base = cleaned[:31]
    candidate = base
    idx = 2
    while candidate in existing:
        suffix = f"_{idx}"
        candidate = f"{base[: 31 - len(suffix)]}{suffix}"
        idx += 1
    existing.add(candidate)
    return candidate


def _excel_cell_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, Decimal):
        return float(val) if val.is_finite() else None
    try:
        if pd.isna(val):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(val, pd.Timestamp):
        dt = val.to_pydatetime()
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    if isinstance(val, datetime) and val.tzinfo is not None:
        return val.astimezone(UTC).replace(tzinfo=None)
    return sanitize_formula_text(val)


def _write_dataframe_sheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    df: pd.DataFrame,
    *,
    rtl: bool = False,
) -> None:
    if rtl:
        ws.views.sheetView[0].rightToLeft = True
    headers = [str(c) for c in df.columns]
    if not headers:
        ws.append(["No data available"])
        return

    ws.append([sanitize_formula_text(h) for h in headers])
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    for row in df.itertuples(index=False, name=None):
        ws.append([_excel_cell_value(v) for v in row])

    for col_idx, header in enumerate(headers, 1):
        max_len = len(header)
        for row_idx in range(2, min(ws.max_row, 200) + 1):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, len(str(val)))
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 4, 12), 48)


def dataframes_to_excel_bytes(
    sheets: Mapping[str, pd.DataFrame],
    *,
    metadata: Mapping[str, Any] | None = None,
    sanitize_formulas: bool = True,
    drop_pii_columns: bool = True,
    rtl: bool = False,
) -> bytes:
    """Build a styled multi-sheet Excel workbook (`bytes`) with optional sanitized Metadata tab."""
    wb = openpyxl.Workbook()
    used_names: set[str] = set()

    first_sheet = True
    items = list(sheets.items()) if sheets else [("Data", pd.DataFrame())]
    for sheet_name, raw_df in items:
        clean_df = sanitize_export_dataframe(
            raw_df,
            sanitize_formulas=sanitize_formulas,
            drop_pii_columns=drop_pii_columns,
        )
        title = _safe_sheet_title(sheet_name, used_names)
        if first_sheet:
            ws = wb.active
            assert ws is not None
            ws.title = title
            first_sheet = False
        else:
            ws = wb.create_sheet(title=title)
        _write_dataframe_sheet(ws, clean_df, rtl=rtl)

    meta_rows = [
        {"field": "exported_at_utc", "value": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%SZ")},
        {"field": "analytics_schema", "value": "analytics"},
    ]
    if metadata:
        for k, v in metadata.items():
            key_norm = str(k).strip().lower()
            if any(bad in key_norm for bad in ("password", "secret", "dsn", "token", "url")):
                continue
            meta_rows.append(
                {
                    "field": sanitize_formula_text(str(k)),
                    "value": sanitize_formula_text("" if v is None else str(v)),
                }
            )
    meta_ws = wb.create_sheet(title=_safe_sheet_title("Metadata", used_names))
    _write_dataframe_sheet(meta_ws, pd.DataFrame(meta_rows), rtl=False)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def render_export_buttons(
    df: pd.DataFrame | None,
    *,
    filename_prefix: str,
    excel_sheets: Mapping[str, pd.DataFrame] | None = None,
    metadata: Mapping[str, Any] | None = None,
    key_prefix: str = "export",
    primary_sheet_name: str = "Report",
) -> None:
    """Render side-by-side CSV and Excel `st.download_button` controls cleanly."""
    clean_prefix = re.sub(r"[^A-Za-z0-9_-]+", "_", filename_prefix.strip()) or "hvia_export"
    sheets_map = dict(excel_sheets) if excel_sheets else {primary_sheet_name: df if df is not None else pd.DataFrame()}

    col_csv, col_xlsx = st.columns(2, gap="small")
    with col_csv:
        st.download_button(
            label=bilingual_label("Download CSV", "تنزيل CSV"),
            data=lambda: dataframe_to_csv_bytes(df),
            file_name=f"{clean_prefix}.csv",
            mime="text/csv",
            icon=":material/download:",
            width="stretch",
            key=f"{key_prefix}_csv_btn",
        )
    with col_xlsx:
        st.download_button(
            label=bilingual_label("Download Excel (.xlsx)", "تنزيل Excel"),
            data=lambda: dataframes_to_excel_bytes(sheets_map, metadata=metadata),
            file_name=f"{clean_prefix}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            icon=":material/table_view:",
            width="stretch",
            key=f"{key_prefix}_xlsx_btn",
        )
