# Local Inference

A private inference client and proxy. Inference runs on this computer through the existing llama-swap installation; the Mac is only a streaming client. No cloud inference provider, external inference API, telemetry, custom cipher, or third-party package is used.

## Components

- `server.py`: a standard-library Python HTTP proxy with authentication, model validation, rate/concurrency limits, SSE streaming, approved downloads, pending registration, and metrics.
- `downloader.py`: a standard-library HTTPS downloader with exact source approval, SSRF/redirect controls, server-side Hugging Face credentials, size/time limits, and SHA-256 verification.
- `pqc/`: a Go 1.27 standard-library-only helper providing provisioning, mutual PQC TLS, local readiness tokens, bounded proxying, and streaming reverse proxies.
- `macos/LocalInference.xcodeproj`: a native SwiftUI app for macOS 13 or later. It uses Keychain for the API key, launches the PQC helper directly, provides download/registration screens, and includes a compact menu-bar metrics widget.
- `packaging/`: hardened systemd units and the Tailscale listener wrapper.
- `scripts/`: reproducible helper builds and persistent installers.
- `tests/` and `pqc/pqc_test.go`: Python and Go integration tests.

## Architecture

```text
Mac SwiftUI app
  |  loopback HTTP to the local helper
  v
127.0.0.1:18766  Go PQC client helper
  |  TLS 1.3, pure ML-KEM-1024, mutual ML-DSA-87, certificate pins
  v
<Tailscale-IP>:8766  Go PQC server (specific unicast address only)
  |  loopback HTTP
  v
127.0.0.1:8765  authenticated Python inference proxy
  |  loopback only
  v
127.0.0.1:8080  existing llama-swap
  |  local models only
  v
downloaded models
```

The Python proxy and llama-swap remain loopback-only. The PQC gateway binds only the specific Tailscale IPv4 address discovered at startup, never a wildcard address. The upstream llama-swap credential remains on this computer; the Mac has a separate API key.

## PQC security controls

- **Key exchange:** pure ML-KEM-1024 from FIPS 203. Classical-only key exchange is not offered or accepted.
- **Identity:** mutual ML-DSA-87 signatures from FIPS 204, with separate server and client CAs and exact SHA-256 leaf-certificate pins.
- **Protocol:** TLS 1.3 only, HTTP/1.1 ALPN only, and session tickets/resumption disabled. Go's standard TLS 1.3 AEAD suites are used; TLS 1.2 is disabled.
- **Fail-closed policy:** the helper is launched with `GODEBUG=tlsauth=pq,tlskex=pq`. Each connection also checks TLS version, negotiated group, ALPN, lack of resumption, verified chains, ML-DSA-87 keys, and the certificate pin.
- **Credentials:** the API key remains separate from the llama-swap credential and is stored in macOS Keychain only when explicitly requested. PQC private keys are created with mode `0600` in mode-`0700` identity directories.
- **Local helper readiness:** the client helper binds its loopback listener before emitting a random readiness token over the app's private stdout pipe. The Mac waits for that proof before creating an authenticated client, and every local request must present the token. The token is stripped before proxying and is never sent upstream.
- **API controls:** the Python proxy retains request validation, model allowlisting, body/message/token limits, rate/concurrency limits, cross-site rejection, and no prompt/response logging.

No custom key-exchange, signature, or encryption protocol is implemented.

## Build the PQC helper

Install an official Go 1.27.5 or newer toolchain, then run:

```sh
GO=/path/to/go1.27.5 bash scripts/build-pqc-helper.sh /desired/path/pqc-tunnel
```

The build uses `CGO_ENABLED=0`, disables VCS stamping, and strips build IDs. The app bundle is the preferred helper location and is used exclusively when present. System-wide fallbacks (`/usr/local/bin`, `/opt/homebrew/bin`) are only consulted for local development when `LOCAL_INFERENCE_ALLOW_SYSTEM_HELPER=1` is set; executables in the identity directory are never run.

## Provision PQC identities

Generate a new identity set in an empty, secure directory:

```sh
GODEBUG=tlsauth=pq,tlskex=pq /path/to/pqc-tunnel generate \
  -out /secure/empty-directory \
  -server-name <Mac-reachable-hostname-or-IP> \
  -days 365
```

The output contains:

- `server/`: server certificate/key, client CA certificate, and expected client pin.
- `client/`: client certificate/key, server CA certificate, expected server pin, and server name.
- `ca/`: CA private keys and public certificates. Keep CA private keys offline or in separately protected provisioning storage; they are not needed at runtime and must not be copied to the Mac.
- `manifest.json`: public algorithm, server-name, validity, and pin metadata. It contains no private keys.

Transfer only the required runtime directories through your existing secure channel. Private keys are written with mode `0600`; do not print them, commit them, or place them in logs. Leaf certificates are valid for 365 days by default and must be rotated before expiry, with new pins installed on both ends.

This computer already has a persistent PQC identity set. You do not need to regenerate it unless rotating identities.

## Persistent 24/7 services

The original Python service can be installed with:

```sh
bash scripts/install-24x7.sh
```

Install the PQC gateway with:

```sh
GO=/path/to/go1.27.5 bash scripts/install-pqc.sh <Mac-reachable-server-name>
```

The PQC installer requires Tailscale. Its wrapper discovers the current Tailscale IPv4 address at startup and binds only that address on port `8766`; the inference upstream remains on `127.0.0.1:8765`. If the Tailscale address changes, reprovision the certificate if necessary and restart the PQC service so the wrapper picks up the new address.

Useful checks (none prints a key):

```sh
systemctl --user is-enabled local-inference.service
systemctl --user is-enabled local-inference-pqc.service
systemctl --user is-active llm-hub.service
ss -ltn 'sport = :8766'
```

Verify the persistent mutual-PQC handshake:

```sh
GODEBUG=tlsauth=pq,tlskex=pq ~/.local/share/local-inference/pqc-tunnel verify \
  -remote "https://<tailscale-ip>:8766" \
  -identity "$HOME/.config/local-inference/pqc/client"
```

The command reports the negotiated curve, cipher suite, and peer identity without printing credentials or inference content. To stop only the PQC gateway while leaving inference running:

```sh
systemctl --user disable --now local-inference-pqc.service
```

## Build and use the Mac app

End users should follow the plain-language [USER_GUIDE.md](USER_GUIDE.md) instead of this section.

1. Build the PQC helper for the Mac and provision the client identity directory as described above.
2. Open `macos/LocalInference.xcodeproj` in Xcode 15 or later, select `LocalInference` and **My Mac**, then run it. The deployment target is macOS 13; PQC is handled by the Go helper rather than Apple's TLS stack. Release builds are universal (`arm64` + `x86_64`). A local Xcode build does not stage the helper automatically: build both helper architectures (for example with `scripts/build-pqc-helper.sh` using `darwin arm64` and `darwin amd64`) and copy them into `LocalInference.app/Contents/Resources/` as `pqc-tunnel-arm64` and `pqc-tunnel-amd64` before running. If you have no Apple Developer account, select **Sign to Run Locally** in the target's Signing settings.
3. In the app, enter:
   - The PQC server hostname or IP, matching the server certificate.
   - The absolute client identity directory, including the client certificate/key, CA certificate, and pin. Install `pqc-tunnel` separately in the app bundle, `/usr/local/bin`, or `/opt/homebrew/bin`.
   - PQC TLS port `8766` and local proxy port `18766` (defaults).
   - The separate API key from `~/.config/local-inference/client-key`, retrieved through your existing secure channel.
4. Choose **Connect**. The app loads models and streams responses. **Save key in Keychain** is optional for the API key; without it, that key remains only in memory.

The app does not persist prompts, responses, download URLs, or hashes. **Disconnect** stops the helper, stops metrics refresh, and clears in-memory state; a key previously saved in Keychain is reloaded on the next appearance by design. The menu-bar icon opens the compact metrics popover. No SSH configuration is required.

## Approved downloads and registration

Configure `LOCAL_INFERENCE_DOWNLOAD_SOURCES` as a JSON array of exact HTTPS source URLs. Hugging Face approvals must use `/resolve/` repository URLs. Every download, including Hugging Face sources, requires a 64-character SHA-256 digest that is verified before installation. The Hugging Face token is read only from the server-side environment variable named by `LOCAL_INFERENCE_HF_TOKEN_ENV` (default `HF_TOKEN`); it is never sent to the Mac, included in URLs, or logged. CDN redirects do not receive that token.

The Mac **Downloads** screen calls:

- `POST /api/admin/downloads` with `url`, optional `filename`/`sha256`, and `confirm: true`.
- `POST /api/admin/register` with `model`, `filename`, `sha256`, and a separate `confirm: true`.

Downloads are single-flight, size/time bounded, and installed atomically only after verification. Registration verifies the local artifact hash and writes a mode-`0600` pending manifest under `LOCAL_INFERENCE_REGISTRATION_DIR`; it does **not** activate a model. llama-swap uses configuration rather than an add-model HTTP API, so an operator must review the manifest and explicitly approve any config change/reload/restart.

## Metrics and menu-bar widget

`GET /api/metrics` requires the same client authentication and returns CPU/RAM samples, running model names, and the latest request timing. GPU and unavailable token metrics are `null` and displayed as **N/A**. The native menu-bar popover uses a 220-point single-column summary with system typography, a readable loaded-model/state header, and a labeled **Details** disclosure for the full metric set. The expanded popover grows instead of shrinking text, refreshes every five seconds, and stops refreshing on disconnect.
## Manual Python server configuration

For a non-systemd launch, set these environment variables without putting secrets in source files:

| Variable | Purpose |
| --- | --- |
| `LOCAL_INFERENCE_API_KEY` | Required separate client key, 32–1024 printable ASCII characters |
| `LLM_API_KEY` or `LLAMA_SWAP_API_KEY` | Existing llama-swap credential, kept server-side |
| `LOCAL_INFERENCE_UPSTREAM_URL` | Optional loopback HTTP llama-swap URL; default `http://127.0.0.1:8080` |
| `LOCAL_INFERENCE_PORT` | Optional loopback listener port; default `8765` |
| `LOCAL_INFERENCE_ALLOWED_MODELS` | Optional comma-separated allowlist; otherwise the live llama-swap catalog is used |
| `LOCAL_INFERENCE_MAX_CONCURRENT_CHATS` | Optional concurrency bound; default `2`, maximum `8` |
| `LOCAL_INFERENCE_RATE_LIMIT_PER_MINUTE` | Optional request bound; default `30` |
| `LOCAL_INFERENCE_MAX_CONNECTIONS` | Optional accepted-connection bound; default `16`, maximum `64` |
| `LOCAL_INFERENCE_DOWNLOAD_SOURCES` | JSON array of explicitly approved HTTPS source URLs; downloads are disabled when empty |
| `LOCAL_INFERENCE_MODEL_DIR` | Server-side artifact directory; default `~/.local/share/local-inference/models` |
| `LOCAL_INFERENCE_DOWNLOAD_MAX_BYTES` | Per-artifact byte limit; default 10 GiB, maximum 100 GiB |
| `LOCAL_INFERENCE_DOWNLOAD_TIMEOUT` | Whole-download deadline in seconds; default `3600`, maximum `86400` |
| `LOCAL_INFERENCE_HF_TOKEN_ENV` | Server-side Hugging Face token variable name; default `HF_TOKEN` |
| `LOCAL_INFERENCE_REGISTRATION_DIR` | Pending-registration manifest directory; default `~/.config/local-inference/registrations` |

## Verification

Run the test suites from this directory:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
(cd pqc && GODEBUG=tlsauth=pq,tlskex=pq GOTOOLCHAIN=local /path/to/go1.27.5 go test ./... -v)
bash -n scripts/build-pqc-helper.sh scripts/install-pqc.sh scripts/install-24x7.sh packaging/run-pqc-server.sh
```

The 30 Python tests cover authentication, upstream credentials, immediate SSE delivery, slow-header/body/connection resource controls, catalog single-flight/rate limits, strict JSON and ports, approved downloads, confirmed pending registration, metrics, downloader SSRF/redirect/hash/traversal policy, and isolated installer injection rejection. The eight Go tests cover provisioning permissions, key preservation, mutual PQC handshakes, pin/classical-algorithm rejection, listener policy, local readiness tokens, body limits, encoded paths, proxy routes (including metrics and admin routes), and streaming. Shell syntax checks and `go vet` pass. GitHub Actions runs the Python and Go suites (including `go test -race`) on Linux and compiles the SwiftUI app on a macOS runner; Swift runtime behavior still needs exercise on a Mac.

On this computer, real inference was verified through the mutual-PQC channel and through the persistent Tailscale listener. Health and model-catalog requests succeeded, the negotiated group was `MLKEM1024`, the peer identity was `ML-DSA-87`, and the final authenticated stream returned HTTP 200 with a completed SSE stream. Model responses and credentials were not printed.

## Listener and key-management notes

- The pre-existing `llm-hub.service` listener was restricted to `127.0.0.1:8080`; the hub, Python proxy, gateway, and GUI services were verified active afterward.
- The Python inference listener is `127.0.0.1:8765`; the PQC gateway uses only the specific Tailscale address on port `8766`.
- Runtime does not need CA private keys. The installer moves them to `~/.config/local-inference/pqc-ca-backup` with mode `0700`; move that backup to offline or encrypted provisioning storage when possible.
- PQC private keys use mode `0600`; the separate API key uses macOS Keychain when saving is enabled.
