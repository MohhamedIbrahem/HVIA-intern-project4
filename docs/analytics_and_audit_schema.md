# Analytics Star Schema (`analytics`) & Governance Audit Schema (`dq_audit`)

*Companion reference to [schema_documentation.md](schema_documentation.md) (which is auto-generated for `raw` by `python -m db.inspector`).*

---

## 1. Star Schema (`analytics` · 11 Tables) — `etl/load.py`

Granted strictly `SELECT`-only to `amira_readonly` (`hvia_app`):

| Table | Kind | Purpose |
|---|---|---|
| `dim_branches` | Dimension | Store branches (`branch_id`, `name`, `dq_status`, `created_cairo_date`) |
| `dim_sales_people` | Dimension | Sales representatives storing personal `name` and `name_normalized` alongside `sales_person_id` and `branch_id` *(downstream KPI/analytics outputs replace names with pseudonymous labels such as `Rep #N`)* |
| `dim_customers` | Dimension | Customer directory storing `customer_id`, customer `name` and `name_normalized`, `phone_valid`, `is_duplicate_suspect`, and `archived` *(raw contact PII such as `phone`/`email` is omitted; downstream analytics outputs expose pseudonymous `Customer #N` labels)* |
| `dim_products` | Dimension | Catalog products, current prices/margins (`margin_band`, `price_invalid`), and `canonical_product_name` |
| `dim_dates` | Dimension | Continuous daily calendar with `Africa/Cairo` keys and Fri/Sat `is_weekend` flag |
| `fact_invoices` | Fact | Historical invoice totals, discounts, valid-order flags (`is_valid_order`), and Cairo dates |
| `fact_invoice_items` | Fact | Historical line items preserving verbatim `unit_sale_price`/`line_total` + margin bands |
| `fact_payments` | Fact | Payment receipts linked to `payment_proofs` (`has_proof`) and `method` (normalized during `staging` repair when matched) |
| `fact_expenses` | Fact | Operating expense transactions grouped by branch with `method` copied verbatim from `expenses.method` (unnormalized) |
| `fact_treasury_movements` | Fact | Unified signed (`IN`/`OUT`) movement ledger across all 6 treasury sources (`signed_amount = amount` for `IN`, `-amount` for `OUT`) |
| `dq_summary_metrics` | Audit Mart | ETL batch row counts, financial parity metrics, margin-band counts, and review queue totals (for Pandera/SQL validation counts, see `ValidationReport` in `data_quality/validator.py` / `reports/data_quality_final_report.json`) |

---

## 2. Governance Audit Schema (`dq_audit` · 7 Tables) — `data_quality/repairer.py`, `data_quality/review_queue.py`

| Table | Purpose |
|---|---|
| `repair_batches` | Batch run metadata (`batch_id`, `status`, `executed_by`, timestamps) |
| `repair_log` | Reversible field-level audit trail (`old_value`, `new_value`, JSON typed scalar encoding, `rule_id`) |
| `lineage_links` | Records `raw`-to-`staging` repair links and `analytics` lineage exclusively for `entity_type = 'fact_invoices'` |
| `ai_suggestions` | Local `qwen3.5:4b` responses + validator verdict keyed by `prompt_hash` (normalized cluster SHA-256 hash for cluster adjudication; `compute_catalog_match_hash(...)` for manual catalog matching) |
| `financial_discrepancies` | Computed vs stored invoice/payment variances (`base_key`, `OPEN`/`EXPLAINED`/`RESOLVED`) |
| `duplicate_clusters` | Candidate duplicate customer/product clusters flagged for non-destructive review |
| `review_queue` | Tier-2 AI & Tier-3 human review queue (`queue_key`, `base_key`, `item_type`, `tier`, `status`: `PENDING`/`APPROVED`/`REJECTED`/`DEFERRED`) — `evidence_revision` is computed dynamically on `ReviewQueueItem` objects rather than stored as a table column |
