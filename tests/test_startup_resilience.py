"""Błędy z Bugsinka 2026-11-12: silnik wstał przed Postgresem; timeout ClickUp bez treści."""

import asyncio
import logging

import httpx
import psycopg2
import pytest

from src import db, scout_worker


def test_connect_pg_waits_for_database(monkeypatch):
    calls = []

    def fake_connect(*_a, **_kw):
        calls.append(1)
        if len(calls) < 3:
            raise psycopg2.OperationalError("connection refused")
        return "conn"

    monkeypatch.setattr(psycopg2, "connect", fake_connect)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    assert db.connect_pg_waiting(wait_s=60) == "conn"
    assert len(calls) == 3


def test_connect_pg_gives_up_after_deadline(monkeypatch):
    def refuse(*_a, **_kw):
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(psycopg2, "connect", refuse)
    with pytest.raises(psycopg2.OperationalError):
        db.connect_pg_waiting(wait_s=0)


def test_clickup_timeout_is_a_named_warning(monkeypatch, caplog):
    monkeypatch.setattr(scout_worker, "CLICKUP_API_TOKEN", "t")
    monkeypatch.setattr(scout_worker, "CLICKUP_WORKSPACE_ID", "1")

    def timeout(_request):
        raise httpx.ReadTimeout("")

    real = httpx.AsyncClient
    monkeypatch.setattr(scout_worker.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(timeout), **kw))
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(scout_worker.fetch_ai_actionable_tasks()) == []
    rec = [r for r in caplog.records if "ClickUp" in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING and "ReadTimeout" in rec[0].getMessage()
