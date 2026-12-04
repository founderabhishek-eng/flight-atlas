"""Turns logged legs into tracks: an airspace-aware estimate right away, then a
recorded track from the free archives when one exists."""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path

from .airspace import active_rules, estimate_route
from .db import Store
from .geo import haversine, path_length, thin
from .providers.adsblol import AdsbLolArchive, LegQuery, build_track, choose, search_window, utc_days_for
from .providers.opensky import OpenSkyRest, OpenSkyTrino
from .refdata import airline_icao, airport, callsign_for

log = logging.getLogger("flight_atlas")
ADSBLOL_START = "2023-03-01"


def _codes(fn: str) -> set[str]:
    """Airline codes (IATA and ICAO) implied by a flight number like LH760 or DLH760."""
    import re
    m = re.match(r"^([A-Z0-9]{2}|[A-Z]{3})(\d{1,4})[A-Z]?$", (fn or "").upper().replace(" ", ""))
    out = {m.group(1)} if m else set()
    icao = airline_icao(fn)
    if icao:
        out.add(icao)
    return out


def _parse_utc(s: str) -> float | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


class Resolver:
    def __init__(self, store: Store, cache_dir: Path, keep_archives: bool = False, use_adsblol: bool = True):
        self.store = store
        self.adsb = AdsbLolArchive(cache_dir, keep_archives=keep_archives)
        self.use_adsblol = use_adsblol
        self.rest = OpenSkyRest()
        self.trino = OpenSkyTrino()
        self.state = {"running": False, "phase": "idle", "detail": "", "bytes": 0, "queued": 0, "started": None, "error": ""}
        self._queue: set[str] = set()
        self._force: set[str] = set()
        self._cv = threading.Condition()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="resolver")
        self._thread.start()

    def providers(self) -> dict:
        return {"adsblol": self.use_adsblol, "opensky_rest": self.rest.configured, "opensky_trino": self.trino.configured}

    # ---- queue ----
    def enqueue(self, ids: list[str], force: bool = False) -> None:
        with self._cv:
            self._queue.update(ids)
            if force:
                self._force.update(ids)
            self.state["queued"] = len(self._queue)
            self._cv.notify()

    def _loop(self):
        while True:
            with self._cv:
                while not self._queue:
                    self._cv.wait()
                ids, force = list(self._queue), set(self._force)
                self._queue.clear()
                self._force.clear()
                self.state.update(running=True, queued=0, started=time.time(), error="")
            try:
                self.resolve(ids, force)
            except Exception as e:  # keep the worker alive
                log.exception("resolver failed")
                self.state["error"] = str(e)
            finally:
                self.state.update(running=False, phase="idle", detail="", bytes=0)

    # ---- work ----
    def estimate(self, leg: dict) -> None:
        dep, arr = airport(leg["dep"]), airport(leg["arr"])
        if not dep or not arr:
            self.store.update(leg["id"], status="error", meta={"error": "Unknown airport"})
            return
        rules = active_rules(leg["date"], _codes(leg["fn"]), {dep.cc, arr.cc})
        pts, used = estimate_route(dep.ll, arr.ll, rules)
        by_id = {r["id"]: r for r in rules}
        meta = {"source": "estimate", "avoided": [{"id": i, "name": by_id[i]["name"], "from": by_id[i]["from"], "to": by_id[i].get("to")} for i in used]}
        self.store.update(leg["id"], status="estimated", kind="estimate", track=thin(pts, 10.0), meta=meta, candidates=None)

    def resolve(self, ids: list[str], force: set[str] | None = None) -> None:
        force = force or set()
        legs = [l for l in (self.store.leg(i) for i in ids) if l]
        todo = []
        for l in legs:
            if l["kind"] in ("recorded", "manual") and l["id"] not in force:
                continue
            self.state.update(phase="estimating", detail=f"{l['dep']} → {l['arr']}")
            self.estimate(l)
            if l["date"]:
                todo.append(self.store.leg(l["id"]))
        if not todo:
            return
        # 1) OpenSky REST (recent flights)
        rest_left = []
        for l in todo:
            if self.rest.covers(l["date"]):
                self.state.update(phase="opensky", detail=f"{l['fn'] or ''} {l['dep']} → {l['arr']}")
                try:
                    if self._try_rest(l):
                        continue
                except Exception as e:
                    log.warning("OpenSky REST failed: %s", e)
            rest_left.append(l)
        # 2) OpenSky Trino (2016+), if enabled
        trino_left = []
        for l in rest_left:
            if self.trino.configured and l["date"] >= "2016-01-01" and l["date"] < ADSBLOL_START:
                self.state.update(phase="opensky", detail=f"{l['fn'] or ''} {l['dep']} → {l['arr']}")
                try:
                    if self._try_trino(l):
                        continue
                except Exception as e:
                    log.warning("OpenSky Trino failed: %s", e)
            trino_left.append(l)
        # 3) adsb.lol daily archives, one pass per UTC day
        if self.use_adsblol:
            self._adsblol(trino_left)
        for l in trino_left:
            cur = self.store.leg(l["id"])
            if cur and cur["kind"] == "estimate" and cur["status"] == "estimated":
                meta = cur["meta"]
                meta["searched"] = self._searched(l)
                self.store.update(l["id"], meta=meta)

    def _searched(self, l) -> list[str]:
        s = []
        if self.rest.covers(l["date"]):
            s.append("OpenSky")
        if self.trino.configured and "2016-01-01" <= l["date"] < ADSBLOL_START:
            s.append("OpenSky archive")
        if self.use_adsblol and l["date"] >= ADSBLOL_START:
            s.append("adsb.lol")
        return s

    def _save(self, l, pts, meta, status="found", kind="recorded"):
        dep, arr = airport(l["dep"]), airport(l["arr"])
        meta.setdefault("source", "recorded")
        meta["distance_km"] = round(path_length(pts))
        self.store.update(l["id"], status=status, kind=kind, track=thin(pts, 3.0, 2500), meta=meta, candidates=None)

    def _try_rest(self, l) -> bool:
        dep, arr = airport(l["dep"]), airport(l["arr"])
        cands = self.rest.find(dep, arr, l["date"], callsign_for(l["fn"]))
        if not cands:
            return False
        pick = cands[0] if (cands[0]["exact"] or len(cands) == 1) else None
        if not pick:
            return False
        pts = self.rest.track(pick["icao24"], int(pick["firstSeen"]) + 600)
        if len(pts) < 5:
            return False
        from .providers.adsblol import Match
        m = Match(l["id"], 0, pick["icao24"], "", "", [pick["callsign"]], pick["firstSeen"], pick["lastSeen"], pts,
                  haversine(pts[0], dep.ll) < 25, haversine(pts[-1], arr.ll) < 25)
        track, meta = build_track(m, dep, arr)
        meta.update(source="OpenSky", license="OpenSky terms of use")
        self._save(l, track, meta)
        return True

    def _try_trino(self, l) -> bool:
        dep, arr = airport(l["dep"]), airport(l["arr"])
        res = self.trino.find_track(dep, arr, l["date"], callsign_for(l["fn"]))
        if not res:
            return False
        pts, meta = res
        from .providers.adsblol import Match
        m = Match(l["id"], 0, meta["hex"], "", "", meta["callsigns"], 0, 0, pts,
                  haversine(pts[0], dep.ll) < 25, haversine(pts[-1], arr.ll) < 25)
        track, m2 = build_track(m, dep, arr)
        m2.update(source="OpenSky (archive)", license="OpenSky terms of use")
        self._save(l, track, m2)
        return True

    def _adsblol(self, legs: list[dict]) -> None:
        pending = {l["id"]: l for l in legs if l["date"] >= ADSBLOL_START}
        plan: dict[str, list[str]] = {}
        order: dict[str, list[str]] = {}
        for lid, l in pending.items():
            dep = airport(l["dep"])
            days = utc_days_for(l["date"], dep)
            order[lid] = days
            plan.setdefault(days[0], []).append(lid)
        follow: dict[str, dict[str, str]] = {}
        done: set[str] = set()
        visited: set[str] = set()
        while plan or follow:
            day = sorted(set(plan) | set(follow))[0]
            ids = [i for i in plan.pop(day, []) if i not in done]
            fol = follow.pop(day, {})
            if not ids and not fol:
                continue
            visited.add(day)
            queries = []
            for lid in ids:
                l = pending[lid]
                dep, arr = airport(l["dep"]), airport(l["arr"])
                e, la = search_window(l["date"])
                queries.append(LegQuery(lid, dep, arr, callsign_for(l["fn"]), airline_icao(l["fn"]), e, la))
            for lid in ids:
                self.store.update(lid, status="searching")
            self.state.update(phase="adsb.lol", detail=f"Reading the archive for {day}", bytes=0)
            try:
                if not self.adsb.release_urls(day):
                    raise LookupError("no archive")
                res = self.adsb.scan_day(day, queries, progress=lambda n: self.state.update(bytes=n), follow_hex={k: v for k, v in fol.items()})
                self.store.mark_scanned(day, self.state.get("bytes", 0))
            except Exception as e:
                log.warning("adsb.lol %s: %s", day, e)
                for lid in ids:
                    self.store.update(lid, status="estimated")
                    self._next_day(lid, order, plan, visited, done)
                continue
            # overnight continuations
            for lid, hexid in fol.items():
                cont = res.get(lid)
                prev = self.store.leg(lid)
                if cont and prev and prev["track"]:
                    c = cont[0]
                    dep, arr = airport(prev["dep"]), airport(prev["arr"])
                    pts = prev["track"]
                    from .providers.adsblol import Match
                    m = Match(lid, 0, hexid, prev["meta"].get("registration", ""), prev["meta"].get("aircraft", ""),
                              prev["meta"].get("callsigns", []), prev["meta"].get("takeoff", 0), c.t1, pts + c.points,
                              True, haversine(c.points[-1], arr.ll) < 25)
                    track, meta = build_track(m, dep, arr)
                    self._save(prev, track, meta)
            for lid in ids:
                l = pending[lid]
                cands = res.get(lid, [])
                pick, amb = choose(cands, _parse_utc(l["takeoff_utc"]))
                if pick:
                    dep, arr = airport(l["dep"]), airport(l["arr"])
                    track, meta = build_track(pick, dep, arr)
                    self._save(l, track, meta)
                    done.add(lid)
                    end_of_day = datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() + 86400
                    if not pick.end_ok and end_of_day - pick.t1 < 900:
                        nd = (Date.fromisoformat(day) + timedelta(days=1)).isoformat()
                        follow.setdefault(nd, {})[lid] = pick.hex
                elif amb:
                    stored = [{"hex": c.hex, "registration": c.reg, "aircraft": c.type, "callsigns": c.callsigns,
                               "takeoff": c.t0, "landing": c.t1, "start_ok": c.start_ok, "end_ok": c.end_ok,
                               "points": thin(c.points, 6.0, 900)} for c in amb]
                    meta = self.store.leg(lid)["meta"]
                    self.store.update(lid, status="ambiguous", candidates=stored, meta=meta)
                    done.add(lid)
                else:
                    self.store.update(lid, status="estimated")
                    self._next_day(lid, order, plan, visited, done)

    @staticmethod
    def _next_day(lid, order, plan, visited, done):
        for d in order.get(lid, []):
            if d not in visited:
                plan.setdefault(d, []).append(lid)
                return

    def choose_candidate(self, leg_id: str, index: int) -> bool:
        l = self.store.leg(leg_id)
        cands = self.store.raw_candidates(leg_id)
        if not l or not (0 <= index < len(cands)):
            return False
        c = cands[index]
        from .providers.adsblol import Match
        dep, arr = airport(l["dep"]), airport(l["arr"])
        m = Match(leg_id, 0, c["hex"], c["registration"], c["aircraft"], c["callsigns"], c["takeoff"], c["landing"],
                  c["points"], c["start_ok"], c["end_ok"])
        track, meta = build_track(m, dep, arr)
        self._save(l, track, meta)
        return True
