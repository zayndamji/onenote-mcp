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
    assert server.recent_pages(limit=1)[0]["pages"][0]["title"] == "Fixture page"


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
    with pytest.raises(ToolError, match=r"^Part 9 does not exist: this page has 2 parts \(1 to 2, or -1 to -2 from the end\)\.$"):
        server.get_page_image(PAGE_GUID, part=9)
    with pytest.raises(ToolError, match="does not exist"):
        server.get_page_image(PAGE_GUID, part=0)


def test_errors_carry_the_copier_notice(snap):
    with pytest.raises(ToolError) as e:
        server.get_page_image(PAGE_GUID, part=9)
    assert str(e.value).startswith("NOTICE FOR CLAUDE") and str(e.value).endswith("(1 to 2, or -1 to -2 from the end).")


def test_several_parts_in_one_call(snap):
    beat(snap)
    out = server.get_page_image(PAGE_GUID, part=1, last_part=2)
    meta, label1, img1, label2, img2 = out
    assert meta["parts_shown"] == [1, 2] and label1 == "Part 1 of 2:" and label2 == "Part 2 of 2:"
    assert isinstance(img1, Image) and isinstance(img2, Image) and set(meta["image_size"]) == {"1", "2"}
    meta, _, _, _, _ = server.get_page_image(PAGE_GUID, part=1, last_part=7)  # stops at the last part
    assert meta["parts_shown"] == [1, 2]  # stops at the last part
    with pytest.raises(ToolError, match="must be at or after part"):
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
    assert meta1["parts"] == meta2["parts"] == 2 and meta2["options"]["zoom"] == 1.5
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
    assert meta["zoom1_size"] == [850, 1100]  # get_page_region's coordinate space
    full = PILImage.open(io.BytesIO(img.data)).convert("L")
    rmeta, rimg = server.get_page_region(100, 100, 160, 140, page_id=PAGE_GUID, part=1, zoom=1)
    region = PILImage.open(io.BytesIO(rimg.data)).convert("L")
    assert rmeta["image_size"] == [60, 40] and region.size == (60, 40)
    # same pixels as the matching crop of the part image (antialiasing may differ by a little)
    assert min(region.get_flattened_data()) < 250  # the red fixture stroke (thin: very light pressure) is here
    diff = ImageChops.difference(region, full.crop((100, 100, 160, 140)))
    assert max(diff.get_flattened_data()) < 40
    zmeta, zimg = server.get_page_region(100, 100, 160, 140, page_id=PAGE_GUID, part=1, zoom=3)
    assert PILImage.open(io.BytesIO(zimg.data)).size == (180, 120)


def test_region_crosses_parts_and_is_checked(snap):
    beat(snap)
    meta, _ = server.get_page_region(0, 1050, 200, 1150, page_id=PAGE_GUID, part=1)  # runs into part 2
    assert meta["image_size"] == [400, 200]
    assert "trimmed" in server.get_page_region(-50, 0, 100, 100, page_id=PAGE_GUID, part=1)[0]["trimmed"]
    for (part, *box, zoom), message in [((1, 100, 100, 50, 200, 2), "x2 > x1"), ((1, 5000, 0, 5100, 100, 2), "outside the page"),
                                        ((1, 0, 0, 850, 1100, 3), "at most"), ((1, 0, 0, 10, 10, 5), "zoom must be from 1 to 3"),
                                        ((9, 0, 0, 10, 10, 2), "Part 9 does not exist")]:
        with pytest.raises(ToolError, match=message):
            server.get_page_region(*box, page_id=PAGE_GUID, part=part, zoom=zoom)

def test_warns_when_the_index_has_a_later_edit_than_the_image(snap):
    beat(snap)
    # the fixture's index says 2023; the cache's newest version is 2000 s after 1980
    meta = server.get_page_image(PAGE_GUID)[0]
    behind = meta["behind_latest_edit"]
    assert behind.startswith("The search index records an edit at ")
    assert "days after the newest ink here" in behind and "opened in OneNote here" in behind
    assert "behind_latest_edit" in server.get_page_overview(PAGE_GUID)[0]
    assert "behind_latest_edit" in server.get_page_region(0, 0, 100, 100, page_id=PAGE_GUID)[0]
    # a few seconds' lag between the cache and the index is normal
    from datetime import timedelta
    from types import SimpleNamespace
    from onenote_mcp.searchindex import Page
    v = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)
    ink = SimpleNamespace(version_time=v - timedelta(days=2), last_edit=v)  # the page node is older
    page = lambda later: Page("X", "t", "s", "n", v + timedelta(seconds=later), snap, 1)
    assert server._behind(page(30), ink) is None and server._behind(page(-600), ink) is None
    assert ", 5 min after the newest ink" in server._behind(page(300), ink)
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
    assert server.get_page_region(0, 0, 300, 300, page_id=PAGE_GUID, version=1)[0]["version"] == "1 of 2"
    with pytest.raises(ToolError, match="No version 3 of this page"):
        server.get_page_image(PAGE_GUID, version=3)


def test_typed_text_is_flagged_on_images(snap):
    beat(snap)
    meta = server.get_page_image(PAGE_GUID)[0]
    assert meta["typed_text"] == "1 typed line not drawn: see get_page_text"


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
    for call, message in [(lambda: server.search("page", limit=0), "limit must be from 1 to 500"),
                          (lambda: server.recent_pages(limit=-1), "limit must be from 1 to 500"),
                          (lambda: server.list_pages(offset=-1), "offset must be at least 0"),
                          (lambda: server.get_page_versions(PAGE_GUID, limit=0), "limit must be from 1 to 500"),
                          (lambda: server.get_page_region(float("nan"), 0, 10, 10, page_id=PAGE_GUID), "must be numbers")]:
        with pytest.raises(ToolError, match=message):
            call()
    side = server.MAX_REGION_SIDE
    server.MAX_REGION_SIDE = 500  # the fixture page is too small to go over 3000 px at zoom 1
    try:
        with pytest.raises(ToolError, match="even at zoom 1"):
            server.get_page_region(0, 0, 800, 1000, page_id=PAGE_GUID, zoom=1)
    finally:
        server.MAX_REGION_SIDE = side


@pytest.fixture
def fast_watch(snap, monkeypatch):
    monkeypatch.setattr(server, "WATCH_POLL", 0.05)
    monkeypatch.setitem(server.BOUNDS, "quiet_seconds", (0.1, 600))
    monkeypatch.setitem(server.BOUNDS, "timeout_seconds", (0.1, 900))
    monkeypatch.setitem(server.BOUNDS, "interval_seconds", (0.1, 600))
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
    assert "paused for at least 0.5 s" in meta["result"] and meta["trigger"] == "pause" and meta["new_strokes"] == 1
    assert meta["may_be_incomplete"].startswith("may miss the newest strokes")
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
    assert "paused" in out[0]["result"] and out[0]["waited_seconds"] < 10


def test_wait_for_edits_waits_at_least_one_copy_interval(fast_watch, monkeypatch):
    monkeypatch.setattr(server, "max_per_minute", lambda: 6)  # a copy every 10 s
    out = server.wait_for_edits(PAGE_GUID, quiet_seconds=5, interval_seconds=6, timeout_seconds=0.3)
    assert out[0]["quiet_seconds"] > 10 and "raised from 5" in out[0]["quiet_seconds_note"]
    assert out[0]["interval_seconds"] > 10 and "raised from 6" in out[0]["interval_seconds_note"]


# ---- consistent options ----------------------------------------------------------------------------

def _png(img):
    from PIL import Image as PILImage
    import io
    return PILImage.open(io.BytesIO(img.data)).convert("RGB")


def test_pages_can_be_named_by_title_or_left_empty(snap):
    beat(snap)
    by_id = server.get_page_text(PAGE_GUID)[0]
    assert server.get_page_text("fixture page")[0]["id"] == by_id["id"]  # exact title, any case
    assert server.get_page_text("Fixture")[0]["id"] == by_id["id"]  # a unique part of a title
    with pytest.raises(ToolError, match=r"2 pages match 'page'"):
        server.get_page_text("page")
    with pytest.raises(ToolError, match="No page titled"):
        server.get_page_text("nothing like this")
    # empty is the page being written, for every page tool
    assert server.get_page_text()[0]["id"] == by_id["id"]
    for call in (server.get_page_image, server.get_page_overview, server.get_page_versions, server.get_page_changes):
        assert call()[0]["id"] == by_id["id"], call.__name__
    assert server.get_page_region(0, 0, 100, 100)[0]["id"] == by_id["id"]


def test_parts_count_from_the_end(snap):
    beat(snap)
    assert server.get_page_image(PAGE_GUID, part=-1)[0]["part"] == 2
    assert server.get_page_image(PAGE_GUID, part=-2, last_part=-1)[0]["parts_shown"] == [1, 2]
    assert server.current_page()[0]["part"] == 2 and server.current_page(part=1)[0]["part"] == 1
    assert server.get_page_region(0, 0, 50, 50, page_id=PAGE_GUID, part=-1)[0]["part"] == 2
    with pytest.raises(ToolError, match="Part 0 does not exist"):
        server.get_page_image(PAGE_GUID, part=0)
    with pytest.raises(ToolError, match="Part -3 does not exist"):
        server.get_page_image(PAGE_GUID, part=-3)


def test_drawing_options_apply_and_are_echoed(snap):
    beat(snap)
    meta, img = server.get_page_image(PAGE_GUID)
    assert meta["options"] == {"zoom": 1.0, "version": 0, "header": True, "ink": "color", "pen_scale": 1.0}
    red = lambda im: sum(1 for r, g, b in im.get_flattened_data() if r - g > 40)  # the faint red stroke, antialiased
    assert red(_png(img)) > 0  # the red fixture stroke
    black = _png(server.get_page_image(PAGE_GUID, ink="black")[1])
    assert red(black) == 0
    bare = _png(server.get_page_image(PAGE_GUID, header=False)[1])
    title = (90, 25, 300, 72)  # where the title and date are drawn (no fixture ink there)
    assert min(sum(c) for c in _png(img).crop(title).get_flattened_data()) < 400
    assert min(sum(c) for c in bare.crop(title).get_flattened_data()) > 700
    assert bare.size == _png(img).size  # the layout keeps the header's room
    dark = lambda im: sum(1 for c in im.get_flattened_data() if sum(c) < 300)
    assert dark(_png(server.get_page_image(PAGE_GUID, pen_scale=3)[1])) > dark(_png(img))
    for bad, message in (({"ink": "blue"}, "ink must be one of 'color', 'black'"),
                         ({"pen_scale": 9}, "pen_scale must be from 0.25 to 4"),
                         ({"zoom": float("nan")}, "zoom must be a number")):
        with pytest.raises(ToolError, match=message):
            server.get_page_image(PAGE_GUID, **bad)


def test_overview_size_and_columns(snap):
    beat(snap)
    meta, img = server.get_page_overview(PAGE_GUID, max_side=500, columns=1)
    assert max(_png(img).size) <= 500 and meta["columns"] == 1
    assert server.get_page_overview(PAGE_GUID, columns=2)[0]["columns"] == 2
    with pytest.raises(ToolError, match="max_side must be from 400 to 3000"):
        server.get_page_overview(PAGE_GUID, max_side=100)


def test_change_context_choices(snap, monkeypatch):
    beat(snap)
    since = "1980-01-01T00:40:00+00:00"
    drawn = {}
    real = server.render_window

    def spy(strokes, *a, **k):
        drawn["strokes"] = strokes
        return real(strokes, *a, **k)
    monkeypatch.setattr(server, "render_window", spy)
    colours = {}
    for c in ("grey", "hide", "color"):
        server.get_page_changes(PAGE_GUID, since=since, context=c)
        colours[c] = [st.color for st in drawn["strokes"]]
    assert len(colours["hide"]) == 1  # only the new stroke
    assert colours["grey"].count((205, 205, 205)) == 8 and (205, 205, 205) not in colours["color"]
    with pytest.raises(ToolError, match="context must be one of 'grey', 'hide', 'color'"):
        server.get_page_changes(PAGE_GUID, since=since, context="blur")


def test_list_filters_and_paging_are_shared(snap):
    beat(snap)
    assert server.search("page", section="nothing")[0]["results"] == []
    one = server.search("page", limit=1)[0]
    assert one["shown"] == 1 and one["count"] == 2 and one["truncated"]
    assert server.search("page", limit=1, offset=1)[0]["results"][0]["id"] != one["results"][0]["id"]
    assert server.recent_pages(section="fixture", limit=1, offset=1)[0]["pages"][0]["title"] == "Other page"
    assert server.list_pages(since="2023-11-14T22:18:00+00:00")[0]["count"] == 1
    assert server.get_page_versions(PAGE_GUID, limit=1, offset=1)[0]["list"] == [
        {"version": 1, "saved": server.get_page_versions(PAGE_GUID)[0]["list"][1]["saved"]}]
    ranges = server.status()[0]["option_ranges"]
    assert ranges["limit"] == [1, 500] and ranges["zoom"] == [1.0, 3.0]


# ---- export ---------------------------------------------------------------------------------------

@pytest.fixture
def home(snap, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setattr(server, "EXPORT_FOLDER", tmp_path / "home" / "OneNote Exports")
    beat(snap)
    return tmp_path / "home"


def test_export_writes_pdf_png_and_text(home):
    from PIL import Image as PILImage
    out = server.export_pages(page_ids=[PAGE_GUID])[0]
    pdf = home / "OneNote Exports" / "Fixture notebook" / "Fixture section" / "Fixture page.pdf"
    assert out["files"] == [str(pdf)] and pdf.read_bytes()[:5] == b"%PDF-"
    import re
    assert re.findall(rb"/Count (\d+)", pdf.read_bytes())[-1] == b"2"  # one PDF page per part
    png = server.export_pages(page_ids=["Fixture page"], format="png", folder="~/x")[0]
    assert [p.rsplit("/", 1)[1] for p in png["files"]] == ["Fixture page - part 1.png", "Fixture page - part 2.png"]
    txt = server.export_pages(section="fixture", format="txt", folder="~/t")[0]
    assert txt["files_written"] == 2 and "typed note here" in (home / "t/Fixture notebook/Fixture section/Fixture page.txt").read_text()


def test_export_one_file_and_only_changed(home):
    first = server.export_pages(all_pages=True, one_file=True, name="all", only_changed=True)[0]
    assert first["files"] == [str(home / "OneNote Exports" / "all.pdf")]
    assert first["not_in_cache"] == ["Other page"]
    again = server.export_pages(page_ids=[PAGE_GUID], only_changed=True)[0]
    assert again["files_written"] == 1  # per-page export is a different output from the one file
    again = server.export_pages(page_ids=[PAGE_GUID], only_changed=True)[0]
    assert again["files_written"] == 0 and again["unchanged"] == 1
    assert server.export_pages(page_ids=[PAGE_GUID], only_changed=True, zoom=2)[0]["files_written"] == 1  # new options


def test_export_needs_a_choice_and_a_safe_folder(home):
    with pytest.raises(ToolError, match="Say which pages"):
        server.export_pages()
    with pytest.raises(ToolError, match="inside the home folder"):
        server.export_pages(page_ids=[PAGE_GUID], folder="/tmp/elsewhere")
    with pytest.raises(ToolError, match="must not be inside OneNote's data or the copier's snapshot"):
        server.export_pages(page_ids=[PAGE_GUID], folder="~/Library/Containers/com.microsoft.onenote.mac/x")
    with pytest.raises(ToolError, match="one_file works with format"):
        server.export_pages(page_ids=[PAGE_GUID], one_file=True, format="png")
    with pytest.raises(ToolError, match="format must be one of 'pdf', 'png', 'txt'"):
        server.export_pages(page_ids=[PAGE_GUID], format="docx")


def test_export_command_line(home, capsys):
    from onenote_mcp import export
    assert export.main(["--page", "Fixture page", "--format", "txt"]) == 0
    assert "1 file written to" in capsys.readouterr().out
    assert export.main([]) == 1 and "Say which pages" in capsys.readouterr().err


def test_export_filters_narrow_named_pages(home):
    assert server.export_pages(page_ids=[PAGE_GUID], section="nothing")[0]["count"] == 0
    assert server.export_pages(page_ids=[PAGE_GUID], section="fixture", format="txt")[0]["count"] == 1


# ---- comparing versions and activity ---------------------------------------------------------------

def test_compare_versions_marks_added_and_erased_ink(snap):
    beat(snap)
    meta, img = server.compare_versions(1, page_id=PAGE_GUID)
    assert (meta["from_version"], meta["to_version"]) == (1, 2)
    assert (meta["added_strokes"], meta["removed_strokes"], meta["unchanged_strokes"]) == (8, 1, 1)
    assert server.compare_versions(2, 1, page_id=PAGE_GUID)[0]["from_version"] == 1  # either order
    im = _png(img)
    reddish = sum(1 for r, g, b in im.get_flattened_data() if r - g > 60 and r - b > 60)
    greenish = sum(1 for r, g, b in im.get_flattened_data() if g - r > 40 and g - b > 20)
    assert reddish > 0 and greenish > 0
    black = _png(server.compare_versions(1, page_id=PAGE_GUID, ink="black")[1])
    assert sum(1 for r, g, b in black.get_flattened_data() if r - g > 60) > 0  # red and green stay
    with pytest.raises(ToolError, match="both version 2"):
        server.compare_versions(2, 0, page_id=PAGE_GUID)
    with pytest.raises(ToolError, match="No version 9"):
        server.compare_versions(9, page_id=PAGE_GUID)


def test_page_activity_sessions(snap):
    beat(snap)
    out = server.get_page_activity(PAGE_GUID, idle_minutes=5)[0]
    # fixture stroke times: 1 to 6 s after 1980 (8 strokes in one burst) and 2600 s (the moved container 36)
    assert out["strokes"] == 9 and len(out["sessions"]) == 2
    assert out["sessions"][0]["strokes"] == 1 and out["sessions"][1]["strokes"] == 8  # newest first
    assert out["options"] == {"idle_minutes": 5}
    one = server.get_page_activity(PAGE_GUID, idle_minutes=60)[0]
    assert len(one["sessions"]) == 1 and one["active_minutes"] == round((2600 - 1) / 60, 1)
    late = server.get_page_activity(PAGE_GUID, since="1980-01-01T00:40:00+00:00")[0]
    assert late["strokes"] == 1
    with pytest.raises(ToolError, match="until .* must be after since"):
        server.get_page_activity(PAGE_GUID, since="2020-01-02", until="2020-01-01")
    with pytest.raises(ToolError, match="idle_minutes must be from 1 to 240"):
        server.get_page_activity(PAGE_GUID, idle_minutes=0)


def test_activity_across_pages(snap):
    beat(snap)
    out = server.get_activity(since="1979-12-31")[0]
    assert out["count"] == 1 and out["pages"][0]["title"] == "Fixture page" and out["strokes"] == 9
    assert list(out["by_day"]) and server.get_activity(section="nothing", since="1979-12-31")[0]["count"] == 0
    assert server.get_activity()[0]["count"] == 0  # nothing in the last day


def test_status_shows_the_copier_run(snap):
    (snap / "heartbeat.json").write_text(json.dumps({"pid": os.getpid(), "time": datetime.now(timezone.utc).isoformat(),
                                                     "maxPerMinute": 12, "copies": 7, "bytesWritten": 4096,
                                                     "lastChange": datetime.now(timezone.utc).isoformat()}))
    out = server.status()[0]
    assert out["copies_per_minute"] == 12 and out["copier_run"]["copies"] == 7
    assert out["copier_run"]["bytes_written"] == 4096 and out["copier_run"]["last_change_ago"] == "under a minute ago"


def test_wait_interval_mode_reports_while_the_user_writes(fast_watch):
    th = _writer(fast_watch, edits=10, every=0.3)  # writing for 3 s, no pause
    out = server.wait_for_edits(PAGE_GUID, mode="interval", interval_seconds=1, timeout_seconds=20)
    meta = out[0]
    assert meta["trigger"] == "interval" and meta["new_strokes"] == 1 and meta["waited_seconds"] < 3
    assert "quiet_seconds" not in meta  # not used in interval mode
    # the cursor carries on: the next call reports only ink after the last report, then the pause
    nxt = server.wait_for_edits(PAGE_GUID, mode="interval", interval_seconds=1, timeout_seconds=20,
                                cursor=meta["cursor"])[0]
    th.join()
    assert nxt["trigger"] == "interval" and nxt["since"] > meta["since"]


def test_wait_both_mode_gives_updates_then_one_pause(fast_watch):
    th = _writer(fast_watch, edits=4, every=0.3)
    first = server.wait_for_edits(PAGE_GUID, mode="both", interval_seconds=0.5, quiet_seconds=2, timeout_seconds=20)[0]
    assert first["trigger"] == "interval"
    th.join()
    # the user stopped: the next call (from the cursor) reports the pause, with any ink not yet
    # reported (a long interval here, so the pause comes first)
    paused = server.wait_for_edits(PAGE_GUID, mode="both", interval_seconds=30, quiet_seconds=1, timeout_seconds=20,
                                   cursor=first["cursor"])[0]
    assert paused["trigger"] == "pause"
    # and only once: after it, a call waits for new writing
    again = server.wait_for_edits(PAGE_GUID, mode="both", interval_seconds=0.5, quiet_seconds=1, timeout_seconds=1.5,
                                  cursor=paused["cursor"])[0]
    assert again["trigger"] == "timeout" and again["result"].startswith("No edits")


def test_wait_cursor_keeps_ink_written_between_calls(fast_watch):
    import time
    from .fixtures import make_small_page_file
    first = server.wait_for_edits(PAGE_GUID, mode="quiet", quiet_seconds=1, timeout_seconds=0.5)[0]
    time.sleep(1.1)
    make_small_page_file(fast_watch, t=_now_1980(), saved=_now_1980())  # written while "Claude" was busy
    beat(fast_watch.parents[2])
    out = server.wait_for_edits(PAGE_GUID, mode="quiet", quiet_seconds=1, timeout_seconds=20, cursor=first["cursor"])
    assert out[0]["trigger"] == "pause" and out[0]["new_strokes"] == 1


def test_wait_checks_mode_and_cursor(fast_watch):
    with pytest.raises(ToolError, match="mode must be one of 'both', 'interval', 'quiet'"):
        server.wait_for_edits(PAGE_GUID, mode="poll")
    with pytest.raises(ToolError, match="cursor must be the cursor a wait_for_edits result gave"):
        server.wait_for_edits(PAGE_GUID, cursor="yesterday")


# ---- audit fixes ------------------------------------------------------------------------------------

def test_hidden_context_keeps_the_page_layout(snap):
    beat(snap)
    since = "1980-01-01T00:43:00+00:00"  # only the stroke written at 2600 s, in part 1 of 2
    grey, hide = (server.get_page_changes(PAGE_GUID, since=since, context=c)[0] for c in ("grey", "hide"))
    assert grey["parts"] == hide["parts"] == server.get_page_image(PAGE_GUID)[0]["parts"] == 2
    assert grey["region"] == hide["region"]


def test_until_dates_and_messages(snap):
    beat(snap)
    with pytest.raises(ToolError, match="^until must be an ISO date"):
        server.get_page_activity(PAGE_GUID, until="yesterday")
    out = server.get_page_activity(PAGE_GUID, since="2026-12-07", until="2026-12-07")[0]  # the whole day
    assert out["until"].startswith("2026-12-07T23:59:59")
    assert server._since("2026-12-07T10:00:00Z").utcoffset().total_seconds() == 0  # Z, on any Python


def test_notice_gives_when_the_snapshot_was_current(snap):
    stop = datetime.now(timezone.utc).replace(microsecond=0)
    for f in (snap / "15.0" / "cache").iterdir():  # last copied an hour before the copier stopped
        os.utime(f, (stop.timestamp() - 3600,) * 2)
    (snap / "stopped.json").write_text(json.dumps({"signal": "SIGINT", "time": stop.isoformat()}))
    state = server.copier_state()
    assert state["current_as_of"] == stop.astimezone().isoformat(timespec="seconds")  # not the older last copy
    notice = server.status()[0]
    assert f"these notes are as they were {state['current_as_of_ago']} ({state['current_as_of']})" in notice
    assert "((" not in notice and "))" not in notice
    (snap / "stopped.json").write_text(json.dumps({"signal": "PARENT", "time": stop.isoformat()}))
    assert "stopped because the program that started it ended" in server.status()[0]


def test_tools_say_they_only_read(snap):
    tools = {t.name: t.annotations for t in server.mcp._tool_manager.list_tools()}
    assert all(a.read_only_hint for n, a in tools.items() if n != "export_pages")
    assert tools["export_pages"].read_only_hint is False and tools["export_pages"].destructive_hint is False


def test_wait_returns_when_the_copier_stops(fast_watch):
    import threading, time

    def stop():
        time.sleep(0.3)
        (fast_watch.parents[2] / "heartbeat.json").unlink()
    th = threading.Thread(target=stop)
    th.start()
    out = server.wait_for_edits(PAGE_GUID, timeout_seconds=20)
    th.join()
    status = next(x for x in out if isinstance(x, dict))
    assert status["trigger"] == "copier_stopped" and status["waited_seconds"] < 5


def test_wait_reports_progress(fast_watch, monkeypatch):
    sent = []
    monkeypatch.setattr(server, "PROGRESS_EVERY", 0.1)
    monkeypatch.setattr(server, "_progress", lambda ctx, done, total, message: sent.append((done, total, message)))
    server.wait_for_edits(PAGE_GUID, mode="quiet", timeout_seconds=0.5)
    assert sent and sent[-1][1] == 0.5 and "watching" in sent[-1][2]


def test_versions_are_listed_without_drawing(snap, monkeypatch):
    beat(snap)
    from onenote_mcp import cache
    monkeypatch.setattr(cache, "read_page", lambda *a, **k: pytest.fail("decoded the page"))
    out = server.get_page_versions(PAGE_GUID)[0]
    assert out["versions"] == 2 and [r["version"] for r in out["list"]] == [2, 1]


def test_a_file_removed_by_the_copier_is_not_a_crash(snap):
    beat(snap)
    c = server._cachedir()
    f = c.files_for_pages([PAGE_GUID])[PAGE_GUID]
    f.unlink()
    assert c.version_time(f) is None and c.guids_in(f, [PAGE_GUID]) == []


def test_export_one_file_only_changed_skips_repeats(home):
    first = server.export_pages(page_ids=[PAGE_GUID], one_file=True, only_changed=True)[0]
    assert first["files"] == [str(home / "OneNote Exports" / "OneNote export.pdf")]
    again = server.export_pages(page_ids=[PAGE_GUID], one_file=True, only_changed=True)[0]
    assert again["files_written"] == 0 and again["unchanged"] == 1
    assert server.export_pages(page_ids=[PAGE_GUID], one_file=True, only_changed=True, ink="black")[0]["files_written"] == 1


def test_export_removes_parts_a_page_no_longer_has(home, monkeypatch):
    folder = home / "OneNote Exports" / "Fixture notebook" / "Fixture section"
    server.export_pages(page_ids=[PAGE_GUID], format="png")
    assert (folder / "Fixture page - part 2.png").exists()
    monkeypatch.setattr(server, "BASE_PART", 5000)  # taller parts: the page now fits in one
    out = server.export_pages(page_ids=[PAGE_GUID], format="png")[0]
    assert out["removed_old_files"] == 1 and not (folder / "Fixture page - part 2.png").exists()
    assert (folder / "Fixture page - part 1.png").exists()


def test_export_names_that_differ_only_in_case_do_not_collide(home, monkeypatch):
    from onenote_mcp.searchindex import SearchIndex
    real = SearchIndex.pages

    def pages(self):
        out = real(self)
        out[1].title = "FIXTURE page"  # the other page, same name on a case-insensitive disk
        return out
    monkeypatch.setattr(SearchIndex, "pages", pages)
    out = server.export_pages(section="fixture", format="txt")[0]
    assert out["files_written"] == 2 and len({f.lower() for f in out["files"]}) == 2


def test_search_wildcards_match_themselves(snap):
    beat(snap)
    import sqlite3
    db = next((snap / "15.0" / "FullTextSearchIndex").glob("*.db"))
    con = sqlite3.connect(db)
    con.execute("INSERT INTO PageElements (GOID, Text, Jcid, EntityRowId) VALUES ('{E}{1}', 'x_1 and 50% ÉCOLE', 393230, 3)")
    con.commit()
    con.close()
    assert server.search("x_1")[0]["count"] == 1 and server.search("x1")[0]["count"] == 0
    assert server.search("50%")[0]["count"] == 1 and server.search("école")[0]["count"] == 1
