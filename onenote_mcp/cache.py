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
"""

from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from pathlib import Path

from .onestore import Bad, Obj, decode_ink_path, parse_object

JCID_PAGE = 0x6000B
INKPATH = 0x1C00340B
INKCOLOR = 0x1400340F
INKWIDTH = 0x1400340D
INKDIMENSIONS = 0x1C00340A
LAST_MODIFIED = 0x14001D7A
CACHED_TITLE = 0x1C001CF3
DEFAULT_WIDTH = 75.0  # 1/100 mm
EPOCH_1980 = datetime(1980, 1, 1, tzinfo=timezone.utc)


@dataclass
class Stroke:
    points: list[tuple[int, int]]  # 1/100 mm
    color: tuple[int, int, int]
    width: float  # 1/100 mm


@dataclass
class PageInk:
    file: str
    title: str | None
    version_time: datetime | None
    strokes: list[Stroke]
    unresolved_links: int


def _record_jcid(b: bytes, ob: Obj) -> int | None:
    if ob.off >= 8:
        s8, jc = struct.unpack_from("<II", b, ob.off - 8)
        if s8 == ((ob.end - ob.off + 7) & ~7) and jc < 0x200000:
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
            if ob and (ob.size + 7) & ~7 == s8:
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
    """Every page node copy: found by its record header, since page nodes are often too big
    for the short index form."""
    found = {ob.off: ob for ob in parsed.values() if _record_jcid(b, ob) == JCID_PAGE}
    pat = struct.pack("<I", JCID_PAGE)
    i = b.find(pat)
    while i >= 0:
        start = i + 4
        if start % 8 == 0 and start not in found:
            s8 = struct.unpack_from("<I", b, i - 4)[0] if i >= 4 else 0
            ob = _try_parse(b, start, {}) if 0 < s8 < 1 << 24 else None
            if ob and (ob.size + 7) & ~7 == s8:
                found[start] = ob
        i = b.find(pat, i + 1)
    return list(found.values())


def has_page_node(b: bytes) -> bool:
    pat = struct.pack("<I", JCID_PAGE)
    i = b.find(pat)
    while i >= 0:
        if (i + 4) % 8 == 0 and i >= 4:
            s8 = struct.unpack_from("<I", b, i - 4)[0]
            if 0 < s8 < 1 << 24:
                try:
                    ob = parse_object(b, i + 4)
                    if (ob.size + 7) & ~7 == s8:
                        return True
                except (Bad, IndexError, struct.error):
                    pass
        i = b.find(pat, i + 1)
    return False


def _f32(v: int) -> float:
    return struct.unpack("<f", struct.pack("<I", v & 0xFFFFFFFF))[0]


def _colorref(v: int) -> tuple[int, int, int]:
    return v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF


MAX_COORD = 5_000_000  # 50 m in 1/100 mm; anything beyond is a damaged copy


def _stroke(ob: Obj, index: dict[int, set[int]], parsed: dict[int, Obj]) -> Stroke | None:
    data = ob.props.get(INKPATH)
    if not isinstance(data, bytes):
        return None
    v = decode_ink_path(data)
    sp = parsed[max(index[ob.oids[0]])].props if ob.oids and index.get(ob.oids[0]) else {}
    # one run per dimension (x, y, then pressure when present); 32 bytes per dimension entry
    dims = len(sp[INKDIMENSIONS]) // 32 if isinstance(sp.get(INKDIMENSIONS), bytes) else 3
    if dims < 2 or len(v) < dims or len(v) % dims:
        return None
    k = len(v) // dims
    points = list(zip(accumulate(v[:k]), accumulate(v[k:2 * k])))
    if any(abs(x) > MAX_COORD or abs(y) > MAX_COORD for x, y in points):
        return None
    color = _colorref(sp[INKCOLOR]) if isinstance(sp.get(INKCOLOR), int) else (0, 0, 0)
    width = (_f32(sp[INKWIDTH]) or DEFAULT_WIDTH) if isinstance(sp.get(INKWIDTH), int) else DEFAULT_WIDTH
    return Stroke(points, color, width)


def read_page(path: Path) -> PageInk:
    b = path.read_bytes()
    index, parsed = build_index(b)
    pages = page_nodes(b, parsed)
    if not pages:
        return PageInk(path.name, None, None, [], 0)
    page = max(pages, key=lambda o: (o.props.get(LAST_MODIFIED, 0), len(o.oids)))
    seen: set[int] = set()
    stack = list(page.oids)
    strokes: list[Stroke] = []
    unresolved = 0
    while stack:
        i = stack.pop()
        if i in seen:
            continue
        seen.add(i)
        offs = index.get(i)
        if not offs:
            unresolved += 1
            continue
        ob = parsed[max(offs)]
        if isinstance(ob.props.get(INKPATH), bytes):
            # A heap slot can hold a damaged or half-written copy: try this ID's copies newest first.
            for off in sorted(offs, reverse=True):
                stroke = _stroke(parsed[off], index, parsed)
                if stroke:
                    strokes.append(stroke)
                    ob = parsed[off]
                    break
        stack.extend(ob.oids)
    title = None
    for ob in parsed.values():
        t = ob.props.get(CACHED_TITLE)
        if isinstance(t, bytes):
            title = t.decode("utf-16-le", "replace").rstrip("\x00")
            break
    lmt = page.props.get(LAST_MODIFIED)
    when = EPOCH_1980 + timedelta(seconds=lmt) if isinstance(lmt, int) else None
    return PageInk(path.name, title, when, strokes, unresolved)


class CacheDir:
    """A cache folder (the copier's mirror of 15.0/cache). Results are memoized per file
    by size and modification time, so only files the copier refreshed are read again."""

    def __init__(self, folder: Path):
        self.folder = folder
        self._sig: dict[str, tuple[int, int]] = {}
        self._has_page: dict[str, bool] = {}
        self._pages: dict[str, PageInk] = {}
        self._guid_file: dict[str, str] = {}

    def _signature(self, f: Path) -> tuple[int, int]:
        st = f.stat()
        return st.st_size, st.st_mtime_ns

    def _fresh(self, f: Path) -> bool:
        sig = self._signature(f)
        if self._sig.get(f.name) != sig:
            self._sig[f.name] = sig
            self._has_page.pop(f.name, None)
            self._pages.pop(f.name, None)
            for g in [g for g, n in self._guid_file.items() if n == f.name]:
                del self._guid_file[g]
            return False
        return True

    def files(self) -> list[Path]:
        return sorted(self.folder.glob("*.bin")) if self.folder.is_dir() else []

    def page_files(self) -> list[Path]:
        out = []
        for f in self.files():
            self._fresh(f)
            if f.name not in self._has_page:
                self._has_page[f.name] = has_page_node(f.read_bytes())
            if self._has_page[f.name]:
                out.append(f)
        return out

    def file_for_page(self, page_guid: str) -> Path | None:
        """The page's own cache file: a page-node file that contains the page's GUID."""
        if page_guid in self._guid_file:
            f = self.folder / self._guid_file[page_guid]
            if f.exists() and self._fresh(f):
                return f
        needle = uuid.UUID(page_guid).bytes_le
        for f in self.page_files():
            if needle in f.read_bytes():
                self._guid_file[page_guid] = f.name
                return f
        return None

    def page(self, f: Path) -> PageInk:
        self._fresh(f)
        if f.name not in self._pages:
            self._pages[f.name] = read_page(f)
        return self._pages[f.name]

    def guids_in(self, f: Path, guids: list[str]) -> list[str]:
        b = f.read_bytes()
        return [g for g in guids if uuid.UUID(g).bytes_le in b]
