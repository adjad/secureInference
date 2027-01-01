# macOS CI build

The workflow at `.github/workflows/macos.yml` uses a GitHub-hosted macOS runner with Xcode and Go 1.27.5. It builds both PQC helper architectures and a universal SwiftUI app.

- Pull-request runs compile and test the project and upload an **unsigned verification artifact**. This artifact is not intended for public distribution.
- A maintainer can start a **manual workflow dispatch** after configuring signing. That run codesigns the helpers and app with Developer ID, notarizes the app with `notarytool`, staples the ticket, and uploads a signed universal ZIP as a GitHub Actions artifact.
- The workflow does **not** automatically publish or modify a GitHub Release. A maintainer must separately approve uploading the resulting app asset.

## Required secrets for signed builds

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
