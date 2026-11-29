"""The vendored Preact, signals and htm modules boot in a real browser through the import map."""
from __future__ import annotations

import json
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[2] / "towerpilot" / "static" / "vendor"

_PAGE = """<!doctype html>
<html><head><meta charset="utf-8">
<script type="importmap">%s</script>
</head><body><div id="root"></div>
<script type="module">
import { h, render } from 'preact';
import htm from 'htm';
import { signal } from '@preact/signals';
import { useState } from 'preact/hooks';
const html = htm.bind(h);
const count = signal(1);
function Counter() {
  const [local] = useState('ok');
  return html`<p id="out" data-local=${local}>count=${count}</p>`;
}
render(html`<${Counter} />`, document.getElementById('root'));
window.__count = count;
window.__booted = true;
</script></body></html>"""


def test_htm_on_preact_renders_and_a_signal_update_rerenders(module_page):
    importmap = json.dumps(json.loads((VENDOR / "importmap.json").read_text(encoding="utf-8")))
    dash = module_page(_PAGE % importmap)
    page = dash.page
    page.wait_for_function("window.__booted === true")
    out = page.locator("#out")
    assert out.text_content() == "count=1"
    assert out.get_attribute("data-local") == "ok"
    page.evaluate("window.__count.value = 2")
    page.wait_for_function("document.getElementById('out').textContent === 'count=2'")
    assert dash.page_errors == []
    assert dash.console_errors == []
