"""Made-up OneNote data for tests: a cache heap file and a search index, built from the layouts
the decoder expects. Nothing here comes from real notes."""

from __future__ import annotations

import sqlite3
import struct
import uuid
from pathlib import Path

from onenote_mcp.cache import (CACHED_TITLE, CREATED, HALF_INCH, INK_BOX, INKCOLOR, INKDIMENSIONS, INKPATH, INKWIDTH, JCID_PAGE, PAGE_MARK,
                                LAST_MODIFIED, OFFSET_HORIZ, OFFSET_VERT)
from onenote_mcp.onestore import encode_ink_path

ELEMENT_CHILDREN = 0x24001C20  # array of object IDs
INKDATA = 0x20003415           # object ID
INKSTROKES = 0x24003416        # array of object IDs
STROKE_PROPS = 0x20003409      # object ID
BLOB = 0x1C001C30              # byte vector, used to make objects big

PAGE_GUID = "11111111-2222-4333-8444-555555555555"
SECTION_GUID = "66666666-7777-4888-9999-AAAAAAAAAAAA"
NOTEBOOK_GUID = "BBBBBBBB-CCCC-4DDD-8EEE-FFFFFFFFFFFF"


def obj(oids: list[int], props: list[tuple[int, object]]) -> bytes:
    out = struct.pack("<I", len(oids) | 1 << 31) + b"".join(struct.pack("<I", i) for i in oids)
    out += struct.pack("<H", len(props)) + b"".join(struct.pack("<I", pid) for pid, _ in props)
    for pid, v in props:
        t = (pid >> 26) & 0x1F
        if t == 0x5:
            out += struct.pack("<I", v)
        elif t == 0x7:
            out += struct.pack("<I", len(v)) + v
        elif t == 0x9:
            out += struct.pack("<I", v)
        elif t != 0x8:
            raise ValueError(f"fixture can't encode type {t:#x}")
    return out


class Heap:
    """Appends records and index pairs the way the cache lays them out."""

    def __init__(self, prefix: int):
        self.b = bytearray(b"\x00" * 64)
        self.prefix = prefix
        self.pairs: list[tuple[int, int]] = []

    def cid(self, n: int) -> int:
        return self.prefix << 8 | n

    def add(self, n: int | None, jcid: int, body: bytes, header: bool = True, exact_size: bool = False) -> int:
        """Appends an object behind a record header [size][JCID] (the size rounded up to 8, or
        exact), or with header=False as a bare object that only the short index form finds, as
        small pages store everything."""
        while len(self.b) % 8:
            self.b.append(0)
        size8 = (len(body) + 7) & ~7
        if not header:
            assert n is not None and len(body) <= 1016
            off = len(self.b)
            self.b += body + b"\x00" * (size8 - len(body))
            self.pairs.append((self.cid(n), (off // 8) << 15 | (size8 // 8) << 8 | 0x2C))
            return off
        rec = len(self.b)
        self.b += struct.pack("<II", len(body) if exact_size else size8, jcid) + body + b"\x00" * (size8 - len(body))
        off = rec + 8
        if n is not None:
            if len(body) > 1016:
                v = rec | 3
            else:
                v = (off // 8) << 15 | (size8 // 8) << 8 | 0x2C
            self.pairs.append((self.cid(n), v))
        return off

    def alias(self, n: int, off: int, body_len: int) -> None:
        """A stale index entry: ID n pointing at a slot that now holds another object."""
        self.pairs.append((self.cid(n), (off // 8) << 15 | (((body_len + 7) & ~7) // 8) << 8 | 0x2C))

    def noise(self, data: bytes) -> None:
        self.b += data

    def finish(self, extra: bytes = b"") -> bytes:
        while len(self.b) % 8:
            self.b.append(0)
        for i, v in self.pairs:
            self.b += struct.pack("<II", i, v)
        return bytes(self.b + extra)


def stroke_path(points: list[tuple[int, int]], pressure: bool = True) -> bytes:
    xs = [points[0][0]] + [b[0] - a[0] for a, b in zip(points, points[1:])]
    ys = [points[0][1]] + [b[1] - a[1] for a, b in zip(points, points[1:])]
    return encode_ink_path(xs + ys + ([100] * len(points) if pressure else []))


def f32bits(x: float) -> int:
    return struct.unpack("<I", struct.pack("<f", x))[0]


def ink_box(x: int, y: int, w: int, h: int) -> list[tuple[int, int]]:
    """An ink container's recorded bounds, given in 1/100 mm and stored in half-inches."""
    return [(k, f32bits(v / HALF_INCH)) for k, v in zip(INK_BOX, (x, y, w, h))]


def offset(x: int, y: int) -> list[tuple[int, int]]:
    return [(OFFSET_HORIZ, f32bits(x / HALF_INCH)), (OFFSET_VERT, f32bits(y / HALF_INCH))]


def make_cache_file(path: Path) -> None:
    """One page with two saved versions. The old version has a stroke the new one erased.
    The new version adds a red stroke, a large stroke (record-offset index form), a stroke with
    only x and y (2 dimensions), and a damaged newer copy of the red stroke that must be skipped.
    It also has ink placed by container offsets: a moved container (with an older, unmoved copy
    of the same age stored after it) whose stroke has a damaged copy outside the box, a container
    in local coordinates, a container reached through a stale index entry, and a container whose
    box is not filled in yet."""
    g = uuid.UUID(PAGE_GUID).bytes_le
    h = Heap(int.from_bytes(g[:3], "little"))
    h.noise(struct.pack("<II", 0x20, 16) + g)  # the page GUID as a 16-byte value, after its length
    h.add(1, 0x120048, obj([], [(INKWIDTH, f32bits(75.0)), (BLOB, b"x" * 8)]))                      # black pen
    h.add(2, 0x120048, obj([], [(INKCOLOR, 0x2512E7), (INKWIDTH, f32bits(50.0))]))                    # red pen
    h.add(3, 0x120048, obj([], [(INKDIMENSIONS, b"d" * 64), (INKWIDTH, f32bits(75.0))]))               # x and y only
    s10 = obj([h.cid(1)], [(INKPATH, stroke_path([(1000, 1000), (2000, 1200)])), (STROKE_PROPS, None)])
    off10 = h.add(10, 0x20047, s10)
    h.add(11, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(5000, 9000), (5100, 9100)])), (STROKE_PROPS, None)]))  # erased
    h.add(12, 0x20047, obj([h.cid(2)], [(INKPATH, stroke_path([(3000, 3000), (3500, 3600)])), (STROKE_PROPS, None)]))
    big = [(1000 + i * 10, 40000 + (i % 7) * 5) for i in range(400)]
    h.add(13, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path(big)), (STROKE_PROPS, None)]))
    h.add(14, 0x20047, obj([h.cid(3)], [(INKPATH, stroke_path([(7000, 7000), (7100, 7000)], pressure=False)), (STROKE_PROPS, None)]))
    h.add(15, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(2000, 20000), (2100, 20100)])), (STROKE_PROPS, None)]))
    h.add(16, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(75, 75), (175, 125)])), (STROKE_PROPS, None)]))
    h.add(17, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(9000, 9000), (9100, 9050)])), (STROKE_PROPS, None)]))
    h.add(18, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(11000, 11000), (11200, 11000)])), (STROKE_PROPS, None)]))
    h.add(19, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(13000, 13000), (13100, 13200)])), (STROKE_PROPS, None)]))
    for d, s in ((20, 10), (21, 11), (22, 12), (23, 13), (24, 14), (25, 15), (26, 16), (27, 17), (28, 18), (29, 19)):
        h.add(d, 0x2003B, obj([h.cid(s)], [(INKSTROKES, 1)]))
    for c, d in ((30, 20), (31, 21), (32, 22), (33, 23), (34, 24)):
        created = [(CREATED, 10**9)] if c == 30 else []  # implausible (after the newest version): ignored
        h.add(c, 0x60014, obj([h.cid(d)], [(INKDATA, None), (LAST_MODIFIED, 1)] + created))
    moved = [(INKDATA, None), (LAST_MODIFIED, 5), (CREATED, 400)] + ink_box(2000, 20000, 100, 100)  # earliest: the page date
    h.add(35, 0x60014, obj([h.cid(25)], moved + offset(2540, 1270)))                            # moved 2.54 cm, 1.27 cm
    # edited after the newest page node (OneNote does not restamp it on every edit): the page's last edit
    h.add(36, 0x60014, obj([h.cid(26)], [(INKDATA, None), (LAST_MODIFIED, 2600)] + ink_box(74, 74, 101, 51) + offset(12700, 25400)))
    real37 = obj([h.cid(27)], [(INKDATA, None), (LAST_MODIFIED, 1)] + ink_box(9000, 9000, 100, 50))
    h.add(37, 0x60014, real37)
    h.add(38, 0x60014, obj([h.cid(28)], [(INKDATA, None), (LAST_MODIFIED, 1)] + ink_box(0, 0, 0, 0)))
    h.add(39, 0x60014, obj([h.cid(29)], [(INKDATA, None), (LAST_MODIFIED, 1)] + ink_box(13000, 13000, 100, 200)))
    h.alias(39, off10, len(s10))  # stale entry: container 39 also points at stroke 10's slot
    h.add(40, 0x6000C, obj([h.cid(30), h.cid(31)], [(ELEMENT_CHILDREN, 2), (LAST_MODIFIED, 1)]))           # old outline
    h.add(41, 0x6000C, obj([h.cid(30), h.cid(32), h.cid(33), h.cid(34), h.cid(35), h.cid(36), h.cid(37), h.cid(38), h.cid(39)],
                           [(ELEMENT_CHILDREN, 9), (LAST_MODIFIED, 2), (CREATED, 500)]))  # new outline
    h.add(None, JCID_PAGE, obj([h.cid(40)], [(ELEMENT_CHILDREN, 1), (LAST_MODIFIED, 1000), (BLOB, b"p" * 1100)]))
    h.noise(bytes(range(256)) * 3)  # stale bytes between records
    # the newest page node's record gives its size exactly, not rounded up to 8 (body 1131 bytes)
    h.add(None, JCID_PAGE, obj([h.cid(41)], [(ELEMENT_CHILDREN, 1), (LAST_MODIFIED, 2000), (BLOB, b"q" * 1101)]),
          exact_size=True)
    title = obj([], [(CACHED_TITLE, "Fixture page".encode("utf-16-le") + b"\x00\x00"), (LAST_MODIFIED, 3)])
    title_off = h.add(50, 0x60030, title)
    h.alias(37, title_off, len(title))  # stale entry: newer than the real container 37, but owned by 50
    h.add(12, 0x20047, obj([h.cid(2)], [(INKPATH, stroke_path([(3000, 90_000_000), (3500, 3600)])), (STROKE_PROPS, None)]))  # damaged copy
    h.add(35, 0x60014, obj([h.cid(25)], moved + offset(0, 0)))  # the copy from before the move, stored later
    h.add(15, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(2000, 2_000_000), (2100, 20100)])), (STROKE_PROPS, None)]))  # damaged, outside box
    path.write_bytes(h.finish())


def make_small_page_file(path: Path, guid: str = PAGE_GUID, t: int = 700, saved: int | None = None) -> None:
    """A small page: every object, the page node included, is bare (no record headers) and
    found only through the short index form; the page node is known by PAGE_MARK."""
    g = uuid.UUID(guid).bytes_le
    h = Heap(int.from_bytes(g[:3], "little"))
    h.noise(struct.pack("<II", 0x20, 16) + g)
    h.add(1, 0x120048, obj([], [(INKWIDTH, f32bits(75.0))]), header=False)
    h.add(10, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(1500, 1500), (2500, 1700)])), (STROKE_PROPS, None)]), header=False)
    h.add(20, 0x2003B, obj([h.cid(10)], [(INKSTROKES, 1)]), header=False)
    h.add(30, 0x60014, obj([h.cid(20)], [(INKDATA, None), (LAST_MODIFIED, t)]), header=False)  # t: when written
    h.add(40, 0x6000C, obj([h.cid(30)], [(ELEMENT_CHILDREN, 1), (LAST_MODIFIED, t)]), header=False)
    h.add(60, JCID_PAGE, obj([h.cid(40)], [(ELEMENT_CHILDREN, 1), (PAGE_MARK, 0), (LAST_MODIFIED, t + 100 if saved is None else saved)]), header=False)
    path.write_bytes(h.finish())


def filetime(unix: int) -> int:
    return (unix + 11_644_473_600) * 10_000_000


def make_search_index(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE Metadata (rowid INTEGER PRIMARY KEY, SchemaVersion INTEGER);
        CREATE TABLE Entities (rowid INTEGER PRIMARY KEY, Type INTEGER, GOID TEXT, GUID TEXT,
            ParentGOID TEXT, Title TEXT, LastModifiedTime INTEGER);
        CREATE TABLE PageElements (rowid INTEGER PRIMARY KEY, GOID TEXT, Text TEXT, Jcid INTEGER, EntityRowId INTEGER);
        INSERT INTO Metadata VALUES (1, 13);
    """)
    con.execute("INSERT INTO Entities VALUES (1, 4, '{N}{1}', ?, NULL, 'Fixture notebook', ?)", ("{" + NOTEBOOK_GUID + "}", filetime(1_700_000_000)))
    con.execute("INSERT INTO Entities VALUES (2, 2, '{S}{1}', ?, '{N}{1}', 'Fixture section', ?)", ("{" + SECTION_GUID + "}", filetime(1_700_000_000)))
    con.execute("INSERT INTO Entities VALUES (3, 1, '{P}{1}', ?, '{S}{1}', 'Fixture page', ?)", ("{" + PAGE_GUID + "}", filetime(1_700_000_500)))
    con.execute("INSERT INTO Entities VALUES (4, 1, '{Q}{1}', '{99999999-0000-4000-8000-000000000000}', '{S}{1}', 'Other page', ?)", (filetime(1_700_000_100),))
    rows = [(3, "Fixture page", 393230), (3, "gradient...gradlent", 131159), (3, "of...af", 131159), (3, "f", 131159),
            (3, "typed note here", 393230), (4, "Other page", 393230), (4, "Lagrange...gradient", 131159)]
    con.executemany("INSERT INTO PageElements (GOID, Text, Jcid, EntityRowId) VALUES ('{E}{1}', ?, ?, ?)",
                    [(t, j, e) for e, t, j in rows])
    con.commit()
    con.close()


def make_snapshot(root: Path) -> Path:
    v = root / "15.0"
    (v / "cache").mkdir(parents=True)
    (v / "FullTextSearchIndex").mkdir()
    make_cache_file(v / "cache" / "00000010.bin")
    (v / "cache" / "00000011.bin").write_bytes(b"\x00" * 4096)  # a file with no page node
    make_search_index(v / "FullTextSearchIndex" / "{FIXTURE}{1}.db")
    return root


PASTE_SHIFT = (500, 20000)   # where the pasted copy sits, relative to the ink it was copied from
LATER_DRAG = (7000, -3000)   # a second, stale placement of some pasted containers


def make_pasted_page(path: Path, singles: int = 3, total: int = 5) -> None:
    """Five strokes, and a pasted copy of them PASTE_SHIFT away. The first `singles` pasted
    containers have one copy; the rest have two copies of the same time: the right one, and a
    stale one LATER_DRAG further, stored after it (so the plain copy order picks the stale one).
    Pasted ink is stored in local coordinates, placed by its container's offset."""
    g = uuid.UUID(PAGE_GUID).bytes_le
    h = Heap(int.from_bytes(g[:3], "little"))
    h.add(1, 0x120048, obj([], [(INKWIDTH, f32bits(75.0))]))
    kids = []
    for k in range(total):
        local = [(75 + j * 20, 75 + j * (5 + k)) for j in range(5)]  # a different shape each
        base = (3000 + 1000 * k, 3000)
        h.add(10 + k, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(x + base[0], y + base[1]) for x, y in local])),
                                               (STROKE_PROPS, None)]))
        h.add(20 + k, 0x2003B, obj([h.cid(10 + k)], [(INKSTROKES, 1)]))
        h.add(30 + k, 0x60014, obj([h.cid(20 + k)], [(INKDATA, None), (LAST_MODIFIED, 100)]
                                   + ink_box(base[0], base[1], 200, 200)))
        h.add(40 + k, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path(local)), (STROKE_PROPS, None)]))
        h.add(50 + k, 0x2003B, obj([h.cid(40 + k)], [(INKSTROKES, 1)]))
        right = (base[0] + PASTE_SHIFT[0], base[1] + PASTE_SHIFT[1])
        placements = [right] if k < singles else [right, (right[0] + LATER_DRAG[0], right[1] + LATER_DRAG[1])]
        for at in placements:
            h.add(60 + k, 0x60014, obj([h.cid(50 + k)], [(INKDATA, None), (LAST_MODIFIED, 500)]
                                       + ink_box(0, 0, 200, 200) + offset(*at)))
        kids += [h.cid(30 + k), h.cid(60 + k)]
    h.add(90, 0x6000C, obj(kids, [(ELEMENT_CHILDREN, len(kids)), (LAST_MODIFIED, 500)]))
    h.add(None, JCID_PAGE, obj([h.cid(90)], [(ELEMENT_CHILDREN, 1), (LAST_MODIFIED, 600), (BLOB, b"p" * 1100)]))
    path.write_bytes(h.finish())


def make_damaged_copies_file(path: Path) -> None:
    """One stroke whose newest copies are damaged, as in a file OneNote is still rewriting: its
    stroke properties' newest copy has a width of 1.4e-45 and dimension entries made of other
    bytes, and the stroke's newest copy spans 47 inches. The older copies are intact."""
    g = uuid.UUID(PAGE_GUID).bytes_le
    h = Heap(int.from_bytes(g[:3], "little"))
    dims = (b"d" * 16 + struct.pack("<iiif", -2**31, 2**31 - 1, 2, 1000.0)) * 2
    h.add(1, 0x120048, obj([], [(INKDIMENSIONS, dims), (INKWIDTH, f32bits(75.0))]))
    h.add(10, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(1000, 1000), (1100, 1050), (1150, 1100)], pressure=False)),
                                        (STROKE_PROPS, None)]))
    h.add(20, 0x2003B, obj([h.cid(10)], [(INKSTROKES, 1)]))
    h.add(30, 0x60014, obj([h.cid(20)], [(INKDATA, None), (LAST_MODIFIED, 100)]))  # no ink box to check against
    h.add(40, 0x6000C, obj([h.cid(30)], [(ELEMENT_CHILDREN, 1), (LAST_MODIFIED, 100)]))
    h.add(None, JCID_PAGE, obj([h.cid(40)], [(ELEMENT_CHILDREN, 1), (LAST_MODIFIED, 200), (BLOB, b"p" * 1100)]))
    h.add(1, 0x120048, obj([], [(INKDIMENSIONS, struct.pack("<8I", *[0x1400349E] * 8) * 2), (INKWIDTH, 1)]))
    h.add(10, 0x20047, obj([h.cid(1)], [(INKPATH, stroke_path([(1000, 1000), (120_000, 1050), (1150, 1100)], pressure=False)),
                                        (STROKE_PROPS, None)]))
    path.write_bytes(h.finish())
