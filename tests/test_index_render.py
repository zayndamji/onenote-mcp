import io

from PIL import Image

from onenote_mcp.cache import Stroke, read_page
from datetime import datetime, timezone

from onenote_mcp.render import Header, layout, render_part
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
    assert [(h.page.title, h.matched_words) for h in hits] == [("Fixture page", 3), ("Other page", 1)]
    assert hits[0].found_in == ["title", "typed"] and "typed note here" in hits[0].snippet
    assert index(tmp_path).search("nothing-like-this") == []


def test_search_matches_handwriting_guesses(tmp_path):
    hits = index(tmp_path).search("gradient")
    assert {h.page.title for h in hits} == {"Fixture page", "Other page"}
    assert all(h.found_in == ["handwriting"] for h in hits)
    snip = next(h.snippet for h in hits if h.page.title == "Other page")
    assert snip == "Handwriting, OneNote's best guesses: Lagrange"  # first guess of each word
    assert index(tmp_path).search("gradlent")[0].page.title == "Fixture page"  # any guess matches
    assert index(tmp_path).search("gradient", handwriting=False) == []
    # typed text outranks handwriting for the same number of words
    assert [h.page.title for h in index(tmp_path).search("typed gradient")][0] == "Fixture page"


def test_render_parts(tmp_path):
    make_cache_file(tmp_path / "p.bin")
    strokes = read_page(tmp_path / "p.bin").strokes
    *_, width, height, parts = layout(strokes)
    assert parts == 2  # the large stroke sits about 40 cm down: two letter-size parts
    img = Image.open(io.BytesIO(render_part(strokes, 1)))
    assert img.size == (width, 1100)
    red = Image.open(io.BytesIO(render_part([Stroke([(3000, 3000), (3500, 3600)], (231, 18, 37), 50.0)], 1)))
    reds = [c for _, c in red.convert("RGB").getcolors(1 << 16) if c[0] > 200 and c[1] < 90 and c[2] < 100]
    assert reds  # antialiased, so the edges blend with white but the middle stays red


def test_header_draws_title_and_date_on_part_one(tmp_path):
    make_cache_file(tmp_path / "p.bin")
    strokes = read_page(tmp_path / "p.bin").strokes
    hd = Header("Fixture page", datetime(2026, 12, 7, 21, 15, tzinfo=timezone.utc))
    assert layout(strokes, header=hd)[1:3] == layout(strokes)[1:3]  # the header does not move the ink
    img = Image.open(io.BytesIO(render_part(strokes, 1, header=hd))).convert("RGB")
    title = img.crop((90, 25, 300, 48))  # right of the fixture stroke at x 39-79 px; cap height above the baseline
    assert min(sum(c) for c in title.get_flattened_data()) < 100  # dark title text
    date = img.crop((90, 60, 300, 72))
    assert (118, 118, 118) in set(date.get_flattened_data())  # grey date line
    plain = Image.open(io.BytesIO(render_part(strokes, 1))).convert("RGB")
    assert min(sum(c) for c in plain.crop((90, 25, 300, 72)).get_flattened_data()) > 700  # nothing there without it
    part2 = Image.open(io.BytesIO(render_part(strokes, 2, header=hd))).convert("RGB")
    assert part2.size[0] == img.size[0]


def test_strokes_are_round_and_follow_pressure():
    light = Stroke([(2540, 2540), (5080, 2540)], (0, 0, 0), 200.0, [0.25, 0.25])  # 2 mm pen, light
    firm = Stroke([(2540, 2540), (5080, 2540)], (0, 0, 0), 200.0, [0.75, 0.75])
    def thickness(st):
        img = Image.open(io.BytesIO(render_part([st], 1))).convert("L")
        col = [img.getpixel((150, y)) for y in range(img.height)]
        return sum(1 for v in col if v < 128)
    assert thickness(light) < thickness(Stroke(light.points, (0, 0, 0), 200.0)) < thickness(firm)
    img = Image.open(io.BytesIO(render_part([firm], 1))).convert("L")
    assert img.getpixel((100 - 4, 100)) < 128  # round cap reaches past the first point
    assert 0 < img.getpixel((150, 100 - 5)) < 255 or img.getpixel((150, 100 - 4)) < 255  # antialiased edge
