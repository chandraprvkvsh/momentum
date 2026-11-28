"""`momentum serve`: run the web UI with uvicorn, one worker, bound to loopback only (there is no --host option)."""

from __future__ import annotations

import sys

import uvicorn

from momentum.web.app import create_app

HOST = "127.0.0.1"


def serve(port: int) -> int:
    if not 1 <= port <= 65535:
        print(f"error: port must be between 1 and 65535, got {port}", file=sys.stderr)
        return 2
    app = create_app(port=port)
    print(f"Momentum is at http://{HOST}:{port}/ (this computer only). Press Ctrl+C to stop.")
    uvicorn.run(app, host=HOST, port=port, log_level="warning", access_log=False)
    return 0
