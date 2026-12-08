"""MS-ONESTORE objects and property sets, as found in OneNote for Mac's working cache.

ObjectSpaceObjectPropSet (MS-ONESTORE 2.6.1):
  u32 header: object reference count in the low 24 bits, bit 30 "extended streams present",
  bit 31 "no object space ID stream"; then that many CompactIDs (u32), the optional
  object space ID and context ID streams, then a PropertySet.
PropertySet (MS-ONESTORE 2.6.7): u16 count, count u32 property IDs, then each value in ID order.
The value's shape comes from the ID's type bits, (id >> 26) & 0x1F.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

VALID_TYPES = {0x1, 0x2, 0x3, 0x4, 0x5, 0x6, 0x7, 0x8, 0x9, 0xA, 0xB, 0xC, 0xD, 0x10, 0x11}
MAX_DEPTH = 8
# Most references one object may hold. A page node has one per ink container, so a long page
# can pass 5,000; the header allows 16 million, but a false hit that
# large would be slow to read.
MAX_REFS = 1_000_000


class Bad(ValueError):
    """The bytes at this offset are not a well-formed object."""


@dataclass
class Obj:
    off: int
    end: int
    oids: list[int]
    props: dict[int, object] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return self.end - self.off


def _u32(b: bytes, o: int) -> int:
    if o + 4 > len(b):
        raise Bad("end of data")
    return struct.unpack_from("<I", b, o)[0]


def parse_propset(b: bytes, o: int, depth: int = 0):
    """Returns (props, end, object refs, object space refs, context refs)."""
    if depth > MAX_DEPTH or o + 2 > len(b):
        raise Bad("nesting or end of data")
    count = struct.unpack_from("<H", b, o)[0]
    if count == 0 or count > 400:
        raise Bad("property count")
    ids = []
    p = o + 2
    for _ in range(count):
        pid = _u32(b, p)
        t = (pid >> 26) & 0x1F
        if t not in VALID_TYPES or (t != 0x2 and pid >> 31):
            raise Bad("property type")
        ids.append(pid)
        p += 4
    props: dict[int, object] = {}
    oids = osids = ctxs = 0
    for pid in ids:
        t = (pid >> 26) & 0x1F
        if t == 0x1:
            v = None
        elif t == 0x2:
            v = bool(pid >> 31)
        elif t in (0x3, 0x4, 0x5, 0x6):
            n = {0x3: 1, 0x4: 2, 0x5: 4, 0x6: 8}[t]
            if p + n > len(b):
                raise Bad("end of data")
            v = int.from_bytes(b[p:p + n], "little")
            p += n
        elif t == 0x7:
            n = _u32(b, p)
            if n > 16_000_000 or p + 4 + n > len(b):
                raise Bad("byte vector length")
            v = bytes(b[p + 4:p + 4 + n])
            p += 4 + n
        elif t in (0x8, 0xA, 0xC):
            v = None
            oids += t == 0x8
            osids += t == 0xA
            ctxs += t == 0xC
        elif t in (0x9, 0xB, 0xD):
            n = _u32(b, p)
            if n > 100_000:
                raise Bad("reference count")
            p += 4
            v = n
            if t == 0x9:
                oids += n
            elif t == 0xB:
                osids += n
            else:
                ctxs += n
        elif t == 0x10:
            n = _u32(b, p)
            if n > 100_000:
                raise Bad("property value count")
            p += 8  # count, then the property ID describing the element sets
            sets = []
            for _ in range(n):
                sp, p, a, c, d = parse_propset(b, p, depth + 1)
                sets.append(sp)
                oids += a
                osids += c
                ctxs += d
            v = sets
        else:  # 0x11, nested property set
            sp, p, a, c, d = parse_propset(b, p, depth + 1)
            oids += a
            osids += c
            ctxs += d
            v = sp
        props[pid & 0x7FFFFFFF] = v  # keyed without the bool bit
    return props, p, oids, osids, ctxs


def parse_object(b: bytes, o: int) -> Obj:
    """Parses an ObjectSpaceObjectPropSet at offset o. Raises Bad unless the reference counts
    in the header match the references the property set uses, which rules out most false hits."""
    h = _u32(b, o)
    count = h & 0xFFFFFF
    if (h >> 24) & 0x3F or count > MAX_REFS:
        raise Bad("object header")
    ext, no_osid = (h >> 30) & 1, h >> 31
    p = o + 4
    if p + 4 * count > len(b):
        raise Bad("end of data")
    refs = p  # read once the rest checks out: most false hits fail below
    p += 4 * count
    n_osid = n_ctx = 0
    if not no_osid:
        h2 = _u32(b, p)
        n_osid = h2 & 0xFFFFFF
        if (h2 >> 24) & 0x3F or n_osid > MAX_REFS:
            raise Bad("object space ID header")
        p += 4 + 4 * n_osid
    if ext:
        h3 = _u32(b, p)
        n_ctx = h3 & 0xFFFFFF
        if (h3 >> 24) & 0x3F or n_ctx > MAX_REFS:
            raise Bad("context ID header")
        p += 4 + 4 * n_ctx
    props, end, a, c, d = parse_propset(b, p)
    if a != count or c != n_osid or d != n_ctx:
        raise Bad("reference count mismatch")
    return Obj(off=o, end=end, oids=list(struct.unpack_from(f"<{count}I", b, refs)), props=props)


def decode_uints(data: bytes) -> list[int]:
    """Little-endian base-128 integers: 7 bits per byte, high bit means another byte follows."""
    out, v, shift = [], 0, 0
    for byte in data:
        v |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            out.append(v)
            v, shift = 0, 0
    return out


def decode_ink_path(data: bytes) -> list[int]:
    """InkPath values: the first integer is the value count times 2; each value keeps its sign
    in the low bit (msiemens/onenote.rs multi_byte::decode_signed)."""
    vals = decode_uints(data)
    if not vals:
        return []
    n = vals[0] >> 1
    return [-(v >> 1) if v & 1 else v >> 1 for v in vals[1:1 + n]]


def encode_ink_path(values: list[int]) -> bytes:
    """Inverse of decode_ink_path, for building test fixtures."""
    def uint(v: int) -> bytes:
        out = bytearray()
        while True:
            byte = v & 0x7F
            v >>= 7
            out.append(byte | (0x80 if v else 0))
            if not v:
                return bytes(out)
    body = b"".join(uint((-v << 1) | 1 if v < 0 else v << 1) for v in values)
    return uint(len(values) << 1) + body
