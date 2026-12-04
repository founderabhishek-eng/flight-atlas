"""Small spherical-geometry helpers. Points are (lon, lat) in degrees."""
from __future__ import annotations

import math
from typing import Iterable, Sequence

R_KM = 6371.0088
Point = Sequence[float]


def haversine(a: Point, b: Point) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    s = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * R_KM * math.asin(min(1.0, math.sqrt(s)))


def interpolate(a: Point, b: Point, f: float) -> tuple[float, float]:
    """Point at fraction f along the great circle from a to b."""
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    d = haversine(a, b) / R_KM
    if d < 1e-9:
        return (a[0], a[1])
    A = math.sin((1 - f) * d) / math.sin(d)
    B = math.sin(f * d) / math.sin(d)
    x = A * math.cos(lat1) * math.cos(lon1) + B * math.cos(lat2) * math.cos(lon2)
    y = A * math.cos(lat1) * math.sin(lon1) + B * math.cos(lat2) * math.sin(lon2)
    z = A * math.sin(lat1) + B * math.sin(lat2)
    return (math.degrees(math.atan2(y, x)), math.degrees(math.atan2(z, math.hypot(x, y))))


def great_circle(a: Point, b: Point, step_km: float = 25.0) -> list[tuple[float, float]]:
    n = max(1, math.ceil(haversine(a, b) / step_km))
    return [interpolate(a, b, i / n) for i in range(n + 1)]


def path_length(pts: Sequence[Point]) -> float:
    return sum(haversine(pts[i - 1], pts[i]) for i in range(1, len(pts)))


def thin(pts: Iterable[Point], min_km: float = 4.0, max_points: int = 2000) -> list[list[float]]:
    """Drop points closer than min_km to the previous kept point; cap the count."""
    pts_list = list(pts)
    out: list[list[float]] = []
    last = None
    for p in pts_list:
        q = [round(float(p[0]), 4), round(float(p[1]), 4)]
        if last is None or haversine(last, q) >= min_km:
            out.append(q)
            last = q
    if pts_list and out and out[-1] != [round(float(pts_list[-1][0]), 4), round(float(pts_list[-1][1]), 4)]:
        out.append([round(float(pts_list[-1][0]), 4), round(float(pts_list[-1][1]), 4)])
    if len(out) > max_points:
        k = math.ceil(len(out) / max_points)
        out = [p for i, p in enumerate(out) if i % k == 0 or i == len(out) - 1]
    return out


def fill_gaps(pts: Sequence[Point], max_gap_km: float = 60.0) -> list[list[float]]:
    """Insert great-circle points wherever two consecutive points are far apart
    (receiver coverage gaps, e.g. over oceans)."""
    out: list[list[float]] = []
    for i, p in enumerate(pts):
        if i and haversine(pts[i - 1], p) > max_gap_km:
            out.extend([list(q) for q in great_circle(pts[i - 1], p, max_gap_km / 2)[1:-1]])
        out.append([p[0], p[1]])
    return out


def unwrap(lons: Sequence[float]) -> list[float]:
    """Make a longitude sequence continuous (no ±180 jumps)."""
    out = [lons[0]]
    for x in lons[1:]:
        dx = x - out[-1]
        dx = (dx + 180) % 360 - 180
        out.append(out[-1] + dx)
    return out
