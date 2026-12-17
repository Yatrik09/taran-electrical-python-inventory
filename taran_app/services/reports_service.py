"""Operational KPIs, real-time analytics, filtered reports, and Admin governance queries."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import DEMO_REFERENCE_DATE, ROLE_PERMISSIONS, ActorContext, Permission
from taran_app.db import run_read, run_write_tx
from taran_app.services.common import (
    ValidationError,
    calc_total_cost_paise,
    record_audit_log,
    require_permission,
)


def get_dashboard_overview(db_path: Any) -> dict[str, Any]:
    """Assemble live operational KPIs, monthly trend, category value, site usage & attention lists."""
    def _q(conn: Connection) -> dict[str, Any]:
        company = dict(
            conn.execute(text("SELECT * FROM company_settings WHERE id = 1")).mappings().first()
        )
        ref_date = company.get("demo_reference_date") or DEMO_REFERENCE_DATE.isoformat()

        total_skus = int(
            conn.execute(text("SELECT COUNT(*) FROM materials WHERE is_active = 1")).scalar() or 0
        )
        active_sites = int(
            conn.execute(text("SELECT COUNT(*) FROM project_sites WHERE status = 'ACTIVE'")).scalar() or 0
        )
        pending_pos = int(
            conn.execute(
                text(
                    "SELECT COUNT(*) FROM purchase_orders WHERE status IN ('DRAFT', 'APPROVED', 'SENT', 'PARTIALLY_RECEIVED')"
                )
            ).scalar()
            or 0
        )
        pending_recs = int(
            conn.execute(
                text("SELECT COUNT(*) FROM procurement_recommendations WHERE status = 'PENDING_REVIEW'")
            ).scalar()
            or 0
        )
        quarantined_skus = int(
            conn.execute(
                text(
                    "SELECT COUNT(DISTINCT material_id) FROM stock_balances WHERE stock_condition = 'DAMAGED' AND qty_milli > 0"
                )
            ).scalar()
            or 0
        )

        # Usable inventory value (company-wide WAC, excludes DAMAGED quarantine)
        usable_rows = conn.execute(
            text(
                """
                SELECT sb.qty_milli,
                       COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled
                FROM stock_balances sb
                JOIN materials m ON m.id = sb.material_id
                LEFT JOIN material_valuation mv ON mv.material_id = m.id
                WHERE sb.stock_condition = 'USABLE' AND sb.qty_milli > 0 AND m.is_active = 1
                """
            )
        ).mappings().all()
        usable_value_paise = sum(calc_total_cost_paise(r["qty_milli"], r["wac_scaled"]) for r in usable_rows)

        # Outstanding supplier dues (invoices POSTED / PARTIALLY_PAID)
        inv_rows = conn.execute(
            text(
                """
                SELECT i.id, i.invoice_number, i.invoice_date, i.due_date, i.total_paise, i.status,
                       s.name AS supplier_name,
                       COALESCE((
                           SELECT SUM(pa.allocated_paise)
                           FROM payment_allocations pa
                           JOIN supplier_payments sp ON sp.id = pa.payment_id
                           WHERE pa.invoice_id = i.id AND sp.status = 'POSTED'
                       ), 0) AS paid_paise
                FROM supplier_invoices i
                JOIN suppliers s ON s.id = i.supplier_id
                WHERE i.status IN ('POSTED', 'PARTIALLY_PAID')
                ORDER BY i.due_date ASC, i.invoice_date ASC
                """
            )
        ).mappings().all()
        open_invoices = []
        outstanding_paise = 0
        for r in inv_rows:
            d = dict(r)
            rem = max(0, int(d["total_paise"]) - int(d["paid_paise"]))
            outstanding_paise += rem
            d["outstanding_paise"] = rem
            d["is_overdue"] = bool(d["due_date"] and d["due_date"] < ref_date)
            open_invoices.append(d)

        # Critical Low Stock at WAREHOUSE scope (site stock does NOT count as warehouse usable stock!)
        low_rows = conn.execute(
            text(
                """
                WITH wh AS (
                    SELECT m.id, m.sku_code, m.name, m.brand, m.uom, m.allow_decimal_qty,
                           m.min_stock_milli, m.reorder_milli,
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
                )
                SELECT * FROM wh
                WHERE usable_wh_milli <= min_stock_milli
                ORDER BY usable_wh_milli ASC, (min_stock_milli - usable_wh_milli) DESC
                """
            )
        ).mappings().all()
        low_stock_items = [dict(r) for r in low_rows]

        # Category valuation breakdown
        conn.execute(
            text(
                """
                SELECT mc.code AS category_code, mc.name AS category_name,
                       COUNT(DISTINCT m.id) AS sku_count,
                       sb.qty_milli,
                       COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled,
                       sb.stock_condition
                FROM material_categories mc
                LEFT JOIN materials m ON m.category_id = mc.id AND m.is_active = 1
                LEFT JOIN stock_balances sb ON sb.material_id = m.id AND sb.qty_milli > 0
                LEFT JOIN material_valuation mv ON mv.material_id = m.id
                WHERE mc.is_active = 1
                """
            )
        ).mappings().all()
        # Aggregate cleanly by category
        cat_map: dict[str, dict[str, Any]] = {}
        cat_skus: dict[str, set[str]] = {}
        all_mat_cats = conn.execute(
            text(
                """
                SELECT m.id, mc.code AS category_code, mc.name AS category_name,
                       sb.qty_milli, sb.stock_condition,
                       COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled
                FROM materials m
                JOIN material_categories mc ON mc.id = m.category_id
                LEFT JOIN stock_balances sb ON sb.material_id = m.id AND sb.qty_milli > 0
                LEFT JOIN material_valuation mv ON mv.material_id = m.id
                WHERE m.is_active = 1
                """
            )
        ).mappings().all()
        for r in all_mat_cats:
            code = r["category_code"]
            if code not in cat_map:
                cat_map[code] = {
                    "category_code": code,
                    "category_name": r["category_name"],
                    "sku_count": 0,
                    "usable_value_paise": 0,
                }
                cat_skus[code] = set()
            cat_skus[code].add(r["id"])
            if r["qty_milli"] and r["stock_condition"] == "USABLE":
                cat_map[code]["usable_value_paise"] += calc_total_cost_paise(r["qty_milli"], r["wac_scaled"])
        for code, st in cat_skus.items():
            cat_map[code]["sku_count"] = len(st)
        category_valuation = sorted(
            cat_map.values(), key=lambda x: (x["usable_value_paise"], x["sku_count"]), reverse=True
        )[:10]

        # Monthly inward vs consumption value (last 6 months based on movement_at)
        monthly_rows = conn.execute(
            text(
                """
                SELECT strftime('%Y-%m', movement_at) AS month_ym,
                       SUM(CASE WHEN movement_type IN ('INWARD_GRN', 'OPENING_BALANCE') THEN total_cost_paise ELSE 0 END) AS inward_paise,
                       SUM(CASE WHEN movement_type = 'SITE_CONSUMPTION' THEN total_cost_paise ELSE 0 END) AS consumption_paise
                FROM stock_movements
                GROUP BY strftime('%Y-%m', movement_at)
                ORDER BY month_ym ASC
                """
            )
        ).mappings().all()
        monthly_activity = []
        for r in monthly_rows[-6:]:
            ym = r["month_ym"]
            label = datetime.strptime(f"{ym}-01", "%Y-%m-%d").strftime("%b %y")
            monthly_activity.append(
                {
                    "month_ym": ym,
                    "month_label": label,
                    "inward_paise": int(r["inward_paise"] or 0),
                    "consumption_paise": int(r["consumption_paise"] or 0),
                }
            )

        # Site usage & holding summary
        site_rows = conn.execute(
            text(
                """
                SELECT s.id AS site_id, s.site_code, s.name AS site_name, s.status,
                       l.id AS location_id,
                       COALESCE((
                           SELECT SUM(sm.total_cost_paise)
                           FROM stock_movements sm
                           WHERE sm.from_location_id = l.id AND sm.movement_type = 'SITE_CONSUMPTION'
                       ), 0) AS consumed_value_paise
                FROM project_sites s
                LEFT JOIN locations l ON l.site_id = s.id AND l.location_type = 'SITE'
                WHERE s.status <> 'ARCHIVED'
                ORDER BY consumed_value_paise DESC, s.site_code ASC
                """
            )
        ).mappings().all()
        site_usage = []
        for r in site_rows:
            d = dict(r)
            held_p = 0
            if d["location_id"]:
                held_bals = conn.execute(
                    text(
                        """
                        SELECT sb.qty_milli,
                               COALESCE(mv.weighted_avg_cost_scaled, m.standard_rate_paise * 100) AS wac_scaled
                        FROM stock_balances sb
                        JOIN materials m ON m.id = sb.material_id
                        LEFT JOIN material_valuation mv ON mv.material_id = m.id
                        WHERE sb.location_id = :lid AND sb.stock_condition = 'USABLE' AND sb.qty_milli > 0
                        """
                    ),
                    {"lid": d["location_id"]},
                ).mappings().all()
                held_p = sum(calc_total_cost_paise(x["qty_milli"], x["wac_scaled"]) for x in held_bals)
            d["held_value_paise"] = held_p
            site_usage.append(d)

        # Top consumed SKUs by value (keeps UOM separate on qty display)
        top_consumed = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT m.id AS material_id, m.sku_code, m.name AS material_name, m.brand, m.uom,
                           m.allow_decimal_qty,
                           SUM(sm.qty_milli) AS consumed_milli,
                           SUM(sm.total_cost_paise) AS consumed_value_paise
                    FROM stock_movements sm
                    JOIN materials m ON m.id = sm.material_id
                    WHERE sm.movement_type = 'SITE_CONSUMPTION'
                    GROUP BY m.id, m.sku_code, m.name, m.brand, m.uom, m.allow_decimal_qty
                    ORDER BY consumed_value_paise DESC
                    LIMIT 8
                    """
                )
            ).mappings()
        ]

        recent_movements = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT sm.*, m.sku_code, m.name AS material_name, m.uom, m.allow_decimal_qty
                    FROM stock_movements sm
                    JOIN materials m ON m.id = sm.material_id
                    ORDER BY sm.movement_at DESC, sm.created_at DESC
                    LIMIT 12
                    """
                )
            ).mappings()
        ]

        return {
            "company": company,
            "kpis": {
                "total_skus": total_skus,
                "low_stock_count": len(low_stock_items),
                "usable_value_paise": usable_value_paise,
                "active_sites": active_sites,
                "pending_pos": pending_pos,
                "pending_recommendations": pending_recs,
                "outstanding_paise": outstanding_paise,
                "quarantined_skus": quarantined_skus,
            },
            "category_valuation": category_valuation,
            "monthly_activity": monthly_activity,
            "site_usage_summary": site_usage,
            "top_consumed_materials": top_consumed,
            "low_stock_items": low_stock_items,
            "open_invoices": open_invoices,
            "recent_movements": recent_movements,
        }

    return run_read(db_path, _q)


def query_filtered_ledger_report(
    db_path: Any,
    *,
    material_id: str | None = None,
    location_id: str | None = None,
    movement_type: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        clauses = ["1=1"]
        params: dict[str, Any] = {}
        if material_id:
            clauses.append("sm.material_id = :mid")
            params["mid"] = material_id
        if location_id:
            clauses.append("(sm.from_location_id = :lid OR sm.to_location_id = :lid)")
            params["lid"] = location_id
        if movement_type:
            clauses.append("sm.movement_type = :mt")
            params["mt"] = movement_type
        if date_from:
            clauses.append("substr(sm.movement_at, 1, 10) >= :df")
            params["df"] = date_from
        if date_to:
            clauses.append("substr(sm.movement_at, 1, 10) <= :dt")
            params["dt"] = date_to

        return [
            dict(r)
            for r in conn.execute(
                text(
                    f"""
                    SELECT sm.*, m.sku_code, m.name AS material_name, m.brand, m.uom,
                           m.allow_decimal_qty, fl.name AS from_location_name,
                           tl.name AS to_location_name
                    FROM stock_movements sm
                    JOIN materials m ON m.id = sm.material_id
                    LEFT JOIN locations fl ON fl.id = sm.from_location_id
                    LEFT JOIN locations tl ON tl.id = sm.to_location_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY sm.movement_at DESC, sm.created_at DESC
                    LIMIT 500
                    """
                ),
                params,
            ).mappings()
        ]

    return run_read(db_path, _q)


def list_audit_logs(db_path: Any, *, actor: ActorContext, entity_type: str | None = None) -> list[dict[str, Any]]:
    require_permission(actor, Permission.AUDIT_READ)
    def _q(conn: Connection) -> list[dict[str, Any]]:
        clause = "entity_type = :et" if entity_type else "1=1"
        params = {"et": entity_type} if entity_type else {}
        return [
            dict(r)
            for r in conn.execute(
                text(f"SELECT * FROM audit_logs WHERE {clause} ORDER BY created_at DESC LIMIT 150"),
                params,
            ).mappings()
        ]

    return run_read(db_path, _q)


def list_users(db_path: Any, *, actor: ActorContext) -> list[dict[str, Any]]:
    require_permission(actor, Permission.USERS_READ)
    return run_read(
        db_path,
        lambda c: [
            dict(r)
            for r in c.execute(
                text("SELECT * FROM user_profiles WHERE is_active = 1 ORDER BY role ASC, full_name ASC")
            ).mappings()
        ],
    )


def get_permission_matrix() -> dict[str, list[str]]:
    return {r.value: sorted(p.value for p in perms) for r, perms in ROLE_PERMISSIONS.items()}


def update_company_settings(
    db_path: Any,
    *,
    company_name: str,
    wordmark_text: str,
    tagline: str,
    gstin: str | None = None,
    address: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    reason: str,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.COMPANY_UPDATE)
    if not company_name.strip() or not wordmark_text.strip():
        raise ValidationError("Company name and wordmark text cannot be empty.")
    if not reason or len(reason.strip()) < 3:
        raise ValidationError("Reason is required for company settings updates.")

    def _tx(conn: Connection) -> dict[str, Any]:
        before = dict(conn.execute(text("SELECT * FROM company_settings WHERE id = 1")).mappings().first())
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                """
                UPDATE company_settings
                SET company_name = :cn, wordmark_text = :wt, tagline = :tg,
                    gstin = :gst, address = :addr, phone = :ph, email = :em,
                    updated_at = :uat
                WHERE id = 1
                """
            ),
            {
                "cn": company_name.strip(),
                "wt": wordmark_text.strip(),
                "tg": tagline.strip(),
                "gst": gstin.strip() if gstin else None,
                "addr": address.strip() if address else None,
                "ph": phone.strip() if phone else None,
                "em": email.strip() if email else None,
                "uat": now_iso,
            },
        )
        after = dict(conn.execute(text("SELECT * FROM company_settings WHERE id = 1")).mappings().first())
        record_audit_log(
            conn,
            actor=actor,
            action="COMPANY_SETTINGS_UPDATED",
            entity_type="company_settings",
            entity_id="company_settings",
            reason=reason.strip(),
            before_state={"company_name": before["company_name"], "tagline": before["tagline"]},
            after_state={"company_name": after["company_name"], "tagline": after["tagline"]},
        )
        return after

    return run_write_tx(db_path, _tx)
