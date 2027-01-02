#!/usr/bin/env bash
# Managed by local-inference PQC installer; do not edit manually.
set -euo pipefail

ADDRESS="$(tailscale ip -4 | head -n 1)"
if [[ -z "$ADDRESS" ]]; then
    echo "Tailscale IPv4 address is unavailable." >&2
    exit 1
fi
# Only bind inside the Tailscale CGNAT range (100.64.0.0/10).
FIRST_OCTET="${ADDRESS%%.*}"
REST="${ADDRESS#*.}"
SECOND_OCTET="${REST%%.*}"
if (( 10#$FIRST_OCTET != 100 || 10#$SECOND_OCTET < 64 || 10#$SECOND_OCTET > 127 )); then
    echo "Tailscale IPv4 address is outside 100.64.0.0/10." >&2
    exit 1
fi
export GODEBUG=tlsauth=pq,tlskex=pq
exec "$HOME/.local/share/local-inference/pqc-tunnel" server \
    -listen "$ADDRESS:8766" \
    -upstream http://127.0.0.1:8765 \
    -identity "$HOME/.config/local-inference/pqc/server"
