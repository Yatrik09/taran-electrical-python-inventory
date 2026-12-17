"""Public Quick Demo landing experience & strictly-gated optional Local Owner login."""

from __future__ import annotations

import streamlit as st

from taran_app.auth_sandbox import (
    build_demo_actor,
    create_visitor_sandbox,
    get_seed_template_path,
    verify_owner_credentials,
)
from taran_app.config import Role, is_local_owner_mode_enabled
from taran_app.ui.theme import esc


def render_landing_page() -> None:
    st.markdown(
        """
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:0.75rem;
                    background:#FFFFFF;border:1px solid #E2E8F0;border-radius:12px;padding:1rem 1.35rem;margin-bottom:1.25rem;">
            <div class="te-brand-top">
                <div class="te-brand-bar"></div>
                <div>
                    <div style="font-size:1.28rem;font-weight:800;color:#17324F;letter-spacing:-0.02em;">
                        TARAN ELECTRICAL
                    </div>
                    <div style="font-size:0.84rem;color:#64748B;font-weight:500;">
                        Inventory &amp; Project Operations
                    </div>
                </div>
            </div>
            <div style="display:flex;gap:0.5rem;align-items:center;">
                <span class="te-pill te-pill-success">SQLite Engine Ready</span>
                <span class="te-pill te-pill-info">Isolated Sandbox Demo</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    c_left, c_right = st.columns([1.15, 1.0], gap="large")

    with c_left:
        st.markdown(
            """
            <div style="background:#17324F;color:#F8FAFC;border-radius:14px;padding:2rem 1.85rem;height:100%;">
                <span class="te-pill" style="background:rgba(231,162,58,0.18);color:#FCD34D;border:1px solid rgba(231,162,58,0.45);">
                    Electrical Contracting Operations Platform
                </span>
                <div style="color:#FFFFFF;margin-top:1rem;margin-bottom:0.75rem;font-size:1.55rem;font-weight:700;line-height:1.3;letter-spacing:-0.015em;">
                    Warehouse, Site Allocation &amp; AI Demand Control
                </div>
                <p style="color:#CBD5E1;font-size:0.9rem;line-height:1.6;">
                    Built for electrical contracting material governance across godowns, project sites,
                    in-transit shipments, supplier payables, physical cycle counts, and reproducible ML demand planning.
                </p>
                <div style="margin-top:1.25rem;display:grid;gap:0.65rem;font-size:0.85rem;color:#E2E8F0;">
                    <div>&#10003; <strong>Immutable Stock Ledger:</strong> Atomic non-negative balances &amp; WAC valuation.</div>
                    <div>&#10003; <strong>Site Material Accounting:</strong> Issued stock is tracked separately from actual consumption.</div>
                    <div>&#10003; <strong>Supplier Finance Isolation:</strong> Partial invoice allocations never alter warehouse quantities.</div>
                    <div>&#10003; <strong>Honest Scikit-learn ML:</strong> 14/30/60/90d quantile forecasts benchmarked against baselines.</div>
                </div>
                <div style="margin-top:1.5rem;padding-top:1rem;border-top:1px solid rgba(255,255,255,0.15);
                            font-size:0.78rem;color:#94A3B8;">
                    90 Fictional Electrical SKUs · 20 Categories · 6 Gujarat Demo Sites · 5 Demo Suppliers
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    with c_right:
        st.markdown(
            """
            <div class="te-card" style="padding:1.65rem;">
                <span class="te-pill te-pill-info">No Password or External Account Required</span>
                <h3 style="margin-top:0.75rem;margin-bottom:0.35rem;">Quick Demo Login</h3>
                <p style="font-size:0.85rem;color:#64748B;margin-bottom:1rem;">
                    Launch a private, isolated SQLite workspace preloaded with 90 realistic electrical SKUs,
                    240 days of fictional ledger activity, and trained demand models.
                </p>
            </div>
            """,
            unsafe_allow_html=True,
        )

        role_choice = st.radio(
            "Select Demo Role Perspective",
            options=["Demo Admin (Full Capabilities)", "Demo Storekeeper (Operations & Inward/Outward)"],
            key="landing_demo_role_choice",
            help="Changes only permissions inside your temporary sandbox workspace; can be switched anytime.",
        )
        chosen_role = Role.ADMIN if "Admin" in role_choice else Role.STOREKEEPER

        if st.button(
            "Quick Demo Login — Enter Isolated Workspace",
            type="primary",
            use_container_width=True,
            key="btn_quick_demo_login",
        ):
            seed_path = get_seed_template_path()
            ws_id, db_path = create_visitor_sandbox(seed_path)
            actor = build_demo_actor(workspace_id=ws_id, role=chosen_role)
            st.session_state["authenticated"] = True
            st.session_state["auth_mode"] = "DEMO_SANDBOX"
            st.session_state["workspace_id"] = ws_id
            st.session_state["db_path"] = str(db_path)
            st.session_state["role"] = chosen_role.value
            st.session_state["actor"] = actor
            st.session_state["nav_page"] = "Dashboard"
            st.session_state["data_version"] = 1
            st.rerun()

        st.markdown(
            """
            <div class="te-demo-notice" style="margin-top:0.9rem;">
                <strong>Demo Mode Notice:</strong> Changes inside Quick Demo are saved strictly to your isolated
                temporary sandbox and are completely hidden from other visitors. Changes are temporary and may reset
                on browser reload, session expiry, host sleep/restart, or clicking <em>Reset Demo</em>.
            </div>
            """,
            unsafe_allow_html=True,
        )

        with st.expander("Optional Owner Sign-In (Local Persistent Mode Only)", expanded=False):
            if not is_local_owner_mode_enabled():
                st.info(
                    "Owner persistent mode is **disabled** in this hosted public demo environment. "
                    "Use **Quick Demo Login** above — no password, GitHub, or Supabase account is required."
                )
            else:
                with st.form("owner_login_form", clear_on_submit=False):
                    owner_email = st.text_input("Owner Email", placeholder="owner@company.local")
                    owner_pass = st.text_input("Password", type="password")
                    submitted = st.form_submit_button("Sign In as Local Owner", use_container_width=True)
                    if submitted:
                        owner_actor = verify_owner_credentials(owner_email, owner_pass)
                        if not owner_actor:
                            st.error("Invalid local owner credentials.")
                        else:
                            seed_path = get_seed_template_path()
                            ws_id, db_path = create_visitor_sandbox(seed_path)
                            st.session_state["authenticated"] = True
                            st.session_state["auth_mode"] = "LOCAL_OWNER"
                            st.session_state["workspace_id"] = esc(owner_actor.workspace_id)
                            st.session_state["db_path"] = str(db_path)
                            st.session_state["role"] = Role.ADMIN.value
                            st.session_state["actor"] = owner_actor
                            st.session_state["nav_page"] = "Dashboard"
                            st.session_state["data_version"] = 1
                            st.rerun()
