"""Build the canonical SQLite seed database and export electrical_material_consumption.csv."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from taran_app.auth_sandbox import get_seed_template_path  # noqa: E402
from taran_app.seed_builder import build_canonical_seed_database  # noqa: E402


def main() -> int:
    seed_path = get_seed_template_path()
    res = build_canonical_seed_database(seed_path, export_csv=True, seed_forecasts=True)
    print(f"Seed DB ready: {res['db_path']}")
    print(f"Ledger balanced: {res['reconcile']['is_balanced']} ({res['reconcile']['checked_pairs']} pairs)")
    print(f"SQLite integrity: {res['integrity']}")
    print(f"Exported CSV SHA-256: {res['csv_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
