#!/bin/sh
# Builds bin/onenote-copier, the only program that gets Full Disk Access.
set -eu
cd "$(dirname "$0")/.."
mkdir -p bin
swiftc -O -o bin/onenote-copier copier/main.swift
codesign --force --sign - --identifier local.onenote-mcp.copier bin/onenote-copier
echo "built bin/onenote-copier"
