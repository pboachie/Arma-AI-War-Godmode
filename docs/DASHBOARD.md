# AI War dashboard field guide

Start with the [Linux middleware installer](../README.md#start-the-middleware-on-a-linux-vps). Add the appropriate [Workshop packages and bridge profile files](ADDON_SETUP.md) to your separately installed game server. Begin with the model disabled so the game-to-middleware link is easy to check.

## Observe your game

1. Open the dashboard over an [SSH tunnel](../README.md#open-the-dashboard). Enter the middleware's **admin** key. The game uses a separate key from its profile. Neither goes in the URL.
2. Select a game in **Fleet** and check that its latest report is fresh. Its map, Sitrep, AI Ops, Author, and controls all stay in the same unlocked dashboard. **AI Ops** separates planned decisions from what the game reports it executed.
3. Open **Tracks** for the roster and use the map's **Filters** to search or show mounted players. Select a track to see reported vehicle and seat details and the player's movement trail. The cyan **Player heading** cone shows reported facing. It is not field of view, and there is no cone when heading is missing. **Focus players** can reveal players hidden by those filters. Players without reported coordinates are counted as unlocated, not drawn at a guessed position.

When the game reports stock AI observations, dashed markers show those units on the current match only. They can be inspected but don't accept commands or enter the Game Master's model context.

Everon Conflict and Relay Rush both run on Everon. Switching between them keeps the terrain and changes the tracks, objective feed, and write target. Arland uses color relief drawn from the stock engine terrain. Choose **Reduced color** under **Filters** for the original Arland relief or muted Everon satellite. Other terrains can use a correctly sized metric grid. Keep the admin dashboard private even if the game is public.

## Run a fleet from one dashboard

Use the same middleware release for all instances, but give each game its own middleware process, game and admin keys, private HTTP endpoint, and state directory. Set unique UDP game ports in the dedicated server configs. Each game's profile must point to the middleware associated with that game.

For same-host native services, your private middleware endpoints can be loopback ports like 8080, 8081, and 8082. If the hub and peers run in different Docker containers, the hub's loopback is not the peers'. Use a shared, private Docker network and stable peer hostnames. Configure the hubs and peer credentials server-side with [the fleet registry example](../middleware/games.example.json) and [operator runbook](OPERATIONS.md#multi-server-fleet-mode).

On a phone, choose a server from the compact selector and use the bottom navigation to switch between **Map**, **Fleet**, **Sitrep**, **AI Ops**, **Author**, **Director**, and **Controls**. Controls also contains chat. Author keeps the map visible for placement. Old Field Intelligence links open the same dashboard on the bookmarked game.

## Place an asset from the running game

Open **Assets** for the selected server. Core reads the live scenario and faction catalogs plus the mounted Game Master prefab registries. Search by asset name, faction, or prefab, or filter to vehicles, units, squads, and objects and compositions. You do not need to open the addon's source or copy a GUID for a registered asset.

Drag a result onto the matching tactical map, or select it and tap a point. Review the east and north coordinates and heading, then choose **Place in game**. An uncalibrated terrain can still accept its own in-game coordinates. Dropping or choosing a point only previews the placement. **Placed** in Recent placements means the dedicated server confirmed the spawn. If confirmation is lost, check the server log before retrying.

The admin placement channel also works on Relay Rush. Relay Rush also accepts the existing spawn_vehicle command from an authenticated listener. It places the vehicle uncrewed using Core's existing vehicle resolver and limit. The **GameMode components** filter shows the scenario's attached scripted components. They are not world entities and cannot be dropped on a map. Enable or configure components through the scenario in Workbench. Prefabs a loaded addon does not register in a scenario catalog or Game Master registry cannot be listed automatically.

Asset requests require the dashboard key. Core negotiates the library with compatible middleware through the optional placeables_v1 query capability and uses a separate, game-authenticated channel for indexing and placement receipts. Older middleware and listeners that do not return the capability continue using the original command flow.

## Run an action from chat

In **Chat**, check the selected game. **Ask** explains the match without changing it. **Run in game** queues a supported action for the current match.

- **Start the chaos** opens one authored hold on a compatible Dynamic World match. Without that support, it queues an in-game announcement and storm weather if the game allows it.
- **Set weather to Rainy**, **Set time to 21:30**, and **Broadcast: Rally at the next objective** work without a model. A configured model can interpret other requests as one supported action, including waypoints for eligible reported squads.

Watch **Author** for an objective acknowledgement and the map for waypoint receipts. Queued does not mean the game has applied the action. **Director** still controls its own Off, Observe, Assist, and Auto modes, budgets, and group reservations. [Match Director protocol](DIRECTOR_PROTOCOL.md)

## Author a Dynamic World objective

Run **AI War – Core 1.0.11** with **AI War – Dynamic World 1.0.1** and a middleware release with authoring support. Dynamic World extends supported **stock Conflict** matches. It does not convert the separate AI War Everon Conflict or Relay Rush scenarios. On a new Arland server use the stock mission ID <code>{C41618FD18E9D714}Missions/23_Campaign_Arland.conf</code>. For stock Everon use <code>{ECC61978EDCC2B5A}Missions/23_Campaign.conf</code>. [Dynamic World on Workshop](https://reforger.armaplatform.com/workshop/144133450A9678A7)

Pin both mods in your private Workshop mods file.

```json
[
  {"modId": "68EB7BF2F5940DD9", "name": "AI War - Core", "version": "1.0.11"},
  {"modId": "144133450A9678A7", "name": "AI War - Dynamic World", "version": "1.0.1"}
]
```


1. Open **Author** in the dashboard and confirm the server and terrain. Click or tap a point on the calibrated map and choose **Hold zone** with the desired faction, radius, and duration. For a private discovery, turn on **Show private secret drafts** first.
2. Write the title and briefing or start with a local template suggestion. **Save** keeps a draft on this middleware. **Stage** targets the next matching game. **Activate** queues it for the confirmed live session.
3. Wait for the game acknowledgement. **Queued** does not mean a task exists. **Active** is a game-reported hold zone, and **Armed · hidden** is a hidden discovery. Rejected placements show a reason such as invalid ground or an unsupported session. Leaving **Author** hides the private layer.

![Demo flow on Arland, from a selected hold-zone pin to a staged draft, a queued delivery, and a game-reported active objective](media/author-arland.gif)

The animation uses the earlier layout and simulated game reports. The game decides whether placement succeeds. A server that does not report Dynamic World cannot activate a draft.

## Give a reported group a waypoint

1. Click a marker to inspect it. **Ctrl/Cmd-click** toggles markers in the selection, and **Shift-drag** adds everything inside a box. Use **Select area** on touch screens or **Select visible** for all tracks that pass the filters. Players, vehicles, and sites are inspectable but can't take squad orders.
2. Drag a commandable group to stage **Move**, or right-click a map point to preview **Move**, **Hold**, or **Patrol**. **Set destination** opens the same controls without a mouse. You can tap the map, use its center, or type metric coordinates. With the map focused, **Shift+F10** opens the menu and **Esc** dismisses the current action.
3. Review the game, eligible groups, and destination. **Confirm order** queues the reviewed batch for that live match only. A batch is limited to 12 available groups, and no orders are written by a preview or drag alone.

The receipt distinguishes an accepted queue entry from **Sent to game**. The middleware sends up to four orders per game report and expires pending orders if reports go stale or the match changes. Dispatch does not verify that a squad moved or arrived. Use the next game report and in-match behavior to check that.

## Check a missing update

- **Dashboard loads but reports never arrive.** Check the selected game, both version pins, the game's profile URL, and its game key. Start with the private health and bridge checks in the [operator runbook](OPERATIONS.md#check-the-current-deployment).
- **Map stays on Everon.** Everon Conflict and Relay Rush share its terrain. Look at the scenario label and selected-server counts to confirm the switch.
- **Map or commands are stale.** Wait for the next authenticated report. Verify the middleware version from the deployment's `RELEASE.json`, not the server API's legacy interface version.
- **Author is open but Activate is unavailable.** Check that Dynamic World is loaded on a supported stock scenario and that the current live terrain matches the selected map.

[Media and basemap credits](media/ATTRIBUTION.md).
