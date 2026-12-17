# Migration Feature-Parity Checklist — TARAN ELECTRICAL

> **Source Baseline Commit:** `39025fe` (`Yatrik09/taran-electrical-inventory`, branch `feat/enterprise-ui-and-data-refinement`)  
> **Target Repository:** `Yatrik09/taran-electrical-python-inventory` (Standalone Python + Streamlit + SQLite + Scikit-learn)  
> **Rule:** Every capability, invariant, and UI workflow is tracked explicitly as `Preserved`, `Adapted`, `Tested`, or `Blocked`.

## 1. Application Modules & UI Pages

| # | Reference Module (`Next.js` + `FastAPI`) | Target Python Module (`Streamlit` + Services) | Status | Notes |
|---|---|---|---|---|
| 1 | Login & Session (`login/page.tsx`, Supabase Auth) | Quick Demo Login + Per-Visitor Isolated SQLite Sandbox + Optional Local Owner Login (`landing.py`, `auth_sandbox.py`) | Adapted | Zero passwords/Supabase needed for public faculty evaluation; Role Switch simulates Demo Admin / Demo Storekeeper cleanly inside visitor sandbox |
| 2 | Operations Dashboard (`dashboard/page.tsx`, `reports/router.py`) | Actionable KPI cards + Quick Actions + Plotly Inward vs Consumption / Category Value / Site Usage charts (`dashboard.py`, `reports_service.py`) | Preserved / Adapted | CSS design tokens + Plotly interactive charts + real SQLite queries |
| 3 | Material Master (`materials/page.tsx`, `materials/router.py`) | 90-SKU directory, search/category/brand/sort/pagination, inline spec detail drawer/panel, category-aware create & audited edit (`materials.py`, `materials_service.py`) | Preserved | Enforces whole-number qty for discrete UOMs (`nos`/`box`/`coil`/`set`/`pack`) and 3-decimal `mtr`/`kg` |
| 4 | Stock Overview & Opening / Quarantine (`inventory/page.tsx`, `inventory/service.py`) | Warehouse/Site/Transit/Quarantine balances, filters, CSV export, Opening Stock, Quarantine Marking, Reconciliation (`inventory.py`, `inventory_service.py`) | Preserved | Scaled integers (`milli_units=1000`) + `BEGIN IMMEDIATE` + atomic balance check `qty >= 0` |
| 5 | Inward, Outward, Transfers & Returns (`procurement?tab=grn`, `inventory?tab=transfers`, `sites`) | Guided Stock Inward (GRN split), Outward Dispatch, 2-step `IN_TRANSIT` Receipt Confirmation, Transfers & Returns (`inward_outward.py`) | Preserved | Transfers conserve qty & carried WAC; `TRANSFER_OUT` cannot reverse after receipt confirmation |
| 6 | Project Sites (`sites/page.tsx`, `sites/router.py`) | Site directory, 5-part accounting (`Issued`, `Consumed`, `Returned`, `Remaining`, `Site Value`), Consumption, Returns, Plans, Guarded Archival (`sites.py`, `sites_service.py`) | Preserved | Archival requires `remaining_stock == 0` & `open_transfers == 0`; site history preserved |
| 7 | Procurement & Supplier Finance (`procurement/page.tsx`, `procurement/router.py`, `finance/router.py`) | Recommendations queue (`PENDING_REVIEW -> PO`), POs, Suppliers, Invoices, Partial Payment Allocations (`procurement_finance.py`) | Preserved | Over-receipt & over-allocation blocked; payments never modify stock |
| 8 | Ledger History & Physical Reconciliation (`inventory?tab=ledger`, `reconciliations/router.py`) | Immutable stock ledger, linked Reversals (duplicate-blocked), Cycle Count submit/approve/reject (`inventory.py`, `reconciliation_service.py`) | Preserved | SQLite triggers prevent `UPDATE`/`DELETE` on `stock_movements` & `audit_logs` |
| 9 | Reports & Exports (`dashboard?tab=analytics`, `reports/router.py`) | Filtered Stock Ledger, Site Cost, Supplier Aging, Valuation & CSV downloads (`reports_analytics.py`, `reports_service.py`) | Preserved | Filters by material, location, site, supplier, date range; unit-safe totals |
| 10 | AI Demand Forecasting (`ai-forecasting/page.tsx`, `app/ml/*`) | `14/30/60/90`-day Scikit-learn HGB quantile models + Moving-Average & Croston-SBA baselines + shortage rationale (`ai_forecasting.py`, `taran_app/ml/*`) | Preserved / Enhanced | Untouched holdout + rolling calendar backtest + explicit CSV-to-SQLite provenance |
| 11 | Roles & Immutable Audit Trail (`admin/page.tsx`, `admin/router.py`, `core/security.py`) | Service-level RBAC (`ADMIN`/`STOREKEEPER`), Audit Log viewer + filter, Company Settings, Reset Demo (`admin_audit.py`) | Preserved | Service layer checks permissions directly even without UI buttons |

## 2. Architecture, SQLite & ML Parity Rules

| Area | Parity Verification Rule | Status |
|---|---|---|
| SQLite Integrity | `PRAGMA foreign_keys=ON` on every connection, `BEGIN IMMEDIATE` write txs, bounded `SQLITE_BUSY` retries | Planned -> Implement in `db.py` |
| Precision Arithmetic | Quantities in `milli_units` (`1000`), currency in `paise` (`100`), unit rates/WAC in `tenth_millipaises` (`10000`) with exact residual cleanup | Planned -> Implement in `common.py` |
| Streamlit Rerun Safety | Form/operation idempotency token kept stable across retries & reruns; never repost on UI reload; per-visitor cache keys | Planned -> Implement in `auth_sandbox.py` & UI |
| Realistic Dataset | 90 active electrical SKUs across 20 categories, 6 Gujarat sites, 5 demo suppliers, fixed reference date `2026-12-17` | Planned -> Implement in `catalog_data.py` & `seed_builder.py` |
| Submission Deliverables | Root `app.py`, `electrical_material_consumption.csv`, `requirements.txt`, `Project_Report.pdf` | Planned -> Final Milestones |
