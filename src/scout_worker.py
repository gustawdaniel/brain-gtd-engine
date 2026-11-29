import asyncio
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
import httpx

from .config import (
    CLICKUP_API_TOKEN,
    CLICKUP_WORKSPACE_ID,
    DATABASE_URL,
    SCOUT_POLL_INTERVAL,
)
from .scout_agent import run_reconnaissance

logger = logging.getLogger("gtd-scout-worker")

WORKER_DB_PATH = Path.home() / ".local" / "share" / "brain-gtd" / "worker_jobs.db"


def is_postgres():
    return bool(DATABASE_URL and ("postgres://" in DATABASE_URL or "postgresql://" in DATABASE_URL))


def init_worker_db():
    if is_postgres():
        try:
            from .db import connect_pg_waiting
            with connect_pg_waiting() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS worker_jobs (
                            task_id TEXT PRIMARY KEY,
                            project_slug TEXT NOT NULL,
                            processed_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                            status TEXT NOT NULL
                        );
                    """)
                conn.commit()
            logger.info("Initialized PostgreSQL worker_jobs table on brain-db.")
            return
        except Exception as e:
            logger.error(f"Failed to initialize PostgreSQL worker_jobs: {e}")

    WORKER_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(WORKER_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_tasks (
                task_id TEXT PRIMARY KEY,
                project_slug TEXT NOT NULL,
                processed_at TEXT NOT NULL,
                status TEXT NOT NULL
            );
        """)


def is_task_processed(task_id: str) -> bool:
    if is_postgres():
        try:
            import psycopg2
            with psycopg2.connect(DATABASE_URL) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM worker_jobs WHERE task_id = %s;", (task_id,))
                    return cur.fetchone() is not None
        except Exception as e:
            logger.error(f"PostgreSQL error checking task {task_id}: {e}")

    if WORKER_DB_PATH.exists():
        with sqlite3.connect(WORKER_DB_PATH) as conn:
            row = conn.execute("SELECT 1 FROM processed_tasks WHERE task_id = ?", (task_id,)).fetchone()
            return row is not None
    return False


def mark_task_processed(task_id: str, project_slug: str, status: str = "completed"):
    if is_postgres():
        try:
            import psycopg2
            with psycopg2.connect(DATABASE_URL) as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO worker_jobs (task_id, project_slug, processed_at, status)
                        VALUES (%s, %s, NOW(), %s)
                        ON CONFLICT (task_id) DO UPDATE SET status = EXCLUDED.status, processed_at = NOW();
                    """, (task_id, project_slug, status))
                conn.commit()
            return
        except Exception as e:
            logger.error(f"PostgreSQL error marking task {task_id}: {e}")

    WORKER_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(WORKER_DB_PATH) as conn:
        conn.execute("""
            INSERT OR REPLACE INTO processed_tasks (task_id, project_slug, processed_at, status)
            VALUES (?, ?, ?, ?);
        """, (task_id, project_slug, datetime.now().isoformat(), status))


async def add_clickup_comment(task_id: str, comment_text: str):
    if not CLICKUP_API_TOKEN:
        return
    url = f"https://api.clickup.com/api/v2/task/{task_id}/comment"
    headers = {"Authorization": CLICKUP_API_TOKEN, "Content-Type": "application/json"}
    payload = {"comment_text": comment_text, "notify_all": False}
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            await client.post(url, headers=headers, json=payload)
        except Exception as e:
            logger.warning(f"Failed to post ClickUp comment: {e}")


async def update_clickup_status(task_id: str, status: str):
    if not CLICKUP_API_TOKEN:
        return
    url = f"https://api.clickup.com/api/v2/task/{task_id}"
    headers = {"Authorization": CLICKUP_API_TOKEN, "Content-Type": "application/json"}
    payload = {"status": status}
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            await client.put(url, headers=headers, json=payload)
        except Exception as e:
            logger.warning(f"Failed to update ClickUp status: {e}")


async def fetch_ai_actionable_tasks() -> List[Dict[str, Any]]:
    """Queries ClickUp for tasks with tag 'ai-actionable' in team workspace."""
    if not CLICKUP_API_TOKEN or not CLICKUP_WORKSPACE_ID:
        return []

    url = f"https://api.clickup.com/api/v2/team/{CLICKUP_WORKSPACE_ID}/task"
    headers = {"Authorization": CLICKUP_API_TOKEN}
    params = {
        "tags[]": ["ai-actionable"],
        "include_closed": "false",
        "order_by": "created",
        "reverse": "true"
    }

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.get(url, headers=headers, params=params)
            if resp.status_code == 200:
                data = resp.json()
                return list(data.get("tasks") or [])
            else:
                logger.warning(f"Failed to fetch ClickUp tasks ({resp.status_code}): {resp.text}")
        except httpx.TransportError as e:
            # Timeout / zerwane połączenie: przejściowe, następny cykl spróbuje ponownie.
            # str(e) bywa pusty (ReadTimeout), dlatego typ w komunikacie.
            logger.warning(f"ClickUp unreachable ({type(e).__name__}: {e}), retrying next cycle")
        except Exception as e:
            logger.error(f"Error fetching ClickUp tasks: {type(e).__name__}: {e!r}")
    return []


def extract_project_slug_from_task(task: Dict[str, Any]) -> str:
    """Finds or guesses project slug from description pattern, tags, or list name."""
    import re
    desc = task.get("description", "")
    match = re.search(r"\*\*Projekt:\*\*\s*`?([a-zA-Z0-9_\-]+)`?", desc)
    if match:
        return match.group(1).lower().replace(" ", "-")

    tags: List[str] = [str(t.get("name", "")).lower() for t in (task.get("tags") or [])]
    for tag in tags:
        if tag not in ("ai-actionable", "gtd-project", "gtd-next_action", "gtd-note") and len(tag) > 2:
            return tag.replace(" ", "-")

    list_name = str((task.get("list") or {}).get("name", "personal")).lower().strip()
    slug = list_name.replace(" ", "-")
    if slug in ("zadania", "inbox", "tasks", "ogolne", ""):
        return "personal"
    return slug


_attempted: set = set()


async def process_task(task: Dict[str, Any]):
    task_id = task.get("id")
    task_name = task.get("name", "Bez nazwy")
    task_desc = task.get("description", "")
    project_slug = extract_project_slug_from_task(task)

    if not task_id or task_id in _attempted or is_task_processed(task_id):
        return
    # Bezpiecznik: każde zadanie najwyżej raz na życie procesu. 2026-11-12 zapis do
    # worker_jobs padał, zadanie wracało co cykl → setki zwiadów, wyszukiwań
    # i komentarzy w ClickUp pod jednym zadaniem.
    _attempted.add(task_id)
    mark_task_processed(task_id, project_slug, status="running")
    if not is_task_processed(task_id):
        logger.error(f"Cannot record task #{task_id} as started; skipping it to avoid a processing loop")
        return

    logger.info(f"Processing AI-actionable task #{task_id} '{task_name}' for project #{project_slug}")
    
    await update_clickup_status(task_id, "in progress")

    # Run Agno reconnaissance in threadpool
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(
            None,
            lambda: run_reconnaissance(
                project_slug=project_slug,
                task_text=task_name,
                context=task_desc
            )
        )
    except Exception:
        mark_task_processed(task_id, project_slug, status="failed")
        logger.exception(f"Reconnaissance failed for task #{task_id}")
        return

    session_cmd = f"brain session {task_id}" if project_slug == "personal" else f"brain session {project_slug}"

    comment = (
        f"🤖 **Zwiad Agno zakończony!**\n\n"
        f"Plik briefu: `doc/projects/{project_slug}/SESSION_BRIEF.md`\n"
        f"Podgląd w WWW: `http://brain/docs/projects/{project_slug}`\n\n"
        f"▶️ **Aby podjąć sesję strategiczną, uruchom w terminalu:**\n"
        f"```bash\n"
        f"{session_cmd}\n"
        f"```\n"
        f"*(lub bezpośrednio zadanie: `brain session {task_id}`)*"
    )
    await add_clickup_comment(task_id, comment)
    await update_clickup_status(task_id, "pending")
    mark_task_processed(task_id, project_slug)
    logger.info(f"Task #{task_id} successfully processed and briefed.")


async def run_worker_loop():
    """Main daemon loop polling for ClickUp actionable tasks."""
    init_worker_db()
    logger.info(f"Starting GTD Agno Worker (poll interval: {SCOUT_POLL_INTERVAL}s)...")
    while True:
        try:
            tasks = await fetch_ai_actionable_tasks()
            for task in tasks:
                task_id = task.get("id")
                if task_id and not is_task_processed(task_id):
                    await process_task(task)
        except asyncio.CancelledError:
            logger.info("GTD Agno Worker loop cancelled.")
            break
        except Exception as e:
            logger.error(f"Error in worker loop: {e}")

        await asyncio.sleep(SCOUT_POLL_INTERVAL)
