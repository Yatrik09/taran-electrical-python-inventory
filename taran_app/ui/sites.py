"""Project Sites & Material Control: 5-column accounting (Issued/Consumed/Returned/Remaining/Value), plans & archival."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from taran_app.config import DEMO_REFERENCE_DATE, ActorContext
from taran_app.services import inventory_service as inv_service
from taran_app.services import materials_service, sites_service
from taran_app.services.common import format_inr, format_qty_str, to_milli
from taran_app.ui.theme import (
    esc,
    execute_service_action,
    get_stable_op_token,
    render_kpi_html,
    render_page_header,
    rotate_op_token,
)


def render_sites_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Project Sites & Material Control",
        "Issued stock remains on-site inventory until explicitly logged as Consumed or Returned to godown",
        "TARAN ELECTRICAL / PROJECT OPERATIONS",
    )

    f1, f2, f3 = st.columns([2, 1.1, 1.1])
    site_search = f1.text_input("Filter project code, name, or location", key="site_search")
    st_filter = f2.selectbox("Status Filter", ["All", "ACTIVE", "PLANNED", "ON_HOLD", "COMPLETED"], key="site_st_filter")
    inc_arch = f3.checkbox("Include Archived Sites", value=False, key="site_inc_arch")

    all_sites = sites_service.list_sites(db_path, include_archived=inc_arch)
    filtered = [
        s
        for s in all_sites
        if (st_filter == "All" or s["status"] == st_filter)
        and (
            not site_search.strip()
            or site_search.strip().lower()
            in f"{s['site_code']} {s['name']} {s.get('location_address') or ''}".lower()
        )
    ]

    if filtered:
        site_opts = {s["id"]: f"{s['site_code']} · [{s['status']}] {s['name']}" for s in filtered}
        sel_sid = st.selectbox(
            f"Select Project Site ({len(filtered)})",
            options=list(site_opts.keys()),
            format_func=lambda k: site_opts[k],
            key="site_selected_id",
        )
        detail = sites_service.get_site_detail(db_path, sel_sid)
        site = detail["site"]
        site_mats = detail["materials"]
        plans = detail["plans"]

        st.markdown(
            f"<div class='te-card' style='margin-bottom:0.85rem;'>"
            f"<div style='display:flex;justify-content:space-between;flex-wrap:wrap;gap:0.5rem;'>"
            f"<div><strong style='font-size:1.05rem;color:#17324F;'>{esc(site['site_code'])} — {esc(site['name'])}</strong>"
            f"<div style='font-size:0.82rem;color:#64748B;margin-top:0.2rem;'>"
            f"Location: {esc(site.get('location_address') or 'Gujarat')} · Engineer: {esc(site.get('site_engineer') or 'Assigned')} · "
            f"Type: {esc(site.get('project_type') or 'Contract')} · Client: {esc(site.get('client_name') or 'Demo Client')}</div></div>"
            f"<span class='te-pill te-pill-info'>{esc(site['status'])}</span></div></div>",
            unsafe_allow_html=True,
        )

        k1, k2, k3, k4 = st.columns(4)
        k1.markdown(render_kpi_html("Active SKUs Tracked", str(len(site_mats)), "Materials issued or held at site", "#2563EB"), unsafe_allow_html=True)
        k2.markdown(render_kpi_html("On-Site Stock Value", format_inr(detail["held_value_paise"]), "Remaining unconsumed holding cost", "#17324F"), unsafe_allow_html=True)
        k3.markdown(render_kpi_html("Verified Consumed Cost", format_inr(detail["consumed_value_paise"]), "Installed / consumed electrical work", "#16A34A"), unsafe_allow_html=True)
        k4.markdown(render_kpi_html("Upcoming Material Plans", str(len(plans)), "Forecast demand plan lines", "#E7A23A"), unsafe_allow_html=True)

        st.info(
            "**Accounting Rule:** Materials transferred to this site stay under **Remaining Held** until explicitly recorded via **Post Site Consumption** or **Return Material to Warehouse**."
        )

        tab_mat, tab_actions, tab_plans, tab_hist, tab_new = st.tabs(
            [
                "Site Material Accounting",
                "Consume / Return / Site Status",
                f"Material Plans ({len(plans)})",
                "Site Ledger History",
                "Create New Project Site",
            ]
        )

        with tab_mat:
            if site_mats:
                df_sm = pd.DataFrame(
                    [
                        {
                            "SKU Code": r["sku_code"],
                            "Material": r["material_name"],
                            "Issued": format_qty_str(r["issued_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                            "Consumed": format_qty_str(r["consumed_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                            "Returned / Out": format_qty_str(r["returned_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                            "Remaining": format_qty_str(r["remaining_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                            "Site Stock Value": format_inr(r["held_value_paise"]),
                        }
                        for r in site_mats
                    ]
                )
                st.dataframe(df_sm, use_container_width=True, hide_index=True)
            else:
                st.info("No materials currently issued or held at this project site.")

        with tab_actions:
            materials = materials_service.list_materials(db_path)
            locations = inv_service.list_locations(db_path)
            wh_locs = [l for l in locations if l["location_type"] == "WAREHOUSE"]
            held_only = [r for r in site_mats if r["remaining_milli"] > 0]
            held_opts = {
                r["material_id"]: f"{r['sku_code']} — {r['material_name']} (Held: {format_qty_str(r['remaining_milli'], r['uom'], bool(r['allow_decimal_qty']))})"
                for r in held_only
            }
            if not held_opts:
                held_opts = {m["id"]: f"{m['sku_code']} — {m['name']} ({m['uom']})" for m in materials}

            a1, a2 = st.columns(2, gap="medium")
            with a1:
                st.markdown("#### Record Site Consumption")
                with st.form("site_consume_form"):
                    c_mat = st.selectbox("Material SKU", list(held_opts.keys()), format_func=lambda k: held_opts[k])
                    c_qty = st.number_input("Consumed Quantity*", min_value=0.001, value=1.0, step=1.0)
                    c_notes = st.text_input("Work / Panel Installation Notes*", value="Panel feeder termination & installation")
                    if st.form_submit_button("Post Site Consumption", type="primary", disabled=(site["status"] == "ARCHIVED")):
                        if site["location_id"]:
                            tok = get_stable_op_token("cons", {"sid": sel_sid, "mid": c_mat, "q": c_qty, "n": c_notes})
                            ok = execute_service_action(
                                lambda: inv_service.post_site_consumption(
                                    db_path,
                                    idempotency_key=tok,
                                    site_location_id=site["location_id"],
                                    material_id=c_mat,
                                    qty_milli=to_milli(c_qty),
                                    movement_at=None,
                                    notes=c_notes,
                                    actor=actor,
                                ),
                                success_prefix="Site consumption posted cleanly.",
                            )
                            if ok:
                                rotate_op_token("cons")
                                st.rerun()

            with a2:
                st.markdown("#### Return Unused / Damaged Material to Godown")
                with st.form("site_return_form"):
                    r_mat = st.selectbox("Material SKU to Return", list(held_opts.keys()), format_func=lambda k: held_opts[k], key="ret_mat")
                    wh_map = {w["id"]: w["name"] for w in wh_locs}
                    r_wh = st.selectbox("Target Warehouse", list(wh_map.keys()), format_func=lambda k: wh_map[k])
                    r_cond = st.selectbox("Condition*", ["USABLE", "DAMAGED"], format_func=lambda x: "USABLE (Restock to Warehouse)" if x == "USABLE" else "DAMAGED (Route to Quarantine)")
                    r_qty = st.number_input("Return Quantity*", min_value=0.001, value=1.0, step=1.0)
                    r_reason = st.text_input("Return Reason*", value="Surplus returned after installation phase")
                    if st.form_submit_button("Post Site Return", type="primary", disabled=(site["status"] == "ARCHIVED")):
                        if site["location_id"]:
                            tok = get_stable_op_token("ret", {"sid": sel_sid, "wh": r_wh, "mid": r_mat, "c": r_cond, "q": r_qty, "rsn": r_reason})
                            ok = execute_service_action(
                                lambda: inv_service.post_site_return(
                                    db_path,
                                    idempotency_key=tok,
                                    site_location_id=site["location_id"],
                                    warehouse_location_id=r_wh,
                                    material_id=r_mat,
                                    qty_milli=to_milli(r_qty),
                                    return_condition=r_cond,
                                    movement_at=None,
                                    reason=r_reason,
                                    actor=actor,
                                ),
                                success_prefix="Site material return posted to stock ledger.",
                            )
                            if ok:
                                rotate_op_token("ret")
                                st.rerun()

            st.divider()
            st.markdown("#### Site Lifecycle & Guarded Archival")
            st.caption("Admin can transition status or archive completed sites once remaining stock = 0 and open transfers = 0.")
            ls1, ls2 = st.columns(2)
            with ls1:
                with st.form("site_status_form"):
                    next_st = st.selectbox("Update Site Status", ["ACTIVE", "ON_HOLD", "COMPLETED", "PLANNED"])
                    st_rsn = st.text_input("Status Update Reason", value="Site engineering milestone updated")
                    if st.form_submit_button("Update Status"):
                        if execute_service_action(
                            lambda: sites_service.update_site(
                                db_path, site_id=sel_sid, status=next_st, reason=st_rsn, actor=actor
                            ),
                            success_prefix=f"Updated {site['site_code']} status to {next_st}.",
                        ):
                            st.rerun()
            with ls2:
                with st.form("site_archive_form"):
                    arch_rsn = st.text_input("Archival Justification*", value="Project completed & all stock reconciled")
                    if st.form_submit_button("Archive Project Site", disabled=(site["status"] == "ARCHIVED")):
                        if execute_service_action(
                            lambda: sites_service.archive_site(
                                db_path, site_id=sel_sid, reason=arch_rsn, actor=actor
                            ),
                            success_prefix=f"Archived {site['site_code']} while preserving complete transaction history.",
                        ):
                            st.rerun()

        with tab_plans:
            st.caption("Planned future site needs inform ML & shortage plans without pre-deducting warehouse stock.")
            if plans:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "SKU": p["sku_code"],
                                "Material": p["material_name"],
                                "Planned Qty": format_qty_str(p["planned_milli"], p["uom"], bool(p["allow_decimal_qty"])),
                                "Required By": p["required_by_date"],
                                "Notes": p.get("notes") or "—",
                            }
                            for p in plans
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
            materials = materials_service.list_materials(db_path)
            mat_map = {m["id"]: f"{m['sku_code']} — {m['name']} ({m['uom']})" for m in materials}
            with st.form("add_site_plan_form"):
                p1, p2, p3 = st.columns([2, 1, 1])
                pm_id = p1.selectbox("Planned Material", list(mat_map.keys()), format_func=lambda k: mat_map[k])
                pm_qty = p2.number_input("Planned Qty", min_value=0.001, value=20.0, step=1.0)
                pm_dt = p3.date_input("Required By", value=DEMO_REFERENCE_DATE + timedelta(days=14))
                pm_notes = st.text_input("Phase Notes", value="Upcoming panel installation stage")
                if st.form_submit_button("Add Planned Material Requirement"):
                    if execute_service_action(
                        lambda: sites_service.add_site_plan(
                            db_path,
                            site_id=sel_sid,
                            material_id=pm_id,
                            planned_qty=pm_qty,
                            required_by_date=pm_dt,
                            notes=pm_notes,
                            actor=actor,
                        ),
                        success_prefix="Planned material requirement saved.",
                    ):
                        st.rerun()

        with tab_hist:
            mvs = detail["movements"]
            if mvs:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Type": mv["movement_type"],
                                "SKU": mv["sku_code"],
                                "Material": mv["material_name"],
                                "Qty": format_qty_str(mv["qty_milli"], mv["uom"], bool(mv["allow_decimal_qty"])),
                                "Value": format_inr(mv["total_cost_paise"]),
                                "Doc Ref": mv["document_ref"],
                                "Date": str(mv["movement_at"])[:10],
                            }
                            for mv in mvs
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
            else:
                st.info("No movement records for this site yet.")

        with tab_new:
            with st.form("create_site_form"):
                n1, n2 = st.columns(2)
                ns_code = n1.text_input("Site Code*", placeholder="PRJ-GNR-07")
                ns_eng = n2.text_input("Site Engineer", placeholder="V. Solanki (Demo)")
                ns_name = st.text_input("Project Name*", placeholder="Gandhinagar Solar Switchyard — Cabling & Protection")
                n3, n4 = st.columns(2)
                ns_client = n3.text_input("Client Name", placeholder="Demo Infra Corp")
                ns_addr = n4.text_input("Location / City", placeholder="Gandhinagar GIDC, Gujarat")
                if st.form_submit_button("Create Project Site", type="primary"):
                    if execute_service_action(
                        lambda: sites_service.create_site(
                            db_path,
                            site_code=ns_code,
                            name=ns_name,
                            client_name=ns_client or None,
                            location_address=ns_addr or None,
                            site_engineer=ns_eng or None,
                            status="ACTIVE",
                            start_date=date.today(),
                            actor=actor,
                        ),
                        success_prefix=f"Created Project Site {ns_code.strip().upper()}.",
                    ):
                        st.rerun()
    else:
        st.info("No project sites match the current filter.")
