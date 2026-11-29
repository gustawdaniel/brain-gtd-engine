import json
import logging
import asyncio
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Dict, List, Optional, Tuple
import httpx
from .config import CLICKUP_API_TOKEN, CLICKUP_WORKSPACE_ID, CLICKUP_ASSIGNEE_ID, TZ
from .clickup_lists import config_path as clickup_lists_path
from .clickup_lists import default_key as clickup_default_key
from .clickup_lists import resolve_id as clickup_resolve_id

logger = logging.getLogger(__name__)


def resolve_list_id(preferred_key: Optional[str]) -> Optional[str]:
    """ID listy ClickUp dla klucza; None = nie wiadomo, gdzie tworzyć zadanie.

    Kolejność: klucz z routera/LLM → lista domyślna instalacji. Mapowanie żyje
    w pliku instalacji (src/clickup_lists.py), nie w kodzie.
    """
    for candidate in (preferred_key, clickup_default_key()):
        if not candidate:
            continue
        list_id = clickup_resolve_id(candidate)
        if list_id:
            return list_id
    return None


async def create_clickup_task(
    title: str,
    description: str,
    list_key: Optional[str] = None,
    priority: int = 3,  # 1: Urgent, 2: High, 3: Normal, 4: Low
    tags: Optional[List[str]] = None,
    start_datetime: Optional[str] = None,
    end_datetime: Optional[str] = None,
    due_date_str: Optional[str] = None,
    assign_to_owner: bool = True,
    parent: Optional[str] = None
) -> Dict[str, Any]:
    """Creates a task in ClickUp via REST API.

    start_datetime hides the task until that moment (tickler), end_datetime is a timed due date,
    due_date_str (YYYY-MM-DD) is an all-day deadline. A deadline never gets an invented hour,
    so ClickUp's calendar sync does not turn it into a fake appointment.
    """
    if not CLICKUP_API_TOKEN:
        logger.warning("CLICKUP_API_TOKEN not configured; skipping task creation.")
        return {"status": "skipped", "reason": "no_token"}

    list_id = resolve_list_id(list_key)
    if not list_id:
        # Fail loudly: bez ID nie ma gdzie tworzyć zadania, a ciche "poszło" przy
        # zgubionej konfiguracji kosztowałoby użytkownika utracony wpis.
        logger.error(
            "Brak ID listy ClickUp dla klucza %r i brak działającej listy domyślnej. "
            "Zadanie NIE zostało utworzone — sprawdź %s.",
            list_key, clickup_lists_path(),
        )
        return {"status": "error", "reason": "no_list_id", "list_key": list_key}
    url = f"https://api.clickup.com/api/v2/list/{list_id}/task"

    headers = {
        "Authorization": CLICKUP_API_TOKEN,
        "Content-Type": "application/json"
    }

    payload: Dict[str, Any] = {
        "name": title,
        "markdown_description": description,
        "priority": priority,
        "tags": tags or []
    }

    # Przypisanie tylko wtedy, gdy instalacja podała swoje ID (CLICKUP_ASSIGNEE_ID).
    # Zaszyte ID właściciela oznaczałoby, że zadania klienta trafiają do niego,
    # a ClickUp odrzuca assignee spoza workspace.
    if assign_to_owner and CLICKUP_ASSIGNEE_ID:
        payload["assignees"] = [CLICKUP_ASSIGNEE_ID]

    from zoneinfo import ZoneInfo
    tz = TZ

    s_dt = None
    e_dt = None

    if start_datetime:
        try:
            s_dt = datetime.fromisoformat(start_datetime)
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=tz)
        except Exception as e:
            logger.warning(f"Could not parse start_datetime '{start_datetime}': {e}")

    if end_datetime:
        try:
            e_dt = datetime.fromisoformat(end_datetime)
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=tz)
        except Exception as e:
            logger.warning(f"Could not parse end_datetime '{end_datetime}': {e}")

    if s_dt:
        payload["start_date"] = int(s_dt.timestamp() * 1000)
        payload["start_date_time"] = True
    if e_dt:
        payload["due_date"] = int(e_dt.timestamp() * 1000)
        payload["due_date_time"] = True
    elif due_date_str:
        try:
            d = datetime.strptime(due_date_str[:10], "%Y-%m-%d").date()
            payload["due_date"] = int(datetime(d.year, d.month, d.day, 12, 0, tzinfo=tz).timestamp() * 1000)
            payload["due_date_time"] = False
        except Exception as e:
            logger.warning(f"Could not parse due_date_str '{due_date_str}': {e}")

    if parent:
        payload["parent"] = parent

    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code not in (200, 201):
            logger.error(f"ClickUp task creation failed {resp.status_code}: {resp.text}")
            resp.raise_for_status()

        data = resp.json()
        task_id = data.get("id")
        task_url = data.get("url") or f"https://app.clickup.com/t/{task_id}"
        logger.info(f"Created ClickUp task: {title} -> {task_url}")
        return {
            "status": "created",
            "task_id": task_id,
            "task_url": task_url,
            "list_id": list_id
        }


# Task cache: a full workspace load (~5 s) topped up by a delta query on every read (~0.2 s),
# so a read reflects any change made in ClickUp without waiting for a TTL.
# Delta cannot see deleted tasks; those drop out on the next full load.
_tasks_cache: Optional[Dict[str, Dict[str, Any]]] = None  # task id -> task
_delta_since_ms: int = 0
_last_sync_time: float = 0.0
_is_refreshing: bool = False
DELTA_MARGIN_MS = 60_000  # overlap between deltas, covers clock skew between us and ClickUp
DELTA_TIMEOUT = 1.5  # a slow ClickUp must not block reads; serve the cache and report its age
PLAN_REFRESH_INTERVAL = 600.0  # background refresh, so the daily plan snapshot is taken even when nobody asks

# Snapshot of tasks due on each day, accumulated over the day. ClickUp keeps no due-date history,
# so a task moved to a later date after completing a step would otherwise vanish from that day's plan.
DAILY_PLAN_DIR = Path(__file__).resolve().parent.parent / "data" / "daily_plan"
WARSAW_TZ = TZ
DONE_STATUSES = {"complete", "completed", "closed", "done", "out of scope", "rejected"}


def is_task_done(task: Dict[str, Any]) -> bool:
    st = task.get("status", {})
    return st.get("type") in ("done", "closed") or st.get("status", "").lower() in DONE_STATUSES


def load_daily_plan(date_str: str) -> Dict[str, Dict[str, Any]]:
    try:
        plan = json.loads((DAILY_PLAN_DIR / f"{date_str}.json").read_text(encoding="utf-8"))
        return plan if isinstance(plan, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning(f"Could not read daily plan {date_str}: {e}")
        return {}


def record_daily_plan(tasks: List[Dict[str, Any]]) -> None:
    """Adds open tasks due today to today's plan snapshot (never removes)."""
    now = datetime.now(WARSAW_TZ)
    date_str = now.strftime("%Y-%m-%d")
    start = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    end = start + 86400 * 1000 - 1
    plan = load_daily_plan(date_str)
    added = False
    for t in tasks:
        due = t.get("due_date")
        if not due or not (start <= int(due) <= end) or is_task_done(t) or t["id"] in plan:
            continue
        plan[t["id"]] = {
            "id": t["id"],
            "name": t.get("name"),
            "list": t.get("list", {}).get("name", ""),
            "url": t.get("url") or f"https://app.clickup.com/t/{t['id']}",
            "first_seen": now.isoformat(timespec="seconds"),
        }
        added = True
    if added:
        try:
            DAILY_PLAN_DIR.mkdir(parents=True, exist_ok=True)
            (DAILY_PLAN_DIR / f"{date_str}.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:
            logger.warning(f"Could not write daily plan {date_str}: {e}")


async def periodic_refresh_loop() -> None:
    while True:
        await asyncio.sleep(PLAN_REFRESH_INTERVAL)
        try:
            await _background_refresh()
        except Exception as e:
            logger.warning(f"Periodic ClickUp refresh failed: {e}")


async def _load_workspace_tasks_from_clickup() -> Optional[List[Dict[str, Any]]]:
    """Loads all open tasks using concurrent page fetches. Returns None unless every page arrived."""
    if not CLICKUP_API_TOKEN or not CLICKUP_WORKSPACE_ID:
        return None

    headers = {"Authorization": CLICKUP_API_TOKEN}
    url = f"https://api.clickup.com/api/v2/team/{CLICKUP_WORKSPACE_ID}/task"
    params = {"include_closed": "false", "subtasks": "true"}
    tasks: Dict[str, Dict[str, Any]] = {}

    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            r0 = await client.get(url, headers=headers, params={**params, "page": 0})
            if r0.status_code != 200:
                logger.warning(f"ClickUp task list failed: HTTP {r0.status_code}")
                return None
            d0 = r0.json()
            tasks.update((t["id"], t) for t in d0.get("tasks", []))

            page_idx = 1
            done = d0.get("last_page") or len(d0.get("tasks", [])) < 100
            while not done:
                resps = await asyncio.gather(
                    *[client.get(url, headers=headers, params={**params, "page": p}) for p in range(page_idx, page_idx + 18)],
                    return_exceptions=True,
                )
                for r in resps:
                    if not isinstance(r, httpx.Response) or r.status_code != 200:
                        logger.warning(f"ClickUp task page failed, discarding partial load: {r!r}")
                        return None
                    data = r.json()
                    page_tasks = data.get("tasks", [])
                    tasks.update((t["id"], t) for t in page_tasks)
                    if data.get("last_page") or len(page_tasks) < 100:
                        done = True
                        break
                page_idx += 18

        return list(tasks.values())
    except Exception as e:
        logger.error(f"Error fetching workspace tasks from ClickUp: {e!r}")
        return None


async def _full_sync() -> bool:
    global _tasks_cache, _delta_since_ms, _last_sync_time
    start_ms = int(time.time() * 1000)
    tasks = await _load_workspace_tasks_from_clickup()
    if not tasks:
        return False
    _tasks_cache = {t["id"]: t for t in tasks}
    # Rewind to the load's start: the next delta repairs whatever changed while pages were arriving.
    _delta_since_ms = start_ms - DELTA_MARGIN_MS
    _last_sync_time = time.time()
    record_daily_plan(tasks)
    return True


async def _delta_sync() -> bool:
    """Applies tasks changed since the last sync to the cache. False if the cache may be behind."""
    global _delta_since_ms, _last_sync_time
    if not CLICKUP_API_TOKEN or _tasks_cache is None:
        return False

    start_ms = int(time.time() * 1000)
    try:
        async with httpx.AsyncClient(timeout=DELTA_TIMEOUT) as client:
            resp = await client.get(
                f"https://api.clickup.com/api/v2/team/{CLICKUP_WORKSPACE_ID}/task",
                headers={"Authorization": CLICKUP_API_TOKEN},
                params={"date_updated_gt": _delta_since_ms, "include_closed": "true", "subtasks": "true", "page": 0},
            )
        if resp.status_code != 200:
            logger.warning(f"ClickUp delta failed: HTTP {resp.status_code}")
            return False
        data = resp.json()
    except Exception as e:
        logger.warning(f"ClickUp delta failed: {e!r}")
        return False

    changed = data.get("tasks", [])
    open_changed = []
    for t in changed:
        if t.get("status", {}).get("type") == "closed":
            _tasks_cache.pop(t["id"], None)
        else:
            _tasks_cache[t["id"]] = t
            open_changed.append(t)
    if open_changed:
        record_daily_plan(open_changed)

    if not data.get("last_page", True) and len(changed) >= 100:
        asyncio.create_task(_background_refresh())  # more changes than one page, delta cannot catch up
        return False

    _delta_since_ms = start_ms - DELTA_MARGIN_MS
    _last_sync_time = time.time()
    return True


async def _background_refresh():
    global _is_refreshing
    if _is_refreshing:
        return
    _is_refreshing = True
    try:
        await _full_sync()
    finally:
        _is_refreshing = False


async def fetch_team_tasks(force_refresh: bool = False) -> List[Dict[str, Any]]:
    """Returns all open tasks across the ClickUp workspace, up to date as of this call when ClickUp answers."""
    if force_refresh or _tasks_cache is None:
        await _full_sync()
    else:
        await _delta_sync()
    return list((_tasks_cache or {}).values())


def tasks_sync_age() -> Optional[float]:
    """Seconds since the cache last confirmed it matches ClickUp; None if it never has."""
    return round(time.time() - _last_sync_time, 1) if _last_sync_time else None


_task_details_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}


async def fetch_task_details(task_id: str) -> Optional[Dict[str, Any]]:
    """Fetches single task details from ClickUp with 30s cache."""
    now = time.time()
    if task_id in _task_details_cache:
        cached_time, cached_data = _task_details_cache[task_id]
        if (now - cached_time) < 30.0:
            return cached_data

    if not CLICKUP_API_TOKEN:
        return None
    url = f"https://api.clickup.com/api/v2/task/{task_id}"
    headers = {"Authorization": CLICKUP_API_TOKEN}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data: Dict[str, Any] = resp.json()
                _task_details_cache[task_id] = (now, data)
                return data
    except Exception as e:
        logger.warning(f"Could not fetch task {task_id}: {e}")
    return None


async def fetch_multiple_tasks(task_ids: List[str]) -> Dict[str, Dict[str, Any]]:
    """Fetches multiple ClickUp tasks concurrently."""
    if not task_ids:
        return {}
    tasks = await asyncio.gather(*[fetch_task_details(tid) for tid in set(task_ids)])
    return {t["id"]: t for t in tasks if t and "id" in t}


def evaluate_task_state(task: Dict[str, Any]) -> tuple[bool, bool, str, Optional[str]]:
    """Returns (is_deferred, is_completed, status_name, date_str)."""
    status_raw = task.get("status", {}).get("status", "open")
    is_completed = status_raw.lower() in ("complete", "completed", "closed", "done")

    now_ts = time.time()
    due_ms = task.get("due_date")
    start_ms = task.get("start_date")

    effective_ts = None
    if due_ms:
        effective_ts = int(due_ms) / 1000.0
    elif start_ms:
        effective_ts = int(start_ms) / 1000.0

    date_str = None
    if effective_ts:
        date_str = datetime.fromtimestamp(effective_ts).strftime("%Y-%m-%d")

    is_deferred = False
    if effective_ts and effective_ts > (now_ts + 7 * 86400):
        is_deferred = True
    elif status_raw.lower() in ("pending", "waiting", "odroczone") and effective_ts and effective_ts > now_ts:
        is_deferred = True
    elif status_raw.lower() in ("pending", "waiting", "odroczone") and not effective_ts:
        is_deferred = True

    return is_deferred, is_completed, status_raw, date_str


async def complete_clickup_task(task_id: str, note: str = "") -> bool:
    """Marks a task as complete and optionally appends a closing comment in ClickUp."""
    if not CLICKUP_API_TOKEN:
        return False
    url = f"https://api.clickup.com/api/v2/task/{task_id}"
    headers = {"Authorization": CLICKUP_API_TOKEN, "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Status names differ per list ("Closed", "complete", "completed", "done", "Done", "closed").
            resp = None
            for status in ("Closed", "complete", "completed", "done", "Done", "closed"):
                resp = await client.put(url, headers=headers, json={"status": status})
                if resp.status_code in (200, 201):
                    break
            if resp is None:
                raise RuntimeError(f"Brak odpowiedzi ClickUp przy zamykaniu zadania {task_id}")
            if resp.status_code in (200, 201):
                if note:
                    comment_url = f"https://api.clickup.com/api/v2/task/{task_id}/comment"
                    await client.post(comment_url, headers=headers, json={"comment_text": f"✅ Zamknięte przez Brain OS CLI:\n{note}"})
                return True
    except Exception as e:
        logger.error(f"Failed to complete task {task_id}: {e}")
    return False
