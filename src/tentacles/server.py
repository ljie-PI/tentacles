"""ASGI application owns one Service for its entire lifespan."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from tentacles.api.models import Health, SchedulerLoopView
from tentacles.api.errors import ERROR_RESPONSES, install_error_handlers
from tentacles.api.privacy import LogSafeAPI
from tentacles.api.security import authorization
from tentacles.api.routes import router
from tentacles.api.management import router as management_router
from tentacles.api.personas import router as persona_router
from tentacles.config import AppConfig
from tentacles.server_config import DEFAULT_STATIC_DIR
from tentacles.service import TentaclesService
from tentacles.server_runtime import poll_scheduler
from tentacles.sources.imap_client import ImapFactory, connect_imap
from tentacles.store import Store
from tentacles.timeutil import utcnow


def create_app(config: AppConfig, *, transport: httpx.AsyncBaseTransport | None = None,
               clock: Callable[[], datetime] = utcnow, imap_factory: ImapFactory = connect_imap,
               check_public_hosts: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc = TentaclesService(config, Store(config.db_path), transport=transport, clock=clock,
                               imap_factory=imap_factory, check_public_hosts=check_public_hosts)
        app.state.service = svc
        stop = asyncio.Event()
        app.state.scheduler_loop = SchedulerLoopView(enabled=config.server.scheduler,
                                                       poll_interval=config.server.poll_interval)
        worker = (asyncio.create_task(poll_scheduler(svc, stop, app.state.scheduler_loop, clock),
                                      name='tentacles-scheduler') if config.server.scheduler else None)
        try:
            yield
        finally:
            stop.set()
            try:
                if worker is not None:
                    await worker
            finally:
                await svc.aclose()

    app = LogSafeAPI(title='Tentacles', version='0.3.0', lifespan=lifespan,
                  openapi_url=None, docs_url=None, redoc_url=None, responses=ERROR_RESPONSES)
    install_error_handlers(app, config)
    authorize = authorization(config)

    @app.get('/api/openapi.json', response_model=dict[str, Any], include_in_schema=False,
             dependencies=[Depends(authorize)])
    def openapi():
        return app.openapi()

    @app.get('/api/health', response_model=Health)
    def health():
        return Health()

    api = APIRouter(prefix='/api', dependencies=[Depends(authorize)])
    api.include_router(router)
    api.include_router(management_router)
    api.include_router(persona_router)
    app.include_router(api)
    app.add_middleware(CORSMiddleware, allow_origins=config.server.cors_origins,
                       allow_methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE'],
                       allow_headers=['Authorization', 'Content-Type'])
    static_root = config.resolve(config.server.static_dir).resolve()
    bundled_root = (Path(__file__).resolve().parent / '_web').resolve()
    if config.server.static_dir == DEFAULT_STATIC_DIR and not (static_root / 'index.html').is_file():
        if (bundled_root / 'index.html').is_file():
            static_root = bundled_root

    @app.get('/{path:path}', include_in_schema=False, response_class=FileResponse)
    def static(path: str):
        if path == 'api' or path.startswith('api/'):
            raise HTTPException(404, 'API route not found')
        index = (static_root / 'index.html').resolve()
        if not index.is_relative_to(static_root) or not index.is_file():
            raise HTTPException(404, 'frontend is not built; see README')
        candidate = (static_root / path).resolve()
        if candidate.is_relative_to(static_root) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index)

    for path in app.openapi()['paths'].values():
        for operation in path.values():
            operation.get('responses', {}).pop('422', None)
    return app


def warn_if_exposed(config: AppConfig) -> None:
    import ipaddress
    import logging
    host = config.server.host
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host.casefold() == 'localhost'
    if not local and not config.server.token.get_secret_value():
        logging.getLogger(__name__).warning('server is listening beyond loopback without a token; configure server.token')
