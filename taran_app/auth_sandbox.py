"""Quick Demo session isolation, SQLite backup cloning, Demo Role switch & optional Local Owner auth."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from taran_app.config import ActorContext, Role, is_local_owner_mode_enabled

SANDBOX_ROOT = Path(tempfile.gettempdir()) / "taran_electrical_py_sandboxes"
SEED_TEMPLATE_DIR = Path(tempfile.gettempdir()) / "taran_electrical_py_seed"
SEED_DB_FILENAME = "taran_demo_seed_v1.sqlite"
STALE_TTL_SECONDS = 12 * 3600


def get_seed_template_path() -> Path:
    SEED_TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
    return (SEED_TEMPLATE_DIR / SEED_DB_FILENAME).resolve()


def clone_sqlite_atomically(src_db: Path, dst_db: Path) -> Path:
    """
    Create an independent transactionally consistent SQLite clone using SQLite's online
    backup API (never copies an in-flight WAL/journal file unsafely).
    """
    src_resolved = src_db.resolve()
    dst_resolved = dst_db.resolve()
    dst_resolved.parent.mkdir(parents=True, exist_ok=True)

    # Remove any prior residual DB files at destination cleanly
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(str(dst_resolved) + suffix)
        if p.exists():
            p.unlink()

    tmp_target = dst_resolved.with_suffix(".tmp.sqlite")
    if tmp_target.exists():
        tmp_target.unlink()

    src_conn = sqlite3.connect(f"file:{src_resolved.as_posix()}?mode=ro", uri=True, timeout=15.0)
    dst_conn = sqlite3.connect(tmp_target.as_posix(), timeout=15.0)
    try:
        with dst_conn:
            src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    os.replace(tmp_target, dst_resolved)
    return dst_resolved


def cleanup_stale_sandboxes(*, exclude_workspace_id: str | None = None) -> int:
    """Conservatively remove abandoned temporary visitor directories older than STALE_TTL_SECONDS."""
    if not SANDBOX_ROOT.exists():
        return 0
    now = time.time()
    removed = 0
    for child in SANDBOX_ROOT.iterdir():
        if not child.is_dir():
            continue
        if exclude_workspace_id and child.name == exclude_workspace_id:
            continue
        try:
            age = now - child.stat().st_mtime
            if age > STALE_TTL_SECONDS:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def create_visitor_sandbox(seed_db_path: Path) -> tuple[str, Path]:
    """Allocate a fresh unguessable visitor workspace ID and clone the immutable seed SQLite DB."""
    workspace_id = f"ws-{secrets.token_hex(12)}"
    SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
    cleanup_stale_sandboxes(exclude_workspace_id=workspace_id)
    ws_dir = (SANDBOX_ROOT / workspace_id).resolve()
    ws_dir.mkdir(parents=True, exist_ok=True)
    db_path = (ws_dir / "taran_workspace.sqlite").resolve()
    clone_sqlite_atomically(seed_db_path, db_path)
    return workspace_id, db_path


def reset_visitor_sandbox(workspace_id: str, seed_db_path: Path) -> Path:
    """Reset ONLY the active visitor's sandbox without affecting any other visitor."""
    if not workspace_id or not workspace_id.startswith("ws-") or "/" in workspace_id or "\\" in workspace_id:
        raise ValueError("Invalid workspace identity.")
    ws_dir = (SANDBOX_ROOT / workspace_id).resolve()
    if ws_dir.parent != SANDBOX_ROOT.resolve():
        raise ValueError("Invalid sandbox directory path.")
    db_path = (ws_dir / "taran_workspace.sqlite").resolve()
    clone_sqlite_atomically(seed_db_path, db_path)
    return db_path


def build_demo_actor(*, workspace_id: str, role: Role) -> ActorContext:
    """Build trusted sandbox ActorContext for Demo Admin or Demo Storekeeper."""
    if role == Role.ADMIN:
        return ActorContext.for_role(
            role=Role.ADMIN,
            workspace_id=workspace_id,
            user_id="demo-admin-00000001",
            email="demo.admin@taran-demo.local",
            full_name="Demo Operations Admin",
        )
    return ActorContext.for_role(
        role=Role.STOREKEEPER,
        workspace_id=workspace_id,
        user_id="demo-store-00000002",
        email="demo.storekeeper@taran-demo.local",
        full_name="Demo Site Storekeeper",
    )


def hash_owner_password(password: str, *, salt_hex: str | None = None) -> str:
    """Generate PBKDF2-HMAC-SHA256 salted hash for optional Local Owner login configuration."""
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 210_000)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def verify_owner_credentials(email: str, password: str) -> ActorContext | None:
    """
    Verify optional local persistent owner login strictly when TARAN_LOCAL_OWNER_ENABLED=true
    with salted PBKDF2 hash configured. Explicitly returns None in hosted/public demo mode.
    """
    if not is_local_owner_mode_enabled():
        return None
    expected_email = os.environ.get("TARAN_OWNER_EMAIL", "").strip().lower()
    stored_hash = os.environ.get("TARAN_OWNER_PASSWORD_HASH", "").strip()
    if not hmac.compare_digest(email.strip().lower(), expected_email):
        return None
    try:
        alg, salt_hex, hash_hex = stored_hash.split("$", 2)
        if alg != "pbkdf2_sha256":
            return None
        candidate = hash_owner_password(password, salt_hex=salt_hex).split("$", 2)[2]
        if not hmac.compare_digest(candidate, hash_hex):
            return None
    except ValueError:
        return None

    return ActorContext.for_role(
        role=Role.ADMIN,
        workspace_id="local-owner-persistent",
        user_id=str(uuid4()),
        email=expected_email,
        full_name=os.environ.get("TARAN_OWNER_NAME", "Company Owner"),
    )


def touch_sandbox_mtime(db_path: Path) -> None:
    try:
        os.utime(db_path.parent, (datetime.now(UTC).timestamp(), datetime.now(UTC).timestamp()))
    except OSError:
        pass
