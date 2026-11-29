"""Testy rejestru list ClickUp (src/clickup_lists.py).

Sprawdzają to, na czym łatwo się przewrócić: kolejność źródeł, aliasy,
niejednoznaczne nazwy, brak ID (głośna awaria), cache i zapis pliku instalacji.
Sieć jest zaślepiona — żaden test nie dotyka api.clickup.com.
"""

import asyncio
import json

import pytest

from src import clickup_lists as cl
from src import projects as projects_module

# Prawdziwa siatka domyślna z obrazu — potrzebna tylko w jednym teście.
REAL_DEFAULT = cl.DEFAULT_FILE


@pytest.fixture(autouse=True)
def minimal_default(tmp_path, monkeypatch):
    """Domyślna siatka z obrazu zaślepiona, żeby liczby w asercjach były przewidywalne."""
    path = tmp_path / "clickup_lists.default.json"
    path.write_text(json.dumps({"version": 1, "default": "inbox", "lists": {}}), encoding="utf-8")
    monkeypatch.setattr(cl, "DEFAULT_FILE", path)
    cl.invalidate()


@pytest.fixture(autouse=True)
def isolated_projects(tmp_path, monkeypatch):
    """Testy nie mogą zależeć od prawdziwego `config/projects.yaml` operatora."""
    config_path = tmp_path / "projects.yaml"
    config_path.write_text("projects: {}\n", encoding="utf-8")
    monkeypatch.setattr(projects_module, "CONFIG_PATH", config_path)
    cl.invalidate()
    return config_path


@pytest.fixture()
def install_file(tmp_path, monkeypatch):
    path = tmp_path / "clickup_lists.json"
    monkeypatch.setenv("GTD_CLICKUP_LISTS_FILE", str(path))
    cl.invalidate()
    yield path
    cl.invalidate()


def write(path, lists, default="inbox"):
    path.write_text(json.dumps({"version": 1, "default": default, "lists": lists}), encoding="utf-8")
    cl.invalidate()


def test_default_grid_has_no_ids(install_file, monkeypatch):
    """Świeża instalacja: siatka z obrazu ma klucze i opisy, ale ZERO ID.

    Zero ID jest celowe — ID są per workspace, więc silnik musi je najpierw
    ustalić z API. Dopóki tego nie zrobi, `resolve_id` zwraca None (głośna
    awaria), a nie „cokolwiek".
    """
    monkeypatch.setattr(cl, "DEFAULT_FILE", REAL_DEFAULT)
    cl.invalidate()

    entries = cl.load_entries()
    assert {"inbox", "learning", "health"} <= set(entries)
    assert not any(entry.get("id") for entry in entries.values())
    assert cl.resolve_id("inbox") is None


def test_install_file_overrides_and_aliases(install_file):
    write(
        install_file,
        {
            "inbox": {"id": "111", "name": "in", "aliases": ["in", "default"]},
            "learning": {"id": "222", "name": "learning", "aliases": ["nauka"]},
        },
    )
    assert cl.resolve_id("inbox") == "111"
    assert cl.resolve_id("nauka") == "222"  # przez alias
    assert cl.resolve_id("LEARNING") == "222"  # case-insensitive


def test_unknown_key_falls_back_to_default(install_file):
    write(
        install_file,
        {
            "inbox": {"id": "111"},
            "learning": {"id": "222"},
        },
    )
    assert cl.resolve_id("czegoś-takiego-nie-ma") == "111"
    assert cl.resolve_id(None) == "111"


def test_no_ids_at_all_returns_none(install_file):
    write(install_file, {"inbox": {"name": "Inbox"}})
    assert cl.resolve_id("inbox") is None


def test_project_cards_are_merged(install_file, monkeypatch, isolated_projects):
    write(install_file, {"inbox": {"id": "111"}})
    isolated_projects.write_text(
        "projects:\n  vaulttrack:\n    name: VaultTrack\n    aliases: [vault, faktury]\n"
        "    clickup:\n      list_id: \"999\"\n",
        encoding="utf-8",
    )
    cl.invalidate()

    entry = cl.get("vaulttrack")
    assert entry is not None and entry["id"] == "999"
    assert entry["source"] == "project"
    # aliasy projektu są aliasami wpisu, a nie osobnymi kluczami
    assert "vault" in entry["aliases"]
    assert cl.resolve_id("faktury") == "999"
    assert "faktury" not in cl.load_entries()


def test_project_conflict_keeps_config_and_warns(install_file, monkeypatch, caplog, isolated_projects):
    write(install_file, {"brain": {"id": "111"}})
    isolated_projects.write_text(
        "projects:\n  brain:\n    name: Brain\n    clickup:\n      list_id: \"222\"\n",
        encoding="utf-8",
    )
    cl.invalidate()

    with caplog.at_level("WARNING"):
        assert cl.resolve_id("brain") == "111"
    assert any("Kolizja listy 'brain'" in rec.message for rec in caplog.records)


def test_broken_json_does_not_kill_engine(install_file, caplog):
    install_file.write_text("{to nie jest json", encoding="utf-8")
    cl.invalidate()
    with caplog.at_level("ERROR"):
        cl.load_entries()
    assert any("Nie mogę odczytać" in rec.message for rec in caplog.records)


def test_cache_refreshes_after_file_change(install_file):
    write(install_file, {"inbox": {"id": "111"}})
    assert cl.resolve_id("inbox") == "111"
    write(install_file, {"inbox": {"id": "222"}})
    assert cl.resolve_id("inbox") == "222"


def test_refresh_matches_by_path_and_name(install_file, monkeypatch):
    write(
        install_file,
        {
            "inbox": {"name": "in", "path": "Brain › Inbox › in"},
            "learning": {"name": "learning"},
        },
    )
    remote = [
        {"id": "111", "name": "in", "path": "Brain › Inbox › in", "description": "triage"},
        {"id": "222", "name": "learning", "path": "Tech › learning", "description": "kursy"},
    ]

    async def fake_fetch():
        return remote

    monkeypatch.setattr(cl, "_fetch_clickup_lists", fake_fetch)
    result = asyncio.run(cl.refresh())

    assert result == {"filled": 2, "unresolved": 0, "stale": 0, "error": 0}
    saved = json.loads(install_file.read_text(encoding="utf-8"))
    assert saved["lists"]["inbox"]["id"] == "111"
    assert saved["lists"]["learning"]["path"] == "Tech › learning"
    assert saved["lists"]["learning"]["description"] == "kursy"


def test_refresh_keeps_local_description(install_file, monkeypatch):
    write(install_file, {"inbox": {"id": "111", "description": "mój opis"}})

    async def fake_fetch():
        return [{"id": "111", "name": "in", "path": "Inbox › in", "description": "z ClickUp"}]

    monkeypatch.setattr(cl, "_fetch_clickup_lists", fake_fetch)
    asyncio.run(cl.refresh())
    assert cl.get("inbox")["description"] == "mój opis"

    asyncio.run(cl.refresh(force_descriptions=True))
    assert cl.get("inbox")["description"] == "z ClickUp"


def test_refresh_ambiguous_name_is_unresolved(install_file, monkeypatch):
    write(install_file, {"inbox": {"id": "111"}, "home": {"name": "home"}})
    remote = [
        {"id": "111", "name": "in", "path": "Inbox › in", "description": ""},
        {"id": "222", "name": "home", "path": "Life › home", "description": ""},
        {"id": "333", "name": "home", "path": "Home › home", "description": ""},
    ]

    async def fake_fetch():
        return remote

    monkeypatch.setattr(cl, "_fetch_clickup_lists", fake_fetch)
    result = asyncio.run(cl.refresh())
    assert result["unresolved"] == 1
    assert cl.get("home").get("id") in (None, "")


def test_refresh_reports_stale_id(install_file, monkeypatch):
    write(install_file, {"inbox": {"id": "111"}, "gone": {"id": "404"}})

    async def fake_fetch():
        return [{"id": "111", "name": "in", "path": "Inbox › in", "description": ""}]

    monkeypatch.setattr(cl, "_fetch_clickup_lists", fake_fetch)
    result = asyncio.run(cl.refresh())
    assert result["stale"] == 1


def test_api_failure_changes_nothing(install_file, monkeypatch):
    write(install_file, {"inbox": {"id": "111"}})
    before = install_file.read_text(encoding="utf-8")

    async def boom():
        raise RuntimeError("brak sieci")

    monkeypatch.setattr(cl, "_fetch_clickup_lists", boom)
    result = asyncio.run(cl.refresh())
    assert result["error"] == 1
    assert install_file.read_text(encoding="utf-8") == before


def test_prompt_choices_only_lists_with_id(install_file):
    """Do promptu idą tylko listy z ID — bez ID model wybrałby cel, który nie istnieje."""
    write(
        install_file,
        {
            "inbox": {"id": "111", "description": "Triage"},
            "health": {"description": "Zdrowie", "aliases": ["zdrowie"]},
        },
    )
    keys = [c["key"] for c in cl.prompt_choices()]
    assert keys == ["inbox"]
    assert cl.prompt_choices()[0]["description"] == "Triage"


def test_alias_collision_is_reported(install_file, caplog):
    """Ten sam alias w dwóch listach = ciche przekierowanie zadań, więc głośny log."""
    write(
        install_file,
        {
            "inbox": {"id": "111", "aliases": ["dom"]},
            "home": {"id": "222", "aliases": ["dom"]},
        },
    )
    with caplog.at_level("WARNING"):
        cl.load_entries()
    assert any("alias 'dom' prowadzi do kilku RÓŻNYCH list" in rec.message for rec in caplog.records)
    # Deterministycznie: wygrywa pierwsza lista alfabetycznie (home < inbox), zgodnie z logiem.
    assert cl.resolve_id("dom") == "222"


def test_unknown_key_warns_and_falls_back(install_file, caplog):
    """Literówka w aliasie nie może wyglądać na sukces — ale nie może też wywalić notatki."""
    write(install_file, {"inbox": {"id": "111"}})
    with caplog.at_level("WARNING"):
        assert cl.resolve_id("nie-istnieje") == "111"
    assert any("nieznany klucz listy 'nie-istnieje'" in rec.message for rec in caplog.records)


def test_no_warning_when_no_key_preferred(install_file, caplog):
    """Brak preferencji to nie błąd — nie zaśmiecamy logów przy każdym zadaniu."""
    write(install_file, {"inbox": {"id": "111"}})
    with caplog.at_level("WARNING"):
        assert cl.resolve_id(None) == "111"
    assert not [r for r in caplog.records if "nieznany klucz" in r.message]


def test_router_guidance_comes_from_install_file(install_file, isolated_projects):
    """Prompt routera mówi o listach instalacji — bez żadnej nazwy z cudzego workspace."""
    write(install_file, {"inbox": {"id": "111", "description": "Triage wszystkiego"}})
    guidance = projects_module.get_router_prompt_guidance()
    assert '"inbox"' in guidance
    assert "Triage wszystkiego" in guidance
    for obca in ("spotkania", "studia", "ksiazki", "zakupy", "thesis"):
        assert obca not in guidance


def test_missing_projects_registry_warns_once(tmp_path, monkeypatch, caplog):
    """Brak rejestru projektów to nie normalny stan — ma być w logu, ale bez spamu."""
    monkeypatch.setattr(projects_module, "CONFIG_PATH", tmp_path / "nie-ma.yaml")
    monkeypatch.setattr(projects_module, "_WARNED_MISSING", False)
    with caplog.at_level("WARNING"):
        projects_module.load_projects_config()
        projects_module.load_projects_config()
    warnings = [r for r in caplog.records if "Rejestr projektów" in r.message]
    assert len(warnings) == 1


def test_same_id_is_not_a_collision(install_file, caplog):
    """Dwa klucze -> ta sama lista (np. `tech` i `learning`) to nie konflikt.

    Realny przypadek z instalacji: migracja starej mapy zostawiła klucz `tech`
    wskazujący tę samą listę co `learning`. Ostrzeżenie o kolizji byłoby tu
    fałszywym alarmem — zadanie i tak trafia w to samo miejsce.
    """
    write(
        install_file,
        {
            "learning": {"id": "1538", "aliases": ["nauka"]},
            "tech": {"id": "1538", "aliases": ["nauka", "business"]},
        },
    )
    with caplog.at_level("WARNING"):
        cl.load_entries()
    assert not [r for r in caplog.records if "RÓŻNYCH" in r.message]


def test_prompt_deduplicates_same_list(install_file):
    """Prompt ma jedną pozycję na listę, z sumą aliasów obu kluczy."""
    write(
        install_file,
        {
            "learning": {"id": "1538", "aliases": ["nauka"]},
            "tech": {"id": "1538", "aliases": ["business"]},
        },
    )
    choices = cl.prompt_choices()
    assert len(choices) == 1
    assert choices[0]["key"] == "learning"
    assert choices[0]["aliases"] == ["business", "nauka"]
    # Oba klucze nadal prowadzą do tej samej listy.
    assert cl.resolve_id("tech") == cl.resolve_id("learning") == "1538"


def test_save_registry_writes_ids_aliases_and_validates_default(install_file):
    """Kreator w /setup zapisuje listę, aliasy i opis; domyślna lista musi mieć ID."""
    write(install_file, {"inbox": {"id": "111"}, "learning": {}})
    result = cl.save_registry(
        {"learning": {"id": "1538", "aliases": ["Nauka", " kurs ", ""]}, "health": {"id": "1529", "description": "Trening"}},
        default="learning",
    )
    assert result["saved"] is True
    assert result["changed"] == ["health", "learning"]
    assert cl.resolve_id("learning") == "1538" and cl.resolve_id("health") == "1529"
    assert cl.get("learning")["aliases"] == ["kurs", "nauka"]
    saved = json.loads(install_file.read_text(encoding="utf-8"))
    assert saved["default"] == "learning" and saved["lists"]["health"]["description"] == "Trening"

    with pytest.raises(ValueError):
        cl.save_registry({}, default="nie-ma-takiego")
    with pytest.raises(ValueError):
        cl.save_registry({"Zła Nazwa": {"id": "1"}}, default="learning")


def test_removed_key_stays_removed_even_if_image_grid_has_it(install_file, tmp_path, monkeypatch):
    """Usunięcie klucza z siatki obrazu nie może wrócić po restarcie silnika."""
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps({"default": "inbox", "lists": {"inbox": {}, "reading": {"name": "reading"}}}), encoding="utf-8")
    monkeypatch.setattr(cl, "DEFAULT_FILE", grid)
    write(install_file, {"inbox": {"id": "111"}})
    cl.save_registry({}, removed=["reading"], default="inbox")
    assert "reading" not in cl.load_entries()
    # Ponowne dodanie zdejmuje znacznik usunięcia.
    cl.save_registry({"reading": {"id": "222"}}, default="inbox")
    assert cl.resolve_id("reading") == "222"


def test_refresh_preserves_tombstones(install_file, tmp_path, monkeypatch):
    """Odświeżenie list przez refresh() nie może przywracać usuniętych kluczy z obrazu."""
    grid = tmp_path / "grid.json"
    grid.write_text(json.dumps({"default": "inbox", "lists": {"inbox": {}, "reading": {"name": "reading"}}}), encoding="utf-8")
    monkeypatch.setattr(cl, "DEFAULT_FILE", grid)
    write(install_file, {"inbox": {"id": "111"}})
    cl.save_registry({}, removed=["reading"], default="inbox")
    assert "reading" not in cl.load_entries()

    # Mock _fetch_clickup_lists
    async def mock_fetch():
        return [{"id": "111", "name": "Inbox", "path": "Inbox › List", "description": ""}]

    monkeypatch.setattr(cl, "_fetch_clickup_lists", mock_fetch)
    res = asyncio.run(cl.refresh())
    assert res["error"] == 0
    assert "reading" not in cl.load_entries()

