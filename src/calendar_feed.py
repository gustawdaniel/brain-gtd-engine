import logging
import urllib.parse
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
import httpx

from .config import CLICKUP_API_TOKEN, CLICKUP_WORKSPACE_ID, TZ_NAME

logger = logging.getLogger("gtd-calendar-feed")



def generate_gcal_web_link(title: str, description: str, start_dt: datetime, duration_minutes: int = 60) -> str:
    """Generates direct 1-click Google Calendar web creation URL."""
    end_dt = start_dt + timedelta(minutes=duration_minutes)
    fmt = "%Y%m%dT%H%M%SZ"
    dates_str = f"{start_dt.strftime(fmt)}/{end_dt.strftime(fmt)}"
    
    params = {
        "action": "TEMPLATE",
        "text": title,
        "details": description,
        "dates": dates_str,
    }
    return f"https://calendar.google.com/calendar/render?{urllib.parse.urlencode(params)}"


async def fetch_clickup_scheduled_tasks() -> List[Dict[str, Any]]:
    """Fetches ClickUp tasks that have due dates."""
    if not CLICKUP_API_TOKEN or not CLICKUP_WORKSPACE_ID:
        return []

    url = f"https://api.clickup.com/api/v2/team/{CLICKUP_WORKSPACE_ID}/task"
    headers = {"Authorization": CLICKUP_API_TOKEN}
    params = {
        "include_closed": "false",
        "order_by": "due_date",
        "reverse": "false",
        "subtasks": "true",
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp = await client.get(url, headers=headers, params=params)
            if resp.status_code == 200:
                tasks = resp.json().get("tasks", [])
                # Only tasks with a time window (start + due); a bare deadline is not an appointment.
                return [t for t in tasks if t.get("due_date") and t.get("start_date")]
        except Exception:
            pass
    return []


def format_ical_datetime(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


async def generate_ical_feed() -> str:
    """Produces RFC 5545 iCalendar (.ics) string containing scheduled GTD tasks."""
    now_str = format_ical_datetime(datetime.utcnow())
    
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Brain GTD//PL",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Brain GTD Schedule",
        f"X-WR-TIMEZONE:{TZ_NAME}",
    ]

    # 1. Add tasks from ClickUp
    cu_tasks = await fetch_clickup_scheduled_tasks()
    for t in cu_tasks:
        tid = t.get("id", "0")
        name = t.get("name", "Task").replace("\n", " ")
        url = t.get("url", "")
        due_raw = t.get("due_date")
        if not due_raw:
            logger.debug(f"Pomijam zadanie ClickUp bez due_date: {tid}")
            continue
        due_ms = int(due_raw)
        due_dt = datetime.utcfromtimestamp(due_ms / 1000.0)
        
        start_ms = t.get("start_date")
        if start_ms:
            start_dt = datetime.utcfromtimestamp(int(start_ms) / 1000.0)
        else:
            start_dt = due_dt - timedelta(hours=1)

        lines.extend([
            "BEGIN:VEVENT",
            f"UID:clickup-{tid}@brain.local",
            f"DTSTAMP:{now_str}",
            f"DTSTART:{format_ical_datetime(start_dt)}",
            f"DTEND:{format_ical_datetime(due_dt)}",
            f"SUMMARY:{name}",
            f"DESCRIPTION:Zadanie w ClickUp: {url}",
            f"URL:{url}",
            "STATUS:CONFIRMED",
            "END:VEVENT"
        ])

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"
