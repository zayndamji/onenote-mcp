# OneNote MCP

A local MCP server that lets an AI read your Microsoft OneNote notes on macOS, handwriting included.

It reads the files the OneNote for Mac app keeps on disk, read-only, and draws handwritten pages as images. Nothing leaves your machine: no Microsoft developer key, no Graph API, no network.

## Features

- Lists notebooks, sections and pages, and the pages edited most recently or since a date
- Searches page titles, typed text and OneNote's own handwriting recognition
- Draws a page's handwriting and drawings as PNG images like OneNote does: pen colour, pressure-sensitive width, smooth round strokes, under the page's title and date
- Shows a whole long page in one overview image, and close-ups of small writing
- Shows the page you are writing on right now, within about 10 seconds of the app, or only what you wrote in the last few minutes
- Shows earlier saved versions of a page, including work you erased
- Lets the AI wait for you to write and pause, then see what you wrote, to follow along as you work
- Tells the AI to ask you to start the copier when the copy is out of date

## Quick start

1. Build the copier and set up Python:

   ```sh
   sh copier/build.sh
   python3 -m venv .venv
   .venv/bin/pip install -e ".[dev]"
   ```

2. Start the copier in Terminal and leave it running while you use OneNote. Ctrl+C stops it.

   ```sh
   ./bin/onenote-copier
   ```

   The copier is the only program that reads OneNote's folder. It copies OneNote's search index and page cache to `~/Library/Application Support/OneNote MCP/snapshot/`, and the server reads only that copy.

   macOS asks for permission to access other apps' data. To stop it asking on every run, add `bin/onenote-copier` under System Settings, Privacy & Security, Full Disk Access. Grant it to `bin/onenote-copier` only, never to Terminal. Rebuilding the copier needs the grant again.

3. Add the server to your MCP client. The server command is `<repo>/.venv/bin/onenote-mcp`, over stdio, and it works from any folder. For Claude Code, run this from the repo folder to add it to every project:

   ```sh
   claude mcp add -s user onenote -- "$PWD/.venv/bin/onenote-mcp"
   ```

   To add it to one project only, run `claude mcp add onenote -- "<repo>/.venv/bin/onenote-mcp"` from that project's folder.

| Copier option | What it does |
| --- | --- |
| `--once` | Copy one time and exit |
| `--max-per-minute N` | Copy at most N times a minute while running (1 to 60, default 12: every 5 seconds) |

## Using it

| Tool | What it returns |
| --- | --- |
| `status` | Whether the copier is running, when it last copied, and what the copy holds |
| `list_sections` | Notebooks and sections, with page counts and when each was last edited |
| `list_pages` | Pages with their IDs, grouped by notebook and section; filter by notebook or section, page through with `offset` |
| `recent_pages` | Pages edited most recently; `since` keeps pages edited after a date, a time or a time ago (`15m`, `2h`) |
| `search` | Pages whose title, typed text or handwriting recognition contains the query words |
| `get_page_text` | A page's typed text, in page order |
| `get_page_overview` | The whole page in one small image, its letter-size parts side by side and numbered |
| `get_page_image` | A page's ink as a PNG, one letter-size part at a time (up to 4 with `last_part`); `zoom` (1 to 3) for sharper images |
| `get_page_region` | A close-up of one rectangle of a part, given in pixels of the zoom 1 part image, with its own `zoom` (1 to 3) |
| `current_page` | The page you edited last, as a PNG; takes `zoom` too |
| `get_page_changes` | Only the ink written since a time (default the last 15 minutes) on a page or the current page, with earlier ink greyed |
| `get_page_versions` | A page's saved versions; pass `version` to the three image tools to see one |
| `wait_for_edits` | Waits until you write on a page and then pause for `quiet_seconds`, and returns what you wrote; it may miss the newest strokes |

Search also matches OneNote's handwriting recognition, which helps find pages but is often wrong, especially for maths. Handwriting is never turned into page text: the AI reads it from the page images.

If the search index records a later edit than anything the page cache gives, image results say so, since the image may lack that edit. `current_page` also says when another page was edited later but is not on this Mac yet. Edits made on another device reach the Mac's cache when you open the page in OneNote on the Mac. Image results also say when a page has typed text, which the images do not draw.

## Development

| Command | What it does |
| --- | --- |
| `sh copier/build.sh` | Build and sign the copier |
| `python3 -I copier/test.py` | Test the copier against made-up files |
| `.venv/bin/python -m pytest -q tests` | Test the server against made-up OneNote data |

## How it works

- The copier copies OneNote's search databases through SQLite's backup API from a read-only connection, and copies each changed cache file, including `cache/tmp`, where OneNote keeps the page you are writing. It never changes OneNote's files.
- It re-launches itself so macOS checks its own privacy permission, not the terminal's. Its source and destination are fixed in the code.
- While running it writes `heartbeat.json` every 5 seconds, and `stopped.json` when it stops. The server uses them to say whether the copy is current and why not.
- The search index gives page titles, sections, notebooks, typed text and OneNote's handwriting guesses. It updates when you switch pages. Page edit times come from the newer of the index and the page cache.
- The page cache holds each page's ink as OneNote file format objects, with several saved copies of each. The server finds the newest saved version of a page, picks the current copy of each object, places each stroke by its container's offset, and draws them with Pillow.

## Project layout

| Path | What it holds |
| --- | --- |
| `copier/` | The copier (Swift), its build script and tests |
| `pyproject.toml` | Python package and the `onenote-mcp` command |
| `onenote_mcp/server.py` | The MCP server and its tools |
| `onenote_mcp/snapshot.py` | Where the copy lives and whether the copier is running |
| `onenote_mcp/searchindex.py` | Reads the search index |
| `onenote_mcp/onestore.py` | Decodes OneNote file format objects and ink paths |
| `onenote_mcp/cache.py` | Finds pages and strokes in the page cache |
| `onenote_mcp/render.py` | Draws strokes as PNG parts |
| `tests/` | Server tests and their made-up fixtures |

## Credits

- Ink path encoding and object layouts follow Microsoft's [MS-ONESTORE](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-onestore/) and [MS-ONE](https://learn.microsoft.com/en-us/openspecs/office_file_formats/ms-one/) specifications, and the [onenote.rs](https://github.com/msiemens/onenote.rs) parser.
- Built on the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and [Pillow](https://python-pillow.org).
