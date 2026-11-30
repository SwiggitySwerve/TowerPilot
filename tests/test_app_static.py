"""Static asset content types: module scripts need a JavaScript MIME type (offline)."""
from __future__ import annotations

import mimetypes
from pathlib import Path

from app import create_app
from tests.test_app import DummyFrames


def test_js_mimetype_registered():
    assert mimetypes.guess_type("x.js")[0] == "text/javascript"


def test_static_content_types(tmp_path: Path):
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=DummyFrames())
    client = app.test_client()
    js = client.get("/static/app.js")
    assert js.status_code == 200
    assert js.headers["Content-Type"].startswith(("text/javascript", "application/javascript"))
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert css.headers["Content-Type"].startswith("text/css")
