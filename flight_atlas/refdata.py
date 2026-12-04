"""Reference data shipped with the app: airports, airlines, country borders."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from shapely import affinity
from shapely.geometry import MultiPolygon, Polygon, box
from shapely.ops import unary_union

from .geo import haversine, unwrap

DATA = Path(__file__).parent / "static" / "data"


@dataclass(frozen=True)
class Airport:
    icao: str
    iata: str
    name: str
    city: str
    cc: str
    lat: float
    lon: float

    @property
    def ll(self) -> tuple[float, float]:
        return (self.lon, self.lat)


@lru_cache(maxsize=1)
def airports() -> dict[str, Airport]:
    rows = json.loads((DATA / "airports.json").read_text(encoding="utf-8"))
    return {r[0]: Airport(r[0], r[1], r[2], r[3], r[4], r[5], r[6]) for r in rows}


@lru_cache(maxsize=1)
def airports_by_iata() -> dict[str, Airport]:
    out: dict[str, Airport] = {}
    for a in airports().values():
        if a.iata and a.iata not in out:
            out[a.iata] = a
    return out


def airport(code: str) -> Airport | None:
    code = (code or "").strip().upper()
    return airports().get(code) or airports_by_iata().get(code)


@lru_cache(maxsize=1)
def _airport_grid() -> dict[tuple[int, int], list[Airport]]:
    grid: dict[tuple[int, int], list[Airport]] = {}
    for a in airports().values():
        grid.setdefault((int(a.lat // 1), int(a.lon // 1)), []).append(a)
    return grid


def nearest_airport(lon: float, lat: float, max_km: float = 15.0) -> tuple[Airport | None, float]:
    best, best_d = None, max_km
    g = _airport_grid()
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            for a in g.get((int(lat // 1) + dy, int(((lon // 1) + dx + 180) % 360 - 180)), []):
                d = haversine((lon, lat), a.ll)
                if d < best_d:
                    best, best_d = a, d
    return best, best_d


@lru_cache(maxsize=1)
def airlines() -> dict[str, list[str]]:
    """code (IATA or ICAO) -> [name, icao]"""
    return json.loads((DATA / "airlines.json").read_text(encoding="utf-8"))


def callsign_for(flight_number: str) -> str:
    """'LH760' -> 'DLH760'. Returns '' when the airline's ICAO code is unknown."""
    fn = (flight_number or "").upper().replace(" ", "")
    for n in (3, 2):
        code, num = fn[:n], fn[n:]
        if num.isdigit() and code:
            if n == 3 and code.isalpha() and code in airlines():
                return code + str(int(num))
            if n == 2:
                icao = (airlines().get(code) or ["", ""])[1]
                return icao + str(int(num)) if icao else ""
    return ""


def airline_icao(flight_number: str) -> str:
    cs = callsign_for(flight_number)
    return cs[:3] if cs else ""


# ---------- countries (TopoJSON -> shapely) ----------

def _decode_topology(topo: dict) -> dict[str, list]:
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]
    arcs = []
    for arc in topo["arcs"]:
        x = y = 0
        pts = []
        for dx, dy in arc:
            x += dx
            y += dy
            pts.append((x * sx + tx, y * sy + ty))
        arcs.append(pts)

    def ring(idx: list[int]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for i in idx:
            pts = arcs[i] if i >= 0 else arcs[~i][::-1]
            out.extend(pts if not out else pts[1:])
        return out

    shapes: dict[str, list] = {}
    for g in topo["objects"]["countries"]["geometries"]:
        cc = g["properties"]["c"]
        polys = [g["arcs"]] if g["type"] == "Polygon" else g.get("arcs", []) if g["type"] == "MultiPolygon" else []
        for poly in polys:
            shapes.setdefault(cc, []).append([ring(r) for r in poly])
    return shapes


WORLD = box(-180, -90, 180, 90)


def _to_shapely(rings: list[list[tuple[float, float]]]):
    outer = rings[0]
    lons = unwrap([p[0] for p in outer])
    if abs(lons[-1] - lons[0]) > 1:  # encloses a pole (Antarctica): not needed for routing
        return None
    shell = list(zip(lons, [p[1] for p in outer]))
    holes = []
    cx = (min(lons) + max(lons)) / 2
    for h in rings[1:]:
        hl = unwrap([p[0] for p in h])
        k = round((cx - hl[0]) / 360)
        holes.append([(x + 360 * k, p[1]) for x, p in zip(hl, h)])
    poly = Polygon(shell, holes).buffer(0)
    minx, _, maxx, _ = poly.bounds
    if minx >= -180 and maxx <= 180:
        return poly
    parts = [poly.intersection(WORLD)]
    parts.append(affinity.translate(poly.intersection(box(180, -90, 540, 90)), xoff=-360))
    parts.append(affinity.translate(poly.intersection(box(-540, -90, -180, 90)), xoff=360))
    return unary_union([p for p in parts if not p.is_empty])


@lru_cache(maxsize=1)
def countries() -> dict[str, MultiPolygon | Polygon]:
    topo = json.loads((DATA / "countries.json").read_text(encoding="utf-8"))
    out = {}
    for cc, polys in _decode_topology(topo).items():
        geoms = [g for g in (_to_shapely(p) for p in polys) if g is not None and not g.is_empty]
        if geoms:
            out[cc] = unary_union(geoms)
    return out


@lru_cache(maxsize=1)
def country_names() -> dict[str, str]:
    return json.loads((DATA / "country-names.json").read_text(encoding="utf-8"))
