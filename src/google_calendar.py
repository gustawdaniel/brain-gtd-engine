import os
os.environ["NO_GCE_CHECK"] = "True"
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Dict, List, Optional
from .config import TZ_NAME

import google.auth
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

logger = logging.getLogger("gtd-gcal")

CREDENTIAL_CANDIDATE_PATHS = [
    Path(os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")),
    Path("/etc/brain/google_calendar_credentials.json"),
    Path("/brain/google_calendar_credentials.json"),
    Path.home() / ".config" / "brain" / "google_calendar_credentials.json",
    Path.home() / ".config" / "brain" / "service_account.json",
    Path.home() / ".config" / "gcloud" / "application_default_credentials.json",
]

SCOPES = [
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/calendar.events"
]


def get_gcal_credentials():
    """Attempts to find and load Google Calendar credentials (Service Account or OAuth)."""
    # 1. Check explicit JSON key files
    for p in CREDENTIAL_CANDIDATE_PATHS:
        if p and p.is_file() and p.stat().st_size > 0:
            try:
                # Try as service account first
                creds = service_account.Credentials.from_service_account_file(
                    str(p), scopes=SCOPES
                )
                logger.info(f"Loaded Google Service Account from {p}")
                return creds, "service_account"
            except Exception:
                try:
                    # Try as user credentials JSON
                    creds = Credentials.from_authorized_user_file(str(p), scopes=SCOPES)
                    logger.info(f"Loaded Google User Credentials from {p}")
                    return creds, "user_oauth"
                except Exception as e:
                    logger.warning(f"Could not load credentials from {p}: {e}")

    # If no local credential file was found, do not query metadata server
    return None, "none"


def get_gcal_service():
    """Builds the Google Calendar API Resource."""
    creds, auth_type = get_gcal_credentials()
    if not creds:
        return None, auth_type
    try:
        service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return service, auth_type
    except Exception as e:
        logger.error(f"Failed to build Google Calendar service: {e}")
        return None, auth_type


def get_target_calendar_id(service) -> tuple[str, str]:
    """Finds the optimal calendar ID to read/write GTD events.
    Returns (calendar_id, calendar_summary).
    """
    env_cal = os.environ.get("GOOGLE_CALENDAR_ID")
    if env_cal:
        return env_cal, "Wskazany przez GOOGLE_CALENDAR_ID"

    # 1. Check if user's personal primary calendar is specified in env
    personal_email = os.environ.get("GOOGLE_USER_EMAIL")
    if personal_email:
        try:
            cal = service.calendars().get(calendarId=personal_email).execute()
            if cal and cal.get("id"):
                return personal_email, f"Główny kalendarz ({personal_email})"
        except Exception:
            pass

    try:
        cal_list = service.calendarList().list().execute().get("items", [])
        # 2. Look for 'GTD' (or 'Brain GTD' as legacy)
        for cal in cal_list:
            summary = cal.get("summary", "")
            if summary.strip().lower() in ["gtd", "brain gtd", "brain"]:
                return cal["id"], summary
        # 3. Look for any calendar where we have writer or owner access
        for cal in cal_list:
            if cal.get("accessRole") in ["owner", "writer"] and not cal.get("primary"):
                return cal["id"], cal.get("summary", "GTD")
    except Exception as e:
        logger.warning(f"Error querying calendarList: {e}")

    return "primary", "Podstawowy"


def _pending_calendar_items(db_path: Path) -> List[Dict[str, Any]]:
    """Inbox items 'calendar' z godziną i bez wydarzenia w Google — z właściwego backendu.

    Gdy ustawione jest DATABASE_URL, `db.save_inbox_item` zapisuje **wyłącznie** do
    Postgresa, a lokalny SQLite zostaje pusty. Czytanie wtedy SQLite (jak robił to ten
    retry) zwracało zero wierszy i kalendarz nigdy nie dokończył nieudanych wydarzeń —
    cicha awaria. Dlatego backend wybieramy jawnie i w obie strony (odczyt i UPDATE).
    """
    from .db import get_database_url, is_postgres

    if is_postgres():
        import psycopg2

        with psycopg2.connect(get_database_url()) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, raw_text, project_slug, title, start_datetime, end_datetime
                    FROM inbox_items
                    WHERE item_type = 'calendar' AND start_datetime IS NOT NULL
                      AND gcal_event_id IS NULL
                    ORDER BY id ASC;
                """)
                cols = [c[0] for c in cur.description]
                return [dict(zip(cols, row)) for row in cur.fetchall()]

    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        # Świeża instalacja bez włączonego Postgresa może nie mieć jeszcze tabeli —
        # wtedy nie ma czego synchronizować (init_db zrobi to przy starcie silnika).
        if not cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'inbox_items'"
        ).fetchone():
            return []
        cols = [c[1] for c in cursor.execute("PRAGMA table_info(inbox_items);").fetchall()]
        for col in ("gcal_event_id", "gcal_link", "start_datetime", "end_datetime"):
            if col not in cols:
                cursor.execute(f"ALTER TABLE inbox_items ADD COLUMN {col} TEXT;")
        conn.commit()
        rows = cursor.execute("""
            SELECT id, raw_text, project_slug, title, start_datetime, end_datetime
            FROM inbox_items
            WHERE item_type = 'calendar' AND start_datetime IS NOT NULL AND gcal_event_id IS NULL
            ORDER BY id ASC;
        """).fetchall()
        return [dict(r) for r in rows]


def _mark_calendar_synced(db_path: Path, item_id: int, event_id: Optional[str], link: Optional[str]) -> None:
    """Zapisuje ID i link wydarzenia w tym samym backendzie, z którego przyszła pozycja."""
    from .db import get_database_url, is_postgres

    if is_postgres():
        import psycopg2

        with psycopg2.connect(get_database_url()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE inbox_items SET gcal_event_id = %s, gcal_link = %s WHERE id = %s",
                    (event_id, link, item_id),
                )
            conn.commit()
        return

    import sqlite3

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE inbox_items SET gcal_event_id = ?, gcal_link = ? WHERE id = ?",
            (event_id, link, item_id),
        )
        conn.commit()


def sync_pending_inbox_to_gcal(db_path: Path) -> List[Dict[str, Any]]:
    """Retries Google Calendar creation for 'calendar' inbox items whose event failed at ingest.

    Only hard-landscape items (with a real start time) go to the calendar. Next actions and
    projects stay on lists and are never given invented time slots.
    """
    service, auth_type = get_gcal_service()
    if not service:
        logger.warning("Google Calendar service unavailable for inbox sync.")
        return []

    target_cal_id, target_summary = get_target_calendar_id(service)
    synced: List[Dict[str, Any]] = []

    for r in _pending_calendar_items(db_path):
        start_dt = datetime.fromisoformat(r["start_datetime"])
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=ZoneInfo(TZ_NAME))
        all_day = start_dt.hour == 0 and start_dt.minute == 0 and not r["end_datetime"]
        duration = 60
        if r["end_datetime"]:
            end_dt_parsed = datetime.fromisoformat(r["end_datetime"])
            if end_dt_parsed.tzinfo is None:
                end_dt_parsed = end_dt_parsed.replace(tzinfo=ZoneInfo(TZ_NAME))
            duration = max(15, int((end_dt_parsed - start_dt).total_seconds() / 60))

        res = create_calendar_event(
            title=r["title"],
            description=f"Projekt: {r['project_slug']}\n\nKontekst z głosu:\n{r['raw_text']}",
            start_dt=start_dt,
            duration_minutes=duration,
            calendar_id=target_cal_id,
            project_slug=r["project_slug"],
            all_day=all_day
        )

        if res.get("status") == "created":
            _mark_calendar_synced(db_path, r["id"], res.get("event_id"), res.get("html_link"))
            synced.append({
                "id": r["id"],
                "title": r["title"],
                "event_id": res.get("event_id"),
                "link": res.get("html_link"),
                "start": start_dt.isoformat()
            })
            logger.info(f"Synced calendar item #{r['id']} '{r['title']}' to Google Calendar: {res.get('html_link')}")

    return synced



def check_gcal_status() -> Dict[str, Any]:
    """Returns detailed health/auth status for Google Calendar."""
    creds, auth_type = get_gcal_credentials()
    if not creds:
        return {
            "status": "not_authenticated",
            "auth_type": "none",
            "message": "Brak poświadczeń Google Calendar API.",
            "setup_options": [
                {
                    "name": "Service Account (Zalecane)",
                    "file": "~/.config/brain/google_calendar_credentials.json",
                    "desc": "Klucz Service Account zapisany w ~/.config/brain/google_calendar_credentials.json."
                }
            ]
        }

    try:
        service, _ = get_gcal_service()
        target_id, target_summary = get_target_calendar_id(service)
        cal = service.calendars().get(calendarId=target_id).execute()
        return {
            "status": "authenticated",
            "auth_type": auth_type,
            "calendar_id": target_id,
            "summary": cal.get("summary", target_summary),
            "time_zone": cal.get("timeZone", TZ_NAME),
            "owner": cal.get("creator", {}).get("email") or os.environ.get("GOOGLE_USER_EMAIL", "primary"),
        }
    except Exception as e:
        return {
            "status": "error",
            "auth_type": auth_type,
            "error": str(e),
            "message": "Poświadczenia znalezione, ale wywołanie API nie powiodło się (sprawdź uprawnienia)."
        }


def resolve_calendar_color(summary: str = "", list_name: str = "", project_slug: str = "") -> Optional[str]:
    """Kolor wydarzenia wg kategorii z profilu instalacji.

    Wcześniej kolor i nazwy projektów właściciela były zaszyte w kodzie.
    Teraz kategorie (kolor + słowa kluczowe) są w `profile.json`, więc
    klient dostaje swoje reguły, a kod nie zna żadnego cudzego projektu.
    """
    from .profile import calendar_color_for

    return calendar_color_for(f"{summary} {list_name} {project_slug}")


def create_calendar_event(
    title: str,
    description: str,
    start_dt: datetime,
    duration_minutes: int = 60,
    calendar_id: Optional[str] = None,
    color_id: Optional[str] = None,
    list_name: str = "",
    project_slug: str = "",
    recurrence: Optional[List[str]] = None,
    location: Optional[str] = None,
    all_day: bool = False,
) -> Dict[str, Any]:
    """Creates a native Google Calendar event with auto-resolved colorId.

    recurrence: RFC 5545 lines, e.g. ["RRULE:FREQ=WEEKLY;UNTIL=20270124T235959Z"].
    all_day: day-specific event without an hour (start_dt's date only).
    """
    service, auth_type = get_gcal_service()
    if not service:
        return {"status": "error", "error": "Google Calendar API not configured"}

    if not calendar_id:
        calendar_id, _ = get_target_calendar_id(service)

    if not color_id:
        color_id = resolve_calendar_color(summary=title, list_name=list_name, project_slug=project_slug)

    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=ZoneInfo(TZ_NAME))
    end_dt = start_dt + timedelta(minutes=duration_minutes)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=ZoneInfo(TZ_NAME))

    if all_day:
        start = {"date": start_dt.date().isoformat()}
        end = {"date": (start_dt.date() + timedelta(days=1)).isoformat()}
    else:
        start = {"dateTime": start_dt.isoformat(), "timeZone": TZ_NAME}
        end = {"dateTime": end_dt.isoformat(), "timeZone": TZ_NAME}

    event_body: Dict[str, Any] = {
        "summary": title,
        "description": description,
        "start": start,
        "end": end,
        "reminders": {
            "useDefault": True,
        }
    }
    if color_id:
        event_body["colorId"] = color_id
    if recurrence:
        event_body["recurrence"] = recurrence
    if location:
        event_body["location"] = location

    user_email = os.environ.get("GOOGLE_USER_EMAIL")
    if user_email and calendar_id != user_email:
        event_body["attendees"] = [{"email": user_email, "responseStatus": "accepted"}]

    try:
        created = service.events().insert(calendarId=calendar_id, body=event_body).execute()
        logger.info(f"Google Calendar event created: {created.get('htmlLink')}")
        return {
            "status": "created",
            "event_id": created.get("id"),
            "html_link": created.get("htmlLink"),
            "start": created.get("start"),
            "calendar_id": calendar_id,
        }
    except Exception as e:
        logger.error(f"Failed to create Google Calendar event: {e}")
        return {"status": "error", "error": str(e)}


def update_calendar_event(
    event_id: str,
    title: Optional[str] = None,
    description: Optional[str] = None,
    start_dt: Optional[datetime] = None,
    duration_minutes: Optional[int] = None,
    calendar_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Patches an existing Google Calendar event; only the given fields change."""
    service, _ = get_gcal_service()
    if not service:
        return {"status": "error", "error": "Google Calendar API not configured"}

    if not calendar_id:
        calendar_id, _ = get_target_calendar_id(service)

    patch: Dict[str, Any] = {}
    if title is not None:
        patch["summary"] = title
    if description is not None:
        patch["description"] = description

    try:
        if start_dt is not None or duration_minutes is not None:
            current = service.events().get(calendarId=calendar_id, eventId=event_id).execute()
            old_start = datetime.fromisoformat(current["start"]["dateTime"])
            old_end = datetime.fromisoformat(current["end"]["dateTime"])
            new_start = start_dt or old_start.replace(tzinfo=None)
            minutes = duration_minutes or int((old_end - old_start).total_seconds() // 60)
            patch["start"] = {"dateTime": new_start.isoformat(), "timeZone": TZ_NAME}
            patch["end"] = {"dateTime": (new_start + timedelta(minutes=minutes)).isoformat(), "timeZone": TZ_NAME}

        updated = service.events().patch(calendarId=calendar_id, eventId=event_id, body=patch).execute()
        logger.info(f"Google Calendar event updated: {updated.get('htmlLink')}")
        return {
            "status": "updated",
            "event_id": updated.get("id"),
            "html_link": updated.get("htmlLink"),
            "start": updated.get("start"),
            "calendar_id": calendar_id,
        }
    except Exception as e:
        logger.error(f"Failed to update Google Calendar event: {e}")
        return {"status": "error", "error": str(e)}


def list_upcoming_events(max_results: int = 10, calendar_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetches upcoming events from Google Calendar."""
    service, _ = get_gcal_service()
    if not service:
        return []

    if not calendar_id:
        calendar_id, _ = get_target_calendar_id(service)

    now_iso = datetime.utcnow().isoformat() + "Z"
    try:
        events_result = service.events().list(
            calendarId=calendar_id,
            timeMin=now_iso,
            maxResults=max_results,
            singleEvents=True,
            orderBy="startTime"
        ).execute()
        # `execute()` zwraca `Any`; `list(...)` daje konkretny kontener.
        return list(events_result.get("items") or [])
    except Exception as e:
        logger.error(f"Failed to list events: {e}")
        return []


def get_upcoming_schedule(days_ahead: int = 7) -> str:
    """Pobiera nadchodzące wydarzenia z kalendarza Google instalacji (domyślnie 7 dni)."""
    service, _ = get_gcal_service()
    if not service:
        return "Błąd: Brak dostępu do Google Calendar API (brak poświadczeń)."

    try:
        cal_id, _ = get_target_calendar_id(service)
        now = datetime.now(timezone.utc)
        time_min = now.isoformat()
        time_max = (now + timedelta(days=min(days_ahead, 30))).isoformat()

        events_result = service.events().list(
            calendarId=cal_id,
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy="startTime"
        ).execute()

        items = events_result.get("items", [])
        if not items:
            return f"Brak zaplanowanych wydarzeń w kalendarzu na najbliższe {days_ahead} dni."

        lines = [f"### 📅 Nadchodzące wydarzenia w kalendarzu (kolejne {days_ahead} dni):"]
        for ev in items:
            summary = ev.get("summary", "(Bez tytułu)")
            ev_id = ev.get("id", "")
            start = ev.get("start", {})
            end = ev.get("end", {})
            start_str = start.get("dateTime", start.get("date", ""))
            end_str = end.get("dateTime", end.get("date", ""))
            desc = ev.get("description", "").strip()
            loc = ev.get("location", "").strip()

            entry = f"- **{start_str}** – **{summary}** (ID: `{ev_id}`)"
            if loc:
                entry += f" | 📍 {loc}"
            if desc:
                short_desc = desc.split("\n")[0][:100]
                entry += f" | _{short_desc}_"
            lines.append(entry)

        return "\n".join(lines)
    except Exception as e:
        logger.error(f"Error fetching schedule: {e}")
        return f"Błąd podczas pobierania kalendarza: {e}"


def check_calendar_slot(target_date: str, start_time: str, end_time: str) -> str:
    """Sprawdza, czy w podanym dniu i przedziale godzinowym jest wolny termin."""
    service, _ = get_gcal_service()
    if not service:
        return "Błąd: Brak dostępu do Google Calendar API."

    try:
        cal_id, _ = get_target_calendar_id(service)
        time_min_str = f"{target_date}T{start_time}:00+02:00"
        time_max_str = f"{target_date}T{end_time}:00+02:00"

        events_result = service.events().list(
            calendarId=cal_id,
            timeMin=time_min_str,
            timeMax=time_max_str,
            singleEvents=True,
            orderBy="startTime"
        ).execute()

        items = events_result.get("items", [])
        if not items:
            return f"✅ Termin wolny: {target_date} od {start_time} do {end_time}. Brak konfliktów."

        conflicts = []
        for ev in items:
            summary = ev.get("summary", "(Bez tytułu)")
            s = ev.get("start", {}).get("dateTime", ev.get("start", {}).get("date", ""))
            e = ev.get("end", {}).get("dateTime", ev.get("end", {}).get("date", ""))
            conflicts.append(f"• '{summary}' ({s} - {e})")

        return f"⚠️ Termin zajęty! Kolizje w oknie {target_date} {start_time}-{end_time}:\n" + "\n".join(conflicts)
    except Exception as e:
        return f"Błąd sprawdzania slotu w kalendarzu: {e}"


def schedule_calendar_event(
    title: str,
    start_datetime_iso: str,
    duration_minutes: int = 60,
    description: str = "",
    project_slug: str = "",
    location: Optional[str] = None
) -> str:
    """Tworzy nowe wydarzenie w kalendarzu Google instalacji."""
    res = create_calendar_event(
        title=title,
        description=description,
        start_dt=datetime.fromisoformat(start_datetime_iso.replace("Z", "")),
        duration_minutes=duration_minutes,
        project_slug=project_slug,
        location=location
    )
    if res.get("status") == "created":
        return (
            f"✅ Wydarzenie zostało pomyślnie dodane do kalendarza Google!\n"
            f"- **Tytuł:** {title}\n"
            f"- **ID wydarzenia:** `{res.get('event_id')}`\n"
            f"- **Link:** {res.get('html_link')}"
        )
    return f"Błąd tworzenia wydarzenia w kalendarzu: {res.get('error', 'nieznany błąd')}"


