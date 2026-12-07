# OneNote MCP

A local MCP server that lets an AI read your Microsoft OneNote notes on macOS.

It reads the files the OneNote for Mac app keeps on disk, read-only. Nothing leaves your machine: no Microsoft developer key, no Graph API, no network.

## Requirements

- macOS with OneNote for Mac (Mac App Store version)
- Xcode command line tools (`swiftc`), to build the copier

## Quick start

A small copier is the only program that touches OneNote's own folder. It copies OneNote's search index to `~/Library/Application Support/OneNote MCP/snapshot/`, and everything else reads that copy.

```sh
sh copier/build.sh           # builds bin/onenote-copier
./bin/onenote-copier --once  # copies one time
./bin/onenote-copier         # keeps copying while OneNote changes its files; Ctrl+C stops
```

| Option | What it does |
| --- | --- |
| `--once` | Copy one time and exit |
| `--max-per-minute N` | Copy at most N times a minute while running (1 to 60, default 6) |

If macOS blocks it, the copier prints where to grant access. Grant it to `bin/onenote-copier` only, never to Terminal.

## Development

| Command | What it does |
| --- | --- |
| `sh copier/build.sh` | Build the copier |
| `python3 -I copier/test.py` | Test the copier against a made-up database |

## How it works

- The copier reads OneNote's full-text search index (SQLite) through SQLite's backup API, from a read-only connection, so it never changes OneNote's files.
- It re-launches itself so macOS checks its own privacy permission, not the terminal's.
- Its source and destination are fixed in the code. `manifest.json` in the snapshot folder says when each copy was made.

## Project layout

| Path | What it holds |
| --- | --- |
| `copier/main.swift` | The copier |
| `copier/build.sh` | Builds and signs `bin/onenote-copier` |
| `copier/test.py` | Copier tests |
