import json
import logging
import math
import os
import sqlite3
import urllib.request
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .db import LOCAL_TZ, to_local_iso, update_telemetry_quality, is_postgres, get_database_url

router = APIRouter(tags=["location"])
logger = logging.getLogger("gtd-location")

DB_PATH = Path.home() / ".local" / "share" / "brain-gtd" / "gtd_inbox.db"
MAPS_API_KEY = os.getenv("MAPS_API_KEY", "")


def normalize_point_dt(rec_val: Any) -> Optional[datetime]:
    """Zamienia znacznik czasu punktu na czas lokalny instalacji (do arytmetyki i wyświetlania)."""
    if not rec_val:
        return None
    try:
        return datetime.fromisoformat(to_local_iso(rec_val)).replace(tzinfo=None)
    except ValueError:
        logger.warning(f"Unparseable telemetry timestamp: {rec_val!r}")
        return None


def day_bounds(day: str) -> tuple:
    """Range on the local-time ISO strings covering one local day (index-friendly)."""
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    return (day, next_day)


def local_now() -> datetime:
    return datetime.now(LOCAL_TZ).replace(tzinfo=None)


def detect_source(raw_str: Optional[str]) -> str:
    """Labels the client app that produced a point, based on its raw payload."""
    if not raw_str:
        return "Brain Companion (stary format)"
    try:
        raw = json.loads(raw_str)
    except (TypeError, ValueError):
        return "Google Takeout"
    if not isinstance(raw, dict):
        return "Nieznane"
    # Jawne `source` (ustawia je silnik przy przyjęciu punktu) wygrywa z heurystyką
    # pól: GPSLogger też potrafi wysłać `altitude`, a wtedy szedł jako Traccar.
    explicit = {"traccar": "Traccar", "gpslogger": "GPSLogger", "companion": "Brain Companion"}
    if raw.get("source") in explicit:
        label = explicit[raw["source"]]
        return f"Traccar ({raw.get('id', 'client')})" if label == "Traccar" else label
    if raw.get("_type") == "location" or "tid" in raw or "topic" in raw:
        topic = raw.get("topic", "")
        return f"OwnTracks ({topic.split('/')[-1] if topic else raw.get('tid', 'mobile')})"
    if raw.get("source") == "traccar" or "altitude" in raw:
        return f"Traccar ({raw.get('id', 'client')})"
    if raw.get("source") == "gpslogger" or "time" in raw:
        return "GPSLogger"
    if raw.get("source") == "companion":
        return "Brain Companion"
    if raw.get("source"):
        return str(raw.get("source"))
    return "GPSLogger / Webhook"


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _normalize_pg_point_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Sprowadza wiersz telemetrii z Postgresa do kontraktu, który widzi SQLite.

    psycopg2 oddaje TIMESTAMPTZ jako `datetime`, a JSONB jako dict/list — a cała
    reszta silnika (dziennik, mapa, `detect_source`) oczekuje lokalnego ISO
    stringa i tekstu JSON. Bez tej normalizacji ta sama funkcja zwracała różne
    typy w zależności od backendu, a `detect_source` na dicie twierdził, że
    każdy punkt to „Google Takeout”. Wykryte przez test kontraktu.
    """
    if isinstance(row.get("recorded_at"), datetime):
        row["recorded_at"] = to_local_iso(row["recorded_at"])
    if isinstance(row.get("raw_payload"), (dict, list)):
        row["raw_payload"] = json.dumps(row["raw_payload"])
    return row


def _recent_points(limit: int, columns: str) -> List[Dict[str, Any]]:
    """Ostatnie punkty telemetrii — z Postgresa, gdy jest ustawiony (pełna historia).

    Wcześniej dziennik i liczniki czytały wyłącznie lokalny bufor SQLite, a mapa
    Postgresa, więc ta sama instalacja pokazywała dwie różne liczby punktów
    (bufor od ostatniego wdrożenia vs cała historia). Backend wybieramy tutaj,
    w jednym miejscu, i zawsze ten sam dla odczytu i liczenia.
    """
    if is_postgres():
        import psycopg2

        with psycopg2.connect(get_database_url()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {columns} FROM location_telemetry ORDER BY recorded_at DESC LIMIT %s",
                    (limit,),
                )
                col_names = [c[0] for c in cur.description]
                rows = [dict(zip(col_names, values)) for values in cur.fetchall()]
        return [_normalize_pg_point_row(row) for row in rows]

    with get_db() as conn:
        return [
            dict(r)
            for r in conn.execute(
                f"SELECT {columns} FROM location_telemetry ORDER BY recorded_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        ]


def _telemetry_totals(day: str) -> tuple:
    """(punkty w dobie lokalnej, punkty ogółem) — z tego samego backendu co odczyt."""
    if is_postgres():
        import psycopg2

        start = datetime.fromisoformat(day).replace(tzinfo=LOCAL_TZ)
        end = start + timedelta(days=1)
        with psycopg2.connect(get_database_url()) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM location_telemetry WHERE recorded_at >= %s AND recorded_at < %s",
                    (start, end),
                )
                today = cur.fetchone()[0]
                cur.execute("SELECT count(*) FROM location_telemetry")
                total = cur.fetchone()[0]
        return today, total

    with get_db() as conn:
        today = conn.execute(
            "SELECT count(*) FROM location_telemetry WHERE recorded_at >= ? AND recorded_at < ?",
            day_bounds(day),
        ).fetchone()[0]
        total = conn.execute("SELECT count(*) FROM location_telemetry").fetchone()[0]
    return today, total


def init_location_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS named_places (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                radius REAL DEFAULT 150.0,
                category TEXT DEFAULT 'general',
                created_at TEXT NOT NULL
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS geocache (
                lat_round REAL NOT NULL,
                lon_round REAL NOT NULL,
                display_name TEXT NOT NULL,
                road TEXT,
                suburb TEXT,
                city TEXT,
                resolved_at TEXT NOT NULL,
                PRIMARY KEY (lat_round, lon_round)
            );
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS location_telemetry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recorded_at TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                accuracy REAL,
                battery REAL,
                speed REAL,
                moving INTEGER,
                raw_payload TEXT,
                quality_status TEXT DEFAULT 'valid',
                reject_reason TEXT,
                speed_calc REAL
            );
        """)
        try:
            loc_cols = [c[1] for c in conn.execute("PRAGMA table_info(location_telemetry);").fetchall()]
            if "quality_status" not in loc_cols:
                conn.execute("ALTER TABLE location_telemetry ADD COLUMN quality_status TEXT DEFAULT 'valid';")
            if "reject_reason" not in loc_cols:
                conn.execute("ALTER TABLE location_telemetry ADD COLUMN reject_reason TEXT;")
            if "speed_calc" not in loc_cols:
                conn.execute("ALTER TABLE location_telemetry ADD COLUMN speed_calc REAL;")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_location_quality ON location_telemetry (quality_status);")
        except Exception as e:
            logger.warning(f"Failed to check location_telemetry columns in init_location_db: {e}")


init_location_db()


class NamedPlaceCreate(BaseModel):
    name: str = Field(..., min_length=1)
    lat: float
    lon: float
    radius: float = 150.0
    category: str = "general"


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculates great-circle distance in meters between two coordinates."""
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def find_matching_place(lat: float, lon: float, places: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for p in places:
        dist = haversine_distance(lat, lon, p["lat"], p["lon"])
        if dist <= p["radius"]:
            return p
    return None


@router.get("/api/v1/telemetry/places")
def list_named_places():
    with get_db() as conn:
        rows = conn.execute("SELECT id, name, lat, lon, radius, category, created_at FROM named_places ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]


@router.post("/api/v1/telemetry/places")
def create_named_place(req: NamedPlaceCreate):
    now_iso = datetime.now().isoformat()
    with get_db() as conn:
        cursor = conn.execute("""
            INSERT INTO named_places (name, lat, lon, radius, category, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (req.name.strip(), req.lat, req.lon, req.radius, req.category, now_iso))
        place_id = cursor.lastrowid
    return {"id": place_id, "name": req.name.strip(), "lat": req.lat, "lon": req.lon, "radius": req.radius, "category": req.category}


@router.delete("/api/v1/telemetry/places/{place_id}")
def delete_named_place(place_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM named_places WHERE id = ?", (place_id,))
    return {"status": "ok", "deleted_id": place_id}


def reverse_geocode(lat: float, lon: float) -> Optional[Dict[str, Any]]:
    lat_r = round(lat, 3)
    lon_r = round(lon, 3)
    try:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM geocache WHERE lat_round = ? AND lon_round = ?", (lat_r, lon_r)).fetchone()
            if row:
                return dict(row)
    except Exception as e:
        logger.warning(f"Geocache lookup error: {e}")

    # If custom geocoding template URL or service is configured
    geocode_url_template = os.getenv("MAPS_GEOCODE_URL", "")
    custom_tried = False
    contact_email = os.getenv("NOMINATIM_CONTACT_EMAIL", "telemetry@example.com")
    if MAPS_API_KEY and geocode_url_template:
        custom_url = geocode_url_template.format(lat=lat, lon=lon, key=MAPS_API_KEY)
        try:
            req = urllib.request.Request(custom_url, headers={"User-Agent": f"Brain-OS-Personal-Telemetry/1.0 ({contact_email})"})
            with urllib.request.urlopen(req, timeout=4) as res:
                if res.status == 200:
                    data = json.loads(res.read().decode())
                    display_name = data.get("display_name") or data.get("formatted") or str(data)
                    road = data.get("road", "")
                    suburb = data.get("suburb", "")
                    city = data.get("city", "")
                    now_str = datetime.now().isoformat()
                    with get_db() as conn:
                        conn.execute("""
                            INSERT OR REPLACE INTO geocache (lat_round, lon_round, display_name, road, suburb, city, resolved_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (lat_r, lon_r, display_name, road, suburb, city, now_str))
                    return {
                        "lat_round": lat_r,
                        "lon_round": lon_r,
                        "display_name": display_name,
                        "road": road,
                        "suburb": suburb,
                        "city": city,
                        "resolved_at": now_str
                    }
        except Exception as e:
            logger.warning(f"Custom geocoder error for ({lat}, {lon}) with key: {e}")
            custom_tried = True

    # Robust OpenStreetMap Nominatim with User-Agent & Geocache
    url = f"https://nominatim.openstreetmap.org/reverse?lat={lat}&lon={lon}&format=json"
    headers = {"User-Agent": f"Brain-OS-Personal-Telemetry/1.0 ({contact_email})"}
    if MAPS_API_KEY and not custom_tried:
        headers["X-API-Key"] = MAPS_API_KEY

    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=4) as res:
            if res.status == 200:
                data = json.loads(res.read().decode())
                addr = data.get("address", {})
                display_name = data.get("display_name", "")
                road = addr.get("road") or addr.get("pedestrian") or addr.get("street") or ""
                suburb = addr.get("suburb") or addr.get("neighbourhood") or addr.get("quarter") or ""
                city = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("municipality") or ""
                now_str = datetime.now().isoformat()
                try:
                    with get_db() as conn:
                        conn.execute("""
                            INSERT OR REPLACE INTO geocache (lat_round, lon_round, display_name, road, suburb, city, resolved_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                        """, (lat_r, lon_r, display_name, road, suburb, city, now_str))
                except Exception as e:
                    logger.warning(f"Geocache insert error: {e}")

                return {
                    "lat_round": lat_r,
                    "lon_round": lon_r,
                    "display_name": display_name,
                    "road": road,
                    "suburb": suburb,
                    "city": city,
                    "resolved_at": now_str
                }
    except Exception as e:
        logger.warning(f"Reverse geocode failed for ({lat}, {lon}): {e}")
    return None


@router.get("/api/v1/telemetry/geocode")
def geocode_endpoint(lat: float = Query(...), lon: float = Query(...)):
    res = reverse_geocode(lat, lon)
    if not res:
        return {"display_name": f"{lat:.4f}, {lon:.4f}", "road": "", "city": ""}
    return res


@router.get("/api/v1/telemetry/logs")
def get_telemetry_logs(limit: int = Query(50, ge=1, le=500)):
    """Returns real-time telemetry journal: active sources, ping frequencies, heartbeat and raw event logs."""
    now_dt = local_now()
    rows = _recent_points(limit, "id, recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload")
    total_today, total_all = _telemetry_totals(now_dt.date().isoformat())

    logs: List[Dict[str, Any]] = []
    sources_count: Dict[str, int] = {}
    prev_dt = None
    intervals: List[int] = []

    for r in rows:
        source = detect_source(r["raw_payload"])
        raw = None
        if r["raw_payload"]:
            try:
                raw = json.loads(r["raw_payload"])
            except ValueError:
                raw = r["raw_payload"]

        sources_count[source] = sources_count.get(source, 0) + 1

        dt = normalize_point_dt(r["recorded_at"])
        time_diff = None
        if dt and prev_dt:
            time_diff = round(abs((prev_dt - dt).total_seconds()))
            intervals.append(time_diff)
        if dt:
            prev_dt = dt

        batt_pct = round(r["battery"] * 100) if r["battery"] is not None and r["battery"] <= 1.0 else (round(r["battery"]) if r["battery"] is not None else None)
        spd_kmh = round(r["speed"] * 3.6, 1) if r["speed"] is not None else 0.0

        logs.append({
            "id": r["id"],
            "recorded_at": r["recorded_at"],
            "time_str": dt.strftime("%Y-%m-%d %H:%M:%S") if dt else str(r["recorded_at"]),
            "source": source,
            "lat": r["lat"],
            "lon": r["lon"],
            "accuracy": r["accuracy"],
            "battery_pct": batt_pct,
            "speed_kmh": spd_kmh,
            "moving": bool(r["moving"]),
            "interval_sec": time_diff,
            "raw_payload": raw
        })

    last_ping_dt = normalize_point_dt(rows[0]["recorded_at"]) if rows else None
    seconds_ago = round((now_dt - last_ping_dt).total_seconds()) if last_ping_dt else None
    avg_interval = round(sum(intervals) / len(intervals)) if intervals else 0

    return {
        "status": "online" if seconds_ago is not None and seconds_ago < 300 else "idle",
        "last_ping_seconds_ago": seconds_ago,
        "last_ping_time": last_ping_dt.strftime("%Y-%m-%d %H:%M:%S") if last_ping_dt else None,
        "avg_interval_seconds": avg_interval,
        "total_today": total_today,
        "total_all": total_all,
        "sources_breakdown": sources_count,
        "logs": logs
    }


TRACKER_KEYS = {
    "OwnTracks": "owntracks",
    "GPSLogger": "gpslogger",
    "Traccar": "traccar",
    "Brain Companion": "companion",
}


@router.get("/api/v1/telemetry/tracker_status")
def get_tracker_status():
    """Returns heartbeat and last ping time for each tracking source."""
    now_dt = local_now()
    rows = _recent_points(200, "id, recorded_at, raw_payload")

    trackers: Dict[str, Dict[str, Any]] = {
        "owntracks": {"name": "OwnTracks", "last_seen_str": "Brak danych", "status": "offline", "seconds_ago": None},
        "gpslogger": {"name": "GPSLogger for Android", "last_seen_str": "Brak danych", "status": "offline", "seconds_ago": None},
        "traccar": {"name": "Traccar Client", "last_seen_str": "Brak danych", "status": "offline", "seconds_ago": None},
        "companion": {"name": "Brain Companion", "last_seen_str": "Brak danych", "status": "offline", "seconds_ago": None},
    }

    for r in rows:
        dt = normalize_point_dt(r["recorded_at"])
        if not dt:
            continue
        source = detect_source(r["raw_payload"])
        matched_key = next((key for prefix, key in TRACKER_KEYS.items() if source.startswith(prefix)), None)
        if not matched_key or trackers[matched_key]["seconds_ago"] is not None:
            continue

        sec_ago = round((now_dt - dt).total_seconds())
        trackers[matched_key]["seconds_ago"] = sec_ago
        if sec_ago < 60:
            trackers[matched_key]["last_seen_str"] = f"{sec_ago}s temu"
        elif sec_ago < 3600:
            trackers[matched_key]["last_seen_str"] = f"{round(sec_ago / 60)} min temu"
        else:
            trackers[matched_key]["last_seen_str"] = dt.strftime("%Y-%m-%d %H:%M")
        trackers[matched_key]["status"] = "online" if sec_ago < 300 else "idle"

    return {"trackers": trackers}


# --- Day timeline: source-agnostic stay-point detection ----------------------
# Phone clients (Traccar, OwnTracks, Companion, GPSLogger) all report to the same table.
# We merge them, drop duplicates/inaccurate fixes, detect stays geometrically
# (points within STAY_RADIUS_M for >= STAY_MIN_SECONDS) and classify the movement
# between stays by speed computed from consecutive fixes, because the clients'
# own speed/moving flags are unreliable (Traccar reports 0 km/h even on a bus).
STAY_RADIUS_M = 100.0
STAY_MIN_SECONDS = 5 * 60
MAX_ACCURACY_M = 250.0
VEHICLE_SPEED_KMH = 8.0
MIN_MODE_RUN_SECONDS = 120
MIN_LEG_SECONDS = 20
DATA_GAP_SECONDS = 15 * 60


def load_day_points(selected_date: str, persist_tags: bool = True) -> Dict[str, Any]:
    rows = []
    if is_postgres():
        import psycopg2
        from psycopg2.extras import RealDictCursor
        try:
            with psycopg2.connect(get_database_url()) as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute("""
                        SELECT id, recorded_at, lat, lon, accuracy, battery, raw_payload, quality_status, reject_reason, speed_calc
                        FROM location_telemetry
                        WHERE recorded_at >= %s AND recorded_at < %s
                        ORDER BY id ASC
                    """, day_bounds(selected_date))
                    rows = [_normalize_pg_point_row(dict(r)) for r in cur.fetchall()]
        except Exception as e:
            logger.error(f"PostgreSQL location_telemetry query failed: {e}")
            rows = []
    else:
        try:
            with get_db() as conn:
                db_rows = conn.execute("""
                    SELECT id, recorded_at, lat, lon, accuracy, battery, raw_payload, quality_status, reject_reason, speed_calc
                    FROM location_telemetry
                    WHERE recorded_at >= ? AND recorded_at < ?
                    ORDER BY id ASC
                """, day_bounds(selected_date)).fetchall()
                rows = [dict(r) for r in db_rows]
        except Exception as e:
            logger.warning(f"SQLite location_telemetry query failed: {e}")
            rows = []

    sources: Dict[str, Dict[str, Any]] = {}
    accuracies: Dict[str, List[float]] = {}
    seen = set()
    raw_points = []
    rejected_points: List[Dict[str, Any]] = []
    db_updates = []

    for r in rows:
        dt = normalize_point_dt(r["recorded_at"])
        if not dt:
            continue
        src = detect_source(r["raw_payload"])
        st = sources.setdefault(src, {
            "raw": 0, "used": 0, "rejected": 0, "duplicates": 0,
            "inaccurate": 0, "bounces": 0, "speed_anomalies": 0,
            "median_accuracy_m": None
        })
        st["raw"] += 1

        # 1. Duplicate check (same second, lat, lon to 5 decimals)
        key = (dt.replace(microsecond=0), round(r["lat"], 5), round(r["lon"], 5))
        if key in seen:
            st["duplicates"] += 1
            st["rejected"] += 1
            rej_item = {
                "id": r["id"], "dt": dt, "lat": r["lat"], "lon": r["lon"],
                "source": src, "reason": "duplicate",
                "detail": "Duplikat pakietu GPS (identyczny czas i koordynaty)"
            }
            rejected_points.append(rej_item)
            if r["quality_status"] != "rejected" or r["reject_reason"] != "duplicate":
                db_updates.append({"id": r["id"], "status": "rejected", "reason": "duplicate", "speed_calc": None})
            continue
        seen.add(key)

        # 2. Inaccurate fix (> 250m)
        if r["accuracy"] is not None and r["accuracy"] > MAX_ACCURACY_M:
            st["inaccurate"] += 1
            st["rejected"] += 1
            rej_item = {
                "id": r["id"], "dt": dt, "lat": r["lat"], "lon": r["lon"],
                "source": src, "reason": "low_accuracy",
                "detail": f"Niska dokładność GPS: ±{round(r['accuracy'])} m > {round(MAX_ACCURACY_M)} m"
            }
            rejected_points.append(rej_item)
            if r["quality_status"] != "rejected" or r["reject_reason"] != "low_accuracy":
                db_updates.append({"id": r["id"], "status": "rejected", "reason": "low_accuracy", "speed_calc": None})
            continue

        raw_points.append({
            "id": r["id"], "dt": dt, "lat": r["lat"], "lon": r["lon"],
            "accuracy": r["accuracy"], "battery": r["battery"], "source": src,
            "quality_status": r["quality_status"] or "valid",
            "reject_reason": r["reject_reason"],
            "speed_calc": r["speed_calc"]
        })

    raw_points.sort(key=lambda p: p["dt"])

    # 3. Geometric & Kinematic Filter (1-point and 2-point Ping-Pong Bounces, Speed Anomalies)
    clean_points: List[Dict[str, Any]] = []
    i = 0
    n = len(raw_points)
    while i < n:
        pt = raw_points[i]

        # 2-point bounce check: prev_pt -> p1 (pt) -> p2 -> p3
        if i < n - 2 and (clean_points or i > 0):
            prev_pt = clean_points[-1] if clean_points else raw_points[i - 1]
            p1 = raw_points[i]
            p2 = raw_points[i + 1]
            p3 = raw_points[i + 2]

            d01 = haversine_distance(prev_pt["lat"], prev_pt["lon"], p1["lat"], p1["lon"])
            d12 = haversine_distance(p1["lat"], p1["lon"], p2["lat"], p2["lon"])
            d23 = haversine_distance(p2["lat"], p2["lon"], p3["lat"], p3["lon"])
            d03 = haversine_distance(prev_pt["lat"], prev_pt["lon"], p3["lat"], p3["lon"])
            dt03 = (p3["dt"] - prev_pt["dt"]).total_seconds()

            if d01 > 600 and d23 > 600 and d12 < 400 and d03 < 500 and dt03 < 900:
                for bounce_pt in [p1, p2]:
                    reason = "ping_pong_bounce"
                    detail = f"Odbicie BTS Cell-ID (klaster 2 pkt): skok {round(d01)}m, powrót w {round(dt03)}s"
                    src_st = sources.get(bounce_pt["source"])
                    if src_st:
                        src_st["bounces"] += 1
                        src_st["rejected"] += 1
                    rejected_points.append({
                        "id": bounce_pt["id"], "dt": bounce_pt["dt"], "lat": bounce_pt["lat"], "lon": bounce_pt["lon"],
                        "source": bounce_pt["source"], "reason": reason, "detail": detail
                    })
                    if bounce_pt["quality_status"] != "rejected" or bounce_pt["reject_reason"] != reason:
                        db_updates.append({"id": bounce_pt["id"], "status": "rejected", "reason": reason, "speed_calc": None})
                i += 2
                continue

        # 1-point bounce check: prev_pt -> pt -> next_pt
        if 0 < i < n - 1:
            prev_pt = clean_points[-1] if clean_points else raw_points[i - 1]
            curr_pt = raw_points[i]
            next_pt = raw_points[i + 1]

            d_in = haversine_distance(prev_pt["lat"], prev_pt["lon"], curr_pt["lat"], curr_pt["lon"])
            d_out = haversine_distance(curr_pt["lat"], curr_pt["lon"], next_pt["lat"], next_pt["lon"])
            d_base = haversine_distance(prev_pt["lat"], prev_pt["lon"], next_pt["lat"], next_pt["lon"])

            dt_in = max(1.0, (curr_pt["dt"] - prev_pt["dt"]).total_seconds())
            dt_out = max(1.0, (next_pt["dt"] - curr_pt["dt"]).total_seconds())

            spd_in = (d_in / dt_in) * 3.6
            spd_out = (d_out / dt_out) * 3.6

            if (d_in > 500 and d_out > 500 and d_base < 400 and (dt_in + dt_out) < 900) or \
               (spd_in > 110 and spd_out > 110 and d_base < 600):
                reason = "ping_pong_bounce"
                detail = f"Odbicie BTS Cell-ID: skok {round(d_in)}m ({round(spd_in)} km/h), powrót {round(d_out)}m ({round(spd_out)} km/h)"
                src_st = sources.get(curr_pt["source"])
                if src_st:
                    src_st["bounces"] += 1
                    src_st["rejected"] += 1
                rejected_points.append({
                    "id": curr_pt["id"], "dt": curr_pt["dt"], "lat": curr_pt["lat"], "lon": curr_pt["lon"],
                    "source": curr_pt["source"], "reason": reason, "detail": detail
                })
                if curr_pt["quality_status"] != "rejected" or curr_pt["reject_reason"] != reason:
                    db_updates.append({"id": curr_pt["id"], "status": "rejected", "reason": reason, "speed_calc": round(spd_in, 1)})
                i += 1
                continue

        # 4. Check isolated speed anomaly against previous accepted point
        if clean_points:
            prev_pt = clean_points[-1]
            d_prev = haversine_distance(prev_pt["lat"], prev_pt["lon"], pt["lat"], pt["lon"])
            dt_prev = max(1.0, (pt["dt"] - prev_pt["dt"]).total_seconds())
            spd_prev = (d_prev / dt_prev) * 3.6
            if spd_prev > 160.0 and dt_prev < 600:
                reason = "speed_anomaly"
                detail = f"Anomalia prędkości: skok {round(d_prev)}m w {round(dt_prev)}s ({round(spd_prev)} km/h > 160 km/h)"
                src_st = sources.get(pt["source"])
                if src_st:
                    src_st["speed_anomalies"] += 1
                    src_st["rejected"] += 1
                rejected_points.append({
                    "id": pt["id"], "dt": pt["dt"], "lat": pt["lat"], "lon": pt["lon"],
                    "source": pt["source"], "reason": reason, "detail": detail
                })
                if pt["quality_status"] != "rejected" or pt["reject_reason"] != reason:
                    db_updates.append({"id": pt["id"], "status": "rejected", "reason": reason, "speed_calc": round(spd_prev, 1)})
                i += 1
                continue

        # Point is valid
        clean_points.append(pt)
        pt_stats = sources.get(pt["source"])
        if pt_stats:
            pt_stats["used"] += 1
        if pt["accuracy"] is not None:
            accuracies.setdefault(pt["source"], []).append(pt["accuracy"])
        if pt["quality_status"] != "valid":
            db_updates.append({"id": pt["id"], "status": "valid", "reason": None, "speed_calc": None})
        i += 1

    for src, accs in accuracies.items():
        accs.sort()
        sources[src]["median_accuracy_m"] = round(accs[len(accs) // 2])

    if persist_tags and db_updates:
        try:
            update_telemetry_quality(db_updates)
            logger.info(f"Persisted quality tags for {len(db_updates)} telemetry records ({selected_date}).")
        except Exception as e:
            logger.error(f"Failed to persist quality updates: {e}")

    return {
        "points": clean_points,
        "rejected_points": rejected_points,
        "sources": sources,
        "raw_count": len(rows),
    }


def drop_teleport_glitches(points: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Legacy helper: preserved for backward compatibility; load_day_points now performs multi-pass quality scoring."""
    return points


def centroid(points: List[Dict[str, Any]]) -> tuple:
    return (sum(p["lat"] for p in points) / len(points), sum(p["lon"] for p in points) / len(points))


def find_stays(points: List[Dict[str, Any]]) -> List[List[int]]:
    """Returns [start_idx, end_idx] ranges where the user stayed within STAY_RADIUS_M of the running centroid."""
    stays = []
    i, n = 0, len(points)
    while i < n:
        lat_sum, lon_sum = points[i]["lat"], points[i]["lon"]
        j = i + 1
        while j < n:
            k = j - i
            if haversine_distance(lat_sum / k, lon_sum / k, points[j]["lat"], points[j]["lon"]) > STAY_RADIUS_M:
                break
            lat_sum += points[j]["lat"]
            lon_sum += points[j]["lon"]
            j += 1
        if (points[j - 1]["dt"] - points[i]["dt"]).total_seconds() >= STAY_MIN_SECONDS:
            stays.append([i, j - 1])
            i = j
        else:
            i += 1

    # Back-to-back stays at the same spot (split by a noisy fix) become one stay
    merged: List[List[int]] = []
    for s in stays:
        if merged and s[0] == merged[-1][1] + 1:
            a = centroid(points[merged[-1][0]:merged[-1][1] + 1])
            b = centroid(points[s[0]:s[1] + 1])
            if haversine_distance(a[0], a[1], b[0], b[1]) <= STAY_RADIUS_M * 1.5:
                merged[-1][1] = s[1]
                continue
        merged.append(s)
    return merged


def split_by_mode(path: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Splits a movement path into walk / vehicle runs using speed between consecutive fixes."""
    def run_mode(legs):
        secs = sum(leg["secs"] for leg in legs)
        dist = sum(leg["dist"] for leg in legs)
        return "vehicle" if secs > 0 and dist / secs * 3.6 > VEHICLE_SPEED_KMH else "walk"

    # Legs between fixes at least MIN_LEG_SECONDS apart (two apps reporting one fix 1 s apart is not a leg)
    legs = []
    anchor = path[0]
    for q in path[1:]:
        secs = (q["dt"] - anchor["dt"]).total_seconds()
        if secs < MIN_LEG_SECONDS and q is not path[-1]:
            continue
        legs.append({"p": anchor, "q": q, "secs": secs, "dist": haversine_distance(anchor["lat"], anchor["lon"], q["lat"], q["lon"])})
        anchor = q

    runs: List[Dict[str, Any]] = []
    for leg in legs:
        mode = run_mode([leg])
        if runs and runs[-1]["mode"] == mode:
            runs[-1]["legs"].append(leg)
        else:
            runs.append({"mode": mode, "legs": [leg]})

    # A short run wedged between two runs of the same mode is a blip (bus at a red light, jittery fix)
    # and so is a short run at either end of the path (one jittery fix while arriving/leaving)
    def is_short(run):
        return sum(leg["secs"] for leg in run["legs"]) < MIN_MODE_RUN_SECONDS

    for i in range(1, len(runs) - 1):
        if is_short(runs[i]) and runs[i - 1]["mode"] == runs[i + 1]["mode"]:
            runs[i]["mode"] = runs[i - 1]["mode"]
    if len(runs) > 1 and is_short(runs[0]):
        runs[0]["mode"] = runs[1]["mode"]
    if len(runs) > 1 and is_short(runs[-1]):
        runs[-1]["mode"] = runs[-2]["mode"]

    merged: List[Dict[str, Any]] = []
    for run in runs:
        if merged and merged[-1]["mode"] == run["mode"]:
            merged[-1]["legs"].extend(run["legs"])
        else:
            merged.append(run)
    return merged


def find_gaps(points: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    gaps = []
    for p, q in zip(points, points[1:]):
        secs = (q["dt"] - p["dt"]).total_seconds()
        if secs >= DATA_GAP_SECONDS:
            gaps.append({"from": p["dt"].strftime("%H:%M"), "to": q["dt"].strftime("%H:%M"), "minutes": round(secs / 60)})
    return gaps


def make_segment(kind: str, points: List[Dict[str, Any]], named_places: List[Dict[str, Any]], mode: Optional[str] = None) -> Dict[str, Any]:
    start_dt, end_dt = points[0]["dt"], points[-1]["dt"]
    start_h, end_h = start_dt.strftime("%H:%M"), end_dt.strftime("%H:%M")
    seg_sources: Dict[str, int] = {}
    for p in points:
        seg_sources[p["source"]] = seg_sources.get(p["source"], 0) + 1

    seg = {
        "type": kind,
        "mode": mode,
        "start_time": start_dt.isoformat(),
        "end_time": end_dt.isoformat(),
        "start_hour": start_h,
        "end_hour": end_h,
        "time_range": f"{start_h} - {end_h}" if start_h != end_h else start_h,
        "duration_minutes": max(1, round((end_dt - start_dt).total_seconds() / 60)),
        "points_count": len(points),
        "place_name": None,
        "address": None,
        "gaps": find_gaps(points),
        "sources": seg_sources,
    }

    if kind == "stationary":
        seg["lat"], seg["lon"] = centroid(points)
        matched = find_matching_place(seg["lat"], seg["lon"], named_places)
        seg["place_name"] = matched["name"] if matched else None
        geo = reverse_geocode(seg["lat"], seg["lon"])
        if geo:
            seg["address"] = (geo["road"] + (f", {geo['city']}" if geo.get("city") else "")) if geo.get("road") else geo.get("display_name")
    else:
        mid = points[len(points) // 2]
        seg["lat"], seg["lon"] = mid["lat"], mid["lon"]
        dist_m = sum(haversine_distance(p["lat"], p["lon"], q["lat"], q["lon"]) for p, q in zip(points, points[1:]))
        secs = (end_dt - start_dt).total_seconds()
        seg["distance_km"] = round(dist_m / 1000, 2)
        seg["avg_speed_kmh"] = round(dist_m / secs * 3.6, 1) if secs > 0 else 0.0
    return seg


def build_day_timeline(selected_date: str) -> Dict[str, Any]:
    with get_db() as conn:
        named_places = [dict(p) for p in conn.execute("SELECT id, name, lat, lon, radius, category FROM named_places").fetchall()]

    loaded = load_day_points(selected_date)
    points = loaded["points"]
    rejected_points = loaded.get("rejected_points", [])

    segments: List[Dict[str, Any]] = []

    def add_movement(path: List[Dict[str, Any]]):
        if len(path) < 2:
            return
        for run in split_by_mode(path):
            run_points = [run["legs"][0]["p"]] + [leg["q"] for leg in run["legs"]]
            segments.append(make_segment("moving", run_points, named_places, mode=run["mode"]))

    stays = find_stays(points)
    cursor = 0
    for a, b in stays:
        # Movement path shares its endpoints with the surrounding stays so the timeline has no holes
        add_movement(points[cursor:a + 1])
        segments.append(make_segment("stationary", points[a:b + 1], named_places))
        cursor = b
    if points and cursor < len(points) - 1:
        add_movement(points[cursor:])
    if len(points) == 1:
        segments.append(make_segment("stationary", points, named_places))

    for idx, seg in enumerate(segments, start=1):
        seg["id"] = idx

    stat_mins = sum(s["duration_minutes"] for s in segments if s["type"] == "stationary")
    walk_mins = sum(s["duration_minutes"] for s in segments if s["mode"] == "walk")
    vehicle_mins = sum(s["duration_minutes"] for s in segments if s["mode"] == "vehicle")
    places_breakdown: Dict[str, int] = {}
    for s in segments:
        if s["type"] == "moving":
            label = "Pieszo" if s["mode"] == "walk" else "Pojazd / komunikacja"
        else:
            label = s["place_name"] or s["address"] or "Nieoznaczone"
        places_breakdown[label] = places_breakdown.get(label, 0) + s["duration_minutes"]

    batteries = [p["battery"] for p in points if p["battery"] is not None]
    avg_battery = sum(b * 100 if b <= 1.0 else b for b in batteries) / len(batteries) if batteries else None

    from collections import Counter
    rej_counts = dict(Counter(p.get("reason", "unknown") for p in rejected_points))

    return {
        "date": selected_date,
        "timezone": str(LOCAL_TZ),
        "total_points": len(points),
        "raw_points": loaded["raw_count"],
        "rejected_points_count": len(rejected_points),
        "timeline": segments,
        "track": [[p["lat"], p["lon"], p["dt"].strftime("%H:%M:%S"), p["source"]] for p in points],
        "rejected_track": [
            [
                p["lat"],
                p["lon"],
                p["dt"].strftime("%H:%M:%S"),
                p["source"],
                p.get("reason", "unknown"),
                p.get("detail", ""),
                p.get("id"),
            ]
            for p in rejected_points
        ],
        "stats": {
            "stationary_minutes": stat_mins,
            "moving_minutes": walk_mins + vehicle_mins,
            "walk_minutes": walk_mins,
            "vehicle_minutes": vehicle_mins,
            "distance_km": round(sum(s.get("distance_km", 0) for s in segments), 2),
            "avg_battery_pct": round(avg_battery, 1) if avg_battery is not None else None,
            "data_gaps": find_gaps(points),
            "places_breakdown": places_breakdown,
            "sources": loaded["sources"],
            "rejected_breakdown": rej_counts,
        }
    }


@router.get("/api/v1/telemetry/timeline")
def get_location_timeline(target_date: Optional[str] = Query(None, description="Format YYYY-MM-DD")):
    return build_day_timeline(target_date or local_now().date().isoformat())


@router.get("/location", response_class=HTMLResponse)
@router.get("/maps", response_class=HTMLResponse)
@router.get("/map", response_class=HTMLResponse)
def location_dashboard_page():
    """Serves the complete interactive Location History & Time Categorization Web App."""
    return HTMLResponse(content=LOCATION_DASHBOARD_HTML)


LOCATION_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Historia Lokalizacji & Kategoryzacja Czasu | Brain OS</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500;600&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    :root {
      --bg: #090d16;
      --card-bg: rgba(15, 23, 42, 0.75);
      --card-border: rgba(99, 102, 241, 0.2);
      --accent: #6366f1;
      --accent-glow: rgba(99, 102, 241, 0.4);
      --cyan: #38bdf8;
      --emerald: #10b981;
      --amber: #f59e0b;
      --rose: #f43f5e;
      --text: #f8fafc;
      --text-dim: #94a3b8;
      --font: 'Inter', system-ui, sans-serif;
      --font-mono: 'JetBrains Mono', monospace;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background: var(--bg);
      color: var(--text);
      font-family: var(--font);
      height: 100vh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }

    /* Top Navigation */
    header {
      height: 56px;
      background: rgba(15, 23, 42, 0.9);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--card-border);
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 0 20px;
      z-index: 1000;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }

    .brand-icon {
      width: 30px;
      height: 30px;
      background: linear-gradient(135deg, #1e1b4b, #312e81);
      border: 1px solid rgba(99, 102, 241, 0.4);
      border-radius: 8px;
      display: flex;
      align-items: center;
      justify-content: center;
      box-shadow: 0 0 10px rgba(99, 102, 241, 0.3);
    }

    .brand h1 {
      font-size: 16px;
      font-weight: 700;
      letter-spacing: -0.01em;
      background: linear-gradient(135deg, #ffffff, #cbd5e1);
      -webkit-background-clip: text;
      -webkit-text-fill-color: transparent;
    }

    .brand span {
      font-size: 11px;
      color: var(--cyan);
      text-transform: uppercase;
      font-weight: 600;
      letter-spacing: 0.05em;
      margin-left: 6px;
    }

    .controls {
      display: flex;
      align-items: center;
      gap: 12px;
    }

    .date-input {
      background: rgba(30, 41, 59, 0.8);
      border: 1px solid var(--card-border);
      color: var(--text);
      font-family: var(--font-mono);
      font-size: 13px;
      padding: 6px 12px;
      border-radius: 8px;
      outline: none;
    }

    .btn {
      background: var(--accent);
      color: #fff;
      border: none;
      padding: 6px 14px;
      border-radius: 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      align-items: center;
      gap: 6px;
      transition: all 0.2s;
    }

    .btn:hover {
      background: #4f46e5;
      box-shadow: 0 0 12px var(--accent-glow);
    }

    .btn.secondary {
      background: rgba(30, 41, 59, 0.8);
      border: 1px solid var(--card-border);
      color: var(--text-dim);
    }

    .btn.secondary:hover {
      color: #fff;
      border-color: var(--cyan);
    }

    /* Main Workspace Layout */
    .workspace {
      flex: 1;
      display: flex;
      overflow: hidden;
      position: relative;
    }

    /* Left Sidebar: Timeline & Stats */
    .sidebar {
      width: 440px;
      background: rgba(11, 17, 32, 0.95);
      border-right: 1px solid var(--card-border);
      display: flex;
      flex-direction: column;
      z-index: 500;
      overflow: hidden;
    }

    .summary-card {
      padding: 16px 20px;
      border-bottom: 1px solid var(--card-border);
      background: linear-gradient(180deg, rgba(30, 27, 75, 0.4) 0%, transparent 100%);
    }

    .stats-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      margin-top: 10px;
    }

    .stat-pill {
      background: rgba(15, 23, 42, 0.8);
      border: 1px solid var(--card-border);
      padding: 10px;
      border-radius: 10px;
    }

    .stat-label {
      font-size: 11px;
      color: var(--text-dim);
      text-transform: uppercase;
      letter-spacing: 0.04em;
    }

    .stat-value {
      font-size: 18px;
      font-weight: 700;
      font-family: var(--font-mono);
      margin-top: 2px;
    }

    .stat-value.cyan { color: var(--cyan); }
    .stat-value.emerald { color: var(--emerald); }

    /* Category Time Bar */
    .category-bars {
      margin-top: 12px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .cat-bar-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 12px;
    }

    .cat-bar-label {
      color: var(--text);
      display: flex;
      align-items: center;
      gap: 6px;
    }

    .cat-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--cyan);
    }

    .cat-bar-time {
      font-family: var(--font-mono);
      color: var(--text-dim);
      font-size: 11px;
    }

    /* Timeline Feed */
    .timeline-container {
      flex: 1;
      overflow-y: auto;
      padding: 16px 20px;
    }

    .timeline-title {
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--text-dim);
      margin-bottom: 14px;
      font-weight: 600;
    }

    .timeline-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
      position: relative;
    }

    .timeline-list::before {
      content: '';
      position: absolute;
      left: 17px;
      top: 10px;
      bottom: 10px;
      width: 2px;
      background: rgba(99, 102, 241, 0.2);
    }

    .timeline-item {
      display: flex;
      gap: 14px;
      position: relative;
      cursor: pointer;
      transition: transform 0.15s;
    }

    .timeline-item:hover {
      transform: translateX(3px);
    }

    .timeline-icon {
      width: 36px;
      height: 36px;
      border-radius: 50%;
      background: #0f172a;
      border: 2px solid var(--accent);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 14px;
      flex-shrink: 0;
      z-index: 2;
    }

    .timeline-item.moving .timeline-icon {
      border-color: var(--amber);
      background: rgba(245, 158, 11, 0.1);
    }

    .timeline-item.stationary .timeline-icon {
      border-color: var(--emerald);
      background: rgba(16, 185, 129, 0.1);
    }

    .timeline-item.selected .timeline-content {
      border-color: var(--cyan);
      background: rgba(56, 189, 248, 0.15);
      box-shadow: 0 0 16px rgba(56, 189, 248, 0.25);
    }

    .timeline-item.selected .timeline-icon {
      border-color: #fff !important;
      box-shadow: 0 0 12px var(--cyan);
      transform: scale(1.1);
    }

    .timeline-content {
      flex: 1;
      background: rgba(15, 23, 42, 0.6);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 10px 14px;
    }

    .timeline-item:hover .timeline-content {
      border-color: var(--cyan);
    }

    .timeline-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 4px;
    }

    .timeline-time {
      font-family: var(--font-mono);
      font-size: 11px;
      color: var(--cyan);
      font-weight: 500;
    }

    .timeline-dur {
      font-size: 11px;
      font-family: var(--font-mono);
      background: rgba(255, 255, 255, 0.08);
      padding: 2px 6px;
      border-radius: 4px;
      color: var(--text-dim);
    }

    .timeline-name {
      font-size: 13px;
      font-weight: 600;
      color: #fff;
    }

    .timeline-coords {
      font-size: 11px;
      color: var(--text-dim);
      font-family: var(--font-mono);
      margin-top: 2px;
    }

    .tag-place-btn {
      font-size: 10px;
      background: rgba(56, 189, 248, 0.15);
      border: 1px solid rgba(56, 189, 248, 0.4);
      color: var(--cyan);
      padding: 2px 8px;
      border-radius: 4px;
      cursor: pointer;
      margin-top: 6px;
      display: inline-block;
      transition: all 0.2s;
    }

    .tag-place-btn:hover {
      background: var(--cyan);
      color: #000;
    }

    /* Map Zone */
    #map {
      flex: 1;
      height: 100%;
      background: #090d16;
    }

    /* Modal for naming place */
    .modal-overlay {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.7);
      backdrop-filter: blur(6px);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 2000;
    }

    .modal {
      background: #0f172a;
      border: 1px solid var(--accent);
      box-shadow: 0 0 30px rgba(99, 102, 241, 0.3);
      width: 380px;
      border-radius: 14px;
      padding: 24px;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }

    .modal h3 {
      font-size: 16px;
      color: #fff;
    }

    .modal label {
      font-size: 12px;
      color: var(--text-dim);
    }

    .modal input, .modal select {
      background: rgba(30, 41, 59, 0.8);
      border: 1px solid var(--card-border);
      color: #fff;
      font-size: 13px;
      padding: 8px 12px;
      border-radius: 8px;
      outline: none;
      width: 100%;
      margin-top: 4px;
    }

    .modal-actions {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      margin-top: 8px;
    }

    .hidden { display: none !important; }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="brand-icon">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="#38bdf8" stroke-width="2">
          <polygon points="3 11 22 2 13 21 11 13 3 11"></polygon>
        </svg>
      </div>
      <div>
        <h1>Brain Location History <span>Telemetria GPS</span></h1>
      </div>
    </div>
    <div class="controls">
      <input type="date" id="date-picker" class="date-input" />
      <button id="refresh-btn" class="btn">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">
          <polyline points="23 4 23 10 17 10"></polyline>
          <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
        </svg>
        Odśwież
      </button>
      <label style="display:flex; align-items:center; gap:6px; font-size:12px; cursor:pointer; color:var(--text-dim); background:rgba(30, 41, 59, 0.8); border:1px solid var(--card-border); padding:6px 12px; border-radius:8px; user-select:none;" title="Pokaż na mapie punkty odrzucone przez filtr jakościowy (glitche BTS Cell-ID, odbicia, duplikaty)">
        <input type="checkbox" id="show-rejected-toggle" style="cursor:pointer; accent-color: #ef4444;" />
        <span>⚠️ Odrzucone (<span id="rejected-count-badge" style="font-family: var(--font-mono); font-weight:600; color:#f87171;">0</span>)</span>
      </label>
      <button id="places-manager-btn" class="btn secondary" style="display:flex; align-items:center; gap:6px;">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">
          <path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"></path>
          <circle cx="12" cy="10" r="3"></circle>
        </svg>
        Miejsca i Obszary
      </button>
      <button id="telemetry-journal-btn" class="btn secondary" style="display:flex; align-items:center; gap:6px;">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">
          <line x1="18" y1="20" x2="18" y2="10"></line>
          <line x1="12" y1="20" x2="12" y2="4"></line>
          <line x1="6" y1="20" x2="6" y2="14"></line>
        </svg>
        Dziennik Telemetrii (Logi)
      </button>
      <button id="tracker-modal-btn" class="btn secondary" style="display:flex; align-items:center; gap:6px;">
        <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2">
          <rect x="5" y="2" width="14" height="20" rx="2" ry="2"></rect>
          <line x1="12" y1="18" x2="12.01" y2="18"></line>
        </svg>
        Połącz Telefon (GPS)
      </button>
      <a href="http://home" class="btn secondary">
        ← Home
      </a>
    </div>
  </header>

  <div class="workspace">
    <!-- Sidebar: Stats & Timeline -->
    <aside class="sidebar">
      <div class="summary-card">
        <div class="timeline-title">Podsumowanie Czasu</div>
        <div class="stats-row">
          <div class="stat-pill">
            <div class="stat-label">W jednym miejscu</div>
            <div id="stat-stationary" class="stat-value emerald">0m</div>
          </div>
          <div class="stat-pill">
            <div class="stat-label">W ruchu (przemieszczanie)</div>
            <div id="stat-moving" class="stat-value cyan">0m</div>
          </div>
          <div class="stat-pill" style="grid-column: span 2; display: flex; align-items: center; justify-content: space-between; margin-top: 4px;">
            <div>
              <div class="stat-label">Dystans dnia (czyste GPS)</div>
              <div id="stat-distance" class="stat-value" style="color: #c084fc;">0 km</div>
            </div>
            <div id="stat-quality-badge" style="font-size: 11px; font-family: var(--font-mono); padding: 4px 8px; border-radius: 6px; background: rgba(16, 185, 129, 0.15); color: #10b981; border: 1px solid rgba(16, 185, 129, 0.3);">
              100% Czyste
            </div>
          </div>
        </div>
        <div id="category-bars" class="category-bars"></div>
        <div class="timeline-title" style="margin-top: 14px;">Źródła danych (wybrany dzień)</div>
        <div id="day-sources" style="font-size: 11px; color: var(--text-dim); display: flex; flex-direction: column; gap: 4px;"></div>
      </div>

      <div class="timeline-container">
        <div class="timeline-title">Przebieg Dnia (Przedziały Czasowe)</div>
        <div id="timeline-list" class="timeline-list">
          <div style="font-size: 12px; color: var(--text-dim);">Ładowanie telemetrii...</div>
        </div>
      </div>
    </aside>

    <!-- Map View -->
    <main id="map"></main>
  </div>

  <!-- Name Place Modal -->
  <div id="place-modal" class="modal-overlay hidden">
    <div class="modal">
      <h3>Nazwij i Zapisz Miejsce</h3>
      <div>
        <label>Nazwa Miejsca (np. Dom, Biuro, Siłownia):</label>
        <input type="text" id="modal-place-name" placeholder="np. Dom Partęczyny, Biuro Toruń..." />
      </div>
      <div>
        <label>Kategoria:</label>
        <select id="modal-place-category">
          <option value="home">Dom / Baza</option>
          <option value="work">Praca / Biuro</option>
          <option value="health">Zdrowie / Siłownia</option>
          <option value="social">Spotkania / Kawiarnia</option>
          <option value="transit">Dojazd / Podróż</option>
        </select>
      </div>
      <div>
        <label>Promień geofence (metry):</label>
        <input type="number" id="modal-place-radius" value="150" />
      </div>
      <input type="hidden" id="modal-place-lat" />
      <input type="hidden" id="modal-place-lon" />
      <div class="modal-actions">
        <button id="modal-cancel-btn" class="btn secondary">Anuluj</button>
        <button id="modal-save-btn" class="btn">Zapisz Miejsce</button>
      </div>
    </div>
  </div>

  <!-- Places Manager Modal -->
  <div id="places-manager-modal" class="modal-overlay hidden">
    <div class="modal" style="max-width: 780px; width: 92%; max-height: 88vh; display: flex; flex-direction: column; gap: 14px; padding: 22px;">
      <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 10px;">
        <h3 style="display: flex; align-items: center; gap: 10px; margin: 0; font-size: 17px; color: #fff;">
          <span>📍</span> Zarządzanie Zdefiniowanymi Obszarami (Geofences)
        </h3>
        <button id="places-manager-x" style="background: none; border: none; color: var(--text-dim); font-size: 22px; cursor: pointer;">&times;</button>
      </div>

      <!-- Table of existing places -->
      <div style="flex: 1; overflow-y: auto; max-height: 250px; border: 1px solid var(--card-border); border-radius: 8px; background: rgba(15,23,42,0.85);">
        <table style="width: 100%; border-collapse: collapse; font-size: 12px; text-align: left;">
          <thead style="position: sticky; top: 0; background: #1e293b; color: #94a3b8; font-family: var(--font-mono); font-size: 11px;">
            <tr>
              <th style="padding: 8px 10px;">Nazwa Obszaru</th>
              <th style="padding: 8px 10px;">Kategoria</th>
              <th style="padding: 8px 10px;">Promień</th>
              <th style="padding: 8px 10px;">Współrzędne</th>
              <th style="padding: 8px 10px; text-align: right;">Akcje</th>
            </tr>
          </thead>
          <tbody id="places-manager-tbody">
            <tr><td colspan="5" style="padding: 16px; text-align: center; color: var(--text-dim);">Ładowanie miejsc...</td></tr>
          </tbody>
        </table>
      </div>

      <!-- Add new place form -->
      <div style="background: rgba(30,41,59,0.5); padding: 14px; border-radius: 10px; border: 1px solid rgba(56, 189, 248, 0.3);">
        <h4 style="margin: 0 0 10px 0; font-size: 13px; color: #38bdf8;">➕ Zdefiniuj Nowy Obszar / Miejsce</h4>
        <div style="display: grid; grid-template-columns: 2fr 1fr 1fr; gap: 10px; margin-bottom: 8px;">
          <div>
            <label style="font-size: 11px; color: var(--text-dim);">Nazwa (np. Baza Toruń, Dom Partęczyny, Biuro):</label>
            <input type="text" id="pm-name" placeholder="np. Siłownia, Baza..." />
          </div>
          <div>
            <label style="font-size: 11px; color: var(--text-dim);">Kategoria:</label>
            <select id="pm-category">
              <option value="home">Dom / Baza</option>
              <option value="work">Praca / Biuro</option>
              <option value="health">Zdrowie / Siłownia</option>
              <option value="social">Spotkania / Kawiarnia</option>
              <option value="transit">Dojazd / Podróż</option>
              <option value="general">Inne / Ogólne</option>
            </select>
          </div>
          <div>
            <label style="font-size: 11px; color: var(--text-dim);">Promień (metry):</label>
            <input type="number" id="pm-radius" value="150" />
          </div>
        </div>
        <div style="display: grid; grid-template-columns: 1fr 1fr auto; gap: 10px; align-items: flex-end;">
          <div>
            <label style="font-size: 11px; color: var(--text-dim);">Szerokość geograficzna (Lat):</label>
            <input type="text" id="pm-lat" placeholder="np. 53.0130" />
          </div>
          <div>
            <label style="font-size: 11px; color: var(--text-dim);">Długość geograficzna (Lon):</label>
            <input type="text" id="pm-lon" placeholder="np. 18.6149" />
          </div>
          <button id="pm-pick-map-btn" class="btn secondary" style="white-space: nowrap; height: 35px; font-size: 12px; display: flex; align-items: center; gap: 6px;">
            📍 Wskaż na mapie
          </button>
        </div>
        <div style="display: flex; justify-content: flex-end; margin-top: 10px;">
          <button id="pm-save-btn" class="btn" style="font-size: 12px; padding: 6px 16px;">💾 Zapisz Obszar</button>
        </div>
      </div>

      <div class="modal-actions" style="margin-top: 0;">
        <button id="places-manager-close" class="btn">Zamknij</button>
      </div>
    </div>
  </div>

  <!-- Tracker Setup Modal -->
  <div id="tracker-modal" class="modal-overlay hidden">
    <div class="modal" style="max-width: 680px; width: 92%; max-height: 85vh; overflow-y: auto; gap: 14px; padding: 22px;">
      <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 10px;">
        <h3 style="display: flex; align-items: center; gap: 8px; margin: 0; font-size: 16px; color: #fff;">
          <span>📱</span> Konfiguracja Śledzenia GPS w Tle (Telefon)
        </h3>
        <button id="tracker-modal-x" style="background: none; border: none; color: var(--text-dim); font-size: 20px; cursor: pointer;">&times;</button>
      </div>

      <!-- Live tracker status header -->
      <div id="tracker-live-statuses" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 8px; margin-bottom: 4px;">
        <div style="font-size: 11px; color: var(--text-dim);">Sprawdzanie stanu trackerów...</div>
      </div>

      <p style="font-size: 12px; color: var(--text-dim); line-height: 1.5; margin: 0;">
        Wszystkie punkty są przyjmowane przez skonfigurowany ingress GPS lub bezpośrednio po sieci Tailscale.
        Dokładne adresy z wygenerowanym tokenem telemetrycznym znajdziesz w <a href="/setup" style="color: #38bdf8; text-decoration: underline; font-weight: 600;">panelu Setup (Krok 9)</a>.
      </p>

      <!-- 1. OwnTracks -->
      <div style="background: rgba(15,23,42,0.7); padding: 12px; border-radius: 10px; border: 1px solid rgba(56, 189, 248, 0.3);">
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px;">
          <span style="font-weight: 700; color: #38bdf8; font-size: 13px;">1. OwnTracks (Rekomendowane — F-Droid / Play Store / App Store)</span>
          <span id="badge-owntracks" style="font-size: 10px; background: rgba(56, 189, 248, 0.2); color: #38bdf8; padding: 2px 8px; border-radius: 10px;">Sprawdzanie...</span>
        </div>
        <div style="font-size: 11px; color: #cbd5e1; margin-bottom: 6px;">
          Tryb <em>Significant Changes</em> (praktycznie 0% baterii, wybudza się przy zmianie masztu/ruchu) + bufor offline.
        </div>
        <div style="font-size: 11px; color: #94a3b8; margin-bottom: 3px;">Ustaw w aplikacji: <strong>Preferences → Connection → Mode: HTTP</strong>, a pole <strong>Host</strong>:</div>
        <input id="owntracks-url-input" readonly type="text" value="/api/v1/telemetry/owntracks?token=..." style="background: #0f172a; border: 1px solid #334155; padding: 6px 10px; border-radius: 6px; color: #38bdf8; font-family: monospace; font-size: 11px; width: 100%; cursor: copy;" onclick="this.select(); navigator.clipboard.writeText(this.value);" title="Kliknij, aby skopiować" />
        <div style="font-size: 10px; color: #64748b; margin-top: 3px;">Skopiuj pełny adres wraz z tokenem z panelu <a href="/setup" style="color: #38bdf8; text-decoration: underline;">/setup</a>.</div>
      </div>

      <!-- 2. GPSLogger -->
      <div style="background: rgba(15,23,42,0.7); padding: 12px; border-radius: 10px; border: 1px solid rgba(52, 211, 153, 0.3);">
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px;">
          <span style="font-weight: 700; color: #34d399; font-size: 13px;">2. GPSLogger for Android (F-Droid)</span>
          <span id="badge-gpslogger" style="font-size: 10px; background: rgba(52, 211, 153, 0.2); color: #34d399; padding: 2px 8px; border-radius: 10px;">Sprawdzanie...</span>
        </div>
        <div style="font-size: 11px; color: #cbd5e1; margin-bottom: 6px;">
          W ustawieniach włącz <em>Logowanie na niestandardowy adres URL (Custom URL)</em>:
        </div>
        <input id="gpslogger-url-input" readonly type="text" value="/api/v1/telemetry/gpslogger?token=...&amp;lat=%LAT&amp;lon=%LON&amp;accuracy=%ACC&amp;battery=%BATT&amp;speed=%SPD&amp;time=%TIME" style="background: #0f172a; border: 1px solid #334155; padding: 6px 10px; border-radius: 6px; color: #34d399; font-family: monospace; font-size: 10px; width: 100%; cursor: copy;" onclick="this.select(); navigator.clipboard.writeText(this.value);" title="Kliknij, aby skopiować" />
      </div>

      <!-- 3. Traccar Client -->
      <div style="background: rgba(15,23,42,0.7); padding: 12px; border-radius: 10px; border: 1px solid rgba(245, 158, 11, 0.3);">
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px;">
          <span style="font-weight: 700; color: #f59e0b; font-size: 13px;">3. Traccar Client (OsmAnd Protocol — Play Store / App Store)</span>
          <span id="badge-traccar" style="font-size: 10px; background: rgba(245, 158, 11, 0.2); color: #f59e0b; padding: 2px 8px; border-radius: 10px;">Sprawdzanie...</span>
        </div>
        <div style="font-size: 11px; color: #cbd5e1; margin-bottom: 6px;">
          W polu <em>Server URL</em> skasuj <code>http://demo.traccar.org:5055</code> (<strong>bez portu 5055</strong>!) i wklej adres z panelu Setup:
        </div>
        <input id="traccar-url-input" readonly type="text" value="/api/v1/telemetry/traccar?id=...&amp;token=..." style="background: #0f172a; border: 1px solid #334155; padding: 6px 10px; border-radius: 6px; color: #f59e0b; font-family: monospace; font-size: 11px; width: 100%; cursor: copy;" onclick="this.select(); navigator.clipboard.writeText(this.value);" title="Kliknij, aby skopiować" />
        <div style="font-size: 10px; color: #64748b; margin-top: 3px;">Szczegóły konfiguracji i token znajdziesz w <a href="/setup" style="color: #f59e0b; text-decoration: underline;">/setup</a>.</div>
      </div>

      <div class="modal-actions" style="margin-top: 4px; display: flex; justify-content: space-between; align-items: center;">
        <button id="tracker-refresh-btn" class="btn secondary" style="font-size: 12px; padding: 6px 12px;">🔄 Odśwież status</button>
        <button id="tracker-modal-close" class="btn" style="font-size: 12px; padding: 6px 14px;">Zamknij</button>
      </div>
    </div>
  </div>

  <!-- Telemetry Journal Modal -->
  <div id="telemetry-modal" class="modal-overlay hidden">
    <div class="modal" style="max-width: 900px; width: 92%; max-height: 88vh; display: flex; flex-direction: column; gap: 14px; padding: 22px;">
      <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid rgba(255,255,255,0.1); padding-bottom: 10px;">
        <h3 style="display: flex; align-items: center; gap: 10px; margin: 0; font-size: 17px; color: #fff;">
          <span>🛰️</span> Dziennik i Źródła Telemetrii (Live Journal)
        </h3>
        <button id="telemetry-modal-x" style="background: none; border: none; color: var(--text-dim); font-size: 22px; cursor: pointer;">&times;</button>
      </div>

      <!-- Top diagnostics cards -->
      <div id="telemetry-diagnostics" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px;">
        <div style="font-size: 12px; color: var(--text-dim);">Ładowanie diagnostyki telemetrii...</div>
      </div>

      <!-- Sources breakdown pills -->
      <div id="telemetry-sources-pills" style="display: flex; flex-wrap: wrap; gap: 8px;"></div>

      <!-- Live logs table -->
      <div style="flex: 1; overflow-y: auto; border: 1px solid var(--card-border); border-radius: 8px; background: rgba(15,23,42,0.85); max-height: 420px;">
        <table style="width: 100%; border-collapse: collapse; font-size: 12px; text-align: left;">
          <thead style="position: sticky; top: 0; background: #1e293b; color: #94a3b8; font-family: var(--font-mono); font-size: 11px;">
            <tr>
              <th style="padding: 8px 10px;">ID</th>
              <th style="padding: 8px 10px;">Czas zapisu</th>
              <th style="padding: 8px 10px;">Źródło</th>
              <th style="padding: 8px 10px;">Odstęp</th>
              <th style="padding: 8px 10px;">Współrzędne</th>
              <th style="padding: 8px 10px;">Bateria</th>
              <th style="padding: 8px 10px;">Prędkość</th>
              <th style="padding: 8px 10px;">Ruch</th>
            </tr>
          </thead>
          <tbody id="telemetry-logs-tbody">
            <tr><td colspan="8" style="padding: 16px; text-align: center; color: var(--text-dim);">Pobieranie logów...</td></tr>
          </tbody>
        </table>
      </div>

      <div class="modal-actions" style="margin-top: 4px; display: flex; justify-content: space-between; align-items: center;">
        <div style="font-size: 11px; color: #64748b;">Live feed z tabeli <code>location_telemetry</code> (ostatnie 50 pakietów)</div>
        <div style="display: flex; gap: 10px;">
          <button id="telemetry-refresh-btn" class="btn secondary" style="font-size: 12px; padding: 6px 12px;">🔄 Odśwież logi</button>
          <button id="telemetry-modal-close" class="btn" style="font-size: 12px; padding: 6px 14px;">Zamknij</button>
        </div>
      </div>
    </div>
  </div>

  <script>
    let map = null;
    let markersLayer = null;
    let pathLayer = null;
    let placesLayer = null;
    let rejectedLayer = null;

    let currentTimelineItems = {};
    let markersMap = {};

    const datePicker = document.getElementById("date-picker");
    const refreshBtn = document.getElementById("refresh-btn");
    const timelineList = document.getElementById("timeline-list");
    const statStationary = document.getElementById("stat-stationary");
    const statMoving = document.getElementById("stat-moving");
    const statDistance = document.getElementById("stat-distance");
    const statQualityBadge = document.getElementById("stat-quality-badge");
    const showRejectedToggle = document.getElementById("show-rejected-toggle");
    const rejectedCountBadge = document.getElementById("rejected-count-badge");
    const categoryBars = document.getElementById("category-bars");
    const daySources = document.getElementById("day-sources");

    const placeModal = document.getElementById("place-modal");
    const modalPlaceName = document.getElementById("modal-place-name");
    const modalPlaceCategory = document.getElementById("modal-place-category");
    const modalPlaceRadius = document.getElementById("modal-place-radius");
    const modalPlaceLat = document.getElementById("modal-place-lat");
    const modalPlaceLon = document.getElementById("modal-place-lon");
    const modalSaveBtn = document.getElementById("modal-save-btn");
    const modalCancelBtn = document.getElementById("modal-cancel-btn");

    function initMap() {
      map = L.map('map', { zoomControl: true }).setView([52.237, 21.082], 14);

      // Warstwy kafelkowe bez wymogu klucza API i bez znaków wodnych
      const darkBase = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', {
        attribution: '&copy; Esri, HERE, Garmin',
        maxZoom: 16
      });
      const darkRef = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}', {
        attribution: '',
        maxZoom: 16
      });
      const osm = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
        maxZoom: 19
      });

      darkBase.addTo(map);
      darkRef.addTo(map);

      L.control.layers({
        "🌙 Tryb Ciemny (Esri)": darkBase,
        "🗺️ OpenStreetMap": osm
      }, {
        "🏷️ Nazwy ulic": darkRef
      }, { position: 'topright' }).addTo(map);

      markersLayer = L.layerGroup().addTo(map);
      pathLayer = L.layerGroup().addTo(map);
      placesLayer = L.layerGroup().addTo(map);
      rejectedLayer = L.layerGroup();

      if (showRejectedToggle) {
        showRejectedToggle.addEventListener("change", (e) => {
          if (e.target.checked) {
            map.addLayer(rejectedLayer);
          } else {
            map.removeLayer(rejectedLayer);
          }
        });
      }
    }

    async function loadSavedPlaces() {
      try {
        const res = await fetch('/api/v1/telemetry/places');
        if (!res.ok) return [];
        const places = await res.json();
        placesLayer.clearLayers();

        places.forEach(p => {
          L.circle([p.lat, p.lon], {
            color: '#38bdf8',
            fillColor: '#38bdf8',
            fillOpacity: 0.15,
            radius: p.radius || 150
          }).bindPopup(`<b>📍 ${p.name}</b><br>Kategoria: ${p.category}`).addTo(placesLayer);
        });

        return places;
      } catch {
        return [];
      }
    }

    async function fetchTimeline() {
      const targetDate = datePicker.value;
      timelineList.innerHTML = `<div style="font-size: 12px; color: var(--text-dim);">Pobieranie telemetrii...</div>`;

      try {
        await loadSavedPlaces();
        const res = await fetch(`/api/v1/telemetry/timeline?target_date=${targetDate}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        renderTimeline(data);
      } catch (err) {
        timelineList.innerHTML = `<div style="font-size: 12px; color: #ef4444;">Błąd: ${err.message}</div>`;
      }
    }

    function formatDuration(mins) {
      if (mins < 60) return `${mins}m`;
      const h = Math.floor(mins / 60);
      const m = mins % 60;
      return `${h}h ${m}m`;
    }

    function renderTimeline(data) {
      markersLayer.clearLayers();
      pathLayer.clearLayers();
      currentTimelineItems = {};
      markersMap = {};

      statStationary.textContent = formatDuration(data.stats.stationary_minutes || 0);
      statMoving.textContent = formatDuration(data.stats.moving_minutes || 0)
        + (data.stats.distance_km ? ` · ${data.stats.distance_km} km` : "");

      if (statDistance) {
        statDistance.textContent = `${data.stats.distance_km || 0} km`;
      }
      const rejTrack = data.rejected_track || [];
      if (rejectedCountBadge) {
        rejectedCountBadge.textContent = rejTrack.length;
      }
      if (statQualityBadge) {
        if (rejTrack.length === 0) {
          statQualityBadge.textContent = "100% Czyste";
          statQualityBadge.style.color = "#10b981";
          statQualityBadge.style.borderColor = "rgba(16, 185, 129, 0.3)";
          statQualityBadge.style.background = "rgba(16, 185, 129, 0.15)";
        } else {
          statQualityBadge.textContent = `${rejTrack.length} odrz.`;
          statQualityBadge.style.color = "#f87171";
          statQualityBadge.style.borderColor = "rgba(239, 68, 68, 0.3)";
          statQualityBadge.style.background = "rgba(239, 68, 68, 0.15)";
        }
      }

      const sources = data.stats.sources || {};
      const gaps = data.stats.data_gaps || [];
      daySources.innerHTML = Object.entries(sources)
        .sort((a, b) => b[1].used - a[1].used)
        .map(([name, st]) => `
          <div style="display: flex; justify-content: space-between; gap: 8px;">
            <span style="color: #38bdf8;">${name}</span>
            <span style="font-family: var(--font-mono);">${st.used} użytych / ${st.raw}${st.rejected ? ` · <span style="color: #f87171; font-weight:600;">${st.rejected} odrz.</span>` : ""}${st.duplicates ? ` · ${st.duplicates} dupl.` : ""}${st.inaccurate ? ` · ${st.inaccurate} niedokł.` : ""}${st.median_accuracy_m != null ? ` · ±${st.median_accuracy_m} m` : ""}</span>
          </div>
        `).join("")
        + (gaps.length ? `<div style="color: #f59e0b; margin-top: 4px;">⚠️ Luki w danych: ${gaps.map(g => `${g.from}–${g.to} (${g.minutes} min)`).join(", ")}</div>` : "");

      // Render Categories breakdown
      const breakdown = data.stats.places_breakdown || {};
      categoryBars.innerHTML = Object.entries(breakdown).map(([name, mins]) => `
        <div class="cat-bar-item">
          <div class="cat-bar-label">
            <span class="cat-dot" style="background: ${name === 'Przemieszczanie' ? '#f59e0b' : '#38bdf8'}"></span>
            <span>${name}</span>
          </div>
          <span class="cat-bar-time">${formatDuration(mins)}</span>
        </div>
      `).join("");

      if (!data.timeline || data.timeline.length === 0) {
        timelineList.innerHTML = `<div style="font-size: 12px; color: var(--text-dim);">Brak zarejestrowanych punktów dla wybranego dnia.</div>`;
        return;
      }

      const bounds = [];
      const latlngs = [];

      data.timeline.forEach(item => {
        currentTimelineItems[item.id] = item;
      });

      timelineList.innerHTML = data.timeline.map((item) => {
        const timeRange = item.time_range || (item.start_hour && item.end_hour ? `${item.start_hour} - ${item.end_hour}` : (item.start_time ? item.start_time.slice(11, 16) : ""));
        const isStationary = item.type === "stationary";
        const icon = isStationary ? "📍" : (item.mode === "vehicle" ? "🚌" : "🚶");
        const title = item.place_name || (isStationary ? "Stacjonarnie (Nieoznaczone)" : (item.mode === "vehicle" ? "Pojazd / komunikacja" : "Pieszo"));
        const moveInfo = isStationary ? "" : `${item.distance_km} km · ~${item.avg_speed_kmh} km/h`;
        const gapInfo = (item.gaps || []).map(g => `${g.from}–${g.to} (${g.minutes} min)`).join(", ");

        bounds.push([item.lat, item.lon]);

        // Place map marker
        const marker = L.circleMarker([item.lat, item.lon], {
          radius: isStationary ? 9 : 5,
          color: isStationary ? '#10b981' : '#f59e0b',
          fillColor: isStationary ? '#10b981' : '#f59e0b',
          fillOpacity: 0.8
        }).bindPopup(`
          <div style="font-family: -apple-system, BlinkMacSystemFont, sans-serif; font-size: 12px; min-width: 140px;">
            <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px;">
              <span style="font-family: monospace; font-size: 11px; background: rgba(56, 189, 248, 0.2); color: #38bdf8; padding: 1px 5px; border-radius: 3px; font-weight: 700;">#${item.id}</span>
              <span style="font-size: 10px; color: #94a3b8;">${isStationary ? '📍 Stacjonarnie' : '🚗 W ruchu'}</span>
            </div>
            <strong style="font-size: 13px; color: #0f172a;">${title}</strong><br>
            Przedział: <strong>${timeRange}</strong> (${formatDuration(item.duration_minutes)})<br>
            <span style="font-size: 10px; color: #64748b;">${item.lat.toFixed(5)}, ${item.lon.toFixed(5)}</span>
          </div>
        `).addTo(markersLayer);

        marker.on('click', () => {
          focusItem(item.id, true);
        });
        markersMap[item.id] = marker;

        return `
          <div class="timeline-item ${item.type}" data-point-id="${item.id}" id="timeline-item-${item.id}" onclick="focusItem(${item.id}, true)">
            <div class="timeline-icon">${icon}</div>
            <div class="timeline-content">
              <div class="timeline-top">
                <div style="display: flex; align-items: center; gap: 6px;">
                  <span class="timeline-badge" style="font-family: var(--font-mono); font-size: 11px; background: rgba(56, 189, 248, 0.15); border: 1px solid rgba(56, 189, 248, 0.3); padding: 1px 6px; border-radius: 4px; color: var(--cyan); font-weight: 600;">#${item.id}</span>
                  <span class="timeline-time" style="font-weight: 700; color: #38bdf8; font-size: 13px;">🕒 ${timeRange}</span>
                </div>
                <span class="timeline-dur">${formatDuration(item.duration_minutes)}</span>
              </div>
              <div class="timeline-name">${title}</div>
              ${item.address ? `<div class="timeline-address" style="font-size: 11px; color: #a78bfa; margin-top: 3px; display: flex; align-items: center; gap: 4px;"><span>📮</span> <span>${item.address}</span></div>` : ''}
              ${moveInfo ? `<div class="timeline-address" style="font-size: 11px; color: #f59e0b; margin-top: 3px;">${moveInfo}</div>` : ''}
              ${gapInfo ? `<div style="font-size: 11px; color: #f59e0b; margin-top: 3px;">⚠️ brak danych: ${gapInfo}</div>` : ''}
              <div class="timeline-coords">${item.lat.toFixed(4)}, ${item.lon.toFixed(4)} · ${item.points_count} pkt</div>
              ${!item.place_name && isStationary ? `
                <button class="tag-place-btn" onclick="event.stopPropagation(); openPlaceModal(${item.lat}, ${item.lon}, '${(item.address || '').replace(/'/g, "\\'")}')">
                  🏷️ Nazwij to miejsce
                </button>
              ` : ''}
            </div>
          </div>
        `;
      }).join("");

      // Real GPS track (all sources merged, duplicates and inaccurate fixes removed)
      (data.track || []).forEach(([lat, lon, time, source]) => {
        latlngs.push([lat, lon]);
        bounds.push([lat, lon]);
        L.circleMarker([lat, lon], { radius: 2, color: '#6366f1', weight: 1, fillOpacity: 0.6 })
          .bindTooltip(`${time} · ${source}`)
          .addTo(pathLayer);
      });
      if (latlngs.length > 1) {
        L.polyline(latlngs, { color: '#6366f1', weight: 3, opacity: 0.6 }).addTo(pathLayer);
      }

      // Render rejected telemetry layer (BTS glitches, anomalies, duplicates)
      rejectedLayer.clearLayers();
      rejTrack.forEach(([lat, lon, time, source, reason, detail, id]) => {
        L.circleMarker([lat, lon], {
          radius: 5,
          color: '#ef4444',
          weight: 2,
          fillColor: '#ef4444',
          fillOpacity: 0.6,
          dashArray: '3, 3'
        }).bindPopup(`
          <div style="font-family: -apple-system, BlinkMacSystemFont, sans-serif; font-size: 12px; min-width: 200px; color: #0f172a;">
            <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px;">
              <span style="font-family: monospace; font-size: 10px; background: rgba(239, 68, 68, 0.2); color: #dc2626; padding: 1px 5px; border-radius: 3px; font-weight: 700;">ODRZUCONY #${id || ''}</span>
              <span style="font-size: 11px; font-weight: 600; color: #64748b;">${time}</span>
            </div>
            <strong style="color: #b91c1c; font-size: 13px;">⚠️ ${reason}</strong><br>
            <div style="margin: 4px 0; font-size: 11px; color: #334155; line-height: 1.3;">${detail}</div>
            <div style="font-size: 10px; color: #64748b; border-top: 1px solid #e2e8f0; padding-top: 4px; margin-top: 4px;">
              Źródło: <strong>${source}</strong> · ${lat.toFixed(5)}, ${lon.toFixed(5)}
            </div>
          </div>
        `).addTo(rejectedLayer);
      });
      if (showRejectedToggle && showRejectedToggle.checked) {
        map.addLayer(rejectedLayer);
      }

      if (bounds.length > 0) {
        map.fitBounds(bounds, { padding: [50, 50], maxZoom: 16 });
      }

      // Check if URL specifies a point to focus on load
      if (window.location.hash) {
        setTimeout(checkUrlHash, 120);
      }
    }

    window.focusItem = function(pointId, pushToHistory = false) {
      const item = currentTimelineItems[pointId];
      if (!item) return;

      // Highlight card in sidebar
      document.querySelectorAll('.timeline-item').forEach(el => el.classList.remove('selected'));
      const card = document.querySelector(`.timeline-item[data-point-id="${pointId}"]`);
      if (card) {
        card.classList.add('selected');
        card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }

      // Fly to point on Leaflet map
      map.flyTo([item.lat, item.lon], 16, { duration: 0.8 });

      // Open marker popup
      const marker = markersMap[pointId];
      if (marker) {
        marker.openPopup();
      }

      // Update URL hash and browser history
      const hash = `#point-${pointId}`;
      if (window.location.hash !== hash) {
        if (pushToHistory) {
          history.pushState({ pointId: pointId }, '', hash);
        } else {
          history.replaceState({ pointId: pointId }, '', hash);
        }
      }
    };

    function checkUrlHash() {
      const hash = window.location.hash;
      if (hash && hash.startsWith('#point-')) {
        const id = parseInt(hash.replace('#point-', ''), 10);
        if (!isNaN(id) && currentTimelineItems[id]) {
          focusItem(id, false);
        }
      }
    }

    window.addEventListener('popstate', (e) => {
      if (e.state && e.state.pointId) {
        focusItem(e.state.pointId, false);
      } else {
        checkUrlHash();
      }
    });

    window.addEventListener('hashchange', checkUrlHash);

    window.openPlaceModal = async function(lat, lon, initialName = "") {
      modalPlaceLat.value = lat;
      modalPlaceLon.value = lon;
      modalPlaceName.value = initialName;
      placeModal.classList.remove("hidden");
      if (!initialName) {
        try {
          const res = await fetch(`/api/v1/telemetry/geocode?lat=${lat}&lon=${lon}`);
          if (res.ok) {
            const data = await res.json();
            const candidate = data.road ? (data.road + (data.city ? ", " + data.city : "")) : data.display_name;
            if (candidate && !modalPlaceName.value) {
              modalPlaceName.value = candidate.split(",").slice(0, 2).join(",").trim();
            }
          }
        } catch (e) {
          console.warn("Geocode error:", e);
        }
      }
    };

    modalCancelBtn.addEventListener("click", () => {
      placeModal.classList.add("hidden");
    });

    modalSaveBtn.addEventListener("click", async () => {
      const name = modalPlaceName.value.trim();
      if (!name) return alert("Podaj nazwę miejsca!");

      try {
        const res = await fetch('/api/v1/telemetry/places', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            name: name,
            category: modalPlaceCategory.value,
            lat: parseFloat(modalPlaceLat.value),
            lon: parseFloat(modalPlaceLon.value),
            radius: parseFloat(modalPlaceRadius.value) || 150
          })
        });

        if (res.ok) {
          placeModal.classList.add("hidden");
          await fetchTimeline();
        } else {
          alert("Błąd zapisu miejsca");
        }
      } catch (err) {
        alert("Błąd: " + err.message);
      }
    });

    // Places Manager Modal Handlers
    const placesManagerBtn = document.getElementById("places-manager-btn");
    const placesManagerModal = document.getElementById("places-manager-modal");
    const placesManagerClose = document.getElementById("places-manager-close");
    const placesManagerX = document.getElementById("places-manager-x");
    const placesManagerTbody = document.getElementById("places-manager-tbody");
    const pmName = document.getElementById("pm-name");
    const pmCategory = document.getElementById("pm-category");
    const pmRadius = document.getElementById("pm-radius");
    const pmLat = document.getElementById("pm-lat");
    const pmLon = document.getElementById("pm-lon");
    const pmPickMapBtn = document.getElementById("pm-pick-map-btn");
    const pmSaveBtn = document.getElementById("pm-save-btn");

    let pmPreviewCircle = null;

    async function loadPlacesManagerTable() {
      if (!placesManagerTbody) return;
      placesManagerTbody.innerHTML = `<tr><td colspan="5" style="padding: 16px; text-align: center; color: var(--text-dim);">Ładowanie miejsc...</td></tr>`;
      try {
        const res = await fetch('/api/v1/telemetry/places');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const places = await res.json();
        if (!places || places.length === 0) {
          placesManagerTbody.innerHTML = `<tr><td colspan="5" style="padding: 16px; text-align: center; color: var(--text-dim);">Brak zdefiniowanych obszarów. Dodaj pierwszy poniżej lub wskaż na mapie.</td></tr>`;
          return;
        }

        const catBadges = {
          home: '<span style="background: rgba(52,211,153,0.15); color: #34d399; border: 1px solid rgba(52,211,153,0.3); padding: 2px 6px; border-radius: 4px;">🏠 Dom</span>',
          work: '<span style="background: rgba(56,189,248,0.15); color: #38bdf8; border: 1px solid rgba(56,189,248,0.3); padding: 2px 6px; border-radius: 4px;">💼 Praca</span>',
          health: '<span style="background: rgba(244,63,94,0.15); color: #f43f5e; border: 1px solid rgba(244,63,94,0.3); padding: 2px 6px; border-radius: 4px;">🏋️ Zdrowie</span>',
          social: '<span style="background: rgba(168,85,247,0.15); color: #a855f7; border: 1px solid rgba(168,85,247,0.3); padding: 2px 6px; border-radius: 4px;">☕ Spotkania</span>',
          transit: '<span style="background: rgba(245,158,11,0.15); color: #f59e0b; border: 1px solid rgba(245,158,11,0.3); padding: 2px 6px; border-radius: 4px;">🚗 Tranzyt</span>',
          general: '<span style="background: rgba(148,163,184,0.15); color: #94a3b8; border: 1px solid rgba(148,163,184,0.3); padding: 2px 6px; border-radius: 4px;">📍 Ogólne</span>'
        };

        placesManagerTbody.innerHTML = places.map(p => `
          <tr style="border-bottom: 1px solid rgba(255,255,255,0.05); font-family: var(--font-mono); font-size: 11px;">
            <td style="padding: 8px 10px; font-weight: 600; color: #fff;">${p.name}</td>
            <td style="padding: 8px 10px;">${catBadges[p.category] || p.category}</td>
            <td style="padding: 8px 10px; color: #38bdf8;">${p.radius} m</td>
            <td style="padding: 8px 10px; color: var(--text-dim); font-size: 10px;">${p.lat.toFixed(5)}, ${p.lon.toFixed(5)}</td>
            <td style="padding: 8px 10px; text-align: right; white-space: nowrap;">
              <button onclick="window.zoomToPlace(${p.lat}, ${p.lon}, '${p.name.replace(/'/g, "\\'")}')" class="btn secondary" style="font-size: 10px; padding: 3px 8px; margin-right: 4px;">🔍 Pokaż</button>
              <button onclick="window.deletePlace(${p.id}, '${p.name.replace(/'/g, "\\'")}')" class="btn secondary" style="font-size: 10px; padding: 3px 8px; color: #ef4444; border-color: rgba(239,68,68,0.3);">🗑️ Usuń</button>
            </td>
          </tr>
        `).join("");
      } catch (err) {
        placesManagerTbody.innerHTML = `<tr><td colspan="5" style="padding: 16px; text-align: center; color: #ef4444;">Błąd: ${err.message}</td></tr>`;
      }
    }

    window.zoomToPlace = function(lat, lon, name) {
      if (placesManagerModal) placesManagerModal.classList.add("hidden");
      map.setView([lat, lon], 16);
      L.popup().setLatLng([lat, lon]).setContent(`<strong>📍 ${name}</strong>`).openOn(map);
    };

    window.deletePlace = async function(id, name) {
      if (!confirm(`Czy na pewno chcesz usunąć obszar: "${name}"?`)) return;
      try {
        const res = await fetch(`/api/v1/telemetry/places/${id}`, { method: 'DELETE' });
        if (res.ok) {
          await loadPlacesManagerTable();
          await fetchTimeline();
        } else {
          alert("Błąd usuwania miejsca");
        }
      } catch (err) {
        alert("Błąd: " + err.message);
      }
    };

    if (placesManagerBtn && placesManagerModal) {
      placesManagerBtn.addEventListener("click", () => {
        placesManagerModal.classList.remove("hidden");
        loadPlacesManagerTable();
      });
      if (placesManagerClose) placesManagerClose.addEventListener("click", () => placesManagerModal.classList.add("hidden"));
      if (placesManagerX) placesManagerX.addEventListener("click", () => placesManagerModal.classList.add("hidden"));
      placesManagerModal.addEventListener("click", (e) => {
        if (e.target === placesManagerModal) placesManagerModal.classList.add("hidden");
      });
    }

    if (pmPickMapBtn) {
      pmPickMapBtn.addEventListener("click", () => {
        placesManagerModal.classList.add("hidden");
        const notifyEl = document.createElement("div");
        notifyEl.id = "pm-pick-notify";
        notifyEl.style.cssText = "position: fixed; top: 75px; left: 50%; transform: translateX(-50%); z-index: 2000; background: #0284c7; color: white; padding: 10px 20px; border-radius: 8px; font-weight: 600; box-shadow: 0 4px 20px rgba(0,0,0,0.5); font-size: 13px; display: flex; align-items: center; gap: 8px;";
        notifyEl.innerHTML = `<span>📍 Kliknij na mapie w miejscu, które ma być centrum obszaru...</span>`;
        document.body.appendChild(notifyEl);

        map.once("click", async (e) => {
          const lat = e.latlng.lat;
          const lon = e.latlng.lng;
          pmLat.value = lat.toFixed(5);
          pmLon.value = lon.toFixed(5);
          notifyEl.remove();

          if (pmPreviewCircle) map.removeLayer(pmPreviewCircle);
          const rad = parseFloat(pmRadius.value) || 150;
          pmPreviewCircle = L.circle([lat, lon], { radius: rad, color: '#38bdf8', fillOpacity: 0.25 }).addTo(map);

          if (!pmName.value) {
            try {
              const res = await fetch(`/api/v1/telemetry/geocode?lat=${lat}&lon=${lon}`);
              if (res.ok) {
                const data = await res.json();
                const cand = data.road ? (data.road + (data.city ? ", " + data.city : "")) : data.display_name;
                if (cand && !pmName.value) pmName.value = cand.split(",").slice(0, 2).join(",").trim();
              }
            } catch (err) {
              console.warn(err);
            }
          }

          placesManagerModal.classList.remove("hidden");
        });
      });
    }

    if (pmSaveBtn) {
      pmSaveBtn.addEventListener("click", async () => {
        const name = pmName.value.trim();
        const lat = parseFloat(pmLat.value);
        const lon = parseFloat(pmLon.value);
        const radius = parseFloat(pmRadius.value) || 150;
        const category = pmCategory.value;

        if (!name) return alert("Podaj nazwę obszaru!");
        if (isNaN(lat) || isNaN(lon)) return alert("Wprowadź prawidłowe współrzędne (lub kliknij 'Wskaż na mapie')");

        try {
          const res = await fetch('/api/v1/telemetry/places', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, category, lat, lon, radius })
          });
          if (res.ok) {
            pmName.value = "";
            pmLat.value = "";
            pmLon.value = "";
            if (pmPreviewCircle) { map.removeLayer(pmPreviewCircle); pmPreviewCircle = null; }
            await loadPlacesManagerTable();
            await fetchTimeline();
          } else {
            alert("Błąd zapisu obszaru!");
          }
        } catch (err) {
          alert("Błąd: " + err.message);
        }
      });
    }

    // Tracker Setup Modal Handlers
    const trackerModalBtn = document.getElementById("tracker-modal-btn");
    const trackerModal = document.getElementById("tracker-modal");
    const trackerModalClose = document.getElementById("tracker-modal-close");
    const trackerModalX = document.getElementById("tracker-modal-x");
    const trackerRefreshBtn = document.getElementById("tracker-refresh-btn");
    const trackerLiveStatuses = document.getElementById("tracker-live-statuses");
    const badgeOwntracks = document.getElementById("badge-owntracks");
    const badgeGpslogger = document.getElementById("badge-gpslogger");
    const badgeTraccar = document.getElementById("badge-traccar");

    async function loadTrackerStatuses() {
      if (!trackerLiveStatuses) return;
      try {
        const res = await fetch('/api/v1/telemetry/tracker_status');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        const t = data.trackers || {};

        function renderBadge(key, el) {
          if (!el || !t[key]) return;
          const tr = t[key];
          if (tr.status === 'online') {
            el.style.background = 'rgba(52, 211, 153, 0.2)';
            el.style.color = '#34d399';
            el.innerHTML = `🟢 Połączony (${tr.last_seen_str})`;
          } else if (tr.status === 'idle') {
            el.style.background = 'rgba(245, 158, 11, 0.2)';
            el.style.color = '#f59e0b';
            el.innerHTML = `🟡 Ostatnio: ${tr.last_seen_str}`;
          } else {
            el.style.background = 'rgba(148, 163, 184, 0.15)';
            el.style.color = '#94a3b8';
            el.innerHTML = `⚪ Oczekiwanie na pierwsze dane`;
          }
        }

        renderBadge('owntracks', badgeOwntracks);
        renderBadge('gpslogger', badgeGpslogger);
        renderBadge('traccar', badgeTraccar);

        trackerLiveStatuses.innerHTML = Object.entries(t).map(([key, info]) => {
          const isOnline = info.status === 'online';
          const isIdle = info.status === 'idle';
          const color = isOnline ? '#34d399' : (isIdle ? '#f59e0b' : '#94a3b8');
          const border = isOnline ? 'rgba(52,211,153,0.3)' : (isIdle ? 'rgba(245,158,11,0.3)' : 'rgba(148,163,184,0.2)');
          const icon = isOnline ? '🟢' : (isIdle ? '🟡' : '⚪');
          return `
            <div style="background: rgba(15,23,42,0.8); border: 1px solid ${border}; border-radius: 8px; padding: 8px 10px;">
              <div style="font-size: 11px; font-weight: 600; color: #fff; margin-bottom: 2px;">${info.name}</div>
              <div style="font-size: 11px; color: ${color}; font-family: var(--font-mono);">${icon} ${info.last_seen_str}</div>
            </div>
          `;
        }).join("");

      } catch (err) {
        trackerLiveStatuses.innerHTML = `<div style="font-size: 11px; color: #ef4444;">Błąd sprawdzania statusu: ${err.message}</div>`;
      }
    }

    if (trackerModalBtn && trackerModal) {
      trackerModalBtn.addEventListener("click", () => {
        trackerModal.classList.remove("hidden");
        loadTrackerStatuses();
      });
      if (trackerModalClose) trackerModalClose.addEventListener("click", () => trackerModal.classList.add("hidden"));
      if (trackerModalX) trackerModalX.addEventListener("click", () => trackerModal.classList.add("hidden"));
      if (trackerRefreshBtn) trackerRefreshBtn.addEventListener("click", loadTrackerStatuses);
      trackerModal.addEventListener("click", (e) => {
        if (e.target === trackerModal) trackerModal.classList.add("hidden");
      });
    }

    // Telemetry Journal Modal Handlers
    const telemetryJournalBtn = document.getElementById("telemetry-journal-btn");
    const telemetryModal = document.getElementById("telemetry-modal");
    const telemetryModalClose = document.getElementById("telemetry-modal-close");
    const telemetryModalX = document.getElementById("telemetry-modal-x");
    const telemetryRefreshBtn = document.getElementById("telemetry-refresh-btn");
    const telemetryDiagnostics = document.getElementById("telemetry-diagnostics");
    const telemetrySourcesPills = document.getElementById("telemetry-sources-pills");
    const telemetryLogsTbody = document.getElementById("telemetry-logs-tbody");

    async function loadTelemetryLogs() {
      telemetryDiagnostics.innerHTML = `<div style="font-size: 12px; color: var(--text-dim);">Odświeżanie telemetrii...</div>`;
      telemetryLogsTbody.innerHTML = `<tr><td colspan="8" style="padding: 16px; text-align: center; color: var(--text-dim);">Pobieranie logów...</td></tr>`;

      try {
        const res = await fetch('/api/v1/telemetry/logs?limit=50');
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();

        // Diagnostics
        const isOnline = data.status === 'online';
        const pingStatus = data.last_ping_seconds_ago !== null 
          ? (data.last_ping_seconds_ago < 60 ? `${data.last_ping_seconds_ago}s temu` : `${Math.round(data.last_ping_seconds_ago / 60)} min temu`)
          : 'Brak danych';

        telemetryDiagnostics.innerHTML = `
          <div class="stat-pill" style="border-color: ${isOnline ? 'rgba(52,211,153,0.4)' : 'rgba(245,158,11,0.4)'}">
            <div class="stat-label">Status Heartbeat</div>
            <div class="stat-value" style="color: ${isOnline ? '#34d399' : '#f59e0b'}; font-size: 15px;">
              ${isOnline ? '🟢 Aktywny' : '🟡 Oczekiwanie'}
            </div>
            <div style="font-size: 11px; color: var(--text-dim); margin-top: 2px;">${pingStatus}</div>
          </div>
          <div class="stat-pill">
            <div class="stat-label">Średni Odstęp (Ping)</div>
            <div class="stat-value cyan" style="font-size: 15px;">~${data.avg_interval_seconds || 0}s</div>
            <div style="font-size: 11px; color: var(--text-dim); margin-top: 2px;">częstotliwość raportowania</div>
          </div>
          <div class="stat-pill">
            <div class="stat-label">Zarejestrowane Dziś</div>
            <div class="stat-value emerald" style="font-size: 15px;">${data.total_today.toLocaleString()}</div>
            <div style="font-size: 11px; color: var(--text-dim); margin-top: 2px;">punktów pomiarowych</div>
          </div>
          <div class="stat-pill">
            <div class="stat-label">Baza Łącznie</div>
            <div class="stat-value" style="color: #a78bfa; font-size: 15px;">${data.total_all.toLocaleString()}</div>
            <div style="font-size: 11px; color: var(--text-dim); margin-top: 2px;">wszystkie punkty w historii</div>
          </div>
        `;

        // Sources pills
        telemetrySourcesPills.innerHTML = Object.entries(data.sources_breakdown || {}).map(([src, count]) => `
          <span style="font-size: 11px; background: rgba(56,189,248,0.12); border: 1px solid rgba(56,189,248,0.3); color: #38bdf8; padding: 3px 8px; border-radius: 6px; font-family: var(--font-mono);">
            📦 ${src}: <strong>${count}</strong>
          </span>
        `).join("");

        // Logs table rows
        if (!data.logs || data.logs.length === 0) {
          telemetryLogsTbody.innerHTML = `<tr><td colspan="8" style="padding: 16px; text-align: center; color: var(--text-dim);">Brak logów telemetrii w bazie.</td></tr>`;
          return;
        }

        telemetryLogsTbody.innerHTML = data.logs.map(log => `
          <tr style="border-bottom: 1px solid rgba(255,255,255,0.05); font-family: var(--font-mono); font-size: 11px;">
            <td style="padding: 8px 10px; color: var(--text-dim);">#${log.id}</td>
            <td style="padding: 8px 10px; color: #fff; white-space: nowrap;">${log.time_str}</td>
            <td style="padding: 8px 10px; color: #38bdf8;">${log.source}</td>
            <td style="padding: 8px 10px; color: #94a3b8;">${log.interval_sec !== null ? `+${log.interval_sec}s` : '—'}</td>
            <td style="padding: 8px 10px; color: #e2e8f0;">${log.lat.toFixed(5)}, ${log.lon.toFixed(5)}</td>
            <td style="padding: 8px 10px; color: ${log.battery_pct !== null && log.battery_pct < 20 ? '#ef4444' : '#10b981'};">${log.battery_pct !== null ? `${log.battery_pct}%` : '—'}</td>
            <td style="padding: 8px 10px; color: #f59e0b;">${log.speed_kmh} km/h</td>
            <td style="padding: 8px 10px;">${log.moving ? '🚗 Ruch' : '📍 Postój'}</td>
          </tr>
        `).join("");

      } catch (err) {
        telemetryDiagnostics.innerHTML = `<div style="font-size: 12px; color: #ef4444;">Błąd ładowania diagnostyki: ${err.message}</div>`;
        telemetryLogsTbody.innerHTML = `<tr><td colspan="8" style="padding: 16px; text-align: center; color: #ef4444;">Błąd: ${err.message}</td></tr>`;
      }
    }

    if (telemetryJournalBtn && telemetryModal) {
      telemetryJournalBtn.addEventListener("click", () => {
        telemetryModal.classList.remove("hidden");
        loadTelemetryLogs();
      });
      if (telemetryModalClose) telemetryModalClose.addEventListener("click", () => telemetryModal.classList.add("hidden"));
      if (telemetryModalX) telemetryModalX.addEventListener("click", () => telemetryModal.classList.add("hidden"));
      if (telemetryRefreshBtn) telemetryRefreshBtn.addEventListener("click", loadTelemetryLogs);
      telemetryModal.addEventListener("click", (e) => {
        if (e.target === telemetryModal) telemetryModal.classList.add("hidden");
      });
    }

    refreshBtn.addEventListener("click", fetchTimeline);
    datePicker.addEventListener("change", () => {
      const url = new URL(window.location);
      url.searchParams.set('date', datePicker.value);
      window.history.replaceState({}, '', url);
      fetchTimeline();
    });

    window.addEventListener("DOMContentLoaded", () => {
      initMap();
      const urlParams = new URLSearchParams(window.location.search);
      const initialDate = urlParams.get('date') || new Date().toISOString().split("T")[0];
      datePicker.value = initialDate;
      fetchTimeline();
    });
  </script>
</body>
</html>
"""

