"""Recorded tracks from the OpenSky Network (free for research and non-commercial use).

Two ways in:
* REST API (OAuth2 client credentials): flights are listed up to the previous
  day, but full tracks only for the last 30 days.
* Trino historical database (via the optional `pyopensky` package): back to
  about 2016, but your account needs approved historical-data access.

Set OPENSKY_CLIENT_ID and OPENSKY_CLIENT_SECRET for REST, and
FLIGHT_ATLAS_OPENSKY_TRINO=1 (plus pyopensky's own config) for Trino.
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from ..refdata import Airport

TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
API = "https://opensky-network.org/api"


class OpenSkyRest:
    def __init__(self, client_id: str | None = None, client_secret: str | None = None, timeout: int = 60):
        self.client_id = client_id or os.environ.get("OPENSKY_CLIENT_ID", "")
        self.client_secret = client_secret or os.environ.get("OPENSKY_CLIENT_SECRET", "")
        self.timeout = timeout
        self._token, self._exp = "", 0.0

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    def _auth(self) -> str:
        if time.time() < self._exp - 60:
            return self._token
        body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self.client_id,
                                       "client_secret": self.client_secret}).encode()
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=body), timeout=self.timeout) as r:
            j = json.load(r)
        self._token, self._exp = j["access_token"], time.time() + float(j.get("expires_in", 1800))
        return self._token

    def _get(self, path: str, **params):
        url = f"{API}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self._auth()}"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            raise

    def covers(self, local_date: str) -> bool:
        d = datetime.fromisoformat(local_date).replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return self.configured and now - timedelta(days=29) <= d <= now - timedelta(days=1)

    def find(self, dep: Airport, arr: Airport, local_date: str, callsign: str = "") -> list[dict]:
        """Departures from dep that landed at arr in the date window."""
        d = datetime.fromisoformat(local_date).replace(tzinfo=timezone.utc)
        begin, end = int((d - timedelta(hours=14)).timestamp()), int((d + timedelta(hours=34)).timestamp())
        flights = self._get("/flights/departure", airport=dep.icao, begin=begin, end=end) or []
        out = []
        for f in flights:
            if (f.get("estArrivalAirport") or "") != arr.icao:
                continue
            cs = (f.get("callsign") or "").strip()
            out.append({"icao24": f["icao24"], "callsign": cs, "firstSeen": f["firstSeen"], "lastSeen": f["lastSeen"],
                        "exact": bool(callsign) and cs == callsign})
        out.sort(key=lambda x: (not x["exact"], x["firstSeen"]))
        return out

    def track(self, icao24: str, t: int) -> list[list[float]]:
        j = self._get("/tracks/all", icao24=icao24, time=t)
        path = (j or {}).get("path") or []
        return [[p[2], p[1]] for p in path if p[1] is not None and p[2] is not None]


class OpenSkyTrino:
    """Historical tracks via pyopensky's Trino client. Optional."""

    def __init__(self):
        self.enabled = os.environ.get("FLIGHT_ATLAS_OPENSKY_TRINO", "") == "1"
        self._client = None

    @property
    def configured(self) -> bool:
        if not self.enabled:
            return False
        try:
            import pyopensky.trino  # noqa: F401
            return True
        except Exception:
            return False

    def _trino(self):
        if self._client is None:
            from pyopensky.trino import Trino
            self._client = Trino()
        return self._client

    def find_track(self, dep: Airport, arr: Airport, local_date: str, callsign: str = "") -> tuple[list[list[float]], dict] | None:
        d = datetime.fromisoformat(local_date).replace(tzinfo=timezone.utc)
        start, stop = d - timedelta(hours=14), d + timedelta(hours=38)
        kw = {"departure_airport": dep.icao, "arrival_airport": arr.icao}
        if callsign:
            kw["callsign"] = callsign
        fl = self._trino().flightlist(start, stop, **kw)
        if fl is None or len(fl) == 0 or (len(fl) > 1 and not callsign):
            return None
        row = fl.iloc[0]
        hist = self._trino().history(row["firstseen"], row["lastseen"], icao24=row["icao24"])
        if hist is None or len(hist) == 0:
            return None
        hist = hist.dropna(subset=["lat", "lon"]).sort_values("time")
        pts = [[float(lo), float(la)] for la, lo in zip(hist["lat"], hist["lon"])]
        return pts, {"source": "OpenSky (Trino)", "hex": str(row["icao24"]), "callsigns": [str(row.get("callsign", "")).strip()]}
