# PostgreSQL Schema Documentation (`raw`)

*Generated programmatically by `db/inspector.py` on `2026-11-28T14:47:26.891401+00:00` — catalog metadata only, zero business records.*

## Overview

| Metric | Value |
|---|---|
| Schema | `raw` |
| Total Tables | 42 |
| Populated Tables | 25 |
| Empty Tables (`0` rows) | 17 |
| Total Rows | 9,492 |
| ENUM Types | 5 |
| Total Foreign Keys | 70 |
| Weak/Missing Constraint Findings | 65 |

## ENUM Types

| ENUM Name | Defining Schema | Labels (Ordered) |
|---|---|---|
| `approvalstatus` | `public` | `PENDING`, `APPROVED`, `REJECTED` |
| `orderstatus` | `public` | `NEW`, `CONFIRMED`, `PREPARING`, `READY`, `DELIVERED`, `CANCELLED` |
| `paymentstatus` | `public` | `UNPAID`, `PARTIAL`, `PAID` |
| `role` | `public` | `ADMIN`, `SUPER_ADMIN`, `OWNER` |
| `shippingstatus` | `public` | `IN_TRANSIT`, `ARRIVED`, `DELIVERED`, `DELAYED`, `CANCELLED` |

## Table Inventory

| Table | Rows | Columns | PK | FKs | Uniques | Checks | Indexes | Empty? |
|---|---:|---:|---|---:|---:|---:|---:|---|
| [`approval_requests`](#table-approval_requests) | 0 | 11 | `id` | 2 | 0 | 0 | 3 | Yes |
| [`audit_logs`](#table-audit_logs) | 2,297 | 7 | `id` | 1 | 0 | 0 | 6 | No |
| [`backup_records`](#table-backup_records) | 3 | 5 | `id` | 1 | 0 | 0 | 1 | No |
| [`branches`](#table-branches) | 2 | 8 | `id` | 0 | 1 | 0 | 2 | No |
| [`business_rules`](#table-business_rules) | 6 | 5 | `id` | 1 | 1 | 0 | 2 | No |
| [`categories`](#table-categories) | 0 | 6 | `id` | 0 | 1 | 0 | 2 | Yes |
| [`customer_addresses`](#table-customer_addresses) | 330 | 5 | `id` | 1 | 0 | 0 | 2 | No |
| [`customers`](#table-customers) | 335 | 8 | `id` | 0 | 0 | 0 | 3 | No |
| [`expenses`](#table-expenses) | 363 | 8 | `id` | 2 | 0 | 0 | 6 | No |
| [`importer_credit_payments`](#table-importer_credit_payments) | 0 | 7 | `id` | 2 | 0 | 0 | 4 | Yes |
| [`importer_credits`](#table-importer_credits) | 0 | 10 | `id` | 2 | 0 | 0 | 4 | Yes |
| [`inventory_counts`](#table-inventory_counts) | 0 | 9 | `id` | 3 | 0 | 0 | 5 | Yes |
| [`inventory_locations`](#table-inventory_locations) | 3 | 7 | `id` | 1 | 2 | 0 | 5 | No |
| [`inventory_movements`](#table-inventory_movements) | 0 | 11 | `id` | 3 | 0 | 0 | 8 | Yes |
| [`inventory_stocks`](#table-inventory_stocks) | 0 | 7 | `id` | 2 | 1 | 0 | 4 | Yes |
| [`inventory_transfers`](#table-inventory_transfers) | 0 | 9 | `id` | 4 | 1 | 0 | 7 | Yes |
| [`invoice_items`](#table-invoice_items) | 1,213 | 17 | `id` | 3 | 0 | 0 | 4 | No |
| [`invoice_versions`](#table-invoice_versions) | 19 | 7 | `id` | 2 | 0 | 0 | 2 | No |
| [`invoices`](#table-invoices) | 409 | 36 | `id` | 6 | 1 | 0 | 14 | No |
| [`manual_product_suggestions`](#table-manual_product_suggestions) | 1,241 | 12 | `id` | 5 | 0 | 0 | 5 | No |
| [`nexus_files`](#table-nexus_files) | 15 | 7 | `id` | 1 | 0 | 0 | 3 | No |
| [`nexus_messages`](#table-nexus_messages) | 235 | 6 | `id` | 1 | 0 | 0 | 3 | No |
| [`nexus_records`](#table-nexus_records) | 18 | 9 | `id` | 1 | 0 | 0 | 5 | No |
| [`nexus_sessions`](#table-nexus_sessions) | 40 | 11 | `id` | 1 | 0 | 0 | 5 | No |
| [`notifications`](#table-notifications) | 1,716 | 10 | `id` | 1 | 0 | 0 | 3 | No |
| [`partner_transactions`](#table-partner_transactions) | 79 | 10 | `id` | 3 | 0 | 0 | 7 | No |
| [`partners`](#table-partners) | 3 | 9 | `id` | 0 | 0 | 0 | 4 | No |
| [`payment_proofs`](#table-payment_proofs) | 0 | 8 | `id` | 3 | 0 | 0 | 4 | Yes |
| [`payments`](#table-payments) | 571 | 8 | `id` | 2 | 1 | 0 | 4 | No |
| [`products`](#table-products) | 461 | 16 | `id` | 1 | 1 | 0 | 5 | No |
| [`refunds`](#table-refunds) | 0 | 8 | `id` | 2 | 0 | 0 | 3 | Yes |
| [`report_runs`](#table-report_runs) | 0 | 7 | `id` | 1 | 0 | 0 | 1 | Yes |
| [`sales_people`](#table-sales_people) | 6 | 7 | `id` | 1 | 0 | 0 | 3 | No |
| [`sales_targets`](#table-sales_targets) | 0 | 5 | `id` | 1 | 1 | 0 | 4 | Yes |
| [`scheduled_reports`](#table-scheduled_reports) | 0 | 8 | `id` | 0 | 0 | 0 | 1 | Yes |
| [`supplier_importers`](#table-supplier_importers) | 3 | 10 | `id` | 1 | 1 | 0 | 5 | No |
| [`supplier_payments`](#table-supplier_payments) | 0 | 8 | `id` | 2 | 1 | 0 | 5 | Yes |
| [`supplier_purchase_items`](#table-supplier_purchase_items) | 0 | 6 | `id` | 1 | 0 | 0 | 3 | Yes |
| [`supplier_purchases`](#table-supplier_purchases) | 0 | 12 | `id` | 3 | 1 | 0 | 6 | Yes |
| [`system_settings`](#table-system_settings) | 0 | 4 | `id` | 0 | 1 | 0 | 2 | Yes |
| [`treasury_additions`](#table-treasury_additions) | 115 | 8 | `id` | 2 | 0 | 0 | 6 | No |
| [`users`](#table-users) | 9 | 19 | `id` | 1 | 1 | 0 | 5 | No |

## Foreign-Key Dependency Graph

```mermaid
flowchart LR
    approval_requests --> users
    audit_logs --> users
    backup_records --> users
    business_rules --> users
    customer_addresses --> customers
    expenses --> branches
    expenses --> users
    importer_credit_payments --> importer_credits
    importer_credit_payments --> users
    importer_credits --> supplier_importers
    importer_credits --> users
    inventory_counts --> inventory_locations
    inventory_counts --> products
    inventory_counts --> users
    inventory_locations --> branches
    inventory_movements --> inventory_locations
    inventory_movements --> products
    inventory_movements --> users
    inventory_stocks --> inventory_locations
    inventory_stocks --> products
    inventory_transfers --> inventory_locations
    inventory_transfers --> products
    inventory_transfers --> users
    invoice_items --> inventory_locations
    invoice_items --> invoices
    invoice_items --> products
    invoice_versions --> invoices
    invoice_versions --> users
    invoices --> branches
    invoices --> customers
    invoices --> sales_people
    invoices --> supplier_importers
    invoices --> users
    manual_product_suggestions --> invoice_items
    manual_product_suggestions --> invoices
    manual_product_suggestions --> products
    manual_product_suggestions --> users
    nexus_files --> users
    nexus_messages --> nexus_sessions
    nexus_records --> users
    nexus_sessions --> users
    notifications --> users
    partner_transactions --> branches
    partner_transactions --> partners
    partner_transactions --> users
    payment_proofs --> invoices
    payment_proofs --> payments
    payment_proofs --> users
    payments --> invoices
    payments --> users
    products --> categories
    refunds --> invoices
    refunds --> users
    report_runs --> scheduled_reports
    sales_people --> branches
    sales_targets --> sales_people
    supplier_importers --> customers
    supplier_payments --> supplier_purchases
    supplier_payments --> users
    supplier_purchase_items --> supplier_purchases
    supplier_purchases --> branches
    supplier_purchases --> supplier_importers
    supplier_purchases --> users
    treasury_additions --> branches
    treasury_additions --> users
    users --> branches
```

| Child Table | References (Parent Tables) | Referenced By (Child Tables) |
|---|---|---|
| `approval_requests` | `users` | — |
| `audit_logs` | `users` | — |
| `backup_records` | `users` | — |
| `branches` | — | `expenses`, `inventory_locations`, `invoices`, `partner_transactions`, `sales_people`, `supplier_purchases`, `treasury_additions`, `users` |
| `business_rules` | `users` | — |
| `categories` | — | `products` |
| `customer_addresses` | `customers` | — |
| `customers` | — | `customer_addresses`, `invoices`, `supplier_importers` |
| `expenses` | `branches`, `users` | — |
| `importer_credit_payments` | `importer_credits`, `users` | — |
| `importer_credits` | `supplier_importers`, `users` | `importer_credit_payments` |
| `inventory_counts` | `inventory_locations`, `products`, `users` | — |
| `inventory_locations` | `branches` | `inventory_counts`, `inventory_movements`, `inventory_stocks`, `inventory_transfers`, `invoice_items` |
| `inventory_movements` | `inventory_locations`, `products`, `users` | — |
| `inventory_stocks` | `inventory_locations`, `products` | — |
| `inventory_transfers` | `inventory_locations`, `products`, `users` | — |
| `invoice_items` | `inventory_locations`, `invoices`, `products` | `manual_product_suggestions` |
| `invoice_versions` | `invoices`, `users` | — |
| `invoices` | `branches`, `customers`, `sales_people`, `supplier_importers`, `users` | `invoice_items`, `invoice_versions`, `manual_product_suggestions`, `payment_proofs`, `payments`, `refunds` |
| `manual_product_suggestions` | `invoice_items`, `invoices`, `products`, `users` | — |
| `nexus_files` | `users` | — |
| `nexus_messages` | `nexus_sessions` | — |
| `nexus_records` | `users` | — |
| `nexus_sessions` | `users` | `nexus_messages` |
| `notifications` | `users` | — |
| `partner_transactions` | `branches`, `partners`, `users` | — |
| `partners` | — | `partner_transactions` |
| `payment_proofs` | `invoices`, `payments`, `users` | — |
| `payments` | `invoices`, `users` | `payment_proofs` |
| `products` | `categories` | `inventory_counts`, `inventory_movements`, `inventory_stocks`, `inventory_transfers`, `invoice_items`, `manual_product_suggestions` |
| `refunds` | `invoices`, `users` | — |
| `report_runs` | `scheduled_reports` | — |
| `sales_people` | `branches` | `invoices`, `sales_targets` |
| `sales_targets` | `sales_people` | — |
| `scheduled_reports` | — | `report_runs` |
| `supplier_importers` | `customers` | `importer_credits`, `invoices`, `supplier_purchases` |
| `supplier_payments` | `supplier_purchases`, `users` | — |
| `supplier_purchase_items` | `supplier_purchases` | — |
| `supplier_purchases` | `branches`, `supplier_importers`, `users` | `supplier_payments`, `supplier_purchase_items` |
| `system_settings` | — | — |
| `treasury_additions` | `branches`, `users` | — |
| `users` | `branches` | `approval_requests`, `audit_logs`, `backup_records`, `business_rules`, `expenses`, `importer_credit_payments`, `importer_credits`, `inventory_counts`, `inventory_movements`, `inventory_transfers`, `invoice_versions`, `invoices`, `manual_product_suggestions`, `nexus_files`, `nexus_records`, `nexus_sessions`, `notifications`, `partner_transactions`, `payment_proofs`, `payments`, `refunds`, `supplier_payments`, `supplier_purchases`, `treasury_additions` |

## Missing & Weak Constraints Catalog

| Severity | Type | Table | Column(s) | Description |
|---|---|---|---|---|
| `LOW` | `unconstrained_categorical_text` | `approval_requests` | `kind` | approval_requests.kind (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `approval_requests` | `entity_type` | approval_requests.entity_type (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `approval_requests` | `requested_by_id` | FK approval_requests_requested_by_id_fkey (approval_requests.requested_by_id -> users) lacks a supporting index. |
| `LOW` | `unindexed_foreign_key` | `approval_requests` | `reviewed_by_id` | FK approval_requests_reviewed_by_id_fkey (approval_requests.reviewed_by_id -> users) lacks a supporting index. |
| `LOW` | `unconstrained_categorical_text` | `audit_logs` | `entity_type` | audit_logs.entity_type (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `backup_records` | `status` | backup_records.status (character varying(50)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `backup_records` | `created_by_id` | FK backup_records_created_by_id_fkey (backup_records.created_by_id -> users) lacks a supporting index. |
| `MEDIUM` | `non_unique_identifier` | `branches` | `phone` | branches.phone (character varying(50)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `LOW` | `unindexed_foreign_key` | `business_rules` | `updated_by_id` | FK business_rules_updated_by_id_fkey (business_rules.updated_by_id -> users) lacks a supporting index. |
| `HIGH` | `non_unique_identifier` | `customers` | `phone` | customers.phone (character varying(50)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `MEDIUM` | `non_unique_identifier` | `customers` | `email` | customers.email (character varying(255)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `LOW` | `unconstrained_categorical_text` | `expenses` | `method` | expenses.method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `MEDIUM` | `missing_check_constraint` | `expenses` | `amount` | expenses has 1 numeric columns (amount) with 0 explicit CHECK constraints. |
| `LOW` | `unconstrained_categorical_text` | `importer_credit_payments` | `method` | importer_credit_payments.method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `inventory_locations` | `location_type` | inventory_locations.location_type (character varying(30)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `inventory_movements` | `movement_type` | inventory_movements.movement_type (character varying(60)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `inventory_movements` | `reference_type` | inventory_movements.reference_type (character varying(80)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `invoice_items` | `price_review_status` | invoice_items.price_review_status (character varying(30)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `MEDIUM` | `missing_foreign_key` | `invoice_items` | `price_reviewed_by_id` | invoice_items.price_reviewed_by_id looks like a relational ID column but has no FOREIGN KEY constraint. |
| `LOW` | `unindexed_foreign_key` | `invoice_items` | `product_id` | FK invoice_items_product_id_fkey (invoice_items.product_id -> products) lacks a supporting index. |
| `MEDIUM` | `missing_check_constraint` | `invoice_items` | `quantity, unit_sale_price, unit_cost_price, line_total, price_review_original_price` | invoice_items has 5 numeric columns (quantity, unit_sale_price, unit_cost_price, line_total, price_review_original_price) with 0 explicit CHECK constraints. |
| `LOW` | `unindexed_foreign_key` | `invoice_versions` | `changed_by_id` | FK invoice_versions_changed_by_id_fkey (invoice_versions.changed_by_id -> users) lacks a supporting index. |
| `LOW` | `unconstrained_categorical_text` | `invoices` | `party_type` | invoices.party_type (character varying(20)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `invoices` | `discount_type` | invoices.discount_type (character varying(20)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `invoices` | `cancelled_by_id` | FK invoices_cancelled_by_id_fkey (invoices.cancelled_by_id -> users) lacks a supporting index. |
| `MEDIUM` | `missing_check_constraint` | `invoices` | `subtotal, discount_value, discount_amount, shipping_price, total, paid_amount, remaining_amount` | invoices has 7 numeric columns (subtotal, discount_value, discount_amount, shipping_price, total, paid_amount, remaining_amount) with 0 explicit CHECK constraints. |
| `LOW` | `unconstrained_categorical_text` | `manual_product_suggestions` | `status` | manual_product_suggestions.status (character varying(30)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `manual_product_suggestions` | `invoice_item_id` | FK manual_product_suggestions_invoice_item_id_fkey (manual_product_suggestions.invoice_item_id -> invoice_items) lacks a supporting index. |
| `LOW` | `unindexed_foreign_key` | `manual_product_suggestions` | `product_id` | FK manual_product_suggestions_product_id_fkey (manual_product_suggestions.product_id -> products) lacks a supporting index. |
| `LOW` | `unindexed_foreign_key` | `manual_product_suggestions` | `reviewed_by_id` | FK manual_product_suggestions_reviewed_by_id_fkey (manual_product_suggestions.reviewed_by_id -> users) lacks a supporting index. |
| `MEDIUM` | `missing_check_constraint` | `manual_product_suggestions` | `unit_price, quantity` | manual_product_suggestions has 2 numeric columns (unit_price, quantity) with 0 explicit CHECK constraints. |
| `LOW` | `unconstrained_categorical_text` | `nexus_records` | `kind` | nexus_records.kind (character varying(20)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `nexus_records` | `status` | nexus_records.status (character varying(20)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `MEDIUM` | `missing_foreign_key` | `nexus_sessions` | `summarized_upto_id` | nexus_sessions.summarized_upto_id looks like a relational ID column but has no FOREIGN KEY constraint. |
| `MEDIUM` | `missing_foreign_key` | `nexus_sessions` | `record_id` | nexus_sessions.record_id looks like a relational ID column but has no FOREIGN KEY constraint. |
| `LOW` | `unconstrained_categorical_text` | `notifications` | `kind` | notifications.kind (character varying(80)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `notifications` | `entity_type` | notifications.entity_type (character varying(80)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `partner_transactions` | `transaction_type` | partner_transactions.transaction_type (character varying(30)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `partner_transactions` | `method` | partner_transactions.method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `MEDIUM` | `missing_check_constraint` | `partner_transactions` | `amount` | partner_transactions has 1 numeric columns (amount) with 0 explicit CHECK constraints. |
| `MEDIUM` | `non_unique_identifier` | `partners` | `phone` | partners.phone (character varying(50)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `MEDIUM` | `non_unique_identifier` | `partners` | `email` | partners.email (character varying(255)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `LOW` | `unindexed_foreign_key` | `payment_proofs` | `uploaded_by_id` | FK payment_proofs_uploaded_by_id_fkey (payment_proofs.uploaded_by_id -> users) lacks a supporting index. |
| `LOW` | `unconstrained_categorical_text` | `payments` | `method` | payments.method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `payments` | `recorded_by_id` | FK payments_recorded_by_id_fkey (payments.recorded_by_id -> users) lacks a supporting index. |
| `MEDIUM` | `missing_check_constraint` | `payments` | `amount` | payments has 1 numeric columns (amount) with 0 explicit CHECK constraints. |
| `LOW` | `unindexed_foreign_key` | `products` | `category_id` | FK products_category_id_fkey (products.category_id -> categories) lacks a supporting index. |
| `INFO` | `fk_to_empty_reference_table` | `products` | `category_id` | Populated table products references empty lookup table categories (0 rows) via products_category_id_fkey. |
| `MEDIUM` | `missing_check_constraint` | `products` | `sale_price, cost_price, low_stock_threshold` | products has 3 numeric columns (sale_price, cost_price, low_stock_threshold) with 0 explicit CHECK constraints. |
| `LOW` | `unconstrained_categorical_text` | `refunds` | `kind` | refunds.kind (character varying(30)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `refunds` | `payment_method` | refunds.payment_method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `refunds` | `created_by_id` | FK refunds_created_by_id_fkey (refunds.created_by_id -> users) lacks a supporting index. |
| `LOW` | `unconstrained_categorical_text` | `report_runs` | `report_type` | report_runs.report_type (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `report_runs` | `status` | report_runs.status (character varying(50)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unindexed_foreign_key` | `report_runs` | `scheduled_report_id` | FK report_runs_scheduled_report_id_fkey (report_runs.scheduled_report_id -> scheduled_reports) lacks a supporting index. |
| `MEDIUM` | `non_unique_identifier` | `sales_people` | `phone` | sales_people.phone (character varying(50)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `LOW` | `unconstrained_categorical_text` | `scheduled_reports` | `frequency` | scheduled_reports.frequency (character varying(50)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `scheduled_reports` | `channel` | scheduled_reports.channel (character varying(50)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `MEDIUM` | `non_unique_identifier` | `supplier_importers` | `phone` | supplier_importers.phone (character varying(50)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `LOW` | `unconstrained_categorical_text` | `supplier_importers` | `party_type` | supplier_importers.party_type (character varying(20)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `supplier_payments` | `method` | supplier_payments.method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `LOW` | `unconstrained_categorical_text` | `treasury_additions` | `method` | treasury_additions.method (character varying(100)) stores categorical values without a PostgreSQL ENUM or CHECK constraint. |
| `MEDIUM` | `missing_check_constraint` | `treasury_additions` | `amount` | treasury_additions has 1 numeric columns (amount) with 0 explicit CHECK constraints. |
| `MEDIUM` | `non_unique_identifier` | `users` | `phone` | users.phone (character varying(50)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |
| `MEDIUM` | `non_unique_identifier` | `users` | `gmail` | users.gmail (character varying(255)) has no UNIQUE constraint or unique index, permitting duplicates and placeholder strings. |

## Detailed Table Reference

### Table `approval_requests`

- **Rows:** 0 | **Columns:** 11 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.approval_requests_id_seq'::regclass)` |
| 2 | `kind` | `character varying(100)` | NO | — |
| 3 | `entity_type` | `character varying(100)` | NO | — |
| 4 | `entity_id` | `character varying(100)` | NO | — |
| 5 | `requested_by_id` | `integer` | NO | — |
| 6 | `payload` | `json` | NO | — |
| 7 | `status` | `approvalstatus` | NO | — |
| 8 | `reviewed_by_id` | `integer` | YES | — |
| 9 | `review_notes` | `text` | NO | — |
| 10 | `created_at` | `timestamp with time zone` | NO | — |
| 11 | `reviewed_at` | `timestamp with time zone` | YES | — |

**Foreign Keys:**
- `approval_requests_requested_by_id_fkey`: `(requested_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `approval_requests_reviewed_by_id_fkey`: `(reviewed_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `approval_requests_kind_idx` (INDEX, `btree`): `(kind)`
- `approval_requests_pkey` (PK, `btree`): `(id)`
- `approval_requests_status_idx` (INDEX, `btree`): `(status)`

### Table `audit_logs`

- **Rows:** 2,297 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.audit_logs_id_seq'::regclass)` |
| 2 | `user_id` | `integer` | YES | — |
| 3 | `action` | `character varying(150)` | NO | — |
| 4 | `entity_type` | `character varying(100)` | NO | — |
| 5 | `entity_id` | `character varying(100)` | NO | — |
| 6 | `details` | `json` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `audit_logs_user_id_fkey`: `(user_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `audit_logs_action_idx` (INDEX, `btree`): `(action)`
- `audit_logs_created_at_idx` (INDEX, `btree`): `(created_at)`
- `audit_logs_entity_id_idx` (INDEX, `btree`): `(entity_id)`
- `audit_logs_entity_type_idx` (INDEX, `btree`): `(entity_type)`
- `audit_logs_pkey` (PK, `btree`): `(id)`
- `audit_logs_user_id_idx` (INDEX, `btree`): `(user_id)`

### Table `backup_records`

- **Rows:** 3 | **Columns:** 5 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.backup_records_id_seq'::regclass)` |
| 2 | `filename` | `character varying(255)` | NO | — |
| 3 | `status` | `character varying(50)` | NO | — |
| 4 | `created_by_id` | `integer` | YES | — |
| 5 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `backup_records_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `backup_records_pkey` (PK, `btree`): `(id)`

### Table `branches`

- **Rows:** 2 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.branches_id_seq'::regclass)` |
| 2 | `name` | `character varying(255)` | NO | — |
| 3 | `address` | `text` | NO | — |
| 4 | `phone` | `character varying(50)` | NO | — |
| 5 | `phones` | `json` | NO | — |
| 6 | `active` | `boolean` | NO | — |
| 7 | `archived` | `boolean` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |

**Indexes:**
- `branches_name_idx` (UNIQUE, `btree`): `(name)`
- `branches_pkey` (PK, `btree`): `(id)`

### Table `business_rules`

- **Rows:** 6 | **Columns:** 5 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.business_rules_id_seq'::regclass)` |
| 2 | `key` | `character varying(150)` | NO | — |
| 3 | `value` | `json` | NO | — |
| 4 | `updated_by_id` | `integer` | YES | — |
| 5 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `business_rules_updated_by_id_fkey`: `(updated_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `business_rules_key_key` (UNIQUE, `btree`): `(key)`
- `business_rules_pkey` (PK, `btree`): `(id)`

### Table `categories`

- **Rows:** 0 | **Columns:** 6 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.categories_id_seq'::regclass)` |
| 2 | `name` | `character varying(200)` | NO | — |
| 3 | `description` | `text` | NO | — |
| 4 | `active` | `boolean` | NO | — |
| 5 | `archived` | `boolean` | NO | — |
| 6 | `created_at` | `timestamp with time zone` | NO | — |

**Indexes:**
- `categories_name_idx` (UNIQUE, `btree`): `(name)`
- `categories_pkey` (PK, `btree`): `(id)`

### Table `customer_addresses`

- **Rows:** 330 | **Columns:** 5 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.customer_addresses_id_seq'::regclass)` |
| 2 | `customer_id` | `integer` | NO | — |
| 3 | `label` | `character varying(100)` | NO | — |
| 4 | `address` | `text` | NO | — |
| 5 | `is_default` | `boolean` | NO | — |

**Foreign Keys:**
- `customer_addresses_customer_id_fkey`: `(customer_id)` → `raw.customers(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `customer_addresses_customer_id_idx` (INDEX, `btree`): `(customer_id)`
- `customer_addresses_pkey` (PK, `btree`): `(id)`

### Table `customers`

- **Rows:** 335 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.customers_id_seq'::regclass)` |
| 2 | `name` | `character varying(255)` | NO | — |
| 3 | `phone` | `character varying(50)` | NO | — |
| 4 | `email` | `character varying(255)` | NO | — |
| 5 | `notes` | `text` | NO | — |
| 6 | `archived` | `boolean` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |
| 8 | `updated_at` | `timestamp with time zone` | NO | — |

**Indexes:**
- `customers_name_idx` (INDEX, `btree`): `(name)`
- `customers_phone_idx` (INDEX, `btree`): `(phone)`
- `customers_pkey` (PK, `btree`): `(id)`

### Table `expenses`

- **Rows:** 363 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.expenses_id_seq'::regclass)` |
| 2 | `amount` | `numeric(12,2)` | NO | — |
| 3 | `reason` | `character varying(255)` | NO | — |
| 4 | `notes` | `text` | NO | — |
| 5 | `created_by_id` | `integer` | NO | — |
| 6 | `branch_id` | `integer` | YES | — |
| 7 | `method` | `character varying(100)` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `expenses_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `expenses_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `expenses_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `expenses_created_at_idx` (INDEX, `btree`): `(created_at)`
- `expenses_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `expenses_method_idx` (INDEX, `btree`): `(method)`
- `expenses_pkey` (PK, `btree`): `(id)`
- `expenses_reason_idx` (INDEX, `btree`): `(reason)`

### Table `importer_credit_payments`

- **Rows:** 0 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.importer_credit_payments_id_seq'::regclass)` |
| 2 | `credit_id` | `integer` | NO | — |
| 3 | `amount` | `numeric(12,2)` | NO | — |
| 4 | `method` | `character varying(100)` | NO | — |
| 5 | `notes` | `text` | NO | — |
| 6 | `recorded_by_id` | `integer` | NO | — |
| 7 | `paid_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `importer_credit_payments_credit_id_fkey`: `(credit_id)` → `raw.importer_credits(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `importer_credit_payments_recorded_by_id_fkey`: `(recorded_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `importer_credit_payments_credit_id_idx` (INDEX, `btree`): `(credit_id)`
- `importer_credit_payments_paid_at_idx` (INDEX, `btree`): `(paid_at)`
- `importer_credit_payments_pkey` (PK, `btree`): `(id)`
- `importer_credit_payments_recorded_by_id_idx` (INDEX, `btree`): `(recorded_by_id)`

### Table `importer_credits`

- **Rows:** 0 | **Columns:** 10 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.importer_credits_id_seq'::regclass)` |
| 2 | `importer_id` | `integer` | NO | — |
| 3 | `amount` | `numeric(12,2)` | NO | — |
| 4 | `paid_amount` | `numeric(12,2)` | NO | — |
| 5 | `remaining_amount` | `numeric(12,2)` | NO | — |
| 6 | `due_date` | `date` | YES | — |
| 7 | `reason` | `text` | NO | — |
| 8 | `created_by_id` | `integer` | NO | — |
| 9 | `created_at` | `timestamp with time zone` | NO | — |
| 10 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `importer_credits_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `importer_credits_importer_id_fkey`: `(importer_id)` → `raw.supplier_importers(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `importer_credits_created_at_idx` (INDEX, `btree`): `(created_at)`
- `importer_credits_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `importer_credits_importer_id_idx` (INDEX, `btree`): `(importer_id)`
- `importer_credits_pkey` (PK, `btree`): `(id)`

### Table `inventory_counts`

- **Rows:** 0 | **Columns:** 9 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.inventory_counts_id_seq'::regclass)` |
| 2 | `location_id` | `integer` | NO | — |
| 3 | `product_id` | `integer` | NO | — |
| 4 | `system_quantity` | `numeric(14,3)` | NO | — |
| 5 | `physical_quantity` | `numeric(14,3)` | NO | — |
| 6 | `variance` | `numeric(14,3)` | NO | — |
| 7 | `note` | `text` | NO | — |
| 8 | `created_by_id` | `integer` | NO | — |
| 9 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `inventory_counts_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_counts_location_id_fkey`: `(location_id)` → `raw.inventory_locations(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_counts_product_id_fkey`: `(product_id)` → `raw.products(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `inventory_counts_created_at_idx` (INDEX, `btree`): `(created_at)`
- `inventory_counts_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `inventory_counts_location_id_idx` (INDEX, `btree`): `(location_id)`
- `inventory_counts_pkey` (PK, `btree`): `(id)`
- `inventory_counts_product_id_idx` (INDEX, `btree`): `(product_id)`

### Table `inventory_locations`

- **Rows:** 3 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.inventory_locations_id_seq'::regclass)` |
| 2 | `code` | `character varying(80)` | NO | — |
| 3 | `name` | `character varying(255)` | NO | — |
| 4 | `location_type` | `character varying(30)` | NO | — |
| 5 | `branch_id` | `integer` | YES | — |
| 6 | `active` | `boolean` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `inventory_locations_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `inventory_locations_branch_id_idx` (UNIQUE, `btree`): `(branch_id)`
- `inventory_locations_code_idx` (UNIQUE, `btree`): `(code)`
- `inventory_locations_location_type_idx` (INDEX, `btree`): `(location_type)`
- `inventory_locations_name_idx` (INDEX, `btree`): `(name)`
- `inventory_locations_pkey` (PK, `btree`): `(id)`

### Table `inventory_movements`

- **Rows:** 0 | **Columns:** 11 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.inventory_movements_id_seq'::regclass)` |
| 2 | `product_id` | `integer` | NO | — |
| 3 | `location_id` | `integer` | NO | — |
| 4 | `movement_type` | `character varying(60)` | NO | — |
| 5 | `quantity_delta` | `numeric(14,3)` | NO | — |
| 6 | `balance_after` | `numeric(14,3)` | NO | — |
| 7 | `reference_type` | `character varying(80)` | NO | — |
| 8 | `reference_id` | `character varying(100)` | NO | — |
| 9 | `note` | `text` | NO | — |
| 10 | `created_by_id` | `integer` | YES | — |
| 11 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `inventory_movements_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_movements_location_id_fkey`: `(location_id)` → `raw.inventory_locations(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_movements_product_id_fkey`: `(product_id)` → `raw.products(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `inventory_movements_created_at_idx` (INDEX, `btree`): `(created_at)`
- `inventory_movements_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `inventory_movements_location_id_idx` (INDEX, `btree`): `(location_id)`
- `inventory_movements_movement_type_idx` (INDEX, `btree`): `(movement_type)`
- `inventory_movements_pkey` (PK, `btree`): `(id)`
- `inventory_movements_product_id_idx` (INDEX, `btree`): `(product_id)`
- `inventory_movements_reference_id_idx` (INDEX, `btree`): `(reference_id)`
- `inventory_movements_reference_type_idx` (INDEX, `btree`): `(reference_type)`

### Table `inventory_stocks`

- **Rows:** 0 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.inventory_stocks_id_seq'::regclass)` |
| 2 | `product_id` | `integer` | NO | — |
| 3 | `location_id` | `integer` | NO | — |
| 4 | `quantity` | `numeric(14,3)` | NO | — |
| 5 | `reserved_quantity` | `numeric(14,3)` | NO | — |
| 6 | `low_stock_threshold` | `numeric(14,3)` | YES | — |
| 7 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `inventory_stocks_location_id_fkey`: `(location_id)` → `raw.inventory_locations(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_stocks_product_id_fkey`: `(product_id)` → `raw.products(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `inventory_stocks_location_id_idx` (INDEX, `btree`): `(location_id)`
- `inventory_stocks_pkey` (PK, `btree`): `(id)`
- `inventory_stocks_product_id_idx` (INDEX, `btree`): `(product_id)`
- `inventory_stocks_product_id_location_id_key` (UNIQUE, `btree`): `(product_id, location_id)`

### Table `inventory_transfers`

- **Rows:** 0 | **Columns:** 9 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.inventory_transfers_id_seq'::regclass)` |
| 2 | `number` | `character varying(80)` | NO | — |
| 3 | `from_location_id` | `integer` | NO | — |
| 4 | `to_location_id` | `integer` | NO | — |
| 5 | `product_id` | `integer` | NO | — |
| 6 | `quantity` | `numeric(14,3)` | NO | — |
| 7 | `note` | `text` | NO | — |
| 8 | `created_by_id` | `integer` | NO | — |
| 9 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `inventory_transfers_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_transfers_from_location_id_fkey`: `(from_location_id)` → `raw.inventory_locations(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_transfers_product_id_fkey`: `(product_id)` → `raw.products(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `inventory_transfers_to_location_id_fkey`: `(to_location_id)` → `raw.inventory_locations(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `inventory_transfers_created_at_idx` (INDEX, `btree`): `(created_at)`
- `inventory_transfers_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `inventory_transfers_from_location_id_idx` (INDEX, `btree`): `(from_location_id)`
- `inventory_transfers_number_idx` (UNIQUE, `btree`): `(number)`
- `inventory_transfers_pkey` (PK, `btree`): `(id)`
- `inventory_transfers_product_id_idx` (INDEX, `btree`): `(product_id)`
- `inventory_transfers_to_location_id_idx` (INDEX, `btree`): `(to_location_id)`

### Table `invoice_items`

- **Rows:** 1,213 | **Columns:** 17 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.invoice_items_id_seq'::regclass)` |
| 2 | `invoice_id` | `integer` | NO | — |
| 3 | `product_id` | `integer` | YES | — |
| 4 | `inventory_location_id` | `integer` | YES | — |
| 5 | `product_name` | `character varying(255)` | NO | — |
| 6 | `manual_product` | `boolean` | NO | — |
| 7 | `quantity` | `numeric(14,3)` | NO | — |
| 8 | `unit_sale_price` | `numeric(12,2)` | NO | — |
| 9 | `unit_cost_price` | `numeric(12,2)` | NO | — |
| 10 | `line_total` | `numeric(12,2)` | NO | — |
| 11 | `price_override_reason` | `character varying(255)` | NO | — |
| 12 | `price_review_status` | `character varying(30)` | NO | `'ok'::character varying` |
| 13 | `price_review_note` | `character varying(255)` | NO | `''::character varying` |
| 14 | `price_review_action` | `character varying(30)` | NO | `''::character varying` |
| 15 | `price_review_original_price` | `numeric(12,2)` | YES | — |
| 16 | `price_reviewed_by_id` | `integer` | YES | — |
| 17 | `price_reviewed_at` | `timestamp with time zone` | YES | — |

**Foreign Keys:**
- `invoice_items_inventory_location_id_fkey`: `(inventory_location_id)` → `raw.inventory_locations(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoice_items_invoice_id_fkey`: `(invoice_id)` → `raw.invoices(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoice_items_product_id_fkey`: `(product_id)` → `raw.products(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `invoice_items_inventory_location_id_idx` (INDEX, `btree`): `(inventory_location_id)`
- `invoice_items_invoice_id_idx` (INDEX, `btree`): `(invoice_id)`
- `invoice_items_pkey` (PK, `btree`): `(id)`
- `invoice_items_price_review_status_idx` (INDEX, `btree`): `(price_review_status)`

### Table `invoice_versions`

- **Rows:** 19 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.invoice_versions_id_seq'::regclass)` |
| 2 | `invoice_id` | `integer` | NO | — |
| 3 | `version` | `integer` | NO | — |
| 4 | `snapshot` | `json` | NO | — |
| 5 | `change_reason` | `text` | NO | — |
| 6 | `changed_by_id` | `integer` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `invoice_versions_changed_by_id_fkey`: `(changed_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoice_versions_invoice_id_fkey`: `(invoice_id)` → `raw.invoices(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `invoice_versions_invoice_id_idx` (INDEX, `btree`): `(invoice_id)`
- `invoice_versions_pkey` (PK, `btree`): `(id)`

### Table `invoices`

- **Rows:** 409 | **Columns:** 36 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.invoices_id_seq'::regclass)` |
| 2 | `number` | `character varying(50)` | NO | — |
| 3 | `customer_id` | `integer` | NO | — |
| 4 | `created_by_id` | `integer` | NO | — |
| 5 | `branch_id` | `integer` | YES | — |
| 6 | `sales_person_id` | `integer` | NO | — |
| 7 | `supplier_id` | `integer` | YES | — |
| 8 | `is_supplier_importer` | `boolean` | NO | — |
| 9 | `party_type` | `character varying(20)` | YES | — |
| 10 | `status` | `orderstatus` | NO | — |
| 11 | `is_draft` | `boolean` | NO | — |
| 12 | `subtotal` | `numeric(12,2)` | NO | — |
| 13 | `discount_type` | `character varying(20)` | NO | — |
| 14 | `discount_value` | `numeric(12,2)` | NO | — |
| 15 | `discount_amount` | `numeric(12,2)` | NO | — |
| 16 | `discount_reason` | `character varying(255)` | NO | — |
| 17 | `shipping_required` | `boolean` | NO | — |
| 18 | `shipping_price` | `numeric(12,2)` | NO | — |
| 19 | `shipping_address` | `text` | NO | — |
| 20 | `shipping_receiver_name` | `character varying(255)` | NO | — |
| 21 | `shipping_receiver_phone` | `character varying(50)` | NO | — |
| 22 | `shipping_notes` | `text` | NO | — |
| 23 | `shipping_status` | `shippingstatus` | YES | — |
| 24 | `total` | `numeric(12,2)` | NO | — |
| 25 | `paid_amount` | `numeric(12,2)` | NO | — |
| 26 | `remaining_amount` | `numeric(12,2)` | NO | — |
| 27 | `payment_status` | `paymentstatus` | NO | — |
| 28 | `due_date` | `date` | YES | — |
| 29 | `payment_notes` | `text` | NO | — |
| 30 | `notes` | `text` | NO | — |
| 31 | `cancel_reason` | `text` | NO | — |
| 32 | `cancelled_by_id` | `integer` | YES | — |
| 33 | `cancelled_at` | `timestamp with time zone` | YES | — |
| 34 | `version` | `integer` | NO | — |
| 35 | `created_at` | `timestamp with time zone` | NO | — |
| 36 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `invoices_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoices_cancelled_by_id_fkey`: `(cancelled_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoices_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoices_customer_id_fkey`: `(customer_id)` → `raw.customers(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoices_sales_person_id_fkey`: `(sales_person_id)` → `raw.sales_people(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `invoices_supplier_id_fkey`: `(supplier_id)` → `raw.supplier_importers(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `invoices_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `invoices_created_at_idx` (INDEX, `btree`): `(created_at)`
- `invoices_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `invoices_customer_id_idx` (INDEX, `btree`): `(customer_id)`
- `invoices_is_draft_idx` (INDEX, `btree`): `(is_draft)`
- `invoices_is_supplier_importer_idx` (INDEX, `btree`): `(is_supplier_importer)`
- `invoices_number_idx` (UNIQUE, `btree`): `(number)`
- `invoices_party_type_idx` (INDEX, `btree`): `(party_type)`
- `invoices_payment_status_idx` (INDEX, `btree`): `(payment_status)`
- `invoices_pkey` (PK, `btree`): `(id)`
- `invoices_sales_person_id_idx` (INDEX, `btree`): `(sales_person_id)`
- `invoices_shipping_status_idx` (INDEX, `btree`): `(shipping_status)`
- `invoices_status_idx` (INDEX, `btree`): `(status)`
- `invoices_supplier_id_idx` (INDEX, `btree`): `(supplier_id)`

### Table `manual_product_suggestions`

- **Rows:** 1,241 | **Columns:** 12 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.manual_product_suggestions_id_seq'::regclass)` |
| 2 | `invoice_id` | `integer` | NO | — |
| 3 | `invoice_item_id` | `integer` | YES | — |
| 4 | `name` | `character varying(255)` | NO | — |
| 5 | `unit_price` | `numeric(12,2)` | NO | — |
| 6 | `quantity` | `numeric(14,3)` | NO | — |
| 7 | `created_by_id` | `integer` | NO | — |
| 8 | `status` | `character varying(30)` | NO | — |
| 9 | `product_id` | `integer` | YES | — |
| 10 | `reviewed_by_id` | `integer` | YES | — |
| 11 | `reviewed_at` | `timestamp with time zone` | YES | — |
| 12 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `manual_product_suggestions_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `manual_product_suggestions_invoice_id_fkey`: `(invoice_id)` → `raw.invoices(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `manual_product_suggestions_invoice_item_id_fkey`: `(invoice_item_id)` → `raw.invoice_items(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `manual_product_suggestions_product_id_fkey`: `(product_id)` → `raw.products(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `manual_product_suggestions_reviewed_by_id_fkey`: `(reviewed_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `manual_product_suggestions_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `manual_product_suggestions_invoice_id_idx` (INDEX, `btree`): `(invoice_id)`
- `manual_product_suggestions_name_idx` (INDEX, `btree`): `(name)`
- `manual_product_suggestions_pkey` (PK, `btree`): `(id)`
- `manual_product_suggestions_status_idx` (INDEX, `btree`): `(status)`

### Table `nexus_files`

- **Rows:** 15 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.nexus_files_id_seq'::regclass)` |
| 2 | `owner_user_id` | `integer` | NO | — |
| 3 | `filename` | `character varying(255)` | NO | — |
| 4 | `path` | `character varying(500)` | NO | — |
| 5 | `mime` | `character varying(120)` | NO | — |
| 6 | `title` | `character varying(255)` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `nexus_files_owner_user_id_fkey`: `(owner_user_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `nexus_files_created_at_idx` (INDEX, `btree`): `(created_at)`
- `nexus_files_owner_user_id_idx` (INDEX, `btree`): `(owner_user_id)`
- `nexus_files_pkey` (PK, `btree`): `(id)`

### Table `nexus_messages`

- **Rows:** 235 | **Columns:** 6 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.nexus_messages_id_seq'::regclass)` |
| 2 | `session_id` | `integer` | NO | — |
| 3 | `role` | `character varying(20)` | NO | — |
| 4 | `content` | `text` | NO | — |
| 5 | `payload` | `json` | NO | — |
| 6 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `nexus_messages_session_id_fkey`: `(session_id)` → `raw.nexus_sessions(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `nexus_messages_created_at_idx` (INDEX, `btree`): `(created_at)`
- `nexus_messages_pkey` (PK, `btree`): `(id)`
- `nexus_messages_session_id_idx` (INDEX, `btree`): `(session_id)`

### Table `nexus_records`

- **Rows:** 18 | **Columns:** 9 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.nexus_records_id_seq'::regclass)` |
| 2 | `owner_user_id` | `integer` | NO | — |
| 3 | `kind` | `character varying(20)` | NO | — |
| 4 | `title` | `character varying(255)` | NO | — |
| 5 | `status` | `character varying(20)` | NO | — |
| 6 | `input` | `json` | NO | — |
| 7 | `output` | `json` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |
| 9 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `nexus_records_owner_user_id_fkey`: `(owner_user_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `nexus_records_created_at_idx` (INDEX, `btree`): `(created_at)`
- `nexus_records_kind_idx` (INDEX, `btree`): `(kind)`
- `nexus_records_owner_user_id_idx` (INDEX, `btree`): `(owner_user_id)`
- `nexus_records_pkey` (PK, `btree`): `(id)`
- `nexus_records_status_idx` (INDEX, `btree`): `(status)`

### Table `nexus_sessions`

- **Rows:** 40 | **Columns:** 11 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.nexus_sessions_id_seq'::regclass)` |
| 2 | `owner_user_id` | `integer` | NO | — |
| 3 | `module` | `character varying(20)` | NO | — |
| 4 | `title` | `character varying(255)` | NO | — |
| 5 | `context_state` | `json` | NO | — |
| 6 | `running_summary` | `text` | NO | — |
| 7 | `summarized_upto_id` | `integer` | NO | — |
| 8 | `record_id` | `integer` | YES | — |
| 9 | `archived` | `boolean` | NO | — |
| 10 | `created_at` | `timestamp with time zone` | NO | — |
| 11 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `nexus_sessions_owner_user_id_fkey`: `(owner_user_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `nexus_sessions_created_at_idx` (INDEX, `btree`): `(created_at)`
- `nexus_sessions_module_idx` (INDEX, `btree`): `(module)`
- `nexus_sessions_owner_user_id_idx` (INDEX, `btree`): `(owner_user_id)`
- `nexus_sessions_pkey` (PK, `btree`): `(id)`
- `nexus_sessions_record_id_idx` (INDEX, `btree`): `(record_id)`

### Table `notifications`

- **Rows:** 1,716 | **Columns:** 10 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.notifications_id_seq'::regclass)` |
| 2 | `recipient_user_id` | `integer` | YES | — |
| 3 | `recipient_role` | `character varying(50)` | NO | — |
| 4 | `title` | `character varying(255)` | NO | — |
| 5 | `message` | `text` | NO | — |
| 6 | `kind` | `character varying(80)` | NO | — |
| 7 | `entity_type` | `character varying(80)` | NO | — |
| 8 | `entity_id` | `character varying(80)` | NO | — |
| 9 | `is_read` | `boolean` | NO | — |
| 10 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `notifications_recipient_user_id_fkey`: `(recipient_user_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `notifications_created_at_idx` (INDEX, `btree`): `(created_at)`
- `notifications_pkey` (PK, `btree`): `(id)`
- `notifications_recipient_user_id_idx` (INDEX, `btree`): `(recipient_user_id)`

### Table `partner_transactions`

- **Rows:** 79 | **Columns:** 10 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.partner_transactions_id_seq'::regclass)` |
| 2 | `partner_id` | `integer` | NO | — |
| 3 | `transaction_type` | `character varying(30)` | NO | — |
| 4 | `amount` | `numeric(12,2)` | NO | — |
| 5 | `method` | `character varying(100)` | NO | — |
| 6 | `reason` | `character varying(255)` | NO | — |
| 7 | `notes` | `text` | NO | — |
| 8 | `branch_id` | `integer` | YES | — |
| 9 | `created_by_id` | `integer` | NO | — |
| 10 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `partner_transactions_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `partner_transactions_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `partner_transactions_partner_id_fkey`: `(partner_id)` → `raw.partners(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `partner_transactions_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `partner_transactions_created_at_idx` (INDEX, `btree`): `(created_at)`
- `partner_transactions_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `partner_transactions_method_idx` (INDEX, `btree`): `(method)`
- `partner_transactions_partner_id_idx` (INDEX, `btree`): `(partner_id)`
- `partner_transactions_pkey` (PK, `btree`): `(id)`
- `partner_transactions_transaction_type_idx` (INDEX, `btree`): `(transaction_type)`

### Table `partners`

- **Rows:** 3 | **Columns:** 9 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.partners_id_seq'::regclass)` |
| 2 | `name` | `character varying(255)` | NO | — |
| 3 | `phone` | `character varying(50)` | NO | — |
| 4 | `email` | `character varying(255)` | NO | — |
| 5 | `notes` | `text` | NO | — |
| 6 | `active` | `boolean` | NO | — |
| 7 | `archived` | `boolean` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |
| 9 | `updated_at` | `timestamp with time zone` | NO | — |

**Indexes:**
- `partners_created_at_idx` (INDEX, `btree`): `(created_at)`
- `partners_name_idx` (INDEX, `btree`): `(name)`
- `partners_phone_idx` (INDEX, `btree`): `(phone)`
- `partners_pkey` (PK, `btree`): `(id)`

### Table `payment_proofs`

- **Rows:** 0 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.payment_proofs_id_seq'::regclass)` |
| 2 | `payment_id` | `integer` | YES | — |
| 3 | `invoice_id` | `integer` | NO | — |
| 4 | `uploaded_by_id` | `integer` | NO | — |
| 5 | `file_url` | `character varying(500)` | NO | — |
| 6 | `source` | `character varying(50)` | NO | — |
| 7 | `reference_code` | `character varying(100)` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `payment_proofs_invoice_id_fkey`: `(invoice_id)` → `raw.invoices(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `payment_proofs_payment_id_fkey`: `(payment_id)` → `raw.payments(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `payment_proofs_uploaded_by_id_fkey`: `(uploaded_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `payment_proofs_invoice_id_idx` (INDEX, `btree`): `(invoice_id)`
- `payment_proofs_payment_id_idx` (INDEX, `btree`): `(payment_id)`
- `payment_proofs_pkey` (PK, `btree`): `(id)`
- `payment_proofs_reference_code_idx` (INDEX, `btree`): `(reference_code)`

### Table `payments`

- **Rows:** 571 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.payments_id_seq'::regclass)` |
| 2 | `receipt_number` | `character varying(80)` | NO | — |
| 3 | `invoice_id` | `integer` | NO | — |
| 4 | `amount` | `numeric(12,2)` | NO | — |
| 5 | `method` | `character varying(100)` | NO | — |
| 6 | `notes` | `text` | NO | — |
| 7 | `recorded_by_id` | `integer` | NO | — |
| 8 | `paid_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `payments_invoice_id_fkey`: `(invoice_id)` → `raw.invoices(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `payments_recorded_by_id_fkey`: `(recorded_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `payments_invoice_id_idx` (INDEX, `btree`): `(invoice_id)`
- `payments_paid_at_idx` (INDEX, `btree`): `(paid_at)`
- `payments_pkey` (PK, `btree`): `(id)`
- `payments_receipt_number_idx` (UNIQUE, `btree`): `(receipt_number)`

### Table `products`

- **Rows:** 461 | **Columns:** 16 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.products_id_seq'::regclass)` |
| 2 | `sku` | `character varying(80)` | NO | — |
| 3 | `name` | `character varying(255)` | NO | — |
| 4 | `category_id` | `integer` | YES | — |
| 5 | `sale_price` | `numeric(12,2)` | NO | — |
| 6 | `cost_price` | `numeric(12,2)` | NO | — |
| 7 | `active` | `boolean` | NO | — |
| 8 | `archived` | `boolean` | NO | — |
| 9 | `favorite` | `boolean` | NO | — |
| 10 | `image_url` | `character varying(500)` | YES | — |
| 11 | `inventory_managed` | `boolean` | NO | — |
| 12 | `inventory_origin` | `character varying(50)` | NO | — |
| 13 | `needs_setup` | `boolean` | NO | — |
| 14 | `low_stock_threshold` | `numeric(14,3)` | YES | — |
| 15 | `created_at` | `timestamp with time zone` | NO | — |
| 16 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `products_category_id_fkey`: `(category_id)` → `raw.categories(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `products_inventory_managed_idx` (INDEX, `btree`): `(inventory_managed)`
- `products_name_idx` (INDEX, `btree`): `(name)`
- `products_needs_setup_idx` (INDEX, `btree`): `(needs_setup)`
- `products_pkey` (PK, `btree`): `(id)`
- `products_sku_idx` (UNIQUE, `btree`): `(sku)`

### Table `refunds`

- **Rows:** 0 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.refunds_id_seq'::regclass)` |
| 2 | `invoice_id` | `integer` | NO | — |
| 3 | `kind` | `character varying(30)` | NO | — |
| 4 | `amount` | `numeric(12,2)` | NO | — |
| 5 | `payment_method` | `character varying(100)` | NO | — |
| 6 | `reason` | `text` | NO | — |
| 7 | `created_by_id` | `integer` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `refunds_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `refunds_invoice_id_fkey`: `(invoice_id)` → `raw.invoices(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `refunds_invoice_id_idx` (INDEX, `btree`): `(invoice_id)`
- `refunds_payment_method_idx` (INDEX, `btree`): `(payment_method)`
- `refunds_pkey` (PK, `btree`): `(id)`

### Table `report_runs`

- **Rows:** 0 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.report_runs_id_seq'::regclass)` |
| 2 | `scheduled_report_id` | `integer` | YES | — |
| 3 | `report_type` | `character varying(100)` | NO | — |
| 4 | `file_url` | `character varying(500)` | NO | — |
| 5 | `status` | `character varying(50)` | NO | — |
| 6 | `details` | `json` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `report_runs_scheduled_report_id_fkey`: `(scheduled_report_id)` → `raw.scheduled_reports(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `report_runs_pkey` (PK, `btree`): `(id)`

### Table `sales_people`

- **Rows:** 6 | **Columns:** 7 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.sales_people_id_seq'::regclass)` |
| 2 | `branch_id` | `integer` | YES | — |
| 3 | `name` | `character varying(255)` | NO | — |
| 4 | `phone` | `character varying(50)` | NO | — |
| 5 | `active` | `boolean` | NO | — |
| 6 | `archived` | `boolean` | NO | — |
| 7 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `sales_people_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `sales_people_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `sales_people_name_idx` (INDEX, `btree`): `(name)`
- `sales_people_pkey` (PK, `btree`): `(id)`

### Table `sales_targets`

- **Rows:** 0 | **Columns:** 5 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.sales_targets_id_seq'::regclass)` |
| 2 | `sales_person_id` | `integer` | NO | — |
| 3 | `month` | `character varying(7)` | NO | — |
| 4 | `target_amount` | `numeric(12,2)` | NO | — |
| 5 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `sales_targets_sales_person_id_fkey`: `(sales_person_id)` → `raw.sales_people(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `sales_targets_month_idx` (INDEX, `btree`): `(month)`
- `sales_targets_pkey` (PK, `btree`): `(id)`
- `sales_targets_sales_person_id_idx` (INDEX, `btree`): `(sales_person_id)`
- `sales_targets_sales_person_id_month_key` (UNIQUE, `btree`): `(sales_person_id, month)`

### Table `scheduled_reports`

- **Rows:** 0 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.scheduled_reports_id_seq'::regclass)` |
| 2 | `name` | `character varying(255)` | NO | — |
| 3 | `frequency` | `character varying(50)` | NO | — |
| 4 | `channel` | `character varying(50)` | NO | — |
| 5 | `destination` | `character varying(255)` | NO | — |
| 6 | `active` | `boolean` | NO | — |
| 7 | `last_run_at` | `timestamp with time zone` | YES | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |

**Indexes:**
- `scheduled_reports_pkey` (PK, `btree`): `(id)`

### Table `supplier_importers`

- **Rows:** 3 | **Columns:** 10 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.supplier_importers_id_seq'::regclass)` |
| 2 | `name` | `character varying(255)` | NO | — |
| 3 | `phone` | `character varying(50)` | NO | — |
| 4 | `party_type` | `character varying(20)` | NO | — |
| 5 | `customer_id` | `integer` | YES | — |
| 6 | `notes` | `text` | NO | — |
| 7 | `active` | `boolean` | NO | — |
| 8 | `archived` | `boolean` | NO | — |
| 9 | `created_at` | `timestamp with time zone` | NO | — |
| 10 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `supplier_importers_customer_id_fkey`: `(customer_id)` → `raw.customers(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `supplier_importers_customer_id_idx` (INDEX, `btree`): `(customer_id)`
- `supplier_importers_name_idx` (UNIQUE, `btree`): `(name)`
- `supplier_importers_party_type_idx` (INDEX, `btree`): `(party_type)`
- `supplier_importers_phone_idx` (INDEX, `btree`): `(phone)`
- `supplier_importers_pkey` (PK, `btree`): `(id)`

### Table `supplier_payments`

- **Rows:** 0 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.supplier_payments_id_seq'::regclass)` |
| 2 | `receipt_number` | `character varying(80)` | NO | — |
| 3 | `purchase_id` | `integer` | NO | — |
| 4 | `amount` | `numeric(12,2)` | NO | — |
| 5 | `method` | `character varying(100)` | NO | — |
| 6 | `notes` | `text` | NO | — |
| 7 | `recorded_by_id` | `integer` | NO | — |
| 8 | `paid_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `supplier_payments_purchase_id_fkey`: `(purchase_id)` → `raw.supplier_purchases(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `supplier_payments_recorded_by_id_fkey`: `(recorded_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `supplier_payments_paid_at_idx` (INDEX, `btree`): `(paid_at)`
- `supplier_payments_pkey` (PK, `btree`): `(id)`
- `supplier_payments_purchase_id_idx` (INDEX, `btree`): `(purchase_id)`
- `supplier_payments_receipt_number_idx` (UNIQUE, `btree`): `(receipt_number)`
- `supplier_payments_recorded_by_id_idx` (INDEX, `btree`): `(recorded_by_id)`

### Table `supplier_purchase_items`

- **Rows:** 0 | **Columns:** 6 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.supplier_purchase_items_id_seq'::regclass)` |
| 2 | `purchase_id` | `integer` | NO | — |
| 3 | `product_name` | `character varying(255)` | NO | — |
| 4 | `quantity` | `numeric(14,3)` | NO | — |
| 5 | `unit_price` | `numeric(12,2)` | NO | — |
| 6 | `line_total` | `numeric(12,2)` | NO | — |

**Foreign Keys:**
- `supplier_purchase_items_purchase_id_fkey`: `(purchase_id)` → `raw.supplier_purchases(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `supplier_purchase_items_pkey` (PK, `btree`): `(id)`
- `supplier_purchase_items_product_name_idx` (INDEX, `btree`): `(product_name)`
- `supplier_purchase_items_purchase_id_idx` (INDEX, `btree`): `(purchase_id)`

### Table `supplier_purchases`

- **Rows:** 0 | **Columns:** 12 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.supplier_purchases_id_seq'::regclass)` |
| 2 | `number` | `character varying(60)` | NO | — |
| 3 | `supplier_id` | `integer` | NO | — |
| 4 | `created_by_id` | `integer` | NO | — |
| 5 | `branch_id` | `integer` | YES | — |
| 6 | `total` | `numeric(12,2)` | NO | — |
| 7 | `paid_amount` | `numeric(12,2)` | NO | — |
| 8 | `remaining_amount` | `numeric(12,2)` | NO | — |
| 9 | `due_date` | `date` | YES | — |
| 10 | `notes` | `text` | NO | — |
| 11 | `created_at` | `timestamp with time zone` | NO | — |
| 12 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `supplier_purchases_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `supplier_purchases_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `supplier_purchases_supplier_id_fkey`: `(supplier_id)` → `raw.supplier_importers(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `supplier_purchases_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `supplier_purchases_created_at_idx` (INDEX, `btree`): `(created_at)`
- `supplier_purchases_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `supplier_purchases_number_idx` (UNIQUE, `btree`): `(number)`
- `supplier_purchases_pkey` (PK, `btree`): `(id)`
- `supplier_purchases_supplier_id_idx` (INDEX, `btree`): `(supplier_id)`

### Table `system_settings`

- **Rows:** 0 | **Columns:** 4 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.system_settings_id_seq'::regclass)` |
| 2 | `key` | `character varying(150)` | NO | — |
| 3 | `value` | `json` | NO | — |
| 4 | `updated_at` | `timestamp with time zone` | NO | — |

**Indexes:**
- `system_settings_key_key` (UNIQUE, `btree`): `(key)`
- `system_settings_pkey` (PK, `btree`): `(id)`

### Table `treasury_additions`

- **Rows:** 115 | **Columns:** 8 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.treasury_additions_id_seq'::regclass)` |
| 2 | `amount` | `numeric(12,2)` | NO | — |
| 3 | `method` | `character varying(100)` | NO | — |
| 4 | `reason` | `character varying(255)` | NO | — |
| 5 | `notes` | `text` | NO | — |
| 6 | `branch_id` | `integer` | YES | — |
| 7 | `created_by_id` | `integer` | NO | — |
| 8 | `created_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `treasury_additions_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]
- `treasury_additions_created_by_id_fkey`: `(created_by_id)` → `raw.users(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `treasury_additions_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `treasury_additions_created_at_idx` (INDEX, `btree`): `(created_at)`
- `treasury_additions_created_by_id_idx` (INDEX, `btree`): `(created_by_id)`
- `treasury_additions_method_idx` (INDEX, `btree`): `(method)`
- `treasury_additions_pkey` (PK, `btree`): `(id)`
- `treasury_additions_reason_idx` (INDEX, `btree`): `(reason)`

### Table `users`

- **Rows:** 9 | **Columns:** 19 | **Primary Key:** `id`

| # | Column | Type | Nullable | Default |
|---:|---|---|---|---|
| 1 | `id` | `integer` | NO | `nextval('raw.users_id_seq'::regclass)` |
| 2 | `email` | `character varying(255)` | NO | — |
| 3 | `password_hash` | `character varying(255)` | NO | — |
| 4 | `role` | `role` | NO | — |
| 5 | `branch_id` | `integer` | YES | — |
| 6 | `full_name` | `character varying(255)` | NO | — |
| 7 | `phone` | `character varying(50)` | NO | — |
| 8 | `address` | `text` | NO | — |
| 9 | `gmail` | `character varying(255)` | NO | — |
| 10 | `age` | `integer` | YES | — |
| 11 | `avatar_url` | `character varying(500)` | YES | — |
| 12 | `is_active` | `boolean` | NO | — |
| 13 | `archived` | `boolean` | NO | — |
| 14 | `profile_completed` | `boolean` | NO | — |
| 15 | `permissions` | `json` | NO | — |
| 16 | `token_version` | `integer` | NO | — |
| 17 | `last_login_at` | `timestamp with time zone` | YES | — |
| 18 | `created_at` | `timestamp with time zone` | NO | — |
| 19 | `updated_at` | `timestamp with time zone` | NO | — |

**Foreign Keys:**
- `users_branch_id_fkey`: `(branch_id)` → `raw.branches(id)` [ON UPDATE NO ACTION, ON DELETE NO ACTION]

**Indexes:**
- `users_branch_id_idx` (INDEX, `btree`): `(branch_id)`
- `users_email_idx` (UNIQUE, `btree`): `(email)`
- `users_phone_idx` (INDEX, `btree`): `(phone)`
- `users_pkey` (PK, `btree`): `(id)`
- `users_role_idx` (INDEX, `btree`): `(role)`

---

## Star Schema (`analytics` · 11 Tables) & Audit Schema (`dq_audit` · 7 Tables)

### `analytics` Star Schema (`etl/load.py`)
Granted strictly `SELECT`-only to `amira_readonly` (`hvia_app`):

| Table | Kind | Purpose |
|---|---|---|
| `dim_branches` | Dimension | Store branches (`branch_id`, `name`, `dq_status`, `created_cairo_date`) |
| `dim_sales_people` | Dimension | Pseudonymous sales representatives (`sales_person_id`, normalized name, `branch_id`) |
| `dim_customers` | Dimension | Customer dimensions (`customer_id`, `_phone_valid`, `_is_duplicate_suspect`, non-PII analytics view) |
| `dim_products` | Dimension | Catalog products, current prices/margins (`margin_band`, `price_invalid`), and `_canonical_product_name` |
| `dim_dates` | Dimension | Continuous daily calendar with `Africa/Cairo` keys and Fri/Sat `is_weekend` flag |
| `fact_invoices` | Fact | Historical invoice totals, discounts, valid-order flags (`is_valid_order`), and Cairo dates |
| `fact_invoice_items` | Fact | Historical line items preserving verbatim `unit_sale_price`/`line_total` + margin bands |
| `fact_payments` | Fact | Payment receipts linked to `payment_proofs` (`has_proof`) and normalized `method` |
| `fact_expenses` | Fact | Operating expense transactions grouped by branch and normalized method |
| `fact_treasury_movements` | Fact | Unified signed (`IN`/`OUT`) movement ledger across all 6 treasury sources |
| `dq_summary_metrics` | Audit Mart | ETL batch totals, historical parity metrics, and Pandera/review queue counts |

### `dq_audit` Governance Schema (`data_quality/repairer.py`, `data_quality/review_queue.py`)

| Table | Purpose |
|---|---|
| `repair_batches` | Batch run metadata (`batch_id`, `status`, `executed_by`, timestamps) |
| `repair_log` | Reversible field-level audit trail (`old_value`, `new_value`, JSON typed scalar encoding, `rule_id`) |
| `lineage_links` | End-to-end record lineage (`raw` PK -> `staging` PK -> `analytics` entity) |
| `ai_suggestions` | Local `qwen3.5:4b` responses cached by normalized cluster SHA-256 hash + validator verdict |
| `financial_discrepancies` | Computed vs stored invoice/payment variances (`base_key`, `OPEN`/`EXPLAINED`/`RESOLVED`) |
| `duplicate_clusters` | Candidate duplicate customer/product clusters flagged for non-destructive review |
| `review_queue` | Tier-2 AI & Tier-3 human review queue (`PENDING`/`APPROVED`/`REJECTED`/`DEFERRED`, `evidence_revision`) |
