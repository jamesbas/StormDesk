"""Review queue: list decisions, approve, override (docs/SPEC.md §2.2 item 3, §2.11).

Overrides are human labels: each one is appended to ``eval/cases/from_reviews.jsonl`` with the
exact state the model saw, so the eval harness can score future policy versions against it.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal

import pyodbc
from pydantic import BaseModel

from stormdesk.clients.decision import ChoiceQuestion, parse_questions

DecisionStatus = Literal["AUTO", "REVIEW", "APPROVED", "OVERRIDDEN"]
OVERRIDABLE: Final = ("AUTO", "REVIEW")


class ReviewError(Exception):
    def __init__(self, kind: Literal["not_found", "conflict", "invalid"], message: str) -> None:
        super().__init__(message)
        self.kind = kind


class DecisionView(BaseModel):
    decision_id: int
    alert_id: str | None
    event: str | None
    headline: str | None
    site_id: int | None
    site_code: str | None
    site_name: str | None
    state_code: str | None
    latitude: float | None
    longitude: float | None
    action: str | None
    action_prob: float | None
    impact_score: float | None
    power_loss_prob: float | None
    info_sufficient_prob: float | None
    status: DecisionStatus
    override_action: str | None
    reviewed_by: str | None
    reviewed_utc: datetime | None
    latency_ms: int
    policy: str
    policy_version: int
    created_utc: datetime


_SELECT: Final = """
SELECT d.decision_id, d.alert_id, a.event, a.headline, d.site_id, s.site_code,
       s.name AS site_name, s.state_code, s.location.Lat AS latitude, s.location.Long AS longitude,
       d.action, d.action_prob, d.impact_score, d.power_loss_prob, d.info_sufficient_prob,
       d.status, d.override_action, d.reviewed_by, d.reviewed_utc, d.latency_ms,
       p.name AS policy, p.version AS policy_version, d.created_utc
FROM dbo.decisions AS d
JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
LEFT JOIN dbo.alerts AS a ON a.alert_id = d.alert_id
LEFT JOIN dbo.sites AS s ON s.site_id = d.site_id
"""
_LIST_SQL: Final = (
    _SELECT.replace("SELECT ", "SELECT TOP (?) ", 1)
    + "WHERE (? IS NULL OR d.status = ?) AND p.name = ? "
    + "ORDER BY d.created_utc DESC, d.decision_id DESC;"
)
_ONE_SQL: Final = _SELECT + "WHERE d.decision_id = ?;"
_FOR_OVERRIDE_SQL: Final = """
SELECT d.status, d.action, d.action_prob, d.alert_id, d.request_json, s.site_code,
       p.name AS policy, p.version AS policy_version, p.questions_json
FROM dbo.decisions AS d
JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
LEFT JOIN dbo.sites AS s ON s.site_id = d.site_id
WHERE d.decision_id = ?;
"""
# OUTPUT (not cursor.rowcount) tells whether a row changed: rowcount is -1 under SET NOCOUNT ON.
# Only site_impact decisions are reviewable; briefing_grounded rows are verifier records.
_APPROVE_SQL: Final = """
UPDATE dbo.decisions SET status = 'APPROVED', reviewed_by = ?, reviewed_utc = SYSUTCDATETIME()
OUTPUT INSERTED.decision_id
WHERE decision_id = ? AND status = 'REVIEW'
  AND policy_id IN (SELECT policy_id FROM dbo.decision_policies WHERE name = 'site_impact');
"""
_OVERRIDE_SQL: Final = """
UPDATE dbo.decisions
SET status = 'OVERRIDDEN', override_action = ?, reviewed_by = ?, reviewed_utc = SYSUTCDATETIME()
OUTPUT INSERTED.decision_id
WHERE decision_id = ? AND status IN ('AUTO', 'REVIEW');
"""

_append_lock = threading.Lock()


def _view(row: pyodbc.Row) -> DecisionView:
    values = {
        column[0]: float(value) if isinstance(value, Decimal) else value
        for column, value in zip(row.cursor_description, row, strict=True)
    }
    return DecisionView.model_validate(values)


def list_decisions(
    conn: pyodbc.Connection,
    status: DecisionStatus | None = None,
    limit: int = 100,
    policy: str = "site_impact",
) -> list[DecisionView]:
    rows = conn.cursor().execute(_LIST_SQL, limit, status, status, policy).fetchall()
    return [_view(row) for row in rows]


def get_decision(conn: pyodbc.Connection, decision_id: int) -> DecisionView:
    row = conn.cursor().execute(_ONE_SQL, decision_id).fetchone()
    if row is None:
        raise ReviewError("not_found", f"decision {decision_id} not found")
    return _view(row)


def approve(conn: pyodbc.Connection, decision_id: int, reviewer: str) -> DecisionView:
    """REVIEW -> APPROVED (the human accepts the model's action)."""
    updated = conn.cursor().execute(_APPROVE_SQL, reviewer, decision_id).fetchone()
    if updated is None:
        conn.rollback()
        current = get_decision(conn, decision_id)
        if current.policy != "site_impact":
            raise ReviewError("conflict", f"decision {decision_id} is a {current.policy} check")
        raise ReviewError(
            "conflict", f"decision {decision_id} is {current.status}; only REVIEW can be approved"
        )
    conn.commit()
    return get_decision(conn, decision_id)


def override(
    conn: pyodbc.Connection,
    decision_id: int,
    action: str,
    reviewer: str,
    note: str | None,
    reviews_file: Path,
) -> DecisionView:
    """AUTO/REVIEW -> OVERRIDDEN with a human-chosen action; appends an eval case."""
    row = conn.cursor().execute(_FOR_OVERRIDE_SQL, decision_id).fetchone()
    if row is None:
        raise ReviewError("not_found", f"decision {decision_id} not found")
    if row.status not in OVERRIDABLE:
        raise ReviewError(
            "conflict", f"decision {decision_id} is {row.status}; only AUTO or REVIEW can change"
        )
    question = parse_questions(row.questions_json).get("action")
    if not isinstance(question, ChoiceQuestion):
        raise ReviewError("invalid", f"policy {row.policy} has no 'action' choice question")
    if action not in question.criteria:
        raise ReviewError(
            "invalid", f"unknown action {action!r}; expected one of {list(question.criteria)}"
        )
    if action == row.action:
        raise ReviewError("invalid", f"{action!r} is the model's action; approve it instead")

    if conn.cursor().execute(_OVERRIDE_SQL, action, reviewer, decision_id).fetchone() is None:
        conn.rollback()
        raise ReviewError("conflict", f"decision {decision_id} changed concurrently; reload")
    case = {
        "id": f"review-{decision_id}",
        "source": "review_override",
        "policy": row.policy,
        "policy_version": int(row.policy_version),
        "alert_id": row.alert_id,
        "site_code": row.site_code,
        "state": json.loads(row.request_json)["state"],
        "expected_action": action,
        "model": {
            "action": row.action,
            "action_prob": float(row.action_prob) if row.action_prob is not None else None,
            "status": row.status,
        },
        "reviewed_by": reviewer,
        "reviewed_utc": datetime.now(UTC).isoformat(),
        "note": note,
    }
    try:
        _append_jsonl(reviews_file, case)
    except OSError:
        conn.rollback()
        raise
    conn.commit()
    return get_decision(conn, decision_id)


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _append_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line)
