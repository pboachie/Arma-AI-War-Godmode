# Development checks

From the repository root with Python 3.12 and Bash on Linux:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --require-hashes --only-binary=:all: -r middleware/requirements.txt -r tests/requirements.txt
python -m pip check
export LLM_PROVIDER=disabled PYTHONDONTWRITEBYTECODE=1
python -m unittest discover -s tests
python -m pytest -q -p no:cacheprovider \
  middleware/test_runtime_security.py middleware/test_side_operations.py \
  middleware/test_multi_game_dashboard.py middleware/test_dynamic_world.py \
  middleware/test_intel_orders.py middleware/test_placeables.py \
  middleware/test_match_director.py middleware/test_match_director_qualification.py \
  middleware/test_opening_wire.py middleware/test_opening_census.py middleware/test_terrain_atlas.py \
  middleware/test_opening_planner.py middleware/test_opening_learner.py middleware/test_opening_exchange.py \
  middleware/test_opening_profiles.py middleware/test_starter_keeper.py middleware/test_map_knowledge.py \
  middleware/test_fleet_status.py middleware/test_opening_integration.py
node --test tests/test_*.cjs
for script in scripts/bootstrap-release.sh scripts/bootstrap-vps.sh scripts/install-vps.sh middleware/start.sh scripts/stop.sh; do bash -n "$script"; done
```

These checks use synthetic game data and no model credentials. The middleware health check only tests liveness. Before making claims about in-game integration, verify an authenticated report and a visible game response from the intended Workshop addon and game build. [Addon setup](ADDON_SETUP.md)

With Node 24 and a local Chromium, Chrome, or Edge, run `node tests/e2e_dashboard_browser.cjs` from the repo root. It starts two isolated middleware fixtures and verifies one unlock, legacy bookmarks, fleet switching, map gestures, heading updates, batch order dispatch, Author and Director, and chat actions on desktop and phone-sized layouts. Use `--readiness-only` for the Assets and Readiness flow, including phone navigation, or `--assets-only` for the Assets flow. The fixture does not prove that an in-game squad reached its destination.

The side-operation tests exercise the existing authenticated report endpoint. The optional v1 start is returned once, on a report matching the original Core session and revision. Polling for legacy commands cannot consume it. Only Core reports outcomes. An acknowledgement timeout affects retry policy without creating an outcome.

The same tests cover the deterministic rules fallback. With the model disabled, failing, slow or silent, the rules choose from the same Core offers and the start leaves through the same one-shot path. A rules start can leave on the reply to the report that made it eligible, including the reply used while the model is disabled. A healthy model still chooses first. The cases built on a `rules=False` loop pin the model-only behavior that `GODMODE_SIDE_OPERATION_RULES=off` restores.

For recovery testing, stop the private middleware long enough to trigger the retry cooldown, then start it again. Verify that reporting resumes without restarting the game server.

## Qualify opening readiness locally

1. Run the model-disabled middleware tests above, including the real HTTP handler tests with `tests/fake_core.py`. Run `tests/test_opening_dashboard.cjs` for the pane logic and the separate browser fixture for actual dashboard interaction. These checks use synthetic reports. They do not validate Enforce parsing or real game behavior.
2. Use `tests/test_evaluate_opening_policy.py` for the offline evaluator and `python scripts/evaluate_opening_policy.py --help` for its inputs. Use fixed seeds or sanitized exported learning data. Check the reported warnings, and separate wall time, CPU time and replay from engine performance. See the [comparison limits](OPENING_PROTOCOL.md#comparison-and-evidence).
3. For engine qualification, use the WP-Q1 Mode S harness `tests/verify_local_opening.py` once available in the assembled candidate. It is a local-only harness, not a CI test. On Windows use matching dedicated server and Workbench builds, the exact Core candidate and unchanged Everon 1.2.0, Relay Rush 1.0.0 and Dynamic World 1.1.1 packs. The private `AIWarReadyFixture` addon is mounted separately to drive synthetic presence and loss events. Do not add it to the candidate pack or ship it. Use disposable profiles, loopback middleware, `LLM_PROVIDER=disabled`, and `-backendDisableStorage`. Run one dedicated server at a time with its port free. Record exact build and pack hashes, which addons were mounted, report and reply sizes, game acknowledgements, and actual keeper state.
4. Check mixed-version replies, census and probes, populated report shedding and tick cost, post loss and restoration, tombstones, ledger and rollout behavior on each scenario. Include a reachable old middleware, a middleware outage, restart with saved mode, and game-profile kill switch as distinct cases. A compile or fixture pass does not establish those results. Record real-client checks separately. Final player-instigator and disconnect confirmation, and wire rendering and collision if removal is proposed, need the owner's authorized real client. Mode C can contact the Bohemia backend. Do not run it as part of Mode S or treat a synthetic result as a client pass.

Keep engine logs, profiles, fixture data and private geometry outside the repository. Share only redacted evidence. [Game-side and middleware scopes](OPENING_PROTOCOL.md#game-wire-contract)

## Qualify Everon side operations

Keep the Workbench projects out of the public repository. On Windows with matching Reforger retail, dedicated server, Workbench, and the middleware test dependencies, run `tests/verify_local_side_operations.py` with `--pilot <private-evidence-directory>` and either `--source <split-project-parent>` to pack both projects or `--addons <packed-addon-parent>` to verify existing packs. The harness loads each case into its own loopback-only profile, verifies the actual package mounts and a legacy command round-trip, and records non-player telemetry, the middleware's side-operation decision status, and package hashes. Its default mode disables the model and the rules fallback, so nothing can start a side operation. Use `--case everon --manual-client --rules` to hold a match for a player while the product's rules start operations with the model disabled. Use `--case everon --manual-client --fixture-model` instead for deterministic model responses. That mode turns the rules off so every start comes from the fixture. The script prints a matching client launch command and the local join address after the server is ready.

If the retail server browser cannot look up the loopback address, add `--lan-address <this-computer-private-IP>` to that manual Everon test. It registers the game on that specific interface, keeps it unlisted with a temporary match password, and leaves the middleware on loopback.

Before using a new build on a player server, check a private match with the exact candidate packs:

1. Stock Conflict must still play normally and report no side-operation routes. Everon should advertise its authored routes but should not receive a start while no eligible player is in game.
2. Join Everon and spawn on the supported faction. Confirm a native task and pickup marker are visible to that faction. Confirm the other faction does not receive the task.
3. Pick up and deliver the operation cargo in the game. Verify that only this cargo advances the task, the pickup marker moves to the delivery site, and playthrough reports the completed operation under the original ID. A defense follow-up must use the same route and reference the reported success. An ignored or failed run must not start that defense.
4. Interrupt the private middleware after task acceptance. Players should still be able to finish, and the authoritative terminal result should reach middleware after reconnect without opening a duplicate task. Retain game and middleware evidence without credentials or player identifiers.

Run checks 1 to 4 once with `--rules`, the model disabled and no fixture. The middleware log should show `proposed by rules` for each start, and the dedicated-server log should show Core accepting it on that report exchange. The first supply run should start within about a minute of spawning.

Mark compile, boot, client join, cargo delivery, rules decisions and model decisions separately. An authenticated report or deterministic provider stub does not prove a live model-driven round, and a rules start does not prove a model decision. Always keep the game and clients on matching packs, including when testing private packs instead of Workshop builds.

## Preview release packages locally

The packager uses only allowlisted files from a committed revision. It does not read local settings, upload artifacts, or create a tag. Use a new output directory for each run. The command below packages `HEAD`, not staged candidate patches or working-tree changes.

```bash
python scripts/package_release.py --commit "$(git rev-parse HEAD)" --tag v0.0.0 --output dist/release-smoke
(cd dist/release-smoke && sha256sum --check --strict SHA256SUMS)
```

The hosted GitHub Actions workflow is configured to install the tested VPS archive on a disposable runner. A local package or shell check does not establish that the hosted job passed. See the [release guide](RELEASES.md) for publishing, reruns, and fork permissions.

Run `middleware/test_multi_game_dashboard.py` for the derived package inventory and shell assembly checks. When adding a runtime file, register the static imports, `scripts/package_release.py` allowlist, Dockerfile copy and exact `middleware/.dockerignore` allow entry. Keep `terrain_atlas.ATLAS_FILES` import-safe and ship each atlas with its matching NOTICE. Register dashboard fragments and scripts in the literal tuples in `middleware/server.py` and keep the Readiness bundle order and CSP nonce checks. Add startup variables to Compose, `middleware/.env.example` and the test fixture's environment scrub. Add tests to the explicit list in `.github/workflows/checks.yml`. The offline policy evaluator ships in the VPS archive, not the runtime image. Private input files, profile files and `opening_state/` are not package inputs.

## Update the middleware image inputs

Review upstream release notes before updating `middleware/requirements.in` or the Python image digest in `middleware/Dockerfile`. Use a trusted installation of `uv` to regenerate the Python lock:

```bash
uv pip compile --universal --python-version 3.12 --generate-hashes --only-binary :all: \
  --no-annotate --no-header --output-file middleware/requirements.txt middleware/requirements.in
```

Use `--upgrade-package PACKAGE` to intentionally update an already locked dependency. Review the lock diff, test from a clean environment, and rebuild the middleware image. The VPS installer does not start the game.

Regenerate the test lock separately so it cannot override the runtime dependency lock.

```bash
uv pip compile --universal --python-version 3.12 --generate-hashes --only-binary :all: \
  --constraint middleware/requirements.txt --no-annotate --no-header \
  --output-file tests/requirements.txt tests/requirements.in
```
