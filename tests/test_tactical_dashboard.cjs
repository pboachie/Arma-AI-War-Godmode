"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const {
  WORLD,
  projectPosition,
  buildTracks,
  filterTracks,
  objectivesFrom,
  activityFrom,
  executionSummaryFrom,
  terrainConfigFor,
  isAllowedDashboardPath,
  freshness,
  formatTime,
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
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games/arland/snapshot"), true);
  assert.equal(isAllowedDashboardPath("GET", "/api/dashboard/games/arland/data/health"), true);
  assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/manual-command"), true);
  assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/chat"), true);
  assert.equal(isAllowedDashboardPath("POST", "/api/dashboard/games/arland/reset"), true);

  for (const [method, badPath] of [
    ["GET", "/api/dashboard/games/../arland/snapshot"],
    ["GET", "/api/dashboard/games/arland/data/pending-commands"],
    ["GET", "/api/dashboard/games/arland/manual-command"],
    ["POST", "/api/dashboard/games/arland/data/health"],
    ["POST", "/api/dashboard/games/arland/rcon"],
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
