"""Wspólna izolacja dla testów warstwy przechowywania.

Każdy test kontraktu leci **dwa razy**: na SQLite i na Postgresie, z tymi samymi
asercjami. To jest siatka bezpieczeństwa pod przyszły refactor `storage/`:
dopóki oba backendy zachowują się identycznie, przenoszenie kodu nie zmienia
zachowania, a gdy się rozjadą — test mówi gdzie.

Izolacja jest twarda, bo `gtd-engine` trzyma prawdziwe dane w dwóch miejscach:

- SQLite: `SQLITE_DB_PATH` w `db.py` **i** osobna kopia `DB_PATH` w `location.py`
  (dwa moduły, ten sam plik) — oba podmieniamy na plik w `tmp_path`,
- Postgres: `TEST_DATABASE_URL` musi wskazywać bazę testową (nazwa z „test”),
  inaczej test krzyczy zamiast czyścić cudze tabele.
"""

import os
from urllib.parse import urlparse

import pytest

from src import db as db_module
from src import location as location_module

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "")


def _assert_test_database(url: str) -> None:
    name = urlparse(url).path.lstrip("/")
    if "test" not in name:
        raise RuntimeError(
            f"TEST_DATABASE_URL wskazuje bazę {name!r} bez 'test' w nazwie — "
            "testy czyszczą tabele, więc odmawiam pracy na czymkolwiek innym."
        )


def _truncate_postgres(url: str) -> None:
    import psycopg2

    with psycopg2.connect(url) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE inbox_items, location_telemetry RESTART IDENTITY;")
        conn.commit()


@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path, monkeypatch):
    """Backend pod testem: `sqlite` (zawsze) i `postgres` (gdy jest TEST_DATABASE_URL)."""
    backend = request.param

    # Zawsze odcinamy SQLite od prawdziwego pliku użytkownika — także w wariancie
    # postgresowym, bo `init_db()` zakłada tabele w obu backendach.
    sqlite_path = tmp_path / "gtd_inbox.db"
    monkeypatch.setattr(db_module, "SQLITE_DB_PATH", sqlite_path)
    monkeypatch.setattr(location_module, "DB_PATH", sqlite_path)

    if backend == "postgres":
        if not TEST_DATABASE_URL:
            pytest.skip("TEST_DATABASE_URL nie ustawiony — pomijam wariant Postgres")
        _assert_test_database(TEST_DATABASE_URL)
        monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
        db_module.init_db()
        _truncate_postgres(TEST_DATABASE_URL)
        yield backend
        _truncate_postgres(TEST_DATABASE_URL)
        return

    monkeypatch.delenv("DATABASE_URL", raising=False)
    db_module.init_db()
    yield backend


@pytest.fixture
def sqlite_path(store, tmp_path):
    """Ścieżka pliku SQLite użytego w teście (dla funkcji przyjmujących `db_path`)."""
    return tmp_path / "gtd_inbox.db"
