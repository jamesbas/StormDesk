"""Operator console: Jinja + HTMX pages and partials (docs/SPEC.md §2.2, §2.13).

Full pages: ``/`` (map + tabs) and ``/admin`` (threshold slider, replay controls). Everything else
under ``/ui`` returns an HTML fragment that HTMX swaps in. ``/api/map/*`` feeds the Leaflet map.
No build step: Leaflet and htmx are vendored under web/static.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import pyodbc
from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from stormdesk.clients.decision import ChoiceQuestion, DecisionAPIError
from stormdesk.clients.llm import LLMError
from stormdesk.config import Settings, get_settings
from stormdesk.services import economics, photos, reviews
from stormdesk.services.briefings import GROUNDING_POLICY, SqlBriefingStore
from stormdesk.services.decisions import (
    POLICY_NAME,
    PolicyError,
    SqlDecisionStore,
    create_policy_version,
    load_gate_inputs,
    policy_versions,
    threshold_preview,
)
from stormdesk.services.reviews import ReviewError
from stormdesk.sites import EASTERN
from stormdesk.web import queries
from stormdesk.web.api import get_db
from stormdesk.web.services import (
    AppServices,
    NotConfiguredError,
    ReplayError,
    ReplayRequest,
    get_services,
)

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

Db = Annotated[pyodbc.Connection, Depends(get_db)]
Services = Annotated[AppServices, Depends(get_services)]
AppSettings = Annotated[Settings, Depends(get_settings)]

ACTIONS = ("no_action", "monitor", "prestage_generator", "dispatch_crew", "cannot_tell")
MISSING = "\u2013"  # en dash for empty cells
TAMPER_CLAIM = "Winds of 120 mph were measured at every Contoso site in the warning area."


# --------------------------------------------------------------------------- template helpers


def _local_time(value: datetime | None) -> str:
    if value is None:
        return ""
    aware = value if value.tzinfo else value.replace(tzinfo=UTC)
    return f"{aware.astimezone(EASTERN):%H:%M:%S}"


def _prob(value: float | None) -> str:
    return MISSING if value is None else f"{value:.2f}"


def _pct(value: float | None) -> str:
    return MISSING if value is None else f"{value * 100:.0f}%"


def _ms(value: float | None) -> str:
    return MISSING if value is None else f"{value:,.0f} ms"


def _money(value: float | None) -> str:
    return "price not set" if value is None else f"${value:,.4f}"


templates.env.filters.update(local_time=_local_time, prob=_prob, pct=_pct, ms=_ms, money=_money)


def _asset_version() -> str:
    """Content hash of our static files, appended as ?v= so deploys bust browser caches."""
    digest = hashlib.sha256()
    for path in sorted((Path(__file__).parent / "static").glob("*.*")):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:10]


templates.env.globals["asset_version"] = _asset_version()


def _render(request: Request, name: str, **context: Any) -> HTMLResponse:
    return templates.TemplateResponse(request, name, context)


def _reviewer(request: Request) -> str:
    return (request.headers.get("x-ms-client-principal-name") or "ops-console")[:100]


# --------------------------------------------------------------------------- pages


@router.get("/", response_class=HTMLResponse)
def console(request: Request, services: Services) -> HTMLResponse:
    return _render(
        request,
        "index.html",
        active="console",
        decision_ready=services.decider is not None,
        llm_ready=services.llm is not None,
        actions=ACTIONS,
    )


@router.get("/admin", response_class=HTMLResponse)
def admin(request: Request, conn: Db, services: Services) -> HTMLResponse:
    policy = SqlDecisionStore(conn).active_policy(POLICY_NAME)
    return _render(
        request,
        "admin.html",
        active="admin",
        policy=policy,
        versions=policy_versions(conn),
        preview=threshold_preview(load_gate_inputs(conn), policy.auto_threshold),
        replay=services.replay.status,
        replay_files=[p.name for p in services.replay_files()],
        default_file=services.settings.replay_file.name,
        default_speed=services.settings.replay_speed,
    )


# --------------------------------------------------------------------------- feed + review


@router.get("/ui/feed", response_class=HTMLResponse)
def feed(request: Request, conn: Db) -> HTMLResponse:
    return _render(
        request,
        "partials/feed.html",
        decisions=reviews.list_decisions(conn, None, 40),
        counts=queries.decision_status_counts(conn),
    )


def _review(request: Request, conn: pyodbc.Connection, **flash: str) -> HTMLResponse:
    action = SqlDecisionStore(conn).active_policy(POLICY_NAME).questions["action"]
    options = list(action.criteria) if isinstance(action, ChoiceQuestion) else list(ACTIONS)
    return _render(
        request,
        "partials/review.html",
        decisions=reviews.list_decisions(conn, "REVIEW", 50),
        total=queries.decision_status_counts(conn).get("REVIEW", 0),
        options=options,
        **flash,
    )


@router.get("/ui/review", response_class=HTMLResponse)
def review(request: Request, conn: Db) -> HTMLResponse:
    return _review(request, conn)


@router.post("/ui/review/{decision_id}/approve", response_class=HTMLResponse)
def review_approve(request: Request, decision_id: int, conn: Db) -> HTMLResponse:
    try:
        decision = reviews.approve(conn, decision_id, _reviewer(request))
    except ReviewError as error:
        return _review(request, conn, error=str(error))
    return _review(request, conn, notice=f"Approved {decision.action} at {decision.site_code}.")


@router.post("/ui/review/{decision_id}/override", response_class=HTMLResponse)
def review_override(
    request: Request,
    decision_id: int,
    conn: Db,
    settings: AppSettings,
    action: Annotated[str, Form(max_length=30)],
    note: Annotated[str, Form(max_length=1000)] = "",
) -> HTMLResponse:
    try:
        decision = reviews.override(
            conn, decision_id, action, _reviewer(request), note or None, settings.eval_reviews_file
        )
    except ReviewError as error:
        return _review(request, conn, error=str(error))
    return _review(
        request,
        conn,
        notice=f"Overrode {decision.site_code}: {decision.action} → {decision.override_action} "
        "(saved as an eval case).",
    )


# --------------------------------------------------------------------------- briefings


def _briefings(request: Request, conn: pyodbc.Connection, **extra: Any) -> HTMLResponse:
    return _render(
        request,
        "partials/briefings.html",
        board=queries.briefing_board(conn),
        unbriefed=queries.unbriefed_alerts(conn),
        **extra,
    )


@router.get("/ui/briefings", response_class=HTMLResponse)
def briefings(request: Request, conn: Db) -> HTMLResponse:
    return _briefings(request, conn)


@router.post("/ui/briefings/generate", response_class=HTMLResponse)
async def briefings_generate(
    request: Request, conn: Db, services: Services, alert_id: Annotated[str, Form()]
) -> HTMLResponse:
    """The human "Generate briefing" click (bypasses the impact threshold; SPEC §2.8)."""
    try:
        outcome = await services.briefing_service(conn).brief(alert_id)
    except (NotConfiguredError, LookupError, LLMError) as error:
        return await asyncio.to_thread(_briefings, request, conn, error=str(error))
    statuses = ", ".join(f"{k}: {r.status}" for k, r in outcome.final.items())
    return await asyncio.to_thread(
        _briefings,
        request,
        conn,
        notice=f"Generated with {outcome.llm_calls} LLM call(s) — {statuses}.",
    )


@router.post("/ui/briefings/tamper", response_class=HTMLResponse)
async def briefings_tamper(
    request: Request, conn: Db, services: Services, alert_id: Annotated[str, Form()]
) -> HTMLResponse:
    """Demo step 5: append an ungrounded claim to the current NOC briefing and re-verify both."""
    try:
        service = services.briefing_service(conn)
    except NotConfiguredError as error:
        return _render(request, "partials/tamper_result.html", error=str(error))
    store = SqlBriefingStore(conn)
    ctx = await asyncio.to_thread(store.briefing_context, alert_id)
    board = await asyncio.to_thread(queries.briefing_board, conn, 50)
    current = next((b.attempts["noc_briefing"][-1] for b in board if b.alert_id == alert_id), None)
    if ctx is None or current is None:
        return _render(request, "partials/tamper_result.html", error="no NOC briefing yet")
    policy = await asyncio.to_thread(store.active_policy, GROUNDING_POLICY)
    tampered_text = f"{current.content_md}\n\n{TAMPER_CLAIM}"
    original, tampered = await asyncio.gather(
        service.verify(ctx, policy, "noc_briefing", current.content_md),
        service.verify(ctx, policy, "noc_briefing", tampered_text),
    )
    records = [v.record for v in (original, tampered) if v.record is not None]
    await asyncio.to_thread(store.save, [], records)
    return _render(
        request,
        "partials/tamper_result.html",
        claim=TAMPER_CLAIM,
        original=original,
        tampered=tampered,
        threshold=policy.auto_threshold,
    )


# --------------------------------------------------------------------------- photo check


@router.get("/ui/photo", response_class=HTMLResponse)
def photo_form(request: Request, services: Services) -> HTMLResponse:
    return _render(request, "partials/photo.html", decision_ready=services.decider is not None)


@router.post("/ui/photo", response_class=HTMLResponse)
async def photo_check(
    request: Request,
    conn: Db,
    services: Services,
    photo: UploadFile,
    site_code: Annotated[str, Form(max_length=20)] = "",
) -> HTMLResponse:
    data = await photo.read(photos.MAX_PHOTO_BYTES + 1)
    try:
        if services.decider is None:
            raise NotConfiguredError("FOUNDRY_ENDPOINT is not configured")
        site = None
        if site_code.strip():
            site = await asyncio.to_thread(photos.find_site, conn, site_code)
            if site is None:
                raise photos.PhotoError(f"unknown site code {site_code!r}")
        policy = await asyncio.to_thread(SqlDecisionStore(conn).active_policy, photos.POLICY_NAME)
        result, decision = await photos.check_photo(services.decider, policy, data, site)
        check_id = await asyncio.to_thread(photos.save_photo_check, conn, result, decision)
    except (photos.PhotoError, NotConfiguredError, DecisionAPIError, PolicyError) as error:
        return _render(request, "partials/photo_result.html", error=str(error))
    preview = f"data:image/{result.image_format};base64,{base64.b64encode(data).decode()}"
    return _render(
        request,
        "partials/photo_result.html",
        result=result,
        check_id=check_id,
        preview=preview,
        raw=json.dumps(decision.raw, indent=2),
    )


# --------------------------------------------------------------------------- economics


@router.get("/ui/economics", response_class=HTMLResponse)
def economics_panel(request: Request, conn: Db, settings: AppSettings) -> HTMLResponse:
    return _render(
        request,
        "partials/economics.html",
        econ=economics.load_economics(conn, settings),
        settings=settings,
    )


# --------------------------------------------------------------------------- admin


@router.get("/admin/threshold/preview", response_class=HTMLResponse)
def admin_threshold_preview(request: Request, conn: Db, threshold: float) -> HTMLResponse:
    threshold = min(max(threshold, 0.5), 0.99)
    return _render(
        request,
        "partials/threshold_preview.html",
        preview=threshold_preview(load_gate_inputs(conn), threshold),
    )


@router.post("/admin/threshold", response_class=HTMLResponse)
def admin_threshold_save(
    request: Request, conn: Db, threshold: Annotated[float, Form(ge=0.5, le=0.99)]
) -> HTMLResponse:
    policy = create_policy_version(conn, POLICY_NAME, threshold)
    return _render(
        request,
        "partials/threshold_card.html",
        policy=policy,
        versions=policy_versions(conn),
        preview=threshold_preview(load_gate_inputs(conn), policy.auto_threshold),
        notice=f"site_impact v{policy.version} is active with auto_threshold "
        f"{policy.auto_threshold:.2f}. New decisions use it immediately.",
    )


def _replay_status(request: Request, services: AppServices, **flash: str) -> HTMLResponse:
    return _render(request, "partials/replay_status.html", replay=services.replay.status, **flash)


@router.get("/ui/replay/status", response_class=HTMLResponse)
def replay_status(request: Request, services: Services) -> HTMLResponse:
    return _replay_status(request, services)


@router.get("/ui/replay/pill", response_class=HTMLResponse)
def replay_pill(request: Request, services: Services) -> HTMLResponse:
    return _render(request, "partials/replay_pill.html", replay=services.replay.status)


@router.post("/admin/replay/start", response_class=HTMLResponse)
async def admin_replay_start(
    request: Request,
    services: Services,
    file: Annotated[str, Form()],
    speed: Annotated[float, Form(gt=0, le=1000)],
    keep_ids: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    # async on purpose: starting the replay schedules a task on the server's event loop. A sync
    # endpoint runs in a worker thread with no loop, which left a phantom "RUNNING 0/0" replay.
    path = next((p for p in services.replay_files() if p.name == file), None)
    if path is None:
        return _replay_status(request, services, error=f"unknown replay file {file!r}")
    if services.decider is None or not services.settings.sql_server:
        return _replay_status(
            request, services, error="SQL_SERVER and FOUNDRY_ENDPOINT must be configured"
        )
    try:
        services.replay.start(ReplayRequest(path, speed, keep_ids))
    except ReplayError as error:
        return _replay_status(request, services, error=str(error))
    return _replay_status(request, services)


@router.post("/admin/replay/stop", response_class=HTMLResponse)
async def admin_replay_stop(request: Request, services: Services) -> HTMLResponse:
    await services.replay.stop()
    return _replay_status(request, services)


# --------------------------------------------------------------------------- map data


@router.get("/api/map/sites")
def map_sites(conn: Db) -> list[dict[str, Any]]:
    return queries.map_sites(conn)


@router.get("/api/map/alerts")
def map_alerts(conn: Db) -> dict[str, Any]:
    return queries.active_alerts_geojson(conn)
