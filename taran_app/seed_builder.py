"""Deterministic fictional DEMO seed generator & canonical CSV consumption exporter."""

from __future__ import annotations

import csv
import hashlib
import json
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.catalog_data import REALISTIC_DEMO_SKUS
from taran_app.config import (
    CSV_DATASET_PATH,
    DEMO_DATA_SEED,
    DEMO_REFERENCE_DATE,
    MODEL_ARTIFACTS_DIR,
    ActorContext,
    Role,
)
from taran_app.db import init_sqlite_schema, run_read, run_write_tx, verify_sqlite_integrity
from taran_app.services import finance_service, procurement_service
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import milli_to_dec, paise_to_dec, to_milli, to_paise
from taran_app.services.materials_service import ensure_categories_conn

SEED_WORKSPACE_ID = "seed-canonical-taran"

OUT_OF_STOCK_SKUS = {
    "TE-MCB-HAV-DP40",
    "TE-RCCB-LNT-63A4P",
    "TE-HT-3C240-33KV",
    "TE-GLD-COM-32DC",
}

LOW_STOCK_WH_TARGETS = {
    "TE-MCB-ABB-DP16": 18,
    "TE-MCB-ABB-DP32": 14,
    "TE-WIR-1C25-FRLS": 28,
    "TE-WIR-1C15-FRLS": 23,
    "TE-LT-4C16-CU": 85,
    "TE-LT-35C95-AL": 65,
    "TE-MOD-SCH-16ASOC": 8,
    "TE-GLD-COM-25DC": 10,
    "TE-LUG-DOW-AL50": 8,
    "TE-DB-LNT-6WTPN": 2,
}


def _make_seed_actor() -> ActorContext:
    return ActorContext.for_role(
        role=Role.ADMIN,
        workspace_id=SEED_WORKSPACE_ID,
        user_id="demo-admin-00000001",
        email="demo.admin@taran-demo.local",
        full_name="Demo Operations Admin",
    )


def _seed_master_entities(conn: Connection, actor: ActorContext) -> dict[str, Any]:
    now_iso = datetime.combine(DEMO_REFERENCE_DATE, datetime.min.time(), tzinfo=UTC).isoformat()

    # Demo user profiles inside sandbox
    for uid, name, email, role in [
        ("demo-admin-00000001", "Demo Operations Admin", "demo.admin@taran-demo.local", "ADMIN"),
        ("demo-store-00000002", "Demo Site Storekeeper", "demo.storekeeper@taran-demo.local", "STOREKEEPER"),
    ]:
        conn.execute(
            text(
                """
                INSERT OR IGNORE INTO user_profiles (id, full_name, email, role, is_active, created_at, updated_at)
                VALUES (:id, :name, :email, :role, 1, :now, :now)
                """
            ),
            {"id": uid, "name": name, "email": email, "role": role, "now": now_iso},
        )

    cat_map = ensure_categories_conn(conn)

    loc_ids: dict[str, str] = {}
    for code, name, ltype, is_def in [
        ("WH-MAIN", "Main Godown — Naroda Hub (Demo)", "WAREHOUSE", 1),
        ("WH-YARD", "Secondary Cable Yard — Sanand (Demo)", "WAREHOUSE", 0),
        ("SYS-IN-TRANSIT", "Material In-Transit Holding", "IN_TRANSIT", 0),
        ("SYS-QUARANTINE", "Damaged & Quarantined Stock", "QUARANTINE", 0),
    ]:
        lid = str(uuid4())
        conn.execute(
            text(
                """
                INSERT INTO locations (id, code, name, location_type, site_id, is_default, is_active, created_at)
                VALUES (:id, :code, :name, :lt, NULL, :def, 1, :now)
                """
            ),
            {"id": lid, "code": code, "name": name, "lt": ltype, "def": is_def, "now": now_iso},
        )
        loc_ids[code] = lid

    sku_map: dict[str, dict[str, Any]] = {}
    for spec in REALISTIC_DEMO_SKUS:
        mid = str(uuid4())
        cid = cat_map[spec["category_code"]]
        rate_paise = to_paise(spec["standard_rate"])
        min_milli = to_milli(spec["min_stock_level"])
        reord_milli = to_milli(spec["reorder_qty"])
        amps_x100 = int(round(float(spec["current_rating_amps"]) * 100)) if spec["current_rating_amps"] is not None else None
        sqmm_x100 = int(round(float(spec["cross_section_sqmm"]) * 100)) if spec["cross_section_sqmm"] is not None else None
        gst_bps = int(round(float(spec["gst_rate"]) * 100))
        arm_val = (1 if spec["armoured"] else 0) if spec["armoured"] is not None else None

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
                "id": mid,
                "cid": cid,
                "sku": spec["sku_code"],
                "name": spec["name"],
                "brand": spec["brand"],
                "uom": spec["uom"],
                "dec": 1 if spec["allow_decimal_qty"] else 0,
                "volt": spec["voltage_rating"],
                "amps": amps_x100,
                "poles": spec["poles"],
                "cores": spec["core_count"],
                "sqmm": sqmm_x100,
                "arm": arm_val,
                "hsn": spec["hsn_code"],
                "gst": gst_bps,
                "specs": json.dumps(spec["extra_specs"]),
                "minm": min_milli,
                "reom": reord_milli,
                "lead": spec["lead_time_days"],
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
            {"mid": mid, "wac": rate_paise * 100, "now": now_iso},
        )
        sku_map[spec["sku_code"]] = {
            "id": mid,
            "sku_code": spec["sku_code"],
            "name": spec["name"],
            "category_code": spec["category_code"],
            "uom": spec["uom"],
            "allow_decimal_qty": bool(spec["allow_decimal_qty"]),
            "min_milli": min_milli,
            "reord_milli": reord_milli,
            "rate_paise": rate_paise,
            "gst_bps": gst_bps,
        }

    suppliers = [
        ("SUP-WET-DEMO", "Western Electrical Traders (Demo)", "DEMO-GST-24WET01", "R. Mehta (Demo)", "+91-98000-00101", "sales.wet@demo-vendor.local", "Relief Road, Ahmedabad (Demo)", 30),
        ("SUP-ICD-DEMO", "Industrial Cable Distributors (Demo)", "DEMO-GST-24ICD02", "V. Shah (Demo)", "+91-98000-00102", "orders.icd@demo-vendor.local", "Sanand GIDC Gate 2, Ahmedabad (Demo)", 45),
        ("SUP-GSS-DEMO", "Gujarat Switchgear Supply Co. (Demo)", "DEMO-GST-24GSS03", "A. Patel (Demo)", "+91-98000-00103", "supply.gss@demo-vendor.local", "Naroda Estate, Ahmedabad (Demo)", 30),
        ("SUP-PEC-DEMO", "Prime Electrical Components (Demo)", "DEMO-GST-24PEC04", "K. Trivedi (Demo)", "+91-98000-00104", "billing.pec@demo-vendor.local", "Makarpura GIDC, Vadodara (Demo)", 30),
        ("SUP-AEC-DEMO", "Apex Earthing & Conduits (Demo)", "DEMO-GST-24AEC05", "N. Jadeja (Demo)", "+91-98000-00105", "dispatch.aec@demo-vendor.local", "Changodar Industrial Park, Gujarat (Demo)", 30),
    ]
    sup_map: dict[str, str] = {}
    for code, name, gst, cp, ph, em, addr, terms in suppliers:
        sid = str(uuid4())
        conn.execute(
            text(
                """
                INSERT INTO suppliers (
                    id, code, name, gstin, contact_person, phone, email,
                    address, payment_terms_days, is_active, is_demo_record, created_at
                )
                VALUES (:id, :code, :name, :gst, :cp, :ph, :em, :addr, :terms, 1, 1, :cat)
                """
            ),
            {
                "id": sid,
                "code": code,
                "name": name,
                "gst": gst,
                "cp": cp,
                "ph": ph,
                "em": em,
                "addr": addr,
                "terms": terms,
                "cat": now_iso,
            },
        )
        sup_map[code] = sid

    ref = DEMO_REFERENCE_DATE
    sites = [
        ("PRJ-SND-01", "Sanand Manufacturing Plant — LT Distribution Upgrade", "Sanand Auto Components (Demo Client)", "Sanand GIDC Phase II, Plot 42, Ahmedabad", "Industrial LT Distribution", "R. Prajapati (Demo)", "ACTIVE", ref - timedelta(days=235), ref + timedelta(days=75), None),
        ("PRJ-CHG-02", "Changodar Logistics Warehouse — Lighting & Power Installation", "Gujarat Freight Hub (Demo Client)", "Changodar Industrial Estate, NH-8A, Ahmedabad", "Warehouse Electrification", "K. Desai (Demo)", "ACTIVE", ref - timedelta(days=210), ref + timedelta(days=50), None),
        ("PRJ-NRD-03", "Naroda Industrial Unit — Main Panel & Cable Installation", "Shreeji Process Engg (Demo Client)", "Naroda GIDC Phase III, Shed 114, Ahmedabad", "Main Panel & Feeder Cabling", "M. Solanki (Demo)", "ACTIVE", ref - timedelta(days=180), ref + timedelta(days=40), None),
        ("PRJ-VTV-04", "Vatva Packaging Facility — Machine Power Distribution", "Narmada PolyPack (Demo Client)", "Vatva GIDC Phase IV, Plot 89, Ahmedabad", "Machine Power Sub-Distribution", "H. Chauhan (Demo)", "ON_HOLD", ref - timedelta(days=120), ref + timedelta(days=90), None),
        ("PRJ-AHD-05", "Ahmedabad Commercial Office — Electrical Fit-Out", "Westgate Business Tower (Demo Client)", "SG Highway, Prahlad Nagar, Ahmedabad", "Commercial Interior Fit-Out", "S. Dave (Demo)", "PLANNED", ref + timedelta(days=10), ref + timedelta(days=95), None),
        ("PRJ-DHL-06", "Dholera Industrial Facility — Earthing & Cable Routing", "Dholera Infra Grid (Demo Client)", "Dholera SIR Activation Zone, Gujarat", "Earthing & Sub-Main Routing", "D. Patel (Demo)", "COMPLETED", ref - timedelta(days=230), ref - timedelta(days=20), ref - timedelta(days=18)),
    ]
    site_map: dict[str, dict[str, str]] = {}
    for scode, name, client, addr, ptype, eng, st, sdate, edate, adate in sites:
        sid = str(uuid4())
        lid = str(uuid4())
        conn.execute(
            text(
                """
                INSERT INTO project_sites (
                    id, site_code, name, client_name, location_address,
                    project_type, site_engineer, status, start_date,
                    expected_end_date, actual_end_date, is_demo_record,
                    created_by, created_at, updated_at
                )
                VALUES (
                    :id, :code, :name, :client, :addr,
                    :ptype, :eng, :st, :sd, :ed, :ad, 1,
                    :cby, :cat, :uat
                )
                """
            ),
            {
                "id": sid,
                "code": scode,
                "name": name,
                "client": client,
                "addr": addr,
                "ptype": ptype,
                "eng": eng,
                "st": st,
                "sd": sdate.isoformat(),
                "ed": edate.isoformat(),
                "ad": adate.isoformat() if adate else None,
                "cby": actor.user_id,
                "cat": now_iso,
                "uat": now_iso,
            },
        )
        conn.execute(
            text(
                """
                INSERT INTO locations (id, code, name, location_type, site_id, is_default, is_active, created_at)
                VALUES (:lid, :lcode, :lname, 'SITE', :sid, 0, 1, :now)
                """
            ),
            {"lid": lid, "lcode": f"SITE-{scode}", "lname": name, "sid": sid, "now": now_iso},
        )
        site_map[scode] = {"site_id": sid, "location_id": lid, "status": st}

    return {"locations": loc_ids, "skus": sku_map, "suppliers": sup_map, "sites": site_map}


def _seed_operations(conn: Connection, master: dict[str, Any], actor: ActorContext) -> None:
    ref = DEMO_REFERENCE_DATE
    rng = random.Random(DEMO_DATA_SEED)
    loc_ids = master["locations"]
    wh_main = loc_ids["WH-MAIN"]
    wh_yard = loc_ids["WH-YARD"]
    sku_map = master["skus"]
    sup_map = master["suppliers"]
    site_map = master["sites"]

    # 1. Opening balances at ref - 245 days (ample stock to sustain 240d operational history)
    open_ts = datetime.combine(ref - timedelta(days=245), datetime.min.time(), tzinfo=UTC) + timedelta(hours=9)
    for idx, (sku, mat) in enumerate(sorted(sku_map.items())):
        if sku in OUT_OF_STOCK_SKUS:
            continue
        target_wh = wh_yard if mat["category_code"] == "HT_CABLES" else wh_main
        base_units = max(int(mat["min_milli"] // 1000) * 8, int(mat["reord_milli"] // 1000) * 6, 60)
        if mat["uom"] in {"mtr", "coil"}:
            base_units = max(base_units, 900)
        inv_service.post_opening_stock_conn(
            conn,
            idempotency_key=f"seed:open:{sku}",
            location_id=target_wh,
            material_id=mat["id"],
            qty_milli=base_units * 1000,
            unit_rate_paise=mat["rate_paise"],
            movement_at=open_ts + timedelta(minutes=idx),
            reason="Initial verified opening warehouse balance (Demo dataset)",
            actor=actor,
        )

    # 2. Purchase Orders, Goods Receipts (incl. damaged quarantine splits & partial receipt), Invoices & Payments
    po_specs = [
        ("SUP-GSS-DEMO", ref - timedelta(days=195), [("TE-MCB-SCH-SP10", 120), ("TE-MCB-ABB-DP16", 90), ("TE-MCB-ABB-DP32", 80), ("TE-RCCB-SCH-40A2P", 24)], True, ref - timedelta(days=188), True),
        ("SUP-ICD-DEMO", ref - timedelta(days=165), [("TE-LT-4C16-CU", 900), ("TE-LT-4C25-AL", 700), ("TE-WIR-1C25-FRLS", 2200), ("TE-WIR-1C15-FRLS", 2200)], True, ref - timedelta(days=156), False),
        ("SUP-WET-DEMO", ref - timedelta(days=125), [("TE-MOD-LEG-6A1W", 240), ("TE-MOD-SCH-16ASOC", 100), ("TE-CND-PVC-25H", 600), ("TE-DB-SCH-8WSPN", 16)], True, ref - timedelta(days=118), False),
        ("SUP-AEC-DEMO", ref - timedelta(days=90), [("TE-GLD-COM-25DC", 120), ("TE-LUG-DOW-AL50", 200), ("TE-ERT-GIST-25X3", 300), ("TE-TRY-PERF-300", 180)], True, ref - timedelta(days=82), True),
        ("SUP-PEC-DEMO", ref - timedelta(days=62), [("TE-CNT-SCH-18A", 36), ("TE-OLR-SCH-12_18", 24), ("TE-FER-PVC-25", 45), ("TE-CON-TAPE-BLK", 240)], True, ref - timedelta(days=54), False),
        ("SUP-ICD-DEMO", ref - timedelta(days=36), [("TE-LT-35C95-AL", 500), ("TE-WIR-1C40-FRLS", 1100), ("TE-CTL-4C25-ARM", 600)], True, ref - timedelta(days=28), False),
        ("SUP-GSS-DEMO", ref - timedelta(days=22), [("TE-MCCB-LNT-100A3P", 14), ("TE-MCCB-ABB-160A4P", 8), ("TE-ISO-SCH-63AFP", 20)], True, ref - timedelta(days=16), False),
        ("SUP-WET-DEMO", ref - timedelta(days=11), [("TE-MOD-LEG-16A1W", 200), ("TE-MOD-SCH-6ASOC", 100)], "PARTIAL", ref - timedelta(days=6), False),
        ("SUP-GSS-DEMO", ref - timedelta(days=4), [("TE-MCB-HAV-DP40", 30), ("TE-RCCB-LNT-63A4P", 12)], "SENT", None, False),
        ("SUP-ICD-DEMO", ref - timedelta(days=1), [("TE-LT-4C10-CU", 300), ("TE-LT-4C16-CU", 400)], "DRAFT", None, False),
    ]

    for idx, (sup_code, o_date, line_specs, rec_mode, rec_date, has_damage) in enumerate(po_specs, start=1):
        sup_id = sup_map[sup_code]
        po_lines = [
            {
                "material_id": sku_map[sku]["id"],
                "ordered_milli": qty * 1000,
                "unit_rate_paise": sku_map[sku]["rate_paise"],
                "gst_rate_bps": sku_map[sku]["gst_bps"],
            }
            for sku, qty in line_specs
        ]
        init_st = "DRAFT" if rec_mode == "DRAFT" else "APPROVED"
        po = procurement_service.create_purchase_order_conn(
            conn,
            supplier_id=sup_id,
            warehouse_location_id=wh_main,
            order_date=o_date,
            expected_delivery_date=o_date + timedelta(days=7),
            notes=f"Scheduled procurement batch #{idx} ({sup_code})",
            lines=po_lines,
            initial_status=init_st,
            actor=actor,
        )
        if rec_mode == "SENT":
            conn.execute(
                text("UPDATE purchase_orders SET status = 'SENT' WHERE id = :id"), {"id": po["id"]}
            )

        if rec_mode in {True, "PARTIAL"} and rec_date is not None:
            grn_lines = []
            for lidx, pol in enumerate(po["lines"]):
                om = int(pol["ordered_milli"])
                rm = (om // 2 // 1000) * 1000 if rec_mode == "PARTIAL" else om
                dm = 2000 if (has_damage and lidx == 0 and rm > 5000) else 0
                grn_lines.append(
                    {
                        "po_line_id": pol["id"],
                        "material_id": pol["material_id"],
                        "received_milli": rm,
                        "accepted_milli": rm - dm,
                        "damaged_milli": dm,
                        "rejected_milli": 0,
                        "unit_cost_paise": pol["unit_rate_paise"],
                    }
                )
            r_ts = datetime.combine(rec_date, datetime.min.time(), tzinfo=UTC) + timedelta(hours=11)
            grn_res = procurement_service.post_goods_receipt_conn(
                conn,
                idempotency_key=f"seed:grn:{idx}",
                supplier_id=sup_id,
                warehouse_location_id=wh_main,
                po_id=po["id"],
                supplier_challan_no=f"CH-DEMO-{2600 + idx}",
                received_date=rec_date,
                notes=f"Goods received against {po['po_number']}",
                lines=grn_lines,
                movement_at=r_ts,
                actor=actor,
            )
            grn_id = grn_res["item"]["id"]

            if idx <= 7:
                inv_date = o_date + timedelta(days=8)
                due_date = inv_date + timedelta(days=30 if idx != 7 else 5)
                if idx == 6:
                    inv_date = ref - timedelta(days=40)
                    due_date = ref - timedelta(days=10)
                inv = finance_service.create_invoice_conn(
                    conn,
                    supplier_id=sup_id,
                    invoice_number=f"INV-DEMO-26/{idx:03d}",
                    invoice_date=inv_date,
                    due_date=due_date,
                    po_id=po["id"],
                    goods_receipt_id=grn_id,
                    lines=[
                        {
                            "po_line_id": pol["id"],
                            "material_id": pol["material_id"],
                            "description": f"Supply against {po['po_number']}",
                            "invoiced_milli": pol["ordered_milli"],
                            "unit_rate_paise": pol["unit_rate_paise"],
                            "tax_paise": int(round(
                                (pol["ordered_milli"] / 1000.0) * pol["unit_rate_paise"] * (pol["gst_rate_bps"] / 10000.0)
                            )),
                        }
                        for pol in po["lines"]
                    ],
                    post_immediately=True,
                    actor=actor,
                )
                if idx in {1, 2, 3}:
                    finance_service.record_supplier_payment_conn(
                        conn,
                        idempotency_key=f"seed:pay:{idx}",
                        supplier_id=sup_id,
                        payment_date=inv_date + timedelta(days=10),
                        amount_paise=inv["total_paise"],
                        payment_mode="NEFT",
                        reference_no=f"UTR-DEMO-26{idx:04d}",
                        notes=f"Full settlement of {inv['invoice_number']}",
                        allocations=[{"invoice_id": inv["id"], "allocated_paise": inv["total_paise"]}],
                        actor=actor,
                    )
                elif idx == 4:
                    part_p = int(round(inv["total_paise"] * 0.55))
                    finance_service.record_supplier_payment_conn(
                        conn,
                        idempotency_key=f"seed:pay:{idx}",
                        supplier_id=sup_id,
                        payment_date=inv_date + timedelta(days=14),
                        amount_paise=part_p,
                        payment_mode="RTGS",
                        reference_no="UTR-DEMO-260004P",
                        notes="Part payment stage 1 (55%)",
                        allocations=[{"invoice_id": inv["id"], "allocated_paise": part_p}],
                        actor=actor,
                    )

    # 3. Pre-provision sites & post 240 days of authentic SITE_CONSUMPTION events
    active_site_codes = ["PRJ-SND-01", "PRJ-CHG-02", "PRJ-NRD-03", "PRJ-VTV-04"]

    # First ensure every SKU has sufficient site dispatches across days -243..0 and genuine consumption history
    high_runners = {"TE-MCB-ABB-DP16", "TE-MCB-ABB-DP32", "TE-WIR-1C25-FRLS", "TE-WIR-1C15-FRLS", "TE-LT-4C16-CU", "TE-GLD-COM-25DC", "TE-MOD-SCH-16ASOC", "TE-CND-PVC-25H", "TE-CON-TAPE-BLK", "TE-LUG-DOW-AL50"}
    zero_spares = OUT_OF_STOCK_SKUS | {"TE-HT-3C185-11KV", "TE-DB-HAV-12WTPN"}

    # Step 3a: Dispatch materials to sites upfront (day -243 and day -120) so site consumption always debits real site holdings!
    dispatch_ts_1 = datetime.combine(ref - timedelta(days=243), datetime.min.time(), tzinfo=UTC) + timedelta(hours=10)
    dispatch_ts_2 = datetime.combine(ref - timedelta(days=120), datetime.min.time(), tzinfo=UTC) + timedelta(hours=10)

    sku_list_sorted = sorted(sku_map.items())
    # Assign consumption plans across active sites cleanly
    for idx, (sku, mat) in enumerate(sku_list_sorted):
        if sku in zero_spares:
            continue
        src_wh = wh_yard if mat["category_code"] == "HT_CABLES" else wh_main
        target_site = active_site_codes[idx % len(active_site_codes)]
        target_loc = site_map[target_site]["location_id"]

        if sku in high_runners:
            per_event = 8 if mat["uom"] == "nos" else (25 if mat["uom"] == "mtr" else (20 if mat["uom"] == "coil" else 6))
            step = 10
        elif mat["uom"] in {"mtr", "coil"}:
            per_event = 15 if mat["uom"] == "mtr" else 5
            step = 15
        else:
            per_event = max(2, min(6, int(mat["min_milli"] // 1000) // 5 or 2))
            step = 20

        # Compute evenly staggered event dates across days [240 .. 1] so the final holdout
        # window always observes realistic site usage without an artificial cutoff cliff.
        offset = idx % step
        event_days = list(range(240 - offset, 0, -step))
        total_cons_units = per_event * len(event_days)
        hold_units = max(4, per_event)

        # Ensure warehouse balance can cover initial + mid dispatch (or cap gracefully cleanly)
        avail_wh_milli = int(
            conn.execute(
                text(
                    "SELECT COALESCE(qty_milli, 0) FROM stock_balances WHERE location_id = :l AND material_id = :m AND stock_condition = 'USABLE'"
                ),
                {"l": src_wh, "m": mat["id"]},
            ).scalar()
            or 0
        )
        needed_milli = (total_cons_units + hold_units) * 1000
        if needed_milli > avail_wh_milli:
            # Top up opening stock cleanly on day -244 so demo dataset has realistic history without negative balances
            extra_milli = needed_milli - avail_wh_milli + (max(10, int(mat["min_milli"] // 1000) * 2) * 1000)
            inv_service.post_opening_stock_conn(
                conn,
                idempotency_key=f"seed:open-hist:{sku}",
                location_id=src_wh,
                material_id=mat["id"],
                qty_milli=extra_milli,
                unit_rate_paise=mat["rate_paise"],
                movement_at=dispatch_ts_1 - timedelta(hours=12),
                reason="Historical opening reserve supporting 240-day project schedule",
                actor=actor,
            )

        first_half = ((total_cons_units // 2) + 5) * 1000
        second_half = (needed_milli - first_half)

        inv_service.post_transfer_conn(
            conn,
            idempotency_key=f"seed:disp1:{sku}",
            from_location_id=src_wh,
            to_location_id=target_loc,
            requires_receipt_confirmation=False,
            notes=f"Phase 1 site dispatch to {target_site}",
            lines=[{"material_id": mat["id"], "qty_milli": first_half}],
            movement_at=dispatch_ts_1 + timedelta(minutes=idx),
            actor=actor,
        )
        inv_service.post_transfer_conn(
            conn,
            idempotency_key=f"seed:disp2:{sku}",
            from_location_id=src_wh,
            to_location_id=target_loc,
            requires_receipt_confirmation=False,
            notes=f"Phase 2 site dispatch to {target_site}",
            lines=[{"material_id": mat["id"], "qty_milli": second_half}],
            movement_at=dispatch_ts_2 + timedelta(minutes=idx),
            actor=actor,
        )

        # Post deterministic historical consumption events over 240 days
        for e_i, d_ago in enumerate(event_days):
            ev_date = ref - timedelta(days=d_ago)
            # Small deterministic jitter on qty (+/- 0..2) bounded >= 1
            jitter = rng.choice([0, 0, 1]) if per_event > 3 else 0
            ev_units = max(1, per_event + (jitter if e_i % 2 == 0 else -min(1, jitter)))
            # Keep exact sum safely under dispatched amount
            rem_site_milli = int(
                conn.execute(
                    text(
                        "SELECT COALESCE(qty_milli, 0) FROM stock_balances WHERE location_id = :l AND material_id = :m AND stock_condition = 'USABLE'"
                    ),
                    {"l": target_loc, "m": mat["id"]},
                ).scalar()
                or 0
            )
            cons_m = min(ev_units * 1000, max(0, rem_site_milli - 2000))
            if cons_m <= 0:
                continue
            c_ts = datetime.combine(ev_date, datetime.min.time(), tzinfo=UTC) + timedelta(hours=16, minutes=(idx + e_i) % 55)
            inv_service.post_site_consumption_conn(
                conn,
                idempotency_key=f"seed:cons:{sku}:{d_ago}",
                site_location_id=target_loc,
                material_id=mat["id"],
                qty_milli=cons_m,
                movement_at=c_ts,
                notes=f"Verified site installation usage at {target_site}",
                actor=actor,
            )

    # 4. Special Site Flows: Completed PRJ-DHL-06 (dispatch + consume + return ALL -> 0 held stock), Return on PRJ-VTV-04, Active IN_TRANSIT to PRJ-CHG-02
    dhl_loc = site_map["PRJ-DHL-06"]["location_id"]
    inv_service.post_transfer_conn(
        conn,
        idempotency_key="seed:dhl-disp",
        from_location_id=wh_main,
        to_location_id=dhl_loc,
        requires_receipt_confirmation=False,
        notes="Dholera earthing phase dispatch",
        lines=[
            {"material_id": sku_map["TE-ERT-GIST-25X3"]["id"], "qty_milli": 50_000},
            {"material_id": sku_map["TE-CND-PVC-25H"]["id"], "qty_milli": 40_000},
        ],
        movement_at=datetime.combine(ref - timedelta(days=55), datetime.min.time(), tzinfo=UTC) + timedelta(hours=10),
        actor=actor,
    )
    inv_service.post_site_consumption_conn(
        conn,
        idempotency_key="seed:dhl-cons-1",
        site_location_id=dhl_loc,
        material_id=sku_map["TE-ERT-GIST-25X3"]["id"],
        qty_milli=45_000,
        movement_at=datetime.combine(ref - timedelta(days=28), datetime.min.time(), tzinfo=UTC) + timedelta(hours=15),
        notes="Earthing perimeter completed at Dholera",
        actor=actor,
    )
    inv_service.post_site_consumption_conn(
        conn,
        idempotency_key="seed:dhl-cons-2",
        site_location_id=dhl_loc,
        material_id=sku_map["TE-CND-PVC-25H"]["id"],
        qty_milli=40_000,
        movement_at=datetime.combine(ref - timedelta(days=25), datetime.min.time(), tzinfo=UTC) + timedelta(hours=15),
        notes="Conduit installation completed at Dholera",
        actor=actor,
    )
    inv_service.post_site_return_conn(
        conn,
        idempotency_key="seed:dhl-ret",
        site_location_id=dhl_loc,
        warehouse_location_id=wh_main,
        material_id=sku_map["TE-ERT-GIST-25X3"]["id"],
        qty_milli=5_000,
        return_condition="USABLE",
        movement_at=datetime.combine(ref - timedelta(days=19), datetime.min.time(), tzinfo=UTC) + timedelta(hours=14),
        reason="Returned unused earthing strip before Dholera site completion",
        actor=actor,
    )

    # Active IN_TRANSIT transfer to PRJ-CHG-02
    inv_service.post_transfer_conn(
        conn,
        idempotency_key="seed:chg-intransit",
        from_location_id=wh_main,
        to_location_id=site_map["PRJ-CHG-02"]["location_id"],
        requires_receipt_confirmation=True,
        notes="Scheduled bay lighting & conduit dispatch awaiting site storekeeper receipt",
        lines=[
            {"material_id": sku_map["TE-MOD-LEG-6A1W"]["id"], "qty_milli": 10_000},
            {"material_id": sku_map["TE-CND-PVC-25H"]["id"], "qty_milli": 30_000},
        ],
        movement_at=datetime.combine(ref - timedelta(days=1), datetime.min.time(), tzinfo=UTC) + timedelta(hours=14),
        actor=actor,
    )

    # 5. Calibrate exact low-stock targets in Main Godown via valid dispatch to PRJ-SND-01
    snd_loc = site_map["PRJ-SND-01"]["location_id"]
    cal_ts = datetime.combine(ref - timedelta(days=3), datetime.min.time(), tzinfo=UTC) + timedelta(hours=11)
    for idx, (sku, target_units) in enumerate(sorted(LOW_STOCK_WH_TARGETS.items())):
        mat = sku_map[sku]
        cur_wh = int(
            conn.execute(
                text(
                    "SELECT COALESCE(qty_milli, 0) FROM stock_balances WHERE location_id = :l AND material_id = :m AND stock_condition = 'USABLE'"
                ),
                {"l": wh_main, "m": mat["id"]},
            ).scalar()
            or 0
        )
        diff_milli = cur_wh - (target_units * 1000)
        if diff_milli > 0:
            inv_service.post_transfer_conn(
                conn,
                idempotency_key=f"seed:lowcal:{sku}",
                from_location_id=wh_main,
                to_location_id=snd_loc,
                requires_receipt_confirmation=False,
                notes="Site feeder requirement draw",
                lines=[{"material_id": mat["id"], "qty_milli": diff_milli}],
                movement_at=cal_ts + timedelta(minutes=idx),
                actor=actor,
            )

    # 6. Physical Reconciliation cycle count (Approved -> ledger balanced)
    rec_mat = sku_map["TE-CON-TAPE-BLK"]
    wh_tape_m = int(
        conn.execute(
            text(
                "SELECT COALESCE(qty_milli, 0) FROM stock_balances WHERE location_id = :l AND material_id = :m AND stock_condition = 'USABLE'"
            ),
            {"l": wh_main, "m": rec_mat["id"]},
        ).scalar()
        or 0
    )
    rec_id = str(uuid4())
    rec_ts = (datetime.combine(ref - timedelta(days=12), datetime.min.time(), tzinfo=UTC) + timedelta(hours=17)).isoformat()
    conn.execute(
        text(
            """
            INSERT INTO stock_reconciliations (
                id, reconciliation_no, location_id, stock_condition, status, reason, counted_by, counted_at
            )
            VALUES (:id, 'REC-DEMO-001', :lid, 'USABLE', 'SUBMITTED', 'Monthly physical cycle audit (Naroda Hub)', :cby, :cat)
            """
        ),
        {"id": rec_id, "lid": wh_main, "cby": actor.user_id, "cat": rec_ts},
    )
    phys_m = max(0, wh_tape_m - 2000) if wh_tape_m >= 5000 else wh_tape_m + 2000
    conn.execute(
        text(
            """
            INSERT INTO stock_reconciliation_lines (
                id, reconciliation_id, material_id,
                system_qty_snapshot_milli, physical_qty_milli, variance_milli, remarks
            )
            VALUES (:id, :rid, :mid, :sm, :pm, :vm, 'Cycle count verification')
            """
        ),
        {
            "id": str(uuid4()),
            "rid": rec_id,
            "mid": rec_mat["id"],
            "sm": wh_tape_m,
            "pm": phys_m,
            "vm": phys_m - wh_tape_m,
        },
    )
    # Apply physical adjustment inline inside same seed tx
    delta = phys_m - wh_tape_m
    if delta != 0:
        inv_service.adjust_balances_atomically(
            conn, [inv_service.BalanceDelta(wh_main, rec_mat["id"], "USABLE", delta)]
        )
        mtype = "ADJUSTMENT_IN" if delta > 0 else "ADJUSTMENT_OUT"
        qty_abs = abs(delta)
        wac = inv_service.get_current_wac_scaled(conn, rec_mat["id"], rec_mat["rate_paise"])
        if delta > 0:
            wac, cost_p = inv_service.update_wac_on_inflow(
                conn, material_id=rec_mat["id"], qty_milli=qty_abs, unit_cost_scaled=wac, std_rate_paise=rec_mat["rate_paise"]
            )
        else:
            wac, cost_p = inv_service.apply_wac_on_outflow(
                conn, material_id=rec_mat["id"], qty_milli=qty_abs, std_rate_paise=rec_mat["rate_paise"]
            )
        inv_service.insert_stock_movement(
            conn,
            movement_type=mtype,
            material_id=rec_mat["id"],
            from_location_id=wh_main if delta < 0 else None,
            to_location_id=wh_main if delta > 0 else None,
            stock_condition="USABLE",
            qty_milli=qty_abs,
            unit_cost_scaled=wac,
            total_cost_paise=cost_p,
            document_type="STOCK_RECONCILIATION",
            document_id=rec_id,
            document_ref="REC-DEMO-001",
            reason="Cycle count variance approved by Demo Admin",
            movement_at=datetime.combine(ref - timedelta(days=12), datetime.min.time(), tzinfo=UTC) + timedelta(hours=18),
            actor=actor,
        )
    conn.execute(
        text(
            "UPDATE stock_reconciliations SET status = 'APPROVED', approved_by = :aby, approved_at = :at WHERE id = :id"
        ),
        {"aby": actor.user_id, "at": rec_ts, "id": rec_id},
    )

    # 7. Site Material Plans (horizon demand signal without pre-deducting warehouse balances)
    plan_ts = (datetime.combine(ref - timedelta(days=2), datetime.min.time(), tzinfo=UTC)).isoformat()
    plans = [
        ("PRJ-SND-01", "TE-MCB-ABB-DP16", 40, ref + timedelta(days=14), "Sub-distribution panel expansion"),
        ("PRJ-SND-01", "TE-LT-4C16-CU", 220, ref + timedelta(days=20), "Press shop bay feeder cabling"),
        ("PRJ-CHG-02", "TE-WIR-1C25-FRLS", 60, ref + timedelta(days=18), "Bay lighting circuit pull"),
        ("PRJ-NRD-03", "TE-GLD-COM-25DC", 45, ref + timedelta(days=12), "Main MCC panel terminations"),
        ("PRJ-AHD-05", "TE-MOD-LEG-6A1W", 30, ref + timedelta(days=25), "Floor fit-out switching phase 1"),
    ]
    for scode, sku, pqty, req_dt, notes in plans:
        conn.execute(
            text(
                """
                INSERT INTO site_material_plans (
                    id, site_id, material_id, planned_milli, required_by_date,
                    notes, created_by, created_at
                )
                VALUES (:id, :sid, :mid, :pm, :rd, :notes, :cby, :cat)
                """
            ),
            {
                "id": str(uuid4()),
                "sid": site_map[scode]["site_id"],
                "mid": sku_map[sku]["id"],
                "pm": pqty * 1000,
                "rd": req_dt.isoformat(),
                "notes": notes,
                "cby": actor.user_id,
                "cat": plan_ts,
            },
        )


def register_bundled_ml_runs_conn(conn: Connection, actor: ActorContext) -> int:
    """Register trusted artifacts from model_artifacts/manifest.json into ml_model_runs if present."""
    manifest_path = MODEL_ARTIFACTS_DIR / "manifest.json"
    if not manifest_path.exists():
        return 0
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    runs = manifest.get("models", [])
    count = 0
    for run in runs:
        art_file = MODEL_ARTIFACTS_DIR / run["artifact_filename"]
        if not art_file.exists():
            continue
        actual_sha = hashlib.sha256(art_file.read_bytes()).hexdigest()
        if actual_sha != run["artifact_sha256"]:
            continue
        conn.execute(
            text(
                """
                INSERT OR REPLACE INTO ml_model_runs (
                    id, model_mode, candidate_family, version_tag, horizon_days,
                    cutoff_date, training_rows, feature_schema_hash,
                    dependency_versions_json, metrics_json, baseline_comparison_json,
                    quantile_coverage_json, artifact_storage_path, artifact_sha256,
                    is_active, trained_by, trained_at
                )
                VALUES (
                    :id, :mode, :fam, :tag, :h,
                    :cdate, :rows, :fhash,
                    :deps, :metrics, :baselines,
                    :cov, :apath, :asha,
                    1, :tby, :tat
                )
                """
            ),
            {
                "id": str(uuid4()),
                "mode": run["model_mode"],
                "fam": run["candidate_family"],
                "tag": run["version_tag"],
                "h": int(run["horizon_days"]),
                "cdate": run["cutoff_date"],
                "rows": int(run["training_rows"]),
                "fhash": run["feature_schema_hash"],
                "deps": json.dumps(run["dependency_versions"]),
                "metrics": json.dumps(run["metrics_json"]),
                "baselines": json.dumps(run["baseline_comparison_json"]),
                "cov": json.dumps(run["quantile_coverage_json"]),
                "apath": run["artifact_filename"],
                "asha": actual_sha,
                "tby": actor.user_id,
                "tat": manifest.get("generated_at", datetime.now(UTC).isoformat()),
            },
        )
        count += 1
    return count


def export_consumption_csv(db_path: Path, csv_path: Path = CSV_DATASET_PATH) -> str:
    """
    Export the authoritative consumption history (`stock_movements` where `SITE_CONSUMPTION`)
    plus scheduled site plans to `electrical_material_consumption.csv` so ML training and audit use
    the identical canonical source. Returns file SHA-256 hex digest.
    """
    def _q(conn: Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            text(
                """
                SELECT sm.movement_no AS event_id,
                       m.sku_code,
                       m.name AS material_name,
                       m.brand,
                       mc.code AS category_code,
                       m.uom,
                       m.allow_decimal_qty,
                       COALESCE(m.voltage_rating, '') AS voltage_rating,
                       m.current_rating_amps_x100,
                       COALESCE(m.poles, '') AS poles,
                       m.core_count,
                       m.cross_section_sqmm_x100,
                       m.armoured,
                       m.standard_rate_paise,
                       m.min_stock_milli,
                       m.lead_time_days,
                       COALESCE(ps.site_code, 'UNKNOWN') AS site_code,
                       substr(sm.movement_at, 1, 10) AS consumption_date,
                       substr(sm.created_at, 1, 10) AS entry_date,
                       sm.qty_milli,
                       sm.total_cost_paise
                FROM stock_movements sm
                JOIN materials m ON m.id = sm.material_id
                JOIN material_categories mc ON mc.id = m.category_id
                LEFT JOIN locations l ON l.id = sm.from_location_id
                LEFT JOIN project_sites ps ON ps.id = l.site_id
                WHERE sm.movement_type = 'SITE_CONSUMPTION'
                ORDER BY sm.movement_at ASC, m.sku_code ASC
                """
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    rows = run_read(db_path, _q)
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "event_id",
        "sku_code",
        "material_name",
        "brand",
        "category_code",
        "uom",
        "allow_decimal_qty",
        "voltage_rating",
        "current_rating_amps",
        "poles",
        "core_count",
        "cross_section_sqmm",
        "armoured",
        "standard_rate_inr",
        "min_stock_level",
        "lead_time_days",
        "site_code",
        "consumption_date",
        "entry_date",
        "qty",
        "cost_inr",
        "stockout_constrained",
        "reporting_status",
        "is_synthetic_demo",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "event_id": r["event_id"],
                    "sku_code": r["sku_code"],
                    "material_name": r["material_name"],
                    "brand": r["brand"],
                    "category_code": r["category_code"],
                    "uom": r["uom"],
                    "allow_decimal_qty": bool(r["allow_decimal_qty"]),
                    "voltage_rating": r["voltage_rating"],
                    "current_rating_amps": f"{r['current_rating_amps_x100'] / 100:.2f}" if r["current_rating_amps_x100"] else "",
                    "poles": r["poles"],
                    "core_count": r["core_count"] if r["core_count"] is not None else "",
                    "cross_section_sqmm": f"{r['cross_section_sqmm_x100'] / 100:.2f}" if r["cross_section_sqmm_x100"] else "",
                    "armoured": ("true" if r["armoured"] else "false") if r["armoured"] is not None else "",
                    "standard_rate_inr": f"{paise_to_dec(r['standard_rate_paise']):.2f}",
                    "min_stock_level": str(milli_to_dec(r["min_stock_milli"])),
                    "lead_time_days": r["lead_time_days"],
                    "site_code": r["site_code"],
                    "consumption_date": r["consumption_date"],
                    "entry_date": r["entry_date"],
                    "qty": str(milli_to_dec(r["qty_milli"])),
                    "cost_inr": f"{paise_to_dec(r['total_cost_paise']):.2f}",
                    "stockout_constrained": "false",
                    "reporting_status": "REPORTED_SITE_CONSUMPTION",
                    "is_synthetic_demo": "true",
                }
            )
    return hashlib.sha256(csv_path.read_bytes()).hexdigest()


def build_canonical_seed_database(
    target_db_path: Path, *, export_csv: bool = False, seed_forecasts: bool = True
) -> dict[str, Any]:
    """
    Create a fresh, transactionally verified golden DEMO SQLite database deterministically.
    """
    target_resolved = Path(target_db_path).resolve()
    tmp_db = target_resolved.with_suffix(".build.sqlite")
    for p in (tmp_db, Path(f"{tmp_db}-wal"), Path(f"{tmp_db}-shm")):
        if p.exists():
            p.unlink()

    init_sqlite_schema(tmp_db)
    actor = _make_seed_actor()

    def _seed_tx(conn: Connection) -> None:
        master = _seed_master_entities(conn, actor)
        _seed_operations(conn, master, actor)
        if seed_forecasts:
            register_bundled_ml_runs_conn(conn, actor)
            from taran_app.ml.predictor import generate_forecasts_conn
            from taran_app.ml.trainer import SUPPORTED_HORIZONS

            for h in SUPPORTED_HORIZONS:
                generate_forecasts_conn(
                    conn,
                    horizon_days=h,
                    forecast_origin=DEMO_REFERENCE_DATE,
                    create_recommendations=(h == 30),
                    actor=actor,
                )

    run_write_tx(tmp_db, _seed_tx)
    recon = inv_service.reconcile_ledger_totals(tmp_db)
    integ = verify_sqlite_integrity(tmp_db)
    if not recon["is_balanced"] or not integ["ok"]:
        raise RuntimeError(f"Seed DB failed verification: recon={recon}, integrity={integ}")

    target_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_db.replace(target_resolved)

    csv_sha = export_consumption_csv(target_resolved, CSV_DATASET_PATH) if export_csv else None
    return {"db_path": str(target_resolved), "reconcile": recon, "integrity": integ, "csv_sha256": csv_sha}
