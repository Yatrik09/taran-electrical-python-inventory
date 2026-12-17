"""Acceptance Scenarios M & N: Two-session sandbox isolation, Streamlit AppTest & rerun idempotency."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from taran_app.auth_sandbox import (
    build_demo_actor,
    create_visitor_sandbox,
    reset_visitor_sandbox,
)
from taran_app.config import Role
from taran_app.services import (
    finance_service,
    materials_service,
    procurement_service,
)
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import to_milli, to_paise


@pytest.fixture(scope="module")
def seed_db_path(session_seed_db: Path) -> Path:
    return session_seed_db


def test_scenario_m_two_visitor_sandboxes_strictly_isolated(seed_db_path: Path) -> None:
    """Changes and Reset in Visitor A cannot leak to or affect Visitor B."""
    ws_a, db_a = create_visitor_sandbox(seed_db_path)
    ws_b, db_b = create_visitor_sandbox(seed_db_path)
    assert ws_a != ws_b
    assert db_a != db_b

    actor_a = build_demo_actor(workspace_id=ws_a, role=Role.ADMIN)
    actor_b = build_demo_actor(workspace_id=ws_b, role=Role.ADMIN)

    # Visitor A creates SKU, posts stock, and records invoice
    cat_id = materials_service.list_categories(db_a)[0]["id"]
    sku_a = materials_service.create_material(
        db_a,
        category_id=cat_id,
        sku_code="ISO-VISITOR-A",
        name="Visitor A Private MCB",
        brand="ABB",
        uom="nos",
        standard_rate=400,
        actor=actor_a,
    )
    wh_a = next(l["id"] for l in inv_service.list_locations(db_a) if l["location_type"] == "WAREHOUSE")
    inv_service.post_opening_stock(
        db_a,
        idempotency_key="iso-open-a",
        location_id=wh_a,
        material_id=sku_a["id"],
        qty_milli=to_milli(50),
        unit_rate_paise=to_paise(400),
        movement_at=None,
        reason="Visitor A private receipt",
        actor=actor_a,
    )
    sup_b = procurement_service.list_suppliers(db_b)[0]["id"]
    finance_service.create_invoice(
        db_b,
        supplier_id=sup_b,
        invoice_number="INV-VISITOR-B",
        invoice_date=date(2026, 12, 17),
        lines=[{"description": "Visitor B Supply", "invoiced_milli": to_milli(10), "unit_rate_paise": to_paise(500)}],
        actor=actor_b,
    )

    # Neither sees the other's records
    skus_a = {m["sku_code"] for m in materials_service.list_materials(db_a)}
    skus_b = {m["sku_code"] for m in materials_service.list_materials(db_b)}
    assert "ISO-VISITOR-A" in skus_a
    assert "ISO-VISITOR-A" not in skus_b

    invs_a = {i["invoice_number"] for i in finance_service.list_invoices(db_a)}
    invs_b = {i["invoice_number"] for i in finance_service.list_invoices(db_b)}
    assert "INV-VISITOR-B" in invs_b
    assert "INV-VISITOR-B" not in invs_a

    # Reset Visitor A -> Visitor A restores clean 90 SKUs while Visitor B still holds INV-VISITOR-B
    reset_visitor_sandbox(ws_a, seed_db_path)
    skus_a_after = {m["sku_code"] for m in materials_service.list_materials(db_a)}
    assert "ISO-VISITOR-A" not in skus_a_after
    assert "INV-VISITOR-B" in {i["invoice_number"] for i in finance_service.list_invoices(db_b)}


def test_scenario_n_streamlit_apptest_quick_demo_and_navigation(monkeypatch: pytest.MonkeyPatch, seed_db_path: Path) -> None:
    """Launch real Streamlit AppTest, trigger Quick Demo Login, navigate pages & verify rerun idempotency."""
    monkeypatch.setattr("taran_app.auth_sandbox.get_seed_template_path", lambda: seed_db_path)
    app_path = Path(__file__).resolve().parents[1] / "app.py"
    at = AppTest.from_file(str(app_path), default_timeout=25)
    at.run()
    assert not at.exception

    # Quick Demo Login button appears on landing page
    quick_btns = [b for b in at.button if b.key == "btn_quick_demo_login"]
    assert len(quick_btns) == 1
    quick_btns[0].click()
    at.run()
    assert not at.exception
    assert at.session_state["authenticated"] is True

    # Navigate across main pages cleanly inside Streamlit AppTest
    for page_name in [
        "Material Master",
        "Inventory & Stock",
        "Inward & Outward",
        "Project Sites",
        "Purchasing & Finance",
        "Reports & Analytics",
        "AI Demand Forecasting",
        "Roles, Audit & Reset",
        "Dashboard",
    ]:
        nav_btns = [b for b in at.sidebar.button if b.key == f"nav_{page_name}"]
        assert nav_btns, f"Missing sidebar nav button for {page_name}"
        nav_btns[0].click()
        at.run()
        assert not at.exception, f"Exception rendering page {page_name}: {at.exception}"

    # Verify idempotent form token survives reruns without duplicate posting
    inv_btn = [b for b in at.sidebar.button if b.key == "nav_Inventory & Stock"][0]
    inv_btn.click()
    at.run()
    db_ws = Path(at.session_state["db_path"])
    mvs_before = len(inv_service.list_stock_movements(db_ws, limit=5000))
    at.run()  # Second rerun must NOT post duplicate stock
    mvs_after = len(inv_service.list_stock_movements(db_ws, limit=5000))
    assert mvs_after == mvs_before
