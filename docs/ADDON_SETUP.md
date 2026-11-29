# Connect AI War to middleware

The examples pin AI War Core 1.0.11. Pair it with middleware v3.0.9 or later for faster ready-command pickup. Core 1.0.6 predates game-key authentication and the server-profile URL override. Do not disable middleware authentication to use the older build. [AI War – Core](https://reforger.armaplatform.com/workshop/68EB7BF2F5940DD9)

## Pin the Workshop build

For stock Conflict, leave the default `ARMA_SCENARIO_ID` unchanged and save this as `"$arma_private/workshop-mods.json"` using the paths from the dedicated-server setup guide.

```json
[
  {"modId": "68EB7BF2F5940DD9", "name": "AI War - Core", "version": "1.0.11"}
]
```

For the custom Everon scenario, set `ARMA_SCENARIO_ID={A485A1003778460A}Missions/AI_War_Everon.conf` in your private `arma.env` and use these pins. Workshop can resolve Core automatically, but pin both versions if you want to reproduce this exact setup. [AI War – Everon](https://reforger.armaplatform.com/workshop/B161D59D617A4AF5)

```json
[
  {"modId": "68EB7BF2F5940DD9", "name": "AI War - Core", "version": "1.0.11"},
  {"modId": "B161D59D617A4AF5", "name": "AI War - Everon", "version": "1.2.0"}
]
```

For Relay Rush, use its [separate scenario ID and pins](RELAY_RUSH.md#host-it). For Dynamic World, use [the supported stock Conflict scenario and authoring guide](DASHBOARD.md#author-a-dynamic-world-objective).

Generate a new configuration at a private path. Inspect it before replacing the live configuration.

```bash
python3 scripts/generate_config.py --env-file "$arma_private/arma.env" \
  --mods-file "$arma_private/workshop-mods.json" --output "$arma_private/config.review.json"
```

## Choose a scenario or attach the Workbench component

Core does not ship a standalone sample mission with `GM_GodModeComponent` attached. For a ready-to-run example of the component, use **AI War – Everon 1.2.0** with the pins above. It already attaches the component to its campaign GameMode. Stock Conflict also works with Core alone, but starts the bridge through Core's campaign hook instead of an attached component. Neither setup needs a Workbench edit.

For your own scenario, add Core as a project dependency and attach `GM_GodModeComponent` once to the scenario's GameMode entity. The defaults are enough for a bridge test. Leave **Enable LLM communication** (`m_bLLMEnabled`) on even if the listener uses no LLM. The checkbox enables the bridge. The update interval defaults to 30 seconds, the squad and vehicle caps to 30 and 20, and legacy anchor fields can stay blank. The Workbench **Server URL** (`m_sServerURL`) is a fallback. Set the deployed origin in the profile file below instead of repacking the scenario for each server.

## Configure the game bridge

Stop the game server and put these plain-text files in the **dedicated server's profile directory**, not in the addon or BI server config.

| File | Contents |
| --- | --- |
| `godmode_api_key.txt` | The game key your listener expects, `GODMODE_GAME_API_KEY` for the included middleware. Use 32–128 ASCII characters from `A–Z`, `a–z`, `0–9`, `_`, and `-`. Do not use the dashboard/admin key or a model-provider key. |
| `godmode_server_url.txt` | For a remote middleware, one HTTPS origin, for example `https://middleware.example.com`. Optional for same-host middleware. |

Use ASCII text with no BOM, quotes, spaces, or extra lines. The URL may include a port and one trailing slash, but no path, credentials, query, or fragment. Core appends the game route. The file overrides the URL on both the attached component and the stock Conflict hook. If the file is absent, the addon uses its scenario default, normally `http://127.0.0.1:8080`. An invalid override disables the bridge. The game addon reads a profile file, not an environment variable or a BI server config field. Plain HTTP is supported only for explicit loopback.

For a rented Arma server, use its panel file manager or SFTP if it exposes the directory Enfusion mounts as `$profile:`. With `-profile /path/to/server-data`, this is normally `/path/to/server-data/profile`. The server startup log identifies it as the filesystem named `profile`. If the panel does not expose it, ask your provider where to upload private files. Keep the game key readable only by the server account or authorized panel operators. The addon reads both files at startup, so restart the game server after editing them. [Bohemia server startup parameters](https://community.bistudio.com/wiki/Arma_Reforger:Startup_Parameters)

For remote self-hosting, keep the default VPS port private and have a TLS reverse proxy forward the game route to the middleware. Keep dashboard and admin routes private. The game connection is outbound HTTPS from Arma and does not require opening an additional game-server UDP port.

## Use your own listener

Both game bridges use the same game-facing contract as the included middleware. Receive `POST /api/game-master` with `Content-Type: application/json` and verify the `X-API-Key` header against the game key in the server profile. The body is an in-game situation report (SITREP) with fields such as `player_count`, `players`, `friendly_units`, `enemy_units`, and `mission_time_seconds`. The report can include scenario-specific fields. Core 1.0.11 may send `?pickup_id=...` on the same route, even when the listener does not support short polling.

Accept chunked HTTP request bodies. Enfusion can send `Transfer-Encoding: chunked` without a `Content-Length` header. Let your HTTP server decode the body before passing it to your JSON parser.

Return HTTP `200` with a JSON command batch. For a connection test, start with this exact no-op batch instead of an empty body or a model/chat completion object.

```json
{"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1}
```

On a private test server with weather/time controls, changing `time_override` to `9.25` sets the game clock to 09:15. Leave `command_pickup_v1` absent unless you support the optional ready route below. Without pickup, return finished commands on a subsequent full report. Reply promptly instead of keeping the game request open while a model thinks.

The included middleware and model-provider credentials are not required for the game to talk to an independent listener. The AI War dashboard is served by the included middleware and will not automatically receive reports addressed to a different listener.

## Spawn a vehicle from a loaded addon

On Core 1.0.13 or later, the stock Conflict bridge and the Workbench component resolve `spawn_vehicle` against the loaded game. No changes to `gm_config.json` are needed.

- `{GUID}relative/path.et` selects a vehicle from an addon mounted by the server, even if it has no entry in the current scenario's vehicle catalogs. Use its complete resource name from the Workbench Resource Browser. The optional `prefab:` prefix is equivalent.
- `Vehicle_Name` selects an exact, case-insensitive prefab filename stem or plain-text display name from an enabled entry in the loaded game or faction vehicle catalogs. Existing stock aliases still work. Use `catalog:Vehicle_Name` to skip an alias, and use the qualified prefab path if multiple resources share a name or the scenario has no matching catalog entry.

For a third-party listener, return the command in the normal game-facing batch. With the bundled middleware, submit the same batch to the selected game's `/api/dashboard/games/{game_id}/manual-command` endpoint with the dashboard/admin key. The built-in model still chooses from its stock vehicle list.

```json
{
  "commands": [{
    "command_type": "spawn_vehicle",
    "parameters": "{1234567890ABCDEF}Prefabs/Vehicles/Example Rover.et",
    "target_position": "4800,0,4200"
  }],
  "narrative_broadcast": "",
  "weather_command": "",
  "time_override": -1
}
```

Replace the example resource name and position with ones from your match. Core checks that the resource is loaded and has a vehicle root before instantiating it. Dynamically resolved vehicles use the existing vehicle cap and spawn without crew. Missing, ambiguous, or non-vehicle resources do not fall back to a vanilla vehicle. Check for `Applied vehicle prefab` in the dedicated server log. A middleware `queued` response does not prove the game spawned it. This command resolves vehicles only. For vehicles, units, squads, or objects exposed by the game, use the [Assets dashboard](DASHBOARD.md#place-an-asset-from-the-running-game) with a library-compatible Core and middleware. A library-compatible Core also handles this command on Relay Rush.

## Verify the connection

Start the listener in no-op mode (or use `LLM_PROVIDER=disabled` with the included middleware), then start the game server. Check its log for the expected Workshop versions and scenario, and check the listener for an authenticated `POST /api/game-master` returning HTTP `200`. A successful `GET /health` does not verify the addon connection. Before enabling model calls for players, join privately and verify that a returned command appears in-game.

### Faster pickup for ready commands

Core builds with command pickup v1 advertise a fresh per-bridge identifier as
`pickup_id` on their normal full reports. A compatible middleware confirms
`command_pickup_v1` in the full reply when the game has players and AI is
enabled. Core can then fetch finished commands from
`GET /api/game-master/ready?pickup_id=...` every three seconds, using the same
game API key. The short poll does not ingest a game report or trigger a model
call. It does not consume manual commands or start Side Operations.
If a remote proxy allowlists routes, pass through this `GET` to enable pickup.
No additional port is needed, and the admin routes stay private.

The full reply remains a fallback. A finished AI batch can be claimed only
once by either path. As before, a lost response is not replayed. Pickup IDs
are not credentials, and a replaced or stale connection cannot retrieve old
batches. Older Core and middleware versions continue to use the full-report
path without the short poll. This setting changes delivery timing, not model
latency, report cadence, or provider limits. For a joined playtest with a matched
Core build, check for `Delivered ... via poll (ready_wait_ms=...)` in the
middleware log and `Ready pickup received` followed by execution in the game log.
The measured wait is from middleware readiness to the claim, not model time.

By default, a game decision can use up to 90 seconds including retries. With a
longer configured provider call timeout, the game decision gets that duration
plus 30 seconds. If it still cannot finish, the director can give idle,
reported squads a local hold order without cancelling active orders or
inventing a story event. The next full report can start a new model decision.
The command log labels this `local_fallback` so it isn't mistaken for GLM output.

Repeat the startup and command checks on the server you deploy. Workshop publication, middleware liveness, and an actual player playtest are separate checks.
