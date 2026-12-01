# Arma Reforger AI War Godmode

AI War is an experimental game-master addon for fictional matches in Arma Reforger. A server-side script sends an in-game situation report to Python middleware. If you enable an LLM provider, the middleware can turn that report into game commands for things like weather, objectives, NPC groups, and vehicles. Game scripts still handle local behavior, and server operators remain in control of deployment and configuration.

This repository supplies the self-hostable FastAPI middleware, dashboard, and dedicated-server configuration tooling. The game addons are distributed separately through Bohemia's Workshop. Starting the middleware does not install or run the game. [AI War – Core](https://reforger.armaplatform.com/workshop/68EB7BF2F5940DD9) · [AI War – Everon](https://reforger.armaplatform.com/workshop/B161D59D617A4AF5) · [AI War – Relay Rush](https://reforger.armaplatform.com/workshop/6D046F86C198E7AB) · [AI War – Dynamic World](https://reforger.armaplatform.com/workshop/144133450A9678A7)

[See the dashboard walkthrough, mobile controls, and animated objective demo](docs/DASHBOARD.md).

## Opening readiness preview

![Everon Readiness showing the Full policy and confirmed opening posts](docs/media/ready-everon.png)

The Readiness pane shows the policy the game actually applied, the guards it reports fit for duty, and the AI budget. These dashboard previews use staffing totals from empty PvE qualification runs. They do not show an active public match or confirm player-cleared behavior.

[Everon post and budget detail](docs/media/ready-detail.png) · [Relay Rush standby](docs/media/ready-relay.png) · [Arland opening](docs/media/ready-arland.png) · [Mobile Readiness](docs/media/ready-mobile.png) · [Media credits](docs/media/ATTRIBUTION.md)

## Start the middleware on a Linux VPS

You need Bash, curl, and a local [Docker Engine](https://docs.docker.com/engine/install/) (28 or newer for loopback publishing) with a [Compose v2 plugin](https://docs.docker.com/compose/install/linux/) that supports `up --wait-timeout`. Connect to Docker over a local Unix socket with an account already authorized to use it. Docker daemon access is privileged.

Run this from a directory you control. The bootstrap comes from the latest published GitHub Release and verifies that release's exact VPS bundle before starting the middleware. It leaves any existing `./Arma-AI-War-Godmode` directory untouched.

```bash
( installer=$(mktemp) && trap 'rm -f -- "$installer"' EXIT && curl -q --proto '=https' --proto-redir '=https' -fsSL -o "$installer" https://github.com/pboachie/Arma-AI-War-Godmode/releases/latest/download/install-linux-vps.sh && bash "$installer" )
```

You can also download a specific release bootstrap instead of using `latest`. For older releases without a bootstrap, including v3.0.1, verify and extract the VPS archive directly. [Release packages and verification](docs/RELEASES.md)

For a pinned **source** install, use Git and set `reviewed_commit` to the full SHA of a commit you trust. This path does not use the tested release bundle.

```bash
( installer=$(mktemp) && trap 'rm -f -- "$installer"' EXIT && curl -q --proto '=https' --proto-redir '=https' -fsSL -o "$installer" "https://raw.githubusercontent.com/pboachie/Arma-AI-War-Godmode/$reviewed_commit/scripts/bootstrap-vps.sh" && bash "$installer" --ref "$reviewed_commit" )
```

From an existing reviewed checkout, run `bash scripts/install-vps.sh` at the repo root. If the bootstrap clones successfully but Docker fails, fix the Docker error and use that same command inside the checkout. The repo pins the middleware base image and hashes its Python dependencies.

The canonical deployment uses the root `compose.yml`. Keep running Compose commands from the repo root with the same environment file:

```bash
docker compose --env-file middleware/.env ps
curl -fsS http://127.0.0.1:8080/health
```

The installer creates `middleware/.env` with two distinct keys and mode `0600` on a fresh install. It does not install host packages or change the firewall. Keep one deployment checkout per Docker host and rerun the installer from that checkout for updates. The default install binds the middleware and dashboard to `127.0.0.1:8080`, publishes no game ports or RCON, and starts without LLM calls or raw replay recording. `GET /health` is unauthenticated liveness only. Detailed health is available to the admin API at `GET /api/health`.

## Open the dashboard

From your workstation, replace `your-user@your-vps` with your SSH login and leave the tunnel running:

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18080:127.0.0.1:8080 your-user@your-vps
```

Open `http://127.0.0.1:18080/dashboard` on that workstation. The dashboard's protected API calls use `X-API-Key` with the admin key (`GODMODE_API_KEY`). Retrieve that value from `middleware/.env` on the VPS in a private editor and enter it in the dashboard on a trusted workstation. Do not put it in a URL, shell command, addon, or support message.

Pick a server in **Fleet** to see its reports, tactical map, AI decisions, chat, and controls in one unlocked dashboard. Use **Tracks** to inspect reported players and vehicles, including seats and movement trails when available. Shift-drag to select an area, drag a commandable squad to prepare a Move order, or right-click to preview Move, Hold, or Patrol for multiple squads. Confirm from the map before any order is queued.

Use **Author** on the same page to place and manage Dynamic World hold zones or hidden discoveries. Live placement needs a compatible match. Map orders and authoring do not require a model. Bookmarks under `/dashboard/field-intelligence` open the same dashboard and preserve the selected game.

Pair Core 1.0.15 with the opening-readiness middleware release and open **Readiness** for the selected game. Check the reported draw, post staffing and AI budget, and tell a saved mode or proposed plan from what the game confirms. The keeper and planner work with the model disabled. [Readiness walkthrough](docs/DASHBOARD.md#check-that-a-server-is-ready-for-players)

When managing multiple isolated Arma servers, configure `GODMODE_GAMES_FILE` (or `GODMODE_GAMES_JSON`) on the
hub middleware to switch servers, inspect fleet health, view Everon satellite or Arland relief maps, and issue per-game broadcast, weather, and time controls. Other terrains can use a metric grid. [Dashboard walkthrough](docs/DASHBOARD.md) · [Fleet configuration](docs/OPERATIONS.md#multi-server-fleet-mode)

## Play a match with the addon

1. Install the Arma Reforger dedicated server separately using SteamCMD. Generate a private server config and verify the vanilla server before adding the mod. [Dedicated-server setup](docs/SERVER_SETUP.md)
2. Choose stock Conflict, the Everon 1.2.0 scenario, or Relay Rush 1.0.0. Pin Core 1.0.15 for opening readiness and verify the startup report before arming the keeper. Set the game key and middleware URL in the dedicated server profile. [Exact pins and bridge setup](docs/ADDON_SETUP.md) · [Relay Rush rules and hosting](docs/RELAY_RUSH.md)
3. Once you are ready for model calls, set `LLM_PROVIDER` and the matching provider credential in `middleware/.env`, then recreate the middleware container. This may send in-game state to your configured provider and incur charges. [Provider setup and verification](docs/SERVER_SETUP.md#enable-a-provider)

For updates, backups, rollback, or troubleshooting, see the [operator runbook](docs/OPERATIONS.md). For credential boundaries and private vulnerability reporting, see [Security](SECURITY.md). For tests and dependency maintenance, see the [development guide](docs/DEVELOPMENT.md).

Original repository code is released under the [MIT License](LICENSE). Bohemia Interactive's game, binaries, and assets are not included in that license.
