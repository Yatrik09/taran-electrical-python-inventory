"""Application configuration, scaled precision constants, and RBAC permission matrix."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CSV_DATASET_PATH = PROJECT_ROOT / "electrical_material_consumption.csv"
MODEL_ARTIFACTS_DIR = PROJECT_ROOT / "model_artifacts"
PROJECT_REPORT_PATH = PROJECT_ROOT / "Project_Report.pdf"

# Fixed deterministic demo reference date & generation seed
DEMO_REFERENCE_DATE = date(2026, 12, 17)
DEMO_DATA_SEED = 20261217

# Exact SQLite scaled-integer storage factors (Decimal at calculation boundaries)
QTY_SCALE = 1000            # 1 base unit = 1,000 milli-units (3 decimal places for mtr/kg)
PAISE_SCALE = 100           # INR 1.00 = 100 paise
UNIT_COST_SCALE = 10000     # 1 unit rate = 0.0001 INR sub-paise precision for WAC

DISCRETE_UOMS = frozenset({"nos", "coil", "box", "set", "pack"})
CONTINUOUS_UOMS = frozenset({"mtr", "kg"})
ALL_UOMS = DISCRETE_UOMS | CONTINUOUS_UOMS

MAX_SQLITE_WRITE_RETRIES = 6


class Role(StrEnum):
    ADMIN = "ADMIN"
    STOREKEEPER = "STOREKEEPER"


class Permission(StrEnum):
    MATERIALS_READ = "materials:read"
    MATERIALS_CREATE = "materials:create"
    MATERIALS_UPDATE = "materials:update"
    CATEGORIES_READ = "categories:read"
    COMPANY_READ = "company:read"
    COMPANY_UPDATE = "company:update"
    USERS_READ = "users:read"
    USERS_MANAGE = "users:manage"
    AUDIT_READ = "audit:read"
    INVENTORY_READ = "inventory:read"
    INVENTORY_POST = "inventory:post"
    SITES_READ = "sites:read"
    SITES_MANAGE = "sites:manage"
    PROCUREMENT_READ = "procurement:read"
    PROCUREMENT_MANAGE = "procurement:manage"
    FINANCE_READ = "finance:read"
    FINANCE_POST = "finance:post"
    ML_READ = "ml:read"
    ML_TRAIN = "ml:train"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.ADMIN: frozenset(Permission),
    Role.STOREKEEPER: frozenset(
        {
            Permission.MATERIALS_READ,
            Permission.MATERIALS_CREATE,
            Permission.MATERIALS_UPDATE,
            Permission.CATEGORIES_READ,
            Permission.COMPANY_READ,
            Permission.INVENTORY_READ,
            Permission.INVENTORY_POST,
            Permission.SITES_READ,
            Permission.PROCUREMENT_READ,
            Permission.ML_READ,
        }
    ),
}


@dataclass(frozen=True)
class ActorContext:
    user_id: str
    email: str
    full_name: str
    role: Role
    workspace_id: str
    permissions: frozenset[Permission]

    @classmethod
    def for_role(cls, *, role: Role, workspace_id: str, user_id: str, email: str, full_name: str) -> ActorContext:
        return cls(
            user_id=user_id,
            email=email,
            full_name=full_name,
            role=role,
            workspace_id=workspace_id,
            permissions=ROLE_PERMISSIONS[role],
        )

    def has(self, perm: Permission) -> bool:
        return perm in self.permissions


def is_local_owner_mode_enabled() -> bool:
    """
    Genuine owner persistent login is explicitly disabled in hosted/public mode.
    Enabled only via trusted local environment variables.
    """
    return (
        os.environ.get("TARAN_LOCAL_OWNER_ENABLED", "").strip().lower() == "true"
        and bool(os.environ.get("TARAN_OWNER_EMAIL", "").strip())
        and bool(os.environ.get("TARAN_OWNER_PASSWORD_HASH", "").strip())
    )
