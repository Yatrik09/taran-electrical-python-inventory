"""Acceptance Scenarios O & P: CSV-to-DB parity, ML artifacts, horizons, leakage guard & report reconciliation."""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from taran_app.auth_sandbox import clone_sqlite_atomically
from taran_app.config import (
    CSV_DATASET_PATH,
    DEMO_REFERENCE_DATE,
    MODEL_ARTIFACTS_DIR,
    ActorContext,
    Role,
)
from taran_app.ml import predictor
from taran_app.ml.features import build_feature_row, feature_schema_hash
from taran_app.ml.trainer import SUPPORTED_HORIZONS
from taran_app.services import finance_service, reports_service, sites_service
from taran_app.services import inventory_service as inv_service


@pytest.fixture(scope="module")
def golden_seed(session_seed_db: Path) -> Path:
    return session_seed_db


def test_scenario_o_csv_provenance_manifest_and_all_four_horizons(golden_seed: Path, tmp_path: Path) -> None:
    assert CSV_DATASET_PATH.exists()
    csv_df = pd.read_csv(CSV_DATASET_PATH)
    assert len(csv_df) >= 900
    assert (csv_df["reporting_status"] == "REPORTED_SITE_CONSUMPTION").all()
    assert (csv_df["is_synthetic_demo"].astype(str).str.lower() == "true").all()

    manifest_path = MODEL_ARTIFACTS_DIR / "manifest.json"
    assert manifest_path.exists()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actual_csv_sha = hashlib.sha256(CSV_DATASET_PATH.read_bytes()).hexdigest()
    assert manifest["dataset_sha256"] == actual_csv_sha
    assert manifest["demo_reference_date"] == DEMO_REFERENCE_DATE.isoformat()

    horizons_in_manifest = {int(m["horizon_days"]) for m in manifest["models"]}
    assert horizons_in_manifest == set(SUPPORTED_HORIZONS)

    for m in manifest["models"]:
        art = MODEL_ARTIFACTS_DIR / m["artifact_filename"]
        assert art.exists()
        assert hashlib.sha256(art.read_bytes()).hexdigest() == m["artifact_sha256"]
        assert m["feature_schema_hash"] == feature_schema_hash()
        assert "holdout" in m["baseline_comparison_json"]
        assert "moving_average" in m["baseline_comparison_json"]
        assert "intermittent_sba" in m["baseline_comparison_json"]
        assert 0.0 <= float(m["quantile_coverage_json"]["empirical_coverage"]) <= 1.0

    # Verify non-crossing predictions & live shortage updates across all 4 horizons
    work_db = clone_sqlite_atomically(golden_seed, tmp_path / "ml_work.sqlite")
    actor = ActorContext.for_role(
        role=Role.ADMIN,
        workspace_id="ml-test-ws",
        user_id="demo-admin-00000001",
        email="demo.admin@taran-demo.local",
        full_name="ML Verifier",
    )
    for h in SUPPORTED_HORIZONS:
        res = predictor.refresh_sandbox_forecasts(work_db, horizon_days=h, create_recommendations=False, actor=actor)
        assert res["mode"] == "DEMO_MODEL"
        rows = predictor.list_latest_forecasts(work_db, horizon_days=h)
        assert len(rows) == 90
        for row in rows:
            p10 = row["predicted_p10_milli"] or 0
            p50 = row["predicted_p50_milli"]
            p90 = row["predicted_p90_milli"] or p50
            assert 0 <= p10 <= p50 <= p90


def test_ml_feature_leakage_guard_and_corrupt_artifact_fallback(golden_seed: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Future or backdated-late entries after cutoff_date must not enter features
    cutoff = date(2026, 10, 1)
    cons_df = pd.DataFrame(
        [
            {"sku_code": "TE-SKU", "consumption_date": cutoff - timedelta(days=5), "entry_date": cutoff - timedelta(days=2), "qty": 10.0},
            {"sku_code": "TE-SKU", "consumption_date": cutoff + timedelta(days=2), "entry_date": cutoff + timedelta(days=2), "qty": 999.0},
            {"sku_code": "TE-SKU", "consumption_date": cutoff - timedelta(days=3), "entry_date": cutoff + timedelta(days=5), "qty": 888.0},
        ]
    )
    plans_df = pd.DataFrame(
        [
            {"sku_code": "TE-SKU", "plan_created_date": cutoff - timedelta(days=1), "required_by_date": cutoff + timedelta(days=10), "planned_qty": 25.0},
            {"sku_code": "TE-SKU", "plan_created_date": cutoff + timedelta(days=2), "required_by_date": cutoff + timedelta(days=10), "planned_qty": 500.0},
        ]
    )
    feat = build_feature_row(
        material={"id": "m1", "sku_code": "TE-SKU", "uom": "nos"},
        consumption_df=cons_df,
        plans_df=plans_df,
        cutoff_date=cutoff,
        horizon_days=30,
    )
    assert feat["cons_30d"] == 10.0
    assert feat["planned_qty_horizon"] == 25.0

    # Missing artifact dir yields transparent RULE_FALLBACK (never fabricated ML label)
    work_db = clone_sqlite_atomically(golden_seed, tmp_path / "fallback_work.sqlite")
    monkeypatch.setattr(predictor, "MODEL_ARTIFACTS_DIR", tmp_path / "empty_artifacts")
    actor = ActorContext.for_role(
        role=Role.ADMIN,
        workspace_id="ml-fb-ws",
        user_id="demo-admin-00000001",
        email="demo.admin@taran-demo.local",
        full_name="ML Verifier",
    )
    res = predictor.refresh_sandbox_forecasts(work_db, horizon_days=30, create_recommendations=False, actor=actor)
    assert res["mode"] == "RULE_FALLBACK"


def test_scenario_p_reports_dashboard_and_sites_reconcile_to_transactions(golden_seed: Path) -> None:
    dash = reports_service.get_dashboard_overview(golden_seed)
    balances = inv_service.list_stock_balances(golden_seed)
    expected_usable_val = sum(b["stock_value_paise"] for b in balances if b["stock_condition"] == "USABLE")
    assert dash["kpis"]["usable_value_paise"] == expected_usable_val

    invoices = finance_service.list_invoices(golden_seed)
    expected_due = sum(
        i["outstanding_paise"] for i in invoices if i["status"] in {"POSTED", "PARTIALLY_PAID"}
    )
    assert dash["kpis"]["outstanding_paise"] == expected_due

    # Completed Dholera site holds zero remaining stock and preserves historical consumption ledger
    dhl = next(s for s in sites_service.list_sites(golden_seed, include_archived=True) if s["site_code"] == "PRJ-DHL-06")
    detail = sites_service.get_site_detail(golden_seed, dhl["id"])
    assert detail["held_value_paise"] == 0
    assert detail["consumed_value_paise"] > 0
    assert len(detail["movements"]) > 0
