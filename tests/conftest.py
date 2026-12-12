"""Shared fixtures for spot2yoto tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from spot2yoto.state import StateDB


@pytest.fixture
def db(tmp_path: Path) -> StateDB:
    return StateDB(tmp_path / "test.db")


@pytest.fixture
def mp3_file(tmp_path: Path) -> Path:
    p = tmp_path / "test.mp3"
    p.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 1000)
    return p
