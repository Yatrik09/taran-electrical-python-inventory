"""
TARAN ELECTRICAL — Smart Inventory, Site & AI-Powered Material Management System.
Streamlit entry point (`python -m streamlit run app.py`).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from taran_app.auth_sandbox import (  # noqa: E402
    build_demo_actor,
    get_seed_template_path,
    reset_visitor_sandbox,
    touch_sandbox_mtime,
)
from taran_app.config import ActorContext, Permission, Role  # noqa: E402
from taran_app.seed_builder import build_canonical_seed_database  # noqa: E402
from taran_app.ui import (  # noqa: E402
    admin_audit,
    ai_forecasting,
    dashboard,
    inventory,
    inward_outward,
    landing,
    materials,
    procurement_finance,
    reports_analytics,
)
from taran_app.ui.sites import render_sites_page  # noqa: E402
from taran_app.ui.theme import esc, inject_design_system_css  # noqa: E402

st.set_page_config(
    page_title="TARAN ELECTRICAL — Inventory & Project Operations",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="auto",
)


@st.cache_resource(show_spinner="Initializing isolated seed database template...")
def ensure_golden_seed_db() -> str:
    """Build or verify the read-only golden SQLite seed database once per host runtime."""
    seed_path = get_seed_template_path()
    if not seed_path.exists() or os.environ.get("TARAN_FORCE_REBUILD_SEED") == "1":
        build_canonical_seed_database(seed_path, export_csv=False, seed_forecasts=True)
    return str(seed_path)


def _render_sidebar(actor: ActorContext, db_path: Path) -> str:
    with st.sidebar:
        st.markdown(
            """
            <div style="padding:0.25rem 0 0.85rem 0;border-bottom:1px solid rgba(255,255,255,0.14);margin-bottom:0.85rem;">
                <div class="te-brand-top">
                    <div class="te-brand-bar"></div>
                    <div>
                        <div style="font-size:1.05rem;font-weight:800;color:#FFFFFF;letter-spacing:-0.01em;">
                            TARAN ELECTRICAL
                        </div>
                        <div style="font-size:0.74rem;color:#CBD5E1;">
                            Inventory &amp; Project Operations
                        </div>
                    </div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        cur_page = st.session_state.get("nav_page", "Dashboard")
        groups: list[tuple[str, list[str]]] = [
            ("OVERVIEW", ["Dashboard"]),
            ("INVENTORY", ["Inventory & Stock", "Material Master", "Inward & Outward"]),
            ("PROJECT OPERATIONS", ["Project Sites"]),
            ("PURCHASING & FINANCE", ["Purchasing & Finance"]),
            ("INTELLIGENCE", ["Reports & Analytics", "AI Demand Forecasting"]),
            ("ADMINISTRATION", ["Roles, Audit & Reset"]),
        ]

        for grp_label, pages in groups:
            st.markdown(
                f"<div style='font-size:0.68rem;font-weight:700;color:#94A3B8;letter-spacing:0.08em;margin:0.6rem 0 0.25rem 0;'>{grp_label}</div>",
                unsafe_allow_html=True,
            )
            for pg in pages:
                # Visually group admin view cleanly (Storekeepers still see Role Simulation & Reset Demo)
                btn_type = "primary" if cur_page == pg else "secondary"
                if st.button(pg, key=f"nav_{pg}", type=btn_type, use_container_width=True):
                    st.session_state["nav_page"] = pg
                    st.rerun()

        st.markdown("<hr style='border-color:rgba(255,255,255,0.15);margin:0.9rem 0;'/>", unsafe_allow_html=True)
        st.markdown(
            f"<div style='background:rgba(255,255,255,0.08);border:1px solid rgba(255,255,255,0.15);border-radius:10px;padding:0.65rem 0.75rem;'>"
            f"<div style='font-size:0.8rem;font-weight:700;color:#FFFFFF;'>{esc(actor.full_name)}</div>"
            f"<div style='font-size:0.72rem;color:#CBD5E1;'>Role: <strong>{esc(actor.role.value)}</strong> · Version {st.session_state.get('data_version', 1)}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )

        # Quick Role Toggle right in sidebar for fast demonstration
        toggle_target = Role.STOREKEEPER if actor.role == Role.ADMIN else Role.ADMIN
        if st.button(f"Switch to Demo {toggle_target.value}", key="sb_toggle_role", use_container_width=True):
            st.session_state["role"] = toggle_target.value
            st.session_state["actor"] = build_demo_actor(
                workspace_id=actor.workspace_id, role=toggle_target
            )
            st.rerun()

        c_rst, c_out = st.columns(2)
        if c_rst.button("Reset Demo", key="sb_reset_demo", use_container_width=True):
            seed_path = Path(ensure_golden_seed_db())
            new_db = reset_visitor_sandbox(actor.workspace_id, seed_path)
            st.session_state["db_path"] = str(new_db)
            st.session_state["data_version"] = 1
            st.rerun()
        if c_out.button("Exit Demo", key="sb_sign_out", use_container_width=True):
            for key in list(st.session_state.keys()):
                st.session_state.pop(key, None)
            st.rerun()

    _ = db_path
    _ = Permission
    return str(st.session_state.get("nav_page", "Dashboard"))


def main() -> None:
    inject_design_system_css()
    seed_path = ensure_golden_seed_db()

    if not st.session_state.get("authenticated") or not st.session_state.get("db_path"):
        landing.render_landing_page()
        return

    db_path = Path(st.session_state["db_path"])
    if not db_path.exists():
        # Host restarted or sandbox folder cleared — cleanly re-allocate sandbox for seamless recovery
        ws_id = st.session_state.get("workspace_id")
        if ws_id and str(ws_id).startswith("ws-"):
            db_path = reset_visitor_sandbox(str(ws_id), Path(seed_path))
            st.session_state["db_path"] = str(db_path)
        else:
            st.session_state.clear()
            landing.render_landing_page()
            return

    touch_sandbox_mtime(db_path)
    actor: ActorContext = st.session_state["actor"]

    active_page = _render_sidebar(actor, db_path)

    st.markdown(
        f"<div class='te-demo-notice'>"
        f"<strong>Isolated Demo Sandbox (<code>{esc(actor.workspace_id)}</code>):</strong> "
        f"All edits apply strictly to your temporary session. Reloading cleanly or host restarts may reset demo changes."
        f"</div>",
        unsafe_allow_html=True,
    )

    page_key = "view_" + "".join(c if c.isalnum() else "_" for c in active_page.lower())
    with st.container(key=page_key):
        if active_page == "Dashboard":
            dashboard.render_dashboard_page(db_path, actor)
        elif active_page == "Material Master":
            materials.render_materials_page(db_path, actor)
        elif active_page == "Inventory & Stock":
            inventory.render_inventory_page(db_path, actor)
        elif active_page == "Inward & Outward":
            inward_outward.render_inward_outward_page(db_path, actor)
        elif active_page == "Project Sites":
            render_sites_page(db_path, actor)
        elif active_page == "Purchasing & Finance":
            procurement_finance.render_procurement_finance_page(db_path, actor)
        elif active_page == "Reports & Analytics":
            reports_analytics.render_reports_page(db_path, actor)
        elif active_page == "AI Demand Forecasting":
            ai_forecasting.render_ai_forecasting_page(db_path, actor)
        elif active_page == "Roles, Audit & Reset":
            admin_audit.render_admin_audit_page(db_path, actor)
        else:
            dashboard.render_dashboard_page(db_path, actor)


if __name__ == "__main__":
    main()
