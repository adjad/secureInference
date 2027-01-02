# macOS CI build

The workflow at `.github/workflows/macos.yml` has two jobs. A Linux job runs the Python test suite, shell syntax checks, `go vet`, and `go test -race` for the PQC helper. The macOS job uses a GitHub-hosted `macos-15` runner (the Xcode version is logged in the run) with Go 1.27.5, builds both PQC helper architectures and a universal SwiftUI app, verifies the staged bundle's architectures, and signs it ad hoc.

- Pull-request runs compile the Swift app and test the Go helper, then upload an **ad-hoc-signed verification artifact** for local testing. This artifact is not intended for public distribution.
- A manual workflow dispatch also defaults to **Ad Hoc** signing. It requires no Apple Developer account and uploads an ad-hoc-signed universal ZIP for **local testing only**. Downloaded or quarantined apps may still be blocked by Gatekeeper; do not disable Gatekeeper to work around this.
- Choose **Developer ID** instead to codesign with Developer ID, notarize with `notarytool`, staple the ticket, and upload a signed universal ZIP. This path requires the secrets below.
- The workflow does **not** automatically publish or modify a GitHub Release. A maintainer must separately approve uploading the resulting app asset.

## Required secrets for Developer ID builds

Add these values under **GitHub repository → Settings → Secrets and variables → Actions → New repository secret**. Do not commit them or paste them into issues, PRs, or chat.

| Secret | Purpose |
| --- | --- |
| `APPLE_DEVELOPER_ID_CERTIFICATE_P12` | Base64-encoded Developer ID Application certificate in `.p12` format |
| `APPLE_DEVELOPER_ID_CERTIFICATE_PASSWORD` | Password for that certificate |
| `APPLE_DEVELOPER_IDENTITY` | Full Developer ID Application identity name |
| `APPLE_ID` | Apple ID used by `notarytool` |
| `APPLE_APP_SPECIFIC_PASSWORD` | App-specific password for notarization |
| `APPLE_TEAM_ID` | Apple Developer team identifier |

If any value is missing, the signed-build step stops with an error instead of producing an unsigned app for distribution. The Developer ID path is only available on `main` and requires a successful notarization verdict of `Accepted` plus staple validation before upload. Only the ad-hoc path has been evidenced in CI; do not offer a Developer ID build as out-of-the-box until that path has run successfully with real secrets.
