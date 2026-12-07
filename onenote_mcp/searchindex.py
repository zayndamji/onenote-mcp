"""OneNote for Mac's full-text search index (15.0/FullTextSearchIndex/*.db, one SQLite file per notebook).

Entities: Type 1 page, 2 section, 4 notebook; a page's ParentGOID is its section's GOID, a
section's is its notebook's. LastModifiedTime is a Windows FILETIME.
PageElements: one row per line of typed text, or per word of OneNote's handwriting recognition,
in rowid order. Only typed text is used here: handwriting is read from page images.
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

    def search(self, query: str, limit: int = 10) -> list[tuple[Page, int, str]]:
        """Pages ranked by how many query words their title or typed text contains, with a snippet.
        Matching is case-insensitive substring per word."""
        words = [w for w in query.lower().split() if w]
        if not words:
            return []
        pages = {(p.db, p.rowid): p for p in self.pages()}
        scores: dict[tuple[Path, int], list] = {}
        for db in self._dbs():
            con = self._connect(db)
            try:
                for w in words:
                    like = f"%{w.replace('%', '').replace('_', '')}%"
                    for rowid, in con.execute("SELECT rowid FROM Entities WHERE Type = 1 AND lower(Title) LIKE ?", (like,)):
                        s = scores.setdefault((db, rowid), [set(), 0, None])
                        s[0].add(w); s[1] += 3
                    for erow, elem in con.execute("SELECT EntityRowId, rowid FROM PageElements "
                                                  "WHERE Jcid IN (?, ?) AND lower(Text) LIKE ?",
                                                  (JCID_TEXT, JCID_IMAGE_TEXT, like)):
                        s = scores.setdefault((db, erow), [set(), 0, None])
                        s[0].add(w); s[1] += 1
                        s[2] = s[2] or elem
            finally:
                con.close()
        ranked = sorted(((k, v) for k, v in scores.items() if k in pages), key=lambda kv: (-len(kv[1][0]), -kv[1][1]))
        out = []
        for (db, rowid), (matched, hits, elem) in ranked[:limit]:
            out.append((pages[(db, rowid)], len(matched), self._snippet(db, rowid, elem)))
        return out

    def _snippet(self, db: Path, page_rowid: int, elem: int | None, around: int = 8) -> str:
        if elem is None:
            return ""
        con = self._connect(db)
        try:
            rows = con.execute(
                "SELECT Text FROM PageElements WHERE EntityRowId = ? AND rowid BETWEEN ? AND ? "
                "AND Jcid IN (?, ?) ORDER BY rowid",
                (page_rowid, elem - around, elem + around, JCID_TEXT, JCID_IMAGE_TEXT)).fetchall()
        finally:
            con.close()
        return " ".join(t for t, in rows if t)[:300]
