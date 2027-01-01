#!/usr/bin/env bash
# Install the mutual-PQC gateway without changing the existing inference service.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER_NAME="${1:-}"
DATA_DIR="$HOME/.local/share/local-inference"
PQC_DIR="$HOME/.config/local-inference/pqc"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/local-inference-pqc.service"
STAMP="$PQC_DIR/.managed-pqc"
WRAPPER_FILE="$DATA_DIR/run-pqc-server.sh"
CA_BACKUP_DIR="$HOME/.config/local-inference/pqc-ca-backup"

if [[ -z "$SERVER_NAME" ]]; then
    echo "Usage: $0 <Mac-reachable-server-hostname-or-IP>" >&2
    exit 1
fi
if [[ -L "$PQC_DIR" ]]; then
    echo "Refusing a symlinked PQC identity directory." >&2
    exit 1
fi
if [[ -f "$UNIT_FILE" ]] && ! grep -q '^# Managed by local-inference PQC installer' "$UNIT_FILE"; then
    echo "Refusing to overwrite an existing unmanaged PQC systemd unit." >&2
    exit 1
fi
if [[ -d "$PQC_DIR" ]] && [[ -n "$(find "$PQC_DIR" -mindepth 1 -maxdepth 1 -print -quit)" ]] && [[ ! -f "$STAMP" ]]; then
    echo "Refusing to overwrite an existing unmanaged PQC identity directory." >&2
    exit 1
fi
if [[ -f "$WRAPPER_FILE" ]] && ! grep -q '^# Managed by local-inference PQC installer' "$WRAPPER_FILE"; then
    echo "Refusing to overwrite an existing unmanaged PQC wrapper." >&2
    exit 1
fi

mkdir -p "$DATA_DIR"
bash "$PROJECT_DIR/scripts/build-pqc-helper.sh" "$DATA_DIR/pqc-tunnel"
install -m 700 "$PROJECT_DIR/packaging/run-pqc-server.sh" "$WRAPPER_FILE"
install -d -m 700 "$PQC_DIR"
if [[ ! -f "$STAMP" ]]; then
    GODEBUG=tlsauth=pq,tlskex=pq "$DATA_DIR/pqc-tunnel" generate \
        -out "$PQC_DIR" -server-name "$SERVER_NAME" -days 365
    (
        umask 077
        : > "$STAMP"
    )
fi
chmod 600 "$STAMP"
if [[ -L "$CA_BACKUP_DIR" ]]; then
    echo "Refusing a symlinked CA private-key backup directory." >&2
    exit 1
fi
if [[ -d "$PQC_DIR/ca" ]]; then
    install -d -m 700 "$CA_BACKUP_DIR"
    # Preflight every destination before moving any key, so a conflict cannot
    # leave a partially separated identity set.
    for key_path in "$PQC_DIR/ca/"*.key; do
        [[ -f "$key_path" ]] || continue
        backup_path="$CA_BACKUP_DIR/$(basename "$key_path")"
        if [[ -e "$backup_path" ]]; then
            echo "Refusing to overwrite an existing CA private-key backup." >&2
            exit 1
        fi
    done
    for key_path in "$PQC_DIR/ca/"*.key; do
        [[ -f "$key_path" ]] || continue
        backup_path="$CA_BACKUP_DIR/$(basename "$key_path")"
        mv "$key_path" "$backup_path"
        chmod 600 "$backup_path"
    done
fi
install -d -m 755 "$UNIT_DIR"
install -m 644 "$PROJECT_DIR/packaging/local-inference-pqc.service" "$UNIT_FILE"
systemctl --user daemon-reload
systemctl --user enable local-inference-pqc.service
systemctl --user restart local-inference-pqc.service

echo "Mutual PQC gateway enabled on the Tailscale address, port 8766; no classical fallback is allowed."
echo "Client provisioning files are in the user PQC identity directory; no private key was printed."
