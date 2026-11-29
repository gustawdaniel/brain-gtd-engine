"""Jak rozpoznać projekt z tytułu okna, ścieżki, repo albo URL-a.

To są **dane instalacji**, nie kod: każdy warsztat ma inne repozytoria, kursy
i słowa kluczowe. Domyślnie obraz wiezie pustą siatkę, a konkretną wiedzę
dokłada plik instalacji (`GTD_JOURNAL_PROJECTS_FILE`, domyślnie na dysku
instancji, obok `clickup_lists.json`). Do tego dochodzi rejestr projektów
(`GTD_PROJECTS_CONFIG`) — jego `repos:` i `aliases:` są zawsze brane pod uwagę,
więc nowy projekt opisany w rejestrze od razu działa w dzienniku.

Wcześniej ta wiedza (77 repozytoriów, kursy, nazwiska promotorów) była
zaszyta w `journal.py` i jechała do każdego klienta.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MODULE_DIR = Path(__file__).resolve().parent
DEFAULT_FILE = MODULE_DIR.parent / "config" / "journal_projects.default.json"
DEFAULT_INSTALL_FILE = Path("/brain/gtd/journal_projects.json")

_CACHE: Dict[str, Any] = {"key": None, "data": None}


def config_path() -> Path:
    raw = (os.getenv("GTD_JOURNAL_PROJECTS_FILE") or "").strip()
    return Path(raw) if raw else DEFAULT_INSTALL_FILE


def _read(path: Path, label: str) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as err:
        logger.error("Nie mogę odczytać %s (%s): %s — używam pustej siatki.", label, path, err)
        return {}


def _signature() -> tuple:
    from .projects import CONFIG_PATH as projects_config

    parts: List[tuple] = []
    for path in (DEFAULT_FILE, config_path(), projects_config):
        try:
            stat = path.stat()
            parts.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((str(path), None, None))
    return tuple(parts)


def invalidate() -> None:
    _CACHE["key"] = None
    _CACHE["data"] = None


def _from_projects_registry() -> Dict[str, Any]:
    """Repozytoria i aliasy z rejestru projektów (jedno źródło prawdy o projektach)."""
    repos: Dict[str, str] = {}
    keywords: List[Dict[str, Any]] = []
    try:
        from .projects import get_all_projects
    except Exception as err:  # noqa: BLE001
        logger.warning("Rejestr projektów niedostępny (%s) — dziennik bez niego.", err)
        return {"repos": repos, "keywords": keywords}

    for slug, project in get_all_projects().items():
        for repo_name in project.get("repos") or {}:
            repos[str(repo_name).lower()] = slug
        for repo_path in (project.get("repos") or {}).values():
            tail = str(repo_path).rstrip("/").rsplit("/", 1)[-1].lower()
            if tail:
                repos.setdefault(tail, slug)
        aliases = [str(a).lower() for a in project.get("aliases") or []]
        if aliases:
            keywords.append({"project": slug, "needles": aliases})
    return {"repos": repos, "keywords": keywords}


def load() -> Dict[str, Any]:
    signature = _signature()
    if _CACHE["key"] == signature and _CACHE["data"] is not None:
        return dict(_CACHE["data"])

    registry = _from_projects_registry()
    merged: Dict[str, Any] = {
        "repos": {},
        "study_courses": [],
        "learning_topics": [],
        "ignored": [],
        "keywords": [],
        "github_owner": "",
    }
    for source, label in ((DEFAULT_FILE, "domyślny"), (config_path(), "instalacji")):
        data = _read(source, label)
        merged["repos"].update({str(k).lower(): str(v) for k, v in (data.get("repos") or {}).items()})
        for field in ("study_courses", "learning_topics", "ignored"):
            merged[field].extend(str(v) for v in data.get(field) or [])
        merged["keywords"].extend(data.get("keywords") or [])
        if data.get("github_owner"):
            merged["github_owner"] = str(data["github_owner"])

    # Kolejność ma znaczenie. Rejestr projektów jest ogólniejszy (projekt
    # `studies` ma repo `csp`), a plik instalacji bywa bardziej szczegółowy
    # (`csp` -> `studies/csp`). Dlatego rejestr **uzupełnia luki**, a nie
    # nadpisuje: plik instalacji wygrywa, gdy mówi o tym samym repo/słowie.
    for repo, slug in registry["repos"].items():
        merged["repos"].setdefault(repo, slug)
    # Słowa kluczowe: najpierw te z instalacji (konkretne), potem aliasy projektów.
    merged["keywords"].extend(registry["keywords"])

    _CACHE["key"] = signature
    _CACHE["data"] = merged
    return dict(merged)


def repo_map() -> Dict[str, str]:
    return dict(load()["repos"])


def study_courses() -> set:
    return set(load()["study_courses"])


def learning_topics() -> set:
    return set(load()["learning_topics"])


def ignored_projects() -> set:
    return set(load()["ignored"])


def github_owner() -> str:
    """Właściciel repo GitHub: plik dziennika, a gdy milczy — profil instalacji."""
    from .profile import profile

    return str(load().get("github_owner") or profile().github_owner or "")


def keyword_rules() -> List[Dict[str, Any]]:
    return list(load()["keywords"])


def detect_keyword(text_low: str) -> Optional[str]:
    """Pierwsza reguła, której słowo kluczowe występuje w tekście."""
    for rule in keyword_rules():
        project = str(rule.get("project") or "")
        if not project:
            continue
        for needle in rule.get("needles") or []:
            if str(needle).lower() in text_low:
                return project
    return None
