"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const map = require("../middleware/tactical-map.js");

const read = name => fs.readFileSync(path.join(__dirname, "..", "middleware", name), "utf8");
const track = (key, group, x = 1000, y = 1000) => ({key, group, x, y, east: x, north: 4096 - y, name: key, kind: "friendly"});
const gameState = (overrides = {}) => ({
  ready: true, span: 4096, metersPerPixel: 4, gameId: "arland", gameName: "Arland Conflict", terrainId: "arland",
  sessionId: "s1", authorActive: false, canOrder: true,
  tracks: [track("friendly:id:a", "a"), track("enemy:id:b", "b", 2000, 2000), track("player:id:1", undefined, 3000, 3000)],
  intel: {live: {session_id: "s1", terrain_id: "arland", groups: ["a", "b"], orders: ["move", "defend", "patrol"]}, orders: []},
  ...overrides,
});
const keys = ["friendly:id:a", "enemy:id:b", "player:id:1"];

test("converts the north-up projection to game east and north", () => {
  assert.deepEqual(map.toWorld({x: 10.04, y: 96}, 4096), {x: 10, z: 4000});
  assert.deepEqual(map.toProjected({x: 10, z: 4000}, 4096), {x: 10, y: 96});
  assert.equal(map.toWorld({x: -1, y: 10}, 4096), null);
  assert.equal(map.toWorld({x: 10, y: 4097}, 4096), null);
});

test("mirrors the middleware destination padding", () => {
  assert.equal(map.destinationProblem("move", 1, 4095, 4096), "");
  assert.match(map.destinationProblem("move", .9, 10, 4096), /1 m/);
  assert.equal(map.destinationProblem("patrol", 150, 3946, 4096), "");
  assert.match(map.destinationProblem("patrol", 149.9, 500, 4096), /150 m/);
  assert.match(map.destinationProblem("move", NaN, 5, 4096), /Choose/);
});

test("keeps selection separate from what can be commanded", () => {
  const found = map.eligibility(gameState(), [...keys, "enemy:id:gone"]);
  assert.deepEqual([found.selected, found.hidden, found.ineligible, found.groups], [4, 1, 1, ["a", "b"]]);
  assert.deepEqual(map.eligibility(gameState({canOrder: false}), keys).groups, []);
  assert.deepEqual(map.eligibility(gameState({sessionId: "s2"}), keys).groups, []);
  assert.deepEqual(map.eligibility(gameState({intel: undefined}), keys).groups, []);
  const queued = gameState();
  queued.intel.orders = [{id: "1", group_id: "a", session_id: "s1", terrain_id: "arland", state: "queued"}];
  const busy = map.eligibility(queued, keys);
  assert.deepEqual([busy.groups, busy.busy], [["b"], ["a"]]);
});

test("builds the scoped payload and never truncates a large selection", () => {
  const plan = map.planOrder(gameState(), keys, "patrol", 500.04, 600);
  assert.deepEqual(plan.payload, {session_id: "s1", terrain_id: "arland", group_ids: ["a", "b"], order: "patrol", x: 500, z: 600});
  const text = map.confirmationText("Arland Conflict", plan);
  assert.match(text, /Patrol on Arland Conflict for 2 eligible groups \(a, b\) at E 500 m · N 600 m/);
  assert.match(text, /1 selected track not commandable/);

  const many = Array.from({length: 13}, (_, index) => "g" + index);
  const crowded = gameState({tracks: many.map(id => track(id, id))});
  crowded.intel.live.groups = many;
  const over = map.planOrder(crowded, many, "move", 500, 500);
  assert.equal(over.payload, null);
  assert.equal(over.groups.length, 13);
  assert.match(over.problem, /at most 12/);
  crowded.intel.orders = [{id: "q", group_id: "other", session_id: "s1", terrain_id: "arland", state: "queued"}];
  assert.match(map.planOrder(crowded, many.slice(0, 12), "move", 500, 500).problem, /room for 11/);
});

test("splits receipts by scope and state", () => {
  const row = (id, state, session = "s1") => ({id, state, group_id: id, session_id: session, terrain_id: "arland"});
  const state = gameState();
  state.intel.orders = [row("1", "dispatched"), row("2", "queued"), row("3", "stale"), row("4", "queued", "old")];
  const split = map.receiptsFor(state, [row("1", "queued"), row("5", "queued")]);
  assert.deepEqual(split.queued.map(item => item.id).sort(), ["2", "5"]);
  assert.deepEqual(split.dispatched.map(item => item.id), ["1"]);
  assert.deepEqual(split.ended.map(item => item.id), ["3"]);
});

test("replaces, adds, toggles and box selects", () => {
  let selection = map.applySelection({keys: [], primary: ""}, "a");
  selection = map.applySelection(selection, "b", {add: true});
  assert.deepEqual(selection, {keys: ["a", "b"], primary: "b"});
  selection = map.applySelection(selection, "b", {toggle: true});
  assert.deepEqual(selection, {keys: ["a"], primary: "a"});
  assert.deepEqual(map.applySelection(selection, "c"), {keys: ["c"], primary: "c"});
  assert.deepEqual(map.applySelection(selection, ""), {keys: [], primary: ""});
  assert.deepEqual(map.tracksInBox(gameState().tracks, {x: 2100, y: 2100}, {x: 900, y: 900}), keys.slice(0, 2));
});

test("fragment matches the module and respects the nonce policy", () => {
  const html = read("tactical-map.html"), source = read("tactical-map.js");
  const names = /const ui = Object\.fromEntries\(\[([^\]]+)\]/.exec(source)[1].match(/[a-z]+/g);
  const ids = [...html.matchAll(/\sid="([^"]+)"/g)].map(match => match[1]);
  for (const name of names) assert.ok(ids.includes("tm-" + name), "missing #tm-" + name);
  assert.equal(new Set(ids).size, ids.length);
  assert.doesNotMatch(html, /\sstyle=|\son[a-z]+=|<script|<style/i);
  assert.doesNotMatch(source, /<\/script|innerHTML|setAttribute\("style"/i);
});

// A minimal DOM, enough to drive the controller without a browser.
function harness() {
  class Element {
    constructor(tag = "div") {
      Object.assign(this, {tagName: tag.toUpperCase(), children: [], listeners: {}, dataset: {}, style: {},
        attributes: {}, textContent: "", value: "", hidden: false, disabled: false});
    }
    get valueAsNumber() { return this.value === "" ? NaN : Number(this.value); }
    addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
    async emit(type, event = {}) {
      const full = {target: this, button: 0, pointerId: 1, detail: 1, preventDefault() {}, ...event};
      await Promise.all((this.listeners[type] || []).map(listener => listener(full)));
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    contains(other) { return other === this || this.children.some(child => child.contains?.(other)); }
    querySelector(selector) { return selector === "#tactical-overlay" ? this.overlay : null; }
    querySelectorAll() { return []; }
    getBoundingClientRect() { return {left: 0, top: 0, right: 800, bottom: 800, width: 800, height: 800}; }
    focus() {}
  }
  const elements = new Map();
  const doc = new Element(), view = new Element(), svg = new Element("svg");
  view.performance = performance;
  view.innerWidth = view.innerHeight = 1000;
  doc.defaultView = view;
  doc.createElement = tag => new Element(tag);
  doc.createElementNS = (_, tag) => new Element(tag);
  doc.getElementById = id => {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  };
  svg.ownerDocument = doc;
  svg.overlay = new Element("g");
  const calls = {posted: [], pans: [], selections: [], refreshes: 0, authored: []};
  const host = {state: gameState(), reply: async () => ({orders: []})};
  const el = name => doc.getElementById("tm-" + name);
  el("kind").value = "move";
  const controller = map.mount({
    svg, getState: () => host.state, pointAt: (x, y) => ({x: x * 4, y: y * 4}),
    panBy: (x, y) => calls.pans.push([x, y]), setPosition() {}, scheduleDraw() {},
    onSelection: key => calls.selections.push(key),
    onAuthorPoint: point => { calls.authored.push(point); return true; },
    queueOrders: payload => { calls.posted.push(payload); return host.reply(payload); },
    refreshOrders: async () => { calls.refreshes++; },
  });
  const marker = key => ({closest: () => ({dataset: {track: key}})});
  const background = {closest: () => null};
  const drag = async (from, to, target = background, extra = {}) => {
    await svg.emit("pointerdown", {target, clientX: from[0], clientY: from[1], ...extra});
    await svg.emit("pointermove", {target, clientX: to[0], clientY: to[1], ...extra});
    await svg.emit("pointerup", {target, clientX: to[0], clientY: to[1], ...extra});
  };
  const click = async (at, target = background, extra = {}) => {
    await svg.emit("pointerdown", {target, clientX: at[0], clientY: at[1], ...extra});
    await svg.emit("pointerup", {target, clientX: at[0], clientY: at[1], ...extra});
  };
  return {controller, host, calls, el, svg, doc, drag, click, marker, background,
    confirm: () => el("order").emit("submit")};
}

test("dragging a group stages a move and only confirmation sends it", async () => {
  const h = harness();
  await h.drag([250, 250], [100, 100], h.marker("friendly:id:a"));
  assert.equal(h.controller.isSelected("friendly:id:a"), true);
  assert.equal(h.el("order").hidden, false);
  assert.match(h.el("review").textContent, /Move on Arland Conflict for 1 eligible group \(a\) at E 400 m · N 3696 m/);
  assert.equal(h.calls.posted.length, 0);
  await h.confirm();
  assert.deepEqual(h.calls.posted, [{session_id: "s1", terrain_id: "arland", group_ids: ["a"], order: "move", x: 400, z: 3696}]);
  assert.equal(h.calls.refreshes, 1);
  assert.equal(h.el("order").hidden, true);
});

test("pans by default, box selects with Shift and gives plain clicks to authoring", async () => {
  const h = harness();
  await h.drag([10, 10], [40, 30]);
  assert.deepEqual(h.calls.pans, [[30, 20]]);
  await h.drag([200, 200], [600, 600], h.background, {shiftKey: true});
  assert.deepEqual(keys.map(h.controller.isSelected), [true, true, false]);
  await h.click([750, 750], h.marker("player:id:1"), {ctrlKey: true});
  assert.equal(h.controller.isSelected("player:id:1"), true);
  h.host.state = gameState({authorActive: true});
  await h.click([20, 30]);
  assert.deepEqual(h.calls.authored, [{x: 80, y: 120}]);
  // A scripted click without pointer events still selects.
  await h.svg.emit("click", {target: h.marker("enemy:id:b"), detail: 0});
  assert.deepEqual(keys.map(h.controller.isSelected), [false, true, false]);
});

test("a changed group list must be reviewed again before sending", async () => {
  const h = harness();
  h.controller.select("friendly:id:a");
  h.controller.select("enemy:id:b", {add: true});
  await h.el("destination").emit("click");
  await h.click([100, 100]);
  assert.match(h.el("review").textContent, /2 eligible groups/);
  h.host.state = gameState();
  h.host.state.intel.live.groups = ["a"];
  // The host refreshes as soon as its data changes, which updates the preview on screen.
  h.controller.refresh();
  await h.confirm();
  assert.equal(h.calls.posted.length, 0);
  assert.match(h.el("status").textContent, /changed/);
  assert.match(h.el("review").textContent, /1 eligible group \(a\)/);
  await h.confirm();
  assert.deepEqual(h.calls.posted.map(payload => payload.group_ids), [["a"]]);
});

test("a preview that turns invalid and then differs still needs a second look", async () => {
  const h = harness();
  h.controller.select("friendly:id:a");
  h.controller.select("enemy:id:b", {add: true});
  await h.el("destination").emit("click");
  await h.click([100, 100]);
  h.host.state = gameState({canOrder: false});
  h.controller.refresh();
  h.host.state = gameState();
  h.host.state.intel.live.groups = ["b"];
  h.controller.refresh();
  await h.confirm();
  assert.equal(h.calls.posted.length, 0);
});

test("a session data reset forgets that game's selection and cached receipts", async () => {
  const h = harness();
  h.host.reply = async () => ({orders: [{id: "1", group_id: "a", session_id: "s1", terrain_id: "arland",
    order: "move", x: 400, z: 400, state: "queued"}]});
  await h.drag([250, 250], [100, 100], h.marker("friendly:id:a"));
  await h.confirm();
  assert.match(h.el("summary").textContent, /1 already queued/);
  h.controller.reset();
  h.controller.refresh();
  assert.equal(h.controller.isSelected("friendly:id:a"), false);
  assert.equal(h.el("receipts").children.length, 0);
});

test("a game switch reset keeps that game's selection for the return", () => {
  const h = harness();
  h.controller.select("friendly:id:a");
  h.host.state = gameState({gameId: "everon", sessionId: "", tracks: []});
  h.controller.reset();
  h.controller.refresh();
  h.host.state = gameState();
  h.controller.reset();
  h.controller.refresh();
  assert.equal(h.controller.isSelected("friendly:id:a"), true);
});

test("a game switch drops drafts and gestures and restores that game's selection", async () => {
  const h = harness();
  h.controller.select("friendly:id:a");
  await h.el("destination").emit("click");
  await h.click([100, 100]);
  h.host.state = gameState({gameId: "everon", sessionId: "e1", tracks: []});
  await h.confirm();
  assert.equal(h.calls.posted.length, 0);
  assert.equal(h.controller.isSelected("friendly:id:a"), false);
  assert.equal(h.el("order").hidden, true);

  h.host.state = gameState();
  h.controller.refresh();
  assert.equal(h.controller.isSelected("friendly:id:a"), true);
  assert.equal(h.el("order").hidden, true);

  await h.svg.emit("pointerdown", {target: h.marker("friendly:id:a"), clientX: 250, clientY: 250});
  h.host.state = gameState({sessionId: "s2"});
  await h.svg.emit("pointermove", {target: h.background, clientX: 100, clientY: 100});
  await h.svg.emit("pointerup", {target: h.background, clientX: 100, clientY: 100});
  assert.equal(h.el("order").hidden, true);
});

test("a late reply is not reported against another game", async () => {
  const h = harness();
  let finish;
  h.host.reply = () => new Promise(resolve => { finish = resolve; });
  await h.drag([250, 250], [100, 100], h.marker("friendly:id:a"));
  const sent = h.confirm();
  assert.match(JSON.stringify(h.el("receipts").children.map(block => block.dataset.state)), /pending/);
  h.host.state = gameState({gameId: "everon", gameName: "Everon", sessionId: "e1"});
  h.controller.refresh();
  finish({orders: [{id: "1"}]});
  await sent;
  assert.equal(h.el("status").textContent, "");
  assert.equal(h.calls.refreshes, 0);
  h.host.state = gameState();
  h.controller.refresh();
  assert.match(h.el("status").textContent, /Arland Conflict accepted 1 order/);
});

test("Escape cancels both the held pointer and its following synthetic click", async () => {
  const h = harness();
  const marker = h.marker("friendly:id:a");
  await h.svg.emit("pointerdown", {target: marker, clientX: 250, clientY: 250});
  await h.doc.emit("keydown", {key: "Escape", target: h.svg});
  await h.svg.emit("pointerup", {target: marker, clientX: 250, clientY: 250});
  await h.svg.emit("click", {target: marker, detail: 1});
  assert.equal(h.controller.isSelected("friendly:id:a"), false);
});

test("a rejection after switching away and back does not re-open an old destination", async () => {
  const h = harness();
  let reject;
  h.host.reply = () => new Promise((_, fail) => { reject = fail; });
  await h.drag([250, 250], [100, 100], h.marker("friendly:id:a"));
  const sent = h.confirm();
  h.host.state = gameState({gameId: "everon", sessionId: "e1"});
  h.controller.refresh();
  h.host.state = gameState();
  h.controller.refresh();
  h.controller.select("friendly:id:b");
  reject(new Error("Request did not land"));
  await sent;
  assert.match(h.el("status").textContent, /Request did not land/);
  assert.equal(h.el("order").hidden, true);
  assert.equal(h.controller.isSelected("friendly:id:b"), true);
});

test("a rejected order keeps the preview, and Escape or reset discards it", async () => {
  const h = harness();
  h.host.reply = async () => { throw new Error("The map order queue is full."); };
  await h.drag([250, 250], [100, 100], h.marker("friendly:id:a"));
  await h.confirm();
  assert.match(h.el("status").textContent, /queue is full/);
  assert.equal(h.el("order").hidden, false);
  assert.equal(h.el("x").value, "400");
  await h.doc.emit("keydown", {key: "Escape", target: h.svg});
  assert.equal(h.el("order").hidden, true);
  assert.equal(h.controller.isSelected("friendly:id:a"), true);
  h.host.state = gameState({gameId: "", ready: false});
  h.controller.reset();
  h.host.state = gameState();
  h.controller.refresh();
  assert.equal(h.controller.isSelected("friendly:id:a"), false);
});
