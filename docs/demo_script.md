# Live Demo Walkthrough — HVIA Task 04 (Amira Al Sebou)

**Target Duration:** 6–8 minutes  
**Theme:** *From Messy Data to Trusted Decisions*

---

## Pre-Flight Checklist (Before Presenting)

1. Confirm containers are healthy and well within the `1.916 GiB` Docker VM RAM budget:
   ```bash
   docker compose up -d
   docker compose ps
   docker stats --no-stream
   ```
   Verify `hvia_postgres` (`512 MiB` limit) and `hvia_dashboard` (`768 MiB` limit) are both `healthy`, with **no Ollama container running in Docker** (Ollama stays native on Windows at `http://localhost:11434` / `host.docker.internal:11434`).
2. Confirm health endpoint & UI availability:
   ```bash
   curl http://localhost:8501/_stcore/health
   ```
3. Keep `python -m data_quality.validator` and `reports/etl_pipeline_summary.json` generated so the landing Overview displays live DQ Before/After numbers and pipeline checkpoints cleanly.

---

## Minute 0–1: Architecture & Non-Negotiable Governance Rules

- Open `http://localhost:8501` in the browser (**Overview & System Health**).
- Point out the persistent **Sidebar System Health Panel**:
  - `PostgreSQL Connected` via non-superuser `hvia_app` (SELECT granted through `amira_readonly`; dashboard pages read only `"analytics"`)
  - `ETL Last Run: COMPLETED`
  - `Ollama Ready (qwen3.5:4b)` or `Ollama Offline (qwen3.5:4b)` (never any external cloud LLM)
- Highlight the **4 governance guarantees**:
  1. `raw` (42 tables) is protected by 84 `ENABLE ALWAYS` triggers and `raw_owner` ownership — 0 rows modified, 0 records deleted.
  2. Historical invoice prices are preserved verbatim in `fact_invoices` / `fact_invoice_items`.
  3. All automated & AI-assisted cleaning runs in `staging` with full field-level rollback logging in `dq_audit.repair_log`.
  4. Pandera (`19` contracts) and SQL assertions confirm zero regressions across ETL reloads.

---

## Minute 1–2: Landing Overview — Data Quality Before / After & Pipeline Checkpoints

- Show the 4 top DQ KPI cards and the grouped **Before vs After DQ Findings** bar chart (`counts_by_dimension_before` vs `after`).
- Point out the 6 **ETL Pipeline Checkpoints** (`extract_raw` -> `repair_staging` -> `populate_review_queue` -> `transform_star_schema` -> `load_analytics` -> `verify_parity_and_integrity`) matching `raw` financial parity cleanly (`4,548` loaded analytics rows).

---

## Minute 2–3: App 01 — Executive Command Center

- Click **01 · Executive Command**.
- Change the shared sidebar filters (date range or branch selection) to show how filters apply in `Africa/Cairo` timezone (`cairo_date`) and remain persisted when switching apps.
- Toggle **Include Cancelled / Draft Orders** to demonstrate non-destructive exclusion (`is_valid_order = TRUE` vs `FALSE`) without dropping cancelled revenue audit trails.
- Highlight bilingual Arabic/English branch breakdown and top sales rep KPIs (pseudonymous labels on UI analytics).

---

## Minute 3–5: App 02 — Product Pricing & Profit Lab

- Navigate to **02 · Pricing & Profit Lab**.
- Contrast **Catalog Margin (`dim_products`)** against **Realized Historical Sales Margin (`fact_invoice_items`)**, proving historical invoices remain untouched even when catalog prices change.
- Inspect the **Margin Band Distribution** (`High >=40%`, `Normal 20%–<40%`, `Low <20%`, `Invalid`) and test the **What-If Price Simulator** slider on negative-margin or zero-price anomalies.

---

## Minute 5–6: App 03 — Customer 360 & Retention

- Navigate to **03 · Customer 360 & Retention**.
- Point out the **Zero-PII Guarantee**: all views expose pseudonymous identifiers (`Customer #N`), never raw phone numbers, emails, or street addresses (`phone_valid` & `is_duplicate_suspect` quality flags stay intact).
- Show **RFM Segments**, **KMeans Cluster Validation** (Silhouette score comparison), **Monthly Cohort Retention Heatmap**, and actionable **Next Best Action** counts.

---

## Minute 6–7: App 04 — Treasury Reconciliation

- Navigate to **04 · Treasury Reconciliation**.
- Walk through the **6-Source Cash Bridge Waterfall** combining inflows (`treasury_additions`, `payments`, positive `partner_transactions`) and outflows (`refunds`, `expenses`, `supplier_payments`, partner withdrawals).
- Show **Payment Proof Coverage (`has_proof`)** and invoice/payment variance diagnostics surfaced from `dq_audit`.

---

## Minute 7–8: App 05 — Forecasting, Anomalies & Safe Export

- Navigate to **05 · Forecasting & Anomaly**.
- Review backtest metrics (`MAE`, `RMSE`, `sMAPE` across Seasonal Naive, ETS, ARIMA) and **95% Prediction Intervals** on active Cairo demand, alongside explainable **IsolationForest + Robust Z-Score** anomaly alerts.
- Click a **CSV/Excel Export** button on any view and note formula-injection neutralization (`'=` prefixing) + PII column stripping.
