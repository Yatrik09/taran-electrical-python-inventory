"""Shared session-scoped pytest fixtures for fast deterministic SQLite verification."""

from __future__ import annotations

from pathlib import Path

import pytest

from taran_app.seed_builder import build_canonical_seed_database


@pytest.fixture(scope="session")
def session_seed_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the deterministic 240-day golden SQLite seed once per pytest session."""
    db_file = tmp_path_factory.mktemp("session_seed") / "taran_golden_seed.sqlite"
    build_canonical_seed_database(db_file, export_csv=False, seed_forecasts=True)
    return db_file
