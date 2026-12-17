"""Supplier invoice, partial/full payment allocation, and outstanding balance service (never alters stock)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import ActorContext, Permission
from taran_app.db import run_read, run_write_tx
from taran_app.services.common import (
    ConflictError,
    NotFoundError,
    ValidationError,
    generate_doc_no,
    record_audit_log,
    require_permission,
    run_idempotent,
)

VALID_PAYMENT_MODES = {"NEFT", "RTGS", "IMPS", "UPI", "CHEQUE", "CASH"}


def list_invoices(db_path: Any, *, supplier_id: str | None = None) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        clause = "i.supplier_id = :sid" if supplier_id else "1=1"
        params = {"sid": supplier_id} if supplier_id else {}
        rows = conn.execute(
            text(
                f"""
                SELECT i.*, s.name AS supplier_name, s.code AS supplier_code,
                       COALESCE((
                           SELECT SUM(pa.allocated_paise)
                           FROM payment_allocations pa
                           JOIN supplier_payments sp ON sp.id = pa.payment_id
                           WHERE pa.invoice_id = i.id AND sp.status = 'POSTED'
                       ), 0) AS paid_paise
                FROM supplier_invoices i
                JOIN suppliers s ON s.id = i.supplier_id
                WHERE {clause}
                ORDER BY i.invoice_date DESC, i.created_at DESC
                LIMIT 150
                """
            ),
            params,
        ).mappings().all()
        out = []
        for r in rows:
            d = dict(r)
            d["outstanding_paise"] = max(0, int(d["total_paise"]) - int(d["paid_paise"]))
            out.append(d)
        return out

    return run_read(db_path, _q)


def create_invoice_conn(
    conn: Connection,
    *,
    supplier_id: str,
    invoice_number: str,
    invoice_date: date,
    due_date: date | None,
    po_id: str | None,
    goods_receipt_id: str | None,
    lines: list[dict[str, Any]],
    post_immediately: bool,
    actor: ActorContext,
) -> dict[str, Any]:
    require_permission(actor, Permission.FINANCE_POST)
    inv_no = invoice_number.strip()
    if len(inv_no) < 2 or not lines:
        raise ValidationError("Invoice number and at least one line item are required.")

    if not conn.execute(text("SELECT 1 FROM suppliers WHERE id = :id"), {"id": supplier_id}).first():
        raise NotFoundError("Supplier not found.")
    if po_id:
        po = conn.execute(text("SELECT supplier_id FROM purchase_orders WHERE id = :id"), {"id": po_id}).mappings().first()
        if not po:
            raise NotFoundError("Purchase order not found.")
        if po["supplier_id"] != supplier_id:
            raise ValidationError("Purchase order belongs to a different supplier.")
    if goods_receipt_id:
        grn = conn.execute(text("SELECT supplier_id FROM goods_receipts WHERE id = :id"), {"id": goods_receipt_id}).mappings().first()
        if not grn:
            raise NotFoundError("Goods receipt not found.")
        if grn["supplier_id"] != supplier_id:
            raise ValidationError("Goods receipt belongs to a different supplier.")

    dup = conn.execute(
        text("SELECT 1 FROM supplier_invoices WHERE supplier_id = :sid AND invoice_number = :ino"),
        {"sid": supplier_id, "ino": inv_no},
    ).first()
    if dup:
        raise ConflictError(f"Invoice '{inv_no}' already exists for this supplier.")

    subtotal_p = 0
    tax_p = 0
    prepared = []
    for ln in lines:
        qm = int(ln["invoiced_milli"])
        rp = int(ln["unit_rate_paise"])
        tp = int(ln.get("tax_paise", 0))
        if qm <= 0 or rp < 0 or tp < 0:
            raise ValidationError("Invoice line qty must be positive and amounts non-negative.")
        base = int(
            ((Decimal(qm) / Decimal(1000)) * Decimal(rp)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        subtotal_p += base
        tax_p += tp
        prepared.append({**ln, "line_total_paise": base + tp, "tax_paise": tp})

    total_p = subtotal_p + tax_p
    inv_status = "POSTED" if post_immediately else "DRAFT"
    inv_id = str(uuid4())
    now_iso = datetime.now(UTC).isoformat()

    conn.execute(
        text(
            """
            INSERT INTO supplier_invoices (
                id, invoice_number, supplier_id, po_id, goods_receipt_id,
                invoice_date, due_date, subtotal_paise, tax_paise, total_paise,
                status, created_by, created_at
            )
            VALUES (
                :id, :ino, :sid, :poid, :gid,
                :idate, :ddate, :sub, :tax, :tot,
                :st, :cby, :cat
            )
            """
        ),
        {
            "id": inv_id,
            "ino": inv_no,
            "sid": supplier_id,
            "poid": po_id,
            "gid": goods_receipt_id,
            "idate": invoice_date.isoformat(),
            "ddate": due_date.isoformat() if due_date else None,
            "sub": subtotal_p,
            "tax": tax_p,
            "tot": total_p,
            "st": inv_status,
            "cby": actor.user_id,
            "cat": now_iso,
        },
    )
    for pl in prepared:
        conn.execute(
            text(
                """
                INSERT INTO supplier_invoice_lines (
                    id, invoice_id, goods_receipt_line_id, po_line_id, material_id,
                    description, invoiced_milli, unit_rate_paise, tax_paise, line_total_paise
                )
                VALUES (
                    :id, :iid, :glid, :plid, :mid,
                    :desc, :im, :rp, :tp, :lt
                )
                """
            ),
            {
                "id": str(uuid4()),
                "iid": inv_id,
                "glid": pl.get("goods_receipt_line_id"),
                "plid": pl.get("po_line_id"),
                "mid": pl.get("material_id"),
                "desc": pl["description"].strip(),
                "im": int(pl["invoiced_milli"]),
                "rp": int(pl["unit_rate_paise"]),
                "tp": pl["tax_paise"],
                "lt": pl["line_total_paise"],
            },
        )
    record_audit_log(
        conn,
        actor=actor,
        action="SUPPLIER_INVOICE_CREATED",
        entity_type="supplier_invoice",
        entity_id=inv_id,
        document_ref=inv_no,
        reason="Supplier invoice recorded (inventory quantities unchanged)",
        after_state={"status": inv_status, "total_paise": total_p},
    )
    inv = dict(conn.execute(text("SELECT * FROM supplier_invoices WHERE id = :id"), {"id": inv_id}).mappings().first())
    inv["paid_paise"] = 0
    inv["outstanding_paise"] = total_p
    return inv


def create_invoice(
    db_path: Any,
    *,
    supplier_id: str,
    invoice_number: str,
    invoice_date: date,
    due_date: date | None = None,
    po_id: str | None = None,
    goods_receipt_id: str | None = None,
    lines: list[dict[str, Any]],
    post_immediately: bool = True,
    actor: ActorContext,
) -> dict[str, Any]:
    return run_write_tx(
        db_path,
        lambda c: create_invoice_conn(
            c,
            supplier_id=supplier_id,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            due_date=due_date,
            po_id=po_id,
            goods_receipt_id=goods_receipt_id,
            lines=lines,
            post_immediately=post_immediately,
            actor=actor,
        ),
    )


def record_supplier_payment_conn(
    conn: Connection,
    *,
    idempotency_key: str,
    supplier_id: str,
    payment_date: date,
    amount_paise: int,
    payment_mode: str,
    reference_no: str | None,
    notes: str | None,
    allocations: list[dict[str, Any]],
    actor: ActorContext,
) -> dict[str, Any]:
    """
    Record supplier payment and explicit invoice allocations inside BEGIN IMMEDIATE.
    Strictly blocks over-allocation against either invoice balance or payment amount,
    and NEVER touches inventory tables.
    """
    require_permission(actor, Permission.FINANCE_POST)
    if amount_paise <= 0:
        raise ValidationError("Payment amount must be greater than zero.")
    if payment_mode not in VALID_PAYMENT_MODES:
        raise ValidationError(f"Unsupported payment mode '{payment_mode}'.")
    if not allocations:
        raise ValidationError("At least one invoice allocation is required.")

    alloc_sum = sum(int(a["allocated_paise"]) for a in allocations)
    if alloc_sum <= 0 or alloc_sum > amount_paise:
        raise ValidationError("Sum of invoice allocations must be positive and cannot exceed payment amount.")

    payload = {
        "supplier_id": supplier_id,
        "payment_date": payment_date.isoformat(),
        "amount_paise": amount_paise,
        "payment_mode": payment_mode,
        "allocations": [
            {"invoice_id": str(a["invoice_id"]), "allocated_paise": int(a["allocated_paise"])}
            for a in sorted(allocations, key=lambda x: str(x["invoice_id"]))
        ],
    }

    def _op() -> dict[str, Any]:
        if not conn.execute(text("SELECT 1 FROM suppliers WHERE id = :id"), {"id": supplier_id}).first():
            raise NotFoundError("Supplier not found.")
        pay_id = str(uuid4())
        pay_no = generate_doc_no("PAY", datetime.combine(payment_date, datetime.min.time(), tzinfo=UTC))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            text(
                """
                INSERT INTO supplier_payments (
                    id, payment_number, supplier_id, payment_date, amount_paise,
                    payment_mode, reference_no, status, notes, recorded_by, created_at
                )
                VALUES (:id, :pno, :sid, :pdate, :amt, :mode, :ref, 'POSTED', :notes, :rby, :cat)
                """
            ),
            {
                "id": pay_id,
                "pno": pay_no,
                "sid": supplier_id,
                "pdate": payment_date.isoformat(),
                "amt": amount_paise,
                "mode": payment_mode,
                "ref": reference_no,
                "notes": notes,
                "rby": actor.user_id,
                "cat": now_iso,
            },
        )

        alloc_rows = []
        for alloc in payload["allocations"]:
            iid = alloc["invoice_id"]
            ap = alloc["allocated_paise"]
            if ap <= 0:
                raise ValidationError("Each invoice allocation must be greater than zero.")
            inv = conn.execute(
                text("SELECT * FROM supplier_invoices WHERE id = :id"), {"id": iid}
            ).mappings().first()
            if not inv:
                raise NotFoundError(f"Invoice {iid} not found.")
            if inv["supplier_id"] != supplier_id:
                raise ValidationError("Payment supplier does not match invoice supplier.")
            if inv["status"] in {"DRAFT", "VOID", "PAID"}:
                raise ConflictError(f"Invoice {inv['invoice_number']} is {inv['status']} and cannot accept allocations.")

            paid_so_far = int(
                conn.execute(
                    text(
                        """
                        SELECT COALESCE(SUM(pa.allocated_paise), 0)
                        FROM payment_allocations pa
                        JOIN supplier_payments sp ON sp.id = pa.payment_id
                        WHERE pa.invoice_id = :iid AND sp.status = 'POSTED'
                        """
                    ),
                    {"iid": iid},
                ).scalar()
            )
            inv_total = int(inv["total_paise"])
            remaining = inv_total - paid_so_far
            if ap > remaining:
                raise ConflictError(
                    f"Over-allocation blocked on invoice {inv['invoice_number']}: "
                    f"remaining outstanding balance is INR {remaining / 100:,.2f}."
                )

            aid = str(uuid4())
            conn.execute(
                text(
                    """
                    INSERT INTO payment_allocations (id, payment_id, invoice_id, allocated_paise, created_at)
                    VALUES (:id, :pid, :iid, :ap, :cat)
                    """
                ),
                {"id": aid, "pid": pay_id, "iid": iid, "ap": ap, "cat": now_iso},
            )
            new_paid = paid_so_far + ap
            next_status = "PAID" if new_paid >= inv_total else "PARTIALLY_PAID"
            conn.execute(
                text("UPDATE supplier_invoices SET status = :st WHERE id = :iid"),
                {"st": next_status, "iid": iid},
            )
            alloc_rows.append({"id": aid, "invoice_id": iid, "allocated_paise": ap, "invoice_status": next_status})

        record_audit_log(
            conn,
            actor=actor,
            action="SUPPLIER_PAYMENT_RECORDED",
            entity_type="supplier_payment",
            entity_id=pay_id,
            document_ref=pay_no,
            reason=notes or "Supplier payment allocated to invoice(s)",
            after_state={"amount_paise": amount_paise, "allocations": len(alloc_rows)},
        )
        pay = dict(conn.execute(text("SELECT * FROM supplier_payments WHERE id = :id"), {"id": pay_id}).mappings().first())
        pay["allocations"] = alloc_rows
        return {"item": pay}

    res, replayed = run_idempotent(
        conn,
        scope="finance:supplier_payment",
        idempotency_key=idempotency_key,
        request_payload=payload,
        actor=actor,
        action=_op,
    )
    res["replayed"] = replayed
    return res


def record_supplier_payment(
    db_path: Any,
    *,
    idempotency_key: str,
    supplier_id: str,
    payment_date: date,
    amount_paise: int,
    payment_mode: str,
    reference_no: str | None = None,
    notes: str | None = None,
    allocations: list[dict[str, Any]],
    actor: ActorContext,
) -> dict[str, Any]:
    return run_write_tx(
        db_path,
        lambda c: record_supplier_payment_conn(
            c,
            idempotency_key=idempotency_key,
            supplier_id=supplier_id,
            payment_date=payment_date,
            amount_paise=amount_paise,
            payment_mode=payment_mode,
            reference_no=reference_no,
            notes=notes,
            allocations=allocations,
            actor=actor,
        ),
    )


def list_payments(db_path: Any) -> list[dict[str, Any]]:
    def _q(conn: Connection) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in conn.execute(
                text(
                    """
                    SELECT sp.*, s.name AS supplier_name
                    FROM supplier_payments sp
                    JOIN suppliers s ON s.id = sp.supplier_id
                    ORDER BY sp.payment_date DESC, sp.created_at DESC
                    LIMIT 100
                    """
                )
            ).mappings()
        ]
        for pay in rows:
            pay["allocations"] = [
                dict(a)
                for a in conn.execute(
                    text(
                        """
                        SELECT pa.*, si.invoice_number
                        FROM payment_allocations pa
                        JOIN supplier_invoices si ON si.id = pa.invoice_id
                        WHERE pa.payment_id = :pid
                        """
                    ),
                    {"pid": pay["id"]},
                ).mappings()
            ]
        return rows

    return run_read(db_path, _q)
