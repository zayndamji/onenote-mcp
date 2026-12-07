"""Draws a page's strokes as PNG parts, each a letter-size slice of the page (8.5 x 11 in at
100 px per inch by default), so a long scrolling page comes back in pieces Claude can read."""

from __future__ import annotations

import io
import math

from PIL import Image, ImageDraw

from .cache import Stroke

UNITS_PER_INCH = 2540  # strokes are in 1/100 mm


def layout(strokes: list[Stroke], px_per_inch: int = 100, part_height: int = 1100, margin: int = 40):
    """(scale, origin x, origin y, width, total height, part count)."""
    scale = px_per_inch / UNITS_PER_INCH
    xs = [x for s in strokes for x, _ in s.points] or [0]
    ys = [y for s in strokes for _, y in s.points] or [0]
    ox, oy = min(0, min(xs)), min(0, min(ys))
    width = max(int((max(xs) - ox) * scale) + margin, int(8.5 * px_per_inch))
    height = int((max(ys) - oy) * scale) + margin
    return scale, ox, oy, width, height, max(1, math.ceil(height / part_height))


def render_part(strokes: list[Stroke], part: int, px_per_inch: int = 100, part_height: int = 1100) -> bytes:
    scale, ox, oy, width, height, parts = layout(strokes, px_per_inch, part_height)
    if not 1 <= part <= parts:
        raise ValueError(f"part must be 1 to {parts}")
    top = (part - 1) * part_height
    h = min(part_height, height - top) if part == parts else part_height
    img = Image.new("RGB", (width, max(h, 1)), "white")
    draw = ImageDraw.Draw(img)
    for s in strokes:
        pts = [((x - ox) * scale, (y - oy) * scale - top) for x, y in s.points]
        if all(py < -20 or py > h + 20 for _, py in pts):
            continue
        if len(pts) == 1:
            pts = pts * 2
        draw.line(pts, fill=s.color, width=max(1, round(s.width * scale)), joint="curve")
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
