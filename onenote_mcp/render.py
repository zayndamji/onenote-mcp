"""Draws a page's strokes as PNG parts, each a letter-size slice of the page (8.5 x 11 in at
100 px per inch by default), so a long scrolling page comes back in pieces Claude can read.
Part 1 also shows the page title and date the way OneNote lays them out.

Strokes are drawn like OneNote draws ink: round ends and joins, antialiased, and as wide as the
pen times twice the pressure (the pen width is the width at half pressure, as in Windows Ink;
this matched the thickness in OneNote's PDF exports). Pillow lines have no round ends or varying
width, so each part is drawn SUPERSAMPLE times larger, with a disc at every point, and scaled down."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from .cache import Stroke

UNITS_PER_INCH = 2540  # strokes are in 1/100 mm
SUPERSAMPLE = 3
POINT = UNITS_PER_INCH / 72

# OneNote's title area, measured from its PDF exports (page units, 1/100 mm)
HEADER_X = 1320
TITLE_BASELINE, TITLE_PT = 1204, 20
DATE_BASELINE, DATE_PT, TIME_GAP = 1800, 10, 860
DATE_GREY = (118, 118, 118)
HEADER_BOTTOM = 1900

ONENOTE_FONTS = "/Applications/Microsoft OneNote.app/Contents/Resources/DFonts/"
FONTS = {"light": [ONENOTE_FONTS + "calibril.ttf", "/System/Library/Fonts/HelveticaNeue.ttc"],
         "regular": [ONENOTE_FONTS + "Calibri.ttf", "/System/Library/Fonts/Helvetica.ttc"]}


@dataclass
class Header:
    title: str | None
    created: datetime | None  # shown in this Mac's time zone, as OneNote does


@lru_cache(maxsize=16)
def _font(kind: str, px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONTS[kind]:
        try:
            return ImageFont.truetype(path, px)
        except OSError:
            continue
    return ImageFont.load_default(px)


def _date_text(d: datetime) -> tuple[str, str]:
    d = d.astimezone()
    return f"{d:%A}, {d:%B} {d.day}, {d.year}", f"{d.hour % 12 or 12}:{d:%M} {d:%p}"


def _header_right(header: Header | None) -> int:
    """The header's right edge in page units, so the image is wide enough for it."""
    if not header:
        return 0
    right = HEADER_X
    if header.title:
        right += _font("light", 1000).getlength(header.title) / 1000 * TITLE_PT * POINT
    if header.created:
        date, time = _date_text(header.created)
        f = _font("regular", 1000)
        right = max(right, HEADER_X + (f.getlength(date) / 1000 * DATE_PT + f.getlength(time) / 1000 * DATE_PT) * POINT + TIME_GAP)
    return int(right)


def layout(strokes: list[Stroke], px_per_inch: int = 100, part_height: int = 1100, margin: int = 40,
           header: Header | None = None):
    """(scale, origin x, origin y, width, total height, part count)."""
    scale = px_per_inch / UNITS_PER_INCH
    xs = [x for s in strokes for x, _ in s.points] or [0]
    ys = [y for s in strokes for _, y in s.points] or [0]
    if header and (header.title or header.created):
        xs.append(_header_right(header))
        ys.append(HEADER_BOTTOM)
    ox, oy = min(0, min(xs)), min(0, min(ys))
    width = max(int((max(xs) - ox) * scale) + margin, int(8.5 * px_per_inch))
    height = int((max(ys) - oy) * scale) + margin
    return scale, ox, oy, width, height, max(1, math.ceil(height / part_height))


def _draw_header(draw: ImageDraw.ImageDraw, header: Header, scale: float, ox: float, oy: float, top: int) -> None:
    px = lambda x, y: ((x - ox) * scale, (y - oy) * scale - top)
    if header.title:
        draw.text(px(HEADER_X, TITLE_BASELINE), header.title, fill=(0, 0, 0),
                  font=_font("light", max(1, round(TITLE_PT * POINT * scale))), anchor="ls")
    if header.created:
        date, time = _date_text(header.created)
        f = _font("regular", max(1, round(DATE_PT * POINT * scale)))
        draw.text(px(HEADER_X, DATE_BASELINE), date, fill=DATE_GREY, font=f, anchor="ls")
        x_time = HEADER_X + f.getlength(date) / scale + TIME_GAP
        draw.text(px(x_time, DATE_BASELINE), time, fill=DATE_GREY, font=f, anchor="ls")


def _draw_stroke(draw: ImageDraw.ImageDraw, pts: list[tuple[float, float]], color, widths: list[float]) -> None:
    """A stroke with round ends and joins and varying width: a disc at every point, joined by
    segments as wide as the thinner end."""
    for i, ((x, y), w) in enumerate(zip(pts, widths)):
        r = w / 2
        if i:
            draw.line([pts[i - 1], (x, y)], fill=color, width=max(1, round(min(w, widths[i - 1]))))
        if r >= 1:
            draw.ellipse((x - r, y - r, x + r, y + r), fill=color)
        elif len(pts) == 1:
            draw.point((x, y), fill=color)


@dataclass
class Look:
    """How ink is drawn, the same for every image tool: header draws the title and date (the
    layout keeps their room either way, so coordinates do not change), ink "color" keeps pen
    colours and "black" draws all ink black, pen_scale multiplies stroke widths."""
    header: bool = True
    ink: str = "color"
    pen_scale: float = 1.0


def render_image(strokes: list[Stroke], left: int, top: int, width: int, height: int,
                 px_per_inch: int = 100, header: Header | None = None, min_width_px: float = 1 / SUPERSAMPLE,
                 look: Look | None = None, origin: tuple[float, float] | None = None) -> Image.Image:
    """Any rectangle of the page as an RGB image. left and top are pixels at px_per_inch from the
    page origin that layout() uses, so a part is the window (0, (part - 1) * part_height).
    min_width_px keeps strokes at least that wide, so ink stays visible in small images.
    origin (page units) is the layout origin to use when strokes are only some of the page's."""
    look = look or Look()
    scale, ox, oy, *_ = layout(strokes, px_per_inch, header=header)
    if origin is not None:
        ox, oy = origin
    k = SUPERSAMPLE
    width, height = max(1, width), max(1, height)
    img = Image.new("RGB", (width * k, height * k), "white")
    draw = ImageDraw.Draw(img)
    if header and look.header and top < (HEADER_BOTTOM - oy) * scale:
        _draw_header(draw, header, scale * k, ox + left / scale, oy, top * k)
    pad = 20 * k
    for s in strokes:
        pts = [(((x - ox) * scale - left) * k, ((y - oy) * scale - top) * k) for x, y in s.points]
        if all(py < -pad or py > height * k + pad for _, py in pts) or all(px < -pad or px > width * k + pad for px, _ in pts):
            continue
        w = s.width * scale * k * look.pen_scale
        least = max(1.0, min_width_px * k)
        widths = [max(least, w * 2 * p) for p in s.pressure] if s.pressure else [max(least, w)] * len(pts)
        color = (0, 0, 0) if look.ink == "black" and s.color not in MARKS else s.color
        _draw_stroke(draw, pts, color, widths)
    return img.resize((width, height), Image.LANCZOS)


OLD_INK = (205, 205, 205)  # ink shown only for context (get_page_changes, compare_versions)
ADDED_INK = (0, 150, 70)    # compare_versions: ink the later version added
REMOVED_INK = (225, 30, 30)  # compare_versions: ink the later version no longer has
MARKS = {OLD_INK, ADDED_INK, REMOVED_INK}  # kept as they are with ink "black"


def png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def render_window(strokes: list[Stroke], left: int, top: int, width: int, height: int,
                  px_per_inch: int = 100, header: Header | None = None, min_width_px: float = 1 / SUPERSAMPLE,
                  look: Look | None = None, origin: tuple[float, float] | None = None) -> bytes:
    """render_image as PNG bytes."""
    return png(render_image(strokes, left, top, width, height, px_per_inch, header, min_width_px, look, origin))


def part_window(strokes: list[Stroke], part: int, px_per_inch: int = 100, part_height: int = 1100,
                header: Header | None = None, margin: int = 40) -> tuple[int, int, int, int]:
    """(left, top, width, height) of a part, for render_image."""
    scale, ox, oy, width, height, parts = layout(strokes, px_per_inch, part_height, margin, header=header)
    if not 1 <= part <= parts:
        raise ValueError(f"part must be 1 to {parts}")
    top = (part - 1) * part_height
    h = max(1, min(part_height, height - top) if part == parts else part_height)
    return 0, top, width, h


def render_part(strokes: list[Stroke], part: int, px_per_inch: int = 100, part_height: int = 1100,
                header: Header | None = None, margin: int = 40, look: Look | None = None) -> bytes:
    window = part_window(strokes, part, px_per_inch, part_height, header, margin)
    return render_window(strokes, *window, px_per_inch, header, look=look)
