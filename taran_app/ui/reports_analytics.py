"""Filtered Inventory, Site Cost, Supplier Aging & Valuation Reports with CSV Export."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from taran_app.config import DEMO_REFERENCE_DATE, ActorContext
from taran_app.services import finance_service, materials_service, procurement_service, reports_service
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import format_inr, format_qty_str, milli_to_dec
from taran_app.ui.theme import render_page_header


def render_reports_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Reports, Analytics & CSV Exports",
        "Cross-filtered stock movements, warehouse/site valuation, and supplier aging reconciled to the ledger",
        "TARAN ELECTRICAL / INTELLIGENCE / REPORTS",
    )

    materials = materials_service.list_materials(db_path)
    locations = inv_service.list_locations(db_path)
    suppliers = procurement_service.list_suppliers(db_path)

    tab_ledger, tab_val, tab_sup = st.tabs(
        ["Stock Movement Report", "Warehouse & Site Valuation", "Supplier Payables & Aging"]
    )

    with tab_ledger:
        f1, f2, f3, f4, f5 = st.columns([1.4, 1.4, 1.1, 0.9, 0.9])
        mat_opts = {"": "All Materials", **{m["id"]: f"{m['sku_code']} — {m['name']}" for m in materials}}
        sel_m = f1.selectbox("Material SKU", list(mat_opts.keys()), format_func=lambda k: mat_opts[k], key="rep_mat")

        loc_opts = {"": "All Locations / Sites", **{l["id"]: f"{l['name']} ({l['location_type']})" for l in locations}}
        sel_l = f2.selectbox("Location / Site", list(loc_opts.keys()), format_func=lambda k: loc_opts[k], key="rep_loc")

        mtypes = [
            "",
            "OPENING_BALANCE",
            "INWARD_GRN",
            "DIRECT_TRANSFER",
            "TRANSFER_OUT",
            "TRANSFER_IN",
            "SITE_CONSUMPTION",
            "SITE_RETURN",
            "DAMAGE_MARKED",
            "ADJUSTMENT_IN",
            "ADJUSTMENT_OUT",
            "REVERSAL",
        ]
        sel_mt = f3.selectbox("Movement Type", mtypes, format_func=lambda x: "All Types" if not x else x, key="rep_mt")
        d_from = f4.date_input("From Date", value=DEMO_REFERENCE_DATE - timedelta(days=90), key="rep_df")
        d_to = f5.date_input("To Date", value=DEMO_REFERENCE_DATE, key="rep_dt")

        rows = reports_service.query_filtered_ledger_report(
            db_path,
            material_id=sel_m or None,
            location_id=sel_l or None,
            movement_type=sel_mt or None,
            date_from=d_from.isoformat(),
            date_to=d_to.isoformat(),
        )
        if rows:
            df_rep = pd.DataFrame(
                [
                    {
                        "Date": str(r["movement_at"])[:10],
                        "Move No": r["movement_no"],
                        "Type": r["movement_type"],
                        "SKU": r["sku_code"],
                        "Material": r["material_name"],
                        "From": r.get("from_location_name") or "External",
                        "To": r.get("to_location_name") or "Consumed",
                        "Condition": r["stock_condition"],
                        "Qty": format_qty_str(r["qty_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                        "Numeric Qty": float(milli_to_dec(r["qty_milli"])),
                        "Unit": r["uom"],
                        "Value": format_inr(r["total_cost_paise"]),
                        "Doc Ref": r["document_ref"],
                    }
                    for r in rows
                ]
            )
            st.dataframe(df_rep, use_container_width=True, hide_index=True)
            total_val = sum(int(r["total_cost_paise"]) for r in rows)
            c_tot, c_dl = st.columns([2, 1])
            c_tot.caption(f"Matched **{len(rows)}** ledger rows · Combined movement value: **{format_inr(total_val)}** (quantities kept unit-separate)")
            c_dl.download_button(
                "Download Report CSV",
                data=df_rep.to_csv(index=False).encode("utf-8"),
                file_name="taran_ledger_report.csv",
                mime="text/csv",
                use_container_width=True,
            )
        else:
            st.info("No stock movements matched your filter range.")

    with tab_val:
        ov = reports_service.get_dashboard_overview(db_path)
        cat_df = pd.DataFrame(
            [
                {
                    "Category": c["category_name"],
                    "Active SKUs": c["sku_count"],
                    "Usable Value": format_inr(c["usable_value_paise"]),
                }
                for c in ov["category_valuation"]
            ]
        )
        st.markdown("#### Valuation Summary by Category")
        st.dataframe(cat_df, use_container_width=True, hide_index=True)

    with tab_sup:
        sup_map = {"": "All Suppliers", **{s["id"]: s["name"] for s in suppliers}}
        sel_sup = st.selectbox("Filter Supplier", list(sup_map.keys()), format_func=lambda k: sup_map[k], key="rep_sup")
        invs = finance_service.list_invoices(db_path, supplier_id=sel_sup or None)
        if invs:
            df_inv = pd.DataFrame(
                [
                    {
                        "Invoice No": i["invoice_number"],
                        "Supplier": i["supplier_name"],
                        "Invoice Date": i["invoice_date"],
                        "Due Date": i["due_date"] or "—",
                        "Total": format_inr(i["total_paise"]),
                        "Paid": format_inr(i["paid_paise"]),
                        "Outstanding": format_inr(i["outstanding_paise"]),
                        "Status": i["status"],
                    }
                    for i in invs
                ]
            )
            st.dataframe(df_inv, use_container_width=True, hide_index=True)
            st.download_button(
                "Download Supplier Dues CSV",
                data=df_inv.to_csv(index=False).encode("utf-8"),
                file_name="taran_supplier_payables.csv",
                mime="text/csv",
            )
    _ = actor
