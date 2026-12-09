"""Tests for onenote-copier against a made-up index database.

Builds a test binary (COPIER_TEST, paths from the environment) in a temp folder,
so the real binary and OneNote's files are never touched.

  python3 copier/test.py
"""

import os
import json
import re
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def make_index(path):
    """A WAL-mode database shaped like OneNote's index, left open so rows stay in the WAL."""
    path.parent.mkdir(parents=True)
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA wal_autocheckpoint=0")
    db.execute("CREATE TABLE Entities (Type INTEGER, GOID TEXT, ParentGOID TEXT, Title TEXT, LastModifiedTime INTEGER)")
    db.execute("CREATE TABLE PageElements (EntityRowId INTEGER, Text TEXT)")
    db.execute("INSERT INTO Entities VALUES (4, 'nb', NULL, 'Test notebook', 0)")
    db.execute("INSERT INTO Entities VALUES (2, 'sec', 'nb', 'Test section', 0)")
    db.execute("INSERT INTO Entities VALUES (1, 'pg', 'sec', 'First page', 0)")
    db.execute("INSERT INTO PageElements VALUES (3, 'hello from the fixture')")
    return db


def rows(path, sql):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute(sql).fetchall()
    finally:
        con.close()


def wait_for(check, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.2)
    return False


def main():
    tmp = Path(tempfile.mkdtemp(prefix="copier-test-"))
    exe = tmp / "onenote-copier-test"
    subprocess.run(["swiftc", "-D", "COPIER_TEST", "-o", str(exe), str(HERE / "main.swift")], check=True)

    source, dest = tmp / "source", tmp / "dest"
    env = {**os.environ, "COPIER_TEST_SOURCE": str(source), "COPIER_TEST_DEST": str(dest)}
    rel = Path("15.0/FullTextSearchIndex/test.db")
    writer = make_index(source / rel)
    PAGE = bytes([0x0B, 0x00, 0x06, 0x00])  # a page node's record type: what marks a page file
    cache_rel = Path("15.0/cache/00000001.bin")
    (source / cache_rel).parent.mkdir(parents=True)
    (source / cache_rel).write_bytes(PAGE + b"first version" * 100)
    busy_rel = Path("15.0/cache/00000000.bin")  # no page: OneNote rewrites files like it all the time
    (source / busy_rel).write_bytes(b"bookkeeping 0" * 100)
    (source / cache_rel.parent / "header").write_bytes(b"h" * 72)
    big_rel = Path("15.0/cache/00000003.bin")  # a big page, changed in one place later
    big = bytearray(PAGE + os.urandom((1 << 20) - 4))
    (source / big_rel).write_bytes(big)
    tmp_rel = Path("15.0/cache/tmp/00000002.bin")  # a page OneNote is still writing
    (source / tmp_rel).parent.mkdir()
    (source / tmp_rel).write_bytes(PAGE + b"new page" * 100)
    assert (source / f"{rel}-wal").stat().st_size > 0, "fixture rows should still be in the WAL"
    copy = dest / rel

    # Once: copies, includes WAL rows, leaves a plain single-file database.
    out = subprocess.run([str(exe), "--once"], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith("onenote-copier  every 5 s → "), out.stdout
    assert re.search(r"\n\d\d:\d\d:\d\d  copied ", out.stdout), out.stdout
    assert "warning" not in out.stderr, out.stderr  # macOS checks the copier's own permission
    assert " copied   1 database + 5 files · " in out.stdout, out.stdout
    assert rows(copy, "SELECT Text FROM PageElements") == [("hello from the fixture",)]
    assert rows(copy, "PRAGMA journal_mode") == [("delete",)]
    assert not (dest / f"{rel}-wal").exists() and not (dest / f"{rel}.partial").exists()
    assert (dest / "manifest.json").exists()
    assert (dest / cache_rel).read_bytes() == PAGE + b"first version" * 100
    assert (dest / cache_rel.parent / "header").exists()
    assert (dest / tmp_rel).read_bytes() == PAGE + b"new page" * 100, "cache/tmp not copied"
    assert (dest / busy_rel).exists(), "a non-page file is copied too"
    assert not (dest / "heartbeat.json").exists(), "--once writes no heartbeat"

    # A second --once finds every file the same as its copy: nothing is written.
    stamps = {p: p.stat().st_mtime_ns for p in dest.rglob("*.bin")}
    out_once_again = subprocess.run([str(exe), "--once"], env=env, capture_output=True, text=True, timeout=30).stdout
    assert all(p.stat().st_mtime_ns == m for p, m in stamps.items()), "unchanged copies must keep their time"

    # Loop: copies at start, picks up a change, then stops cleanly on Ctrl+C sent to the parent.
    copy.unlink()
    (dest / "stopped.json").write_text('{"signal": "SIGINT", "time": "old"}')  # from an earlier run
    proc = subprocess.Popen([str(exe), "--max-per-minute", "60", "--verbose"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert wait_for(copy.exists), "first copy not made"
        writer.execute("INSERT INTO PageElements VALUES (3, 'second line')")
        assert wait_for(lambda: len(rows(copy, "SELECT Text FROM PageElements")) == 2), "change not copied"
        assert wait_for(lambda: (dest / "heartbeat.json").exists()), "no heartbeat while running"
        assert not (dest / "stopped.json").exists(), "stop record kept after starting"
        (source / cache_rel).write_bytes(PAGE + b"second version" * 100)
        assert wait_for(lambda: (dest / cache_rel).read_bytes() == PAGE + b"second version" * 100), "cache change not copied"
        (source / busy_rel).write_bytes(b"bookkeeping 1" * 100)  # copied at most once a minute
        time.sleep(3)
        assert (dest / busy_rel).read_bytes() == b"bookkeeping 0" * 100, "non-page file copied again within a minute"
        (source / cache_rel.parent / "header").unlink()
        assert wait_for(lambda: not (dest / cache_rel.parent / "header").exists()), "deleted cache file kept"
        big[700_000] ^= 0xFF  # one byte, in one 64 KB block
        (source / big_rel).write_bytes(big)
        assert wait_for(lambda: (dest / big_rel).read_bytes() == bytes(big)), "big file change not copied"
        (source / tmp_rel).write_bytes(PAGE + b"new page, more ink" * 100)
        assert wait_for(lambda: (dest / tmp_rel).read_bytes() == PAGE + b"new page, more ink" * 100), "cache/tmp change not copied"
        (source / tmp_rel).rename(source / "15.0/cache/00000002.bin")  # OneNote moves it into cache
        assert wait_for(lambda: (dest / "15.0/cache/00000002.bin").exists() and not (dest / tmp_rel).exists()), \
            "moved tmp file not followed"
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, (proc.returncode, stderr)
    assert " stopped  Ctrl+C · ran " in stdout, stdout
    assert not (dest / "heartbeat.json").exists(), "heartbeat left behind after stopping"
    stop = json.loads((dest / "stopped.json").read_text())
    assert stop["signal"] == "SIGINT" and stop["time"], stop
    assert " ready    1 database" in stdout and stdout.count(" copy     1 database") >= 1, stdout
    assert " copy     1 page · 1 MB checked · 66 KB written · " in stdout, stdout  # one 64 KB block
    assert "bookkeeping" not in stdout and " copy     nothing new" not in stdout, stdout
    assert "· 0 B written ·" in out_once_again, out_once_again
    assert "\x1b" not in stdout, "no live status line when output is not a terminal"

    # Restart: copies of files deleted while it was stopped are removed, and leftovers.
    (source / "15.0/cache/00000002.bin").unlink()
    (dest / "15.0/cache/tmp/00000009.bin.partial").write_bytes(b"x")  # from a copy cut off midway
    out = subprocess.run([str(exe), "--once"], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "· 2 old copies removed" in out.stdout, out.stdout
    assert not (dest / "15.0/cache/00000002.bin").exists() and not (dest / "15.0/cache/tmp/00000009.bin.partial").exists()
    assert (dest / cache_rel).exists() and (dest / tmp_rel.parent).is_dir() and copy.exists()

    # One copier at a time, and the copier stops when the program that started it is killed.
    proc = subprocess.Popen([str(exe), "--max-per-minute", "60"], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    try:
        assert wait_for(lambda: (dest / "heartbeat.json").exists()), "no heartbeat while running"
        second = subprocess.run([str(exe), "--once"], env=env, capture_output=True, text=True, timeout=30)
        assert second.returncode == 1 and "another onenote-copier is already running (process" in second.stderr, second.stderr
        child = int(subprocess.run(["pgrep", "-P", str(proc.pid)], capture_output=True, text=True).stdout.split()[0])
        proc.kill()  # SIGKILL: the parent cannot pass anything on
        proc.wait()
        assert wait_for(lambda: subprocess.run(["kill", "-0", str(child)], capture_output=True).returncode != 0), \
            "child kept running after its parent was killed"
    finally:
        if proc.poll() is None:
            proc.kill()
    assert json.loads((dest / "stopped.json").read_text())["signal"] == "PARENT"
    assert not (dest / "heartbeat.json").exists()

    # Missing source folder: clear message, exit 1.
    out = subprocess.run([str(exe), "--once"], capture_output=True, text=True, timeout=30,
                         env={**env, "COPIER_TEST_SOURCE": str(tmp / "nowhere")})
    assert out.returncode == 1 and "Can't find OneNote's folder" in out.stderr, out.stderr

    writer.close()
    print("copier tests passed")


if __name__ == "__main__":
    sys.exit(main())
