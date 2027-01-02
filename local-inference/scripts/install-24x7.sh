#!/usr/bin/env bash
# Install a persistent, loopback-only user service. No credential is printed.
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA_DIR="$HOME/.local/share/local-inference"
CONFIG_DIR="$HOME/.config/local-inference"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT_FILE="$UNIT_DIR/local-inference.service"
HUB_SCRIPT="$HOME/.local/bin/llm-hub"
STAMP_FILE="$DATA_DIR/.managed-install"

if [[ ! -f "$HUB_SCRIPT" ]]; then
    echo "The existing llm-hub credential wrapper was not found." >&2
    exit 1
fi
if [[ -f "$UNIT_FILE" ]] && ! grep -q '^# Managed by local-inference' "$UNIT_FILE"; then
    echo "Refusing to overwrite an existing unmanaged systemd unit." >&2
    exit 1
fi
if [[ -f "$DATA_DIR/server.py" && ! -f "$STAMP_FILE" ]] && ! cmp -s "$PROJECT_DIR/server.py" "$DATA_DIR/server.py"; then
    echo "Refusing to overwrite an existing unmanaged server.py." >&2
    exit 1
fi
if [[ -f "$DATA_DIR/downloader.py" && ! -f "$STAMP_FILE" ]] && ! cmp -s "$PROJECT_DIR/downloader.py" "$DATA_DIR/downloader.py"; then
    echo "Refusing to overwrite an existing unmanaged downloader.py." >&2
    exit 1
fi
if [[ -f "$DATA_DIR/run.sh" ]] && ! grep -q '^# Managed by local-inference installer' "$DATA_DIR/run.sh"; then
    echo "Refusing to overwrite an existing unmanaged run.sh." >&2
    exit 1
fi

install -d -m 700 "$DATA_DIR" "$CONFIG_DIR"
if [[ ! -s "$CONFIG_DIR/client-key" ]]; then
    (
        umask 077
        python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > "$CONFIG_DIR/client-key"
    )
fi
chmod 600 "$CONFIG_DIR/client-key"
install -m 755 "$PROJECT_DIR/server.py" "$DATA_DIR/server.py"
install -m 755 "$PROJECT_DIR/downloader.py" "$DATA_DIR/downloader.py"
(
    umask 077
    : > "$STAMP_FILE"
)
chmod 600 "$STAMP_FILE"

# Reuse only a validated cat-path assignment. The credential contents are never
# read, printed, or copied; the generated wrapper contains a fixed cat command.
python3 - "$HUB_SCRIPT" "$DATA_DIR/run.sh" "$CONFIG_DIR/client-key" "$DATA_DIR/server.py" <<'PY'
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile

hub_path, output_path, key_path, server_path = sys.argv[1:]
lines = Path(hub_path).read_text().splitlines()
assignments = [
    line.strip() for line in lines if re.search(r"\bLLM_API_KEY\b", line)
]
if len(assignments) != 1:
    raise SystemExit("Could not identify one reusable llama-swap credential assignment")
pattern = re.compile(
    r'^(?:export\s+)?LLM_API_KEY=(?P<outer>["\']?)\$\(\s*cat\s+(?:--\s+)?'
    r'(?P<inner>["\']?)(?P<path>(?:\$HOME|\$\{HOME\}|~)/[A-Za-z0-9_./-]+|/[A-Za-z0-9_./-]+)'
    r'(?P=inner)\s*\)(?P=outer)$'
)
match = pattern.fullmatch(assignments[0])
if match is None:
    raise SystemExit("Refusing an unexpected credential assignment")
raw_path = match.group("path")
home = Path.home().resolve()
if raw_path.startswith("${HOME}/"):
    candidate = home / raw_path[len("${HOME}/"):]
elif raw_path.startswith("$HOME/"):
    candidate = home / raw_path[len("$HOME/"):]
elif raw_path.startswith("~/"):
    candidate = home / raw_path[len("~/"):]
else:
    candidate = Path(raw_path)
try:
    if any(part in {".", ".."} for part in candidate.parts):
        raise ValueError
    if candidate.is_symlink():
        raise ValueError
    resolved = candidate.resolve(strict=True)
    if resolved == home or home not in resolved.parents or not resolved.is_file():
        raise ValueError
    if resolved.stat().st_size == 0 or resolved.stat().st_mode & 0o077:
        raise ValueError
except (OSError, RuntimeError, ValueError):
    raise SystemExit("Refusing an unsafe credential file path") from None
credential_command = f"export LLM_API_KEY=\"$(cat -- {shlex.quote(str(resolved))})\""
content = f"""#!/usr/bin/env bash
# Managed by local-inference installer; do not edit manually.
set -euo pipefail
{credential_command}
export LOCAL_INFERENCE_API_KEY=\"$(cat -- {shlex.quote(key_path)})\"
export LOCAL_INFERENCE_LISTEN_HOST=127.0.0.1
export LOCAL_INFERENCE_PORT=8765
export LOCAL_INFERENCE_UPSTREAM_URL=http://127.0.0.1:8080
export PYTHONDONTWRITEBYTECODE=1
export PYTHONUNBUFFERED=1
exec /usr/bin/python3 {shlex.quote(server_path)}
"""
output = Path(output_path)
temporary_name = None
try:
    with tempfile.NamedTemporaryFile(
        mode="w", dir=output.parent, prefix=".run-", delete=False
    ) as temporary:
        temporary_name = temporary.name
        temporary.write(content)
        temporary.flush()
        os.fsync(temporary.fileno())
    os.chmod(temporary_name, 0o700)
    os.replace(temporary_name, output)
    temporary_name = None
finally:
    if temporary_name is not None:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
PY

install -d -m 755 "$UNIT_DIR"
install -m 644 "$PROJECT_DIR/packaging/local-inference.service" "$UNIT_FILE"
systemctl --user daemon-reload
systemctl --user enable --now local-inference.service

echo "Persistent local inference service enabled; the listener remains loopback-only."
echo "The separate client key is stored in the user config directory with mode 0600; no key was printed."
