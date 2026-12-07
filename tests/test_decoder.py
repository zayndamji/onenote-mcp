from datetime import datetime, timezone

import pytest

from onenote_mcp.cache import CacheDir, read_page
from onenote_mcp.onestore import Bad, decode_ink_path, encode_ink_path, parse_object

from .fixtures import PAGE_GUID, make_cache_file, obj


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
    assert starts == [(1000, 1000), (1000, 40000), (3000, 3000), (7000, 7000)]  # (5000, 9000) was erased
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
    assert by_start[(3000, 3000)].points[0][1] == 3000  # the damaged newer copy was skipped


def test_cache_dir_finds_page_file(tmp_path):
    make_cache_file(tmp_path / "00000010.bin")
    (tmp_path / "00000011.bin").write_bytes(b"\x00" * 4096)
    cache = CacheDir(tmp_path)
    assert [f.name for f in cache.page_files()] == ["00000010.bin"]
    assert cache.file_for_page(PAGE_GUID).name == "00000010.bin"
    assert cache.file_for_page("12345678-0000-4000-8000-000000000000") is None
