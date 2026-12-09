"""OneNote for Mac's working cache (15.0/cache): one heap file per page, decoded to ink strokes.

Layout (worked out from the cache, see README "How it works"):
- Objects are MS-ONESTORE ObjectSpaceObjectPropSets. Larger ones sit behind a record header
  [u32 size rounded up to 8][u32 JCID].
- The ID index is (u32 CompactID, u32 v) pairs scattered through the file:
  v & 3 == 3: v & ~3 is the record header offset (object starts 8 bytes later).
  otherwise:  offset = (v >> 15) * 8, size = ((v >> 8) & 0x7F) * 8, low byte a type tag.
  An ID can have several locations (one per saved version); the highest offset is the newest.
- Each page node copy (JCID 0x6000B) is a saved version, stamped with LastModifiedTime
  (seconds since 1980). Walking links from the newest one gives the current page.
- Strokes: InkPath holds x, y and pressure runs (start value plus deltas, 1/100 mm).
  The stroke's first link is its stroke properties: InkColor (COLORREF), InkWidth (float32).
- Position: a stroke's page position is its InkPath coordinates plus the OffsetFromParent
  (float32, half-inches) of every object on the way down from the page. Most ink containers
  have offset 0 and page coordinates; moved ink and ink stored in local coordinates do not.
"""

from __future__ import annotations

import re
import struct
import threading
import uuid
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from pathlib import Path

from .onestore import Bad, Obj, decode_ink_path, parse_object

JCID_PAGE = 0x6000B
# A property only page nodes have (seen on every page node record and on no other record type).
# Small pages store every object without a record header, so this is how their page
# nodes are found.
PAGE_MARK = 0x24001D5F
INKPATH = 0x1C00340B
INKCOLOR = 0x1400340F
INKWIDTH = 0x1400340D
INKDIMENSIONS = 0x1C00340A
LAST_MODIFIED = 0x14001D7A
CACHED_TITLE = 0x1C001CF3
CREATED = 0x14001D09  # CreationTimeStamp, seconds since 1980: the earliest on a page is its date
OFFSET_HORIZ = 0x14001C14  # OffsetFromParentHoriz, float32 half-inches
OFFSET_VERT = 0x14001C15
HALF_INCH = 1270  # 1/100 mm
DEFAULT_WIDTH = 75.0  # 1/100 mm
EPOCH_1980 = datetime(1980, 1, 1, tzinfo=timezone.utc)
# A page's file stores the page GUID (from the search index) as a 16-byte value after its
# length, u32 16. Reading those values maps every page to its file in one pass.
GUID_VALUE = re.compile(rb"\x10\x00\x00\x00(?=(.{16}))", re.S)


@dataclass
class Stroke:
    points: list[tuple[int, int]]  # 1/100 mm
    color: tuple[int, int, int]
    width: float  # 1/100 mm, the pen width at half pressure
    pressure: list[float] | None = None  # per point, 0 to 1; None when the pen recorded none
    # When it was written or last changed: the LastModifiedTime of the nearest object above it,
    # normally its own ink container (OneNote makes about one per stroke; ink containers have no
    # CreationTimeStamp, and moving ink does not change LastModifiedTime). None when unknown.
    time: datetime | None = None


@dataclass
class PageInk:
    file: str
    title: str | None
    version_time: datetime | None
    strokes: list[Stroke]
    unresolved_links: int
    misplaced_strokes: int = 0  # strokes whose every copy lies outside their container's ink box
    created: datetime | None = None  # the page date OneNote shows under the title
    # When what is drawn was last changed: the newest LastModifiedTime of the objects the page is
    # drawn from. OneNote does not restamp the page node on every edit, so version_time (the
    # page node's) can be hours or days older than this.
    last_edit: datetime | None = None
    versions: list[datetime] = field(default_factory=list)  # saved versions (page node times), oldest first
    version: int = 0  # the one drawn, 1 = oldest; the newest unless asked


def _record_size_ok(s8: int, size: int) -> bool:
    """A record header's size is the object's size, usually rounded up to 8 (about 1 in 5 page
    node records gives it exactly)."""
    return s8 in (size, (size + 7) & ~7)


def _record_jcid(b: bytes, ob: Obj) -> int | None:
    if ob.off >= 8:
        s8, jc = struct.unpack_from("<II", b, ob.off - 8)
        if _record_size_ok(s8, ob.end - ob.off) and jc < 0x200000:
            return jc
    return None


def _try_parse(b: bytes, off: int, parsed: dict[int, Obj | None]) -> Obj | None:
    if off not in parsed:
        try:
            parsed[off] = parse_object(b, off)
        except (Bad, IndexError, struct.error):
            parsed[off] = None
    return parsed[off]


def build_index(b: bytes) -> tuple[dict[int, set[int]], dict[int, Obj]]:
    """Returns (CompactID -> object offsets, offset -> object)."""
    index: dict[int, set[int]] = {}
    parsed: dict[int, Obj | None] = {}
    loose: list[tuple[int, int]] = []
    n = len(b)
    for p in range(0, n - 7, 4):
        i, v = struct.unpack_from("<II", b, p)
        if i == 0 or v == 0:
            continue
        if v & 3 == 3:
            rec = v & ~3
            if rec % 8 or rec + 16 > n:
                continue
            s8, jc = struct.unpack_from("<II", b, rec)
            if not 0 < s8 < 1 << 24 or jc >= 0x200000 or rec + 8 + s8 > n:
                continue
            ob = _try_parse(b, rec + 8, parsed)
            if ob and _record_size_ok(s8, ob.size):
                index.setdefault(i, set()).add(ob.off)
            continue
        off, size8 = (v >> 15) * 8, (v >> 8) & 0x7F
        if size8 == 0 or off + 8 > n:
            continue
        ob = _try_parse(b, off, parsed)
        if ob is None:
            continue
        if (ob.size + 7) // 8 == size8:
            index.setdefault(i, set()).add(off)
        elif ob.size > 1016:
            loose.append((i, off))
    prefixes = {i >> 8 for i in index}
    for i, off in loose:
        if i >> 8 in prefixes:
            index.setdefault(i, set()).add(off)
    return index, {k: v for k, v in parsed.items() if v}


def page_nodes(b: bytes, parsed: dict[int, Obj]) -> list[Obj]:
    """Every page node copy: by its record header (page nodes are often too big for the short
    index form), or among the parsed objects by PAGE_MARK (small pages have no record headers)."""
    found = {ob.off: ob for ob in parsed.values()
             if _record_jcid(b, ob) == JCID_PAGE or (PAGE_MARK in ob.props and LAST_MODIFIED in ob.props)}
    pat = struct.pack("<I", JCID_PAGE)
    i = b.find(pat)
    while i >= 0:
        start = i + 4
        if start % 8 == 0 and start not in found:
            s8 = struct.unpack_from("<I", b, i - 4)[0] if i >= 4 else 0
            ob = _try_parse(b, start, {}) if 0 < s8 < 1 << 24 else None
            if ob and _record_size_ok(s8, ob.size):
                found[start] = ob
        i = b.find(pat, i + 1)
    return list(found.values())


def quick_page_nodes(b: bytes) -> list[Obj]:
    """Page nodes found without the ID index where possible: by record headers, else (a small
    page, no headers) through the index if the file has PAGE_MARK at all."""
    nodes = page_nodes(b, {})
    if not nodes and struct.pack("<I", PAGE_MARK) in b:
        nodes = page_nodes(b, build_index(b)[1])
    return nodes


def has_page_node(b: bytes) -> bool:
    return bool(quick_page_nodes(b))


def _f32(v: int) -> float:
    return struct.unpack("<f", struct.pack("<I", v & 0xFFFFFFFF))[0]


def _colorref(v: int) -> tuple[int, int, int]:
    return v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF


MAX_COORD = 5_000_000  # 50 m in 1/100 mm; anything beyond is a damaged copy
INK_BOX = (0x1400349E, 0x1400349F, 0x140034A0, 0x140034A1)  # ink container: x, y, width, height
BOX_SLACK = 150  # 1/100 mm, plus the pen width, for points just outside the recorded box
DAY = 86_400


def _offset(ob: Obj) -> tuple[int, int]:
    ox, oy = ob.props.get(OFFSET_HORIZ), ob.props.get(OFFSET_VERT)
    if not isinstance(ox, int) or not isinstance(oy, int):
        return 0, 0
    fx, fy = _f32(ox), _f32(oy)
    if not (abs(fx) < 4000 and abs(fy) < 4000):  # beyond 50 m, or NaN: not a real offset
        return 0, 0
    return round(fx * HALF_INCH), round(fy * HALF_INCH)


def _box(ob: Obj) -> tuple[float, float, float, float] | None | bool:
    """An ink container's recorded ink bounds, in the strokes' own coordinates.
    None when the object has no box, False when the box is damaged."""
    vals = [ob.props.get(k) for k in INK_BOX]
    if not all(isinstance(v, int) for v in vals):
        return None
    x, y, w, h = (_f32(v) * HALF_INCH for v in vals)
    if not all(abs(a) < MAX_COORD for a in (x, y, w, h)) or w < 0 or h < 0:  # also catches NaN
        return False
    if w < 1 and h < 1:  # not filled in yet (zero or near zero): nothing to check against
        return None
    return x, y, w, h


def _newest_first(offs: set[int], parsed: dict[int, Obj], ceiling: int, claims: dict[int, int]) -> list[Obj]:
    """An ID's copies, best first. The index keeps stale entries whose slot now holds another
    object, so copies no other ID points at come first. Then newest by LastModifiedTime up to
    ceiling (later times are damage, or for an old version, later edits). Moving ink does not
    change LastModifiedTime, so among equally new copies a moved one (nonzero OffsetFromParent)
    beats one that was not moved. Then highest offset (heap slots are reused, so offset alone is
    not age)."""
    return [parsed[o] for o in sorted(offs, key=lambda off: (*_rank(parsed[off], off, ceiling, claims), off), reverse=True)]


def _rank(ob: Obj, off: int, ceiling: int, claims: dict[int, int]) -> tuple[bool, int, bool]:
    """What orders an ID's copies, before heap offset: unclaimed by other IDs, time, moved."""
    t = ob.props.get(LAST_MODIFIED)
    return (claims.get(off, 0) <= 1, t if isinstance(t, int) and 0 < t <= ceiling else -1, _offset(ob) != (0, 0))


def _shape(points: list[tuple[int, int]]) -> tuple | None:
    """A stroke's shape, without its position: the steps between its points. Pasted ink keeps
    its shape exactly. Short strokes (dots, dashes) are too alike to tell apart."""
    if len(points) < 4:
        return None
    return tuple((b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))


PASTE_WINDOW = 30  # s; the containers of one paste carry times this close together
MIN_VOTES = 3  # agreeing displacements needed to overrule the first choice (one or two decided wrongly as often as rightly)


def _settle_moves(strokes: list[Stroke], under: list[int | None], group: list[int | None],
                  choices: dict[int, tuple[tuple[int, int], list[tuple[int, int]]]]) -> None:
    """Picks the current copy of ink containers whose copies tie (same time, all moved) but sit
    at different offsets: ink that was pasted and then dragged, where nothing in the copies says
    which move came last. A paste or drag moves a whole selection rigidly, so every stroke of a
    paste sits at the same displacement from the stroke it was copied from. Strokes of the same
    paste whose containers are not in doubt (same ID prefix, times within PASTE_WINDOW) give that
    displacement; a container in doubt takes the copy that matches it, and keeps its first
    choice without at least MIN_VOTES agreeing. Moves strokes in place."""
    if not choices:
        return
    twins: dict[tuple, list[Stroke]] = {}
    for st, u in zip(strokes, under):
        if u is None and (k := _shape(st.points)):
            twins.setdefault(k, []).append(st)
    agreed: dict[int, list[tuple[datetime, tuple[int, int]]]] = {}  # ID prefix -> (time, displacement)
    for st, u, g in zip(strokes, under, group):
        if u is None and g is not None and st.time and (k := _shape(st.points)):
            for tw in twins[k]:
                if tw is not st:
                    d = (st.points[0][0] - tw.points[0][0], st.points[0][1] - tw.points[0][1])
                    agreed.setdefault(g, []).append((st.time, d))
    members: dict[int, list[Stroke]] = {}
    for st, u in zip(strokes, under):
        if u is not None:
            members.setdefault(u, []).append(st)
    for cid, (chosen, others) in choices.items():
        mine = members.get(cid, [])
        when = next((st.time for st in mine if st.time), None)
        if when is None:
            continue
        votes = Counter(d for t, d in agreed.get(cid >> 8, []) if abs((t - when).total_seconds()) <= PASTE_WINDOW)
        if not votes:
            continue

        def score(at: tuple[int, int]) -> int:
            sx, sy = at[0] - chosen[0], at[1] - chosen[1]
            total = 0
            for st in mine:
                k = _shape(st.points)
                for tw in twins.get(k, []) if k else []:
                    total += votes[(st.points[0][0] + sx - tw.points[0][0], st.points[0][1] + sy - tw.points[0][1])]
            return total

        best = max([chosen] + others, key=score)
        if best != chosen and score(best) >= MIN_VOTES and score(best) > score(chosen):
            sx, sy = best[0] - chosen[0], best[1] - chosen[1]
            for st in mine:
                st.points = [(x + sx, y + sy) for x, y in st.points]


MIN_WIDTH, MAX_WIDTH = 1.0, 5000.0  # 1/100 mm: a pen is 0.01 to 50 mm wide
MAX_STROKE_SPAN = 76_200  # 1/100 mm (30 in): no handwritten stroke is longer; a damaged copy can be


def _props_ok(props: dict) -> bool:
    """Whether a stroke properties copy is intact: a plausible pen width, and dimension entries
    whose range is not empty. A reused slot can parse as stroke properties with other bytes in
    them (for example a width of 1.4e-45 and property IDs for dimensions)."""
    w = props.get(INKWIDTH)
    if isinstance(w, int) and not MIN_WIDTH <= _f32(w) <= MAX_WIDTH:
        return False
    d = props.get(INKDIMENSIONS)
    if isinstance(d, bytes):
        if not d or len(d) % 32:
            return False
        for k in range(len(d) // 32):
            lo, hi = struct.unpack_from("<ii", d, 32 * k + 16)
            if lo >= hi:
                return False
    return True


def _stroke_props(ob: Obj, index: dict[int, set[int]], parsed: dict[int, Obj]) -> dict:
    """The stroke's properties: its first link's newest intact copy."""
    if not ob.oids or not index.get(ob.oids[0]):
        return {}
    copies = [parsed[o] for o in sorted(index[ob.oids[0]], reverse=True)]
    pens = [c.props for c in copies if INKDIMENSIONS in c.props or INKWIDTH in c.props]
    return next((p for p in pens if _props_ok(p)), pens[0] if pens else copies[0].props)


NORMAL_PRESSURE = uuid.UUID("7307502d-f9f4-4e18-b3f2-2ce1b1a3610c").bytes_le  # ISF pressure GUID
PRESSURE_MAX = 32767


def _pressure_slot(sp: dict, dims: int) -> tuple[int, int] | None:
    """(run index, maximum) of the pressure dimension, from InkDimensions entries:
    [16-byte GUID][i32 min][i32 max][i32 units][f32 resolution]."""
    d = sp.get(INKDIMENSIONS)
    if not isinstance(d, bytes):
        return (2, PRESSURE_MAX) if dims >= 3 else None
    for k in range(dims):
        e = d[32 * k:32 * k + 32]
        if e[:16] == NORMAL_PRESSURE and len(e) == 32:
            top = struct.unpack_from("<i", e, 20)[0]
            return k, top if top > 0 else PRESSURE_MAX
    return None


def _stroke(ob: Obj, index: dict[int, set[int]], parsed: dict[int, Obj], box=None) -> Stroke | None:
    """The stroke in its own coordinates, or None if this copy is damaged or lies outside box."""
    data = ob.props.get(INKPATH)
    if not isinstance(data, bytes):
        return None
    v = decode_ink_path(data)
    sp = _stroke_props(ob, index, parsed)
    # one run per dimension (x, y, then pressure when present); 32 bytes per dimension entry
    dims = len(sp[INKDIMENSIONS]) // 32 if isinstance(sp.get(INKDIMENSIONS), bytes) else 3
    if dims < 2 or len(v) < dims or len(v) % dims:
        return None
    k = len(v) // dims
    points = list(zip(accumulate(v[:k]), accumulate(v[k:2 * k])))
    width = (_f32(sp[INKWIDTH]) or DEFAULT_WIDTH) if isinstance(sp.get(INKWIDTH), int) else DEFAULT_WIDTH
    if box:
        x0, y0, w, h = box
        s = BOX_SLACK + (width if 0 < width < 10_000 else DEFAULT_WIDTH)
        if not all(x0 - s <= x <= x0 + w + s and y0 - s <= y <= y0 + h + s for x, y in points):
            return None
    elif any(abs(x) > MAX_COORD or abs(y) > MAX_COORD for x, y in points):
        return None
    xs, ys = [x for x, _ in points], [y for _, y in points]
    if max(xs) - min(xs) > MAX_STROKE_SPAN or max(ys) - min(ys) > MAX_STROKE_SPAN:
        return None
    color = _colorref(sp[INKCOLOR]) if isinstance(sp.get(INKCOLOR), int) else (0, 0, 0)
    pressure = None
    slot = _pressure_slot(sp, dims)
    if slot:
        j, top = slot
        pressure = [min(1.0, max(0.0, p / top)) for p in accumulate(v[j * k:(j + 1) * k])]
    return Stroke(points, color, width, pressure)


def _versions(b: bytes, parsed: dict[int, Obj]) -> dict[int, Obj]:
    """One page node per saved version, by its LastModifiedTime (ties: the one with more links)."""
    by_time: dict[int, Obj] = {}
    for o in page_nodes(b, parsed):
        t = o.props.get(LAST_MODIFIED, 0)
        if t not in by_time or len(o.oids) > len(by_time[t].oids):
            by_time[t] = o
    return by_time


def page_versions(path: Path) -> list[datetime]:
    """The saved versions' times, oldest first, numbered as read_page numbers them, without
    drawing the page (about a third quicker)."""
    b = path.read_bytes()
    return [_when(t) for t in sorted(_versions(b, build_index(b)[1]))]


def read_page(path: Path, version: int = 0) -> PageInk:
    """The page as drawn at a saved version: 1 is the oldest, 0 (default) the newest. Raises
    ValueError for a version the file does not have."""
    b = path.read_bytes()
    index, parsed = build_index(b)
    by_time = _versions(b, parsed)
    if not by_time:
        if version:
            raise ValueError("this page has no saved versions in the cache")
        return PageInk(path.name, None, None, [], 0)
    times = sorted(by_time)
    if not 0 <= version <= len(times):
        raise ValueError(f"version must be from 1 to {len(times)}, or 0 for the newest")
    k = (version or len(times)) - 1
    page = by_time[times[k]]
    latest = times[k]
    if k + 1 < len(times):
        # an old version: OneNote does not restamp the page node on every edit, so objects
        # changed after it count until the next version starts
        ceiling = times[k + 1] - 1
    else:
        # Objects can be days newer than the page node, but not newer than the file (a day's
        # slack for device clocks): later times are damage.
        ceiling = max(latest, int(path.stat().st_mtime - EPOCH_1980.timestamp())) + DAY
    claims: dict[int, int] = {}
    for offs in index.values():
        for o in offs:
            claims[o] = claims.get(o, 0) + 1
    seen: set[int] = set()
    px, py = _offset(page)
    # (ID, offset to page coordinates, ink box of the nearest ink container above, its time,
    # the nearest ink container above whose copy is in doubt, the nearest ink container above)
    stack = [(i, px, py, None, None, None, None) for i in page.oids]
    strokes: list[Stroke] = []
    under: list[int | None] = []  # per stroke: the container in doubt above it
    group: list[int | None] = []  # per stroke: its ink container's ID prefix
    choices: dict[int, tuple[tuple[int, int], list[tuple[int, int]]]] = {}
    unresolved = misplaced = 0
    created: list[int] = []
    edits: list[int] = [page.props.get(LAST_MODIFIED, 0)]
    while stack:
        i, dx, dy, box, when, doubt, container = stack.pop()
        if i in seen:
            continue
        seen.add(i)
        offs = index.get(i)
        if not offs:
            unresolved += 1
            continue
        copies = _newest_first(offs, parsed, ceiling, claims)
        # What an ID is comes from its best copy: a stale entry can point at some other stroke.
        if isinstance(copies[0].props.get(INKPATH), bytes):
            # Strokes have no timestamp. A slot can hold a damaged copy, or another stroke
            # after the slot was reused: take the best copy that lies inside the container's box.
            for ob in (c for c in copies if isinstance(c.props.get(INKPATH), bytes)):
                stroke = _stroke(ob, index, parsed, box)
                if stroke:
                    if dx or dy:
                        stroke.points = [(x + dx, y + dy) for x, y in stroke.points]
                    stroke.time = when
                    strokes.append(stroke)
                    under.append(doubt)
                    group.append(container >> 8 if container is not None else None)
                    break
            else:
                misplaced += 1
            continue
        copies = [c for c in copies if not isinstance(c.props.get(INKPATH), bytes)]
        ob = next((c for c in copies if _box(c) is not False), copies[0])
        c_ = ob.props.get(CREATED)
        if isinstance(c_, int) and 0 < c_ <= ceiling:
            created.append(c_)
        t = ob.props.get(LAST_MODIFIED)
        if isinstance(t, int) and 0 < t <= ceiling:
            edits.append(t)
            when = _when(t)
        ox, oy = _offset(ob)
        own = _box(ob)
        if any(k in ob.props for k in INK_BOX):
            container = i
            rank = _rank(ob, ob.off, ceiling, claims)
            others = sorted({_offset(c) for c in copies if c is not ob and _box(c) is not False
                             and _rank(c, c.off, ceiling, claims) == rank} - {(ox, oy)})
            if rank[2] and others:  # moved copies of the same time at different places
                choices[i] = ((ox, oy), others)
                doubt = i
        if own is None and any(k in ob.props for k in INK_BOX):
            child_box = None  # an ink container whose box is not filled in yet: check nothing
        else:
            child_box = box if own is None else (own or None)  # a damaged box checks nothing
        stack.extend((c, dx + ox, dy + oy, child_box, when, doubt, container) for c in ob.oids)
    _settle_moves(strokes, under, group, choices)
    title = None
    for ob in parsed.values():
        t = ob.props.get(CACHED_TITLE)
        if isinstance(t, bytes):
            title = t.decode("utf-16-le", "replace").rstrip("\x00")
            break
    born = EPOCH_1980 + timedelta(seconds=min(created)) if created else None
    return PageInk(path.name, title, _when(latest), strokes, unresolved, misplaced, born, _when(max(edits)),
                   [_when(t) for t in times], k + 1)


def _when(lmt) -> datetime | None:
    return EPOCH_1980 + timedelta(seconds=lmt) if isinstance(lmt, int) and lmt else None


def version_time(b: bytes) -> datetime | None:
    """When the page was last saved: the newest page node's LastModifiedTime, read quickly
    (quick_page_nodes). A page whose newest node has no record header reads a little older here
    than in read_page."""
    return _when(max((o.props.get(LAST_MODIFIED, 0) for o in quick_page_nodes(b)), default=0))


MAX_DECODED = 8  # decoded pages kept in memory; a long page's strokes take tens of MB


def _locked(fn):
    def run(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    run.__name__, run.__doc__ = fn.__name__, fn.__doc__
    return run


class CacheDir:
    """A cache folder (the copier's mirror of 15.0/cache). Results are memoized per file
    by size and modification time, so only files the copier refreshed are read again.
    Tool calls run in threads and the copier changes files under them, so the bookkeeping is
    under one lock; decoding a page (seconds for a long one) is not, so other calls go on."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._prefix = len(str(folder)) + 1
        self._lock = threading.RLock()
        self._sig: dict[str, tuple[int, int]] = {}
        self._has_page: dict[str, bool] = {}
        self._values: dict[str, set[bytes]] = {}  # 16-byte values (GUIDs) in a page file
        self._version: dict[str, datetime | None] = {}
        self._versions: dict[str, list[datetime]] = {}
        self._pages: OrderedDict[tuple[str, int], PageInk] = OrderedDict()  # (file, version), least recent first
        self._decoding: dict[tuple[str, int], threading.Lock] = {}  # one decode per page at a time
        self._gen = 0  # bumped whenever a file changes
        self._missing: dict[str, int] = {}  # page GUID -> generation in which no file had it
        self._by_guid: tuple[int, dict[bytes, list[Path]]] | None = None  # (generation, GUID -> page files)

    def _key(self, f: Path) -> str:
        """The file's path in the cache folder, like "000000GD.bin" or "tmp/000000GF.bin"."""
        return str(f)[self._prefix:]

    def _signature(self, f: Path) -> tuple[int, int]:
        st = f.stat()
        return st.st_size, st.st_mtime_ns

    def _fresh(self, f: Path) -> bool:
        """Whether the memos for f still hold; if not, forgets them. Raises FileNotFoundError when
        the copier removed f."""
        key = self._key(f)
        sig = self._signature(f)
        if self._sig.get(key) != sig:
            self._sig[key] = sig
            for memo in (self._has_page, self._values, self._version, self._versions):
                memo.pop(key, None)
            for k in [k for k in self._pages if k[0] == key]:
                del self._pages[k]
            self._gen += 1
            return False
        return True

    @_locked
    def files(self) -> list[Path]:
        """Cache files, including tmp/, where OneNote keeps a page it is writing (a new page can
        stay there for hours before OneNote moves it into the cache folder)."""
        if not self.folder.is_dir():
            return []
        return sorted(self.folder.glob("*.bin")) + sorted(self.folder.glob("tmp/*.bin"))

    @_locked
    def page_files(self) -> list[Path]:
        out = []
        for f in self.files():
            key = self._key(f)
            try:
                self._fresh(f)
                b = f.read_bytes() if key not in self._has_page else None
            except FileNotFoundError:  # moved or removed by the copier since the listing
                continue
            if b is not None:
                self._has_page[key] = has_page_node(b)
                if self._has_page[key]:
                    self._values[key] = set(GUID_VALUE.findall(b))
                    self._version[key] = version_time(b)
            if self._has_page[key]:
                out.append(f)
        return out

    @_locked
    def files_for_pages(self, page_guids: list[str]) -> dict[str, Path]:
        """Each page's own cache file, for the pages that have one, in one pass. If two files hold
        a page (one in tmp/ while OneNote moves it), the one with the newer version wins."""
        files = self.page_files()
        if self._by_guid is None or self._by_guid[0] != self._gen:
            wanted: dict[bytes, list[Path]] = {}
            for f in files:
                for v in self._values[self._key(f)]:
                    wanted.setdefault(v, []).append(f)
            self._by_guid = (self._gen, wanted)
        by_guid = self._by_guid[1]
        out = {}
        for g in page_guids:
            found = by_guid.get(uuid.UUID(g).bytes_le)
            if found:
                out[g] = max(found, key=lambda f: self._version[self._key(f)] or EPOCH_1980)
        return out

    @_locked
    def file_for_page(self, page_guid: str) -> Path | None:
        """The page's own cache file: a page-node file that contains the page's GUID."""
        f = self.files_for_pages([page_guid]).get(page_guid)
        if f or self._missing.get(page_guid) == self._gen:
            return f
        needle = uuid.UUID(page_guid).bytes_le  # in case the GUID is stored some other way
        for f in self.page_files():
            try:
                if needle in f.read_bytes():
                    return f
            except FileNotFoundError:
                continue
        self._missing[page_guid] = self._gen
        return None

    @_locked
    def version_time(self, f: Path) -> datetime | None:
        """The page's newest saved version time, or None if the copier just removed the file."""
        try:
            if not self._fresh(f) or self._key(f) not in self._version:
                self._version[self._key(f)] = version_time(f.read_bytes())
        except FileNotFoundError:
            return None
        return self._version[self._key(f)]

    def versions(self, f: Path) -> list[datetime]:
        """Saved version times, oldest first (as PageInk.versions), without drawing the page."""
        with self._lock:
            self._fresh(f)
            key = self._key(f)
            if key in self._versions:
                return self._versions[key]
            drawn = next((ink for (k, _), ink in self._pages.items() if k == key), None)
            if drawn:
                return drawn.versions
            sig = self._sig[key]
        times = page_versions(f)
        with self._lock:
            if self._sig.get(key) == sig:
                self._versions[key] = times
        return times

    def page(self, f: Path, version: int = 0) -> PageInk:
        """The page as drawn at a version (0 the newest), memoized. Decoding runs outside the
        lock, one decode per page and version at a time. Raises FileNotFoundError when the copier
        removed f, ValueError for a version the page does not have."""
        with self._lock:
            self._fresh(f)
            key = (self._key(f), version)
            if key in self._pages:
                self._pages.move_to_end(key)
                return self._pages[key]
            gate = self._decoding.setdefault(key, threading.Lock())
        with gate:
            with self._lock:
                if key in self._pages:  # another call decoded it meanwhile
                    return self._pages[key]
                sig = self._sig.get(key[0])
            try:
                ink = read_page(f, version)
            finally:
                with self._lock:
                    self._decoding.pop(key, None)
            with self._lock:
                if self._sig.get(key[0]) == sig:  # still the file that was read
                    self._pages[key] = ink
                    while len(self._pages) > MAX_DECODED:
                        self._pages.popitem(last=False)
        return ink

    @_locked
    def guids_in(self, f: Path, guids: list[str]) -> list[str]:
        try:
            if self._fresh(f) and self._key(f) in self._values:
                values = self._values[self._key(f)]
                found = [g for g in guids if uuid.UUID(g).bytes_le in values]
                if found:
                    return found
            b = f.read_bytes()
        except FileNotFoundError:
            return []
        return [g for g in guids if uuid.UUID(g).bytes_le in b]
