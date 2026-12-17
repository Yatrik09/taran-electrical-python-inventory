"""Project site lifecycle, material accounting (Issued/Consumed/Returned/Remaining), plans & safe archival."""

from __future__ import annotations

from datetime import UTC, date, datetime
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
    milli_to_dec,
    record_audit_log,
    require_permission,
    to_milli,
)

VALID_SITE_STATUSES = {"PLANNED", "ACTIVE", "ON_HOLD", "COMPLETED"}


def list_sites(db_path: Any, *, include_archived: bool = False) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        clause = "1=1" if include_archived else "s.status <> 'ARCHIVED'"
        rows = conn.execute(
            text(
                f"""
                SELECT s.*, l.id AS location_id
                FROM project_sites s
                LEFT JOIN locations l ON l.site_id = s.id AND l.location_type = 'SITE'
                WHERE {clause}
                ORDER BY
                    CASE s.status
                        WHEN 'ACTIVE' THEN 1
                        WHEN 'ON_HOLD' THEN 2
                        WHEN 'PLANNED' THEN 3
                        WHEN 'COMPLETED' THEN 4
                        ELSE 5
                    END,
                    s.site_code ASC
                """
            )
        ).mappings().all()
        return [dict(r) for r in rows]

    return run_read(db_path, _q)


def create_site(
    db_path: Any,
    *,
    site_code: str,
    name: str,
    client_name: str | None = None,
    location_address: str | None = None,
    project_type: str | None = None,
    site_engineer: str | None = None,
    status: str = "ACTIVE",
    start_date: date | None = None,
    expected_end_date: date | None = None,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.SITES_MANAGE)
    code = site_code.strip().upper()
    if len(code) < 2 or len(name.strip()) < 2:
        raise ValidationError("Site code and project name must be at least 2 characters.")
    if status not in VALID_SITE_STATUSES:
        raise ValidationError(f"Initial site status must be one of {sorted(VALID_SITE_STATUSES)}.")

    def _tx(conn: Connection) -> dict[str, Any]:
        if conn.execute(text("SELECT 1 FROM project_sites WHERE site_code = :c"), {"c": code}).first():
            raise ConflictError(f"Project site code '{code}' already exists.")

        sid = str(uuid4())
        lid = str(uuid4())
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                """
                INSERT INTO project_sites (
                    id, site_code, name, client_name, location_address,
                    project_type, site_engineer, status, start_date,
                    expected_end_date, is_demo_record, created_by, created_at, updated_at
                )
                VALUES (
                    :id, :code, :name, :client, :addr,
                    :ptype, :eng, :st, :sdate,
                    :edate, 1, :cby, :cat, :uat
                )
                """
            ),
            {
                "id": sid,
                "code": code,
                "name": name.strip(),
                "client": client_name.strip() if client_name else None,
                "addr": location_address.strip() if location_address else None,
                "ptype": project_type.strip() if project_type else None,
                "eng": site_engineer.strip() if site_engineer else None,
                "st": status,
                "sdate": start_date.isoformat() if start_date else None,
                "edate": expected_end_date.isoformat() if expected_end_date else None,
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
            {"lid": lid, "lcode": f"SITE-{code}", "lname": name.strip(), "sid": sid, "now": now_iso},
        )
        record_audit_log(
            conn,
            actor=actor,
            action="PROJECT_SITE_CREATED",
            entity_type="project_site",
            entity_id=sid,
            document_ref=code,
            reason="Project site created with dedicated site location",
            after_state={"site_code": code, "status": status},
        )
        row = dict(
            conn.execute(text("SELECT * FROM project_sites WHERE id = :id"), {"id": sid}).mappings().first()
        )
        row["location_id"] = lid
        return row

    return run_write_tx(db_path, _tx)


def update_site(
    db_path: Any,
    *,
    site_id: str,
    status: str | None = None,
    name: str | None = None,
    site_engineer: str | None = None,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.SITES_MANAGE)
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Audit reason (min 3 characters) is required when updating site status.")

    def _tx(conn: Connection) -> dict[str, Any]:
        existing = conn.execute(
            text("SELECT * FROM project_sites WHERE id = :id"), {"id": site_id}
        ).mappings().first()
        if not existing:
            raise NotFoundError("Project site not found.")
        if existing["status"] == "ARCHIVED":
            raise ConflictError("Archived sites are read-only and preserve historical records.")

        next_status = status or existing["status"]
        if next_status not in VALID_SITE_STATUSES:
            raise ValidationError("Use archive workflow to archive completed sites.")
        conn.execute(
            text(
                """
                UPDATE project_sites
                SET status = :st,
                    name = :name,
                    site_engineer = :eng,
                    actual_end_date = CASE
                        WHEN :st = 'COMPLETED' AND actual_end_date IS NULL THEN date('now')
                        ELSE actual_end_date
                    END,
                    updated_at = :now
                WHERE id = :id
                """
            ),
            {
                "st": next_status,
                "name": name.strip() if name else existing["name"],
                "eng": site_engineer.strip() if site_engineer else existing["site_engineer"],
                "now": datetime.now(UTC).isoformat(),
                "id": site_id,
            },
        )
        updated = dict(
            conn.execute(text("SELECT * FROM project_sites WHERE id = :id"), {"id": site_id}).mappings().first()
        )
        record_audit_log(
            conn,
            actor=actor,
            action="PROJECT_SITE_UPDATED",
            entity_type="project_site",
            entity_id=site_id,
            document_ref=updated["site_code"],
            reason=reason.strip(),
            before_state={"status": existing["status"]},
            after_state={"status": updated["status"]},
        )
        return updated

    return run_write_tx(db_path, _tx)


def archive_site(
    db_path: Any,
    *,
    site_id: str,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.SITES_MANAGE)
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Archive reason (min 3 characters) is required.")

    def _tx(conn: Connection) -> dict[str, Any]:
        site = conn.execute(
            text("SELECT * FROM project_sites WHERE id = :id"), {"id": site_id}
        ).mappings().first()
        if not site:
            raise NotFoundError("Project site not found.")
        if site["status"] == "ARCHIVED":
            raise ConflictError("Project site is already archived.")

        loc = conn.execute(
            text("SELECT id FROM locations WHERE site_id = :sid AND location_type = 'SITE'"),
            {"sid": site_id},
        ).mappings().first()
        if loc:
            lid = loc["id"]
            rem_milli = int(
                conn.execute(
                    text("SELECT COALESCE(SUM(qty_milli), 0) FROM stock_balances WHERE location_id = :lid"),
                    {"lid": lid},
                ).scalar()
            )
            if rem_milli > 0:
                raise ConflictError(
                    f"Cannot archive site: {milli_to_dec(rem_milli)} units remain on site. "
                    "Consume or return all remaining materials first."
                )
            open_trfs = int(
                conn.execute(
                    text(
                        """
                        SELECT COUNT(*) FROM stock_transfers
                        WHERE status IN ('DRAFT', 'IN_TRANSIT')
                          AND (from_location_id = :lid OR to_location_id = :lid)
                        """
                    ),
                    {"lid": lid},
                ).scalar()
            )
            if open_trfs > 0:
                raise ConflictError(
                    f"Cannot archive site: {open_trfs} open/in-transit transfer(s) still reference this site."
                )

        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                """
                UPDATE project_sites
                SET status = 'ARCHIVED', archived_at = :at, archived_by = :aby, updated_at = :at
                WHERE id = :id
                """
            ),
            {"at": now_iso, "aby": actor.user_id, "id": site_id},
        )
        record_audit_log(
            conn,
            actor=actor,
            action="PROJECT_SITE_ARCHIVED",
            entity_type="project_site",
            entity_id=site_id,
            document_ref=site["site_code"],
            reason=reason.strip(),
            before_state={"status": site["status"]},
            after_state={"status": "ARCHIVED"},
        )
        return dict(
            conn.execute(text("SELECT * FROM project_sites WHERE id = :id"), {"id": site_id}).mappings().first()
        )

    return run_write_tx(db_path, _tx)


def add_site_plan(
    db_path: Any,
    *,
    site_id: str,
    material_id: str,
    planned_qty: Any,
    required_by_date: date,
    notes: str | None = None,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.SITES_MANAGE)
    pm = to_milli(planned_qty)
    if pm <= 0:
        raise ValidationError("Planned quantity must be positive.")

    def _tx(conn: Connection) -> dict[str, Any]:
        site = conn.execute(
            text("SELECT id, site_code, status FROM project_sites WHERE id = :id"), {"id": site_id}
        ).mappings().first()
        if not site:
            raise NotFoundError("Project site not found.")
        if site["status"] == "ARCHIVED":
            raise ConflictError("Cannot add plans to an archived project site.")
        mat = conn.execute(
            text("SELECT id, sku_code, uom, allow_decimal_qty FROM materials WHERE id = :id"),
            {"id": material_id},
        ).mappings().first()
        if not mat:
            raise NotFoundError("Material not found.")
        if not mat["allow_decimal_qty"] and (pm % 1000) != 0:
            raise ValidationError(f"Material {mat['sku_code']} requires whole planned quantities.")

        pid = str(uuid4())
        conn.execute(
            text(
                """
                INSERT INTO site_material_plans (
                    id, site_id, material_id, planned_milli, required_by_date,
                    notes, created_by, created_at
                )
                VALUES (:id, :sid, :mid, :pm, :rdate, :notes, :cby, :cat)
                """
            ),
            {
                "id": pid,
                "sid": site_id,
                "mid": material_id,
                "pm": pm,
                "rdate": required_by_date.isoformat(),
                "notes": notes,
                "cby": actor.user_id,
                "cat": datetime.now(UTC).isoformat(),
            },
        )
        record_audit_log(
            conn,
            actor=actor,
            action="SITE_MATERIAL_PLAN_ADDED",
            entity_type="site_material_plan",
            entity_id=pid,
            document_ref=site["site_code"],
            reason="Planned site material requirement recorded (does not pre-deduct stock)",
            after_state={"sku": mat["sku_code"], "planned_qty": str(milli_to_dec(pm))},
        )
        return dict(
            conn.execute(text("SELECT * FROM site_material_plans WHERE id = :id"), {"id": pid})
            .mappings()
            .first()
        )

    return run_write_tx(db_path, _tx)


def get_site_detail(db_path: Any, site_id: str) -> dict[str, Any]:
    """Return site metadata, 5-part material accounting breakdown, plans, and site ledger."""
    def _q(conn: Connection) -> dict[str, Any]:
        site_row = conn.execute(
            text(
                """
                SELECT s.*, l.id AS location_id
                FROM project_sites s
                LEFT JOIN locations l ON l.site_id = s.id AND l.location_type = 'SITE'
                WHERE s.id = :sid
                """
            ),
            {"sid": site_id},
        ).mappings().first()
        if not site_row:
            raise NotFoundError("Project site not found.")
        site = dict(site_row)
        lid = site["location_id"]

        ledger_summary: dict[str, dict[str, Any]] = {}
        if lid:
            rows = conn.execute(
                text(
                    """
                    SELECT
                        m.id AS material_id, m.sku_code, m.name AS material_name,
                        m.uom, m.allow_decimal_qty,
                        COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled,
                        COALESCE((
                            SELECT sb.qty_milli FROM stock_balances sb
                            WHERE sb.location_id = :lid AND sb.material_id = m.id AND sb.stock_condition = 'USABLE'
                        ), 0) AS remaining_milli,
                        COALESCE((
                            SELECT SUM(sm.qty_milli) FROM stock_movements sm
                            WHERE sm.to_location_id = :lid AND sm.material_id = m.id
                              AND sm.movement_type IN ('DIRECT_TRANSFER', 'TRANSFER_IN', 'OPENING_BALANCE')
                        ), 0) AS issued_milli,
                        COALESCE((
                            SELECT SUM(sm.qty_milli) FROM stock_movements sm
                            WHERE sm.from_location_id = :lid AND sm.material_id = m.id
                              AND sm.movement_type = 'SITE_CONSUMPTION'
                        ), 0) AS consumed_milli,
                        COALESCE((
                            SELECT SUM(sm.total_cost_paise) FROM stock_movements sm
                            WHERE sm.from_location_id = :lid AND sm.material_id = m.id
                              AND sm.movement_type = 'SITE_CONSUMPTION'
                        ), 0) AS consumed_value_paise,
                        COALESCE((
                            SELECT SUM(sm.qty_milli) FROM stock_movements sm
                            WHERE sm.from_location_id = :lid AND sm.material_id = m.id
                              AND sm.movement_type IN ('SITE_RETURN', 'DAMAGE_MARKED', 'DIRECT_TRANSFER', 'TRANSFER_OUT')
                        ), 0) AS returned_milli
                    FROM materials m
                    LEFT JOIN material_valuation mv ON mv.material_id = m.id
                    WHERE EXISTS (
                        SELECT 1 FROM stock_balances sb
                        WHERE sb.location_id = :lid AND sb.material_id = m.id AND sb.qty_milli > 0
                    ) OR EXISTS (
                        SELECT 1 FROM stock_movements sm
                        WHERE (sm.to_location_id = :lid OR sm.from_location_id = :lid)
                          AND sm.material_id = m.id
                    )
                    ORDER BY m.sku_code ASC
                    """
                ),
                {"lid": lid},
            ).mappings().all()
            for r in rows:
                d = dict(r)
                d["held_value_paise"] = calc_total_cost_paise(d["remaining_milli"], d["wac_scaled"])
                ledger_summary[d["material_id"]] = d

        plans = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT p.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty
                    FROM site_material_plans p
                    JOIN materials m ON m.id = p.material_id
                    WHERE p.site_id = :sid
                    ORDER BY p.required_by_date ASC
                    """
                ),
                {"sid": site_id},
            ).mappings()
        ]

        movements = (
            [
                dict(r)
                for r in conn.execute(
                    text(
                        """
                        SELECT sm.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty,
                               fl.name AS from_location_name, tl.name AS to_location_name
                        FROM stock_movements sm
                        JOIN materials m ON m.id = sm.material_id
                        LEFT JOIN locations fl ON fl.id = sm.from_location_id
                        LEFT JOIN locations tl ON tl.id = sm.to_location_id
                        WHERE sm.to_location_id = :lid OR sm.from_location_id = :lid
                        ORDER BY sm.movement_at DESC, sm.created_at DESC
                        LIMIT 100
                        """
                    ),
                    {"lid": lid},
                ).mappings()
            ]
            if lid
            else []
        )

        rows_list = list(ledger_summary.values())
        return {
            "site": site,
            "materials": rows_list,
            "plans": plans,
            "movements": movements,
            "held_value_paise": sum(int(x["held_value_paise"]) for x in rows_list),
            "consumed_value_paise": sum(int(x["consumed_value_paise"]) for x in rows_list),
        }

    return run_read(db_path, _q)
