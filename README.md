# remixbuilder

Encrypted, generic GitHub Actions bridge for source repositories hosted on qdvps Gitea.

## What is public

This repository contains no project source. It only contains the trusted GitHub Actions launcher.

## Security model

- Source is exported with `git archive`.
- Source integrity uses SHA-256.
- The public release tag is `build-<HMAC-SHA256(signing_key, source_sha256)[0:32]>`; the raw source hash is not used as the public version.
- Source is encrypted with age before it leaves qdvps.
- Every submission uses one-time keys:
  - the source archive is encrypted to a fresh age keypair generated per build; its private half is wrapped (age-encrypted) to the long-term source wrap key and travels inside the one-time object;
  - the intermediate artifact is encrypted to a second fresh age keypair per build, private half wrapped to the long-term output wrap key;
  - the final 7z passphrase is random per build, wrapped to the output wrap key, and delivered as ciphertext through public dispatch inputs.
- qdvps persists no static age private keys. It holds only the two wrap public keys; the corresponding private keys exist solely as GitHub Secrets and are used only to unwrap per-build keys.
- Encrypted objects pass through the HTTPS relay on djvps. The relay streams uploads and resumable downloads to the qdvps origin over certificate-verified TLS without caching or logging signed URLs. Payloads remain age-encrypted, URL signatures expire, and the runner verifies SHA-256. Both the shard and main jobs check the object endpoint after verifying the request signature.
- The Gitea dispatcher uses a separate, GitHub-only proxy on djvps for GitHub API requests and release downloads. It does not change the host's default route.
- Builds run on a Linux, macOS and Windows runner matrix; each leg encrypts its output separately and publish merges them into `linux/`, `macos/`, `windows/` directories of one release.
- One one-time object per runner OS is uploaded for every submission (three signed, expiring URLs); each matrix leg downloads exactly its own object, preserving strict single-use semantics.
- The whole dispatch request — URL, hashes, version, recipe, and the three one-time-key ciphertexts — is HMAC-signed; the runner rejects anything unsigned.
- GitHub runner decrypts the source only after signature and hash verification, and destroys one-time keys immediately after use.
- Publish job creates a 7z AES-256 archive with encrypted headers and the per-build passphrase.
- qdvps retrieves the release over `api.github.com`, verifies the asset SHA-256, decrypts it with the one-time passphrase held only until that retrieval, and checks `SHA256SUMS`. The passphrase file is destroyed on successful fetch; a second fetch of the same version is refused.
- Immediately after a fully successful retrieval, the encrypted release (assets included) and its tag are deleted from GitHub, so published ciphertext never accumulates.
- Workflow run history is pruned to the last 7 days by a daily job on qdvps; deleting a run removes its logs as well.

## Generic source contract

Any Gitea repository can use the bridge by including an executable:

```text
.bridge/build.sh
```

The script must be bash-compatible (Git Bash on the Windows leg); detect
the host with `uname -s` when needed.

Optionally declare which legs a repository builds on with
`.bridge/platforms` (a single line). Tokens are `os` (`linux`, `macos`,
`windows` — legacy shorthands) or `os/arch` for multi-arch:
`linux/amd64`, `linux/arm64`, `macos/amd64`, `macos/arm64`,
`windows/amd64`. Example: `linux/amd64,linux/arm64,macos/arm64`.
Only the declared legs run — object upload, the dynamic matrix, and the
publish merge all scale accordingly; artifacts land in per-slug
directories (`linux-arm64/`, …). Without the file the three defaults run.
Mobile targets ride the existing legs: Android builds on the linux leg
(preinstalled SDK + Gradle), iOS builds on the macos leg (Xcode;
simulator/unsigned builds need no certificates, distribution signing
requires your Apple certs).

**Native GitHub Actions workflows (recommended).** A repository can just
carry a standard `.github/workflows/*.yml` — written exactly as it would
be on GitHub (`on: push`, `runs-on`, `steps` with `run:`/`uses:`). On
push, the bridge reads the workflow, derives the platform legs from its
`runs-on` values (including ARM labels like `ubuntu-24.04-arm`), and
executes the matching jobs on the corresponding encrypted runners.
Supported `uses:`:
- `actions/checkout` → no-op (source delivered by the bridge)
- `actions/setup-{go,node,python,java,dotnet}` → native bootstrap
- `actions/setup-rust` / `dtolnay/rust-toolchain` → rustup bootstrap
- `actions/upload-artifact` → collected into the Gitea release
- `actions/cache*` → no-op
- **JavaScript actions** → cloned and executed with Node, standard
  `INPUT_*` / `GITHUB_*` environment injected
- **Docker actions** → built and run with volume-mounted workspace
- **Composite actions** → cloned and steps executed recursively
- anything else → hard error (fail loudly)

Job-level `matrix` (with `runs-on: ${{ matrix.os }}`) and `needs` are
supported. `${{ }}` expressions evaluate for: `github.sha/ref/repository/
workspace`, `matrix.*`, `env.*`, `runner.os/arch`, `job.status`,
`secrets.*`, `format()`, `contains()`, `startsWith()`, `endsWith()`,
`join()`, `success()`, `failure()`, `always()`, `&&`, `||`, `!`.

**Secrets**: stored on qdvps via `bridge-secret.sh set OWNER/REPO KEY
VALUE` (Gitea's API is write-only). They travel age-encrypted through the
bridge and surface in workflows as `${{ secrets.KEY }}` and environment
variables. Not supported: `hashFiles()`.

**Services and containers** (Linux legs): `services:` starts Docker sidecar
containers with port mapping (`REDIS_HOST=127.0.0.1`, `REDIS_PORT=6379`).
`container:` runs steps inside a Docker container with the workspace
volume-mounted (shell auto-detects bash/sh).

**Re-run**: `bridge-rerun.sh OWNER/REPO [REF]` on qdvps, or `POST /rerun`
on the webhook receiver with `{"repo":"owner/name","ref":"main"}` signed
with the webhook secret.

**Build logs**: attempted to attach to the Gitea release as `build-log.txt`;
the GitHub logs API redirect requires further debugging. Meanwhile, logs
are always viewable at the GitHub run page linked from the commit status.

**Zero-adaptation usage.** A Gitea system webhook feeds a receiver on
qdvps: any repository containing `.github/workflows/*.yml` or
`.bridge/build.sh` builds automatically on push — nothing else needed. Build state is reported back
as a commit status (`encrypted-bridge` context) and artifacts land on a
Gitea release. Repositories that do carry an explicit
`.gitea/workflows/bridge.yml` keep using the Actions path (the receiver
skips them to avoid double dispatch); the dispatcher's own `bridge-*`
release tags never re-trigger builds.

The script receives:

```text
BRIDGE_OUTPUT_DIR=<directory where build outputs must be written>
```

For example:

```bash
#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$BRIDGE_OUTPUT_DIR"
cp target/my-binary "$BRIDGE_OUTPUT_DIR/"
```

Submit from qdvps:

```bash
/opt/remixbridge/bridge-submit.sh \
  /var/lib/gitea/data/gitea-repositories/OWNER/REPO.git \
  main shell
```

Fetch and decrypt (the one-time passphrase is generated at submit time and consumed here):

```bash
/opt/remixbridge/bridge-fetch.sh \
  PUBLIC_VERSION \
  /tmp/output
```

## Known limitations (measured, 2026-09 reliability round)

- **No git metadata on runners.** Source arrives as a `git archive` tarball: `git describe`, `git submodule`, and any `.git`-dependent logic do not work inside `.bridge/build.sh`. Tag versions must be passed some other way (e.g. written to a file before submitting).
- **Symlinks become plain files on the Windows leg.** Linux/macOS preserve symlinks; Git Bash tar materializes them as regular copies (content intact, `test -L` false). Builds that depend on symlink semantics behave differently on Windows (measured: 3 symlinks → 3 extra regular files on a 10561-file tree).
- **Large trees are bounded by the transfer window.** A 159 MB source tar moved through the whole pipeline (upload 9 s on qdvps; runner download + decrypt + 10561-file extraction succeeded on all three OSes within the 20-minute object expiry). Treat ~hundreds of MB as the practical ceiling; repo-level artifacts beyond that risk the expiry window on slow trans-border links.
- **Cross-border release downloads can stall.** `bridge-fetch.sh` resumes (`-C -`) with up to 8 attempts; a 16 MB asset typically completes in one or two attempts.
- **Failing builds leave a pending one-time passphrase** on qdvps that is never fetched (swept after 14 days) and no release is published.

## Automatic builds via Gitea Actions

A `bridge`-labeled gitea-runner on qdvps acts as the dispatcher. Any Gitea
repository that contains both `.bridge/build.sh` and
`.gitea/workflows/bridge.yml` builds automatically on push:

```yaml
name: encrypted-bridge
on:
  push:
    branches: [main]
  workflow_dispatch:
jobs:
  build:
    runs-on: bridge
    timeout-minutes: 90
    steps:
      - name: Dispatch encrypted bridge build
        run: /opt/remixbridge/bridge-gitea-job.sh "$GITHUB_REPOSITORY" "$GITHUB_REF_NAME"
```

The dispatcher job submits the pushed ref through the encrypted bridge,
waits for the linux/macos/windows matrix build, fetches and verifies the
artifacts, deletes the temporary GitHub release, and publishes the decrypted
artifacts as a Gitea release (`bridge-<version>` tag with a
`bridge-artifacts-<version>.tar.gz` asset) on the source repository. Build
status and logs appear in the Gitea Actions tab; pushes must go through the
Gitea remote (direct filesystem pushes bypass the hooks and do not trigger).

## Important boundary

GitHub runners must process plaintext source and plaintext intermediate output while building. Encryption protects transfer, storage, and published artifacts; it does not make GitHub an invisible execution environment.
