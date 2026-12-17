"""SQLAlchemy 2.0 SQLite engine, BEGIN IMMEDIATE write strategy, schema DDL & triggers."""

from __future__ import annotations

import random
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.pool import NullPool

from taran_app.config import DEMO_REFERENCE_DATE, MAX_SQLITE_WRITE_RETRIES

T = TypeVar("T")

SCHEMA_VERSION = "1.0.0-sqlite"

SQLITE_DDL_STATEMENTS: list[str] = [
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version TEXT PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS company_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        company_name TEXT NOT NULL DEFAULT 'TARAN ELECTRICAL',
        wordmark_text TEXT NOT NULL DEFAULT 'TARAN ELECTRICAL',
        tagline TEXT NOT NULL DEFAULT 'Inventory & Project Operations',
        gstin TEXT,
        address TEXT,
        phone TEXT,
        email TEXT,
        currency TEXT NOT NULL DEFAULT 'INR',
        valuation_method TEXT NOT NULL DEFAULT 'WEIGHTED_AVERAGE_COST'
            CHECK (valuation_method IN ('WEIGHTED_AVERAGE_COST')),
        environment_mode TEXT NOT NULL DEFAULT 'DEMO'
            CHECK (environment_mode IN ('DEMO', 'LOCAL_OWNER')),
        po_prefix TEXT NOT NULL DEFAULT 'TE-PO',
        grn_prefix TEXT NOT NULL DEFAULT 'TE-GRN',
        challan_prefix TEXT NOT NULL DEFAULT 'TE-DC',
        transfer_prefix TEXT NOT NULL DEFAULT 'TE-TRF',
        demo_reference_date TEXT NOT NULL DEFAULT '2026-12-17',
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_profiles (
        id TEXT PRIMARY KEY,
        full_name TEXT NOT NULL,
        email TEXT NOT NULL UNIQUE,
        phone TEXT,
        role TEXT NOT NULL CHECK (role IN ('ADMIN', 'STOREKEEPER')),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_profiles_role_active ON user_profiles (role, is_active)",
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id TEXT PRIMARY KEY,
        actor_id TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        actor_email TEXT,
        actor_role TEXT,
        action TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        document_ref TEXT,
        reason TEXT,
        before_state_json TEXT,
        after_state_json TEXT,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs (entity_type, entity_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs (actor_id, created_at DESC)",
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
    BEFORE UPDATE ON audit_logs
    BEGIN
        SELECT RAISE(ABORT, 'Table audit_logs is append-only; UPDATE is not allowed');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_delete
    BEFORE DELETE ON audit_logs
    BEGIN
        SELECT RAISE(ABORT, 'Table audit_logs is append-only; DELETE is not allowed');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_hash TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('IN_PROGRESS', 'COMPLETED')),
        response_json TEXT,
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        UNIQUE (workspace_id, scope, idempotency_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS material_categories (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL UNIQUE,
        description TEXT,
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS materials (
        id TEXT PRIMARY KEY,
        category_id TEXT NOT NULL REFERENCES material_categories(id) ON DELETE RESTRICT,
        sku_code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        brand TEXT NOT NULL,
        uom TEXT NOT NULL CHECK (uom IN ('nos', 'mtr', 'coil', 'box', 'set', 'kg', 'pack')),
        allow_decimal_qty INTEGER NOT NULL DEFAULT 0 CHECK (allow_decimal_qty IN (0, 1)),
        voltage_rating TEXT,
        current_rating_amps_x100 INTEGER CHECK (current_rating_amps_x100 IS NULL OR current_rating_amps_x100 > 0),
        poles TEXT,
        core_count INTEGER CHECK (core_count IS NULL OR core_count > 0),
        cross_section_sqmm_x100 INTEGER CHECK (cross_section_sqmm_x100 IS NULL OR cross_section_sqmm_x100 > 0),
        armoured INTEGER CHECK (armoured IS NULL OR armoured IN (0, 1)),
        hsn_code TEXT,
        gst_rate_bps INTEGER NOT NULL DEFAULT 1800 CHECK (gst_rate_bps >= 0 AND gst_rate_bps <= 2800),
        extra_specs_json TEXT NOT NULL DEFAULT '{}',
        min_stock_milli INTEGER NOT NULL DEFAULT 0 CHECK (min_stock_milli >= 0),
        reorder_milli INTEGER NOT NULL DEFAULT 0 CHECK (reorder_milli >= 0),
        lead_time_days INTEGER NOT NULL DEFAULT 7 CHECK (lead_time_days >= 0),
        standard_rate_paise INTEGER NOT NULL DEFAULT 0 CHECK (standard_rate_paise >= 0),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        is_demo_record INTEGER NOT NULL DEFAULT 1 CHECK (is_demo_record IN (0, 1)),
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CONSTRAINT chk_materials_uom_decimal_consistency CHECK (
            (uom NOT IN ('nos', 'coil', 'box', 'set', 'pack') OR allow_decimal_qty = 0)
            AND (
                allow_decimal_qty = 1 OR (
                    (min_stock_milli % 1000) = 0
                    AND (reorder_milli % 1000) = 0
                )
            )
        )
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_materials_category_active ON materials (category_id, is_active)",
    "CREATE INDEX IF NOT EXISTS idx_materials_brand ON materials (brand)",
    """
    CREATE TABLE IF NOT EXISTS material_valuation (
        material_id TEXT PRIMARY KEY REFERENCES materials(id) ON DELETE RESTRICT,
        qty_total_milli INTEGER NOT NULL DEFAULT 0 CHECK (qty_total_milli >= 0),
        total_value_paise INTEGER NOT NULL DEFAULT 0 CHECK (total_value_paise >= 0),
        weighted_avg_cost_scaled INTEGER NOT NULL DEFAULT 0 CHECK (weighted_avg_cost_scaled >= 0),
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_sites (
        id TEXT PRIMARY KEY,
        site_code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        client_name TEXT,
        location_address TEXT,
        project_type TEXT,
        site_engineer TEXT,
        status TEXT NOT NULL DEFAULT 'PLANNED'
            CHECK (status IN ('PLANNED', 'ACTIVE', 'ON_HOLD', 'COMPLETED', 'ARCHIVED')),
        start_date TEXT,
        expected_end_date TEXT,
        actual_end_date TEXT,
        archived_at TEXT,
        archived_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        is_demo_record INTEGER NOT NULL DEFAULT 1 CHECK (is_demo_record IN (0, 1)),
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_project_sites_no_delete
    BEFORE DELETE ON project_sites
    BEGIN
        SELECT RAISE(ABORT, 'Project sites cannot be permanently deleted; resolve stock/transfers and archive instead');
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS locations (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        location_type TEXT NOT NULL CHECK (location_type IN ('WAREHOUSE', 'SITE', 'IN_TRANSIT', 'QUARANTINE')),
        site_id TEXT REFERENCES project_sites(id) ON DELETE RESTRICT,
        is_default INTEGER NOT NULL DEFAULT 0 CHECK (is_default IN (0, 1)),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at TEXT NOT NULL,
        CONSTRAINT chk_location_site_link CHECK (
            (location_type = 'SITE' AND site_id IS NOT NULL)
            OR (location_type <> 'SITE')
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_balances (
        id TEXT PRIMARY KEY,
        location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE RESTRICT,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        stock_condition TEXT NOT NULL CHECK (stock_condition IN ('USABLE', 'DAMAGED')),
        qty_milli INTEGER NOT NULL DEFAULT 0 CHECK (qty_milli >= 0),
        updated_at TEXT NOT NULL,
        UNIQUE (location_id, material_id, stock_condition)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_stock_balances_material ON stock_balances (material_id, stock_condition)",
    """
    CREATE TABLE IF NOT EXISTS stock_movements (
        id TEXT PRIMARY KEY,
        movement_no TEXT NOT NULL UNIQUE,
        movement_type TEXT NOT NULL CHECK (movement_type IN (
            'OPENING_BALANCE',
            'INWARD_GRN',
            'TRANSFER_OUT',
            'TRANSFER_IN',
            'DIRECT_TRANSFER',
            'SITE_CONSUMPTION',
            'SITE_RETURN',
            'DAMAGE_MARKED',
            'ADJUSTMENT_IN',
            'ADJUSTMENT_OUT',
            'REVERSAL'
        )),
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        from_location_id TEXT REFERENCES locations(id) ON DELETE RESTRICT,
        to_location_id TEXT REFERENCES locations(id) ON DELETE RESTRICT,
        stock_condition TEXT NOT NULL DEFAULT 'USABLE' CHECK (stock_condition IN ('USABLE', 'DAMAGED')),
        qty_milli INTEGER NOT NULL CHECK (qty_milli > 0),
        unit_cost_scaled INTEGER NOT NULL DEFAULT 0 CHECK (unit_cost_scaled >= 0),
        total_cost_paise INTEGER NOT NULL DEFAULT 0 CHECK (total_cost_paise >= 0),
        document_type TEXT NOT NULL,
        document_id TEXT NOT NULL,
        document_ref TEXT NOT NULL,
        reversal_of_movement_id TEXT REFERENCES stock_movements(id) ON DELETE RESTRICT,
        reason TEXT,
        movement_at TEXT NOT NULL,
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_material_time ON stock_movements (material_id, movement_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_type_time ON stock_movements (movement_type, movement_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_stock_movements_document ON stock_movements (document_type, document_id)",
    """
    CREATE TRIGGER IF NOT EXISTS trg_stock_movements_no_update
    BEFORE UPDATE ON stock_movements
    BEGIN
        SELECT RAISE(ABORT, 'Table stock_movements is append-only; UPDATE is not allowed');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_stock_movements_no_delete
    BEFORE DELETE ON stock_movements
    BEGIN
        SELECT RAISE(ABORT, 'Table stock_movements is append-only; DELETE is not allowed');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_stock_movements_discrete_qty
    BEFORE INSERT ON stock_movements
    BEGIN
        SELECT CASE
            WHEN (
                SELECT allow_decimal_qty FROM materials WHERE id = NEW.material_id
            ) = 0 AND (NEW.qty_milli % 1000) <> 0
            THEN RAISE(ABORT, 'Discrete electrical SKU requires whole-number quantities')
        END;
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_transfers (
        id TEXT PRIMARY KEY,
        transfer_no TEXT NOT NULL UNIQUE,
        from_location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE RESTRICT,
        to_location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE RESTRICT,
        status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (status IN ('DRAFT', 'IN_TRANSIT', 'RECEIVED', 'CANCELLED')),
        requires_receipt_confirmation INTEGER NOT NULL DEFAULT 1 CHECK (requires_receipt_confirmation IN (0, 1)),
        dispatched_at TEXT,
        received_at TEXT,
        notes TEXT,
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        CONSTRAINT chk_transfer_distinct_locations CHECK (from_location_id <> to_location_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_transfer_lines (
        id TEXT PRIMARY KEY,
        transfer_id TEXT NOT NULL REFERENCES stock_transfers(id) ON DELETE CASCADE,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        qty_dispatched_milli INTEGER NOT NULL CHECK (qty_dispatched_milli > 0),
        qty_received_usable_milli INTEGER NOT NULL DEFAULT 0 CHECK (qty_received_usable_milli >= 0),
        qty_received_damaged_milli INTEGER NOT NULL DEFAULT 0 CHECK (qty_received_damaged_milli >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS site_material_plans (
        id TEXT PRIMARY KEY,
        site_id TEXT NOT NULL REFERENCES project_sites(id) ON DELETE RESTRICT,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        planned_milli INTEGER NOT NULL CHECK (planned_milli > 0),
        required_by_date TEXT NOT NULL,
        notes TEXT,
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_site_material_plans_site_date ON site_material_plans (site_id, required_by_date)",
    """
    CREATE TABLE IF NOT EXISTS suppliers (
        id TEXT PRIMARY KEY,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        gstin TEXT,
        contact_person TEXT,
        phone TEXT,
        email TEXT,
        address TEXT,
        payment_terms_days INTEGER NOT NULL DEFAULT 30 CHECK (payment_terms_days >= 0),
        is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        is_demo_record INTEGER NOT NULL DEFAULT 1 CHECK (is_demo_record IN (0, 1)),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS purchase_orders (
        id TEXT PRIMARY KEY,
        po_number TEXT NOT NULL UNIQUE,
        supplier_id TEXT NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
        warehouse_location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE RESTRICT,
        status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (status IN ('DRAFT', 'APPROVED', 'SENT', 'PARTIALLY_RECEIVED', 'RECEIVED', 'CANCELLED')),
        order_date TEXT NOT NULL,
        expected_delivery_date TEXT,
        subtotal_paise INTEGER NOT NULL DEFAULT 0 CHECK (subtotal_paise >= 0),
        tax_total_paise INTEGER NOT NULL DEFAULT 0 CHECK (tax_total_paise >= 0),
        grand_total_paise INTEGER NOT NULL DEFAULT 0 CHECK (grand_total_paise >= 0),
        notes TEXT,
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        approved_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        approved_at TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS purchase_order_lines (
        id TEXT PRIMARY KEY,
        po_id TEXT NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        ordered_milli INTEGER NOT NULL CHECK (ordered_milli > 0),
        unit_rate_paise INTEGER NOT NULL CHECK (unit_rate_paise >= 0),
        gst_rate_bps INTEGER NOT NULL DEFAULT 1800 CHECK (gst_rate_bps >= 0),
        line_total_paise INTEGER NOT NULL CHECK (line_total_paise >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS goods_receipts (
        id TEXT PRIMARY KEY,
        grn_number TEXT NOT NULL UNIQUE,
        po_id TEXT REFERENCES purchase_orders(id) ON DELETE RESTRICT,
        supplier_id TEXT NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
        warehouse_location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE RESTRICT,
        status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'POSTED', 'REVERSED')),
        supplier_challan_no TEXT,
        received_date TEXT NOT NULL,
        posted_at TEXT,
        notes TEXT,
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS goods_receipt_lines (
        id TEXT PRIMARY KEY,
        grn_id TEXT NOT NULL REFERENCES goods_receipts(id) ON DELETE CASCADE,
        po_line_id TEXT REFERENCES purchase_order_lines(id) ON DELETE RESTRICT,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        received_milli INTEGER NOT NULL CHECK (received_milli > 0),
        accepted_milli INTEGER NOT NULL CHECK (accepted_milli >= 0),
        damaged_milli INTEGER NOT NULL DEFAULT 0 CHECK (damaged_milli >= 0),
        rejected_milli INTEGER NOT NULL DEFAULT 0 CHECK (rejected_milli >= 0),
        unit_cost_paise INTEGER NOT NULL CHECK (unit_cost_paise >= 0),
        CONSTRAINT chk_grn_line_qty_split CHECK (accepted_milli + damaged_milli + rejected_milli = received_milli)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS supplier_invoices (
        id TEXT PRIMARY KEY,
        invoice_number TEXT NOT NULL,
        supplier_id TEXT NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
        po_id TEXT REFERENCES purchase_orders(id) ON DELETE RESTRICT,
        goods_receipt_id TEXT REFERENCES goods_receipts(id) ON DELETE RESTRICT,
        invoice_date TEXT NOT NULL,
        due_date TEXT,
        subtotal_paise INTEGER NOT NULL CHECK (subtotal_paise >= 0),
        tax_paise INTEGER NOT NULL DEFAULT 0 CHECK (tax_paise >= 0),
        total_paise INTEGER NOT NULL CHECK (total_paise >= 0),
        status TEXT NOT NULL DEFAULT 'DRAFT'
            CHECK (status IN ('DRAFT', 'POSTED', 'PARTIALLY_PAID', 'PAID', 'VOID')),
        created_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        UNIQUE (supplier_id, invoice_number)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS supplier_invoice_lines (
        id TEXT PRIMARY KEY,
        invoice_id TEXT NOT NULL REFERENCES supplier_invoices(id) ON DELETE CASCADE,
        goods_receipt_line_id TEXT REFERENCES goods_receipt_lines(id) ON DELETE RESTRICT,
        po_line_id TEXT REFERENCES purchase_order_lines(id) ON DELETE RESTRICT,
        material_id TEXT REFERENCES materials(id) ON DELETE RESTRICT,
        description TEXT NOT NULL,
        invoiced_milli INTEGER NOT NULL CHECK (invoiced_milli > 0),
        unit_rate_paise INTEGER NOT NULL CHECK (unit_rate_paise >= 0),
        tax_paise INTEGER NOT NULL DEFAULT 0 CHECK (tax_paise >= 0),
        line_total_paise INTEGER NOT NULL CHECK (line_total_paise >= 0)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS supplier_payments (
        id TEXT PRIMARY KEY,
        payment_number TEXT NOT NULL UNIQUE,
        supplier_id TEXT NOT NULL REFERENCES suppliers(id) ON DELETE RESTRICT,
        payment_date TEXT NOT NULL,
        amount_paise INTEGER NOT NULL CHECK (amount_paise > 0),
        payment_mode TEXT NOT NULL CHECK (payment_mode IN ('NEFT', 'RTGS', 'IMPS', 'UPI', 'CHEQUE', 'CASH')),
        reference_no TEXT,
        status TEXT NOT NULL DEFAULT 'POSTED' CHECK (status IN ('POSTED', 'VOID')),
        notes TEXT,
        recorded_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS payment_allocations (
        id TEXT PRIMARY KEY,
        payment_id TEXT NOT NULL REFERENCES supplier_payments(id) ON DELETE RESTRICT,
        invoice_id TEXT NOT NULL REFERENCES supplier_invoices(id) ON DELETE RESTRICT,
        allocated_paise INTEGER NOT NULL CHECK (allocated_paise > 0),
        created_at TEXT NOT NULL,
        UNIQUE (payment_id, invoice_id)
    )
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_payment_allocations_guard
    BEFORE INSERT ON payment_allocations
    BEGIN
        SELECT CASE
            WHEN (
                SELECT COALESCE(SUM(pa.allocated_paise), 0)
                FROM payment_allocations pa
                JOIN supplier_payments sp ON sp.id = pa.payment_id
                WHERE pa.invoice_id = NEW.invoice_id AND sp.status = 'POSTED'
            ) + NEW.allocated_paise > (
                SELECT total_paise FROM supplier_invoices WHERE id = NEW.invoice_id
            )
            THEN RAISE(ABORT, 'Payment allocation exceeds supplier invoice total')
        END;
        SELECT CASE
            WHEN (
                SELECT COALESCE(SUM(allocated_paise), 0)
                FROM payment_allocations WHERE payment_id = NEW.payment_id
            ) + NEW.allocated_paise > (
                SELECT amount_paise FROM supplier_payments WHERE id = NEW.payment_id
            )
            THEN RAISE(ABORT, 'Total allocations exceed payment amount')
        END;
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_reconciliations (
        id TEXT PRIMARY KEY,
        reconciliation_no TEXT NOT NULL UNIQUE,
        location_id TEXT NOT NULL REFERENCES locations(id) ON DELETE RESTRICT,
        stock_condition TEXT NOT NULL DEFAULT 'USABLE' CHECK (stock_condition IN ('USABLE', 'DAMAGED')),
        status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'SUBMITTED', 'APPROVED', 'REJECTED')),
        reason TEXT NOT NULL,
        counted_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        approved_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        counted_at TEXT NOT NULL,
        approved_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_reconciliation_lines (
        id TEXT PRIMARY KEY,
        reconciliation_id TEXT NOT NULL REFERENCES stock_reconciliations(id) ON DELETE CASCADE,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        system_qty_snapshot_milli INTEGER NOT NULL CHECK (system_qty_snapshot_milli >= 0),
        physical_qty_milli INTEGER NOT NULL CHECK (physical_qty_milli >= 0),
        variance_milli INTEGER NOT NULL,
        remarks TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ml_model_runs (
        id TEXT PRIMARY KEY,
        model_mode TEXT NOT NULL CHECK (model_mode IN ('DEMO_MODEL', 'REAL_MODEL')),
        candidate_family TEXT NOT NULL,
        version_tag TEXT NOT NULL UNIQUE,
        horizon_days INTEGER NOT NULL CHECK (horizon_days IN (14, 30, 60, 90)),
        cutoff_date TEXT NOT NULL,
        training_rows INTEGER NOT NULL CHECK (training_rows >= 0),
        feature_schema_hash TEXT NOT NULL,
        dependency_versions_json TEXT NOT NULL DEFAULT '{}',
        metrics_json TEXT NOT NULL DEFAULT '{}',
        baseline_comparison_json TEXT NOT NULL DEFAULT '{}',
        quantile_coverage_json TEXT,
        artifact_storage_path TEXT NOT NULL,
        artifact_sha256 TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
        trained_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        trained_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS demand_forecasts (
        id TEXT PRIMARY KEY,
        model_run_id TEXT REFERENCES ml_model_runs(id) ON DELETE SET NULL,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        forecast_mode TEXT NOT NULL CHECK (forecast_mode IN ('DEMO_MODEL', 'REAL_MODEL', 'RULE_FALLBACK')),
        horizon_days INTEGER NOT NULL CHECK (horizon_days IN (14, 30, 60, 90)),
        forecast_date TEXT NOT NULL,
        predicted_p50_milli INTEGER NOT NULL CHECK (predicted_p50_milli >= 0),
        predicted_p10_milli INTEGER CHECK (predicted_p10_milli IS NULL OR predicted_p10_milli >= 0),
        predicted_p90_milli INTEGER CHECK (predicted_p90_milli IS NULL OR predicted_p90_milli >= 0),
        metrics_context_json TEXT NOT NULL DEFAULT '{}',
        generated_at TEXT NOT NULL,
        CONSTRAINT chk_quantile_non_crossing CHECK (
            predicted_p10_milli IS NULL OR predicted_p90_milli IS NULL
            OR (predicted_p10_milli <= predicted_p50_milli AND predicted_p50_milli <= predicted_p90_milli)
        )
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS procurement_recommendations (
        id TEXT PRIMARY KEY,
        material_id TEXT NOT NULL REFERENCES materials(id) ON DELETE RESTRICT,
        forecast_id TEXT REFERENCES demand_forecasts(id) ON DELETE SET NULL,
        trigger_source TEXT NOT NULL CHECK (trigger_source IN ('MIN_STOCK_RULE', 'DEMAND_FORECAST', 'COMBINED')),
        usable_stock_snapshot_milli INTEGER NOT NULL CHECK (usable_stock_snapshot_milli >= 0),
        outstanding_po_snapshot_milli INTEGER NOT NULL CHECK (outstanding_po_snapshot_milli >= 0),
        recommended_milli INTEGER NOT NULL CHECK (recommended_milli > 0),
        approved_milli INTEGER CHECK (approved_milli IS NULL OR approved_milli > 0),
        suggested_supplier_id TEXT REFERENCES suppliers(id) ON DELETE SET NULL,
        status TEXT NOT NULL DEFAULT 'PENDING_REVIEW'
            CHECK (status IN ('PENDING_REVIEW', 'APPROVED', 'REJECTED', 'CONVERTED_TO_PO')),
        reviewed_by TEXT REFERENCES user_profiles(id) ON DELETE SET NULL,
        reviewed_at TEXT,
        review_notes TEXT,
        converted_po_id TEXT REFERENCES purchase_orders(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL
    )
    """,
]


def create_sqlite_engine(db_path: Path | str, *, readonly: bool = False) -> Engine:
    """Create a short-lived NullPool SQLAlchemy Engine enforcing SQLite FK & BEGIN IMMEDIATE."""
    resolved = Path(db_path).resolve()
    engine = create_engine(
        f"sqlite:///{resolved.as_posix()}",
        poolclass=NullPool,
        connect_args={"timeout": 10.0, "check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn: sqlite3.Connection, _record: object) -> None:
        dbapi_conn.isolation_level = None
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        if readonly:
            cur.execute("PRAGMA query_only=ON")
        cur.close()

    @event.listens_for(engine, "begin")
    def _on_begin(conn: Connection) -> None:
        if readonly:
            conn.exec_driver_sql("BEGIN")
        else:
            conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


def init_sqlite_schema(db_path: Path | str) -> None:
    """Initialize schema tables, triggers, constraints, and default company_settings row."""
    resolved = Path(db_path).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    engine = create_sqlite_engine(resolved, readonly=False)
    try:
        with engine.begin() as conn:
            fk_row = conn.exec_driver_sql("PRAGMA foreign_keys").fetchone()
            if not fk_row or fk_row[0] != 1:
                raise RuntimeError("PRAGMA foreign_keys=ON failed to activate on SQLite connection.")
            for stmt in SQLITE_DDL_STATEMENTS:
                conn.exec_driver_sql(stmt)
            conn.execute(
                text(
                    """
                    INSERT OR IGNORE INTO schema_migrations (version, applied_at)
                    VALUES (:ver, datetime('now'))
                    """
                ),
                {"ver": SCHEMA_VERSION},
            )
            conn.execute(
                text(
                    """
                    INSERT OR IGNORE INTO company_settings (
                        id, company_name, wordmark_text, tagline, environment_mode,
                        demo_reference_date, updated_at
                    )
                    VALUES (
                        1, 'TARAN ELECTRICAL', 'TARAN ELECTRICAL',
                        'Inventory & Project Operations', 'DEMO', :ref_date, datetime('now')
                    )
                    """
                ),
                {"ref_date": DEMO_REFERENCE_DATE.isoformat()},
            )
    finally:
        engine.dispose()


def _is_sqlite_busy(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def run_write_tx[T](db_path: Path | str, fn: Callable[[Connection], T]) -> T:
    """
    Execute an atomic write transaction inside BEGIN IMMEDIATE with bounded whole-operation retries
    on SQLITE_BUSY / locked contention.
    """
    last_exc: Exception | None = None
    for attempt in range(MAX_SQLITE_WRITE_RETRIES):
        engine = create_sqlite_engine(db_path, readonly=False)
        try:
            with engine.begin() as conn:
                return fn(conn)
        except OperationalError as exc:
            last_exc = exc
            if _is_sqlite_busy(exc) and attempt < MAX_SQLITE_WRITE_RETRIES - 1:
                time.sleep(0.02 * (attempt + 1) + random.uniform(0.0, 0.03))
                continue
            raise
        except IntegrityError:
            raise
        finally:
            engine.dispose()
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Unexpected transaction exit")


def run_read[T](db_path: Path | str, fn: Callable[[Connection], T]) -> T:
    """Run a short-lived read-only query against SQLite."""
    engine = create_sqlite_engine(db_path, readonly=True)
    try:
        with engine.connect() as conn:
            return fn(conn)
    finally:
        engine.dispose()


def verify_sqlite_integrity(db_path: Path | str) -> dict[str, object]:
    """Run PRAGMA foreign_keys, foreign_key_check, and integrity_check."""
    def _check(conn: Connection) -> dict[str, object]:
        fk_on = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
        fk_violations = conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
        integrity = conn.exec_driver_sql("PRAGMA integrity_check").scalar()
        return {
            "foreign_keys_enabled": fk_on == 1,
            "fk_violations": len(fk_violations),
            "integrity_check": integrity,
            "ok": (fk_on == 1 and len(fk_violations) == 0 and integrity == "ok"),
        }

    return run_read(db_path, _check)
