"""Summary: FastAPI application factory for the FraudLens backend. create_app wires
settings into the app instance, configures structlog (JSON outside dev, console in
dev), initializes optional telemetry export (OTel → Azure Monitor; off by default,
plan §11.5), builds the async DB engine + session factory from settings and disposes the
engine on shutdown via a lifespan, registers the FraudLens error-envelope handlers,
installs the gateway edge middleware stack (request-id, rate-limit, CORS allowlist,
security headers, access logging) in front of the in-process services, and mounts the
routers: the unprefixed ops probes (/healthz, /readyz) and the versioned business
surface under settings.api_v1_prefix (/api/v1/*). A module-level `app` is created for
uvicorn; tests call create_app(settings=...) to run with explicit configuration.

Key classes:
- (none)

Key functions:
- create_app: build and return a configured FastAPI application.

Notes:
- Settings are bound to app.state and read per-request via api.deps.get_app_settings,
  so a prod-mode test app cannot accidentally read the dev defaults.
- The DB engine on app.state.db_engine is None when no DATABASE_URL is configured, so
  the app still boots locally and /readyz reports the database as "skipped".
- The resolved RAG index dir on app.state.rag_index_dir is what the /readyz ChromaDB
  probe checks for index presence; tests override it to exercise ok/down/skipped.
- The lifespan owns the inline upload worker's wake-up signal and removes it during shutdown;
  request handlers signal only committed work, while periodic scans preserve recovery.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from starlette.responses import HTMLResponse

from fraudlens_backend import __version__
from fraudlens_backend.api import ops
from fraudlens_backend.api.docs import scalar_api_reference
from fraudlens_backend.api.errors import register_exception_handlers
from fraudlens_backend.api.v1.router import api_router
from fraudlens_backend.db.session import (
    build_sessionmaker,
    create_engine_from_settings,
    dispose_engine,
)
from fraudlens_backend.middleware.gateway import install_gateway
from fraudlens_backend.middleware.logging import configure_logging
from fraudlens_backend.pipeline_wiring import RunManager, build_pipeline_components
from fraudlens_backend.runs.lifespan import upload_worker_lifespan
from fraudlens_backend.runs.reaper import reap_stale_runs
from fraudlens_backend.settings import AppSettings, get_settings
from fraudlens_backend.telemetry import init_telemetry


def _resolve_index_dir(settings: AppSettings) -> Path:
    """Resolve the RAG index dir; relative paths anchor at the process CWD (repo root / /app)."""
    index_dir = Path(settings.rag_index_dir)
    return index_dir if index_dir.is_absolute() else Path.cwd() / index_dir


def create_app(settings: AppSettings | None = None) -> FastAPI:
    """Construct a fully-configured FastAPI app (optionally with explicit settings)."""
    resolved = settings or get_settings()
    configure_logging(resolved.log_level, json_logs=resolved.environment != "dev")
    init_telemetry(resolved)
    engine = create_engine_from_settings(resolved)

    sessionmaker = build_sessionmaker(engine) if engine is not None else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Recover stale worker claims at startup and dispose the DB pool at shutdown."""
        if sessionmaker is not None and resolved.run_execution_mode == "worker":
            async with sessionmaker() as session:
                await reap_stale_runs(session, resolved)
                await session.commit()
        try:
            async with upload_worker_lifespan(
                _app.state.db_sessionmaker, _app.state.pipeline_components, resolved
            ) as wakeup:
                _app.state.upload_worker_wakeup = wakeup
                try:
                    yield
                finally:
                    _app.state.upload_worker_wakeup = None
        finally:
            _app.state.pipeline_components.retriever.close()
            if engine is not None:
                await dispose_engine(engine)

    app = FastAPI(
        title=resolved.app_name,
        version=__version__,
        summary="FraudLens AML fraud investigation API.",
        docs_url="/docs",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.state.settings = resolved
    app.state.db_engine = engine
    app.state.db_sessionmaker = sessionmaker
    app.state.rag_index_dir = _resolve_index_dir(resolved)
    # Per-scope counters for the per-route rate-limit dependency (api/deps.rate_limit); kept on
    # app.state so the limiter state is process-local and test-isolated (plan §16 Phase 13).
    app.state.route_rate_limiters = {}
    # /readyz caches its two remote probes (Supabase JWKS, LLM provider) here, so a 30s platform
    # probe cadence costs at most one outbound call per dependency per 5 minutes (api/ops.py).
    app.state.readiness_probe_cache = {}
    app.state.upload_worker_wakeup = None
    # The investigation pipeline's heavy singletons (warm model cache + retriever + drafter) and
    # the in-process RunManager that POST owns runs through; the manager needs a sessionmaker for
    # its background runs, so it exists only when the DB is configured (plan §16 Phase 8, ADR-016).
    app.state.pipeline_components = build_pipeline_components(resolved)
    app.state.run_manager = (
        RunManager(
            sessionmaker=sessionmaker,
            components=app.state.pipeline_components,
            settings=resolved,
        )
        if sessionmaker is not None
        else None
    )
    register_exception_handlers(app)
    install_gateway(app, resolved)

    @app.get("/scalar", include_in_schema=False)
    async def scalar_docs() -> HTMLResponse:
        """Serve the configured Scalar API reference without telemetry or persisted auth."""
        return scalar_api_reference(app, resolved)

    app.include_router(ops.router)
    app.include_router(api_router, prefix=resolved.api_v1_prefix)
    return app


app = create_app()
