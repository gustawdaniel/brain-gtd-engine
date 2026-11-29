"""Testy tworzenia zadania w ClickUp (src/clickup.py).

Najważniejsze: **przypisanie do osoby nie może być zaszyte w kodzie**. Ten sam
obraz jedzie do każdego klienta, więc `assignees` może się pojawić wyłącznie
wtedy, gdy instalacja podała własne `CLICKUP_ASSIGNEE_ID`.
"""

import asyncio

import pytest

from src import clickup as clickup_module


class _FakeResponse:
    status_code = 200
    text = ""

    def json(self):
        return {"id": "task-1", "url": "https://app.clickup.com/t/task-1"}

    def raise_for_status(self):
        return None


class _FakeClient:
    last_payload = None

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        _FakeClient.last_payload = json
        return _FakeResponse()


@pytest.fixture(autouse=True)
def fake_transport(monkeypatch):
    monkeypatch.setattr(clickup_module.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(clickup_module, "CLICKUP_API_TOKEN", "pk_test_token_123456")
    monkeypatch.setattr(clickup_module, "resolve_list_id", lambda key: "1500770000001516")
    _FakeClient.last_payload = None


def test_no_assignee_when_installation_did_not_configure_one(monkeypatch):
    """Nowa instalacja nie zna nikogo w swoim workspace — nie wolno nikogo przypisywać."""
    monkeypatch.setattr(clickup_module, "CLICKUP_ASSIGNEE_ID", "")
    result = asyncio.run(clickup_module.create_clickup_task("Test", "opis"))
    assert result["status"] == "created"
    assert "assignees" not in _FakeClient.last_payload


def test_assignee_comes_from_configuration(monkeypatch):
    """Instalacja, która chce przypisywać, podaje swoje ID w konfiguracji."""
    monkeypatch.setattr(clickup_module, "CLICKUP_ASSIGNEE_ID", "2437459")
    asyncio.run(clickup_module.create_clickup_task("Test", "opis"))
    assert _FakeClient.last_payload["assignees"] == ["2437459"]


def test_assign_to_owner_false_skips_assignment(monkeypatch):
    """Można też wyłączyć przypisanie per wywołanie (np. zadania dla agenta)."""
    monkeypatch.setattr(clickup_module, "CLICKUP_ASSIGNEE_ID", "2437459")
    asyncio.run(clickup_module.create_clickup_task("Test", "opis", assign_to_owner=False))
    assert "assignees" not in _FakeClient.last_payload


def test_missing_list_id_fails_loudly(monkeypatch):
    """Brak ID listy = jawne 'error', nigdy ciche 'created' donikąd."""
    monkeypatch.setattr(clickup_module, "resolve_list_id", lambda key: None)
    result = asyncio.run(clickup_module.create_clickup_task("Test", "opis", list_key="nie-ma"))
    assert result == {"status": "error", "reason": "no_list_id", "list_key": "nie-ma"}


def test_start_datetime_respects_installation_timezone():
    """start_datetime bez offsetu (z routera) musi zostać zinterpretowany w strefie instalacji."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from src.config import TZ

    # 10:00 w strefie TZ (np. Europe/Warsaw)
    asyncio.run(clickup_module.create_clickup_task(
        "Spotkanie", "opis", start_datetime="2026-12-04T10:00:00"
    ))
    payload = _FakeClient.last_payload
    assert payload is not None
    assert payload.get("start_date_time") is True
    expected_ms = int(datetime(2026, 12, 4, 10, 0, tzinfo=TZ).timestamp() * 1000)
    assert payload.get("start_date") == expected_ms

