#!/usr/bin/env python3
"""One-off: normalize location_telemetry.recorded_at to Europe/Warsaw ISO with explicit offset.

Before 2026-10-08 the engine stored timestamps in whatever the host considered local time:
naive strings on server (UTC host) are UTC, while Google Takeout rows already carry +00:00 / Z
and some rows hold raw epoch strings. --naive-tz says how to read the naive ones.

Optionally imports points from another SQLite DB (--import-db, e.g. a backup copy, whose
naive strings were written in Europe/Warsaw: --import-naive-tz Europe/Warsaw), skipping exact duplicates.

Usage:
  python3 scripts/migrate_location_tz.py --db ~/.local/share/brain-gtd/gtd_inbox.db --naive-tz UTC [--dry-run]
"""
import argparse
import collections
import json
import sqlite3
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.db import to_local_iso  # noqa: E402


def classify(value: str) -> str:
    try:
        float(value)
        return "epoch"
    except ValueError:
        pass
    if value.endswith("Z"):
        return "utc-z"
    if "+" in value[10:] or value[10:].count("-") > 0:
        return "offset"
    return "naive"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--naive-tz", required=True, help="Zone of naive timestamps in --db (e.g. UTC)")
    ap.add_argument("--import-db", help="Extra SQLite DB whose location_telemetry rows should be merged in")
    ap.add_argument("--import-naive-tz", default="Europe/Warsaw")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    naive_tz = ZoneInfo(args.naive_tz)
    conn = sqlite3.connect(Path(args.db).expanduser())
    rows = conn.execute("SELECT id, recorded_at, lat, lon FROM location_telemetry").fetchall()

    kinds = collections.Counter()
    updates = []
    existing = set()
    for row_id, rec, lat, lon in rows:
        kinds[classify(rec)] += 1
        new = to_local_iso(rec, naive_tz=naive_tz)
        existing.add((new, round(lat, 6), round(lon, 6)))
        if new != rec:
            updates.append((new, row_id, rec))
    print(f"rows={len(rows)} formats={dict(kinds)} to_update={len(updates)}")
    for new, row_id, old in updates[:3] + updates[-3:]:
        print(f"  #{row_id}: {old} -> {new}")

    imported = 0
    if args.import_db:
        src = sqlite3.connect(Path(args.import_db).expanduser())
        to_insert = []
        for rec, lat, lon, acc, batt, speed, moving, raw in src.execute(
            "SELECT recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload FROM location_telemetry"
        ):
            new = to_local_iso(rec, naive_tz=ZoneInfo(args.import_naive_tz))
            if (new, round(lat, 6), round(lon, 6)) in existing:
                continue
            payload = json.loads(raw) if raw else {"source": "companion"}
            payload["imported_from"] = str(args.import_db)
            to_insert.append((new, lat, lon, acc, batt, speed, moving, json.dumps(payload)))
        imported = len(to_insert)
        print(f"import: {imported} new points from {args.import_db}")

    if args.dry_run:
        print("dry run, nothing written")
        return

    with conn:
        conn.executemany("UPDATE location_telemetry SET recorded_at=? WHERE id=?", [(n, i) for n, i, _ in updates])
        if args.import_db:
            conn.executemany(
                "INSERT INTO location_telemetry (recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                to_insert,
            )
    left = collections.Counter(classify(r[0]) for r in conn.execute("SELECT recorded_at FROM location_telemetry"))
    print(f"done: updated={len(updates)} imported={imported} formats_after={dict(left)}")


if __name__ == "__main__":
    main()
