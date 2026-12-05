# Data Quality Remediation & Validation Summary

*Validated `raw` -> `staging` -> `analytics` on `2026-12-05T13:25:18.543758+00:00` — aggregate counts and rule checks only, zero PII.*

## Validation Gate: **PASSED**

- **Pandera Contracts:** 19/19 schemas passed (`8` staging core tables + `11` analytics star-schema tables).
- **SQL Business Assertions:** 8/8 Completeness, Validity, Uniqueness, and Consistency rules passed.
- **Historical Data Integrity:** `0 dropped rows` across 42 cloned tables; `0` raw-to-staging and `0` raw-to-analytics item/invoice price differences (`SUM(invoices.total) = 1,088,639.22`, `SUM(invoice_items.line_total) = 1,098,095.22`).

## Key Remediation Improvements (`raw` -> `staging`)

| Metric | Pre-Repair (`raw`) | Post-Repair (`staging`) | Net Change |
|---|---:|---:|---:|
| Scoped Tier-1 Target Issues | 362 | 0 | -362 |
| Dirty / Placeholder Phone Formats | 322 | 0 | -322 |
| Business Text Whitespace / Unicode Cleanups | 40 resolved in 9 target cols | 0 remaining in target cols | -40 |
| Overall Tier-1 Issues (Source Cols) | 2,609 | 2,569 | -40 |
| Unexpected Regressions | — | 0 | 0 |

## Metric Scope (read before comparing totals)

- **Not a like-for-like total:** the `7,363` pre-repair figure scans `raw` business columns only, while the `8,329` post-repair figure also scans staging DQ metadata columns (`_dq_flags`, `name_normalized`, `_canonical_product_name`, `_matched_product_name`, ...). `1,006` post-repair hits come from those metadata columns; the like-for-like source-column total is `7,363` -> `7,323` (Tier-1 subset `2,609` -> `2,569`).
- **Tier-2 is human-gated:** AI cluster/manual-match suggestions the validator does not accept are queued in `dq_audit.review_queue`, so `tier2_product_clusters_resolved` / `tier2_manual_matches_applied` can legitimately be `0` in a valid run. Product clusters that collapse to one identical normalized name are canonicalized deterministically and flagged `DUPLICATE_PRODUCT_IDENTICAL_NAME`.

## Why Remaining Diagnostic Findings Persist Intentionally

1. **Historical Pricing & Ledger Conservatism:** Existing `SALE_BELOW_COST`, `NEGATIVE_SALE_PRICE`, `NEGATIVE_COST_PRICE`, `NEGATIVE_AMOUNT`, and `STATISTICAL_OUTLIER` records represent real historical orders, catalog edge entries, and ledger reversals; values are preserved verbatim and flagged via `_dq_status` / `margin_band`.
2. **Safe Phone Nulling vs Fabrication:** Invalid phone strings (placeholders/masked strings/bad formats) are never guessed or overwritten with synthetic digits; replacing them with `NULL` (`_phone_valid = FALSE`) eliminates invalid-format violations (`0` remaining) and shifts those counts cleanly to `EMPTY_OR_NULL`.
3. **Search-Normalized Keys (`name_normalized`):** Tier-1 enrichment adds normalized Arabic search keys without corrupting original display names; secondary scanner findings on `name_normalized` reflect search normalization, not source regression.
4. **Non-Destructive Human Review Routing:** Duplicate customer clusters, temporal inversions (`UPDATED_BEFORE_CREATED`), and cancelled orders with positive payments remain in `staging` tagged `TIER3_REVIEW` and logged inside `dq_audit.review_queue`.
