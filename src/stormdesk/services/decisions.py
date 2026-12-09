"""site_impact decisions: state builder, threshold policy, and the decide -> gate -> persist loop.

docs/SPEC.md §2.3 (loop), §2.7 (contract and threshold table), §2.12 (idempotency, spans).

For each alert: match sites, skip sites already decided, build the §2.7 state per site, call
Decision 1.1 concurrently (the client's semaphore bounds in-flight calls), gate each answer with
:func:`apply_threshold_policy` using the *active policy row's* ``auto_threshold``, and insert one
``dbo.decisions`` row per (alert, site, policy) with the request and response JSON.

Question text comes only from ``dbo.decision_policies`` (seeded from db/seed/policies.sql).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol

import pyodbc
from opentelemetry import trace

from stormdesk.clients.decision import DecisionAPIError, DecisionResult, Question, parse_questions
from stormdesk.clients.nws import Alert
from stormdesk.services.alerts import upsert_alert
from stormdesk.services.matching import SiteMatch, match_sites
from stormdesk.sites import Site, site_timezone

log = logging.getLogger(__name__)
_tracer = trace.get_tracer(__name__)

POLICY_NAME: Final = "site_impact"
INFO_SUFFICIENT_MIN: Final = 0.6
NEVER_AUTO_ACTIONS: Final = frozenset({"dispatch_crew", "cannot_tell"})
REQUIRED_QUESTIONS: Final = {
    "action": "choice",
    "impact": "score",
    "power_loss": "noul",
    "info_sufficient": "noul",
}
# Questions code depends on, per policy name; checked whenever a policy row is loaded.
POLICY_REQUIRED_QUESTIONS: Final[dict[str, dict[str, str]]] = {
    POLICY_NAME: REQUIRED_QUESTIONS,
    "briefing_grounded": {"grounded": "noul"},
    "photo_check": {
        "damage": "noul",
        "flooding": "noul",
        "downed_line": "noul",
        "severity": "score",
        "usable": "choice",
    },
}

Status = Literal["AUTO", "REVIEW"]


# --------------------------------------------------------------------------- threshold policy


@dataclass(frozen=True, slots=True)
class Gate:
    status: Status
    reason: str


def apply_threshold_policy(
    *, action: str, action_prob: float, info_sufficient_prob: float, auto_threshold: float
) -> Gate:
    """SPEC §2.7 threshold table, evaluated top to bottom; the first matching rule wins.

    1. action == cannot_tell OR info_sufficient < 0.6  -> REVIEW
    2. action == dispatch_crew                         -> REVIEW (a human approves crew rolls)
    3. top action probability >= auto_threshold        -> AUTO
    4. otherwise                                       -> REVIEW
    """
    if action == "cannot_tell":
        return Gate("REVIEW", "cannot_tell")
    if info_sufficient_prob < INFO_SUFFICIENT_MIN:
        return Gate("REVIEW", "info_insufficient")
    if action == "dispatch_crew":
        return Gate("REVIEW", "dispatch_crew_needs_human")
    if action_prob >= auto_threshold and action not in NEVER_AUTO_ACTIONS:
        return Gate("AUTO", "confident")
    return Gate("REVIEW", "below_auto_threshold")


# --------------------------------------------------------------------------- policy


class PolicyError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Policy:
    policy_id: int
    name: str
    version: int
    questions_json: str
    questions: Mapping[str, Question]
    auto_threshold: float

    @classmethod
    def from_row(
        cls, policy_id: int, name: str, version: int, questions_json: str, auto_threshold: float
    ) -> Policy:
        questions = parse_questions(questions_json)
        required = POLICY_REQUIRED_QUESTIONS.get(name, {})
        actual = {n: q.type for n, q in questions.items() if n in required}
        if actual != required:
            raise PolicyError(f"{name} v{version} must define {required}; it defines {actual}")
        if not 0 < auto_threshold <= 1:
            raise PolicyError(f"{name} v{version} auto_threshold {auto_threshold} not in (0, 1]")
        return cls(policy_id, name, version, questions_json, questions, float(auto_threshold))

    @property
    def label(self) -> str:
        return f"{self.name}@v{self.version}"


# --------------------------------------------------------------------------- state


def is_daylight(lat: float, lon: float, when: datetime) -> bool:
    """Sun above the horizon (incl. refraction), NOAA general solar position approximation."""
    utc = when.astimezone(UTC)
    hour = utc.hour + utc.minute / 60 + utc.second / 3600
    gamma = 2 * math.pi / 365 * (utc.timetuple().tm_yday - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    hour_angle = math.radians((hour * 60 + eqtime + 4 * lon) / 4 - 180)
    phi = math.radians(lat)
    cos_zenith = math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(
        hour_angle
    )
    elevation = 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zenith))))
    return elevation > -0.833


def build_site_impact_state(
    alert: Alert,
    site: Site,
    *,
    inside_warning_polygon: bool,
    now: datetime,
    crews_available: int,
) -> dict[str, Any]:
    """The §2.7 ``site_impact`` state. No site codes or names: the model sees attributes only."""
    expires_in = (
        None if alert.expires is None else max(0, round((alert.expires - now).total_seconds() / 60))
    )
    return {
        "alert": {
            "event": alert.event,
            "severity": alert.severity,
            "certainty": alert.certainty,
            "urgency": alert.urgency,
            "headline": alert.headline,
            "description": alert.description,
            "instruction": alert.instruction,
            "expires_in_minutes": expires_in,
        },
        "site": {
            "site_type": site.site_type,
            "backup_power": site.backup_power,
            "flood_zone": site.flood_zone,
            "tower_height_ft": site.tower_height_ft,
            "criticality": site.criticality,
            "customers_served": site.customers_served,
            "inside_warning_polygon": inside_warning_polygon,
        },
        "ops_context": {
            "crews_available_in_region": crews_available,
            "local_time": f"{now.astimezone(site_timezone(site.county_fips)):%H:%M}",
            "daylight": is_daylight(site.latitude, site.longitude, now),
        },
    }


# --------------------------------------------------------------------------- persistence


@dataclass(frozen=True, slots=True)
class MatchedSite:
    match: SiteMatch
    site: Site


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    alert_id: str
    site_id: int
    policy_id: int
    action: str
    action_prob: float
    impact_score: float
    power_loss_prob: float
    info_sufficient_prob: float
    status: Status
    latency_ms: int
    input_tokens: int | None
    request_json: str
    response_json: str


class DecisionStore(Protocol):
    def upsert_alert(self, alert: Alert) -> None: ...
    def active_policy(self, name: str) -> Policy: ...
    def matched_sites(self, alert_id: str) -> list[MatchedSite]: ...
    def decided_site_ids(self, alert_id: str, policy: Policy) -> set[int]: ...
    def insert_decision(self, record: DecisionRecord) -> int | None: ...


_ACTIVE_POLICY_SQL: Final = """
SELECT TOP (1) policy_id, name, version, questions_json, auto_threshold
FROM dbo.decision_policies
WHERE name = ? AND is_active = 1
ORDER BY version DESC;
"""

_SITES_BY_ID_SQL: Final = """
SELECT site_id, site_code, site_type, name, state_code, county_fips,
       location.Lat AS latitude, location.Long AS longitude, backup_power, elevation_ft,
       flood_zone, tower_height_ft, customers_served, criticality
FROM dbo.sites
WHERE site_id IN (SELECT CAST(value AS INT) FROM OPENJSON(?));
"""

# A site counts as decided for any version of the policy with the same questions, so a
# threshold-only version bump (the admin slider) gates new decisions without re-calling the model.
# The CAST matters: pyodbc binds strings over 4000 characters as ntext, which "=" rejects.
_DECIDED_SQL: Final = """
SELECT DISTINCT d.site_id
FROM dbo.decisions AS d
JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
WHERE d.alert_id = ? AND d.site_id IS NOT NULL AND p.name = ?
  AND p.questions_json = CAST(? AS NVARCHAR(MAX));
"""

_INSERT_SQL: Final = """
INSERT INTO dbo.decisions
    (alert_id, site_id, policy_id, action, action_prob, impact_score, power_loss_prob,
     info_sufficient_prob, status, latency_ms, input_tokens, request_json, response_json)
OUTPUT INSERTED.decision_id
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

_DUPLICATE_KEY_ERRORS: Final = ("2601", "2627")


class SqlDecisionStore:
    """pyodbc implementation; one connection, used sequentially (callers await each call)."""

    def __init__(self, conn: pyodbc.Connection) -> None:
        self._conn = conn

    def upsert_alert(self, alert: Alert) -> None:
        upsert_alert(self._conn, alert)
        self._conn.commit()

    def active_policy(self, name: str) -> Policy:
        row = self._conn.cursor().execute(_ACTIVE_POLICY_SQL, name).fetchone()
        if row is None:
            raise PolicyError(f"no active {name} policy in dbo.decision_policies")
        return Policy.from_row(
            int(row.policy_id),
            str(row.name),
            int(row.version),
            str(row.questions_json),
            float(row.auto_threshold),
        )

    def matched_sites(self, alert_id: str) -> list[MatchedSite]:
        matches = match_sites(self._conn, alert_id)
        if not matches:
            return []
        ids = json.dumps([m.site_id for m in matches])
        rows = self._conn.cursor().execute(_SITES_BY_ID_SQL, ids).fetchall()
        sites = {
            int(row.site_id): Site.model_validate(
                {column[0]: getattr(row, column[0]) for column in row.cursor_description}
            )
            for row in rows
        }
        return [MatchedSite(m, sites[m.site_id]) for m in matches if m.site_id in sites]

    def decided_site_ids(self, alert_id: str, policy: Policy) -> set[int]:
        rows = (
            self._conn.cursor()
            .execute(_DECIDED_SQL, alert_id, policy.name, policy.questions_json)
            .fetchall()
        )
        return {int(row.site_id) for row in rows}

    def insert_decision(self, record: DecisionRecord) -> int | None:
        """Insert; returns the new id, or None if (alert, site, policy) already exists."""
        try:
            row = (
                self._conn.cursor()
                .execute(
                    _INSERT_SQL,
                    record.alert_id,
                    record.site_id,
                    record.policy_id,
                    record.action,
                    round(record.action_prob, 4),
                    round(record.impact_score, 3),
                    round(record.power_loss_prob, 4),
                    round(record.info_sufficient_prob, 4),
                    record.status,
                    record.latency_ms,
                    record.input_tokens,
                    record.request_json,
                    record.response_json,
                )
                .fetchone()
            )
            self._conn.commit()
        except pyodbc.IntegrityError as error:
            self._conn.rollback()
            if any(code in str(error) for code in _DUPLICATE_KEY_ERRORS):
                return None
            raise
        return int(row[0])


# --------------------------------------------------------------------------- pipeline


class Decider(Protocol):
    async def decide(
        self,
        state: str | Mapping[str, Any],
        questions: Mapping[str, Question | Mapping[str, Any]],
        assets: Mapping[str, Mapping[str, str]] | None = None,
        *,
        policy: str | None = None,
    ) -> DecisionResult: ...


@dataclass(frozen=True, slots=True)
class SiteDecision:
    decision_id: int | None
    """None when a concurrent run inserted the same (alert, site, policy) first."""
    site_id: int
    site_code: str
    action: str
    action_prob: float
    impact_score: float
    status: Status
    reason: str


@dataclass(slots=True)
class AlertOutcome:
    alert_id: str
    matches: list[SiteMatch] = field(default_factory=list)
    decisions: list[SiteDecision] = field(default_factory=list)
    already_decided: int = 0
    failures: dict[str, str] = field(default_factory=dict)
    """site_code -> error; not persisted, so the next run retries them."""
    skipped_reason: str | None = None


class SiteImpactPipeline:
    def __init__(
        self,
        store: DecisionStore,
        decider: Decider,
        *,
        crews_available: int = 2,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._decider = decider
        self._crews_available = crews_available
        self._now = now

    async def ingest(self, alert: Alert) -> AlertOutcome:
        """Upsert a new or updated alert, then decide every matched site not yet decided."""
        await asyncio.to_thread(self._store.upsert_alert, alert)
        return await self.decide_alert(alert)

    async def decide_alert(self, alert: Alert) -> AlertOutcome:
        now = self._now()
        outcome = AlertOutcome(alert.alert_id)
        matched = await asyncio.to_thread(self._store.matched_sites, alert.alert_id)
        outcome.matches = [m.match for m in matched]
        outcome.skipped_reason = _skip_reason(alert, now)
        if outcome.skipped_reason or not matched:
            return outcome

        policy = await asyncio.to_thread(self._store.active_policy, POLICY_NAME)
        done = await asyncio.to_thread(self._store.decided_site_ids, alert.alert_id, policy)
        todo = [m for m in matched if m.site.site_id not in done]
        outcome.already_decided = len(matched) - len(todo)

        results = await asyncio.gather(
            *(self._decide_site(alert, m, policy, now) for m in todo), return_exceptions=True
        )
        for item, result in zip(todo, results, strict=True):
            if isinstance(result, DecisionAPIError):
                outcome.failures[item.site.site_code] = str(result)
                log.warning(
                    "decision failed for %s / %s: %s", alert.alert_id, item.site.site_code, result
                )
                continue
            if isinstance(result, BaseException):
                raise result
            record, decision = result
            decision_id = await asyncio.to_thread(self._store.insert_decision, record)
            outcome.decisions.append(replace(decision, decision_id=decision_id))
        return outcome

    async def _decide_site(
        self, alert: Alert, item: MatchedSite, policy: Policy, now: datetime
    ) -> tuple[DecisionRecord, SiteDecision]:
        site = item.site
        if site.site_id is None:
            raise PolicyError(f"site {site.site_code} has no site_id")
        # Every matched site is inside the warned area: the polygon or, for zone-only alerts (the
        # common NWS case), a listed county. Sending False for county matches told the model the
        # site was outside a warning that covers it.
        state = build_site_impact_state(
            alert,
            site,
            inside_warning_polygon=item.match.method in ("polygon", "same_code"),
            now=now,
            crews_available=self._crews_available,
        )
        with _tracer.start_as_current_span("site_impact.decide") as span:
            span.set_attribute("policy", policy.label)
            span.set_attribute("alert_id", alert.alert_id)
            span.set_attribute("site_code", site.site_code)
            result = await self._decider.decide(state, policy.questions, policy=policy.label)
            action = result.choice("action")
            info = result.noul("info_sufficient").probability
            gate = apply_threshold_policy(
                action=action.choice,
                action_prob=action.probability,
                info_sufficient_prob=info,
                auto_threshold=policy.auto_threshold,
            )
            span.set_attribute("action", action.choice)
            span.set_attribute("top_prob", action.probability)
            span.set_attribute("status", gate.status)
            span.set_attribute("status_reason", gate.reason)
            span.set_attribute("latency_ms", result.latency_ms)

        impact = result.score("impact").score
        record = DecisionRecord(
            alert_id=alert.alert_id,
            site_id=site.site_id,
            policy_id=policy.policy_id,
            action=action.choice,
            action_prob=action.probability,
            impact_score=impact,
            power_loss_prob=result.noul("power_loss").probability,
            info_sufficient_prob=info,
            status=gate.status,
            latency_ms=result.latency_ms,
            input_tokens=result.usage.input_tokens,
            request_json=json.dumps(result.request),
            response_json=json.dumps(result.raw),
        )
        decision = SiteDecision(
            None,
            site.site_id,
            site.site_code,
            action.choice,
            action.probability,
            impact,
            gate.status,
            gate.reason,
        )
        return record, decision


def _skip_reason(alert: Alert, now: datetime) -> str | None:
    if alert.status != "Actual":
        return f"status {alert.status}"
    if alert.message_type == "Cancel":
        return "cancelled"
    if alert.expires is not None and alert.expires <= now:
        return "expired"
    return None


# --------------------------------------------------------------------------- policy versions


_NEW_VERSION_SQL: Final = """
SET NOCOUNT ON;
DECLARE @name VARCHAR(50) = ?, @threshold DECIMAL(4,3) = ?;
DECLARE @questions NVARCHAR(MAX), @version INT;
SELECT TOP (1) @questions = questions_json
FROM dbo.decision_policies WITH (UPDLOCK, HOLDLOCK)
WHERE name = @name AND is_active = 1
ORDER BY version DESC;
IF @questions IS NULL
    THROW 50010, N'There is no active policy to version.', 1;
SELECT @version = MAX(version) + 1 FROM dbo.decision_policies WITH (UPDLOCK, HOLDLOCK)
WHERE name = @name;
UPDATE dbo.decision_policies SET is_active = 0 WHERE name = @name AND is_active = 1;
INSERT INTO dbo.decision_policies (name, version, questions_json, auto_threshold, is_active)
OUTPUT INSERTED.version
VALUES (@name, @version, @questions, @threshold, 1);
SET NOCOUNT OFF;
"""

_VERSIONS_SQL: Final = """
SELECT version, auto_threshold, is_active, created_utc
FROM dbo.decision_policies WHERE name = ? ORDER BY version DESC;
"""


@dataclass(frozen=True, slots=True)
class PolicyVersion:
    version: int
    auto_threshold: float
    is_active: bool
    created_utc: datetime


def create_policy_version(conn: pyodbc.Connection, name: str, auto_threshold: float) -> Policy:
    """New active version of ``name`` with the same questions and a new auto_threshold.

    New decisions are gated with it immediately; existing decisions keep their status, and
    because the questions are unchanged the pipeline does not re-call the model for them.
    """
    if not 0 < auto_threshold <= 1:
        raise PolicyError(f"auto_threshold {auto_threshold} not in (0, 1]")
    try:
        conn.cursor().execute(_NEW_VERSION_SQL, name, round(auto_threshold, 3)).fetchone()
        conn.commit()
    except pyodbc.Error:
        conn.rollback()
        raise
    return SqlDecisionStore(conn).active_policy(name)


def policy_versions(conn: pyodbc.Connection, name: str = POLICY_NAME) -> list[PolicyVersion]:
    rows = conn.cursor().execute(_VERSIONS_SQL, name).fetchall()
    return [
        PolicyVersion(int(r.version), float(r.auto_threshold), bool(r.is_active), r.created_utc)
        for r in rows
    ]


# --------------------------------------------------------------------------- threshold what-if


@dataclass(frozen=True, slots=True)
class GateInput:
    action: str
    action_prob: float
    info_sufficient_prob: float
    status: str
    override_action: str | None


@dataclass(frozen=True, slots=True)
class ThresholdPreview:
    threshold: float
    total: int
    automated: int
    """Decisions the threshold table would send to AUTO at this threshold."""
    automated_confirmed: int
    """...of which a human later approved the model's action."""
    automated_corrected: int
    """...of which a human overrode the model's action (known automation errors)."""

    @property
    def automation_rate(self) -> float:
        return self.automated / self.total if self.total else 0.0


def threshold_preview(rows: Sequence[GateInput], threshold: float) -> ThresholdPreview:
    """Re-apply the §2.7 threshold table to stored decisions at a hypothetical threshold."""
    automated = [
        row
        for row in rows
        if apply_threshold_policy(
            action=row.action,
            action_prob=row.action_prob,
            info_sufficient_prob=row.info_sufficient_prob,
            auto_threshold=threshold,
        ).status
        == "AUTO"
    ]
    return ThresholdPreview(
        threshold=threshold,
        total=len(rows),
        automated=len(automated),
        automated_confirmed=sum(1 for row in automated if row.status == "APPROVED"),
        automated_corrected=sum(
            1
            for row in automated
            if row.status == "OVERRIDDEN" and row.override_action not in (None, row.action)
        ),
    )


_GATE_INPUTS_SQL: Final = """
SELECT d.action, d.action_prob, d.info_sufficient_prob, d.status, d.override_action
FROM dbo.decisions AS d
JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
WHERE p.name = 'site_impact' AND d.action IS NOT NULL
  AND d.action_prob IS NOT NULL AND d.info_sufficient_prob IS NOT NULL;
"""


def load_gate_inputs(conn: pyodbc.Connection) -> list[GateInput]:
    rows = conn.cursor().execute(_GATE_INPUTS_SQL).fetchall()
    return [
        GateInput(
            str(r.action),
            float(r.action_prob),
            float(r.info_sufficient_prob),
            str(r.status),
            r.override_action,
        )
        for r in rows
    ]
