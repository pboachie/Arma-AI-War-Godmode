"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const {
  WORLD,
  projectPosition,
  buildTracks,
  scopedNativeAI,
  filterTracks,
  clusterTracks,
  objectivesFrom,
  sideOperationText,
  fleetStatusLines,
  activityFrom,
  executionSummaryFrom,
  terrainConfigFor,
  isAllowedDashboardPath,
  freshness,
  formatTime,
  normalizeHeading,
} = require("../middleware/dashboard.js");

test("projects east and north, not altitude, onto the north-up Everon image", () => {
  assert.equal(WORLD, 12800);
  assert.deepEqual(projectPosition([4893, 31, 11801]), {east: 4893, north: 11801, altitude: 31, x: 4893, y: 999});
  assert.deepEqual(projectPosition([5137, 44, 4010]), {east: 5137, north: 4010, altitude: 44, x: 5137, y: 8790});
  assert.deepEqual(projectPosition([0, -2, 12800]), {east: 0, north: 12800, altitude: -2, x: 0, y: 0});
  assert.deepEqual(projectPosition([12800, 0, 0]), {east: 12800, north: 0, altitude: 0, x: 12800, y: 12800});
});

test("projects coordinates truthfully onto non-Everon grid world sizes such as Arland 4096m", () => {
  assert.deepEqual(projectPosition([2048, 22, 1024], 4096), {east: 2048, north: 1024, altitude: 22, x: 2048, y: 3072});
  assert.equal(projectPosition([5000, 10, 1000], 4096), null);
});

test("does not draw a fabricated point for malformed or missing positions", () => {
  for (const point of [null, undefined, [], [12, 52], [0, 0, 0], [Infinity, 0, 2], [40, NaN, 5],
    ["10", 0, 6], [10, 0, -1], [12800.001, 0, 3], [10, 0, 12801]]) {
    assert.equal(projectPosition(point), null);
  }
});

test("plots the reported entity layers independently and skips unspawned players", () => {
  const pos = [4500, 32, 7500];
  const tracks = buildTracks({
    players: [{player_id: 3, name: "<test player>", position: pos, health_pct: 0.8},
      {player_id: 4, position: [0, 0, 0]}],
    friendly_units: [{unit_id: "squad-3", position: pos}],
    enemy_units: [{unit_id: "squad-3", position: [4700, 38, 7520], faction: "USSR", strength: 5, current_order: "flank_left"}],
    vehicle_states: [{vehicle_id: "veh-3", position: pos, vehicle_type: "truck"}],
    spawn_anchors: [{anchor_id: "site-3", position: pos, name: "Depot"}],
    ai_groups: [{unit_id: "not-an-authoritative-position"}],
  });
  assert.deepEqual(tracks.map(t => t.kind), ["site", "enemy", "friendly", "vehicle", "player"]);
  assert.equal(new Set(tracks.map(t => t.key)).size, 5);
  assert.equal(tracks[1].y, 5280);
  assert.match(tracks[1].details, /USSR.*5 in group/);
  assert.equal(tracks.at(-1).name, "<test player>");
  assert.match(tracks.at(-1).details, /80% health/);
  assert.deepEqual(buildTracks(), []);

  // Filtering by layer set and text query
  const enemiesOnly = filterTracks(tracks, new Set(["enemy"]), "flank");
  assert.equal(enemiesOnly.length, 1);
  assert.equal(enemiesOnly[0].id, "squad-3");
  assert.equal(filterTracks(tracks, new Set(["player"]), "flank").length, 0);
});

test("uses reported mobility, seat, speed and trail and de-duplicates typed vehicle rows", () => {
  const tracks = buildTracks({
    players: [
      {player_id: 1, name: "Juniper", is_in_vehicle: true, vehicle_label: "M1025", vehicle_seat: "operator",
        position: [2000, 40, 1900], position_trail: [[2000, 40, 1900], [1990, 40, 1900], [0, 0, 0]], velocity: [5, 0, 0]},
      {player_id: 2, is_in_vehicle: false, vehicle_type: "UAZ", position: [2001, 40, 1901]},
      {player_id: 3, position: [2002, 40, 1902]},
    ],
    enemy_units: [{unit_type: "vehicle", unit_id: "veh_2", position: [2000, 40, 1900]}],
    vehicle_states: [{vehicle_id: "veh_2", vehicle_type: "M1025", position: [2000, 40, 1900]}],
  }, 4096);
  assert.deepEqual(tracks.map(track => track.kind), ["vehicle", "player", "player", "player"]);
  assert.equal(tracks[1].mobility, "Mounted · M1025 · At controls");
  assert.match(tracks[1].details, /18 km\/h/);
  assert.deepEqual(tracks[1].trail.map(({x, y}) => [x, y]), [[2000, 2196], [1990, 2196]]);
  assert.equal(tracks[2].name, "Player #2");
  assert.equal(tracks[2].mobility, "On foot");
  assert.equal(tracks[3].mobility, "Mount status unreported");
  assert.deepEqual(filterTracks(tracks, null, "juniper", "mounted").map(track => track.name), ["Juniper"]);
  assert.deepEqual(filterTracks(tracks, null, "", "foot").map(track => track.name), ["Player #2"]);
});

test("headings normalize clockwise from north and never infer a missing player bearing", () => {
  assert.deepEqual([0, 90, 180, 270, 360, -90, -180, -360].map(normalizeHeading), [0, 90, 180, 270, 0, 270, 180, 0]);
  assert.deepEqual([undefined, null, "90", NaN, Infinity].map(normalizeHeading), Array(5).fill(null));
  const position = [2100, 20, 1900];
  const tracks = buildTracks({
    players: [{player_id: 1, position, heading: 0}, {player_id: 2, position}, {player_id: 3, position, heading: -90}],
    vehicle_states: [{vehicle_id: "car", position, heading: 180}],
  }, 4096);
  assert.deepEqual(tracks.map(track => track.heading), [null, 0, null, 270]);
});

test("only living reported infantry groups can be candidates for game orders", () => {
  const units = [
    ["eligible", "infantry_squad", 3, 1],
    ["eliminated", "infantry_squad", 0, 1],
    ["no-health", "infantry_squad", 3, 0],
    ["veh_sample", "infantry_squad", 3, 1],
    ["has spaces", "infantry_squad", 3, 1],
    ["misc", "infantry", 3, 1],
  ];
  const tracks = buildTracks({friendly_units: units.map(([unit_id, unit_type, strength, health_pct]) => (
    {unit_id, unit_type, strength, health_pct, position: [2300, 65, 1900]}
  ))}, 4096);
  assert.deepEqual(tracks.filter(track => track.group).map(track => track.group), ["eligible"]);
});

test("native stock AI is an observation layer scoped to the fresh calibrated match", () => {
  const scope = {calibrated: true, session_id: "arland-a", terrain_id: "arland"};
  const track = {track_id: "native_ai_12", side: "enemy", faction: "USSR", position: [2500, 20, 2000]};
  const intel = {live: scope, native_ai_tracks: [track, track,
    {...track, track_id: "out-of-scope"}, {...track, track_id: "native_ai_19", position: [9000, 5, 25]}]};
  const rows = buildTracks(null, 4096, scopedNativeAI(intel, scope, "arland", 3));
  assert.equal(rows.length, 1);
  assert.equal(rows[0].group, "");
  assert.equal(rows[0].key, "native:native_ai_12");
  assert.equal(rows[0].native, true);
  assert.deepEqual(scopedNativeAI(intel, scope, "arland", 75), []);
  assert.deepEqual(scopedNativeAI(intel, {...scope, session_id: "arland-b"}, "arland", 1), []);
  assert.deepEqual(scopedNativeAI(intel, scope, "everon", 1), []);
});

test("density overview separates selected markers without losing any named tracks", () => {
  const tracks = buildTracks({players: Array.from({length: 128}, (_, index) => ({
    player_id: index + 1, name: "Player " + (index + 1), position: [1280, 20, 4900],
  }))});
  assert.equal(clusterTracks(tracks, 10)[0].members.length, 128);
  assert.deepEqual(clusterTracks(tracks, 10, key => key === tracks[0].key).map(cell => cell.members.length), [1, 127]);
});

test("formats readable objectives, execution evidence, and distinguishes queued requests from decisions", () => {
  assert.deepEqual(objectivesFrom({objective: "obj_1: Operation Titan Spear | obj_2: Hold Morton"}), [
    "Operation Titan Spear", "Hold Morton",
  ]);
  assert.deepEqual(objectivesFrom({objective: "none"}), []);
  const feed = activityFrom({commands: [
    {source: "llm", timestamp: 1, commands: {commands: [{command_type: "spawn_infantry", reasoning: "Defend the depot"}]}},
    {source: "manual", timestamp: 2, commands: {commands: [], narrative_broadcast: "Test", time_override: 9.25, weather_command: "Rainy"}},
  ]});
  assert.equal(feed[0].headline, "Admin queued");
  assert.deepEqual(feed[0].items.map(item => item.detail), ["Rainy", "09:15", "Test"]);
  assert.equal(feed[1].headline, "Game Master");
  assert.deepEqual(feed[1].items, [{action: "spawn infantry", detail: "Defend the depot"}]);

  const evidence = executionSummaryFrom(
    {
      commands_executed: 9,
      _command_results_summary: [{command_type: "set_weather", unit_id: "gm", status: "succeeded", detail: "Rainy"}],
    },
    {
      tactic_performance: {
        s1: {tactic_outcomes: {move: {issued: 4, successful: 3, failed: 1}}},
      },
    }
  );
  assert.equal(evidence.executed, 9);
  assert.equal(evidence.recentResults.length, 1);
  assert.equal(evidence.recentResults[0].status, "succeeded");
  assert.deepEqual(evidence.tactics, [{command: "move", issued: 4, successful: 3, failed: 1}]);
});

test("names the running side operation, or why none is running and who decides", () => {
  const routes = [{route_id: "sawmill_resupply", pickup_name: "Sawmill Roadside Cache", delivery_name: "Sawmill Yard Drop"}];
  const idle = (status, extra = {}) => sideOperationText({side_operations: {routes}},
    {side_operations: {rules: true, model: "disabled", next_decision_in_s: 0, ...extra, state: status}});
  assert.equal(sideOperationText({side_operations: {routes, active: {route_id: "sawmill_resupply", kind: "supply_run",
    status: "picked_up"}}}, {side_operations: {state: "picked_up"}}),
  "supply run · picked up · Sawmill Roadside Cache → Sawmill Yard Drop");
  assert.equal(idle("waiting_for_players"),
    "Side operations idle · waiting for a deployed player on a route faction · rules decide");
  assert.equal(idle("resting", {next_decision_in_s: 45}), "Side operations idle · next decision in 45s · rules decide");
  assert.equal(idle("deciding", {model: "available"}),
    "Side operations idle · choosing the next operation · model decides, rules fall back");
  assert.equal(idle("not_permitted", {rules: false}),
    "Side operations idle · not permitted: no connected player, Director in control, or no decision source · no decision source");
  assert.match(idle("routes_not_allowed"), /GODMODE_SIDE_OPERATION_ROUTES/);
  // Scenarios without authored routes, older middleware, and unknown states stay quiet.
  for (const health of [null, {}, {side_operations: {state: "unavailable"}}, {side_operations: {state: "<b>new</b>"}},
    {side_operations: {state: "constructor"}}]) {
    assert.equal(sideOperationText({}, health), "");
  }
});

test("resolves terrain per selected game and enforces strict client dashboard path allowlist", () => {
  const everon = terrainConfigFor({terrain: {id: "everon", name: "Everon", size_m: 12800, basemap: "everon", grid_step_m: 1000}});
  assert.equal(everon.basemap, "everon");
  assert.equal(everon.size_m, 12800);

  const arland = terrainConfigFor({terrain: {id: "arland", name: "Arland", size_m: 4096, basemap: "grid", grid_step_m: 500}});
  assert.equal(arland.basemap, "grid");
  assert.equal(arland.size_m, 4096);
  assert.equal(arland.grid_step_m, 500);

  const fallback = terrainConfigFor({terrain: {id: "", name: "", size_m: 12800, basemap: "none", grid_step_m: 1000}});
  assert.equal(fallback.basemap, "none");

  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games"), true);
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/fleet"), true);
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/maps/everon"), true);
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/maps/arland"), true);
  const relief = terrainConfigFor({terrain: {id: "arland", name: "Arland", basemap: "arland", size_m: 12000}});
  assert.equal(relief.basemap, "arland");
  assert.equal(relief.size_m, 4096);
  assert.equal(relief.grid_step_m, 500);
  assert.equal(terrainConfigFor({terrain: everon}, "auto", "", "arland").basemap, "arland");
  assert.equal(terrainConfigFor({terrain: everon}, "grid-12800").id, "everon");
  assert.equal(terrainConfigFor({terrain: everon}, "grid-12800", "", "arland").id, "grid");
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games/arland/snapshot"), true);
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games/arland/data/health"), true);
  assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/manual-command"), true);
  assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/chat"), true);
  assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/reset"), true);
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/maps"), true);
  for (const view of ["content", "secrets", "intel", "director", "opening"]) {
    assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games/arland/field/" + view), true, view);
  }
  for (const action of ["drafts", "action", "suggest", "orders", "director-action", "placeables-search",
    "placeables-place", "opening_action"]) {
    assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/field/" + action), true, action);
  }
  // The Readiness aliases: the read is GET only, the write is POST only, and near misses are refused.
  for (const [method, badPath] of [
    ["GET", "/api/dashboard/games/arland/field/opening_action"],
    ["POST", "/api/dashboard/games/arland/field/opening"],
    ["GET", "/api/dashboard/games/arland/field/opening-action"],
    ["POST", "/api/dashboard/games/arland/field/opening-action"],
    ["POST", "/api/dashboard/games/arland/field/opening_actions"],
    ["POST", "/api/dashboard/games/arland/field/Opening_action"],
    ["POST", "/api/dashboard/games/arland/field/_opening_action"],
    ["POST", "/api/dashboard/games/arland/field/opening_action/x"],
    ["GET", "/api/dashboard/games/arland/field/readiness"],
    ["GET", "/api/dashboard/games/Arland/field/opening"],
    ["GET", "/api/dashboard/games/arland/field/opening?game=everon"],
    ["DELETE", "/api/dashboard/games/arland/field/opening"],
  ]) {
    assert.equal(isAllowedDashboardPath(method, badPath), false, `${method} ${badPath}`);
  }

  for (const [method, badPath] of [
    ["GET", "/api/dashboard/games/../arland/snapshot"],
    ["GET", "/api/dashboard/games/arland/data/pending-commands"],
    ["GET", "/api/dashboard/games/arland/manual-command"],
    ["POST", "/api/dashboard/games/arland/data/health"],
    ["POST", "/api/dashboard/games/arland/rcon"],
    ["POST", "/api/dashboard/intel/orders"],
    ["POST", "/api/dashboard/games/arland/field/secrets"],
    ["GET", "/api/dashboard/games/arland/field/orders"],
    ["POST", "/api/dashboard/games/../field/orders"],
    ["POST", "/api/dashboard/games/arland/field/orders?game=everon"],
    ["GET", "http://169.254.169.254/latest/meta-data"],
  ]) {
    assert.equal(isAllowedDashboardPath(method, badPath), false, `${method} ${badPath}`);
  }
});

test("tracks can be current, stale, absent or unavailable", () => {
  assert.equal(freshness(null), "waiting");
  assert.equal(freshness(0), "live");
  assert.equal(freshness(74.99), "live");
  assert.equal(freshness(75), "stale");
  assert.equal(freshness(2, true), "offline");
  assert.equal(formatTime(24), "00:00");
  assert.equal(formatTime(-1), "");
});

test("custom Core read-only intel uses its own selected game, live session and terrain", () => {
  const {scopedNativeAI, buildTracks} = require("../middleware/dashboard.js");
  const scope = {session_id: "core-match", terrain_id: "everon", calibrated: true};
  const tracks = [{track_id: "native_ai_7", faction: "FIA", side: "enemy", position: [4505, 62, 4658]}];
  const intel = {live: null, native_live: scope, native_ai_tracks: tracks};
  assert.deepEqual(scopedNativeAI(intel, scope, "everon", 1), tracks);
  assert.deepEqual(scopedNativeAI(intel, {...scope, session_id: "prior"}, "everon", 1), []);
  assert.deepEqual(scopedNativeAI(intel, scope, "arland", 1), []);
  assert.deepEqual(scopedNativeAI(intel, scope, "everon", 1000), []);
  assert.deepEqual(scopedNativeAI(intel, scope, "everon", 1, true), []);
  assert.equal(buildTracks({}, 12800, tracks)[0].group, "");
});

test("fleet cards say whether the Director is live, not only what it is set to", () => {
  const line = (summary, key) => fleetStatusLines(summary).find(row => row.key === key);
  // Everon and Relay Rush: Auto is set, but no Director runtime is live there.
  for (const connection of ["none", "stale"]) {
    assert.deepEqual(line({director_status: {mode: "auto", live: false, connection}}, "director"),
      {key: "director", text: "Director: Set to Auto, not live", state: "stale"});
  }
  // Arland with a live Director runtime.
  assert.deepEqual(line({director_status: {mode: "auto", live: true, connection: "live"}}, "director"),
    {key: "director", text: "Director: Auto, live", state: "live"});
  assert.deepEqual(line({director_status: {mode: "observe", live: true, connection: "live"}}, "director"),
    {key: "director", text: "Director: Observe, live", state: "live"});
  assert.deepEqual(line({director_status: {mode: "off", live: true, connection: "live"}}, "director"),
    {key: "director", text: "Director: Off", state: "off"});
  // A sanitized unknown or missing mode never reads as a mode; a truthy non-boolean is not live.
  for (const mode of ["unknown", null, "constructor", "toString"]) {
    assert.deepEqual(line({director_status: {mode, live: true}}, "director"),
      {key: "director", text: "Director: Mode unavailable", state: "waiting"});
  }
  assert.equal(line({director_status: {mode: "auto", live: "true"}}, "director").text, "Director: Set to Auto, not live");
  // An older peer sends none of the three objects: the card shows no line, never a guess.
  for (const summary of [null, undefined, {}, {director_status: null, opening_status: null, starter_status: null},
    {director_status: [], opening_status: "ready", starter_status: 3}]) {
    assert.deepEqual(fleetStatusLines(summary), []);
  }
});

test("fleet cards show the game's readiness echo and the Arland starter from the sanitized health objects", () => {
  const ready = {mode: "maintain", mode_source: "env", keeper: "maintain", state: "ready", phase: "empty",
    posts_ready: 3, posts_planned: 3, posts_bleeding: 0, plan_revision: 4, draw: "base_hqnorth",
    ledger_total: 8, ledger_limit: 64, core_build: "1.0.15", atlas: "ok"};
  assert.deepEqual(fleetStatusLines({opening_status: ready}), [{key: "opening", state: "live",
    text: "Readiness: Ready · Maintain in force · 3/3 posts ready · AI 8/64 · Core 1.0.15"}]);
  assert.deepEqual(fleetStatusLines({opening_status: {...ready, state: "degraded", posts_ready: 2, posts_bleeding: 1}}),
    [{key: "opening", state: "offline",
      text: "Readiness: Degraded · Maintain in force · 2/3 posts ready · 1 bleeding · AI 8/64 · Core 1.0.15"}]);
  // Not negotiated: the setting is named as a setting, never as what the game runs.
  assert.deepEqual(fleetStatusLines({opening_status: {mode: "maintain", mode_source: "dashboard", keeper: null,
    state: "unsupported", phase: null, posts_ready: null, posts_planned: null, posts_bleeding: null,
    plan_revision: null, draw: "", ledger_total: null, ledger_limit: null, core_build: null, atlas: "missing"}}),
  [{key: "opening", state: "waiting",
    text: "Readiness: Not supported by this Core · Set to Maintain, not echoed · atlas missing"}]);
  assert.deepEqual(fleetStatusLines({opening_status: {...ready, mode: "off", keeper: "none", state: "off"}}),
    [{key: "opening", state: "off", text: "Readiness: Off · 3/3 posts ready · AI 8/64 · Core 1.0.15"}]);
  for (const state of ["stale", "off", "unsupported", "unknown"]) {
    const [line] = fleetStatusLines({opening_status: {...ready, state}});
    assert.match(line.text, /Last echo: Maintain/);
    assert.doesNotMatch(line.text, /in force/);
  }
  assert.equal(fleetStatusLines({opening_status: {state: "unknown"}})[0].text, "Readiness: Unknown state");
  assert.equal(fleetStatusLines({opening_status: {core_build: "1.0.15<b>"}})[0].text, "Readiness: State not reported");
  // The starter: Arland's hold, by site id and age; malformed fields are dropped.
  assert.deepEqual(fleetStatusLines({starter_status: {state: "active", site: "base_moss_hill", age_s: 754, ops_used: 3}}),
    [{key: "starter", state: "live", text: "Starter: Active · base_moss_hill · age 12m 34s · 3 operations"}]);
  assert.deepEqual(fleetStatusLines({starter_status: {state: "off", site: "", age_s: -1, ops_used: 0}}),
    [{key: "starter", state: "off", text: "Starter: Off"}]);
  assert.equal(fleetStatusLines({starter_status: {state: "issued", site: "<x>", age_s: 1.5, ops_used: -2}})[0].text,
    "Starter: Issued, not active yet");
  // Order on the card: Director, Readiness, Starter.
  assert.deepEqual(fleetStatusLines({starter_status: {state: "done"}, opening_status: ready,
    director_status: {mode: "auto", live: false}}).map(row => row.key), ["director", "opening", "starter"]);
  // Nothing player-derived can reach a fleet line: unknown keys are ignored.
  const text = JSON.stringify(fleetStatusLines({director_status: {mode: "auto", live: true, player_name: "<test player>"},
    opening_status: {...ready, player_id: 7, positions: [[1, 2, 3]]}}));
  assert.doesNotMatch(text, /test player|player_id|positions/);
});

// The served page, assembled the way server.py does it (each marker replaced once by its fragment), parsed
// into an element tree. Script and style bodies are left out; only the document structure is checked.
const middlewareFile = name => fs.readFileSync(path.join(__dirname, "..", "middleware", name), "utf8");
const SHELL_FRAGMENTS = [
  ["<!-- GODMODE_TACTICAL_MAP_CONTROLS -->", "tactical-map.html"],
  ["<!-- GODMODE_DASHBOARD_AUTHOR_PANEL -->", "dashboard-author.html"],
  ["<!-- GODMODE_DASHBOARD_DIRECTOR_PANEL -->", "dashboard-director.html"],
  ["<!-- GODMODE_DASHBOARD_PLACEABLES_PANEL -->", "dashboard-placeables.html"],
  ["<!-- GODMODE_DASHBOARD_OPENING_PANEL -->", "dashboard-opening.html"],
];
const SHELL_CSS = ["/* GODMODE_TACTICAL_MAP_CSS */", "/* GODMODE_DASHBOARD_AUTHOR_CSS */",
  "/* GODMODE_DASHBOARD_PLACEABLES_CSS */", "/* GODMODE_DASHBOARD_OPENING_CSS */"];
const VOID_TAGS = new Set(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"]);

function assembledShell() {
  let html = middlewareFile("dashboard.html");
  for (const [marker, name] of SHELL_FRAGMENTS) html = html.replace(marker, () => middlewareFile(name));
  return html;
}

function elementTree(html) {
  const body = html.replace(/<!--[\s\S]*?-->/g, "").replace(/<(style|script)\b[^>]*>[\s\S]*?<\/\1>/g, "");
  const root = {tag: "#root", attrs: {}, parent: null, children: []};
  let current = root;
  const tagPattern = /<(\/?)([a-zA-Z][a-zA-Z0-9-]*)((?:\s+[^\s=>/]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*(\/?)>/g;
  for (const [, closing, rawTag, rawAttrs, selfClosing] of body.matchAll(tagPattern)) {
    const tag = rawTag.toLowerCase();
    if (closing) {
      let open = current;
      while (open !== root && open.tag !== tag) open = open.parent;
      assert.notEqual(open, root, "unbalanced </" + tag + ">");
      current = open.parent;
      continue;
    }
    const attrs = {};
    for (const [, name, , double, single, bare] of rawAttrs.matchAll(/([^\s=>/]+)(\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g)) {
      attrs[name.toLowerCase()] = double ?? single ?? bare ?? "";
    }
    const element = {tag, attrs, parent: current, children: []};
    current.children.push(element);
    if (!selfClosing && !VOID_TAGS.has(tag)) current = element;
  }
  assert.equal(current, root, "unclosed <" + current.tag + ">");
  const all = [];
  const walk = element => { for (const child of element.children) { all.push(child); walk(child); } };
  walk(root);
  return all;
}

test("every side pane is a direct child of the side column, the Assets pane included", () => {
  const html = assembledShell();
  for (const [marker] of SHELL_FRAGMENTS) assert.equal(html.includes(marker), false, marker);
  const shell = middlewareFile("dashboard.html");
  for (const [marker] of SHELL_FRAGMENTS) assert.equal(shell.split(marker).length, 2, "one " + marker);
  for (const marker of SHELL_CSS) assert.equal(shell.split(marker).length, 2, "one " + marker);
  const elements = elementTree(html);
  const ids = elements.map(element => element.attrs.id).filter(Boolean);
  assert.equal(new Set(ids).size, ids.length, "ids are unique across the assembled page: "
    + ids.filter((id, index) => ids.indexOf(id) !== index).join(", "));
  const byId = id => elements.find(element => element.attrs.id === id);
  // A view-* pane is a top-level pane; a fragment may reuse the class inside its own pane (director-live).
  const panes = elements.filter(element => /(^|\s)side-pane(\s|$)/.test(element.attrs.class || "")
    && /^view-/.test(element.attrs.id || ""));
  assert.deepEqual(panes.map(pane => pane.attrs.id).sort(), ["view-assets", "view-author", "view-chat", "view-controls",
    "view-director", "view-fleet", "view-opening", "view-operations", "view-situation"]);
  for (const pane of panes) {
    assert.equal(pane.parent.attrs.id, "side-column", pane.attrs.id + " must not be nested in another pane");
    assert.ok(pane.attrs.id === "view-situation" || "hidden" in pane.attrs, pane.attrs.id + " starts hidden");
  }
  const paneOf = id => {
    let parent = byId(id).parent;
    while (parent && !/^view-/.test(parent.attrs.id || "")) parent = parent.parent;
    return parent?.attrs.id;
  };
  // The Assets controls live in the Assets pane, not in the Author pane; the Readiness fragment fills its own pane.
  assert.equal(paneOf("asset-submit"), "view-assets");
  assert.equal(paneOf("asset-results"), "view-assets");
  assert.equal(paneOf("opening-pill"), "view-opening");
  assert.equal(paneOf("opening-log"), "view-opening");
  assert.equal(paneOf("director-current-mode"), "view-director");
});

test("the Readiness tab, phone button, map layer and layer toggle are wired to the pane", () => {
  const elements = elementTree(assembledShell());
  const byId = id => elements.find(element => element.attrs.id === id);
  const side = elements.filter(element => "data-side-view" in element.attrs);
  const mobile = elements.filter(element => "data-mobile-view" in element.attrs);
  assert.deepEqual(side.map(button => button.attrs["data-side-view"]),
    ["situation", "operations", "author", "assets", "director", "opening", "controls", "chat", "fleet"]);
  assert.deepEqual(mobile.map(button => button.attrs["data-mobile-view"]),
    ["map", "fleet", "situation", "operations", "author", "assets", "director", "opening", "controls"]);
  for (const button of [...side, ...mobile]) {
    for (const id of button.attrs["aria-controls"].split(/\s+/)) assert.ok(byId(id), button.attrs["aria-controls"]);
  }
  const readiness = side.find(button => button.attrs["data-side-view"] === "opening");
  assert.equal(readiness.attrs["aria-controls"], "view-opening");
  assert.equal(mobile.find(button => button.attrs["data-mobile-view"] === "opening").attrs["aria-controls"], "view-opening");
  // The opening layer sits above player headings and below Director rings, Author zones and the markers.
  const svgLayers = byId("battle-map").children.filter(element => element.tag === "g").map(element => element.attrs.id);
  assert.deepEqual(svgLayers, ["grid-layer", "place-layer", "density-layer", "trail-layer", "heading-layer", "opening-layer",
    "director-layer", "author-layer", "tactical-overlay", "marker-layer"]);
  assert.equal(byId("opening-layer").attrs["pointer-events"], "none");
  assert.equal(byId("opening-layer").attrs["aria-hidden"], "true");
  assert.equal(byId("show-opening").attrs.type, "checkbox");
  assert.equal("checked" in byId("show-opening").attrs, false, "the Readiness layer starts off");
  assert.equal(byId("show-opening").parent.parent.attrs.class, "layer-list");
  // Nine phone buttons in two rows of five; the page reserves room for both rows.
  const shell = middlewareFile("dashboard.html");
  assert.match(shell, /nav\.mobile-nav \{\s*display: grid; grid-template-columns: repeat\(5, minmax\(0, 1fr\)\)/);
  const reserve = Number(/main\.wrap \{[^}]*padding-bottom: calc\((\d+)px \+ env\(safe-area-inset-bottom\)\)/.exec(shell)[1]);
  assert.ok(reserve >= 2 * 46 + 3 + 5 + 6 + 1, "bottom padding " + reserve + " px covers two rows of the phone navigation");
});

test("the host knows every pane, layer and toggle it drives, and serves no forbidden construct", () => {
  const host = middlewareFile("dashboard.js");
  const ids = new Set(elementTree(assembledShell()).map(element => element.attrs.id).filter(Boolean));
  for (const [, id] of host.matchAll(/byId\("([^"]+)"\)/g)) assert.ok(ids.has(id), "#" + id + " is missing from the page");
  for (const id of ["view-opening", "opening-layer", "show-opening"]) assert.ok(host.includes('"' + id + '"'), id);
  assert.match(host, /globalThis\.AIWarDashboardOpening\?\.mount\(/, "an older bundle without the module still loads");
  for (const name of ["dashboard.html", "dashboard.js", "tactical-map.js", "dashboard-placeables.js"]) {
    const text = middlewareFile(name);
    for (const token of ["innerHTML", "outerHTML", "insertAdjacentHTML", "localStorage", "sessionStorage", "EventSource",
      "<link", "<script src=", "XMLHttpRequest", 'setAttribute("style"']) {
      assert.equal(text.includes(token), false, name + " contains " + token);
    }
  }
});
