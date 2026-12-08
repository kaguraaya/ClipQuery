#!/usr/bin/env bash
# Cross-compile release binaries into ./dist (pure Go, no CGO needed).
set -euo pipefail
VERSION="${VERSION:-0.1.0}"
LDFLAGS="-s -w -X main.version=${VERSION}"
mkdir -p dist
export CGO_ENABLED=0
GOOS=windows GOARCH=amd64 go build -trimpath -ldflags "-H windowsgui ${LDFLAGS}" -o dist/xmonitor.exe ./cmd/xmonitor
GOOS=linux   GOARCH=amd64 go build -trimpath -ldflags "${LDFLAGS}" -o dist/xmonitor-linux-amd64 ./cmd/xmonitor
GOOS=linux   GOARCH=arm64 go build -trimpath -ldflags "${LDFLAGS}" -o dist/xmonitor-linux-arm64 ./cmd/xmonitor
ls -la dist
