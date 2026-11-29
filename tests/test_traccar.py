"""Traccar Client sends GET with query params or POST with form body / JSON."""

import pytest
from fastapi.testclient import TestClient

from src import main


@pytest.fixture
def saved(monkeypatch):
    points = []
    monkeypatch.setattr(main, "API_TOKEN", "")
    monkeypatch.setattr(main, "save_location_point", lambda **kw: points.append(kw))
    return points


def test_traccar_form_body(saved):
    r = TestClient(main.app).post(
        "/api/v1/telemetry/traccar?id=jan&token=test-token",
        content="lat=52.23&lon=21.08&accuracy=15.0&batt=85&speed=1.2&timestamp=1794471513",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.json() == {"status": "ok"}
    assert len(saved) == 1
    p = saved[0]
    assert p["lat"] == 52.23 and p["lon"] == 21.08
    assert p["accuracy"] == 15.0
    assert p["battery"] == 0.85
    assert p["speed"] == 1.2
    assert p["moving"] is True
    assert p["raw_payload"]["source"] == "traccar"
    assert p["raw_payload"]["id"] == "jan"


def test_traccar_json_body(saved):
    r = TestClient(main.app).post(
        "/api/v1/telemetry/traccar?id=jan&token=test-token",
        json={"lat": 52.10, "lon": 21.00, "batt": 90, "speed": 0.5},
    )
    assert r.json() == {"status": "ok"}
    assert len(saved) == 1
    p = saved[0]
    assert p["lat"] == 52.10 and p["lon"] == 21.00
    assert p["battery"] == 0.90
    assert p["moving"] is False


def test_traccar_get_query(saved):
    r = TestClient(main.app).get(
        "/api/v1/telemetry/traccar?id=jan&token=test-token&lat=52.08&lon=22.45&speed=0"
    )
    assert r.json() == {"status": "ok"}
    assert len(saved) == 1
    assert saved[0]["lat"] == 52.08 and saved[0]["lon"] == 22.45
