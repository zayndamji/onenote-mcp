"""OneNote MCP server: read-only tools over the copier's snapshot of OneNote for Mac."""

from __future__ import annotations

import io
import math
from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage, ImageDraw

from .cache import EPOCH_1980, CacheDir
from .render import Header, _font, layout, render_part, render_window
from .searchindex import Page, SearchIndex
from .snapshot import copier_notice, copier_state, snapshot_dir, stale_warning, version_dir

INSTRUCTIONS = """Reads the user's Microsoft OneNote notebooks on this Mac, read-only and fully local.
Most notes are handwritten on an iPad, so read pages as images: get_page_text only has titles and
typed text. search also matches OneNote's handwriting recognition, which finds pages but is often wrong.
Typical flow: list_sections, list_pages, recent_pages or search to find a page ID; get_page_overview
to see the whole page small; then get_page_image (part 1, 2, ...) to read it.
current_page shows what the user is writing right now. To read small writing, call get_page_region
with a rectangle in pixels of the zoom 1 part image, and a zoom for its quality.
If a result starts with a NOTICE FOR CLAUDE, relay it to the user. If an image result has
behind_latest_edit, the image may lack the page's latest edit: tell the user, as it says."""

mcp = MCPServer("onenote", instructions=INSTRUCTIONS)
_cache: CacheDir | None = None


def _index() -> SearchIndex:
    return SearchIndex(version_dir() / "FullTextSearchIndex")


def _cachedir() -> CacheDir:
    global _cache
    folder = version_dir() / "cache"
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
    pages = [p for p in _index().pages()
             if notebook.lower() in p.notebook.lower() and section.lower() in p.section.lower()]
    pages.sort(key=lambda p: (p.notebook, p.section, p.title))
    shown = pages[max(0, offset):max(0, offset) + max(0, limit)]
    edited = _edited(shown)
    tree: dict[str, dict[str, list[str]]] = {}
    for p in shown:  # one line per page keeps the listing short
        when = edited.get(p.id)
        tree.setdefault(p.notebook, {}).setdefault(p.section, []).append(
            f"{p.title} | {p.id} | {when.astimezone():%Y-%m-%d %H:%M}" if when else f"{p.title} | {p.id} | ?")
    return _with_notice({
        "count": len(pages), "offset": max(0, offset), "shown": len(shown),
        "truncated": max(0, offset) + len(shown) < len(pages),
        "page_format": "title | page ID | last edited (local time)",
        "notebooks": tree})


def _since(since: str) -> datetime | None:
    if not since:
        return None
    try:
        d = datetime.fromisoformat(since.strip())
    except ValueError:
        _fail(f"since must be an ISO date or time, like 2026-12-07 or 2026-12-07T14:30, not {since!r}.")
    return d if d.tzinfo else d.astimezone()  # a time without a zone is this Mac's local time


@mcp.tool(structured_output=False)
def recent_pages(limit: int = 10, since: str = "") -> list:
    """Pages edited most recently, newest first. since (an ISO date or time, like 2026-12-07 or
    2026-12-07T14:30, in the user's local time unless it has a zone) keeps only pages edited then
    or later."""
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


def _ink_or_message(f: Path | None, meta: dict):
    """The page's ink, or a result explaining why there is none."""
    if f is None:
        return None, _with_notice({**meta, "message": "This page is not in OneNote's cache on this Mac. "
                                   "Open it once in OneNote, then try again."})
    ink = _cachedir().page(f)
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


def _common_meta(ink, meta: dict, page: Page | None = None) -> dict:
    meta = {**meta, "version_time": _iso(_drawn_time(ink)), "strokes": len(ink.strokes)}
    if behind := _behind(page, ink):
        meta["behind_latest_edit"] = behind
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
def get_page_image(page_id: str, part: int = 1, zoom: float = 1.0, last_part: int = 0) -> list:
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
    the images may lack."""
    _check_zoom(zoom)
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    ink, message = _ink_or_message(f, _page_info(page))
    if message:
        return message
    return _image_result(ink, _page_info(page), part, zoom, last_part, page)


OVERVIEW_MAX_SIDE = 1568  # px; about the largest image Claude sees without shrinking it
OVERVIEW_MAX_SCALE = 0.6  # of the zoom 1 image
OVERVIEW_GAP, OVERVIEW_LABEL = 16, 22


@mcp.tool(structured_output=False)
def get_page_overview(page_id: str) -> list:
    """The whole page in one small image: every part side by side, left to right and top to
    bottom, each labelled with its part number. Use it to see a long page's layout and find
    where things are, then read them with get_page_image or get_page_region. Writing is too
    small to read reliably here. The result gives each part's position in this image and the
    scale, to turn overview pixels into get_page_region coordinates."""
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    info = _page_info(page)
    ink, message = _ink_or_message(f, info)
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
    ppi = max(1, round(BASE_PPI * s))
    s = ppi / BASE_PPI  # whole pixels per inch, so parts line up exactly
    pw, ph = math.ceil(width1 * s), round(g1["part_height"] * s)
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
def get_page_region(page_id: str, part: int, x1: float, y1: float, x2: float, y2: float, zoom: float = 2.0) -> list:
    """A close-up of one rectangle of a page, for small or dense writing.
    Coordinates are pixels in the part image that get_page_image returns at zoom 1 (100 px per
    inch of page): x from that image's left edge, y from its top, (x1, y1) the top-left corner
    and (x2, y2) the bottom-right. If you looked at an image with a higher zoom, divide its pixel
    positions by that zoom first. y may go below this part's bottom (or above 0) to continue into
    the next (or previous) part.
    zoom (1 to 3) is the close-up's quality: the region comes back zoom times larger than in the
    zoom 1 image. A 200 x 150 px region at zoom 3 is a 600 x 450 px image."""
    _check_zoom(zoom)
    if not (x2 > x1 and y2 > y1):
        _fail("Give the top-left corner as (x1, y1) and the bottom-right as (x2, y2), with x2 > x1 and y2 > y1.")
    page = _find_page(page_id)
    f = _cachedir().file_for_page(page.id)
    info = _page_info(page)
    ink, message = _ink_or_message(f, info)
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
        most = MAX_REGION_SIDE / max(cx2 - cx1, cy2 - cy1)
        _fail(f"That would be a {w} x {h} px image. Use a smaller rectangle "
              f"or a zoom of at most {max(1.0, int(most * 10) / 10):g}.")
    png = render_window(ink.strokes, round(cx1 * r), round((top0 + cy1) * r), w, h, g["px_per_inch"], header)
    meta = {**info, "part": part, "parts": parts,
            "region": {"x1": cx1, "y1": cy1, "x2": cx2, "y2": cy2}, "zoom": zoom, "image_size": [w, h],
            "note": f"Pixels of part {part}'s zoom 1 image, shown {zoom:g} times larger."
                    + (" The rectangle was trimmed to the page." if (cx1, cy1, cx2, cy2) != (x1, y1, x2, y2) else "")}
    return _with_notice(_common_meta(ink, meta, page), Image(data=png, format="png"))


@mcp.tool(structured_output=False)
def current_page(part: int = 0, zoom: float = 1.0) -> list:
    """The page the user is writing on right now: the page in the cache with the newest edit.
    part=0 (default) returns the last part, where new writing usually is. zoom as in get_page_image."""
    _check_zoom(zoom)
    cache = _cachedir()
    files = cache.page_files()
    if not files:
        return _with_notice("No pages in the snapshot yet.")
    # by the page's own edit time: the copier gives every file the same time when it starts
    newest: Path = max(files, key=lambda f: (cache.version_time(f) or EPOCH_1980, f.stat().st_mtime))
    ink = cache.page(newest)
    pages = _index().pages()
    ids = cache.guids_in(newest, [p.id for p in pages])
    page = next((p for p in pages if p.id in ids), None)
    meta = _page_info(page) if page else {"id": None, "title": ink.title, "note": "Not in the search index yet."}
    if not ink.strokes:
        return _with_notice({**meta, "message": "This page has no ink in the cache yet."})
    if part == 0:
        g = _geometry(zoom)
        part = layout(ink.strokes, g["px_per_inch"], g["part_height"], g["margin"],
                      header=Header(meta.get("title") or ink.title, ink.created))[-1]
    return _image_result(ink, meta, part, zoom, page=page)


def main() -> None:
    mcp.run("stdio")
