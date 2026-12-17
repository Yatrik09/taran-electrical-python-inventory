"""Purchasing, Approvals Queue, Suppliers, Supplier Invoices & Partial Payments (never modifies stock)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

from taran_app.config import DEMO_REFERENCE_DATE, ActorContext, Role
from taran_app.services import finance_service, materials_service, procurement_service
from taran_app.services import inventory_service as inv_service
from taran_app.services.common import format_inr, format_qty_str, milli_to_dec, to_milli, to_paise
from taran_app.ui.theme import (
    execute_service_action,
    get_stable_op_token,
    render_page_header,
    rotate_op_token,
)


def render_procurement_finance_page(db_path: Path, actor: ActorContext) -> None:
    render_page_header(
        "Purchasing, Supplier Invoices & Payments",
        "Human-approved purchase orders, supplier dues tracking, and partial payment allocations (payments never modify stock)",
        "TARAN ELECTRICAL / PURCHASING & FINANCE",
    )

    suppliers = procurement_service.list_suppliers(db_path)
    materials = materials_service.list_materials(db_path)
    locations = inv_service.list_locations(db_path)
    wh_locs = [l for l in locations if l["location_type"] == "WAREHOUSE"]
    orders = procurement_service.list_purchase_orders(db_path)
    recs = procurement_service.list_recommendations(db_path)
    invoices = finance_service.list_invoices(db_path)
    payments = finance_service.list_payments(db_path)

    pending_recs = [r for r in recs if r["status"] == "PENDING_REVIEW"]

    tab_recs, tab_pos, tab_inv, tab_pay, tab_sup = st.tabs(
        [
            f"Approvals Queue ({len(pending_recs)})",
            f"Purchase Orders ({len(orders)})",
            f"Supplier Invoices ({len(invoices)})",
            f"Payments & Allocations ({len(payments)})",
            f"Suppliers ({len(suppliers)})",
        ]
    )

    with tab_recs:
        c_head, c_scan = st.columns([2.4, 1.0])
        c_head.info(
            "**Governance Rule:** Automated alerts never post purchase orders directly. "
            "An authorized Admin must explicitly approve or reject suggested reorders."
        )
        if actor.role == Role.ADMIN:
            if c_scan.button("Scan Warehouse Min-Stock Alerts", use_container_width=True, key="btn_scan_min"):
                execute_service_action(
                    lambda: procurement_service.scan_low_stock_recommendations(db_path, actor=actor),
                    success_prefix="Scanned warehouse balances against SKU reorder thresholds.",
                )
                st.rerun()

        show_hist = st.checkbox("Show All History (including Approved/Rejected)", value=False, key="rec_show_hist")
        vis_recs = recs if show_hist else pending_recs
        if not vis_recs:
            st.success("No open procurement recommendations awaiting review.")
        else:
            for rec in vis_recs[:25]:
                with st.container(border=True):
                    top_c, act_c = st.columns([2.6, 1.4])
                    top_c.markdown(
                        f"**{rec['sku_code']}** — {rec['material_name']} · `{rec['status']}` · `{rec['trigger_source']}`"
                    )
                    top_c.caption(
                        f"WH Usable: {milli_to_dec(rec['usable_stock_snapshot_milli']):g} · "
                        f"Open POs: {milli_to_dec(rec['outstanding_po_snapshot_milli']):g} · "
                        f"Suggested Reorder: **{format_qty_str(rec['recommended_milli'], rec['uom'], bool(rec['allow_decimal_qty']))}**"
                        + (f" · Linked PO: `{rec['converted_po_number']}`" if rec.get("converted_po_number") else "")
                    )
                    if rec["status"] == "PENDING_REVIEW" and actor.role == Role.ADMIN:
                        b1, b2 = act_c.columns(2)
                        if b1.button("Approve -> Draft PO", key=f"app_rec_po_{rec['id']}", type="primary", use_container_width=True):
                            sup_id = suppliers[0]["id"] if suppliers else None
                            wh_id = wh_locs[0]["id"] if wh_locs else None
                            if execute_service_action(
                                lambda r=rec, sid=sup_id, wid=wh_id: procurement_service.review_recommendation(
                                    db_path,
                                    rec_id=r["id"],
                                    decision="APPROVED",
                                    supplier_id=sid,
                                    warehouse_location_id=wid,
                                    convert_to_po=bool(sid and wid),
                                    review_notes="Approved in procurement review queue",
                                    actor=actor,
                                ),
                                success_prefix=f"Approved & created Draft PO for {rec['sku_code']}.",
                            ):
                                st.rerun()
                        if b2.button("Reject", key=f"rej_rec_po_{rec['id']}", use_container_width=True):
                            if execute_service_action(
                                lambda r=rec: procurement_service.review_recommendation(
                                    db_path,
                                    rec_id=r["id"],
                                    decision="REJECTED",
                                    review_notes="Deferred by operator",
                                    actor=actor,
                                ),
                                success_prefix=f"Rejected recommendation for {rec['sku_code']}.",
                            ):
                                st.rerun()

    with tab_pos:
        po_l, po_r = st.columns([1.0, 1.45], gap="medium")
        with po_l:
            st.markdown("#### Create Draft Purchase Order")
            sup_map = {s["id"]: s["name"] for s in suppliers}
            wh_map = {w["id"]: w["name"] for w in wh_locs}
            mat_map = {m["id"]: f"{m['sku_code']} — {m['name']} ({m['uom']})" for m in materials}
            with st.form("create_po_form"):
                p_sup = st.selectbox("Supplier*", list(sup_map.keys()), format_func=lambda k: sup_map[k])
                p_wh = st.selectbox("Deliver Warehouse*", list(wh_map.keys()), format_func=lambda k: wh_map[k])
                p_mat = st.selectbox("Material SKU*", list(mat_map.keys()), format_func=lambda k: mat_map[k])
                p_qty = st.number_input("Ordered Qty*", min_value=0.001, value=25.0, step=1.0)
                p_rate = st.number_input("Unit Rate (INR)*", min_value=0.0, value=450.0, step=10.0)
                p_notes = st.text_input("PO Notes", value="Standard replenishment order")
                if st.form_submit_button("Create Draft Purchase Order", type="primary"):
                    if execute_service_action(
                        lambda: procurement_service.create_purchase_order(
                            db_path,
                            supplier_id=p_sup,
                            warehouse_location_id=p_wh,
                            order_date=date.today(),
                            expected_delivery_date=date.today() + timedelta(days=7),
                            notes=p_notes,
                            lines=[
                                {
                                    "material_id": p_mat,
                                    "ordered_milli": to_milli(p_qty),
                                    "unit_rate_paise": to_paise(p_rate),
                                    "gst_rate_bps": 1800,
                                }
                            ],
                            actor=actor,
                        ),
                        success_prefix="Draft Purchase Order created.",
                    ):
                        st.rerun()

        with po_r:
            st.markdown("#### Purchase Order Register")
            for po in orders[:20]:
                with st.container(border=True):
                    c1, c2 = st.columns([2.2, 1.0])
                    c1.markdown(f"**{po['po_number']}** · {po['supplier_name']} · `{po['status']}`")
                    c2.markdown(f"**{format_inr(po['grand_total_paise'])}**")
                    for ln in po["lines"]:
                        c1.caption(
                            f"• {ln['sku_code']} — {ln['material_name']}: Ordered **{milli_to_dec(ln['ordered_milli']):g}** / "
                            f"Received **{milli_to_dec(ln['received_milli']):g}** {ln['uom']}"
                        )
                    if actor.role == Role.ADMIN and po["status"] == "DRAFT":
                        if c2.button("Approve PO", key=f"app_po_{po['id']}", type="primary", use_container_width=True):
                            execute_service_action(
                                lambda p=po: procurement_service.update_po_status(
                                    db_path, po_id=p["id"], target_status="APPROVED", reason="Approved for issue", actor=actor
                                ),
                                success_prefix=f"Approved {po['po_number']}.",
                            )
                            st.rerun()
                    elif actor.role == Role.ADMIN and po["status"] == "APPROVED":
                        if c2.button("Mark Sent", key=f"sent_po_{po['id']}", use_container_width=True):
                            execute_service_action(
                                lambda p=po: procurement_service.update_po_status(
                                    db_path, po_id=p["id"], target_status="SENT", reason="Dispatched to supplier", actor=actor
                                ),
                                success_prefix=f"Marked {po['po_number']} as SENT.",
                            )
                            st.rerun()

    with tab_inv:
        inv_l, inv_r = st.columns([1.0, 1.5], gap="medium")
        with inv_l:
            st.markdown("#### Record Supplier Invoice")
            st.caption("Invoices record accounts payable independently and never add physical stock.")
            sup_map = {s["id"]: s["name"] for s in suppliers}
            with st.form("create_invoice_form"):
                i_sup = st.selectbox("Supplier*", list(sup_map.keys()), format_func=lambda k: sup_map[k])
                i_no = st.text_input("Invoice Number*", placeholder="INV-DEMO-26/009")
                i_desc = st.text_input("Description*", value="Electrical switchgear supply lot")
                c_iq, c_ir = st.columns(2)
                i_qty = c_iq.number_input("Invoiced Qty*", min_value=0.001, value=100.0, step=1.0)
                i_rate = c_ir.number_input("Unit Rate (INR)*", min_value=0.0, value=1000.0, step=10.0)
                i_due = st.date_input("Due Date", value=DEMO_REFERENCE_DATE + timedelta(days=30))
                if st.form_submit_button("Post Supplier Invoice", type="primary"):
                    if execute_service_action(
                        lambda: finance_service.create_invoice(
                            db_path,
                            supplier_id=i_sup,
                            invoice_number=i_no,
                            invoice_date=date.today(),
                            due_date=i_due,
                            lines=[
                                {
                                    "description": i_desc,
                                    "invoiced_milli": to_milli(i_qty),
                                    "unit_rate_paise": to_paise(i_rate),
                                    "tax_paise": 0,
                                }
                            ],
                            post_immediately=True,
                            actor=actor,
                        ),
                        success_prefix=f"Recorded Supplier Invoice {i_no.strip()} (stock balances unchanged).",
                    ):
                        st.rerun()

        with inv_r:
            st.markdown("#### Invoice Ledger & Balances")
            if invoices:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Invoice No": i["invoice_number"],
                                "Supplier": i["supplier_name"],
                                "Date": i["invoice_date"],
                                "Due Date": i["due_date"] or "—",
                                "Total": format_inr(i["total_paise"]),
                                "Paid": format_inr(i["paid_paise"]),
                                "Outstanding": format_inr(i["outstanding_paise"]),
                                "Status": i["status"],
                            }
                            for i in invoices
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

    with tab_pay:
        pay_l, pay_r = st.columns([1.0, 1.5], gap="medium")
        with pay_l:
            st.markdown("#### Post Partial / Full Payment Allocation")
            open_invs = [i for i in invoices if i["outstanding_paise"] > 0 and i["status"] in {"POSTED", "PARTIALLY_PAID"}]
            if open_invs:
                inv_opts = {
                    i["id"]: f"{i['invoice_number']} — {i['supplier_name']} (Due: {format_inr(i['outstanding_paise'])})"
                    for i in open_invs
                }
                with st.form("record_payment_form"):
                    sel_iid = st.selectbox("Target Invoice*", list(inv_opts.keys()), format_func=lambda k: inv_opts[k])
                    inv_obj = next(i for i in open_invs if i["id"] == sel_iid)
                    default_amt = float(inv_obj["outstanding_paise"]) / 100.0
                    p_amt = st.number_input("Payment Allocation (INR)*", min_value=1.0, value=min(60000.0, default_amt), step=500.0)
                    p_mode = st.selectbox("Payment Mode*", ["NEFT", "RTGS", "IMPS", "UPI", "CHEQUE", "CASH"])
                    p_ref = st.text_input("UTR / Cheque Ref", placeholder="UTR-DEMO-260999")
                    p_notes = st.text_input("Payment Notes", value="Partial supplier invoice settlement")
                    if st.form_submit_button("Post Payment Allocation", type="primary"):
                        tok = get_stable_op_token("pay", {"iid": sel_iid, "amt": p_amt, "m": p_mode, "ref": p_ref})
                        amt_p = to_paise(p_amt)
                        ok = execute_service_action(
                            lambda: finance_service.record_supplier_payment(
                                db_path,
                                idempotency_key=tok,
                                supplier_id=inv_obj["supplier_id"],
                                payment_date=date.today(),
                                amount_paise=amt_p,
                                payment_mode=p_mode,
                                reference_no=p_ref or None,
                                notes=p_notes,
                                allocations=[{"invoice_id": sel_iid, "allocated_paise": amt_p}],
                                actor=actor,
                            ),
                            success_prefix="Supplier payment allocated (inventory unchanged).",
                        )
                        if ok:
                            rotate_op_token("pay")
                            st.rerun()
            else:
                st.success("All posted supplier invoices are paid in full.")

        with pay_r:
            st.markdown("#### Payment Allocation History")
            if payments:
                p_rows = []
                for p in payments:
                    allocs = ", ".join(f"{a['invoice_number']} ({format_inr(a['allocated_paise'])})" for a in p["allocations"])
                    p_rows.append(
                        {
                            "Payment No": p["payment_number"],
                            "Supplier": p["supplier_name"],
                            "Mode": p["payment_mode"],
                            "Amount": format_inr(p["amount_paise"]),
                            "Allocated Invoices": allocs,
                            "Date": p["payment_date"],
                        }
                    )
                st.dataframe(pd.DataFrame(p_rows), use_container_width=True, hide_index=True)

    with tab_sup:
        s_l, s_r = st.columns([1.0, 1.4], gap="medium")
        with s_l:
            st.markdown("#### Add Fictional Demo Supplier")
            with st.form("create_supplier_form"):
                sc = st.text_input("Supplier Code*", placeholder="SUP-NEW-DEMO")
                sn = st.text_input("Supplier Name*", placeholder="Saurashtra Cables Supply (Demo)")
                scp = st.text_input("Contact Person", placeholder="B. Patel (Demo)")
                sterms = st.number_input("Payment Terms (Days)", min_value=0, value=30, step=5)
                if st.form_submit_button("Save Supplier", type="primary"):
                    if execute_service_action(
                        lambda: procurement_service.create_supplier(
                            db_path,
                            code=sc,
                            name=sn,
                            contact_person=scp or None,
                            payment_terms_days=int(sterms),
                            actor=actor,
                        ),
                        success_prefix=f"Added supplier {sn.strip()}.",
                    ):
                        st.rerun()
        with s_r:
            st.markdown("#### Active Supplier Directory")
            if suppliers:
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Code": s["code"],
                                "Supplier Name": s["name"],
                                "Contact": s.get("contact_person") or "—",
                                "Terms": f"{s['payment_terms_days']} days",
                                "Demo GSTIN": s.get("gstin") or "—",
                            }
                            for s in suppliers
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
