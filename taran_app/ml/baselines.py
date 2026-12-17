"""Moving-average and Croston-SBA intermittent-demand baselines for electrical SKUs."""

from __future__ import annotations

import numpy as np
import pandas as pd


def predict_moving_average_baseline(features_df: pd.DataFrame, horizon_days: int) -> np.ndarray:
    """Trailing 30-day moving average baseline scaled to `horizon_days`."""
    daily_rate = features_df["cons_30d"].to_numpy(dtype=float) / 30.0
    return np.clip(daily_rate * float(horizon_days), 0.0, None)


def croston_sba_forecast_series(
    series: np.ndarray, horizon_days: int, alpha: float = 0.25
) -> float:
    """
    Syntetos-Boylan Approximation (SBA) for intermittent electrical SKU demand.
    Separates non-zero demand size (z) and inter-demand interval (p).
    """
    if len(series) == 0 or np.all(series <= 0):
        return 0.0

    non_zero_idx = np.flatnonzero(series > 0)
    z = float(series[non_zero_idx[0]])
    p = float(non_zero_idx[0] + 1)
    prev_idx = int(non_zero_idx[0])

    for idx in non_zero_idx[1:]:
        interval = float(int(idx) - prev_idx)
        z = alpha * float(series[idx]) + (1.0 - alpha) * z
        p = alpha * interval + (1.0 - alpha) * p
        prev_idx = int(idx)

    trailing_zeros = len(series) - 1 - prev_idx
    if trailing_zeros > p:
        p = alpha * float(trailing_zeros) + (1.0 - alpha) * p

    daily_sba = (1.0 - alpha / 2.0) * (z / max(p, 1.0))
    return max(0.0, daily_sba * float(horizon_days))


def predict_intermittent_baseline(
    features_df: pd.DataFrame,
    consumption_df: pd.DataFrame,
    horizon_days: int,
) -> np.ndarray:
    """Compute per-row Croston-SBA intermittent baseline strictly up to each row's cutoff_date."""
    preds: list[float] = []
    for _, row in features_df.iterrows():
        sku = str(row["sku_code"])
        cutoff = row["cutoff_date"]
        if consumption_df.empty:
            preds.append(0.0)
            continue

        mask = (
            (consumption_df["sku_code"].astype(str) == sku)
            & (consumption_df["consumption_date"] < cutoff)
            & (consumption_df["entry_date"] <= cutoff)
        )
        sub = consumption_df.loc[mask]
        if sub.empty:
            preds.append(0.0)
            continue

        start = pd.Timestamp(cutoff) - pd.Timedelta(days=90)
        end = pd.Timestamp(cutoff) - pd.Timedelta(days=1)
        sub_dt = sub.assign(dt=pd.to_datetime(sub["consumption_date"]))
        daily = sub_dt.loc[sub_dt["dt"] >= start].groupby("dt")["qty"].sum()
        grid = pd.date_range(start, end, freq="D")
        series = daily.reindex(grid, fill_value=0.0).to_numpy(dtype=float)
        preds.append(croston_sba_forecast_series(series, horizon_days=horizon_days))

    return np.asarray(preds, dtype=float)
