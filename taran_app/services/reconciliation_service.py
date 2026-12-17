"""Cycle count physical stock reconciliations and admin approval adjustments."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import ActorContext, Permission, Role
from taran_app.db import run_read, run_write_tx
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationError,
    generate_doc_no,
    milli_to_dec,
    record_audit_log,
    require_permission,
    run_idempotent,
)


def list_reconciliations(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        recs = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT r.*, l.name AS location_name, l.code AS location_code
                    FROM stock_reconciliations r
                    JOIN locations l ON l.id = r.location_id
                    ORDER BY r.counted_at DESC
                    LIMIT 100
                    """
                )
            ).mappings()
        ]
        for rec in recs:
            rec["lines"] = [
                dict(ln)
                for ln in conn.execute(
                    text(
                        """
                        SELECT rl.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty
                        FROM stock_reconciliation_lines rl
                        JOIN materials m ON m.id = rl.material_id
                        WHERE rl.reconciliation_id = :rid
                        """
                    ),
                    {"rid": rec["id"]},
                ).mappings()
            ]
        return recs

    return run_read(db_path, _q)


def submit_reconciliation(
    db_path: Any,
    *,
    location_id: str,
    stock_condition: str = "USABLE",
    reason: str,
    lines: list[dict[str, Any]],
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.INVENTORY_POST)
    if stock_condition not in {"USABLE", "DAMAGED"}:
        raise ValidationError("stock_condition must be USABLE or DAMAGED.")
    if not reason or len(reason.strip()) < 3 or not lines:
        raise ValidationError("Reconciliation reason and at least one counted SKU line are required.")

    def _tx(conn: Connection) -> dict[str, Any]:
        loc = inv_service.get_location_by_id(conn, location_id)
        rec_id = str(uuid4())
        rec_no = generate_doc_no("REC")
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                """
                INSERT INTO stock_reconciliations (
                    id, reconciliation_no, location_id, stock_condition,
                    status, reason, counted_by, counted_at
                )
                VALUES (:id, :rno, :lid, :cond, 'SUBMITTED', :reason, :cby, :cat)
                """
            ),
            {
                "id": rec_id,
                "rno": rec_no,
                "lid": location_id,
                "cond": stock_condition,
                "reason": reason.strip(),
                "cby": actor.user_id,
                "cat": now_iso,
            },
        )
        for ln in lines:
            pm = int(ln["physical_qty_milli"])
            if pm < 0:
                raise ValidationError("Physical counted quantity cannot be negative.")
            mat = conn.execute(
                text("SELECT id, sku_code, allow_decimal_qty FROM materials WHERE id = :id"),
                {"id": str(ln["material_id"])},
            ).mappings().first()
            if not mat:
                raise NotFoundError("Material not found.")
            if not mat["allow_decimal_qty"] and (pm % 1000) != 0:
                raise ValidationError(f"Material {mat['sku_code']} requires whole physical counts.")

            bal = conn.execute(
                text(
                    """
                    SELECT COALESCE(qty_milli, 0) FROM stock_balances
                    WHERE location_id = :lid AND material_id = :mid AND stock_condition = :cond
                    """
                ),
                {"lid": location_id, "mid": mat["id"], "cond": stock_condition},
            ).scalar()
            sys_m = int(bal or 0)
            var_m = pm - sys_m
            conn.execute(
                text(
                    """
                    INSERT INTO stock_reconciliation_lines (
                        id, reconciliation_id, material_id,
                        system_qty_snapshot_milli, physical_qty_milli,
                        variance_milli, remarks
                    )
                    VALUES (:id, :rid, :mid, :sm, :pm, :vm, :rem)
                    """
                ),
                {
                    "id": str(uuid4()),
                    "rid": rec_id,
                    "mid": mat["id"],
                    "sm": sys_m,
                    "pm": pm,
                    "vm": var_m,
                    "rem": ln.get("remarks"),
                },
            )
        record_audit_log(
            conn,
            actor=actor,
            action="RECONCILIATION_SUBMITTED",
            entity_type="stock_reconciliation",
            entity_id=rec_id,
            document_ref=rec_no,
            reason=reason.strip(),
            after_state={"location": loc["code"], "line_count": len(lines)},
        )
        return dict(
            conn.execute(text("SELECT * FROM stock_reconciliations WHERE id = :id"), {"id": rec_id})
            .mappings()
            .first()
        )

    return run_write_tx(db_path, _tx)


def review_reconciliation(
    db_path: Any,
    *,
    rec_id: str,
    decision: str,
    idempotency_key: str,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    if actor.role != Role.ADMIN:
        raise PermissionDeniedError("Only an ADMIN can approve or reject stock reconciliations.")
    if decision not in {"APPROVED", "REJECTED"}:
        raise ValidationError("Decision must be APPROVED or REJECTED.")
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Approval/rejection reason is required.")

    payload = {"rec_id": rec_id, "decision": decision, "reason": reason.strip()}

    def _tx(conn: Connection) -> dict[str, Any]:
        def _op() -> dict[str, Any]:
            rec = conn.execute(
                text("SELECT * FROM stock_reconciliations WHERE id = :id"), {"id": rec_id}
            ).mappings().first()
            if not rec:
                raise NotFoundError("Reconciliation not found.")
            if rec["status"] != "SUBMITTED":
                raise ConflictError(f"Reconciliation is {rec['status']}; must be SUBMITTED.")

            now_ts = datetime.now(UTC)
            now_iso = now_ts.isoformat()
            if decision == "REJECTED":
                conn.execute(
                    text(
                        """
                        UPDATE stock_reconciliations
                        SET status = 'REJECTED', approved_by = :aby, approved_at = :at
                        WHERE id = :id
                        """
                    ),
                    {"aby": actor.user_id, "at": now_iso, "id": rec_id},
                )
                record_audit_log(
                    conn,
                    actor=actor,
                    action="RECONCILIATION_REJECTED",
                    entity_type="stock_reconciliation",
                    entity_id=rec_id,
                    document_ref=rec["reconciliation_no"],
                    reason=reason.strip(),
                )
                return {
                    "item": dict(
                        conn.execute(
                            text("SELECT * FROM stock_reconciliations WHERE id = :id"), {"id": rec_id}
                        ).mappings().first()
                    ),
                    "movements": [],
                }

            lines = [
                dict(r)
                for r in conn.execute(
                    text("SELECT * FROM stock_reconciliation_lines WHERE reconciliation_id = :id"),
                    {"id": rec_id},
                ).mappings()
            ]
            lid = rec["location_id"]
            cond = rec["stock_condition"]
            deltas: list[inv_service.BalanceDelta] = []
            adjustments: list[tuple[str, int]] = []
            for ln in lines:
                mid = ln["material_id"]
                live_qty = int(
                    conn.execute(
                        text(
                            """
                            SELECT COALESCE(qty_milli, 0) FROM stock_balances
                            WHERE location_id = :lid AND material_id = :mid AND stock_condition = :cond
                            """
                        ),
                        {"lid": lid, "mid": mid, "cond": cond},
                    ).scalar()
                    or 0
                )
                delta = int(ln["physical_qty_milli"]) - live_qty
                if delta != 0:
                    deltas.append(inv_service.BalanceDelta(lid, mid, cond, delta))
                    adjustments.append((mid, delta))

            if deltas:
                inv_service.adjust_balances_atomically(conn, deltas)

            movements: list[dict[str, Any]] = []
            for mid, delta in adjustments:
                std_rate = int(
                    conn.execute(
                        text("SELECT standard_rate_paise FROM materials WHERE id = :id"), {"id": mid}
                    ).scalar()
                )
                if delta > 0:
                    wac = inv_service.get_current_wac_scaled(conn, mid, std_rate)
                    cost_paise = None
                    if cond == "USABLE":
                        wac, cost_paise = inv_service.update_wac_on_inflow(
                            conn,
                            material_id=mid,
                            qty_milli=delta,
                            unit_cost_scaled=wac,
                            std_rate_paise=std_rate,
                        )
                    movements.append(
                        inv_service.insert_stock_movement(
                            conn,
                            movement_type="ADJUSTMENT_IN",
                            material_id=mid,
                            from_location_id=None,
                            to_location_id=lid,
                            stock_condition=cond,
                            qty_milli=delta,
                            unit_cost_scaled=wac,
                            total_cost_paise=cost_paise,
                            document_type="STOCK_RECONCILIATION",
                            document_id=rec_id,
                            document_ref=rec["reconciliation_no"],
                            reason=reason.strip(),
                            movement_at=now_ts,
                            actor=actor,
                        )
                    )
                else:
                    qty_out = -delta
                    wac = inv_service.get_current_wac_scaled(conn, mid, std_rate)
                    cost_paise = None
                    if cond == "USABLE":
                        wac, cost_paise = inv_service.apply_wac_on_outflow(
                            conn,
                            material_id=mid,
                            qty_milli=qty_out,
                            std_rate_paise=std_rate,
                        )
                    movements.append(
                        inv_service.insert_stock_movement(
                            conn,
                            movement_type="ADJUSTMENT_OUT",
                            material_id=mid,
                            from_location_id=lid,
                            to_location_id=None,
                            stock_condition=cond,
                            qty_milli=qty_out,
                            unit_cost_scaled=wac,
                            total_cost_paise=cost_paise,
                            document_type="STOCK_RECONCILIATION",
                            document_id=rec_id,
                            document_ref=rec["reconciliation_no"],
                            reason=reason.strip(),
                            movement_at=now_ts,
                            actor=actor,
                        )
                    )

            conn.execute(
                text(
                    """
                    UPDATE stock_reconciliations
                    SET status = 'APPROVED', approved_by = :aby, approved_at = :at
                    WHERE id = :id
                    """
                ),
                {"aby": actor.user_id, "at": now_iso, "id": rec_id},
            )
            record_audit_log(
                conn,
                actor=actor,
                action="RECONCILIATION_APPROVED",
                entity_type="stock_reconciliation",
                entity_id=rec_id,
                document_ref=rec["reconciliation_no"],
                reason=reason.strip(),
                after_state={"movements_posted": len(movements), "summary": [milli_to_dec(abs(d)) for _, d in adjustments]},
            )
            return {
                "item": dict(
                    conn.execute(
                        text("SELECT * FROM stock_reconciliations WHERE id = :id"), {"id": rec_id}
                    ).mappings().first()
                ),
                "movements": movements,
            }

        res, replayed = run_idempotent(
            conn,
            scope="inventory:reconciliation_review",
            idempotency_key=idempotency_key,
            request_payload=payload,
            actor=actor,
            action=_op,
        )
        res["replayed"] = replayed
        return res

    return run_write_tx(db_path, _tx)
