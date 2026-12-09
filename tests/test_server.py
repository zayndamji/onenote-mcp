import json
import os
from datetime import datetime, timezone

import pytest
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError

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


def pages_of(listing):
    lines = [line for secs in listing["notebooks"].values() for ps in secs.values() for line in ps]
    return [dict(zip(("title", "id", "last_modified"), line.split(" | "))) for line in lines]


def test_list_search_text(snap):
    beat(snap)
    out = server.list_pages(notebook="fixture")[0]
    assert list(out["notebooks"]) == ["Fixture notebook"]
    assert list(out["notebooks"]["Fixture notebook"]) == ["Fixture section"]
    assert {p["title"] for p in pages_of(out)} == {"Fixture page", "Other page"}
    page2 = server.list_pages(limit=1, offset=1)[0]
    assert page2["shown"] == 1 and not page2["truncated"] and pages_of(page2)[0]["title"] == "Other page"
    assert server.list_pages(limit=1)[0]["truncated"]
    hits = server.search("typed note")[0]["results"]
    assert hits[0]["id"] == PAGE_GUID.upper() and hits[0]["found_in"] == ["typed"]
    assert {h["title"] for h in server.search("gradient")[0]["results"]} == {"Fixture page", "Other page"}
    text = server.get_page_text(PAGE_GUID)[0]["text"]
    assert text == "Fixture page\ntyped note here"
    assert server.recent_pages(1)[0]["pages"][0]["title"] == "Fixture page"


def test_list_sections(snap):
    beat(snap)
    nb = server.list_sections()[0]["notebooks"]
    assert nb == [{"notebook": "Fixture notebook", "sections": [
        {"section": "Fixture section", "pages": 2, "last_modified": nb[0]["sections"][0]["last_modified"]}]}]
    assert nb[0]["sections"][0]["last_modified"].startswith("2023-11-1")


def test_recent_pages_since(snap):
    beat(snap)
    out = server.recent_pages(since="2023-11-14T22:18:00+00:00")[0]  # between the two pages' edits
    assert [p["title"] for p in out["pages"]] == ["Fixture page"] and out["count"] == 1
    assert len(server.recent_pages(since="2020-01-01")[0]["pages"]) == 2
    with pytest.raises(ToolError, match="since must be an ISO date"):
        server.recent_pages(since="yesterday")

def test_page_image_parts(snap):
    beat(snap)
    meta, img = server.get_page_image(PAGE_GUID)
    assert isinstance(img, Image) and meta["parts"] == 2 and meta["strokes"] == 9
    assert meta["created"].startswith("1980-01-01") or meta["created"].startswith("1979-12-31")  # local time
    meta2, _ = server.get_page_image(PAGE_GUID, part=2)
    assert meta2["part"] == 2


def test_page_not_in_cache_and_unknown_page(snap):
    beat(snap)
    other_id = next(p["id"] for p in pages_of(server.list_pages()[0]) if p["title"] == "Other page")
    assert "not in OneNote's cache" in server.get_page_image(other_id)[0]["message"]
    assert "not in OneNote's cache" in server.get_page_overview(other_id)[0]["message"]
    with pytest.raises(ToolError, match="No page with ID"):
        server.get_page_image("00000000-0000-4000-8000-000000000000")

def test_current_page_defaults_to_last_part(snap):
    beat(snap)
    meta, img = server.current_page()
    assert meta["title"] == "Fixture page" and meta["part"] == meta["parts"] == 2


def test_part_out_of_range_is_an_error(snap):
    beat(snap)
    with pytest.raises(ToolError, match=r"^Part 9 does not exist: this page has 2 parts \(1 to 2\)\.$"):
        server.get_page_image(PAGE_GUID, part=9)
    with pytest.raises(ToolError, match="does not exist"):
        server.get_page_image(PAGE_GUID, part=0)


def test_errors_carry_the_copier_notice(snap):
    with pytest.raises(ToolError) as e:
        server.get_page_image(PAGE_GUID, part=9)
    assert str(e.value).startswith("NOTICE FOR CLAUDE") and str(e.value).endswith("(1 to 2).")


def test_several_parts_in_one_call(snap):
    beat(snap)
    out = server.get_page_image(PAGE_GUID, part=1, last_part=2)
    meta, label1, img1, label2, img2 = out
    assert meta["parts_shown"] == [1, 2] and label1 == "Part 1 of 2:" and label2 == "Part 2 of 2:"
    assert isinstance(img1, Image) and isinstance(img2, Image) and set(meta["image_size"]) == {"1", "2"}
    meta, _, _, _, _ = server.get_page_image(PAGE_GUID, part=1, last_part=7)  # stops at the last part
    assert "Part 2 is the last part" in meta["note"]
    with pytest.raises(ToolError, match="at least part"):
        server.get_page_image(PAGE_GUID, part=2, last_part=1)
    server.MAX_PARTS_PER_CALL = 1
    try:
        with pytest.raises(ToolError, match="At most 1 parts per call"):
            server.get_page_image(PAGE_GUID, part=1, last_part=2)
    finally:
        server.MAX_PARTS_PER_CALL = 4


def test_overview_shows_every_part(snap):
    beat(snap)
    from PIL import Image as PILImage
    import io
    meta, img = server.get_page_overview(PAGE_GUID)
    sheet = PILImage.open(io.BytesIO(img.data)).convert("L")
    assert list(sheet.size) == meta["image_size"] and max(sheet.size) <= 1568
    assert meta["parts"] == 2 and set(meta["part_positions"]) == {"1", "2"}
    # the 400-point stroke at y 40000 (475 zoom 1 px into part 2, x 39 to 196) shows in part 2
    s = meta["scale"]
    x, y = meta["part_positions"]["2"]
    band = sheet.crop((x + round(39 * s), y + round(475 * s) - 3, x + round(196 * s), y + round(476 * s) + 3))
    assert min(band.get_flattened_data()) < 200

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
    with pytest.raises(ToolError, match="zoom must be from 1 to 3"):
        server.get_page_image(PAGE_GUID, zoom=4)
    meta3, _ = server.current_page(zoom=2)
    assert meta3["part"] == meta3["parts"] == 2

def test_region_matches_the_part_image(snap):
    beat(snap)
    from PIL import Image as PILImage, ImageChops
    import io
    meta, img = server.get_page_image(PAGE_GUID, part=1)
    assert "get_page_region takes x, y as pixels of a part's image at zoom 1" in meta["region_coordinates"]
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
    for args, message in [((1, 100, 100, 50, 200), "x2 > x1"), ((1, 5000, 0, 5100, 100), "outside the page"),
                          ((1, 0, 0, 850, 1100, 3), "at most"), ((1, 0, 0, 10, 10, 5), "zoom must be from 1 to 3"),
                          ((9, 0, 0, 10, 10), "Part 9 does not exist")]:
        with pytest.raises(ToolError, match=message):
            server.get_page_region(PAGE_GUID, *args)

def test_warns_when_the_index_has_a_later_edit_than_the_image(snap):
    beat(snap)
    # the fixture's index says 2023; the cache's newest version is 2000 s after 1980
    meta = server.get_page_image(PAGE_GUID)[0]
    behind = meta["behind_latest_edit"]
    assert behind.startswith("This image may be missing the latest edit: the search index records an edit at ")
    assert "days after the newest part" in behind and "opened in OneNote on this Mac" in behind
    assert "behind_latest_edit" in server.get_page_overview(PAGE_GUID)[0]
    assert "behind_latest_edit" in server.get_page_region(PAGE_GUID, 1, 0, 0, 100, 100)[0]
    # a few seconds' lag between the cache and the index is normal
    from datetime import timedelta
    from types import SimpleNamespace
    from onenote_mcp.searchindex import Page
    v = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)
    ink = SimpleNamespace(version_time=v - timedelta(days=2), last_edit=v)  # the page node is older
    page = lambda later: Page("X", "t", "s", "n", v + timedelta(seconds=later), snap, 1)
    assert server._behind(page(30), ink) is None and server._behind(page(-600), ink) is None
    assert ", 5 min after the newest part" in server._behind(page(300), ink)
    assert ", 3 h 20 min after" in server._behind(page(12_000), ink)
    assert server._behind(None, ink) is None


def test_changes_show_only_recent_ink(snap):
    beat(snap)
    # container 36's stroke changed at 1980-01-01 00:43:20 UTC, everything else by 00:33:20
    meta, img = server.get_page_changes(PAGE_GUID, since="1980-01-01T00:40:00+00:00", zoom=2)
    assert meta["new_strokes"] == 1 and meta["of_strokes"] == 9
    assert meta["new_ink_from"] == meta["new_ink_to"]
    assert set(meta["region"]) == {"part", "x1", "y1", "x2", "y2"} and meta["parts_with_new_ink"] == [1]
    from PIL import Image as PILImage
    import io
    assert list(PILImage.open(io.BytesIO(img.data)).size) == meta["image_size"]
    none = server.get_page_changes(PAGE_GUID, since="15m")[0]
    assert none["new_strokes"] == 0 and "The newest ink is from 19" in none["message"]  # 1980 UTC, in local time
    assert server.get_page_changes(since="1980-01-01T00:40:00+00:00")[0]["title"] == "Fixture page"  # current page
    with pytest.raises(ToolError, match="since must be"):
        server.get_page_changes(PAGE_GUID, since="yesterday")


def test_since_takes_a_time_ago():
    now = datetime.now().astimezone()
    for text, secs in (("90s", 90), ("15m", 900), ("2 h", 7200), ("3 days ago", 259200), ("1.5h", 5400)):
        assert abs((now - server._since(text)).total_seconds() - secs) < 5, text
    assert server._since("") is None


def test_versions_and_old_images(snap):
    beat(snap)
    out = server.get_page_versions(PAGE_GUID)[0]
    assert out["versions"] == 2 and [v["version"] for v in out["list"]] == [2, 1]
    old = server.get_page_image(PAGE_GUID, version=1)[0]
    assert old["version"] == "1 of 2" and old["strokes"] == 2 and "not the current page" in old["old_version"]
    assert "behind_latest_edit" not in old  # old versions are not compared with the latest edit
    cur = server.get_page_image(PAGE_GUID)[0]
    assert cur["version"] == "2 of 2" and "old_version" not in cur
    assert server.get_page_overview(PAGE_GUID, version=1)[0]["strokes"] == 2
    assert server.get_page_region(PAGE_GUID, 1, 0, 0, 300, 300, version=1)[0]["version"] == "1 of 2"
    with pytest.raises(ToolError, match="No version 3 of this page"):
        server.get_page_image(PAGE_GUID, version=3)


def test_typed_text_is_flagged_on_images(snap):
    beat(snap)
    meta = server.get_page_image(PAGE_GUID)[0]
    assert meta["typed_text"] == "This page also has 1 line of typed text that the images do not draw: call get_page_text."


def test_current_page_names_a_newer_page_not_in_the_cache(snap):
    beat(snap)
    import sqlite3
    from .fixtures import filetime
    assert "newer_page" not in server.current_page()[0]
    con = sqlite3.connect(snap / "15.0" / "FullTextSearchIndex" / "{FIXTURE}{1}.db")
    con.execute("UPDATE Entities SET LastModifiedTime = ? WHERE Title = 'Other page'", (filetime(1_800_000_000),))
    con.commit()
    con.close()
    meta = server.current_page()[0]
    assert meta["title"] == "Fixture page" and meta["newer_page"].startswith('The search index shows a later edit on another page, "Other page"')


def test_counts_and_coordinates_are_checked(snap):
    beat(snap)
    for call, message in [(lambda: server.search("page", limit=0), "limit must be at least 1"),
                          (lambda: server.recent_pages(limit=-1), "limit must be at least 1"),
                          (lambda: server.list_pages(offset=-1), "offset must be at least 0"),
                          (lambda: server.get_page_versions(PAGE_GUID, limit=0), "limit must be at least 1"),
                          (lambda: server.get_page_region(PAGE_GUID, 1, float("nan"), 0, 10, 10), "must be numbers")]:
        with pytest.raises(ToolError, match=message):
            call()
    side = server.MAX_REGION_SIDE
    server.MAX_REGION_SIDE = 500  # the fixture page is too small to go over 3000 px at zoom 1
    try:
        with pytest.raises(ToolError, match="even at zoom 1"):
            server.get_page_region(PAGE_GUID, 1, 0, 0, 800, 1000, zoom=1)
    finally:
        server.MAX_REGION_SIDE = side


@pytest.fixture
def fast_watch(snap, monkeypatch):
    monkeypatch.setattr(server, "WATCH_POLL", 0.05)
    monkeypatch.setattr(server, "QUIET_RANGE", (0.1, 600))
    monkeypatch.setattr(server, "TIMEOUT_RANGE", (0.1, 900))
    monkeypatch.setattr(server, "max_per_minute", lambda: 6000)  # a copy every 10 ms
    beat(snap)
    return snap / "15.0" / "cache" / "00000010.bin"


def _now_1980() -> int:
    return int(datetime.now(timezone.utc).timestamp()) - 315_532_800


def _writer(path, edits: int, every: float):
    """Stands in for the user: rewrites the page with a newer stroke time, edits times."""
    import threading, time
    from .fixtures import make_small_page_file

    def run():
        for _ in range(edits):
            time.sleep(every)
            now = _now_1980() + 1
            make_small_page_file(path, t=now, saved=now)
            beat(path.parents[2])
    th = threading.Thread(target=run)
    th.start()
    return th


def test_wait_for_edits_returns_after_the_user_pauses(fast_watch):
    th = _writer(fast_watch, edits=1, every=0.3)
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=0.5, timeout_seconds=20)
    th.join()
    meta = out[0]
    assert "then paused for at least 0.5 s" in meta["result"] and meta["new_strokes"] == 1
    assert meta["may_be_incomplete"].startswith("This may not show every edit.")
    assert isinstance(out[-1], Image)
    assert meta["waited_seconds"] < 10


def test_wait_for_edits_times_out_without_edits_or_while_writing(fast_watch):
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=0.5, timeout_seconds=0.5)
    assert len(out) == 1 and out[0]["result"].startswith('No edits in') and "may_be_incomplete" in out[0]
    th = _writer(fast_watch, edits=12, every=0.25)  # keeps writing past the timeout
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=2, timeout_seconds=1.5)
    th.join()
    assert "was still writing when the wait ended" in out[0]["result"] and isinstance(out[-1], Image)


def test_wait_for_edits_needs_the_copier_and_checks_its_arguments(snap):
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=5, timeout_seconds=10)
    assert out[0].startswith("NOTICE FOR CLAUDE") and "nothing to wait for" in out[1]
    beat(snap)
    with pytest.raises(ToolError, match="quiet_seconds must be from 5 to 600"):
        server.wait_for_edits(PAGE_GUID, quiet_seconds=1)
    with pytest.raises(ToolError, match="timeout_seconds must be from 10 to 900"):
        server.wait_for_edits(PAGE_GUID, timeout_seconds=5000)


def test_wait_for_edits_ends_when_an_edit_time_is_ahead_of_this_clock(fast_watch):
    import threading, time
    from .fixtures import make_small_page_file

    def run():
        time.sleep(0.3)
        make_small_page_file(fast_watch, t=_now_1980() + 100, saved=_now_1980() + 100)  # another device's clock
    th = threading.Thread(target=run)
    th.start()
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=0.5, timeout_seconds=20)
    th.join()
    assert "then paused" in out[0]["result"] and out[0]["waited_seconds"] < 10


def test_wait_for_edits_waits_at_least_one_copy_interval(fast_watch, monkeypatch):
    monkeypatch.setattr(server, "max_per_minute", lambda: 6)  # a copy every 10 s
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=5, timeout_seconds=0.3)
    assert out[0]["quiet_seconds"] > 10 and "raised from 5" in out[0]["quiet_note"]
