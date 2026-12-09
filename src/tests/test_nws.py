import asyncio
from collections.abc import Coroutine
from typing import Any

import httpx
import pytest
import respx

from stormdesk.clients.nws import Alert, NWSClient, parse_alerts
from stormdesk.config import Settings

URL = "https://api.weather.gov/alerts/active"
UA = "(stormdesk-demo, ops@contoso.example)"


def feature(urn: str, geometry: object = None, **props: object) -> dict[str, object]:
    return {
        "id": f"https://api.weather.gov/alerts/{urn}",
        "type": "Feature",
        "geometry": geometry,
        "properties": {
            "id": urn,
            "event": "Flood Warning",
            "severity": "Severe",
            "sent": "2026-12-08T11:30:00-05:00",
            "expires": "2026-12-08T23:30:00-05:00",
            "status": "Actual",
            "messageType": "Update",
            "geocode": {"SAME": ["018071", "018093"], "UGC": ["INC071", "INC093"]},
            "areaDesc": "Jackson, IN; Lawrence, IN",
            **props,
        },
    }


POLYGON = {
    "type": "Polygon",
    "coordinates": [[[-85.83, 39.05], [-85.5, 39.05], [-85.5, 38.8], [-85.83, 39.05]]],
}
COLLECTION = {
    "type": "FeatureCollection",
    "features": [feature("urn:a", None), feature("urn:b", POLYGON)],
}


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


async def fetch(client: NWSClient) -> list[Alert]:
    async with client:
        return await client.active_alerts(["OH", "IN"])


@respx.mock
def test_active_alerts_sends_user_agent_and_parses_geojson() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json=COLLECTION))

    alerts = run(fetch(NWSClient(UA)))

    request = route.calls.last.request
    assert request.headers["User-Agent"] == UA
    assert request.headers["Accept"] == "application/geo+json"
    assert dict(request.url.params) == {"area": "OH,IN", "status": "actual"}
    zone_only, with_polygon = alerts
    assert zone_only.alert_id == "urn:a"
    assert zone_only.geometry is None
    assert not zone_only.has_polygon
    assert zone_only.same_codes == ("018071", "018093")
    assert zone_only.sent.utcoffset() is not None
    assert zone_only.message_type == "Update"
    assert zone_only.source == "live"
    assert with_polygon.geometry == POLYGON


@respx.mock
def test_server_errors_are_retried() -> None:
    route = respx.get(URL)
    route.side_effect = [httpx.Response(503), httpx.Response(200, json=COLLECTION)]

    alerts = run(fetch(NWSClient(UA, backoff_max_s=0)))

    assert route.call_count == 2
    assert len(alerts) == 2


def test_malformed_features_and_same_codes_are_skipped() -> None:
    collection = {
        "type": "FeatureCollection",
        "features": [
            feature("urn:ok", None, geocode={"SAME": ["39049", "039049"]}),
            feature("urn:no-event", None, event=None),
            {"type": "Feature", "geometry": None},
        ],
    }

    alerts = parse_alerts(collection)

    assert [a.alert_id for a in alerts] == ["urn:ok"]
    assert alerts[0].same_codes == ("039049",)


def test_user_agent_is_required() -> None:
    with pytest.raises(ValueError, match="User-Agent"):
        NWSClient(" ")
    with pytest.raises(ValueError, match="NWS_USER_AGENT"):
        NWSClient.from_settings(Settings(_env_file=None, nws_user_agent=None))
