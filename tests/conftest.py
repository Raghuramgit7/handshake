"""Shared fixtures.

``live_app`` runs MockBank in a background thread so surface tests drive a real
browser against a real server. In-process ASGI transports cannot be used here:
the whole point of these tests is that a browser renders the page, builds an
accessibility tree, and receives real input.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest
import uvicorn

from mockbank.app import app as mockbank_app


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def live_app() -> str:
    port = _free_port()
    config = uvicorn.Config(mockbank_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.time() + 20
    while time.time() < deadline:
        if server.started:
            break
        time.sleep(0.05)
    else:  # pragma: no cover
        raise RuntimeError("MockBank did not start in time")

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True
    thread.join(timeout=10)
