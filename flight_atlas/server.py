"""HTTP API + the globe page."""
from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import __version__
from .airspace import reload_closures
from .db import Store
from .geo import thin
from .refdata import airport
from .resolver import Resolver

STATIC = Path(__file__).parent / "static"
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class LegIn(BaseModel):
    date: str = ""
    fn: str = Field("", max_length=10)
    dep: str
    arr: str
    takeoff_utc: str = ""
    transit: bool = False

    @field_validator("date")
    @classmethod
    def _date(cls, v):
        if v and not DATE.match(v):
            raise ValueError("date must be YYYY-MM-DD")
        return v

    @field_validator("fn")
    @classmethod
    def _fn(cls, v):
        return re.sub(r"\s+", "", v.upper())

    @field_validator("dep", "arr")
    @classmethod
    def _ap(cls, v):
        a = airport(v)
        if not a:
            raise ValueError(f"unknown airport {v!r}")
        return a.icao


class TripIn(BaseModel):
    legs: list[LegIn] = Field(min_length=1, max_length=20)


class LegPatch(BaseModel):
    date: str | None = None
    fn: str | None = None
    dep: str | None = None
    arr: str | None = None
    takeoff_utc: str | None = None
    transit: bool | None = None


class TrackIn(BaseModel):
    points: list[list[float]] = Field(min_length=2, max_length=50000)
    source: str = Field("uploaded file", max_length=60)


class ChooseIn(BaseModel):
    index: int


class ResolveIn(BaseModel):
    ids: list[str] | None = None
    force: bool = False


def create_app(db_path: str | os.PathLike | None = None, cache_dir: str | os.PathLike | None = None,
               start_resolver: bool = True) -> FastAPI:
    data_dir = Path(os.environ.get("FLIGHT_ATLAS_DATA", "data"))
    store = Store(Path(db_path or os.environ.get("FLIGHT_ATLAS_DB", data_dir / "flight-atlas.db")))
    resolver = Resolver(store, Path(cache_dir or os.environ.get("FLIGHT_ATLAS_CACHE", data_dir / "cache")),
                        keep_archives=os.environ.get("FLIGHT_ATLAS_KEEP_ARCHIVES") == "1",
                        use_adsblol=os.environ.get("FLIGHT_ATLAS_ADSBLOL", "1") != "0")
    token = os.environ.get("FLIGHT_ATLAS_TOKEN", "")
    app = FastAPI(title="Flight Atlas", version=__version__)
    app.state.store, app.state.resolver = store, resolver

    def auth(request: Request):
        if token and request.headers.get("x-token") != token:
            raise HTTPException(401, "token required")

    api = Depends(auth)

    @app.get("/api/config")
    def config():
        return {"version": __version__, "providers": resolver.providers(), "token_required": bool(token)}

    @app.get("/api/legs", dependencies=[api])
    def legs():
        return store.legs()

    @app.post("/api/trips", dependencies=[api])
    def add_trip(t: TripIn):
        ids = store.add_trip([l.model_dump() for l in t.legs])
        resolver.enqueue(ids)
        return {"ids": ids}

    @app.patch("/api/legs/{leg_id}", dependencies=[api])
    def patch_leg(leg_id: str, p: LegPatch):
        if not store.leg(leg_id):
            raise HTTPException(404)
        fields = {k: v for k, v in p.model_dump().items() if v is not None}
        if "dep" in fields or "arr" in fields:
            for k in ("dep", "arr"):
                if k in fields:
                    a = airport(fields[k])
                    if not a:
                        raise HTTPException(422, f"unknown airport {fields[k]}")
                    fields[k] = a.icao
        if "date" in fields and fields["date"] and not DATE.match(fields["date"]):
            raise HTTPException(422, "date must be YYYY-MM-DD")
        reroute = any(k in fields for k in ("date", "fn", "dep", "arr", "takeoff_utc"))
        if reroute:
            fields.update(status="pending", kind="", track=None, candidates=None, meta={})
        store.update(leg_id, **fields)
        if reroute:
            resolver.enqueue([leg_id], force=True)
        return store.leg(leg_id)

    @app.delete("/api/legs/{leg_id}", dependencies=[api])
    def delete_leg(leg_id: str):
        store.delete(leg_id)
        return {"ok": True}

    @app.post("/api/legs/{leg_id}/choose", dependencies=[api])
    def choose(leg_id: str, c: ChooseIn):
        if not resolver.choose_candidate(leg_id, c.index):
            raise HTTPException(404)
        return store.leg(leg_id)

    @app.post("/api/legs/{leg_id}/track", dependencies=[api])
    def upload_track(leg_id: str, t: TrackIn):
        if not store.leg(leg_id):
            raise HTTPException(404)
        pts = [[p[0], p[1]] for p in t.points if len(p) >= 2 and -180 <= p[0] <= 180 and -90 <= p[1] <= 90]
        if len(pts) < 2:
            raise HTTPException(422, "no valid coordinates")
        store.update(leg_id, status="found", kind="manual", track=thin(pts, 3.0, 2500),
                     meta={"source": t.source}, candidates=None)
        return store.leg(leg_id)

    @app.post("/api/resolve", dependencies=[api])
    def resolve(r: ResolveIn):
        ids = r.ids or [l["id"] for l in store.legs(with_track=False) if l["kind"] != "recorded" and l["kind"] != "manual"]
        resolver.enqueue(ids, force=r.force)
        return {"queued": len(ids)}

    @app.get("/api/jobs", dependencies=[api])
    def jobs():
        return resolver.state

    @app.get("/api/export", dependencies=[api])
    def export():
        return JSONResponse({"app": "flight-atlas", "version": 2, "legs": store.legs()},
                            headers={"Content-Disposition": 'attachment; filename="flight-atlas-backup.json"'})

    @app.post("/api/import", dependencies=[api])
    async def import_(request: Request):
        body = await request.json()
        legs = body.get("legs") or []
        if not legs and body.get("flights"):  # backup from the first version
            for f in body["flights"]:
                stops = f.get("stops") or []
                for i in range(len(stops) - 1):
                    legs.append({"trip_id": f.get("id"), "seq": i, "date": f.get("date", ""), "fn": f.get("fn", ""),
                                 "dep": stops[i], "arr": stops[i + 1], "transit": f.get("transit", False) if i == len(stops) - 2 else True})
        clean = []
        for l in legs:
            try:
                li = LegIn(**{k: l.get(k, "") for k in ("date", "fn", "dep", "arr", "takeoff_utc")}, transit=bool(l.get("transit")))
            except Exception:
                continue
            d = li.model_dump()
            for k in ("id", "trip_id", "seq", "status", "kind", "track", "meta"):
                if l.get(k) is not None:
                    d[k] = l[k]
            clean.append(d)
        ids = store.add_trip(clean) if clean else []
        resolver.enqueue([i for i, l in zip(ids, clean) if l.get("kind") not in ("recorded", "manual")])
        return {"imported": len(ids), "skipped": len(legs) - len(ids)}

    @app.post("/api/closures/reload", dependencies=[api])
    def reload():
        reload_closures()
        return {"ok": True}

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/", StaticFiles(directory=STATIC), name="static")
    return app
