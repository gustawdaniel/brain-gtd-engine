import os
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

logger = logging.getLogger("gtd-db")

# Load environment
env_path = Path(__file__).resolve().parent.parent / ".env"
if env_path.exists():
    load_dotenv(env_path)
else:
    load_dotenv()

SQLITE_DB_PATH = Path.home() / ".local" / "share" / "brain-gtd" / "gtd_inbox.db"
SQLITE_DB_PATH.parent.mkdir(parents=True, exist_ok=True)


# Telemetry timestamps are stored as ISO strings in this zone WITH explicit offset
# (e.g. 2026-10-08T10:53:23+02:00), so substr(recorded_at, 1, 10) is the local day
# regardless of the host's system timezone (server runs in UTC).
LOCAL_TZ = ZoneInfo(os.getenv("BRAIN_TZ", "Europe/Warsaw"))


def to_local_iso(value: Any = None, naive_tz: ZoneInfo = LOCAL_TZ) -> str:
    """Normalizes a telemetry timestamp (epoch s/ms, ISO with Z/offset, naive ISO) to local ISO with offset.

    Naive strings are interpreted in `naive_tz` (default: local zone, as sent by phone clients).
    Raises ValueError on unparseable input instead of storing garbage.
    """
    if value is None or value == "":
        return datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip()
        try:
            epoch = float(s)
        except ValueError:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        else:
            if epoch > 1e11:
                epoch /= 1000.0
            dt = datetime.fromtimestamp(epoch, timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=naive_tz)
    return dt.astimezone(LOCAL_TZ).isoformat(timespec="seconds")


def get_database_url() -> str:
    return os.getenv("DATABASE_URL", "")


def is_postgres() -> bool:
    url = get_database_url()
    return bool(url and ("postgres://" in url or "postgresql://" in url))


def get_pg_connection():
    import psycopg2
    from psycopg2.extras import RealDictCursor
    conn = psycopg2.connect(get_database_url())
    return conn, RealDictCursor


# Po restarcie hosta silnik potrafi wstać, zanim Postgres w instancji `db` przyjmuje
# połączenia (2026-11-12: 2 s różnicy). Jedna próba kończyła się utworzeniem
# schematu tylko w SQLite i błędem w Bugsinku — czekamy chwilę na bazę.
PG_STARTUP_WAIT_S = float(os.getenv("PG_STARTUP_WAIT_S", "60"))


def connect_pg_waiting(wait_s: Optional[float] = None):
    """psycopg2.connect, ponawiane co 2 s przez `wait_s` sekund, zanim się podda."""
    import time
    import psycopg2

    deadline = time.monotonic() + (PG_STARTUP_WAIT_S if wait_s is None else wait_s)
    while True:
        try:
            return psycopg2.connect(get_database_url(), connect_timeout=5)
        except psycopg2.OperationalError as e:
            if time.monotonic() >= deadline:
                raise
            logger.info(f"PostgreSQL not ready yet ({str(e).strip().splitlines()[0]}), retrying in 2 s")
            time.sleep(2)


def init_db():
    if is_postgres():
        try:
            with connect_pg_waiting() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        CREATE TABLE IF NOT EXISTS inbox_items (
                            id SERIAL PRIMARY KEY,
                            created_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                            raw_text TEXT NOT NULL,
                            item_type TEXT NOT NULL,
                            project_slug TEXT NOT NULL,
                            title TEXT NOT NULL,
                            target TEXT NOT NULL,
                            clickup_url TEXT,
                            markdown_path TEXT,
                            summary TEXT NOT NULL,
                            gcal_event_id TEXT,
                            gcal_link TEXT,
                            start_datetime TEXT,
                            end_datetime TEXT,
                            audio_duration_s REAL,
                            completion_tokens INTEGER,
                            max_tokens INTEGER
                        );
                        CREATE TABLE IF NOT EXISTS location_telemetry (
                            id SERIAL PRIMARY KEY,
                            recorded_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                            lat DOUBLE PRECISION NOT NULL,
                            lon DOUBLE PRECISION NOT NULL,
                            accuracy REAL,
                            battery REAL,
                            speed REAL,
                            moving BOOLEAN,
                            raw_payload JSONB,
                            quality_status TEXT DEFAULT 'valid',
                            reject_reason TEXT,
                            speed_calc REAL
                        );
                        ALTER TABLE location_telemetry ADD COLUMN IF NOT EXISTS quality_status TEXT DEFAULT 'valid';
                        ALTER TABLE location_telemetry ADD COLUMN IF NOT EXISTS reject_reason TEXT;
                        ALTER TABLE location_telemetry ADD COLUMN IF NOT EXISTS speed_calc REAL;
                        CREATE INDEX IF NOT EXISTS idx_location_quality ON location_telemetry (quality_status);
                        CREATE TABLE IF NOT EXISTS sms_inbox (
                            id SERIAL PRIMARY KEY,
                            received_at TIMESTAMP WITH TIME ZONE DEFAULT NOW(),
                            sender TEXT NOT NULL,
                            content TEXT NOT NULL,
                            device_alias TEXT,
                            sim_slot TEXT,
                            phone_code TEXT,
                            phone_number TEXT,
                            raw_payload JSONB
                        );
                        CREATE INDEX IF NOT EXISTS idx_sms_inbox_received_at ON sms_inbox (received_at DESC);
                        CREATE INDEX IF NOT EXISTS idx_sms_inbox_device ON sms_inbox (device_alias);
                    """)
                conn.commit()
            logger.info("Initialized PostgreSQL database tables on brain-db.")
        except Exception as e:
            logger.error(f"Failed to initialize PostgreSQL: {e}. Falling back to SQLite.")

    # SQLite Schema (Dual-write & local buffer)
    import sqlite3
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS inbox_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                raw_text TEXT NOT NULL,
                item_type TEXT NOT NULL,
                project_slug TEXT NOT NULL,
                title TEXT NOT NULL,
                target TEXT NOT NULL,
                clickup_url TEXT,
                markdown_path TEXT,
                summary TEXT NOT NULL,
                gcal_event_id TEXT,
                gcal_link TEXT,
                start_datetime TEXT,
                end_datetime TEXT,
                audio_duration_s REAL,
                completion_tokens INTEGER,
                max_tokens INTEGER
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
        loc_cols = [c[1] for c in conn.execute("PRAGMA table_info(location_telemetry);").fetchall()]
        if "speed" not in loc_cols:
            conn.execute("ALTER TABLE location_telemetry ADD COLUMN speed REAL;")
        if "raw_payload" not in loc_cols:
            conn.execute("ALTER TABLE location_telemetry ADD COLUMN raw_payload TEXT;")
        if "quality_status" not in loc_cols:
            conn.execute("ALTER TABLE location_telemetry ADD COLUMN quality_status TEXT DEFAULT 'valid';")
        if "reject_reason" not in loc_cols:
            conn.execute("ALTER TABLE location_telemetry ADD COLUMN reject_reason TEXT;")
        if "speed_calc" not in loc_cols:
            conn.execute("ALTER TABLE location_telemetry ADD COLUMN speed_calc REAL;")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_location_recorded_at ON location_telemetry (recorded_at);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_location_quality ON location_telemetry (quality_status);")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS sms_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                received_at TEXT NOT NULL,
                sender TEXT NOT NULL,
                content TEXT NOT NULL,
                device_alias TEXT,
                sim_slot TEXT,
                phone_code TEXT,
                phone_number TEXT,
                raw_payload TEXT
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sms_inbox_received_at ON sms_inbox (received_at DESC);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sms_inbox_device ON sms_inbox (device_alias);")
    logger.info(f"Initialized local SQLite database at {SQLITE_DB_PATH}")


def update_telemetry_quality(updates: List[Dict[str, Any]]):
    """Persists quality status updates (quality_status, reject_reason, speed_calc) non-destructively by id."""
    if not updates:
        return
    if is_postgres():
        try:
            import psycopg2
            with psycopg2.connect(get_database_url()) as conn:
                with conn.cursor() as cur:
                    cur.executemany("""
                        UPDATE location_telemetry
                        SET quality_status = %s, reject_reason = %s, speed_calc = %s
                        WHERE id = %s
                    """, [(u.get("status", "valid"), u.get("reason"), u.get("speed_calc"), u["id"]) for u in updates])
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to update telemetry quality in PostgreSQL: {e}")

    try:
        import sqlite3
        with sqlite3.connect(SQLITE_DB_PATH) as conn:
            conn.executemany("""
                UPDATE location_telemetry
                SET quality_status = ?, reject_reason = ?, speed_calc = ?
                WHERE id = ?
            """, [(u.get("status", "valid"), u.get("reason"), u.get("speed_calc"), u["id"]) for u in updates])
            conn.commit()
    except Exception as e:
        logger.error(f"Failed to update telemetry quality in SQLite: {e}")


def save_inbox_item(
    raw_text: str,
    item_type: str,
    project_slug: str,
    title: str,
    target: str,
    clickup_url: Optional[str],
    markdown_path: Optional[str],
    summary: str,
    gcal_event_id: Optional[str] = None,
    gcal_link: Optional[str] = None,
    start_datetime: Optional[str] = None,
    end_datetime: Optional[str] = None,
    audio_duration_s: Optional[float] = None,
    completion_tokens: Optional[int] = None,
    max_tokens: Optional[int] = None,
) -> int:
    if is_postgres():
        import psycopg2
        with psycopg2.connect(get_database_url()) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO inbox_items (
                        created_at, raw_text, item_type, project_slug, title, target,
                        clickup_url, markdown_path, summary, gcal_event_id, gcal_link,
                        start_datetime, end_datetime, audio_duration_s, completion_tokens, max_tokens
                    ) VALUES (
                        NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                    ) RETURNING id;
                """, (
                    raw_text, item_type, project_slug, title, target,
                    clickup_url, markdown_path, summary, gcal_event_id, gcal_link,
                    start_datetime, end_datetime, audio_duration_s, completion_tokens, max_tokens
                ))
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("Postgres nie zwrócił ID zapisanego wpisu inbox_items")
                new_id = int(row[0])
            conn.commit()
            return new_id

    # SQLite
    import sqlite3
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        cursor = conn.cursor()
        cols = [c[1] for c in cursor.execute("PRAGMA table_info(inbox_items);").fetchall()]
        if "gcal_event_id" not in cols:
            cursor.execute("ALTER TABLE inbox_items ADD COLUMN gcal_event_id TEXT;")
        if "gcal_link" not in cols:
            cursor.execute("ALTER TABLE inbox_items ADD COLUMN gcal_link TEXT;")
        for col in ("start_datetime", "end_datetime"):
            if col not in cols:
                cursor.execute(f"ALTER TABLE inbox_items ADD COLUMN {col} TEXT;")
        for col in ("audio_duration_s REAL", "completion_tokens INTEGER", "max_tokens INTEGER"):
            if col.split()[0] not in cols:
                cursor.execute(f"ALTER TABLE inbox_items ADD COLUMN {col};")
        conn.commit()

        cursor.execute("""
            INSERT INTO inbox_items (
                created_at, raw_text, item_type, project_slug, title, target,
                clickup_url, markdown_path, summary, gcal_event_id, gcal_link,
                start_datetime, end_datetime, audio_duration_s, completion_tokens, max_tokens
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """, (
            datetime.now().isoformat(),
            raw_text, item_type, project_slug, title, target,
            clickup_url, markdown_path, summary, gcal_event_id, gcal_link,
            start_datetime, end_datetime, audio_duration_s, completion_tokens, max_tokens
        ))
        conn.commit()
        if cursor.lastrowid is None:
            raise RuntimeError("SQLite nie zwrócił ID zapisanego wpisu inbox_items")
        return cursor.lastrowid


def get_recent_inbox_items(limit: int = 100) -> List[Dict[str, Any]]:
    if is_postgres():
        import psycopg2
        from psycopg2.extras import RealDictCursor
        with psycopg2.connect(get_database_url()) as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, created_at, raw_text, item_type, project_slug, title, target,
                           clickup_url, markdown_path, summary, gcal_link
                    FROM inbox_items
                    ORDER BY id DESC
                    LIMIT %s;
                """, (limit,))
                rows = cur.fetchall()
                # Ensure created_at is ISO string
                res = []
                for r in rows:
                    d = dict(r)
                    if hasattr(d.get("created_at"), "isoformat"):
                        d["created_at"] = d["created_at"].isoformat()
                    res.append(d)
                return res

    # SQLite
    import sqlite3
    with sqlite3.connect(SQLITE_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT id, created_at, raw_text, item_type, project_slug, title, target,
                   clickup_url, markdown_path, summary, gcal_link
            FROM inbox_items
            ORDER BY id DESC
            LIMIT ?;
        """, (limit,)).fetchall()
        return [dict(r) for r in rows]


def save_telemetry_point(
    lat: float,
    lon: float,
    accuracy: Optional[float] = None,
    battery: Optional[float] = None,
    speed: Optional[float] = None,
    moving: Optional[bool] = None,
    raw_payload: Optional[Dict[str, Any]] = None,
    recorded_at: Optional[Any] = None,
) -> int:
    rec_time = to_local_iso(recorded_at)

    pg_id = None
    if is_postgres():
        try:
            import json
            import psycopg2
            with psycopg2.connect(get_database_url()) as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO location_telemetry (
                            recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s
                        ) RETURNING id;
                    """, (
                        rec_time,
                        lat, lon, accuracy, battery, speed, moving,
                        json.dumps(raw_payload) if raw_payload else None
                    ))
                    pg_id = cur.fetchone()[0]
                conn.commit()
        except Exception as e:
            logger.error(f"Failed to persist telemetry point to PostgreSQL: {e}")

    # Dual-write / local SQLite buffer (for fast sub-millisecond map & timeline queries)
    import json
    import sqlite3
    try:
        with sqlite3.connect(SQLITE_DB_PATH) as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO location_telemetry (
                    recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                str(rec_time),
                lat, lon, accuracy, battery, speed, 1 if moving else 0,
                json.dumps(raw_payload) if raw_payload else None
            ))
            conn.commit()
            sqlite_id = cursor.lastrowid
            return pg_id or sqlite_id or 0
    except Exception as e:
        logger.error(f"Failed to persist telemetry point to SQLite: {e}")
        return pg_id or 0


def save_sms_message(
    sender: str,
    content: str,
    device_alias: Optional[str] = None,
    sim_slot: Optional[str] = None,
    phone_code: Optional[str] = None,
    phone_number: Optional[str] = None,
    raw_payload: Optional[dict] = None,
    received_at: Optional[Any] = None
) -> int:
    rec_time = to_local_iso(received_at) if received_at else datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
    pg_id = None
    if is_postgres():
        try:
            import json
            import psycopg2
            with psycopg2.connect(get_database_url()) as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO sms_inbox (
                            received_at, sender, content, device_alias, sim_slot, phone_code, phone_number, raw_payload
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s, %s
                        ) RETURNING id;
                    """, (
                        rec_time, sender, content, device_alias, sim_slot, phone_code, phone_number,
                        json.dumps(raw_payload) if raw_payload else None
                    ))
                    pg_id = cur.fetchone()[0]
                conn.commit()
        except Exception as e:
            logger.critical(f"❌ BŁĄD ZAPISU SMS DO POSTGRESQL: {e}", exc_info=True)
            raise RuntimeError(f"Błąd zapisu SMS do PostgreSQL: {e}") from e

    # Dual-write to local SQLite
    import json
    import sqlite3
    try:
        with sqlite3.connect(SQLITE_DB_PATH) as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO sms_inbox (
                    received_at, sender, content, device_alias, sim_slot, phone_code, phone_number, raw_payload
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
            """, (
                str(rec_time), sender, content, device_alias, sim_slot, phone_code, phone_number,
                json.dumps(raw_payload) if raw_payload else None
            ))
            conn.commit()
            sqlite_id = cur.lastrowid
            return pg_id or sqlite_id or 0
    except Exception as e:
        logger.error(f"Failed to persist SMS to SQLite: {e}")
        return pg_id or 0


def get_recent_sms(limit: int = 100, device_alias: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetches recent SMS messages ordered by received_at DESC."""
    if is_postgres():
        import psycopg2
        from psycopg2.extras import RealDictCursor
        try:
            with psycopg2.connect(get_database_url()) as conn:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    if device_alias:
                        cur.execute("""
                            SELECT id, received_at, sender, content, device_alias, sim_slot, phone_code, phone_number, raw_payload
                            FROM sms_inbox
                            WHERE device_alias = %s
                            ORDER BY received_at DESC LIMIT %s;
                        """, (device_alias, limit))
                    else:
                        cur.execute("""
                            SELECT id, received_at, sender, content, device_alias, sim_slot, phone_code, phone_number, raw_payload
                            FROM sms_inbox
                            ORDER BY received_at DESC LIMIT %s;
                        """, (limit,))
                    rows = cur.fetchall()
                    res = []
                    for row in rows:
                        d = dict(row)
                        if hasattr(d.get("received_at"), "isoformat"):
                            d["received_at"] = d["received_at"].isoformat()
                        res.append(d)
                    return res
        except Exception as e:
            logger.critical(f"❌ KRYTYCZNY BŁĄD ODCZYTU SMS Z POSTGRESQL: {e}", exc_info=True)
            raise RuntimeError(f"Błąd odczytu SMS z PostgreSQL: {e}") from e

    # Fallback to SQLite
    import sqlite3
    try:
        with sqlite3.connect(SQLITE_DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            cur = conn.cursor()
            if device_alias:
                cur.execute("""
                    SELECT id, received_at, sender, content, device_alias, sim_slot, phone_code, phone_number, raw_payload
                    FROM sms_inbox
                    WHERE device_alias = ?
                    ORDER BY received_at DESC LIMIT ?;
                """, (device_alias, limit))
            else:
                cur.execute("""
                    SELECT id, received_at, sender, content, device_alias, sim_slot, phone_code, phone_number, raw_payload
                    FROM sms_inbox
                    ORDER BY received_at DESC LIMIT ?;
                """, (limit,))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"Failed to fetch SMS from SQLite: {e}")
        return []

