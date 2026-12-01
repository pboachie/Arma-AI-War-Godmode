# Releases

On every push to upstream `main`, including a merged PR, GitHub Actions tests that exact commit, builds the release downloads, and installs the VPS bundle on a disposable Linux runner. Failed checks stop publishing. A successful run creates a `v3.0.N` tag at the tested commit, attaches the verified downloads to a draft release, and then publishes it with GitHub-generated release notes. `N` is the release workflow's run number, so gaps are normal. [GitHub Releases](https://github.com/pboachie/Arma-AI-War-Godmode/releases)

| Download | What it contains |
| --- | --- |
| `Arma-AI-War-Godmode-<tag>-linux-vps.tar.gz` | Middleware, Docker Compose configuration, and the installer. It builds the middleware image on your VPS. |
| `install-linux-vps.sh` | Release-pinned bootstrap that verifies the VPS bundle before running it. |
| `SHA256SUMS` | SHA-256 checksums of the VPS bundle and bootstrap. The bundle contains `RELEASE.json` with its exact source commit. |

Download the VPS bundle and `SHA256SUMS` from the same release. If you also download the bootstrap, save it in the same directory. On Linux, verify your downloads before extracting or running them.

```bash
sha256sum --check --strict --ignore-missing SHA256SUMS
```

On Windows, use `Get-FileHash -Algorithm SHA256` and compare the result with the file's entry in `SHA256SUMS`.

Use the published bootstrap or extract the VPS archive and run `bash scripts/install-vps.sh` from it. Use the archive directly for older releases without a bootstrap. Neither release path needs Git. The moving `main` source tree is for development. [VPS prerequisites](../README.md#start-the-middleware-on-a-linux-vps)

New releases contain no Workbench source or Workshop addon. Older release assets and Git history are unchanged. [Install the Workshop addon](ADDON_SETUP.md)

## Unreleased middleware v3.1.0 and Core 1.0.15

The planned pair adds model-disabled opening readiness, a scenario-aware census and planner, keeper staffing and loss evidence, and a shared AI budget. The **Readiness** dashboard separates the saved mode, game echo, and post reports. The **Director** pill distinguishes its setting from a live runtime. Everon supply rules still work without a model when the game offers an eligible route.

The release scope is middleware and Core only. Everon 1.2.0, Relay Rush 1.0.0 and Dynamic World 1.1.1 stay unchanged. Private site files, game profiles, runtime state and the qualification fixture are not release inputs. The current release workflow still generates `v3.0.N` tags. This entry records the intended next tag, not a published release or a workflow change.

Before promotion, qualify the exact paired artifacts, mixed versions and rollback locally. Record browser checks, dedicated-server qualification and real-client checks separately. The Arland E first-contact distance and planner wall-clock limits are still open. Nothing in this entry attests to a tag, Workshop upload, deployment or live match result. [Comparison limits](OPENING_PROTOCOL.md#comparison-and-evidence) · [Local qualification](DEVELOPMENT.md#qualify-opening-readiness-locally)

## Stage one coordinated release

Create a feature integration branch from current `main` and target the work's PRs there. Run checks on the combined branch, then open one PR from the feature branch to `main`. The individual feature merges don't publish a release. The one merge to `main` triggers the public middleware package.

When the feature also changes Core, qualify its private pack with the exact middleware candidate before promoting the bundle. Publish the verified Core pack to its existing Workshop listing as part of the same release window. GitHub Actions publishes middleware only and does not upload the Workshop pack.

## Retry a failed release

Rerun the failed workflow on GitHub to reuse the same version and commit. If an upload failed, the release may have a tag or a draft but is not published until GitHub confirms all asset digests. A rerun can finish that draft. It does not move an existing tag or overwrite a published release. If the stored workflow artifact expired, rerun all jobs so the packages are rebuilt and tested. If a tag points to a different commit, investigate the conflict and leave the existing tag in place.

## Fork and credential boundaries

PRs, including PRs from forks, run read-only checks. They do not get a release job or feed artifacts into one. A fork can run its own checks, but the official publishing job is restricted to a `main` push in the upstream repository by its GitHub repository ID. The publisher uses only same-run artifacts from the successful checks, does not check out code or execute downloaded files, and gets the built-in `GITHUB_TOKEN` with `contents: write` only in the publishing job. Neither workflow references configured Actions secrets or repository variables.

Keep credentials out of source, `.env.example` files, and Actions variables. Actions variables are not a secret store. Review workflow and packaging changes before merging them to `main`, since `main` is the publishing trust boundary. Do not enable settings that send write tokens or secrets to untrusted fork PRs. The release packages come from an explicit allowlist in the tested Git commit, so a runner's environment files, credentials, logs, and generated game state are not packaged.
