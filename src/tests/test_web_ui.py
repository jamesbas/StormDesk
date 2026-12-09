import asyncio
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from stormdesk.config import Settings
from stormdesk.services.decisions import GateInput, threshold_preview
from stormdesk.services.photos import MAX_PHOTO_BYTES, PhotoError, detect_format
from stormdesk.web.app import create_app
from stormdesk.web.services import (
    AppServices,
    ReplayController,
    ReplayError,
    ReplayRequest,
    ReplayStatus,
    get_services,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
DISCLAIMER = "Demo only. Fictional sites. Official warnings come from the National Weather Service."


def client_without_azure() -> TestClient:
    app = create_app()
    settings = Settings(_env_file=None)
    from stormdesk.config import get_settings

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_services] = lambda: AppServices(settings)
    return TestClient(app)


def test_console_renders_without_a_build_step_or_azure() -> None:
    client = client_without_azure()

    page = client.get("/")

    assert page.status_code == 200
    assert DISCLAIMER in page.text
    for asset in ("htmx/htmx.min.js", "leaflet/leaflet.js", "leaflet/leaflet.css", "app.js"):
        assert f"/static/{asset}" in page.text
        assert client.get(f"/static/{asset}").status_code == 200
    assert 'hx-get="/ui/feed"' in page.text
    assert "FOUNDRY_ENDPOINT is not configured" in page.text


def test_unconfigured_sql_is_a_readable_panel_in_the_ui_and_503_in_the_api() -> None:
    client = client_without_azure()

    panel = client.get("/ui/feed")
    api = client.get("/api/map/sites")

    assert panel.status_code == 200
    assert "SQL_SERVER is not configured" in panel.text
    assert api.status_code == 503


def _gate(action: str, prob: float, status: str = "AUTO", override: str | None = None) -> GateInput:
    return GateInput(action, prob, 0.9, status, override)


def test_threshold_preview_reapplies_the_threshold_table() -> None:
    rows = [
        _gate("monitor", 0.97, "APPROVED"),
        _gate("monitor", 0.91, "OVERRIDDEN", "prestage_generator"),
        _gate("no_action", 0.86),
        _gate("dispatch_crew", 0.99, "REVIEW"),  # never automated
        _gate("monitor", 0.70, "REVIEW"),
    ]

    at_85, at_95 = threshold_preview(rows, 0.85), threshold_preview(rows, 0.95)

    assert (at_85.automated, at_85.automated_confirmed, at_85.automated_corrected) == (3, 1, 1)
    assert at_85.automation_rate == pytest.approx(0.6)
    assert (at_95.automated, at_95.automated_corrected) == (1, 0)  # fewer automated, fewer errors


def test_photo_format_comes_from_the_bytes() -> None:
    assert detect_format(PNG) == "png"
    assert detect_format(JPEG) == "jpeg"
    with pytest.raises(PhotoError, match="JPEG or PNG"):
        detect_format(b"GIF89a....")
    with pytest.raises(PhotoError, match="larger than"):
        detect_format(PNG + b"\x00" * MAX_PHOTO_BYTES)


def test_replay_controller_runs_one_replay_at_a_time_and_reports_outcomes() -> None:
    gate = asyncio.Event()

    async def runner(request: ReplayRequest, status: ReplayStatus) -> None:
        status.total = 3
        await gate.wait()
        if request.speed == 13:
            raise RuntimeError("boom")
        status.processed = 3

    async def scenario() -> list[str]:
        controller = ReplayController(runner)
        seen: list[str] = [controller.start(ReplayRequest(Path("a.json"), 10)).state]
        with pytest.raises(ReplayError, match="already running"):
            controller.start(ReplayRequest(Path("a.json"), 10))
        gate.set()
        await asyncio.sleep(0.01)
        seen.append(f"{controller.status.state} {controller.status.percent}%")

        gate.clear()
        controller.start(ReplayRequest(Path("a.json"), 10))
        await controller.stop()
        seen.append(controller.status.state)

        gate.set()
        controller.start(ReplayRequest(Path("a.json"), 13))
        await asyncio.sleep(0.01)
        seen.append(f"{controller.status.state}: {controller.status.error}")
        return seen

    assert asyncio.run(scenario()) == ["running", "finished 100%", "stopped", "failed: boom"]


def test_replay_start_endpoint_actually_runs_the_replay(tmp_path: Path) -> None:
    """Regression: the start endpoint ran in a worker thread with no event loop, so the replay
    task was never created and the console showed RUNNING 0/0 forever."""
    (tmp_path / "derecho.json").write_text("{}", encoding="utf-8")
    settings = Settings(
        _env_file=None, sql_server="sql.example", replay_file=tmp_path / "derecho.json"
    )
    services = AppServices(settings)
    services.decider = object()  # type: ignore[assignment]  # only checked for "configured"
    seen: list[ReplayRequest] = []

    async def runner(request: ReplayRequest, status: ReplayStatus) -> None:
        seen.append(request)
        status.total = status.processed = 2

    services.replay = ReplayController(runner)
    app = create_app()
    from stormdesk.config import get_settings

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_services] = lambda: services

    with TestClient(app) as client:
        response = client.post("/admin/replay/start", data={"file": "derecho.json", "speed": "10"})
        assert response.status_code == 200
        for _ in range(50):
            if services.replay.status.state != "running":
                break
            time.sleep(0.02)

    assert services.replay.status.state == "finished"
    assert (services.replay.status.processed, services.replay.status.total) == (2, 2)
    assert [(r.file.name, r.speed) for r in seen] == [("derecho.json", 10.0)]


def test_replay_start_outside_an_event_loop_fails_without_a_phantom_running_state() -> None:
    async def runner(request: ReplayRequest, status: ReplayStatus) -> None:
        return None

    controller = ReplayController(runner)

    with pytest.raises(RuntimeError, match="no running event loop"):
        controller.start(ReplayRequest(Path("a.json"), 10))

    assert controller.status.state == "idle"
