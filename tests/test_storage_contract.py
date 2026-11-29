"""Kontrakt warstwy przechowywania: te same zachowania na SQLite i Postgresie.

To nie są testy implementacji — to zapis obietnic, na których opiera się reszta
silnika (inbox, telemetria, kolejka kalendarza). Refactor `storage/` (roadmap 2.7c)
wolno zrobić dopiero wtedy, gdy ten plik jest zielony na obu backendach: wtedy
wiadomo, że przeniesienie kodu nie zmieniło zachowania.
"""

import json

from src.db import (
    get_recent_inbox_items,
    save_inbox_item,
    save_telemetry_point,
    update_telemetry_quality,
)
from src.google_calendar import _mark_calendar_synced, _pending_calendar_items
from src.location import _recent_points, _telemetry_totals, detect_source, load_day_points


def _save_note(**overrides):
    params = {
        "raw_text": "kupić kabel USB-C",
        "item_type": "next_action",
        "project_slug": "brain",
        "title": "Kabel USB-C",
        "target": "inbox",
        "clickup_url": None,
        "markdown_path": None,
        "summary": "Zakup kabla do stacji.",
    }
    params.update(overrides)
    return save_inbox_item(**params)


def test_inbox_item_roundtrip(store):
    item_id = _save_note()

    assert isinstance(item_id, int)
    assert item_id > 0

    rows = get_recent_inbox_items(limit=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == item_id
    assert row["raw_text"] == "kupić kabel USB-C"
    assert row["title"] == "Kabel USB-C"
    assert row["item_type"] == "next_action"
    assert row["project_slug"] == "brain"
    # Kontrakt: `created_at` jest ISO stringiem na obu backendach (Postgres zwraca
    # timestamp, więc warstwa db musi go znormalizować, zanim zobaczy to UI).
    assert isinstance(row["created_at"], str)


def test_inbox_ordering_is_newest_first(store):
    first = _save_note(title="pierwszy")
    second = _save_note(title="drugi")

    rows = get_recent_inbox_items(limit=10)
    assert [r["id"] for r in rows] == [second, first]


def test_telemetry_point_roundtrip(store):
    point_id = save_telemetry_point(
        lat=52.2297,
        lon=21.0122,
        accuracy=12.0,
        battery=88.0,
        speed=1.5,
        moving=True,
        raw_payload={"source": "companion"},
        recorded_at="2026-11-11T09:30:00+01:00",
    )
    assert point_id > 0

    rows = _recent_points(10, "id, recorded_at, lat, lon, accuracy, raw_payload")
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == point_id
    assert abs(row["lat"] - 52.2297) < 1e-9
    assert abs(row["lon"] - 21.0122) < 1e-9
    assert row["recorded_at"].startswith("2026-11-11T09:30:00")
    # Kontrakt: `raw_payload` dochodzi jako tekst JSON na obu backendach
    # (Postgres trzyma JSONB, więc warstwa db go serializuje).
    assert isinstance(row["raw_payload"], str)
    assert json.loads(row["raw_payload"])["source"] == "companion"
    assert detect_source(row["raw_payload"]) == "Brain Companion"


def test_telemetry_totals_use_one_backend(store):
    save_telemetry_point(lat=1.0, lon=2.0, recorded_at="2026-11-11T08:00:00+01:00")
    save_telemetry_point(lat=3.0, lon=4.0, recorded_at="2026-11-10T23:00:00+01:00")

    today, total = _telemetry_totals("2026-11-11")
    assert today == 1
    assert total == 2


def test_telemetry_quality_update(store):
    point_id = save_telemetry_point(lat=1.0, lon=2.0, recorded_at="2026-11-11T08:00:00+01:00")

    update_telemetry_quality(
        [{"id": point_id, "status": "suspect", "reason": "skok współrzędnych", "speed_calc": 40.5}]
    )

    rows = _recent_points(5, "id, quality_status, reject_reason, speed_calc")
    assert rows[0]["quality_status"] == "suspect"
    assert rows[0]["reject_reason"] == "skok współrzędnych"
    assert abs(float(rows[0]["speed_calc"]) - 40.5) < 1e-6


def test_calendar_retry_reads_the_backend_that_wrote(store, sqlite_path):
    """Regresja: retry czytał SQLite, a `save_inbox_item` pisał do Postgresa.

    Efekt był cichy — zero wierszy do dokończenia, wydarzenie nigdy nie powstało.
    """
    item_id = _save_note(
        item_type="calendar",
        title="Wizyta u dentysty",
        start_datetime="2026-11-12T15:00:00",
        end_datetime="2026-11-12T16:00:00",
    )

    pending = _pending_calendar_items(sqlite_path)
    assert [p["id"] for p in pending] == [item_id]
    assert pending[0]["start_datetime"].startswith("2026-11-12T15:00:00")

    _mark_calendar_synced(sqlite_path, item_id, "gcal-123", "https://calendar.example/event/1")

    assert _pending_calendar_items(sqlite_path) == []


def test_day_points_see_labels_on_both_backends(store):
    """Mapa i dziennik czytają `load_day_points`: etykieta źródła nie może zależeć od backendu.

    Na Postgresie `raw_payload` wraca jako JSONB (dict), a `detect_source` oczekuje
    tekstu JSON — bez normalizacji każdy punkt był oznaczony jako „Google Takeout”.
    """
    save_telemetry_point(
        lat=52.2297,
        lon=21.0122,
        raw_payload={"source": "companion"},
        recorded_at="2026-11-11T09:30:00+01:00",
    )

    day = load_day_points("2026-11-11", persist_tags=False)
    assert day["raw_count"] == 1
    assert "Brain Companion" in day["sources"]
    assert "Google Takeout" not in day["sources"]
