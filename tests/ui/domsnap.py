"""Normalised DOM snapshot of one element, for comparing the legacy page with the rebuilt panels.

Attributes are captured by denylist: every attribute on an element is reported (raw string value, sorted by
name) except:

- ``class`` and ``id`` (reported as ``classes`` and ``id``) and ``data-panel``;
- any attribute whose name starts with ``on`` (inline handlers);
- ``value`` and ``checked`` on INPUT, SELECT and TEXTAREA (the live properties are reported as ``value`` /
  ``checked`` instead, since a framework sets them as properties);
- ``value`` and ``selected`` on OPTION (reported as live ``value`` / ``selected`` keys on the node);
- on IMG, ``src`` is kept with its query string removed.
"""
from __future__ import annotations

from typing import Any

_JS = r"""
(selector) => {
  const found = document.querySelectorAll(selector);
  if (found.length !== 1) throw new Error(`${selector} matched ${found.length} elements`);
  const walk = (el) => {
    const tag = el.tagName;
    const isForm = tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA';
    const attrs = {};
    for (const a of el.attributes) {
      const n = a.name;
      if (n === 'class' || n === 'id' || n === 'data-panel' || n.startsWith('on')) continue;
      if (isForm && (n === 'value' || n === 'checked')) continue;
      if (tag === 'OPTION' && (n === 'value' || n === 'selected')) continue;
      attrs[n] = a.value;
    }
    if (tag === 'IMG') attrs.src = (el.getAttribute('src') || '').split('?')[0];
    const out = {
      tag: tag.toLowerCase(),
      id: el.id || '',
      classes: Array.from(el.classList).sort(),
      attrs: Object.fromEntries(Object.entries(attrs).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))),
    };
    if (isForm) out.value = el.value;
    if (tag === 'INPUT') out.checked = el.checked;
    if (tag === 'OPTION') {
      out.value = el.value;
      out.selected = el.selected;
    }
    out.children = [];
    for (const node of el.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) {
        const text = node.textContent.replace(/\s+/g, ' ').trim();
        if (text) out.children.push(text);
      } else if (node.nodeType === Node.ELEMENT_NODE && node.tagName !== 'SCRIPT') {
        out.children.push(walk(node));
      }
    }
    return out;
  };
  return walk(found[0]);
}
"""


def snapshot(page: Any, selector: str) -> dict[str, Any]:
    """JSON-able tree for the single element matching ``selector`` (raises unless exactly one matches)."""
    return page.evaluate(_JS, selector)
