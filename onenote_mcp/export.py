"""onenote-export: save OneNote pages as PDF, PNG or text from Terminal.

The same export as the MCP tool export_pages (same options, same files, same manifest), for
running by hand or from a script, cron job or Shortcut. Reads only the copier's snapshot.

  onenote-export --section "Biology" --since 7d
  onenote-export --page "Lecture 5" --format png --zoom 2
  onenote-export --all --only-changed            # quick repeat: skips unchanged pages
"""

from __future__ import annotations

import argparse
import sys

from mcp.server.mcpserver.exceptions import ToolError

from . import server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="onenote-export", description=__doc__.split("\n\n")[1],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n".join(__doc__.split("\n\n")[2:]))
    pick = ap.add_argument_group("which pages")
    pick.add_argument("--page", action="append", default=[], metavar="ID_OR_TITLE",
                      help="a page ID or title; repeat for more. An empty string is the page being written.")
    pick.add_argument("--notebook", default="", help="notebook name contains this")
    pick.add_argument("--section", default="", help="section name contains this")
    pick.add_argument("--since", default="", help="edited at or after: 2026-12-07, 2026-12-07T14:30, 90s, 15m, 2h, 3d")
    pick.add_argument("--all", action="store_true", help="every page (when no --page or filter is given)")
    pick.add_argument("--limit", type=int, default=500, help="at most this many pages (1 to 500, default 500)")
    pick.add_argument("--offset", type=int, default=0, help="skip this many matching pages first")
    out = ap.add_argument_group("output")
    out.add_argument("--format", choices=server.CHOICES["format"], default="pdf")
    out.add_argument("--out", default="", metavar="FOLDER", help="default ~/OneNote Exports")
    out.add_argument("--one-file", action="store_true", help="all pages in one PDF or text file")
    out.add_argument("--name", default="", help="the --one-file file's name")
    out.add_argument("--only-changed", action="store_true", help="skip pages unchanged since the last export there")
    look = ap.add_argument_group("drawing")
    look.add_argument("--zoom", type=float, default=1.5, help="1 to 3 (default 1.5: 150 px per inch)")
    look.add_argument("--version", type=int, default=0, help="a saved version (0, the default, is the current page)")
    look.add_argument("--no-header", action="store_true", help="leave out the page title and date")
    look.add_argument("--ink", choices=server.CHOICES["ink"], default="color")
    look.add_argument("--pen-scale", type=float, default=1.0, help="0.25 to 4: multiplies stroke widths")
    a = ap.parse_args(argv)
    try:
        result = server.export_pages(
            page_ids=a.page or None, notebook=a.notebook, section=a.section, since=a.since, all_pages=a.all,
            limit=a.limit, offset=a.offset, format=a.format, folder=a.out, one_file=a.one_file, name=a.name,
            only_changed=a.only_changed, zoom=a.zoom, version=a.version, header=not a.no_header, ink=a.ink,
            pen_scale=a.pen_scale)
    except ToolError as e:
        print(f"onenote-export: {e}", file=sys.stderr)
        return 1
    for item in result:
        if isinstance(item, str):  # the copier notice
            print(item.replace("NOTICE FOR CLAUDE: ", "Note: "), file=sys.stderr)
            continue
        print(f"{item['files_written']} file{'s' if item['files_written'] != 1 else ''} written to {item['folder']} "
              f"in {item['seconds']} s ({item['shown']} of {item['count']} matching pages"
              + (f", {item['unchanged']} unchanged" if item["unchanged"] else "") + ")")
        for f in item["files"]:
            print("  " + f)
        if item.get("files_note"):
            print("  " + item["files_note"])
        if item.get("removed_old_files"):
            print(f"{item['removed_old_files']} old file(s) from earlier exports of these pages removed")
        for key, label in (("not_in_cache", "not in OneNote's cache on this Mac"), ("no_ink", "no ink")):
            if item[key]:
                print(f"{len(item[key])} skipped, {label}: " + ", ".join(item[key][:10])
                      + (" ..." if len(item[key]) > 10 else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
