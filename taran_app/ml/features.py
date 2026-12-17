"""Leak-free temporal feature assembly strictly anchored to forecast origin `cutoff_date`."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

FEATURE_COLUMNS: list[str] = [
    "category_code",
    "uom",
    "lead_time_days",
    "min_stock_level",
    "standard_rate",
    "cross_section_sqmm",
    "current_rating_amps",
    "cons_7d",
    "cons_14d",
    "cons_30d",
    "cons_60d",
    "cons_90d",
    "reported_days_30d",
    "days_since_last_cons",
    "planned_qty_horizon",
    "month_sin",
    "month_cos",
    "quarter",
]

CATEGORICAL_FEATURES: list[str] = ["category_code", "uom"]
NUMERIC_FEATURES: list[str] = [c for c in FEATURE_COLUMNS if c not in CATEGORICAL_FEATURES]


def feature_schema_hash() -> str:
    payload = json.dumps(
        {"features": FEATURE_COLUMNS, "categorical": CATEGORICAL_FEATURES},
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def build_feature_row(
    *,
    material: dict[str, Any],
    consumption_df: pd.DataFrame,
    plans_df: pd.DataFrame,
    cutoff_date: date,
    horizon_days: int,
) -> dict[str, Any]:
    """
    Build one leak-free feature vector strictly using events observed before `cutoff_date`
    and entered on/before `cutoff_date`, plus plans created on/before `cutoff_date`.
    """
    sku = str(material["sku_code"])
    if not consumption_df.empty:
        mask = (
            (consumption_df["sku_code"].astype(str) == sku)
            & (consumption_df["consumption_date"] < cutoff_date)
            & (consumption_df["entry_date"] <= cutoff_date)
        )
        mat_cons = consumption_df.loc[mask]
    else:
        mat_cons = consumption_df

    def _sum_window(days: int) -> float:
        if mat_cons.empty:
            return 0.0
        start = cutoff_date - timedelta(days=days)
        sub = mat_cons.loc[mat_cons["consumption_date"] >= start, "qty"]
        return float(sub.sum())

    if not mat_cons.empty:
        cons_30d_rows = mat_cons.loc[mat_cons["consumption_date"] >= cutoff_date - timedelta(days=30)]
        reported_days_30d = int(cons_30d_rows["consumption_date"].nunique()) if not cons_30d_rows.empty else 0
        last_date = mat_cons["consumption_date"].max()
        days_since_last = float((cutoff_date - last_date).days)
    else:
        reported_days_30d = 0
        days_since_last = 999.0

    if not plans_df.empty:
        plan_end = cutoff_date + timedelta(days=horizon_days)
        pmask = (
            (plans_df["sku_code"].astype(str) == sku)
            & (plans_df["plan_created_date"] <= cutoff_date)
            & (plans_df["required_by_date"] >= cutoff_date)
            & (plans_df["required_by_date"] < plan_end)
        )
        planned_qty_horizon = float(plans_df.loc[pmask, "planned_qty"].sum())
    else:
        planned_qty_horizon = 0.0

    angle = 2.0 * math.pi * (cutoff_date.month / 12.0)
    return {
        "material_id": str(material.get("id") or sku),
        "sku_code": sku,
        "cutoff_date": cutoff_date,
        "category_code": str(material.get("category_code") or "UNKNOWN"),
        "uom": str(material["uom"]),
        "lead_time_days": float(material.get("lead_time_days") or 7),
        "min_stock_level": float(material.get("min_stock_level") or 0.0),
        "standard_rate": float(material.get("standard_rate") or 0.0),
        "cross_section_sqmm": (
            float(material["cross_section_sqmm"])
            if material.get("cross_section_sqmm") is not None
            else np.nan
        ),
        "current_rating_amps": (
            float(material["current_rating_amps"])
            if material.get("current_rating_amps") is not None
            else np.nan
        ),
        "cons_7d": _sum_window(7),
        "cons_14d": _sum_window(14),
        "cons_30d": _sum_window(30),
        "cons_60d": _sum_window(60),
        "cons_90d": _sum_window(90),
        "reported_days_30d": reported_days_30d,
        "days_since_last_cons": days_since_last,
        "planned_qty_horizon": planned_qty_horizon,
        "month_sin": math.sin(angle),
        "month_cos": math.cos(angle),
        "quarter": ((cutoff_date.month - 1) // 3) + 1,
    }


def build_training_panel(
    *,
    materials: list[dict[str, Any]],
    consumption_df: pd.DataFrame,
    plans_df: pd.DataFrame,
    cutoff_dates: list[date],
    horizon_days: int = 30,
) -> pd.DataFrame:
    """Assemble supervised panel with target = actual SITE_CONSUMPTION in [cutoff, cutoff + H)."""
    rows: list[dict[str, Any]] = []
    for cutoff in sorted(cutoff_dates):
        target_end = cutoff + timedelta(days=horizon_days)
        for mat in materials:
            feat = build_feature_row(
                material=mat,
                consumption_df=consumption_df,
                plans_df=plans_df,
                cutoff_date=cutoff,
                horizon_days=horizon_days,
            )
            if not consumption_df.empty:
                ymask = (
                    (consumption_df["sku_code"].astype(str) == str(mat["sku_code"]))
                    & (consumption_df["consumption_date"] >= cutoff)
                    & (consumption_df["consumption_date"] < target_end)
                )
                target = float(consumption_df.loc[ymask, "qty"].sum())
            else:
                target = 0.0
            feat["target_qty"] = max(0.0, target)
            rows.append(feat)

    return pd.DataFrame(rows)
