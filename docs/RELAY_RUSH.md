# AI War – Relay Rush

Relay Rush is a standalone co-op addon on Bohemia's stock Everon terrain. It requires **AI War – Core**, not the **AI War – Everon** Conflict addon. Core runs the defenders locally, and a dedicated server can also connect to the existing middleware for the dashboard and optional Game Master decisions. [AI War – Relay Rush on Workshop](https://reforger.armaplatform.com/workshop/6D046F86C198E7AB)

## Play a run

1. Select **AI War – Relay Rush**, join the US faction, and open the Tasks map.
2. Tune every marked relay within 12 minutes. Keep enough conscious teammates on foot within 35 m of a relay and clear its defenders. Interrupted progress drains until the crew is back in the zone.
3. Move to the final uplink and hold it within the next eight minutes. Transmitting wins the run. A new run starts after a 45-second break.

Get into position early. AI War Core sends counterwaves once players approach an active site. Repeated runs can open in different sectors, and larger teams can split up and tune several relays at the same time.

| Deployed US players at phase start | Opening relays | Relay hold | Uplink hold |
| --- | ---: | ---: | ---: |
| 1–7 | 1 | 18 s | 30 s |
| 8–31 | 2 | 24 s | 40 s |
| 32–63 | 3 | 30 s | 50 s |
| 64–128 | 3 | 36 s | 60 s |

The relay layout is set at the start of each run. Crew requirements and wave limits use the phase's population tier. If players go down or leave, the current hold never needs more conscious players than are still deployed. Each site has at most one active AI group from Relay Rush at a time.

## Host it

Set `ARMA_SCENARIO_ID='{ECBA418FD712C053}Missions/AI_War_Relay_Rush.conf'` in your private server environment and set `ARMA_MAX_PLAYERS` to the desired slot count, up to 128. The local readiness candidate uses the pins below. Use the last qualified published Core until 1.0.15 is released.

```json
[
  {"modId": "68EB7BF2F5940DD9", "name": "AI War - Core", "version": "1.0.15"},
  {"modId": "6D046F86C198E7AB", "name": "AI War - Relay Rush", "version": "1.0.0"}
]
```

If you hosted the earlier Relay Rush preview bundled with AI War – Everon, replace its addon pin and scenario ID with the values above. The original Everon Conflict keeps its own scenario ID. See [dedicated-server setup](SERVER_SETUP.md) to generate the config. A 128-slot config is not a live-load benchmark. Qualify the chosen slot count on your hardware.

## Connect the middleware

Relay Rush works with the existing game bridge in middleware v3.0.7 or newer. Use the dedicated server's `godmode_api_key.txt` with `GODMODE_GAME_API_KEY`. Set `godmode_server_url.txt` only to override the same-host default `http://127.0.0.1:8080`. A remote middleware uses an HTTPS origin. Follow the [game bridge setup](ADDON_SETUP.md#configure-the-game-bridge) for file locations and format.

Start with `LLM_PROVIDER=disabled`. Verify that the dashboard receives a Relay Rush report and that an operator clock command takes effect. Then enable a provider if you want the Game Master to react to the run. Relay Rush reports its current phase, objective progress, and deployed play positions. It accepts weather and time changes and can authorize one additional reserve wave per phase at a nearby active relay. It ignores unrelated commands, including arbitrary spawns and changes to the objectives. The game server owns group placement, player-count scaling, timers, and victory.

Without a game key, or if middleware is unreachable, local rounds and counterwaves continue.

## Check pre-round readiness

With Core 1.0.15 and the paired middleware candidate, the keeper can add a small ambient standby set before a round, only while nobody is connected. Install the approved private keep-clear file on the Relay Rush middleware first. Without it, expect no keeper pickets. Check **Readiness** for the actual game echo. Pickets are not relay defenders, objectives, or wave receipts.

The keeper never seeds, restores, treats, tops up or late-scales Relay Rush while anyone is connected, including players still in the deploy menu. The ledger counts scenario forces but never refuses a wave or removes a picket to make room for one. Relay Rush 1.0.0 still owns its placement, hold and wave cadence, timers, victory and teardown. Its addon is unchanged. Qualify the unchanged round and wave sequence separately from standby placement. [Readiness settings and private files](OPERATIONS.md#configure-opening-readiness)
