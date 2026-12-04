"""Command line: `python -m flight_atlas serve` or `flight-atlas serve`."""
from __future__ import annotations

import argparse
import logging
import os


def _load_dotenv(path: str = ".env") -> None:
    """Minimal .env support: KEY=value lines, existing environment wins."""
    if not os.path.exists(path):
        return
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> None:
    _load_dotenv()
    ap = argparse.ArgumentParser(prog="flight-atlas", description="Your flights on a globe, with recorded tracks from open data.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the web app")
    s.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    s.add_argument("--data", default=os.environ.get("FLIGHT_ATLAS_DATA", "data"), help="folder for the database and download cache")
    r = sub.add_parser("resolve", help="fetch tracks for all legs still missing one, then exit")
    r.add_argument("--data", default=os.environ.get("FLIGHT_ATLAS_DATA", "data"))
    r.add_argument("--force", action="store_true", help="refetch legs that already have a recorded track")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.environ["FLIGHT_ATLAS_DATA"] = args.data

    if args.cmd == "serve":
        import uvicorn
        from .server import create_app
        uvicorn.run(create_app(), host=args.host, port=args.port)
    elif args.cmd == "resolve":
        from pathlib import Path
        from .db import Store
        from .resolver import Resolver
        store = Store(Path(args.data) / "flight-atlas.db")
        res = Resolver(store, Path(args.data) / "cache")
        ids = [l["id"] for l in store.legs(with_track=False) if args.force or l["kind"] not in ("recorded", "manual")]
        print(f"Resolving {len(ids)} legs…")
        res.resolve(ids, set(ids) if args.force else set())
        for l in store.legs(with_track=False):
            print(f"{l['date'] or '----------'} {l['fn'] or '-':8} {l['dep']}→{l['arr']}  {l['status']:10} {l['meta'].get('source', '')}")


if __name__ == "__main__":
    main()
