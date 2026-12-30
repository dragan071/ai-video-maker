#!/usr/bin/env python3
"""Run the local-network video studio."""

from __future__ import annotations

import argparse
import os
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="AI Video Maker — LAN Studio")
    parser.add_argument("--host", default="0.0.0.0", help="Listen address (default: all network interfaces)")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--data-dir", type=Path, default=Path(os.environ.get(
        "VIDEO_MAKER_DATA_DIR", Path(__file__).resolve().parent / "data")))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        import uvicorn
        from webapp.server import create_app, local_addresses
    except ImportError:
        parser.exit(1, "Web dependencies are missing. Run:\n"
                       "  python3 -m venv .venv\n"
                       "  .venv/bin/python -m pip install -r requirements-web.txt\n"
                       "  .venv/bin/python web_app.py\n")
    print(f"\nAI Video Maker · http://localhost:{args.port}", flush=True)
    for address in local_addresses():
        if address not in ("localhost", "127.0.0.1"):
            print(f"LAN: http://{address}:{args.port}", flush=True)
    print("Shared LAN workspace — no login. Use only on a trusted network.", flush=True)
    print("Keep this terminal open. Press Ctrl+C to stop.\n", flush=True)
    app = create_app(args.data_dir)
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
