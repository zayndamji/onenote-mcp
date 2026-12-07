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
    assert isinstance(img, Image) and meta["parts"] == 2 and meta["strokes"] == 4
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
