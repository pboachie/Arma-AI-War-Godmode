"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const {mount, contentLabel, toSvg, toWorld} = require("../middleware/dashboard-author.js");

const source = name => fs.readFileSync(path.join(__dirname, "..", "middleware", name), "utf8");
const html = source("dashboard-author.html");
const script = source("dashboard-author.js");

// Only what the module touches. IDs come from the real fragment.
class Element {
  constructor(tag, id = "") {
    this.tag = tag;
    this.id = id;
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.listeners = {};
    this.textContent = "";
  }
  get valueAsNumber() { return this.value.trim() === "" ? NaN : Number(this.value); }
  setAttribute(name, value) { this.attributes[name] = value; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  focus() {}
  emit(type, target = this) { return this.listeners[type]?.({target, preventDefault() {}}); }
}

const text = element => element.textContent + element.children.map(text).join(" ");
const settle = () => new Promise(resolve => setImmediate(resolve));

function harness(overrides = {}) {
  const ids = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], new Element("div", match[1])]));
  ids.set("author-layer", new Element("g", "author-layer"));
  const doc = {
    activeElement: null,
    getElementById: id => ids.get(id) || null,
    createElement: tag => new Element(tag),
    createElementNS: (_, tag) => new Element(tag),
  };
  const svg = new Element("svg", "battle-map");
  svg.ownerDocument = doc;
  const state = {active: true, ready: true, terrainId: "everon", terrainName: "Everon", span: 12800,
    metersPerPixel: 10, gameId: "alpha", gameName: "Alpha", sessionId: "match-a", canActivate: true, ...overrides};
  const calls = [], centered = [];
  const author = mount({
    svg,
    getState: () => ({...state}),
    request: (action, method = "GET", payload) => new Promise((resolve, reject) => {
      calls.push({action, method, payload, resolve, reject});
    }),
    scheduleDraw: () => {},
    centerOn: point => centered.push(point),
  });
  const el = id => ids.get(id);
  return {
    author, state, calls, centered, el, svg,
    last: () => calls.at(-1),
    list: () => text(el("draft-list")),
    painted: () => text(el("author-layer")),
    buttons: () => Object.fromEntries(el("author-actions").children.map(b => [b.dataset.authorAction, b])),
    open: index => el("draft-list").children[index].children[0].emit("click"),
    input: id => el("author-form").emit("input", el(id)),
    optIn(checked) {
      el("show-secrets").checked = checked;
      void el("show-secrets").emit("change");
    },
  };
}

const live = {terrain_id: "everon", session_id: "match-a", calibrated: true};
const draft = (id, extra = {}, node = {}) => ({
  node_id: id, terrain_id: "everon", draft_revision: 3, stage: null, delivery: null, runtime: null, ...extra,
  node: {kind: "hold_zone", faction: "US", title: "Title " + id, briefing: "Brief " + id, x: 4000, z: 9000,
    radius_m: 25, duration_s: 30, timeout_s: 900, ...node},
});
const secret = draft("secret", {}, {kind: "hidden_discovery", title: "Classified cache", briefing: "Classified words"});
const publicView = (drafts = [draft("pub")]) => ({live, drafts});

async function loaded(overrides, view = publicView()) {
  const h = harness(overrides);
  void h.author.sync();
  h.last().resolve(view);
  await settle();
  return h;
}

async function loadedSecret() {
  const h = await loaded();
  h.optIn(true);
  assert.equal(h.last().action, "secrets");
  h.last().resolve(publicView([draft("pub"), secret]));
  await settle();
  return h;
}

function assertNothingPrivate(h) {
  const everything = [h.list(), h.painted(), h.el("draft-title").value, h.el("draft-briefing").value,
    h.el("author-status").textContent].join(" ");
  assert.doesNotMatch(everything, /Classified/);
  assert.equal(h.el("show-secrets").checked, false);
}

test("fragment, script and styles can be embedded as-is", () => {
  const looked = [...script.matchAll(/byId\("([^"]+)"\)/g)].map(match => match[1]);
  const fields = [...script.match(/const FIELDS = \{([\s\S]*?)\};/)[1].matchAll(/"([^"]+)"/g)].map(match => match[1]);
  for (const id of new Set([...looked, ...fields])) {
    if (id !== "author-layer") assert.ok(html.includes('id="' + id + '"'), "missing #" + id);
  }
  assert.doesNotMatch(script, /innerHTML|outerHTML|insertAdjacentHTML|fetch\(|XMLHttpRequest|localStorage/);
  assert.doesNotMatch(html, /<script|<style|\sstyle=|\son\w+=|id="view-author"/i);
  for (const part of [html, script, source("dashboard-author.css")]) assert.doesNotMatch(part, /GODMODE_|<\/script|<\/style/i);
});

test("coordinates and labels match the canonical map and native outcomes", () => {
  assert.deepEqual(toSvg(4000, 9000, 12800), {x: 4000, y: 3800});
  assert.deepEqual(toWorld({x: 4000, y: 3800}, 12800), {east: 4000, north: 9000});
  assert.equal(toSvg(4097, 0, 4096), null);
  assert.equal(toWorld({x: -1, y: 5}, 4096), null);
  assert.equal(toWorld({x: NaN, y: 5}, 4096), null);
  assert.equal(contentLabel({delivery: {state: "sent"}}, live), "Queued · awaiting game");
  assert.equal(contentLabel({...secret, runtime: {state: "completed"}}, live), "Discovered");
});

test("places, saves to the shown game, and never overwrites the form on refresh", async () => {
  const h = await loaded();
  assert.match(h.el("author-write-game").textContent, /Alpha · alpha · Everon/);
  assert.match(h.list(), /Title pub.*Draft/);
  assert.equal(h.author.place({x: -5, y: 10}), false);
  assert.equal(h.author.place({x: 1234.56, y: 800}), true);
  assert.equal(h.el("draft-x").value, "1234.6");
  assert.equal(h.el("draft-z").value, "12000");
  h.el("draft-title").value = "  Hold   the pier ";
  h.el("draft-kind").value = "hold_zone";
  h.input("draft-title");
  h.author.draw();
  const group = h.el("author-layer").children.at(-1);
  assert.equal(group.attributes.transform, "translate(1234.6 800)");
  assert.equal(group.children[1].attributes.r, "25");
  assert.equal(group.children[2].attributes.r, "45");

  void h.el("author-form").emit("submit");
  const save = h.last();
  assert.deepEqual([save.action, save.method], ["drafts", "POST"]);
  assert.equal(save.payload.terrain_id, "everon");
  assert.equal(save.payload.node_id, null);
  assert.equal(save.payload.draft_revision, 0);
  assert.equal(save.payload.node.title, "Hold the pier");
  assert.equal(save.payload.node.x, 1234.6);
  assert.equal(h.el("author-fields").disabled, true);
  void h.el("author-form").emit("submit");
  assert.equal(h.calls.filter(call => call.method === "POST").length, 1);

  const saved = draft("new", {draft_revision: 1}, {title: "Hold the pier"});
  save.resolve(saved);
  await settle();
  h.last().resolve(publicView([saved]));
  await settle();
  assert.match(h.el("author-status").textContent, /^Draft saved/);
  assert.equal(h.el("author-fields").disabled, false);

  h.el("draft-title").value = "Typing";
  h.input("draft-title");
  void h.author.refresh();
  h.last().resolve(publicView([saved]));
  await settle();
  assert.equal(h.el("draft-title").value, "Typing");
  assert.equal(h.buttons().activate.disabled, true, "unsaved edits cannot go live");
});

test("live actions need the host and content to agree on one fresh session", async () => {
  for (const [overrides, enabled] of [[{}, true], [{canActivate: false}, false], [{sessionId: "match-b"}, false]]) {
    const h = await loaded(overrides);
    h.open(0);
    assert.deepEqual(h.centered, [{x: 4000, y: 3800}]);
    assert.equal(h.buttons().activate.disabled, !enabled);
    assert.equal(h.buttons().stage.disabled, false);
  }
  const h = await loaded();
  h.open(0);
  const activate = h.buttons().activate;
  h.state.canActivate = false;
  void activate.emit("click");
  assert.equal(h.calls.length, 1, "a snapshot that went stale after render blocks the write");
  h.state.canActivate = true;
  void h.author.sync();
  void h.buttons().activate.emit("click");
  assert.deepEqual(h.last().payload,
    {terrain_id: "everon", node_id: "pub", draft_revision: 3, action: "activate", session_id: "match-a"});
  h.last().resolve({node_id: "pub", status: "queued"});
  await settle();
  h.last().resolve(publicView([draft("pub", {delivery: {state: "queued", session_id: "match-a"}})]));
  await settle();
  assert.equal(h.el("author-status").textContent, "Queued. Waiting for the game to confirm.");
  assert.match(h.list(), /Queued · awaiting game/);
  assert.deepEqual(h.buttons(), {});
});

test("stage and delete work without a live session, and rejection reasons stay visible", async () => {
  const rejected = draft("pub", {delivery: {state: "rejected", reason: "zone_in_water", session_id: "old"}});
  const h = await loaded({canActivate: false, sessionId: ""}, publicView([rejected]));
  assert.match(h.list(), /Game rejected · zone in water/);
  h.open(0);
  void h.buttons().delete.emit("click");
  assert.equal(h.last().payload.session_id, null);
  h.last().resolve({node_id: "pub", status: "deleted"});
  await settle();
  h.last().resolve(publicView([]));
  await settle();
  assert.equal(h.el("author-status").textContent, "Draft deleted.");
  assert.equal(h.el("draft-title").value, "");
});

test("unready or unsupported terrain cannot be authored", async () => {
  for (const overrides of [{ready: false}, {terrainId: "kolguyev"}, {gameId: ""}]) {
    const h = harness(overrides);
    void h.author.sync();
    assert.equal(h.calls.length, 0);
    assert.equal(h.author.place({x: 10, y: 10}), false);
    assert.equal(h.el("author-fields").disabled, true);
    assert.equal(h.svg.dataset.authorPlace, "false");
  }
});

test("a map that becomes ready after sync accepts a pin and then loads drafts", async () => {
  const h = harness({ready: false});
  void h.author.sync();
  assert.equal(h.calls.length, 0);
  h.state.ready = true;
  assert.equal(h.author.place({x: 100, y: 200}), true);
  assert.equal(h.el("draft-x").value, "100");
  void h.author.sync();
  assert.equal(h.last().action, "content");
  h.last().resolve(publicView());
  await settle();
  assert.match(h.list(), /Title pub/);
  assert.equal(h.el("draft-x").value, "100");
});

const interruptions = {
  "lock or reset": h => h.author.reset(),
  "hiding Author": h => { h.state.active = false; void h.author.sync(); },
  "a game switch": h => { Object.assign(h.state, {gameId: "bravo", gameName: "Bravo"}); void h.author.sync(); },
  "a terrain switch": h => { Object.assign(h.state, {terrainId: "arland", span: 4096}); void h.author.sync(); },
  "a switch the host has not synced yet": h => { h.state.gameId = "bravo"; },
  "withdrawing the opt-in": h => h.optIn(false),
};

for (const [name, interrupt] of Object.entries(interruptions)) {
  test("a pending private read cannot repopulate after " + name, async () => {
    const h = await loaded();
    h.optIn(true);
    const pending = h.last();
    interrupt(h);
    pending.resolve(publicView([secret]));
    await settle();
    h.author.draw();
    assert.doesNotMatch(h.list() + h.painted(), /Classified/);
  });

  test("a pending private suggestion cannot repopulate after " + name, async () => {
    const h = await loadedSecret();
    h.open(1);
    assert.equal(h.el("draft-title").value, "Classified cache");
    void h.el("suggest-draft").emit("click");
    const pending = h.last();
    assert.equal(pending.action, "suggest");
    interrupt(h);
    const unsynced = name === "a switch the host has not synced yet";
    pending.resolve({origin: "local_template", node: secret.node});
    await settle();
    h.author.draw();
    if (unsynced) {
      assert.equal(h.painted(), "");
      void h.author.sync();
    }
    assertNothingPrivate(h);
  });
}

test("hiding Author clears an opened secret even after its template was changed", async () => {
  const h = await loadedSecret();
  h.open(1);
  h.el("draft-kind").value = "hold_zone";
  h.input("draft-kind");
  h.state.active = false;
  void h.author.sync();
  assertNothingPrivate(h);
});

test("a stale write neither lands in another game nor leaves it busy", async () => {
  const h = await loaded();
  h.open(0);
  void h.buttons().stage.emit("click");
  const stale = h.last();
  h.author.reset();
  Object.assign(h.state, {gameId: "bravo", gameName: "Bravo"});
  void h.author.refresh();
  h.last().resolve(publicView([draft("other")]));
  await settle();
  assert.equal(h.el("author-fields").disabled, false);
  const before = h.calls.length;
  stale.reject(new Error("Old game failure"));
  await settle();
  assert.equal(h.calls.length, before);
  assert.equal(h.el("author-status").textContent, "");
  assert.match(h.list(), /Title other/);
});

test("a public write still reports its outcome after leaving and returning", async () => {
  const h = await loaded();
  h.open(0);
  void h.buttons().stage.emit("click");
  const pending = h.last();
  h.state.active = false;
  void h.author.sync();
  h.state.active = true;
  void h.author.sync();
  assert.equal(h.el("author-fields").disabled, true, "still busy for the same scope");
  pending.resolve({node_id: "pub", status: "staged"});
  await settle();
  h.last().resolve(publicView([draft("pub", {stage: {after_session: "match-a"}})]));
  await settle();
  assert.equal(h.el("author-status").textContent, "Staged for the next matching session.");
  assert.ok(h.buttons().unstage);
});
