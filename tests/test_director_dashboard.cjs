"use strict";

const assert = require("node:assert/strict");
const {test} = require("node:test");
const {readDirector, directorView, directorAction, directorMapItems} = require("../middleware/dashboard-director.js");

const scope = {session_id: "arland.101", terrain_id: "arland", calibrated: true};
const report = {
  mode: "assist",
  live: {session_id: scope.session_id, terrain_id: "arland", scenario_id: "conflict",
    capabilities: ["reserve_group", "guard"], budget: {
      group_limit: 8, groups_in_use: 2, assignment_limit: 3, assignments_in_use: 0, server_fps: 58.5,
    }},
  sectors: [{id: "north", label: "North sector", x: 650, z: 1024, phase: "holding", players: 2, cooldown_s: 30}],
  proposals: ["available", "queued", "applied", "rejected", "stale"].map(state => ({
    id: state, kind: "patrol", sector_id: "north", state, source: "rules", label: "<b>North</b>", reason: "Sector quiet",
  })),
  groups: [{group_id: "grp:1", label: "North group", role: "manual", state: "started", seconds_remaining: 99.5}],
  log: [
    {at: 1, label: "Old report", state: "queued", source: "rules", sector_id: "north"},
    {at: 2, label: "New receipt", state: "applied", source: "model", sector_id: "north"},
  ],
};
const arland = {min_x: 0, min_z: 0, max_x: 4096, max_z: 4096};
const view = (settings = {}, value = report) => directorView(readDirector(value), {
  scope, terrain: "arland", age: 5, ...settings,
});

test("active automatic progress is shown only at its public sector center", () => {
  const objective = {id: "a".repeat(32), sector_id: "north", kind: "hold_zone", state: "active", progress_pct: 35};
  const reportWithProgress = {...report, objectives: [
    objective,
    {...objective, id: "b".repeat(32), kind: "hidden_discovery", progress_pct: 85},
    {...objective, id: "c".repeat(32), player_id: 28, progress_pct: 97},
  ]};
  const current = view({}, reportWithProgress);
  assert.equal(current.objectives.length, 1);
  assert.equal(directorMapItems(current, null, arland).sectors[0].label, "North sector · 35%");
  assert.deepEqual(view({age: 75}, reportWithProgress).objectives, []);
});

test("Director settings are independent of negotiated reports and map visibility", () => {
  for (const mode of ["off", "observe", "assist", "auto"]) {
    const current = view({}, {...report, mode, live: null});
    assert.equal(current.mode, mode);
    assert.equal(current.state, "unnegotiated");
    assert.equal(current.live, null);
    assert.deepEqual(current.proposals, []);
    assert.deepEqual(current.groups, []);
    assert.deepEqual(current.sectors, []);
    assert.deepEqual(current.log, []);
  }
  assert.equal(readDirector({mode: ["assist"]}), null);
  assert.equal(readDirector({mode: "constructor"}), null);
  assert.equal(view({}, {...report, live: {...report.live, scenario_id: "combat_ops"}}).state, "unnegotiated");
  assert.equal(view({}, null).state, "unavailable");
});

test("reports require fresh, calibrated matching terrain and an exact current session", () => {
  const current = view({age: 74.999, fetchedAge: 74.999});
  assert.equal(current.state, "live");
  assert.deepEqual(current.sectors, report.sectors);
  assert.deepEqual(current.live.budget, report.live.budget);
  assert.equal(current.groups[0].seconds_remaining, 99.5);
  assert.equal(current.log[0].label, "New receipt");
  for (const [settings, expected] of [
    [{age: null}, "waiting"], [{age: 75}, "stale"], [{offline: true}, "offline"],
    [{fetchedAge: 75}, "director-stale"], [{terrain: "everon"}, "terrain-mismatch"],
    [{scope: {...scope, session_id: "arland.102"}}, "session-mismatch"],
    [{scope: {...scope, terrain_id: "everon"}}, "session-mismatch"],
    [{scope: {...scope, calibrated: false}}, "uncalibrated"],
    [{scope: {...scope, calibrated: undefined}}, "uncalibrated"],
  ]) {
    const stale = view(settings);
    assert.equal(stale.state, expected);
    assert.equal(stale.live, null);
    for (const field of ["sectors", "groups", "proposals", "log"]) assert.deepEqual(stale[field], []);
  }
});

test("constructs exactly the allowed payload for an explicit action", () => {
  const current = view();
  const fields = {session_id: scope.session_id, group_id: "grp:1", ttl_s: 120, proposal_id: "available",
    mode: "off", terrain_id: "arland", x: 20, z: 30, extra: "not sent"};
  assert.deepEqual(directorAction(current, "set_mode", fields), {action: "set_mode", mode: "off"});
  assert.deepEqual(directorAction(current, "approve", fields), {
    action: "approve", session_id: scope.session_id, proposal_id: "available",
  });
  assert.deepEqual(directorAction(current, "release", fields), {action: "release", session_id: scope.session_id, group_id: "grp:1"});
  assert.deepEqual(directorAction(current, "reserve", fields), {
    action: "reserve", session_id: scope.session_id, group_id: "grp:1", ttl_s: 120,
  });
  assert.equal(directorAction(current, "guide", fields), null);
  assert.equal(directorAction(current, "set_mode", {...fields, mode: "assist"}), null);
  assert.equal(directorAction(current, "set_mode", {...fields, mode: "toString"}), null);
  assert.equal(directorAction(current, "set_mode", {...fields, mode: ["off"]}), null);
  assert.deepEqual(directorAction(view({terrain: "everon"}), "set_mode", fields), {action: "set_mode", mode: "off"});
  assert.equal(directorAction(view({fetchedAge: 75}), "set_mode", fields), null);
});

test("only an open current Assist suggestion and compatible reported groups can be acted on", () => {
  const fields = {session_id: scope.session_id, proposal_id: "available", group_id: "grp:1", ttl_s: 120};
  for (const mode of ["off", "observe", "auto"]) {
    const other = view({}, {...report, mode});
    assert.equal(directorAction(other, "approve", fields), null);
    assert.equal(Boolean(directorAction(other, "reserve", fields)), mode === "auto");
    assert.equal(Boolean(directorAction(other, "release", fields)), mode === "auto");
  }
  for (const proposal_id of ["queued", "applied", "rejected", "stale", "unknown"]) {
    assert.equal(directorAction(view(), "approve", {...fields, proposal_id}), null);
  }
  for (const action of ["approve", "reserve", "release"]) {
    assert.equal(directorAction(view({age: 76}), action, fields), null);
    assert.equal(directorAction(view({terrain: "everon"}), action, fields), null);
    assert.equal(directorAction(view(), action, {...fields, session_id: "arland.100"}), null);
  }
  for (const action of ["reserve", "release"]) {
    assert.equal(directorAction(view(), action, {...fields, group_id: "not-reported"}), null);
    assert.equal(directorAction(view({}, {...report, live: {...report.live, capabilities: ["guard"]}}), action, fields), null);
  }
  for (const ttl_s of [NaN, 14, 601, 15.5, "15"]) assert.equal(directorAction(view(), "reserve", {...fields, ttl_s}), null);
  for (const ttl_s of [15, 600]) assert.equal(directorAction(view(), "reserve", {...fields, ttl_s}).ttl_s, ttl_s);
});

test("drops private rows and wire-only data and does not invent valid budget or outcomes", () => {
  const current = view({}, {
    ...report, live: {...report.live, budget: {group_limit: -1, groups_in_use: "2"}, player_id: 123},
    proposals: [
      {...report.proposals[0], x: 999, z: 999, hidden_copy: "unrevealed test marker"},
      {...report.proposals[0], id: "personal", kind: "guide", label: "unrevealed test marker"},
      {...report.proposals[0], id: "hidden", kind: "hidden_discovery", reason: "unrevealed test marker"},
      {...report.proposals[0], id: "invalid", state: "sent"},
    ],
    log: [{...report.log[0], recipient_id: 5, reason: "unrevealed test marker"}, report.log[1],
      {...report.log[1], at: 3, state: "completed", label: "Terminal group outcome"}],
  });
  assert.equal(current.proposals.length, 1);
  assert.deepEqual(current.proposals[0], {
    id: "available", state: "available", source: "rules", label: "<b>North</b>", reason: "Sector quiet", sector_id: "north",
  });
  assert.equal(current.log.length, 2);
  assert.equal(current.log[0].state, "completed");
  assert.ok(!/unrevealed test marker|player_id|recipient_id/.test(JSON.stringify(current)));
  assert.deepEqual(current.live.budget, {
    group_limit: null, groups_in_use: null, assignment_limit: null, assignments_in_use: null, server_fps: null,
  });
});

test("overlays only project valid public centers and matching visible objective progress", () => {
  const current = view({}, {...report, sectors: [
    ...report.sectors,
    {...report.sectors[0], id: "wrong-extent", x: 6500},
    {...report.sectors[0], id: "private-center", hidden: true},
  ]});
  const draft = {terrain_id: "arland", delivery: {session_id: scope.session_id},
    node: {kind: "hold_zone", title: "Public hold", x: 700, z: 800, briefing: "not shown"},
    runtime: {state: "active", progress_pct: 25}};
  const completed = {...draft, node: {...draft.node, kind: "recovery", title: "Public recovery"},
    runtime: {state: "completed", progress_pct: 100}};
  const content = {live: {...scope, scenario_id: "conflict"}, drafts: [
    draft, completed,
    {...draft, node: {...draft.node, kind: "hidden_discovery", title: "Hidden pin"}, runtime: completed.runtime},
    {...draft, runtime: null},
    {...draft, runtime: {...draft.runtime, progress_pct: 140}},
    {...draft, delivery: {session_id: "prev-match"}},
  ]};
  assert.deepEqual(directorMapItems(current, content, arland), {
    sectors: [{x: 650, y: 3072, label: "North sector", phase: "holding"}],
    progress: [
      {x: 700, y: 3296, label: "Public hold", percent: 25, state: "active"},
      {x: 700, y: 3296, label: "Public recovery", percent: 100, state: "completed"},
    ],
  });
  assert.deepEqual(directorMapItems(view({age: 75}), content, arland), {sectors: [], progress: []});
  assert.deepEqual(directorMapItems(current, {...content, live: {...content.live, session_id: "prev-match"}}, arland).progress, []);
});
