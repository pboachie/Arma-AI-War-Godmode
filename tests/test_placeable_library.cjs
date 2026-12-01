"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const library = require("../middleware/dashboard-placeables.js");
const {within, sameTerrain, placementBudget} = library;

test("placeable points must be inside the game-reported terrain", () => {
  const bounds = [0, 0, 12800, 12800];
  assert.ok(within(bounds, 4893, 8000));
  assert.ok(!within(bounds, -1, 8000));
  assert.ok(!within(bounds, 12800, 8000));
  assert.ok(!within(bounds, 4893, NaN));
  assert.ok(!within([], 4893, 8000));
});

test("a drag or map pick needs matching calibration and an active game geometry", () => {
  const view = {ready: true, calibrated: true, terrainId: "everon", span: 12800};
  const catalog = {map_id: "everon", bounds: [0, 0, 12800, 12800]};
  assert.ok(sameTerrain(view, catalog));
  assert.ok(!sameTerrain({...view, ready: false}, catalog));
  assert.ok(!sameTerrain({...view, terrainId: "arland"}, catalog));
  assert.ok(!sameTerrain({...view, span: 18000}, catalog));
  assert.ok(!sameTerrain(view, {...catalog, bounds: [100, 0, 12800, 12800]}));
});

// The game's last core_runtime report (WIRE_CONTRACT 2.2): the ledger's placement line is line_other.
const LEDGER = {mode: "guard", limit: 64, limit_source: "engine", active: 8, evictions: 0, dormancy: true, fps: 30,
  census_age_s: 4, total: 8, native: 0, scenario: 0, post: 8, command: 0, crew: 0, placement: 0, side_op: 0,
  dormant: 0, reserved: 0, vehicles: 0, line_post: 44, line_other: 57, reserve_native: 0, reserve_scenario: 0,
  denied_post: 0, would_deny_command: 0, would_deny_crew: 0, would_deny_placement: 0};
const runtime = (ledger = {}, extra = {}) => ({version: 1, session_id: "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4",
  build: "1.0.15", terrain_id: "everon", scenario_id: "ai_war_everon", host: "component", stage: "full", armed: true,
  capabilities: ["facts", "ledger", "census", "plan"], ledger: {...LEDGER, ...ledger}, ...extra});
const fresh = {age: 4, offline: false, fetchedAge: 2};

test("Place in game pauses AI placements only when the game's ledger reports the placement line reached", () => {
  // max(active, total) + reserved + 1 > line_other pauses a unit or a squad.
  const full = placementBudget(runtime({active: 52, total: 50, reserved: 5}), "squad", fresh);
  assert.equal(full.blocked, true);
  assert.match(full.text, /57 AI soldiers against its placement line of 57/);
  assert.match(full.text, /The game still decides/);
  assert.equal(placementBudget(runtime({active: 40, total: 57, reserved: 0}), "unit", fresh).blocked, true);
  assert.equal(placementBudget(runtime({active: 60, total: 10, reserved: 0}), "unit", fresh).blocked, true);
  // One soldier of room keeps the button on; the text still says who decides.
  const room = placementBudget(runtime({active: 50, total: 48, reserved: 6}), "unit", fresh);
  assert.deepEqual(room, {blocked: false,
    text: "AI budget: 56 of 57 soldiers before the placement line. The game still decides."});
  // Vehicles are placed empty and objects are not AI: never paused by the AI budget, no budget text.
  for (const kind of ["vehicle", "prop", "component", "", undefined, "constructor", "__proto__"]) {
    assert.deepEqual(placementBudget(runtime({active: 64, total: 64, reserved: 9}), kind, fresh), {blocked: false, text: ""});
  }
});

test("the pre-check fails open: an older peer, Core or report keeps Place in game as it was", () => {
  const atLine = runtime({active: 57, total: 57});
  const open = {blocked: false, text: ""};
  // An older middleware or Core: no read model, no runtime, or no ledger.
  for (const value of [null, undefined, {}, [], "full", runtime({}, {ledger: null}), runtime({}, {ledger: []})]) {
    assert.deepEqual(placementBudget(value, "squad", fresh), open);
  }
  // A Core that does not advertise the ledger, or a hello-stage report.
  assert.deepEqual(placementBudget(runtime({active: 57}, {capabilities: ["facts"]}), "squad", fresh), open);
  assert.deepEqual(placementBudget(runtime({active: 57}, {capabilities: "ledger"}), "squad", fresh), open);
  assert.deepEqual(placementBudget(runtime({active: 57}, {stage: "hello"}), "squad", fresh), open);
  assert.deepEqual(placementBudget(runtime({active: 57}, {version: 2}), "squad", fresh), open);
  assert.deepEqual(placementBudget(runtime({active: 57, census_age_s: 71}), "squad", fresh), open);
  // Stale or unreachable game, stale or missing read: never a guessed pause.
  for (const context of [{...fresh, age: 75}, {...fresh, age: null}, {...fresh, age: -1}, {...fresh, offline: true},
    {...fresh, fetchedAge: 75}, {...fresh, fetchedAge: Infinity}, {...fresh, fetchedAge: -1},
    {...fresh, reportAge: 69}, {...fresh, reportAge: "4"}, {}]) {
    assert.deepEqual(placementBudget(atLine, "squad", context), open, JSON.stringify(context));
  }
  // A malformed or out-of-range number is not reported data.
  for (const ledger of [{active: "57"}, {total: 57.5}, {reserved: -1}, {line_other: 4097}, {line_other: null},
    {active: true}, {total: undefined}]) {
    assert.deepEqual(placementBudget(runtime({active: 57, total: 57, ...ledger}), "squad", fresh), open, JSON.stringify(ledger));
  }
});

// A minimal DOM, built from the real Assets fragment, enough to drive the controller without a browser.
function harness({opening, place, age = 4, offline = false} = {}) {
  class Element {
    constructor(tag = "div", id = "") {
      const names = new Set();
      Object.assign(this, {tagName: tag.toUpperCase(), id, children: [], listeners: {}, dataset: {}, attributes: {},
        textContent: "", value: "", hidden: false, disabled: false, title: "", className: "", type: "", draggable: false,
        classList: {names, toggle: (name, on) => on ? names.add(name) : names.delete(name), add: name => names.add(name),
          remove: name => names.delete(name), contains: name => names.has(name)}});
    }
    addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
    async emit(type, event = {}) {
      for (const listener of this.listeners[type] || []) await listener({target: this, preventDefault() {}, ...event});
    }
    setAttribute(name, value) { this.attributes[name] = String(value); }
    getAttribute(name) { return this.attributes[name] ?? null; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    querySelectorAll() {
      const found = [];
      const walk = element => { for (const child of element.children) { if ("assetId" in child.dataset) found.push(child); walk(child); } };
      walk(this);
      return found;
    }
  }
  const fragment = fs.readFileSync(path.join(__dirname, "..", "middleware", "dashboard-placeables.html"), "utf8");
  const elements = new Map([...fragment.matchAll(/\sid="([^"]+)"/g)].map(([, id]) => [id, new Element("div", id)]));
  elements.set("asset-placement-marker", new Element("circle", "asset-placement-marker"));
  elements.get("asset-yaw").value = "0";
  const doc = new Element("document");
  doc.getElementById = id => elements.get(id) || null;
  doc.createElement = tag => new Element(tag);
  globalThis.document = doc;
  // A movable clock for the 10 s read interval; restored by done().
  const realNow = performance.now, clock = {shift: 0};
  performance.now = () => realNow.call(performance) + clock.shift;
  const calls = [];
  const state = {visible: true, configured: true, gameId: "arland", gameName: "Arland Conflict", ready: true,
    calibrated: true, terrainId: "arland", span: 4096, metersPerPixel: 2, age, offline};
  const catalog = {instance: "arland-browser-catalog-01", state: "ready", indexed: 3, total: 3, matched: 3, limited: false,
    map_id: "arland", bounds: [0, 0, 4096, 4096], placements: [], items: [
      {asset_id: 0, name: "FIA rifle squad", kind: "squad", placeable: true, source: "FIA", resource: "{01}Prefabs/Squad.et"},
      {asset_id: 1, name: "Courier van", kind: "vehicle", placeable: true, source: "Civilian", resource: "{02}Prefabs/Van.et"},
      {asset_id: 2, name: "FIA rifleman", kind: "unit", placeable: true, source: "FIA", resource: "{03}Prefabs/Man.et"},
    ]};
  const request = async (field, method = "GET", payload) => {
    calls.push({field, method, payload, gameId: state.gameId});
    if (field === "placeables-search") return structuredClone(catalog);
    if (field === "placeables-place") return place ? place() : {status: "queued"};
    if (field === "opening") {
      const view = typeof opening === "function" ? await opening() : opening;
      if (view instanceof Error) throw view;
      return structuredClone(view);
    }
    throw new Error("Request not permitted");
  };
  const svg = new Element("svg", "battle-map");
  const controller = library.mount({svg, pointAt: (x, y) => ({x, y}), getState: () => state, request, scheduleDraw() {}});
  const el = id => elements.get(id);
  const settle = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); };
  const choose = async assetId => {
    const row = el("asset-results").querySelectorAll().find(button => button.dataset.assetId === String(assetId));
    await row.emit("click");
    await settle();
    el("asset-east").value = "2000";
    el("asset-north").value = "1800";
    await el("asset-east").emit("input");
  };
  const done = () => { controller.reset(); delete globalThis.document; performance.now = realNow; };
  return {controller, calls, el, state, catalog, settle, choose, done, clock,
    openingReads: () => calls.filter(call => call.field === "opening").length};
}

const openingView = (ledger, extra = {}) => ({mode: {mode: "maintain", source: "env", set_at: 1, revision: 3},
  runtime: runtime(ledger, {terrain_id: "arland", scenario_id: "conflict", ...extra}), opening: null, profile: null});

test("the Assets pane greys out Place in game at the game's placement line and says the game still decides", async () => {
  const h = harness({opening: openingView({active: 52, total: 50, reserved: 5})});
  try {
    h.controller.sync();
    await h.settle();
    await h.choose(0);
    assert.equal(h.openingReads(), 1, "an AI asset reads the game's budget once");
    assert.equal(h.el("asset-submit").disabled, true);
    assert.match(h.el("asset-placement-map-help").textContent, /^Pick a point on the map.*Paused: the game reports 57 AI soldiers/);
    assert.match(h.el("asset-submit").title, /The game still decides/);
    await h.el("asset-placement").emit("submit");
    assert.equal(h.calls.filter(call => call.field === "placeables-place").length, 0, "no request over the line");
    // The same budget never pauses a vehicle, and choosing one asks nothing more.
    await h.choose(1);
    assert.equal(h.el("asset-submit").disabled, false);
    assert.equal(h.el("asset-submit").title, "");
    assert.doesNotMatch(h.el("asset-placement-map-help").textContent, /budget|Paused/);
    // A rifleman within 10 s reuses the last read instead of asking again; after 10 s the budget is read again.
    await h.choose(2);
    assert.equal(h.openingReads(), 1);
    assert.equal(h.el("asset-submit").disabled, true);
    h.clock.shift += 10001;
    await h.choose(0);
    assert.equal(h.openingReads(), 2);
    assert.equal(h.el("asset-submit").disabled, true);
  } finally {
    h.done();
  }
});

test("Place in game stays enabled with room in the budget, for an old peer, and without a fresh report", async () => {
  const cases = [
    ["room in the budget", {opening: openingView({active: 30, total: 28, reserved: 2})}, /AI budget: 32 of 57 soldiers/],
    ["old peer behind a new hub", {opening: new Error("Field view failed upstream (HTTP 404)")}, null],
    ["old hub", {opening: new Error("Unknown field view")}, null],
    ["Core 1.0.14: no runtime", {opening: {mode: {mode: "maintain"}, runtime: null, last_runtime: {build: "1.0.14"}}}, null],
    ["explicitly absent runtime wins over the alias", {opening: {runtime: null,
      core_runtime: openingView({active: 57}).runtime}}, null],
    ["another terrain's ledger", {opening: openingView({active: 57}, {terrain_id: "everon"})}, null],
    ["old Readiness report in otherwise fresh dashboard", {opening: {...openingView({active: 57}), report_age_s: 75}}, null],
    ["no ledger capability", {opening: openingView({active: 57, total: 57}, {capabilities: ["facts"]})}, null],
    ["stale game report", {opening: openingView({active: 57, total: 57}), age: 80}, null],
    ["unreachable game", {opening: openingView({active: 57, total: 57}), offline: true}, null],
  ];
  for (const [name, options, text] of cases) {
    const h = harness(options);
    try {
      h.controller.sync();
      await h.settle();
      await h.choose(0);
      assert.equal(h.el("asset-submit").disabled, false, name);
      assert.equal(h.el("asset-submit").title, "", name);
      const help = h.el("asset-placement-map-help").textContent;
      if (text) assert.match(help, text, name);
      else assert.equal(help, "Pick a point on the map or enter coordinates below.", name);
      await h.el("asset-placement").emit("submit");
      await h.settle();
      assert.equal(h.calls.filter(call => call.field === "placeables-place").length, 1, name + " still places");
      if (options.opening instanceof Error) {
        // An older middleware is asked once, not every 10 s while the pane stays open.
        h.clock.shift += 60000;
        await h.choose(2);
        assert.equal(h.openingReads(), 1, name);
      }
    } finally {
      h.done();
    }
  }
});

test("a fresh dashboard snapshot cannot extend an older Assets budget sample", async () => {
  const h = harness({age: 66, opening: openingView({active: 57})});
  try {
    h.controller.sync();
    await h.settle();
    await h.choose(0);
    assert.equal(h.el("asset-submit").disabled, true);
    h.clock.shift += 6000;
    h.state.age = 1;
    h.controller.sync();
    assert.equal(h.el("asset-submit").disabled, false, "the old report and its census aged out");
    assert.equal(h.el("asset-submit").title, "");
  } finally { h.done(); }
});

test("a late budget read cannot survive a catalog restart, game switch or loss of access", async () => {
  for (const change of ["catalog", "game", "access"]) {
    let finishOld, read = 0;
    const oldRead = new Promise(resolve => { finishOld = resolve; });
    const h = harness({opening: () => ++read === 1 ? oldRead : openingView({active: 10})});
    try {
      h.controller.sync();
      await h.settle();
      await h.choose(0);
      if (change === "catalog") {
        h.catalog.instance = "arland-browser-catalog-02";
        await h.controller.refresh();
      } else if (change === "game") {
        h.state.gameId = "other-arland";
        h.controller.sync();
      } else {
        h.state.configured = false;
        h.controller.sync();
        assert.equal(h.el("asset-placement").hidden, true);
        assert.equal(h.el("asset-results").children.length, 0);
        await h.el("asset-placement").emit("submit");
        assert.ok(!h.calls.some(call => call.field === "placeables-place"));
        h.state.configured = true;
        h.controller.sync();
      }
      await h.settle();
      assert.equal(h.el("asset-placement").hidden, true, change);
      await h.choose(2);
      assert.equal(h.openingReads(), 2, change);
      finishOld(openingView({active: 57}));
      await h.settle();
      assert.equal(h.el("asset-submit").disabled, false, change);
      assert.match(h.el("asset-placement-map-help").textContent, /AI budget: 10 of 57 soldiers/, change);
      assert.equal(h.calls.filter(call => call.field === "opening").at(-1).gameId, h.state.gameId);
    } finally { h.done(); }
  }
});

test("a placement receipt after hiding and reopening Assets cannot clear the new preview", async () => {
  let finishPlacement;
  const h = harness({place: () => new Promise(resolve => { finishPlacement = resolve; })});
  try {
    h.controller.sync();
    await h.settle();
    await h.choose(1);
    const write = h.el("asset-placement").emit("submit");
    assert.ok(finishPlacement, "the original write was issued before hiding");
    h.state.visible = false;
    h.controller.sync();
    h.state.visible = true;
    h.controller.sync();
    await h.settle();
    await h.choose(2);
    finishPlacement({status: "queued"});
    await write;
    assert.equal(h.el("asset-selected").textContent, "FIA rifleman");
    assert.equal(h.el("asset-placement").hidden, false);
    assert.equal(h.el("asset-submit").disabled, false);
    assert.doesNotMatch(h.el("asset-status").textContent, /Courier van queued/);
  } finally { h.done(); }
});
