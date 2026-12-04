"""SQLite storage. One file holds your trips, legs and every track fetched,
so nothing is downloaded twice."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS legs (
  id TEXT PRIMARY KEY,
  trip_id TEXT NOT NULL,
  seq INTEGER NOT NULL DEFAULT 0,
  date TEXT NOT NULL DEFAULT '',
  fn TEXT NOT NULL DEFAULT '',
  dep TEXT NOT NULL,
  arr TEXT NOT NULL,
  takeoff_utc TEXT NOT NULL DEFAULT '',
  transit INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'pending',
  kind TEXT NOT NULL DEFAULT '',
  track TEXT,
  meta TEXT NOT NULL DEFAULT '{}',
  candidates TEXT,
  created REAL NOT NULL,
  updated REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS legs_trip ON legs(trip_id, seq);
CREATE TABLE IF NOT EXISTS scanned_days (
  day TEXT PRIMARY KEY,
  scanned REAL NOT NULL,
  bytes INTEGER NOT NULL DEFAULT 0
);
"""

FIELDS = ("id", "trip_id", "seq", "date", "fn", "dep", "arr", "takeoff_utc", "transit", "status", "kind",
          "track", "meta", "candidates", "created", "updated")


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(self.path, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.executescript(SCHEMA)

    def _row(self, r: sqlite3.Row | None, with_track: bool = True) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        d["transit"] = bool(d["transit"])
        d["meta"] = json.loads(d["meta"] or "{}")
        d["track"] = json.loads(d["track"]) if (with_track and d.get("track")) else None
        cands = json.loads(d["candidates"]) if d.get("candidates") else []
        d["candidates"] = [{k: v for k, v in c.items() if k != "points"} for c in cands]
        return d

    def legs(self, with_track: bool = True) -> list[dict]:
        with self._lock:
            rows = self._con.execute("SELECT * FROM legs ORDER BY date, trip_id, seq").fetchall()
        return [self._row(r, with_track) for r in rows]

    def leg(self, leg_id: str) -> dict | None:
        with self._lock:
            return self._row(self._con.execute("SELECT * FROM legs WHERE id=?", (leg_id,)).fetchone())

    def raw_candidates(self, leg_id: str) -> list[dict]:
        with self._lock:
            r = self._con.execute("SELECT candidates FROM legs WHERE id=?", (leg_id,)).fetchone()
        return json.loads(r["candidates"]) if r and r["candidates"] else []

    def add_trip(self, legs: list[dict], trip_id: str | None = None) -> list[str]:
        trip_id = trip_id or uuid.uuid4().hex[:12]
        now = time.time()
        ids = []
        with self._lock, self._con:
            for i, l in enumerate(legs):
                lid = l.get("id") or uuid.uuid4().hex[:12]
                self._con.execute(
                    "INSERT OR REPLACE INTO legs (id, trip_id, seq, date, fn, dep, arr, takeoff_utc, transit, status, kind, track, meta, candidates, created, updated)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (lid, l.get("trip_id") or trip_id, l.get("seq", i), l.get("date", ""), l.get("fn", ""), l["dep"], l["arr"],
                     l.get("takeoff_utc", ""), int(bool(l.get("transit"))), l.get("status", "pending"), l.get("kind", ""),
                     json.dumps(l["track"]) if l.get("track") else None, json.dumps(l.get("meta") or {}),
                     None, l.get("created", now), now))
                ids.append(lid)
        return ids

    def update(self, leg_id: str, **fields) -> None:
        if not fields:
            return
        sets, vals = [], []
        for k, v in fields.items():
            if k not in FIELDS or k in ("id", "created"):
                raise KeyError(k)
            if k in ("track", "meta", "candidates") and v is not None and not isinstance(v, str):
                v = json.dumps(v)
            if k == "transit":
                v = int(bool(v))
            sets.append(f"{k}=?")
            vals.append(v)
        sets.append("updated=?")
        vals.append(time.time())
        with self._lock, self._con:
            self._con.execute(f"UPDATE legs SET {', '.join(sets)} WHERE id=?", (*vals, leg_id))

    def delete(self, leg_id: str) -> None:
        with self._lock, self._con:
            self._con.execute("DELETE FROM legs WHERE id=?", (leg_id,))

    def mark_scanned(self, day: str, nbytes: int) -> None:
        with self._lock, self._con:
            self._con.execute("INSERT OR REPLACE INTO scanned_days VALUES (?,?,?)", (day, time.time(), nbytes))
