"""FastAPI application factory and ASGI entrypoint (`uvicorn stormdesk.web.app:app`)."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pyodbc
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from stormdesk import __version__
from stormdesk.config import get_settings
from stormdesk.web.api import router as api_router
from stormdesk.web.routes import router as ui_router
from stormdesk.web.routes import templates
from stormdesk.web.services import NotConfiguredError, build_services

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    services = build_services(get_settings())
    app.state.services = services
    try:
        yield
    finally:
        await services.aclose()


def _problem(request: Request, status: int, message: str) -> Response:
    """JSON for /api; an HTML panel (HTTP 200 so htmx swaps it in) for the console."""
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": message}, status_code=status)
    return templates.TemplateResponse(request, "partials/unavailable.html", {"message": message})


def create_app() -> FastAPI:
    app = FastAPI(title="StormDesk", version=__version__, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(api_router)
    app.include_router(ui_router)

    @app.exception_handler(NotConfiguredError)
    async def not_configured(request: Request, error: NotConfiguredError) -> Response:
        return _problem(request, 503, f"{error}. Run `azd env get-values > .env` (see README).")

    @app.exception_handler(pyodbc.Error)
    async def database_error(request: Request, error: pyodbc.Error) -> Response:
        log.exception("database error on %s", request.url.path)
        return _problem(request, 500, "Database error; see the server log for details.")

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    return app


app = create_app()
