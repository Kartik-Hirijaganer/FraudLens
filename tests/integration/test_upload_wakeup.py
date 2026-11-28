"""Summary: Committed CSV uploads wake an idle local worker without losing durable recovery.

Key classes:
- (none)

Key functions:
- (none)

Notes:
- The real handler, transaction, lifespan, and worker run with deterministic ML ports.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from durable_worker_fakes import fake_pipeline_deps
from investigation_fakes import _client, _demo_app, _seed_demo_transaction
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import fraudlens_backend.runs.worker as worker_module
from fraudlens_backend.db.models import AnalysisRun, Base, RunStatus
from fraudlens_backend.runs.worker import DurableRunWorker

_CSV = (
    "externalId,amount,currency,occurredAt,originAccount,destAccount,channel,country\n"
    "wake-test,9500,USD,2026-01-01T00:00:00Z,1111,2222,wire,US"
)


async def test_upload_notifies_only_after_commit_and_skips_duplicates(
    make_settings: Any, db_engine: Any, db_sessionmaker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_demo_transaction(db_sessionmaker)
    app = _demo_app(make_settings, db_engine, db_sessionmaker)
    wakeup = Mock(spec=asyncio.Event)
    app.state.upload_worker_wakeup = wakeup
    committed = False
    commit = AsyncSession.commit

    async def record_commit(session: AsyncSession) -> None:
        nonlocal committed
        await commit(session)
        committed = True

    def notify() -> None:
        assert committed

    wakeup.set.side_effect = notify
    monkeypatch.setattr(AsyncSession, "commit", record_commit)
    async with _client(app) as client:
        response = await client.post(
            "/api/v1/transactions/upload", content=_CSV, headers={"Content-Type": "text/csv"}
        )
        assert response.status_code == 202 and response.json()["accepted"] == 1
        wakeup.set.assert_called_once_with()
        wakeup.reset_mock()
        duplicate = await client.post(
            "/api/v1/transactions/upload", content=_CSV, headers={"Content-Type": "text/csv"}
        )
        assert duplicate.status_code == 202 and duplicate.json()["duplicates"] == 1
        wakeup.set.assert_not_called()


async def test_failed_commit_does_not_notify_worker(
    make_settings: Any, db_engine: Any, db_sessionmaker: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_demo_transaction(db_sessionmaker)
    app = _demo_app(make_settings, db_engine, db_sessionmaker)
    wakeup = Mock(spec=asyncio.Event)
    app.state.upload_worker_wakeup = wakeup

    async def fail(_session: AsyncSession) -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(AsyncSession, "commit", fail)
    async with _client(app) as client:
        with pytest.raises(RuntimeError, match="commit failed"):
            await client.post(
                "/api/v1/transactions/upload", content=_CSV, headers={"Content-Type": "text/csv"}
            )
    wakeup.set.assert_not_called()


@pytest.mark.parametrize("notify_locally", [True, False])
async def test_upload_runs_after_local_wakeup_or_fallback_scan(
    make_settings: Any, monkeypatch: pytest.MonkeyPatch, sandbox: Path, notify_locally: bool
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{sandbox / 'wakeup.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sm = async_sessionmaker(engine, expire_on_commit=False)
    await _seed_demo_transaction(sm)
    app = _demo_app(
        make_settings,
        engine,
        sm,
        run_worker_poll_seconds=30 if notify_locally else 0.05,
        run_worker_poll_max_seconds=30 if notify_locally else 0.05,
        run_worker_heartbeat_file=str(sandbox / "heartbeat"),
    )
    sleeping = asyncio.Event()
    wait = DurableRunWorker._wait_for_work

    async def record_wait(self: DurableRunWorker, stop: asyncio.Event, delay: float) -> bool:
        assert delay == (30 if notify_locally else 0.05)
        sleeping.set()
        return await wait(self, stop, delay)

    monkeypatch.setattr(DurableRunWorker, "_wait_for_work", record_wait)
    monkeypatch.setattr(worker_module, "build_pipeline_deps", fake_pipeline_deps)
    try:
        assert app.state.upload_worker_wakeup is None
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(sleeping.wait(), timeout=2)
            if not notify_locally:
                # Simulate acceptance in another process: the durable row has no local signal.
                app.state.upload_worker_wakeup = None
            async with _client(app) as client:
                response = await client.post(
                    "/api/v1/transactions/upload",
                    content=_CSV,
                    headers={"Content-Type": "text/csv"},
                )
                assert response.status_code == 202
            # Completion does not depend on SSE or the 30-second fallback scan.
            async with asyncio.timeout(2):
                while True:
                    async with sm() as session:
                        run = (await session.execute(select(AnalysisRun))).scalar_one()
                        if run.status is RunStatus.COMPLETED:
                            break
                    await asyncio.sleep(0.01)
        assert app.state.upload_worker_wakeup is None
    finally:
        await engine.dispose()
