from datetime import datetime, timezone

import pytest

from onenote_mcp.cache import CacheDir, read_page
from onenote_mcp.onestore import Bad, decode_ink_path, encode_ink_path, parse_object

from .fixtures import ELEMENT_CHILDREN, PAGE_GUID, make_cache_file, obj


def test_ink_path_round_trip():
    values = [7055, 3, -1, 0, 129, -300, 62645, -5, 22340]
    assert decode_ink_path(encode_ink_path(values)) == values


def test_ink_path_known_bytes():
    # onenote.rs test vector: [0x04, 0x06, 0x05] decodes to [3, -2]
    assert decode_ink_path(bytes([0x04, 0x06, 0x05])) == [3, -2]


def test_object_reference_counts_must_match():
    good = obj([0x01020304], [(0x20003409, None)])
    assert parse_object(good, 0).oids == [0x01020304]
    bad = obj([0x01020304, 0x05060708], [(0x20003409, None)])
    with pytest.raises(Bad):
        parse_object(bad, 0)


def test_current_version_drops_erased_ink(tmp_path):
    f = tmp_path / "00000010.bin"
    make_cache_file(f)
    page = read_page(f)
    starts = sorted(s.points[0] for s in page.strokes)
    assert starts == [(1000, 1000), (1000, 40000), (3000, 3000), (4540, 21270), (7000, 7000), (9000, 9000),
                      (11000, 11000), (12775, 25475), (13000, 13000)]  # (5000, 9000) was erased
    assert page.unresolved_links == 0
    assert page.title == "Fixture page"
    assert page.version_time == datetime(1980, 1, 1, 0, 33, 20, tzinfo=timezone.utc)


def test_points_and_pen_style(tmp_path):
    f = tmp_path / "00000010.bin"
    make_cache_file(f)
    by_start = {s.points[0]: s for s in read_page(f).strokes}
    red = by_start[(3000, 3000)]
    assert red.points == [(3000, 3000), (3500, 3600)]
    assert red.color == (0xE7, 0x12, 0x25) and red.width == 50.0
    black = by_start[(1000, 1000)]
    assert black.color == (0, 0, 0) and black.width == 75.0
    assert len(by_start[(1000, 40000)].points) == 400  # the large, record-offset-indexed stroke
    assert by_start[(7000, 7000)].points == [(7000, 7000), (7100, 7000)]  # 2-dimension stroke
    assert by_start[(7000, 7000)].pressure is None  # no pressure recorded: drawn at the pen width
    assert by_start[(1000, 1000)].pressure == [100 / 32767, 200 / 32767]  # stored as deltas, like x and y
    assert by_start[(3000, 3000)].points[0][1] == 3000  # the damaged newer copy was skipped


def test_cache_dir_finds_page_file(tmp_path):
    make_cache_file(tmp_path / "00000010.bin")
    (tmp_path / "00000011.bin").write_bytes(b"\x00" * 4096)
    cache = CacheDir(tmp_path)
    assert [f.name for f in cache.page_files()] == ["00000010.bin"]
    assert cache.file_for_page(PAGE_GUID).name == "00000010.bin"
    assert cache.file_for_page("12345678-0000-4000-8000-000000000000") is None
    assert cache.files_for_pages([PAGE_GUID, "12345678-0000-4000-8000-000000000000"]) == {PAGE_GUID: tmp_path / "00000010.bin"}
    assert cache.version_time(tmp_path / "00000010.bin") == read_page(tmp_path / "00000010.bin").version_time


def test_page_guid_stored_another_way_is_still_found(tmp_path):
    import struct, uuid
    make_cache_file(tmp_path / "00000010.bin")
    g = uuid.UUID(PAGE_GUID).bytes_le
    b = (tmp_path / "00000010.bin").read_bytes()
    (tmp_path / "00000010.bin").write_bytes(b.replace(struct.pack("<I", 16) + g, struct.pack("<I", 0xD1) + g))
    cache = CacheDir(tmp_path)
    assert cache.files_for_pages([PAGE_GUID]) == {}  # the quick map misses it
    assert cache.file_for_page(PAGE_GUID).name == "00000010.bin"  # the full scan finds it


def test_container_offsets_place_ink(tmp_path):
    f = tmp_path / "00000010.bin"
    make_cache_file(f)
    by_start = {s.points[0]: s for s in read_page(f).strokes}
    # moved container: page coordinates plus its offset; the unmoved copy of the same age loses
    assert by_start[(4540, 21270)].points == [(4540, 21270), (4640, 21370)]
    # local coordinates: the offset is the position on the page
    assert by_start[(12775, 25475)].points == [(12775, 25475), (12875, 25525)]


def test_copies_are_checked_against_their_container(tmp_path):
    f = tmp_path / "00000010.bin"
    make_cache_file(f)
    page = read_page(f)
    ys = [y for s in page.strokes for _, y in s.points]
    assert max(ys) < 100_000  # the damaged copy of the moved stroke (20 m down) was skipped
    assert (9000, 9000) in {s.points[0] for s in page.strokes}  # the stale index entry was not followed
    assert (11000, 11000) in {s.points[0] for s in page.strokes}  # a box not filled in yet checks nothing
    # container 39 has a stale entry pointing at stroke 10: it is still read as a container
    assert (13000, 13000) in {s.points[0] for s in page.strokes}
    assert [s.points[0] for s in page.strokes].count((1000, 1000)) == 1
    assert page.misplaced_strokes == 0 and page.unresolved_links == 0


def test_page_date_is_the_earliest_creation_time(tmp_path):
    f = tmp_path / "00000010.bin"
    make_cache_file(f)
    assert read_page(f).created == datetime(1980, 1, 1, 0, 6, 40, tzinfo=timezone.utc)  # 400 s


def test_objects_with_many_references_parse():
    # a long page's node has one reference per ink container, past 5,000
    ob = parse_object(obj(list(range(6000)), [(ELEMENT_CHILDREN, 6000)]), 0)
    assert len(ob.oids) == 6000 and ob.oids[-1] == 5999
    with pytest.raises(Bad):
        parse_object(obj(list(range(6000)), [(ELEMENT_CHILDREN, 5999)]), 0)  # counts must still match


def test_last_edit_is_the_newest_drawn_object(tmp_path):
    make_cache_file(tmp_path / "p.bin")
    ink = read_page(tmp_path / "p.bin")
    assert ink.version_time == datetime(1980, 1, 1, 0, 33, 20, tzinfo=timezone.utc)  # page node: 2000 s
    assert ink.last_edit == datetime(1980, 1, 1, 0, 43, 20, tzinfo=timezone.utc)  # container 36: 2600 s


def test_versions_and_stroke_times(tmp_path):
    from datetime import timedelta
    make_cache_file(tmp_path / "p.bin")
    new = read_page(tmp_path / "p.bin")
    assert new.versions == [datetime(1980, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=t) for t in (1000, 2000)]
    assert new.version == 2 and len(new.strokes) == 9
    old = read_page(tmp_path / "p.bin", 1)  # before the erase and the later strokes
    assert old.version == 1 and sorted(s.points[0] for s in old.strokes) == [(1000, 1000), (5000, 9000)]
    assert read_page(tmp_path / "p.bin", 2).strokes == new.strokes
    with pytest.raises(ValueError, match="from 1 to 2"):
        read_page(tmp_path / "p.bin", 3)
    # a stroke's time is its ink container's LastModifiedTime
    times = {s.points[0]: s.time for s in new.strokes}
    epoch = datetime(1980, 1, 1, tzinfo=timezone.utc)
    assert times[(1000, 1000)] == epoch + timedelta(seconds=1)
    assert times[(12775, 25475)] == epoch + timedelta(seconds=2600)  # container 36, moved 12700, 25400


def test_cache_dir_keeps_a_few_decoded_pages_and_is_thread_safe(tmp_path):
    import os, threading, time
    from onenote_mcp import cache as cache_mod
    for i in range(12):
        make_cache_file(tmp_path / f"{i:08d}.bin")
    cache = CacheDir(tmp_path)
    for f in cache.page_files():
        cache.page(f)
    assert len(cache._pages) == cache_mod.MAX_DECODED
    errors, stop = [], time.time() + 1.5

    def reader():
        while time.time() < stop:
            try:
                f = cache.file_for_page(PAGE_GUID)
                cache.files_for_pages([PAGE_GUID]); cache.version_time(f); cache.page(f)
            except Exception as e:  # noqa: BLE001 - any error is a failure here
                errors.append(repr(e))

    def writer():  # the copier replacing files while tools read them
        n = 0
        while time.time() < stop:
            f = tmp_path / f"{n % 12:08d}.bin"
            tmp = f.with_suffix(".tmp")
            tmp.write_bytes(f.read_bytes() + b"\0" * 8)
            os.replace(tmp, f)
            n += 1

    threads = [threading.Thread(target=reader) for _ in range(4)] + [threading.Thread(target=writer)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []


def test_pages_being_written_in_tmp_are_found(tmp_path):
    (tmp_path / "tmp").mkdir()
    make_cache_file(tmp_path / "tmp" / "000000GF.bin")  # OneNote keeps a page it is writing in cache/tmp
    cache = CacheDir(tmp_path)
    f = cache.file_for_page(PAGE_GUID)
    assert f == tmp_path / "tmp" / "000000GF.bin" and len(cache.page(f).strokes) == 9
    # the same name in both places is two files; the one with the newer version wins
    make_cache_file(tmp_path / "000000GF.bin")
    assert {cache._key(x) for x in cache.page_files()} == {"000000GF.bin", "tmp/000000GF.bin"}
    when = cache._version["tmp/000000GF.bin"]
    cache._version["000000GF.bin"] = when.replace(year=1979)
    assert cache.files_for_pages([PAGE_GUID])[PAGE_GUID] == tmp_path / "tmp" / "000000GF.bin"
    cache._version["000000GF.bin"] = when.replace(year=1981)
    assert cache.files_for_pages([PAGE_GUID])[PAGE_GUID] == tmp_path / "000000GF.bin"


def test_small_pages_without_record_headers_are_read(tmp_path):
    from .fixtures import make_small_page_file
    from onenote_mcp.cache import has_page_node, version_time
    make_small_page_file(tmp_path / "00000084.bin")
    b = (tmp_path / "00000084.bin").read_bytes()
    assert has_page_node(b)
    assert version_time(b) == datetime(1980, 1, 1, 0, 13, 20, tzinfo=timezone.utc)  # 800 s
    ink = read_page(tmp_path / "00000084.bin")
    assert [s.points for s in ink.strokes] == [[(1500, 1500), (2500, 1700)]] and ink.unresolved_links == 0
    cache = CacheDir(tmp_path)
    assert cache.file_for_page(PAGE_GUID) == tmp_path / "00000084.bin"


def test_page_node_record_with_an_exact_size_is_the_newest_version(tmp_path):
    make_cache_file(tmp_path / "p.bin")  # its newest page node's record size is not rounded to 8
    ink = read_page(tmp_path / "p.bin")
    assert ink.version == 2 and len(ink.strokes) == 9


def test_pasted_ink_takes_the_placement_its_paste_agrees_on(tmp_path):
    from .fixtures import PASTE_SHIFT, make_pasted_page
    make_pasted_page(tmp_path / "p.bin", singles=3)
    ink = read_page(tmp_path / "p.bin")
    firsts = sorted(s.points[0] for s in ink.strokes)
    sources = [(3075 + 1000 * k, 3075) for k in range(5)]
    pasted = [(x + PASTE_SHIFT[0], y + PASTE_SHIFT[1]) for x, y in sources]
    assert firsts == sorted(sources + pasted)  # the two doubtful containers follow the other three


def test_pasted_ink_keeps_the_first_choice_on_weak_evidence(tmp_path):
    from .fixtures import LATER_DRAG, PASTE_SHIFT, make_pasted_page
    make_pasted_page(tmp_path / "p.bin", singles=1)  # one agreeing stroke is not enough
    firsts = {s.points[0] for s in read_page(tmp_path / "p.bin").strokes}
    stale = (3075 + 1000 * 4 + PASTE_SHIFT[0] + LATER_DRAG[0], 3075 + PASTE_SHIFT[1] + LATER_DRAG[1])
    assert stale in firsts


def test_damaged_newest_copies_of_pen_and_stroke_are_skipped(tmp_path):
    from .fixtures import make_damaged_copies_file
    make_damaged_copies_file(tmp_path / "p.bin")
    [st] = read_page(tmp_path / "p.bin").strokes
    assert st.width == 75.0  # not the damaged copy's 1.4e-45 (drawn as a pale hairline)
    assert max(x for x, _ in st.points) == 1150  # not the damaged copy's 47-inch scribble
