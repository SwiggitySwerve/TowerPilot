"""api.js request shapes on the wire: deleteJson and body-less postJson reproduce the two legacy fetch sites.

Every request is intercepted by a route registered here (it takes priority over the Dashboard's catch-all), which
records the method, the real request headers and the body, so the assertions see what the browser actually sent.
"""
from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.ui

_HARNESS = """<!doctype html>
<html><head><meta charset="utf-8"></head><body>
<script type="module">
import * as api from '/static/api.js';
window.__api = api;
window.__ready = true;
</script></body></html>"""


class Wire:
    def __init__(self, page) -> None:
        self.seen: list[dict] = []
        self.status = 200
        self.body = json.dumps({"ok": True})
        page.route("**/api/wire/**", self._route)

    def _route(self, route) -> None:
        request = route.request
        self.seen.append({"method": request.method, "headers": request.headers, "body": request.post_data})
        route.fulfill(status=self.status, content_type="application/json", body=self.body)


@pytest.fixture
def wire(module_page):
    dash = module_page(_HARNESS)
    dash.page.wait_for_function("window.__ready === true")
    return Wire(dash.page), dash.page


def test_delete_json_sends_bare_delete_and_returns_json(wire):
    w, page = wire
    w.body = json.dumps({"deleted": "p1"})
    data = page.evaluate("window.__api.deleteJson('/api/wire/profiles/p1')")
    assert data == {"deleted": "p1"}
    (req,) = w.seen
    assert req["method"] == "DELETE"
    assert req["body"] is None
    assert "content-type" not in req["headers"]


def test_delete_json_rejects_with_the_server_error_field(wire):
    w, page = wire
    w.status = 409
    w.body = json.dumps({"error": "cannot delete the last profile"})
    message = page.evaluate("window.__api.deleteJson('/api/wire/x').catch((e) => e.message)")
    assert message == "cannot delete the last profile"


def test_delete_json_falls_back_to_http_status_when_body_is_not_json(wire):
    w, page = wire
    w.status = 502
    w.body = "<html>bad gateway</html>"
    message = page.evaluate("window.__api.deleteJson('/api/wire/x').catch((e) => e.message)")
    assert message == "HTTP 502"


def test_post_json_without_body_sends_bare_post(wire):
    w, page = wire
    data = page.evaluate("window.__api.postJson('/api/wire/reset')")
    assert data == {"ok": True}
    (req,) = w.seen
    assert req["method"] == "POST"
    assert req["body"] is None
    assert "content-type" not in req["headers"]


def test_post_json_without_body_still_extracts_the_server_error(wire):
    w, page = wire
    w.status = 400
    w.body = json.dumps({"error": "nope"})
    message = page.evaluate("window.__api.postJson('/api/wire/reset').catch((e) => e.message)")
    assert message == "nope"


def test_post_json_with_body_keeps_json_content_type_and_body(wire):
    w, page = wire
    page.evaluate("window.__api.postJson('/api/wire/x', { a: 1 })")
    (req,) = w.seen
    assert req["method"] == "POST"
    assert req["headers"]["content-type"] == "application/json"
    assert req["body"] == '{"a":1}'


@pytest.mark.parametrize("literal,expected", [("null", "null"), ("{}", "{}"), ("false", "false")])
def test_post_json_defined_falsy_bodies_are_still_sent_as_json(wire, literal, expected):
    w, page = wire
    page.evaluate(f"window.__api.postJson('/api/wire/x', {literal})")
    (req,) = w.seen
    assert req["headers"]["content-type"] == "application/json"
    assert req["body"] == expected
