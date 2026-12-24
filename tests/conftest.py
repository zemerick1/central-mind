"""Shared pytest fixtures."""

import pytest


@pytest.fixture(autouse=True)
def centralmind_rate_limit_hold_file(tmp_path, monkeypatch):
    """Keep 429 holds out of the real cache directory for every test."""
    path = tmp_path / "centralmind" / "rate_limit_holds.json"
    monkeypatch.setenv("CENTRALMIND_RATE_LIMIT_HOLD_FILE", str(path))
    return path
