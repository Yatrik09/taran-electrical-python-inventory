# TARAN ELECTRICAL — Smart Inventory, Site & AI-Powered Material Management System

[![Taran Electrical Python & Streamlit CI](https://github.com/Yatrik09/taran-electrical-python-inventory/actions/workflows/ci.yml/badge.svg)](https://github.com/Yatrik09/taran-electrical-python-inventory/actions/workflows/ci.yml)

**Pure-Python Enterprise Inventory, Site Accounting & Demand Forecasting Platform**

- **Repository:** `https://github.com/Yatrik09/taran-electrical-python-inventory`
- **Live Application:** `https://taran-electrical-inventory.streamlit.app` *(verified once deployed on Streamlit Community Cloud)*
- **Technical Stack:** Python 3.12 · Streamlit · SQLAlchemy 2.0 · SQLite (Immutable Ledger Triggers + Atomic Sandboxes) · Pandas · Scikit-learn · Plotly · ReportLab

---

## Mandatory Submission Deliverables (Repository Root)

| File | Purpose |
| :--- | :--- |
| `app.py` | Complete multipage Streamlit application entry point (`Quick Demo Login` + 9 operational pages) |
| `electrical_material_consumption.csv` | Canonical 240-day site consumption history exported directly from verified demo ledger entries |
| `requirements.txt` | Exact pinned pure-Python runtime dependencies for `pip install -r requirements.txt` |
| `Project_Report.pdf` | Academic & engineering project report with verified ML metrics, architecture, test ledger & Playwright screenshots |

---

## Quick Local Run (2 Commands, Zero External Credentials)

```bash
python -m pip install -r requirements.txt
python -m streamlit run app.py
```

Open `http://localhost:8501`, pick `Demo Admin` or `Demo Storekeeper`, and click **Quick Demo Login — Enter Isolated Workspace**. No Supabase project, Node.js toolchain, password, or API secret is needed.

---

## Core Architecture & Engineering Guarantees

1. **Per-Visitor Isolated SQLite Sandboxes (`sqlite3.Connection.backup()`):**
   - `app.py` caches the read-only golden seed template (`taran_demo_seed_v1.sqlite`) using `@st.cache_resource`.
   - Every Quick Demo session clones an independent `ws-<24hex>/taran_workspace.sqlite` workspace atomically (`os.replace()`), preventing cross-visitor state leakage across simultaneous sessions.
2. **Immutable Stock Ledger & Concurrency Control (`BEGIN IMMEDIATE` + `NullPool`):**
   - All warehouse/site balance changes execute inside `run_write_tx()` with bounded `SQLITE_BUSY` retry.
   - `stock_movements` and `audit_logs` carry SQLite `BEFORE UPDATE` and `BEFORE DELETE` triggers rejecting silent edits or deletions; corrections require explicit linked reversals.
   - Integer scaled precision eliminates float rounding errors: quantities in milli-units (`QTY_SCALE = 1000`), INR in paise (`PAISE_SCALE = 100`), unit cost in `1/10000` rupee (`UNIT_COST_SCALE = 10000`).
3. **Domain Integrity Rules:**
   - **Issued != Consumed:** Dispatched cables/switchgear stay tracked as on-site inventory until explicit `SITE_CONSUMPTION` posting.
   - **Quarantine Exclusion:** Damaged GRN receipts route to `QUARANTINE` buckets excluded from usable stock.
   - **Supplier Payments Isolated:** Invoice settlement & partial allocations never alter inventory balances, and an SQLite trigger blocks over-allocation beyond remaining invoice balance.
   - **Site Archival Safeguard:** Sites cannot be archived while holding remaining stock or pending `IN_TRANSIT` transfers; project rows cannot be deleted.
4. **Honest Multi-Horizon Scikit-learn Forecasting (`14d / 30d / 60d / 90d`):**
   - Pre-trained `HistGradientBoostingRegressor` quantile models (`P10 / P50 / P90`) live under `model_artifacts/` alongside `manifest.json`.
   - Clearly labeled **`DEMO_MODEL (Synthetic History)`** trained strictly on reported site consumption (excluding inward/transfers) and benchmarked against Moving Average (`MA`) and Syntetos-Boylan (`SBA`) baselines using `MAE`, `WAPE`, `Bias`, and `80%` empirical coverage.
   - Procurement recommendations consider warehouse usable stock, pending open PO receipts, replenishment window, and safety buffer—and **never submit POs without human Admin approval**.

---

## Reproducible Scripts & Automated Testing

```bash
# 1. Install dev dependencies (testing, linting, Chromium Playwright)
python -m pip install -r requirements-dev.txt

# 2. Deterministically rebuild seed ledger, CSV dataset, and retrain 4-horizon ML models
python -m scripts.train_models

# 3. Regenerate Project_Report.pdf from current manifest, CSV, and Playwright screenshots
python -m scripts.generate_project_report

# 4. Run linter & full automated verification suite
ruff check .
pytest -v
```

See [docs/VIVA_GUIDE.md](docs/VIVA_GUIDE.md) and [PROJECT_STATUS.md](PROJECT_STATUS.md) for detailed test matrices and project defense notes.
