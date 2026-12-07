"""OneNote MCP server: read-only tools over the copier's snapshot of OneNote for Mac."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer

from .cache import CacheDir
from .render import Header, layout, render_part, render_window
from .searchindex import SearchIndex
from .snapshot import copier_notice, copier_state, snapshot_dir, stale_warning, version_dir

INSTRUCTIONS = """Reads the user's Microsoft OneNote notebooks on this Mac, read-only and fully local.
Most notes are handwritten on an iPad, so read pages with get_page_image: search and get_page_text
only see page titles and typed text, not handwriting.
Typical flow: list_pages, recent_pages or search to find a page ID, then get_page_image (part 1, 2, ...).
current_page shows what the user is writing right now. To read small writing, call get_page_region
with a rectangle in pixels of the zoom 1 part image you looked at, and a zoom for its quality.
If a result starts with a NOTICE FOR CLAUDE, relay it to the user."""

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
    return d.isoformat(timespec="seconds") if d else None


def _page_info(p) -> dict:
    return {"id": p.id, "title": p.title, "section": p.section, "notebook": p.notebook,
            "last_modified": _iso(p.last_modified)}


def _with_notice(*items) -> list:
    """Prepends the copier notice, and marks every dict result as stale, while the copier is not running."""
    notice = copier_notice()
    if not notice:
        return list(items)
    warning = stale_warning()
    return [notice] + [{**it, "stale_snapshot": warning} if isinstance(it, dict) else it for it in items]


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
        "cache_files": len(_cachedir().files()),
        "warnings": idx.schema_warnings,
    })


@mcp.tool(structured_output=False)
def list_pages(notebook: str = "", section: str = "", limit: int = 200) -> list:
    """Notebooks, sections and pages, with page IDs for the other tools.
    notebook and section filter by case-insensitive substring."""
    pages = [p for p in _index().pages()
             if notebook.lower() in p.notebook.lower() and section.lower() in p.section.lower()]
    pages.sort(key=lambda p: (p.notebook, p.section, p.title))
    return _with_notice({"count": len(pages), "truncated": len(pages) > limit,
                         "pages": [_page_info(p) for p in pages[:limit]]})


@mcp.tool(structured_output=False)
def recent_pages(limit: int = 10) -> list:
    """Pages edited most recently, newest first (by the search index, which updates on page switch)."""
    pages = sorted(_index().pages(), key=lambda p: p.last_modified.timestamp() if p.last_modified else 0, reverse=True)
    return _with_notice({"pages": [_page_info(p) for p in pages[:limit]]})


@mcp.tool(structured_output=False)
def search(query: str, limit: int = 10) -> list:
    """Find pages by words in their titles or typed text (handwriting is not searched).
    Ranked by how many query words a page contains."""
    hits = _index().search(query, limit)
    return _with_notice({"query": query, "results": [
        {**_page_info(p), "matched_words": n, "snippet": snip} for p, n, snip in hits]})


@mcp.tool(structured_output=False)
def get_page_text(page_id: str) -> list:
    """A page's typed text in page order (the first line is the title). Handwriting and drawings
    are not included: use get_page_image for those."""
    idx = _index()
    page = idx.page(page_id)
    if page is None:
        return _with_notice(f"No page with ID {page_id}. Use search or list_pages to find page IDs.")
    lines = [text if kind == "typed" else f"[{kind}] {text}" for kind, text in idx.page_text(page)]
    return _with_notice({**_page_info(page), "text": "\n".join(lines)})


MIN_ZOOM, MAX_ZOOM = 1.0, 3.0
BASE_PPI, BASE_PART, BASE_MARGIN = 100, 1100, 40  # zoom 1: 8.5 x 11 in at 100 px per inch


def _geometry(zoom: float) -> dict:
    """Render settings for a zoom level. A part stays a letter-size slice at every zoom, so
    part numbers do not change; only the pixels per inch do."""
    return {"px_per_inch": round(BASE_PPI * zoom), "part_height": round(BASE_PART * zoom),
            "margin": round(BASE_MARGIN * zoom)}


def _zoom_error(zoom: float) -> str | None:
    if not MIN_ZOOM <= zoom <= MAX_ZOOM:
        return f"zoom must be from {MIN_ZOOM:g} to {MAX_ZOOM:g} (1 is 100 px per inch)."
    return None


def _image_result(ink, page_meta: dict, part: int, zoom: float = 1.0) -> list:
    if not ink.strokes:
        return _with_notice({**page_meta, "message": "This page has no ink in the cache. Try get_page_text."})
    header = Header(page_meta.get("title") or ink.title, ink.created)
    g = _geometry(zoom)
    *_, width, height, parts = layout(ink.strokes, g["px_per_inch"], g["part_height"], g["margin"], header=header)
    if not 1 <= part <= parts:
        return _with_notice({**page_meta, "parts": parts,
                             "error": f"Part {part} does not exist: this page has {parts} part{'s' if parts != 1 else ''} "
                                      f"(1 to {parts})."})
    size = [width, min(g["part_height"], height - (part - 1) * g["part_height"])]
    at1 = [round(v / zoom) for v in size]
    meta = {**page_meta, "part": part, "parts": parts, "zoom": zoom, "image_size": size,
            "region_coordinates": f"get_page_region takes x, y as pixels of this part's image at zoom 1 "
                                  f"({at1[0]} x {at1[1]}), from its top-left corner"
                                  + (f"; this image is at zoom {zoom:g}, so divide its pixel positions by {zoom:g}." if zoom != 1 else "."),
            "version_time": _iso(ink.version_time), "strokes": len(ink.strokes),
            "note": "Ink plus the page title and date are drawn; other typed text and pictures are not "
                    "(see get_page_text). "
                    "Each part is a letter-size slice, top to bottom."}
    missing = ink.unresolved_links + ink.misplaced_strokes
    if missing:
        meta["warning"] = f"{missing} pieces of this page could not be read from the cache; some ink may be missing."
    if ink.created:
        meta["created"] = _iso(ink.created.astimezone())
    png = render_part(ink.strokes, part, g["px_per_inch"], g["part_height"], header=header, margin=g["margin"])
    return _with_notice(meta, Image(data=png, format="png"))


@mcp.tool(structured_output=False)
def get_page_image(page_id: str, part: int = 1, zoom: float = 1.0) -> list:
    """The page's handwriting and drawings as a PNG, one letter-size part at a time.
    The result says how many parts the page has; request the others with part=2, 3, ...
    zoom (1 to 3) sharpens small writing: 1 is 100 px per inch (850 x 1100 px), 1.4 is about the
    largest image Claude sees at full size, and each step up costs more image tokens."""
    if err := _zoom_error(zoom):
        return _with_notice(err)
    page = _index().page(page_id)
    if page is None:
        return _with_notice(f"No page with ID {page_id}. Use search or list_pages to find page IDs.")
    f = _cachedir().file_for_page(page.id)
    if f is None:
        return _with_notice({**_page_info(page), "message": "This page is not in OneNote's cache on this Mac. "
                             "Open it once in OneNote, then try again."})
    return _image_result(_cachedir().page(f), _page_info(page), part, zoom)


MAX_REGION_SIDE = 3000  # px; larger regions cost many image tokens and clients shrink them anyway


@mcp.tool(structured_output=False)
def get_page_region(page_id: str, part: int, x1: float, y1: float, x2: float, y2: float, zoom: float = 2.0) -> list:
    """A close-up of one rectangle of a page, for small or dense writing.
    Coordinates are pixels in the part image that get_page_image returns at zoom 1 (850 px per
    8.5 in of page): x from that image's left edge, y from its top, (x1, y1) the top-left corner
    and (x2, y2) the bottom-right. If you looked at an image with a higher zoom, divide its pixel
    positions by that zoom first. y may go below this part's bottom (or above 0) to continue into
    the next (or previous) part.
    zoom (1 to 4) is the close-up's quality: the region comes back zoom times larger than in the
    zoom 1 image. A 200 x 150 px region at zoom 3 is a 600 x 450 px image."""
    if not 1 <= zoom <= 4:
        return _with_notice("zoom must be from 1 to 4 (the region comes back zoom times larger than at zoom 1).")
    if not (x2 > x1 and y2 > y1):
        return _with_notice("Give the top-left corner as (x1, y1) and the bottom-right as (x2, y2), with x2 > x1 and y2 > y1.")
    page = _index().page(page_id)
    if page is None:
        return _with_notice(f"No page with ID {page_id}. Use search or list_pages to find page IDs.")
    f = _cachedir().file_for_page(page.id)
    if f is None:
        return _with_notice({**_page_info(page), "message": "This page is not in OneNote's cache on this Mac. "
                             "Open it once in OneNote, then try again."})
    ink = _cachedir().page(f)
    if not ink.strokes:
        return _with_notice({**_page_info(page), "message": "This page has no ink in the cache. Try get_page_text."})
    header = Header(page.title or ink.title, ink.created)
    g1 = _geometry(1.0)
    *_, width1, height1, parts = layout(ink.strokes, g1["px_per_inch"], g1["part_height"], g1["margin"], header=header)
    if not 1 <= part <= parts:
        return _with_notice({**_page_info(page), "parts": parts,
                             "error": f"Part {part} does not exist: this page has {parts} part{'s' if parts != 1 else ''} (1 to {parts})."})
    top0 = (part - 1) * g1["part_height"]
    # clamp to the page, in zoom 1 pixels
    cx1, cx2 = max(0.0, x1), min(float(width1), x2)
    cy1, cy2 = max(-top0, y1), min(float(height1 - top0), y2)
    if not (cx2 > cx1 and cy2 > cy1):
        return _with_notice({**_page_info(page), "error": f"That rectangle is outside the page. Part {part} at zoom 1 "
                             f"is {width1} x {min(g1['part_height'], height1 - top0)} px."})
    g = _geometry(zoom)
    r = g["px_per_inch"] / g1["px_per_inch"]
    w, h = round((cx2 - cx1) * r), round((cy2 - cy1) * r)
    if max(w, h) > MAX_REGION_SIDE:
        most = MAX_REGION_SIDE / max(cx2 - cx1, cy2 - cy1)
        return _with_notice({**_page_info(page), "error": f"That would be a {w} x {h} px image. Use a smaller rectangle "
                             f"or a zoom of at most {max(1.0, int(most * 10) / 10):g}."})
    png = render_window(ink.strokes, round(cx1 * r), round((top0 + cy1) * r), w, h, g["px_per_inch"], header)
    meta = {**_page_info(page), "part": part, "parts": parts,
            "region": {"x1": cx1, "y1": cy1, "x2": cx2, "y2": cy2}, "zoom": zoom, "image_size": [w, h],
            "note": f"Pixels of part {part}'s zoom 1 image, shown {zoom:g} times larger."
                    + (" The rectangle was trimmed to the page." if (cx1, cy1, cx2, cy2) != (x1, y1, x2, y2) else ""),
            "version_time": _iso(ink.version_time)}
    missing = ink.unresolved_links + ink.misplaced_strokes
    if missing:
        meta["warning"] = f"{missing} pieces of this page could not be read from the cache; some ink may be missing."
    return _with_notice(meta, Image(data=png, format="png"))


@mcp.tool(structured_output=False)
def current_page(part: int = 0, zoom: float = 1.0) -> list:
    """The page the user is writing on right now: the most recently changed page in the cache.
    part=0 (default) returns the last part, where new writing usually is. zoom as in get_page_image."""
    if err := _zoom_error(zoom):
        return _with_notice(err)
    cache = _cachedir()
    files = cache.page_files()
    if not files:
        return _with_notice("No pages in the snapshot yet.")
    newest: Path = max(files, key=lambda f: f.stat().st_mtime)
    ink = cache.page(newest)
    pages = _index().pages()
    ids = cache.guids_in(newest, [p.id for p in pages])
    page = next((p for p in pages if p.id in ids), None)
    meta = _page_info(page) if page else {"id": None, "title": ink.title, "note": "Not in the search index yet."}
    if part == 0 and ink.strokes:
        g = _geometry(zoom)
        part = layout(ink.strokes, g["px_per_inch"], g["part_height"], g["margin"],
                      header=Header(meta.get("title") or ink.title, ink.created))[-1]
    return _image_result(ink, meta, part or 1, zoom)


def main() -> None:
    mcp.run("stdio")
