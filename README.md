# OneNote MCP

A local MCP server that lets an AI read your Microsoft OneNote notes on macOS.

It reads the files the OneNote for Mac app keeps on disk, read-only. Nothing leaves your machine: no Microsoft developer key, no Graph API, no network.

## Requirements

- macOS with OneNote for Mac (Mac App Store version)
- Full Disk Access for the app that launches the server, so it can read OneNote's container in `~/Library/Containers/com.microsoft.onenote.mac/`
