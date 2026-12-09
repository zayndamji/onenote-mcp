"""OneNote MCP server: read-only tools over the copier's snapshot of OneNote for Mac.

Every tool takes its options the same way (OPTIONS below): one meaning, one default rule and one
range per option name, checked by _check with the same messages. Pages are chosen the same way
everywhere (_resolve): a page ID, a title, or empty for the page being written."""

from __future__ import annotations

import dataclasses
import functools
import inspect
import io
import json
import math
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import anyio.from_thread
from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from PIL import Image as PILImage, ImageDraw

from .cache import EPOCH_1980, CacheDir
from .render import ADDED_INK, OLD_INK, REMOVED_INK, Header, Look, _font, layout, part_window, png, render_image, render_window
from .searchindex import Page, SearchIndex
from .snapshot import copier_notice, copier_run, copier_state, max_per_minute, snapshot_dir, stale_warning, version_dir

INSTRUCTIONS = """Reads the user's Microsoft OneNote notebooks on this Mac, read-only and fully local. Most notes
are handwritten on an iPad: read pages as images (get_page_image); get_page_text has only typed
text. search also matches OneNote's handwriting recognition, which finds pages but is often wrong.
Flow: list_sections, list_pages, recent_pages or search to find a page; get_page_overview for a
long page's layout; get_page_image (part 1, 2, ...) or get_page_region to read it. current_page,
get_page_changes and wait_for_edits follow what the user is writing; get_page_versions and
compare_versions show earlier states and erased work; get_page_activity and get_activity time
their work; export_pages saves files for them.
Shared options mean the same in every tool (status lists the ranges):
- page_id: a page ID, a title (exact, or a unique part), or "" for the page being written now.
- notebook, section: name contains (any case). since, until: an ISO date or time in the user's
  local time (2026-12-07, 2026-12-07T14:30) or a time ago (90s, 15m, 2h, 3d); until with a
  date alone means through the end of that day.
- limit (1 to 500), offset (0 up): paging; results give count, shown and truncated.
- part, last_part: letter-size slices of the page, 1 the first, -1 the last; last_part 0 means
  only part. zoom (1 to 3): 1 is 100 px per inch.
- version: 0 the current page, 1 the oldest saved version (get_page_versions).
- header (true): draw the title and date; ink "color" or "black"; pen_scale (0.25 to 4)
  multiplies stroke widths. context "grey", "hide" or "color": how unchanged ink around a
  change is drawn. Results echo the options applied.
Region coordinates are zoom 1 pixels of a part image, whatever header, ink or pen_scale.
If a result starts with NOTICE FOR CLAUDE, relay it to the user. If an image result has
behind_latest_edit, tell the user the image may lack their latest edit, as it says."""

mcp = MCPServer("onenote", instructions=INSTRUCTIONS)


def _compact(item):
    """A dict result as JSON with one top-level key per line and every value on its line: about a
    third smaller than indented JSON, with lists of numbers kept on one line."""
    if not isinstance(item, dict):
        return item
    return "{\n" + ",\n".join(f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}" for k, v in item.items()) + "\n}"


READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
# export_pages writes files, but only its own exports in a folder of its own, so it is not destructive
WRITES_FILES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def _tool(fn=None, *, annotations: ToolAnnotations = READ_ONLY):
    """Registers fn as an MCP tool: its docstring, dedented, is the description, dict results go
    out as compact JSON, and the annotations tell clients it only reads (the default). fn itself
    is unchanged, so tests and the export command call it."""
    if fn is None:
        return functools.partial(_tool, annotations=annotations)

    @functools.wraps(fn)
    def sent(*args, **kwargs):
        return [_compact(item) for item in fn(*args, **kwargs)]
    sent.__doc__ = inspect.cleandoc(fn.__doc__ or "")
    mcp.tool(structured_output=False, annotations=annotations)(sent)
    schema = mcp._tool_manager.get_tool(fn.__name__).parameters
    schema.pop("title", None)
    for prop in schema.get("properties", {}).values():  # "Page Id" for page_id says nothing new
        prop.pop("title", None)
    return fn


_cache: CacheDir | None = None
_cache_lock = threading.Lock()


def _index() -> SearchIndex:
    return SearchIndex(version_dir() / "FullTextSearchIndex")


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


# ---- options: one table, one check -------------------------------------------------------------

BASE_PPI, BASE_PART, BASE_MARGIN = 100, 1100, 40  # zoom 1: 100 px per inch, 11 in parts
MAX_PARTS_PER_CALL = 4
MAX_REGION_SIDE = 3000  # px; larger images cost many image tokens and clients shrink them anyway
CLAUDE_MAX_SIDE = 1568  # px; about the largest image Claude sees without shrinking it

# name: (lowest, highest or None). Numbers outside, and NaN, are a tool error.
BOUNDS: dict[str, tuple[float, float | None]] = {
    "limit": (1, 500), "offset": (0, None), "version": (0, None),
    "zoom": (1.0, 3.0), "pen_scale": (0.25, 4.0),
    "max_side": (400, 3000), "columns": (0, 20),
    "quiet_seconds": (5, 600), "interval_seconds": (5, 600), "timeout_seconds": (10, 900), "idle_minutes": (1, 240),
}
CHOICES: dict[str, tuple[str, ...]] = {
    "ink": ("color", "black"),        # pen colours, or all ink black
    "context": ("grey", "hide", "color"),  # earlier ink around changes
    "format": ("pdf", "png", "txt"),  # export_pages
    "mode": ("both", "interval", "quiet"),  # wait_for_edits: when a call returns
}


def _check(**values) -> None:
    for name, v in values.items():
        if name in CHOICES:
            if v not in CHOICES[name]:
                _fail(f"{name} must be one of {', '.join(repr(c) for c in CHOICES[name])}, not {v!r}.")
            continue
        lo, hi = BOUNDS[name]
        if isinstance(v, float) and math.isnan(v):
            _fail(f"{name} must be a number.")
        if hi is None and v < lo:
            _fail(f"{name} must be at least {lo:g}, not {v:g}.")
        if hi is not None and not lo <= v <= hi:
            _fail(f"{name} must be from {lo:g} to {hi:g}, not {v:g}.")


def _look(header: bool, ink: str, pen_scale: float) -> Look:
    _check(ink=ink, pen_scale=pen_scale)
    return Look(header=header, ink=ink, pen_scale=pen_scale)


def _options(**values) -> dict:
    """The options a result was made with, echoed back flat so Claude can see what applied."""
    out = {}
    for k, v in values.items():
        out |= dataclasses.asdict(v) if isinstance(v, Look) else {k: v}
    return out


# ---- choosing pages ----------------------------------------------------------------------------

_GUID = re.compile(r"^\{?[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}\}?$")
PAGE_HELP = ("a page ID (from list_pages, recent_pages or search), a page title (exact, or a unique part "
             "of one), or empty for the page the user is writing on now")


def _by_title(title: str) -> Page:
    pages = _index().pages()
    t = title.strip().lower()
    matches = [p for p in pages if p.title.strip().lower() == t] or [p for p in pages if t in p.title.lower()]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        _fail(f"No page titled {title!r}. page_id is {PAGE_HELP}.")
    shown = "; ".join(f"\"{p.title}\" ({p.notebook} / {p.section}, {p.id})" for p in matches[:8])
    _fail(f"{len(matches)} pages match {title!r}: {shown}{' ...' if len(matches) > 8 else ''}. "
          f"Pass the page ID.")


def _find_page(page_id: str) -> Page:
    if not _GUID.match(page_id.strip()):
        return _by_title(page_id)
    page = _index().page(page_id.strip())
    if page is None:
        _fail(f"No page with ID {page_id}. Use search, list_pages or recent_pages to find page IDs.")
    return page


def _resolve(page_id: str) -> tuple[Path | None, Page | None, dict]:
    """(cache file, search index page, page info) for page_id ("" is the page being written)."""
    if page_id.strip():
        page = _find_page(page_id)
        return _cachedir().file_for_page(page.id), page, _page_info(page)
    found = _current()
    if found is None:
        _fail("No pages in the snapshot yet.")
    return found


def _parse_iso(text: str) -> datetime:
    """datetime.fromisoformat, also taking a trailing Z (Python 3.10's does not)."""
    text = text.strip()
    return datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in "Zz" and len(text) > 10 else text)


def _since(since: str, name: str = "since", end_of_day: bool = False) -> datetime | None:
    """A time from an ISO date or time (local unless it has a zone) or a time ago. A date alone
    is the start of that day, or with end_of_day its end (for until)."""
    if not since.strip():
        return None
    if m := _AGO.match(since):
        return datetime.now().astimezone() - timedelta(seconds=float(m[1]) * _UNIT[m[2][0].lower()])
    try:
        d = _parse_iso(since)
    except ValueError:
        _fail(f"{name} must be {SINCE_HELP}, not {since!r}.")
    d = d if d.tzinfo else d.astimezone()  # a time without a zone is this Mac's local time
    if end_of_day and _DATE_ONLY.match(since):
        d += timedelta(days=1, microseconds=-1)
    return d


SINCE_HELP = ("an ISO date or time in the user's local time unless it has a zone (2026-12-07, "
              "2026-12-07T14:30), or a time ago (90s, 15m, 2h, 3d)")
_AGO = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?|d|days?)\s*(ago)?\s*$", re.I)
_UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DATE_ONLY = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\s*$")


def _select(notebook: str, section: str, since: str) -> tuple[list[Page], dict[str, datetime], datetime | None]:
    """Pages matching the shared filters (substrings, edited at or after since), with edit times."""
    after = _since(since)
    pages = [p for p in _index().pages()
             if notebook.lower() in p.notebook.lower() and section.lower() in p.section.lower()]
    edited = _edited(pages)
    if after:
        pages = [p for p in pages if p.id in edited and edited[p.id] >= after]
    return pages, edited, after


def _paged(items: list, limit: int, offset: int) -> tuple[list, dict]:
    _check(limit=limit, offset=offset)
    shown = items[offset:offset + limit]
    return shown, {"count": len(items), "offset": offset, "shown": len(shown),
                   "truncated": offset + len(shown) < len(items)}


# ---- tools: finding pages ----------------------------------------------------------------------

@_tool
def status() -> list:
    """Copier state (running, last copy, copies a minute), what the snapshot holds, and every
    option's range and choices. Call when results look stale or empty."""
    idx = _index()
    pages = idx.pages()
    state = copier_state()
    return _with_notice({
        "copier_running": state["running"],
        "last_copy": state["last_copy"],
        "copies_per_minute": max_per_minute(),
        "copier_run": copier_run() if state["running"] else {},
        "snapshot": str(snapshot_dir()),
        "notebooks": sorted({p.notebook for p in pages}),
        "sections": len({(p.notebook, p.section) for p in pages}),
        "pages": len(pages),
        "pages_in_cache": len(_cachedir().files_for_pages([p.id for p in pages])),
        "option_ranges": {k: [lo, hi] for k, (lo, hi) in BOUNDS.items()},
        "option_choices": CHOICES,
        "warnings": idx.schema_warnings,
    })


@_tool
def list_sections(notebook: str = "") -> list:
    """Notebooks and their sections, with page counts and last edits: the quickest map of
    everything. Shared: notebook."""
    pages, edited, _ = _select(notebook, "", "")
    tree: dict[str, dict[str, list[Page]]] = {}
    for p in pages:
        tree.setdefault(p.notebook, {}).setdefault(p.section, []).append(p)
    return _with_notice({"notebooks": [
        {"notebook": nb, "sections": [
            {"section": sec, "pages": len(ps),
             "last_modified": _iso(max((edited[p.id] for p in ps if p.id in edited), default=None))}
            for sec, ps in sorted(secs.items())]}
        for nb, secs in sorted(tree.items())]})


@_tool
def list_pages(notebook: str = "", section: str = "", since: str = "", limit: int = 200, offset: int = 0) -> list:
    """Pages grouped by notebook and section, one "title | page ID | last edited" line each, sorted by
    title. Shared: notebook, section, since, limit (default 200), offset."""
    pages, edited, after = _select(notebook, section, since)
    pages.sort(key=lambda p: (p.notebook, p.section, p.title))
    shown, paging = _paged(pages, limit, offset)
    tree: dict[str, dict[str, list[str]]] = {}
    for p in shown:  # one line per page keeps the listing short
        when = edited.get(p.id)
        tree.setdefault(p.notebook, {}).setdefault(p.section, []).append(
            f"{p.title} | {p.id} | {when.astimezone():%Y-%m-%d %H:%M}" if when else f"{p.title} | {p.id} | ?")
    out = {**paging, "page_format": "title | page ID | last edited (local time)", "notebooks": tree}
    if after:
        out["edited_since"] = _iso(after)
    return _with_notice(out)


@_tool
def recent_pages(notebook: str = "", section: str = "", since: str = "", limit: int = 10, offset: int = 0) -> list:
    """Pages edited most recently, newest first. Shared: notebook, section, since, limit (default
    10), offset."""
    pages, edited, after = _select(notebook, section, since)
    pages = sorted((p for p in pages if p.id in edited), key=lambda p: edited[p.id], reverse=True)
    shown, paging = _paged(pages, limit, offset)
    out = {**paging, "pages": [_page_info(p, edited) for p in shown]}
    if after:
        out["edited_since"] = _iso(after)
    return _with_notice(out)


@_tool
def search(query: str, notebook: str = "", section: str = "", since: str = "", handwriting: bool = True,
           limit: int = 10, offset: int = 0) -> list:
    """Find pages by words in their titles, typed text and, with handwriting=true (default), OneNote's
    handwriting recognition. Each result has found_in ("title", "typed", "handwriting") and a
    snippet. Ranked by words matched, then where, then recency; each word matches as a
    case-insensitive substring. Handwriting recognition is often wrong, especially for math: confirm
    a handwriting match with get_page_image. Shared: notebook, section, since, limit (default 10),
    offset."""
    _check(limit=limit, offset=offset)
    pages, edited, _ = _select(notebook, section, since)
    allowed = {p.id for p in pages}
    hits = [h for h in _index().search(query, 10 ** 6, handwriting) if h.page.id in allowed]
    shown, paging = _paged(hits, limit, offset)
    return _with_notice({"query": query, **paging, "results": [
        {**_page_info(h.page, edited), "matched_words": h.matched_words, "found_in": h.found_in,
         "snippet": h.snippet} for h in shown]})


@_tool
def get_page_text(page_id: str = "") -> list:
    """A page's typed text in page order (the first line is the title). Handwriting is not included:
    read it with get_page_image. Shared: page_id."""
    _, page, info = _resolve(page_id)
    if page is None:
        return _with_notice({**info, "message": "This page is not in the search index yet, so it has no text."})
    lines = [text if kind == "typed" else f"[{kind}] {text}" for kind, text in _index().page_text(page)]
    return _with_notice({**info, "text": "\n".join(lines)})


# ---- images --------------------------------------------------------------------------------------

def _geometry(zoom: float) -> dict:
    """Render settings for a zoom level. A part stays a letter-size slice at every zoom, so
    part numbers do not change; only the pixels per inch do."""
    return {"px_per_inch": round(BASE_PPI * zoom), "part_height": round(BASE_PART * zoom),
            "margin": round(BASE_MARGIN * zoom)}


def _part_number(part: int, parts: int, name: str = "part") -> int:
    """1 is the first part, -1 the last; 0 and numbers past either end are errors."""
    k = part if part > 0 else parts + 1 + part
    if part == 0 or not 1 <= k <= parts:
        _fail(f"{'Part' if name == 'part' else name} {part} does not exist: this page has {parts} "
              f"part{'s' if parts != 1 else ''} (1 to {parts}, or -1 to -{parts} from the end).")
    return k


def _ink_or_message(f: Path | None, meta: dict, version: int = 0):
    """The page's ink, or a result explaining why there is none."""
    _check(version=version)
    if f is None:
        return None, _with_notice({**meta, "message": "This page is not in OneNote's cache on this Mac. "
                                   "Open it once in OneNote, then try again."})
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
    return (f"The search index records an edit at {_iso(page.last_modified)}, {_span(gap)} after the newest ink "
            f"here ({_iso(drawn)}), so this may miss it. Tell the user: an edit from another device reaches "
            f"this Mac when the page is opened in OneNote here; otherwise the server could not read it.")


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
        meta["old_version"] = (f"Saved version {ink.version} of {len(ink.versions)} ({_iso(ink.version_time)}), "
                               f"not the current page: with ink erased since, without ink written since.")
    elif behind := _behind(page, ink):
        meta["behind_latest_edit"] = behind
    if n := _typed_lines(page):
        meta["typed_text"] = f"{n} typed line{'s' if n != 1 else ''} not drawn: see get_page_text"
    missing = ink.unresolved_links + ink.misplaced_strokes
    if missing:
        meta["warning"] = f"{missing} piece{'s' if missing != 1 else ''} of this page unreadable in the cache: some ink may be missing"
    if ink.created:
        meta["created"] = _iso(ink.created)
    return meta


def _header(info: dict, ink) -> Header:
    return Header(info.get("title") or ink.title, ink.created)


def _image_result(ink, info: dict, page: Page | None, part: int, last_part: int, zoom: float, look: Look,
                  version: int) -> list:
    header = _header(info, ink)
    g = _geometry(zoom)
    *_, width, height, parts = layout(ink.strokes, g["px_per_inch"], g["part_height"], g["margin"], header=header)
    first = _part_number(part, parts)
    last = first if last_part == 0 else min(parts, last_part) if last_part > 0 else _part_number(last_part, parts, "last_part")
    if last < first:
        _fail(f"last_part ({last_part}) must be at or after part ({part}).")
    if last - first + 1 > MAX_PARTS_PER_CALL:
        _fail(f"At most {MAX_PARTS_PER_CALL} parts per call: use last_part up to {first + MAX_PARTS_PER_CALL - 1}.")
    size = lambda k: [width, min(g["part_height"], height - (k - 1) * g["part_height"])]
    meta = {**info, "part": first, "parts": parts}
    if last > first:
        meta["parts_shown"] = list(range(first, last + 1))
    meta |= {"image_size": size(first) if last == first else {str(k): size(k) for k in range(first, last + 1)},
             "zoom1_size": [round(v / zoom) for v in size(first)],  # get_page_region's coordinate space
             "options": _options(zoom=zoom, version=version, look=look)}
    out = [_common_meta(ink, meta, page)]
    for k in range(first, last + 1):
        if last > first:
            out.append(f"Part {k} of {parts}:")
        window = part_window(ink.strokes, k, g["px_per_inch"], g["part_height"], header, g["margin"])
        out.append(Image(data=render_window(ink.strokes, *window, g["px_per_inch"], header, look=look), format="png"))
    return _with_notice(*out)


@_tool
def get_page_image(page_id: str = "", part: int = 1, last_part: int = 0, zoom: float = 1.0, version: int = 0,
                   header: bool = True, ink: str = "color", pen_scale: float = 1.0) -> list:
    """A page's handwriting and drawings as PNGs, one letter-size part (8.5 x 11 in) per image; the
    result's parts is how many there are, and last_part returns up to 4 in one call. At zoom 1 a
    part is 1100 px tall and at least 850 wide (zoom1_size); 1.4 is about the largest Claude sees
    unshrunk; for small writing get_page_region is cheaper. Result flags: behind_latest_edit (a
    newer edit may be missing), typed_text (typed lines the image leaves out), warning (unreadable
    pieces). Shared: page_id, part, last_part, zoom (default 1), version, header, ink, pen_scale."""
    _check(zoom=zoom)
    look = _look(header, ink, pen_scale)
    f, page, info = _resolve(page_id)
    ink_, message = _ink_or_message(f, info, version)
    if message:
        return message
    return _image_result(ink_, info, page, part, last_part, zoom, look, version)


@_tool
def current_page(part: int = -1, last_part: int = 0, zoom: float = 1.0, version: int = 0, header: bool = True,
                 ink: str = "color", pen_scale: float = 1.0) -> list:
    """The page the user is writing on now (the newest edit), last part first: get_page_image with
    page_id "" and part -1. For only the new ink, use get_page_changes. Shared: part (default -1),
    last_part, zoom, version, header, ink, pen_scale."""
    return get_page_image("", part, last_part, zoom, version, header, ink, pen_scale)


OVERVIEW_MAX_SCALE = 0.6  # of the zoom 1 image
OVERVIEW_GAP, OVERVIEW_LABEL = 16, 22


@_tool
def get_page_overview(page_id: str = "", max_side: int = CLAUDE_MAX_SIDE, columns: int = 0, version: int = 0,
                      header: bool = True, ink: str = "color", pen_scale: float = 1.0) -> list:
    """The whole page in one small image, its parts side by side and numbered, to see the layout and
    find things (writing may be too small to read). part_positions and scale turn its pixels into
    get_page_region coordinates: x = (x - left) / scale, y = (y - top) / scale. max_side (400 to
    3000, default 1568) bounds the image; columns (0 to 20, 0 picks the best). Shared: page_id,
    version, header, ink, pen_scale."""
    _check(max_side=max_side, columns=columns)
    look = _look(header, ink, pen_scale)
    f, page, info = _resolve(page_id)
    ink_, message = _ink_or_message(f, info, version)
    if message:
        return message
    hd = _header(info, ink_)
    g1 = _geometry(1.0)
    *_, width1, height1, parts = layout(ink_.strokes, g1["px_per_inch"], g1["part_height"], g1["margin"], header=hd)

    def fit(cols: int) -> float:
        rows = math.ceil(parts / cols)
        return min((max_side - (cols + 1) * OVERVIEW_GAP) / (cols * width1),
                   (max_side - rows * (OVERVIEW_GAP + OVERVIEW_LABEL) - OVERVIEW_GAP) / (rows * g1["part_height"]),
                   OVERVIEW_MAX_SCALE)

    cols = min(columns, parts) if columns else max(range(1, parts + 1), key=lambda c: (fit(c), -c))
    rows = math.ceil(parts / cols)
    s = fit(cols)
    if s <= 0:
        _fail(f"{parts} parts do not fit in {max_side} px with {cols} columns: raise max_side or change columns.")
    ppi = max(1, math.floor(BASE_PPI * s))  # down, so the sheet stays within max_side
    s = ppi / BASE_PPI  # whole pixels per inch, so parts line up exactly
    pw, ph = math.floor(width1 * s), round(g1["part_height"] * s)
    tall = render_image(ink_.strokes, 0, 0, pw, math.ceil(height1 * s), ppi, hd, min_width_px=1.0, look=look)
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
    meta = _common_meta(ink_, page=page, meta={**info, "parts": parts, "image_size": [W, H], "columns": cols,
                        "scale": round(s, 4),
                        "part_positions": {str(k): v for k, v in positions.items()},
                        "options": _options(max_side=max_side, columns=columns, version=version, look=look)})
    return _with_notice(meta, Image(data=png(sheet), format="png"))


@_tool
def get_page_region(x1: float, y1: float, x2: float, y2: float, page_id: str = "", part: int = 1,
                    zoom: float = 2.0, version: int = 0, header: bool = True, ink: str = "color",
                    pen_scale: float = 1.0) -> list:
    """A close-up of one rectangle of a page, for small or dense writing. (x1, y1) is the top-left
    and (x2, y2) the bottom-right corner, in zoom 1 pixels of the part image (divide a zoomed
    image's pixels by its zoom); y can run into the next or previous part. zoom (1 to 3, default 2)
    enlarges it, at most 3000 px a side. Shared: page_id, part, zoom, version, header, ink,
    pen_scale."""
    _check(zoom=zoom)
    look = _look(header, ink, pen_scale)
    if any(math.isnan(v) for v in (x1, y1, x2, y2)):
        _fail("x1, y1, x2 and y2 must be numbers.")
    if not (x2 > x1 and y2 > y1):
        _fail("Give the top-left corner as (x1, y1) and the bottom-right as (x2, y2), with x2 > x1 and y2 > y1.")
    f, page, info = _resolve(page_id)
    ink_, message = _ink_or_message(f, info, version)
    if message:
        return message
    hd = _header(info, ink_)
    g1 = _geometry(1.0)
    *_, width1, height1, parts = layout(ink_.strokes, g1["px_per_inch"], g1["part_height"], g1["margin"], header=hd)
    part = _part_number(part, parts)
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
        if most >= BOUNDS["zoom"][0]:
            _fail(f"That would be a {w} x {h} px image. Use a smaller rectangle or a zoom of at most {most:g}.")
        _fail(f"That rectangle is {round(cx2 - cx1)} x {round(cy2 - cy1)} px at zoom 1, more than "
              f"{MAX_REGION_SIDE} px on a side even at zoom 1. Use a smaller rectangle, or get_page_image "
              f"or get_page_overview for large areas.")
    data = render_window(ink_.strokes, round(cx1 * r), round((top0 + cy1) * r), w, h, g["px_per_inch"], hd, look=look)
    meta = {**info, "part": part, "parts": parts,
            "region": {"x1": cx1, "y1": cy1, "x2": cx2, "y2": cy2}, "image_size": [w, h],
            "options": _options(zoom=zoom, version=version, look=look)}
    if (cx1, cy1, cx2, cy2) != (x1, y1, x2, y2):
        meta["trimmed"] = "the rectangle was trimmed to the page"
    return _with_notice(_common_meta(ink_, meta, page), Image(data=data, format="png"))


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


# ---- changes, watching, versions ----------------------------------------------------------------

CHANGES_PAD = 30  # zoom 1 px around the new ink
CHANGES_MIN_ZOOM = 0.6  # below this, show only the newest new ink that fits at zoom 1


def _closeup(strokes, focus, info: dict, ink, zoom: float, look: Look, page=None) -> dict:
    """One image of the area around the focus strokes (a subset of strokes, by identity), drawing
    all of strokes as given: layout, cropping, lowering zoom to fit, and when the focus covers too
    much for a readable image, keeping its newest strokes that fit at zoom 1. The layout (origin,
    size, parts) is page's, default strokes, so region coordinates and parts match the page's
    images even when strokes leaves some ink out."""
    hd = _header(info, ink)
    g1 = _geometry(1.0)
    scale, ox, oy, width1, height1, parts = layout(strokes if page is None else page, g1["px_per_inch"],
                                                   g1["part_height"], g1["margin"], header=hd)
    in_parts = sorted({int(((y - oy) * scale) // g1["part_height"]) + 1 for st in focus for _, y in st.points})

    def box(group):
        xs = [(x - ox) * scale for st in group for x, _ in st.points]
        ys = [(y - oy) * scale for st in group for _, y in st.points]
        return (max(0.0, min(xs) - CHANGES_PAD), min(float(width1), max(xs) + CHANGES_PAD),
                max(0.0, min(ys) - CHANGES_PAD), min(float(height1), max(ys) + CHANGES_PAD))

    shown_focus = list(focus)
    bx1, bx2, by1, by2 = box(shown_focus)
    if CLAUDE_MAX_SIDE / max(bx2 - bx1, by2 - by1) < CHANGES_MIN_ZOOM:
        # Too much for one readable image: the newest strokes that fit at zoom 1, growing the box
        # one stroke at a time, newest first.
        keep, b = [], None
        for st in sorted(shown_focus, key=lambda st: st.time or EPOCH_1980, reverse=True):
            one = box([st])
            nb = one if b is None else (min(b[0], one[0]), max(b[1], one[1]), min(b[2], one[2]), max(b[3], one[3]))
            if keep and max(nb[1] - nb[0], nb[3] - nb[2]) > CLAUDE_MAX_SIDE:
                break
            keep.append(st)
            b = nb
        shown_focus = keep
        bx1, bx2, by1, by2 = b
    z = min(zoom, CLAUDE_MAX_SIDE / max(bx2 - bx1, by2 - by1))
    ppi = max(1, math.floor(BASE_PPI * z))
    r = ppi / BASE_PPI
    w, h = max(1, round((bx2 - bx1) * r)), max(1, round((by2 - by1) * r))
    data = render_window(strokes, round(bx1 * r), round(by1 * r), w, h, ppi, hd,
                         min_width_px=1.0 if r < 1 else 1 / 3, look=look, origin=(ox, oy))
    part = int(by1 // g1["part_height"]) + 1
    top0 = (part - 1) * g1["part_height"]
    return {"png": data, "shown": shown_focus, "parts": parts, "in_parts": in_parts, "zoom": round(r, 2),
            "lowered": r < zoom - 1e-9, "image_size": [w, h],
            "region": {"part": part, "x1": round(bx1, 1), "y1": round(by1 - top0, 1),
                       "x2": round(bx2, 1), "y2": round(by2 - top0, 1)}}


CONTEXT_NOTE = {"grey": "light grey", "hide": "left out", "color": "in its colours"}


def _with_context(strokes, focus_ids: set[int], context: str) -> list:
    """strokes with every one not in focus drawn as context says."""
    if context == "hide":
        return [st for st in strokes if id(st) in focus_ids]
    if context == "grey":
        return [st if id(st) in focus_ids else dataclasses.replace(st, color=OLD_INK) for st in strokes]
    return list(strokes)


def _changes_result(ink, page: Page | None, info: dict, after: datetime, zoom: float, context: str, look: Look,
                    extra: dict | None = None) -> list:
    """get_page_changes' result: the ink changed since after, close up, other ink as context says."""
    info = {**info, "title": info.get("title") or ink.title, **(extra or {})}
    opts = _options(zoom=zoom, context=context, look=look)
    new = [st for st in ink.strokes if st.time and st.time >= after]
    if not new:
        times = [st.time for st in ink.strokes if st.time]
        latest = max(times) if times else None
        changed = ink.last_edit and ink.last_edit >= after
        return _with_notice(_common_meta(ink, page=page, meta={**info, "since": _iso(after), "new_strokes": 0,
                            "message": (f"No ink on this page was written since {_iso(after)}, but the page "
                                        f"changed at {_iso(ink.last_edit)} (ink erased or moved, or typed text)."
                                        if changed else f"No ink on this page was written or changed since {_iso(after)}.")
                                       + (f" The newest ink is from {_iso(latest)}." if latest else ""),
                            "options": opts}))
    # _with_context keeps the new strokes themselves, so they are the focus in every context
    c = _closeup(_with_context(ink.strokes, set(map(id, new)), context), new, info, ink, zoom, look, ink.strokes)
    meta = {**info, "since": _iso(after), "new_strokes": len(new), "of_strokes": len(ink.strokes),
            "new_ink_from": _iso(min(st.time for st in c["shown"])), "new_ink_to": _iso(max(st.time for st in new)),
            "parts_with_new_ink": c["in_parts"], "parts": c["parts"], "region": c["region"], "zoom": c["zoom"],
            "image_size": c["image_size"], "options": opts}
    if c["lowered"]:
        meta["zoom_lowered"] = f"to {c['zoom']:g} to fit: get_page_region on part of region shows more detail"
    if len(c["shown"]) < len(new):
        meta["shown"] = (f"newest {len(c['shown'])} of {len(new)} new strokes (too many for one image): the rest "
                         f"are in parts_with_new_ink, or call again with a later since")
    return _with_notice(_common_meta(ink, meta, page), Image(data=c["png"], format="png"))


@_tool
def get_page_changes(page_id: str = "", since: str = "15m", zoom: float = 1.5, context: str = "grey",
                     header: bool = True, ink: str = "color", pen_scale: float = 1.0) -> list:
    """Only the ink written or changed since a time, as one close-up, with earlier ink as context
    says. Use it to check what the user just wrote. since defaults to 15m. The result gives the
    parts with new ink and the image's region in get_page_region coordinates; when the new ink is
    too large for one readable image it shows the newest strokes that fit (shown). Moved ink keeps
    its time; partly erased ink gets the erase time. Shared: page_id, since, zoom (default 1.5,
    lowered to fit), context, header, ink, pen_scale."""
    _check(zoom=zoom, context=context)
    look = _look(header, ink, pen_scale)
    after = _since(since) or _fail(f"since must be {SINCE_HELP}.")
    f, page, info = _resolve(page_id)
    ink_, message = _ink_or_message(f, info)
    if message:
        return message
    return _changes_result(ink_, page, info, after, zoom, context, look)


WATCH_POLL = 2.0  # s between looks at the snapshot
PROGRESS_EVERY = 10.0  # s between progress notifications while waiting


def _progress(ctx: Context | None, done: float, total: float, message: str) -> None:
    """Sends a progress notification from a tool running in the SDK's worker thread, so clients
    can show the wait and do not time it out. Does nothing outside a request (tests, export)."""
    if ctx is None:
        return
    try:
        anyio.from_thread.run(ctx.report_progress, round(done), total, message)
    except Exception:  # no request, no event loop, or the client went away: progress is optional
        pass


def _incomplete_warning() -> str:
    per_min = max_per_minute() or 12
    return (f"may miss the newest strokes: OneNote writes its cache a moment late, the copier copies every "
            f"{60 / per_min:g} s, and iPad ink arrives after it syncs")


def _cursor(cursor: str, start: datetime) -> tuple[datetime, datetime]:
    """(report ink from, pauses already reported up to) from a cursor a result gave, or start."""
    if not cursor.strip():
        return start, start
    try:
        since, paused = (_parse_iso(x) for x in cursor.strip().split("|"))
    except ValueError:
        _fail("cursor must be the cursor a wait_for_edits result gave, passed back unchanged (or empty).")
    return since, paused


def _make_cursor(since: datetime, paused: datetime) -> str:
    return f"{since.isoformat(timespec='microseconds')}|{paused.isoformat(timespec='microseconds')}"


@_tool
def wait_for_edits(page_id: str = "", mode: str = "both", interval_seconds: float = 30, quiet_seconds: float = 20,
                   timeout_seconds: float = 120, cursor: str = "", zoom: float = 1.5, context: str = "grey",
                   header: bool = True, ink: str = "color", pen_scale: float = 1.0, ctx: Context | None = None) -> list:
    """Watches the user write and returns what they wrote or drew (like get_page_changes), to
    follow their work and give just-in-time feedback: check each step as they go, catch a mistake
    before they build on it, answer when they pause. Call it again and again, passing back the
    result's cursor, so nothing written between calls is missed.
    mode says when a call returns: "interval" every interval_seconds while there is new ink (no
    empty updates), "quiet" when the user pauses for quiet_seconds after writing, "both" (default)
    whichever comes first. The result's trigger says which: "interval", "pause", "timeout", or
    "copier_stopped" (it returns early then, with any ink seen so far).
    interval_seconds (5 to 600, default 30) and quiet_seconds (5 to 600, default 20) are raised to
    the copier's copy interval plus 2 s when shorter. timeout_seconds (10 to 900, default 120) is
    the longest wait (it can run one 2 s poll over), with progress notifications meanwhile.
    cursor: "" starts from now; otherwise the cursor from the last result, which carries on from
    where it ended and reports a pause only once. Returns at once if the copier is not running or
    the page is not cached. It may miss the newest strokes (copy and sync delays). Shared: page_id ("" follows the page being written),
    zoom (default 1.5), context, header, ink, pen_scale."""
    _check(mode=mode, interval_seconds=interval_seconds, quiet_seconds=quiet_seconds,
           timeout_seconds=timeout_seconds, zoom=zoom, context=context)
    look = _look(header, ink, pen_scale)
    if not copier_state()["running"]:
        return _with_notice("The copier is not running, so no new edits can reach the snapshot: nothing to "
                            "wait for. Ask the user to start it, then call again.")
    if page_id.strip():
        f, _, info = _resolve(page_id)
        if f is None:
            return _with_notice({**info, "message": "This page is not in OneNote's cache on this Mac, so its edits "
                                 "cannot be seen. Open it once in OneNote, then call again."})
    started = datetime.now().astimezone()
    since, paused_upto = _cursor(cursor, started)
    # A gap shorter than the copier's interval can fall between two copies while the user writes.
    least = 60 / (max_per_minute() or 12) + WATCH_POLL
    asked = {"interval_seconds": interval_seconds, "quiet_seconds": quiet_seconds}
    interval_seconds, quiet_seconds = max(interval_seconds, least), max(quiet_seconds, least)
    t0 = time.monotonic()
    deadline = t0 + timeout_seconds
    next_mark = t0 + interval_seconds
    seen: datetime | None = None   # the newest edit time seen in this call
    seen_at: float | None = None   # when (monotonic) it was seen
    trigger, watched, newest = "timeout", None, None
    noted = t0  # when progress was last reported
    while True:
        try:
            f, page, info = _resolve(page_id)
        except ToolError:  # no pages yet
            f, page, info = None, None, {}
        ink_ = None
        if f is not None:
            try:
                ink_ = _cachedir().page(f)
            except FileNotFoundError:  # moved out of cache/tmp: look again
                pass
        fresh = False
        if ink_ is not None:
            times = [st.time for st in ink_.strokes if st.time] + ([ink_.last_edit] if ink_.last_edit else [])
            newest = max(times) if times else None
            if newest and (seen is None or newest > seen or (watched and f != watched[0])):
                seen, seen_at = newest, time.monotonic()
            fresh = bool(newest and newest >= since)
            if fresh or watched is None:
                watched = (f, page, info)
        now = datetime.now().astimezone()
        mono = time.monotonic()
        if mode in ("quiet", "both") and newest and newest > paused_upto:
            # Paused: no newer edit seen for quiet_seconds, and the newest edit that old. An edit
            # time ahead of this Mac's clock (another device's) leaves only the first test.
            idle = min(mono - seen_at if seen_at else float("inf"),
                       (now - newest).total_seconds() if newest <= now else float("inf"))
            if idle >= quiet_seconds:
                trigger = "pause"
                break
        if mode in ("interval", "both") and mono >= next_mark:
            if fresh:
                trigger = "interval"
                break
            next_mark += interval_seconds  # nothing new at this mark: wait for the next
        if mono >= deadline:
            break
        if not copier_state()["running"]:
            trigger = "copier_stopped"
            break
        if mono - noted >= PROGRESS_EVERY:
            noted = mono
            _progress(ctx, mono - t0, timeout_seconds, f"watching; last edit {_iso(newest)}" if newest
                      else "watching; no edits yet")
        wake = min(deadline, next_mark) if mode != "quiet" else deadline
        time.sleep(max(0.0, min(WATCH_POLL, wake - time.monotonic())))
    waited = round(time.monotonic() - t0)
    status = {"mode": mode, "trigger": trigger, "waited_seconds": waited, "since": _iso(since),
              "may_be_incomplete": _incomplete_warning()}
    for k, v in asked.items():
        used = interval_seconds if k == "interval_seconds" else quiet_seconds
        if (mode != "quiet" or k == "quiet_seconds") and (mode != "interval" or k == "interval_seconds"):
            status[k] = used
            if used > v:
                status[k + "_note"] = (f"raised from {v:g}: a shorter gap can fall between two of the copier's "
                                       f"copies while the user is still writing")
    reported = newest if newest and newest >= since else None
    status["cursor"] = _make_cursor(reported + timedelta(seconds=1) if reported else since,
                                    newest if trigger == "pause" else paused_upto)
    if trigger == "copier_stopped":
        status["result"] = ("The copier stopped during the wait, so new edits no longer reach the snapshot. Ask the "
                            "user to start it, then call again with the cursor."
                            + (" The ink seen before it stopped is below." if reported else ""))
        if not reported:
            return _with_notice(status)
    elif trigger == "pause":
        status["result"] = f"The user paused for at least {quiet_seconds:g} s (last edit {_iso(newest)})."
    elif trigger == "interval":
        status["result"] = (f"{interval_seconds:g} s update while the user writes (last edit {_iso(newest)}). "
                            "Call again with the cursor to keep following.")
    elif reported:
        status["result"] = (f"The user was still writing when the wait ended after {waited} s (last edit "
                            f"{_iso(newest)}). Call again with the cursor to see the rest.")
    else:
        status["result"] = (f"No edits in {waited} s on " + (f"\"{info.get('title')}\"" if page_id.strip() else "any page")
                            + ". Call again with the cursor to keep watching.")
        return _with_notice(status)
    f, page, info = watched
    try:
        ink_ = _cachedir().page(f)
    except FileNotFoundError:
        _fail("OneNote just moved the page's cache file (out of its tmp folder). Call again.")
    return _changes_result(ink_, page, info, since, zoom, context, look, status)


@_tool
def get_page_versions(page_id: str = "", limit: int = 50, offset: int = 0) -> list:
    """A page's saved versions, newest first, with save times. Pass a number as version to the image
    tools (to see erased work) or to compare_versions. A version holds edits until the next save;
    old versions can miss pieces the cache no longer has. Shared: page_id, limit (default 50),
    offset."""
    _check(limit=limit, offset=offset)
    f, page, info = _resolve(page_id)
    if f is None:
        return _ink_or_message(f, info)[1]
    try:
        versions = _cachedir().versions(f)  # without drawing the page
    except FileNotFoundError:
        _fail("OneNote just moved this page's cache file (out of its tmp folder). Call again.")
    if not versions:
        return _with_notice({**info, "message": "This page has no saved versions in the cache."})
    n = len(versions)
    rows = [{"version": k, "saved": _iso(versions[k - 1])} for k in range(n, 0, -1)]
    shown, paging = _paged(rows, limit, offset)
    return _with_notice({**info, "versions": n, **paging, "list": shown,
                         "note": f"Version {n} is the current page; 1 is the oldest the cache holds."})


@_tool
def compare_versions(from_version: int, to_version: int = 0, page_id: str = "", zoom: float = 1.5,
                     context: str = "grey", header: bool = True, ink: str = "color", pen_scale: float = 1.0) -> list:
    """What changed between two saved versions, as one close-up: ink the later version added in
    green, ink it no longer has (erased) in red, moved ink as both, unchanged ink as context says.
    Use it to see what the user erased or rewrote. from_version and to_version are numbers from
    get_page_versions (to_version 0, the default, is the current page), in either order. Typed text
    is not compared. Shared: page_id, zoom (default 1.5, lowered to fit), context, header, ink (red
    and green stay), pen_scale."""
    _check(version=from_version, zoom=zoom, context=context)
    _check(version=to_version)
    look = _look(header, ink, pen_scale)
    f, page, info = _resolve(page_id)
    first, message = _ink_or_message(f, info, from_version)
    if message:
        return message
    second, message = _ink_or_message(f, info, to_version)
    if message:
        return message
    if first.version == second.version:
        _fail(f"from_version and to_version are both version {first.version}: pick two different versions.")
    old, new = (first, second) if first.version < second.version else (second, first)
    key = lambda st: tuple(st.points)
    old_keys, new_keys = {key(st) for st in old.strokes}, {key(st) for st in new.strokes}
    added = [dataclasses.replace(st, color=ADDED_INK) for st in new.strokes if key(st) not in old_keys]
    removed = [dataclasses.replace(st, color=REMOVED_INK) for st in old.strokes if key(st) not in new_keys]
    kept = [st for st in new.strokes if key(st) in old_keys]
    meta = {**info, "from_version": old.version, "from_saved": _iso(old.version_time),
            "to_version": new.version, "to_saved": _iso(new.version_time), "versions": len(new.versions),
            "added_strokes": len(added), "removed_strokes": len(removed), "unchanged_strokes": len(kept),
            "options": _options(zoom=zoom, context=context, look=look)}
    if not added and not removed:
        meta["message"] = "No ink differs between these versions (typed text and pictures are not compared)."
        return _with_notice(_common_meta(new, meta, page))
    changes = added + removed
    # laid out over both versions' ink, so erased ink beyond the newer page is drawn too
    c = _closeup(_with_context(kept, set(), context) + removed + added, changes, info, new, zoom, look,
                 new.strokes + removed)
    meta |= {"parts_with_changes": c["in_parts"], "parts": c["parts"], "region": c["region"], "zoom": c["zoom"],
             "image_size": c["image_size"],
             "colors": f"green added, red erased (moved ink: both), unchanged {CONTEXT_NOTE[context]}"}
    if c["lowered"]:
        meta["zoom_lowered"] = f"to {c['zoom']:g} to fit"
    if len(c["shown"]) < len(changes):
        meta["shown"] = (f"{len(c['shown'])} of {len(changes)} changed strokes (too many for one image): the rest "
                         f"are in parts_with_changes, or compare versions closer together")
    common = _common_meta(new, meta, page)
    common.pop("old_version", None)
    return _with_notice(common, Image(data=c["png"], format="png"))


def _sessions(strokes: list, idle: float, part_of) -> list[dict]:
    """Work sessions from stroke times, oldest first."""
    timed = sorted((st for st in strokes if st.time), key=lambda st: st.time)
    out: list[dict] = []
    for st in timed:
        if out and (st.time - out[-1]["_end"]).total_seconds() <= idle:
            cur = out[-1]
            cur["_active"] += (st.time - cur["_end"]).total_seconds()
            cur["_end"] = st.time
            cur["strokes"] += 1
            cur["_parts"].add(part_of(st))
        else:
            out.append({"_start": st.time, "_end": st.time, "_active": 0.0, "strokes": 1, "_parts": {part_of(st)}})
    return [{"start": _iso(s["_start"]), "end": _iso(s["_end"]), "active_minutes": round(s["_active"] / 60, 1),
             "strokes": s["strokes"], "parts": sorted(s["_parts"])} for s in out]


def _window(since: str, until: str) -> tuple[datetime | None, datetime | None]:
    after, before = _since(since), _since(until, "until", end_of_day=True)
    if after and before and before <= after:
        _fail(f"until ({_iso(before)}) must be after since ({_iso(after)}).")
    return after, before


def _activity(ink, info: dict, after, before, idle_minutes: float) -> dict:
    """One page's sessions and totals within [after, before]."""
    hd = _header(info, ink)
    g1 = _geometry(1.0)
    scale, _, oy, *_ = layout(ink.strokes, g1["px_per_inch"], g1["part_height"], g1["margin"], header=hd)
    part_of = lambda st: int(((st.points[0][1] - oy) * scale) // g1["part_height"]) + 1
    inside = [st for st in ink.strokes if st.time and (after is None or st.time >= after)
              and (before is None or st.time <= before)]
    sessions = _sessions(inside, idle_minutes * 60, part_of)
    by_day: dict[str, float] = {}
    for s in sessions:
        day = s["start"][:10]
        by_day[day] = round(by_day.get(day, 0) + s["active_minutes"], 1)
    return {"strokes": len(inside), "active_minutes": round(sum(s["active_minutes"] for s in sessions), 1),
            "first": sessions[0]["start"] if sessions else None, "last": sessions[-1]["end"] if sessions else None,
            "by_day": by_day, "sessions": sessions}


@_tool
def get_page_activity(page_id: str = "", since: str = "", until: str = "", idle_minutes: float = 10,
                      limit: int = 50, offset: int = 0) -> list:
    """When the user worked on a page: writing sessions (start, end, active minutes, strokes, parts),
    newest first, and minutes per day. Use it for "how long did I spend on this", "when did I do
    problem 3", or timing a practice exam. A session ends after idle_minutes (1 to 240, default 10)
    without ink; active minutes count writing time within sessions. Stroke times are when ink was
    written or last changed; fully erased ink leaves no trace. Shared: page_id, since, until, limit
    (default 50, of sessions), offset."""
    _check(idle_minutes=idle_minutes, limit=limit, offset=offset)
    after, before = _window(since, until)
    f, page, info = _resolve(page_id)
    ink_, message = _ink_or_message(f, info)
    if message:
        return message
    act = _activity(ink_, info, after, before, idle_minutes)
    shown, paging = _paged(act.pop("sessions")[::-1], limit, offset)
    return _with_notice({**info, "since": _iso(after), "until": _iso(before), **act, "sessions": shown,
                         "session_paging": paging, "options": _options(idle_minutes=idle_minutes)})


@_tool
def get_activity(notebook: str = "", section: str = "", since: str = "1d", until: str = "", idle_minutes: float = 10,
                 limit: int = 10, offset: int = 0) -> list:
    """What the user worked on across pages in a time: each page's active minutes, strokes and 5
    newest sessions, most active first, and minutes per day. Use it for "what did I do today", a
    study log, or time per course. idle_minutes as in get_page_activity. Reads each page edited in
    the time (about 1 s for long ones). Shared: notebook, section, since (default 1d), until, limit
    (default 10), offset."""
    _check(idle_minutes=idle_minutes, limit=limit, offset=offset)
    after, before = _window(since, until)
    pages, edited, _ = _select(notebook, section, "")
    cache = _cachedir()
    files = cache.files_for_pages([p.id for p in pages])
    # only pages whose newest edit is in the window can hold strokes from it
    candidates = [p for p in pages if p.id in files and (after is None or (edited.get(p.id) and edited[p.id] >= after))]
    rows, by_day, skipped = [], {}, []
    for p in candidates:
        try:
            ink_ = cache.page(files[p.id])
        except (ValueError, FileNotFoundError):
            skipped.append(p.title)
            continue
        info = _page_info(p, edited)
        act = _activity(ink_, info, after, before, idle_minutes)
        if not act["strokes"]:
            continue
        for day, m in act["by_day"].items():
            by_day[day] = round(by_day.get(day, 0) + m, 1)
        act["sessions"] = act["sessions"][::-1][:5]
        rows.append({**info, **act})
    rows.sort(key=lambda r: (r["active_minutes"], r["strokes"]), reverse=True)
    shown, paging = _paged(rows, limit, offset)
    out = {"since": _iso(after), "until": _iso(before), **paging,
           "active_minutes": round(sum(r["active_minutes"] for r in rows), 1),
           "strokes": sum(r["strokes"] for r in rows), "by_day": dict(sorted(by_day.items())),
           "pages": shown, "options": _options(idle_minutes=idle_minutes)}
    if skipped:
        out["unreadable"] = skipped
    return _with_notice(out)


# ---- export --------------------------------------------------------------------------------------

EXPORT_FOLDER = Path.home() / "OneNote Exports"
EXPORT_MANIFEST = ".onenote-export.json"
ONENOTE_CONTAINER = "Library/Containers/com.microsoft.onenote.mac"  # in the home folder
PDF_QUALITY = 90  # JPEG quality inside the PDF (Pillow stores RGB pages as JPEG)


def _export_folder(folder: str) -> Path:
    p = Path(folder).expanduser() if folder.strip() else EXPORT_FOLDER
    if not p.is_absolute():
        _fail("folder must be an absolute path or start with ~ (default ~/OneNote Exports).")
    p = p.resolve()
    home = Path.home().resolve()
    if p != home and home not in p.parents:
        _fail(f"folder must be inside the home folder ({home}).")
    for no in ((home / ONENOTE_CONTAINER).resolve(), snapshot_dir().resolve()):
        if p == no or no in p.parents:
            _fail("folder must not be inside OneNote's data or the copier's snapshot: those are never written to.")
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        _fail(f"Can't create {p}: {e.strerror}. macOS may not let this app write there (Desktop, Documents and "
              f"Downloads need permission); the default ~/OneNote Exports works.")
    return p


def _safe(name: str) -> str:
    name = re.sub(r"[/:\\\x00-\x1f]", "-", name).strip(" .")
    return (name or "Untitled")[:120]


def _export_pages(pages: list[Page], folder: Path, fmt: str, one_file: bool, name: str, only_changed: bool,
                  zoom: float, version: int, look: Look) -> dict:
    t0 = time.monotonic()
    edited = _edited(pages)
    cache = _cachedir()
    files = cache.files_for_pages([p.id for p in pages])
    mpath = folder / EXPORT_MANIFEST
    try:
        manifest = json.loads(mpath.read_text())
    except (OSError, ValueError):
        manifest = {}
    done = manifest.setdefault("pages", {})  # "page id format" -> what was written for it
    key = json.dumps(_options(format=fmt, one_file=one_file, zoom=zoom, version=version, look=look), sort_keys=True)
    # file names as written (cleaned, and APFS ignores case): pages that would share one get an ID suffix
    names: dict[tuple, int] = {}
    def name_key(p: Page) -> tuple:
        return tuple(_safe(x).casefold() for x in (p.notebook, p.section, p.title))
    for p in pages:
        names[name_key(p)] = names.get(name_key(p), 0) + 1
    g = _geometry(zoom)
    report = {"written": [], "unchanged": 0, "not_in_cache": [], "no_ink": [], "removed_old_files": 0}
    when = {p.id: _iso(edited.get(p.id)) for p in pages}

    def stem(p: Page) -> Path:
        base = _safe(p.title) + (f" ({p.id[:8]})" if names[name_key(p)] > 1 else "")
        return folder / _safe(p.notebook) / _safe(p.section) / base

    def parts_of(p: Page):
        """The page's part images, or None (and noted in the report) when it has no ink."""
        if p.id not in files:
            report["not_in_cache"].append(p.title)
            return None
        try:
            ink_ = cache.page(files[p.id], version)
        except (ValueError, FileNotFoundError):
            report["no_ink"].append(p.title)
            return None
        if not ink_.strokes:
            report["no_ink"].append(p.title)
            return None
        hd = Header(p.title or ink_.title, ink_.created)
        n = layout(ink_.strokes, g["px_per_inch"], g["part_height"], g["margin"], header=hd)[-1]
        return (render_image(ink_.strokes, *part_window(ink_.strokes, k, g["px_per_inch"], g["part_height"], hd,
                                                        g["margin"]), g["px_per_inch"], hd, look=look)
                for k in range(1, n + 1))

    def entry(p: Page) -> str:
        return f"{p.id} {fmt}"

    def unchanged(p: Page) -> bool:
        d = done.get(entry(p))
        return (only_changed and d is not None and d.get("last_modified") == when[p.id] and d.get("options") == key
                and bool(d.get("files")) and all(Path(x).exists() for x in d["files"]))

    def record(p: Page, out: list[Path]) -> None:
        """Notes what was written for p, and removes the files its last export there wrote that this
        one did not (parts past a page's new end, or names from an old title)."""
        old = done.get(entry(p), {}).get("files", [])
        done[entry(p)] = {"title": p.title, "last_modified": when[p.id], "options": key, "files": [str(x) for x in out]}
        report["written"] += [str(x) for x in out]
        for x in set(old) - {str(y) for y in out}:
            stale = Path(x)
            if folder in stale.parents and stale.is_file():
                stale.unlink()
                report["removed_old_files"] += 1

    if one_file:
        if fmt == "png":
            _fail("one_file works with format \"pdf\" or \"txt\"; PNG is one file per part.")
        default = "OneNote export" if only_changed else f"OneNote export {datetime.now():%Y-%m-%d %H%M}"
        target = folder / ((_safe(name) if name.strip() else default) + "." + fmt)
        whole = manifest.setdefault("one_files", {})  # file -> the pages in it and the options
        prior = whole.get(str(target), {})
        if only_changed and target.exists() and prior.get("options") == key and prior.get("pages") == when:
            report["unchanged"] = len(pages)
        elif fmt == "txt":
            idx = _index()
            target.write_text("\n\n".join(f"# {p.title}\n({p.notebook} / {p.section}, {when[p.id]})\n\n"
                                          + "\n".join(t for _, t in idx.page_text(p)) for p in pages) + "\n")
            report["written"] = [str(target)]
        else:
            first = True
            for p in pages:
                for im in parts_of(p) or ():
                    im.save(target, "PDF", resolution=g["px_per_inch"], quality=PDF_QUALITY, append=not first)
                    first = False
            report["written"] = [str(target)] if not first else []
        if report["written"]:
            whole[str(target)] = {"options": key, "pages": when}
    else:
        for p in pages:
            if unchanged(p):
                report["unchanged"] += 1
                continue
            base = stem(p)
            base.parent.mkdir(parents=True, exist_ok=True)
            if fmt == "txt":
                out = [base.with_suffix(".txt")]
                out[0].write_text(f"{p.title}\n({p.notebook} / {p.section}, {when[p.id]})\n\n"
                                  + "\n".join(t for _, t in _index().page_text(p)) + "\n")
                record(p, out)
                continue
            imgs = parts_of(p)
            if imgs is None:
                continue
            out = []
            for k, im in enumerate(imgs, 1):
                if fmt == "pdf":
                    path = base.with_suffix(".pdf")
                    im.save(path, "PDF", resolution=g["px_per_inch"], quality=PDF_QUALITY, append=k > 1)
                    if k == 1:
                        out.append(path)
                else:
                    path = base.parent / f"{base.name} - part {k}.png"
                    im.save(path, "PNG", optimize=True)
                    out.append(path)
            record(p, out)
    manifest["updated"] = _iso(datetime.now())
    mpath.write_text(json.dumps(manifest, indent=1))
    report["seconds"] = round(time.monotonic() - t0, 1)
    if not report["removed_old_files"]:
        del report["removed_old_files"]
    return report


@_tool(annotations=WRITES_FILES)
def export_pages(page_ids: list[str] | None = None, notebook: str = "", section: str = "", since: str = "",
                 all_pages: bool = False, limit: int = 50, offset: int = 0, format: str = "pdf", folder: str = "",
                 one_file: bool = False, name: str = "", only_changed: bool = False, zoom: float = 1.5,
                 version: int = 0, header: bool = True, ink: str = "color", pen_scale: float = 1.0) -> list:
    """Saves pages as files for the user: pdf (a PDF page per part), png (an image per part) or txt
    (typed text). Use it when they want copies to keep, print, share or back up. Pages: page_ids
    (IDs or titles), and/or notebook, section and since (which narrow page_ids); all_pages=true for
    everything. folder (default ~/OneNote Exports, inside the home folder) gets notebook/section
    subfolders; one_file=true writes one PDF or txt file named name. only_changed=true skips pages
    unchanged since the last export there with the same options (with one_file, the whole file,
    named "OneNote export" unless name is given), and re-exporting a page removes its old files
    there that are no longer needed (parts past its end, an old title's). Shared:
    limit (default 50), offset, zoom (default 1.5), version, header, ink, pen_scale."""
    _check(limit=limit, offset=offset, format=format, zoom=zoom, version=version)
    look = _look(header, ink, pen_scale)
    if page_ids:
        pages = []
        for pid in page_ids:
            _, page, info = _resolve(pid)
            if page is None:
                _fail(f"The page being written ({info.get('title')}) is not in the search index yet: pass its title later.")
            if page not in pages:
                pages.append(page)
        if notebook or section or since:  # filters narrow named pages, as everywhere
            allowed = {p.id for p in _select(notebook, section, since)[0]}
            pages = [p for p in pages if p.id in allowed]
    else:
        if not (notebook or section or since or all_pages):
            _fail("Say which pages: page_ids, or at least one of notebook, section or since, or all_pages=true.")
        pages, _, _ = _select(notebook, section, since)
        pages.sort(key=lambda p: (p.notebook, p.section, p.title))
    shown, paging = _paged(pages, limit, offset)
    out_folder = _export_folder(folder)
    try:
        report = _export_pages(shown, out_folder, format, one_file, name, only_changed, zoom, version, look)
    except PermissionError as e:
        _fail(f"macOS did not allow writing to {e.filename or out_folder}. Use another folder; the default "
              f"~/OneNote Exports works.")
    files = report.pop("written")
    return _with_notice({"folder": str(out_folder), **paging, "files_written": len(files), "files": files[:50],
                         **({"files_note": f"{len(files) - 50} more not listed"} if len(files) > 50 else {}),
                         **report,
                         "options": _options(format=format, one_file=one_file, only_changed=only_changed, zoom=zoom,
                                             version=version, look=look)})


def main() -> None:
    mcp.run("stdio")
