"""National Weather Service alerts client (api.weather.gov, GeoJSON); docs/SPEC.md §2.10.

Verified against the live API (2026-12-08): ``GET /alerts/active?area=..&status=actual`` returns a
FeatureCollection; each feature has ``properties.id`` (the URN used as alert_id),
``properties.geocode.SAME`` (6-digit county codes), and ``geometry`` that is usually ``null``
(zone-only alerts). Polygon rings are not reliably counter-clockwise; see services/matching.py.
NWS requires a contact ``User-Agent`` and does not publish rate limits: poll at most every 2 min.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from types import TracebackType
from typing import Any, Final, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_random_exponential,
)

from stormdesk.config import Settings

log = logging.getLogger(__name__)

NWS_BASE_URL: Final = "https://api.weather.gov"
_SAME_CODE = re.compile(r"^\d{6}$")
_POLYGON_TYPES: Final = frozenset({"Polygon", "MultiPolygon"})

AlertSource = Literal["live", "replay"]


class Alert(BaseModel):
    """One NWS alert (a GeoJSON feature), normalized for StormDesk."""

    model_config = ConfigDict(frozen=True)

    alert_id: str = Field(min_length=1, max_length=200)
    event: str = Field(min_length=1)
    severity: str | None = None
    certainty: str | None = None
    urgency: str | None = None
    headline: str | None = None
    description: str | None = None
    instruction: str | None = None
    area_desc: str | None = None
    same_codes: tuple[str, ...] = ()
    geometry: dict[str, Any] | None = None
    """GeoJSON Polygon/MultiPolygon in lon/lat, or None for zone-only alerts."""
    sent: datetime
    effective: datetime | None = None
    onset: datetime | None = None
    expires: datetime | None = None
    ends: datetime | None = None
    status: str = "Actual"
    message_type: str = "Alert"
    sender_name: str | None = None
    source: AlertSource = "live"
    raw: dict[str, Any]
    """The original GeoJSON feature (stored as alerts.raw_json)."""

    @property
    def has_polygon(self) -> bool:
        return self.geometry is not None

    @classmethod
    def from_feature(cls, feature: Mapping[str, Any], source: AlertSource = "live") -> Alert:
        props = feature.get("properties")
        if not isinstance(props, Mapping):
            raise ValueError("feature has no properties object")
        same = [str(code) for code in (props.get("geocode") or {}).get("SAME") or []]
        invalid = [code for code in same if not _SAME_CODE.match(code)]
        if invalid:
            log.warning("alert %s: ignoring malformed SAME codes %s", props.get("id"), invalid)
        geometry = feature.get("geometry")
        if geometry is not None and geometry.get("type") not in _POLYGON_TYPES:
            log.warning(
                "alert %s: unsupported geometry %s; matching by SAME code",
                props.get("id"),
                geometry.get("type"),
            )
            geometry = None
        return cls(
            alert_id=props.get("id"),
            event=props.get("event"),
            severity=props.get("severity"),
            certainty=props.get("certainty"),
            urgency=props.get("urgency"),
            headline=props.get("headline"),
            description=props.get("description"),
            instruction=props.get("instruction"),
            area_desc=props.get("areaDesc"),
            same_codes=tuple(code for code in same if _SAME_CODE.match(code)),
            geometry=geometry,
            sent=props.get("sent"),
            effective=props.get("effective"),
            onset=props.get("onset"),
            expires=props.get("expires"),
            ends=props.get("ends"),
            status=props.get("status") or "Actual",
            message_type=props.get("messageType") or "Alert",
            sender_name=props.get("senderName"),
            source=source,
            raw=dict(feature),
        )


def parse_alerts(collection: Mapping[str, Any], source: AlertSource = "live") -> list[Alert]:
    """Parse a FeatureCollection. Malformed features are logged and skipped, never half-loaded."""
    if collection.get("type") != "FeatureCollection" or not isinstance(
        collection.get("features"), list
    ):
        raise ValueError("expected a GeoJSON FeatureCollection with a 'features' array")
    alerts: list[Alert] = []
    for index, feature in enumerate(collection["features"]):
        try:
            alerts.append(Alert.from_feature(feature, source))
        except (ValidationError, ValueError, AttributeError) as error:
            log.warning("skipping malformed alert feature #%d: %s", index, error)
    return alerts


class NWSError(RuntimeError):
    pass


class _RetryableNWSError(NWSError):
    def __init__(self, message: str, retry_after_s: float | None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class NWSClient:
    """Async client for ``/alerts/active``; retries 429/5xx and honors ``Retry-After``."""

    def __init__(
        self,
        user_agent: str,
        *,
        base_url: str = NWS_BASE_URL,
        timeout_s: float = 30.0,
        max_attempts: int = 3,
        backoff_max_s: float = 20.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if not user_agent or not user_agent.strip():
            raise ValueError("NWS requires a User-Agent with contact info, e.g. (app, you@x.com)")
        self._base_url = base_url.rstrip("/")
        self._headers = {"User-Agent": user_agent, "Accept": "application/geo+json"}
        self._timeout = httpx.Timeout(timeout_s)
        self._max_attempts = max_attempts
        self._jitter = wait_random_exponential(multiplier=1, max=backoff_max_s)
        self._backoff_max_s = backoff_max_s
        self._http = http_client or httpx.AsyncClient(timeout=self._timeout)
        self._owns_http = http_client is None

    @classmethod
    def from_settings(cls, settings: Settings) -> NWSClient:
        if not settings.nws_user_agent:
            raise ValueError("NWS_USER_AGENT is not set (SPEC §2.10)")
        return cls(settings.nws_user_agent)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def active_alerts(self, areas: Sequence[str]) -> list[Alert]:
        """Active ``Actual`` alerts for state/marine area codes (e.g. ``["OH", "IN"]``)."""
        if not areas:
            raise ValueError("at least one area code is required")
        collection = await self._get_json(
            "/alerts/active", {"area": ",".join(areas), "status": "actual"}
        )
        return parse_alerts(collection, "live")

    async def active_alerts_raw(self, areas: Sequence[str]) -> dict[str, Any]:
        """The unmodified FeatureCollection (for replay capture)."""
        return await self._get_json("/alerts/active", {"area": ",".join(areas), "status": "actual"})

    async def _get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        response: httpx.Response | None = None
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=self._wait,
                retry=retry_if_exception(
                    lambda e: isinstance(e, _RetryableNWSError | httpx.TransportError)
                ),
                reraise=True,
            ):
                with attempt:
                    response = await self._http.get(
                        self._base_url + path,
                        params=dict(params),
                        headers=self._headers,
                        timeout=self._timeout,
                    )
                    _raise_for_status(response)
        except httpx.TransportError as error:
            raise NWSError(f"NWS request failed: {error!r}") from error
        if response is None:  # unreachable: AsyncRetrying either sets response or raises
            raise NWSError("NWS request produced no response")
        payload = response.json()
        if not isinstance(payload, dict):
            raise NWSError("NWS returned a non-object JSON document")
        return payload

    def _wait(self, state: RetryCallState) -> float:
        delay = float(self._jitter(state))
        error = state.outcome.exception() if state.outcome else None
        if isinstance(error, _RetryableNWSError) and error.retry_after_s is not None:
            delay = max(delay, min(error.retry_after_s, self._backoff_max_s * 3))
        return delay


def _raise_for_status(response: httpx.Response) -> None:
    status = response.status_code
    if status == httpx.codes.TOO_MANY_REQUESTS or status >= 500:
        retry_after = response.headers.get("retry-after")
        raise _RetryableNWSError(
            f"NWS returned HTTP {status}",
            float(retry_after) if retry_after and retry_after.isdigit() else None,
        )
    if not response.is_success:
        raise NWSError(f"NWS returned HTTP {status}: {response.text[:500]}")
