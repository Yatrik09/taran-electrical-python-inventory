"""
Reproducible offline ML training & chronological evaluation CLI for all 4 horizons (14, 30, 60, 90d).
Trains strictly from `electrical_material_consumption.csv` + seeded SKU catalog/plans, verifies
non-crossing P10/P50/P90 + rolling + untouched holdout metrics vs baselines, and packages
artifacts + `model_artifacts/manifest.json`.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from taran_app.auth_sandbox import get_seed_template_path  # noqa: E402
from taran_app.config import (  # noqa: E402
    CSV_DATASET_PATH,
    DEMO_DATA_SEED,
    DEMO_REFERENCE_DATE,
    MODEL_ARTIFACTS_DIR,
)
from taran_app.db import run_read  # noqa: E402
from taran_app.ml.trainer import SUPPORTED_HORIZONS, train_and_package_model  # noqa: E402
from taran_app.seed_builder import build_canonical_seed_database  # noqa: E402
from taran_app.services.common import milli_to_dec, paise_to_dec  # noqa: E402


def main() -> int:
    seed_db = get_seed_template_path()
    # 1. Ensure canonical seed & electrical_material_consumption.csv are cleanly built first
    build_res = build_canonical_seed_database(seed_db, export_csv=True, seed_forecasts=False)
    csv_sha256 = build_res["csv_sha256"] or hashlib.sha256(CSV_DATASET_PATH.read_bytes()).hexdigest()

    # 2. Load training inputs directly from electrical_material_consumption.csv + catalog/plans
    raw_csv = pd.read_csv(CSV_DATASET_PATH, dtype={"voltage_rating": str, "poles": str})
    raw_csv["consumption_date"] = pd.to_datetime(raw_csv["consumption_date"]).dt.date
    raw_csv["entry_date"] = pd.to_datetime(raw_csv["entry_date"]).dt.date
    raw_csv["qty"] = pd.to_numeric(raw_csv["qty"], errors="coerce").fillna(0.0)

    def _load_meta(conn):
        mats = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT m.*, mc.code AS category_code
                    FROM materials m
                    JOIN material_categories mc ON mc.id = m.category_id
                    WHERE m.is_active = 1
                    ORDER BY m.sku_code ASC
                    """
                )
            ).mappings()
        ]
        plans = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT m.sku_code, substr(p.created_at, 1, 10) AS plan_created_date,
                           p.required_by_date, (p.planned_milli / 1000.0) AS planned_qty
                    FROM site_material_plans p
                    JOIN materials m ON m.id = p.material_id
                    """
                )
            ).mappings()
        ]
        return mats, plans

    raw_mats, raw_plans = run_read(seed_db, _load_meta)
    materials = [
        {
            "id": m["id"],
            "sku_code": m["sku_code"],
            "name": m["name"],
            "category_code": m["category_code"],
            "uom": m["uom"],
            "lead_time_days": m["lead_time_days"],
            "min_stock_level": float(milli_to_dec(m["min_stock_milli"])),
            "standard_rate": float(paise_to_dec(m["standard_rate_paise"])),
            "cross_section_sqmm": (m["cross_section_sqmm_x100"] / 100.0) if m["cross_section_sqmm_x100"] else None,
            "current_rating_amps": (m["current_rating_amps_x100"] / 100.0) if m["current_rating_amps_x100"] else None,
        }
        for m in raw_mats
    ]
    plans_df = pd.DataFrame(raw_plans)
    if not plans_df.empty:
        plans_df["plan_created_date"] = pd.to_datetime(plans_df["plan_created_date"]).dt.date
        plans_df["required_by_date"] = pd.to_datetime(plans_df["required_by_date"]).dt.date

    MODEL_ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    models_meta = []
    for horizon in SUPPORTED_HORIZONS:
        res = train_and_package_model(
            materials=materials,
            consumption_df=raw_csv,
            plans_df=plans_df,
            model_mode="DEMO_MODEL",
            cutoff_date=DEMO_REFERENCE_DATE,
            horizon_days=horizon,
            artifact_dir=MODEL_ARTIFACTS_DIR,
            dataset_sha256=csv_sha256,
        )
        models_meta.append(res)
        hgb_m = res["metrics_json"]
        ma_m = res["baseline_comparison_json"]["moving_average"]
        sba_m = res["baseline_comparison_json"]["intermittent_sba"]
        hold_m = res["baseline_comparison_json"]["holdout"]
        cov = res["quantile_coverage_json"]["empirical_coverage"]
        print(
            f"[horizon={horizon}d] CV MAE={hgb_m['mae']} WAPE={hgb_m['wape']} Bias={hgb_m['bias']} Cov={cov:.2%} | "
            f"MA MAE={ma_m['mae']} SBA MAE={sba_m['mae']} | "
            f"Holdout({hold_m['origin']}) HGB MAE={hold_m['hgb']['mae']} WAPE={hold_m['hgb']['wape']}"
        )

    manifest = {
        "generated_at": datetime.now(UTC).isoformat(),
        "demo_reference_date": DEMO_REFERENCE_DATE.isoformat(),
        "training_seed": DEMO_DATA_SEED,
        "dataset_path": "electrical_material_consumption.csv",
        "dataset_sha256": csv_sha256,
        "dataset_rows": int(len(raw_csv)),
        "models": models_meta,
    }
    manifest_path = MODEL_ARTIFACTS_DIR / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # 3. Rebuild canonical seed DB cleanly WITH registered model artifacts & forecasts
    final_res = build_canonical_seed_database(seed_db, export_csv=False, seed_forecasts=True)
    print(f"Manifest saved: {manifest_path}")
    print(f"Final seed DB verified: balanced={final_res['reconcile']['is_balanced']}, integrity={final_res['integrity']['ok']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
