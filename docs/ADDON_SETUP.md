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

## Configure the game bridge

Stop the game server and put these plain-text files in the **dedicated server's profile directory**, not in the addon or BI server config.

| File | Contents |
| --- | --- |
| `godmode_api_key.txt` | The middleware's game key, `GODMODE_GAME_API_KEY`. Do not use the dashboard/admin key or a model-provider key. |
| `godmode_server_url.txt` | For a remote middleware, one HTTPS origin, for example `https://middleware.example.com`. Optional for same-host middleware. |

Use ASCII text with no BOM, quotes, spaces, or extra lines. The URL may include a port and one trailing slash, but no path, credentials, query, or fragment. If the URL file is absent, the addon uses its scenario default, normally `http://127.0.0.1:8080`. An invalid override disables the bridge. Plain HTTP is supported only for explicit loopback.

For a rented Arma server, use its panel file manager or SFTP if it exposes the directory Enfusion mounts as `$profile:`. With `-profile /path/to/server-data`, this is normally `/path/to/server-data/profile`. The server startup log identifies it as the filesystem named `profile`. If the panel does not expose it, ask your provider where to upload private files. Keep the game key readable only by the server account or authorized panel operators. The addon reads both files at startup, so restart the game server after editing them. [Bohemia server startup parameters](https://community.bistudio.com/wiki/Arma_Reforger:Startup_Parameters)

For remote self-hosting, keep the default VPS port private and have a TLS reverse proxy forward the game route to the middleware. Keep dashboard and admin routes private. The game connection is outbound HTTPS from Arma and does not require opening an additional game-server UDP port.

## Verify the connection

Start the middleware with LLM calls disabled, then start the game server. Check its log for the expected Workshop versions and scenario, and check the middleware for an authenticated `POST /api/game-master` returning HTTP `200`. A successful `GET /health` does not verify the addon connection. Before enabling model calls for players, join privately and verify that a returned command appears in-game.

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
