import gzip
import json
import logging
import os
import asyncio
import sqlite3
import time
import re
from urllib.parse import parse_qs
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, File, Form, HTTPException, UploadFile, BackgroundTasks, Request, Query, Depends, Header
from fastapi.responses import HTMLResponse, Response, PlainTextResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import markdown
import html

from .db import init_db, save_inbox_item, get_recent_inbox_items, save_telemetry_point, SQLITE_DB_PATH

from .config import (
    PORT,
    PROJECTS_ROOT,
    ENABLE_SCOUT_WORKER,
    SCOUT_POLL_INTERVAL,
    DEEPSEEK_API_KEY,
    CLICKUP_API_TOKEN,
    GROQ_API_KEY,
    TAVILY_API_KEY,
    TZ,
    TZ_NAME,
)
from .scout_worker import run_worker_loop
from .observability import init_error_reporting
from .stt import transcribe_audio
from .router import route_gtd_thought
from .clickup_lists import ensure_ready as clickup_lists_ensure
from .clickup_lists import fetch_available as clickup_lists_available
from .clickup_lists import save_registry as clickup_lists_save
from .clickup_lists import refresh as refresh_clickup_lists_registry
from .clickup_lists import load_entries as clickup_lists_load
from .clickup_lists import config_path as clickup_lists_path
from .clickup_lists import default_key as clickup_lists_default
from .profile import describe as describe_profile, profile
from .profile import save as save_profile
from .profile import Profile as InstallationProfile
from .clickup import (
    create_clickup_task,
    fetch_team_tasks,
    tasks_sync_age,
    fetch_task_details,
    fetch_multiple_tasks,
    evaluate_task_state,
    complete_clickup_task,
    periodic_refresh_loop,
)
from .markdown_store import save_project_note
from .journal import generate_daily_journal, get_journal_prompt, DAYS_ROOT
from .journal_web import (
    read_journal_markdown,
    render_journal_detail,
    render_journal_index,
)
from .mermaid_repair import repair_mermaid_diagram
from .calendar_feed import generate_ical_feed, generate_gcal_web_link
from .google_calendar import (
    check_gcal_status,
    create_calendar_event,
    update_calendar_event,
    list_upcoming_events,
    sync_pending_inbox_to_gcal
)
from .rag import ask_infinite_memory
from .podcast import router as podcast_router
from .location import router as location_router
from .sms import router as sms_router


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("gtd-engine")

# Jak najwcześniej, żeby integracja FastAPI/Starlette objęła całą aplikację.
init_error_reporting()

app = FastAPI(title="Brain GTD Engine API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(podcast_router)
app.include_router(location_router)
app.include_router(sms_router)

# Buffer database for recent inbox items & telemetry
DB_PATH = SQLITE_DB_PATH
init_db()

API_TOKEN = os.getenv("BRAIN_API_TOKEN", "")


@app.on_event("startup")
async def startup_prewarm_cache():
    logger.info("Pre-warming ClickUp workspace tasks cache in background...")
    # Rejestr list (per workspace) bywa niekompletny po świeżej instalacji —
    # dociągamy brakujące ID z API w tle, żeby start silnika nie czekał na sieć.
    asyncio.create_task(clickup_lists_ensure())
    asyncio.create_task(fetch_team_tasks())
    asyncio.create_task(periodic_refresh_loop())
    if ENABLE_SCOUT_WORKER:
        logger.info("Launching GTD Agno Scout Worker loop in background...")
        asyncio.create_task(run_worker_loop())


@app.middleware("http")
async def security_firewall_middleware(request: Request, call_next):
    """Ubija prywatne UI, gdyby silnik kiedykolwiek odpowiedział na publicznym Hoscie.

    Model zaufania (2026-11-12): **auth jest wyłącznie na brzegu** (brama
    `brain-ingest`), a tailnet i sieć Dockera są w pełni zaufane — dlatego
    `API_TOKEN` w domyślnym wdrożeniu jest **pusty** i ta funkcja nic nie
    uwierzytelnia. Zostaje jako bezpiecznik: gdy ktoś wystawi silnik bezpośrednio
    pod publiczną domeną, prywatne UI nie może odpowiedzieć, a gdy token jest
    skonfigurowany (instalacja, która go chce), publiczny Host go wymaga.
    """
    host = request.headers.get("host", "").split(":")[0]
    path = request.url.path

    public_domain = os.getenv("PUBLIC_DOMAIN") or os.getenv("BRAIN_DOMAIN")
    if public_domain and host.endswith(public_domain):
        # Block private web UI and docs from public internet
        if path.startswith(("/docs", "/maps", "/sms", "/topics", "/podcast", "/ask", "/status")):
            return PlainTextResponse("Not Found", status_code=404)

        # Allow health checks
        if path in ("/health", "/api/v1/health"):
            return await call_next(request)

        # Token sprawdzamy tylko wtedy, gdy instalacja go ma. Przy auth-na-brzegu
        # (`API_TOKEN` pusty) nie ma czego porównywać — porównanie z pustym
        # stringiem blokowałoby wszystko, łącznie z ruchem z bramy.
        if API_TOKEN:
            token = request.headers.get("x-brain-token") or request.query_params.get("token")
            if token != API_TOKEN:
                return PlainTextResponse("Unauthorized", status_code=401)

    return await call_next(request)


async def verify_auth(
    request: Request,
    x_brain_token: Optional[str] = Header(None)
):
    """Auth wyłącznie na brzegu: bez `API_TOKEN` wszystko w sieci prywatnej przechodzi.

    Domyślne wdrożenie nie ustawia `BRAIN_API_TOKEN` w kontenerze silnika — perimeter
    to publiczna brama (`apps/brain-ingest`), a tailnet i `brain-net` są zaufane.
    Endpoint zostaje, bo instalacja może świadomie włączyć token (wtedy działa jak
    wcześniej) i bo dzięki temu zmiana modelu to jeden wpis w `.env`, nie refactor.
    """
    if not API_TOKEN:
        return True
    token = x_brain_token or request.query_params.get("token")
    if token != API_TOKEN:
        raise HTTPException(status_code=401, detail="Unauthorized: invalid or missing X-Brain-Token")
    return True


class TextInboxRequest(BaseModel):
    text: str = Field(..., description="Raw text thought or transcribed note")


class LocationTelemetryRequest(BaseModel):
    lat: float
    lon: float
    accuracy: Optional[float] = None
    battery: Optional[float] = None
    moving: Optional[bool] = False
    timestamp: Optional[str] = None


@app.get("/health")
@app.get("/api/v1/health")
def health():
    gcal_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
    has_gcal = False
    if gcal_path and os.path.isfile(gcal_path) and os.path.getsize(gcal_path) > 0:
        has_gcal = True
    else:
        try:
            creds, _ = get_gcal_credentials()
            has_gcal = creds is not None
        except Exception:
            has_gcal = False

    return {
        "status": "ok",
        "service": "brain-gtd-engine",
        "has_deepseek": bool(DEEPSEEK_API_KEY and len(DEEPSEEK_API_KEY) >= 10),
        "has_clickup": bool(CLICKUP_API_TOKEN and len(CLICKUP_API_TOKEN) >= 10),
        "has_groq": bool(GROQ_API_KEY and len(GROQ_API_KEY) >= 10),
        "has_tavily": bool(TAVILY_API_KEY and len(TAVILY_API_KEY) >= 10),
        "has_google_calendar": has_gcal,
    }


@app.get("/api/v1/calendar/status")
def calendar_status():
    """Diagnostyka połączenia z Google Calendar."""
    return check_gcal_status()


@app.get("/api/v1/clickup/lists", dependencies=[Depends(verify_auth)])
def clickup_lists_status():
    """Podgląd rejestru list: co jest, skąd ID i czego brakuje."""
    entries = clickup_lists_load()
    return {
        "file": str(clickup_lists_path()),
        "default": clickup_lists_default(),
        "lists": {
            key: {
                "id": entry.get("id"),
                "name": entry.get("name"),
                "path": entry.get("path"),
                "description": entry.get("description"),
                "aliases": entry.get("aliases") or [],
                "source": entry.get("source", "config"),
            }
            for key, entry in sorted(entries.items())
        },
        "missing_ids": sorted(k for k, v in entries.items() if not v.get("id")),
    }


@app.post("/api/v1/clickup/lists/refresh", dependencies=[Depends(verify_auth)])
async def clickup_lists_refresh(force_descriptions: bool = False):
    """Dociąga z API ClickUp ID, nazwy, ścieżki i opisy list (zapis do pliku instalacji)."""
    result = await refresh_clickup_lists_registry(force_descriptions=force_descriptions)
    return {"status": "ok" if not result.get("error") else "error", **result}


class ClickupListPatch(BaseModel):
    id: Optional[str] = None
    aliases: Optional[List[str]] = None
    description: Optional[str] = None


class ClickupRegistryUpdate(BaseModel):
    """Zapis z kreatora w /setup: klucz -> lista/aliasy/opis, usunięte klucze, domyślny."""

    lists: Dict[str, ClickupListPatch] = Field(default_factory=dict)
    removed: List[str] = Field(default_factory=list)
    default: Optional[str] = None


@app.get("/api/v1/clickup/lists/available", dependencies=[Depends(verify_auth)])
async def clickup_lists_available_endpoint():
    """Listy z workspace klienta — źródło dla kreatora mapowania."""
    try:
        lists = await clickup_lists_available()
    except Exception as err:  # noqa: BLE001 - API na zewnątrz, błąd musi wrócić do UI
        logger.error("ClickUp: nie udało się pobrać list workspace: %s", err)
        raise HTTPException(status_code=502, detail=f"ClickUp API: {err}") from err
    return {"lists": lists, "count": len(lists)}


@app.post("/api/v1/clickup/lists/save", dependencies=[Depends(verify_auth)])
async def clickup_lists_save_endpoint(payload: ClickupRegistryUpdate):
    """Zapisuje rejestr list z kreatora; odrzuca ID, których nie ma w workspace."""
    ids = {str(p.id) for p in payload.lists.values() if p.id}
    if ids:
        try:
            available = {item["id"] for item in await clickup_lists_available()}
        except Exception as err:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"ClickUp API: {err}") from err
        unknown = sorted(ids - available)
        if unknown:
            raise HTTPException(status_code=400, detail=f"Te ID nie istnieją w tym workspace: {', '.join(unknown)}")
    patches = {k: p.model_dump(exclude_unset=True) for k, p in payload.lists.items()}
    try:
        result = clickup_lists_save(patches, payload.removed, payload.default)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err)) from err
    return {"status": "ok", **result}


# ------------------------------------------------------------------------------
# Profil instalacji (personalizacja właściciela) — kreator w /setup.
# Reguła: obraz niesie neutralne wartości, instalacja nadpisuje je plikiem na
# dysku. Panel nie może pisać do obrazu, więc zapis idzie wyłącznie do
# GTD_PROFILE_FILE (src/profile.py).
# ------------------------------------------------------------------------------
@app.get("/api/v1/profile", dependencies=[Depends(verify_auth)])
async def profile_get_endpoint():
    """Skuteczny profil instalacji + ścieżka pliku, który go nadpisuje."""
    return {"status": "ok", **describe_profile()}


@app.post("/api/v1/profile", dependencies=[Depends(verify_auth)])
async def profile_save_endpoint(payload: InstallationProfile):
    """Zapisuje profil instalacji.

    Payload to ten sam model pydantic, którego używa silnik (`src/profile.py`),
    więc FastAPI odrzuca złe typy (422) zanim cokolwiek trafi na dysk — walidacja
    i logika czytają dokładnie ten sam kontrakt.
    """
    return {"status": "ok", **save_profile(payload.model_dump())}


@app.post("/api/v1/voice/inbox", dependencies=[Depends(verify_auth)])
async def process_voice_or_text_inbox(
    text: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None)
):
    """Processes incoming thought from audio file or raw text."""
    raw_text = ""
    audio_duration = None

    if file:
        audio_bytes = await file.read()
        if not audio_bytes:
            raise HTTPException(status_code=400, detail="Empty audio file provided.")
        logger.info(f"Received audio file '{file.filename}' ({len(audio_bytes)} bytes). Transcribing via Groq Whisper...")
        raw_text, audio_duration = await transcribe_audio(
            audio_bytes=audio_bytes,
            filename=file.filename or "recording.wav",
            mime_type=file.content_type or "audio/wav"
        )
    elif text:
        raw_text = text.strip()

    if not raw_text:
        raise HTTPException(status_code=400, detail="No audio file or text provided.")

    logger.info(f"Transcribed raw thought: '{raw_text[:120]}...'")

    # 1. Route with Groq Qwen
    decision = await route_gtd_thought(raw_text)
    item_type = decision.get("type", "note")
    project_slug = decision.get("project_slug", "ogolne")
    project_title = decision.get("project_title", project_slug.capitalize())
    title = decision.get("title", raw_text[:60])
    target = decision.get("target", "human")
    due_date = decision.get("suggested_due_date")
    list_key = decision.get("clickup_list_name", "default")
    markdown_content = decision.get("markdown_content", raw_text)
    summary_notif = decision.get("summary_notification", f"Zapisano: {title}")

    start_dt_str = decision.get("start_datetime")
    end_dt_str = decision.get("end_datetime")

    # 2. Google Calendar = hard landscape only: things that happen at a given hour or on a given day.
    #    Deadlines of next actions and projects never become calendar events.
    gcal_res = {}
    gcal_event_id = None
    gcal_link = None
    start_dt: Optional[datetime] = None
    event_end: Optional[datetime] = None
    if item_type == "calendar" and start_dt_str:
        try:
            start_dt = datetime.fromisoformat(start_dt_str)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=TZ)
            all_day = start_dt.hour == 0 and start_dt.minute == 0 and not end_dt_str
            duration_minutes = 60
            if end_dt_str:
                end_dt_parsed = datetime.fromisoformat(end_dt_str)
                if end_dt_parsed.tzinfo is None:
                    end_dt_parsed = end_dt_parsed.replace(tzinfo=TZ)
                duration_minutes = max(15, int((end_dt_parsed - start_dt).total_seconds() / 60))
            event_end = start_dt + timedelta(days=1) if all_day else start_dt + timedelta(minutes=duration_minutes)

            cal_desc_parts = [
                f"Projekt: {project_slug} ({project_title})",
                f"\nKontekst z głosu:\n{raw_text}",
            ]
            if markdown_content and markdown_content != raw_text:
                cal_desc_parts.append(f"\nNotatka:\n{markdown_content}")

            gcal_res = create_calendar_event(
                title=title,
                description="\n".join(cal_desc_parts),
                start_dt=start_dt,
                duration_minutes=duration_minutes,
                list_name=list_key,
                project_slug=project_slug,
                all_day=all_day
            )
            if gcal_res.get("status") == "created":
                gcal_event_id = gcal_res.get("event_id")
                gcal_link = gcal_res.get("html_link")
                logger.info(f"Created Google Calendar event for '{title}': {gcal_link}")
            else:
                cal_err = gcal_res.get("error") or "Google Calendar nie jest skonfigurowany"
                logger.warning(f"Google Calendar event not created for '{title}': {cal_err}")
        except Exception as e:
            logger.error(f"Error creating Google Calendar event: {e}")

    # 3. ClickUp = lists of actionable things (next actions, projects, waiting for, someday/maybe).
    #    A calendar item gets a task only for verifying its outcome, hidden until the event ends.
    clickup_res = {}
    tags = [f"gtd-{item_type}"]
    if target == "ai_agent" and item_type in ("project", "next_action"):
        tags.append("ai-actionable")

    desc = (
        f"### Kontekst z głosu:\n> {raw_text}\n\n"
        f"**Typ:** `{item_type}` | **Wykonawca:** `{target}`\n"
        f"**Projekt:** `{project_slug}`\n\n"
        f"---\n{markdown_content}"
    )

    if item_type in ("next_action", "project"):
        clickup_res = await create_clickup_task(
            title=title,
            description=desc,
            list_key=list_key,
            priority=2 if target == "ai_agent" else 3,
            tags=tags,
            due_date_str=due_date
        )
        first_action = decision.get("first_next_action")
        if item_type == "project" and first_action and clickup_res.get("task_id"):
            clickup_res["first_next_action"] = await create_clickup_task(
                title=first_action,
                description=f"Pierwsze następne działanie projektu **{title}**.",
                list_key=list_key,
                tags=["gtd-next_action"],
                parent=clickup_res["task_id"]
            )
    elif item_type == "waiting_for":
        waiting_on = decision.get("waiting_on")
        check_date = due_date or (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
        waiting_title = title if title.lower().startswith("czekam") else f"Czekam na: {title}"
        if waiting_on and waiting_on.lower() not in waiting_title.lower():
            waiting_title += f" ({waiting_on})"
        clickup_res = await create_clickup_task(
            title=waiting_title,
            description=desc,
            list_key=list_key,
            tags=tags,
            due_date_str=check_date
        )
    elif item_type == "someday_maybe":
        clickup_res = await create_clickup_task(
            title=title,
            description=desc,
            list_key=list_key,
            priority=4,
            tags=tags
        )
    elif item_type == "calendar":
        if gcal_res.get("status") == "created":
            time_str = f"{start_dt.strftime('%H:%M')} - {event_end.strftime('%H:%M')}" if (start_dt and event_end) else ""
            cal_desc = (
                f"### 📅 Wydarzenie w Google Calendar:\n"
                f"🔗 [{title}]({gcal_link})\n\n"
                f"**Termin:** {start_dt.strftime('%Y-%m-%d') if start_dt else ''} {time_str}\n\n"
                f"{desc}"
            )
            clickup_res = await create_clickup_task(
                title=f"📅 {title}",
                description=cal_desc,
                list_key=list_key,
                tags=["gtd-calendar"],
                start_datetime=start_dt.isoformat() if start_dt else None,
                end_datetime=event_end.isoformat() if event_end else None,
                priority=3,
            )
            summary_notif = f"📅 Dodano do kalendarza: {title} ({time_str or 'cały dzień'})"

            if decision.get("followup_title") and event_end and clickup_res.get("task_id"):
                f_title = decision["followup_title"]
                if not any(f_title.lower().startswith(p) for p in ("weryfikacja", "followup", "spisać", "ustalenia", "podsumować")):
                    f_title = f"Weryfikacja: {f_title}"
                followup_desc = f"Weryfikacja rezultatu wydarzenia **{title}**.\n\n📅 Wydarzenie w kalendarzu: {gcal_link}\n\n" + desc
                await create_clickup_task(
                    title=f_title,
                    description=followup_desc,
                    list_key=list_key,
                    tags=["gtd-followup"],
                    parent=clickup_res["task_id"],
                    start_datetime=event_end.isoformat(),
                    due_date_str=(event_end + timedelta(days=1)).strftime("%Y-%m-%d")
                )
        else:
            # Fallback do ClickUp, gdy kalendarz Google jest nieskonfigurowany lub zwrócił błąd
            cal_err = gcal_res.get("error") or "Kalendarz Google niedostępny"
            fallback_desc = f"⚠️ **Uwaga: Wydarzenie nie trafiło do Google Calendar** ({cal_err}).\n\n" + desc
            clickup_res = await create_clickup_task(
                title=f"📅 {title}",
                description=fallback_desc,
                list_key=list_key,
                tags=["gtd-calendar", "gcal-fallback"],
                start_datetime=start_dt.isoformat() if start_dt else None,
                end_datetime=event_end.isoformat() if event_end else None,
                priority=3,
            )
            summary_notif = f"⚠️ Zapisano w ClickUp (brak Google Calendar): {title}"

    task_url = clickup_res.get("task_url")

    # 3b. Markdown Storage (persist project note or README)
    md_res = save_project_note(
        project_slug=project_slug,
        project_title=project_title,
        note_content=markdown_content,
        task_url=task_url
    )

    # 4. Save to database buffer (PostgreSQL or SQLite fallback)
    usage = decision.get("_usage", {})
    item_id = save_inbox_item(
        raw_text=raw_text,
        item_type=item_type,
        project_slug=project_slug,
        title=title,
        target=target,
        clickup_url=task_url,
        markdown_path=md_res.get("file_path"),
        summary=summary_notif,
        gcal_event_id=gcal_event_id,
        gcal_link=gcal_link,
        start_datetime=start_dt_str if item_type == "calendar" else None,
        end_datetime=end_dt_str if item_type == "calendar" else None,
        audio_duration_s=audio_duration,
        completion_tokens=usage.get("completion_tokens"),
        max_tokens=usage.get("max_tokens")
    )

    return {
        "status": "success",
        "raw_text": raw_text,
        "decision": decision,
        "clickup": clickup_res,
        "calendar": gcal_res,
        "markdown": md_res,
        "notification": summary_notif
    }



@app.get("/api/v1/recent")
async def get_recent_inbox(limit: int = 100):
    """Returns recent processed thoughts with enriched ClickUp live status, Markdown doc URLs, Brief status and session commands.

    Odczyt nie wymaga tokenu: Decision Inbox jest statycznym SPA w bramce i czyta
    ten endpoint bez nagłówka. Zapisy (głos, telemetria) token wymagają.
    """
    rows = get_recent_inbox_items(limit=limit)

    # Extract all ClickUp task IDs to fetch live state concurrently
    task_ids = []
    for r in rows:
        url = r["clickup_url"]
        if url:
            m = re.search(r"/t/([a-zA-Z0-9]+)", url)
            if m:
                task_ids.append(m.group(1))

    cu_map = await fetch_multiple_tasks(task_ids)

    author = profile().display_name()
    result = []
    for r in rows:
        d = dict(r)
        if author:
            d["author"] = author
        raw_slug = d.get("project_slug") or "general"
        slug = raw_slug.lstrip("#").strip().lower()
        d["project_slug"] = slug
        
        # Extract ClickUp Task ID if present
        tid = None
        if d.get("clickup_url"):
            match = re.search(r"/t/([a-zA-Z0-9]+)", d["clickup_url"])
            if match:
                tid = match.group(1)

        d["clickup_id"] = tid
        d["clickup_status"] = None
        d["clickup_date_str"] = None
        d["is_deferred"] = False
        d["is_completed"] = False

        if tid and tid in cu_map:
            cu = cu_map[tid]
            is_def, is_comp, status_raw, date_str = evaluate_task_state(cu)
            d["clickup_status"] = status_raw
            d["clickup_date_str"] = date_str
            d["is_deferred"] = is_def
            d["is_completed"] = is_comp

        # Set session command and direct plain-text URL
        if tid:
            d["session_cmd"] = f"brain session {tid}"
            d["plain_prompt_url"] = f"/api/v1/session/{tid}/plain"
        elif slug:
            d["session_cmd"] = f"brain session {slug}"
            d["plain_prompt_url"] = f"/api/v1/session/{slug}/plain"
        else:
            d["session_cmd"] = "brain tasks"
            d["plain_prompt_url"] = "/api/v1/tasks"

        d["has_brief"] = False
        d["brief_snippet"] = None

        if slug:
            d["doc_url"] = f"/docs/projects/{slug}"
            
            # Check for task-specific brief first
            task_brief_file = PROJECTS_ROOT / slug / "briefs" / f"{tid}.md" if tid else None
            general_brief_file = PROJECTS_ROOT / slug / "SESSION_BRIEF.md"
            
            if task_brief_file and task_brief_file.exists():
                try:
                    content = task_brief_file.read_text(encoding="utf-8")
                    d["has_brief"] = True
                    d["brief_snippet"] = content[:400].strip()
                except Exception:
                    pass
            elif general_brief_file.exists():
                try:
                    content = general_brief_file.read_text(encoding="utf-8")
                    # Only attribute brief to this task if it is an AI agent task or mentions task ID / title
                    is_match = False
                    if d.get("target") == "ai_agent":
                        is_match = True
                    elif tid and tid in content:
                        is_match = True
                    elif d.get("title"):
                        words = [w.lower() for w in re.findall(r'\w+', d["title"]) if len(w) >= 4]
                        if any(w in content.lower() for w in words):
                            is_match = True

                    if is_match:
                        d["has_brief"] = True
                        d["brief_snippet"] = content[:400].strip()
                except Exception:
                    pass

            readme_file = PROJECTS_ROOT / slug / "README.md"
            d["has_readme"] = readme_file.exists()

        result.append(d)
    return result


@app.get("/api/v1/session/{target}/plain", response_class=PlainTextResponse)
@app.get("/api/v1/session/{target}/raw", response_class=PlainTextResponse)
async def get_session_plain_prompt(target: str):
    """Returns pure plain-text session prompt (no HTML/CSS) for Antigravity or Claude Code."""
    target_clean = target.lstrip("#").strip()

    # 1. Check if target is a ClickUp task ID
    cu_task = None
    if len(target_clean) in (7, 8, 9, 10):
        cu_task = await fetch_task_details(target_clean)

    if cu_task and "id" in cu_task:
        task_id = cu_task["id"]
        task_name = cu_task.get("name", "Bez nazwy")
        task_desc = cu_task.get("markdown_description") or cu_task.get("description") or "(Brak szczegółowego opisu)"
        status_name = cu_task.get("status", {}).get("status", "Open")
        list_name = cu_task.get("list", {}).get("name", "Zadania")
        task_url = cu_task.get("url") or f"https://app.clickup.com/t/{task_id}"

        due_ms = cu_task.get("due_date")
        due_str = datetime.fromtimestamp(int(due_ms)/1000.0).strftime("%Y-%m-%d") if due_ms else "Brak"

        # Guess or find project slug
        project_slug = None
        match = re.search(r"(?:\*\*Projekt:\*\*|Projekt:)\s*`?([a-zA-Z0-9_\-]+)`?", task_desc, re.IGNORECASE)
        if match:
            project_slug = match.group(1).lower().replace(" ", "-")
        else:
            for p in PROJECTS_ROOT.iterdir():
                if p.is_dir() and p.name.lower() in list_name.lower():
                    project_slug = p.name
                    break

        proj_ctx = ""
        if project_slug and (PROJECTS_ROOT / project_slug / "README.md").exists():
            readme_text = (PROJECTS_ROOT / project_slug / "README.md").read_text(encoding="utf-8")
            proj_ctx = f"\n------------------------------------------------------------\n📚 KONTEKST PROJEKTU #{project_slug}:\n------------------------------------------------------------\n" + readme_text[:1500]

        # Check for task brief
        brief_ctx = ""
        if project_slug:
            task_brief = PROJECTS_ROOT / project_slug / "briefs" / f"{task_id}.md"
            if task_brief.exists():
                brief_ctx = f"\n------------------------------------------------------------\n🤖 ZWIAD AGNO DLA TEGO ZADANIA:\n------------------------------------------------------------\n" + task_brief.read_text(encoding="utf-8")

        prompt = (
            f"Witaj! Rozpoczynamy sesję wykonawczą nad zadaniem:\n\n"
            f"============================================================\n"
            f"🎯 ZADANIE #{task_id}: {task_name}\n"
            f"============================================================\n\n"
            f"• Status w ClickUp: {status_name}\n"
            f"• Lista: {list_name}\n"
            f"• Termin: {due_str}\n"
            f"• Link ClickUp: {task_url}\n\n"
            f"------------------------------------------------------------\n"
            f"📝 TREŚĆ & WYMAGANIA ZADANIA:\n"
            f"------------------------------------------------------------\n"
            f"{task_desc.strip()}\n"
            f"{proj_ctx}\n"
            f"{brief_ctx}\n"
            f"------------------------------------------------------------\n"
            f"💡 INSTRUKCJA DLA ASYSTENTA AI (Chief of Staff / Architekt):\n"
            f"------------------------------------------------------------\n"
            f"Działaj jako mój inżynieryjny sparring-partner i Chief of Staff.\n"
            f"1. Przeanalizuj cel tego zadania i zaproponuj optymalne podejście do realizacji.\n"
            f"2. Jeśli potrzebne są decyzje projektowe — sformułuj 2-3 opcje z konkretną rekomendacją.\n"
            f"3. Przeprowadźmy wdrożenie krok po kroku i przygotujmy notatkę z podsumowaniem do zamknięcia zadania w ClickUp.\n"
        )
        return PlainTextResponse(content=prompt, media_type="text/plain; charset=utf-8")

    # 2. Otherwise treat as Project Slug
    slug = target_clean.lower()
    proj_dir = PROJECTS_ROOT / slug
    if not proj_dir.exists():
        return PlainTextResponse(
            content=f"Błąd: Nie znaleziono zadania ClickUp ani katalogu projektu dla identyfikatora '{target}'.",
            status_code=404,
            media_type="text/plain; charset=utf-8"
        )

    readme_file = proj_dir / "README.md"
    readme_text = readme_file.read_text(encoding="utf-8") if readme_file.exists() else "(Brak pliku README.md)"

    brief_file = proj_dir / "SESSION_BRIEF.md"
    brief_text = ""
    if brief_file.exists():
        brief_text = f"\n------------------------------------------------------------\n⚡ BRIEF ZWIADOWCZY AGNO:\n------------------------------------------------------------\n" + brief_file.read_text(encoding="utf-8")

    # Get active tasks matching project
    all_tasks = await fetch_team_tasks()
    proj_tasks = []
    for t in all_tasks:
        t_desc = (t.get("description") or "").lower()
        t_list = (t.get("list", {}).get("name") or "").lower()
        t_name = (t.get("name") or "").lower()
        if (slug in t_list or 
            f"projekt: {slug}" in t_desc or 
            f"#{slug}" in t_desc or 
            slug in t_name):
            st = t.get("status", {}).get("status", "").lower()
            if st not in ("complete", "completed", "closed"):
                due = t.get("due_date")
                due_s = datetime.fromtimestamp(int(due)/1000.0).strftime("%Y-%m-%d") if due else "Brak"
                proj_tasks.append(f"- [#{t['id']}] {t.get('name')} (Termin: {due_s}) — https://app.clickup.com/t/{t['id']}")

    tasks_block = "\n".join(proj_tasks) if proj_tasks else "(Brak aktywnych otwartych zadań w ClickUp dla tego projektu)"

    prompt = (
        f"Witaj! Rozpoczynamy strategiczną sesję roboczą nad projektem #{slug}.\n\n"
        f"============================================================\n"
        f"🚀 PROJEKT: #{slug}\n"
        f"============================================================\n\n"
        f"• Ścieżka lokalna: doc/projects/{slug}\n"
        f"• Dokumentacja WWW: http://docs/projects/{slug}\n\n"
        f"------------------------------------------------------------\n"
        f"📋 AKTYWNE ZADANIA Z CLICKUP DLA TEGO PROJEKTU ({len(proj_tasks)}):\n"
        f"------------------------------------------------------------\n"
        f"{tasks_block}\n\n"
        f"------------------------------------------------------------\n"
        f"📚 KONTEKST PROJEKTU (README.md):\n"
        f"------------------------------------------------------------\n"
        f"{readme_text[:2500]}\n"
        f"{brief_text}\n"
        f"------------------------------------------------------------\n"
        f"💡 INSTRUKCJA DLA ASYSTENTA AI (Chief of Staff / Architekt):\n"
        f"------------------------------------------------------------\n"
        f"Działaj jako Chief of Staff i główny architekt dla projektu #{slug}.\n"
        f"1. Zapoznaj się z powyższym kontekstem i priorytetami zadań.\n"
        f"2. Zaproponuj agendę i podział prac w bieżącej sesji.\n"
        f"3. Przejdźmy do realizacji pierwszego kroku.\n"
    )
    return PlainTextResponse(content=prompt, media_type="text/plain; charset=utf-8")


DONE_STATUSES = ("complete", "completed", "closed", "done")


def _json_response(request: Request, payload: dict) -> Response:
    """JSON response, gzipped when accepted: the task list is megabytes over Tailscale otherwise."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", ""):
        body = gzip.compress(body, compresslevel=1)
        headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type="application/json", headers=headers)


@app.get("/api/v1/tasks")
async def get_clickup_tasks_api(request: Request, all: bool = False, slim: bool = False):
    """Returns live ClickUp tasks categorized for CLI and Web Inbox. slim=true omits descriptions."""
    tasks = await fetch_team_tasks(force_refresh=True if all else False)
    now_ts = time.time()
    end_of_today = datetime.now().replace(hour=23, minute=59, second=59).timestamp()

    active = []
    urgent_today = []
    this_week = []
    ai_actionable = []
    no_due_date = []
    deferred = []
    waiting_for = []
    someday_maybe = []

    for t in tasks:
        status = t.get("status", {}).get("status", "open")
        # Some lists use a custom (non-closed) "completed" status, so ClickUp still returns them.
        if status.lower() in DONE_STATUSES:
            continue
        tags = [x["name"] for x in t.get("tags", [])]
        due_ms = t.get("due_date")
        due_ts = int(due_ms) / 1000.0 if due_ms else None
        start_ms = t.get("start_date")
        start_ts = int(start_ms) / 1000.0 if start_ms else None

        # Tickler: a task with a future start date (e.g. follow-up after a calendar event)
        # stays out of the current lists until then.
        is_def = False
        if start_ts and start_ts > now_ts:
            is_def = True
        elif due_ts and due_ts > (now_ts + 7 * 86400):
            is_def = True
        elif status.lower() == "pending" and due_ts and due_ts > now_ts:
            is_def = True

        t_item = {
            "id": t["id"],
            "name": t.get("name"),
            "status": status,
            "list": t.get("list", {}).get("name", "Zadania"),
            "list_id": t.get("list", {}).get("id"),
            "due_date": due_ts,
            "due_date_str": datetime.fromtimestamp(due_ts).strftime("%Y-%m-%d") if due_ts else None,
            "start_date_str": datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d %H:%M") if start_ts else None,
            "tags": tags,
            "url": t.get("url") or f"https://app.clickup.com/t/{t['id']}",
            "is_deferred": is_def,
            "is_ai_actionable": "ai-actionable" in tags
        }
        if not slim:
            t_item["description"] = t.get("description") or ""

        if "gtd-someday_maybe" in tags:
            someday_maybe.append(t_item)
        elif "gtd-waiting_for" in tags:
            waiting_for.append(t_item)
        elif is_def:
            deferred.append(t_item)
        else:
            active.append(t_item)
            if t_item["is_ai_actionable"]:
                ai_actionable.append(t_item)
            if due_ts and due_ts <= end_of_today:
                urgent_today.append(t_item)
            elif due_ts and due_ts <= (now_ts + 7 * 86400):
                this_week.append(t_item)
            elif not due_ts:
                no_due_date.append(t_item)

    return _json_response(request, {
        "synced_age_s": tasks_sync_age(),
        "active_count": len(active),
        "urgent_today": urgent_today,
        "this_week": this_week,
        "ai_actionable": ai_actionable,
        "no_due_date": no_due_date,
        "active": active,
        "waiting_for": waiting_for,
        "someday_maybe": someday_maybe,
        "deferred": deferred,
        "deferred_count": len(deferred)
    })


@app.post("/api/v1/tasks/{task_id}/complete")
async def complete_task_endpoint(task_id: str, note: str = ""):
    """Marks a task as completed in ClickUp via REST API."""
    ok = await complete_clickup_task(task_id, note)
    return {"success": ok, "task_id": task_id}


@app.get("/api/v1/tasks/{task_id}")
async def get_single_task_endpoint(task_id: str):
    """Fetches details for a single ClickUp task via GTD Engine."""
    clean_id = task_id.lstrip("#").strip()
    data = await fetch_task_details(clean_id)
    if not data:
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found in ClickUp")
    return data


@app.get("/api/v1/projects", dependencies=[Depends(verify_auth)])
def get_projects_registry():
    """Zwraca rejestr aktywnych projektów instalacji."""
    from .projects import get_all_projects

    raw_projects = get_all_projects()
    normalized = {}
    for slug, p in raw_projects.items():
        if not isinstance(p, dict):
            continue
        proj_copy = dict(p)
        if "clickup" in proj_copy and isinstance(proj_copy["clickup"], dict):
            cu = dict(proj_copy["clickup"])
            if "list_id" in cu and cu["list_id"] is not None:
                cu["list_id"] = str(cu["list_id"])
            proj_copy["clickup"] = cu
        normalized[slug] = proj_copy
    return {"projects": normalized}


@app.get("/api/v1/projects/{project_slug}/note", dependencies=[Depends(verify_auth)])
def get_project_note_data(project_slug: str):
    """Returns raw markdown notes and formatted HTML for a project."""
    slug_clean = project_slug.lstrip("#").strip().lower()
    file_path = PROJECTS_ROOT / slug_clean / "README.md"
    if not file_path.exists():
        return {
            "slug": slug_clean,
            "title": f"#{slug_clean}",
            "has_readme": False,
            "markdown": f"# #{slug_clean}\n\nBrak pliku README.md dla tego projektu.",
            "html": f"<p style='color: #94a3b8; font-style: italic;'>Brak pliku README.md dla projektu <strong>#{html.escape(slug_clean)}</strong>.</p>"
        }

    with open(file_path, "r", encoding="utf-8") as f:
        md_text = f.read()

    rendered = markdown.markdown(md_text, extensions=["tables", "fenced_code", "nl2br"])
    return {
        "slug": slug_clean,
        "title": f"#{slug_clean}",
        "has_readme": True,
        "markdown": md_text,
        "html": rendered
    }


@app.get("/docs/projects/{project_slug}", response_class=HTMLResponse)
def view_project_markdown(project_slug: str):
    """Renders formatted project markdown notes as a responsive web page."""
    slug_clean = project_slug.lstrip("#").strip().lower()
    file_path = PROJECTS_ROOT / slug_clean / "README.md"
    if not file_path.exists():
        # Fallback to search if any README exists
        raise HTTPException(status_code=404, detail=f"Brak dokumentacji dla projektu '{slug_clean}'.")

    with open(file_path, "r", encoding="utf-8") as f:
        md_text = f.read()

    html_body = markdown.markdown(md_text, extensions=["tables", "fenced_code", "nl2br"])

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Brain Docs — {project_slug}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg: #090b10;
      --card-bg: #121620;
      --text: #e2e8f0;
      --text-muted: #94a3b8;
      --accent: #6366f1;
      --border: rgba(255, 255, 255, 0.08);
    }}
    body {{
      font-family: 'Inter', sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
      margin: 0;
      padding: 16px;
    }}
    .container {{
      max-width: 760px;
      margin: 0 auto;
      background: var(--card-bg);
      padding: 24px;
      border-radius: 16px;
      border: 1px solid var(--border);
      box-shadow: 0 8px 32px rgba(0, 0, 0, 0.4);
    }}
    header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 24px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }}
    .back-btn {{
      color: #818cf8;
      text-decoration: none;
      font-size: 13px;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }}
    .tag {{
      background: rgba(99, 102, 241, 0.15);
      color: #818cf8;
      border: 1px solid rgba(99, 102, 241, 0.3);
      padding: 4px 10px;
      border-radius: 12px;
      font-size: 12px;
      font-weight: 600;
    }}
    h1, h2, h3 {{ color: #ffffff; }}
    h1 {{ font-size: 22px; margin-top: 0; }}
    h2 {{ font-size: 17px; border-bottom: 1px solid var(--border); padding-bottom: 6px; margin-top: 24px; }}
    h3 {{ font-size: 14px; margin-top: 18px; color: #a5b4fc; }}
    a {{ color: #60a5fa; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    code {{
      font-family: 'JetBrains Mono', monospace;
      background: rgba(255, 255, 255, 0.06);
      padding: 2px 6px;
      border-radius: 4px;
      font-size: 13px;
    }}
    pre {{
      background: #090b10;
      border: 1px solid var(--border);
      padding: 14px;
      border-radius: 8px;
      overflow-x: auto;
    }}
    blockquote {{
      border-left: 3px solid var(--accent);
      margin: 12px 0;
      padding: 6px 14px;
      background: rgba(99, 102, 241, 0.05);
      border-radius: 0 8px 8px 0;
      color: var(--text-muted);
    }}
    hr {{
      border: none;
      border-top: 1px solid var(--border);
      margin: 20px 0;
    }}
    ul, ol {{ padding-left: 20px; }}
    li {{ margin-bottom: 6px; }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <a href="javascript:history.back()" class="back-btn">← Wróć</a>
      <span class="tag">#{project_slug}</span>
    </header>
    <main>
      {html_body}
    </main>
  </div>
</body>
</html>"""


@app.get("/docs/projects", response_class=HTMLResponse)
def list_projects_markdown():
    """Lists all available project documentation READMEs."""
    projects = []
    if PROJECTS_ROOT.exists():
        for p in sorted(PROJECTS_ROOT.iterdir()):
            if p.is_dir() and (p / "README.md").exists():
                projects.append(p.name)

    items_html = "".join([f"<li><a href='/docs/projects/{p}'>📁 #{p}</a></li>" for p in projects])

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Brain Docs — Indeks Projektów</title>
  <style>
    body {{ font-family: sans-serif; background: #090b10; color: #e2e8f0; padding: 24px; }}
    .container {{ max-width: 600px; margin: 0 auto; }}
    h1 {{ color: #fff; font-size: 20px; }}
    ul {{ list-style: none; padding: 0; }}
    li {{ margin: 10px 0; }}
    a {{ color: #818cf8; text-decoration: none; font-size: 16px; }}
  </style>
</head>
<body>
  <div class="container">
    <h1>📚 Brain Knowledge Base — Projekty</h1>
    <ul>{items_html}</ul>
  </div>
</body>
</html>"""


def save_location_point(
    lat: float,
    lon: float,
    accuracy: Optional[float] = None,
    battery: Optional[float] = None,
    speed: Optional[float] = None,
    moving: bool = False,
    raw_payload: Optional[Dict[str, Any]] = None,
    recorded_at: Optional[Any] = None
):
    save_telemetry_point(
        lat=float(lat),
        lon=float(lon),
        accuracy=accuracy,
        battery=battery,
        speed=speed,
        moving=moving,
        raw_payload=raw_payload,
        recorded_at=recorded_at
    )


@app.post("/api/v1/telemetry/location", dependencies=[Depends(verify_auth)])
async def ingest_location_telemetry(request: Request):
    """Receives background location & movement telemetry from GTD Companion or third-party apps."""
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    items = data if isinstance(data, list) else [data]
    saved_count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        # OwnTracks payload format
        if item.get("_type") == "location":
            lat = item.get("lat")
            lon = item.get("lon")
            if lat is not None and lon is not None:
                acc = item.get("acc")
                batt_raw = item.get("batt")
                battery = (float(batt_raw) / 100.0) if batt_raw is not None else None
                vel = item.get("vel", 0) or 0
                mode = item.get("m", 1)
                moving = (vel > 2) or (mode == 2)
                tst = item.get("tst")
                rec_at = tst
                save_location_point(lat=lat, lon=lon, accuracy=acc, battery=battery, speed=float(vel) if vel is not None else None, moving=moving, raw_payload=item, recorded_at=rec_at)
                saved_count += 1
        # Standard LocationTelemetryRequest payload format
        elif "lat" in item and "lon" in item:
            lat = item.get("lat")
            lon = item.get("lon")
            if lat is None or lon is None:
                continue
            acc = item.get("accuracy")
            battery = item.get("battery")
            speed = item.get("speed")
            moving = bool(item.get("moving", False))
            rec_at = item.get("timestamp")
            if "source" not in item:
                item["source"] = "companion"
            save_location_point(lat=lat, lon=lon, accuracy=acc, battery=battery, speed=float(speed) if speed is not None else None, moving=moving, raw_payload=item, recorded_at=rec_at)
            saved_count += 1

    user_agent = request.headers.get("user-agent", "").lower()
    if "owntracks" in user_agent:
        return []
    return {"status": "ok", "saved_points": saved_count}


@app.post("/owntracks", dependencies=[Depends(verify_auth)])
@app.post("/api/v1/telemetry/owntracks", dependencies=[Depends(verify_auth)])
async def ingest_owntracks(request: Request):
    """Native OwnTracks HTTP mode endpoint (Android / iOS). Returns [] as required by OwnTracks specification."""
    try:
        data = await request.json()
    except Exception:
        return []

    items = data if isinstance(data, list) else [data]
    for item in items:
        if isinstance(item, dict) and item.get("_type") == "location":
            item["source"] = "owntracks"
            lat = item.get("lat")
            lon = item.get("lon")
            if lat is not None and lon is not None:
                acc = item.get("acc")
                batt_raw = item.get("batt")
                battery = (float(batt_raw) / 100.0) if batt_raw is not None else None
                vel = item.get("vel", 0) or 0
                mode = item.get("m", 1)
                moving = (vel > 2) or (mode == 2)
                tst = item.get("tst")
                rec_at = tst
                save_location_point(lat=lat, lon=lon, accuracy=acc, battery=battery, speed=float(vel) if vel is not None else None, moving=moving, raw_payload=item, recorded_at=rec_at)
    return []


@app.get("/gpslogger", dependencies=[Depends(verify_auth)])
@app.post("/gpslogger", dependencies=[Depends(verify_auth)])
@app.get("/api/v1/telemetry/gpslogger", dependencies=[Depends(verify_auth)])
@app.post("/api/v1/telemetry/gpslogger", dependencies=[Depends(verify_auth)])
async def ingest_gpslogger(
    request: Request,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    accuracy: Optional[float] = None,
    battery: Optional[float] = None,
    speed: Optional[float] = None,
    time: Optional[str] = None
):
    """Receives location telemetry from GPSLogger for Android (query params, form or JSON body, also %ALL)."""
    raw_payload = dict(request.query_params) if request.query_params else {}
    raw_payload["source"] = "gpslogger"
    if request.method == "POST":
        try:
            raw_body = (await request.body()).decode("utf-8", "replace").strip()
            try:
                body = json.loads(raw_body) if raw_body else {}
            except ValueError:
                # Domyślne body GPSLoggera to formularz: lat=%LAT&lon=%LON&...
                body = {k: v[-1] for k, v in parse_qs(raw_body).items()}
            if isinstance(body, dict):
                raw_payload.update(body)
                raw_payload["source"] = "gpslogger"
        except Exception:
            pass

    # Nazwy z placeholdera %ALL (acc, spd, batt…) są krótsze niż te z naszego URL-a.
    def pick(*keys):
        for k in keys:
            if raw_payload.get(k) not in (None, ""):
                return raw_payload[k]
        return None

    lat = pick("lat")
    lon = pick("lon")
    accuracy = pick("accuracy", "acc")
    battery = pick("battery", "batt")
    speed = pick("speed", "spd")
    time = pick("time", "timestamp")

    if lat is not None and lon is not None:
        batt_val = None
        if battery is not None:
            batt_val = float(battery) / 100.0 if float(battery) > 1.0 else float(battery)
        moving = (float(speed) > 1.0) if speed is not None else False
        rec_time = time

        save_location_point(
            lat=float(lat),
            lon=float(lon),
            accuracy=float(accuracy) if accuracy not in (None, "") else None,
            battery=batt_val,
            speed=float(speed) if speed is not None else None,
            moving=moving,
            raw_payload=raw_payload,
            recorded_at=rec_time
        )
        return {"status": "ok"}
    return {"status": "error", "message": "Missing lat or lon parameter"}


@app.get("/traccar", dependencies=[Depends(verify_auth)])
@app.post("/traccar", dependencies=[Depends(verify_auth)])
@app.get("/api/v1/telemetry/traccar", dependencies=[Depends(verify_auth)])
@app.post("/api/v1/telemetry/traccar", dependencies=[Depends(verify_auth)])
async def ingest_traccar(
    request: Request,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    accuracy: Optional[float] = None,
    batt: Optional[float] = None,
    speed: Optional[float] = None,
    timestamp: Optional[str] = None
):
    """Receives location telemetry from Traccar Client (OsmAnd / Traccar protocol, query, form or JSON)."""
    raw_payload = dict(request.query_params) if request.query_params else {}
    raw_payload["source"] = "traccar"
    if request.method == "POST":
        try:
            raw_body = (await request.body()).decode("utf-8", "replace").strip()
            try:
                body = json.loads(raw_body) if raw_body else {}
            except ValueError:
                body = {k: v[-1] for k, v in parse_qs(raw_body).items()}
            if isinstance(body, dict):
                raw_payload.update(body)
                raw_payload["source"] = "traccar"
        except Exception:
            pass

    def pick(*keys):
        for k in keys:
            if raw_payload.get(k) not in (None, ""):
                return raw_payload[k]
        return None

    lat_val = pick("lat", "latitude")
    lon_val = pick("lon", "lng", "longitude")
    accuracy_val = pick("accuracy", "acc", "hdop")
    batt_val = pick("batt", "battery")
    speed_val = pick("speed", "spd")
    rec_time = pick("timestamp", "time")

    if lat_val is not None and lon_val is not None:
        battery_calc = None
        if batt_val is not None:
            battery_calc = float(batt_val) / 100.0 if float(batt_val) > 1.0 else float(batt_val)
        moving = (float(speed_val) > 1.0) if speed_val is not None else False

        save_location_point(
            lat=float(lat_val),
            lon=float(lon_val),
            accuracy=float(accuracy_val) if accuracy_val not in (None, "") else None,
            battery=battery_calc,
            speed=float(speed_val) if speed_val is not None else None,
            moving=moving,
            raw_payload=raw_payload,
            recorded_at=rec_time
        )
        return {"status": "ok"}
    return {"status": "error", "message": "Missing lat/lon"}


@app.post("/api/v1/journal/generate")
async def trigger_daily_journal(date: Optional[str] = None, force: bool = False):
    """Generates or updates Autonomous Daily Journal for specified date (YYYY-MM-DD) or today."""
    try:
        res = await generate_daily_journal(date, force=force)
        return res
    except ValueError as ve:
        logger.warning(f"Rejected premature daily journal generation: {ve}")
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Failed to generate daily journal: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/journal/prompt", response_class=PlainTextResponse)
async def get_daily_journal_prompt(date: Optional[str] = None):
    """Builds and returns the full rich prompt for AI analysis (Claude, Gemini, DeepSeek)."""
    try:
        prompt_text = await get_journal_prompt(date)
        return PlainTextResponse(content=prompt_text, media_type="text/plain; charset=utf-8")
    except Exception as e:
        logger.error(f"Failed to build daily journal prompt: {e}")
        raise HTTPException(status_code=500, detail=str(e))


def _journal_prefixes(request: Request):
    """Return (public link prefix, API prefix) for the current journal mount."""
    forwarded = (
        request.headers.get("x-forwarded-prefix", "").split(",")[0].strip().rstrip("/")
    )
    if forwarded and not re.fullmatch(r"/[A-Za-z0-9._~/-]*", forwarded):
        forwarded = ""
    return (forwarded or "/docs/days", forwarded)


class MermaidRepairRequest(BaseModel):
    code: str
    error: str = ""


@app.post("/api/v1/journal/mermaid/repair")
async def repair_mermaid_endpoint(req: MermaidRepairRequest):
    """Repairs a broken Mermaid diagram with DeepSeek (cached per source+error)."""
    if not req.code.strip():
        raise HTTPException(status_code=400, detail="Puste źródło diagramu.")
    if len(req.code) > 20000:
        raise HTTPException(
            status_code=413, detail="Diagram jest zbyt duży (limit 20 000 znaków)."
        )
    fixed, source, detail = await repair_mermaid_diagram(req.code, req.error)
    return {"fixed": fixed, "source": source, "detail": detail}


@app.get("/docs/days/{date_str}", response_class=HTMLResponse)
@app.get("/journal/{date_str}", response_class=HTMLResponse)
def view_daily_journal(date_str: str, request: Request):
    """Renders formatted daily journal markdown note as a responsive web page."""
    public_prefix, api_prefix = _journal_prefixes(request)
    if not request.headers.get("x-forwarded-prefix") and request.url.path.startswith("/journal"):
        public_prefix = "/journal"
    try:
        return render_journal_detail(
            DAYS_ROOT, date_str, public_prefix=public_prefix, api_prefix=api_prefix
        )
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Brak dziennika dla dnia '{date_str}'.")


@app.get("/docs/days/{date_str}/raw", response_class=PlainTextResponse)
@app.get("/journal/{date_str}/raw", response_class=PlainTextResponse)
def raw_daily_journal(date_str: str):
    """Returns the raw Markdown source of one daily journal."""
    try:
        content = read_journal_markdown(DAYS_ROOT, date_str)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail=f"Brak dziennika dla dnia '{date_str}'.")
    return PlainTextResponse(content, media_type="text/markdown; charset=utf-8")


@app.get("/docs/days", response_class=HTMLResponse)
@app.get("/journal", response_class=HTMLResponse)
def list_daily_journals(request: Request):
    """Lists all available daily journals as a browsable card index."""
    public_prefix, api_prefix = _journal_prefixes(request)
    if not request.headers.get("x-forwarded-prefix") and request.url.path.startswith("/journal"):
        public_prefix = "/journal"
    return render_journal_index(
        DAYS_ROOT, public_prefix=public_prefix, api_prefix=api_prefix
    )


@app.get("/api/v1/calendar/events.ics")
@app.get("/calendar.ics")
async def get_calendar_feed():
    """Returns standard RFC 5545 iCalendar feed for Google Calendar / Apple Calendar subscription."""
    ical_content = await generate_ical_feed()
    return Response(content=ical_content, media_type="text/calendar")


class AgentDispatchRequest(BaseModel):
    task_id: Optional[str] = None
    project_slug: str
    task: str


@app.post("/api/v1/agent/dispatch")
async def dispatch_agent_task(req: AgentDispatchRequest, background_tasks: BackgroundTasks):
    """Triggers autonomous background scout/reconnaissance worker on-demand or via ClickUp webhook."""
    logger.info(f"Received agent dispatch for project '{req.project_slug}': '{req.task}'")

    async def _run_worker():
        worker_venv = Path.home() / "pro" / "brain" / "apps" / "gtd-worker" / ".venv" / "bin" / "python3"
        worker_dir = Path.home() / "pro" / "brain" / "apps" / "gtd-worker"
        cmd = [
            str(worker_venv),
            "-m", "src.worker",
            "--project", req.project_slug,
            "--task", req.task
        ]
        import asyncio
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(worker_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode == 0:
            logger.info(f"Agent dispatch finished successfully for '{req.project_slug}'.")
        else:
            logger.error(f"Agent dispatch failed: {stderr.decode()}")

    background_tasks.add_task(_run_worker)
    return {"status": "dispatched", "project_slug": req.project_slug, "task": req.task}


@app.get("/api/v1/calendar/status")
def get_calendar_integration_status():
    """Returns status of Google Calendar API integration."""
    return check_gcal_status()


class CreateEventRequest(BaseModel):
    title: str
    description: Optional[str] = ""
    start_iso: str  # YYYY-MM-DDTHH:MM:SS
    duration_minutes: Optional[int] = 60
    recurrence: Optional[List[str]] = None  # e.g. ["RRULE:FREQ=WEEKLY;UNTIL=20270124T235959Z"]
    location: Optional[str] = None


@app.get("/api/v1/calendar/events")
def get_gcal_events(limit: int = 10):
    """Lists upcoming events from the target Google Calendar."""
    return {"events": list_upcoming_events(max_results=limit)}


@app.post("/api/v1/calendar/events")
def create_gcal_event(req: CreateEventRequest):
    """Creates a native event in Google Calendar via API."""
    try:
        dt = datetime.fromisoformat(req.start_iso)
        return create_calendar_event(
            title=req.title,
            description=req.description or "",
            start_dt=dt,
            duration_minutes=req.duration_minutes or 60,
            recurrence=req.recurrence,
            location=req.location
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


class UpdateEventRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    start_iso: Optional[str] = None  # YYYY-MM-DDTHH:MM:SS
    duration_minutes: Optional[int] = None


@app.patch("/api/v1/calendar/events/{event_id}")
def patch_gcal_event(event_id: str, req: UpdateEventRequest):
    """Updates an existing Google Calendar event (only provided fields)."""
    try:
        dt = datetime.fromisoformat(req.start_iso) if req.start_iso else None
        result = update_calendar_event(
            event_id=event_id,
            title=req.title,
            description=req.description,
            start_dt=dt,
            duration_minutes=req.duration_minutes
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    if result.get("status") == "error":
        raise HTTPException(status_code=502, detail=result.get("error"))
    return result


@app.post("/api/v1/calendar/sync")
def sync_calendar_events():
    """Syncs pending actionable thoughts and ClickUp tasks to Google Calendar."""
    synced = sync_pending_inbox_to_gcal(DB_PATH)
    return {
        "status": "success",
        "synced_count": len(synced),
        "synced_events": synced
    }




class RagAskRequest(BaseModel):
    query: str


@app.post("/api/v1/rag/ask")
async def rag_ask_endpoint(req: RagAskRequest):
    """RAG Infinite Memory Q&A over 58,000+ past messages and window activities."""
    if not req.query.strip():
        raise HTTPException(status_code=400, detail="Zapytanie nie może być puste.")
    return await ask_infinite_memory(req.query.strip())


@app.get("/docs/ask", response_class=HTMLResponse)
@app.get("/ask", response_class=HTMLResponse)
@app.get("/rag", response_class=HTMLResponse)
def view_rag_chat_ui():
    """Interactive dark-mode Web UI for Infinite Memory Q&A."""
    return """<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Brain Infinite Memory — Czat z Życiem</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #090b10;
      --card: #121620;
      --accent: #8b5cf6;
      --text: #e2e8f0;
      --text-muted: #94a3b8;
      --border: rgba(255, 255, 255, 0.08);
    }
    body {
      font-family: 'Inter', sans-serif;
      background: var(--bg);
      color: var(--text);
      margin: 0;
      padding: 20px;
      display: flex;
      flex-direction: column;
      align-items: center;
    }
    .wrapper {
      width: 100%;
      max-width: 820px;
    }
    header {
      margin-bottom: 24px;
      text-align: center;
    }
    h1 {
      font-size: 24px;
      margin: 0 0 8px 0;
      color: #fff;
    }
    p.subtitle {
      color: var(--text-muted);
      font-size: 14px;
      margin: 0;
    }
    .search-box {
      display: flex;
      gap: 10px;
      margin-bottom: 24px;
    }
    input {
      flex: 1;
      padding: 14px 18px;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      color: #fff;
      font-size: 16px;
      outline: none;
      transition: border-color 0.2s;
    }
    input:focus {
      border-color: var(--accent);
    }
    button {
      padding: 14px 24px;
      background: var(--accent);
      color: #fff;
      font-weight: 600;
      border: none;
      border-radius: 12px;
      cursor: pointer;
      font-size: 15px;
      transition: opacity 0.2s;
    }
    button:disabled {
      opacity: 0.5;
      cursor: not-allowed;
    }
    .result-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 24px;
      line-height: 1.6;
      display: none;
    }
    .answer {
      font-size: 15px;
      white-space: pre-wrap;
    }
    .sources {
      margin-top: 24px;
      padding-top: 16px;
      border-top: 1px solid var(--border);
    }
    .sources h3 {
      font-size: 13px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--text-muted);
      margin: 0 0 10px 0;
    }
    .source-item {
      font-size: 13px;
      margin-bottom: 8px;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .badge {
      background: rgba(139, 92, 246, 0.2);
      color: #a78bfa;
      padding: 2px 8px;
      border-radius: 6px;
      font-weight: 600;
      font-size: 11px;
    }
    a { color: #38bdf8; text-decoration: none; }
    a:hover { text-decoration: underline; }
  </style>
</head>
<body>
  <div class="wrapper">
    <header>
      <h1>🧠 Brain Infinite Memory Q&A</h1>
      <p class="subtitle">Przeszukuj semantycznie ponad 58 000 wiadomości z ChatGPT, Claude, Antigravity i okien</p>
    </header>
    <div class="search-box">
      <input type="text" id="queryInput" placeholder="Np. Jakie decyzje podjąłem odnośnie bazy wektorowej dla Brain?" onkeydown="if(event.key==='Enter') doAsk()">
      <button id="askBtn" onclick="doAsk()">Zapytaj Mózg</button>
    </div>
    <div id="resultCard" class="result-card">
      <div id="answerText" class="answer"></div>
      <div id="sourcesContainer" class="sources">
        <h3>Źródła w Twojej Pamięci Cyfrowej:</h3>
        <div id="sourcesList"></div>
      </div>
    </div>
  </div>

  <script>
    async function doAsk() {
      const q = document.getElementById('queryInput').value.trim();
      if (!q) return;
      const btn = document.getElementById('askBtn');
      const card = document.getElementById('resultCard');
      const ans = document.getElementById('answerText');
      const srcList = document.getElementById('sourcesList');

      btn.disabled = true;
      btn.innerText = 'Przeszukuję pamięć...';
      card.style.display = 'block';
      ans.innerText = 'Trwa przeszukiwanie 58 000+ wiadomości i synteza odpowiedzi...';
      srcList.innerHTML = '';

      try {
        const resp = await fetch('/api/v1/rag/ask', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({query: q})
        });
        const data = await resp.json();
        ans.innerText = data.answer;

        if (data.sources && data.sources.length > 0) {
          srcList.innerHTML = data.sources.map(s => `
            <div class="source-item">
              <span class="badge">[${s.index}] ${s.platform.toUpperCase()}</span>
              <span>${s.date ? '(' + s.date + ') ' : ''}<strong>${s.title}</strong></span>
              ${s.archive_url ? `<a href="${s.archive_url}" target="_blank">Otwórz w Archiwum ↗</a>` : ''}
            </div>
          `).join('');
        } else {
          srcList.innerHTML = '<span style="color:#64748b">Brak bezpośrednich odnośników.</span>';
        }
      } catch (err) {
        ans.innerText = 'Błąd podczas odpytywania pamięci: ' + err;
      } finally {
        btn.disabled = false;
        btn.innerText = 'Zapytaj Mózg';
      }
    }
  </script>
</body>
</html>"""


# ==============================================================================
# AGNO SCOUT WORKER (Warstwa L2 Zwiadu)
# ==============================================================================

@app.post("/api/v1/scout/reconnaissance")
async def trigger_scout_reconnaissance(payload: Dict[str, Any]):
    """Triggers on-demand Agno deep research for a project and task."""
    project_slug = payload.get("project_slug", "personal")
    task_text = payload.get("task_text", "")
    context = payload.get("context", "")
    if not task_text:
        raise HTTPException(status_code=400, detail="task_text is required")
    from .scout_agent import run_reconnaissance
    loop = asyncio.get_running_loop()
    res = await loop.run_in_executor(
        None,
        lambda: run_reconnaissance(project_slug=project_slug, task_text=task_text, context=context)
    )
    return res


@app.get("/api/v1/scout/status")
async def get_scout_status():
    """Returns status of autonomous Agno scout worker."""
    from .scout_worker import is_postgres
    return {
        "enabled": ENABLE_SCOUT_WORKER,
        "poll_interval_sec": SCOUT_POLL_INTERVAL,
        "backend": "postgresql" if is_postgres() else "sqlite",
        "status": "active" if ENABLE_SCOUT_WORKER else "disabled"
    }


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Brain GTD Engine & Agno Scout Worker")
    parser.add_argument("--daemon", action="store_true", help="Run as background Agno Scout Worker daemon")
    parser.add_argument("--project", help="Project slug for on-demand reconnaissance")
    parser.add_argument("--task", help="Task text for on-demand reconnaissance")
    parser.add_argument("--host", default="0.0.0.0", help="HTTP server host (default 0.0.0.0)")
    parser.add_argument("--port", type=int, default=PORT, help=f"HTTP server port (default {PORT})")

    args = parser.parse_args()

    if args.daemon or (args.project and args.task):
        from .scout_worker import init_worker_db, run_worker_loop
        from .scout_agent import run_reconnaissance
        init_worker_db()
        if args.project and args.task:
            res = run_reconnaissance(project_slug=args.project, task_text=args.task)
            print(f"Zwiad zakończony. Plik briefu: {res.get('brief_path')}")
            print(f"Uruchom sesję komendą: brain session {args.project}")
        else:
            asyncio.run(run_worker_loop())
    else:
        import uvicorn
        uvicorn.run("src.main:app", host=args.host, port=args.port, reload=False)


if __name__ == "__main__":
    main()






