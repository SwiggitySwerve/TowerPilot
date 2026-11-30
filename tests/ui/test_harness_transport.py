"""The harness serves static files in-process, so a page load opens no TCP connection to the live server.

Each socket the live server closes sits in TIME_WAIT for about two minutes on Windows; one connection per static file
per page load exhausted the ephemeral port range over a full ui run and made first renders time out.
"""
from __future__ import annotations

from .conftest import socket_request_count

_FETCH = """async (path) => {
  const r = await fetch(path, {cache: 'no-store'});
  return {status: r.status, type: r.headers.get('content-type') || '', size: (await r.text()).length};
}"""


def test_opening_the_dashboard_adds_no_socket_requests_to_the_live_server(dashboard):
    before = socket_request_count()
    dashboard.open("base")
    assert socket_request_count() == before
    paths = [u[len(dashboard.base_url):].split("?")[0] for u in dashboard.requests]
    assert "/static/app.js" in paths
    assert "/api/status" in paths
    assert dashboard.page_errors == []


def test_static_files_are_fulfilled_in_process_with_their_real_status_and_type(dashboard):
    dashboard.open("base")
    before = socket_request_count()
    found = dashboard.page.evaluate(_FETCH, "/static/app.js")
    missing = dashboard.page.evaluate(_FETCH, "/static/does-not-exist.js")
    assert socket_request_count() == before
    assert found["status"] == 200
    assert "javascript" in found["type"]
    assert found["size"] > 0
    assert missing["status"] == 404
