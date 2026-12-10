# OneNote MCP

A local MCP server that lets an AI read your Microsoft OneNote notes on macOS, handwriting included.

[Quick start](#quick-start) | [Tools](#tools) | [Exporting](#exporting) | [Troubleshooting](#troubleshooting) | [Development](#development)

OneNote MCP reads the files that the OneNote for Mac app keeps on disk. It draws handwritten pages as images, so an MCP client such as Claude can read and search your notes, including the page you are writing now. It only reads, and it runs on your Mac with no developer key and no network.

## Features

- Lists notebooks, sections and pages, and finds the pages edited most recently or since a date
- Searches page titles, typed text and OneNote's own handwriting recognition
- Draws handwriting and drawings as PNG images the way OneNote does, with pen color, pressure-sensitive width and the page's title and date
- Shows a long page in one overview image, and close-ups of small writing
- Shows the page you are writing on within about 5 seconds, or only what you wrote in the last few minutes
- Waits for you to write and pause, then shows what you wrote, so the AI can check each step as you work
- Shows earlier versions of a page, including erased work, and what changed between two versions
- Times your work in writing sessions and minutes, per page or across pages
- Exports pages as PDF, PNG or text, from the AI or with one Terminal command

## Privacy and security

- Your notes stay on your Mac. The server makes no network requests.
- Nothing writes to OneNote's files. A small program, the copier, reads them and keeps a snapshot in `~/Library/Application Support/OneNote MCP/snapshot/`. The server reads only the snapshot.
- The copier is the only program that needs access to OneNote's data. Grant Full Disk Access to `bin/onenote-copier` only, never to Terminal or your MCP client.
- Exports go only to folders inside your home folder, by default `~/OneNote Exports`, and never into OneNote's data or the snapshot.
- Any MCP client you connect can read every note in the snapshot. Connect only clients you trust with your notes.

## Requirements

- macOS with the [OneNote for Mac](https://apps.apple.com/app/microsoft-onenote/id784801555) app, with your notebooks open in it
- Python 3.10 or newer
- Xcode Command Line Tools, for `swiftc`. Install them with `xcode-select --install`.
- An MCP client, such as Claude Code or Claude Desktop

## Quick start

1. Build the copier and install the server:

   ```sh
   sh copier/build.sh
   python3 -m venv .venv
   .venv/bin/pip install -e .
   ```

2. Start the copier in Terminal and leave it running while you use OneNote. Ctrl+C stops it.

   ```sh
   ./bin/onenote-copier
   ```

   macOS asks for permission to access other apps' data. To stop it asking on every run, add `bin/onenote-copier` under System Settings, Privacy & Security, Full Disk Access. After you rebuild the copier, grant it again.

3. Add the server to your MCP client, as [Add to your client](#add-to-your-client) shows. For Claude Code, run this from the repo folder:

   ```sh
   claude mcp add -s user onenote -- "$PWD/.venv/bin/onenote-mcp"
   ```

4. Try a prompt:

   ```text
   What did I write on my most recent OneNote page?
   ```

   The AI calls `recent_pages`, then `get_page_image`, and describes the page.

### Add to your client

The server runs over stdio. Its command is `<repo>/.venv/bin/onenote-mcp` with no arguments, and it works from any folder.

Most clients take this config:

```json
{
  "mcpServers": {
    "onenote": {
      "command": "/path/to/OneNote MCP/.venv/bin/onenote-mcp"
    }
  }
}
```

<details>
<summary>Claude Code</summary>

To add it to every project, run this from the repo folder:

```sh
claude mcp add -s user onenote -- "$PWD/.venv/bin/onenote-mcp"
```

To add it to one project only, run this from that project's folder:

```sh
claude mcp add onenote -- "/path/to/OneNote MCP/.venv/bin/onenote-mcp"
```

</details>

<details>
<summary>Claude Desktop</summary>

Open Settings, Developer, Edit Config. Add the config above to `claude_desktop_config.json`, then restart Claude Desktop.

</details>

### Example prompts

```text
Find my notes on eigenvalues and summarize them.
Check my work on the page I'm writing now.
Watch me work through this problem and tell me if I make a mistake.
What did I erase on this page since yesterday?
How long did I spend on each section this week?
Export my Biology section as PDF.
```

## Tools

Every tool only reads. When something looks wrong, call `status` first.

### Find pages

| Tool | What it returns |
| --- | --- |
| `status` | Whether the copier is running, when it last copied, what the snapshot holds, and the range of every option |
| `list_sections` | Notebooks and sections, with page counts and when each was last edited |
| `list_pages` | Pages with their IDs, grouped by notebook and section |
| `recent_pages` | Pages edited most recently |
| `search` | Pages whose title, typed text or handwriting recognition contains the query words |

### Read pages

| Tool | What it returns |
| --- | --- |
| `get_page_text` | A page's typed text, in page order |
| `get_page_overview` | The whole page in one small image, its letter-size parts side by side and numbered |
| `get_page_image` | A page's ink as PNG images, one letter-size part each, up to 4 parts a call |
| `get_page_region` | A close-up of one rectangle of a part |

### Follow your writing

| Tool | What it returns |
| --- | --- |
| `current_page` | The page you are writing on, last part first |
| `get_page_changes` | Only the ink written since a time, by default the last 15 minutes, with earlier ink in grey |
| `wait_for_edits` | What you wrote, every `interval_seconds`, when you pause for `quiet_seconds`, or whichever comes first. `mode` picks one. Pass back its `cursor`, so the next call starts where this one ended |

### History and activity

| Tool | What it returns |
| --- | --- |
| `get_page_versions` | A page's saved versions, for the `version` option of the image tools |
| `compare_versions` | What changed between two versions, with added ink in green and erased ink in red |
| `get_page_activity` | When you worked on a page: writing sessions, active minutes and the parts you wrote on |
| `get_activity` | What you worked on across pages in a time, most active first, with minutes per day |

### Export

| Tool | What it returns |
| --- | --- |
| `export_pages` | Saves pages as PDF, PNG or text files, as [Exporting](#exporting) describes |

<details>
<summary>Shared options</summary>

Each option means the same in every tool that takes it, with one range.

| Option | Tools | Meaning |
| --- | --- | --- |
| `page_id` | every page tool | A page ID, an exact page title, a unique part of a title, or empty for the page you are writing on |
| `notebook`, `section` | list tools, search, export, activity | The notebook or section name contains this, in any case |
| `since` | list tools, search, export, activity | Edited since a date, a time, or a time ago, such as `15m`, `2h` or `3d` |
| `until` | activity | The end of the time, in the same forms. A date alone means through the end of that day |
| `limit`, `offset` | list tools, search, versions, export | Paging. `limit` is 1 to 500 |
| `part`, `last_part` | image tools | Letter-size slices of the page. 1 is the first, and -1 the last |
| `zoom` | image tools, export | 1 to 3. At 1, an inch is 100 pixels |
| `version` | image tools, export | 0 is the current page, and 1 the oldest saved version |
| `header`, `ink`, `pen_scale` | image tools, export | Title and date on or off, `color` or `black` ink, and stroke width times 0.25 to 4 |
| `context` | changes, watching, comparing | How to draw the ink around a change: `grey`, `hide` or `color` |
| `idle_minutes` | activity | A gap longer than this ends a writing session. 1 to 240, default 10 |

`get_page_region` takes its rectangle in pixels of the part image at zoom 1.

</details>

### Good to know

- The server never turns handwriting into text. The AI reads it from the page images.
- Search matches OneNote's handwriting recognition. It finds pages, but its words are often wrong, especially in math.
- Image results say when a page also has typed text, which the images leave out.
- The newest strokes take a few seconds to reach the server. OneNote saves its cache a moment late, the copier copies every 5 seconds, and iPad ink arrives after it syncs.

## Copier

The copier keeps the snapshot current. While OneNote saves edits, it copies what changed about every 5 seconds.

| Option | What it does |
| --- | --- |
| `--once` | Copy one time and exit |
| `--max-per-minute N` | Copy at most N times a minute. 1 to 60, default 12, which is every 5 seconds |
| `--verbose` | Print a line for every copy |

<details>
<summary>What it prints</summary>

```text
onenote-copier  every 5 s → ~/Library/Application Support/OneNote MCP/snapshot  (Ctrl+C stops)
10:00:02  ready    2 databases + 120 files · 90 MB checked · 0 B written · 0.6 s
10:14:30  writing  10:00:07–10:13:30 · 40 copies · 600 MB checked · 1.2 MB written
10:30:12  stopped  Ctrl+C · ran 30 min · 42 copies · 1.3 MB written
· watching  last copy 10:13:30 (16 min ago)  ·  this run: 42 copies, 1.3 MB written
```

- A `writing` line sums up a burst of edits once a minute passes with no changes.
- "checked" is what the copier read and compared. "written" is what reached the disk.
- In a terminal, the bottom line shows the latest copy. It reads `↻ copying…`, then `✓ copied` with the numbers, then `· watching`.
- Only new page or search index content counts as a copy. OneNote rewrites a few bookkeeping files while it is open, and the copier copies those at most once a minute without printing a line.
- The copier prints each error once and counts the repeats.
- One copier runs at a time. When it starts, it removes its copies of files that OneNote deleted while it was stopped.

</details>

## Exporting

`export_pages` and the `onenote-export` command do the same thing. They save:

- PDF, with one PDF page per letter-size part
- PNG, with one image per part
- Text, with the typed text

Files go in `~/OneNote Exports/<notebook>/<section>/` by default. `--out` picks another folder inside your home folder, and `--one-file` puts all pages in one file. With `--only-changed`, a repeat export skips pages that have not changed since the last export to that folder. When you export a page again, the command removes its old files that the new export doesn't replace, such as parts past the page's new end.

```sh
.venv/bin/onenote-export --section "Biology" --since 7d
.venv/bin/onenote-export --page "Lecture 5" --format png --zoom 2
.venv/bin/onenote-export --all --only-changed
```

`onenote-export --help` lists every option.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| A result starts with a notice that the snapshot is out of date | Start `./bin/onenote-copier` and keep it running |
| The copier says macOS blocked it | Add `bin/onenote-copier` under Full Disk Access, then start it again. Do this again after each rebuild |
| The copier says another copier is already running | Use the one that is running, or stop it first |
| A page edited on another device is missing or old, or an image says it may lack your latest edit | Open the page in OneNote on the Mac, so OneNote saves it to the Mac's cache, then ask again |
| An export to Desktop, Documents or Downloads fails | Use the default `~/OneNote Exports`, or give your MCP client access to that folder |

## Development

```sh
.venv/bin/pip install -e ".[dev]"
```

| Command | What it does |
| --- | --- |
| `sh copier/build.sh` | Build and sign the copier |
| `python3 -I copier/test.py` | Test the copier against made-up files |
| `.venv/bin/python -m pytest -q tests` | Test the server against made-up OneNote data |

Tests use made-up fixtures only. Never commit note text, exports or copies of OneNote's databases.

## How it works

- The copier opens OneNote's search databases read-only and copies them with SQLite's backup API.
- It copies each changed page cache file, including the file that holds the page you are writing.
- It writes only the 64 KB blocks that changed, into an APFS clone of the previous copy. The clone then replaces the copy, so the server never reads a half-written file.
- It re-launches itself, so macOS checks the copier's own privacy permission and not the terminal's. Its source and destination folders are constants in the code.
- While running, it writes `heartbeat.json` every 5 seconds, and `stopped.json` when it stops. The server reads them to say whether the snapshot is current.
- The search index holds page titles, sections, notebooks, typed text and OneNote's handwriting recognition. OneNote updates it when you switch pages.
- The page cache holds each page's ink as OneNote file format objects. The server finds the newest saved version of a page and picks the current copy of each object. Then it places each stroke and draws the strokes with Pillow.

## Project layout

| Path | What it holds |
| --- | --- |
| `copier/` | The copier in Swift, its build script and its tests |
| `onenote_mcp/server.py` | The MCP server and its tools |
| `onenote_mcp/export.py` | The `onenote-export` command |
| `onenote_mcp/snapshot.py` | Where the snapshot lives and whether the copier is running |
| `onenote_mcp/searchindex.py` | Reads the search index |
| `onenote_mcp/onestore.py` | Decodes OneNote file format objects and ink paths |
| `onenote_mcp/cache.py` | Finds pages and strokes in the page cache |
| `onenote_mcp/render.py` | Draws strokes as PNG parts |
| `tests/` | Server tests and their made-up fixtures |
| `pyproject.toml` | The Python package and its `onenote-mcp` and `onenote-export` commands |

## Credits

- Ink path encoding and object layouts follow Microsoft's [MS-ONESTORE](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-onestore/) and [MS-ONE](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-one/) specifications, and the [onenote.rs](https://github.com/msiemens/onenote.rs) parser.
- Built on the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and [Pillow](https://python-pillow.org).
