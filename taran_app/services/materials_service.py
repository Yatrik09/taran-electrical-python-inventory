"""Material categories, Electrical Material Master CRUD, and SKU detail overview service."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import ALL_UOMS, DISCRETE_UOMS, ActorContext, Permission
from taran_app.db import run_read, run_write_tx
from taran_app.services.common import (
    ConflictError,
    NotFoundError,
    ValidationError,
    calc_total_cost_paise,
    milli_to_dec,
    paise_to_dec,
    record_audit_log,
    require_permission,
    to_milli,
    to_paise,
)

ELECTRICAL_CATEGORIES: list[tuple[str, str, str]] = [
    ("SWITCHGEAR", "MCBs (SP / DP / TP / TPN)", "Miniature circuit breakers across SP, DP, TP, and TPN configurations"),
    ("MCCB", "MCCBs (Moulded Case Breakers)", "Moulded case circuit breakers with adjustable thermal-magnetic and microprocessor trips"),
    ("RCCB_RCBO", "RCCBs / RCBOs / RCD Protection", "Residual current circuit breakers and overload earth-leakage protection devices"),
    ("CABLES_WIRES", "LT Power Cables (Armoured / Unarmoured)", "1.1kV XLPE and PVC insulated LT copper and aluminium power cables"),
    ("HT_CABLES", "HT Power Cables", "11kV and 33kV XLPE armoured medium/high tension distribution cables"),
    ("FLEX_WIRES", "Single & Multicore Flexible Wires", "FRLS / ZHFR copper building wires and multicore flexible cords"),
    ("CTRL_CABLES", "Control & Instrumentation Cables", "Multicore copper control cables and screened signal cables"),
    ("MODULAR_ACC", "Modular Switches & Sockets", "6A/16A/25A modular switches, sockets, indicators, and TV/data outlets"),
    ("MODULAR_BOXES", "Modular Boxes & Cover Plates", "GI concealed modular boxes, surface boxes, and front cover plates"),
    ("FAN_REGULATORS", "Fan Regulators & Dimmers", "Step-type hum-free fan regulators and dimmer modules"),
    ("PANELS_DB", "Distribution Boards & LT Panels", "SPN, TPN, VTPN distribution boards, busbar chambers, and feeder pillars"),
    ("ISOLATORS_COS", "Isolators & Changeover Switches", "Main switches, modular isolators, and on-load/manual changeover switches"),
    ("GLANDS_LUGS", "Cable Glands", "Brass single/double compression flameproof and weatherproof cable glands"),
    ("CABLE_LUGS", "Copper & Aluminium Cable Lugs", "Tubular terminal lugs, bimetallic lugs, pin terminals, and inline connectors"),
    ("FERRULES_MARKERS", "Ferrules & Cable Markers", "Printable PVC sleeve ferrules, clip-on cable markers, and phase ID sleeves"),
    ("CONDUITS_TRAYS", "Cable Trays & Accessories", "GI perforated and ladder-type cable trays, couplers, bends, and slotted channels"),
    ("PVC_GI_CONDUITS", "PVC & GI Conduits & Fittings", "Heavy-duty FRLS PVC and hot-dip GI conduits, junction boxes, bends, and saddles"),
    ("EARTHING_MISC", "Earthing Strips, Rods & Clamps", "Copper bonded rods, GI/Cu earthing strips, test links, clamps, and chemical backfill"),
    ("CONTACTORS_RELAYS", "Contactors & Overload Relays", "AC-3 power contactors, thermal overload relays, and motor starter components"),
    ("CONSUMABLES", "Electrical Installation Consumables", "FR PVC insulation tape, UV cable ties, heat-shrink sleeves, self-tapping screws, and compound"),
]


def ensure_categories_conn(conn: Connection) -> dict[str, str]:
    now_iso = datetime.now(UTC).isoformat()
    for code, name, desc in ELECTRICAL_CATEGORIES:
        conn.execute(
            text(
                """
                INSERT OR IGNORE INTO material_categories (id, code, name, description, is_active, created_at)
                VALUES (:id, :code, :name, :desc, 1, :now)
                """
            ),
            {"id": str(uuid4()), "code": code, "name": name, "desc": desc, "now": now_iso},
        )
    rows = conn.execute(text("SELECT id, code FROM material_categories WHERE is_active = 1")).mappings()
    return {r["code"]: r["id"] for r in rows}


def list_categories(db_path: Any) -> list[dict[str, Any]]:
    return run_read(
        db_path,
        lambda c: [
            dict(r)
            for r in c.execute(
                text("SELECT * FROM material_categories WHERE is_active = 1 ORDER BY name ASC")
            ).mappings()
        ],
    )


def list_materials(
    db_path: Any,
    *,
    q: str | None = None,
    category_id: str | None = None,
    brand: str | None = None,
    active_only: bool = True,
) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: dict[str, Any] = {}
        if active_only:
            clauses.append("m.is_active = 1")
        if category_id:
            clauses.append("m.category_id = :cid")
            params["cid"] = category_id
        if brand:
            clauses.append("m.brand = :brand")
            params["brand"] = brand
        if q and q.strip():
            clauses.append("(LOWER(m.sku_code) LIKE :q OR LOWER(m.name) LIKE :q OR LOWER(m.brand) LIKE :q)")
            params["q"] = f"%{q.strip().lower()}%"

        rows = conn.execute(
            text(
                f"""
                SELECT m.*, mc.code AS category_code, mc.name AS category_name,
                       COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled,
                       COALESCE((
                           SELECT SUM(sb.qty_milli)
                           FROM stock_balances sb
                           JOIN locations l ON l.id = sb.location_id
                           WHERE sb.material_id = m.id
                             AND sb.stock_condition = 'USABLE'
                             AND l.location_type = 'WAREHOUSE'
                       ), 0) AS usable_wh_milli
                FROM materials m
                JOIN material_categories mc ON mc.id = m.category_id
                LEFT JOIN material_valuation mv ON mv.material_id = m.id
                WHERE {' AND '.join(clauses)}
                ORDER BY m.sku_code ASC
                """
            ),
            params,
        ).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["extra_specs"] = json.loads(d.get("extra_specs_json") or "{}")
            out.append(d)
        return out

    return run_read(db_path, _q)


def _validate_uom_and_levels(uom: str, min_stock: Any, reorder: Any) -> tuple[bool, int, int]:
    clean_uom = uom.strip().lower()
    if clean_uom not in ALL_UOMS:
        raise ValidationError(f"Unsupported unit '{uom}'. Choose from {', '.join(sorted(ALL_UOMS))}.")
    allow_decimal = clean_uom not in DISCRETE_UOMS
    min_milli = to_milli(min_stock)
    reord_milli = to_milli(reorder)
    if min_milli < 0 or reord_milli < 0:
        raise ValidationError("Minimum stock level and reorder quantity must be non-negative.")
    if not allow_decimal and ((min_milli % 1000) != 0 or (reord_milli % 1000) != 0):
        raise ValidationError(f"Discrete unit '{clean_uom}' requires whole-number threshold quantities.")
    return allow_decimal, min_milli, reord_milli


def create_material(
    db_path: Any,
    *,
    category_id: str,
    sku_code: str,
    name: str,
    brand: str,
    uom: str,
    voltage_rating: str | None = None,
    current_rating_amps: float | None = None,
    poles: str | None = None,
    core_count: int | None = None,
    cross_section_sqmm: float | None = None,
    armoured: bool | None = None,
    hsn_code: str | None = None,
    gst_rate: float = 18.0,
    extra_specs: dict[str, Any] | None = None,
    min_stock_level: Any = 0,
    reorder_qty: Any = 0,
    lead_time_days: int = 7,
    standard_rate: Any = 0,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.MATERIALS_CREATE)
    sku = sku_code.strip().upper()
    if len(sku) < 2 or len(name.strip()) < 2 or len(brand.strip()) < 2:
        raise ValidationError("SKU code, material name, and brand must be at least 2 characters.")

    allow_dec, min_milli, reord_milli = _validate_uom_and_levels(uom, min_stock_level, reorder_qty)
    rate_paise = to_paise(standard_rate)
    if rate_paise < 0:
        raise ValidationError("Standard rate cannot be negative.")
    gst_bps = int(round(float(gst_rate) * 100))
    if gst_bps < 0 or gst_bps > 2800:
        raise ValidationError("GST rate must be between 0% and 28%.")

    amps_x100 = int(round(float(current_rating_amps) * 100)) if current_rating_amps else None
    sqmm_x100 = int(round(float(cross_section_sqmm) * 100)) if cross_section_sqmm else None

    def _tx(conn: Connection) -> dict[str, Any]:
        cat = conn.execute(
            text("SELECT id, code FROM material_categories WHERE id = :cid AND is_active = 1"),
            {"cid": category_id},
        ).mappings().first()
        if not cat:
            raise NotFoundError("Selected material category not found.")

        dup = conn.execute(
            text("SELECT 1 FROM materials WHERE UPPER(sku_code) = :sku"), {"sku": sku}
        ).first()
        if dup:
            raise ConflictError(f"SKU code '{sku}' already exists.")

        mat_id = str(uuid4())
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                """
                INSERT INTO materials (
                    id, category_id, sku_code, name, brand, uom, allow_decimal_qty,
                    voltage_rating, current_rating_amps_x100, poles, core_count,
                    cross_section_sqmm_x100, armoured, hsn_code, gst_rate_bps,
                    extra_specs_json, min_stock_milli, reorder_milli, lead_time_days,
                    standard_rate_paise, is_active, is_demo_record, created_by,
                    created_at, updated_at
                )
                VALUES (
                    :id, :cid, :sku, :name, :brand, :uom, :dec,
                    :volt, :amps, :poles, :cores,
                    :sqmm, :arm, :hsn, :gst,
                    :specs, :minm, :reom, :lead,
                    :ratep, 1, 1, :cby, :cat, :uat
                )
                """
            ),
            {
                "id": mat_id,
                "cid": category_id,
                "sku": sku,
                "name": name.strip(),
                "brand": brand.strip(),
                "uom": uom.strip().lower(),
                "dec": 1 if allow_dec else 0,
                "volt": voltage_rating.strip() if voltage_rating else None,
                "amps": amps_x100,
                "poles": poles.strip() if poles else None,
                "cores": int(core_count) if core_count else None,
                "sqmm": sqmm_x100,
                "arm": (1 if armoured else 0) if armoured is not None else None,
                "hsn": hsn_code.strip() if hsn_code else None,
                "gst": gst_bps,
                "specs": json.dumps(extra_specs or {}),
                "minm": min_milli,
                "reom": reord_milli,
                "lead": int(lead_time_days),
                "ratep": rate_paise,
                "cby": actor.user_id,
                "cat": now_iso,
                "uat": now_iso,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO material_valuation (
                    material_id, qty_total_milli, total_value_paise,
                    weighted_avg_cost_scaled, updated_at
                )
                VALUES (:mid, 0, 0, :wac, :now)
                """
            ),
            {"mid": mat_id, "wac": rate_paise * 100, "now": now_iso},
        )
        record_audit_log(
            conn,
            actor=actor,
            action="MATERIAL_CREATED",
            entity_type="material",
            entity_id=mat_id,
            document_ref=sku,
            reason="Material master SKU created",
            after_state={"sku_code": sku, "name": name.strip(), "uom": uom.strip().lower()},
        )
        row = conn.execute(text("SELECT * FROM materials WHERE id = :id"), {"id": mat_id}).mappings().first()
        return dict(row)

    return run_write_tx(db_path, _tx)


def update_material(
    db_path: Any,
    *,
    material_id: str,
    name: str,
    brand: str,
    min_stock_level: Any,
    reorder_qty: Any,
    lead_time_days: int,
    standard_rate: Any,
    voltage_rating: str | None = None,
    poles: str | None = None,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.MATERIALS_UPDATE)
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Audit reason (min 3 characters) is required when updating specifications.")

    def _tx(conn: Connection) -> dict[str, Any]:
        before = conn.execute(
            text("SELECT * FROM materials WHERE id = :id"), {"id": material_id}
        ).mappings().first()
        if not before:
            raise NotFoundError("Material not found.")

        _, min_milli, reord_milli = _validate_uom_and_levels(
            before["uom"], min_stock_level, reorder_qty
        )
        rate_paise = to_paise(standard_rate)
        if rate_paise < 0:
            raise ValidationError("Standard rate cannot be negative.")
        now_iso = datetime.now(UTC).isoformat()

        conn.execute(
            text(
                """
                UPDATE materials
                SET name = :name,
                    brand = :brand,
                    voltage_rating = :volt,
                    poles = :poles,
                    min_stock_milli = :minm,
                    reorder_milli = :reom,
                    lead_time_days = :lead,
                    standard_rate_paise = :ratep,
                    updated_at = :now
                WHERE id = :id
                """
            ),
            {
                "name": name.strip(),
                "brand": brand.strip(),
                "volt": voltage_rating.strip() if voltage_rating else before["voltage_rating"],
                "poles": poles.strip() if poles else before["poles"],
                "minm": min_milli,
                "reom": reord_milli,
                "lead": int(lead_time_days),
                "ratep": rate_paise,
                "now": now_iso,
                "id": material_id,
            },
        )
        after = dict(
            conn.execute(text("SELECT * FROM materials WHERE id = :id"), {"id": material_id})
            .mappings()
            .first()
        )
        record_audit_log(
            conn,
            actor=actor,
            action="MATERIAL_UPDATED",
            entity_type="material",
            entity_id=material_id,
            document_ref=after["sku_code"],
            reason=reason.strip(),
            before_state={
                "standard_rate": str(paise_to_dec(before["standard_rate_paise"])),
                "min_stock_level": str(milli_to_dec(before["min_stock_milli"])),
            },
            after_state={
                "standard_rate": str(paise_to_dec(after["standard_rate_paise"])),
                "min_stock_level": str(milli_to_dec(after["min_stock_milli"])),
            },
        )
        return after

    return run_write_tx(db_path, _tx)


def get_material_overview(db_path: Any, material_id: str) -> dict[str, Any]:
    """Return full spec details, location balances, valuation, recent movements & latest forecast."""
    def _q(conn: Connection) -> dict[str, Any]:
        mat_row = conn.execute(
            text(
                """
                SELECT m.*, mc.code AS category_code, mc.name AS category_name,
                       COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled,
                       COALESCE(mv.total_value_paise, 0) AS total_value_paise
                FROM materials m
                JOIN material_categories mc ON mc.id = m.category_id
                LEFT JOIN material_valuation mv ON mv.material_id = m.id
                WHERE m.id = :id
                """
            ),
            {"id": material_id},
        ).mappings().first()
        if not mat_row:
            raise NotFoundError("Material not found.")
        mat = dict(mat_row)
        mat["extra_specs"] = json.loads(mat.get("extra_specs_json") or "{}")

        balances = []
        for r in conn.execute(
            text(
                """
                SELECT sb.location_id, sb.stock_condition, sb.qty_milli,
                       l.code AS location_code, l.name AS location_name, l.location_type
                FROM stock_balances sb
                JOIN locations l ON l.id = sb.location_id
                WHERE sb.material_id = :id AND sb.qty_milli > 0
                ORDER BY l.location_type ASC, l.name ASC
                """
            ),
            {"id": material_id},
        ).mappings():
            b = dict(r)
            b["value_paise"] = (
                calc_total_cost_paise(b["qty_milli"], mat["wac_scaled"])
                if b["stock_condition"] == "USABLE"
                else 0
            )
            balances.append(b)

        movements = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT sm.*, fl.name AS from_location_name, tl.name AS to_location_name
                    FROM stock_movements sm
                    LEFT JOIN locations fl ON fl.id = sm.from_location_id
                    LEFT JOIN locations tl ON tl.id = sm.to_location_id
                    WHERE sm.material_id = :id
                    ORDER BY sm.movement_at DESC, sm.created_at DESC
                    LIMIT 15
                    """
                ),
                {"id": material_id},
            ).mappings()
        ]

        latest_forecast = conn.execute(
            text(
                """
                SELECT df.*, mr.version_tag
                FROM demand_forecasts df
                LEFT JOIN ml_model_runs mr ON mr.id = df.model_run_id
                WHERE df.material_id = :id
                ORDER BY CASE WHEN df.horizon_days = 30 THEN 0 ELSE 1 END, df.generated_at DESC
                LIMIT 1
                """
            ),
            {"id": material_id},
        ).mappings().first()

        return {
            "material": mat,
            "balances": balances,
            "recent_movements": movements,
            "latest_forecast": dict(latest_forecast) if latest_forecast else None,
        }

    return run_read(db_path, _q)
