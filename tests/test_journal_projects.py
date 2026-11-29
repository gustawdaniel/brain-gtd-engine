"""Rozpoznawanie projektów w dzienniku — dane instalacji, nie kod.

Sprawdzają, że generyczny obraz nic nie wie o cudzym warsztacie i że wiedza
wchodzi wyłącznie z pliku instalacji oraz z rejestru projektów.
"""

import json

import pytest

from src import journal_projects as jp
from src import projects as projects_module


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    default = tmp_path / "journal_projects.default.json"
    default.write_text(json.dumps({"version": 1, "repos": {}, "keywords": []}), encoding="utf-8")
    monkeypatch.setattr(jp, "DEFAULT_FILE", default)

    install = tmp_path / "journal_projects.json"
    monkeypatch.setenv("GTD_JOURNAL_PROJECTS_FILE", str(install))

    projects = tmp_path / "projects.yaml"
    projects.write_text("projects: {}\n", encoding="utf-8")
    monkeypatch.setattr(projects_module, "CONFIG_PATH", projects)

    jp.invalidate()
    yield install
    jp.invalidate()


def write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    jp.invalidate()


def test_fresh_install_knows_nothing():
    """Świeża instalacja nie rozpoznaje żadnego projektu — i to jest poprawne."""
    assert jp.repo_map() == {}
    assert jp.detect_keyword("ksef vat-7 deklaracja") is None
    assert jp.study_courses() == set()


def test_install_file_drives_detection(isolated):
    write(
        isolated,
        {
            "repos": {"brain": "brain", "csp": "studies/csp"},
            "study_courses": ["csp"],
            "keywords": [{"project": "invoice", "needles": ["ksef", "faktur"]}],
        },
    )
    assert jp.repo_map()["brain"] == "brain"
    assert jp.detect_keyword("wysłałem pit-11 do urzedu") is None
    assert jp.detect_keyword("ksef: nowa faktura") == "invoice"


def test_projects_registry_is_a_source(isolated):
    """Projekt dopisany w rejestrze działa od razu, bez duplikatu w pliku instalacji."""
    projects_module.CONFIG_PATH.write_text(
        "projects:\n"
        "  harbor:\n"
        "    name: Harbor\n"
        "    repos:\n"
        "      main: '~/pro/harbor'\n"
        "    aliases:\n"
        "      - 'port'\n"
        "      - 'kontenery'\n",
        encoding="utf-8",
    )
    jp.invalidate()
    assert jp.repo_map()["harbor"] == "harbor"
    assert jp.detect_keyword("opis portu w dokumentacji") == "harbor"


def test_broken_file_is_reported_not_swallowed(isolated, caplog):
    isolated.write_text("{ to nie jest json", encoding="utf-8")
    jp.invalidate()
    with caplog.at_level("ERROR"):
        assert jp.repo_map() == {}
    assert any("Nie mogę odczytać" in r.message for r in caplog.records)


def test_cache_invalidates_when_file_changes(isolated):
    write(isolated, {"repos": {"a": "projekt-a"}})
    assert jp.repo_map() == {"a": "projekt-a"}
    write(isolated, {"repos": {"b": "projekt-b"}})
    assert jp.repo_map() == {"b": "projekt-b"}


def test_install_file_wins_over_generic_registry(isolated):
    """Rejestr mówi `csp -> studies`, plik instalacji `csp -> studies/csp`.

    Wygrać musi szczegół: inaczej kurs wpada do zbiorczego projektu i dziennik
    traci rozdzielczość, którą miał przed przeniesieniem danych z kodu.
    """
    projects_module.CONFIG_PATH.write_text(
        "projects:\n"
        "  studies:\n"
        "    name: Studies\n"
        "    repos:\n"
        "      csp: '~/uni/csp'\n",
        encoding="utf-8",
    )
    write(isolated, {"repos": {"csp": "studies/csp"}})
    jp.invalidate()
    assert jp.repo_map()["csp"] == "studies/csp"
