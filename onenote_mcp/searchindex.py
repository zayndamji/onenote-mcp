"""OneNote for Mac's full-text search index (15.0/FullTextSearchIndex/*.db, one SQLite file per notebook).

Entities: Type 1 page, 2 section, 4 notebook; a page's ParentGOID is its section's GOID, a
section's is its notebook's. LastModifiedTime is a Windows FILETIME.
PageElements: one row per line of typed text, or per word of OneNote's handwriting recognition,
in rowid order. A handwriting row holds OneNote's guesses for the word, best first, joined by
"...". Page text is typed text only (handwriting is read from page images), but
search also matches handwriting guesses, to find pages.
OneNote writes this index when you switch pages, so it can lag the cache by a page.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

PAGE, SECTION, NOTEBOOK = 1, 2, 4
JCID_TEXT = 393230         # typed text (rich text node); a page's first element is its title
JCID_HANDWRITING = 131159  # OneNote's handwriting recognition, a word or two per row
JCID_IMAGE_TEXT = 393233   # text recognized in an image
KNOWN_SCHEMA = 13
KIND = {JCID_TEXT: "typed", JCID_IMAGE_TEXT: "image text"}  # handwriting recognition is left out
GUESS_SEPARATOR = "..."
WEIGHT = {"title": 3, "typed": 2, "handwriting": 1}  # a word counts once, at its best place


@dataclass
class Hit:
    page: "Page"
    matched_words: int
    found_in: list[str]  # "title", "typed", "handwriting"
    snippet: str


def filetime(ticks: int | None) -> datetime | None:
    if not ticks:
        return None
    secs = ticks / 10_000_000 - 11_644_473_600
    if not 631_152_000 < secs < 4_102_444_800:  # 1990 to 2100
        return None
    return datetime.fromtimestamp(secs, timezone.utc)


def _guid(s: str | None) -> str:
    return (s or "").strip("{}").upper()


@dataclass
class Page:
    id: str  # the page GUID, without braces
    title: str
    section: str
    notebook: str
    last_modified: datetime | None
    db: Path
    rowid: int


class SearchIndex:
    def __init__(self, folder: Path):
        self.folder = folder
        self.schema_warnings: list[str] = []

    def _dbs(self) -> list[Path]:
        return sorted(self.folder.glob("*.db")) if self.folder.is_dir() else []

    def _connect(self, db: Path) -> sqlite3.Connection:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        # SQLite's lower() only knows ASCII: "É" would not match "é"
        con.create_function("ulower", 1, lambda t: t.lower() if isinstance(t, str) else t, deterministic=True)
        try:
            v = con.execute("SELECT SchemaVersion FROM Metadata").fetchone()
            if v and v[0] != KNOWN_SCHEMA:
                self.schema_warnings.append(f"{db.name}: schema version {v[0]}, expected {KNOWN_SCHEMA}")
        except sqlite3.Error:
            pass
        return con

    def pages(self) -> list[Page]:
        out = []
        for db in self._dbs():
            con = self._connect(db)
            try:
                rows = con.execute("SELECT rowid, Type, GOID, GUID, ParentGOID, Title, LastModifiedTime FROM Entities").fetchall()
            finally:
                con.close()
            by_goid = {r[2]: r for r in rows}
            for rowid, typ, goid, guid, parent, title, lmt in rows:
                if typ != PAGE:
                    continue
                sec = by_goid.get(parent)
                nb = by_goid.get(sec[4]) if sec else None
                out.append(Page(_guid(guid), title or "Untitled page", sec[5] if sec else "",
                                nb[5] if nb else "", filetime(lmt), db, rowid))
        return out

    def page(self, page_id: str) -> Page | None:
        pid = _guid(page_id)
        return next((p for p in self.pages() if p.id == pid), None)

    def page_text(self, page: Page) -> list[tuple[str, str]]:
        """(kind, text) per element in page order."""
        con = self._connect(page.db)
        try:
            rows = con.execute("SELECT Jcid, Text FROM PageElements WHERE EntityRowId = ? ORDER BY rowid",
                               (page.rowid,)).fetchall()
        finally:
            con.close()
        return [(KIND[j], t) for j, t in rows if t and j in KIND]

    def search(self, query: str, limit: int = 10, handwriting: bool = True) -> list[Hit]:
        """Pages ranked by how many query words they contain (in the title, typed text or, with
        handwriting, any of OneNote's handwriting guesses), then by where the words were found.
        Matching is case-insensitive substring per word."""
        words = list(dict.fromkeys(query.lower().split()))
        if not words:
            return []
        pages = {(p.db, p.rowid): p for p in self.pages()}
        # page -> word -> places found; page -> first matching element per kind (for the snippet)
        found: dict[tuple[Path, int], dict[str, set[str]]] = {}
        first: dict[tuple[Path, int], dict[str, int]] = {}
        kinds = [(JCID_TEXT, "typed"), (JCID_IMAGE_TEXT, "typed")] + ([(JCID_HANDWRITING, "handwriting")] if handwriting else [])
        jcids = {j: k for j, k in kinds}
        for db in self._dbs():
            con = self._connect(db)
            try:
                for w in words:
                    # % and _ are LIKE wildcards: escaped, so they match themselves
                    like = "%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
                    for rowid, in con.execute("SELECT rowid FROM Entities WHERE Type = 1 AND ulower(Title) LIKE ? "
                                              "ESCAPE '\\'", (like,)):
                        found.setdefault((db, rowid), {}).setdefault(w, set()).add("title")
                    q = (f"SELECT EntityRowId, rowid, Jcid FROM PageElements WHERE Jcid IN ({','.join('?' * len(jcids))}) "
                         "AND ulower(Text) LIKE ? ESCAPE '\\' ORDER BY rowid")
                    for erow, elem, jcid in con.execute(q, (*jcids, like)):
                        kind = jcids[jcid]
                        found.setdefault((db, erow), {}).setdefault(w, set()).add(kind)
                        first.setdefault((db, erow), {}).setdefault(kind, elem)
            finally:
                con.close()

        def rank(key):
            ws = found[key]
            score = sum(max(WEIGHT[k] for k in places) for places in ws.values())
            p = pages[key]
            return (-len(ws), -score, -(p.last_modified.timestamp() if p.last_modified else 0))

        out = []
        for key in sorted((k for k in found if k in pages), key=rank)[:limit]:
            places = set().union(*found[key].values())
            elems = first.get(key, {})
            kind = "typed" if "typed" in elems else "handwriting" if "handwriting" in elems else None
            snippet = self._snippet(key[0], key[1], elems[kind], kind) if kind else ""
            out.append(Hit(pages[key], len(found[key]), [k for k in WEIGHT if k in places], snippet))
        return out

    def _snippet(self, db: Path, page_rowid: int, elem: int, kind: str, around: int = 8) -> str:
        jcids = (JCID_TEXT, JCID_IMAGE_TEXT) if kind == "typed" else (JCID_HANDWRITING, JCID_HANDWRITING)
        con = self._connect(db)
        try:
            rows = con.execute(
                "SELECT Text FROM PageElements WHERE EntityRowId = ? AND rowid BETWEEN ? AND ? "
                "AND Jcid IN (?, ?) ORDER BY rowid",
                (page_rowid, elem - around, elem + around, *jcids)).fetchall()
        finally:
            con.close()
        if kind == "typed":
            return " ".join(t for t, in rows if t)[:300]
        guesses = " ".join(t.split(GUESS_SEPARATOR)[0] for t, in rows if t)
        return ("Handwriting, OneNote's best guesses: " + guesses)[:300]
