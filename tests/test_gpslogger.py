"""GPSLogger wysyła POST z body formularza (domyślne) albo JSON — oba mają zapisać punkt."""

import pytest
from fastapi.testclient import TestClient

from src import main


@pytest.fixture
def saved(monkeypatch):
    points = []
    monkeypatch.setattr(main, "API_TOKEN", "")
    monkeypatch.setattr(main, "save_location_point", lambda **kw: points.append(kw))
    return points


def test_form_body(saved):
    r = TestClient(main.app).post(
        "/api/v1/telemetry/gpslogger",
        content="lat=52.23&lon=21.08&accuracy=12.5&battery=58&speed=0&time=2026-11-12T08:18:05Z",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.json() == {"status": "ok"}
    assert saved[0]["lat"] == 52.23 and saved[0]["lon"] == 21.08
    assert saved[0]["accuracy"] == 12.5 and saved[0]["battery"] == 0.58
    assert saved[0]["raw_payload"]["source"] == "gpslogger"


def test_json_body(saved):
    r = TestClient(main.app).post("/api/v1/telemetry/gpslogger", json={"lat": 1.5, "lon": 2.5})
    assert r.json() == {"status": "ok"}
    assert saved[0]["lat"] == 1.5


def test_get_query(saved):
    r = TestClient(main.app).get("/api/v1/telemetry/gpslogger?lat=1&lon=2&accuracy=3")
    assert r.json() == {"status": "ok"}
    assert saved[0]["accuracy"] == 3.0


def test_all_placeholder(saved):
    # %ALL w GPSLoggerze: krótkie nazwy pól i puste wartości dla brakujących danych.
    r = TestClient(main.app).post(
        "/api/v1/telemetry/gpslogger",
        content="lat=52.23&lon=21.08&sat=9&alt=134.8&acc=10.5&dir=&prov=gps&spd=1.5&timestamp=1794471513"
        "&time=2026-11-12T10:31:34.000Z&batt=43&ischarging=false&hdop=&profile=Default",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert r.json() == {"status": "ok"}
    p = saved[0]
    assert p["accuracy"] == 10.5 and p["speed"] == 1.5 and p["battery"] == 0.43 and p["moving"] is True
    assert p["recorded_at"] == "2026-11-12T10:31:34.000Z"
    assert p["raw_payload"]["sat"] == "9" and p["raw_payload"]["alt"] == "134.8"
