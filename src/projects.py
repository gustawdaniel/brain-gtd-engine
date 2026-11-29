from pathlib import Path
from typing import Any, Dict, List, Optional, cast
import logging
import os
import yaml

logger = logging.getLogger(__name__)

# Rejestr projektów to dane instalacji (prywatne), a nie część obrazu. Domyślnie
# leży w repo (`config/projects.yaml`), ale instalacja może go zamontować gdzie
# indziej — w kontenerze repo-root nie istnieje, więc bez tej zmiennej karty
# projektów po cichu znikały i router nie miał żadnego `project_slug`.
_projects_config_env = (os.getenv("GTD_PROJECTS_CONFIG") or "").strip()
CONFIG_PATH = (
    Path(_projects_config_env)
    if _projects_config_env
    else Path(__file__).resolve().parent.parent.parent.parent / "config" / "projects.yaml"
)

_WARNED_MISSING = False


def load_projects_config() -> Dict[str, Any]:
    """Loads projects.yaml configuration."""
    global _WARNED_MISSING
    if not CONFIG_PATH.exists():
        if not _WARNED_MISSING:
            # Brak rejestru projektów = router nie zna slugów i zadania idą do
            # "general". To nie jest normalny stan, więc mówimy o tym raz.
            logger.warning(
                "Rejestr projektów %s nie istnieje — router działa bez kart projektów "
                "(tylko listy z rejestru ClickUp). Zamontuj plik albo ustaw GTD_PROJECTS_CONFIG.",
                CONFIG_PATH,
            )
            _WARNED_MISSING = True
        return {"defaults": {}, "projects": {}}
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {"defaults": {}, "projects": {}}


def get_all_projects() -> Dict[str, Any]:
    """Returns mapping of all active project definitions."""
    return cast(Dict[str, Any], load_projects_config().get("projects", {}))


def find_project(query: str) -> Optional[tuple[str, Dict[str, Any]]]:
    """Finds project by slug or alias (case-insensitive)."""
    if not query:
        return None
    q = query.strip().lower()
    projects = get_all_projects()

    # Exact slug match
    if q in projects:
        return q, projects[q]

    # Alias match
    for slug, p in projects.items():
        aliases = [a.lower() for a in p.get("aliases", [])]
        if q in aliases:
            return slug, p
        name_lower = p.get("name", "").lower()
        if q == name_lower or q in name_lower:
            return slug, p

    return None


def get_clickup_project_lists() -> Dict[str, Dict[str, Any]]:
    """Projekty z przypisaną listą ClickUp: slug -> {id, aliases, name}.

    Aliasy zostają **przy projekcie**, a nie jako osobne klucze mapy: inaczej
    alias projektu ("nauka") przykrywałby alias z konfiguracji instalacji i
    zadania lądowałyby na innej liście, niż mówi plik instalacji.
    """
    out: Dict[str, Dict[str, Any]] = {}
    for slug, p in get_all_projects().items():
        clickup = p.get("clickup") or {}
        list_id = clickup.get("list_id")
        if not list_id:
            continue
        out[slug] = {
            "id": str(list_id),
            "name": p.get("name", slug),
            "aliases": [str(a).lower().replace(" ", "_") for a in (p.get("aliases") or [])],
        }
    return out


def get_router_prompt_guidance() -> str:
    """Segment promptu routera: projekty + listy ClickUp **z konfiguracji instalacji**.

    Wcześniej każdy projekt zajmował cztery linie z ID listy, a listy spoza
    rejestru projektów (np. `health`, `home` z pliku instalacji) w ogóle nie
    trafiały do promptu — model nie mógł ich wybrać. Teraz projekty są zwięzłe,
    a listy pochodzą wyłącznie z rejestru (`clickup_lists`), więc prompt klienta
    mówi o listach klienta, nie o naszych.
    """
    projects = get_all_projects()
    lines = ["AKTYWNE PROJEKTY SYSTEMU (wybierz właściwy 'project_slug'):"]
    for slug, p in projects.items():
        name = p.get("name", slug)
        p_type = p.get("type", "project")
        aliases = ", ".join(f'"{a}"' for a in p.get("aliases", []))
        suffix = f" (aliasy: {aliases})" if aliases else ""
        lines.append(f"- \"{slug}\" — {name}, typ: {p_type}{suffix}")

    lines.append("")
    lines.append("LISTY CLICKUP DO WYBORU ('clickup_list_name' — dokładnie jeden klucz):")
    try:
        from .clickup_lists import prompt_choices

        choices = prompt_choices()
    except Exception as err:  # noqa: BLE001 - brak rejestru nie może wywalić routera
        logger.warning("Rejestr list ClickUp niedostępny (%s) — prompt bez list.", err)
        choices = []

    if not choices:
        lines.append("- (rejestr jest pusty — nie podawaj 'clickup_list_name', zadanie trafi na listę domyślną)")
    for choice in choices:
        parts = [f'"{choice["key"]}"']
        if choice["description"]:
            parts.append(f"— {choice['description']}")
        if choice["aliases"]:
            parts.append(f"(słowa kluczowe: {', '.join(choice['aliases'])})")
        lines.append("- " + " ".join(parts))
    return "\n".join(lines)


def resolve_project_working_dir(slug: str, component: Optional[str] = None) -> Optional[Path]:
    """Resolves local filesystem working directory for project and optional component."""
    match = find_project(slug)
    if not match:
        return None
    _, p = match
    repos = p.get("repos", {})

    if repos:
        if component and component in repos:
            target = repos[component]
        elif "main" in repos:
            target = repos["main"]
        elif "apps" in repos:
            target = repos["apps"]
        else:
            target = next(iter(repos.values()))
        return Path(os.path.expanduser(target))

    doc_path = p.get("doc_path")
    if doc_path:
        root_dir = Path(__file__).resolve().parent.parent.parent.parent
        return root_dir / str(doc_path)

    return None


def resolve_project_doc_slug(query: str, docs_root: Path) -> tuple[str, bool]:
    """Maps a router slug/alias to the folder in doc/projects/ (folder == registry slug).

    Returns (slug, known). Unknown slugs without an existing folder are NOT created;
    they fall back to "general" so the doc tree does not drift.
    """
    match = find_project(query) or find_project(query.replace("-", " "))
    if match:
        return match[0], True
    if query and (docs_root / query).is_dir():
        return query, True
    return "general", False
