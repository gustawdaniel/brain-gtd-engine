"""Warstwy konfiguracji instalacji — jeden mechanizm dla wszystkich plików danych.

Zasada (jedna, obowiązuje każde ustawienie per instalacja):

    obraz  = wartości domyślne, generyczne, BEZ danych właściciela
    dysk   = plik instalacji, który nadpisuje domyślne i przeżywa aktualizację obrazu
    env    = tylko sekrety, ścieżki i adresy (nie treść konfiguracji)

Dzięki temu ten sam obraz jedzie do każdego klienta, a „moje" rzeczy żyją
w plikach na dysku instancji. Każdy loader na tym module dostaje to samo:
- czytanie z głośnym błędem (zepsuty JSON ≠ brak pliku),
- cache unieważniany po mtime/size, więc ręczna edycja działa bez restartu,
- jedno miejsce, w którym widać, skąd wzięła się wartość.

Nowe ustawienie dodajesz w trzech krokach: (1) pole w typie w `profile.py`
albo nowy plik w `config/*.default.json`, (2) `load_layered(...)` w module
dziedzinowym, (3) test w `tests/`. Nic więcej.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Klucz cache -> (signature, data). Jeden cache na ścieżkę pliku, wspólny dla
# wszystkich loaderów: mtime/size wystarcza, żeby zauważyć ręczną edycję.
_CACHE: Dict[str, Tuple[tuple, Any]] = {}


def signature(paths: Tuple[Path, ...]) -> tuple:
    """Odcisk stanu plików: (ścieżka, mtime_ns, rozmiar) albo None, gdy brak."""
    parts: List[tuple] = []
    for path in paths:
        try:
            stat = path.stat()
            parts.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((str(path), None, None))
    return tuple(parts)


def invalidate(prefix: str = "") -> None:
    """Czyści cache (cały albo tylko wpisy zaczynające się od prefiksu)."""
    for key in [k for k in _CACHE if k.startswith(prefix)]:
        _CACHE.pop(key, None)


def read_json(path: Path, label: str) -> Dict[str, Any]:
    """Czyta JSON-a; brak pliku to nie błąd, zepsuty plik to błąd w logu."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as err:
        logger.error("Nie mogę odczytać %s (%s): %s — używam wartości domyślnych.", label, path, err)
        return {}


def load_layered(
    cache_key: str,
    default_file: Path,
    install_file: Path,
    label: str,
) -> Dict[str, Any]:
    """Wczytuje parę (obraz, instalacja) z cache po mtime/size.

    Zwraca słowniki w kolejności: `{"default": {...}, "install": {...}}`, żeby
    moduł dziedzinowy sam zdecydował, jak scala (scalanie bywa różne: listy
    się doklejają, mapy nadpisują, aliasy sumują).
    """
    cached = _CACHE.get(cache_key)
    current = signature((default_file, install_file))
    if cached and cached[0] == current:
        return dict(cached[1])

    data = {
        "default": read_json(default_file, f"{label} (domyślny z obrazu)"),
        "install": read_json(install_file, f"{label} (plik instalacji)"),
    }
    _CACHE[cache_key] = (current, data)
    return dict(data)


def install_path(env_var: str, fallback: Path) -> Path:
    """Ścieżka pliku instalacji: env (jeśli ustawiony) albo domyślna na dysku."""
    import os

    raw = (os.getenv(env_var) or "").strip()
    return Path(raw) if raw else fallback


def first_non_empty(*values: Optional[Any]) -> Optional[Any]:
    """Pierwsza wartość niepusta — kolejność warstw zapisana w jednym miejscu."""
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None
