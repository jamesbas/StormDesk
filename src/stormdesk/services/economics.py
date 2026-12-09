"""Economics panel: Decision vs. LLM calls, latency p50/p95, tokens, estimated cost (SPEC §2.2 #6).

Counts and tokens come from ``dbo.v_economics``; percentiles from ``dbo.v_latency``. Unit prices are
configuration (``DECISION_PRICE_PER_1M_INPUT``, ``LLM_PRICE_PER_1M_INPUT/OUTPUT``), never
hard-coded; an unset price shows as "not configured" rather than a guessed number.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

import pyodbc

from stormdesk.config import Settings

_ECONOMICS_SQL: Final = (
    "SELECT call_type, calls, avg_ms, in_tokens, out_tokens FROM dbo.v_economics;"
)
_LATENCY_SQL: Final = "SELECT call_type, p50_ms, p95_ms FROM dbo.v_latency;"


@dataclass(frozen=True, slots=True)
class CallStats:
    calls: int = 0
    avg_ms: float | None = None
    p50_ms: float | None = None
    p95_ms: float | None = None
    in_tokens: int = 0
    out_tokens: int = 0
    cost: float | None = None


@dataclass(frozen=True, slots=True)
class Economics:
    decision: CallStats
    llm: CallStats
    llm_avoided: int

    @property
    def total_cost(self) -> float | None:
        costs = [c for c in (self.decision.cost, self.llm.cost) if c is not None]
        return sum(costs) if costs else None


def cost(tokens: int, price_per_1m: float | None) -> float | None:
    return None if price_per_1m is None else tokens / 1_000_000 * price_per_1m


def load_economics(conn: pyodbc.Connection, settings: Settings) -> Economics:
    cursor = conn.cursor()
    totals = {r.call_type: r for r in cursor.execute(_ECONOMICS_SQL).fetchall()}
    latency = {r.call_type: r for r in cursor.execute(_LATENCY_SQL).fetchall()}

    def stats(call_type: str, price_in: float | None, price_out: float | None) -> CallStats:
        row, pct = totals.get(call_type), latency.get(call_type)
        if row is None:
            return CallStats()
        in_tokens, out_tokens = int(row.in_tokens or 0), int(row.out_tokens or 0)
        costs = [cost(in_tokens, price_in), cost(out_tokens, price_out) if out_tokens else 0.0]
        return CallStats(
            calls=int(row.calls),
            avg_ms=None if row.avg_ms is None else float(row.avg_ms),
            p50_ms=None if pct is None else float(pct.p50_ms),
            p95_ms=None if pct is None else float(pct.p95_ms),
            in_tokens=in_tokens,
            out_tokens=out_tokens,
            cost=None if any(c is None for c in costs) else sum(c for c in costs if c is not None),
        )

    avoided = totals.get("llm_avoided")
    return Economics(
        decision=stats("decision", settings.decision_price_per_1m_input, None),
        llm=stats("llm", settings.llm_price_per_1m_input, settings.llm_price_per_1m_output),
        llm_avoided=int(avoided.calls) if avoided else 0,
    )
