"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const {
  WORLD,
  projectPosition,
  buildTracks,
  scopedNativeAI,
  filterTracks,
  clusterTracks,
  objectivesFrom,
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
  for (const view of ["content", "secrets", "intel"]) {
    assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games/arland/field/" + view), true);
  }
  for (const action of ["drafts", "action", "suggest", "orders"]) {
    assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/field/" + action), true);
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
