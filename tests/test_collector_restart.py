"""The collector treats the upstream's hourly restart as expected (src/collector-pi)."""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "collector-pi"))
websockets = pytest.importorskip("websockets")
structlog = pytest.importorskip("structlog")
pytest.importorskip("asyncpg")


def test_hourly_restart_window():
    import main
    at = lambda m, s: datetime(2026, 12, 21, 23, m, s, tzinfo=timezone.utc)  # noqa: E731
    assert main.is_hourly_restart(at(0, 3), ConnectionRefusedError(111, "refused"))
    assert main.is_hourly_restart(at(0, 1), EOFError("unexpected end of stream"))
    assert not main.is_hourly_restart(at(17, 0), ConnectionRefusedError(111, "refused"))
    assert not main.is_hourly_restart(at(0, 3), ValueError("bad parse"))
    assert main.is_hourly_restart(at(0, 59), asyncio.TimeoutError())
