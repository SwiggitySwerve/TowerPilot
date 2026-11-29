"""Normalised DOM snapshot of one element, for comparing the legacy page with the rebuilt panels."""
from __future__ import annotations

from typing import Any

_JS = r"""
(selector) => {
  const found = document.querySelectorAll(selector);
  if (found.length !== 1) throw new Error(`${selector} matched ${found.length} elements`);
  const KEEP = new Set(['hidden', 'disabled', 'open', 'title', 'type', 'role', 'placeholder', 'href', 'style']);
  const walk = (el) => {
    const attrs = {};
    for (const a of el.attributes) {
      const n = a.name;
      if (KEEP.has(n) || n.startsWith('aria-') || (n.startsWith('data-') && n !== 'data-panel')) attrs[n] = a.value;
    }
    if (el.tagName === 'IMG') attrs.src = (el.getAttribute('src') || '').split('?')[0];
    const out = {
      tag: el.tagName.toLowerCase(),
      id: el.id || '',
      classes: Array.from(el.classList).sort(),
      attrs: Object.fromEntries(Object.entries(attrs).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))),
    };
    if (el.tagName === 'INPUT' || el.tagName === 'SELECT' || el.tagName === 'TEXTAREA') out.value = el.value;
    if (el.tagName === 'INPUT') out.checked = el.checked;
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
