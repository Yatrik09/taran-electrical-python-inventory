"""Supplier master, purchase orders, physical goods receipts (GRNs), and procurement recommendations."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import ActorContext, Permission
from taran_app.db import run_read, run_write_tx
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import (
    ConflictError,
    NotFoundError,
    ValidationError,
    ceil_whole_milli,
    generate_doc_no,
    milli_to_dec,
    paise_to_dec,
    record_audit_log,
    require_permission,
    run_idempotent,
    to_milli,
    to_paise,
)


def list_suppliers(db_path: Any) -> list[dict[str, Any]]:
    return run_read(
        db_path,
        lambda c: [
            dict(r)
            for r in c.execute(
                text("SELECT * FROM suppliers WHERE is_active = 1 ORDER BY name ASC")
            ).mappings()
        ],
    )


def create_supplier(
    db_path: Any,
    *,
    code: str,
    name: str,
    contact_person: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    gstin: str | None = None,
    address: str | None = None,
    payment_terms_days: int = 30,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.PROCUREMENT_MANAGE)
    clean_code = code.strip().upper()
    if len(clean_code) < 2 or len(name.strip()) < 2:
        raise ValidationError("Supplier code and name must be at least 2 characters.")

    def _tx(conn: Connection) -> dict[str, Any]:
        if conn.execute(text("SELECT 1 FROM suppliers WHERE code = :c"), {"c": clean_code}).first():
            raise ConflictError(f"Supplier code '{clean_code}' already exists.")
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
                "code": clean_code,
                "name": name.strip(),
                "gst": gstin.strip() if gstin else None,
                "cp": contact_person.strip() if contact_person else None,
                "ph": phone.strip() if phone else None,
                "em": email.strip() if email else None,
                "addr": address.strip() if address else None,
                "terms": int(payment_terms_days),
                "cat": datetime.now(UTC).isoformat(),
            },
        )
        record_audit_log(
            conn,
            actor=actor,
            action="SUPPLIER_CREATED",
            entity_type="supplier",
            entity_id=sid,
            document_ref=clean_code,
            reason="Supplier created",
            after_state={"name": name.strip()},
        )
        return dict(
            conn.execute(text("SELECT * FROM suppliers WHERE id = :id"), {"id": sid}).mappings().first()
        )

    return run_write_tx(db_path, _tx)


def _line_amounts_paise(qty_milli: int, rate_paise: int, gst_bps: int) -> tuple[int, int, int]:
    qty_dec = Decimal(qty_milli) / Decimal(1000)
    rate_dec = Decimal(rate_paise) / Decimal(100)
    sub_paise = int((qty_dec * rate_dec * Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    tax_paise = int((Decimal(sub_paise) * Decimal(gst_bps) / Decimal(10000)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return sub_paise, tax_paise, sub_paise + tax_paise


def create_purchase_order_conn(
    conn: Connection,
    *,
    supplier_id: str,
    warehouse_location_id: str,
    order_date: date,
    expected_delivery_date: date | None,
    notes: str | None,
    lines: list[dict[str, Any]],
    initial_status: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.PROCUREMENT_MANAGE)
    if not lines:
        raise ValidationError("Purchase order requires at least one line item.")
    if not conn.execute(text("SELECT 1 FROM suppliers WHERE id = :id"), {"id": supplier_id}).first():
        raise NotFoundError("Supplier not found.")
    wh = inv_service.get_location_by_id(conn, warehouse_location_id)
    if wh["location_type"] != "WAREHOUSE":
        raise ValidationError("Purchase orders must deliver to a WAREHOUSE location.")

    subtotal_p = 0
    tax_p = 0
    prepared = []
    for ln in lines:
        qm = int(ln["ordered_milli"])
        mat = inv_service.validate_material_and_qty(conn, str(ln["material_id"]), qm)
        rate_p = int(ln["unit_rate_paise"])
        if rate_p < 0:
            raise ValidationError("Unit rate cannot be negative.")
        gst_bps = int(ln.get("gst_rate_bps", 1800))
        sub_l, tax_l, line_tot = _line_amounts_paise(qm, rate_p, gst_bps)
        subtotal_p += sub_l
        tax_p += tax_l
        prepared.append(
            {
                "material_id": mat["id"],
                "ordered_milli": qm,
                "unit_rate_paise": rate_p,
                "gst_rate_bps": gst_bps,
                "line_total_paise": line_tot,
            }
        )

    po_id = str(uuid4())
    po_no = generate_doc_no("TE-PO", datetime.combine(order_date, datetime.min.time(), tzinfo=UTC))
    now_iso = datetime.now(UTC).isoformat()
    conn.execute(
        text(
            """
            INSERT INTO purchase_orders (
                id, po_number, supplier_id, warehouse_location_id, status,
                order_date, expected_delivery_date, subtotal_paise, tax_total_paise,
                grand_total_paise, notes, created_by, created_at
            )
            VALUES (
                :id, :pono, :sid, :wid, :st, :odate, :edate,
                :sub, :tax, :gtot, :notes, :cby, :cat
            )
            """
        ),
        {
            "id": po_id,
            "pono": po_no,
            "sid": supplier_id,
            "wid": warehouse_location_id,
            "st": initial_status,
            "odate": order_date.isoformat(),
            "edate": expected_delivery_date.isoformat() if expected_delivery_date else None,
            "sub": subtotal_p,
            "tax": tax_p,
            "gtot": subtotal_p + tax_p,
            "notes": notes,
            "cby": actor.user_id,
            "cat": now_iso,
        },
    )
    out_lines = []
    for pl in prepared:
        pl_id = str(uuid4())
        conn.execute(
            text(
                """
                INSERT INTO purchase_order_lines (
                    id, po_id, material_id, ordered_milli,
                    unit_rate_paise, gst_rate_bps, line_total_paise
                )
                VALUES (:id, :poid, :mid, :om, :rp, :gst, :lt)
                """
            ),
            {
                "id": pl_id,
                "poid": po_id,
                "mid": pl["material_id"],
                "om": pl["ordered_milli"],
                "rp": pl["unit_rate_paise"],
                "gst": pl["gst_rate_bps"],
                "lt": pl["line_total_paise"],
            },
        )
        out_lines.append({"id": pl_id, **pl})

    record_audit_log(
        conn,
        actor=actor,
        action="PURCHASE_ORDER_CREATED",
        entity_type="purchase_order",
        entity_id=po_id,
        document_ref=po_no,
        reason=notes or "Purchase order created",
        after_state={"status": initial_status, "grand_total_paise": subtotal_p + tax_p},
    )
    po = dict(conn.execute(text("SELECT * FROM purchase_orders WHERE id = :id"), {"id": po_id}).mappings().first())
    po["lines"] = out_lines
    return po


def create_purchase_order(
    db_path: Any,
    *,
    supplier_id: str,
    warehouse_location_id: str,
    order_date: date,
    expected_delivery_date: date | None = None,
    notes: str | None = None,
    lines: list[dict[str, Any]],
    actor: ActorContext,
) -> dict[str, Any]:
    return run_write_tx(
        db_path,
        lambda c: create_purchase_order_conn(
            c,
            supplier_id=supplier_id,
            warehouse_location_id=warehouse_location_id,
            order_date=order_date,
            expected_delivery_date=expected_delivery_date,
            notes=notes,
            lines=lines,
            initial_status="DRAFT",
            actor=actor,
        ),
    )


def update_po_status(
    db_path: Any,
    *,
    po_id: str,
    target_status: str,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.PROCUREMENT_MANAGE)
    allowed = {
        "DRAFT": {"APPROVED", "CANCELLED"},
        "APPROVED": {"SENT", "CANCELLED"},
        "SENT": {"CANCELLED"},
    }

    def _tx(conn: Connection) -> dict[str, Any]:
        po = conn.execute(text("SELECT * FROM purchase_orders WHERE id = :id"), {"id": po_id}).mappings().first()
        if not po:
            raise NotFoundError("Purchase order not found.")
        cur_status = po["status"]
        if target_status not in allowed.get(cur_status, set()):
            raise ConflictError(f"Cannot transition Purchase Order from {cur_status} to {target_status}.")
        if target_status == "APPROVED":
            conn.execute(
                text(
                    "UPDATE purchase_orders SET status = :st, approved_by = :aby, approved_at = :at WHERE id = :id"
                ),
                {"st": target_status, "aby": actor.user_id, "at": datetime.now(UTC).isoformat(), "id": po_id},
            )
        else:
            conn.execute(
                text("UPDATE purchase_orders SET status = :st WHERE id = :id"),
                {"st": target_status, "id": po_id},
            )
        record_audit_log(
            conn,
            actor=actor,
            action="PURCHASE_ORDER_STATUS_UPDATED",
            entity_type="purchase_order",
            entity_id=po_id,
            document_ref=po["po_number"],
            reason=reason,
            before_state={"status": cur_status},
            after_state={"status": target_status},
        )
        return dict(
            conn.execute(text("SELECT * FROM purchase_orders WHERE id = :id"), {"id": po_id}).mappings().first()
        )

    return run_write_tx(db_path, _tx)


def post_goods_receipt_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    supplier_id: str,
    warehouse_location_id: str,
    po_id: str | None,
    supplier_challan_no: str | None,
    received_date: date,
    notes: str | None,
    lines: list[dict[str, Any]],
    movement_at: datetime,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if not lines:
        raise ValidationError("Goods receipt requires at least one line item.")

    payload = {
        "supplier_id": supplier_id,
        "warehouse_location_id": warehouse_location_id,
        "po_id": po_id,
        "received_date": received_date.isoformat(),
        "challan": supplier_challan_no or "",
        "lines": [
            {
                "po_line_id": ln.get("po_line_id"),
                "material_id": str(ln["material_id"]),
                "received_milli": int(ln["received_milli"]),
                "accepted_milli": int(ln["accepted_milli"]),
                "damaged_milli": int(ln.get("damaged_milli", 0)),
                "rejected_milli": int(ln.get("rejected_milli", 0)),
                "unit_cost_paise": int(ln["unit_cost_paise"]),
            }
            for ln in lines
        ],
    }

    def _op() -> dict[str, Any]:
        if not conn.execute(text("SELECT 1 FROM suppliers WHERE id = :id"), {"id": supplier_id}).first():
            raise NotFoundError("Supplier not found.")
        wh = inv_service.get_location_by_id(conn, warehouse_location_id)
        if wh["location_type"] != "WAREHOUSE":
            raise ValidationError("GRN destination must be a WAREHOUSE location.")
        quarantine_id = inv_service.get_system_location(conn, "QUARANTINE")["id"]

        if po_id:
            po_row = conn.execute(
                text("SELECT * FROM purchase_orders WHERE id = :id"), {"id": po_id}
            ).mappings().first()
            if not po_row:
                raise NotFoundError("Linked purchase order not found.")
            if po_row["supplier_id"] != supplier_id:
                raise ValidationError("Purchase order belongs to a different supplier.")
            if po_row["status"] in {"DRAFT", "CANCELLED", "RECEIVED"}:
                raise ConflictError(f"Purchase order {po_row['po_number']} is {po_row['status']} and cannot receive stock.")

        deltas: list[inv_service.BalanceDelta] = []
        validated: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for ln in payload["lines"]:
            rm = ln["received_milli"]
            am = ln["accepted_milli"]
            dm = ln["damaged_milli"]
            rjm = ln["rejected_milli"]
            if am < 0 or dm < 0 or rjm < 0 or (am + dm + rjm) != rm:
                raise ValidationError("GRN line accepted + damaged + rejected must equal received quantity.")
            if ln["unit_cost_paise"] < 0:
                raise ValidationError("Unit cost cannot be negative.")
            mat = inv_service.validate_material_and_qty(conn, ln["material_id"], rm)
            if am > 0:
                inv_service.validate_material_and_qty(conn, ln["material_id"], am)
                deltas.append(inv_service.BalanceDelta(warehouse_location_id, mat["id"], "USABLE", am))
            if dm > 0:
                inv_service.validate_material_and_qty(conn, ln["material_id"], dm)
                deltas.append(inv_service.BalanceDelta(quarantine_id, mat["id"], "DAMAGED", dm))

            if ln["po_line_id"]:
                pol = conn.execute(
                    text(
                        """
                        SELECT pol.ordered_milli,
                               COALESCE((
                                   SELECT SUM(g2.accepted_milli + g2.damaged_milli)
                                   FROM goods_receipt_lines g2
                                   JOIN goods_receipts gr2 ON gr2.id = g2.grn_id
                                   WHERE g2.po_line_id = pol.id AND gr2.status = 'POSTED'
                               ), 0) AS already_received_milli
                        FROM purchase_order_lines pol
                        WHERE pol.id = :plid
                        """
                    ),
                    {"plid": ln["po_line_id"]},
                ).mappings().first()
                if not pol:
                    raise ValidationError("Invalid po_line_id referenced on GRN line.")
                if int(pol["already_received_milli"]) + am + dm > int(pol["ordered_milli"]):
                    raise ConflictError(
                        f"GRN exceeds remaining PO ordered quantity for {mat['sku_code']}."
                    )
            validated.append((ln, mat))

        grn_id = str(uuid4())
        grn_no = generate_doc_no("TE-GRN", movement_at)
        now_iso = movement_at.isoformat()
        conn.execute(
            text(
                """
                INSERT INTO goods_receipts (
                    id, grn_number, po_id, supplier_id, warehouse_location_id,
                    status, supplier_challan_no, received_date, posted_at,
                    notes, created_by, created_at
                )
                VALUES (
                    :id, :gno, :poid, :sid, :wid,
                    'POSTED', :ch, :rdate, :pat, :notes, :cby, :cat
                )
                """
            ),
            {
                "id": grn_id,
                "gno": grn_no,
                "poid": po_id,
                "sid": supplier_id,
                "wid": warehouse_location_id,
                "ch": supplier_challan_no,
                "rdate": received_date.isoformat(),
                "pat": now_iso,
                "notes": notes,
                "cby": actor.user_id,
                "cat": now_iso,
            },
        )

        if deltas:
            inv_service.adjust_balances_atomically(conn, deltas)

        movements: list[dict[str, Any]] = []
        for ln, mat in validated:
            conn.execute(
                text(
                    """
                    INSERT INTO goods_receipt_lines (
                        id, grn_id, po_line_id, material_id, received_milli,
                        accepted_milli, damaged_milli, rejected_milli, unit_cost_paise
                    )
                    VALUES (:id, :gid, :plid, :mid, :rm, :am, :dm, :rjm, :ucp)
                    """
                ),
                {
                    "id": str(uuid4()),
                    "gid": grn_id,
                    "plid": ln["po_line_id"],
                    "mid": mat["id"],
                    "rm": ln["received_milli"],
                    "am": ln["accepted_milli"],
                    "dm": ln["damaged_milli"],
                    "rjm": ln["rejected_milli"],
                    "ucp": ln["unit_cost_paise"],
                },
            )
            unit_scaled = ln["unit_cost_paise"] * 100
            if ln["accepted_milli"] > 0:
                _, inflow_paise = inv_service.update_wac_on_inflow(
                    conn,
                    material_id=mat["id"],
                    qty_milli=ln["accepted_milli"],
                    unit_cost_scaled=unit_scaled,
                    std_rate_paise=int(mat["standard_rate_paise"]),
                )
                movements.append(
                    inv_service.insert_stock_movement(
                        conn,
                        movement_type="INWARD_GRN",
                        material_id=mat["id"],
                        from_location_id=None,
                        to_location_id=warehouse_location_id,
                        stock_condition="USABLE",
                        qty_milli=ln["accepted_milli"],
                        unit_cost_scaled=unit_scaled,
                        total_cost_paise=inflow_paise,
                        document_type="GOODS_RECEIPT",
                        document_id=grn_id,
                        document_ref=grn_no,
                        reason=notes or f"Goods receipt posted ({grn_no})",
                        movement_at=movement_at,
                        actor=actor,
                    )
                )
            if ln["damaged_milli"] > 0:
                movements.append(
                    inv_service.insert_stock_movement(
                        conn,
                        movement_type="DAMAGE_MARKED",
                        material_id=mat["id"],
                        from_location_id=None,
                        to_location_id=quarantine_id,
                        stock_condition="DAMAGED",
                        qty_milli=ln["damaged_milli"],
                        unit_cost_scaled=unit_scaled,
                        document_type="GOODS_RECEIPT",
                        document_id=grn_id,
                        document_ref=grn_no,
                        reason=f"{notes or grn_no} (damaged on inward inspection)",
                        movement_at=movement_at,
                        actor=actor,
                    )
                )

        if po_id:
            totals = conn.execute(
                text(
                    """
                    SELECT
                        SUM(pol.ordered_milli) AS total_ord,
                        SUM(COALESCE((
                            SELECT SUM(g2.accepted_milli + g2.damaged_milli)
                            FROM goods_receipt_lines g2
                            JOIN goods_receipts gr2 ON gr2.id = g2.grn_id
                            WHERE g2.po_line_id = pol.id AND gr2.status = 'POSTED'
                        ), 0)) AS total_rcv
                    FROM purchase_order_lines pol
                    WHERE pol.po_id = :poid
                    """
                ),
                {"poid": po_id},
            ).mappings().first()
            po_next = "RECEIVED" if int(totals["total_rcv"]) >= int(totals["total_ord"]) else "PARTIALLY_RECEIVED"
            conn.execute(
                text("UPDATE purchase_orders SET status = :st WHERE id = :poid"),
                {"st": po_next, "poid": po_id},
            )

        record_audit_log(
            conn,
            actor=actor,
            action="GOODS_RECEIPT_POSTED",
            entity_type="goods_receipt",
            entity_id=grn_id,
            document_ref=grn_no,
            reason=notes or "Goods receipt posted to warehouse ledger",
            after_state={"line_count": len(validated), "po_id": po_id},
            ts=movement_at,
        )
        grn_row = dict(
            conn.execute(text("SELECT * FROM goods_receipts WHERE id = :id"), {"id": grn_id}).mappings().first()
        )
        return {"item": grn_row, "movements": movements}

    res, replayed = run_idempotent(
        conn,
        scope="procurement:grn_post",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def post_goods_receipt(
    db_path: Any,
    *,
    idempotency_key: str,
    supplier_id: str,
    warehouse_location_id: str,
    po_id: str | None = None,
    supplier_challan_no: str | None = None,
    received_date: date | None = None,
    notes: str | None = None,
    lines: list[dict[str, Any]],
    movement_at: datetime | None = None,
    actor: ActorContext,
) -> dict[str, Any]:
    ts = movement_at or datetime.now(UTC)
    rdate = received_date or ts.date()
    return run_write_tx(
        db_path,
        lambda c: post_goods_receipt_conn(
            c,
            idempotency_key=idempotency_key,
            supplier_id=supplier_id,
            warehouse_location_id=warehouse_location_id,
            po_id=po_id,
            supplier_challan_no=supplier_challan_no,
            received_date=rdate,
            notes=notes,
            lines=lines,
            movement_at=ts,
            actor=actor,
        ),
    )


def list_purchase_orders(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        pos = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT po.*, s.name AS supplier_name, l.name AS warehouse_name
                    FROM purchase_orders po
                    JOIN suppliers s ON s.id = po.supplier_id
                    JOIN locations l ON l.id = po.warehouse_location_id
                    ORDER BY po.order_date DESC, po.created_at DESC
                    LIMIT 100
                    """
                )
            ).mappings()
        ]
        for po in pos:
            po["lines"] = [
                dict(r)
                for r in conn.execute(
                    text(
                        """
                        SELECT pol.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty,
                               COALESCE((
                                   SELECT SUM(g2.accepted_milli + g2.damaged_milli)
                                   FROM goods_receipt_lines g2
                                   JOIN goods_receipts gr2 ON gr2.id = g2.grn_id
                                   WHERE g2.po_line_id = pol.id AND gr2.status = 'POSTED'
                               ), 0) AS received_milli
                        FROM purchase_order_lines pol
                        JOIN materials m ON m.id = pol.material_id
                        WHERE pol.po_id = :poid
                        """
                    ),
                    {"poid": po["id"]},
                ).mappings()
            ]
        return pos

    return run_read(db_path, _q)


def list_goods_receipts(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        grns = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT gr.*, s.name AS supplier_name, l.name AS warehouse_name,
                           po.po_number
                    FROM goods_receipts gr
                    JOIN suppliers s ON s.id = gr.supplier_id
                    JOIN locations l ON l.id = gr.warehouse_location_id
                    LEFT JOIN purchase_orders po ON po.id = gr.po_id
                    ORDER BY gr.received_date DESC, gr.created_at DESC
                    LIMIT 100
                    """
                )
            ).mappings()
        ]
        for grn in grns:
            grn["lines"] = [
                dict(r)
                for r in conn.execute(
                    text(
                        """
                        SELECT grl.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty
                        FROM goods_receipt_lines grl
                        JOIN materials m ON m.id = grl.material_id
                        WHERE grl.grn_id = :gid
                        """
                    ),
                    {"gid": grn["id"]},
                ).mappings()
            ]
        return grns

    return run_read(db_path, _q)


def list_recommendations(db_path: Any) -> list[dict[str, Any]]:
    return run_read(
        db_path,
        lambda c: [
            dict(r)
            for r in c.execute(
                text(
                    """
                    SELECT pr.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty,
                           m.standard_rate_paise, s.name AS suggested_supplier_name,
                           po.po_number AS converted_po_number
                    FROM procurement_recommendations pr
                    JOIN materials m ON m.id = pr.material_id
                    LEFT JOIN suppliers s ON s.id = pr.suggested_supplier_id
                    LEFT JOIN purchase_orders po ON po.id = pr.converted_po_id
                    WHERE m.is_active = 1
                    ORDER BY CASE WHEN pr.status = 'PENDING_REVIEW' THEN 0 ELSE 1 END, pr.created_at DESC
                    LIMIT 120
                    """
                )
            ).mappings()
        ],
    )


def scan_low_stock_recommendations(db_path: Any, *, actor: ActorContext) -> int:
    """Scan warehouse usable stock + open POs against SKU min_stock_milli and queue suggestions."""
    require_permission(actor, Permission.PROCUREMENT_MANAGE)

    def _tx(conn: Connection) -> int:
        candidates = conn.execute(
            text(
                """
                SELECT m.id, m.min_stock_milli, m.reorder_milli, m.allow_decimal_qty,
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
                WHERE m.is_active = 1 AND m.min_stock_milli > 0
                """
            )
        ).mappings().all()

        created = 0
        now_iso = datetime.now(UTC).isoformat()
        for row in candidates:
            usable = int(row["usable_wh_milli"])
            open_po = max(0, int(row["open_po_milli"]))
            min_lvl = int(row["min_stock_milli"])
            if usable >= min_lvl or (usable + open_po) >= min_lvl:
                continue
            already = conn.execute(
                text(
                    "SELECT 1 FROM procurement_recommendations WHERE material_id = :mid AND status = 'PENDING_REVIEW'"
                ),
                {"mid": row["id"]},
            ).first()
            if already:
                continue
            shortfall = min_lvl - (usable + open_po)
            rec_milli = max(shortfall, int(row["reorder_milli"])) if int(row["reorder_milli"]) > 0 else shortfall
            if not row["allow_decimal_qty"]:
                rec_milli = ceil_whole_milli(rec_milli)
            if rec_milli <= 0:
                continue
            conn.execute(
                text(
                    """
                    INSERT INTO procurement_recommendations (
                        id, material_id, forecast_id, trigger_source,
                        usable_stock_snapshot_milli, outstanding_po_snapshot_milli,
                        recommended_milli, status, created_at
                    )
                    VALUES (:id, :mid, NULL, 'MIN_STOCK_RULE', :us, :op, :rm, 'PENDING_REVIEW', :cat)
                    """
                ),
                {
                    "id": str(uuid4()),
                    "mid": row["id"],
                    "us": usable,
                    "op": open_po,
                    "rm": rec_milli,
                    "cat": now_iso,
                },
            )
            created += 1

        record_audit_log(
            conn,
            actor=actor,
            action="LOW_STOCK_ALERTS_GENERATED",
            entity_type="procurement_recommendation",
            entity_id="warehouse-scan",
            reason=f"Scanned warehouse usable stock against min thresholds ({created} queued)",
            after_state={"created_count": created},
        )
        return created

    return run_write_tx(db_path, _tx)


def review_recommendation(
    db_path: Any,
    *,
    rec_id: str,
    decision: str,
    approved_qty: Any | None = None,
    supplier_id: str | None = None,
    warehouse_location_id: str | None = None,
    convert_to_po: bool = False,
    review_notes: str | None = None,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.PROCUREMENT_MANAGE)
    if decision not in {"APPROVED", "REJECTED"}:
        raise ValidationError("Decision must be APPROVED or REJECTED.")

    def _tx(conn: Connection) -> dict[str, Any]:
        rec = conn.execute(
            text("SELECT * FROM procurement_recommendations WHERE id = :id"), {"id": rec_id}
        ).mappings().first()
        if not rec:
            raise NotFoundError("Recommendation not found.")
        if rec["status"] != "PENDING_REVIEW":
            raise ConflictError(f"Recommendation is already {rec['status']}.")

        now_iso = datetime.now(UTC).isoformat()
        if decision == "REJECTED":
            conn.execute(
                text(
                    """
                    UPDATE procurement_recommendations
                    SET status = 'REJECTED', reviewed_by = :rby, reviewed_at = :rat,
                        review_notes = :notes
                    WHERE id = :id
                    """
                ),
                {"rby": actor.user_id, "rat": now_iso, "notes": review_notes, "id": rec_id},
            )
            record_audit_log(
                conn,
                actor=actor,
                action="RECOMMENDATION_REJECTED",
                entity_type="procurement_recommendation",
                entity_id=rec_id,
                reason=review_notes or "Recommendation deferred",
            )
            return dict(
                conn.execute(
                    text("SELECT * FROM procurement_recommendations WHERE id = :id"), {"id": rec_id}
                ).mappings().first()
            )

        app_milli = to_milli(approved_qty) if approved_qty is not None else int(rec["recommended_milli"])
        mat = inv_service.validate_material_and_qty(conn, rec["material_id"], app_milli)
        converted_po_id: str | None = None
        next_status = "APPROVED"
        if convert_to_po and supplier_id and warehouse_location_id:
            po = create_purchase_order_conn(
                conn,
                supplier_id=supplier_id,
                warehouse_location_id=warehouse_location_id,
                order_date=datetime.now(UTC).date(),
                expected_delivery_date=None,
                notes=review_notes or f"Human-approved recommendation ({rec['trigger_source']})",
                lines=[
                    {
                        "material_id": rec["material_id"],
                        "ordered_milli": app_milli,
                        "unit_rate_paise": int(mat["standard_rate_paise"]),
                        "gst_rate_bps": 1800,
                    }
                ],
                initial_status="DRAFT",
                actor=actor,
            )
            converted_po_id = po["id"]
            next_status = "CONVERTED_TO_PO"

        conn.execute(
            text(
                """
                UPDATE procurement_recommendations
                SET status = :st, approved_milli = :am, suggested_supplier_id = :sid,
                    reviewed_by = :rby, reviewed_at = :rat, review_notes = :notes,
                    converted_po_id = :poid
                WHERE id = :id
                """
            ),
            {
                "st": next_status,
                "am": app_milli,
                "sid": supplier_id,
                "rby": actor.user_id,
                "rat": now_iso,
                "notes": review_notes,
                "poid": converted_po_id,
                "id": rec_id,
            },
        )
        record_audit_log(
            conn,
            actor=actor,
            action="RECOMMENDATION_APPROVED",
            entity_type="procurement_recommendation",
            entity_id=rec_id,
            reason=review_notes or "Approved by human operator",
            after_state={"status": next_status, "approved_qty": str(milli_to_dec(app_milli))},
        )
        return dict(
            conn.execute(
                text("SELECT * FROM procurement_recommendations WHERE id = :id"), {"id": rec_id}
            ).mappings().first()
        )

    return run_write_tx(db_path, _tx)


# Re-export common converters for convenience
__all__ = [
    "list_suppliers",
    "create_supplier",
    "create_purchase_order",
    "create_purchase_order_conn",
    "update_po_status",
    "post_goods_receipt",
    "post_goods_receipt_conn",
    "list_purchase_orders",
    "list_goods_receipts",
    "list_recommendations",
    "scan_low_stock_recommendations",
    "review_recommendation",
    "paise_to_dec",
    "to_paise",
]
