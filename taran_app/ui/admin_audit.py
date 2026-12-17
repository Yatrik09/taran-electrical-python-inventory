"""Roles, Service RBAC Matrix, Immutable Audit Trail, Company Settings & Reset Demo Controls."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st

from taran_app.auth_sandbox import build_demo_actor, get_seed_template_path, reset_visitor_sandbox
from taran_app.config import ActorContext, Role
from taran_app.services import reports_service
from taran_app.ui.theme import esc, execute_service_action, render_page_header


def render_admin_audit_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Roles, Audit Trail & Sandbox Controls",
        "Simulate Demo Admin vs. Demo Storekeeper permissions, inspect immutable audit logs, or reset your isolated workspace",
        "TARAN ELECTRICAL / ADMINISTRATION",
    )

    t_roles, t_audit, t_settings, t_reset = st.tabs(
        ["Role Simulation & Matrix", "Immutable Audit Trail", "Company Settings", "Reset Demo Sandbox"]
    )

    with t_roles:
        st.info(
            "**Permission Enforcement Rule:** Restrictions are enforced strictly inside backend Python domain services "
            "(not merely by hiding buttons). Switching to **Demo Storekeeper** blocks Admin-only service calls such as Audit Log inspection, "
            "Company Settings updates, Purchase Order approval, and Reconciliation approval."
        )
        c_sw, c_cur = st.columns([1.4, 1.0])
        with c_sw:
            cur_idx = 0 if actor.role == Role.ADMIN else 1
            new_role_lbl = st.radio(
                "Active Role Perspective (Inside Your Isolated Workspace)",
                options=["ADMIN — Full Operations & Approvals", "STOREKEEPER — Daily Stock & Material Control"],
                index=cur_idx,
                key="admin_role_switch_radio",
            )
            chosen = Role.ADMIN if new_role_lbl.startswith("ADMIN") else Role.STOREKEEPER
            if st.button("Apply Role Change", type="primary", key="btn_apply_role_sim"):
                new_actor = build_demo_actor(workspace_id=actor.workspace_id, role=chosen)
                st.session_state["role"] = chosen.value
                st.session_state["actor"] = new_actor
                st.success(f"Switched sandbox role to {chosen.value}.")
                st.rerun()

        with c_cur:
            st.markdown(
                f"<div class='te-card'>"
                f"<div class='te-kpi-label'>Active Operator Context</div>"
                f"<div style='font-size:1.05rem;font-weight:700;color:#17324F;margin-top:0.25rem;'>{esc(actor.full_name)}</div>"
                f"<div style='font-size:0.82rem;color:#64748B;'>Role: <strong>{esc(actor.role.value)}</strong> · Workspace: <code>{esc(actor.workspace_id)}</code></div>"
                f"</div>",
                unsafe_allow_html=True,
            )

        st.markdown("#### Service Permission Matrix")
        matrix = reports_service.get_permission_matrix()
        all_perms = sorted({p for plist in matrix.values() for p in plist})
        df_perm = pd.DataFrame(
            [
                {
                    "Permission": p,
                    "ADMIN": "Allowed" if p in matrix["ADMIN"] else "Denied",
                    "STOREKEEPER": "Allowed" if p in matrix["STOREKEEPER"] else "Denied",
                }
                for p in all_perms
            ]
        )
        st.dataframe(df_perm, use_container_width=True, hide_index=True)

    with t_audit:
        if actor.role != Role.ADMIN:
            st.error("Administrator Access Required (`audit:read`): Switch back to ADMIN role simulation to inspect organization audit trails.")
        else:
            ent_types = [
                "",
                "material",
                "stock_movement",
                "stock_transfer",
                "project_site",
                "purchase_order",
                "goods_receipt",
                "supplier",
                "supplier_invoice",
                "supplier_payment",
                "stock_reconciliation",
                "demand_forecast",
                "company_settings",
            ]
            sel_et = st.selectbox("Filter by Entity Type", ent_types, format_func=lambda x: "All Entities" if not x else x, key="audit_et_filter")
            logs = reports_service.list_audit_logs(db_path, actor=actor, entity_type=sel_et or None)
            if logs:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Action": l["action"],
                                "Entity": l["entity_type"],
                                "Doc Ref": l.get("document_ref") or "—",
                                "Actor": f"{l.get('actor_email')} ({l.get('actor_role')})",
                                "Reason": l.get("reason") or "—",
                                "Timestamp": str(l["created_at"])[:19].replace("T", " "),
                            }
                            for l in logs
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

    with t_settings:
        ov = reports_service.get_dashboard_overview(db_path)
        comp = ov["company"]
        if actor.role != Role.ADMIN:
            st.warning("Storekeeper role has read-only access to company configuration (`company:read`).")
        with st.form("company_settings_form"):
            cs1, cs2 = st.columns(2)
            cn = cs1.text_input("Company Name", value=comp["company_name"])
            wt = cs2.text_input("Wordmark Text", value=comp["wordmark_text"])
            tg = st.text_input("Tagline", value=comp["tagline"])
            rsn = st.text_input("Audit Reason for Settings Update", value="Updated display configuration in sandbox")
            if st.form_submit_button("Save Company Settings", type="primary"):
                if execute_service_action(
                    lambda: reports_service.update_company_settings(
                        db_path,
                        company_name=cn,
                        wordmark_text=wt,
                        tagline=tg,
                        reason=rsn,
                        actor=actor,
                    ),
                    success_prefix="Updated company settings cleanly.",
                ):
                    st.rerun()

    with t_reset:
        st.warning(
            "**Reset Demo Sandbox:** Restores ONLY your visitor workspace cleanly from the immutable seed database "
            "(preserving other visitors' independent sessions). All custom SKUs, postings, invoices, and payments in your "
            "current session will revert to the initial 90-SKU baseline."
        )
        confirm = st.checkbox("Confirm reset of my temporary Quick Demo workspace", key="confirm_reset_demo_cb")
        if st.button("Reset My Demo Sandbox", type="primary", disabled=not confirm, key="btn_reset_demo_main"):
            seed_path = get_seed_template_path()
            new_db = reset_visitor_sandbox(actor.workspace_id, seed_path)
            st.session_state["db_path"] = str(new_db)
            st.session_state["data_version"] = 1
            for k in list(st.session_state.keys()):
                if k.startswith("_idem_"):
                    st.session_state.pop(k, None)
            st.success("Your Quick Demo workspace has been cleanly reset to the 90-SKU baseline.")
            st.rerun()
