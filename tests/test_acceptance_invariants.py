"""Acceptance Scenarios A-L: Domain services, SQLite PRAGMAs, two-connection concurrency & atomic rollbacks."""

from __future__ import annotations

import threading
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError, IntegrityError

from taran_app.auth_sandbox import clone_sqlite_atomically
from taran_app.config import ActorContext, Role
from taran_app.db import run_write_tx, verify_sqlite_integrity
from taran_app.services import (
    finance_service,
    materials_service,
    procurement_service,
    reconciliation_service,
    sites_service,
)
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import (
    ConflictError,
    PermissionDeniedError,
    ValidationError,
    to_milli,
    to_paise,
)


@pytest.fixture(scope="module")
def golden_seed_db(session_seed_db: Path) -> Path:
    return session_seed_db


@pytest.fixture()
def work_db(golden_seed_db: Path, tmp_path: Path) -> Path:
    dest = tmp_path / "visitor_sandbox.sqlite"
    return clone_sqlite_atomically(golden_seed_db, dest)


def _admin(wid: str = "test-ws-admin") -> ActorContext:
    return ActorContext.for_role(
        role=Role.ADMIN,
        workspace_id=wid,
        user_id="demo-admin-00000001",
        email="demo.admin@taran-demo.local",
        full_name="Test Admin",
    )


def _storekeeper(wid: str = "test-ws-store") -> ActorContext:
    return ActorContext.for_role(
        role=Role.STOREKEEPER,
        workspace_id=wid,
        user_id="demo-store-00000002",
        email="demo.storekeeper@taran-demo.local",
        full_name="Test Storekeeper",
    )


def test_scenario_a_clean_seed_catalog_and_sqlite_integrity(work_db: Path) -> None:
    mats = materials_service.list_materials(work_db)
    cats = materials_service.list_categories(work_db)
    sups = procurement_service.list_suppliers(work_db)
    sites = sites_service.list_sites(work_db, include_archived=True)
    assert len(mats) == 90
    assert len(cats) == 20
    assert len(sups) == 5
    assert len(sites) == 6
    recon = inv_service.reconcile_ledger_totals(work_db)
    assert recon["is_balanced"] is True
    integ = verify_sqlite_integrity(work_db)
    assert integ["ok"] is True


def test_scenario_b_c_e_f_grn_idempotency_transfers_and_returns(work_db: Path) -> None:
    actor = _admin()
    cats = materials_service.list_categories(work_db)
    cat_mcb = next(c["id"] for c in cats if c["code"] == "SWITCHGEAR")
    locs = inv_service.list_locations(work_db)
    wh_id = next(l["id"] for l in locs if l["location_type"] == "WAREHOUSE")
    sup_id = procurement_service.list_suppliers(work_db)[0]["id"]

    # Create fresh discrete 32A MCB SKU & active site
    sku = materials_service.create_material(
        work_db,
        category_id=cat_mcb,
        sku_code="TEST-MCB-32DP",
        name="Test 32A 2P C-Curve MCB",
        brand="Schneider Electric",
        uom="nos",
        current_rating_amps=32,
        poles="DP",
        min_stock_level=80,
        reorder_qty=40,
        standard_rate=500,
        actor=actor,
    )
    site = sites_service.create_site(
        work_db,
        site_code="TEST-SITE-01",
        name="Test Gujarat Industrial Site",
        actor=actor,
    )
    site_loc = site["location_id"]

    # Scenario B: Receive 100 units via GRN + replay exact same idempotency_key
    grn1 = procurement_service.post_goods_receipt(
        work_db,
        idempotency_key="scen-b-grn-100",
        supplier_id=sup_id,
        warehouse_location_id=wh_id,
        received_date=date(2026, 12, 17),
        lines=[
            {
                "material_id": sku["id"],
                "received_milli": to_milli(100),
                "accepted_milli": to_milli(100),
                "damaged_milli": 0,
                "rejected_milli": 0,
                "unit_cost_paise": to_paise(500),
            }
        ],
        actor=actor,
    )
    assert grn1["replayed"] is False
    grn_replay = procurement_service.post_goods_receipt(
        work_db,
        idempotency_key="scen-b-grn-100",
        supplier_id=sup_id,
        warehouse_location_id=wh_id,
        received_date=date(2026, 12, 17),
        lines=[
            {
                "material_id": sku["id"],
                "received_milli": to_milli(100),
                "accepted_milli": to_milli(100),
                "damaged_milli": 0,
                "rejected_milli": 0,
                "unit_cost_paise": to_paise(500),
            }
        ],
        actor=actor,
    )
    assert grn_replay["replayed"] is True

    # Mismatched payload with same idempotency key raises ConflictError
    with pytest.raises(ConflictError):
        procurement_service.post_goods_receipt(
            work_db,
            idempotency_key="scen-b-grn-100",
            supplier_id=sup_id,
            warehouse_location_id=wh_id,
            received_date=date(2026, 12, 17),
            lines=[
                {
                    "material_id": sku["id"],
                    "received_milli": to_milli(99),
                    "accepted_milli": to_milli(99),
                    "damaged_milli": 0,
                    "rejected_milli": 0,
                    "unit_cost_paise": to_paise(500),
                }
            ],
            actor=actor,
        )

    # Scenario C: Dispatch 40 -> Site, Consume 25, Return 10 -> WH=70, Site=5, Consumed=25
    inv_service.post_transfer(
        work_db,
        idempotency_key="scen-c-trf-40",
        from_location_id=wh_id,
        to_location_id=site_loc,
        requires_receipt_confirmation=False,
        notes="Dispatch 40 to site",
        lines=[{"material_id": sku["id"], "qty_milli": to_milli(40)}],
        movement_at=None,
        actor=actor,
    )
    inv_service.post_site_consumption(
        work_db,
        idempotency_key="scen-c-cons-25",
        site_location_id=site_loc,
        material_id=sku["id"],
        qty_milli=to_milli(25),
        movement_at=None,
        notes="Installed 25 breakers",
        actor=actor,
    )
    inv_service.post_site_return(
        work_db,
        idempotency_key="scen-c-ret-10",
        site_location_id=site_loc,
        warehouse_location_id=wh_id,
        material_id=sku["id"],
        qty_milli=to_milli(10),
        return_condition="USABLE",
        movement_at=None,
        reason="Surplus returned",
        actor=actor,
    )

    bals = inv_service.list_stock_balances(work_db)
    wh_bal = next(b["qty_milli"] for b in bals if b["material_id"] == sku["id"] and b["location_id"] == wh_id)
    site_bal = next(b["qty_milli"] for b in bals if b["material_id"] == sku["id"] and b["location_id"] == site_loc)
    assert wh_bal == to_milli(70)
    assert site_bal == to_milli(5)

    # Scenario E: IN_TRANSIT transfer -> receipt confirmation -> replay -> invalid reversal of TRANSFER_OUT
    trf_transit = inv_service.post_transfer(
        work_db,
        idempotency_key="scen-e-trf-in",
        from_location_id=wh_id,
        to_location_id=site_loc,
        requires_receipt_confirmation=True,
        notes="Transit check",
        lines=[{"material_id": sku["id"], "qty_milli": to_milli(10)}],
        movement_at=None,
        actor=actor,
    )
    trf_id = trf_transit["transfer"]["id"]
    mov_out_id = trf_transit["movements"][0]["id"]
    trf_lines = next(t["lines"] for t in inv_service.list_transfers(work_db) if t["id"] == trf_id)
    confirm1 = inv_service.confirm_transfer_receipt(
        work_db,
        transfer_id=trf_id,
        idempotency_key="scen-e-confirm",
        notes="9 usable, 1 damaged in transit",
        lines=[
            {
                "transfer_line_id": trf_lines[0]["id"],
                "qty_received_usable_milli": to_milli(9),
                "qty_received_damaged_milli": to_milli(1),
            }
        ],
        movement_at=None,
        actor=actor,
    )
    assert confirm1["replayed"] is False
    confirm_rep = inv_service.confirm_transfer_receipt(
        work_db,
        transfer_id=trf_id,
        idempotency_key="scen-e-confirm",
        notes="9 usable, 1 damaged in transit",
        lines=[
            {
                "transfer_line_id": trf_lines[0]["id"],
                "qty_received_usable_milli": to_milli(9),
                "qty_received_damaged_milli": to_milli(1),
            }
        ],
        movement_at=None,
        actor=actor,
    )
    assert confirm_rep["replayed"] is True

    # Invalid reversal of TRANSFER_OUT after transfer is RECEIVED
    with pytest.raises(ConflictError, match="already|receipt"):
        inv_service.reverse_stock_movement(
            work_db,
            movement_id=mov_out_id,
            idempotency_key="scen-e-bad-rev",
            reason="Should fail",
            actor=actor,
        )

    # Scenario F: Order 100, Receive 80 with 5 quarantined -> 75 usable added, 5 quarantined, 20 remaining
    po = procurement_service.create_purchase_order(
        work_db,
        supplier_id=sup_id,
        warehouse_location_id=wh_id,
        order_date=date(2026, 12, 17),
        lines=[{"material_id": sku["id"], "ordered_milli": to_milli(100), "unit_rate_paise": to_paise(500)}],
        actor=actor,
    )
    procurement_service.update_po_status(
        work_db, po_id=po["id"], target_status="APPROVED", reason="Approve PO", actor=actor
    )
    pol_id = po["lines"][0]["id"]
    procurement_service.post_goods_receipt(
        work_db,
        idempotency_key="scen-f-grn-80",
        supplier_id=sup_id,
        warehouse_location_id=wh_id,
        po_id=po["id"],
        received_date=date(2026, 12, 17),
        lines=[
            {
                "po_line_id": pol_id,
                "material_id": sku["id"],
                "received_milli": to_milli(80),
                "accepted_milli": to_milli(75),
                "damaged_milli": to_milli(5),
                "rejected_milli": 0,
                "unit_cost_paise": to_paise(500),
            }
        ],
        actor=actor,
    )
    po_after = next(p for p in procurement_service.list_purchase_orders(work_db) if p["id"] == po["id"])
    assert po_after["status"] == "PARTIALLY_RECEIVED"
    assert po_after["lines"][0]["received_milli"] == to_milli(80)

    # Over-receiving remaining PO (> 20) rejected
    with pytest.raises(ConflictError, match="exceeds"):
        procurement_service.post_goods_receipt(
            work_db,
            idempotency_key="scen-f-grn-over",
            supplier_id=sup_id,
            warehouse_location_id=wh_id,
            po_id=po["id"],
            received_date=date(2026, 12, 17),
            lines=[
                {
                    "po_line_id": pol_id,
                    "material_id": sku["id"],
                    "received_milli": to_milli(25),
                    "accepted_milli": to_milli(25),
                    "damaged_milli": 0,
                    "rejected_milli": 0,
                    "unit_cost_paise": to_paise(500),
                }
            ],
            actor=actor,
        )

    assert inv_service.reconcile_ledger_totals(work_db)["is_balanced"] is True
    assert verify_sqlite_integrity(work_db)["ok"] is True


def test_scenario_d_real_two_connection_sqlite_concurrency(work_db: Path) -> None:
    """Two real concurrent threads against the same SQLite file cannot both issue 7 from a balance of 10."""
    actor = _admin()
    cats = materials_service.list_categories(work_db)
    sku = materials_service.create_material(
        work_db,
        category_id=cats[0]["id"],
        sku_code="CONC-MCB-10",
        name="Concurrency Test MCB 16A",
        brand="ABB",
        uom="nos",
        standard_rate=300,
        actor=actor,
    )
    locs = inv_service.list_locations(work_db)
    wh_id = next(l["id"] for l in locs if l["location_type"] == "WAREHOUSE")
    site_id = next(l["id"] for l in locs if l["location_type"] == "SITE")

    inv_service.post_opening_stock(
        work_db,
        idempotency_key="conc-open-10",
        location_id=wh_id,
        material_id=sku["id"],
        qty_milli=to_milli(10),
        unit_rate_paise=to_paise(300),
        movement_at=None,
        reason="Seed exactly 10 units",
        actor=actor,
    )

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    lock = threading.Lock()

    def _worker(tag: str) -> None:
        barrier.wait()
        try:
            inv_service.post_transfer(
                work_db,
                idempotency_key=f"conc-issue-{tag}",
                from_location_id=wh_id,
                to_location_id=site_id,
                requires_receipt_confirmation=False,
                notes=f"Concurrent issue {tag}",
                lines=[{"material_id": sku["id"], "qty_milli": to_milli(7)}],
                movement_at=None,
                actor=actor,
            )
            with lock:
                outcomes.append("OK")
        except ConflictError:
            with lock:
                outcomes.append("CONFLICT")

    t1 = threading.Thread(target=_worker, args=("A",))
    t2 = threading.Thread(target=_worker, args=("B",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)

    assert sorted(outcomes) == ["CONFLICT", "OK"]
    bals = inv_service.list_stock_balances(work_db)
    wh_bal = next(b["qty_milli"] for b in bals if b["material_id"] == sku["id"] and b["location_id"] == wh_id)
    assert wh_bal == to_milli(3)
    assert inv_service.reconcile_ledger_totals(work_db)["is_balanced"] is True


def test_scenario_g_invoice_payment_over_allocation_and_concurrency(work_db: Path) -> None:
    actor = _admin()
    sup_id = procurement_service.list_suppliers(work_db)[0]["id"]
    stock_before = sum(b["qty_milli"] for b in inv_service.list_stock_balances(work_db))

    inv = finance_service.create_invoice(
        work_db,
        supplier_id=sup_id,
        invoice_number="INV-SCEN-G-100K",
        invoice_date=date(2026, 12, 17),
        due_date=date(2027, 1, 16),
        lines=[
            {
                "description": "Switchgear Lot",
                "invoiced_milli": to_milli(100),
                "unit_rate_paise": to_paise(1000),
                "tax_paise": 0,
            }
        ],
        post_immediately=True,
        actor=actor,
    )
    assert inv["total_paise"] == to_paise(100000)

    pay1 = finance_service.record_supplier_payment(
        work_db,
        idempotency_key="scen-g-pay-60k",
        supplier_id=sup_id,
        payment_date=date(2026, 12, 17),
        amount_paise=to_paise(60000),
        payment_mode="NEFT",
        allocations=[{"invoice_id": inv["id"], "allocated_paise": to_paise(60000)}],
        actor=actor,
    )
    assert pay1["replayed"] is False

    # Replay returns same payment with no duplicate allocation
    pay1_rep = finance_service.record_supplier_payment(
        work_db,
        idempotency_key="scen-g-pay-60k",
        supplier_id=sup_id,
        payment_date=date(2026, 12, 17),
        amount_paise=to_paise(60000),
        payment_mode="NEFT",
        allocations=[{"invoice_id": inv["id"], "allocated_paise": to_paise(60000)}],
        actor=actor,
    )
    assert pay1_rep["replayed"] is True

    # Over-allocation rejected
    with pytest.raises(ConflictError, match="Over-allocation"):
        finance_service.record_supplier_payment(
            work_db,
            idempotency_key="scen-g-over-45k",
            supplier_id=sup_id,
            payment_date=date(2026, 12, 17),
            amount_paise=to_paise(45000),
            payment_mode="UPI",
            allocations=[{"invoice_id": inv["id"], "allocated_paise": to_paise(45000)}],
            actor=actor,
        )

    # Concurrent partial payment allocations on remaining ₹40,000
    barrier = threading.Barrier(2)
    pay_res: list[str] = []
    lock = threading.Lock()

    def _pay_worker(tag: str) -> None:
        barrier.wait()
        try:
            finance_service.record_supplier_payment(
                work_db,
                idempotency_key=f"scen-g-conc-{tag}",
                supplier_id=sup_id,
                payment_date=date(2026, 12, 17),
                amount_paise=to_paise(30000),
                payment_mode="NEFT",
                allocations=[{"invoice_id": inv["id"], "allocated_paise": to_paise(30000)}],
                actor=actor,
            )
            with lock:
                pay_res.append("OK")
        except ConflictError:
            with lock:
                pay_res.append("CONFLICT")

    t1 = threading.Thread(target=_pay_worker, args=("1",))
    t2 = threading.Thread(target=_pay_worker, args=("2",))
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert sorted(pay_res) == ["CONFLICT", "OK"]

    inv_cur = next(i for i in finance_service.list_invoices(work_db) if i["id"] == inv["id"])
    assert inv_cur["outstanding_paise"] == to_paise(10000)
    assert inv_cur["status"] == "PARTIALLY_PAID"

    # Payments NEVER modify inventory quantities
    stock_after = sum(b["qty_milli"] for b in inv_service.list_stock_balances(work_db))
    assert stock_after == stock_before


def test_scenario_h_atomic_rollback_on_mid_posting_failure(
    work_db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inject a mid-transaction failure during stock posting and assert full rollback."""
    actor = _admin()
    mat = next(m for m in materials_service.list_materials(work_db) if m["usable_wh_milli"] >= 20000)
    locs = inv_service.list_locations(work_db)
    wh_id = next(l["id"] for l in locs if l["location_type"] == "WAREHOUSE")
    before_wh = mat["usable_wh_milli"]

    def _boom(*_args, **_kwargs):
        raise RuntimeError("Simulated crash mid-transaction")

    monkeypatch.setattr(inv_service, "record_audit_log", _boom)

    with pytest.raises(RuntimeError, match="Simulated crash"):
        inv_service.post_opening_stock(
            work_db,
            idempotency_key="scen-h-crash-key",
            location_id=wh_id,
            material_id=mat["id"],
            qty_milli=to_milli(50),
            unit_rate_paise=to_paise(100),
            movement_at=None,
            reason="Should rollback",
            actor=actor,
        )

    after_mat = next(m for m in materials_service.list_materials(work_db) if m["id"] == mat["id"])
    assert after_mat["usable_wh_milli"] == before_wh
    assert inv_service.reconcile_ledger_totals(work_db)["is_balanced"] is True


def test_scenario_i_j_k_l_constraints_wac_low_stock_and_rbac(work_db: Path) -> None:
    admin = _admin()
    sk = _storekeeper()
    cats = materials_service.list_categories(work_db)
    locs = inv_service.list_locations(work_db)
    wh_id = next(l["id"] for l in locs if l["location_type"] == "WAREHOUSE")
    site_loc = next(l["id"] for l in locs if l["location_type"] == "SITE")

    # Scenario I: Invalid FK, fractional piece, immutable audit/ledger triggers, duplicate reversal
    with pytest.raises((IntegrityError, DatabaseError)):
        run_write_tx(
            work_db,
            lambda c: c.execute(
                text(
                    "INSERT INTO materials (id, category_id, sku_code, name, brand, uom, allow_decimal_qty, created_at, updated_at) "
                    "VALUES (:id, 'non-existent-cat', 'BAD-FK', 'Bad', 'B', 'nos', 0, '2026-12-17', '2026-12-17')"
                ),
                {"id": str(uuid4())},
            ),
        )

    with pytest.raises(ValidationError, match="whole-number"):
        materials_service.create_material(
            work_db,
            category_id=cats[0]["id"],
            sku_code="BAD-DEC-PIECE",
            name="Bad Fractional MCB",
            brand="ABB",
            uom="nos",
            min_stock_level="1.5",
            actor=admin,
        )

    with pytest.raises(DatabaseError, match="append-only"):
        run_write_tx(work_db, lambda c: c.execute(text("DELETE FROM audit_logs")))

    with pytest.raises(DatabaseError, match="append-only"):
        run_write_tx(work_db, lambda c: c.execute(text("DELETE FROM stock_movements")))

    with pytest.raises(DatabaseError, match="permanently deleted"):
        run_write_tx(work_db, lambda c: c.execute(text("DELETE FROM project_sites")))

    # Scenario J: Mixed-price WAC reconciliation with full consumption leaving exact 0 value
    wac_sku = materials_service.create_material(
        work_db,
        category_id=cats[0]["id"],
        sku_code="TEST-WAC-MIX",
        name="Mixed Rate Cable Test",
        brand="Polycab",
        uom="mtr",
        min_stock_level=10,
        reorder_qty=20,
        standard_rate=100,
        actor=admin,
    )
    inv_service.post_opening_stock(
        work_db,
        idempotency_key="wac-1",
        location_id=wh_id,
        material_id=wac_sku["id"],
        qty_milli=to_milli(10),
        unit_rate_paise=to_paise(100),
        movement_at=None,
        reason="Batch 1 @ 100",
        actor=admin,
    )
    inv_service.post_opening_stock(
        work_db,
        idempotency_key="wac-2",
        location_id=wh_id,
        material_id=wac_sku["id"],
        qty_milli=to_milli(20),
        unit_rate_paise=to_paise(130),
        movement_at=None,
        reason="Batch 2 @ 130",
        actor=admin,
    )
    # 10*100 + 20*130 = 3600 / 30 = ₹120.0000 WAC
    ov1 = materials_service.get_material_overview(work_db, wac_sku["id"])
    assert ov1["material"]["wac_scaled"] == 120 * 10000
    assert ov1["material"]["total_value_paise"] == to_paise(3600)

    # Transfer preserves carried value; consuming ALL 30 leaves exact 0 residual paise
    inv_service.post_transfer(
        work_db,
        idempotency_key="wac-trf-all",
        from_location_id=wh_id,
        to_location_id=site_loc,
        requires_receipt_confirmation=False,
        notes="Dispatch all 30m",
        lines=[{"material_id": wac_sku["id"], "qty_milli": to_milli(30)}],
        movement_at=None,
        actor=admin,
    )
    inv_service.post_site_consumption(
        work_db,
        idempotency_key="wac-cons-all",
        site_location_id=site_loc,
        material_id=wac_sku["id"],
        qty_milli=to_milli(30),
        movement_at=None,
        notes="Consume full 30m cable",
        actor=admin,
    )
    ov2 = materials_service.get_material_overview(work_db, wac_sku["id"])
    assert ov2["material"]["total_value_paise"] == 0

    # Duplicate reversal check
    mov = inv_service.list_stock_movements(work_db, limit=10)[0]
    inv_service.reverse_stock_movement(
        work_db,
        movement_id=mov["id"],
        idempotency_key="wac-rev-once",
        reason="Test single reversal",
        actor=admin,
    )
    with pytest.raises(ConflictError, match="already been reversed"):
        inv_service.reverse_stock_movement(
            work_db,
            movement_id=mov["id"],
            idempotency_key="wac-rev-twice",
            reason="Duplicate reversal must fail",
            actor=admin,
        )

    # Scenario K: Cycle reconciliation + Site archival guard
    rec = reconciliation_service.submit_reconciliation(
        work_db,
        location_id=wh_id,
        reason="Verify test cycle count",
        lines=[{"material_id": wac_sku["id"], "physical_qty_milli": to_milli(5)}],
        actor=admin,
    )
    reconciliation_service.review_reconciliation(
        work_db,
        rec_id=rec["id"],
        decision="APPROVED",
        idempotency_key="rec-app-test",
        reason="Approve test count",
        actor=admin,
    )
    assert inv_service.reconcile_ledger_totals(work_db)["is_balanced"] is True

    active_site = next(s for s in sites_service.list_sites(work_db) if s["site_code"] == "PRJ-SND-01")
    with pytest.raises(ConflictError, match="remain on site"):
        sites_service.archive_site(
            work_db, site_id=active_site["id"], reason="Cannot archive with held stock", actor=admin
        )

    # Scenario L: Direct service-level Storekeeper RBAC enforcement
    with pytest.raises(PermissionDeniedError):
        sites_service.create_site(work_db, site_code="SK-FAIL", name="Blocked", actor=sk)
    with pytest.raises(PermissionDeniedError):
        procurement_service.scan_low_stock_recommendations(work_db, actor=sk)
    with pytest.raises(PermissionDeniedError):
        reconciliation_service.review_reconciliation(
            work_db, rec_id=rec["id"], decision="REJECTED", idempotency_key="x", reason="Blocked", actor=sk
        )
    with pytest.raises(PermissionDeniedError):
        finance_service.create_invoice(
            work_db,
            supplier_id=procurement_service.list_suppliers(work_db)[0]["id"],
            invoice_number="INV-SK-BLOCK",
            invoice_date=date(2026, 12, 17),
            lines=[{"description": "Blocked", "invoiced_milli": to_milli(1), "unit_rate_paise": 100}],
            actor=sk,
        )
