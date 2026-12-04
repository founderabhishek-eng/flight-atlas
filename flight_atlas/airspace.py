"""Estimated routes that respect airspace closures.

Only used when no recorded track exists. The route is the shortest path over
the globe that stays out of every airspace closed to that airline on that
date (see closures.json). It is still an estimate: real flights also follow
airways, winds and ATC instructions.
"""
from __future__ import annotations

import heapq
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep

from .geo import great_circle, haversine
from .refdata import countries

CLOSURES = Path(__file__).parent / "closures.json"
MARGIN_DEG = 0.35       # keep this far from a closed border (≈ 35 km)
SIMPLIFY_DEG = 0.25


@lru_cache(maxsize=1)
def _closures() -> dict:
    return json.loads(CLOSURES.read_text(encoding="utf-8"))


def reload_closures() -> None:
    _closures.cache_clear()
    _obstacle.cache_clear()


def active_rules(date: str, airline_codes: set[str], skip_countries: set[str] = frozenset()) -> list[dict]:
    """Rules in force on `date` (YYYY-MM-DD) for an airline identified by its IATA/ICAO codes."""
    data = _closures()
    groups = data.get("groups", {})
    out = []
    for r in data["rules"]:
        if not date or date < r["from"] or (r.get("to") and date > r["to"]):
            continue
        carriers = r.get("carriers", "all")
        if carriers != "all":
            codes: set[str] = set()
            for c in carriers:
                codes |= set(groups.get(c, [c]))
            if not airline_codes & codes:
                continue
        if set(r["countries"]) <= skip_countries:
            continue
        out.append(r)
    return out


@lru_cache(maxsize=64)
def _obstacle(cc: str):
    """Buffered, simplified polygon parts for one country."""
    g = countries().get(cc)
    if g is None:
        return []
    g = g.simplify(SIMPLIFY_DEG).buffer(MARGIN_DEG, join_style=2).simplify(0.1)
    parts = list(g.geoms) if isinstance(g, MultiPolygon) else [g]
    return [p for p in parts if p.area > 0.15]


@dataclass
class _Obs:
    poly: Polygon
    inner: object  # prepared, slightly shrunk polygon used for crossing tests
    nodes: list[tuple[float, float]]


def _convex_vertices(poly: Polygon) -> list[tuple[float, float]]:
    ring = list(poly.exterior.coords)[:-1]
    if len(ring) < 4:
        return ring
    ccw = poly.exterior.is_ccw
    out = []
    n = len(ring)
    for i in range(n):
        (x0, y0), (x1, y1), (x2, y2) = ring[i - 1], ring[i], ring[(i + 1) % n]
        cross = (x1 - x0) * (y2 - y1) - (y1 - y0) * (x2 - x1)
        if (cross > 0) == ccw or cross == 0:
            out.append((x1, y1))
    return out


def _pieces(pts: list[tuple[float, float]]) -> list[list[tuple[float, float]]]:
    """Split a lon/lat polyline where it crosses the antimeridian."""
    out, cur = [], [pts[0]]
    for p in pts[1:]:
        if abs(p[0] - cur[-1][0]) > 180:
            out.append(cur)
            cur = [p]
        else:
            cur.append(p)
    out.append(cur)
    return [c for c in out if len(c) > 1]


def _blocked(a, b, obstacles: list[_Obs]) -> list[_Obs]:
    pts = great_circle(a, b, 40.0)
    hits = []
    for piece in _pieces(pts):
        line = LineString(piece)
        for o in obstacles:
            if o not in hits and o.inner.intersects(line):
                hits.append(o)
    return hits


def estimate_route(a: tuple[float, float], b: tuple[float, float], rules: list[dict]) -> tuple[list[list[float]], list[str]]:
    """Shortest path from a to b avoiding the closed countries in `rules`.
    Returns (points, ids of rules that changed the route)."""
    direct = [list(p) for p in great_circle(a, b, 25.0)]
    if not rules:
        return direct, []
    by_cc: dict[str, list[str]] = {}
    for r in rules:
        for cc in r["countries"]:
            by_cc.setdefault(cc, []).append(r["id"])
    all_obs: list[tuple[str, _Obs]] = []
    for cc in by_cc:
        for p in _obstacle(cc):
            if p.contains(_pt(a)) or p.contains(_pt(b)):
                continue  # can't avoid the country you depart from or land in
            all_obs.append((cc, _Obs(p, prep(p.buffer(-0.02)), _convex_vertices(p))))
    if not all_obs:
        return direct, []
    obs_list = [o for _, o in all_obs]
    active = _blocked(a, b, obs_list)
    if not active:
        return direct, []
    for _ in range(6):
        path = _shortest(a, b, active)
        if path is None:
            return direct, []
        newly = []
        for i in range(1, len(path)):
            for o in _blocked(path[i - 1], path[i], obs_list):
                if o not in active and o not in newly:
                    newly.append(o)
        if not newly:
            break
        active += newly
    pts: list[list[float]] = []
    for i in range(1, len(path)):
        seg = great_circle(path[i - 1], path[i], 25.0)
        pts.extend([list(p) for p in (seg if i == 1 else seg[1:])])
    used = sorted({rid for cc, o in all_obs if o in active for rid in by_cc[cc]})
    return pts, used


def _pt(p):
    from shapely.geometry import Point
    return Point(p[0], p[1])


def _shortest(a, b, obstacles: list[_Obs]):
    nodes = [tuple(a), tuple(b)] + [v for o in obstacles for v in o.nodes]
    nodes = list(dict.fromkeys(nodes))
    goal = 1
    dist = {0: 0.0}
    prev: dict[int, int] = {}
    heap = [(haversine(nodes[0], nodes[goal]), 0.0, 0)]
    seen = set()
    vis_cache: dict[tuple[int, int], bool] = {}

    def visible(i, j):
        k = (min(i, j), max(i, j))
        if k not in vis_cache:
            vis_cache[k] = not _blocked(nodes[i], nodes[j], obstacles)
        return vis_cache[k]

    while heap:
        _, d, u = heapq.heappop(heap)
        if u in seen:
            continue
        seen.add(u)
        if u == goal:
            out = [nodes[goal]]
            while u in prev:
                u = prev[u]
                out.append(nodes[u])
            return out[::-1]
        for v in range(len(nodes)):
            if v in seen or v == u:
                continue
            nd = d + haversine(nodes[u], nodes[v])
            if nd >= dist.get(v, float("inf")):
                continue
            if not visible(u, v):
                continue
            dist[v] = nd
            prev[v] = u
            heapq.heappush(heap, (nd + haversine(nodes[v], nodes[goal]), nd, v))
    return None
