"""Runs frontend/tests/smoke.mjs (Playwright, Node) against the frontend served statically.
Skipped where Node or its playwright package isn't installed."""
import functools
import http.server
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


def _node_playwright_env():
    node = shutil.which("node")
    if not node:
        return None
    npm = shutil.which("npm")
    root = subprocess.run([npm, "root", "-g"], capture_output=True, text=True).stdout.strip() if npm else ""
    env = {"NODE_PATH": root, "PATH": str(Path(node).parent)}
    ok = subprocess.run([node, "-e", "require('playwright')"], env={**env}, capture_output=True)
    return (node, env) if ok.returncode == 0 else None


def test_frontend_smoke():
    found = _node_playwright_env()
    if not found:
        pytest.skip("node + playwright not available")
    node, env = found
    import os

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FRONTEND))
    handler.log_message = lambda *a: None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        out = subprocess.run([node, str(FRONTEND / "tests" / "smoke.mjs"), f"http://127.0.0.1:{server.server_port}/"],
                             env={**os.environ, **env}, capture_output=True, text=True, timeout=120)
    finally:
        server.shutdown()
    assert out.returncode == 0, out.stdout + out.stderr
