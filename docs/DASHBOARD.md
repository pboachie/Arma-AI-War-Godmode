# AI War dashboard field guide

Start with the [Linux middleware installer](../README.md#start-the-middleware-on-a-linux-vps). Add the appropriate [Workshop packages and bridge profile files](ADDON_SETUP.md) to your separately installed game server. Begin with the model disabled so the game-to-middleware link is easy to check.

## Observe your game

1. Open the dashboard over an [SSH tunnel](../README.md#open-the-dashboard). Enter the middleware's **admin** key. The game uses a separate key from its profile. Neither goes in the URL.
2. Select a game in **Fleet** and check that its latest game report is fresh. Choose **Map** to inspect player, AI, vehicle, and objective locations. **AI Ops** separates planned decisions from what the game reports it executed.
3. Open **Field intelligence** for that selected game and unlock it with the same hub key. Use **Tracks** to search the roster, filter mounted players, and inspect a reported vehicle, seat, or movement trail. Missing values mean the running game did not report them. The dashboard does not infer names or vehicle occupancy.

![Mounted-player and AI tracks in the Everon Field Intelligence view](media/field-intelligence-everon.jpg)

Everon Conflict and Relay Rush both run on Everon. Switching between them keeps the same terrain and changes the tracks, objective feed, and write target. Switching to Arland shows relief sampled from the stock engine terrain. For other terrains, an operator can configure a correctly sized metric grid. Keep the admin dashboard private even if the game is public.

## Run a fleet from one dashboard

Use the same middleware release for all instances, but give each game its own middleware process, game and admin keys, private HTTP endpoint, and state directory. Set unique UDP game ports in the dedicated server configs. Each game's profile must point to the middleware associated with that game.

For same-host native services, your private middleware endpoints can be loopback ports like 8080, 8081, and 8082. If the hub and peers run in different Docker containers, the hub's loopback is not the peers'. Use a shared, private Docker network and stable peer hostnames. Configure the hubs and peer credentials server-side with [the fleet registry example](../middleware/games.example.json) and [operator runbook](OPERATIONS.md#multi-server-fleet-mode).

On a phone, choose your server from the compact selector and use the bottom navigation to switch between **Map**, **Fleet**, **Sitrep**, **AI Ops**, and **Controls**. Expand the map filters only when you need them.

<img src="media/fleet-mobile.jpg" alt="Mobile tactical dashboard with a server selector, Everon map, and bottom navigation" width="380">

## Author a Dynamic World objective

Run **AI War – Core 1.0.11** with **AI War – Dynamic World 1.0.1** and a middleware release with Field Intelligence. Dynamic World extends supported **stock Conflict** matches. It does not convert the separate AI War Everon Conflict or Relay Rush scenarios. On a new Arland server use the stock mission ID <code>{C41618FD18E9D714}Missions/23_Campaign_Arland.conf</code>. For stock Everon use <code>{ECC61978EDCC2B5A}Missions/23_Campaign.conf</code>. [Dynamic World on Workshop](https://reforger.armaplatform.com/workshop/144133450A9678A7)

Pin both mods in your private Workshop mods file.

```json
[
  {"modId": "68EB7BF2F5940DD9", "name": "AI War - Core", "version": "1.0.11"},
  {"modId": "144133450A9678A7", "name": "AI War - Dynamic World", "version": "1.0.1"}
]
```


1. Open **Field intelligence**, confirm the server and terrain shown, then choose **Author**. Click a point on the calibrated map and choose **Hold zone** with the desired faction, radius, and duration. For a private discovery, turn on **Show private secret drafts** first.
2. Write the title and briefing or start with a local template suggestion. **Save** keeps a draft on this middleware. **Stage** targets the next matching game. **Activate** queues it for the confirmed live session.
3. Wait for the game acknowledgement. **Queued** does not mean a task exists. **Active** is a game-reported hold zone, and **Armed · hidden** is a hidden discovery. Rejected placements show a reason such as invalid ground or an unsupported session. Leaving **Author** hides the private layer.

![Demo flow on Arland, from a selected hold-zone pin to a staged draft, a queued delivery, and a game-reported active objective](media/author-arland.gif)

The animation uses simulated game reports so it can be reproduced without a live match or model credentials. The game decides whether placement succeeds. A server that does not report Dynamic World cannot activate a draft.

## Give a reported group a waypoint

In **Tracks**, select a currently reported Core-managed infantry group, choose **Move**, **Hold**, or **Patrol**, then click a map destination and review before sending. The dashboard won't offer map orders for vehicles or for a different match than the reported one. **Sent to game** is a dispatch receipt, not proof the squad reached the point. Use the next reports and game results to verify execution.

## Check a missing update

- **Dashboard loads but reports never arrive.** Check the selected game, both version pins, the game's profile URL, and its game key. Start with the private health and bridge checks in the [operator runbook](OPERATIONS.md#check-the-current-deployment).
- **Map stays on Everon.** Everon Conflict and Relay Rush share its terrain. Look at the scenario label and selected-server counts to confirm the switch.
- **Map or commands are stale.** Wait for the next authenticated report. Verify the middleware version from the deployment's `RELEASE.json`, not the server API's legacy interface version.
- **Author is open but Activate is unavailable.** Check that Dynamic World is loaded on a supported stock scenario and that the current live terrain matches the selected map.

The screenshots show isolated demo data, not a public server's players or configuration. [Media and basemap credits](media/ATTRIBUTION.md).
