"""Profil instalacji: personalizacja jako dane, nie kod.

Pilnujemy trzech rzeczy:
1. obraz jest neutralny (żadnego nazwiska, żadnych cudzych projektów),
2. plik instalacji nadpisuje obraz,
3. reguły kalendarza i etykieta właściciela pochodzą z profilu.
"""

import json

import pytest

from src import profile as profile_module


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    default = tmp_path / "profile.default.json"
    default.write_text(
        json.dumps(
            {
                "version": 1,
                "owner": {"name": "", "workstations": []},
                "assistant_role": "osobistym asystentem i Chief of Staff",
                "github_owner": "",
                "calendar_categories": [
                    {"color_id": "5", "label": "Spotkania", "keywords": ["spotkanie"]}
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(profile_module, "DEFAULT_FILE", default)

    install = tmp_path / "profile.json"
    monkeypatch.setenv("GTD_PROFILE_FILE", str(install))
    profile_module.invalidate_for_tests()
    yield install
    profile_module.invalidate_for_tests()


def write(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")
    profile_module.invalidate_for_tests()


def test_image_default_is_neutral(isolated):
    """Bez pliku instalacji nie ma ani nazwiska, ani cudzych kategorii poza domyślnymi."""
    p = profile_module.profile()
    assert p.owner_label() == "użytkownika systemu"
    assert p.owner.workstations == []
    assert p.github_owner == ""
    assert p.calendar_color_for("spotkanie z klientem") == "5"


def test_install_file_overrides(isolated):
    write(
        isolated,
        {
            "owner": {"name": "Jan Przykładowy", "workstations": ["mac", "rog"]},
            "assistant_role": "Chief of Staff",
            "github_owner": "example-owner",
            "calendar_categories": [{"color_id": "11", "label": "Deep work", "keywords": ["kod"]}],
        },
    )
    p = profile_module.profile()
    assert p.owner_label() == "Jan Przykładowy"
    assert p.workstation_sentence() == "Właściciel pracuje na stacjach: mac, rog."
    assert p.github_owner == "example-owner"
    # Kategorie z instalacji zastępują domyślne (bez doklejania dwóch reguł).
    assert p.calendar_color_for("spotkanie") is None
    assert p.calendar_color_for("kodowanie modułu") == "11"


def test_owner_name_reaches_prompt(isolated):
    from src.router import get_router_system_prompt

    write(isolated, {"owner": {"name": "Jan Przykładowy"}})
    prompt = get_router_system_prompt()
    assert "Chief of Staff dla Jan Przykładowy" in prompt


def test_broken_profile_is_reported(isolated, caplog):
    isolated.write_text("{ nie json", encoding="utf-8")
    profile_module.invalidate_for_tests()
    with caplog.at_level("ERROR"):
        p = profile_module.profile()
    assert p.owner_label() == "użytkownika systemu"
    assert any("Nie mogę odczytać" in r.message for r in caplog.records)


def test_empty_category_is_ignored(isolated):
    write(isolated, {"calendar_categories": [{"label": "bez koloru"}, {"color_id": "2", "keywords": ["bieg"]}]})
    p = profile_module.profile()
    assert [c.color_id for c in p.calendar_categories] == ["2"]
    assert p.calendar_color_for("poranny bieg") == "2"


def test_save_writes_install_file_and_reloads(isolated):
    """Zapis idzie na dysk instalacji i jest widoczny po ponownym odczycie."""
    result = profile_module.save(
        {
            "owner": {"name": "Jan Przykładowy", "workstations": ["mac", "rog"]},
            "assistant_role": "osobistym asystentem",
            "github_owner": "przyklad",
            "calendar_categories": [
                {"color_id": "11", "label": "Deep work", "keywords": ["Kodowanie"]}
            ],
        }
    )

    assert result["file_exists"] is True
    assert result["file"] == str(isolated)
    assert json.loads(isolated.read_text(encoding="utf-8"))["owner"]["name"] == "Jan Przykładowy"

    profile_module.invalidate_for_tests()
    fresh = profile_module.profile()
    assert fresh.owner_label() == "Jan Przykładowy"
    # Słowa kluczowe są normalizowane małymi literami już przy zapisie.
    assert fresh.calendar_color_for("kodowanie modułu") == "11"


def test_save_rejects_wrong_types(isolated):
    """Zły typ kończy się błędem walidacji, a nie cichym zapisem śmieci."""
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        profile_module.save(
            {"owner": {"name": "X", "workstations": "mac"}, "calendar_categories": []}
        )
    assert not isolated.exists()


def test_save_does_not_touch_image_default(isolated, tmp_path):
    """Obraz zostaje nietknięty — zapis dotyczy wyłącznie warstwy instalacji."""
    default_before = profile_module.DEFAULT_FILE.read_text(encoding="utf-8")
    profile_module.save({"owner": {"name": "Jan Przykładowy", "workstations": []}})
    assert profile_module.DEFAULT_FILE.read_text(encoding="utf-8") == default_before


def test_display_name_and_env_override(isolated, monkeypatch):
    """Imię do wyświetlania w UI: profil wygrywa, env jest fallbackiem."""
    p = profile_module.profile()
    assert p.display_name(default="Daniel") == "Daniel"

    monkeypatch.setenv("OWNER_NAME", "Tester")
    profile_module.invalidate_for_tests()
    p2 = profile_module.profile()
    assert p2.display_name(default="Daniel") == "Tester"

    write(isolated, {"owner": {"name": "Użytkownik Z Profilu"}})
    profile_module.invalidate_for_tests()
    p3 = profile_module.profile()
    assert p3.display_name(default="Daniel") == "Użytkownik Z Profilu"
