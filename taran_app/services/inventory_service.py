"""Authoritative inventory, ledger, transfer, consumption, return, quarantine, and reconciliation services."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import ActorContext, Permission
from taran_app.db import run_read, run_write_tx
from taran_app.services.common import (
    ConflictError,
    NotFoundError,
    ValidationError,
    calc_total_cost_paise,
    format_qty_str,
    generate_doc_no,
    milli_to_dec,
    record_audit_log,
    require_permission,
    run_idempotent,
)


@dataclass(frozen=True)
class BalanceDelta:
    location_id: str
    material_id: str
    stock_condition: str  # "USABLE" | "DAMAGED"
    delta_milli: int


def merge_and_sort_deltas(deltas: list[BalanceDelta]) -> list[BalanceDelta]:
    """Consolidate duplicate balance keys and sort lexicographically."""
    grouped: dict[tuple[str, str, str], int] = defaultdict(int)
    for d in deltas:
        grouped[(str(d.location_id), str(d.material_id), d.stock_condition)] += int(d.delta_milli)

    return [
        BalanceDelta(location_id=k[0], material_id=k[1], stock_condition=k[2], delta_milli=grouped[k])
        for k in sorted(grouped.keys())
        if grouped[k] != 0
    ]


def validate_material_and_qty(conn: Connection, material_id: str, qty_milli: int) -> dict[str, Any]:
    mat = conn.execute(
        text(
            """
            SELECT id, sku_code, name, uom, allow_decimal_qty,
                   standard_rate_paise, min_stock_milli, reorder_milli, is_active
            FROM materials WHERE id = :mid
            """
        ),
        {"mid": str(material_id)},
    ).mappings().first()
    if not mat:
        raise NotFoundError("Material not found.")
    if not mat["is_active"]:
        raise ValidationError(f"Material {mat['sku_code']} is inactive.")
    if qty_milli <= 0:
        raise ValidationError("Quantity must be greater than zero.")
    if not mat["allow_decimal_qty"] and (qty_milli % 1000) != 0:
        raise ValidationError(
            f"Material {mat['sku_code']} ({mat['uom']}) requires whole-number quantities."
        )
    return dict(mat)


def get_location_by_id(conn: Connection, location_id: str) -> dict[str, Any]:
    loc = conn.execute(
        text(
            """
            SELECT id, code, name, location_type, site_id, is_active
            FROM locations WHERE id = :lid
            """
        ),
        {"lid": str(location_id)},
    ).mappings().first()
    if not loc:
        raise NotFoundError("Location not found.")
    if not loc["is_active"]:
        raise ValidationError(f"Location '{loc['name']}' is inactive.")
    return dict(loc)


def get_system_location(conn: Connection, location_type: str) -> dict[str, Any]:
    loc = conn.execute(
        text(
            """
            SELECT id, code, name, location_type
            FROM locations
            WHERE location_type = :lt AND is_active = 1
            ORDER BY is_default DESC, created_at ASC
            LIMIT 1
            """
        ),
        {"lt": location_type},
    ).mappings().first()
    if not loc:
        raise RuntimeError(f"Required system location ({location_type}) is missing.")
    return dict(loc)


def adjust_balances_atomically(
    conn: Connection, deltas: list[BalanceDelta]
) -> dict[tuple[str, str, str], int]:
    """
    Create missing balance rows safely, enforce non-negative invariant with explicit SQLite
    guarded updates inside BEGIN IMMEDIATE, and return updated balances in milli-units.
    """
    ordered = merge_and_sort_deltas(deltas)
    now_iso = datetime.now(UTC).isoformat()
    updated: dict[tuple[str, str, str], int] = {}

    for d in ordered:
        conn.execute(
            text(
                """
                INSERT OR IGNORE INTO stock_balances (
                    id, location_id, material_id, stock_condition, qty_milli, updated_at
                )
                VALUES (:id, :lid, :mid, :cond, 0, :now)
                """
            ),
            {
                "id": str(uuid4()),
                "lid": d.location_id,
                "mid": d.material_id,
                "cond": d.stock_condition,
                "now": now_iso,
            },
        )
        row = conn.execute(
            text(
                """
                SELECT id, qty_milli FROM stock_balances
                WHERE location_id = :lid AND material_id = :mid AND stock_condition = :cond
                """
            ),
            {"lid": d.location_id, "mid": d.material_id, "cond": d.stock_condition},
        ).mappings().first()
        current_milli = int(row["qty_milli"])
        next_milli = current_milli + d.delta_milli
        if next_milli < 0:
            loc_row = conn.execute(
                text("SELECT name FROM locations WHERE id = :lid"), {"lid": d.location_id}
            ).mappings().first()
            mat_row = conn.execute(
                text("SELECT sku_code, uom, allow_decimal_qty FROM materials WHERE id = :mid"),
                {"mid": d.material_id},
            ).mappings().first()
            loc_label = loc_row["name"] if loc_row else d.location_id
            uom = mat_row["uom"] if mat_row else ""
            allow_dec = bool(mat_row["allow_decimal_qty"]) if mat_row else True
            sku_label = f" for {mat_row['sku_code']}" if mat_row else ""
            cond_label = "damaged quarantine " if d.stock_condition == "DAMAGED" else ""
            avail_str = format_qty_str(current_milli, uom, allow_dec).strip()
            req_str = format_qty_str(-d.delta_milli, uom, allow_dec).strip()
            raise ConflictError(
                f"Only {avail_str} {cond_label}available in {loc_label}{sku_label}. "
                f"Requested quantity: {req_str}."
            )

        res = conn.execute(
            text(
                """
                UPDATE stock_balances
                SET qty_milli = qty_milli + :delta, updated_at = :now
                WHERE id = :bid AND (qty_milli + :delta) >= 0
                """
            ),
            {"delta": d.delta_milli, "now": now_iso, "bid": row["id"]},
        )
        if res.rowcount != 1:
            raise ConflictError("Concurrent stock update conflict; please retry.")
        updated[(d.location_id, d.material_id, d.stock_condition)] = next_milli

    return updated


def _init_valuation_row(conn: Connection, material_id: str, std_rate_paise: int) -> dict[str, Any]:
    std_scaled = int(std_rate_paise) * 100  # 1 paise = 100 * 1e-4 INR
    now_iso = datetime.now(UTC).isoformat()
    conn.execute(
        text(
            """
            INSERT OR IGNORE INTO material_valuation (
                material_id, qty_total_milli, total_value_paise,
                weighted_avg_cost_scaled, updated_at
            )
            VALUES (:mid, 0, 0, :wac, :now)
            """
        ),
        {"mid": material_id, "wac": std_scaled, "now": now_iso},
    )
    row = conn.execute(
        text("SELECT * FROM material_valuation WHERE material_id = :mid"),
        {"mid": material_id},
    ).mappings().first()
    return dict(row)


def _compute_wac_scaled(total_value_paise: int, qty_total_milli: int, fallback_scaled: int) -> int:
    if qty_total_milli <= 0:
        return fallback_scaled
    wac_dec = (Decimal(total_value_paise) * Decimal(100_000)) / Decimal(qty_total_milli)
    return int(wac_dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def update_wac_on_inflow(
    conn: Connection,
    *,
    material_id: str,
    qty_milli: int,
    unit_cost_scaled: int,
    std_rate_paise: int,
) -> tuple[int, int]:
    """Update Weighted Average Cost (WAC) on USABLE inflow; return (new_wac_scaled, inflow_paise)."""
    val = _init_valuation_row(conn, material_id, std_rate_paise)
    inflow_paise = calc_total_cost_paise(qty_milli, unit_cost_scaled)
    new_qty = int(val["qty_total_milli"]) + qty_milli
    new_val_paise = int(val["total_value_paise"]) + inflow_paise
    new_wac = _compute_wac_scaled(new_val_paise, new_qty, std_rate_paise * 100)
    conn.execute(
        text(
            """
            UPDATE material_valuation
            SET qty_total_milli = :q, total_value_paise = :v,
                weighted_avg_cost_scaled = :w, updated_at = :now
            WHERE material_id = :mid
            """
        ),
        {
            "q": new_qty,
            "v": new_val_paise,
            "w": new_wac,
            "now": datetime.now(UTC).isoformat(),
            "mid": material_id,
        },
    )
    return new_wac, inflow_paise


def apply_wac_on_outflow(
    conn: Connection,
    *,
    material_id: str,
    qty_milli: int,
    std_rate_paise: int,
) -> tuple[int, int]:
    """
    Decrement usable valuation pool at current WAC.
    When consuming/removing all remaining quantity, absorbs any sub-paise rounding residual
    so total_value_paise reaches exact 0.
    Returns (wac_scaled, deducted_paise).
    """
    val = _init_valuation_row(conn, material_id, std_rate_paise)
    cur_qty = int(val["qty_total_milli"])
    cur_val = int(val["total_value_paise"])
    wac_scaled = int(val["weighted_avg_cost_scaled"])

    if cur_qty <= qty_milli:
        deducted_paise = cur_val
        next_qty = 0
        next_val = 0
    else:
        deducted_paise = min(cur_val, calc_total_cost_paise(qty_milli, wac_scaled))
        next_qty = cur_qty - qty_milli
        next_val = cur_val - deducted_paise

    conn.execute(
        text(
            """
            UPDATE material_valuation
            SET qty_total_milli = :q, total_value_paise = :v, updated_at = :now
            WHERE material_id = :mid
            """
        ),
        {
            "q": next_qty,
            "v": next_val,
            "now": datetime.now(UTC).isoformat(),
            "mid": material_id,
        },
    )
    return wac_scaled, deducted_paise


def get_current_wac_scaled(conn: Connection, material_id: str, std_rate_paise: int) -> int:
    val = _init_valuation_row(conn, material_id, std_rate_paise)
    return int(val["weighted_avg_cost_scaled"])


def insert_stock_movement(
    conn: Connection,
    *,
    movement_type: str,
    material_id: str,
    from_location_id: str | None,
    to_location_id: str | None,
    stock_condition: str,
    qty_milli: int,
    unit_cost_scaled: int,
    total_cost_paise: int | None = None,
    document_type: str,
    document_id: str,
    document_ref: str,
    reason: str | None,
    movement_at: datetime,
    actor: ActorContext,
    reversal_of_movement_id: str | None = None,
) -> dict[str, Any]:
    mov_id = str(uuid4())
    mov_no = generate_doc_no("MOV", movement_at)
    cost_paise = (
        int(total_cost_paise)
        if total_cost_paise is not None
        else calc_total_cost_paise(qty_milli, unit_cost_scaled)
    )
    created_iso = datetime.now(UTC).isoformat()
    conn.execute(
        text(
            """
            INSERT INTO stock_movements (
                id, movement_no, movement_type, material_id, from_location_id, to_location_id,
                stock_condition, qty_milli, unit_cost_scaled, total_cost_paise,
                document_type, document_id, document_ref, reversal_of_movement_id,
                reason, movement_at, created_by, created_at
            )
            VALUES (
                :id, :mno, :mtype, :mid, :fid, :tid,
                :cond, :qm, :ucs, :tcp,
                :dtype, :did, :dref, :rev_id,
                :reason, :mat, :cby, :cat
            )
            """
        ),
        {
            "id": mov_id,
            "mno": mov_no,
            "mtype": movement_type,
            "mid": material_id,
            "fid": from_location_id,
            "tid": to_location_id,
            "cond": stock_condition,
            "qm": qty_milli,
            "ucs": unit_cost_scaled,
            "tcp": cost_paise,
            "dtype": document_type,
            "did": document_id,
            "dref": document_ref,
            "rev_id": reversal_of_movement_id,
            "reason": reason,
            "mat": movement_at.isoformat(),
            "cby": actor.user_id,
            "cat": created_iso,
        },
    )
    row = conn.execute(
        text("SELECT * FROM stock_movements WHERE id = :id"), {"id": mov_id}
    ).mappings().first()
    return dict(row)


def post_opening_stock_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    location_id: str,
    material_id: str,
    qty_milli: int,
    unit_rate_paise: int | None,
    movement_at: datetime,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Audit reason (min 3 characters) is required for opening stock.")

    payload = {
        "location_id": location_id,
        "material_id": material_id,
        "qty_milli": qty_milli,
        "unit_rate_paise": unit_rate_paise,
        "reason": reason.strip(),
    }

    def _op() -> dict[str, Any]:
        loc = get_location_by_id(conn, location_id)
        if loc["location_type"] not in {"WAREHOUSE", "SITE"}:
            raise ValidationError("Opening stock can only be posted to WAREHOUSE or SITE locations.")
        mat = validate_material_and_qty(conn, material_id, qty_milli)
        rate_p = int(unit_rate_paise if unit_rate_paise is not None else mat["standard_rate_paise"])
        if rate_p < 0:
            raise ValidationError("Unit rate cannot be negative.")
        unit_scaled = rate_p * 100

        adjust_balances_atomically(
            conn, [BalanceDelta(location_id, material_id, "USABLE", qty_milli)]
        )
        _, inflow_paise = update_wac_on_inflow(
            conn,
            material_id=material_id,
            qty_milli=qty_milli,
            unit_cost_scaled=unit_scaled,
            std_rate_paise=int(mat["standard_rate_paise"]),
        )
        doc_id = str(uuid4())
        doc_ref = generate_doc_no("OPN", movement_at)
        mov = insert_stock_movement(
            conn,
            movement_type="OPENING_BALANCE",
            material_id=material_id,
            from_location_id=None,
            to_location_id=location_id,
            stock_condition="USABLE",
            qty_milli=qty_milli,
            unit_cost_scaled=unit_scaled,
            total_cost_paise=inflow_paise,
            document_type="OPENING_BALANCE",
            document_id=doc_id,
            document_ref=doc_ref,
            reason=reason.strip(),
            movement_at=movement_at,
            actor=actor,
        )
        record_audit_log(
            conn,
            actor=actor,
            action="OPENING_STOCK_POSTED",
            entity_type="stock_movement",
            entity_id=mov["id"],
            document_ref=doc_ref,
            reason=reason.strip(),
            after_state={
                "sku": mat["sku_code"],
                "qty": str(milli_to_dec(qty_milli)),
                "location": loc["code"],
            },
            ts=movement_at,
        )
        return {"movement": mov}

    res, replayed = run_idempotent(
        conn,
        scope="inventory:opening",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def post_opening_stock(
    db_path: Any,
    *,
    idempotency_key: str,
    location_id: str,
    material_id: str,
    qty_milli: int,
    unit_rate_paise: int | None,
    movement_at: datetime | None,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    return run_write_tx(
        db_path,
        lambda c: post_opening_stock_conn(
            c,
            idempotency_key=idempotency_key,
            location_id=location_id,
            material_id=material_id,
            qty_milli=qty_milli,
            unit_rate_paise=unit_rate_paise,
            movement_at=ts,
            reason=reason,
            actor=actor,
        ),
    )


def post_transfer_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    from_location_id: str,
    to_location_id: str,
    requires_receipt_confirmation: bool,
    notes: str | None,
    lines: list[dict[str, Any]],
    movement_at: datetime,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if from_location_id == to_location_id:
        raise ValidationError("Source and destination locations must be different.")
    if not lines:
        raise ValidationError("At least one transfer line is required.")

    payload = {
        "from_location_id": from_location_id,
        "to_location_id": to_location_id,
        "requires_receipt_confirmation": bool(requires_receipt_confirmation),
        "lines": [
            {"material_id": str(ln["material_id"]), "qty_milli": int(ln["qty_milli"])}
            for ln in lines
        ],
    }

    def _op() -> dict[str, Any]:
        src = get_location_by_id(conn, from_location_id)
        dst = get_location_by_id(conn, to_location_id)
        if src["location_type"] not in {"WAREHOUSE", "SITE"} or dst["location_type"] not in {
            "WAREHOUSE",
            "SITE",
        }:
            raise ValidationError("Transfers are supported only between WAREHOUSE and SITE locations.")

        trf_id = str(uuid4())
        trf_no = generate_doc_no("TRF", movement_at)
        status_val = "IN_TRANSIT" if requires_receipt_confirmation else "RECEIVED"
        now_iso = movement_at.isoformat()
        conn.execute(
            text(
                """
                INSERT INTO stock_transfers (
                    id, transfer_no, from_location_id, to_location_id, status,
                    requires_receipt_confirmation, dispatched_at, received_at,
                    notes, created_by, created_at
                )
                VALUES (
                    :id, :tno, :fid, :tid, :st, :req_rec,
                    :disp, :rec, :notes, :cby, :cat
                )
                """
            ),
            {
                "id": trf_id,
                "tno": trf_no,
                "fid": from_location_id,
                "tid": to_location_id,
                "st": status_val,
                "req_rec": 1 if requires_receipt_confirmation else 0,
                "disp": now_iso,
                "rec": None if requires_receipt_confirmation else now_iso,
                "notes": notes,
                "cby": actor.user_id,
                "cat": now_iso,
            },
        )
        transit_loc = (
            get_system_location(conn, "IN_TRANSIT") if requires_receipt_confirmation else None
        )
        credit_loc_id = transit_loc["id"] if transit_loc else to_location_id
        mov_type = "TRANSFER_OUT" if requires_receipt_confirmation else "DIRECT_TRANSFER"

        deltas: list[BalanceDelta] = []
        validated_lines: list[tuple[dict[str, Any], int]] = []
        for ln in lines:
            qm = int(ln["qty_milli"])
            mat = validate_material_and_qty(conn, str(ln["material_id"]), qm)
            validated_lines.append((mat, qm))
            deltas.append(BalanceDelta(from_location_id, mat["id"], "USABLE", -qm))
            deltas.append(BalanceDelta(credit_loc_id, mat["id"], "USABLE", qm))

        adjust_balances_atomically(conn, deltas)

        movements: list[dict[str, Any]] = []
        for mat, qm in validated_lines:
            wac = get_current_wac_scaled(conn, mat["id"], int(mat["standard_rate_paise"]))
            conn.execute(
                text(
                    """
                    INSERT INTO stock_transfer_lines (
                        id, transfer_id, material_id, qty_dispatched_milli,
                        qty_received_usable_milli, qty_received_damaged_milli
                    )
                    VALUES (:id, :tid, :mid, :qd, :qu, 0)
                    """
                ),
                {
                    "id": str(uuid4()),
                    "tid": trf_id,
                    "mid": mat["id"],
                    "qd": qm,
                    "qu": 0 if requires_receipt_confirmation else qm,
                },
            )
            movements.append(
                insert_stock_movement(
                    conn,
                    movement_type=mov_type,
                    material_id=mat["id"],
                    from_location_id=from_location_id,
                    to_location_id=credit_loc_id,
                    stock_condition="USABLE",
                    qty_milli=qm,
                    unit_cost_scaled=wac,
                    document_type="STOCK_TRANSFER",
                    document_id=trf_id,
                    document_ref=trf_no,
                    reason=notes or f"Transfer {src['code']} -> {dst['code']}",
                    movement_at=movement_at,
                    actor=actor,
                )
            )

        record_audit_log(
            conn,
            actor=actor,
            action="STOCK_TRANSFER_POSTED",
            entity_type="stock_transfer",
            entity_id=trf_id,
            document_ref=trf_no,
            reason=notes or f"Transfer to {dst['code']}",
            after_state={"status": status_val, "line_count": len(validated_lines)},
            ts=movement_at,
        )
        trf_row = conn.execute(
            text("SELECT * FROM stock_transfers WHERE id = :id"), {"id": trf_id}
        ).mappings().first()
        return {"transfer": dict(trf_row), "movements": movements}

    res, replayed = run_idempotent(
        conn,
        scope="inventory:transfer",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def post_transfer(
    db_path: Any,
    *,
    idempotency_key: str,
    from_location_id: str,
    to_location_id: str,
    requires_receipt_confirmation: bool,
    notes: str | None,
    lines: list[dict[str, Any]],
    movement_at: datetime | None,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    return run_write_tx(
        db_path,
        lambda c: post_transfer_conn(
            c,
            idempotency_key=idempotency_key,
            from_location_id=from_location_id,
            to_location_id=to_location_id,
            requires_receipt_confirmation=requires_receipt_confirmation,
            notes=notes,
            lines=lines,
            movement_at=ts,
            actor=actor,
        ),
    )


def confirm_transfer_receipt_conn(
    conn: Connection,
    *,
    transfer_id: str,
    idempotency_key: str,
    notes: str | None,
    lines: list[dict[str, Any]],
    movement_at: datetime,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    payload = {
        "transfer_id": transfer_id,
        "lines": [
            {
                "transfer_line_id": str(ln["transfer_line_id"]),
                "qty_received_usable_milli": int(ln["qty_received_usable_milli"]),
                "qty_received_damaged_milli": int(ln["qty_received_damaged_milli"]),
            }
            for ln in lines
        ],
    }

    def _op() -> dict[str, Any]:
        trf = conn.execute(
            text("SELECT * FROM stock_transfers WHERE id = :id"), {"id": transfer_id}
        ).mappings().first()
        if not trf:
            raise NotFoundError("Transfer not found.")
        if trf["status"] != "IN_TRANSIT":
            raise ConflictError(
                f"Transfer is {trf['status']}; only IN_TRANSIT transfers can be confirmed."
            )

        transit_id = get_system_location(conn, "IN_TRANSIT")["id"]
        quarantine_id = get_system_location(conn, "QUARANTINE")["id"]
        dest_id = trf["to_location_id"]

        db_lines = {
            r["id"]: dict(r)
            for r in conn.execute(
                text("SELECT * FROM stock_transfer_lines WHERE transfer_id = :tid"),
                {"tid": transfer_id},
            ).mappings()
        }
        if len(lines) != len(db_lines):
            raise ValidationError("All transfer lines must be accounted for on receipt.")

        deltas: list[BalanceDelta] = []
        specs: list[tuple[str, int, int, int]] = []
        for entry in lines:
            lid = str(entry["transfer_line_id"])
            if lid not in db_lines:
                raise ValidationError("Invalid transfer_line_id.")
            dbl = db_lines[lid]
            dispatched = int(dbl["qty_dispatched_milli"])
            usable = int(entry["qty_received_usable_milli"])
            damaged = int(entry["qty_received_damaged_milli"])
            if usable < 0 or damaged < 0 or (usable + damaged) != dispatched:
                raise ValidationError(
                    "Usable + damaged received quantity must equal dispatched quantity."
                )
            mid = dbl["material_id"]
            if usable > 0:
                validate_material_and_qty(conn, mid, usable)
                deltas.append(BalanceDelta(dest_id, mid, "USABLE", usable))
            if damaged > 0:
                validate_material_and_qty(conn, mid, damaged)
                deltas.append(BalanceDelta(quarantine_id, mid, "DAMAGED", damaged))
            deltas.append(BalanceDelta(transit_id, mid, "USABLE", -dispatched))
            conn.execute(
                text(
                    """
                    UPDATE stock_transfer_lines
                    SET qty_received_usable_milli = :qu, qty_received_damaged_milli = :qd
                    WHERE id = :lid
                    """
                ),
                {"qu": usable, "qd": damaged, "lid": lid},
            )
            specs.append((mid, dispatched, usable, damaged))

        adjust_balances_atomically(conn, deltas)
        now_iso = movement_at.isoformat()
        conn.execute(
            text("UPDATE stock_transfers SET status = 'RECEIVED', received_at = :rat WHERE id = :id"),
            {"rat": now_iso, "id": transfer_id},
        )

        movements: list[dict[str, Any]] = []
        for mid, _disp, usable, damaged in specs:
            std_rate = int(
                conn.execute(
                    text("SELECT standard_rate_paise FROM materials WHERE id = :mid"), {"mid": mid}
                ).scalar()
            )
            wac = get_current_wac_scaled(conn, mid, std_rate)
            if usable > 0:
                movements.append(
                    insert_stock_movement(
                        conn,
                        movement_type="TRANSFER_IN",
                        material_id=mid,
                        from_location_id=transit_id,
                        to_location_id=dest_id,
                        stock_condition="USABLE",
                        qty_milli=usable,
                        unit_cost_scaled=wac,
                        document_type="STOCK_TRANSFER_RECEIPT",
                        document_id=transfer_id,
                        document_ref=trf["transfer_no"],
                        reason=notes or "Transfer receipt confirmed (usable)",
                        movement_at=movement_at,
                        actor=actor,
                    )
                )
            if damaged > 0:
                wac_dmg, dmg_paise = apply_wac_on_outflow(
                    conn, material_id=mid, qty_milli=damaged, std_rate_paise=std_rate
                )
                movements.append(
                    insert_stock_movement(
                        conn,
                        movement_type="DAMAGE_MARKED",
                        material_id=mid,
                        from_location_id=transit_id,
                        to_location_id=quarantine_id,
                        stock_condition="DAMAGED",
                        qty_milli=damaged,
                        unit_cost_scaled=wac_dmg,
                        total_cost_paise=dmg_paise,
                        document_type="STOCK_TRANSFER_RECEIPT",
                        document_id=transfer_id,
                        document_ref=trf["transfer_no"],
                        reason=notes or "Damaged in transit",
                        movement_at=movement_at,
                        actor=actor,
                    )
                )

        record_audit_log(
            conn,
            actor=actor,
            action="STOCK_TRANSFER_RECEIVED",
            entity_type="stock_transfer",
            entity_id=transfer_id,
            document_ref=trf["transfer_no"],
            reason=notes or "Transfer receipt confirmed",
            after_state={"status": "RECEIVED"},
            ts=movement_at,
        )
        updated = dict(
            conn.execute(
                text("SELECT * FROM stock_transfers WHERE id = :id"), {"id": transfer_id}
            ).mappings().first()
        )
        return {"transfer": updated, "movements": movements}

    res, replayed = run_idempotent(
        conn,
        scope="inventory:transfer_confirm",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def confirm_transfer_receipt(
    db_path: Any,
    *,
    transfer_id: str,
    idempotency_key: str,
    notes: str | None,
    lines: list[dict[str, Any]],
    movement_at: datetime | None,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    return run_write_tx(
        db_path,
        lambda c: confirm_transfer_receipt_conn(
            c,
            transfer_id=transfer_id,
            idempotency_key=idempotency_key,
            notes=notes,
            lines=lines,
            movement_at=ts,
            actor=actor,
        ),
    )


def post_site_consumption_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    site_location_id: str,
    material_id: str,
    qty_milli: int,
    movement_at: datetime,
    notes: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if not notes or len(notes.strip()) < 3:
        raise ValidationError("Consumption notes (min 3 characters) are required.")
    payload = {
        "site_location_id": site_location_id,
        "material_id": material_id,
        "qty_milli": qty_milli,
        "notes": notes.strip(),
    }

    def _op() -> dict[str, Any]:
        loc = get_location_by_id(conn, site_location_id)
        if loc["location_type"] != "SITE":
            raise ValidationError("Site consumption must be posted against a SITE location.")
        mat = validate_material_and_qty(conn, material_id, qty_milli)
        adjust_balances_atomically(
            conn, [BalanceDelta(site_location_id, material_id, "USABLE", -qty_milli)]
        )
        wac, deducted_paise = apply_wac_on_outflow(
            conn,
            material_id=material_id,
            qty_milli=qty_milli,
            std_rate_paise=int(mat["standard_rate_paise"]),
        )
        doc_id = str(uuid4())
        doc_ref = generate_doc_no("CON", movement_at)
        mov = insert_stock_movement(
            conn,
            movement_type="SITE_CONSUMPTION",
            material_id=material_id,
            from_location_id=site_location_id,
            to_location_id=None,
            stock_condition="USABLE",
            qty_milli=qty_milli,
            unit_cost_scaled=wac,
            total_cost_paise=deducted_paise,
            document_type="SITE_CONSUMPTION",
            document_id=doc_id,
            document_ref=doc_ref,
            reason=notes.strip(),
            movement_at=movement_at,
            actor=actor,
        )
        record_audit_log(
            conn,
            actor=actor,
            action="SITE_CONSUMPTION_POSTED",
            entity_type="stock_movement",
            entity_id=mov["id"],
            document_ref=doc_ref,
            reason=notes.strip(),
            after_state={
                "site": loc["code"],
                "sku": mat["sku_code"],
                "qty": str(milli_to_dec(qty_milli)),
            },
            ts=movement_at,
        )
        return {"movement": mov}

    res, replayed = run_idempotent(
        conn,
        scope="inventory:site_consumption",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def post_site_consumption(
    db_path: Any,
    *,
    idempotency_key: str,
    site_location_id: str,
    material_id: str,
    qty_milli: int,
    movement_at: datetime | None,
    notes: str,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    return run_write_tx(
        db_path,
        lambda c: post_site_consumption_conn(
            c,
            idempotency_key=idempotency_key,
            site_location_id=site_location_id,
            material_id=material_id,
            qty_milli=qty_milli,
            movement_at=ts,
            notes=notes,
            actor=actor,
        ),
    )


def post_site_return_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    site_location_id: str,
    warehouse_location_id: str,
    material_id: str,
    qty_milli: int,
    return_condition: str,
    movement_at: datetime,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if return_condition not in {"USABLE", "DAMAGED"}:
        raise ValidationError("return_condition must be USABLE or DAMAGED.")
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Return reason (min 3 characters) is required.")

    payload = {
        "site_location_id": site_location_id,
        "warehouse_location_id": warehouse_location_id,
        "material_id": material_id,
        "qty_milli": qty_milli,
        "return_condition": return_condition,
        "reason": reason.strip(),
    }

    def _op() -> dict[str, Any]:
        site_loc = get_location_by_id(conn, site_location_id)
        wh_loc = get_location_by_id(conn, warehouse_location_id)
        if site_loc["location_type"] != "SITE" or wh_loc["location_type"] != "WAREHOUSE":
            raise ValidationError("Site return must move stock from a SITE to a WAREHOUSE.")
        mat = validate_material_and_qty(conn, material_id, qty_milli)
        std_rate = int(mat["standard_rate_paise"])
        wac = get_current_wac_scaled(conn, material_id, std_rate)

        if return_condition == "DAMAGED":
            dest_id = get_system_location(conn, "QUARANTINE")["id"]
            dest_cond = "DAMAGED"
            mov_type = "DAMAGE_MARKED"
        else:
            dest_id = warehouse_location_id
            dest_cond = "USABLE"
            mov_type = "SITE_RETURN"

        adjust_balances_atomically(
            conn,
            [
                BalanceDelta(site_location_id, material_id, "USABLE", -qty_milli),
                BalanceDelta(dest_id, material_id, dest_cond, qty_milli),
            ],
        )
        cost_paise: int | None = None
        if return_condition == "DAMAGED":
            wac, cost_paise = apply_wac_on_outflow(
                conn, material_id=material_id, qty_milli=qty_milli, std_rate_paise=std_rate
            )

        doc_id = str(uuid4())
        doc_ref = generate_doc_no("RET", movement_at)
        mov = insert_stock_movement(
            conn,
            movement_type=mov_type,
            material_id=material_id,
            from_location_id=site_location_id,
            to_location_id=dest_id,
            stock_condition=dest_cond,
            qty_milli=qty_milli,
            unit_cost_scaled=wac,
            total_cost_paise=cost_paise,
            document_type="SITE_RETURN",
            document_id=doc_id,
            document_ref=doc_ref,
            reason=reason.strip(),
            movement_at=movement_at,
            actor=actor,
        )
        record_audit_log(
            conn,
            actor=actor,
            action="SITE_RETURN_POSTED",
            entity_type="stock_movement",
            entity_id=mov["id"],
            document_ref=doc_ref,
            reason=reason.strip(),
            after_state={"from_site": site_loc["code"], "condition": dest_cond},
            ts=movement_at,
        )
        return {"movement": mov}

    res, replayed = run_idempotent(
        conn,
        scope="inventory:site_return",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def post_site_return(
    db_path: Any,
    *,
    idempotency_key: str,
    site_location_id: str,
    warehouse_location_id: str,
    material_id: str,
    qty_milli: int,
    return_condition: str,
    movement_at: datetime | None,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    return run_write_tx(
        db_path,
        lambda c: post_site_return_conn(
            c,
            idempotency_key=idempotency_key,
            site_location_id=site_location_id,
            warehouse_location_id=warehouse_location_id,
            material_id=material_id,
            qty_milli=qty_milli,
            return_condition=return_condition,
            movement_at=ts,
            reason=reason,
            actor=actor,
        ),
    )


def post_damage_mark_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    from_location_id: str,
    material_id: str,
    qty_milli: int,
    movement_at: datetime,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Quarantine reason (min 3 characters) is required.")

    payload = {
        "from_location_id": from_location_id,
        "material_id": material_id,
        "qty_milli": qty_milli,
        "reason": reason.strip(),
    }

    def _op() -> dict[str, Any]:
        src = get_location_by_id(conn, from_location_id)
        if src["location_type"] not in {"WAREHOUSE", "SITE"}:
            raise ValidationError("Damage can only be marked from WAREHOUSE or SITE locations.")
        mat = validate_material_and_qty(conn, material_id, qty_milli)
        quarantine_id = get_system_location(conn, "QUARANTINE")["id"]

        adjust_balances_atomically(
            conn,
            [
                BalanceDelta(from_location_id, material_id, "USABLE", -qty_milli),
                BalanceDelta(quarantine_id, material_id, "DAMAGED", qty_milli),
            ],
        )
        wac, deducted_paise = apply_wac_on_outflow(
            conn,
            material_id=material_id,
            qty_milli=qty_milli,
            std_rate_paise=int(mat["standard_rate_paise"]),
        )
        doc_id = str(uuid4())
        doc_ref = generate_doc_no("DMG", movement_at)
        mov = insert_stock_movement(
            conn,
            movement_type="DAMAGE_MARKED",
            material_id=material_id,
            from_location_id=from_location_id,
            to_location_id=quarantine_id,
            stock_condition="DAMAGED",
            qty_milli=qty_milli,
            unit_cost_scaled=wac,
            total_cost_paise=deducted_paise,
            document_type="DAMAGE_REPORT",
            document_id=doc_id,
            document_ref=doc_ref,
            reason=reason.strip(),
            movement_at=movement_at,
            actor=actor,
        )
        record_audit_log(
            conn,
            actor=actor,
            action="DAMAGE_MARKED",
            entity_type="stock_movement",
            entity_id=mov["id"],
            document_ref=doc_ref,
            reason=reason.strip(),
            after_state={"sku": mat["sku_code"], "qty": str(milli_to_dec(qty_milli))},
            ts=movement_at,
        )
        return {"movement": mov}

    res, replayed = run_idempotent(
        conn,
        scope="inventory:damage_mark",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def post_damage_mark(
    db_path: Any,
    *,
    idempotency_key: str,
    from_location_id: str,
    material_id: str,
    qty_milli: int,
    movement_at: datetime | None,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    return run_write_tx(
        db_path,
        lambda c: post_damage_mark_conn(
            c,
            idempotency_key=idempotency_key,
            from_location_id=from_location_id,
            material_id=material_id,
            qty_milli=qty_milli,
            movement_at=ts,
            reason=reason,
            actor=actor,
        ),
    )


def reverse_stock_movement(
    db_path: Any,
    *,
    movement_id: str,
    idempotency_key: str,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Reversal reason (min 3 characters) is required.")

    payload = {"movement_id": movement_id, "reason": reason.strip()}

    def _tx(conn: Connection) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            orig = conn.execute(
                text("SELECT * FROM stock_movements WHERE id = :id"), {"id": movement_id}
            ).mappings().first()
            if not orig:
                raise NotFoundError("Stock movement not found.")
            if orig["movement_type"] == "REVERSAL":
                raise ValidationError("Cannot reverse a reversal movement directly.")
            if orig["movement_type"] == "TRANSFER_OUT":
                trf = conn.execute(
                    text("SELECT status FROM stock_transfers WHERE id = :id"),
                    {"id": orig["document_id"]},
                ).mappings().first()
                if trf and trf["status"] == "RECEIVED":
                    raise ConflictError(
                        "Cannot reverse TRANSFER_OUT after transfer receipt was confirmed; "
                        "post a site return or reverse TRANSFER_IN instead."
                    )

            already = conn.execute(
                text("SELECT 1 FROM stock_movements WHERE reversal_of_movement_id = :id"),
                {"id": movement_id},
            ).first()
            if already:
                raise ConflictError("This movement has already been reversed.")

            qm = int(orig["qty_milli"])
            mid = orig["material_id"]
            cond = orig["stock_condition"]
            from_id = orig["from_location_id"]
            to_id = orig["to_location_id"]

            deltas: list[BalanceDelta] = []
            if to_id is not None:
                deltas.append(BalanceDelta(to_id, mid, cond, -qm))
            if from_id is not None:
                src_cond = "USABLE" if orig["movement_type"] == "DAMAGE_MARKED" else cond
                deltas.append(BalanceDelta(from_id, mid, src_cond, qm))

            adjust_balances_atomically(conn, deltas)

            std_rate = int(
                conn.execute(
                    text("SELECT standard_rate_paise FROM materials WHERE id = :mid"),
                    {"mid": mid},
                ).scalar()
            )
            unit_cost_scaled = int(orig["unit_cost_scaled"])
            rev_cost_paise = int(orig["total_cost_paise"])
            if orig["movement_type"] in {"OPENING_BALANCE", "INWARD_GRN", "ADJUSTMENT_IN"} and cond == "USABLE":
                _, rev_cost_paise = apply_wac_on_outflow(
                    conn, material_id=mid, qty_milli=qm, std_rate_paise=std_rate
                )
            elif orig["movement_type"] in {"SITE_CONSUMPTION", "ADJUSTMENT_OUT", "DAMAGE_MARKED"}:
                _, rev_cost_paise = update_wac_on_inflow(
                    conn,
                    material_id=mid,
                    qty_milli=qm,
                    unit_cost_scaled=unit_cost_scaled,
                    std_rate_paise=std_rate,
                )

            now_ts = datetime.now(UTC)
            rev = insert_stock_movement(
                conn,
                movement_type="REVERSAL",
                material_id=mid,
                from_location_id=to_id,
                to_location_id=from_id,
                stock_condition=cond,
                qty_milli=qm,
                unit_cost_scaled=unit_cost_scaled,
                total_cost_paise=rev_cost_paise,
                document_type="MOVEMENT_REVERSAL",
                document_id=movement_id,
                document_ref=f"REV-{orig['movement_no']}",
                reversal_of_movement_id=movement_id,
                reason=reason.strip(),
                movement_at=now_ts,
                actor=actor,
            )
            record_audit_log(
                conn,
                actor=actor,
                action="STOCK_MOVEMENT_REVERSED",
                entity_type="stock_movement",
                entity_id=rev["id"],
                document_ref=rev["document_ref"],
                reason=reason.strip(),
                before_state={"reversed_movement_id": movement_id, "movement_no": orig["movement_no"]},
                after_state={"reversal_movement_id": rev["id"]},
                ts=now_ts,
            )
            return {"reversal_movement": rev}

        res, replayed = run_idempotent(
            conn,
            scope="inventory:reverse_movement",
            idempotency_key=idempotency_key,
            request_payload=payload,
            actor=actor,
            action=_op,
        )
        res["replayed"] = replayed
        return res

    return run_write_tx(db_path, _tx)


def reconcile_ledger_totals(db_path: Any) -> dict[str, Any]:
    """Compare derived ledger balances from stock_movements against stock_balances cache."""
    def _q(conn: Connection) -> dict[str, Any]:
        ledger_rows = conn.execute(
            text(
                """
                WITH ledger_deltas AS (
                    SELECT
                        m.to_location_id AS location_id,
                        m.material_id,
                        CASE
                            WHEN m.movement_type = 'REVERSAL' AND orig.movement_type = 'DAMAGE_MARKED'
                                THEN 'USABLE'
                            ELSE m.stock_condition
                        END AS stock_condition,
                        m.qty_milli AS delta
                    FROM stock_movements m
                    LEFT JOIN stock_movements orig ON orig.id = m.reversal_of_movement_id
                    WHERE m.to_location_id IS NOT NULL
                    UNION ALL
                    SELECT
                        m.from_location_id AS location_id,
                        m.material_id,
                        CASE
                            WHEN m.movement_type = 'DAMAGE_MARKED' THEN 'USABLE'
                            ELSE m.stock_condition
                        END AS stock_condition,
                        -m.qty_milli AS delta
                    FROM stock_movements m
                    WHERE m.from_location_id IS NOT NULL
                )
                SELECT location_id, material_id, stock_condition, SUM(delta) AS ledger_milli
                FROM ledger_deltas
                GROUP BY location_id, material_id, stock_condition
                """
            )
        ).mappings().all()

        cached_rows = conn.execute(
            text("SELECT location_id, material_id, stock_condition, qty_milli FROM stock_balances")
        ).mappings().all()

        ledger_map = {
            (r["location_id"], r["material_id"], r["stock_condition"]): int(r["ledger_milli"])
            for r in ledger_rows
        }
        cached_map = {
            (r["location_id"], r["material_id"], r["stock_condition"]): int(r["qty_milli"])
            for r in cached_rows
        }
        all_keys = set(ledger_map.keys()) | set(cached_map.keys())
        mismatches = []
        for k in sorted(all_keys):
            lq = ledger_map.get(k, 0)
            cq = cached_map.get(k, 0)
            if lq != cq:
                mismatches.append(
                    {
                        "location_id": k[0],
                        "material_id": k[1],
                        "stock_condition": k[2],
                        "ledger_milli": lq,
                        "cached_milli": cq,
                    }
                )
        return {
            "is_balanced": len(mismatches) == 0,
            "checked_pairs": len(all_keys),
            "mismatches": mismatches,
        }

    return run_read(db_path, _q)


def list_locations(db_path: Any) -> list[dict[str, Any]]:
    return run_read(
        db_path,
        lambda c: [
            dict(r)
            for r in c.execute(
                text(
                    """
                    SELECT l.*, s.status AS site_status
                    FROM locations l
                    LEFT JOIN project_sites s ON s.id = l.site_id
                    WHERE l.is_active = 1
                    ORDER BY CASE l.location_type
                        WHEN 'WAREHOUSE' THEN 1
                        WHEN 'SITE' THEN 2
                        WHEN 'IN_TRANSIT' THEN 3
                        ELSE 4
                    END, l.is_default DESC, l.name ASC
                    """
                )
            ).mappings()
        ],
    )


def list_stock_balances(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            text(
                """
                SELECT sb.id, sb.location_id, sb.material_id, sb.stock_condition, sb.qty_milli,
                       sb.updated_at, l.code AS location_code, l.name AS location_name,
                       l.location_type, m.sku_code, m.name AS material_name, m.brand,
                       m.uom, m.allow_decimal_qty, m.min_stock_milli, m.standard_rate_paise,
                       mc.code AS category_code, mc.name AS category_name,
                       COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled
                FROM stock_balances sb
                JOIN locations l ON l.id = sb.location_id
                JOIN materials m ON m.id = sb.material_id
                JOIN material_categories mc ON mc.id = m.category_id
                LEFT JOIN material_valuation mv ON mv.material_id = m.id
                WHERE sb.qty_milli > 0 AND m.is_active = 1
                ORDER BY l.name ASC, m.sku_code ASC
                """
            )
        ).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["stock_value_paise"] = (
                calc_total_cost_paise(d["qty_milli"], d["wac_scaled"])
                if d["stock_condition"] == "USABLE"
                else 0
            )
            out.append(d)
        return out

    return run_read(db_path, _q)


def list_stock_movements(db_path: Any, *, limit: int = 200) -> list[dict[str, Any]]:
    return run_read(
        db_path,
        lambda c: [
            dict(r)
            for r in c.execute(
                text(
                    """
                    SELECT sm.*, m.sku_code, m.name AS material_name, m.uom,
                           m.allow_decimal_qty, fl.name AS from_location_name,
                           tl.name AS to_location_name
                    FROM stock_movements sm
                    JOIN materials m ON m.id = sm.material_id
                    LEFT JOIN locations fl ON fl.id = sm.from_location_id
                    LEFT JOIN locations tl ON tl.id = sm.to_location_id
                    ORDER BY sm.movement_at DESC, sm.created_at DESC
                    LIMIT :lim
                    """
                ),
                {"lim": limit},
            ).mappings()
        ],
    )


def list_transfers(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        trfs = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT st.*, fl.name AS from_location_name, tl.name AS to_location_name
                    FROM stock_transfers st
                    JOIN locations fl ON fl.id = st.from_location_id
                    JOIN locations tl ON tl.id = st.to_location_id
                    ORDER BY st.created_at DESC
                    LIMIT 100
                    """
                )
            ).mappings()
        ]
        for t in trfs:
            t["lines"] = [
                dict(r)
                for r in conn.execute(
                    text(
                        """
                        SELECT stl.*, m.sku_code, m.name AS material_name, m.uom,
                               m.allow_decimal_qty
                        FROM stock_transfer_lines stl
                        JOIN materials m ON m.id = stl.material_id
                        WHERE stl.transfer_id = :tid
                        """
                    ),
                    {"tid": t["id"]},
                ).mappings()
            ]
        return trfs

    return run_read(db_path, _q)
