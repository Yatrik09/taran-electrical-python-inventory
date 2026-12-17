"""Inventory & Stock Control: Multi-location overview, Opening stock, Quarantine, Ledger Reversals & Cycle Counts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from taran_app.config import ActorContext, Role
from taran_app.services import inventory_service as inv_service
from taran_app.services import materials_service, reconciliation_service
from taran_app.services.common import format_inr, format_qty_str, milli_to_dec, to_milli, to_paise
from taran_app.ui.theme import (
    execute_service_action,
    get_stable_op_token,
    render_page_header,
    rotate_op_token,
)


def _stock_status_label(row: dict[str, Any]) -> str:
    if row["stock_condition"] == "DAMAGED":
        return "Damaged / Quarantined"
    if row["qty_milli"] == 0:
        return "Out of Stock"
    if row["qty_milli"] <= row["min_stock_milli"]:
        return "Low Stock"
    return "In Stock"


def render_inventory_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Inventory & Stock Control",
        "Real-time balances across godowns, sites, in-transit, and damaged quarantine pools backed by immutable ledger",
        "TARAN ELECTRICAL / INVENTORY & LEDGER",
    )

    # Ledger Integrity Verification Bar
    c_chk, c_sp = st.columns([1.4, 3])
    if c_chk.button("Verify Ledger-to-Balance Consistency", use_container_width=True, key="btn_recon_ledger"):
        recon = inv_service.reconcile_ledger_totals(db_path)
        if recon["is_balanced"]:
            st.success(f"Ledger integrity check passed: all {recon['checked_pairs']} (location, SKU, condition) pairs match.")
        else:
            st.error(f"Discrepancy detected in {len(recon['mismatches'])} pair(s)!")

    balances = inv_service.list_stock_balances(db_path)
    locations = inv_service.list_locations(db_path)
    materials = materials_service.list_materials(db_path)
    categories = materials_service.list_categories(db_path)
    brands = sorted({m["brand"] for m in materials if m.get("brand")})

    tab_overview, tab_ops, tab_ledger, tab_recon = st.tabs(
        [
            f"Stock Overview ({len(balances)})",
            "Opening Stock & Quarantine",
            "Immutable Ledger & Reversals",
            "Physical Reconciliations",
        ]
    )

    with tab_overview:
        f1, f2, f3, f4, f5 = st.columns([1.8, 1.3, 1.1, 1.0, 0.8])
        q_bal = f1.text_input("Search SKU, material, or location", key="inv_bal_search")
        loc_map = {"": "All Locations", **{l["id"]: f"{l['name']} ({l['location_type']})" for l in locations}}
        sel_loc = f2.selectbox("Location", list(loc_map.keys()), format_func=lambda k: loc_map[k], key="inv_bal_loc")
        cat_map = {"": "All Categories", **{c["code"]: c["name"] for c in categories}}
        sel_cat = f3.selectbox("Category", list(cat_map.keys()), format_func=lambda k: cat_map[k], key="inv_bal_cat")
        sel_brand = f4.selectbox("Brand", ["", *brands], format_func=lambda b: "All Brands" if not b else b, key="inv_bal_brand")
        low_only = f5.checkbox("Low Stock Only", value=bool(st.session_state.pop("inv_low_only", False)), key="inv_bal_low")

        filtered = []
        for b in balances:
            if sel_loc and b["location_id"] != sel_loc:
                continue
            if sel_cat and b["category_code"] != sel_cat:
                continue
            if sel_brand and b["brand"] != sel_brand:
                continue
            if low_only and (b["stock_condition"] == "DAMAGED" or b["qty_milli"] > b["min_stock_milli"]):
                continue
            if q_bal.strip():
                hay = f"{b['sku_code']} {b['material_name']} {b['brand']} {b['location_name']}".lower()
                if q_bal.strip().lower() not in hay:
                    continue
            filtered.append(b)

        df_out = pd.DataFrame(
            [
                {
                    "SKU Code": r["sku_code"],
                    "Material Name": r["material_name"],
                    "Brand": r["brand"],
                    "Location": r["location_name"],
                    "Pool": r["location_type"],
                    "Condition": r["stock_condition"],
                    "Available": format_qty_str(r["qty_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                    "Min": format_qty_str(r["min_stock_milli"], r["uom"], bool(r["allow_decimal_qty"])),
                    "Usable Value": format_inr(r["stock_value_paise"]) if r["stock_condition"] == "USABLE" else "Excluded (Quarantine)",
                    "Status": _stock_status_label(r),
                }
                for r in filtered
            ]
        )

        # Pagination
        pg_size = 25
        tot_pg = max(1, (len(df_out) + pg_size - 1) // pg_size)
        cur_pg = min(int(st.session_state.get("inv_page", 1)), tot_pg)
        s_i = (cur_pg - 1) * pg_size
        if not df_out.empty:
            st.dataframe(df_out.iloc[s_i : s_i + pg_size], use_container_width=True, hide_index=True)
            d1, d2, d3, d4 = st.columns([1, 1.5, 1, 1.2])
            if d1.button("Prev Page", disabled=(cur_pg <= 1), key="inv_prev"):
                st.session_state["inv_page"] = cur_pg - 1
                st.rerun()
            d2.caption(f"Rows {s_i + 1}–{min(s_i + pg_size, len(df_out))} of {len(df_out)} · Page {cur_pg}/{tot_pg}")
            if d3.button("Next Page", disabled=(cur_pg >= tot_pg), key="inv_next"):
                st.session_state["inv_page"] = cur_pg + 1
                st.rerun()
            d4.download_button(
                "Export Filtered CSV",
                data=df_out.to_csv(index=False).encode("utf-8"),
                file_name="taran_stock_overview.csv",
                mime="text/csv",
                use_container_width=True,
            )
        else:
            st.info("No matching stock balances found.")

    with tab_ops:
        wh_locs = [l for l in locations if l["location_type"] in {"WAREHOUSE", "SITE"}]
        loc_opts = {l["id"]: f"{l['name']} ({l['location_type']})" for l in wh_locs}
        mat_opts = {m["id"]: f"{m['sku_code']} — {m['name']} ({m['uom']})" for m in materials}

        op_l, op_r = st.columns(2, gap="medium")
        with op_l:
            st.markdown("#### Record Opening Stock")
            with st.form("opening_stock_form"):
                o_loc = st.selectbox("Target Warehouse / Site", list(loc_opts.keys()), format_func=lambda k: loc_opts[k], key="open_loc")
                o_mat = st.selectbox("Material SKU", list(mat_opts.keys()), format_func=lambda k: mat_opts[k], key="open_mat")
                o_qty = st.number_input("Quantity", min_value=0.001, value=10.0, step=1.0, key="open_qty")
                o_rate = st.number_input("Unit Cost (INR, optional override — 0 uses Std Rate)", min_value=0.0, value=0.0, step=10.0, key="open_rate")
                o_reason = st.text_input("Audit Reason", value="Verified opening godown count", key="open_reason")
                if st.form_submit_button("Post Opening Balance", type="primary"):
                    tok = get_stable_op_token("opening", {"l": o_loc, "m": o_mat, "q": o_qty, "r": o_rate, "rsn": o_reason})
                    ok = execute_service_action(
                        lambda: inv_service.post_opening_stock(
                            db_path,
                            idempotency_key=tok,
                            location_id=o_loc,
                            material_id=o_mat,
                            qty_milli=to_milli(o_qty),
                            unit_rate_paise=to_paise(o_rate) if o_rate > 0 else None,
                            movement_at=None,
                            reason=o_reason,
                            actor=actor,
                        ),
                        success_prefix="Opening balance posted to stock ledger.",
                    )
                    if ok:
                        st.rerun()

        with op_r:
            st.markdown("#### Quarantine Damaged Stock")
            with st.form("damage_quarantine_form"):
                d_loc = st.selectbox("Source Location", list(loc_opts.keys()), format_func=lambda k: loc_opts[k], key="dmg_loc")
                d_mat = st.selectbox("Material SKU", list(mat_opts.keys()), format_func=lambda k: mat_opts[k], key="dmg_mat")
                d_qty = st.number_input("Damaged Qty to Quarantine", min_value=0.001, value=1.0, step=1.0, key="dmg_qty")
                d_reason = st.text_input("Inspection Reason", value="Damaged insulation / housing observed on inspection", key="dmg_reason")
                if st.form_submit_button("Move to Quarantine Hold", type="primary"):
                    tok = get_stable_op_token("dmg", {"l": d_loc, "m": d_mat, "q": d_qty, "rsn": d_reason})
                    ok = execute_service_action(
                        lambda: inv_service.post_damage_mark(
                            db_path,
                            idempotency_key=tok,
                            from_location_id=d_loc,
                            material_id=d_mat,
                            qty_milli=to_milli(d_qty),
                            movement_at=None,
                            reason=d_reason,
                            actor=actor,
                        ),
                        success_prefix="Damaged stock moved to Quarantine Hold (excluded from usable stock).",
                    )
                    if ok:
                        st.rerun()

    with tab_ledger:
        mvs = inv_service.list_stock_movements(db_path, limit=120)
        if mvs:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Move No": m["movement_no"],
                            "Type": m["movement_type"],
                            "SKU": m["sku_code"],
                            "From": m.get("from_location_name") or "External",
                            "To": m.get("to_location_name") or "Consumed/Out",
                            "Cond": m["stock_condition"],
                            "Qty": format_qty_str(m["qty_milli"], m["uom"], bool(m["allow_decimal_qty"])),
                            "Value": format_inr(m["total_cost_paise"]),
                            "Doc Ref": m["document_ref"],
                            "Date": str(m["movement_at"])[:10],
                        }
                        for m in mvs
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

            st.markdown("#### Post Linked Reversal (Audit-Tracked Correction)")
            rev_candidates = {
                m["id"]: f"{m['movement_no']} | {m['movement_type']} | {m['sku_code']} | {format_qty_str(m['qty_milli'], m['uom'], bool(m['allow_decimal_qty']))} ({m['document_ref']})"
                for m in mvs
                if m["movement_type"] != "REVERSAL"
            }
            if rev_candidates:
                with st.form("reverse_movement_form"):
                    sel_rev = st.selectbox("Movement to Reverse", list(rev_candidates.keys()), format_func=lambda k: rev_candidates[k])
                    rev_reason = st.text_input("Correction Reason*", placeholder="e.g. Incorrect quantity entered on voucher")
                    if st.form_submit_button("Post Linked Reversal"):
                        tok = get_stable_op_token("rev", {"mid": sel_rev, "rsn": rev_reason})
                        ok = execute_service_action(
                            lambda: inv_service.reverse_stock_movement(
                                db_path,
                                movement_id=sel_rev,
                                idempotency_key=tok,
                                reason=rev_reason,
                                actor=actor,
                            ),
                            success_prefix="Linked REVERSAL movement posted; original history preserved.",
                        )
                        if ok:
                            rotate_op_token("rev")
                            st.rerun()

    with tab_recon:
        rec_l, rec_r = st.columns([1.0, 1.3], gap="medium")
        with rec_l:
            st.markdown("#### Submit Physical Cycle Count")
            with st.form("submit_reconciliation_form"):
                r_loc = st.selectbox(
                    "Counted Location",
                    [l["id"] for l in locations if l["location_type"] in {"WAREHOUSE", "SITE"}],
                    format_func=lambda lid: next(l["name"] for l in locations if l["id"] == lid),
                    key="rec_loc",
                )
                r_mat = st.selectbox(
                    "SKU Counted",
                    [m["id"] for m in materials],
                    format_func=lambda mid: next(f"{m['sku_code']} — {m['name']} ({m['uom']})" for m in materials if m["id"] == mid),
                    key="rec_mat",
                )
                r_phys = st.number_input("Actual Physical Qty Counted", min_value=0.0, value=10.0, step=1.0, key="rec_phys")
                r_reason = st.text_input("Count Notes*", value="Physical verification cycle count", key="rec_reason")
                if st.form_submit_button("Submit Count for Admin Review", type="primary"):
                    ok = execute_service_action(
                        lambda: reconciliation_service.submit_reconciliation(
                            db_path,
                            location_id=r_loc,
                            stock_condition="USABLE",
                            reason=r_reason,
                            lines=[{"material_id": r_mat, "physical_qty_milli": to_milli(r_phys)}],
                            actor=actor,
                        ),
                        success_prefix="Physical reconciliation count submitted for Admin review.",
                    )
                    if ok:
                        st.rerun()

        with rec_r:
            st.markdown("#### Cycle Count History & Admin Approval")
            recs = reconciliation_service.list_reconciliations(db_path)
            if recs:
                for rec in recs[:15]:
                    st.markdown(f"**{rec['reconciliation_no']}** · `{rec['status']}` · {rec['location_name']}")
                    st.caption(rec["reason"])
                    for ln in rec["lines"]:
                        st.caption(
                            f"• {ln['sku_code']}: System {milli_to_dec(ln['system_qty_snapshot_milli']):g} → "
                            f"Physical {milli_to_dec(ln['physical_qty_milli']):g} {ln['uom']} "
                            f"(Variance: {milli_to_dec(ln['variance_milli']):+g})"
                        )
                    if rec["status"] == "SUBMITTED" and actor.role == Role.ADMIN:
                        b1, b2 = st.columns(2)
                        if b1.button("Approve & Post Adjustment", key=f"app_rec_{rec['id']}", type="primary"):
                            execute_service_action(
                                lambda r=rec: reconciliation_service.review_reconciliation(
                                    db_path,
                                    rec_id=r["id"],
                                    decision="APPROVED",
                                    idempotency_key=f"rec-app-{r['id']}",
                                    reason="Cycle variance approved by Admin",
                                    actor=actor,
                                ),
                                success_prefix=f"Approved & adjusted {rec['reconciliation_no']}.",
                            )
                            st.rerun()
                        if b2.button("Reject", key=f"rej_rec_{rec['id']}"):
                            execute_service_action(
                                lambda r=rec: reconciliation_service.review_reconciliation(
                                    db_path,
                                    rec_id=r["id"],
                                    decision="REJECTED",
                                    idempotency_key=f"rec-rej-{r['id']}",
                                    reason="Recount requested by Admin",
                                    actor=actor,
                                ),
                                success_prefix=f"Rejected {rec['reconciliation_no']}.",
                            )
                            st.rerun()
                    st.divider()
            else:
                st.info("No physical reconciliations recorded.")
