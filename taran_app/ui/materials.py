"""Electrical Material Master page: 90-SKU directory, spec details, category-aware creation & audited edits."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from taran_app.config import ALL_UOMS, DISCRETE_UOMS, ActorContext
from taran_app.services import materials_service
from taran_app.services.common import (
    calc_total_cost_paise,
    format_inr,
    format_qty_str,
    milli_to_dec,
    paise_to_dec,
)
from taran_app.ui.theme import esc, execute_service_action, render_page_header


def _spec_summary(mat: dict[str, Any]) -> str:
    parts: list[str] = []
    if mat.get("current_rating_amps_x100"):
        parts.append(f"{mat['current_rating_amps_x100'] / 100:g}A")
    if mat.get("poles"):
        parts.append(str(mat["poles"]))
    if mat.get("core_count") and mat.get("cross_section_sqmm_x100"):
        parts.append(f"{mat['core_count']}C x {mat['cross_section_sqmm_x100'] / 100:g} sq.mm")
    elif mat.get("cross_section_sqmm_x100"):
        parts.append(f"{mat['cross_section_sqmm_x100'] / 100:g} sq.mm")
    if mat.get("voltage_rating"):
        parts.append(str(mat["voltage_rating"]))
    if mat.get("armoured") is True:
        parts.append("Armoured")
    return " · ".join(parts) if parts else "Standard Spec"


def render_materials_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Electrical Material Master",
        "Distinct engineering SKUs by brand, rating, curve, core size, and discrete vs. linear UOM rules",
        "TARAN ELECTRICAL / INVENTORY / MATERIAL MASTER",
    )

    categories = materials_service.list_categories(db_path)
    all_mats = materials_service.list_materials(db_path)
    brands = sorted({m["brand"] for m in all_mats if m.get("brand")})

    # Search & Filter Controls
    f1, f2, f3, f4 = st.columns([2.2, 1.4, 1.2, 1.0])
    q_search = f1.text_input(
        "Search SKU, MCB, cable size, or brand",
        placeholder="e.g. MCB, 4C x 16, Polycab, TE-MCB...",
        key="mat_search_q",
    )
    cat_options = {"": "All Categories (20)", **{c["id"]: c["name"] for c in categories}}
    sel_cat = f2.selectbox(
        "Category", options=list(cat_options.keys()), format_func=lambda k: cat_options[k], key="mat_filter_cat"
    )
    brand_opts = ["", *brands]
    sel_brand = f3.selectbox(
        "Brand", options=brand_opts, format_func=lambda b: "All Brands" if not b else b, key="mat_filter_brand"
    )
    sort_by = f4.selectbox("Sort By", ["SKU Code", "Std Rate (High-Low)", "Std Rate (Low-High)", "Name"], key="mat_sort")

    filtered = materials_service.list_materials(
        db_path, q=q_search, category_id=sel_cat or None, brand=sel_brand or None
    )
    if sort_by == "Std Rate (High-Low)":
        filtered.sort(key=lambda x: x["standard_rate_paise"], reverse=True)
    elif sort_by == "Std Rate (Low-High)":
        filtered.sort(key=lambda x: x["standard_rate_paise"])
    elif sort_by == "Name":
        filtered.sort(key=lambda x: x["name"])

    # Pagination
    page_size = 20
    total_pages = max(1, (len(filtered) + page_size - 1) // page_size)
    cur_page = min(int(st.session_state.get("mat_page", 1)), total_pages)
    start_idx = (cur_page - 1) * page_size
    paged = filtered[start_idx : start_idx + page_size]

    st.markdown(f"#### Active SKU Directory ({len(filtered)})")
    if paged:
        df = pd.DataFrame(
            [
                {
                    "SKU Code": m["sku_code"],
                    "Material Name": m["name"],
                    "Brand": m["brand"],
                    "Category": m["category_code"],
                    "Specification": _spec_summary(m),
                    "WH Usable": format_qty_str(m["usable_wh_milli"], m["uom"], bool(m["allow_decimal_qty"])),
                    "Min Stock": format_qty_str(m["min_stock_milli"], m["uom"], bool(m["allow_decimal_qty"])),
                    "Std Rate": format_inr(m["standard_rate_paise"]),
                }
                for m in paged
            ]
        )
        st.dataframe(df, use_container_width=True, hide_index=True)

        p1, p2, p3 = st.columns([1, 2, 1])
        if p1.button("Previous Page", disabled=(cur_page <= 1), key="mat_prev"):
            st.session_state["mat_page"] = cur_page - 1
            st.rerun()
        p2.markdown(
            f"<div style='text-align:center;font-size:0.84rem;color:#64748B;padding-top:0.4rem;'>"
            f"Showing {start_idx + 1}–{min(start_idx + page_size, len(filtered))} of {len(filtered)} SKUs · Page {cur_page} / {total_pages}</div>",
            unsafe_allow_html=True,
        )
        if p3.button("Next Page", disabled=(cur_page >= total_pages), key="mat_next"):
            st.session_state["mat_page"] = cur_page + 1
            st.rerun()
    else:
        st.info("No materials match your search or category filter.")

    st.markdown("<div style='height:0.65rem'></div>", unsafe_allow_html=True)

    # Workspace Tabs: Inspect Details, Create New SKU, Edit Specification
    tab_inspect, tab_create, tab_edit = st.tabs(
        ["Inspect SKU Details & Ledger", "Add Material SKU", "Edit Material & Thresholds"]
    )

    with tab_inspect:
        if all_mats:
            mat_lookup = {m["id"]: f"{m['sku_code']} — {m['name']}" for m in all_mats}
            sel_mid = st.selectbox(
                "Select SKU to inspect technical specs, multi-location stock & AI forecast",
                options=list(mat_lookup.keys()),
                format_func=lambda k: mat_lookup[k],
                key="mat_inspect_id",
            )
            ov = materials_service.get_material_overview(db_path, sel_mid)
            mat = ov["material"]
            wac_inr = float(mat["wac_scaled"]) / 10000.0
            i1, i2, i3, i4 = st.columns(4)
            i1.metric("SKU Code", mat["sku_code"])
            i2.metric("Weighted Avg Cost", f"₹{wac_inr:,.2f} / {mat['uom']}")
            i3.metric("Min / Reorder", f"{milli_to_dec(mat['min_stock_milli']):g} / {milli_to_dec(mat['reorder_milli']):g} {mat['uom']}")
            i4.metric("HSN / GST", f"{mat.get('hsn_code') or '—'} · {mat['gst_rate_bps'] / 100:.0f}%")

            st.caption(f"Engineering Summary: {_spec_summary(mat)} · Brand: {esc(mat['brand'])} · Category: {esc(mat['category_name'])}")
            if mat.get("extra_specs"):
                st.write("**Technical Attributes:**", mat["extra_specs"])

            if ov["latest_forecast"]:
                fc = ov["latest_forecast"]
                st.info(
                    f"**Latest {fc['horizon_days']}d Forecast ({fc['forecast_mode']}):** "
                    f"P50 = {milli_to_dec(fc['predicted_p50_milli']):g} {mat['uom']} "
                    f"(P10–P90: {milli_to_dec(fc['predicted_p10_milli'] or 0):g} – {milli_to_dec(fc['predicted_p90_milli'] or 0):g})"
                )

            b_col, m_col = st.columns(2)
            with b_col:
                st.markdown("**Location Balances**")
                if ov["balances"]:
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Location": b["location_name"],
                                    "Condition": b["stock_condition"],
                                    "Qty": format_qty_str(b["qty_milli"], mat["uom"], bool(mat["allow_decimal_qty"])),
                                    "Value": format_inr(b["value_paise"]) if b["stock_condition"] == "USABLE" else "Excluded",
                                }
                                for b in ov["balances"]
                            ]
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.info("Zero stock currently held across all locations.")
            with m_col:
                st.markdown("**Recent Stock Movements**")
                if ov["recent_movements"]:
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Type": mv["movement_type"],
                                    "Qty": format_qty_str(mv["qty_milli"], mat["uom"], bool(mat["allow_decimal_qty"])),
                                    "Doc": mv["document_ref"],
                                    "Date": str(mv["movement_at"])[:10],
                                }
                                for mv in ov["recent_movements"]
                            ]
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )
                else:
                    st.info("No movement history for this SKU yet.")

    with tab_create:
        expand_create = bool(st.session_state.pop("open_add_sku", False))
        _ = expand_create
        with st.form("create_material_form", clear_on_submit=False):
            c_cat_map = {c["id"]: f"{c['code']} — {c['name']}" for c in categories}
            c_code_by_id = {c["id"]: c["code"] for c in categories}
            fc1, fc2, fc3 = st.columns(3)
            new_cat = fc1.selectbox(
                "Category*", options=list(c_cat_map.keys()), format_func=lambda k: c_cat_map[k]
            )
            new_sku = fc2.text_input("SKU Code*", placeholder="TE-MCB-SCH-DP32")
            new_brand = fc3.text_input("Brand / Make*", placeholder="Schneider Electric")

            fn1, fn2, fn3 = st.columns([2, 1, 1])
            new_name = fn1.text_input("Material Name*", placeholder="Schneider Electric Acti9 32A 2P C-Curve MCB")
            new_uom = fn2.selectbox("Unit of Measure*", sorted(ALL_UOMS), index=sorted(ALL_UOMS).index("nos"))
            new_rate = fn3.number_input("Std Rate (INR)*", min_value=0.0, value=480.0, step=10.0)

            fs1, fs2, fs3, fs4 = st.columns(4)
            new_volt = fs1.text_input("Voltage Rating", placeholder="240/415V AC")
            new_amps = fs2.number_input("Current Rating (A)", min_value=0.0, value=0.0, step=1.0)
            new_poles = fs3.text_input("Poles", placeholder="DP / 4P")
            new_sqmm = fs4.number_input("Conductor Size (sq.mm)", min_value=0.0, value=0.0, step=0.5)

            ft1, ft2, ft3, ft4 = st.columns(4)
            new_cores = ft1.number_input("Cores (Cables)", min_value=0, value=0, step=1)
            new_arm = ft2.selectbox("Armoured (Cables)", ["N/A", "Armoured", "Unarmoured"])
            new_min = ft3.number_input("Min Stock Threshold*", min_value=0.0, value=20.0, step=1.0)
            new_reord = ft4.number_input("Standard Reorder Qty*", min_value=0.0, value=40.0, step=1.0)

            submitted_create = st.form_submit_button("Create Material SKU", type="primary")
            if submitted_create:
                extra = {"created_category_code": c_code_by_id.get(new_cat, "")}
                step_ok = execute_service_action(
                    lambda: materials_service.create_material(
                        db_path,
                        category_id=new_cat,
                        sku_code=new_sku,
                        name=new_name,
                        brand=new_brand,
                        uom=new_uom,
                        voltage_rating=new_volt or None,
                        current_rating_amps=new_amps if new_amps > 0 else None,
                        poles=new_poles or None,
                        core_count=int(new_cores) if new_cores > 0 else None,
                        cross_section_sqmm=new_sqmm if new_sqmm > 0 else None,
                        armoured=(True if new_arm == "Armoured" else False if new_arm == "Unarmoured" else None),
                        min_stock_level=int(new_min) if new_uom in DISCRETE_UOMS and new_min == int(new_min) else new_min,
                        reorder_qty=int(new_reord) if new_uom in DISCRETE_UOMS and new_reord == int(new_reord) else new_reord,
                        standard_rate=new_rate,
                        extra_specs=extra,
                        actor=actor,
                    ),
                    success_prefix=f"Created Material SKU {new_sku.strip().upper()}.",
                )
                if step_ok:
                    st.rerun()

    with tab_edit:
        if all_mats:
            edit_lookup = {m["id"]: f"{m['sku_code']} — {m['name']}" for m in all_mats}
            edit_mid = st.selectbox(
                "Select SKU to edit", options=list(edit_lookup.keys()), format_func=lambda k: edit_lookup[k], key="mat_edit_sel"
            )
            cur_mat = next(m for m in all_mats if m["id"] == edit_mid)
            with st.form("edit_material_form", clear_on_submit=False):
                e1, e2 = st.columns([2, 1])
                e_name = e1.text_input("Material Name*", value=cur_mat["name"])
                e_brand = e2.text_input("Brand*", value=cur_mat["brand"])
                e3, e4, e5, e6 = st.columns(4)
                e_min = e3.number_input(
                    f"Min Stock ({cur_mat['uom']})",
                    min_value=0.0,
                    value=float(milli_to_dec(cur_mat["min_stock_milli"])),
                    step=1.0,
                )
                e_reord = e4.number_input(
                    f"Reorder Qty ({cur_mat['uom']})",
                    min_value=0.0,
                    value=float(milli_to_dec(cur_mat["reorder_milli"])),
                    step=1.0,
                )
                e_lead = e5.number_input("Lead Time (days)", min_value=0, value=int(cur_mat["lead_time_days"]), step=1)
                e_rate = e6.number_input(
                    "Std Rate (INR)",
                    min_value=0.0,
                    value=float(paise_to_dec(cur_mat["standard_rate_paise"])),
                    step=10.0,
                )
                e_reason = st.text_input(
                    "Audit Reason for Edit*",
                    placeholder="e.g. Updated vendor price revision & minimum safety buffer",
                )
                if st.form_submit_button("Save Specification Changes", type="primary"):
                    step_ok = execute_service_action(
                        lambda: materials_service.update_material(
                            db_path,
                            material_id=edit_mid,
                            name=e_name,
                            brand=e_brand,
                            min_stock_level=int(e_min) if not cur_mat["allow_decimal_qty"] and e_min == int(e_min) else e_min,
                            reorder_qty=int(e_reord) if not cur_mat["allow_decimal_qty"] and e_reord == int(e_reord) else e_reord,
                            lead_time_days=int(e_lead),
                            standard_rate=e_rate,
                            reason=e_reason,
                            actor=actor,
                        ),
                        success_prefix=f"Updated specification for {cur_mat['sku_code']} (audit logged).",
                    )
                    if step_ok:
                        st.rerun()
    _ = calc_total_cost_paise
