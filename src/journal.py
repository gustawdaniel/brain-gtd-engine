import os
import re
import asyncio
import json
import sqlite3
import logging
from operator import itemgetter
import subprocess
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo
import httpx

from .config import (
    GROQ_API_KEY,
    DEEPSEEK_API_KEY,
    CLICKUP_API_TOKEN,
    CLICKUP_WORKSPACE_ID,
    PROJECTS_ROOT,
    TZ,
    TZ_NAME,
)
from .db import is_postgres, get_database_url
from .profile import profile
from .journal_projects import (
    detect_keyword,
    github_owner,
    ignored_projects,
    learning_topics,
    repo_map,
    study_courses,
)
from .clickup import fetch_multiple_tasks, is_task_done, load_daily_plan

logger = logging.getLogger("gtd-journal")
WARSAW_TZ = TZ

WINDOWS_DB_PATH = Path.home() / ".local" / "share" / "window-tracker" / "windows.db"
INBOX_DB_PATH = Path.home() / ".local" / "share" / "brain-gtd" / "gtd_inbox.db"
DAYS_ROOT = PROJECTS_ROOT.parent / "days"
PRO_DIR = Path.home() / "pro"

LOCKSCREEN_APPS = {
    "loginwindow", "hyprlock", "swaylock", "gtklock", "i3lock", "screensaverengine", "lockscreen"
}

APP_DISPLAY_NAMES = {
    "zen": "Zen",
    "ghostty": "Ghostty",
    "kitty": "kitty",
    "google chrome": "Google Chrome",
    "code": "Code",
    "antigravity": "Antigravity",
    "finder": "Finder",
    "desktop": "Desktop",
}


def _author_filter() -> List[str]:
    """Filtr `git log` na autora: słowa z `owner.name` profilu instalacji.

    Pusty profil = bez filtra (wszystkie commity bez merge'y z repozytoriów
    na tej stacji). Słowa ≥ 3 znaków, alternatywa w regexie gita, bez wielkości
    liter — „Jan Kowalski” łapie i `jkowalski`, i `jan.kowalski@…`.
    """
    words = [w for w in re.findall(r"\w+", profile().owner.name or "") if len(w) >= 3]
    return ["-i", "--author=" + "\\|".join(words)] if words else []


def resolve_journal_date(date_str: Optional[str] = None, force: bool = False) -> str:
    """Resolves the target date for the daily journal in the installation timezone.

    Prevents generating the current day's analysis before 21:00 (9 PM) unless force=True.
    Between 00:00 and 05:59 without explicit date_str, targets yesterday (closing the day that just ended).
    Between 06:00 and 20:59 without explicit date_str, catches up yesterday if missing, otherwise rejects.
    """
    now = datetime.now(WARSAW_TZ)
    today_str = now.strftime("%Y-%m-%d")
    yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")

    if not date_str:
        if now.hour >= 21 or force:
            return today_str
        if now.hour < 6:
            return yesterday_str
        if not (DAYS_ROOT / f"{yesterday_str}.md").exists():
            return yesterday_str
        raise ValueError(
            f"Za wcześnie na generowanie analizy dzisiejszego dnia ({today_str}) przed 21:00 "
            f"(obecnie {now.strftime('%H:%M')} {TZ_NAME}), a dziennik wczorajszy ({yesterday_str}) już istnieje."
        )

    if date_str == today_str and now.hour < 21 and not force:
        raise ValueError(
            f"Analiza dnia bieżącego ({today_str}) nie może być generowana przed 21:00 "
            f"(obecnie {now.strftime('%H:%M')} {TZ_NAME}). Użyj force=true lub poczekaj do wieczora."
        )
    return date_str

def clickhouse_query(sql: str, timeout: float = 8.0, critical: bool = True) -> List[Dict[str, Any]]:
    """Executes a SQL query against central ClickHouse on events (:8123) returning JSONEachRow dicts."""
    ch_url = os.getenv("CLICKHOUSE_URL", "http://events:8123").rstrip("/")
    ch_user = os.getenv("CLICKHOUSE_USER", "brain_apps")
    ch_password = os.getenv("CLICKHOUSE_PASSWORD", "")
    url = f"{ch_url}/?query={urllib.parse.quote(sql)}"
    headers = {"User-Agent": "BrainJournal/2.0"}
    if ch_user:
        headers["X-ClickHouse-User"] = ch_user
    if ch_password:
        headers["X-ClickHouse-Key"] = ch_password
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read().decode("utf-8").strip()
            if not content:
                return []
            return [json.loads(line) for line in content.splitlines() if line.strip()]
    except Exception as e:
        if critical:
            logger.critical(f"❌ KRYTYCZNY BŁĄD POBIERANIA Z CLICKHOUSE ({ch_url}): {e}", exc_info=True)
            raise RuntimeError(f"KRYTYCZNY BŁĄD: Połączenie z ClickHouse ({ch_url}) nie powiodło się: {e}") from e
        logger.warning(f"Ostrzeżenie zapytania ClickHouse ({ch_url}): {e}")
        return []

def infer_project_from_text(text: str) -> str:
    """Rozpoznaje projekt z tytułu okna, ścieżki, polecenia albo URL-a.

    Kolejność: dokładna nazwa repo/aliasu -> wzorce ścieżek (`~/pro`, `~/stud`,
    `~/learn`) -> właściciel GitHub -> słowa kluczowe z konfiguracji instalacji.
    Żadna nazwa projektu nie jest zaszyta w kodzie: wiedza o warsztacie leży
    w `journal_projects` (plik instalacji + rejestr projektów).
    """
    if not text:
        return ""
    s = text.strip()
    s_low = s.lower()
    repos = repo_map()
    courses = study_courses()
    topics = learning_topics()

    if s_low in repos:
        return repos[s_low]

    # 1. Ścieżki repozytoriów: ~/pro/<repo>, /Users/<user>/pro/<repo>, /home/<user>/pro/<repo>
    m_pro = re.search(r'(?:~|/Users/[a-zA-Z0-9_.-]+|/home/[a-zA-Z0-9_.-]+|\.\.\.|…)/(?:pro|p)/([a-zA-Z0-9_.-]+)', s)
    if m_pro:
        repo = m_pro.group(1).strip().lower()
        if repo in repos:
            return repos[repo]

    # 2. Ścieżki studiów: <stacja>/stud/<kod>
    m_stud = re.search(r'(?:~|/Users/[a-zA-Z0-9_.-]+|/home/[a-zA-Z0-9_.-]+|\.\.\.|…)/(?:stud|s)/([a-zA-Z0-9_.-]+)', s)
    if m_stud:
        code = m_stud.group(1).strip().lower()
        if code in repos:
            return repos[code]
        if code in courses:
            return f"studies/{code}"

    # 3. Ścieżki nauki własnej: ~/learn/<temat>
    m_learn = re.search(r'(?:~|/Users/[a-zA-Z0-9_.-]+|/home/[a-zA-Z0-9_.-]+|\.\.\.|…)/learn/([a-zA-Z0-9_.-]+)', s)
    if m_learn:
        topic = m_learn.group(1).strip().lower()
        if topic in repos:
            return repos[topic]
        if topic in topics:
            return f"learning/{topic}"

    # 4. Wzorzec właściciel/repo na GitHubie (właściciel z konfiguracji)
    owner = github_owner()
    if owner:
        m_gh = re.search(rf'{re.escape(owner)}/([a-zA-Z0-9_.-]+)', s)
        if m_gh:
            repo = m_gh.group(1).strip().lower()
            if repo in repos:
                return repos[repo]

    # 5. Słowa kluczowe skonfigurowane dla instalacji
    hit = detect_keyword(s_low)
    if hit:
        return hit

    return ""

def fetch_window_rows_from_clickhouse(date_str: str) -> List[Dict[str, Any]]:
    """Pulls multi-host window tracker events from central ClickHouse on events (:8123)."""
    sql = f"""
    SELECT 
        toUnixTimestamp(ts) AS ts_sec,
        host,
        app_class,
        category,
        project,
        entity,
        window_title,
        workspace,
        event_type,
        duration_ms,
        keys,
        mouse_moves,
        mouse_clicks,
        mouse_scrolls,
        is_idle
    FROM brain_events.window_intervals
    WHERE app_class != ''
      AND toDate(ts, '{TZ_NAME}') = '{date_str}'
      AND duration_ms > 0
    ORDER BY ts ASC
    FORMAT JSONEachRow
    """
    return clickhouse_query(sql, timeout=8.0, critical=True)

def gather_atuin_commands(date_str: str) -> List[Dict[str, Any]]:
    """Pulls executed shell commands with CWD and timestamps from ClickHouse brain_events.shell_commands."""
    sql = f"""
    SELECT
        toUnixTimestamp(ts) AS ts_sec,
        host,
        exit_code,
        cwd,
        command
    FROM brain_events.shell_commands
    WHERE toDate(ts, '{TZ_NAME}') = '{date_str}'
    ORDER BY ts ASC
    FORMAT JSONEachRow
    """
    rows = clickhouse_query(sql, timeout=5.0, critical=False)
    commands: List[Dict[str, Any]] = []
    seen = set()
    for r in rows:
        cmd = (r.get("command") or "").strip()
        cwd = (r.get("cwd") or "").strip()
        exit_code = int(r.get("exit_code") or 0)
        if not cmd or cmd in ("ls", "cd", "clear", "exit", "pwd"):
            continue
        dedup_key = (r.get("host", ""), cmd, cwd)
        proj = infer_project_from_text(f"{cwd} {cmd}")
        commands.append({
            "ts_sec": int(r.get("ts_sec") or 0),
            "host": r.get("host") or "rog",
            "cwd": cwd,
            "cmd": cmd,
            "exit_code": exit_code,
            "project": proj,
            "is_unique": dedup_key not in seen
        })
        seen.add(dedup_key)
    return commands

async def gather_keylogger_telemetry(date_str: str) -> Dict[str, Any]:
    """Pulls structured keylogger telemetry directly from central ClickHouse (brain_events)."""
    ch_counts = clickhouse_query(f"""
        SELECT host, sum(count) AS presses
        FROM brain_events.keystroke_hourly
        WHERE date = '{date_str}'
          AND event_type = 'PRESS'
        GROUP BY host
        FORMAT JSONEachRow
    """, timeout=5.0, critical=False)
    if not ch_counts:
        ch_counts = clickhouse_query(f"""
            SELECT host, countIf(event_type = 'PRESS') AS presses
            FROM brain_events.keystrokes
            WHERE toDate(ts, '{TZ_NAME}') = '{date_str}'
            GROUP BY host
            FORMAT JSONEachRow
        """, timeout=8.0, critical=True)

    host_presses = {r["host"]: int(r["presses"]) for r in ch_counts if r.get("host")}
    total_presses = sum(host_presses.values())

    return {
        "total_presses": total_presses,
        "host_presses": host_presses,
        "total_chunks": 0,
        "total_words": 0,
        "sessions_count": 0,
        "prompts_count": 0,
        "shell_count": 0,
        "notes_count": 0,
        "code_count": 0,
        "voice_count": 0,
        "chunks": [],
        "sessions": [],
        "raw_stream": "",
    }

async def gather_raw_journal_stream(date_str: str) -> str:
    """Backward-compatible wrapper returning the reconstructed Markdown stream from keylogger."""
    kl = await gather_keylogger_telemetry(date_str)
    stream = kl.get("raw_stream")
    return stream if isinstance(stream, str) else ""

def gather_git_commits(date_str: str) -> List[Dict[str, Any]]:
    """Aggregates git commits made on date_str from central ClickHouse (mac + rog) and local ~/pro, ~/stud, ~/learn."""
    repo_commits: Dict[str, Dict[str, str]] = {}
    repo_project: Dict[str, str] = {}

    # 1. Central ClickHouse git_commit logs (from mac and rog)
    ch_rows = clickhouse_query(f"""
        SELECT
            repo,
            project,
            hash AS short_hash,
            subject,
            full_hash
        FROM brain_events.git_commits
        WHERE toDate(ts, '{TZ_NAME}') = '{date_str}'
        ORDER BY ts DESC
        FORMAT JSONEachRow
    """, timeout=6.0, critical=False)

    for r in ch_rows:
        repo = (r.get("repo") or "").strip()
        short_h = (r.get("short_hash") or "").strip()
        subj = (r.get("subject") or "").strip()
        if not repo:
            continue
        line = f"{short_h} {subj}".strip() if short_h else subj
        key = short_h or line
        if not key:
            continue
        repo_commits.setdefault(repo, {})[key] = line
        proj = r.get("project") or infer_project_from_text(f"/pro/{repo}")
        if proj:
            repo_project[repo] = proj

    # 2. Local filesystem scan (if ~/pro, ~/stud, ~/learn exist on this machine)
    home = Path.home()
    for area in ("pro", "stud", "learn"):
        base = home / area
        if not base.exists():
            continue
        for repo_dir in sorted(base.iterdir()):
            if repo_dir.is_dir() and (repo_dir / ".git").exists():
                try:
                    res = subprocess.run(
                        [
                            "git", "log", "--all",
                            *_author_filter(), "--no-merges",
                            f"--since={date_str} 00:00:00", f"--until={date_str} 23:59:59",
                            "--oneline"
                        ],
                        cwd=str(repo_dir), capture_output=True, text=True, timeout=2
                    )
                    for line in res.stdout.strip().splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        short_h = line.split()[0]
                        repo_commits.setdefault(repo_dir.name, {})[short_h] = line
                        if repo_dir.name not in repo_project:
                            repo_project[repo_dir.name] = infer_project_from_text(f"/{area}/{repo_dir.name}") or repo_dir.name
                except Exception:
                    pass

    results = []
    for repo_name, commits_dict in sorted(repo_commits.items(), key=lambda x: len(x[1]), reverse=True):
        commits_list = list(commits_dict.values())
        results.append({
            "repo": repo_name,
            "project": repo_project.get(repo_name, infer_project_from_text(f"/pro/{repo_name}") or repo_name),
            "count": len(commits_list),
            "commits": commits_list
        })
    return results

def gather_web_telemetry(date_str: str) -> Dict[str, Any]:
    """Pulls top domains visited on date_str and timestamped project signals from ClickHouse brain_events.web_history."""
    domains_rows = clickhouse_query(f"""
        SELECT domain, count() as visits
        FROM brain_events.web_history
        WHERE toDate(timestamp, '{TZ_NAME}') = '{date_str}'
        GROUP BY domain
        ORDER BY visits DESC
        LIMIT 12
        FORMAT JSONEachRow
    """, timeout=5.0, critical=False)

    timeline_rows = clickhouse_query(f"""
        SELECT
            toInt64(toUnixTimestamp(timestamp)) AS ts_sec,
            domain,
            url,
            title
        FROM brain_events.web_history
        WHERE toDate(timestamp, '{TZ_NAME}') = '{date_str}'
        ORDER BY timestamp ASC
        FORMAT JSONEachRow
    """, timeout=5.0, critical=False)

    return {
        "domains": domains_rows,
        "timeline": timeline_rows
    }

def gather_window_stats(
    date_str: str,
    git_stats: Optional[List[Dict[str, Any]]] = None,
    keylogger_data: Optional[Dict[str, Any]] = None,
    atuin_commands: Optional[List[Dict[str, Any]]] = None,
    web_stats: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Extracts multi-host window focus, active input, passive, AFK, and per-project time attribution."""
    default_res = {
        "session_time_min": 0.0,
        "active_time_min": 0.0,
        "passive_time_min": 0.0,
        "afk_time_min": 0.0,
        "switches_count": 0,
        "total_keys": 0,
        "total_clicks": 0,
        "total_moves": 0,
        "total_focus_min": 0.0,
        "total_afk_min": 0.0,
        "apps": [],
        "categories": [],
        "projects": [],
        "hosts": [],
        "top_windows": []
    }

    rows: List[Dict[str, Any]] = []
    ch_err: Optional[Exception] = None

    # 1. Primary source: Central ClickHouse server (contains aggregated window activity)
    try:
        rows = fetch_window_rows_from_clickhouse(date_str)
    except Exception as e:
        ch_err = e
        logger.error(f"❌ Błąd ClickHouse dla window-tracker ({date_str}): {e}")

    # 2. Fallback to local SQLite ONLY if ClickHouse returned no rows or threw an error
    if not rows and WINDOWS_DB_PATH.exists():
        try:
            with sqlite3.connect(WINDOWS_DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                db_rows = conn.execute("""
                    SELECT 
                        CAST(ts_end / 1000 AS INTEGER) AS ts_sec,
                        host,
                        app_class,
                        category,
                        project,
                        entity,
                        window_title,
                        duration_ms,
                        mouse_moves,
                        mouse_clicks,
                        mouse_scrolls,
                        keys,
                        is_idle
                    FROM window_activity
                    WHERE date(ts_start/1000, 'unixepoch', 'localtime') = ?
                      AND duration_ms > 0
                """, (date_str,)).fetchall()
                rows = [dict(r) for r in db_rows]
        except Exception as sqlite_err:
            if ch_err:
                raise RuntimeError(
                    f"❌ KRYTYCZNA AWARIA ŹRÓDEŁ TELEMETRII: ClickHouse niedostępny ({ch_err}), "
                    f"a lokalny SQLite rzucił błąd ({sqlite_err}) dla daty {date_str}!"
                ) from sqlite_err
            raise RuntimeError(f"❌ Błąd odczytu lokalnego SQLite ({WINDOWS_DB_PATH}): {sqlite_err}") from sqlite_err

    if not rows:
        if ch_err:
            raise RuntimeError(
                f"❌ KRYTYCZNA AWARIA TELEMETRII: ClickHouse niedostępny ({ch_err}) i brak danych lokalnych dla {date_str}!"
            ) from ch_err
        return default_res

    # Build temporal project anchors: List of (ts_sec, host, project_slug, source_kind)
    anchors: List[Tuple[int, str, str, str]] = []

    # Anchors from Atuin shell history
    for cmd_item in (atuin_commands or []):
        proj = cmd_item.get("project") or ""
        if proj and cmd_item.get("ts_sec"):
            anchors.append((int(cmd_item["ts_sec"]), cmd_item.get("host") or "", proj, "atuin"))

    # Anchors from Keylogger reconstructed chunks
    for ch in (keylogger_data or {}).get("chunks", []):
        proj = infer_project_from_text(ch.get("text") or "")
        start_ts = int((ch.get("startTs") or 0) // 1000)
        if proj and start_ts > 0:
            anchors.append((start_ts, ch.get("host") or "", proj, "keylogger"))

    # Anchors from Web history
    for w_item in (web_stats or {}).get("timeline", []):
        proj = infer_project_from_text(f"{w_item.get('domain', '')} {w_item.get('url', '')} {w_item.get('title', '')}")
        ts_sec = int(w_item.get("ts_sec") or 0)
        if proj and ts_sec > 0:
            anchors.append((ts_sec, "", proj, "web"))

    # First pass over window rows: resolve explicit projects and add them as anchors
    host_explicit_project_ms: Dict[str, Dict[str, int]] = {}
    resolved_row_projects: List[str] = []

    for r in rows:
        app_raw = (r.get("app_class") or "unknown").strip()
        cat_raw = (r.get("category") or "other").strip().lower()
        if cat_raw == "afk" or app_raw.upper() == "AFK" or app_raw.lower() in LOCKSCREEN_APPS:
            resolved_row_projects.append("afk")
            continue

        raw_proj = (r.get("project") or "").strip()
        ent = (r.get("entity") or "").strip()
        win = (r.get("window_title") or "").strip()
        host = (r.get("host") or "local").strip()
        ts_sec = int(r.get("ts_sec") or 0)
        dur = int(r.get("duration_ms") or 0)

        proj = infer_project_from_text(raw_proj) or infer_project_from_text(f"{ent} {win}")

        resolved_row_projects.append(proj)
        if proj and proj not in ("media", "experiments", "downloads"):
            if ts_sec > 0:
                anchors.append((ts_sec, host, proj, "window"))
            host_explicit_project_ms.setdefault(host, {})[proj] = (
                host_explicit_project_ms.get(host, {}).get(proj, 0) + dur
            )

    # Also seed host_explicit_project_ms from git commits on that day so dominant coding project is known
    git_commits_by_proj: Dict[str, int] = {}
    for g in (git_stats or []):
        p = g.get("project") or g.get("repo") or ""
        cnt = int(g.get("count") or 0)
        if p and cnt > 0:
            git_commits_by_proj[p] = git_commits_by_proj.get(p, 0) + cnt

    dominant_day_project = ""
    if git_commits_by_proj:
        dominant_day_project = max(git_commits_by_proj.items(), key=lambda x: x[1])[0]

    total_session_ms = 0
    total_active_ms = 0
    total_passive_ms = 0
    total_keys = 0
    total_clicks = 0
    total_moves = 0
    app_durations: Dict[str, int] = {}
    cat_durations: Dict[str, int] = {}
    win_durations: Dict[str, int] = {}
    proj_durations: Dict[str, int] = {}
    proj_active_durations: Dict[str, int] = {}
    host_stats: Dict[str, Dict[str, int]] = {}

    for idx, r in enumerate(rows):
        dur = int(r.get("duration_ms") or 0)
        host = (r.get("host") or "local").strip()
        app_raw = (r.get("app_class") or "unknown").strip()
        app_low = app_raw.lower()
        app = APP_DISPLAY_NAMES.get(app_low, app_raw)
        cat = (r.get("category") or "other").strip().lower()
        win = (r.get("window_title") or "").strip()
        m_moves = int(r.get("mouse_moves") or 0)
        m_clicks = int(r.get("mouse_clicks") or 0)
        m_scrolls = int(r.get("mouse_scrolls") or 0)
        k = int(r.get("keys") or 0)
        idle = int(r.get("is_idle") or 0)
        ts_sec = int(r.get("ts_sec") or 0)

        h_entry = host_stats.setdefault(host, {"session_ms": 0, "active_ms": 0, "afk_ms": 0, "keys": 0})

        if cat == "afk" or app_raw.upper() == "AFK" or app_low in LOCKSCREEN_APPS:
            h_entry["afk_ms"] += dur
            continue

        total_session_ms += dur
        h_entry["session_ms"] += dur
        total_keys += k
        h_entry["keys"] += k
        total_clicks += m_clicks
        total_moves += m_moves
        app_durations[app] = app_durations.get(app, 0) + dur
        cat_durations[cat] = cat_durations.get(cat, 0) + dur
        if win and win.lower() not in LOCKSCREEN_APPS:
            short_win = win[:80]
            win_durations[short_win] = win_durations.get(short_win, 0) + dur

        is_active_interval = (m_moves + m_clicks + m_scrolls + k > 0) and not idle
        if is_active_interval:
            total_active_ms += dur
            h_entry["active_ms"] += dur
        else:
            total_passive_ms += dur

        # Resolve project for this interval
        proj = resolved_row_projects[idx]
        if not proj and ts_sec > 0 and anchors:
            # Find nearest anchor in time (prefer same host within 35 min, or web anchor for browsers within 15 min)
            best_proj = ""
            best_score = 999999.0
            for a_ts, a_host, a_proj, a_kind in anchors:
                dt = abs(ts_sec - a_ts)
                if dt > 2700:  # max 45 minutes distance
                    continue
                if cat == "browser" and a_kind == "web" and dt <= 900:
                    score = dt * 0.5
                elif a_host == host:
                    score = dt * 1.0
                else:
                    score = dt * 2.5
                if score < best_score:
                    best_score = score
                    best_proj = a_proj
            if best_proj:
                proj = best_proj

        # Fallback for generic terminal/code sessions on a host with a clear dominant project
        if not proj and cat in ("terminal", "code"):
            host_projs = host_explicit_project_ms.get(host, {})
            if host_projs:
                proj = max(host_projs.items(), key=lambda x: x[1])[0]
            elif dominant_day_project:
                proj = dominant_day_project

        if not proj:
            if cat == "chat":
                proj = "komunikacja"
            elif cat in ("system", "other") and app_low in ("desktop", "finder", "gcr-prompter", "storeuid", "xdg-desktop-portal-gtk"):
                proj = "system / środowisko"
            else:
                proj = dominant_day_project if (dominant_day_project and cat == "browser") else "inne / research"

        proj_durations[proj] = proj_durations.get(proj, 0) + dur
        if is_active_interval:
            proj_active_durations[proj] = proj_active_durations.get(proj, 0) + dur

    # Authoritative keystroke count from keylogger if higher than window-tracker keys
    kl_presses = int((keylogger_data or {}).get("total_presses") or 0)
    if kl_presses > total_keys:
        total_keys = kl_presses

    session_min = round(total_session_ms / 60000, 1)
    active_min = round(total_active_ms / 60000, 1)
    passive_min = round(total_passive_ms / 60000, 1)

    # Compute realistic AFK (do not sum 24h AFK across multiple idle machines to >1440 min)
    raw_afk_min = round(sum(h["afk_ms"] for h in host_stats.values()) / 60000, 1)
    num_hosts = max(1, len(host_stats))
    afk_min = round(min(max(0.0, 1440.0 - session_min), raw_afk_min / num_hosts if num_hosts > 1 else raw_afk_min), 1)

    sorted_apps: List[Dict[str, Any]] = sorted(
        [
            {
                "app": k,
                "minutes": round(v / 60000, 1),
                "pct": round(v / total_session_ms * 100, 1) if total_session_ms > 0 else 0.0
            }
            for k, v in app_durations.items()
        ],
        key=lambda x: x["minutes"],
        reverse=True
    )
    sorted_cats: List[Dict[str, Any]] = sorted(
        [{"category": k, "minutes": round(v / 60000, 1)} for k, v in cat_durations.items()],
        key=lambda x: x["minutes"],
        reverse=True
    )
    sorted_projects: List[Dict[str, Any]] = sorted(
        [
            {
                "project": k,
                "minutes": round(v / 60000, 1),
                "hours": round(v / 3600000, 1),
                "active_minutes": round(proj_active_durations.get(k, 0) / 60000, 1),
                "pct": round(v / total_session_ms * 100, 1) if total_session_ms > 0 else 0.0,
                "commits": git_commits_by_proj.get(k, 0),
            }
            for k, v in proj_durations.items()
            if round(v / 60000, 1) >= 0.5
        ],
        key=lambda x: x["minutes"],
        reverse=True
    )
    kl_host_presses = (keylogger_data or {}).get("host_presses") or {}
    hosts_payload: List[Dict[str, Any]] = [
            {
                "host": h,
                "session_min": round(st["session_ms"] / 60000, 1),
                "active_min": round(st["active_ms"] / 60000, 1),
                "keys": max(st["keys"], int(kl_host_presses.get(h, 0))),
            }
            for h, st in host_stats.items()
            if st["session_ms"] > 0 or kl_host_presses.get(h, 0) > 0
    ]
    sorted_hosts = sorted(hosts_payload, key=itemgetter("session_min"), reverse=True)
    wins_payload: List[Dict[str, Any]] = [
        {"title": k, "minutes": round(v / 60000, 1)} for k, v in win_durations.items()
    ]
    sorted_wins = sorted(wins_payload, key=itemgetter("minutes"), reverse=True)[:10]

    return {
        "session_time_min": session_min,
        "active_time_min": active_min,
        "passive_time_min": passive_min,
        "afk_time_min": afk_min,
        "switches_count": len(rows),
        "total_keys": total_keys,
        "total_clicks": total_clicks,
        "total_moves": total_moves,
        "total_focus_min": active_min,
        "total_afk_min": afk_min,
        "apps": sorted_apps[:10],
        "categories": sorted_cats,
        "projects": sorted_projects,
        "hosts": sorted_hosts,
        "top_windows": sorted_wins,
    }

def gather_inbox_items(date_str: str) -> List[Dict[str, Any]]:
    """Gathers GTD thoughts recorded on date_str."""
    if is_postgres():
        import psycopg2
        from psycopg2.extras import RealDictCursor
        try:
            with psycopg2.connect(get_database_url()) as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("""
                        SELECT id, created_at, item_type, project_slug, title, target, clickup_url, summary
                        FROM inbox_items
                        WHERE DATE(created_at) = %s
                        ORDER BY id ASC;
                    """, (date_str,))
                    rows = cur.fetchall()
                    res = []
                    for r in rows:
                        d = dict(r)
                        if hasattr(d.get("created_at"), "isoformat"):
                            d["created_at"] = d["created_at"].isoformat()
                        res.append(d)
                    return res
        except Exception as e:
            logger.critical(f"❌ KRYTYCZNY BŁĄD BAZY POSTGRESQL (inbox_items): {e}", exc_info=True)
            raise RuntimeError(f"KRYTYCZNY BŁĄD: Połączenie z PostgreSQL dla inbox_items nie powiodło się: {e}") from e

    if not INBOX_DB_PATH.exists():
        return []

    try:
        with sqlite3.connect(INBOX_DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT id, created_at, item_type, project_slug, title, target, clickup_url, summary
                FROM inbox_items
                WHERE date(created_at) = ?
                ORDER BY id ASC
            """, (date_str,)).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        logger.critical(f"❌ KRYTYCZNY BŁĄD LOKALNEGO SQLITE (inbox_items): {e}", exc_info=True)
        raise RuntimeError(f"KRYTYCZNY BŁĄD: Odczyt SQLite inbox_items nie powiódł się: {e}") from e

def gather_location_telemetry(date_str: str) -> Dict[str, Any]:
    """Gathers mobile GPS and movement stats from the day timeline."""
    empty_stats = {
        "count": 0,
        "moving_pct": 0,
        "avg_battery_pct": 0,
        "distance_km": 0,
        "walk_minutes": 0,
        "vehicle_minutes": 0,
    }
    try:
        api_url = os.getenv("LOCATION_API_URL", "").rstrip("/")
        if api_url:
            resp = httpx.get(f"{api_url}/api/v1/telemetry/timeline", params={"target_date": date_str}, timeout=30.0)
            resp.raise_for_status()
            day = resp.json()
        else:
            from .location import build_day_timeline
            day = build_day_timeline(date_str)

        stats = day.get("stats") or {}
        total_mins = (stats.get("stationary_minutes") or 0) + (stats.get("moving_minutes") or 0)
        return {
            "count": day.get("total_points") or 0,
            "moving_pct": round((stats.get("moving_minutes") or 0) / total_mins * 100, 1) if total_mins else 0,
            "avg_battery_pct": stats.get("avg_battery_pct") or 0,
            "distance_km": stats.get("distance_km") or 0,
            "walk_minutes": stats.get("walk_minutes") or 0,
            "vehicle_minutes": stats.get("vehicle_minutes") or 0,
        }
    except Exception as e:
        logger.warning(f"Brak telemetrii lokalizacji dla {date_str} ({e})")
        return empty_stats

async def _fetch_all_team_tasks(client: httpx.AsyncClient, params: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetches every page of /team/{id}/task for params. Raises on any non-200 page."""
    tasks: List[Dict[str, Any]] = []
    page = 0
    while True:
        r = await client.get(
            f"https://api.clickup.com/api/v2/team/{CLICKUP_WORKSPACE_ID}/task",
            headers={"Authorization": CLICKUP_API_TOKEN},
            params={**params, "page": page},
        )
        r.raise_for_status()
        data = r.json()
        batch = data.get("tasks", [])
        tasks.extend(batch)
        if data.get("last_page", True) or len(batch) < 100:
            return tasks
        page += 1

async def gather_clickup_daily_status(date_str: str) -> Dict[str, Any]:
    """Fetches ClickUp tasks planned for date_str (or overdue) and tasks completed on date_str."""
    empty: Dict[str, Any] = {"due_today": [], "overdue": [], "closed_today": [], "errors": []}
    if not CLICKUP_API_TOKEN or not CLICKUP_WORKSPACE_ID:
        return {**empty, "errors": ["brak CLICKUP_API_TOKEN / CLICKUP_WORKSPACE_ID"]}

    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=WARSAW_TZ)
        start_of_day = int(dt.timestamp() * 1000)
        end_of_day = start_of_day + 86400 * 1000 - 1
    except Exception:
        return {**empty, "errors": [f"niepoprawna data {date_str}"]}

    def info(t: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": t.get("id"),
            "name": t.get("name"),
            "list": t.get("list", {}).get("name", ""),
            "url": t.get("url") or f"https://app.clickup.com/t/{t.get('id')}",
        }

    due_today = []
    overdue = []
    closed_today: Dict[str, Dict[str, Any]] = {}
    touched_today: List[Dict[str, Any]] = []
    errors: List[str] = []

    async with httpx.AsyncClient(timeout=30.0) as client:
        # Closed-type statuses carry date_done; custom "completed" statuses only bump date_updated.
        try:
            for t in await _fetch_all_team_tasks(client, {
                "include_closed": "true", "subtasks": "true",
                "date_done_gt": start_of_day, "date_done_lt": end_of_day,
            }):
                closed_today[t["id"]] = info(t)
            for t in await _fetch_all_team_tasks(client, {
                "include_closed": "true", "subtasks": "true",
                "date_updated_gt": start_of_day, "date_updated_lt": end_of_day,
            }):
                if is_task_done(t):
                    closed_today.setdefault(t["id"], info(t))
                elif t["id"] not in closed_today:
                    due_ms = t.get("due_date")
                    touched_today.append({
                        **info(t),
                        "status": t.get("status", {}).get("status", ""),
                        "due_date_str": datetime.fromtimestamp(int(due_ms) / 1000.0, tz=WARSAW_TZ).strftime("%Y-%m-%d") if due_ms else None,
                    })
        except Exception as e:
            logger.warning(f"Error fetching closed ClickUp tasks: {e}")
            errors.append(f"zamknięte zadania: {e}")

        try:
            for t in await _fetch_all_team_tasks(client, {
                "include_closed": "false", "subtasks": "true", "due_date_lt": end_of_day,
            }):
                due_ms = t.get("due_date")
                if not due_ms or is_task_done(t):
                    continue
                due_val = int(due_ms)
                t_info = {
                    **info(t),
                    "due_date_str": datetime.fromtimestamp(due_val / 1000.0, tz=WARSAW_TZ).strftime("%Y-%m-%d"),
                }
                if start_of_day <= due_val <= end_of_day:
                    due_today.append(t_info)
                elif due_val < start_of_day:
                    overdue.append(t_info)
        except Exception as e:
            logger.warning(f"Error fetching due ClickUp tasks: {e}")
            errors.append(f"zadania z terminem: {e}")

        # Comments are where a completed step of a multi-step task gets recorded.
        async def comments_on_day(task_id: str) -> List[str]:
            try:
                r = await client.get(
                    f"https://api.clickup.com/api/v2/task/{task_id}/comment",
                    headers={"Authorization": CLICKUP_API_TOKEN},
                )
                r.raise_for_status()
                return [
                    " ".join((c.get("comment_text") or "").split())[:300]
                    for c in r.json().get("comments", [])
                    if start_of_day <= int(c.get("date") or 0) <= end_of_day and (c.get("comment_text") or "").strip()
                ]
            except Exception as e:
                logger.warning(f"Error fetching comments for ClickUp task {task_id}: {e}")
                return []

        touched_today = touched_today[:40]
        for t, comments in zip(touched_today, await asyncio.gather(*(comments_on_day(t["id"]) for t in touched_today))):
            t["comments_today"] = comments

    planned: Dict[str, Dict[str, Any]] = {t["id"]: dict(t) for t in load_daily_plan(date_str).values()}
    for t in due_today:
        planned.setdefault(t["id"], dict(t))
    touched_by_id = {t["id"]: t for t in touched_today}
    unknown = [tid for tid in planned if tid not in closed_today and tid not in touched_by_id and tid not in {t["id"] for t in due_today}]
    current = await fetch_multiple_tasks(unknown) if unknown else {}
    for tid, t in planned.items():
        if tid in closed_today:
            t["outcome"] = "zamknięte"
        elif tid in touched_by_id:
            tt = touched_by_id[tid]
            t["comments_today"] = tt.get("comments_today", [])
            if tt.get("due_date_str") and tt["due_date_str"] > date_str:
                t["outcome"] = f"krok wykonany, następna akcja {tt['due_date_str']}"
            else:
                t["outcome"] = "ruszone, termin bez zmian"
        elif tid in current:
            ct = current[tid]
            due_ms = ct.get("due_date")
            new_due = datetime.fromtimestamp(int(due_ms) / 1000.0, tz=WARSAW_TZ).strftime("%Y-%m-%d") if due_ms else None
            if is_task_done(ct):
                t["outcome"] = "zamknięte później"
            elif new_due and new_due > date_str:
                t["outcome"] = f"przesunięte później na {new_due}"
            else:
                t["outcome"] = "nieruszone"
        else:
            t["outcome"] = "nieruszone"

    # Most recently due first: those are the ones being actively worked down.
    overdue.sort(key=lambda t: t["due_date_str"], reverse=True)

    return {
        "due_today": due_today,
        "overdue": overdue[:15],
        "closed_today": list(closed_today.values()),
        "touched_today": touched_today,
        "planned": list(planned.values()),
        "planned_count": len(planned),
        "plan_snapshot": bool(load_daily_plan(date_str)),
        "due_today_count": len(due_today),
        "overdue_count": len(overdue),
        "closed_today_count": len(closed_today),
        "touched_today_count": len(touched_today),
        "errors": errors,
    }

def build_journal_llm_prompt(date_str: str, data: Dict[str, Any]) -> str:
    """Constructs the comprehensive, rich prompt for AI models (DeepSeek-V3, Claude, Gemini)."""
    cu = data.get("clickup", {})
    due_today_lines = [
        f"- [#{t['id']}] {t['name']} (Lista: {t['list']}) — **{t.get('outcome', '?')}** — {t['url']}"
        + "".join(f"\n  - 💬 {c}" for c in t.get("comments_today", []))
        for t in cu.get("planned", cu.get("due_today", []))
    ]
    overdue_lines = [f"- [#{t['id']}] {t['name']} (Termin: {t['due_date_str']}, Lista: {t['list']}) — {t['url']}" for t in cu.get("overdue", [])]
    closed_today_lines = [f"- [#{t['id']}] {t['name']} (Lista: {t['list']}) — {t['url']}" for t in cu.get("closed_today", [])]
    touched_lines = [
        f"- [#{t['id']}] {t['name']} (Status: {t['status']}, Termin teraz: {t['due_date_str'] or 'brak'}, Lista: {t['list']}) — {t['url']}"
        + "".join(f"\n  - 💬 {c}" for c in t.get("comments_today", []))
        for t in cu.get("touched_today", [])
    ]
    touched_text = "\n".join(touched_lines) if touched_lines else "_Żadne otwarte zadanie nie było tego dnia edytowane._"

    due_today_text = "\n".join(due_today_lines) if due_today_lines else "_Brak zadań z terminem przypadającym na ten dzień._"
    if due_today_lines:
        due_today_text = f"Zaplanowanych: **{len(due_today_lines)}** (wynik przy każdym zadaniu):\n{due_today_text}"
    if not cu.get("plan_snapshot", True):
        due_today_text = (
            "_Brak zrzutu planu z tego dnia: zadania z terminem na ten dzień przesunięte w ciągu dnia nie są tu widoczne "
            "(są w „ruszone dzisiaj”). Nie podawaj „0 zaplanowanych” jako faktu._\n" + due_today_text
        )
    overdue_text = "\n".join(overdue_lines) if overdue_lines else "_Brak zaległych zadań w ClickUp._"
    closed_today_text = "\n".join(closed_today_lines) if closed_today_lines else "_Brak zadań oznaczonych jako zamknięte dzisiaj w ClickUp._"
    if cu.get("overdue_count", 0) > len(overdue_lines):
        overdue_text = (
            f"Zaległych łącznie: **{cu['overdue_count']}** (backlog systematycznie wyrabiany; "
            f"poniżej {len(overdue_lines)} z najświeższym terminem):\n{overdue_text}"
        )
    if cu.get("errors"):
        clickup_warning = (
            "⚠️ **DANE Z CLICKUP NIEKOMPLETNE** (" + "; ".join(cu["errors"]) + "). "
            "Puste listy poniżej NIE oznaczają braku zadań — nie wyciągaj wniosków o stanie ClickUp.\n\n"
        )
        due_today_text = clickup_warning + due_today_text

    web = data.get("web", {})
    web_lines = [f"- `{d['domain']}` ({d['visits']} odsłon)" for d in web.get("domains", [])]
    web_text = "\n".join(web_lines) if web_lines else "_Brak danych telemetrycznych sieci._"

    git = data.get("git", [])
    git_lines = []
    for g in git:
        proj_tag = f" [projekt: #{g['project']}]" if g.get("project") else ""
        git_lines.append(f"Repozytorium `{g['repo']}`{proj_tag} ({g['count']} commitów):")
        for c in g.get("commits", []):
            git_lines.append(f"  - `{c}`")
    git_text = "\n".join(git_lines) if git_lines else "_Brak wypchniętych commitów dzisiaj._"

    w = data.get("windows", {})
    session_min = w.get("session_time_min", 0.0)
    session_h = round(session_min / 60, 1)
    active_min = w.get("active_time_min", 0.0)
    active_h = round(active_min / 60, 1)
    passive_min = w.get("passive_time_min", 0.0)
    afk_min = w.get("afk_time_min", 0.0)
    total_keys = w.get("total_keys", 0)
    apps_lines = [f"- `{a['app']}`: {a['minutes']} min ({a.get('pct', 0.0)}%)" for a in w.get("apps", [])]
    apps_text = "\n".join(apps_lines) if apps_lines else "_Brak danych o aplikacjach._"

    proj_lines = [
        f"- `#{p['project']}`: **{p['minutes']} min** (~{p['hours']}h, {p['pct']}% sesji, aktywnie {p['active_minutes']} min"
        + (f", {p['commits']} commitów" if p.get("commits") else "") + ")"
        for p in w.get("projects", [])
    ]
    projects_text = "\n".join(proj_lines) if proj_lines else "_Brak przypisanego czasu do projektów._"

    hosts_lines = [
        f"- `{h['host']}`: sesja {h['session_min']} min, aktywnie {h['active_min']} min, {h['keys']:,} klawiszy"
        for h in w.get("hosts", [])
    ]
    hosts_text = "\n".join(hosts_lines) if hosts_lines else "_Brak podziału na maszyny._"

    inbox = data.get("inbox", [])
    inbox_lines = [f"- [{it['item_type'].upper()}] #{it['project_slug']} — {it['title']} ({it['target']})" for it in inbox]
    inbox_text = "\n".join(inbox_lines) if inbox_lines else "_Brak notatek z dyktafonu w tym dniu._"

    atuin = [c for c in data.get("atuin", []) if c.get("is_unique")]
    atuin_lines = [
        f"- [{c['host']}] (`{c['cwd']}` → `#{c['project'] or 'inne'}`): `{c['cmd']}`"
        for c in atuin[:40]
    ]
    atuin_text = "\n".join(atuin_lines) if atuin_lines else "_Brak zarejestrowanych komend w Atuin._"

    raw_stream = data.get("raw_stream", "").strip()

    who = profile().owner_label()
    stations = profile().workstation_sentence() or "Właściciel pracuje na swoich stacjach roboczych."
    prompt = (
        f"# 🧭 Polecenie dla Asystenta AI: Synteza Dnia i Strategiczny Audyt ({date_str})\n\n"
        f"Jesteś osobistym Chief of Staff, partnerem architektonicznym i bezwzględnie pragmatycznym analitykiem {who}.\n"
        f"Twoim celem jest rzetelna analiza dnia {date_str} na podstawie surowych faktów i danych telemetrycznych. {stations}\n\n"
        f"## 🧭 ZASADY ANALITYCZNE I STYL PRACY:\n"
        f"1. **BEZ MORALIZOWANIA I COACHINGOWEGO BEŁKOTU:** Pisz konkretnym, technicznym językiem inżynierskim. Odrzucamy puste pochwały i lanie wody.\n"
        f"2. **SPECYFIKA WORKFLOW:** Szybkie przełączanie między oknami (terminal, przeglądarka, edytor) to naturalny stan flow i pracy z agentami AI, a NIE rozproszenie. {stations}\n"
        f"3. **ALOKACJA CZASU NA PROJEKTY I DELTA Z CLICKUP:** Oceń jak czas sesji rozłożył się na konkretne projekty (`Czas Pracy wg Projektów`) i zestaw to z zadaniami z ClickUp, wypchniętymi commitami Git oraz strumieniem z keyloggera.\n"
        f"4. **FUCKUP INDEX & DIAGNOZA OPORU:** Bez owijania w bawełnę — oceń poziom rozjazdu (Fuckup Index w skali 1-10) między priorytetami w ClickUp a realną pracą.\n"
        f"5. **ROZWIĄZANIA:** Zaproponuj 2–3 konkretne, małe kroki odblokowujące na jutro.\n"
        f"6. **ZADANIA WIELOETAPOWE W CLICKUP:** Wiele zadań wymaga kilku kroków (np. legitymacja: naklejka → podanie do dziekana → mObywatel). "
        f"Wykonanie kroku i przesunięcie terminu na datę następnej akcji to POSTĘP, a nie „administracja planem”, „brak planu” ani rozjazd planu z rzeczywistością. "
        f"Zadania ruszone danego dnia licz jako zrealizowaną część planu; „0 na dziś / 0 zamkniętych” przy ruszonych zadaniach NIE jest dowodem, że ClickUp nie działa. "
        f"Komentarzy nie chwal przesadnie — wystarczy uwzględnić je jako fakty o wykonanej pracy.\n\n"
        f"## 📋 WYMAGANY FORMAT SYNTEZY (Czysty Markdown):\n\n"
        f"### 📊 Diagram Dnia (Mermaid)\n"
        f"(Wygeneruj czytelny diagram Mermaid typu `graph TD` obrazujący strukturę dnia: projekty z czasem pracy, główne wątki, dowiezione commity i zaległości)\n\n"
        f"### ⚖️ Plan vs Rzeczywistość (ClickUp vs Fakty i Projekty)\n"
        f"(Konkretne zestawienie: co było w ClickUp vs ile czasu poszło na poszczególne projekty i co zostało realnie dowiezione w kodzie/administracji)\n\n"
        f"### ⏱️ Czas Pracy, Projekty & Główne Osiągnięcia\n"
        f"(Bilans czasu pracy na projektach i maszynach `mac`/`rog`, opis zrealizowanych commitów, promptów AI i prac inżynierskich)\n\n"
        f"### 🚨 Fuckup Index & Diagnoza Rozjazdu\n"
        f"(Szczera ocena: co wywołało opór poznawczy, które ważne tematy leżą odłogiem)\n\n"
        f"### 🛠️ Plan Naprawczy na Jutro\n"
        f"(2-3 twarde, małe kroki odblokowujące najważniejsze tematy)\n\n"
        f"---\n\n"
        f"## 📦 ZEBRANE DANE TELEMETRYCZNE I BIZNESOWE ({date_str}):\n\n"
        f"### 📋 Plan dnia z ClickUp ({date_str}) — zadania z terminem na ten dzień (także przesunięte w ciągu dnia):\n"
        f"{due_today_text}\n\n"
        f"### 📋 Zadania zamknięte dzisiaj w ClickUp:\n"
        f"{closed_today_text}\n\n"
        f"### 📋 Zadania ruszone dzisiaj w ClickUp (otwarte, edytowane tego dnia: przesunięcie terminu, zmiana statusu, opisu):\n"
        f"_Termin pokazany jest według stanu obecnego; zadanie, które miało termin na dziś i zostało przesunięte, jest tutaj, a nie w „na dziś”. "
        f"Typowo: wykonano krok zadania wieloetapowego i ustawiono termin następnej akcji (💬 = komentarze z tego dnia)._\n"
        f"{touched_text}\n\n"
        f"### 📋 Najważniejsze zaległe zadania w ClickUp:\n"
        f"{overdue_text}\n\n"
        f"### 🎯 Czas Pracy wg Projektów (Alokacja Czasu):\n"
        f"{projects_text}\n\n"
        f"### ⏱️ Telemetria Stacji Roboczych (`mac` + `rog`):\n"
        f"- Czas sesji łącznie: {session_min} min (~{session_h}h)\n"
        f"- Czas aktywnej interakcji: {active_min} min (~{active_h}h) — {total_keys:,} naciśnięć klawiszy\n"
        f"- Pasywny podgląd: {passive_min} min\n"
        f"- Czas AFK: {afk_min} min\n\n"
        f"Podział na maszyny:\n"
        f"{hosts_text}\n\n"
        f"Główne aplikacje:\n"
        f"{apps_text}\n\n"
        f"### 💻 Wypchnięte Commity Git (`mac` + `rog`):\n"
        f"{git_text}\n\n"
        f"### 🖥️ Wykonane Komendy Terminala (Atuin CWD):\n"
        f"{atuin_text}\n\n"
        f"### 🌐 Odwiedzone Domeny WWW (Network Tracker):\n"
        f"{web_text}\n\n"
        f"### 🎙️ Nowe Myśli z Dyktafonu:\n"
        f"{inbox_text}\n\n"
    )

    if raw_stream:
        # Limit raw stream in prompt to 18000 chars so we never overflow context while keeping full detail
        trimmed_stream = raw_stream if len(raw_stream) <= 18000 else (raw_stream[:18000] + "\n\n...[strumień skrócony dla limitu tokenów]...")
        prompt += (
            f"### 📜 Surowy Strumień Myśli, Poleceń Terminala i Promptów AI (zrekonstruowany z Keyloggera `mac` + `rog`):\n"
            f"{trimmed_stream}\n"
        )

    return prompt

async def generate_ai_journal_synthesis(date_str: str, data: Dict[str, Any]) -> str:
    """Uses DeepSeek-V3 or Groq fallback to generate rigorous executive summary with Mermaid diagram."""
    prompt = build_journal_llm_prompt(date_str, data)

    # 1. Try DeepSeek if configured
    if DEEPSEEK_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    "https://api.deepseek.com/chat/completions",
                    headers={
                        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": "deepseek-chat",
                        "messages": [
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": 0.3,
                        "max_tokens": 3500
                    }
                )
                if resp.status_code == 200:
                    content = resp.json()["choices"][0]["message"]["content"]
                    return str(content).strip()
                else:
                    logger.warning(f"DeepSeek API error {resp.status_code}: {resp.text}")
        except Exception as e:
            logger.warning(f"Exception during DeepSeek synthesis: {e}")

    # 2. Try Groq fallback if configured
    if GROQ_API_KEY:
        for groq_model in ("openai/gpt-oss-120b", "qwen/qwen3.8-27b"):
            try:
                async with httpx.AsyncClient(timeout=60.0) as client:
                    resp = await client.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={
                            "Authorization": f"Bearer {GROQ_API_KEY}",
                            "Content-Type": "application/json"
                        },
                        json={
                            "model": groq_model,
                            "messages": [
                                {"role": "user", "content": prompt}
                            ],
                            "temperature": 0.3,
                            "max_tokens": 3500
                        }
                    )
                    if resp.status_code == 200:
                        content = resp.json()["choices"][0]["message"]["content"]
                        return str(content).strip()
                    else:
                        logger.warning(f"Groq API ({groq_model}) error {resp.status_code}: {resp.text}")
            except Exception as e:
                logger.warning(f"Exception during Groq ({groq_model}) synthesis: {e}")

    if not DEEPSEEK_API_KEY and not GROQ_API_KEY:
        return (
            f"> ℹ️ **Brak klucza DEEPSEEK_API_KEY lub GROQ_API_KEY w .env.**\n"
            f"> Pełny prompt ze wszystkimi danymi jest dostępny pod adresem: "
            f"[/api/v1/journal/prompt?date={date_str}](/api/v1/journal/prompt?date={date_str}).\n"
            f"> Możesz skopiować go komendą `brain journal copy {date_str}` i wkleić do Claude lub Gemini."
        )

    return (
        f"> ⚠️ **Błąd API podczas generowania syntezy AI przez DeepSeek i Groq.**\n"
        f"> Pełny prompt gotowy do skopiowania do Claude / Gemini: `brain journal copy {date_str}`."
    )

async def get_journal_prompt(date_str: Optional[str] = None) -> str:
    """Builds and returns the full rich prompt for a given date."""
    if not date_str:
        now = datetime.now(WARSAW_TZ)
        date_str = now.strftime("%Y-%m-%d") if now.hour >= 21 else (now - timedelta(days=1)).strftime("%Y-%m-%d")

    git_stats = gather_git_commits(date_str)
    keylogger_data = await gather_keylogger_telemetry(date_str)
    atuin_commands = gather_atuin_commands(date_str)
    web_stats = gather_web_telemetry(date_str)
    win_stats = gather_window_stats(
        date_str,
        git_stats=git_stats,
        keylogger_data=keylogger_data,
        atuin_commands=atuin_commands,
        web_stats=web_stats,
    )
    inbox_items = gather_inbox_items(date_str)
    loc_stats = gather_location_telemetry(date_str)
    clickup_stats = await gather_clickup_daily_status(date_str)

    data = {
        "windows": win_stats,
        "inbox": inbox_items,
        "location": loc_stats,
        "git": git_stats,
        "keylogger": keylogger_data,
        "atuin": atuin_commands,
        "raw_stream": keylogger_data.get("raw_stream", ""),
        "clickup": clickup_stats,
        "web": web_stats,
    }
    return build_journal_llm_prompt(date_str, data)

async def generate_daily_journal(date_str: Optional[str] = None, force: bool = False) -> Dict[str, Any]:
    """Main pipeline for aggregating day's telemetry and creating/updating doc/days/YYYY-MM-DD.md."""
    date_str = resolve_journal_date(date_str, force=force)

    logger.info(f"Generating Autonomous Daily Journal for {date_str}...")

    # 1. Gather all streams (multi-host: mac + rog via ClickHouse)
    git_stats = gather_git_commits(date_str)
    keylogger_data = await gather_keylogger_telemetry(date_str)
    atuin_commands = gather_atuin_commands(date_str)
    web_stats = gather_web_telemetry(date_str)
    win_stats = gather_window_stats(
        date_str,
        git_stats=git_stats,
        keylogger_data=keylogger_data,
        atuin_commands=atuin_commands,
        web_stats=web_stats,
    )
    inbox_items = gather_inbox_items(date_str)
    loc_stats = gather_location_telemetry(date_str)
    clickup_stats = await gather_clickup_daily_status(date_str)
    raw_stream = keylogger_data.get("raw_stream", "")

    data = {
        "windows": win_stats,
        "inbox": inbox_items,
        "location": loc_stats,
        "git": git_stats,
        "keylogger": keylogger_data,
        "atuin": atuin_commands,
        "raw_stream": raw_stream,
        "clickup": clickup_stats,
        "web": web_stats,
    }

    # 2. Generate LLM synthesis
    ai_synthesis = await generate_ai_journal_synthesis(date_str, data)

    # 3. Read existing manual content if present
    DAYS_ROOT.mkdir(parents=True, exist_ok=True)
    journal_path = DAYS_ROOT / f"{date_str}.md"
    existing_manual_content = ""

    if journal_path.exists():
        with open(journal_path, "r", encoding="utf-8") as f:
            full_text = f.read()
            if "## 🤖 Autonomiczna Synteza Dnia" in full_text:
                existing_manual_content = full_text.split("## 🤖 Autonomiczna Synteza Dnia")[0].strip()
            else:
                existing_manual_content = full_text.strip()

        lines = [l for l in existing_manual_content.splitlines() if not l.startswith(f"# 📅 Dziennik Dnia") and l.strip() != "---"]
        existing_manual_content = "\n".join(lines).strip()

    # 4. Build Markdown sections
    # Projects table
    projects_md = ""
    if win_stats.get("projects"):
        projects_md = "\n| Projekt | Czas sesji | Czas aktywny | Udział | Commity |\n| :--- | :--- | :--- | :--- | :--- |\n"
        for p in win_stats["projects"]:
            commits_str = f"`{p['commits']}`" if p.get("commits") else "—"
            projects_md += (
                f"| **`#{p['project']}`** | **{p['minutes']} min** (~{p['hours']}h) | "
                f"{p['active_minutes']} min | {p['pct']}% | {commits_str} |\n"
            )
    else:
        projects_md = "_Brak przypisanego czasu do projektów w tym dniu._\n"

    # Hosts breakdown
    hosts_md = ""
    if win_stats.get("hosts"):
        hosts_parts = [
            f"`{h['host']}`: **{h['session_min']} min** sesji ({h['active_min']} min aktywnie, {h['keys']:,} klawiszy)"
            for h in win_stats["hosts"]
        ]
        hosts_md = "- **Podział na stacje robocze:** " + " · ".join(hosts_parts) + "\n"

    # Apps table
    apps_md = ""
    if win_stats["apps"]:
        apps_md = "\n| Aplikacja | Czas (min) | Udział |\n| :--- | :--- | :--- |\n"
        for app in win_stats["apps"]:
            pct_str = f"{app.get('pct', 0.0)}%"
            apps_md += f"| `{app['app']}` | **{app['minutes']} min** | {pct_str} |\n"
    else:
        apps_md = "_Brak zarejestrowanych okien w tym dniu._\n"

    # Keylogger & Shell section
    kl_total = keylogger_data.get("total_presses", 0)
    kl_hosts = keylogger_data.get("host_presses") or {}
    kl_hosts_str = ", ".join(f"`{h}`: {cnt:,}" for h, cnt in sorted(kl_hosts.items(), key=lambda x: x[1], reverse=True))
    kl_chunks = keylogger_data.get("total_chunks", 0)
    kl_words = keylogger_data.get("total_words", 0)
    kl_sessions = keylogger_data.get("sessions_count", 0)
    kl_prompts = keylogger_data.get("prompts_count", 0)
    kl_shell = keylogger_data.get("shell_count", 0)

    keylogger_md = (
        f"## ⌨️ Telemetria Klawiatury i Strumień Myśli (Keylogger)\n\n"
        f"- **Naciśnięcia klawiszy (Keylogger PRESS):** `{kl_total:,}`"
        + (f" ({kl_hosts_str})" if kl_hosts_str else "") + "\n"
        f"- **Zrekonstruowane bloki myśli / tekstu:** `{kl_chunks}` bloków (`{kl_words:,}` słów w `{kl_sessions}` sesjach)\n"
        f"- **Struktura wpisów:** `{kl_prompts}` promptów/pytań AI, `{kl_shell}` poleceń terminala, `{keylogger_data.get('notes_count', 0)}` notatek/wpisów\n"
    )

    unique_atuin = [c for c in atuin_commands if c.get("is_unique")]
    if unique_atuin:
        keylogger_md += "\n### 🖥️ Kluczowe polecenia terminala (Atuin History):\n"
        for c in unique_atuin[:20]:
            proj_badge = f" `#{c['project']}`" if c.get("project") else ""
            keylogger_md += f"- `[{c['host']}]`{proj_badge} (`{c['cwd']}`): `{c['cmd']}`\n"

    if raw_stream:
        keylogger_md += (
            f"\n<details>\n"
            f"<summary>📜 <b>Pełny zrekonstruowany strumień z keyloggera ({kl_chunks} wpisów, {kl_words:,} słów) — kliknij aby rozwinąć</b></summary>\n\n"
            f"{raw_stream}\n\n"
            f"</details>\n"
        )

    # Git commits
    git_md = ""
    if git_stats:
        for g in git_stats:
            proj_badge = f" — projekt `#{g['project']}`" if g.get("project") else ""
            git_md += f"\n**Repozytorium `{g['repo']}`{proj_badge} ({g['count']} commitów):**\n"
            for c in g["commits"]:
                git_md += f"- `{c}`\n"
    else:
        git_md = "_Brak commitów w repozytoriach dzisiaj._\n"

    # Captured thoughts
    thoughts_md = ""
    if inbox_items:
        for it in inbox_items:
            target_badge = "🤖 AI" if it["target"] == "ai_agent" else f"👤 {profile().owner_label()}"
            cu_link = f" [ClickUp]({it['clickup_url']})" if it.get("clickup_url") else ""
            thoughts_md += f"- **[{it['item_type'].upper()}]** `#{it['project_slug']}` — **{it['title']}** ({target_badge}){cu_link}\n"
    else:
        thoughts_md = "_Brak nowych notatek z dyktafonu w tym dniu._\n"

    # Telemetry section
    session_h = round(win_stats["session_time_min"] / 60, 1)
    active_h = round(win_stats["active_time_min"] / 60, 1)
    passive_h = round(win_stats["passive_time_min"] / 60, 1)
    afk_h = round(win_stats["afk_time_min"] / 60, 1)

    if win_stats["session_time_min"] > 0 or win_stats["afk_time_min"] > 0 or kl_total > 0:
        telemetry_md = (
            f"## ⏱️ Telemetria Stacji Roboczej (`mac` + `rog`)\n\n"
            f"- **Czas sesji przy stacji (Screen Time):** `{win_stats['session_time_min']} min` (~{session_h}h)\n"
            f"  - **Czas aktywnej interakcji:** `{win_stats['active_time_min']} min` (~{active_h}h) — {win_stats['total_keys']:,} klawiszy, {win_stats['total_clicks']:,} klików\n"
            f"  - **Pasywny podgląd / czytanie:** `{win_stats['passive_time_min']} min` (~{passive_h}h)\n"
            f"{hosts_md}"
            f"- **Czas bezczynności (AFK / Lock):** `{win_stats['afk_time_min']} min` (~{afk_h}h)\n"
            f"- **Intensywność pętli (Przełączenia okien):** `{win_stats['switches_count']}` zdarzeń\n\n"
            f"### 🎯 Czas Pracy wg Projektów:\n"
            f"{projects_md}\n"
            f"### 🖥️ Aktywność w Aplikacjach:\n"
            f"{apps_md}\n"
        )
    else:
        telemetry_md = (
            f"## ⏱️ Telemetria Stacji Roboczej\n\n"
            f"_Brak zarejestrowanych okien i zdarzeń stacji w tym dniu._\n\n"
        )

    # Build final document
    md_output = f"# 📅 Dziennik Dnia: {date_str}\n\n"
    if existing_manual_content:
        md_output += f"{existing_manual_content}\n\n---\n\n"

    md_output += (
        f"## 🤖 Autonomiczna Synteza Dnia (AI Executive Summary)\n\n"
        f"{ai_synthesis}\n\n"
        f"---\n\n"
        f"{telemetry_md}"
        f"---\n\n"
        f"{keylogger_md}\n"
        f"---\n\n"
        f"## 💻 Wypchnięte Commity Git\n"
        f"{git_md}\n"
        f"---\n\n"
        f"## 🎙️ Przechwycone Myśli i Zadania GTD\n"
        f"{thoughts_md}\n"
    )

    if loc_stats["count"] > 0:
        md_output += (
            f"---\n\n"
            f"## 📍 Mobilność i Smartfon (RedMagic 9 Pro)\n\n"
            f"- **Zebrane punkty GPS:** `{loc_stats['count']}`\n"
            f"- **W ruchu:** `{loc_stats['moving_pct']}%` czasu "
            f"(pieszo `{loc_stats['walk_minutes']} min`, pojazdem `{loc_stats['vehicle_minutes']} min`, `{loc_stats['distance_km']} km`)\n"
            f"- **Średnia bateria telefonu:** `{loc_stats['avg_battery_pct']}%`\n"
        )

    with open(journal_path, "w", encoding="utf-8") as f:
        f.write(md_output.strip() + "\n")

    logger.info(f"✓ Dziennik dnia zaktualizowany w {journal_path}")

    return {
        "status": "success",
        "date": date_str,
        "file_path": str(journal_path),
        "session_min": win_stats["session_time_min"],
        "active_min": win_stats["active_time_min"],
        "passive_min": win_stats["passive_time_min"],
        "afk_min": win_stats["afk_time_min"],
        "switches_count": win_stats["switches_count"],
        "total_keys": win_stats["total_keys"],
        "projects": win_stats["projects"],
        "focus_min": win_stats["active_time_min"],
        "total_focus_min": win_stats["active_time_min"],
        "total_afk_min": win_stats["afk_time_min"],
        "commits_count": sum(g["count"] for g in git_stats),
        "inbox_count": len(inbox_items),
        "ai_synthesis": ai_synthesis,
        "markdown_content": md_output.strip() + "\n",
    }
