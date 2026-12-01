"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const {mount, readDirector, directorView, directorStatus, directorAction, directorMapItems} = require("../middleware/dashboard-director.js");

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

// Truthful status (acceptance item 5): the pill says what the Director is doing, not only its setting.
const notLive = name => ({text: "Set to " + name + " · no live Director", state: "stale"});
const unavailable = {text: "Mode unavailable", state: "waiting"};

test("the pill derives from a live Director runtime, not from the saved mode", () => {
  const live = mode => view({}, {...report, mode});
  const unnegotiated = mode => view({}, {...report, mode, live: null});
  assert.deepEqual(directorStatus(live("auto")), {text: "Auto · live", state: "live"});
  assert.deepEqual(directorStatus(live("assist")), {text: "Assist · live", state: "live"});
  assert.deepEqual(directorStatus(live("observe")), {text: "Observe · live", state: "live"});
  assert.deepEqual(directorStatus(unnegotiated("auto")), notLive("Auto"));
  assert.deepEqual(directorStatus(unnegotiated("assist")), notLive("Assist"));
  assert.deepEqual(directorStatus(unnegotiated("observe")), notLive("Observe"));
  assert.deepEqual(directorStatus(unnegotiated("off")), {text: "Off", state: "off"});
  assert.deepEqual(directorStatus(live("off")), {text: "Off", state: "off"});
  // Every state in which no runtime is live for this match keeps the saved mode and says that
  // nothing acts on it.
  // An uncalibrated report is one the Director refuses (MatchDirector.can_observe).
  for (const settings of [{age: null}, {age: 75}, {offline: true}, {scope: {...scope, session_id: "arland.102"}},
    {scope: {...scope, terrain_id: "everon"}}, {scope: undefined}, {scope: {...scope, calibrated: false}}]) {
    const current = view(settings, {...report, mode: "auto"});
    assert.equal(current.live, null);
    assert.deepEqual(directorStatus(current), notLive("Auto"), current.state);
  }
  // A runtime hidden only because another map is selected (or the map is still loading) is still
  // live for this match: the pill must not say there is no live Director.
  for (const settings of [{terrain: "everon"}, {terrain: ""}]) {
    const current = view(settings, {...report, mode: "auto"});
    assert.equal(current.state, "terrain-mismatch");
    assert.equal(current.live, null);
    assert.deepEqual(directorStatus(current), {text: "Auto · live", state: "live"}, current.state);
    assert.deepEqual(directorStatus({...current, mode: "off"}), {text: "Off", state: "off"});
  }
  // A list is not a runtime header.
  assert.deepEqual(directorStatus({mode: "auto", live: []}), notLive("Auto"));
  assert.deepEqual(directorStatus(view({fetchedAge: 75})), unavailable);
  assert.deepEqual(directorStatus(view({}, null)), unavailable);
  for (const bad of [null, undefined, {}, {mode: "constructor"}, {mode: ["auto"]}, {mode: "toString", live: true}]) {
    assert.deepEqual(directorStatus(bad), unavailable);
  }
});

test("the fleet's director scalars read the same way", () => {
  assert.deepEqual(directorStatus({mode: "auto", live: false, connection: "none"}), notLive("Auto"));
  assert.deepEqual(directorStatus({mode: "auto", live: false, connection: "stale"}), notLive("Auto"));
  assert.deepEqual(directorStatus({mode: "auto", live: true, connection: "live"}), {text: "Auto · live", state: "live"});
  assert.deepEqual(directorStatus({mode: "observe", live: null, connection: null}), notLive("Observe"));
  assert.deepEqual(directorStatus({mode: "auto", live: "yes"}), notLive("Auto"));
  assert.deepEqual(directorStatus({mode: "off", live: true, connection: "live"}), {text: "Off", state: "off"});
  assert.deepEqual(directorStatus({mode: null, live: true}), unavailable);
});

// A mounted panel with only what the module touches. IDs come from the real fragment.
const fragment = fs.readFileSync(path.join(__dirname, "..", "middleware", "dashboard-director.html"), "utf8");
class Element {
  constructor(tag, id = "") {
    Object.assign(this, {tag, id, value: "", checked: false, disabled: false, hidden: false, textContent: "",
      className: "", dataset: {}, attributes: {}, children: [], listeners: {}});
  }
  get options() { return this.children; }
  get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); }
  setAttribute(name, value) { this.attributes[name] = value; }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  querySelectorAll() { return []; }
  focus() {}
}

async function panel(context, served) {
  const ids = new Map([...fragment.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], new Element("div", match[1])]));
  for (const id of ["show-director", "director-layer", "tab-director"]) ids.set(id, new Element("div", id));
  const saved = {document: globalThis.document, Option: globalThis.Option};
  globalThis.document = {activeElement: null, getElementById: id => ids.get(id) || null};
  globalThis.Option = class { constructor(text, value) { Object.assign(this, {text, value}); } };
  const node = (tag, text = "", className = "") => Object.assign(new Element(tag), {textContent: text, className});
  const state = {gameId: "game", gameName: "Game", configured: true, visible: true, ready: true, span: 12800,
    metersPerPixel: 10, age: 5, offline: false, ...context};
  try {
    const api = mount({
      getState: () => ({...state}),
      request: name => Promise.resolve(name === "director" ? served : null),
      scheduleDraw() {}, showStatus() {}, node, svgNode: node,
    });
    try {
      await api.refresh();
      const el = id => ids.get(id);
      const pill = el("director-current-mode");
      return {pill: {textContent: pill.textContent, dataset: {...pill.dataset}}, context: el("director-context").textContent,
        help: el("director-mode-help").textContent, liveHidden: el("director-live").hidden,
        pauseDisabled: el("director-pause").disabled};
    } finally {
      api.reset();   // clears the staleness timer
    }
  } finally {
    Object.assign(globalThis, saved);
  }
}

// What GET /api/dashboard/director serves for a game with no Director runtime (MatchDirector.view()).
const servedWithoutRuntime = {mode: "auto", live: null, sectors: [], proposals: [], groups: [], log: [], objectives: []};
const nativeNote = "The Match Director does not run in this scenario. Opening readiness is handled by the Core runtime; see Readiness.";
const autoHelp = "Queues eligible decisions within the game budget and pacing rules.";
const caveat = " It has an effect only while a compatible match is connected.";

test("Everon and Relay Rush snapshots read Set to Auto with no live Director", async () => {
  for (const [gameId, session] of [["everon", "core_0b6f9a3e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"],
    ["relay-rush", "core_7c8d9e0f-1a2b-4c3d-8e4f-5a6b7c8d9e0f"]]) {
    const shown = await panel({gameId, terrainId: "everon", scope: undefined,
      nativeScope: {session_id: session, terrain_id: "everon", calibrated: true}}, servedWithoutRuntime);
    assert.equal(shown.pill.textContent, "Set to Auto · no live Director", gameId);
    assert.equal(shown.pill.dataset.state, "stale", gameId);
    assert.equal(shown.context, nativeNote);
    assert.equal(shown.help, autoHelp + caveat);
    assert.equal(shown.liveHidden, true);
    assert.equal(shown.pauseDisabled, false);   // the mode can still be changed without a runtime
  }
});

test("Arland with a live Director runtime reads Auto live", async () => {
  const shown = await panel({gameId: "arland", gameName: "Arland", terrainId: "arland", span: 4096, scope},
    {...report, mode: "auto"});
  assert.equal(shown.pill.textContent, "Auto · live");
  assert.equal(shown.pill.dataset.state, "live");
  assert.equal(shown.context, "Arland · Conflict · SITREP 5s ago");
  assert.equal(shown.help, autoHelp);
  assert.equal(shown.liveHidden, false);
});

test("Arland's live Director stays live on the pill while another map is selected or loading", async () => {
  for (const terrainId of ["everon", ""]) {
    const shown = await panel({gameId: "arland", gameName: "Arland", terrainId, span: 12800, scope},
      {...report, mode: "auto"});
    assert.equal(shown.pill.textContent, "Auto · live", terrainId);
    assert.equal(shown.pill.dataset.state, "live", terrainId);
    assert.equal(shown.context, "Select Arland to see the live report.");
    assert.equal(shown.help, autoHelp);
    assert.equal(shown.liveHidden, true);   // the live details stay hidden until the map matches
  }
  const uncalibrated = await panel({gameId: "arland", gameName: "Arland", terrainId: "arland", span: 4096,
    scope: {...scope, calibrated: false}}, {...report, mode: "observe"});
  // The Director refuses an uncalibrated report, so nothing acts on the mode there.
  assert.equal(uncalibrated.pill.textContent, "Set to Observe · no live Director");
  assert.equal(uncalibrated.pill.dataset.state, "stale");
  assert.equal(uncalibrated.context, "Live reports are hidden because the game terrain bounds do not match.");
  // A runtime from an earlier match is not live for this one.
  const previous = await panel({gameId: "arland", gameName: "Arland", terrainId: "arland", span: 4096,
    scope: {...scope, session_id: "arland.102"}}, {...report, mode: "auto"});
  assert.equal(previous.pill.textContent, "Set to Auto · no live Director");
  assert.equal(previous.pill.dataset.state, "stale");
  assert.equal(previous.help, autoHelp + caveat);
});

test("a stock match before Dynamic World negotiates keeps the plain note, and Off reads Off", async () => {
  const waiting = await panel({gameId: "arland", terrainId: "arland", span: 4096, scope: undefined}, servedWithoutRuntime);
  assert.equal(waiting.pill.textContent, "Set to Auto · no live Director");
  assert.equal(waiting.pill.dataset.state, "stale");
  assert.equal(waiting.context, "No live match has negotiated the Director.");
  const off = await panel({gameId: "everon", terrainId: "everon",
    nativeScope: {session_id: "core_0b6f9a3e-1c2d-4e5f-8a9b-0c1d2e3f4a5b", terrain_id: "everon", calibrated: true}},
  {...servedWithoutRuntime, mode: "off"});
  assert.equal(off.pill.textContent, "Off");
  assert.equal(off.pill.dataset.state, "off");
  assert.equal(off.help, "The Director makes no new decisions.");
  const missing = await panel({gameId: "everon", terrainId: "everon"}, null);
  assert.equal(missing.pill.textContent, "Mode unavailable");
  assert.equal(missing.pill.dataset.state, "waiting");
});
