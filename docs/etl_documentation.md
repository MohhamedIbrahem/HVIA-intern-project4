# ETL Pipeline & Star-Schema Lineage (`raw` → `staging` → `analytics`)

*Module suite: `etl/restore.py`, `etl/extract.py`, `etl/transform.py`, `etl/load.py`, `etl/pipeline.py`*

---

## 1. Pipeline Guarantees

1. **Idempotency:** Running `python -m etl.pipeline` repeatedly produces identical star-schema row counts and financial aggregates via MVCC-safe transactional cleanup and deterministic sorting (`etl/load.py`).
2. **Source Immutability:** `etl/extract.py` computes deterministic table-level and schema-level SHA-256 checksums (`compute_schema_checksum`) before and after execution and compares them (`verify_source_integrity`), failing if pre- and post-run snapshots differ. Note that any changes made and reverted between those two snapshots are not detected.
3. **Historical Price Preservation:** `fact_invoices` and `fact_invoice_items` preserve source order prices, discounts, shipping, and line totals verbatim (`unit_sale_price`, `unit_cost_price`, `line_total`). Catalog price edits live separately in `dim_products`.
4. **Full Audit Lineage:** Every analytics invoice record links back to `staging.invoices` and `raw.invoices` via `dq_audit.lineage_links`.

---

## 2. Six Orchestration Checkpoints (`etl/pipeline.py`)

| # | Checkpoint | Primary Module(s) | Behavior |
|---|---|---|---|
| 1 | `extract_raw` | `etl/extract.py` | Captures deterministic SHA-256 manifest & financial totals (`invoices.total_sum`, `invoice_items.line_total_sum`) across all 42 `raw` tables (`9,492` rows). |
| 2 | `repair_staging` | `data_quality/transform_rules.py`, `ai/advisor.py` | Clones 42 tables into `staging` (`0` deletions), executes Tier-1 deterministic repairs (Unicode NFC Arabic, phones, methods), optionally invokes local `qwen3.5:4b` Tier-2 advisor (unless `--no-ai` is passed), and logs changes to `dq_audit.repair_log`. |
| 3 | `populate_review_queue` | `data_quality/review_queue.py` | Detects financial discrepancies (`113`), duplicate clusters (`110`), and validator-rejected/human-gated Tier-2 items into `dq_audit.review_queue`. |
| 4 | `transform_star_schema` | `etl/transform.py` | Shapes in-memory `TransformBundle`: 5 dimensions (`dim_branches`, `dim_sales_people`, `dim_customers`, `dim_products`, continuous `dim_dates`), 5 facts (`fact_invoices`, `fact_invoice_items`, `fact_payments`, `fact_expenses`, `fact_treasury_movements`), and `dq_summary_metrics`. |
| 5 | `load_analytics` | `etl/load.py` | Creates/widens tables (`NUMERIC(18, 6)` `margin_pct`), performs transactional MVCC reload (`4,548` total star-schema rows), grants `SELECT` to `amira_readonly`, and records `lineage_links`. |
| 6 | `verify_parity_and_integrity` | `etl/pipeline.py`, `etl/extract.py` | Compares `raw` pre-run checksum/financial totals against the in-memory `TransformBundle` lists (`fact_invoices`, `fact_invoice_items`) and tracked insert-helper row counts (`load_summary.table_row_counts`), and confirms the pre/post `raw` SHA-256 checksums match. Persisted `analytics` table values are verified separately by `data_quality/validator.py`. |

---

## 3. Core Business Transformations (`etl/transform.py`)

### Order Validity (`compute_is_valid_order`)
- Excludes cancelled orders (`UPPER(TRIM(status)) == 'CANCELLED'`) and drafts (`is_draft IS TRUE`) by setting `is_valid_order = FALSE` without removing records from `fact_invoices` or `fact_invoice_items`.

### Cairo Calendar Normalization (`to_cairo_date`, `dim_dates`)
- Converts UTC/offset timestamps cleanly to **`Africa/Cairo`** dates (`cairo_date`) and integer keys (`YYYYMMDD` `date_key`).
- Builds continuous zero-gap `dim_dates` rows across the entire observed `[min_date .. max_date]` span, flagging Egyptian business weekends (**Friday** weekday `4` and **Saturday** weekday `5`) as `is_weekend = TRUE`.

### Margin Enrichment (`compute_margin_metrics`)
Computed purely from historical unit figures (or catalog prices for `dim_products`):
- `unit_margin = unit_sale - unit_cost`
- `margin_amount = unit_margin * quantity`
- `margin_pct = unit_margin / unit_sale` (`None` when `unit_sale <= 0`)
- `margin_band`:
  - `High (≥40%)` when `margin_pct >= 0.40`
  - `Normal (20%–<40%)` when `0.20 <= margin_pct < 0.40`
  - `Low (<20%)` when `margin_pct < 0.20`
  - `Invalid (zero price)` when `unit_sale <= 0` (preserving exact loss metrics such as `-cost * qty`)

### Unified 6-Source Treasury Bridge (`fact_treasury_movements`)
Combines all 6 monetary sources using `classify_treasury_direction`:
- **Inflows (`IN`):** `treasury_additions`, `payments`, positive `partner_transactions` (deposits/contributions) — keeps source `amount` quantized to two decimal places (`signed_amount = amount`).
- **Outflows (`OUT`):** `refunds`, `expenses`, `supplier_payments`, partner withdrawals/distributions — quantizes source `amount` to two decimal places and negates it (`signed_amount = -amount`) without normalizing its magnitude via `abs()`. Consequently, a negative source `amount` under an outflow category yields `direction="OUT"` with a positive `signed_amount`.

---

## 4. Running & Verifying the ETL Pipeline

```bash
# Full ETL with local Ollama Tier-2 advisor (default; falls back if Ollama is down)
python -m etl.pipeline --json-out reports/etl_pipeline_summary.json

# Deterministic ETL bypassing live LLM calls (recommended when local Ollama times out)
python -m etl.pipeline --no-ai --json-out reports/etl_pipeline_summary.json

# Post-ETL Pandera (19 contracts) & SQL assertion validation gate
python -m data_quality.validator --json-out reports/data_quality_final_report.json
```

> [!NOTE]
> When running with `--no-ai`, Tier-2 candidate suggestions are routed to `dq_audit.review_queue` with `PENDING` status (`826` entries on the baseline dataset) so downstream analytics and dashboards remain 100% operational cleanly.
