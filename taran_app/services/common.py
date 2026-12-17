"""Shared exceptions, scaled precision arithmetic, RBAC enforcement, audit logging & idempotency."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.engine import Connection

from taran_app.config import (
    PAISE_SCALE,
    QTY_SCALE,
    UNIT_COST_SCALE,
    ActorContext,
    Permission,
)


class DomainError(Exception):
    """Base operational error with clear user-facing explanation."""


class PermissionDeniedError(DomainError):
    """Raised when an actor attempts a service operation outside their role capabilities."""


class ValidationError(DomainError):
    """Raised for invalid business inputs, discrete unit violations, or negative quantities."""


class ConflictError(DomainError):
    """Raised on insufficient stock, duplicate/invalid reversals, or state conflicts."""


class NotFoundError(DomainError):
    """Raised when a referenced business entity does not exist."""


def require_permission(actor: ActorContext, permission: Permission) -> None:
    if not actor.has(permission):
        raise PermissionDeniedError(
            f"Role '{actor.role.value}' is not authorized to perform '{permission.value}'."
        )


def parse_decimal(val: Decimal | int | float | str) -> Decimal:
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Invalid decimal number: {val!r}") from exc


def to_milli(val: Decimal | int | float | str) -> int:
    d = parse_decimal(val)
    scaled = (d * Decimal(QTY_SCALE)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if (d * Decimal(QTY_SCALE)) != scaled:
        raise ValidationError(f"Quantity {d} exceeds supported 3-decimal precision.")
    return int(scaled)


def milli_to_dec(milli: int) -> Decimal:
    return (Decimal(int(milli)) / Decimal(QTY_SCALE)).quantize(Decimal("0.001"))


def format_qty_str(milli: int, uom: str, allow_decimal: bool = True) -> str:
    d = milli_to_dec(milli)
    if not allow_decimal or d == d.to_integral_value():
        return f"{int(d)} {uom}"
    return f"{d.normalize():f} {uom}"


def to_paise(val: Decimal | int | float | str) -> int:
    d = parse_decimal(val)
    return int((d * Decimal(PAISE_SCALE)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def paise_to_dec(paise: int) -> Decimal:
    return (Decimal(int(paise)) / Decimal(PAISE_SCALE)).quantize(Decimal("0.01"))


def format_inr(paise: int) -> str:
    """Format INR with Indian comma grouping cleanly from integer paise."""
    neg = paise < 0
    val = abs(int(paise))
    rupees, rem = divmod(val, 100)
    s = str(rupees)
    if len(s) > 3:
        last3 = s[-3:]
        head = s[:-3]
        parts: list[str] = []
        while len(head) > 2:
            parts.append(head[-2:])
            head = head[:-2]
        if head:
            parts.append(head)
        grouped = ",".join(reversed(parts)) + "," + last3
    else:
        grouped = s
    sign = "-" if neg else ""
    return f"{sign}₹{grouped}.{rem:02d}"


def rate_to_scaled(val: Decimal | int | float | str) -> int:
    d = parse_decimal(val)
    return int((d * Decimal(UNIT_COST_SCALE)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def scaled_to_rate_dec(scaled: int) -> Decimal:
    return (Decimal(int(scaled)) / Decimal(UNIT_COST_SCALE)).quantize(Decimal("0.0001"))


def calc_total_cost_paise(qty_milli: int, unit_cost_scaled: int) -> int:
    """Exact product (qty * rate) converted from milli * 1e-4 INR into integer paise."""
    num = Decimal(int(qty_milli)) * Decimal(int(unit_cost_scaled)) * Decimal(PAISE_SCALE)
    denom = Decimal(QTY_SCALE) * Decimal(UNIT_COST_SCALE)
    return int((num / denom).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def ceil_whole_milli(milli: int) -> int:
    d = milli_to_dec(milli).to_integral_value(rounding=ROUND_CEILING)
    return int(d) * QTY_SCALE


def generate_doc_no(prefix: str, ref_dt: datetime | None = None) -> str:
    dt = ref_dt or datetime.now(UTC)
    return f"{prefix}-{dt.strftime('%Y%m%d')}-{uuid4().hex[:6].upper()}"


def compute_request_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_audit_log(
    conn: Connection,
    *,
    actor: ActorContext,
    action: str,
    entity_type: str,
    entity_id: str,
    document_ref: str | None = None,
    reason: str | None = None,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
    ts: datetime | None = None,
) -> None:
    created = (ts or datetime.now(UTC)).isoformat()
    conn.execute(
        text(
            """
            INSERT INTO audit_logs (
                id, actor_id, actor_email, actor_role, action,
                entity_type, entity_id, document_ref, reason,
                before_state_json, after_state_json, created_at
            )
            VALUES (
                :id, :actor_id, :actor_email, :actor_role, :action,
                :entity_type, :entity_id, :document_ref, :reason,
                :before_json, :after_json, :created_at
            )
            """
        ),
        {
            "id": str(uuid4()),
            "actor_id": actor.user_id,
            "actor_email": actor.email,
            "actor_role": actor.role.value,
            "action": action,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "document_ref": document_ref,
            "reason": reason,
            "before_json": json.dumps(before_state, default=str) if before_state else None,
            "after_json": json.dumps(after_state, default=str) if after_state else None,
            "created_at": created,
        },
    )


def run_idempotent(
    conn: Connection,
    *,
    scope: str,
    idempotency_key: str,
    request_payload: dict[str, Any],
    actor: ActorContext,
    action: Callable[[], dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """
    Execute an idempotent operation inside an open SQLite BEGIN IMMEDIATE transaction.
    Returns (response_payload, was_replayed).
    """
    if not idempotency_key or not idempotency_key.strip():
        raise ValidationError("Idempotency key is required for posting operations.")
    clean_key = idempotency_key.strip()
    req_hash = compute_request_hash(request_payload)

    existing = conn.execute(
        text(
            """
            SELECT request_hash, status, response_json
            FROM idempotency_keys
            WHERE workspace_id = :wid AND scope = :scope AND idempotency_key = :ikey
            """
        ),
        {"wid": actor.workspace_id, "scope": scope, "ikey": clean_key},
    ).mappings().first()

    if existing is not None:
        if existing["request_hash"] != req_hash:
            raise ConflictError(
                "Idempotency token was already used with a different request payload."
            )
        if existing["status"] == "COMPLETED" and existing["response_json"] is not None:
            return json.loads(existing["response_json"]), True

    if existing is None:
        conn.execute(
            text(
                """
                INSERT INTO idempotency_keys (
                    id, workspace_id, scope, idempotency_key,
                    request_hash, status, created_by, created_at
                )
                VALUES (:id, :wid, :scope, :ikey, :rhash, 'IN_PROGRESS', :cby, :cat)
                """
            ),
            {
                "id": str(uuid4()),
                "wid": actor.workspace_id,
                "scope": scope,
                "ikey": clean_key,
                "rhash": req_hash,
                "cby": actor.user_id,
                "cat": datetime.now(UTC).isoformat(),
            },
        )

    result = action()
    conn.execute(
        text(
            """
            UPDATE idempotency_keys
            SET status = 'COMPLETED', response_json = :resp
            WHERE workspace_id = :wid AND scope = :scope AND idempotency_key = :ikey
            """
        ),
        {
            "resp": json.dumps(result, default=str),
            "wid": actor.workspace_id,
            "scope": scope,
            "ikey": clean_key,
        },
    )
    return result, False
