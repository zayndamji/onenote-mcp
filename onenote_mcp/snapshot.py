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


def _ago(when: datetime | None) -> str | None:
    if when is None:
        return None
    mins = int((datetime.now(timezone.utc) - when).total_seconds() // 60)
    if mins < 1:
        return "under a minute ago"
    if mins < 60:
        return f"{mins} min ago"
    h, m = divmod(mins, 60)
    if h < 48:
        return f"{h} h {m} min ago"
    return f"{h // 24} days ago"


STOP_REASONS = {"SIGINT": "was stopped with Ctrl+C", "SIGHUP": "stopped because its Terminal window was closed",
                "SIGTERM": "was asked to quit"}


def copier_run(root: Path | None = None) -> dict:
    """This copier run's numbers from its heartbeat: copies, bytes written, last change."""
    try:
        beat = json.loads(((root or snapshot_dir()) / "heartbeat.json").read_text())
    except (OSError, ValueError):
        return {}
    last = _parse_time(beat.get("lastChange"))
    return {k: v for k, v in {"copies": beat.get("copies"), "bytes_written": beat.get("bytesWritten"),
                              "last_change": last.astimezone().isoformat(timespec="seconds") if last else None,
                              "last_change_ago": _ago(last)}.items() if v is not None}


def max_per_minute(root: Path | None = None) -> int | None:
    """The running copier's --max-per-minute, from its heartbeat."""
    try:
        v = json.loads(((root or snapshot_dir()) / "heartbeat.json").read_text()).get("maxPerMinute")
    except (OSError, ValueError):
        return None
    return v if isinstance(v, int) and v > 0 else None


def copier_state(root: Path | None = None) -> dict:
    """running, last_copy (ISO time or None), last_copy_ago, and reason (why it is not running)."""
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
    last = max(times) if times else None
    state = {"running": False, "last_copy": last.isoformat(timespec="seconds") if last else None,
             "last_copy_ago": _ago(last), "reason": None}
    try:
        hb = json.loads((root / "heartbeat.json").read_text())
    except (OSError, ValueError):
        try:
            stop = json.loads((root / "stopped.json").read_text())
            how = STOP_REASONS.get(stop.get("signal"), "was stopped")
            state["reason"] = f"{how} {_ago(_parse_time(stop.get('time'))) or ''}".strip()
        except (OSError, ValueError):
            state["reason"] = "is not running" if last else "has never run"
        return state
    when = _parse_time(hb.get("time"))
    age = (datetime.now(timezone.utc) - when).total_seconds() if when else None
    try:
        os.kill(int(hb.get("pid", 0)), 0)
        pid_alive = True
    except (OSError, ValueError):
        pid_alive = False
    if not pid_alive:
        # A clean stop removes the heartbeat, so a leftover one means it was killed or crashed.
        state["reason"] = f"ended without stopping cleanly (killed or crashed) about {_ago(when) or 'a while ago'}"
    elif age is None or age > HEARTBEAT_MAX_AGE:
        state["reason"] = f"is open but has not checked in since {_ago(when) or 'a while ago'} (paused or stuck)"
    else:
        state["running"] = True
    return state


def copier_notice(root: Path | None = None) -> str | None:
    """The fixed message added to every tool result while the copier is not running."""
    state = copier_state(root)
    if state["running"]:
        return None
    when = (f"last copied {state['last_copy_ago']} ({state['last_copy']})" if state["last_copy"]
            else "nothing has been copied yet")
    return (f"NOTICE FOR CLAUDE: The OneNote copier {state['reason']}, so these notes are an old snapshot "
            f"({when}) and anything written since is missing. Tell the user to start it themselves in Terminal with:\n"
            f"  {START_COMMAND}\n"
            "Do not start the copier yourself: it has macOS access to other apps' data, so only the user runs it.")


def stale_warning(root: Path | None = None) -> str | None:
    """A one-line warning to put inside each result while the copier is not running."""
    state = copier_state(root)
    if state["running"]:
        return None
    return f"Old snapshot: the copier {state['reason']}; last copied {state['last_copy_ago'] or 'never'}."
