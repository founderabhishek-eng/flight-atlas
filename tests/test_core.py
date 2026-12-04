import gzip
import io
import json
import tarfile
import time
from pathlib import Path

import pytest
from shapely.geometry import Point

from flight_atlas.airspace import active_rules, estimate_route
from flight_atlas.geo import haversine, path_length, thin
from flight_atlas.providers import adsblol
from flight_atlas.providers.adsblol import AdsbLolArchive, LegQuery, choose, search_window, segments
from flight_atlas.refdata import airport, callsign_for, countries


def test_haversine_fra_del():
    assert 6100 < haversine(airport("FRA").ll, airport("DEL").ll) < 6150


def test_callsign():
    assert callsign_for("LH760") == "DLH760"
    assert callsign_for("DLH 760") == "DLH760"
    assert callsign_for("6E2001") == "IGO2001"


def test_thin_keeps_ends():
    pts = [[0, 0], [0.001, 0], [1, 0], [2, 0]]
    out = thin(pts, 50)
    assert out[0] == [0, 0] and out[-1] == [2, 0]


def _inside(pts, cc):
    g = countries()[cc]
    return any(g.contains(Point(p)) for p in pts)


def test_fra_del_avoids_iran_during_june_2025_closure():
    a, b = airport("FRA"), airport("DEL")
    rules = active_rules("2025-06-20", {"LH", "DLH"}, {a.cc, b.cc})
    assert "ir-iq-2025-06" in {r["id"] for r in rules}
    pts, used = estimate_route(a.ll, b.ll, rules)
    assert not _inside(pts, "IR") and not _inside(pts, "RU") and not _inside(pts, "UA")
    assert "ir-iq-2025-06" in used
    assert path_length(pts) < 7000


def test_rules_follow_airline():
    assert any(r["id"] == "pk-in-2025" for r in active_rules("2025-08-01", {"AI", "AIC"}))
    assert not any(r["id"] == "pk-in-2025" for r in active_rules("2025-08-01", {"LH", "DLH"}))
    assert not active_rules("2010-01-01", {"LH"})


def test_unaffected_route_is_great_circle():
    a, b = airport("LHR"), airport("JFK")
    pts, used = estimate_route(a.ll, b.ll, active_rules("2025-06-20", {"BA", "BAW"}, {a.cc, b.cc}))
    assert used == []
    assert abs(path_length(pts) - haversine(a.ll, b.ll)) < 5


# ---------- adsb.lol ----------

def _trace(hexid, callsign, start, end, t0=36000, n=120, typ="A320"):
    """A synthetic readsb trace flying start -> end."""
    trace = []
    for i in range(n + 1):
        f = i / n
        lon, lat = start[0] + (end[0] - start[0]) * f, start[1] + (end[1] - start[1]) * f
        alt = "ground" if i in (0, n) else (3000 if i in (1, n - 1) else 35000)
        det = {"flight": callsign + " "} if i % 10 == 1 else None
        trace.append([i * 30.0, lat, lon, alt, 450, 90, 0, 0, det, "adsb_icao", None, None, None, None])
    return {"icao": hexid, "r": "D-TEST", "t": typ, "timestamp": t0 + 1750377600.0 - 36000, "trace": trace}


def test_segments_split_on_callsign_change():
    a = _trace("abc", "DLH100", airport("FRA").ll, airport("ZRH").ll)
    b = _trace("abc", "DLH101", airport("ZRH").ll, airport("FRA").ll)
    for p in b["trace"]:
        p[0] += 4000
    a["trace"] += b["trace"]
    segs = segments(a)
    assert len(segs) == 2
    assert segs[0]["callsigns"] == ["DLH100"] and segs[1]["callsigns"] == ["DLH101"]


def _archive(tmp: Path, docs: dict[str, dict]) -> list[str]:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for hexid, doc in docs.items():
            data = gzip.compress(json.dumps(doc).encode())
            info = tarfile.TarInfo(f"./traces/{hexid[-2:]}/trace_full_{hexid}.json")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()
    p1, p2 = tmp / "day.tar.aa", tmp / "day.tar.ab"
    p1.write_bytes(raw[: len(raw) // 2])
    p2.write_bytes(raw[len(raw) // 2:])
    return [p1.as_uri(), p2.as_uri()]


def test_scan_day_matches_by_callsign_and_airports(tmp_path, monkeypatch):
    fra, zrh, muc = airport("FRA"), airport("ZRH"), airport("MUC")
    docs = {
        "aaa111": _trace("aaa111", "DLH1186", fra.ll, zrh.ll),
        "bbb222": _trace("bbb222", "DLH1188", fra.ll, zrh.ll),   # same route, other flight
        "ccc333": _trace("ccc333", "DLH100", fra.ll, muc.ll),
        "ddd444": _trace("ddd444", "N123", fra.ll, zrh.ll, typ="C172"),  # light aircraft, skipped
    }
    urls = _archive(tmp_path, docs)
    monkeypatch.setattr(AdsbLolArchive, "release_urls", lambda self, day: urls)
    arch = AdsbLolArchive(tmp_path / "cache")
    e, l = search_window("2025-06-20")
    res = arch.scan_day("2025-06-20", [LegQuery("x", fra, zrh, "DLH1186", "DLH", e, l),
                                       LegQuery("y", fra, zrh, "", "DLH", e, l)])
    pick, amb = choose(res["x"])
    assert pick and pick.hex == "aaa111"
    pick, amb = choose(res["y"])
    assert pick is None and {c.hex for c in amb} == {"aaa111", "bbb222"}


def test_numeric_callsign_mismatch_is_rejected(tmp_path, monkeypatch):
    fra, zrh = airport("FRA"), airport("ZRH")
    urls = _archive(tmp_path, {"bbb222": _trace("bbb222", "DLH1188", fra.ll, zrh.ll)})
    monkeypatch.setattr(AdsbLolArchive, "release_urls", lambda self, day: urls)
    e, l = search_window("2025-06-20")
    res = AdsbLolArchive(tmp_path / "c").scan_day("2025-06-20", [LegQuery("x", fra, zrh, "DLH1186", "DLH", e, l)])
    assert not res.get("x")


# ---------- API ----------

def test_api_trip_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("FLIGHT_ATLAS_ADSBLOL", "0")
    from fastapi.testclient import TestClient
    from flight_atlas.server import create_app
    c = TestClient(create_app(tmp_path / "t.db", tmp_path / "cache"))
    r = c.post("/api/trips", json={"legs": [{"date": "2025-06-20", "fn": "LH 760", "dep": "FRA", "arr": "DEL"}]})
    assert r.status_code == 200
    assert c.post("/api/trips", json={"legs": [{"dep": "XXX", "arr": "DEL"}]}).status_code == 422
    for _ in range(100):
        j = c.get("/api/jobs").json()
        if not j["running"] and not j["queued"]:
            break
        time.sleep(0.1)
    leg = c.get("/api/legs").json()[0]
    assert leg["fn"] == "LH760" and leg["kind"] == "estimate" and leg["track"]
    assert any(a["id"] == "ir-iq-2025-06" for a in leg["meta"]["avoided"])
    up = c.post(f"/api/legs/{leg['id']}/track", json={"points": [[8.5, 50.0], [77.1, 28.5]], "source": "test"}).json()
    assert up["kind"] == "manual"
    assert c.post("/api/import", json={"flights": [{"id": "abc", "date": "2019-01-01", "fn": "BA117", "stops": ["EGLL", "KJFK"]}]}).json()["imported"] == 1
    assert c.delete(f"/api/legs/{leg['id']}").json()["ok"]
    assert len(c.get("/api/legs").json()) == 1
