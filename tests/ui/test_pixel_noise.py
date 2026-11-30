"""The pixel comparison forgives a little compositor noise and nothing a person could see."""
from __future__ import annotations

import pytest
from PIL import Image

from .visual import _differing_pixels

pytestmark = pytest.mark.ui


def _with(changes: int, delta: int, *, clear: int = 0) -> tuple[Image.Image, Image.Image]:
    """`changes` pixels shifted by `delta`, then `clear` more pixels shifted by 10."""
    a = Image.new("RGB", (200, 100), (20, 30, 40))
    b = a.copy()
    px = b.load()
    for i in range(changes + clear):
        x, y = i % 200, i // 200
        r, g, bl = px[x, y]
        px[x, y] = (r + (delta if i < changes else 10), g, bl)
    return a, b


def test_a_little_faint_noise_is_forgiven():
    assert _differing_pixels(*_with(108, 2)) == 0


def test_a_wide_faint_change_still_counts():
    assert _differing_pixels(*_with(13_489, 1)) == 13_489


def test_one_clearly_different_pixel_counts():
    assert _differing_pixels(*_with(1, 3)) == 1


def test_faint_and_clear_differences_are_both_counted():
    assert _differing_pixels(*_with(257, 1, clear=1)) == 258
    assert _differing_pixels(*_with(108, 2, clear=1)) == 1
