"""Summary: Worker idle backoff, durable rescan notifications, and shutdown contracts.

Key classes:
- (none)

Key functions:
- polling_worker: construct a scheduler without database or compute side effects.

Notes:
- Delay-sequence tests avoid wall-clock sleeps; interrupt tests exercise real asyncio events.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from fraudlens_backend.runs.worker import DurableRunWorker


@pytest.fixture
def polling_worker(make_settings: Any, sandbox: Path) -> DurableRunWorker:
    """Build an isolated worker whose scan is replaced independently by each test."""
    return DurableRunWorker(
        sessionmaker=AsyncMock(),
        components=Mock(),
        settings=make_settings(),
        worker_id="polling-test",
        heartbeat_file=sandbox / "heartbeat",
    )


async def test_empty_scans_back_off_to_cap_and_reset_after_work(
    polling_worker: DurableRunWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = asyncio.Event()
    scans = AsyncMock(side_effect=[False] * 7 + [True, False, False])
    delays: list[float] = []

    async def wait(_stop: asyncio.Event, delay: float) -> bool:
        delays.append(delay)
        if len(delays) == 9:
            stop.set()
        return False

    monkeypatch.setattr(polling_worker, "run_once", scans)
    monkeypatch.setattr(polling_worker, "_wait_for_work", wait)
    await polling_worker.run_forever(stop)
    assert delays == [1, 2, 4, 8, 16, 30, 30, 1, 2]
    assert scans.await_count == 10


async def test_local_wake_resets_idle_backoff(
    polling_worker: DurableRunWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = asyncio.Event()
    delays: list[float] = []

    async def wait(_stop: asyncio.Event, delay: float) -> bool:
        delays.append(delay)
        if len(delays) == 7:
            stop.set()
        return len(delays) == 6

    monkeypatch.setattr(polling_worker, "run_once", AsyncMock(return_value=False))
    monkeypatch.setattr(polling_worker, "_wait_for_work", wait)
    await polling_worker.run_forever(stop)
    assert delays == [1, 2, 4, 8, 16, 30, 1]


async def test_notification_committed_during_scan_is_not_lost(
    make_settings: Any, sandbox: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wakeup = asyncio.Event()
    stop = asyncio.Event()
    worker = DurableRunWorker(
        sessionmaker=AsyncMock(),
        components=Mock(),
        settings=make_settings(run_worker_poll_seconds=30),
        worker_id="race-test",
        heartbeat_file=sandbox / "heartbeat",
        wakeup=wakeup,
    )
    calls = 0

    async def scan() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            # A request committed just after this scan observed an empty queue.
            wakeup.set()
        else:
            stop.set()
        return False

    monkeypatch.setattr(worker, "run_once", scan)
    await asyncio.wait_for(worker.run_forever(stop), timeout=1)
    assert calls == 2


@pytest.mark.parametrize("reason", ["timeout", "stop", "wakeup", "cancel"])
async def test_idle_wait_interrupts_and_leaves_no_waiter_tasks(
    polling_worker: DurableRunWorker, reason: str
) -> None:
    before = asyncio.all_tasks()
    stop = asyncio.Event()
    timeout = 0.001 if reason == "timeout" else 30
    task = asyncio.create_task(polling_worker._wait_for_work(stop, timeout))
    await asyncio.sleep(0)
    if reason == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        if reason == "stop":
            stop.set()
        elif reason == "wakeup":
            polling_worker._wakeup.set()
        assert await asyncio.wait_for(task, timeout=1) is (reason != "timeout")
    assert asyncio.all_tasks() == before


async def test_stopped_worker_does_not_scan(
    polling_worker: DurableRunWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    stop = asyncio.Event()
    stop.set()
    scan = AsyncMock()
    monkeypatch.setattr(polling_worker, "run_once", scan)
    await polling_worker.run_forever(stop)
    scan.assert_not_awaited()
