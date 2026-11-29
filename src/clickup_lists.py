"""Rejestr list ClickUp dla tej instalacji.

Lista docelowa w ClickUp jest rzeczą **per workspace**, więc nie może być
zaszyta w kodzie (kod jedzie do publicznego repo). Trzy źródła, od najsłabszego:

1. `config/clickup_lists.default.json` w obrazie — generyczna siatka bez ID,
   dzięki której świeża instalacja ma z czego startować.
2. Plik instalacji: `GTD_CLICKUP_LISTS_FILE` (domyślnie
   `/brain/gtd/clickup_lists.json`, czyli dysk instancji — przeżywa
   `docker compose up -d --force-recreate` i wchodzi do backupu). Tu są ID list
   konkretnego workspace, opisy i aliasy. Ten plik **nigdy** nie jedzie do repo.
3. Karty projektów (`doc/projects/<slug>/`) — `clickup.list_id` oraz `aliases`.
   Dzięki temu mapowanie projektu nie wymaga duplikatu w pliku list.

Aliasy są ręczne (ClickUp nie ma takiego pojęcia): to słowa kluczowe, po których
router wybiera listę. Opis listy bierzemy z pola `content` w ClickUp i używamy
go w prompcie routera; lokalny opis w pliku ma pierwszeństwo (refresh go nie
nadpisze).
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

MODULE_DIR = Path(__file__).resolve().parent
DEFAULT_FILE = MODULE_DIR.parent / "config" / "clickup_lists.default.json"
DEFAULT_INSTALL_FILE = Path("/brain/gtd/clickup_lists.json")

_WARNED_WRITE = False

# Cache: router pyta o mapę przy każdej wiadomości (raz na projekt w prompcie),
# a `load_entries` parsuje 2 pliki JSON + rejestr projektów. Bez cache to
# kilkadziesiąt parsowań YAML-a na jedno nagranie. Klucz = mtime/size źródeł,
# więc ręczna edycja pliku unieważnia cache bez restartu kontenera.
_CACHE: Dict[str, Any] = {"key": None, "entries": {}}


def _sources_signature() -> tuple:
    from .projects import CONFIG_PATH as projects_config  # lokalnie: unikamy cyklu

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
    _CACHE["entries"] = {}


def _warn_alias_collisions(entries: Dict[str, Dict[str, Any]]) -> None:
    """Jeden alias w dwóch RÓŻNYCH listach = router nie wie, gdzie trafi zadanie.

    Wybór jest deterministyczny (porządek słownika), ale użytkownik i tak nie
    zgadnie który — więc mówimy o tym głośno zamiast udawać, że jest OK.
    Dwa klucze wskazujące tę samą listę to nie kolizja: oba prowadzą do tego
    samego ID, więc nie ma czego rozstrzygać.
    """
    alias_ids: Dict[str, set] = {}
    for entry in entries.values():
        if not entry.get("id"):
            # Lista bez ID i tak nie przyjmie zadania, więc nie jest konkurencją.
            continue
        list_id = str(entry["id"])
        for alias in entry.get("aliases") or []:
            alias_ids.setdefault(str(alias).lower(), set()).add(list_id)
    for alias, ids in sorted(alias_ids.items()):
        if len(ids) > 1:
            logger.warning(
                "ClickUp: alias %r prowadzi do kilku RÓŻNYCH list (ID: %s) — router wybierze "
                "pierwszą alfabetycznie. Usuń alias z jednej z nich.",
                alias, ", ".join(sorted(ids)),
            )


# ---------------------------------------------------------------------------
# Ścieżki i wczytywanie
# ---------------------------------------------------------------------------
def config_path() -> Path:
    """Plik instalacji (nadpisania). Pusty env = domyślna ścieżka na dysku instancji."""
    raw = (os.getenv("GTD_CLICKUP_LISTS_FILE") or "").strip()
    return Path(raw) if raw else DEFAULT_INSTALL_FILE


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (json.JSONDecodeError, OSError) as err:
        # Nie połykamy błędu: zepsuty plik konfiguracyjny to nie "brak pliku".
        logger.error("Nie mogę odczytać %s: %s — używam wartości domyślnych.", path, err)
        return {}


def default_key() -> str:
    for src in (config_path(), DEFAULT_FILE):
        data = _read_json(src)
        if data.get("default"):
            return str(data["default"])
    return "inbox"


def load_entries() -> Dict[str, Dict[str, Any]]:
    """Scala default z obrazu, plik instalacji i karty projektów (z cache po mtime)."""
    signature = _sources_signature()
    if _CACHE["key"] == signature:
        return copy.deepcopy(_CACHE["entries"])

    entries: Dict[str, Dict[str, Any]] = {}

    for src, label in ((DEFAULT_FILE, "domyślna"), (config_path(), "instalacji")):
        data = _read_json(src)
        for key, entry in (data.get("lists") or {}).items():
            if not isinstance(entry, dict):
                logger.warning("Wpis listy '%s' w konfiguracji %s nie jest obiektem — pomijam.", key, label)
                continue
            merged = dict(entries.get(key, {}))
            merged.update(entry)
            entries[key] = merged
        if data.get("default"):
            entries.setdefault("__default__", {})["key"] = str(data["default"])

    # Klucze usunięte w kreatorze: plik instalacji trzyma znacznik `removed`, bo
    # wpis z siatki obrazu wróciłby przy każdym starcie.
    for key in [k for k, v in entries.items() if v.get("removed")]:
        entries.pop(key)

    # Projekty: slug -> list_id z kart projektów (prywatne, montowane z doc/).
    # Aliasy projektu dochodzą do wpisu projektu, a nie jako osobne klucze —
    # inaczej alias z karty przykrywałby alias z pliku instalacji.
    try:
        from .projects import get_clickup_project_lists  # import lokalny: unikamy cyklu

        for slug, info in get_clickup_project_lists().items():
            entry = entries.setdefault(slug, {})
            existing = entry.get("id")
            if existing and str(existing) != str(info["id"]):
                # Dwie różne listy pod jednym kluczem = zadania lądują nie tam,
                # gdzie trzeba. Wolimy głośny log niż ciche rozjechanie.
                logger.warning(
                    "Kolizja listy '%s': konfiguracja mówi %s, karta projektu mówi %s — "
                    "zostaje konfiguracja (popraw jedną ze stron).",
                    slug, existing, info["id"],
                )
            entry.setdefault("id", str(info["id"]))
            entry.setdefault("source", "project")
            merged_aliases = {str(a).lower() for a in (entry.get("aliases") or [])}
            merged_aliases.update(info["aliases"])
            entry["aliases"] = sorted(merged_aliases)
    except Exception as err:  # noqa: BLE001 - brak rejestru projektów nie może wywalić silnika
        logger.warning("Rejestr projektów niedostępny (%s) — zostają same listy z konfiguracji.", err)

    entries.pop("__default__", None)
    _warn_alias_collisions(entries)
    _CACHE["key"] = signature
    _CACHE["entries"] = copy.deepcopy(entries)
    return entries


def get(key: str) -> Optional[Dict[str, Any]]:
    if not key:
        return None
    return load_entries().get(key.lower().strip())


def prompt_choices() -> List[Dict[str, Any]]:
    """Listy, które router może wybrać — te z ID, bo tylko one przyjmą zadanie.

    Prompt routera budujemy z tego, nie z kodu: inaczej klient dostaje listę
    cudzych nazw, model wybiera nieistniejący klucz, a zadanie po cichu ląduje
    na liście domyślnej.
    """
    out: List[Dict[str, Any]] = []
    by_id: Dict[str, Dict[str, Any]] = {}
    for key, entry in sorted(load_entries().items()):
        if not entry.get("id"):
            continue
        list_id = str(entry["id"])
        existing = by_id.get(list_id)
        if existing is not None:
            # Dwa klucze (np. `tech` i `learning`) mogą wskazywać tę samą listę.
            # W prompcie ma być jedna pozycja — inaczej model widzi duplikat
            # i losuje między dwiema nazwami tego samego celu. Aliasy scalone.
            merged = {str(a) for a in existing["aliases"]} | {str(a) for a in entry.get("aliases") or []}
            existing["aliases"] = sorted(merged)
            continue
        choice = {
            "key": key,
            "name": str(entry.get("name") or key),
            "description": str(entry.get("description") or ""),
            "aliases": [str(a) for a in entry.get("aliases") or []],
        }
        by_id[list_id] = choice
        out.append(choice)
    return out


def resolve_id(key: Optional[str]) -> Optional[str]:
    """ID listy dla klucza (albo aliasu). None = nie wiemy, gdzie tworzyć zadanie."""
    entries = load_entries()
    if key:
        cleaned = key.lower().strip()
        direct = entries.get(cleaned)
        if direct and direct.get("id"):
            return str(direct["id"])
        for name, entry in sorted(entries.items()):
            aliases = [str(a).lower() for a in entry.get("aliases") or []]
            if cleaned in aliases and entry.get("id"):
                return str(entry["id"])
        # Klucz podany, ale nieznany — to nie to samo co "brak preferencji".
        # Bez tego logu literówka w aliasie wygląda jak poprawne działanie.
        if cleaned != default_key():
            logger.warning(
                "ClickUp: nieznany klucz listy %r (nie ma go w rejestrze ani w aliasach) — "
                "używam listy domyślnej %r.",
                key, default_key(),
            )
    fallback = entries.get(default_key()) or {}
    return str(fallback["id"]) if fallback.get("id") else None


def describe(key: str) -> str:
    entry = get(key) or {}
    parts = [p for p in (entry.get("path"), entry.get("description")) if p]
    return " — ".join(str(p) for p in parts)


# ---------------------------------------------------------------------------
# Uzupełnianie ID i opisów z API ClickUp
# ---------------------------------------------------------------------------
async def _fetch_clickup_lists() -> List[Dict[str, str]]:
    """Spłaszczona struktura workspace: [{id, name, path, description, space, folder}]."""
    import httpx

    from .config import CLICKUP_API_TOKEN, CLICKUP_WORKSPACE_ID

    if not CLICKUP_API_TOKEN or not CLICKUP_WORKSPACE_ID:
        logger.warning("Brak CLICKUP_API_TOKEN/CLICKUP_WORKSPACE_ID — nie uzupełnię list z API.")
        return []

    headers = {"Authorization": CLICKUP_API_TOKEN}
    base = "https://api.clickup.com/api/v2"
    out: List[Dict[str, str]] = []

    async with httpx.AsyncClient(timeout=20.0) as client:
        spaces_res = await client.get(f"{base}/team/{CLICKUP_WORKSPACE_ID}/space", headers=headers)
        spaces_res.raise_for_status()
        for space in spaces_res.json().get("spaces", []):
            space_name = space.get("name", "")
            folders_res = await client.get(f"{base}/space/{space['id']}/folder", headers=headers)
            folders_res.raise_for_status()
            for folder in folders_res.json().get("folders", []):
                folder_name = folder.get("name", "")
                lists_res = await client.get(f"{base}/folder/{folder['id']}/list", headers=headers)
                lists_res.raise_for_status()
                for lst in lists_res.json().get("lists", []):
                    out.append(
                        {
                            "id": str(lst.get("id")),
                            "name": lst.get("name", ""),
                            "path": f"{space_name} › {folder_name} › {lst.get('name', '')}",
                            "description": (lst.get("content") or "").strip(),
                        }
                    )
            lists_res = await client.get(f"{base}/space/{space['id']}/list", headers=headers)
            lists_res.raise_for_status()
            for lst in lists_res.json().get("lists", []):
                out.append(
                    {
                        "id": str(lst.get("id")),
                        "name": lst.get("name", ""),
                        "path": f"{space_name} › {lst.get('name', '')}",
                        "description": (lst.get("content") or "").strip(),
                    }
                )
    logger.info("ClickUp: pobrano %d list z workspace %s.", len(out), CLICKUP_WORKSPACE_ID)
    return out


def _save(entries: Dict[str, Dict[str, Any]], default: str, removed: Optional[set] = None) -> bool:
    global _WARNED_WRITE
    path = config_path()
    # Wpisy pochodzące z kart projektów (doc/projects) zostają w rejestrze
    # projektów — nie kopiujemy ich do pliku instalacji, żeby nie było dwóch
    # źródeł prawdy o tym samym projekcie.
    persisted = {k: v for k, v in entries.items() if v.get("source") != "project"}
    for key in removed or ():
        persisted[key] = {"removed": True}
    payload = {"version": 1, "default": default, "lists": {k: v for k, v in sorted(persisted.items())}}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
        # Grupa pliku = grupa katalogu (setgid z provisioningu), prawa 664 —
        # właściciel instalacji może dopisać aliasy bez sudo.
        path.chmod(0o664)
        return True
    except OSError as err:
        if not _WARNED_WRITE:
            logger.warning("Nie mogę zapisać %s (%s) — lista zostaje tylko w pamięci.", path, err)
            _WARNED_WRITE = True
        return False


KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _tombstones() -> set:
    data = _read_json(config_path())
    return {k for k, v in (data.get("lists") or {}).items() if isinstance(v, dict) and v.get("removed")}


async def refresh(force_descriptions: bool = False) -> Dict[str, int]:
    """Uzupełnia brakujące ID z API ClickUp i aktualizuje nazwy/ścieżki.

    - wpisy bez `id`: dopasowanie po `path`, potem po unikalnej nazwie listy,
    - wpisy z `id`: aktualizacja `name`/`path`,
    - `description`: tylko gdy pusta (lokalny opis ma pierwszeństwo), chyba że
      `force_descriptions=True`.
    """
    entries = load_entries()
    try:
        remote = await _fetch_clickup_lists()
    except Exception as err:  # noqa: BLE001 - sieć/API nie mogą wywalić silnika
        logger.error("ClickUp: nie udało się pobrać list (%s) — konfiguracja bez zmian.", err)
        return {"filled": 0, "unresolved": 0, "stale": 0, "error": 1}

    by_id = {r["id"]: r for r in remote}
    by_path = {r["path"].casefold(): r for r in remote}
    by_name: Dict[str, List[Dict[str, str]]] = {}
    for record in remote:
        by_name.setdefault(record["name"].casefold(), []).append(record)

    filled = unresolved = 0
    stale: List[str] = []
    for key, entry in entries.items():
        found: Optional[Dict[str, str]] = None
        if entry.get("id"):
            found = by_id.get(str(entry["id"]))
            if found is None:
                # Lista usunięta albo zarchiwizowana w ClickUp — ID w pliku jest
                # martwe i zadanie do niej nie powstanie. Zostawiamy wpis, żeby
                # użytkownik zobaczył problem, zamiast go po cichu zgubić.
                stale.append(key)
                continue
        else:
            path = str(entry.get("path") or "").casefold()
            name = str(entry.get("name") or key).casefold()
            found = by_path.get(path) if path else None
            candidates = by_name.get(name, [])
            if found is None and len(candidates) == 1:
                found = candidates[0]
            if found is None:
                reason = "niejednoznaczna nazwa" if len(candidates) > 1 else "brak dopasowania"
                logger.warning(
                    "ClickUp: nie ustaliłem listy dla '%s' (%s; path='%s', nazwa='%s') — "
                    "dopisz path/name albo id.",
                    key, reason, entry.get("path"), entry.get("name"),
                )
                unresolved += 1
                continue
            entry["id"] = found["id"]
            filled += 1

        entry["name"] = found["name"]
        entry["path"] = found["path"]
        if found["description"] and (force_descriptions or not entry.get("description")):
            entry["description"] = found["description"]

    saved = _save(entries, default_key(), _tombstones())
    invalidate()
    if stale:
        logger.warning(
            "ClickUp: %d wpisów wskazuje listy, których nie ma w workspace (%s) — "
            "zadania do nich nie powstaną.",
            len(stale), ", ".join(sorted(stale)[:8]),
        )
    logger.info(
        "ClickUp: uzupełniono %d ID, nierozwiązanych %d, nieaktualnych %d, zapis %s.",
        filled, unresolved, len(stale), "ok" if saved else "nieudany",
    )
    return {"filled": filled, "unresolved": unresolved, "stale": len(stale), "error": 0}


async def fetch_available() -> List[Dict[str, str]]:
    """Listy dostępne w workspace (dla kreatora mapowania w /setup)."""
    return await _fetch_clickup_lists()


def save_registry(
    lists: Dict[str, Dict[str, Any]],
    removed: Optional[List[str]] = None,
    default: Optional[str] = None,
) -> Dict[str, Any]:
    """Zapis z kreatora /setup: lista, aliasy i opis per klucz, nowe i usunięte klucze.

    Wpisy z kart projektów (`source: project`) są tylko do odczytu — ich źródłem
    jest karta projektu, a dwa źródła prawdy o jednym projekcie się rozjeżdżają.
    """
    entries = load_entries()
    changed: List[str] = []
    gone = _tombstones()

    for key in removed or []:
        k = str(key).strip().lower()
        if entries.get(k, {}).get("source") == "project":
            raise ValueError(f"'{k}' pochodzi z karty projektu — usuń go tam (doc/projects/{k}).")
        if k in entries:
            entries.pop(k)
            changed.append(k)
        gone.add(k)

    for key, patch in lists.items():
        k = str(key).strip().lower()
        if not KEY_RE.match(k):
            raise ValueError(f"Klucz {key!r}: tylko małe litery, cyfry, '-' i '_'.")
        current = entries.get(k, {})
        if current.get("source") == "project":
            continue
        entry = dict(current)
        if "id" in patch:
            entry["id"] = str(patch.get("id") or "").strip() or None
        if "aliases" in patch:
            entry["aliases"] = sorted({str(a).strip().lower() for a in patch.get("aliases") or [] if str(a).strip()})
        if "description" in patch:
            entry["description"] = str(patch.get("description") or "").strip()
        entry.pop("removed", None)
        entry.setdefault("source", "config")
        if entry != current:
            changed.append(k)
        entries[k] = entry
        gone.discard(k)

    chosen_default = (default or default_key()).strip().lower()
    if chosen_default not in entries or not entries[chosen_default].get("id"):
        raise ValueError(f"Lista domyślna {chosen_default!r} nie istnieje albo nie ma przypisanej listy ClickUp.")

    saved = _save(entries, chosen_default, gone)
    invalidate()
    logger.info("Rejestr ClickUp: zmienione klucze %s (domyślna: %s), plik: %s.", sorted(set(changed)), chosen_default, config_path())
    return {
        "saved": saved,
        "file": str(config_path()),
        "default": chosen_default,
        "changed": sorted(set(changed)),
        "missing_ids": sorted(k for k, v in load_entries().items() if not v.get("id")),
    }


async def ensure_ready() -> None:
    """Wołane przy starcie: jeśli czegoś brakuje, dociągnij to z ClickUp."""
    entries = load_entries()
    missing = [k for k, v in entries.items() if not v.get("id")]
    if not missing:
        return
    logger.info("ClickUp: %d list bez ID (%s) — uzupełniam z API.", len(missing), ", ".join(sorted(missing)[:8]))
    await refresh()
