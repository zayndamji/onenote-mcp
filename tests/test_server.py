import json
import os
from datetime import datetime, timezone

import pytest
from mcp.server.mcpserver import Image

from onenote_mcp import server
from onenote_mcp.snapshot import START_COMMAND

from .fixtures import PAGE_GUID, make_snapshot


@pytest.fixture
def snap(tmp_path, monkeypatch):
    root = make_snapshot(tmp_path / "snapshot")
    monkeypatch.setenv("ONENOTE_MCP_SNAPSHOT", str(root))
    server._cache = None
    return root


def beat(root, pid=None, when=None):
    (root / "heartbeat.json").write_text(json.dumps(
        {"pid": pid or os.getpid(), "time": (when or datetime.now(timezone.utc)).isoformat()}))


def test_notice_when_copier_not_running(snap):
    out = server.status()
    assert out[0].startswith("NOTICE FOR CLAUDE: The OneNote copier is not running")
    assert START_COMMAND in out[0] and "Do not start the copier yourself" in out[0]
    assert out[1]["copier_running"] is False


def test_notice_when_heartbeat_stale_or_process_gone(snap):
    beat(snap, when=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert server.status()[0].startswith("NOTICE FOR CLAUDE")
    beat(snap, pid=2 ** 22 + 12345)
    assert server.status()[0].startswith("NOTICE FOR CLAUDE")


def test_no_notice_while_copier_runs(snap):
    beat(snap)
    out = server.status()
    assert len(out) == 1 and out[0]["copier_running"] is True and out[0]["pages"] == 2


def test_list_search_text(snap):
    beat(snap)
    pages = server.list_pages(notebook="fixture")[0]["pages"]
    assert {p["title"] for p in pages} == {"Fixture page", "Other page"}
    hits = server.search("typed note")[0]["results"]
    assert hits[0]["id"] == PAGE_GUID.upper()
    text = server.get_page_text(PAGE_GUID)[0]["text"]
    assert text == "Fixture page\ntyped note here"
    assert server.recent_pages(1)[0]["pages"][0]["title"] == "Fixture page"


def test_page_image_parts(snap):
    beat(snap)
    meta, img = server.get_page_image(PAGE_GUID)
    assert isinstance(img, Image) and meta["parts"] == 2 and meta["strokes"] == 9
    assert meta["created"].startswith("1980-01-01") or meta["created"].startswith("1979-12-31")  # local time
    meta2, _ = server.get_page_image(PAGE_GUID, part=2)
    assert meta2["part"] == 2


def test_page_not_in_cache_and_unknown_page(snap):
    beat(snap)
    other = server.list_pages()[0]["pages"]
    other_id = next(p["id"] for p in other if p["title"] == "Other page")
    assert "not in OneNote's cache" in server.get_page_image(other_id)[0]["message"]
    assert server.get_page_image("00000000-0000-4000-8000-000000000000")[0].startswith("No page with ID")


def test_current_page_defaults_to_last_part(snap):
    beat(snap)
    meta, img = server.current_page()
    assert meta["title"] == "Fixture page" and meta["part"] == meta["parts"] == 2


def test_part_out_of_range_is_an_error(snap):
    beat(snap)
    out = server.get_page_image(PAGE_GUID, part=9)
    assert len(out) == 1 and out[0]["error"] == "Part 9 does not exist: this page has 2 parts (1 to 2)."
    assert "error" in server.get_page_image(PAGE_GUID, part=0)[0]


def test_stale_results_are_marked_inside(snap):
    meta, img = server.get_page_image(PAGE_GUID)[1:]
    assert meta["stale_snapshot"].startswith("Old snapshot: the copier is not running")
    beat(snap)
    assert "stale_snapshot" not in server.get_page_image(PAGE_GUID)[0]


def test_notice_says_why_the_copier_stopped(snap):
    (snap / "stopped.json").write_text(json.dumps({"signal": "SIGHUP", "time": datetime.now(timezone.utc).isoformat()}))
    assert "stopped because its Terminal window was closed" in server.status()[0]
    (snap / "stopped.json").write_text(json.dumps({"signal": "SIGINT", "time": datetime.now(timezone.utc).isoformat()}))
    assert "was stopped with Ctrl+C under a minute ago" in server.status()[0]
    beat(snap, pid=2 ** 22 + 12345)
    assert "ended without stopping cleanly (killed or crashed)" in server.status()[0]
    beat(snap, when=datetime(2020, 1, 1, tzinfo=timezone.utc))
    assert "is open but has not checked in" in server.status()[0]


def test_zoom_sharpens_without_changing_parts(snap):
    beat(snap)
    meta1, img1 = server.get_page_image(PAGE_GUID, part=2)
    meta2, img2 = server.get_page_image(PAGE_GUID, part=2, zoom=1.5)
    assert meta1["parts"] == meta2["parts"] == 2 and meta2["zoom"] == 1.5
    from PIL import Image as PILImage
    import io
    w1, w2 = (PILImage.open(io.BytesIO(i.data)).size for i in (img1, img2))
    assert w2 == tuple(meta2["image_size"]) and abs(w2[0] - 1.5 * w1[0]) <= 2
    assert server.get_page_image(PAGE_GUID, zoom=4)[0].startswith("zoom must be from 1 to 3")
    meta3, _ = server.current_page(zoom=2)
    assert meta3["part"] == meta3["parts"] == 2


def test_region_matches_the_part_image(snap):
    beat(snap)
    from PIL import Image as PILImage, ImageChops
    import io
    meta, img = server.get_page_image(PAGE_GUID, part=1)
    assert "get_page_region takes x, y as pixels of this part's image at zoom 1" in meta["region_coordinates"]
    full = PILImage.open(io.BytesIO(img.data)).convert("L")
    rmeta, rimg = server.get_page_region(PAGE_GUID, 1, 100, 100, 160, 140, zoom=1)
    region = PILImage.open(io.BytesIO(rimg.data)).convert("L")
    assert rmeta["image_size"] == [60, 40] and region.size == (60, 40)
    # same pixels as the matching crop of the part image (antialiasing may differ by a little)
    assert min(region.get_flattened_data()) < 250  # the red fixture stroke (thin: very light pressure) is here
    diff = ImageChops.difference(region, full.crop((100, 100, 160, 140)))
    assert max(diff.get_flattened_data()) < 40
    zmeta, zimg = server.get_page_region(PAGE_GUID, 1, 100, 100, 160, 140, zoom=3)
    assert PILImage.open(io.BytesIO(zimg.data)).size == (180, 120)


def test_region_crosses_parts_and_is_checked(snap):
    beat(snap)
    meta, _ = server.get_page_region(PAGE_GUID, 1, 0, 1050, 200, 1150)  # runs into part 2
    assert meta["image_size"] == [400, 200]
    assert "trimmed" in server.get_page_region(PAGE_GUID, 1, -50, 0, 100, 100)[0]["note"]
    assert "x2 > x1" in server.get_page_region(PAGE_GUID, 1, 100, 100, 50, 200)[0]
    assert "outside the page" in server.get_page_region(PAGE_GUID, 1, 5000, 0, 5100, 100)[0]["error"]
    assert "at most" in server.get_page_region(PAGE_GUID, 1, 0, 0, 850, 1100, zoom=4)[0]["error"]
    assert server.get_page_region(PAGE_GUID, 1, 0, 0, 10, 10, zoom=5)[0].startswith("zoom must be from 1 to 4")
