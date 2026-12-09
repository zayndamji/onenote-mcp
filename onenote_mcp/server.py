"""OneNote MCP server: read-only tools over the copier's snapshot of OneNote for Mac."""

from __future__ import annotations

import dataclasses
import io
import math
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage, ImageDraw

from .cache import EPOCH_1980, CacheDir
from .render import Header, _font, layout, render_part, render_window
from .searchindex import Page, SearchIndex
from .snapshot import copier_notice, copier_state, max_per_minute, snapshot_dir, stale_warning, version_dir

INSTRUCTIONS = """Reads the user's Microsoft OneNote notebooks on this Mac, read-only and fully local.
Most notes are handwritten on an iPad, so read pages as images: get_page_text only has titles and
typed text. search also matches OneNote's handwriting recognition, which finds pages but is often wrong.
Typical flow: list_sections, list_pages, recent_pages or search to find a page ID; get_page_overview
to see the whole page small; then get_page_image (part 1, 2, ...) to read it.
current_page shows what the user is writing right now, and get_page_changes only what they wrote
recently (since="15m"). wait_for_edits waits for them to write and then pause: use it to monitor
what they write or draw and give just-in-time feedback. get_page_versions lists a page's saved
versions, and the image tools take version= to show an older one, erased work included. To read small writing, call get_page_region
with a rectangle in pixels of the zoom 1 part image, and a zoom for its quality.
If a result starts with a NOTICE FOR CLAUDE, relay it to the user. If an image result has
behind_latest_edit, the image may lack the page's latest edit: tell the user, as it says."""

mcp = MCPServer("onenote", instructions=INSTRUCTIONS)
_cache: CacheDir | None = None


def _index() -> SearchIndex:
    return SearchIndex(version_dir() / "FullTextSearchIndex")


_cache_lock = threading.Lock()


def _cachedir() -> CacheDir:
    global _cache
    folder = version_dir() / "cache"
    with _cache_lock:
        if _cache is None or _cache.folder != folder:
            _cache = CacheDir(folder)
        return _cache


def _iso(d: datetime | None) -> str | None:
    return d.astimezone().isoformat(timespec="seconds") if d else None


def _edited(pages: list[Page]) -> dict[str, datetime]:
    """When each page was last changed: the newer of the search index's time (written when the
    user leaves a page) and the page's own version time in the cache (written as they write)."""
    cache = _cachedir()
    out = {}
    files = cache.files_for_pages([p.id for p in pages])
    for p in pages:
        times = [t for t in (p.last_modified, cache.version_time(files[p.id]) if p.id in files else None) if t]
        if times:
            out[p.id] = max(times)
    return out


def _page_info(p: Page, edited: dict[str, datetime] | None = None) -> dict:
    edited = _edited([p]) if edited is None else edited
    return {"id": p.id, "title": p.title, "section": p.section, "notebook": p.notebook,
            "last_modified": _iso(edited.get(p.id))}


def _with_notice(*items) -> list:
    """Prepends the copier notice, and marks every dict result as stale, while the copier is not running."""
    notice = copier_notice()
    if not notice:
        return list(items)
    warning = stale_warning()
    return [notice] + [{**it, "stale_snapshot": warning} if isinstance(it, dict) else it for it in items]


def _fail(message: str):
    """Ends the call as a tool error (is_error), with the copier notice first when there is one."""
    notice = copier_notice()
    raise ToolError(f"{notice}\n\n{message}" if notice else message)


def _check_count(name: str, value: int, least: int = 1) -> None:
    if value < least:
        _fail(f"{name} must be at least {least}, not {value}.")


def _find_page(page_id: str) -> Page:
    page = _index().page(page_id)
    if page is None:
        _fail(f"No page with ID {page_id}. Use search, list_pages or recent_pages to find page IDs.")
    return page


@mcp.tool(structured_output=False)
def status() -> list:
    """Snapshot freshness and what the snapshot holds. Call when results look stale or empty."""
    idx = _index()
    pages = idx.pages()
    state = copier_state()
    return _with_notice({
        "copier_running": state["running"],
        "last_copy": state["last_copy"],
        "snapshot": str(snapshot_dir()),
        "notebooks": sorted({p.notebook for p in pages}),
        "sections": len({(p.notebook, p.section) for p in pages}),
        "pages": len(pages),
        "pages_in_cache": len(_cachedir().files_for_pages([p.id for p in pages])),
        "warnings": idx.schema_warnings,
    })


@mcp.tool(structured_output=False)
def list_sections(notebook: str = "") -> list:
    """Notebooks and their sections, with page counts and when each section was last edited.
    A short map of everything; use list_pages for the pages. notebook filters by substring."""
    pages = [p for p in _index().pages() if notebook.lower() in p.notebook.lower()]
    edited = _edited(pages)
    tree: dict[str, dict[str, list[Page]]] = {}
    for p in pages:
        tree.setdefault(p.notebook, {}).setdefault(p.section, []).append(p)
    return _with_notice({"notebooks": [
        {"notebook": nb, "sections": [
            {"section": sec, "pages": len(ps),
             "last_modified": _iso(max((edited[p.id] for p in ps if p.id in edited), default=None))}
            for sec, ps in sorted(secs.items())]}
        for nb, secs in sorted(tree.items())]})


@mcp.tool(structured_output=False)
def list_pages(notebook: str = "", section: str = "", limit: int = 200, offset: int = 0) -> list:
    """Pages grouped by notebook and section, with page IDs for the other tools.
    notebook and section filter by case-insensitive substring. If truncated, call again with
    offset set to the number of pages already seen."""
    _check_count("limit", limit)
    _check_count("offset", offset, 0)
    pages = [p for p in _index().pages()
             if notebook.lower() in p.notebook.lower() and section.lower() in p.section.lower()]
    pages.sort(key=lambda p: (p.notebook, p.section, p.title))
    shown = pages[offset:offset + limit]
    edited = _edited(shown)
    tree: dict[str, dict[str, list[str]]] = {}
    for p in shown:  # one line per page keeps the listing short
        when = edited.get(p.id)
        tree.setdefault(p.notebook, {}).setdefault(p.section, []).append(
            f"{p.title} | {p.id} | {when.astimezone():%Y-%m-%d %H:%M}" if when else f"{p.title} | {p.id} | ?")
    return _with_notice({
        "count": len(pages), "offset": offset, "shown": len(shown),
        "truncated": offset + len(shown) < len(pages),
        "page_format": "title | page ID | last edited (local time)",
        "notebooks": tree})


SINCE_HELP = ("an ISO date or time in the user's local time unless it has a zone (2026-12-07, "
              "2026-12-07T14:30), or a time ago (90s, 15m, 2h, 3d)")
_AGO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)\s*(ago)?\s*$", re.I)
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _since(since: str) -> datetime | None:
    if not since.strip():
        return None
    if m := _AGO.match(since):
        return datetime.now().astimezone() - timedelta(seconds=float(m[1]) * _UNIT[m[2][0].lower()])
    try:
        d = datetime.fromisoformat(since.strip())
    except ValueError:
        _fail(f"since must be {SINCE_HELP}, not {since!r}.")
    return d if d.tzinfo else d.astimezone()  # a time without a zone is this Mac's local time


@mcp.tool(structured_output=False)
def recent_pages(limit: int = 10, since: str = "") -> list:
    """Pages edited most recently, newest first. since keeps only pages edited then or later: an
    ISO date or time (2026-12-07, 2026-12-07T14:30, in the user's local time unless it has a
    zone) or a time ago (90s, 15m, 2h, 3d)."""
    _check_count("limit", limit)
    after = _since(since)
    pages = _index().pages()
    edited = _edited(pages)
    pages = [p for p in pages if p.id in edited and (after is None or edited[p.id] >= after)]
    pages.sort(key=lambda p: edited[p.id], reverse=True)
    out = {"pages": [_page_info(p, edited) for p in pages[:limit]]}
    if after:
        out["edited_since"] = _iso(after)
        out["count"] = len(pages)
    return _with_notice(out)


@mcp.tool(structured_output=False)
def search(query: str, limit: int = 10, handwriting: bool = True) -> list:
    """Find pages by words in their titles, typed text and handwriting. Handwriting is matched
    through OneNote's own handwriting recognition (handwriting=true, the default; false searches
    titles and typed text only). Each result has found_in, the places its words matched
    ("title", "typed", "handwriting"), and a snippet of the text around the first match; a
    handwriting snippet starts "Handwriting, OneNote's best guesses:" and shows each word's
    first guess. Ranked by how many query words a page contains, then by where they matched
    (title, then typed text, then handwriting), then by recency. Matching is case-insensitive
    substring per word. Handwriting recognition is often wrong, especially for math: a
    handwriting match only suggests the page; read it with get_page_image."""
    _check_count("limit", limit)
    hits = _index().search(query, limit, handwriting)
    edited = _edited([h.page for h in hits])
    return _with_notice({"query": query, "results": [
        {**_page_info(h.page, edited), "matched_words": h.matched_words, "found_in": h.found_in,
         "snippet": h.snippet} for h in hits]})


@mcp.tool(structured_output=False)
def get_page_text(page_id: str) -> list:
    """A page's typed text in page order (the first line is the title). Handwriting and drawings
    are not included: use get_page_image for those."""
    page = _find_page(page_id)
    lines = [text if kind == "typed" else f"[{kind}] {text}" for kind, text in _index().page_text(page)]
    return _with_notice({**_page_info(page), "text": "\n".join(lines)})


MIN_ZOOM, MAX_ZOOM = 1.0, 3.0
BASE_PPI, BASE_PART, BASE_MARGIN = 100, 1100, 40  # zoom 1: 100 px per inch, 11 in parts
MAX_PARTS_PER_CALL = 4
MAX_REGION_SIDE = 3000  # px; larger images cost many image tokens and clients shrink them anyway


def _geometry(zoom: float) -> dict:
    """Render settings for a zoom level. A part stays a letter-size slice at every zoom, so
    part numbers do not change; only the pixels per inch do."""
    return {"px_per_inch": round(BASE_PPI * zoom), "part_height": round(BASE_PART * zoom),
            "margin": round(BASE_MARGIN * zoom)}


def _check_zoom(zoom: float) -> None:
    if not MIN_ZOOM <= zoom <= MAX_ZOOM:
        _fail(f"zoom must be from {MIN_ZOOM:g} to {MAX_ZOOM:g} (1 is 100 px per inch).")


def _no_part(parts: int, part: int) -> str:
    return f"Part {part} does not exist: this page has {parts} part{'s' if parts != 1 else ''} (1 to {parts})."


def _ink_or_message(f: Path | None, meta: dict, version: int = 0):
    """The page's ink, or a result explaining why there is none."""
    if f is None:
        return None, _with_notice({**meta, "message": "This page is not in OneNote's cache on this Mac. "
                                   "Open it once in OneNote, then try again."})
    _check_count("version", version, 0)
    try:
        ink = _cachedir().page(f, version)
    except ValueError as e:
        _fail(f"No version {version} of this page: {e}. get_page_versions lists them.")
    except FileNotFoundError:
        _fail("OneNote just moved this page's cache file (out of its tmp folder). Call again.")
    if not ink.strokes:
        return None, _with_notice({**meta, "message": "This page has no ink in the cache. Try get_page_text."})
    return ink, None


BEHIND_SLACK = 60  # s; the index is often stamped a second or so after the cache's version


def _span(secs: float) -> str:
    mins = int(secs // 60)
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    return f"{h} h {m} min" if h < 48 else f"{h // 24} days"


def _drawn_time(ink):
    """When what the image shows was last changed: its newest object, not the page node, which
    OneNote does not restamp on every edit."""
    return ink.last_edit or ink.version_time


def _behind(page: Page | None, ink) -> str | None:
    """A warning when the search index records a newer edit than anything the image is drawn
    from. Either OneNote's cache on this Mac lacks the edit (it updates a page's cache when the
    page is opened on this Mac, so edits from another device can be missing), or the edit is in
    the cache in a form the server cannot read."""
    drawn = _drawn_time(ink)
    if not (page and page.last_modified and drawn):
        return None
    gap = (page.last_modified - drawn).total_seconds()
    if gap <= BEHIND_SLACK:
        return None
    return (f"This image may be missing the latest edit: the search index records an edit at "
            f"{_iso(page.last_modified)}, {_span(gap)} after the newest part of this page that could be "
            f"read from OneNote's cache ({_iso(drawn)}). Either the cache on this Mac does not have that "
            f"edit yet (OneNote updates it when the page is opened in OneNote on this Mac), or the server "
            f"could not read it. Tell the user.")


def _typed_lines(page: Page | None) -> int:
    """Typed text lines besides the title, which images do not draw."""
    if page is None:
        return 0
    lines = _index().page_text(page)
    return len(lines) - 1 if lines and lines[0][1].strip() == page.title.strip() else len(lines)


def _common_meta(ink, meta: dict, page: Page | None = None) -> dict:
    meta = {**meta, "version_time": _iso(_drawn_time(ink)), "strokes": len(ink.strokes)}
    newest = ink.version == len(ink.versions)
    if len(ink.versions) > 1 or not newest:
        meta["version"] = f"{ink.version} of {len(ink.versions)}"
    if not newest:
        meta["old_version"] = (f"This is saved version {ink.version} of {len(ink.versions)} "
                               f"({_iso(ink.version_time)}), not the current page. Ink erased later is "
                               f"still here; ink written later is not.")
    elif behind := _behind(page, ink):
        meta["behind_latest_edit"] = behind
    if n := _typed_lines(page):
        meta["typed_text"] = (f"This page also has {n} line{'s' if n != 1 else ''} of typed text that the "
                              f"images do not draw: call get_page_text.")
    missing = ink.unresolved_links + ink.misplaced_strokes
    if missing:
        meta["warning"] = f"{missing} pieces of this page could not be read from the cache; some ink may be missing."
    if ink.created:
        meta["created"] = _iso(ink.created)
    return meta


def _image_result(ink, page_meta: dict, part: int, zoom: float = 1.0, last_part: int = 0,
                  page: Page | None = None) -> list:
    header = Header(page_meta.get("title") or ink.title, ink.created)
    g = _geometry(zoom)
    *_, width, height, parts = layout(ink.strokes, g["px_per_inch"], g["part_height"], g["margin"], header=header)
    last = last_part or part
    if not 1 <= part <= parts:
        _fail(_no_part(parts, part))
    if last < part:
        _fail(f"last_part ({last}) must be at least part ({part}).")
    last = min(last, parts)
    if last - part + 1 > MAX_PARTS_PER_CALL:
        _fail(f"At most {MAX_PARTS_PER_CALL} parts per call: use last_part up to {part + MAX_PARTS_PER_CALL - 1}.")
    size = lambda k: [width, min(g["part_height"], height - (k - 1) * g["part_height"])]
    at1 = [round(v / zoom) for v in size(part)]
    meta = {**page_meta, "part": part, "parts": parts, "zoom": zoom}
    if last > part:
        meta["parts_shown"] = list(range(part, last + 1))
    meta |= {"image_size": size(part) if last == part else {str(k): size(k) for k in range(part, last + 1)},
             "region_coordinates": f"get_page_region takes x, y as pixels of a part's image at zoom 1 "
                                   f"({at1[0]} px wide), from its top-left corner"
                                   + (f"; these images are at zoom {zoom:g}, so divide their pixel positions by {zoom:g}." if zoom != 1 else "."),
             "note": "Ink plus the page title and date are drawn; other typed text and pictures are not "
                     "(see get_page_text). Each part is a letter-size slice, top to bottom."}
    if last_part > parts:
        meta["note"] += f" Part {parts} is the last part."
    out = [_common_meta(ink, meta, page)]
    for k in range(part, last + 1):
        if last > part:
            out.append(f"Part {k} of {parts}:")
        out.append(Image(data=render_part(ink.strokes, k, g["px_per_inch"], g["part_height"], header=header,
                                          margin=g["margin"]), format="png"))
    return _with_notice(*out)


@mcp.tool(structured_output=False)
def get_page_image(page_id: str, part: int = 1, zoom: float = 1.0, last_part: int = 0, version: int = 0) -> list:
    """The page's handwriting and drawings as PNGs, one letter-size part (8.5 x 11 in) per image.
    The result says how many parts the page has; request the others with part=2, 3, ...
    To get several parts in one call, set last_part: part=1, last_part=3 returns parts 1, 2 and
    3 (at most 4 per call; a last_part past the end stops at the last part), each image after a
    "Part k of N:" line. last_part=0 (default) returns only part.
    At zoom 1 (100 px per inch) a part is 1100 px tall and at least 850 px wide, wider when ink
    runs past the page's right edge. zoom (1 to 3) sharpens small writing: 1.4 is about the
    largest image Claude sees at full size, and each step up costs more image tokens; for small
    writing, get_page_region is cheaper. version_time is when what the images show was last
    changed. If the result has behind_latest_edit, the search index records a later edit that
    the images may lack. If it has typed_text, the page also has typed text the images leave out.
    version (from get_page_versions; 0, the default, is the current page) shows an older saved
    version, with ink erased since then and without ink written since."""
    _check_zoom(zoom)
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    ink, message = _ink_or_message(f, _page_info(page), version)
    if message:
        return message
    return _image_result(ink, _page_info(page), part, zoom, last_part, page)


OVERVIEW_MAX_SIDE = 1568  # px; about the largest image Claude sees without shrinking it
OVERVIEW_MAX_SCALE = 0.6  # of the zoom 1 image
OVERVIEW_GAP, OVERVIEW_LABEL = 16, 22


@mcp.tool(structured_output=False)
def get_page_overview(page_id: str, version: int = 0) -> list:
    """The whole page in one small image: every part side by side, left to right and top to
    bottom, each labelled with its part number. Use it to see a long page's layout and find
    where things are, then read them with get_page_image or get_page_region. Writing is too
    small to read reliably here. The result gives each part's position in this image and the
    scale, to turn overview pixels into get_page_region coordinates. version as in get_page_image."""
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    info = _page_info(page)
    ink, message = _ink_or_message(f, info, version)
    if message:
        return message
    header = Header(page.title or ink.title, ink.created)
    g1 = _geometry(1.0)
    *_, width1, height1, parts = layout(ink.strokes, g1["px_per_inch"], g1["part_height"], g1["margin"], header=header)
    # the column count that shows the parts largest within OVERVIEW_MAX_SIDE
    best = None
    for cols in range(1, parts + 1):
        rows = math.ceil(parts / cols)
        s = min((OVERVIEW_MAX_SIDE - (cols + 1) * OVERVIEW_GAP) / (cols * width1),
                (OVERVIEW_MAX_SIDE - rows * (OVERVIEW_GAP + OVERVIEW_LABEL) - OVERVIEW_GAP) / (rows * g1["part_height"]),
                OVERVIEW_MAX_SCALE)
        if best is None or s > best[0] + 1e-9:
            best = (s, cols, rows)
    s, cols, rows = best
    ppi = max(1, math.floor(BASE_PPI * s))  # down, so the sheet stays within OVERVIEW_MAX_SIDE
    s = ppi / BASE_PPI  # whole pixels per inch, so parts line up exactly
    pw, ph = math.floor(width1 * s), round(g1["part_height"] * s)
    tall = PILImage.open(io.BytesIO(render_window(ink.strokes, 0, 0, pw, math.ceil(height1 * s), ppi, header,
                                                  min_width_px=1.0)))
    W = cols * pw + (cols + 1) * OVERVIEW_GAP
    H = rows * (ph + OVERVIEW_LABEL + OVERVIEW_GAP) + OVERVIEW_GAP
    sheet = PILImage.new("RGB", (W, H), (236, 236, 236))
    draw = ImageDraw.Draw(sheet)
    font = _font("regular", 16)
    positions = {}
    for k in range(1, parts + 1):
        c, r = (k - 1) % cols, (k - 1) // cols
        x = OVERVIEW_GAP + c * (pw + OVERVIEW_GAP)
        y = OVERVIEW_GAP + r * (ph + OVERVIEW_LABEL + OVERVIEW_GAP) + OVERVIEW_LABEL
        piece = tall.crop((0, (k - 1) * ph, pw, min(tall.height, k * ph)))
        sheet.paste((255, 255, 255), (x, y, x + pw, y + piece.height))
        sheet.paste(piece, (x, y))
        draw.rectangle((x - 1, y - 1, x + pw, y + piece.height), outline=(160, 160, 160))
        draw.text((x, y - 4), f"Part {k}", fill=(60, 60, 60), font=font, anchor="ls")
        positions[k] = [x, y]
    buf = io.BytesIO()
    sheet.save(buf, "PNG", optimize=True)
    meta = _common_meta(ink, page=page, meta={**info, "parts": parts, "image_size": [W, H], "columns": cols,
                              "scale": round(s, 4),
                              "part_positions": {str(k): v for k, v in positions.items()},
                              "region_coordinates": f"Each part's top-left corner is at part_positions[part] in this image. "
                                                    f"For get_page_region on part k: x = (overview x - left) / {s:g}, "
                                                    f"y = (overview y - top) / {s:g}."})
    return _with_notice(meta, Image(data=buf.getvalue(), format="png"))


@mcp.tool(structured_output=False)
def get_page_region(page_id: str, part: int, x1: float, y1: float, x2: float, y2: float, zoom: float = 2.0,
                    version: int = 0) -> list:
    """A close-up of one rectangle of a page, for small or dense writing.
    Coordinates are pixels in the part image that get_page_image returns at zoom 1 (100 px per
    inch of page): x from that image's left edge, y from its top, (x1, y1) the top-left corner
    and (x2, y2) the bottom-right. If you looked at an image with a higher zoom, divide its pixel
    positions by that zoom first. y may go below this part's bottom (or above 0) to continue into
    the next (or previous) part.
    zoom (1 to 3) is the close-up's quality: the region comes back zoom times larger than in the
    zoom 1 image. A 200 x 150 px region at zoom 3 is a 600 x 450 px image.
    version as in get_page_image."""
    _check_zoom(zoom)
    if any(math.isnan(v) for v in (x1, y1, x2, y2)):
        _fail("x1, y1, x2 and y2 must be numbers.")
    if not (x2 > x1 and y2 > y1):
        _fail("Give the top-left corner as (x1, y1) and the bottom-right as (x2, y2), with x2 > x1 and y2 > y1.")
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    info = _page_info(page)
    ink, message = _ink_or_message(f, info, version)
    if message:
        return message
    header = Header(page.title or ink.title, ink.created)
    g1 = _geometry(1.0)
    *_, width1, height1, parts = layout(ink.strokes, g1["px_per_inch"], g1["part_height"], g1["margin"], header=header)
    if not 1 <= part <= parts:
        _fail(_no_part(parts, part))
    top0 = (part - 1) * g1["part_height"]
    # trim to the page, in zoom 1 pixels
    cx1, cx2 = max(0.0, x1), min(float(width1), x2)
    cy1, cy2 = max(-top0, y1), min(float(height1 - top0), y2)
    if not (cx2 > cx1 and cy2 > cy1):
        _fail(f"That rectangle is outside the page. Part {part} at zoom 1 is "
              f"{width1} x {min(g1['part_height'], height1 - top0)} px.")
    g = _geometry(zoom)
    r = g["px_per_inch"] / g1["px_per_inch"]
    w, h = round((cx2 - cx1) * r), round((cy2 - cy1) * r)
    if max(w, h) > MAX_REGION_SIDE:
        most = int(MAX_REGION_SIDE / max(cx2 - cx1, cy2 - cy1) * 10) / 10
        if most >= MIN_ZOOM:
            _fail(f"That would be a {w} x {h} px image. Use a smaller rectangle or a zoom of at most {most:g}.")
        _fail(f"That rectangle is {round(cx2 - cx1)} x {round(cy2 - cy1)} px at zoom 1, more than "
              f"{MAX_REGION_SIDE} px on a side even at zoom 1. Use a smaller rectangle, or get_page_image "
              f"or get_page_overview for large areas.")
    png = render_window(ink.strokes, round(cx1 * r), round((top0 + cy1) * r), w, h, g["px_per_inch"], header)
    meta = {**info, "part": part, "parts": parts,
            "region": {"x1": cx1, "y1": cy1, "x2": cx2, "y2": cy2}, "zoom": zoom, "image_size": [w, h],
            "note": f"Pixels of part {part}'s zoom 1 image, shown {zoom:g} times larger."
                    + (" The rectangle was trimmed to the page." if (cx1, cy1, cx2, cy2) != (x1, y1, x2, y2) else "")}
    return _with_notice(_common_meta(ink, meta, page), Image(data=png, format="png"))


def _mtime(f: Path) -> float:
    try:
        return f.stat().st_mtime
    except FileNotFoundError:  # the copier removed it
        return 0.0


def _current() -> tuple[Path, Page | None, dict] | None:
    """The page file with the newest edit, its search index page and page info."""
    cache = _cachedir()
    files = cache.page_files()
    if not files:
        return None
    # by the page's own edit time: the copier gives every file the same time when it starts
    newest: Path = max(files, key=lambda f: (cache.version_time(f) or EPOCH_1980, _mtime(f)))
    pages = _index().pages()
    ids = cache.guids_in(newest, [p.id for p in pages])
    page = next((p for p in pages if p.id in ids), None)
    meta = _page_info(page) if page else {"id": None, "title": None, "note": "Not in the search index yet."}
    # a later-edited page with no file in the snapshot: not opened on this Mac yet, or a copier
    # too old to copy cache/tmp, where OneNote keeps the page it is writing
    edited = _edited(pages)
    shown_at = edited.get(page.id) if page else cache.version_time(newest)
    later = max((p for p in pages if p.id in edited and p is not page), key=lambda p: edited[p.id], default=None)
    if later and shown_at and (edited[later.id] - shown_at).total_seconds() > BEHIND_SLACK \
            and cache.file_for_page(later.id) is None:
        meta["newer_page"] = (f"The search index shows a later edit on another page, \"{later.title}\" "
                              f"({later.section}, {_iso(edited[later.id])}), which has no file in the copier's "
                              f"snapshot of OneNote's cache, so this is the newest page that can be shown. Tell "
                              f"the user: if that page was never opened in OneNote on this Mac, opening it there "
                              f"makes it readable; if it is open there, the copier may need rebuilding and "
                              f"restarting (sh copier/build.sh).")
    return newest, page, meta


@mcp.tool(structured_output=False)
def current_page(part: int = 0, zoom: float = 1.0) -> list:
    """The page the user is writing on right now: the page in the cache with the newest edit.
    part=0 (default) returns the last part, where new writing usually is. zoom as in get_page_image.
    For only what they wrote recently, use get_page_changes."""
    _check_zoom(zoom)
    found = _current()
    if found is None:
        return _with_notice("No pages in the snapshot yet.")
    newest, page, meta = found
    ink = _cachedir().page(newest)
    meta["title"] = meta["title"] or ink.title
    if not ink.strokes:
        return _with_notice({**meta, "message": "This page has no ink in the cache yet."})
    if part == 0:
        g = _geometry(zoom)
        part = layout(ink.strokes, g["px_per_inch"], g["part_height"], g["margin"],
                      header=Header(meta.get("title") or ink.title, ink.created))[-1]
    return _image_result(ink, meta, part, zoom, page=page)


OLD_INK = (205, 205, 205)  # earlier ink in get_page_changes: light grey, for context
CHANGES_MAX_SIDE = 1568  # px; about the largest image Claude sees without shrinking it
CHANGES_PAD = 30  # zoom 1 px around the new ink
CHANGES_MIN_ZOOM = 0.6  # below this, show only the newest new ink that fits at zoom 1


@mcp.tool(structured_output=False)
def get_page_changes(page_id: str = "", since: str = "15m", zoom: float = 1.5) -> list:
    """Only the ink written (or changed) since a time, as one close-up: new ink in its colours,
    earlier ink around it light grey for context. Use it to check what the user just wrote.
    page_id defaults to the page they are writing on (as current_page). since is an ISO date or
    time in the user's local time (2026-12-07T14:30) or a time ago (90s, 15m, 2h, 3d); default
    15m. zoom (1 to 3) as in get_page_region; it is lowered when the new ink covers a large area,
    to keep the image readable whole. The result says which parts hold new ink and where, in
    get_page_region coordinates. Stroke times come from OneNote's ink containers (about one
    per stroke): ink that was moved keeps its time, ink partly erased gets the erase time."""
    _check_zoom(zoom)
    after = _since(since) or _fail(f"since must be {SINCE_HELP}.")
    if page_id:
        page = _find_page(page_id)
        f = _cachedir().file_for_page(page.id)
        info = _page_info(page)
    else:
        found = _current()
        if found is None:
            return _with_notice("No pages in the snapshot yet.")
        f, page, info = found
    ink, message = _ink_or_message(f, info)
    if message:
        return message
    return _changes_result(ink, page, info, after, zoom)


def _changes_result(ink, page: Page | None, info: dict, after: datetime, zoom: float, extra: dict | None = None) -> list:
    """get_page_changes' result: the ink changed since after, close up, other ink grey."""
    info = {**info, "title": info.get("title") or ink.title, **(extra or {})}
    new = [st for st in ink.strokes if st.time and st.time >= after]
    if not new:
        times = [st.time for st in ink.strokes if st.time]
        latest = max(times) if times else None
        changed = ink.last_edit and ink.last_edit >= after
        return _with_notice(_common_meta(ink, page=page, meta={**info, "since": _iso(after), "new_strokes": 0,
                            "message": (f"No ink on this page was written since {_iso(after)}, but the page "
                                        f"changed at {_iso(ink.last_edit)} (ink erased or moved, or typed text)."
                                        if changed else f"No ink on this page was written or changed since {_iso(after)}.")
                                       + (f" The newest ink is from {_iso(latest)}." if latest else "")}))
    header = Header(info["title"], ink.created)
    g1 = _geometry(1.0)
    scale, ox, oy, width1, height1, parts = layout(ink.strokes, g1["px_per_inch"], g1["part_height"],
                                                   g1["margin"], header=header)
    in_parts = sorted({int(((y - oy) * scale) // g1["part_height"]) + 1 for st in new for _, y in st.points})

    def box(strokes):
        xs = [(x - ox) * scale for st in strokes for x, _ in st.points]
        ys = [(y - oy) * scale for st in strokes for _, y in st.points]
        return (max(0.0, min(xs) - CHANGES_PAD), min(float(width1), max(xs) + CHANGES_PAD),
                max(0.0, min(ys) - CHANGES_PAD), min(float(height1), max(ys) + CHANGES_PAD))

    bx1, bx2, by1, by2 = box(new)
    total = len(new)
    if CHANGES_MAX_SIDE / max(bx2 - bx1, by2 - by1) < CHANGES_MIN_ZOOM:
        # Too much for one readable image: the newest strokes that fit at zoom 1, growing the box
        # one stroke at a time, newest first.
        keep, b = [], None
        for st in sorted(new, key=lambda st: st.time, reverse=True):
            one = box([st])
            nb = one if b is None else (min(b[0], one[0]), max(b[1], one[1]), min(b[2], one[2]), max(b[3], one[3]))
            if keep and max(nb[1] - nb[0], nb[3] - nb[2]) > CHANGES_MAX_SIDE:
                break
            keep.append(st)
            b = nb
        new = keep
        bx1, bx2, by1, by2 = b
    z = min(zoom, CHANGES_MAX_SIDE / max(bx2 - bx1, by2 - by1))
    ppi = max(1, math.floor(BASE_PPI * z))
    r = ppi / BASE_PPI
    w, h = max(1, round((bx2 - bx1) * r)), max(1, round((by2 - by1) * r))
    fresh = set(map(id, new))
    shown = [st if id(st) in fresh else dataclasses.replace(st, color=OLD_INK) for st in ink.strokes]
    png = render_window(shown, round(bx1 * r), round(by1 * r), w, h, ppi, header,
                        min_width_px=1.0 if r < 1 else 1 / 3)
    part = int(by1 // g1["part_height"]) + 1
    top0 = (part - 1) * g1["part_height"]
    meta = {**info, "since": _iso(after), "new_strokes": total, "of_strokes": len(ink.strokes),
            "new_ink_from": _iso(min(st.time for st in new)), "new_ink_to": _iso(max(st.time for st in new)),
            "parts_with_new_ink": in_parts, "parts": parts,
            "region": {"part": part, "x1": round(bx1, 1), "y1": round(by1 - top0, 1),
                       "x2": round(bx2, 1), "y2": round(by2 - top0, 1)},
            "zoom": round(r, 2), "image_size": [w, h],
            "note": "New ink in its colours, earlier ink light grey. region is this image's area in "
                    "get_page_region coordinates (zoom 1 pixels of that part; y can run into later parts)."
                    + (f" zoom was lowered to {r:g} so the whole area fits; call get_page_region on part of "
                       f"it for detail." if r < zoom - 1e-9 else "")}
    if len(new) < total:
        meta["shown"] = (f"The new ink covers too much for one readable image, so this shows the newest "
                         f"{len(new)} of {total} new strokes (from {meta['new_ink_from']}). The rest is in "
                         f"parts_with_new_ink: read those with get_page_image, or call again with a later since.")
    return _with_notice(_common_meta(ink, meta, page), Image(data=png, format="png"))


WATCH_POLL = 2.0  # s between looks at the snapshot
QUIET_RANGE = (5, 600)  # s
TIMEOUT_RANGE = (10, 900)  # s


def _incomplete_warning() -> str:
    per_min = max_per_minute() or 12
    return (f"This may not show every edit. OneNote writes ink to its cache a little after it appears, the "
            f"copier copies at most {per_min} times a minute (every {60 / per_min:g} s), and ink written on "
            f"another device arrives only after it syncs. The newest strokes, or ones still being written, can "
            f"be missing: if they matter, call get_page_changes again in a little while, or check with the user.")


def _watched(page_id: str) -> tuple[Path | None, Page | None, dict]:
    if page_id:
        page = _find_page(page_id)
        return _cachedir().file_for_page(page.id), page, _page_info(page)
    found = _current()
    return found if found else (None, None, {})


@mcp.tool(structured_output=False)
def wait_for_edits(page_id: str = "", quiet_seconds: float = 20, timeout_seconds: float = 120, zoom: float = 1.5) -> list:
    """Waits for the user to write, then for them to stop, and returns what they wrote or drew.
    Use it to monitor what the user is writing or drawing as they work, without polling, and to
    give just-in-time feedback: check each step of a problem as they finish it, catch a mistake
    before they build on it, or answer once they pause.
    It waits until ink on the page changes after this call starts, then until the user has not
    edited for quiet_seconds (5 to 600, default 20; raised to the copier's copy interval plus a
    little when shorter): no new edit seen for that long and the newest edit at least that old. Then it returns the change like get_page_changes (new ink in
    its colours, earlier ink grey), since the moment this call started.
    page_id: the page to watch; empty (default) follows whichever page the user is writing on.
    timeout_seconds (10 to 900, default 120): the longest it waits. It returns then with what it
    has, saying whether the user was still writing or nothing changed; call it again to keep
    watching. The result always says it may not have every edit (copy and sync delays). It
    returns at once if the copier is not running, since no edits can arrive then."""
    _check_zoom(zoom)
    if not QUIET_RANGE[0] <= quiet_seconds <= QUIET_RANGE[1]:
        _fail(f"quiet_seconds must be from {QUIET_RANGE[0]} to {QUIET_RANGE[1]}.")
    if not TIMEOUT_RANGE[0] <= timeout_seconds <= TIMEOUT_RANGE[1]:
        _fail(f"timeout_seconds must be from {TIMEOUT_RANGE[0]} to {TIMEOUT_RANGE[1]}.")
    if not copier_state()["running"]:
        return _with_notice("The copier is not running, so no new edits can reach the snapshot: nothing to "
                            "wait for. Ask the user to start it, then call again.")
    # A pause shorter than the copier's interval can fall between two copies while the user writes.
    asked = quiet_seconds
    quiet_seconds = max(quiet_seconds, 60 / (max_per_minute() or 12) + WATCH_POLL)
    started = datetime.now().astimezone()
    t0 = time.monotonic()
    deadline = t0 + timeout_seconds
    seen_edit: datetime | None = None   # the newest edit time seen so far
    changed_at: float | None = None     # when (monotonic) a newer edit was last seen
    watched = None  # (file, page, info) where the newest edit was seen
    while True:
        f, page, info = _watched(page_id)
        ink = None
        if f is not None:
            try:
                ink = _cachedir().page(f)
            except FileNotFoundError:  # moved out of cache/tmp: look again
                pass
        if ink is not None:
            times = [st.time for st in ink.strokes if st.time] + ([ink.last_edit] if ink.last_edit else [])
            newest = max(times) if times else None
            if newest and newest >= started and (seen_edit is None or newest > seen_edit
                                                 or (watched and f != watched[0])):
                seen_edit, changed_at, watched = newest, time.monotonic(), (f, page, info)
        now_wall = datetime.now().astimezone()
        # An edit time ahead of this Mac's clock (another device's) says nothing about the pause:
        # then only the time since a new edit was last seen counts.
        quiet_for = None if changed_at is None else min(
            time.monotonic() - changed_at,
            (now_wall - seen_edit).total_seconds() if seen_edit <= now_wall else float("inf"))
        timed_out = time.monotonic() >= deadline
        if quiet_for is not None and quiet_for >= quiet_seconds or timed_out:
            break
        time.sleep(max(0.0, min(WATCH_POLL, deadline - time.monotonic())))
    waited = round(time.monotonic() - t0)
    status = {"watched_since": _iso(started), "waited_seconds": waited, "quiet_seconds": quiet_seconds,
              "may_be_incomplete": _incomplete_warning()}
    if quiet_seconds > asked:
        status["quiet_note"] = (f"quiet_seconds was raised from {asked:g} to {quiet_seconds:g}: a shorter pause "
                                f"can fall between two of the copier's copies while the user is still writing.")
    if seen_edit is None:
        status["result"] = (f"No edits in {waited} s on " + (f"\"{info.get('title')}\"" if page_id else "any page")
                            + ". Call again to keep watching.")
        return _with_notice(status)
    if quiet_for is not None and quiet_for >= quiet_seconds:
        status["result"] = (f"The user edited, then paused for at least {quiet_seconds:g} s (last edit "
                            f"{_iso(seen_edit)}).")
    else:
        status["result"] = (f"The user was still writing when the wait ended after {waited} s (last edit "
                            f"{_iso(seen_edit)}): this shows their work so far. Call again to see the rest.")
    f, page, info = watched
    try:
        ink = _cachedir().page(f)
    except FileNotFoundError:
        _fail("OneNote just moved the page's cache file (out of its tmp folder). Call again.")
    return _changes_result(ink, page, info, started, zoom, status)


@mcp.tool(structured_output=False)
def get_page_versions(page_id: str, limit: int = 50) -> list:
    """A page's saved versions in OneNote's cache, newest first, with when each was saved. Pass a
    version number to get_page_image, get_page_overview or get_page_region to see that version,
    for example to find work the user erased. A version holds edits made until the next one was
    saved. Older versions can have parts missing, when the cache has not kept them (their
    results say so)."""
    _check_count("limit", limit)
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    info = _page_info(page)
    ink, message = _ink_or_message(f, info)
    if message:
        return message
    n = len(ink.versions)
    rows = [{"version": k, "saved": _iso(ink.versions[k - 1])} for k in range(n, max(0, n - limit), -1)]
    return _with_notice({**info, "versions": n, "shown": len(rows), "list": rows,
                         "note": f"Version {n} is the current page; 1 is the oldest the cache holds."})


def main() -> None:
    mcp.run("stdio")
