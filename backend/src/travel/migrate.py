"""Offline, one-way import. Never change the SQLite file or merge divergent histories."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from .planning import Plan
from .preferences import Preferences, Profile
from .runs import Journal, Receipt

FIELDS = "owner, request_key, fingerprint, run_id, version, receipt"
PROFILE = "owner, version, hotel, generation, last_key"
TABLES = {"turns": Receipt, "plan_turns": Plan}


def _snapshot(path):
    source = path.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(source, uri=True)) as db:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables.intersection((*TABLES, "travel_preferences")):
            raise ValueError("No travel tables in SQLite source")
        for table in (*TABLES, "travel_preferences"):
            if table not in tables:
                continue
            fields = PROFILE if table == "travel_preferences" else FIELDS
            for row in db.execute(f"SELECT {fields} FROM {table} ORDER BY rowid"):
                yield table, row


def _record(digest, table, row):
    digest.update(json.dumps([table, row], separators=(",", ":")).encode())


def verify_source(path: Path, dsn: str):
    """Refuse to hide a populated legacy volume on first switch or after divergence."""
    import psycopg

    digest = sha256()
    count = 0
    for table, row in _snapshot(path):
        _record(digest, table, row)
        count += 1
    if not count:
        return
    with psycopg.connect(dsn, connect_timeout=3, options="-c statement_timeout=5000") as db:
        if (
            db.execute("SELECT to_regclass('travel_imports')").fetchone()[0]
            and db.execute(
                "SELECT 1 FROM travel_imports WHERE digest=%s", (digest.hexdigest(),)
            ).fetchone()
        ):
            return
    raise RuntimeError("Unmigrated SQLite history. Stop writers and run travel.migrate.")


def migrate(path: Path, dsn: str, *, apply: bool = False):
    import psycopg

    if not path.is_file() or not dsn:
        raise ValueError("Expected existing SQLite file and PostgreSQL DSN")
    stores = {table: Journal(path, table, schema, dsn=dsn) for table, schema in TABLES.items()}
    counts = dict.fromkeys([*TABLES, "travel_preferences"], 0)
    digest = sha256()
    if apply:
        for store in stores.values():
            store.initialize()
        Preferences(path, dsn).initialize()
    with psycopg.connect(dsn, connect_timeout=3, options="-c statement_timeout=10000") as db:
        if apply:
            db.execute(
                "LOCK TABLE travel_turns, travel_plan_turns, travel_preferences IN SHARE ROW EXCLUSIVE MODE"
            )
            db.execute("CREATE TABLE IF NOT EXISTS travel_imports (digest TEXT PRIMARY KEY)")
        else:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        existing = {}
        for table in counts:
            target = stores[table].table if table in stores else table
            existing[table] = bool(
                db.execute("SELECT to_regclass(%s)", (target,)).fetchone()[0]
            )
        checked = set()
        occupied = set()
        versions = {}
        for table, row in _snapshot(path):
            _record(digest, table, row)
            counts[table] += 1
            owner = row[0]
            if table == "travel_preferences":
                Profile(version=row[1], hotel=row[2])
                prior = (
                    db.execute(
                        f"SELECT {PROFILE} FROM travel_preferences WHERE owner=%s", (owner,)
                    ).fetchone()
                    if existing[table]
                    else None
                )
                if prior is not None and prior != row:
                    raise ValueError("Conflicting preference")
                if apply and not prior:
                    db.execute(
                        f"INSERT INTO travel_preferences ({PROFILE}) VALUES (%s,%s,%s,%s,%s)",
                        row,
                    )
                continue
            store = stores[table]
            receipt = store.schema.model_validate_json(row[5])
            run = (table, owner, row[3])
            if (
                str(receipt.run_id) != row[3]
                or receipt.version != row[4]
                or row[4] != versions.get(run, 0) + 1
            ):
                raise ValueError("Invalid source history")
            versions[run] = row[4]
            if not existing[table]:
                continue
            if (table, owner) not in checked:
                checked.add((table, owner))
                existing_rows = db.execute(
                    f"SELECT 1 FROM {store.table} WHERE owner=%s LIMIT 1", (owner,)
                ).fetchone()
                if existing_rows:
                    occupied.add((table, owner))
            if (table, owner) in occupied:
                prior = db.execute(
                    f"SELECT {FIELDS},session_id FROM {store.table} WHERE owner=%s AND request_key=%s",
                    row[:2],
                ).fetchone()
                if prior != (*row, receipt.session_id):
                    raise ValueError("Conflicting target history")
            elif apply:
                db.execute(
                    f"INSERT INTO {store.table} ({FIELDS},session_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (*row, receipt.session_id),
                )
        if apply:
            db.execute(
                "INSERT INTO travel_imports (digest) VALUES (%s) ON CONFLICT DO NOTHING",
                (digest.hexdigest(),),
            )
    return {"mode": "apply" if apply else "check", "verified": counts}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        print(
            json.dumps(
                migrate(
                    Path(os.environ["TRAVEL_DB"]),
                    os.environ["TRAVEL_POSTGRES_DSN"],
                    apply=args.apply,
                )
            )
        )
    except Exception:  # noqa: BLE001 - keep DSN and invalid receipt contents out of logs
        raise SystemExit(
            "Migration failed. Check source, connection, schema and conflicting rows. Recheck state before retrying."
        ) from None
