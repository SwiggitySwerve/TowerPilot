"""Playwright harness for the dashboard: own Flask app on an ephemeral port, every /api call intercepted.

The collector is never started, so nothing here touches ADB, MuMu or the live tray. Browsers come from
pytest-playwright's own bundled Chromium, which Playwright closes itself.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import numpy as np
import pytest
from flask import Flask
from playwright.sync_api import Error as PlaywrightError
from werkzeug.serving import WSGIRequestHandler, make_server

from app import create_app

from . import scenarios

CLOCK = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
_HARNESS_PATH = "/__harness__.html"

# Live server base URL -> its Flask app, so Dashboard can serve static files in-process instead of over a new socket.
_APPS: dict[str, Flask] = {}
_socket_requests = 0
_socket_lock = threading.Lock()


def socket_request_count() -> int:
    """HTTP requests the live server has handled over real sockets so far."""
    return _socket_requests


class _CountingRequestHandler(WSGIRequestHandler):
    def handle_one_request(self) -> None:
        global _socket_requests
        with _socket_lock:
            _socket_requests += 1
        super().handle_one_request()


def pytest_collection_modifyitems(items):
    here = Path(__file__).parent
    for item in items:
        if here in Path(str(item.fspath)).parents:
            item.add_marker(pytest.mark.ui)


def pause_clock(page, ahead_ms: int = 100) -> None:
    """Pause the page's fake clock ``ahead_ms`` from now. The clock keeps running between reading it and pausing it,
    and on a loaded machine more than ``ahead_ms`` can pass; pause_at refuses a time already gone, so read and retry."""
    for attempt in range(5):
        try:
            page.clock.pause_at((page.evaluate("Date.now()") + ahead_ms) / 1000)
            return
        except PlaywrightError as exc:
            if "Cannot fast-forward to the past" not in str(exc) or attempt == 4:
                raise


class DummyFrames:
    def __init__(self) -> None:
        self.active_backend = "mumu"
        self.last_error = None
        self.last_frame_size = (1080, 2560)
        self.input_display = None
        self.closed = False
        self._frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
        self.last_frame = self._frame

    def close(self) -> None:
        self.closed = True

    def read_frame(self, *, prefer_preview: bool = True):
        return self._frame.copy(), "mumu"

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self._frame.copy(), "mumu"

    def grab_adb(self):
        return self._frame.copy()


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args):
    """Deterministic rasterizing for the pixel comparisons: under full CPU load (parallel workers) Chromium picks LCD
    subpixel text or partial raster per layer by timing, so a handful of glyph edges could differ between the current
    and the legacy page. Both pages use these same flags, so they still compare like for like."""
    args = [*browser_type_launch_args.get("args", []), "--disable-lcd-text", "--disable-partial-raster", "--force-color-profile=srgb"]
    return {**browser_type_launch_args, "args": args}


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {
        **browser_context_args,
        "locale": "en-US",
        "timezone_id": "UTC",
        "viewport": {"width": 1440, "height": 900},
    }


@pytest.fixture(scope="session")
def live_server(tmp_path_factory):
    """Base URL of a real Flask app (collector never started) on 127.0.0.1 and an ephemeral port."""
    config_path = tmp_path_factory.mktemp("ui_app") / "config.yaml"
    app = create_app(config_path=config_path, frame_source=DummyFrames())
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=_CountingRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    _APPS[base_url] = app
    try:
        yield base_url
    finally:
        _APPS.pop(base_url, None)
        server.shutdown()
        thread.join(timeout=5)
        app.extensions["towerpilot"]["shutdown"]()


class Dashboard:
    """One page wired to a scenario: static files come from the live server, /api/** from the scenario."""

    def __init__(self, page, base_url: str) -> None:
        self.page = page
        self.base_url = base_url
        self.requests: list[str] = []  # every http(s) request URL the page attempted, including aborted ones
        self.posts: list[dict[str, Any]] = []  # non-GET /api calls: method, path, url, body
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []
        self.pages: dict[str, str] = {}  # extra same-origin HTML pages by path
        self.responses: dict[tuple[str, str], Any] = {}  # (METHOD, path) -> JSON body overriding the default
        self.scenario: dict[str, Any] = {}
        page.on("request", self._on_request)
        page.on("console", self._on_console)
        page.on("pageerror", lambda err: self.page_errors.append(str(err)))

    def _on_request(self, request) -> None:
        if request.url.startswith(("http://", "https://")):
            self.requests.append(request.url)

    def _on_console(self, msg) -> None:
        if msg.type == "error":
            self.console_errors.append(msg.text)

    def install(self, scenario: str = "base") -> None:
        self.scenario = scenarios.load(scenario)
        self.page.clock.install(time=CLOCK)
        self.page.route("**/*", self._route)

    def open(self, scenario: str = "base", *, wait: bool = True) -> None:
        """Install the scenario routes before navigating; wait=False for scenarios where status never renders."""
        self.install(scenario)
        self.page.goto(self.base_url + "/")
        if wait:
            self.wait_for_render()

    def wait_for_render(self) -> None:
        self.page.wait_for_function("document.getElementById('versionTag').textContent.trim() !== ''")

    def open_harness(self, html_body: str) -> None:
        """Serve html_body at a same-origin /__harness__.html (for testing ES modules without the dashboard)."""
        self.pages[_HARNESS_PATH] = html_body
        self.install("base")
        self.page.goto(self.base_url + _HARNESS_PATH)

    def _route(self, route) -> None:
        request = route.request
        url = urlsplit(request.url)
        if not request.url.startswith(self.base_url + "/"):
            route.abort()  # never let a request leave the live server origin
            return
        if url.path in self.pages:
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=self.pages[url.path])
        elif url.path.startswith("/api/"):
            self._api(route, request, url)
        elif request.method in ("GET", "HEAD") and self.base_url in _APPS:
            self._serve_in_process(route, request, url)
        else:
            route.continue_()

    def _serve_in_process(self, route, request, url) -> None:
        """Answer from the Flask app directly: a socket per static file leaves thousands in TIME_WAIT over a run."""
        client = _APPS[self.base_url].test_client()
        target = url.path + (f"?{url.query}" if url.query else "")
        resp = client.head(target) if request.method == "HEAD" else client.get(target)
        try:
            route.fulfill(
                status=resp.status_code,
                headers={"content-type": resp.headers.get("Content-Type", "application/octet-stream")},
                body=resp.get_data(),
            )
        finally:
            resp.close()

    def _api(self, route, request, url) -> None:
        sc = self.scenario
        override = sc["routes"].get(url.path)
        if override == "abort":
            route.abort()
            return
        if isinstance(override, int):
            route.fulfill(status=override, content_type="application/json", body=json.dumps({"error": "scenario"}))
            return
        if url.path == "/api/stream.mjpg":
            route.fulfill(status=204, body="")
            return
        method = request.method
        if method != "GET":
            body = request.post_data
            try:
                body = json.loads(body) if body else None
            except ValueError:
                pass
            self.posts.append({"method": method, "path": url.path, "url": request.url, "body": body})
        payload = self.responses.get((method, url.path))
        if payload is None:
            payload = self._default_payload(method, url)
        route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))

    def _default_payload(self, method: str, url) -> Any:
        sc = self.scenario
        if method != "GET":
            return sc["status"]
        by_path = {
            "/api/profiles": sc["profiles"],
            "/api/metrics": sc["metrics"],
            "/api/runs": sc["runs"],
            "/api/account": sc["account"],
        }
        if url.path in by_path:
            return by_path[url.path]
        if url.path == "/api/wiki":
            mode = (parse_qs(url.query).get("mode") or ["entry"])[0]
            return sc["wiki"]["search" if mode == "search" else "entry"]
        return sc["status"]


@pytest.fixture
def dashboard(page, live_server):
    return Dashboard(page, live_server)


@pytest.fixture
def module_page(page, live_server):
    """Callable: module_page(html_body) serves it at /__harness__.html, navigates there and returns the Dashboard."""
    harness = Dashboard(page, live_server)

    def open_page(html_body: str) -> Dashboard:
        harness.open_harness(html_body)
        return harness

    return open_page
