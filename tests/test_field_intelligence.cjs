"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const {WORLD, projectMeters, unprojectMeters, projectPosition, buildTracks, objectivesFrom,
  activityFrom, freshness, formatTime, contentLabel, filterTracks, clusterTracks} = require("../middleware/field-intelligence.js");

test("projects east and north, not altitude, onto the north-up Everon image", () => {
  assert.equal(WORLD, 12800);
  assert.deepEqual(projectPosition([4893, 31, 11801]), {east: 4893, north: 11801, altitude: 31, x: 4893, y: 999});
  assert.deepEqual(projectPosition([5137, 44, 4010]), {east: 5137, north: 4010, altitude: 44, x: 5137, y: 8790});
  assert.deepEqual(projectPosition([0, -2, 12800]), {east: 0, north: 12800, altitude: -2, x: 0, y: 0});
  assert.deepEqual(projectPosition([12800, 0, 0]), {east: 12800, north: 0, altitude: 0, x: 12800, y: 12800});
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
    enemy_units: [{unit_id: "squad-3", position: [4700, 38, 7520], faction: "USSR", strength: 5}],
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
});

test("formats readable objectives and distinguishes queued requests from decisions", () => {
  assert.deepEqual(objectivesFrom({objective: "obj_1: Operation Titan Spear | obj_2: Hold Morton"}), [
    "Operation Titan Spear", "Hold Morton",
  ]);
  assert.deepEqual(objectivesFrom({objective: "none"}), []);
  const feed = activityFrom({commands: [
    {source: "llm", timestamp: 1, commands: {commands: [{command_type: "spawn_infantry", reasoning: "Defend the depot"}]}},
    {source: "manual", timestamp: 2, commands: {commands: [], narrative_broadcast: "Test", time_override: 9.25}},
  ]});
  assert.equal(feed[0].headline, "Admin queued");
  assert.deepEqual(feed[0].items.map(item => item.detail), ["09:15", "Test"]);
  assert.equal(feed[1].headline, "Game Master");
  assert.deepEqual(feed[1].items, [{action: "spawn infantry", detail: "Defend the depot"}]);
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

test("map clicks round-trip through the selected terrain, including offset rectangular maps", () => {
  const arland = {min_x: 0, min_z: 0, max_x: 4096, max_z: 4096};
  const hill = projectMeters(2506.83, 2267.231, arland);
  assert.equal(hill.x, 2506.83);
  assert.ok(Math.abs(hill.y - 1828.769) < .001);
  assert.deepEqual(unprojectMeters({x: 2507, y: 1829}, arland), {east: 2507, north: 2267});
  assert.equal(projectPosition([5137, 44, 4010], arland), null);
  const offset = {min_x: -150, min_z: 25, max_x: 400, max_z: 1025};
  assert.deepEqual(projectMeters(28, 171, offset), {x: 178, y: 854});
  assert.deepEqual(unprojectMeters({x: 178, y: 854}, offset), {east: 28, north: 171});
  assert.equal(unprojectMeters({x: 551, y: 854}, offset), null);
  assert.equal(unprojectMeters({x: 0, y: -1}, arland), null);
});

test("sent or staged drafts are never described as active without a game report", () => {
  const live = {terrain_id: "everon", session_id: "match-a"};
  const draft = {terrain_id: "everon", node: {kind: "hold_zone"}, delivery: {session_id: "match-a"}};
  assert.equal(contentLabel(draft, live), "Draft");
  assert.equal(contentLabel({...draft, stage: {}}, live), "Staged for next match");
  for (const state of ["queued", "sent"]) {
    assert.equal(contentLabel({...draft, delivery: {state}}, live), "Queued · awaiting game");
  }
  assert.equal(contentLabel({...draft, runtime: {state: "active", progress_pct: 25}}, live), "Active · 25%");
  assert.equal(contentLabel({...draft, delivery: {state: "rejected"}}, live), "Game rejected");
  assert.equal(contentLabel({...draft, node: {kind: "hidden_discovery"}, runtime: {state: "hidden"}}, live), "Armed · hidden");
});

test("mount badges and vehicle labels use exact game fields, not nearby tracks", () => {
  const tracks = buildTracks({
    players: [
      {player_id: 1, name: "Juniper", is_in_vehicle: true, vehicle_label: "M1025", vehicle_seat: "operator",
        position: [2000, 40, 1900], position_trail: [[2000, 40, 1900], [1990, 40, 1900]], velocity: [5, 0, 0]},
      {player_id: 2, is_in_vehicle: false, vehicle_type: "UAZ", position: [2001, 40, 1901]},
      {player_id: 3, position: [2002, 40, 1902]},
    ],
    enemy_units: [{unit_type: "vehicle", unit_id: "veh_2", position: [2000, 40, 1900]}],
    vehicle_states: [{vehicle_id: "veh_2", vehicle_type: "M1025", position: [2000, 40, 1900]}],
  });
  assert.deepEqual(tracks.map(track => track.kind), ["vehicle", "player", "player", "player"]);
  assert.equal(tracks[1].mobility, "Mounted · M1025 · At controls");
  assert.match(tracks[1].details, /18 km\/h/);
  assert.equal(tracks[1].trail.length, 2);
  assert.equal(tracks[2].name, "Player #2");
  assert.equal(tracks[2].mobility, "On foot");
  assert.equal(tracks[3].mobility, "Mount status unreported");
  assert.deepEqual(filterTracks(tracks, "juniper", "mounted").map(track => track.name), ["Juniper"]);
  assert.deepEqual(filterTracks(tracks, "", "foot").map(track => track.name), ["Player #2"]);
});

test("clustered roster keeps 128 named tracks selectable and separates the selection", () => {
  const tracks = buildTracks({players: Array.from({length: 128}, (_, index) => ({
    player_id: index + 1, name: "Player " + (index + 1), position: [1280, 20, 4900],
  }))});
  assert.equal(clusterTracks(tracks, 10)[0].members.length, 128);
  assert.deepEqual(clusterTracks(tracks, 10, tracks[0].key).map(cell => cell.members.length), [1, 127]);
});
