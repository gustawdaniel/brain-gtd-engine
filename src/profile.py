"""Profil instalacji: personalizacja, która NIE MOŻE być w kodzie.

Ten moduł jest jedynym miejscem, w którym wolno trzymać „ludzkie" dane
właściciela instalacji: imię, nazwy stacji roboczych, styl asystenta, kolory
kalendarza i właściciela GitHuba. Kod czyta je z profilu — nigdy nie zawiera
nazwiska, nazw klientów ani nazw prywatnych repozytoriów.

Pliki:
    config/profile.default.json   <- w obrazie: neutralne wartości, zero danych
    GTD_PROFILE_FILE              <- na dysku instalacji: nadpisania właściciela
                                     (domyślnie /brain/gtd/profile.json)

Dodajesz pole? Trzy kroki: pole w modelu poniżej, wpis w default JSON,
test w `tests/test_profile.py`. Prompt czyta pole przez `profile()`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from .installation import install_path, load_layered

DEFAULT_FILE = Path(__file__).resolve().parent.parent / "config" / "profile.default.json"
DEFAULT_INSTALL_FILE = Path("/brain/gtd/profile.json")


class Owner(BaseModel):
    """Kto jest właścicielem instalacji."""

    # Puste = neutralne "użytkownika systemu". Nigdy nie wpisujemy tu nazwiska
    # w kodzie — to dane instalacji.
    name: str = ""
    # Opis stacji roboczych, np. ["mac (macOS)", "rog (Arch Linux)"]. Używany
    # w promptach, żeby asystent wiedział, gdzie pracuje właściciel.
    workstations: List[str] = Field(default_factory=list)


class CalendarCategory(BaseModel):
    """Jedna kategoria kalendarza: kolor Google + słowa, które go wyzwalają."""

    color_id: str  # 1-11 wg Google Calendar
    label: str = ""
    keywords: List[str] = Field(default_factory=list)


class Profile(BaseModel):
    """Cały profil instalacji (personalizacja)."""

    owner: Owner = Field(default_factory=Owner)
    # Jedno zdanie roli asystenta, np. "osobistym asystentem i Chief of Staff".
    assistant_role: str = "osobistym asystentem i Chief of Staff"
    # Właściciel repozytoriów na GitHubie (do rozpoznawania repo w dzienniku).
    github_owner: str = ""
    calendar_categories: List[CalendarCategory] = Field(default_factory=list)

    def owner_label(self) -> str:
        """Imię właściciela albo neutralne określenie."""
        return self.owner.name.strip() or "użytkownika systemu"

    def display_name(self, default: str = "") -> str:
        """Imię do wyświetlania na kafelkach i tagach (np. w Decision Inbox)."""
        import os
        return self.owner.name.strip() or os.getenv("OWNER_NAME", "").strip() or os.getenv("BRAIN_OWNER_NAME", "").strip() or default

    def calendar_color_for(self, text: str) -> Optional[str]:
        """Kolor wydarzenia: pierwsza kategoria, której słowo pasuje do tekstu."""
        haystack = text.lower()
        for category in self.calendar_categories:
            if any(keyword in haystack for keyword in category.keywords):
                return category.color_id
        return None

    def workstation_sentence(self) -> str:
        """Zdanie o stacjach roboczych (puste, gdy instalacja ich nie opisała)."""
        if not self.owner.workstations:
            return ""
        return "Właściciel pracuje na stacjach: " + ", ".join(self.owner.workstations) + "."


def _profile_paths():
    """(domyślny z obrazu, plik instalacji) — jedno miejsce prawdy o ścieżkach."""
    return DEFAULT_FILE, install_path("GTD_PROFILE_FILE", DEFAULT_INSTALL_FILE)


def config_path():
    """Ścieżka pliku instalacji profilu (do logów i dokumentacji)."""
    return _profile_paths()[1]


def _model_from(data: Dict[str, Any]) -> Profile:
    calendar = [
        CalendarCategory(
            color_id=str(item.get("color_id", "")),
            label=str(item.get("label", "")),
            keywords=[str(k).lower() for k in item.get("keywords") or []],
        )
        for item in data.get("calendar_categories") or []
        if isinstance(item, dict) and item.get("color_id")
    ]
    owner = data.get("owner") or {}
    import os
    env_owner = os.getenv("OWNER_NAME", "").strip() or os.getenv("BRAIN_OWNER_NAME", "").strip()
    owner_name = str(owner.get("name", "") or "").strip() or env_owner
    return Profile(
        owner=Owner(
            name=owner_name,
            workstations=[str(w) for w in owner.get("workstations") or []],
        ),
        assistant_role=str(data.get("assistant_role") or "osobistym asystentem i Chief of Staff"),
        github_owner=str(data.get("github_owner") or ""),
        calendar_categories=calendar,
    )


def profile() -> Profile:
    """Profil instalacji: domyślny z obrazu, nadpisany plikiem instalacji.

    Scala polami (płytko + listy): nagłówek z instalacji wygrywa w całości,
    bo profil jest mały i czytelny — nie ma sensu doklejać kategorii z obrazu
    do kategorii właściciela (podwójne reguły kolorów).
    """
    default_file, install_file = _profile_paths()
    layers = load_layered("profile", default_file, install_file, "profil instalacji")
    merged: Dict[str, Any] = dict(layers["default"])
    for key, value in layers["install"].items():
        if key.startswith("_"):
            continue
        merged[key] = value
    return _model_from(merged)


def invalidate_for_tests() -> None:
    """Czyści cache profilu (używane w testach po zmianie pliku)."""
    from .installation import invalidate

    invalidate("profile")


def calendar_color_for(text: str) -> Optional[str]:
    """Kolor kalendarza dla tekstu (pierwsza pasująca kategoria z profilu)."""
    return profile().calendar_color_for(text)


def describe() -> Dict[str, Any]:
    """Profil dla panelu /setup: wartości skuteczne + ścieżka pliku instalacji."""
    path = config_path()
    return {
        "profile": profile().model_dump(),
        "file": str(path),
        "file_exists": path.exists(),
    }


def save(data: Dict[str, Any]) -> Dict[str, Any]:
    """Zapisuje profil instalacji (tylko warstwa instalacji, nigdy obraz).

    Wartości przechodzą przez model, więc zły typ kończy się czytelnym błędem
    walidacji, a nie cichym zignorowaniem pola. Zapis jest atomowy (tmp +
    replace), żeby przerwany proces nie zostawił połowy JSON-a.
    """
    # Model.validate => twarda walidacja typów; _model_from => normalizacja
    # (np. słowa kluczowe małymi literami), identyczna jak przy odczycie.
    payload = {"version": 1, **_model_from(Profile.model_validate(data).model_dump()).model_dump()}
    target = config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    # Grupa pliku = grupa katalogu (provisioning ustawia setgid na ~/brain/gtd),
    # prawa 664: właściciel instalacji może poprawić profil bez sudo.
    target.chmod(0o664)
    invalidate_for_tests()
    return describe()
