"""Trusted artifact verification, multi-horizon inference & separated procurement recommendations."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import joblib
import numpy as np
import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import DEMO_REFERENCE_DATE, MODEL_ARTIFACTS_DIR, ActorContext, Permission
from taran_app.db import run_read, run_write_tx
from taran_app.ml.features import FEATURE_COLUMNS, build_feature_row, feature_schema_hash
from taran_app.ml.trainer import enforce_non_crossing
from taran_app.services.common import (
    ceil_whole_milli,
    milli_to_dec,
    paise_to_dec,
    record_audit_log,
    require_permission,
    to_milli,
)


def compute_purchasing_requirement(
    *,
    predicted_p50_milli: int,
    predicted_p90_milli: int | None,
    usable_wh_milli: int,
    open_po_milli: int,
    min_stock_milli: int,
    reorder_milli: int,
    allow_decimal_qty: bool,
) -> tuple[int, int]:
    """
    Separate purchasing logic from demand forecasting:
    - Planning scope: Main Godown / Warehouses only (damaged/site holdings excluded).
    - Buffer policy: max(min_stock_level, max(0, P90 - P50)).
    - Does NOT double-count site_material_plans (already in forecast features).
    Returns (target_buffer_milli, suggested_order_milli).
    """
    spread = max(0, int((predicted_p90_milli or predicted_p50_milli) - predicted_p50_milli))
    buffer_milli = max(int(min_stock_milli), spread)
    target_milli = int(predicted_p50_milli) + buffer_milli
    supply_milli = int(usable_wh_milli) + max(0, int(open_po_milli))
    shortfall = max(0, target_milli - supply_milli)
    if shortfall <= 0:
        return buffer_milli, 0
    order_milli = max(shortfall, int(reorder_milli)) if int(reorder_milli) > 0 else shortfall
    if not allow_decimal_qty:
        order_milli = ceil_whole_milli(order_milli)
    return buffer_milli, order_milli


def resolve_artifact_path(stored_path: str) -> Path:
    """Resolve relative artifact filenames safely inside trusted MODEL_ARTIFACTS_DIR."""
    p = Path(stored_path)
    candidate = (MODEL_ARTIFACTS_DIR / p.name).resolve()
    if candidate.parent != MODEL_ARTIFACTS_DIR.resolve():
        raise ValueError("Refused untrusted artifact path outside model_artifacts/.")
    return candidate


def load_verified_model_bundle(stored_path: str, expected_sha256: str) -> dict[str, Any] | None:
    """Verify SHA-256 integrity & compatible feature schema before deserializing joblib artifact."""
    try:
        path = resolve_artifact_path(stored_path)
    except ValueError:
        return None
    if not path.exists():
        return None
    actual_sha = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual_sha != expected_sha256:
        raise ValueError(f"ML artifact integrity verification failed for {path.name}.")
    bundle = joblib.load(path)
    if bundle.get("feature_schema_hash") != feature_schema_hash():
        return None
    return bundle


def list_model_runs(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            text("SELECT * FROM ml_model_runs ORDER BY horizon_days ASC, trained_at DESC")
        ).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["dependency_versions"] = json.loads(d.get("dependency_versions_json") or "{}")
            d["metrics"] = json.loads(d.get("metrics_json") or "{}")
            d["baseline_comparison"] = json.loads(d.get("baseline_comparison_json") or "{}")
            d["quantile_coverage"] = json.loads(d.get("quantile_coverage_json") or "null")
            out.append(d)
        return out

    return run_read(db_path, _q)


def list_latest_forecasts(db_path: Any, *, horizon_days: int = 30) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            text(
                """
                SELECT df.*, m.sku_code, m.name AS material_name, m.brand, m.uom,
                       m.allow_decimal_qty, m.min_stock_milli, m.reorder_milli,
                       COALESCE((
                           SELECT SUM(sb.qty_milli)
                           FROM stock_balances sb
                           JOIN locations l ON l.id = sb.location_id
                           WHERE sb.material_id = m.id
                             AND sb.stock_condition = 'USABLE'
                             AND l.location_type = 'WAREHOUSE'
                       ), 0) AS live_wh_milli,
                       COALESCE((
                           SELECT SUM(pol.ordered_milli - COALESCE((
                               SELECT SUM(grl.accepted_milli + grl.damaged_milli)
                               FROM goods_receipt_lines grl
                               JOIN goods_receipts gr ON gr.id = grl.grn_id
                               WHERE grl.po_line_id = pol.id AND gr.status = 'POSTED'
                           ), 0))
                           FROM purchase_order_lines pol
                           JOIN purchase_orders po ON po.id = pol.po_id
                           WHERE pol.material_id = m.id
                             AND po.status IN ('APPROVED', 'SENT', 'PARTIALLY_RECEIVED')
                       ), 0) AS live_open_po_milli
                FROM demand_forecasts df
                JOIN materials m ON m.id = df.material_id
                WHERE df.horizon_days = :h AND m.is_active = 1
                  AND df.id = (
                      SELECT d2.id FROM demand_forecasts d2
                      WHERE d2.material_id = df.material_id AND d2.horizon_days = :h
                      ORDER BY d2.generated_at DESC LIMIT 1
                  )
                ORDER BY df.predicted_p50_milli DESC, m.sku_code ASC
                """
            ),
            {"h": horizon_days},
        ).mappings().all()

        out = []
        for r in rows:
            d = dict(r)
            ctx = json.loads(d.get("metrics_context_json") or "{}")
            # Always recompute live shortage against current visitor sandbox WH stock + open POs
            live_wh = int(d["live_wh_milli"])
            live_po = max(0, int(d["live_open_po_milli"]))
            buf_m, sug_m = compute_purchasing_requirement(
                predicted_p50_milli=int(d["predicted_p50_milli"]),
                predicted_p90_milli=int(d["predicted_p90_milli"]) if d["predicted_p90_milli"] is not None else None,
                usable_wh_milli=live_wh,
                open_po_milli=live_po,
                min_stock_milli=int(d["min_stock_milli"]),
                reorder_milli=int(d["reorder_milli"]),
                allow_decimal_qty=bool(d["allow_decimal_qty"]),
            )
            ctx["usable_wh_qty"] = str(milli_to_dec(live_wh))
            ctx["open_po_qty"] = str(milli_to_dec(live_po))
            ctx["suggested_order_qty"] = str(milli_to_dec(sug_m))
            ctx["suggested_order_milli"] = sug_m
            ctx["buffer_qty"] = str(milli_to_dec(buf_m))
            d["metrics_context"] = ctx
            out.append(d)
        return out

    return run_read(db_path, _q)


def generate_forecasts_conn(
    conn: Connection,
    *,
    horizon_days: int = 30,
    forecast_origin: date | None = None,
    create_recommendations: bool = True,
    actor: ActorContext,
) -> dict[str, Any]:
    """
    Execute fast hosted inference using trusted pre-trained bundle (never retrains inside UI requests)
    or transparent RULE_FALLBACK if artifact missing/incompatible.
    """
    require_permission(actor, Permission.ML_READ)
    origin_date = forecast_origin or DEMO_REFERENCE_DATE

    active_runs = conn.execute(
        text(
            """
            SELECT * FROM ml_model_runs
            WHERE is_active = 1 AND horizon_days = :h
            ORDER BY trained_at DESC
            LIMIT 5
            """
        ),
        {"h": horizon_days},
    ).mappings().all()

    active_run: dict[str, Any] | None = None
    bundle: dict[str, Any] | None = None
    for cand in active_runs:
        try:
            loaded = load_verified_model_bundle(cand["artifact_storage_path"], cand["artifact_sha256"])
        except ValueError:
            loaded = None
        if loaded is not None and int(loaded.get("horizon_days", 0)) == horizon_days:
            active_run = dict(cand)
            bundle = loaded
            break

    mats = [
        dict(r)
        for r in conn.execute(
            text(
                """
                SELECT m.*, mc.code AS category_code,
                       COALESCE((
                           SELECT SUM(sb.qty_milli)
                           FROM stock_balances sb
                           JOIN locations l ON l.id = sb.location_id
                           WHERE sb.material_id = m.id
                             AND sb.stock_condition = 'USABLE'
                             AND l.location_type = 'WAREHOUSE'
                       ), 0) AS usable_wh_milli,
                       COALESCE((
                           SELECT SUM(pol.ordered_milli - COALESCE((
                               SELECT SUM(grl.accepted_milli + grl.damaged_milli)
                               FROM goods_receipt_lines grl
                               JOIN goods_receipts gr ON gr.id = grl.grn_id
                               WHERE grl.po_line_id = pol.id AND gr.status = 'POSTED'
                           ), 0))
                           FROM purchase_order_lines pol
                           JOIN purchase_orders po ON po.id = pol.po_id
                           WHERE pol.material_id = m.id
                             AND po.status IN ('APPROVED', 'SENT', 'PARTIALLY_RECEIVED')
                       ), 0) AS open_po_milli
                FROM materials m
                JOIN material_categories mc ON mc.id = m.category_id
                WHERE m.is_active = 1
                ORDER BY m.sku_code ASC
                """
            )
        ).mappings()
    ]
    if not mats:
        return {"forecasts": [], "recommendations_created": 0, "mode": "RULE_FALLBACK"}

    # Prepare ML-compatible material dicts (decimals for trained feature schema)
    ml_mats = []
    for m in mats:
        ml_mats.append(
            {
                "id": m["id"],
                "sku_code": m["sku_code"],
                "name": m["name"],
                "category_code": m["category_code"],
                "uom": m["uom"],
                "allow_decimal_qty": bool(m["allow_decimal_qty"]),
                "lead_time_days": m["lead_time_days"],
                "min_stock_level": float(milli_to_dec(m["min_stock_milli"])),
                "reorder_qty": float(milli_to_dec(m["reorder_milli"])),
                "standard_rate": float(paise_to_dec(m["standard_rate_paise"])),
                "cross_section_sqmm": (m["cross_section_sqmm_x100"] / 100.0) if m["cross_section_sqmm_x100"] else None,
                "current_rating_amps": (m["current_rating_amps_x100"] / 100.0) if m["current_rating_amps_x100"] else None,
                "usable_wh_milli": int(m["usable_wh_milli"]),
                "open_po_milli": max(0, int(m["open_po_milli"])),
                "min_stock_milli": int(m["min_stock_milli"]),
                "reorder_milli": int(m["reorder_milli"]),
            }
        )

    cons_rows = conn.execute(
        text(
            """
            SELECT m.sku_code, substr(sm.movement_at, 1, 10) AS consumption_date,
                   substr(sm.created_at, 1, 10) AS entry_date,
                   (sm.qty_milli / 1000.0) AS qty
            FROM stock_movements sm
            JOIN materials m ON m.id = sm.material_id
            WHERE sm.movement_type = 'SITE_CONSUMPTION'
            """
        )
    ).mappings().all()
    consumption_df = pd.DataFrame(cons_rows)
    if not consumption_df.empty:
        consumption_df["consumption_date"] = pd.to_datetime(consumption_df["consumption_date"]).dt.date
        consumption_df["entry_date"] = pd.to_datetime(consumption_df["entry_date"]).dt.date

    plan_rows = conn.execute(
        text(
            """
            SELECT m.sku_code, substr(p.created_at, 1, 10) AS plan_created_date,
                   p.required_by_date, (p.planned_milli / 1000.0) AS planned_qty
            FROM site_material_plans p
            JOIN materials m ON m.id = p.material_id
            """
        )
    ).mappings().all()
    plans_df = pd.DataFrame(plan_rows)
    if not plans_df.empty:
        plans_df["plan_created_date"] = pd.to_datetime(plans_df["plan_created_date"]).dt.date
        plans_df["required_by_date"] = pd.to_datetime(plans_df["required_by_date"]).dt.date

    feat_df = pd.DataFrame(
        [
            build_feature_row(
                material=mm,
                consumption_df=consumption_df,
                plans_df=plans_df,
                cutoff_date=origin_date,
                horizon_days=horizon_days,
            )
            for mm in ml_mats
        ]
    )

    if bundle is not None:
        X = feat_df[FEATURE_COLUMNS]
        p10, p50, p90 = enforce_non_crossing(
            bundle["p10_model"].predict(X),
            bundle["p50_model"].predict(X),
            bundle["p90_model"].predict(X),
        )
        mode = str(bundle["model_mode"])
        model_run_id = active_run["id"] if active_run else None
    else:
        p50 = np.clip(
            (feat_df["cons_30d"].to_numpy(dtype=float) / 30.0) * float(horizon_days)
            + feat_df["planned_qty_horizon"].to_numpy(dtype=float),
            0.0,
            None,
        )
        p10 = np.zeros_like(p50)
        p90 = p50 * 1.25
        mode = "RULE_FALLBACK"
        model_run_id = None

    now_iso = datetime.now(UTC).isoformat()
    rec_created = 0
    saved = []

    for idx, mm in enumerate(ml_mats):
        p50_m = to_milli(Decimal(str(round(float(p50[idx]), 3))))
        p10_m = to_milli(Decimal(str(round(float(p10[idx]), 3))))
        p90_m = to_milli(Decimal(str(round(float(p90[idx]), 3))))
        if not (p10_m <= p50_m <= p90_m):
            p10_m, p50_m, p90_m = sorted([p10_m, p50_m, p90_m])

        buf_m, sug_m = compute_purchasing_requirement(
            predicted_p50_milli=p50_m,
            predicted_p90_milli=p90_m,
            usable_wh_milli=mm["usable_wh_milli"],
            open_po_milli=mm["open_po_milli"],
            min_stock_milli=mm["min_stock_milli"],
            reorder_milli=mm["reorder_milli"],
            allow_decimal_qty=mm["allow_decimal_qty"],
        )
        cons_30d = round(float(feat_df.iloc[idx]["cons_30d"]), 3)
        cons_7d = round(float(feat_df.iloc[idx]["cons_7d"]), 3)
        planned_h = round(float(feat_df.iloc[idx]["planned_qty_horizon"]), 3)

        wh_dec = milli_to_dec(mm["usable_wh_milli"])
        po_dec = milli_to_dec(mm["open_po_milli"])
        p50_dec = milli_to_dec(p50_m)
        buf_dec = milli_to_dec(buf_m)

        if sug_m > 0:
            explanation = (
                f"{mm['name']} shows {cons_30d:g} {mm['uom']} trailing 30d site usage and "
                f"{planned_h:g} {mm['uom']} planned demand; warehouse usable ({wh_dec:g}) + "
                f"open POs ({po_dec:g}) sit below {horizon_days}d target "
                f"(P50 {p50_dec:g} + buffer {buf_dec:g})."
            )
        else:
            explanation = (
                f"Warehouse usable ({wh_dec:g} {mm['uom']}) + open POs ({po_dec:g}) "
                f"cover {horizon_days}d target (P50 {p50_dec:g} + buffer {buf_dec:g})."
            )

        ctx = {
            "usable_wh_qty": str(wh_dec),
            "open_po_qty": str(po_dec),
            "cons_30d": str(cons_30d),
            "cons_7d": str(cons_7d),
            "planned_qty_horizon": str(planned_h),
            "suggested_order_qty": str(milli_to_dec(sug_m)),
            "buffer_qty": str(buf_dec),
            "explanation": explanation,
        }
        fid = str(uuid4())
        conn.execute(
            text(
                """
                INSERT INTO demand_forecasts (
                    id, model_run_id, material_id, forecast_mode, horizon_days,
                    forecast_date, predicted_p50_milli, predicted_p10_milli,
                    predicted_p90_milli, metrics_context_json, generated_at
                )
                VALUES (
                    :id, :rid, :mid, :mode, :h,
                    :fdate, :p50, :p10, :p90, :ctx, :gat
                )
                """
            ),
            {
                "id": fid,
                "rid": model_run_id,
                "mid": mm["id"],
                "mode": mode,
                "h": horizon_days,
                "fdate": origin_date.isoformat(),
                "p50": p50_m,
                "p10": p10_m,
                "p90": p90_m,
                "ctx": json.dumps(ctx),
                "gat": now_iso,
            },
        )
        saved.append({"id": fid, "sku_code": mm["sku_code"], "predicted_p50_milli": p50_m})

        if create_recommendations and sug_m > 0:
            exists = conn.execute(
                text(
                    "SELECT 1 FROM procurement_recommendations WHERE material_id = :mid AND status = 'PENDING_REVIEW'"
                ),
                {"mid": mm["id"]},
            ).first()
            if not exists:
                conn.execute(
                    text(
                        """
                        INSERT INTO procurement_recommendations (
                            id, material_id, forecast_id, trigger_source,
                            usable_stock_snapshot_milli, outstanding_po_snapshot_milli,
                            recommended_milli, status, created_at
                        )
                        VALUES (:id, :mid, :fid, 'DEMAND_FORECAST', :wh, :po, :rec, 'PENDING_REVIEW', :cat)
                        """
                    ),
                    {
                        "id": str(uuid4()),
                        "mid": mm["id"],
                        "fid": fid,
                        "wh": mm["usable_wh_milli"],
                        "po": mm["open_po_milli"],
                        "rec": sug_m,
                        "cat": now_iso,
                    },
                )
                rec_created += 1

    record_audit_log(
        conn,
        actor=actor,
        action="DEMAND_FORECASTS_GENERATED",
        entity_type="demand_forecast",
        entity_id=f"horizon-{horizon_days}",
        reason=f"Refreshed {horizon_days}d shortage calculations & forecasts ({mode})",
        after_state={"sku_count": len(saved), "recommendations_created": rec_created, "mode": mode},
    )
    return {"forecasts": saved, "recommendations_created": rec_created, "mode": mode}


def refresh_sandbox_forecasts(
    db_path: Any,
    *,
    horizon_days: int = 30,
    create_recommendations: bool = True,
    actor: ActorContext,
) -> dict[str, Any]:
    return run_write_tx(
        db_path,
        lambda c: generate_forecasts_conn(
            c,
            horizon_days=horizon_days,
            create_recommendations=create_recommendations,
            actor=actor,
        ),
    )
