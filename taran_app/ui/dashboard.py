"""Operational Dashboard command center with live DB KPIs, Quick Actions, and Plotly analytics."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from taran_app.config import ActorContext
from taran_app.services import reports_service
from taran_app.services.common import format_inr, format_qty_str
from taran_app.ui.theme import esc, render_kpi_html, render_page_header


def render_dashboard_page(db_path: Path, actor: ActorContext) -> None:
    data = reports_service.get_dashboard_overview(db_path)
    kpis = data["kpis"]
    company = data["company"]

    render_page_header(
        "Operations Overview",
        f"Real-time operational command center · Reference Date: {company.get('demo_reference_date', '2026-12-17')} · Weighted Average Cost (INR)",
        "TARAN ELECTRICAL / OVERVIEW",
    )

    # Quick Action Strip (direct meaningful navigation)
    qa1, qa2, qa3, qa4 = st.columns(4)
    if qa1.button("Receive Material (GRN)", type="primary", use_container_width=True, key="qa_grn"):
        st.session_state["nav_page"] = "Inward & Outward"
        st.session_state["io_subtab"] = "Stock Inward (GRN)"
        st.rerun()
    if qa2.button("Issue to Site", use_container_width=True, key="qa_issue"):
        st.session_state["nav_page"] = "Inward & Outward"
        st.session_state["io_subtab"] = "Stock Outward & Transfers"
        st.rerun()
    if qa3.button("Add Material SKU", use_container_width=True, key="qa_add_sku"):
        st.session_state["nav_page"] = "Material Master"
        st.session_state["open_add_sku"] = True
        st.rerun()
    if qa4.button(
        f"Review Alerts ({kpis['low_stock_count']})", use_container_width=True, key="qa_alerts"
    ):
        st.session_state["nav_page"] = "Inventory & Stock"
        st.session_state["inv_low_only"] = True
        st.rerun()

    st.markdown("<div style='height:0.65rem'></div>", unsafe_allow_html=True)

    # Top KPI Row
    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown(
            render_kpi_html(
                "Total Active SKUs",
                str(kpis["total_skus"]),
                "Distinct electrical specifications across 20 categories",
                "#2563EB",
            ),
            unsafe_allow_html=True,
        )
        if st.button("Open Material Directory", key="kpi_btn_skus", use_container_width=True):
            st.session_state["nav_page"] = "Material Master"
            st.rerun()

    with c2:
        st.markdown(
            render_kpi_html(
                "Low Stock Alerts (Warehouse)",
                str(kpis["low_stock_count"]),
                f"{kpis['pending_recommendations']} awaiting human procurement approval",
                "#D97706",
            ),
            unsafe_allow_html=True,
        )
        if st.button("Inspect Low Stock Items", key="kpi_btn_low", use_container_width=True):
            st.session_state["nav_page"] = "Inventory & Stock"
            st.session_state["inv_low_only"] = True
            st.rerun()

    with c3:
        st.markdown(
            render_kpi_html(
                "Usable Inventory Value",
                format_inr(kpis["usable_value_paise"]),
                f"WAC excl. quarantine ({kpis['quarantined_skus']} SKU(s) in Damage Hold)",
                "#16A34A",
            ),
            unsafe_allow_html=True,
        )
        if st.button("Open Stock Overview", key="kpi_btn_val", use_container_width=True):
            st.session_state["nav_page"] = "Inventory & Stock"
            st.session_state["inv_low_only"] = False
            st.rerun()

    c4, c5, c6 = st.columns(3)
    with c4:
        st.markdown(
            render_kpi_html(
                "Active Project Sites",
                str(kpis["active_sites"]),
                "Live industrial & commercial sites holding issued stock",
                "#17324F",
            ),
            unsafe_allow_html=True,
        )
        if st.button("Manage Project Sites", key="kpi_btn_sites", use_container_width=True):
            st.session_state["nav_page"] = "Project Sites"
            st.rerun()

    with c5:
        st.markdown(
            render_kpi_html(
                "Open POs & Pending Actions",
                str(kpis["pending_pos"]),
                "Purchase orders open for partial or full GRN receipt",
                "#2563EB",
            ),
            unsafe_allow_html=True,
        )
        if st.button("Open Purchasing & POs", key="kpi_btn_pos", use_container_width=True):
            st.session_state["nav_page"] = "Purchasing & Finance"
            st.rerun()

    with c6:
        st.markdown(
            render_kpi_html(
                "Outstanding Supplier Dues",
                format_inr(kpis["outstanding_paise"]),
                "Unpaid & partial supplier invoices (decoupled from stock)",
                "#E7A23A",
            ),
            unsafe_allow_html=True,
        )
        if st.button("Open Payables & Invoices", key="kpi_btn_pay", use_container_width=True):
            st.session_state["nav_page"] = "Purchasing & Finance"
            st.rerun()

    st.markdown("<div style='height:0.85rem'></div>", unsafe_allow_html=True)

    # Charts Row 1: Monthly Inward vs Consumption Value & Category Valuation
    ch_l, ch_r = st.columns(2, gap="medium")

    with ch_l:
        st.markdown("#### Material Inward vs Site Consumption Value (INR)")
        st.caption("Chronological ledger value across the past 6 active months")
        m_act = data["monthly_activity"]
        if m_act:
            df_m = pd.DataFrame(m_act)
            fig_m = go.Figure()
            fig_m.add_bar(
                x=df_m["month_label"],
                y=[p / 100.0 for p in df_m["inward_paise"]],
                name="Material Inward (INR)",
                marker_color="#2563EB",
            )
            fig_m.add_bar(
                x=df_m["month_label"],
                y=[p / 100.0 for p in df_m["consumption_paise"]],
                name="Site Consumption (INR)",
                marker_color="#E7A23A",
            )
            fig_m.update_layout(
                barmode="group",
                height=310,
                margin=dict(l=12, r=12, t=12, b=24),
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
                yaxis_title="Value (INR)",
            )
            st.plotly_chart(fig_m, use_container_width=True)
        else:
            st.info("No monthly ledger movements recorded yet.")

    with ch_r:
        st.markdown("#### Usable Inventory Value by Electrical Category")
        st.caption("Company-wide usable warehouse & site stock excluding quarantine")
        c_val = data["category_valuation"][:8]
        if c_val:
            df_c = pd.DataFrame(
                [
                    {
                        "Category": x["category_name"],
                        "Value (INR)": x["usable_value_paise"] / 100.0,
                        "SKUs": x["sku_count"],
                    }
                    for x in reversed(c_val)
                ]
            )
            fig_c = px.bar(
                df_c,
                x="Value (INR)",
                y="Category",
                orientation="h",
                text_auto=".2s",
                color_discrete_sequence=["#17324F"],
            )
            fig_c.update_layout(
                height=310,
                margin=dict(l=12, r=12, t=12, b=24),
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
                yaxis_title="",
            )
            st.plotly_chart(fig_c, use_container_width=True)
        else:
            st.info("No positive usable category valuation recorded.")

    # Charts Row 2: Site Usage vs Held & Top Consumed SKUs
    s_l, s_r = st.columns(2, gap="medium")
    with s_l:
        st.markdown("#### Site-Wise Verified Consumption vs Held Value (INR)")
        st.caption("Issued stock stays On-Site Holding until explicitly logged as Consumed or Returned")
        s_sum = data["site_usage_summary"]
        if s_sum:
            df_s = pd.DataFrame(s_sum)
            fig_s = go.Figure()
            fig_s.add_bar(
                x=df_s["site_code"],
                y=[x / 100.0 for x in df_s["consumed_value_paise"]],
                name="Consumed Cost (INR)",
                marker_color="#16A34A",
            )
            fig_s.add_bar(
                x=df_s["site_code"],
                y=[x / 100.0 for x in df_s["held_value_paise"]],
                name="Remaining Held at Site (INR)",
                marker_color="#2563EB",
            )
            fig_s.update_layout(
                barmode="group",
                height=290,
                margin=dict(l=12, r=12, t=12, b=24),
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
                legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
            )
            st.plotly_chart(fig_s, use_container_width=True)
        else:
            st.info("No active sites recorded.")

    with s_r:
        st.markdown("#### High-Consumption Electrical SKUs (Verified Site Usage)")
        st.caption("Quantities shown in each SKU's native base unit (nos / coil / mtr — never summed across units)")
        top_c = data["top_consumed_materials"]
        if top_c:
            df_top = pd.DataFrame(
                [
                    {
                        "SKU": r["sku_code"],
                        "Material": r["material_name"],
                        "Consumed Qty": format_qty_str(
                            r["consumed_milli"], r["uom"], bool(r["allow_decimal_qty"])
                        ),
                        "Consumed Value": format_inr(r["consumed_value_paise"]),
                    }
                    for r in top_c
                ]
            )
            st.dataframe(df_top, use_container_width=True, hide_index=True, height=275)
        else:
            st.info("No site consumption postings yet.")

    # Operational Attention Tables
    att_l, att_r = st.columns(2, gap="medium")
    with att_l:
        st.markdown("#### Critical Low Stock Attention (Warehouse Scope)")
        lows = data["low_stock_items"]
        if lows:
            df_low = pd.DataFrame(
                [
                    {
                        "SKU": r["sku_code"],
                        "Material": r["name"],
                        "WH Usable": format_qty_str(
                            r["usable_wh_milli"], r["uom"], bool(r["allow_decimal_qty"])
                        ),
                        "Min": format_qty_str(
                            r["min_stock_milli"], r["uom"], bool(r["allow_decimal_qty"])
                        ),
                        "Open PO": format_qty_str(
                            r["open_po_milli"], r["uom"], bool(r["allow_decimal_qty"])
                        ),
                        "Status": "OUT OF STOCK" if r["usable_wh_milli"] == 0 else "LOW STOCK",
                    }
                    for r in lows[:12]
                ]
            )
            st.dataframe(df_low, use_container_width=True, hide_index=True)
        else:
            st.success("All warehouse SKUs meet minimum stock levels.")

    with att_r:
        st.markdown("#### Open & Overdue Supplier Bills")
        invs = data["open_invoices"]
        if invs:
            df_inv = pd.DataFrame(
                [
                    {
                        "Invoice": r["invoice_number"],
                        "Supplier": r["supplier_name"],
                        "Due Date": r["due_date"] or "—",
                        "Outstanding": format_inr(r["outstanding_paise"]),
                        "Status": f"OVERDUE ({r['status']})" if r["is_overdue"] else r["status"],
                    }
                    for r in invs[:12]
                ]
            )
            st.dataframe(df_inv, use_container_width=True, hide_index=True)
        else:
            st.success("No outstanding supplier invoices.")

    # Recent Stock Movements
    st.markdown("#### Recent Immutable Stock Movements")
    rec_mvs = data["recent_movements"]
    if rec_mvs:
        df_mv = pd.DataFrame(
            [
                {
                    "Movement": m["movement_type"].replace("_", " "),
                    "SKU": m["sku_code"],
                    "Material": m["material_name"],
                    "Qty": format_qty_str(m["qty_milli"], m["uom"], bool(m["allow_decimal_qty"])),
                    "Doc Ref": m["document_ref"],
                    "Value": format_inr(m["total_cost_paise"]),
                    "Posted Date": str(m["movement_at"])[:10],
                }
                for m in rec_mvs
            ]
        )
        st.dataframe(df_mv, use_container_width=True, hide_index=True)
    else:
        st.info("No stock movements posted yet.")
    _ = esc(actor.role.value)
