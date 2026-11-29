#!/usr/bin/env python3
"""
Google Takeout Location History Importer for Brain OS
=====================================================
Imports location points from Google Takeout exports:
- Records.json (raw high-resolution GPS trace)
- Semantic Location History (monthly JSON files)
- Direct .zip takeout archive

Inserts directly into PostgreSQL location_telemetry on brain-db (or local SQLite fallback).
"""

import sys
import os
import json
import zipfile
import argparse
from pathlib import Path
from datetime import datetime
from typing import Generator, Tuple, Optional, Dict, Any, List

# Ensure src modules can be imported
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db import is_postgres, get_database_url, SQLITE_DB_PATH


def parse_timestamp(val: Any) -> Optional[str]:
    if not val:
        return None
    if isinstance(val, (int, float)):
        # timestampMs as int
        if val > 1e11:  # milliseconds
            return datetime.utcfromtimestamp(val / 1000.0).isoformat()
        return datetime.utcfromtimestamp(val).isoformat()
    if isinstance(val, str):
        if val.isdigit():
            ms = int(val)
            if ms > 1e11:
                return datetime.utcfromtimestamp(ms / 1000.0).isoformat()
            return datetime.utcfromtimestamp(ms).isoformat()
        return val
    return None


def extract_points_from_records_data(data: Dict[str, Any]) -> Generator[Dict[str, Any], None, None]:
    locations = data.get("locations", [])
    for loc in locations:
        lat_e7 = loc.get("latitudeE7")
        lon_e7 = loc.get("longitudeE7")
        if lat_e7 is None or lon_e7 is None:
            continue
        lat = lat_e7 / 1e7
        lon = lon_e7 / 1e7
        raw_ts = loc.get("timestamp") or loc.get("timestampMs")
        ts = parse_timestamp(raw_ts)
        acc = loc.get("accuracy")
        vel = loc.get("velocity")
        moving = (vel is not None and vel > 1.5)

        yield {
            "recorded_at": ts or datetime.utcnow().isoformat(),
            "lat": lat,
            "lon": lon,
            "accuracy": float(acc) if acc is not None else None,
            "battery": None,
            "speed": float(vel) if vel is not None else None,
            "moving": moving,
            "raw_payload": {"source": "google_takeout_records", "original": loc}
        }


def extract_points_from_semantic_data(data: Dict[str, Any]) -> Generator[Dict[str, Any], None, None]:
    timeline_objects = data.get("timelineObjects", [])
    for obj in timeline_objects:
        if "placeVisit" in obj:
            pv = obj["placeVisit"]
            loc = pv.get("location", {})
            lat_e7 = loc.get("latitudeE7")
            lon_e7 = loc.get("longitudeE7")
            dur = pv.get("duration", {})
            start_ts = parse_timestamp(dur.get("startTimestamp"))
            if lat_e7 is not None and lon_e7 is not None and start_ts:
                yield {
                    "recorded_at": start_ts,
                    "lat": lat_e7 / 1e7,
                    "lon": lon_e7 / 1e7,
                    "accuracy": 20.0,
                    "battery": None,
                    "speed": 0.0,
                    "moving": False,
                    "raw_payload": {"source": "google_takeout_place_visit", "name": loc.get("name"), "address": loc.get("address")}
                }
        elif "activitySegment" in obj:
            act = obj["activitySegment"]
            dur = act.get("duration", {})
            start_ts = parse_timestamp(dur.get("startTimestamp"))
            start_loc = act.get("startLocation", {})
            end_loc = act.get("endLocation", {})

            for l_obj, is_moving in [(start_loc, True), (end_loc, False)]:
                lat_e7 = l_obj.get("latitudeE7")
                lon_e7 = l_obj.get("longitudeE7")
                if lat_e7 is not None and lon_e7 is not None and start_ts:
                    yield {
                        "recorded_at": start_ts,
                        "lat": lat_e7 / 1e7,
                        "lon": lon_e7 / 1e7,
                        "accuracy": 30.0,
                        "battery": None,
                        "speed": None,
                        "moving": is_moving,
                        "raw_payload": {"source": "google_takeout_activity", "activityType": act.get("activityType")}
                    }


def parse_lat_lng_string(val: Optional[str]) -> Tuple[Optional[float], Optional[float]]:
    if not val or "," not in val:
        return None, None
    try:
        lat_str, lon_str = val.replace("°", "").split(",")
        return float(lat_str.strip()), float(lon_str.strip())
    except Exception:
        return None, None


def extract_points_from_device_semantic_segments(data: Dict[str, Any]) -> Generator[Dict[str, Any], None, None]:
    segments = data.get("semanticSegments", [])
    for s in segments:
        start_ts = parse_timestamp(s.get("startTime"))
        end_ts = parse_timestamp(s.get("endTime"))

        # 1. Timeline Path (High resolution GPS trace)
        for tp in s.get("timelinePath", []):
            pt_str = tp.get("point")
            lat, lon = parse_lat_lng_string(pt_str)
            tp_time = parse_timestamp(tp.get("time")) or start_ts
            if lat is not None and lon is not None and tp_time:
                yield {
                    "recorded_at": tp_time,
                    "lat": lat,
                    "lon": lon,
                    "accuracy": 15.0,
                    "battery": None,
                    "speed": None,
                    "moving": True,
                    "raw_payload": {"source": "google_timeline_path", "original": tp}
                }

        # 2. Visit (Stay at named place)
        if "visit" in s:
            v = s["visit"]
            top = v.get("topCandidate", {})
            loc_str = top.get("placeLocation", {}).get("latLng") or v.get("placeLocation", {}).get("latLng")
            lat, lon = parse_lat_lng_string(loc_str)
            if lat is not None and lon is not None and start_ts:
                yield {
                    "recorded_at": start_ts,
                    "lat": lat,
                    "lon": lon,
                    "accuracy": 20.0,
                    "battery": None,
                    "speed": 0.0,
                    "moving": False,
                    "raw_payload": {
                        "source": "google_timeline_visit",
                        "placeId": top.get("placeId"),
                        "semanticType": top.get("semanticType"),
                        "probability": top.get("probability")
                    }
                }

        # 3. Activity (Travel segment: start & end)
        if "activity" in s:
            act = s["activity"]
            start_str = act.get("start", {}).get("latLng")
            end_str = act.get("end", {}).get("latLng")
            dist = act.get("distanceMeters")
            act_type = act.get("topCandidate", {}).get("type")

            for loc_str, is_start in [(start_str, True), (end_str, False)]:
                lat, lon = parse_lat_lng_string(loc_str)
                pt_time = start_ts if is_start else (end_ts or start_ts)
                if lat is not None and lon is not None and pt_time:
                    yield {
                        "recorded_at": pt_time,
                        "lat": lat,
                        "lon": lon,
                        "accuracy": 25.0,
                        "battery": None,
                        "speed": None,
                        "moving": True,
                        "raw_payload": {
                            "source": "google_timeline_activity",
                            "activityType": act_type,
                            "distanceMeters": dist,
                            "is_start": is_start
                        }
                    }


def process_json_file(file_path: Path) -> Generator[Dict[str, Any], None, None]:
    print(f"Reading JSON file: {file_path}")
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        if "semanticSegments" in data:
            print("  Detected on-device export format (semanticSegments)!")
            yield from extract_points_from_device_semantic_segments(data)
        elif "locations" in data:
            print("  Detected legacy Takeout format (locations)!")
            yield from extract_points_from_records_data(data)
        elif "timelineObjects" in data:
            print("  Detected monthly Takeout format (timelineObjects)!")
            yield from extract_points_from_semantic_data(data)


def process_zip_file(zip_path: Path) -> Generator[Dict[str, Any], None, None]:
    print(f"Opening ZIP archive: {zip_path}")
    with zipfile.ZipFile(zip_path, "r") as z:
        for name in z.namelist():
            if name.endswith("Oś czasu.json") or "semanticSegments" in name:
                print(f"  Found Oś czasu.json in zip: {name}")
                with z.open(name) as f:
                    data = json.load(f)
                    yield from extract_points_from_device_semantic_segments(data)
            elif name.endswith("Records.json"):
                print(f"  Found Records.json in zip: {name}")
                with z.open(name) as f:
                    data = json.load(f)
                    yield from extract_points_from_records_data(data)
            elif "Semantic Location History" in name and name.endswith(".json"):
                print(f"  Found semantic file in zip: {name}")
                with z.open(name) as f:
                    data = json.load(f)
                    yield from extract_points_from_semantic_data(data)


def insert_batch_pg(conn, points: List[Dict[str, Any]]) -> int:
    import json as json_mod
    with conn.cursor() as cur:
        from psycopg2.extras import execute_values
        query = """
            INSERT INTO location_telemetry (
                recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload
            ) VALUES %s
        """
        records = [
            (
                p["recorded_at"],
                p["lat"],
                p["lon"],
                p["accuracy"],
                p["battery"],
                p["speed"],
                p["moving"],
                json_mod.dumps(p["raw_payload"]) if p.get("raw_payload") else None
            )
            for p in points
        ]
        execute_values(cur, query, records)
    conn.commit()
    return len(points)


def insert_batch_sqlite(conn, points: List[Dict[str, Any]]) -> int:
    import json as json_mod
    cur = conn.cursor()
    cur.executemany("""
        INSERT INTO location_telemetry (
            recorded_at, lat, lon, accuracy, battery, speed, moving, raw_payload
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
    """, [
        (
            str(p["recorded_at"]),
            p["lat"],
            p["lon"],
            p["accuracy"],
            p["battery"],
            p["speed"],
            1 if p["moving"] else 0,
            json_mod.dumps(p["raw_payload"]) if p.get("raw_payload") else None
        )
        for p in points
    ])
    conn.commit()
    return len(points)


def main():
    parser = argparse.ArgumentParser(description="Import Google Takeout Location History into Brain DB")
    parser.add_argument("source", help="Path to Records.json, takeout directory, or .zip archive")
    parser.add_argument("--batch-size", type=int, default=2000, help="Batch size for DB insert (default: 2000)")
    args = parser.parse_args()

    src_path = Path(args.source)
    if not src_path.exists():
        print(f"Error: Source path '{src_path}' does not exist.")
        sys.exit(1)

    # Initialize generator
    if src_path.is_file() and src_path.suffix == ".zip":
        points_gen = process_zip_file(src_path)
    elif src_path.is_file() and src_path.suffix == ".json":
        points_gen = process_json_file(src_path)
    elif src_path.is_dir():
        def dir_gen():
            for p in src_path.rglob("*.json"):
                if "Records.json" in p.name or "Semantic Location History" in str(p):
                    yield from process_json_file(p)
        points_gen = dir_gen()
    else:
        print(f"Unsupported file type: {src_path}")
        sys.exit(1)

    # Connect to DB
    pg_active = is_postgres()
    if pg_active:
        import psycopg2
        print(f"Connecting to PostgreSQL database at {get_database_url()}...")
        conn = psycopg2.connect(get_database_url())
    else:
        import sqlite3
        print(f"Connecting to SQLite database at {SQLITE_DB_PATH}...")
        conn = sqlite3.connect(SQLITE_DB_PATH)

    total_inserted = 0
    batch = []
    start_time = datetime.now()

    try:
        for pt in points_gen:
            batch.append(pt)
            if len(batch) >= args.batch_size:
                if pg_active:
                    insert_batch_pg(conn, batch)
                else:
                    insert_batch_sqlite(conn, batch)
                total_inserted += len(batch)
                print(f"  Inserted {total_inserted:,} points...")
                batch = []

        if batch:
            if pg_active:
                insert_batch_pg(conn, batch)
            else:
                insert_batch_sqlite(conn, batch)
            total_inserted += len(batch)

        elapsed = (datetime.now() - start_time).total_seconds()
        print(f"\n Import completed successfully!")
        print(f"Total points inserted: {total_inserted:,}")
        print(f"Time elapsed: {elapsed:.2f} seconds ({total_inserted / max(0.01, elapsed):.1f} pts/sec)")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
