"""
OmniBCI REST + WebSocket API server.

Start with:
    uvicorn omnibci.presentation.main:app --host 127.0.0.1 --port 8000 --reload

Interactive API documentation is served at ``/docs`` and the OpenAPI schema at
``/openapi.json`` (exported to ``docs/openapi.json`` via ``scripts/export_openapi.py``).
"""

import asyncio
import logging
import os
import secrets
from uuid import uuid4
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, WebSocket

from omnibci.presentation.routers import (
    engine, acquisition, processing, stimulation, actuation, results, config,
)
from omnibci.presentation.routers import plugin_config, runtime_config, plugin_packages, plugin_market
from omnibci.presentation.routers import signal_setup
from omnibci.presentation.routers import server
from omnibci.presentation.security import ApiAccessMiddleware, RequestGate
from omnibci.application.services.runtime_state_projection import RuntimeStateProjection
from omnibci.application.services.shutdown_service import ServerShutdownService
from omnibci.presentation.websockets.results import ResultsBroadcaster, results_ws_endpoint
from omnibci.bootstrap import (
    server_plugin_environment, build_container, create_server_logging, load_host_settings,
)
from omnibci.presentation.errors import register_exception_handlers
from omnibci.presentation.schemas.common import ErrorResponse
from omnibci.shared.events import EventType

logger = logging.getLogger(__name__)

# Documents the unified error envelope (ErrorResponse) on every endpoint so it
# appears in the OpenAPI spec and the generated frontend types.
ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Bad request"},
    401: {"model": ErrorResponse, "description": "API token or browser session required or invalid"},
    403: {"model": ErrorResponse, "description": "Browser origin rejected"},
    404: {"model": ErrorResponse, "description": "Not found"},
    409: {"model": ErrorResponse, "description": "Conflict"},
    422: {"model": ErrorResponse, "description": "Validation error"},
    500: {"model": ErrorResponse, "description": "Internal error"},
    503: {"model": ErrorResponse, "description": "Service unavailable"},
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Keep logging available throughout startup and service shutdown."""
    app.state.shutdown_complete = False
    host_settings = load_host_settings()
    with server_plugin_environment(host_settings), create_server_logging(host_settings) as server_logging:
        app.state.server_logging = server_logging
        async with _services_lifespan(app, host_settings):
            yield
    # A stopped runtime alone does not confirm successful lifespan/log cleanup.
    app.state.shutdown_complete = True


@asynccontextmanager
async def _services_lifespan(app: FastAPI, host_settings: dict):
    """
    Startup / shutdown lifecycle.

    Assembly of the object graph lives in the composition root
    (``omnibci.bootstrap``); this lifespan only:
      1. builds the container and exposes its services on app.state;
      2. gives the ResultsBroadcaster the running asyncio loop;
      3. registers EventBus listeners (engine read-model + WebSocket broadcaster)
         for replay when the engine graph is built.
    """
    container = await build_container(
        host_settings=host_settings,
        allow_process_termination=app.state.allow_process_termination,
    )
    app.state.container = container

    app.state.shutdown_service = ServerShutdownService(
        engine=container.engine_service,
        configuration=container.runtime_configuration, stimulation=container.stimulation_service,
        actuation=container.actuation_service,
    )
    broadcaster: ResultsBroadcaster = app.state.results_broadcaster
    status_task = None
    body_error: BaseException | None = None
    try:
        registered = await container.start_async(
            ipc_subscriptions=[
                (EventType.StimulationAck, broadcaster.on_stimulation_ack),
            ],
            engine_subscriptions=[
                (EventType.TrialCompleted, broadcaster.on_trial_completed),
            ],
        )
        app.state.engine_service = container.engine_service
        app.state.acquisition_service = container.acquisition_service
        app.state.stimulation_service = container.stimulation_service
        app.state.actuation_service = container.actuation_service
        app.state.plugin_package_service = container.plugin_package_service
        app.state.plugin_market_service = container.plugin_market_service

        add_actuation_telemetry = getattr(container.actuation_service, "add_telemetry_listener", None)
        if callable(add_actuation_telemetry):
            add_actuation_telemetry(broadcaster.on_actuation_telemetry)

        projection = RuntimeStateProjection(
            instance_id=app.state.instance_id,
            engine=container.engine_service,
            acquisition=container.acquisition_service,
            stimulation=container.stimulation_service,
            actuation=container.actuation_service,
            runtime_configuration=container.runtime_configuration,
            signal_setup=container.signal_setup_service,
        )
        projection.bind_sources(
            admission=getattr(container.engine_service, "admission", None),
            ipc_runtime=container.ipc_runtime,
            configuration=container.configuration_service,
        )
        app.state.runtime_state_projection = projection

        broadcaster.set_loop(asyncio.get_running_loop())
        # Heartbeat: reaps dead WS connections during idle periods and lets the
        # browser detect a silently dead feed (it cannot see protocol-level pings).
        broadcaster.start_heartbeat()

        status_task = asyncio.create_task(broadcaster.publish_runtime_state(projection))

        logger.info("OmniBCI API server started (engine listeners registered: %d)", registered)
        yield
    except BaseException as exc:
        body_error = exc
        raise
    finally:
        errors = []
        if status_task is not None:
            status_task.cancel()
            try:
                await status_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                errors.append(f"Status publisher: {exc}")
        broadcaster.stop_heartbeat()
        progress = app.state.shutdown_progress
        if progress is not None:
            progress("waiting_for_requests")
        try:
            await app.state.request_gate.prepare()
            errors.extend(await app.state.shutdown_service.prepare(progress=progress))
        finally:
            errors.extend(await container.stop())
        app.state.shutdown_errors = errors
        if errors:
            if body_error is not None:
                body_error.add_note("Server teardown errors: " + "; ".join(errors))
            else:
                raise RuntimeError("; ".join(errors))
        elif body_error is None:
            logger.info("OmniBCI API server stopped")


def create_app(*, api_token: str | None = None, desktop: bool = False) -> FastAPI:
    app = FastAPI(
        title="OmniBCI API",
        version="1.0.0",
        description="REST + WebSocket API for the OmniBCI BCI platform",
        lifespan=lifespan,
    )

    token = api_token if api_token is not None else os.environ.get("OMNIBCI_API_TOKEN")
    app.state.instance_id = str(uuid4())
    app.state.auth_enabled = bool(token)
    app.state.session_token = secrets.token_urlsafe(32)
    app.state.allow_process_termination = not desktop
    app.state.request_gate = RequestGate()
    app.state.results_broadcaster = ResultsBroadcaster()
    app.state.shutdown_errors = []
    app.state.shutdown_complete = False
    app.state.shutdown_progress = None
    app.add_middleware(
        ApiAccessMiddleware, token=token, session_token=app.state.session_token, gate=app.state.request_gate,
    )

    # Unified error envelope for every failure (ApiError / HTTPException /
    # validation / unexpected) — see omnibci.presentation.errors.
    register_exception_handlers(app)

    prefix = "/api/v1"
    app.include_router(server.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(engine.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(acquisition.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(processing.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(stimulation.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(actuation.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(results.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(config.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(signal_setup.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(plugin_config.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(runtime_config.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(runtime_config.runtime_router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(plugin_packages.router, prefix=prefix, responses=ERROR_RESPONSES)
    app.include_router(plugin_market.router, prefix=prefix, responses=ERROR_RESPONSES)

    @app.websocket("/api/v1/ws/results")
    async def ws_results(websocket: WebSocket):
        await results_ws_endpoint(websocket, app.state.results_broadcaster)

    @app.get("/healthz", tags=["Health"])
    def healthz():
        return {"status": "ok"}

    return app


app = create_app()
