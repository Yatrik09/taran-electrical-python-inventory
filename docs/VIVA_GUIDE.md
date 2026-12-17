# TARAN ELECTRICAL — Viva & Project Defense Guide

> Standalone Python + Streamlit + SQLite + Scikit-learn Academic Project Documentation

---

## 1. Elevator Pitch (30-Second Summary)

**TARAN ELECTRICAL** is an industrial inventory, multi-site electrical material operations, supplier payables, and demand forecasting system built cleanly in Python (`app.py`), SQLite with immutable SQL ledger triggers, and Scikit-learn multi-horizon quantile models (`14 / 30 / 60 / 90` days). Every visitor receives an isolated SQLite sandbox via `Quick Demo Login` backed by `sqlite3.Connection.backup()`, ensuring concurrent multi-user testing without shared-state corruption or external credentials.

---

## 2. Core Engineering & Domain Highlights

| Topic | Question Likely Asked | Defensible Technical Answer |
| :--- | :--- | :--- |
| **Why separate Issued vs Consumed?** | *Why isn't warehouse dispatch treated as site consumption?* | Cables, switchgear, and MCBs issued to a project site still belong to company inventory while sitting in a site store. Only explicit site consumption postings consume stock; unused stock can be returned (`RETURN_GOOD`), transferred (`SITE_TO_SITE`), or quarantined (`DAMAGE`). |
| **Negative Stock Prevention** | *How do two simultaneous operators avoid over-issuing?* | Every write transaction opens `BEGIN IMMEDIATE` under SQLAlchemy `NullPool` + bounded `SQLITE_BUSY` retry (`run_write_tx`). Stock deltas check `available_qty >= qty` atomically in SQLite; concurrent two-connection tests prove one succeeds and the second fails cleanly. |
| **Precision Without Float Drift** | *How do you store 12.500 m of cable and ₹1,425.50 safely?* | Integer scaled units: quantities in milli-units (`QTY_SCALE = 1000`), money in integer paise (`PAISE_SCALE = 100`), and unit cost in 1/10000 rupee (`UNIT_COST_SCALE = 10000`). Discrete pieces (`Nos`, `Set`, `Roll`, `Box`, `Kit`, `Pair`) forbid fractional decimals via both service validation and SQLite triggers. |
| **Ledger Immutability** | *Can posted receipts or audit logs be silently edited or deleted?* | No. SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers reject any modification to `stock_movements` and `audit_logs`. Mistakes are corrected exclusively via linked reversals/adjustments with reason codes. |
| **Financial Isolation** | *Does paying a supplier change stock quantities?* | Never. `supplier_invoices` and `payment_allocations` track invoiced vs paid balances completely independently from `stock_movements`, and an SQLite trigger blocks over-allocations exceeding remaining invoice balance. |
| **Site Archival Rule** | *Can an engineer archive a site that still holds cable drums?* | No. Archival checks both positive `site` stock balances AND pending `IN_TRANSIT` transfers; only resolved projects (e.g., `PRJ-DHL-06`) archive cleanly, and SQLite triggers block row deletion so project history stays preserved. |
| **Honest Machine Learning** | *How do you prevent data leakage and fake "99% accuracy"?* | Models predict **reported site consumption** (never purchases/transfers) from `electrical_material_consumption.csv` across `14 / 30 / 60 / 90`-day windows using rolling time-series cross-validation plus a chronological final holdout, benchmarked against Moving Average (`MA`) and Syntetos-Boylan (`SBA`) baselines using `MAE`, `WAPE`, `Bias`, and `80%` P10–P90 empirical interval coverage. |
| **Visitor Isolation in Cloud** | *Won't multiple users overwrite each other on a single SQLite file?* | No. Each browser session gets its own `ws-<24hex>` directory cloned atomically via `sqlite3.Connection.backup()` from the cached read-only seed template (`taran_demo_seed_v1.sqlite`). |

---

## 3. Live Demonstration Flow (3–4 Minutes)

1. **Landing & Quick Demo Login:** Show the Light-first Industrial Navy landing screen, pick `Demo Admin`, and click **Quick Demo Login — Enter Isolated Workspace** (no passwords or API tokens needed).
2. **Operations Overview:** Point out real database KPIs (`Total Active SKUs`, `Low Stock Alerts`, `Usable Stock Value`, `Active Sites`, `Outstanding Payables`), Plotly inward-vs-consumption trend, and category valuation.
3. **Material Master & Specifications:** Filter by category (MCBs, MCCBs, LT Power Cables) showing realistic specifications (poles, ratings, curves, conductor cores/sqmm, voltage grades) and add a sample SKU.
4. **Inward / Outward & Site Accounting:** Record a stock receipt or site dispatch, inspect a site's separate *Issued / Consumed / Returned / Remaining / In-Transit* breakdown, and point out `PRJ-CHG-02`'s pending `IN_TRANSIT` confirmation.
5. **Supplier Invoices & Partial Payments:** Record a partial payment against a pending invoice and verify outstanding dues decrease while warehouse stock remains untouched.
6. **AI Demand Forecasting:** Switch between `14d`, `30d`, `60d`, and `90d` horizons, point out the explicit `DEMO_MODEL (Synthetic Ledger)` badge, baseline benchmark table (`HGB` vs `MA` vs `SBA`), P10–P90 interval range, and human-approved suggested order quantity.
7. **Roles, Audit & Reset:** Show Role Toggle (`Demo Storekeeper` restricting Admin-only settings), immutable `audit_logs`, and **Reset Demo**.

---

## 4. Known Scope Boundaries

- Pre-populated records use clearly labeled fictional Gujarat sites (`PRJ-SND-01`..`PRJ-DHL-06`), 90 fictional starter SKUs, 5 demo suppliers, and a 240-day deterministic synthetic ledger exported to `electrical_material_consumption.csv`.
- Community Cloud containers provide temporary per-session storage; edits persist across interactions within a running session and can be reset cleanly via **Reset Demo**.
