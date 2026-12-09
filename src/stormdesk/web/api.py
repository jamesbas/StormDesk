"""JSON API for the review queue (docs/SPEC.md §2.2 item 3).

    GET  /api/decisions?status=REVIEW&limit=100
    POST /api/decisions/{id}/approve    {"reviewed_by": "..."}            REVIEW -> APPROVED
    POST /api/decisions/{id}/override   {"action": "...", "note": "..."}  AUTO/REVIEW -> OVERRIDDEN

The reviewer is taken from the Container Apps auth header (X-MS-CLIENT-PRINCIPAL-NAME) when
present, else the request body, else "anonymous". The header is only trustworthy when built-in
authentication is enabled on the container app.
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from typing import Annotated

import pyodbc
from azure.identity import DefaultAzureCredential
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from stormdesk import db
from stormdesk.config import Settings, get_settings
from stormdesk.services import reviews
from stormdesk.services.reviews import DecisionStatus, DecisionView, ReviewError
from stormdesk.web.services import NotConfiguredError

router = APIRouter(prefix="/api", tags=["decisions"])

_HTTP_STATUS = {"not_found": 404, "conflict": 409, "invalid": 422}


@lru_cache(maxsize=1)
def _credential() -> DefaultAzureCredential:
    return DefaultAzureCredential()


def get_db(settings: Annotated[Settings, Depends(get_settings)]) -> Iterator[pyodbc.Connection]:
    if not settings.sql_server:
        raise NotConfiguredError("SQL_SERVER is not configured")
    conn = db.connect(settings.sql_server, settings.sql_database, _credential())
    try:
        yield conn
    finally:
        conn.close()


Db = Annotated[pyodbc.Connection, Depends(get_db)]


class ApproveRequest(BaseModel):
    reviewed_by: str | None = Field(default=None, max_length=100)


class OverrideRequest(BaseModel):
    action: str = Field(min_length=1, max_length=30)
    reviewed_by: str | None = Field(default=None, max_length=100)
    note: str | None = Field(default=None, max_length=1000)


def _reviewer(request: Request, from_body: str | None) -> str:
    return (request.headers.get("x-ms-client-principal-name") or from_body or "anonymous")[:100]


def _http_error(error: ReviewError) -> HTTPException:
    return HTTPException(_HTTP_STATUS[error.kind], str(error))


@router.get("/decisions")
def list_decisions(
    conn: Db,
    status: Annotated[DecisionStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    policy: Annotated[str, Query(max_length=50)] = "site_impact",
) -> list[DecisionView]:
    return reviews.list_decisions(conn, status, limit, policy)


@router.post("/decisions/{decision_id}/approve")
def approve_decision(
    decision_id: int, request: Request, conn: Db, body: ApproveRequest | None = None
) -> DecisionView:
    try:
        reviewer = _reviewer(request, body.reviewed_by if body else None)
        return reviews.approve(conn, decision_id, reviewer)
    except ReviewError as error:
        raise _http_error(error) from error


@router.post("/decisions/{decision_id}/override")
def override_decision(
    decision_id: int,
    body: OverrideRequest,
    request: Request,
    conn: Db,
    settings: Annotated[Settings, Depends(get_settings)],
) -> DecisionView:
    try:
        return reviews.override(
            conn,
            decision_id,
            body.action,
            _reviewer(request, body.reviewed_by),
            body.note,
            settings.eval_reviews_file,
        )
    except ReviewError as error:
        raise _http_error(error) from error
