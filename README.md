# Flight Atlas

Log every flight you've taken and see it on a 3D globe: the path the aircraft actually flew, the countries you set foot in, the countries you only crossed, and how close you've ever been to any town on Earth.

Flight Atlas is self-hosted and uses only free, open data. Each flight's recorded path is fetched once and stored in a local SQLite file, so opening the dashboard never downloads anything again.

## What it does

- **Trips with connections.** Enter a trip one flight at a time (date, flight number, from, to), for example Frankfurt → Istanbul → Delhi as two flights. The flight number fills in the airports for you.
- **Recorded paths, not straight lines.** For every flight the server looks for the path recorded by ADS-B receivers:
  - **[adsb.lol](https://www.adsb.lol/docs/open-data/historical/)** daily archives on GitHub, from March 2023 onward (ODbL). No account needed.
  - **[OpenSky Network](https://opensky-network.org/)**: the REST API for the last 30 days (free API client), and optionally its historical archive from about 2016 (needs approved access).
- **Estimates that respect closed airspace.** Until a recorded path is found, or when none exists, the flight is drawn as the shortest route that stays out of airspace closed to that airline on that date: Iran in June 2025 and March–April 2026, Russia for European and American airlines, Pakistan for Indian airlines, and so on. The rules are in [`flight_atlas/closures.json`](flight_atlas/closures.json); every rule has dates and a source.
- **Statistics.** Countries set foot in versus only flown over, kilometres above each country and over open water, the biggest towns under your routes, the closest you've come to any town over 15,000 people, longest flight, farthest north, and more.

## How the matching works

adsb.lol publishes one archive per UTC day (about 3 GB), with one file per aircraft. For each day you flew, the server streams that day's archive once, splits each aircraft's day into individual flights, and matches your flight by:

1. **where it took off and landed** (within 25 km of your airports), and
2. **the callsign**, when the airline uses its flight number as the callsign (LH760 → `DLH760`).

Many airlines use alphanumeric callsigns (British Airways flight BA112 might fly as `BAW18A`). When several aircraft flew your route that day and none carries your flight number, the app shows them all (registration, aircraft type, take-off time) and you pick yours. The choice is stored.

Receivers are on the ground, so coverage over oceans and remote areas has gaps. Those gaps are filled with the shortest path between the last and next recorded positions, and the app shows how much of each route was actually recorded.

## Limitations

- **Before March 2023** there is no free archive without an account. Enable OpenSky's archive (2016 onward), or attach a track file to the flight (GeoJSON, KML, GPX or CSV; Flightradar24's KML export works).
- **Downloads are big.** Each new flight date costs one ~3 GB download, processed as a stream and not kept unless you set `FLIGHT_ATLAS_KEEP_ARCHIVES=1`. Flights on the same day share one download.
- **Flight-number lookup shows today's route** (from crowdsourced VRS data). Check it for old flights.
- **Closure rules are hand-curated.** Corrections are welcome as pull requests with a source.

## Run it

### With Docker

```bash
git clone https://github.com/founderabhishek-eng/flight-atlas && cd flight-atlas
cp .env.example .env        # optional settings
docker compose up -d
```

Open http://localhost:8000. Your data lives in `./data/flight-atlas.db`.

### With Python 3.10+

```bash
pip install -e .            # or: pip install -e ".[opensky]" for OpenSky's archive
flight-atlas serve          # http://127.0.0.1:8000
```

Fetch every missing track from the command line instead, for example on a schedule:

```bash
flight-atlas resolve
```

### Settings

All settings are optional environment variables (or lines in `.env`):

| Variable | What it does |
|---|---|
| `FLIGHT_ATLAS_DATA` | Folder for the database and download cache (default `data`) |
| `FLIGHT_ATLAS_TOKEN` | Require this token to use the app. Set it before putting the app on the internet. |
| `OPENSKY_CLIENT_ID`, `OPENSKY_CLIENT_SECRET` | OpenSky API client, for flights from the last 30 days |
| `FLIGHT_ATLAS_OPENSKY_TRINO=1` | Use OpenSky's historical archive via `pyopensky`; needs approved access |
| `FLIGHT_ATLAS_KEEP_ARCHIVES=1` | Keep downloaded adsb.lol day archives on disk |
| `FLIGHT_ATLAS_ADSBLOL=0` | Never download adsb.lol archives |

### Demo on GitHub Pages

The workflow in `.github/workflows/pages.yml` publishes the page alone. Without its server it runs in demo mode: straight-line routes, and the logbook stays in your browser. Turn Pages on under **Settings → Pages → Source: GitHub Actions**.

## API

| Method | Path | |
|---|---|---|
| `GET` | `/api/legs` | All flights with their tracks |
| `POST` | `/api/trips` | `{"legs": [{"date": "2025-06-20", "fn": "LH760", "dep": "FRA", "arr": "DEL", "transit": false}]}` |
| `PATCH` / `DELETE` | `/api/legs/{id}` | Edit or delete a flight. Edits refetch the track. |
| `POST` | `/api/legs/{id}/choose` | `{"index": 0}`: pick between candidate aircraft |
| `POST` | `/api/legs/{id}/track` | `{"points": [[lon, lat], …], "source": "my file"}` |
| `POST` | `/api/resolve` | Look for missing tracks |
| `GET` | `/api/jobs` | What the fetcher is doing |
| `GET` / `POST` | `/api/export`, `/api/import` | Backup and restore |

When `FLIGHT_ATLAS_TOKEN` is set, send it as an `X-Token` header.

## Development

```bash
pip install -e ".[dev]"
pytest
```

The code is laid out like this:

- `flight_atlas/providers/adsblol.py`: streams adsb.lol archives, splits traces into flights and scores matches.
- `flight_atlas/providers/opensky.py`: OpenSky REST and Trino.
- `flight_atlas/airspace.py` and `closures.json`: closure rules and the routing around them.
- `flight_atlas/resolver.py`: the background fetcher.
- `flight_atlas/static/index.html`: the globe page (d3, canvas, no build step).
- `scripts/build_reference_data.js`: rebuilds airports, routes, towns and borders.

## Licence

Code: MIT. Data keeps its own licence; see [DATA_LICENSES.md](DATA_LICENSES.md). Tracks from adsb.lol are © adsb.lol contributors, ODbL 1.0.
