"""The copier's snapshot folder, and whether the copier is running.

The copier (bin/onenote-copier, the only program with access to OneNote's container) mirrors
OneNote's search index and working cache here and writes heartbeat.json every few seconds.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_SNAPSHOT = Path.home() / "Library/Application Support/OneNote MCP/snapshot"
HEARTBEAT_MAX_AGE = 30  # seconds
START_COMMAND = f'cd "{REPO}" && ./bin/onenote-copier'


def snapshot_dir() -> Path:
    return Path(os.environ.get("ONENOTE_MCP_SNAPSHOT", DEFAULT_SNAPSHOT))


def version_dir(root: Path | None = None) -> Path:
    """The folder holding cache/ and FullTextSearchIndex/ (OneNote's 15.0 folder)."""
    root = root or snapshot_dir()
    for d in sorted(root.glob("*")) if root.is_dir() else []:
        if (d / "cache").is_dir() or (d / "FullTextSearchIndex").is_dir():
            return d
    return root / "15.0"


def _parse_time(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


def copier_state(root: Path | None = None) -> dict:
    """running, last_copy (ISO time or None), and why it counts as not running."""
    root = root or snapshot_dir()
    times = []
    try:
        t = _parse_time(json.loads((root / "manifest.json").read_text()).get("copiedAt"))
        if t:
            times.append(t)
    except (OSError, ValueError):
        pass
    cache = version_dir(root) / "cache"
    if cache.is_dir():
        mtimes = [f.stat().st_mtime for f in cache.iterdir() if f.is_file()]
        if mtimes:
            times.append(datetime.fromtimestamp(max(mtimes), timezone.utc))
    last_copy = max(times).isoformat(timespec="seconds") if times else None
    try:
        hb = json.loads((root / "heartbeat.json").read_text())
    except (OSError, ValueError):
        return {"running": False, "last_copy": last_copy, "reason": "no heartbeat"}
    when = _parse_time(hb.get("time"))
    age = (datetime.now(timezone.utc) - when).total_seconds() if when else None
    pid_alive = False
    try:
        os.kill(int(hb.get("pid", 0)), 0)
        pid_alive = True
    except (OSError, ValueError):
        pass
    running = age is not None and age <= HEARTBEAT_MAX_AGE and pid_alive
    return {"running": running, "last_copy": last_copy,
            "reason": None if running else ("copier process gone" if not pid_alive else "heartbeat stale")}


def copier_notice(root: Path | None = None) -> str | None:
    """The fixed message added to every tool result while the copier is not running."""
    state = copier_state(root)
    if state["running"]:
        return None
    when = f"last copied {state['last_copy']}" if state["last_copy"] else "never copied"
    return ("NOTICE FOR CLAUDE: The OneNote copier is not running, so these notes may be out of date "
            f"({when}). Tell the user to start it themselves in Terminal with:\n"
            f"  {START_COMMAND}\n"
            "Do not start the copier yourself: it has macOS access to other apps' data, so only the user runs it.")
