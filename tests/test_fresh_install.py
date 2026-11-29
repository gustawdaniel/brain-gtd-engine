"""Kontrakt świeżej instalacji: silnik nie wie nic i **głośno** tego nie ukrywa.

To jest test, którego brakowało: poprzednio „czy klient wystartuje" sprawdzał
człowiek ręcznie. Tu sprawdzamy maszyną, że z pustą konfiguracją silnik
(a) nie udaje, że znalazł listę, (b) nie tworzy zadania donikąd.
"""

import json

import pytest

from src import clickup as clickup_module
from src import clickup_lists as cl
from src import journal_projects as jp
from src import projects as projects_module


@pytest.fixture()
def fresh(tmp_path, monkeypatch):
    """Pusta instalacja: brak pliku list, brak rejestru projektów, pusta siatka domyślna."""
    default = tmp_path / "clickup_lists.default.json"
    default.write_text(json.dumps({"version": 1, "default": "inbox", "lists": {}}), encoding="utf-8")
    monkeypatch.setattr(cl, "DEFAULT_FILE", default)

    projects = tmp_path / "projects.yaml"
    monkeypatch.setattr(projects_module, "CONFIG_PATH", projects)

    monkeypatch.setenv("GTD_CLICKUP_LISTS_FILE", str(tmp_path / "nie-ma.json"))
    jp.invalidate()
    cl.invalidate()
    yield tmp_path
    cl.invalidate()
    jp.invalidate()


def test_no_lists_resolved_on_fresh_install(fresh):
    assert cl.prompt_choices() == []
    assert cl.resolve_id("inbox") is None
    assert cl.resolve_id(None) is None
    assert cl.default_key() == "inbox"


def test_task_creation_fails_loudly_instead_of_writing_nowhere(fresh, monkeypatch):
    monkeypatch.setattr(clickup_module, "CLICKUP_API_TOKEN", "pk_test_token_123456")
    result = clickup_module.resolve_list_id(None)
    assert result is None

    import asyncio

    out = asyncio.run(clickup_module.create_clickup_task("Notatka", "treść"))
    assert out["status"] == "error"
    assert out["reason"] == "no_list_id"


def test_engine_prompt_has_no_lists_but_boots(fresh):
    monkeypatch_prompt = __import__("src.router", fromlist=["get_router_system_prompt"])
    prompt = monkeypatch_prompt.get_router_system_prompt()
    assert "LISTY CLICKUP DO WYBORU" in prompt
    assert "rejestr jest pusty" in prompt
    # Enum list w schemacie JSON nie może zawierać cudzych nazw — przy pustym
    # rejestrze zostaje samo "default".
    schema_line = next(
        line for line in prompt.splitlines() if line.strip().startswith('"clickup_list_name"')
    )
    assert schema_line.strip() == '"clickup_list_name": "default",'
    for obca in ("ksiazki", "zakupy", "studia", "praca-dyplomowa"):
        assert obca not in prompt
