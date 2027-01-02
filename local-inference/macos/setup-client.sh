#!/usr/bin/env bash
# Install a PQC client identity on this Mac.
#
# Usage:
#   bash setup-client.sh <identity-folder-or-zip> [destination]
#
# The identity must contain client.crt, client.key, server-ca.crt,
# server.pin, and server-name. The destination defaults to ~/pqc-client.
# This script never generates keys, contacts the network, or reads the
# API key; it only copies and permissions-checks files you already have.
set -euo pipefail

SOURCE="${1:-}"
DESTINATION="${2:-$HOME/pqc-client}"

if [[ -z "$SOURCE" ]]; then
    echo "Usage: $0 <identity-folder-or-zip> [destination]" >&2
    exit 1
fi
if [[ ! -e "$SOURCE" ]]; then
    echo "Source not found: $SOURCE" >&2
    exit 1
fi
if [[ -e "$DESTINATION" && -n "$(find "$DESTINATION" -mindepth 1 -maxdepth 1 -print -quit 2>/dev/null)" ]]; then
    echo "Refusing to overwrite a non-empty destination: $DESTINATION" >&2
    exit 1
fi

STAGING=""
IDENTITY_DIR=""
cleanup() {
    if [[ -n "$STAGING" && -d "$STAGING" ]]; then
        rm -rf "$STAGING"
    fi
}
trap cleanup EXIT

if [[ -d "$SOURCE" ]]; then
    IDENTITY_DIR="$SOURCE"
elif [[ -f "$SOURCE" ]]; then
    STAGING="$(mktemp -d)"
    if ! ditto -x -k "$SOURCE" "$STAGING"; then
        echo "Could not unzip $SOURCE" >&2
        exit 1
    fi
    # A zip may wrap the identity in a single top-level folder.
    TOP_LEVELS=("$STAGING"/*)
    if [[ ${#TOP_LEVELS[@]} -eq 1 && -d "${TOP_LEVELS[0]}" ]]; then
        IDENTITY_DIR="${TOP_LEVELS[0]}"
    else
        IDENTITY_DIR="$STAGING"
    fi
else
    echo "Source must be a directory or a .zip file: $SOURCE" >&2
    exit 1
fi

for required in client.crt client.key server-ca.crt server.pin server-name; do
    if [[ ! -f "$IDENTITY_DIR/$required" ]]; then
        echo "Identity is incomplete: missing $required in $IDENTITY_DIR" >&2
        exit 1
    fi
done

if [[ -d "$DESTINATION" ]]; then
    rmdir "$DESTINATION"
fi
mkdir -p "$(dirname "$DESTINATION")"
cp -R "$IDENTITY_DIR" "$DESTINATION"
chmod 700 "$DESTINATION"
chmod 600 "$DESTINATION/client.key"
chmod 644 "$DESTINATION/client.crt" "$DESTINATION/server-ca.crt" \
    "$DESTINATION/server.pin" "$DESTINATION/server-name"

echo "Identity installed at: $DESTINATION"
echo "In the app, set the identity directory to: $DESTINATION"
