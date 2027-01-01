# macOS CI build

The workflow at `.github/workflows/macos.yml` uses a GitHub-hosted macOS runner with Xcode and Go 1.27.5. It builds both PQC helper architectures and a universal SwiftUI app.

- Pull-request runs compile and test the project and upload an **ad-hoc-signed verification artifact** for local testing. This artifact is not intended for public distribution.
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

If any value is missing, the signed-build step stops with an error instead of producing an unsigned app for distribution. macOS compilation and signing must still be verified on the runner before the resulting app is offered as an out-of-the-box download.
