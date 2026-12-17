# PROJECT_STATUS.md — TARAN ELECTRICAL (Pure-Python Streamlit Release)

**Repository:** `Yatrik09/taran-electrical-python-inventory` (Public)  
**Live Deployment:** `https://taran-electrical-inventory.streamlit.app` (Public Streamlit Community Cloud, Python 3.12)  
**Target Branch:** `main`  
**Status:** Live, Verified End-to-End, & Passing GitHub Actions CI

---

## 1. Mandatory Submission Deliverables (Repository Root)

- [x] `app.py` — Pure-Python Streamlit entry point (`Quick Demo Login` + 9 operational modules)
- [x] `electrical_material_consumption.csv` — `1,198` chronological `REPORTED_SITE_CONSUMPTION` records (`282,277` bytes, synthetic ledger 2026-04-21..2026-12-16)
- [x] `requirements.txt` — Pinned Python runtime dependencies (`streamlit==1.68.0`, `SQLAlchemy==2.0.59`, `pandas==2.2.3`, `numpy==2.2.2`, `scikit-learn==1.6.1`, `joblib==1.4.2`, `plotly==6.0.1`, `reportlab==4.5.1`, `pydantic==2.11.10`)
- [x] `Project_Report.pdf` — 7-page formatted PDF report (`866,511` bytes) embedding real ML metrics, schema guarantees, and live Streamlit Cloud Playwright captures

---

## 2. Automated Test & Verification Evidence

| Check | Command | Observed Result |
| :--- | :--- | :--- |
| Lint | `python -m ruff check .` | `All checks passed!` (`0` errors) |
| Full Pytest Suite (`Scenarios A–P` + Playwright E2E) | `python -m pytest -v --tb=short` | `12 passed, 0 failed, 0 skipped` in `28.72s` |
| Live Streamlit Cloud E2E (`Scenario R`) | Playwright Chromium -> `https://taran-electrical-inventory.streamlit.app` | `11/11` checks passed, `0` console errors, two-visitor sandbox isolation (`ws-3e1d14877849a3ef812ed59a` vs `ws-ff1592405ad473b0b30e8fb1`), mobile `390x844` clean |
| ML Pipeline & CSV Seed | `python -m scripts.train_models` | Exit `0`, all 4 horizons (`14/30/60/90`d) trained & verified balanced |
| Playwright Multi-Viewport Overflow | `python -m scripts.capture_ui_screenshots` | Exact `scrollWidth == innerWidth` across `1440x900`, `1280x800`, `768x1024`, `390x844`; `errors: []` |
| Project PDF Build | `python -m scripts.generate_project_report` | `Project_Report.pdf` (`866,511` bytes, 7 pages inspected) |

---

## 3. Verified 4-Horizon Scikit-learn Evaluation (`model_artifacts/manifest.json`)

| Horizon | CV HGB MAE | CV WAPE | CV Bias | P10–P90 Coverage | MA Baseline MAE | SBA Baseline MAE | Holdout HGB MAE |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `14` Days | `2.0441` | `0.3551` | `-0.3689` | `88.47%` | `5.7569` | `5.7569` | `1.4077` |
| `30` Days | `3.0344` | `0.2538` | `-1.4197` | `74.03%` | `11.9583` | `11.9583` | `3.0619` |
| `60` Days | `4.0087` | `0.1688` | `-2.3612` | `84.03%` | `23.7500` | `23.7500` | `3.3370` |
| `90` Days | `7.0778` | `0.1989` | `-3.4741` | `79.84%` | `35.5873` | `35.5873` | `7.8798` |

---

## 4. Security & Repository Hygiene Audit

- `.venv/`, `*.sqlite*`, `runtime_sandboxes/`, `.env*`, and `secrets.toml` excluded via `.gitignore`.
- No private company records, `.env` files, or Supabase/PostgreSQL credentials carried over from the private monorepo `Yatrik09/taran-electrical-inventory` (which remains completely untouched and private).
- Local Owner persistent login stays strictly gated off (`TARAN_ENABLE_LOCAL_OWNER_LOGIN` unset/false) so public cloud deployments run purely in isolated per-visitor demo sandboxes (`ws-<24hex>`).
