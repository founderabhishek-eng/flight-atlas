"""Recorded tracks from the adsb.lol open data archive (ODbL 1.0).

adsb.lol publishes one archive per UTC day on GitHub (2023 onward), with one
gzipped JSON "trace" per aircraft (readsb format). An archive is about
2-3 GB, so we stream it once and match every pending leg of that day in one
pass. Matching uses where the aircraft took off and landed, plus the
callsign when it matches the flight number.
"""
from __future__ import annotations

import gzip
import io
import json
import re
import tarfile
import time
import urllib.request
import zlib
from dataclasses import dataclass, field
from datetime import date as Date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from ..geo import fill_gaps, great_circle, haversine, path_length, thin
from ..refdata import Airport

UA = {"User-Agent": "flight-atlas (+https://github.com/)"}
NEAR_KM = 25.0
AIRLINER = re.compile(rb'"t"\s*:\s*"(A3|A2|A1[0-9]N|A19N|A20N|A21N|B7|B3|B4|B6|BCS|CRJ|E1|E2|E7|E9|E35|AT4|AT7|DH8|MD8|MD9|MD1|C919|AJ27|SU9|F70|F100|RJ|A148|IL9|T20|DC|L10)')


@dataclass
class LegQuery:
    id: str
    dep: Airport
    arr: Airport
    callsign: str = ""          # e.g. DLH760
    airline_icao: str = ""      # e.g. DLH
    earliest: float = 0.0       # epoch seconds
    latest: float = 0.0


@dataclass
class Match:
    leg_id: str
    score: int
    hex: str
    reg: str
    type: str
    callsigns: list[str]
    t0: float
    t1: float
    points: list[list[float]]
    start_ok: bool
    end_ok: bool
    coverage: float = 1.0
    notes: list[str] = field(default_factory=list)


def utc_days_for(local_date: str, dep: Airport) -> list[str]:
    """UTC archive days to search for a flight departing on `local_date`, most likely first."""
    d = Date.fromisoformat(local_date)
    days = [d]
    if dep.lon > 30:
        days.append(d - timedelta(days=1))
    elif dep.lon < -30:
        days.append(d + timedelta(days=1))
    return [x.isoformat() for x in days]


def search_window(local_date: str) -> tuple[float, float]:
    d = datetime.fromisoformat(local_date).replace(tzinfo=timezone.utc)
    return ((d - timedelta(hours=14)).timestamp(), (d + timedelta(hours=38)).timestamp())


class _Chain(io.RawIOBase):
    """Read several streams back to back (the archive is split in .aa/.ab parts)."""

    def __init__(self, opener: Iterable[Callable[[], io.BufferedIOBase]], progress=None):
        self._openers = iter(opener)
        self._cur = None
        self._n = 0
        self._progress = progress

    def readable(self):
        return True

    def readinto(self, b):
        while True:
            if self._cur is None:
                nxt = next(self._openers, None)
                if nxt is None:
                    return 0
                self._cur = nxt()
            n = self._cur.readinto(b) if hasattr(self._cur, "readinto") else 0
            if n:
                self._n += n
                if self._progress:
                    self._progress(self._n)
                return n
            self._cur.close()
            self._cur = None


class _Tee(io.RawIOBase):
    def __init__(self, src, path: Path):
        self._src, self._f = src, open(path, "wb")

    def readable(self):
        return True

    def readinto(self, b):
        n = self._src.readinto(b)
        if n:
            self._f.write(memoryview(b)[:n])
        return n

    def close(self):
        self._f.close()
        self._src.close()


class AdsbLolArchive:
    def __init__(self, cache_dir: Path, keep_archives: bool = False, timeout: int = 60):
        self.cache = Path(cache_dir) / "adsblol"
        self.cache.mkdir(parents=True, exist_ok=True)
        self.keep = keep_archives
        self.timeout = timeout

    # ---- locating a day's release ----
    def _get(self, url: str):
        return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=self.timeout)

    def release_urls(self, day: str) -> list[str]:
        year = day[:4]
        tag_day = day.replace("-", ".")
        idx = self.cache / f"PREFERRED_RELEASES_{year}.txt"
        fresh = idx.exists() and (time.time() - idx.stat().st_mtime < 86400 or year < str(datetime.now().year))
        if not fresh:
            try:
                with self._get(f"https://raw.githubusercontent.com/adsblol/globe_history_{year}/main/PREFERRED_RELEASES.txt") as r:
                    idx.write_bytes(r.read())
            except Exception:
                pass
        if idx.exists():
            for line in idx.read_text().splitlines():
                if f"/v{tag_day}-" in line:
                    return [u.strip() for u in line.split(",") if u.strip()]
        # Fallback: ask the GitHub API for the release assets.
        for inst in ("prod-0", "staging-0", "prod-1"):
            tag = f"v{tag_day}-planes-readsb-{inst}"
            try:
                with self._get(f"https://api.github.com/repos/adsblol/globe_history_{year}/releases/tags/{tag}") as r:
                    assets = json.load(r)["assets"]
                urls = sorted(a["browser_download_url"] for a in assets if ".tar" in a["name"])
                if urls:
                    return urls
            except Exception:
                continue
        return []

    def available(self, day: str) -> bool:
        return day >= "2023-03-01" and bool(self.release_urls(day))

    # ---- scanning ----
    def _open_stream(self, urls: list[str], progress):
        def opener(u):
            name = u.rsplit("/", 1)[-1]
            local = self.cache / name
            if local.exists():
                return lambda: open(local, "rb")
            if self.keep:
                return lambda: _Tee(self._get(u), local)
            return lambda: self._get(u)

        return io.BufferedReader(_Chain([opener(u) for u in urls], progress), buffer_size=1 << 20)

    def scan_day(self, day: str, legs: list[LegQuery], progress=None, follow_hex: dict[str, str] | None = None) -> dict[str, list[Match]]:
        """Stream one day's archive and return candidate matches per leg id, best first.
        follow_hex maps leg id -> aircraft hex whose first segment of the day
        continues an overnight flight found the day before."""
        urls = self.release_urls(day)
        if not urls:
            raise LookupError(f"adsb.lol has no archive for {day}")
        best: dict[str, list[Match]] = {}
        follow_hex = follow_hex or {}
        want_hex = {h: lid for lid, h in follow_hex.items()}
        stream = self._open_stream(urls, progress)
        try:
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                for m in tar:
                    if not m.isfile() or "trace_full_" not in m.name:
                        continue
                    hexid = m.name.rsplit("trace_full_", 1)[-1].split(".")[0]
                    raw = tar.extractfile(m).read()
                    if hexid not in want_hex:
                        head = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, 700)
                        if b'"t"' in head and not AIRLINER.search(head):
                            continue
                    try:
                        doc = json.loads(gzip.decompress(raw))
                    except Exception:
                        continue
                    segs = segments(doc)
                    if hexid in want_hex and segs:
                        lid = want_hex[hexid]
                        s = segs[0]
                        best.setdefault(lid, []).append(Match(lid, 99, hexid, doc.get("r", ""), doc.get("t", ""), s["callsigns"], s["t0"], s["t1"], s["pts"], False, True))
                    for s in segs:
                        for q in legs:
                            mt = _score(q, s, doc, hexid)
                            if mt:
                                best.setdefault(q.id, []).append(mt)
        finally:
            stream.close()
        for lid in best:
            best[lid].sort(key=lambda m: (-m.score, m.t0))
            best[lid] = best[lid][:12]
        return best


def choose(cands: list[Match], dep_time: float | None = None) -> tuple[Match | None, list[Match]]:
    """Pick the match for a leg. Returns (match, remaining candidates when ambiguous)."""
    if not cands:
        return None, []
    top = cands[0]
    if dep_time:
        near = sorted(cands, key=lambda c: abs(c.t0 - dep_time))
        if abs(near[0].t0 - dep_time) < 5400:
            return near[0], []
    full = [c for c in cands if c.score == top.score]
    if len(full) == 1:
        return top, []
    return None, full


def _low(alt) -> bool:
    return alt == "ground" or (isinstance(alt, (int, float)) and alt < 12000)


def segments(doc: dict) -> list[dict]:
    """Split an aircraft's daily trace into flights (legs)."""
    ts = float(doc.get("timestamp", 0))
    trace = doc.get("trace") or []
    segs, cur = [], None
    prev = None
    for p in trace:
        if len(p) < 4 or p[1] is None or p[2] is None:
            continue
        t, lat, lon, alt = ts + p[0], p[1], p[2], p[3]
        flags = p[6] if len(p) > 6 and isinstance(p[6], int) else 0
        det = p[8] if len(p) > 8 and isinstance(p[8], dict) else None
        cs = (det.get("flight") or "").strip() if det else ""
        new = cur is None or (flags & 2) or (prev and t - prev[0] > 1800 and (_low(prev[3]) or _low(alt))) \
            or (prev and t - prev[0] > 4 * 3600) \
            or (alt != "ground" and cur.get("landed")) \
            or (cs and cur.get("cs") and cs != cur["cs"])
        if new:
            cur = {"pts": [], "alts": [], "t0": t, "t1": t, "callsigns": set(), "cs": "", "landed": False}
            segs.append(cur)
        if alt == "ground" and any(a != "ground" for a in cur["alts"][-30:]):
            cur["landed"] = True
        if cs:
            cur["cs"] = cs
        cur["pts"].append([lon, lat])
        cur["alts"].append(alt)
        cur["t1"] = t
        if cs:
            cur["callsigns"].add(cs)
        prev = (t, lat, lon, alt)
    out = []
    for s in segs:
        air = [i for i, a in enumerate(s["alts"]) if a != "ground"]
        if len(air) < 5:
            continue
        i0, i1 = max(0, air[0] - 1), min(len(s["pts"]) - 1, air[-1] + 1)
        pts = s["pts"][i0:i1 + 1]
        if path_length(pts[:: max(1, len(pts) // 200)]) < 50:
            continue
        out.append({"pts": pts, "t0": s["t0"], "t1": s["t1"], "callsigns": sorted(s["callsigns"]),
                    "start_low": _low(s["alts"][i0]), "end_low": _low(s["alts"][i1])})
    return out


def _score(q: LegQuery, s: dict, doc: dict, hexid: str) -> Match | None:
    if q.earliest and not (q.earliest <= s["t0"] <= q.latest):
        return None
    start_ok = s["start_low"] and haversine(s["pts"][0], q.dep.ll) < NEAR_KM
    end_ok = s["end_low"] and haversine(s["pts"][-1], q.arr.ll) < NEAR_KM
    if not (start_ok or end_ok):
        return None
    cs = s["callsigns"]
    exact = bool(q.callsign) and q.callsign in cs
    same_airline = bool(q.airline_icao) and any(c.startswith(q.airline_icao) for c in cs)
    if q.callsign and not exact and any(re.fullmatch(re.escape(q.airline_icao) + r"\d{1,4}", c) for c in cs):
        return None  # same airline, but a different (numeric) flight number
    ok = (start_ok and end_ok and (same_airline or exact or not q.airline_icao or not cs)) or (exact and (start_ok or end_ok))
    if not ok:
        return None
    score = 5 * exact + 2 * same_airline + 3 * start_ok + 3 * end_ok
    return Match(q.id, score, hexid, doc.get("r", ""), doc.get("t", ""), cs, s["t0"], s["t1"], s["pts"], start_ok, end_ok)


def build_track(m: Match, dep: Airport, arr: Airport) -> tuple[list[list[float]], dict]:
    """Recorded points, with coverage gaps filled along the great circle and
    the ends joined to the airports when the receivers missed them."""
    pts = [list(p) for p in m.points]
    notes = []
    if not m.start_ok:
        pts = [list(p) for p in great_circle(dep.ll, pts[0], 30)][:-1] + pts
        notes.append("departure not recorded")
    if not m.end_ok:
        pts = pts + [list(p) for p in great_circle(pts[-1], arr.ll, 30)][1:]
        notes.append("arrival not recorded")
    recorded = path_length(m.points)
    filled = fill_gaps(pts, 60.0)
    total = path_length(filled) or 1.0
    gaps = sum(haversine(m.points[i - 1], m.points[i]) for i in range(1, len(m.points))
               if haversine(m.points[i - 1], m.points[i]) > 60.0)
    coverage = max(0.0, min(1.0, (recorded - gaps) / total))
    meta = {"source": "adsb.lol", "hex": m.hex, "registration": m.reg, "aircraft": m.type, "callsigns": m.callsigns,
            "takeoff": m.t0, "landing": m.t1, "coverage": round(coverage, 3), "notes": notes, "license": "ODbL 1.0"}
    return thin(filled, 3.0, 2500), meta
