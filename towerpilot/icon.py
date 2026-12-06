"""The Tower Pilot icon, shared by the tray, the dashboard header and the browser tab.

data/tray_icon.png is used when present (git-ignored, like every image: CLAUDE.md rule 5); otherwise a white castle
tower on an orange tile is drawn in memory with Pillow, so no image ships.
"""
from __future__ import annotations

import io
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CUSTOM_ICON_PATH = ROOT / "data" / "tray_icon.png"


def icon_image(size: int = 64):
    """The icon: data/tray_icon.png when present, else a white castle tower on an orange tile drawn in memory with
    Pillow (no shipped image), drawn at 4x and scaled down so it stays legible at 16 px."""
    from PIL import Image, ImageDraw

    if CUSTOM_ICON_PATH.is_file():
        try:
            with Image.open(CUSTOM_ICON_PATH) as custom:
                return custom.convert("RGBA").resize((size, size), Image.LANCZOS)
        except Exception:  # noqa: BLE001 - an unreadable file falls back to the drawn icon
            traceback.print_exc()

    big = size * 4
    unit = big / 64.0  # a 64-unit design grid

    def box(x0: float, y0: float, x1: float, y1: float) -> tuple[int, int, int, int]:
        return (round(x0 * unit), round(y0 * unit), round(x1 * unit), round(y1 * unit))

    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(box(2, 2, 62, 62), radius=round(12 * unit), fill=(255, 122, 26, 255))
    white, door = (255, 255, 255, 255), (120, 50, 0, 255)
    draw.rectangle(box(20, 26, 44, 54), fill=white)  # tower body
    draw.rectangle(box(16, 18, 48, 28), fill=white)  # parapet
    for x in (16, 28, 40):  # three merlons
        draw.rectangle(box(x, 10, x + 8, 19), fill=white)
    draw.rectangle(box(28, 40, 36, 54), fill=door)
    draw.ellipse(box(28, 36, 36, 44), fill=door)
    draw.rectangle(box(12, 54, 52, 57), fill=white)  # base
    return image.resize((size, size), Image.LANCZOS)


def icon_png(size: int = 64) -> bytes:
    buf = io.BytesIO()
    icon_image(size).save(buf, format="PNG")
    return buf.getvalue()
