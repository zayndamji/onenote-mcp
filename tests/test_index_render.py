import io

from PIL import Image

from onenote_mcp.cache import Stroke, read_page
from onenote_mcp.render import layout, render_part
from onenote_mcp.searchindex import SearchIndex

from .fixtures import PAGE_GUID, make_cache_file, make_search_index


def index(tmp_path):
    db = tmp_path / "{FIXTURE}{1}.db"
    if not db.exists():
        make_search_index(db)
    return SearchIndex(tmp_path)


def test_pages_have_section_and_notebook(tmp_path):
    pages = {p.title: p for p in index(tmp_path).pages()}
    p = pages["Fixture page"]
    assert (p.id, p.section, p.notebook) == (PAGE_GUID.upper(), "Fixture section", "Fixture notebook")
    assert p.last_modified.year == 2023


def test_page_text_in_order(tmp_path):
    idx = index(tmp_path)
    kinds = idx.page_text(idx.page("{" + PAGE_GUID.lower() + "}"))
    assert kinds == [("typed", "Fixture page"), ("typed", "typed note here")]  # handwriting left out


def test_search_ranks_by_matched_words(tmp_path):
    hits = index(tmp_path).search("Typed NOTE page")
    assert [(p.title, n) for p, n, _ in hits] == [("Fixture page", 3), ("Other page", 1)]
    assert "typed note here" in hits[0][2]
    assert index(tmp_path).search("gradient") == []  # only in handwriting recognition
    assert index(tmp_path).search("nothing-like-this") == []


def test_render_parts(tmp_path):
    make_cache_file(tmp_path / "p.bin")
    strokes = read_page(tmp_path / "p.bin").strokes
    *_, width, height, parts = layout(strokes)
    assert parts == 2  # the large stroke sits about 40 cm down: two letter-size parts
    img = Image.open(io.BytesIO(render_part(strokes, 1)))
    assert img.size == (width, 1100)
    red = Image.open(io.BytesIO(render_part([Stroke([(3000, 3000), (3500, 3600)], (231, 18, 37), 50.0)], 1)))
    assert (231, 18, 37) in {c for _, c in red.getcolors(1 << 16)}
