"""Ścieżki danych instalacji — jedno miejsce prawdy, pilnowane testem.

Reguła (patrz `apps/docs/overview.md` → „Gdzie leżą dane instalacji”):

    obraz   -> config/*.default.json            (neutralne wartości)
    dysk    -> ~/brain/... na serwerze          (dane właściciela instalacji)
    kontener-> /brain/...                       (ta sama zawartość pod stałą ścieżką)
    env     -> tylko sekrety, adresy i ścieżki

Ten test nie sprawdza zachowania, tylko **kontrakt ścieżek**: gdy ktoś przeniesie
plik instalacji z powrotem do /var/lib albo /root/.local, CI to złapie zamiast
klienta, który po aktualizacji traci profil i mapowanie list.
"""

from pathlib import Path


from src import clickup_lists, config, journal_projects, profile


def test_install_configs_live_under_brain():
    """Konfiguracja instalacji (profil, listy, dziennik) leży w /brain/gtd."""
    for label, path in {
        "profil": profile.DEFAULT_INSTALL_FILE,
        "listy ClickUp": clickup_lists.DEFAULT_INSTALL_FILE,
        "projekty dziennika": journal_projects.DEFAULT_INSTALL_FILE,
    }.items():
        assert path.parent == Path("/brain/gtd"), label
        assert not str(path).startswith("/var/lib"), label
        assert ".local/share" not in str(path), label


def test_doc_root_resolution_order():
    """DOC_ROOT: env wygrywa, potem /brain/doc w kontenerze, na końcu katalog repo."""
    assert config.resolve_doc_root("/tmp/doc", brain_doc_exists=True) == Path("/tmp/doc")
    assert config.resolve_doc_root("", brain_doc_exists=True) == Path("/brain/doc")
    # Poza kontenerem (praca lokalna) nie ma /brain — wtedy katalog repo.
    assert config.resolve_doc_root("", brain_doc_exists=False).name == "doc"
    assert config.resolve_doc_root("", brain_doc_exists=False) != Path("/brain/doc")


def test_image_ships_neutral_defaults():
    """Obraz musi wieźć neutralne siatki — inaczej świeża instalacja nie wstanie."""
    image_config = Path(__file__).resolve().parent.parent / "config"
    for name in (
        "profile.default.json",
        "clickup_lists.default.json",
        "journal_projects.default.json",
    ):
        assert (image_config / name).is_file(), name
