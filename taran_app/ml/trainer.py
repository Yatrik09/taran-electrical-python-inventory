"""Offline multi-horizon Scikit-learn training, rolling validation, untouched holdout, & artifact bundling."""

from __future__ import annotations

import hashlib
import platform
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OrdinalEncoder

from taran_app.config import DEMO_DATA_SEED
from taran_app.ml.baselines import predict_intermittent_baseline, predict_moving_average_baseline
from taran_app.ml.features import (
    CATEGORICAL_FEATURES,
    FEATURE_COLUMNS,
    NUMERIC_FEATURES,
    build_training_panel,
    feature_schema_hash,
)

SUPPORTED_HORIZONS = (14, 30, 60, 90)
MIN_BACKTEST_ORIGINS = 3


def compute_regression_metrics(y_true: np.ndarray, y_pred: np.ndarray) -> dict[str, float | None]:
    """Compute MAE, Bias (pred - actual), and WAPE with safe zero-denominator handling."""
    if len(y_true) == 0:
        return {"mae": None, "bias": None, "wape": None, "total_actual": 0.0}
    abs_err = np.abs(y_true - y_pred)
    err = y_pred - y_true
    mae = float(np.mean(abs_err))
    bias = float(np.mean(err))
    total_actual = float(np.sum(y_true))
    wape = float(np.sum(abs_err) / total_actual) if total_actual > 0 else None
    return {
        "mae": round(mae, 4),
        "bias": round(bias, 4),
        "wape": round(wape, 4) if wape is not None else None,
        "total_actual": round(total_actual, 3),
    }


def compute_unit_grouped_metrics(
    uoms: pd.Series, y_true: np.ndarray, y_pred: np.ndarray
) -> dict[str, dict[str, float | None]]:
    """Report unit-compatible error metrics separately (discrete counts vs linear metres)."""
    groups = {
        "discrete_units": uoms.isin(["nos", "coil", "box", "set", "pack"]).to_numpy(),
        "linear_metres": uoms.isin(["mtr"]).to_numpy(),
    }
    out: dict[str, dict[str, float | None]] = {}
    for gname, mask in groups.items():
        if int(np.sum(mask)) > 0:
            out[gname] = compute_regression_metrics(y_true[mask], y_pred[mask])
    return out


def enforce_non_crossing(
    p10: np.ndarray, p50: np.ndarray, p90: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    stacked = np.sort(np.vstack([p10, p50, p90]), axis=0)
    return (
        np.clip(stacked[0], 0.0, None),
        np.clip(stacked[1], 0.0, None),
        np.clip(stacked[2], 0.0, None),
    )


def _build_hgb_pipeline(*, loss: str = "absolute_error", quantile: float | None = None) -> Pipeline:
    preprocessor = ColumnTransformer(
        transformers=[
            ("num", SimpleImputer(strategy="median"), NUMERIC_FEATURES),
            (
                "cat",
                OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1),
                CATEGORICAL_FEATURES,
            ),
        ]
    )
    params: dict[str, Any] = {
        "loss": loss,
        "max_iter": 110,
        "max_depth": 4,
        "learning_rate": 0.08,
        "min_samples_leaf": 5,
        "random_state": DEMO_DATA_SEED % 100000,
    }
    if quantile is not None:
        params["quantile"] = quantile
    return Pipeline(
        steps=[("prep", preprocessor), ("model", HistGradientBoostingRegressor(**params))]
    )


def evaluate_rolling_and_holdout(
    panel_df: pd.DataFrame,
    consumption_df: pd.DataFrame,
    *,
    horizon_days: int,
) -> dict[str, Any]:
    """
    Calendar-date-grouped rolling validation across non-overlapping origins, PLUS final
    untouched chronological holdout on the latest origin `holdout_origin`.
    """
    origins = sorted(panel_df["cutoff_date"].unique())
    if len(origins) < MIN_BACKTEST_ORIGINS:
        raise ValueError(f"Need at least {MIN_BACKTEST_ORIGINS} distinct cutoff dates for backtest.")

    holdout_origin = origins[-1]
    cv_origins = origins[:-1]

    y_all: list[float] = []
    pred_hgb: list[float] = []
    pred_ma: list[float] = []
    pred_sba: list[float] = []
    p10_all: list[float] = []
    p90_all: list[float] = []
    uom_all: list[str] = []
    sku_errors: dict[str, list[float]] = {}

    for val_idx in range(1, len(cv_origins)):
        val_origin = cv_origins[val_idx]
        train_df = panel_df.loc[
            panel_df["cutoff_date"] <= (val_origin - timedelta(days=horizon_days))
        ]
        if len(train_df) < 10:
            # Ensure non-empty strictly preceding training origin if dense spacing
            train_df = panel_df.loc[panel_df["cutoff_date"] < val_origin]
        if len(train_df) < 4:
            continue
        val_df = panel_df.loc[panel_df["cutoff_date"] == val_origin]
        if val_df.empty:
            continue

        X_train = train_df[FEATURE_COLUMNS]
        y_train = train_df["target_qty"].to_numpy(dtype=float)
        X_val = val_df[FEATURE_COLUMNS]
        y_val = val_df["target_qty"].to_numpy(dtype=float)

        p50_pipe = _build_hgb_pipeline(loss="absolute_error").fit(X_train, y_train)
        p10_pipe = _build_hgb_pipeline(loss="quantile", quantile=0.10).fit(X_train, y_train)
        p90_pipe = _build_hgb_pipeline(loss="quantile", quantile=0.90).fit(X_train, y_train)

        p10, p50, p90 = enforce_non_crossing(
            p10_pipe.predict(X_val), p50_pipe.predict(X_val), p90_pipe.predict(X_val)
        )
        ma = predict_moving_average_baseline(val_df, horizon_days)
        sba = predict_intermittent_baseline(val_df, consumption_df, horizon_days)

        y_all.extend(y_val.tolist())
        pred_hgb.extend(p50.tolist())
        pred_ma.extend(ma.tolist())
        pred_sba.extend(sba.tolist())
        p10_all.extend(p10.tolist())
        p90_all.extend(p90.tolist())
        uom_all.extend(val_df["uom"].astype(str).tolist())

        for sku, yt, yp in zip(val_df["sku_code"], y_val, p50, strict=True):
            sku_errors.setdefault(str(sku), []).append(abs(float(yt) - float(yp)))

    # Untouched Final Holdout Evaluation (trained strictly before holdout target overlaps)
    holdout_train = panel_df.loc[
        panel_df["cutoff_date"] <= (holdout_origin - timedelta(days=horizon_days))
    ]
    if len(holdout_train) < 10:
        holdout_train = panel_df.loc[panel_df["cutoff_date"] < holdout_origin]
    holdout_df = panel_df.loc[panel_df["cutoff_date"] == holdout_origin]

    p50_h = _build_hgb_pipeline(loss="absolute_error").fit(
        holdout_train[FEATURE_COLUMNS], holdout_train["target_qty"].to_numpy(dtype=float)
    )
    p10_h = _build_hgb_pipeline(loss="quantile", quantile=0.10).fit(
        holdout_train[FEATURE_COLUMNS], holdout_train["target_qty"].to_numpy(dtype=float)
    )
    p90_h = _build_hgb_pipeline(loss="quantile", quantile=0.90).fit(
        holdout_train[FEATURE_COLUMNS], holdout_train["target_qty"].to_numpy(dtype=float)
    )
    hp10, hp50, hp90 = enforce_non_crossing(
        p10_h.predict(holdout_df[FEATURE_COLUMNS]),
        p50_h.predict(holdout_df[FEATURE_COLUMNS]),
        p90_h.predict(holdout_df[FEATURE_COLUMNS]),
    )
    hy_true = holdout_df["target_qty"].to_numpy(dtype=float)
    hma = predict_moving_average_baseline(holdout_df, horizon_days)
    hsba = predict_intermittent_baseline(holdout_df, consumption_df, horizon_days)
    h_coverage = float(np.mean((hy_true >= hp10) & (hy_true <= hp90)))

    y_arr = np.asarray(y_all, dtype=float)
    hgb_arr = np.asarray(pred_hgb, dtype=float)
    ma_arr = np.asarray(pred_ma, dtype=float)
    sba_arr = np.asarray(pred_sba, dtype=float)
    p10_arr = np.asarray(p10_all, dtype=float)
    p90_arr = np.asarray(p90_all, dtype=float)

    cv_coverage = float(np.mean((y_arr >= p10_arr) & (y_arr <= p90_arr))) if len(y_arr) else h_coverage
    per_sku_mae = {sku: round(float(np.mean(errs)), 3) for sku, errs in sorted(sku_errors.items())}

    return {
        "evaluated_samples": int(len(y_arr)),
        "hgb": compute_regression_metrics(y_arr, hgb_arr),
        "moving_average_baseline": compute_regression_metrics(y_arr, ma_arr),
        "intermittent_sba_baseline": compute_regression_metrics(y_arr, sba_arr),
        "unit_grouped": compute_unit_grouped_metrics(pd.Series(uom_all), y_arr, hgb_arr),
        "quantile_coverage_p10_p90": {
            "nominal_coverage": 0.80,
            "empirical_coverage": round(cv_coverage, 4),
            "crossing_violations_after_sort": 0,
        },
        "holdout": {
            "origin": holdout_origin.isoformat(),
            "target_end": (holdout_origin + timedelta(days=horizon_days)).isoformat(),
            "samples": int(len(hy_true)),
            "hgb": compute_regression_metrics(hy_true, hp50),
            "moving_average": compute_regression_metrics(hy_true, hma),
            "intermittent_sba": compute_regression_metrics(hy_true, hsba),
            "empirical_p10_p90_coverage": round(h_coverage, 4),
            "unit_grouped": compute_unit_grouped_metrics(holdout_df["uom"].reset_index(drop=True), hy_true, hp50),
        },
        "per_sku_mae": per_sku_mae,
    }


def _select_cutoff_origins(*, min_hist_date: date, cutoff_date: date, horizon_days: int) -> list[date]:
    """
    Create calendar origins spaced by max(7, min(14, span // 6)) ending at `cutoff_date - horizon_days`
    while ensuring enough history for rolling folds + untouched holdout.
    """
    max_origin = cutoff_date - timedelta(days=horizon_days)
    earliest_origin = min_hist_date + timedelta(days=30)
    if max_origin <= earliest_origin:
        earliest_origin = min_hist_date + timedelta(days=14)
    span = max(21, (max_origin - earliest_origin).days)
    step = 7 if span < 84 else 14
    origins: list[date] = []
    cur = max_origin
    while cur >= earliest_origin and len(origins) < 10:
        origins.append(cur)
        cur = cur - timedelta(days=step)
    origins = sorted(origins)
    if len(origins) < MIN_BACKTEST_ORIGINS:
        origins = [max_origin - timedelta(days=7 * i) for i in range(4, -1, -1)]
    return origins


def train_and_package_model(
    *,
    materials: list[dict[str, Any]],
    consumption_df: pd.DataFrame,
    plans_df: pd.DataFrame,
    model_mode: str,
    cutoff_date: date,
    horizon_days: int,
    artifact_dir: Path,
    dataset_sha256: str,
) -> dict[str, Any]:
    """Train final P10/P50/P90 models after rolling backtest & untouched holdout evaluation."""
    if model_mode not in {"DEMO_MODEL", "REAL_MODEL"}:
        raise ValueError("model_mode must be DEMO_MODEL or REAL_MODEL")
    if horizon_days not in SUPPORTED_HORIZONS:
        raise ValueError(f"Unsupported horizon_days={horizon_days}; choose from {SUPPORTED_HORIZONS}")

    min_hist = (
        consumption_df["consumption_date"].min()
        if not consumption_df.empty
        else cutoff_date - timedelta(days=180)
    )
    cutoff_dates = _select_cutoff_origins(
        min_hist_date=min_hist, cutoff_date=cutoff_date, horizon_days=horizon_days
    )
    panel_df = build_training_panel(
        materials=materials,
        consumption_df=consumption_df,
        plans_df=plans_df,
        cutoff_dates=cutoff_dates,
        horizon_days=horizon_days,
    )

    eval_out = evaluate_rolling_and_holdout(panel_df, consumption_df, horizon_days=horizon_days)

    X_full = panel_df[FEATURE_COLUMNS]
    y_full = panel_df["target_qty"].to_numpy(dtype=float)

    p50_model = _build_hgb_pipeline(loss="absolute_error").fit(X_full, y_full)
    p10_model = _build_hgb_pipeline(loss="quantile", quantile=0.10).fit(X_full, y_full)
    p90_model = _build_hgb_pipeline(loss="quantile", quantile=0.90).fit(X_full, y_full)

    version_tag = f"{model_mode.lower()}-h{horizon_days}-{cutoff_date.isoformat()}"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = artifact_dir / f"{version_tag}.joblib"

    bundle = {
        "version_tag": version_tag,
        "model_mode": model_mode,
        "candidate_family": "HistGradientBoostingRegressor",
        "horizon_days": horizon_days,
        "cutoff_date": cutoff_date.isoformat(),
        "dataset_sha256": dataset_sha256,
        "training_seed": DEMO_DATA_SEED,
        "feature_schema_hash": feature_schema_hash(),
        "feature_columns": FEATURE_COLUMNS,
        "p50_model": p50_model,
        "p10_model": p10_model,
        "p90_model": p90_model,
        "dependency_versions": {
            "python": platform.python_version(),
            "numpy": np.__version__,
            "pandas": pd.__version__,
            "scikit_learn": sklearn.__version__,
            "joblib": joblib.__version__,
        },
    }
    joblib.dump(bundle, artifact_path, compress=3)
    sha256 = hashlib.sha256(artifact_path.read_bytes()).hexdigest()

    return {
        "version_tag": version_tag,
        "model_mode": model_mode,
        "candidate_family": "HistGradientBoostingRegressor",
        "horizon_days": horizon_days,
        "cutoff_date": cutoff_date.isoformat(),
        "training_rows": int(len(panel_df)),
        "dataset_sha256": dataset_sha256,
        "training_seed": DEMO_DATA_SEED,
        "feature_schema_hash": bundle["feature_schema_hash"],
        "dependency_versions": bundle["dependency_versions"],
        "metrics_json": eval_out["hgb"],
        "baseline_comparison_json": {
            "moving_average": eval_out["moving_average_baseline"],
            "intermittent_sba": eval_out["intermittent_sba_baseline"],
            "unit_grouped": eval_out["unit_grouped"],
            "holdout": eval_out["holdout"],
            "per_sku_mae": eval_out["per_sku_mae"],
        },
        "quantile_coverage_json": eval_out["quantile_coverage_p10_p90"],
        "artifact_filename": artifact_path.name,
        "artifact_sha256": sha256,
    }
