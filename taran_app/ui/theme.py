"""Light-first Industrial Navy & Electric Blue design system, safe HTML escaping & rerun/idempotency helpers."""

from __future__ import annotations

import hashlib
import html
import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import streamlit as st

from taran_app.services.common import DomainError


def esc(value: Any) -> str:
    """Strictly HTML-escape any dynamic or user-provided value before rendering markup."""
    return html.escape("" if value is None else str(value), quote=True)


def inject_design_system_css() -> None:
    """Apply Industrial Navy (#17324F), Electric Blue (#2563EB) & Light Surface (#F5F7FA) tokens."""
    st.markdown(
        """
        <style>
        :root {
            --te-bg: #F5F7FA;
            --te-surface: #FFFFFF;
            --te-navy: #17324F;
            --te-blue: #2563EB;
            --te-amber: #E7A23A;
            --te-muted: #64748B;
            --te-border: #E2E8F0;
            --te-success: #16A34A;
            --te-warning: #D97706;
            --te-danger: #DC2626;
        }
        [data-testid="stAppViewContainer"] {
            background-color: var(--te-bg);
            color: var(--te-navy);
        }
        [data-testid="stHeader"] {
            background: rgba(255, 255, 255, 0.92);
            border-bottom: 1px solid var(--te-border);
        }
        [data-testid="stSidebar"] {
            background-color: #17324F;
            color: #F8FAFC;
        }
        [data-testid="stSidebar"] * {
            color: #E2E8F0;
        }
        [data-testid="stSidebar"] .stButton > button {
            background-color: rgba(255, 255, 255, 0.08);
            border: 1px solid rgba(255, 255, 255, 0.16);
            color: #FFFFFF;
            text-align: left;
            justify-content: flex-start;
            transition: background-color 140ms ease, transform 120ms ease;
        }
        [data-testid="stSidebar"] .stButton > button:hover {
            background-color: rgba(37, 99, 235, 0.45);
            border-color: rgba(96, 165, 250, 0.7);
            color: #FFFFFF;
        }
        [data-testid="stSidebar"] .stButton > button[kind="primary"] {
            background-color: #2563EB;
            border-color: #2563EB;
            color: #FFFFFF;
            font-weight: 600;
        }
        .main .block-container {
            padding-top: 1.5rem;
            padding-bottom: 2.5rem;
            max-width: 1440px;
        }
        h1, h2, h3, h4 {
            color: #17324F;
            letter-spacing: -0.015em;
        }
        [data-testid="stSidebar"] h1,
        [data-testid="stSidebar"] h2,
        [data-testid="stSidebar"] h3,
        [data-testid="stSidebar"] h4 {
            color: #FFFFFF;
        }
        .te-card {
            background: #FFFFFF;
            border: 1px solid #E2E8F0;
            border-radius: 12px;
            padding: 1rem 1.15rem;
            box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
            transition: border-color 150ms ease, box-shadow 150ms ease;
        }
        .te-card:hover {
            border-color: #CBD5E1;
            box-shadow: 0 4px 12px rgba(15, 23, 42, 0.05);
        }
        .te-kpi-label {
            font-size: 0.76rem;
            font-weight: 600;
            color: #64748B;
            text-transform: uppercase;
            letter-spacing: 0.04em;
        }
        .te-kpi-val {
            font-size: 1.55rem;
            font-weight: 700;
            color: #17324F;
            font-variant-numeric: tabular-nums;
            margin: 0.25rem 0 0.2rem 0;
            line-height: 1.2;
        }
        .te-kpi-sub {
            font-size: 0.75rem;
            color: #64748B;
        }
        .te-pill {
            display: inline-flex;
            align-items: center;
            gap: 0.25rem;
            padding: 0.16rem 0.55rem;
            border-radius: 9999px;
            font-size: 0.72rem;
            font-weight: 600;
            line-height: 1.3;
            white-space: nowrap;
        }
        .te-pill-success { background: #DCFCE7; color: #166534; border: 1px solid #BBF7D0; }
        .te-pill-warning { background: #FEF3C7; color: #92400E; border: 1px solid #FDE68A; }
        .te-pill-danger  { background: #FEE2E2; color: #991B1B; border: 1px solid #FECACA; }
        .te-pill-info    { background: #DBEAFE; color: #1E40AF; border: 1px solid #BFDBFE; }
        .te-pill-neutral { background: #F1F5F9; color: #334155; border: 1px solid #E2E8F0; }
        .te-banner {
            background: #FFFFFF;
            border: 1px solid #E2E8F0;
            border-left: 4px solid #2563EB;
            border-radius: 10px;
            padding: 0.85rem 1.1rem;
            margin-bottom: 1rem;
        }
        .te-demo-notice {
            background: #FFFBEB;
            border: 1px solid #FDE68A;
            border-left: 4px solid #E7A23A;
            border-radius: 10px;
            padding: 0.7rem 1rem;
            font-size: 0.82rem;
            color: #78350F;
            margin-bottom: 1rem;
        }
        .te-brand-top {
            display: flex;
            align-items: center;
            gap: 0.65rem;
        }
        .te-brand-bar {
            width: 5px;
            height: 28px;
            border-radius: 3px;
            background: linear-gradient(180deg, #2563EB 0%, #E7A23A 100%);
            flex-shrink: 0;
        }
        [data-testid="stDataFrame"] {
            font-variant-numeric: tabular-nums;
        }
        @media (prefers-reduced-motion: reduce) {
            *, *::before, *::after {
                transition: none !important;
                animation: none !important;
            }
        }
        @media (max-width: 1120px) {
            .te-kpi-val {
                font-size: clamp(1.02rem, 1.85vw, 1.32rem);
                white-space: nowrap;
            }
        }
        @media (max-width: 768px) {
            .main .block-container {
                padding-left: 0.85rem;
                padding-right: 0.85rem;
                padding-top: 1rem;
            }
            .te-kpi-val {
                font-size: 1.3rem;
                white-space: normal;
            }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def status_pill_html(label: str, tone: str = "neutral") -> str:
    tone_cls = {
        "success": "te-pill-success",
        "warning": "te-pill-warning",
        "danger": "te-pill-danger",
        "info": "te-pill-info",
    }.get(tone, "te-pill-neutral")
    return f'<span class="te-pill {tone_cls}">{esc(label)}</span>'


def render_page_header(title: str, subtitle: str, breadcrumb: str) -> None:
    st.markdown(
        f"""
        <div class="te-banner">
            <div style="font-size:0.72rem;font-weight:600;color:#64748B;letter-spacing:0.06em;text-transform:uppercase;">
                {esc(breadcrumb)}
            </div>
            <div style="font-size:1.38rem;font-weight:700;color:#17324F;margin-top:0.15rem;">
                {esc(title)}
            </div>
            <div style="font-size:0.84rem;color:#64748B;margin-top:0.1rem;">
                {esc(subtitle)}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def render_kpi_html(title: str, value: str, subtitle: str, accent_hex: str = "#2563EB") -> str:
    return (
        f'<div class="te-card" style="border-top:3px solid {esc(accent_hex)};min-height:124px;display:flex;flex-direction:column;justify-content:space-between;">'
        f'<div class="te-kpi-label">{esc(title)}</div>'
        f'<div class="te-kpi-val">{esc(value)}</div>'
        f'<div class="te-kpi-sub">{esc(subtitle)}</div>'
        f"</div>"
    )


def get_stable_op_token(scope: str, payload_basis: dict[str, Any]) -> str:
    """
    Generate or reuse a stable idempotency token scoped to `(workspace_id, scope, payload_basis)`
    so Streamlit reruns, busy retries, and double-clicks never repost committed mutations.
    """
    sig = hashlib.sha256(
        json.dumps(payload_basis, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]
    state_sig_key = f"_idem_sig_{scope}"
    state_tok_key = f"_idem_tok_{scope}"
    if st.session_state.get(state_sig_key) != sig or not st.session_state.get(state_tok_key):
        st.session_state[state_sig_key] = sig
        st.session_state[state_tok_key] = f"{scope}-{sig}-{uuid4().hex[:8]}"
    return str(st.session_state[state_tok_key])


def rotate_op_token(scope: str) -> None:
    """Rotate token explicitly only after user initiates a fresh separate transaction."""
    st.session_state.pop(f"_idem_sig_{scope}", None)
    st.session_state.pop(f"_idem_tok_{scope}", None)


def bump_workspace_version() -> None:
    st.session_state["data_version"] = int(st.session_state.get("data_version", 1)) + 1


def execute_service_action(
    action_fn: Callable[[], dict[str, Any] | Any],
    *,
    success_prefix: str,
) -> bool:
    """Run service call safely, showing clean human-readable errors and updating version on commit."""
    try:
        res = action_fn()
        bump_workspace_version()
        if isinstance(res, dict) and res.get("replayed"):
            st.info(f"{success_prefix} (Idempotent replay preserved existing transaction — no duplicate entry posted.)")
        else:
            st.success(success_prefix)
        return True
    except DomainError as exc:
        st.error(str(exc))
        return False
    except Exception as exc:  # pragma: no cover - defensive fallback
        st.error(f"Unexpected operational error: {exc}")
        return False
