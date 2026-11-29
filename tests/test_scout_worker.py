"""Bugsink 2026-11-12: zadanie wracało co cykl (INSERT bez parametrów), DDG rzucało wyjątkami."""

import asyncio
import json

import pytest

from src import scout_agent, scout_worker


@pytest.fixture
def sqlite_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(scout_worker, "is_postgres", lambda: False)
    monkeypatch.setattr(scout_worker, "WORKER_DB_PATH", tmp_path / "worker.db")
    monkeypatch.setattr(scout_worker, "_attempted", set())
    scout_worker.init_worker_db()


def test_postgres_insert_passes_parameters(monkeypatch):
    executed = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): executed.append((sql, params))

    class Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return Cur()
        def commit(self): pass

    import psycopg2
    monkeypatch.setattr(scout_worker, "is_postgres", lambda: True)
    monkeypatch.setattr(psycopg2, "connect", lambda *_a, **_k: Conn())
    scout_worker.mark_task_processed("t1", "proj", "completed")
    assert executed and executed[0][1] == ("t1", "proj", "completed")


def test_task_is_reconnoitred_once(sqlite_worker, monkeypatch):
    runs, comments = [], []
    monkeypatch.setattr(scout_worker, "run_reconnaissance", lambda **kw: runs.append(kw) or {})

    async def noop(*_a, **_k): return None

    async def comment(task_id, text): comments.append(task_id)

    monkeypatch.setattr(scout_worker, "update_clickup_status", noop)
    monkeypatch.setattr(scout_worker, "add_clickup_comment", comment)
    task = {"id": "t1", "name": "Zbadaj X", "description": ""}
    for _ in range(3):
        asyncio.run(scout_worker.process_task(task))
    assert len(runs) == 1 and comments == ["t1"]


def test_failed_reconnaissance_is_not_retried_in_a_loop(sqlite_worker, monkeypatch):
    runs = []

    def boom(**kw):
        runs.append(kw)
        raise RuntimeError("model down")

    async def noop(*_a, **_k): return None

    monkeypatch.setattr(scout_worker, "run_reconnaissance", boom)
    monkeypatch.setattr(scout_worker, "update_clickup_status", noop)
    monkeypatch.setattr(scout_worker, "add_clickup_comment", noop)
    for _ in range(3):
        asyncio.run(scout_worker.process_task({"id": "t2", "name": "X"}))
    assert len(runs) == 1


def test_web_search_returns_message_instead_of_raising(monkeypatch):
    from agno.tools.duckduckgo import DuckDuckGoTools

    def no_results(self, query, max_results=5):
        raise Exception("No results found.")

    monkeypatch.setattr(DuckDuckGoTools, "web_search", no_results)
    tool = scout_agent.SafeWebSearch()
    assert "Brak wyników" in json.loads(tool.web_search("cokolwiek"))["note"]
    assert "Puste" in json.loads(tool.web_search("  "))["error"]
    assert not any(f.__name__ == "search_news" for f in tool.tools)
