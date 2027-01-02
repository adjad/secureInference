#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUT="${1:-$PROJECT_DIR/pqc/pqc-tunnel}"
GO_BIN="${GO:-}"
if [[ -z "$GO_BIN" ]]; then
    GO_BIN="$(command -v go || true)"
fi
if [[ -z "$GO_BIN" ]]; then
    echo "Go 1.27.5 or newer is required to build the PQC helper." >&2
    exit 1
fi
VERSION="$("$GO_BIN" env GOVERSION 2>/dev/null || true)"
if [[ ! "$VERSION" =~ ^go([0-9]+)\.([0-9]+)(\.[0-9]+)? ]]; then
    echo "Unable to determine a compatible Go version." >&2
    exit 1
fi
MAJOR="${BASH_REMATCH[1]}"
MINOR="${BASH_REMATCH[2]}"
PATCH="${BASH_REMATCH[3]:1}"
PATCH="${PATCH:-0}"
if (( MAJOR < 1 || (MAJOR == 1 && (MINOR < 27 || (MINOR == 27 && PATCH < 5))) )); then
    echo "Go 1.27.5 or newer is required to build the PQC helper." >&2
    exit 1
fi
TARGET_GOOS="${2:-$("$GO_BIN" env GOOS)}"
TARGET_GOARCH="${3:-$("$GO_BIN" env GOARCH)}"
mkdir -p "$(dirname "$OUTPUT")"
(
    cd "$PROJECT_DIR/pqc"
    CGO_ENABLED=0 GOFLAGS= GOTOOLCHAIN=local GOOS="$TARGET_GOOS" GOARCH="$TARGET_GOARCH" "$GO_BIN" build \
        -buildvcs=false -trimpath -ldflags='-s -w -buildid=' \
        -o "$OUTPUT" .
)
chmod 755 "$OUTPUT"
