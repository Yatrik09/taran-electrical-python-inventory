"""Guided Stock Inward (Physical GRN Intake), Outward Dispatch, and 2-Step In-Transit Receipt Confirmation."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st

from taran_app.config import DEMO_REFERENCE_DATE, ActorContext
from taran_app.services import inventory_service as inv_service
from taran_app.services import materials_service, procurement_service
from taran_app.services.common import format_qty_str, milli_to_dec, paise_to_dec, to_milli, to_paise
from taran_app.ui.theme import (
    execute_service_action,
    get_stable_op_token,
    render_page_header,
    rotate_op_token,
)


def render_inward_outward_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Stock Inward, Outward & In-Transit Transfers",
        "Record physical supplier receipts (accepted/damaged splits), dispatch to project sites, and confirm transit arrivals",
        "TARAN ELECTRICAL / INVENTORY / MOVEMENTS",
    )

    locations = inv_service.list_locations(db_path)
    materials = materials_service.list_materials(db_path)
    suppliers = procurement_service.list_suppliers(db_path)
    orders = procurement_service.list_purchase_orders(db_path)
    receipts = procurement_service.list_goods_receipts(db_path)
    transfers = inv_service.list_transfers(db_path)

    wh_locs = [l for l in locations if l["location_type"] == "WAREHOUSE"]
    op_locs = [l for l in locations if l["location_type"] in {"WAREHOUSE", "SITE"}]

    pending_in_transit = sum(1 for t in transfers if t["status"] == "IN_TRANSIT")
    sub_opts = [
        "Stock Inward (GRN)",
        "Stock Outward & Transfers",
        f"Pending In-Transit Receipts ({pending_in_transit})",
    ]
    default_sub = st.session_state.pop("io_subtab", None)
    if default_sub not in sub_opts:
        default_sub = st.session_state.get("io_active_tab", sub_opts[0])
        if default_sub not in sub_opts:
            default_sub = sub_opts[0]
    active_sub = st.segmented_control(
        "Movement Workflow",
        options=sub_opts,
        default=default_sub,
        key="io_active_tab_ctrl",
    ) or sub_opts[0]
    st.session_state["io_active_tab"] = active_sub

    if active_sub == "Stock Inward (GRN)":
        st.caption(
            "Accounting rule: Only ACCEPTED physical quantities increase usable warehouse stock. "
            "Damaged quantities route to Quarantine; Rejected quantities add zero stock."
        )
        grn_l, grn_r = st.columns([1.05, 1.2], gap="medium")
        with grn_l:
            st.markdown("#### Guided Physical Goods Receipt (GRN)")
            open_pos = [po for po in orders if po["status"] in {"APPROVED", "SENT", "PARTIALLY_RECEIVED"}]
            po_opts = {"": "Direct Receipt (Without PO)", **{po["id"]: f"{po['po_number']} — {po['supplier_name']} ({po['status']})" for po in open_pos}}
            sel_po_id = st.selectbox("Link Purchase Order (Optional)", list(po_opts.keys()), format_func=lambda k: po_opts[k], key="grn_po_link")

            selected_po = next((po for po in open_pos if po["id"] == sel_po_id), None)
            default_sup = selected_po["supplier_id"] if selected_po else (suppliers[0]["id"] if suppliers else "")

            with st.form("physical_grn_form"):
                sup_map = {s["id"]: s["name"] for s in suppliers}
                wh_map = {w["id"]: w["name"] for w in wh_locs}
                g_sup = st.selectbox(
                    "Supplier*",
                    list(sup_map.keys()),
                    index=list(sup_map.keys()).index(default_sup) if default_sup in sup_map else 0,
                    format_func=lambda k: sup_map[k],
                )
                g_wh = st.selectbox("Receiving Warehouse*", list(wh_map.keys()), format_func=lambda k: wh_map[k])
                g_challan = st.text_input("Vendor Delivery Challan No", placeholder="CH-DEMO-2610")

                if selected_po and selected_po["lines"]:
                    po_line_map = {
                        ln["id"]: f"{ln['sku_code']} — {ln['material_name']} (Ordered {milli_to_dec(ln['ordered_milli']):g}, Already Rcv {milli_to_dec(ln['received_milli']):g} {ln['uom']})"
                        for ln in selected_po["lines"]
                    }
                    sel_pol_id = st.selectbox("PO Line Item*", list(po_line_map.keys()), format_func=lambda k: po_line_map[k])
                    pol_obj = next(ln for ln in selected_po["lines"] if ln["id"] == sel_pol_id)
                    g_mat_id = pol_obj["material_id"]
                    rem_default = max(1.0, float(milli_to_dec(int(pol_obj["ordered_milli"]) - int(pol_obj["received_milli"]))))
                    rate_default = float(paise_to_dec(pol_obj["unit_rate_paise"]))
                else:
                    sel_pol_id = None
                    mat_map = {m["id"]: f"{m['sku_code']} — {m['name']} ({m['uom']})" for m in materials}
                    g_mat_id = st.selectbox("Material SKU*", list(mat_map.keys()), format_func=lambda k: mat_map[k])
                    sel_mat_obj = next(m for m in materials if m["id"] == g_mat_id)
                    rem_default = 25.0
                    rate_default = float(paise_to_dec(sel_mat_obj["standard_rate_paise"]))

                q1, q2, q3 = st.columns(3)
                g_rec = q1.number_input("Received Qty*", min_value=0.001, value=rem_default, step=1.0)
                g_acc = q2.number_input("Accepted (Usable)*", min_value=0.0, value=rem_default, step=1.0)
                g_dmg = q3.number_input("Damaged (Quarantine)", min_value=0.0, value=0.0, step=1.0)
                g_rej = max(0.0, round(float(g_rec) - float(g_acc) - float(g_dmg), 3))
                st.caption(f"Rejected qty (auto balance): **{g_rej:g}** · Receipt Date: `{DEMO_REFERENCE_DATE.isoformat()}`")
                g_rate = st.number_input("Unit Cost Rate (INR)*", min_value=0.0, value=rate_default, step=10.0)
                g_notes = st.text_input("Inspection Notes", value="Physical inward verification completed")

                if st.form_submit_button("Confirm & Post Goods Receipt", type="primary"):
                    tok = get_stable_op_token(
                        "grn",
                        {
                            "sup": g_sup,
                            "wh": g_wh,
                            "po": sel_po_id,
                            "pol": sel_pol_id,
                            "mid": g_mat_id,
                            "rec": g_rec,
                            "acc": g_acc,
                            "dmg": g_dmg,
                            "ch": g_challan,
                            "rate": g_rate,
                        },
                    )
                    ok = execute_service_action(
                        lambda: procurement_service.post_goods_receipt(
                            db_path,
                            idempotency_key=tok,
                            supplier_id=g_sup,
                            warehouse_location_id=g_wh,
                            po_id=sel_po_id or None,
                            supplier_challan_no=g_challan or None,
                            received_date=date.today(),
                            notes=g_notes,
                            lines=[
                                {
                                    "po_line_id": sel_pol_id,
                                    "material_id": g_mat_id,
                                    "received_milli": to_milli(g_rec),
                                    "accepted_milli": to_milli(g_acc),
                                    "damaged_milli": to_milli(g_dmg),
                                    "rejected_milli": to_milli(g_rej),
                                    "unit_cost_paise": to_paise(g_rate),
                                }
                            ],
                            actor=actor,
                        ),
                        success_prefix="Physical Goods Receipt posted to warehouse ledger.",
                    )
                    if ok:
                        rotate_op_token("grn")
                        st.rerun()

        with grn_r:
            st.markdown(f"#### Posted Goods Receipts ({len(receipts)})")
            if receipts:
                rows = []
                for grn in receipts[:25]:
                    for ln in grn["lines"]:
                        rows.append(
                            {
                                "GRN No": grn["grn_number"],
                                "PO Ref": grn.get("po_number") or "Direct",
                                "Supplier": grn["supplier_name"],
                                "SKU": ln["sku_code"],
                                "Accepted": format_qty_str(ln["accepted_milli"], ln["uom"], bool(ln["allow_decimal_qty"])),
                                "Damaged": format_qty_str(ln["damaged_milli"], ln["uom"], bool(ln["allow_decimal_qty"])),
                                "Date": str(grn["received_date"]),
                            }
                        )
                st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            else:
                st.info("No goods receipts recorded yet.")

    elif active_sub == "Stock Outward & Transfers":
        st.caption(
            "Transfers debit source balance and credit destination/in-transit atomically, preserving Weighted Average Cost "
            "without inflating consumption."
        )
        t_l, t_r = st.columns([1.0, 1.3], gap="medium")
        with t_l:
            st.markdown("#### Dispatch / Transfer Material")
            loc_map = {l["id"]: f"{l['name']} ({l['location_type']})" for l in op_locs}
            site_locs = [l for l in op_locs if l["location_type"] == "SITE"]
            default_dst = site_locs[0]["id"] if site_locs else (op_locs[1]["id"] if len(op_locs) > 1 else op_locs[0]["id"])
            mat_map = {m["id"]: f"{m['sku_code']} — {m['name']} (WH: {milli_to_dec(m['usable_wh_milli']):g} {m['uom']})" for m in materials}

            with st.form("dispatch_transfer_form"):
                t_from = st.selectbox("Source Location*", list(loc_map.keys()), format_func=lambda k: loc_map[k])
                t_to = st.selectbox(
                    "Destination Location*",
                    list(loc_map.keys()),
                    index=list(loc_map.keys()).index(default_dst),
                    format_func=lambda k: loc_map[k],
                )
                t_mat = st.selectbox("Material SKU*", list(mat_map.keys()), format_func=lambda k: mat_map[k])
                t_qty = st.number_input("Dispatch Quantity*", min_value=0.001, value=10.0, step=1.0)
                t_req_conf = st.checkbox(
                    "Use 2-Step In-Transit Receipt Confirmation (hold in SYS-IN-TRANSIT until received at site)",
                    value=False,
                )
                t_notes = st.text_input("Dispatch Challan / Remarks", value="Dispatched per electrical site work schedule")
                if st.form_submit_button("Post Dispatch / Transfer", type="primary"):
                    tok = get_stable_op_token(
                        "transfer",
                        {"from": t_from, "to": t_to, "mid": t_mat, "qty": t_qty, "conf": t_req_conf, "n": t_notes},
                    )
                    ok = execute_service_action(
                        lambda: inv_service.post_transfer(
                            db_path,
                            idempotency_key=tok,
                            from_location_id=t_from,
                            to_location_id=t_to,
                            requires_receipt_confirmation=t_req_conf,
                            notes=t_notes,
                            lines=[{"material_id": t_mat, "qty_milli": to_milli(t_qty)}],
                            movement_at=None,
                            actor=actor,
                        ),
                        success_prefix="Transfer posted cleanly to stock ledger.",
                    )
                    if ok:
                        rotate_op_token("transfer")
                        st.rerun()

        with t_r:
            st.markdown(f"#### Transfer Register ({len(transfers)})")
            if transfers:
                t_rows = []
                for tr in transfers[:30]:
                    summary = ", ".join(
                        f"{ln['sku_code']} ({format_qty_str(ln['qty_dispatched_milli'], ln['uom'], bool(ln['allow_decimal_qty']))})"
                        for ln in tr["lines"]
                    )
                    t_rows.append(
                        {
                            "Transfer No": tr["transfer_no"],
                            "Status": tr["status"],
                            "From": tr["from_location_name"],
                            "To": tr["to_location_name"],
                            "Items": summary,
                            "Dispatched": str(tr.get("dispatched_at") or "")[:10],
                        }
                    )
                st.dataframe(pd.DataFrame(t_rows), use_container_width=True, hide_index=True)

    else:
        pending = [t for t in transfers if t["status"] == "IN_TRANSIT"]
        if not pending:
            st.success("All dispatched shipments have been received cleanly.")
        else:
            for tr in pending:
                st.markdown(
                    f"**{tr['transfer_no']}** · `{tr['from_location_name']}` → `{tr['to_location_name']}`"
                )
                st.caption(tr.get("notes") or "In-transit dispatch pending physical confirmation")
                with st.form(f"confirm_transit_{tr['id']}"):
                    line_payload = []
                    for ln in tr["lines"]:
                        disp_d = float(milli_to_dec(ln["qty_dispatched_milli"]))
                        st.write(f"**{ln['sku_code']}** — {ln['material_name']} (Dispatched: `{disp_d:g} {ln['uom']}`)")
                        c1, c2 = st.columns(2)
                        u_in = c1.number_input(
                            f"Received Usable ({ln['uom']})",
                            min_value=0.0,
                            max_value=disp_d,
                            value=disp_d,
                            step=1.0,
                            key=f"rec_u_{ln['id']}",
                        )
                        d_in = c2.number_input(
                            f"Damaged in Transit ({ln['uom']})",
                            min_value=0.0,
                            max_value=disp_d,
                            value=0.0,
                            step=1.0,
                            key=f"rec_d_{ln['id']}",
                        )
                        line_payload.append(
                            {
                                "transfer_line_id": ln["id"],
                                "qty_received_usable_milli": to_milli(u_in),
                                "qty_received_damaged_milli": to_milli(d_in),
                            }
                        )
                    r_notes = st.text_input("Site Confirmation Notes", value="Verified arrival at site stores", key=f"rec_n_{tr['id']}")
                    if st.form_submit_button("Confirm Physical Arrival at Destination", type="primary"):
                        tok = get_stable_op_token(f"confirm_{tr['id']}", {"tid": tr["id"], "lines": line_payload})
                        ok = execute_service_action(
                            lambda tid=tr["id"], lp=line_payload, rn=r_notes, t=tok: inv_service.confirm_transfer_receipt(
                                db_path,
                                transfer_id=tid,
                                idempotency_key=t,
                                notes=rn,
                                lines=lp,
                                movement_at=None,
                                actor=actor,
                            ),
                            success_prefix=f"Confirmed arrival for {tr['transfer_no']}.",
                        )
                        if ok:
                            st.rerun()
                st.divider()
