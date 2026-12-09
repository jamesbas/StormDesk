"""GPT-6.2 Sol briefings, verified by Decision 1.1 (docs/SPEC.md §2.3, §2.7, §2.8).

*Decision 1.1 decides, GPT-6.2 Sol explains, Decision 1.1 verifies.*

1. **Trigger (cost guard).** Brief an alert only if a matched site has
   ``impact_score >= BRIEFING_IMPACT_THRESHOLD`` (1.5) or a human asks. Every evaluation is
   recorded in ``dbo.briefing_triggers``; untriggered rows are the "LLM calls avoided".
2. **Generate** noc_briefing / customer_notice / onair_crawl in one strict-JSON Responses call.
3. **Verify** each text with the ``briefing_grounded`` policy (one Decision call per kind,
   concurrently). A kind passes when ``grounded >= `` the policy row's ``auto_threshold`` (0.80)
   and it meets the prompt's format limits (words/characters, no site codes in public text).
4. **Regenerate once** if any kind failed. Decision 1.1 returns no rationale, so the feedback names
   the failed kinds, the check, and its probability. Failed kinds are re-verified; any still failing
   are FLAGGED for human review.

Every generated text is stored in ``dbo.briefings`` (attempt 1 and 2). The LLM call's latency and
tokens are stored on the first row of that call only, so ``v_economics`` counts each call once.
Each verification is a ``dbo.decisions`` row (policy briefing_grounded, site_id NULL; AUTO =
passed, REVIEW = failed).

Project rule: GPT-6.2 Sol is called only from this module and services/care.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import resources
from typing import Any, Final, Literal, Protocol

import openai
import pyodbc
from opentelemetry import trace
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from stormdesk.clients.decision import DecisionAPIError
from stormdesk.clients.llm import LLMError, LLMResult
from stormdesk.services.decisions import (
    AlertOutcome,
    Decider,
    Policy,
    SqlDecisionStore,
)
from stormdesk.sites import EASTERN

log = logging.getLogger(__name__)
_tracer = trace.get_tracer(__name__)

GROUNDING_POLICY: Final = "briefing_grounded"
SCHEMA_NAME: Final = "stormdesk_briefing"
MAX_SITES_IN_PROMPT: Final = 25
Kind = Literal["noc_briefing", "customer_notice", "onair_crawl"]
KINDS: Final[tuple[Kind, ...]] = ("noc_briefing", "customer_notice", "onair_crawl")

BRIEFING_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "noc_briefing": {"type": "string", "description": "Markdown, at most 180 words."},
        "customer_notice": {"type": "string", "description": "Plain language, at most 70 words."},
        "onair_crawl": {"type": "string", "description": "At most 200 characters."},
    },
    "required": list(KINDS),
    "additionalProperties": False,
}


class BriefingDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    noc_briefing: str = Field(min_length=1)
    customer_notice: str = Field(min_length=1)
    onair_crawl: str = Field(min_length=1)


def load_system_prompt() -> str:
    """The §2.8 system prompt (src/stormdesk/prompts/briefing_system.md)."""
    return resources.files("stormdesk.prompts").joinpath("briefing_system.md").read_text("utf-8")


# --------------------------------------------------------------------------- deterministic checks

_WORD_LIMITS: Final = {"noc_briefing": 180, "customer_notice": 70}
_CHAR_LIMITS: Final = {"onair_crawl": 200}
_PUBLIC_KINDS: Final = frozenset({"customer_notice", "onair_crawl"})
_SITE_CODE: Final = re.compile(r"\bCW-[A-Z]{2}-\d{4}\b")


def format_problems(kind: str, text: str) -> list[str]:
    """Limits stated in the system prompt, checked without a model call."""
    problems = []
    if (limit := _WORD_LIMITS.get(kind)) and (words := len(text.split())) > limit:
        problems.append(f"{kind} has {words} words; the limit is {limit}")
    if (limit := _CHAR_LIMITS.get(kind)) and len(text) > limit:
        problems.append(f"{kind} has {len(text)} characters; the limit is {limit}")
    if kind in _PUBLIC_KINDS and _SITE_CODE.search(text):
        problems.append(f"{kind} contains internal site codes; remove them")
    return problems


# --------------------------------------------------------------------------- trigger

TriggerReason = Literal["manual", "impact_threshold", "below_threshold", "no_decisions"]


@dataclass(frozen=True, slots=True)
class Trigger:
    triggered: bool
    reason: TriggerReason
    max_impact: float | None


def evaluate_trigger(max_impact: float | None, threshold: float, *, manual: bool) -> Trigger:
    """SPEC §2.8 cost guard: LLM only if some site's impact_score >= threshold, or on request."""
    if manual:
        return Trigger(True, "manual", max_impact)
    if max_impact is None:
        return Trigger(False, "no_decisions", None)
    if max_impact >= threshold:
        return Trigger(True, "impact_threshold", max_impact)
    return Trigger(False, "below_threshold", max_impact)


# --------------------------------------------------------------------------- records


@dataclass(frozen=True, slots=True)
class BriefingContext:
    alert_id: str
    alert: dict[str, Any]
    """ALERT facts given to the LLM (and to the verifier as source_alert)."""
    sites: list[dict[str, Any]]
    """SITES given to the LLM (and to the verifier as site_summary), highest impact first."""
    max_impact: float | None


@dataclass(frozen=True, slots=True)
class BriefingRecord:
    alert_id: str
    kind: Kind
    content_md: str
    grounded_prob: float | None
    attempt: int
    status: Literal["PUBLISHED", "FLAGGED"]
    llm_latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None


@dataclass(frozen=True, slots=True)
class VerificationRecord:
    alert_id: str
    policy_id: int
    status: Literal["AUTO", "REVIEW"]
    latency_ms: int
    input_tokens: int | None
    request_json: str
    response_json: str


@dataclass(frozen=True, slots=True)
class Verification:
    kind: Kind
    text: str
    grounded_prob: float | None
    problems: tuple[str, ...]
    passed: bool
    error: str | None = None
    """Set when the verifier itself failed; rewriting cannot fix that, so no regeneration."""
    record: VerificationRecord | None = None

    @property
    def retryable(self) -> bool:
        return not self.passed and self.error is None


@dataclass(slots=True)
class BriefingOutcome:
    alert_id: str
    trigger: Trigger
    briefings: list[BriefingRecord] = field(default_factory=list)
    verifications: list[Verification] = field(default_factory=list)
    llm_calls: int = 0
    skipped_reason: str | None = None

    @property
    def final(self) -> dict[str, BriefingRecord]:
        """Latest attempt per kind."""
        latest: dict[str, BriefingRecord] = {}
        for record in self.briefings:
            latest[record.kind] = record
        return latest


def briefing_input(ctx: BriefingContext) -> str:
    return (
        f"ALERT:\n{json.dumps(ctx.alert, indent=2, ensure_ascii=False)}\n\n"
        f"SITES:\n{json.dumps(ctx.sites, indent=2, ensure_ascii=False)}"
    )


def feedback_message(failed: Sequence[Verification], grounded_threshold: float) -> str:
    """Regeneration feedback. Decision 1.1 gives no rationale: report checks and probabilities."""
    lines = [
        "An automated check rejected part of your previous answer. Return all three fields "
        "again, rewriting only the fields listed below."
    ]
    for check in failed:
        if check.grounded_prob is not None and check.grounded_prob < grounded_threshold:
            lines.append(
                f"- {check.kind}: the probability that every factual claim is supported by ALERT "
                f"or SITES was {check.grounded_prob:.2f} (needs {grounded_threshold:.2f}). Remove "
                "or correct any wind speed, hail size, time, place, count, damage, or outage claim "
                "that ALERT or SITES does not state, and any statement that something is unknown "
                "or unreported; leave missing details out instead."
            )
        lines.extend(f"- {problem}" for problem in check.problems)
    return "\n".join(lines)


# --------------------------------------------------------------------------- service


class BriefingStore(Protocol):
    def briefing_context(self, alert_id: str) -> BriefingContext | None: ...
    def active_policy(self, name: str) -> Policy: ...
    def has_briefings(self, alert_id: str) -> bool: ...
    def record_trigger(self, alert_id: str, trigger: Trigger) -> None: ...
    def save(
        self, briefings: Sequence[BriefingRecord], verifications: Sequence[VerificationRecord]
    ) -> None: ...


class JsonLLM(Protocol):
    async def generate_json(
        self,
        *,
        instructions: str,
        input: str | Sequence[Mapping[str, Any]],
        schema_name: str,
        schema: Mapping[str, Any],
    ) -> LLMResult: ...


class BriefingService:
    def __init__(
        self,
        store: BriefingStore,
        llm: JsonLLM,
        decider: Decider,
        *,
        impact_threshold: float,
        system_prompt: str | None = None,
    ) -> None:
        self._store = store
        self._llm = llm
        self._decider = decider
        self._threshold = impact_threshold
        self._prompt = system_prompt or load_system_prompt()

    async def maybe_brief(self, alert_id: str) -> BriefingOutcome:
        """Automatic path: apply the cost guard; brief once per alert."""
        return await self._run(alert_id, manual=False)

    async def brief(self, alert_id: str) -> BriefingOutcome:
        """Human "Generate briefing" click: always generates a fresh set."""
        return await self._run(alert_id, manual=True)

    async def _run(self, alert_id: str, *, manual: bool) -> BriefingOutcome:
        ctx = await asyncio.to_thread(self._store.briefing_context, alert_id)
        if ctx is None:
            raise LookupError(f"alert {alert_id} not found")
        trigger = evaluate_trigger(ctx.max_impact, self._threshold, manual=manual)
        await asyncio.to_thread(self._store.record_trigger, alert_id, trigger)
        outcome = BriefingOutcome(alert_id, trigger)
        if not trigger.triggered:
            outcome.skipped_reason = trigger.reason
            return outcome
        if not manual and await asyncio.to_thread(self._store.has_briefings, alert_id):
            outcome.skipped_reason = "already_briefed"
            return outcome

        with _tracer.start_as_current_span("briefing.generate") as span:
            span.set_attribute("alert_id", alert_id)
            span.set_attribute("trigger", trigger.reason)
            policy = await asyncio.to_thread(self._store.active_policy, GROUNDING_POLICY)
            await self._generate_and_verify(ctx, policy, outcome)
            span.set_attribute("llm_calls", outcome.llm_calls)
            for kind, record in outcome.final.items():
                span.set_attribute(f"status.{kind}", record.status)
        await asyncio.to_thread(
            self._store.save,
            outcome.briefings,
            [v.record for v in outcome.verifications if v.record is not None],
        )
        return outcome

    async def _generate_and_verify(
        self, ctx: BriefingContext, policy: Policy, outcome: BriefingOutcome
    ) -> None:
        messages: list[dict[str, str]] = [{"role": "user", "content": briefing_input(ctx)}]
        draft, llm = await self._draft(messages)
        outcome.llm_calls += 1
        checks = await self._verify_all(ctx, policy, draft, KINDS)
        outcome.verifications.extend(checks)
        outcome.briefings.extend(_records(ctx.alert_id, checks, 1, llm))

        retry = [check for check in checks if check.retryable]
        if not retry:
            return
        messages += [
            {"role": "assistant", "content": draft.model_dump_json()},
            {"role": "user", "content": feedback_message(retry, policy.auto_threshold)},
        ]
        redraft, llm2 = await self._draft(messages)
        outcome.llm_calls += 1
        rechecks = await self._verify_all(ctx, policy, redraft, [c.kind for c in retry])
        outcome.verifications.extend(rechecks)
        outcome.briefings.extend(_records(ctx.alert_id, rechecks, 2, llm2))

    async def _draft(
        self, messages: Sequence[Mapping[str, str]]
    ) -> tuple[BriefingDraft, LLMResult]:
        result = await self._llm.generate_json(
            instructions=self._prompt,
            input=messages,
            schema_name=SCHEMA_NAME,
            schema=BRIEFING_SCHEMA,
        )
        try:
            return BriefingDraft.model_validate(result.data), result
        except ValidationError as error:
            raise LLMError(
                f"briefing does not match the schema: {error}", raw=result.raw
            ) from error

    async def _verify_all(
        self, ctx: BriefingContext, policy: Policy, draft: BriefingDraft, kinds: Sequence[Kind]
    ) -> list[Verification]:
        return list(
            await asyncio.gather(
                *(self.verify(ctx, policy, kind, getattr(draft, kind)) for kind in kinds)
            )
        )

    async def verify(
        self, ctx: BriefingContext, policy: Policy, kind: Kind, text: str
    ) -> Verification:
        """One briefing_grounded check (plus the format checks) for one text."""
        problems = tuple(format_problems(kind, text))
        state = {"source_alert": ctx.alert, "site_summary": ctx.sites, "generated_briefing": text}
        try:
            result = await self._decider.decide(
                state, policy.questions, policy=f"{policy.label}:{kind}"
            )
        except DecisionAPIError as error:
            log.warning("grounding check unavailable for %s/%s: %s", ctx.alert_id, kind, error)
            return Verification(kind, text, None, problems, False, error=str(error))
        grounded = result.noul("grounded").probability
        passed = grounded >= policy.auto_threshold and not problems
        record = VerificationRecord(
            alert_id=ctx.alert_id,
            policy_id=policy.policy_id,
            status="AUTO" if passed else "REVIEW",
            latency_ms=result.latency_ms,
            input_tokens=result.usage.input_tokens,
            request_json=json.dumps(result.request),
            response_json=json.dumps(result.raw),
        )
        return Verification(kind, text, grounded, problems, passed, record=record)


def _records(
    alert_id: str, checks: Sequence[Verification], attempt: int, llm: LLMResult
) -> list[BriefingRecord]:
    return [
        BriefingRecord(
            alert_id=alert_id,
            kind=check.kind,
            content_md=check.text,
            grounded_prob=check.grounded_prob,
            attempt=attempt,
            status="PUBLISHED" if check.passed else "FLAGGED",
            llm_latency_ms=llm.latency_ms if index == 0 else None,
            input_tokens=llm.input_tokens if index == 0 else None,
            output_tokens=llm.output_tokens if index == 0 else None,
        )
        for index, check in enumerate(checks)
    ]


async def brief_after_decisions(
    service: BriefingService | None, outcome: AlertOutcome
) -> BriefingOutcome | None:
    """Ingest/replay hook: evaluate the trigger when an alert got new decisions this run.

    LLM failures are logged and swallowed; the trigger stays recorded without briefings, so the
    next run (or a human click) can retry.
    """
    if service is None or outcome.skipped_reason or not outcome.decisions:
        return None
    try:
        result = await service.maybe_brief(outcome.alert_id)
    except (LLMError, openai.OpenAIError) as error:
        log.error("briefing failed for %s: %s", outcome.alert_id, error)
        return None
    if result.briefings:
        log.info(
            "    briefing (%s): %s, %d LLM call(s)",
            result.trigger.reason,
            {kind: r.status for kind, r in result.final.items()},
            result.llm_calls,
        )
    return result


# --------------------------------------------------------------------------- SQL store

_ALERT_SQL: Final = """
SELECT event, severity, certainty, urgency, headline, description, instruction, area_desc,
       effective_utc, expires_utc, JSON_VALUE(raw_json, '$.properties.senderName') AS sender_name
FROM dbo.alerts WHERE alert_id = ?;
"""

_SITES_SQL: Final = """
WITH latest AS (
    SELECT d.site_id, COALESCE(d.override_action, d.action) AS decided_action, d.status,
           d.impact_score, d.power_loss_prob,
           ROW_NUMBER() OVER (PARTITION BY d.site_id ORDER BY d.created_utc DESC, d.decision_id DESC) AS rn
    FROM dbo.decisions AS d
    JOIN dbo.decision_policies AS p ON p.policy_id = d.policy_id
    WHERE d.alert_id = ? AND p.name = 'site_impact' AND d.site_id IS NOT NULL
)
SELECT TOP (?) s.site_code, s.name, s.site_type, s.state_code, s.backup_power,
       s.customers_served, s.criticality, l.decided_action, l.status, l.impact_score,
       l.power_loss_prob, MAX(l.impact_score) OVER () AS max_impact, COUNT(*) OVER () AS total
FROM latest AS l
JOIN dbo.sites AS s ON s.site_id = l.site_id
WHERE l.rn = 1
ORDER BY l.impact_score DESC, s.site_code;
"""  # noqa: E501

_TRIGGER_SQL: Final = """
MERGE dbo.briefing_triggers AS t
USING (SELECT ? AS alert_id, ? AS triggered, ? AS reason, ? AS max_impact_score) AS s
ON t.alert_id = s.alert_id
WHEN MATCHED AND t.triggered = 0 THEN UPDATE SET
    triggered = s.triggered, reason = s.reason, max_impact_score = s.max_impact_score,
    updated_utc = SYSUTCDATETIME()
WHEN NOT MATCHED THEN INSERT (alert_id, triggered, reason, max_impact_score)
    VALUES (s.alert_id, s.triggered, s.reason, s.max_impact_score);
"""

_INSERT_BRIEFING_SQL: Final = """
INSERT INTO dbo.briefings
    (alert_id, kind, content_md, grounded_prob, attempt, status, llm_latency_ms, input_tokens,
     output_tokens)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

_INSERT_VERIFICATION_SQL: Final = """
INSERT INTO dbo.decisions
    (alert_id, site_id, policy_id, action, status, latency_ms, input_tokens, request_json,
     response_json)
VALUES (?, NULL, ?, NULL, ?, ?, ?, ?, ?);
"""

_DECISION_STATUS_TEXT: Final = {
    "AUTO": "automatic",
    "REVIEW": "pending human review",
    "APPROVED": "approved by NOC",
    "OVERRIDDEN": "set by NOC",
}


def _local(value: datetime | None) -> str | None:
    if value is None:
        return None
    local = value.replace(tzinfo=UTC).astimezone(EASTERN)
    return f"{local:%a %b} {local.day} {local:%I:%M %p %Z}".replace(" 0", " ")


class SqlBriefingStore:
    def __init__(self, conn: pyodbc.Connection) -> None:
        self._conn = conn
        self._decisions = SqlDecisionStore(conn)

    def active_policy(self, name: str) -> Policy:
        return self._decisions.active_policy(name)

    def briefing_context(self, alert_id: str) -> BriefingContext | None:
        cursor = self._conn.cursor()
        alert = cursor.execute(_ALERT_SQL, alert_id).fetchone()
        if alert is None:
            return None
        rows = cursor.execute(_SITES_SQL, alert_id, MAX_SITES_IN_PROMPT).fetchall()
        sites = [
            {
                "site_code": row.site_code,
                "name": row.name,
                "site_type": row.site_type,
                "state": row.state_code,
                "backup_power": row.backup_power,
                "customers_served": row.customers_served,
                "criticality": int(row.criticality),
                "decided_action": row.decided_action,
                "decision_status": _DECISION_STATUS_TEXT.get(row.status, row.status),
                "impact_score": round(float(row.impact_score), 2),
                "power_loss_probability": round(float(row.power_loss_prob), 2),
            }
            for row in rows
        ]
        facts = {
            "event": alert.event,
            "severity": alert.severity,
            "certainty": alert.certainty,
            "urgency": alert.urgency,
            "headline": alert.headline,
            "description": alert.description,
            "instruction": alert.instruction,
            "areas": alert.area_desc,
            "issued_by": alert.sender_name,
            "effective_local": _local(alert.effective_utc),
            "expires_local": _local(alert.expires_utc),
            "affected_sites_total": int(rows[0].total) if rows else 0,
        }
        max_impact = float(rows[0].max_impact) if rows else None
        return BriefingContext(alert_id, facts, sites, max_impact)

    def has_briefings(self, alert_id: str) -> bool:
        row = (
            self._conn.cursor()
            .execute("SELECT COUNT(*) FROM dbo.briefings WHERE alert_id = ?", alert_id)
            .fetchone()
        )
        return bool(row[0])

    def record_trigger(self, alert_id: str, trigger: Trigger) -> None:
        self._conn.cursor().execute(
            _TRIGGER_SQL,
            alert_id,
            trigger.triggered,
            trigger.reason,
            None if trigger.max_impact is None else round(trigger.max_impact, 3),
        )
        self._conn.commit()

    def save(
        self, briefings: Sequence[BriefingRecord], verifications: Sequence[VerificationRecord]
    ) -> None:
        cursor = self._conn.cursor()
        try:
            for b in briefings:
                cursor.execute(
                    _INSERT_BRIEFING_SQL,
                    b.alert_id,
                    b.kind,
                    b.content_md,
                    None if b.grounded_prob is None else round(b.grounded_prob, 4),
                    b.attempt,
                    b.status,
                    b.llm_latency_ms,
                    b.input_tokens,
                    b.output_tokens,
                )
            for v in verifications:
                cursor.execute(
                    _INSERT_VERIFICATION_SQL,
                    v.alert_id,
                    v.policy_id,
                    v.status,
                    v.latency_ms,
                    v.input_tokens,
                    v.request_json,
                    v.response_json,
                )
            self._conn.commit()
        except pyodbc.Error:
            self._conn.rollback()
            raise
