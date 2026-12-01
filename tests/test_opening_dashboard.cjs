"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const {mount, readOpening, openingView, openingAction, openingMapItems} = require("../middleware/dashboard-opening.js");

const source = name => fs.readFileSync(path.join(__dirname, "..", "middleware", name), "utf8");
const html = source("dashboard-opening.html");
const script = source("dashboard-opening.js");
const css = source("dashboard-opening.css");
const HOST_IDS = new Set(["opening-layer", "show-opening", "show-labels"]);   // dashboard.html owns these (WP-M13)

// Fixtures transcribed from WIRE_CONTRACT.md 2.2 and 3 (session, envelopes, the run 3 dossier of guard c5).
const SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4";
const NOW = 1764500000;
const runtime = (extra = {}) => ({
  version: 1, session_id: SESSION, build: "1.0.15", terrain_id: "everon", scenario_id: "ai_war_everon",
  host: "component", stage: "full", armed: true,
  capabilities: ["facts", "ledger", "census", "plan", "restore", "topup", "scale", "outcomes", "store", "hazard_query", "heal"],
  shed: 0,
  presence: {phase: "empty", connected: 0, deployed: 0, us: 0, ussr: 0, fia: 0, phase_s: 5400, empty_s: 5400, idle_s: 0,
    near_hostile: 0},
  facts: {ready: true, draw_unknown: false, restored: false, history_incomplete: false, player_faction: "us",
    post_faction: "ussr", hq_us: "base_hqnorth", hq_ussr: "base_hqsouth", native: "off", native_points: 37, tod_h: 9.5,
    night: false, weather: "clear"},
  bases: [
    {site_id: "base_hqnorth", owner: "us", spawn: true},
    {site_id: "base_hqsouth", owner: "ussr", spawn: false},
    {site_id: "base_longhill", owner: "fia", spawn: false},
  ],
  ledger: {mode: "guard", limit: 64, limit_source: "engine", active: 8, evictions: 0, dormancy: true, fps: 30, census_age_s: 4,
    total: 8, native: 0, scenario: 0, post: 8, command: 0, crew: 0, placement: 0, side_op: 0, dormant: 0, reserved: 0,
    vehicles: 0, line_post: 44, line_other: 57, reserve_native: 0, reserve_scenario: 0, denied_post: 0,
    would_deny_command: 0, would_deny_crew: 0, would_deny_placement: 0},
  ...extra,
});
const post = (row, extra = {}) => ({
  row, site_id: "cand_1650_5723", alt: 0, tier: 0, role: "roadblock", force: "sentry_team", state: "ready", reason: "",
  alive: 2, staffed: 2, planned: 2, hp_min: 100, hp_avg: 100, hp_30s: 100, blood_min: 100, bleeding: 0, incap: 0, bleed_s: 0,
  seed_s: 96, unseen_losses: 0, attrition: "none", restores: 0, budget_left: 3, next_restore_s: -1, topups: 0, latch: "",
  contact_s: -1, clear_s: -1, kills_player: 0, losses_other: 0, downs_near: 0, spawn_off_m: 0, heals: 0, treated: 0,
  prop_m: -1, wp: "full", ...extra,
});
// r02: four of four fit by the game's count, one member bleeding (shorter than bleed_s, so still counted fit).
const bleedingPost = post("r02", {site_id: "cand_1970_5527", force: "fire_team", role: "guard_post", alive: 4, staffed: 4,
  planned: 4, bleeding: 1, bleed_s: 12, prop_m: 6, wp: "no_turret", attrition: "spawn_injury", heals: 1});
const coreOpening = (extra = {}) => ({
  version: 1, session_id: SESSION, revision: 2,
  ack: {operation_id: "9d2179b148a8442da72688defad1f0c9", revision: 2, status: "applied", reason: ""},
  policy: {policy_id: "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", keeper: "maintain", ledger: "guard", max_tier: 2, empty_s: 150,
    redress_s: 900, tombstone_s: 3600, tombstone_m: 300, muster_s: 0, scale_s: 0, treat: 1, hazard_query: 1, clear_wire: 0,
    zones: 4},
  census: {digest: 1830291776, enumerated: 96, verdicts: 61, usable: 52, pending: 0, complete: true},
  plan: {plan_id: "7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", source: "wire", us_hq: "base_hqnorth", objective_site: "base_longhill",
    rows: 5, tier_live: 0, posts_live: 2, posts_ready: 2},
  episode: {seq: 1, state: "idle", first_deploy_s: -1, left_start_s: -1, band_muster: -1, band_peak: 0, peak_deployed: 0,
    window_s: 0, deployed_s: 0, populated_s: 0, fps_min: -1, player_downs: 0, downs_near: 0, foreign_near: 0, closed: ""},
  store: "ok", posts_total: 2, posts_offset: 0,
  posts: [post("r01"), bleedingPost],
  outcome_seq: 0, outcomes_dropped: 0, outcomes: [],
  losses: [{seq: 12, row: "r02", site_id: "cand_1970_5527", t_s: 1650, cause: "self", faction: "", player: "none",
    observer: false, phase: "empty", dormant: false, evictions: 0, active: 8, limit: 128, foreign_m: -1, drift_m: 3,
    hp_before: 94, blood_before: 14, bleed_s: 1090, incap_before: true, player_hurt: false}],
  timeline: [
    {row: "r02", t_s: 600, alive: 2, staffed: 1, hp_min: 94, blood_min: 94},
    {row: "r02", t_s: 5, alive: 2, staffed: 2, hp_min: 100, blood_min: 100},
    {row: "r02", t_s: 1290, alive: 2, staffed: 1, hp_min: 94, blood_min: 33},
    {row: "r02", t_s: 1650, alive: 1, staffed: 1, hp_min: 100, blood_min: 100},
  ],
  tombstones: [{site_id: "cand_2400_6100", x: 2400.5, z: 6100, r: 300, episode: 1, closes_since: 0, empty_since_close_s: 0}],
  ...extra,
});
const learning = (extra = {}) => ({
  mode: "on", store: "ok", store_bytes: 120000, store_limit_bytes: 921600, reward_version: 1, atlas_digest: 1830291776,
  generation: 3, forced_theme: "",
  draws: [{draw: "base_hqnorth",
    arms: [{arm: "roadblock_north", plays: 16, mean: 0.55, pi: 0.4, last_played: 12},
      {arm: "ambush_east", plays: 0, mean: 0.5, pi: 0.6, last_played: 0}],
    factors: [{factor: "flavour", value: "roadblock", plays: 9, effect: 0.05},
      {factor: "axis", value: "north_road", plays: 4, effect: -0.02, mdd: 0.2}],
    governor: [{band: 0, factor: 1}, {band: 1, factor: 0.75}]}],
  best_sites: [{site_id: "cand_1650_5723", role: "roadblock", value: 0.7, seeded: 5, contacted: 3, cleared: 2, lost_unseen: 0}],
  worst_sites: [{site_id: "cand_1970_5527", role: "guard_post", value: 0.2, seeded: 5, contacted: 0, cleared: 0, lost_unseen: 2}],
  bins: [{axis: "north_road", bin: 12, role: "roadblock", value: 0.6, seeded: 3}],
  reliability: [{site_id: "cand_1970_5527", reliability: 0.6, seeded_any: 5, lost_unseen: 1, site_hazard: 0, injury_seeds: 2}],
  quarantined: [{site_id: "cand_1970_5527", reason: "site_hazard", scope: "atlas", episodes_left: 20}],
  bans: [], pins: ["cand_1650_5723"],
  population: [{bucket: 0, solo: 3, small: 1, medium: 0, large: 0}],
  episodes: [{age_s: 3600, draw: "base_hqnorth", arm: "roadblock_north", band_peak: 1, peak_deployed: 3, reward: 0.62, source: "rules"}],
  ...extra,
});
const sites = [
  {site_id: "base_hqnorth", x: 4800, z: 11000, r: 120, kind: "base", label: "North main base"},
  {site_id: "base_hqsouth", x: 4600, z: 2600, r: 120, kind: "base", label: "South main base"},
  {site_id: "base_longhill", x: 5600, z: 7400, r: 80, kind: "base", label: "Long hill"},
  {site_id: "cand_1650_5723", x: 1650, z: 5723, r: 20, kind: "probe", label: "Road west"},
  {site_id: "cand_1970_5527", x: 1970, z: 5527, r: 20, kind: "post_authored", label: "Checkpoint west"},
];
const profile = (extra = {}) => ({terrain: "everon", scenario: "ai_war_everon", state: "degraded", checks: [
  {id: "runtime", state: "ok", reason: "", grade: "reported"},
  {id: "posts", state: "degraded", reason: "bleeding", grade: "reported"},
  {id: "bleeding", state: "degraded", reason: "bleeding", grade: "reported"},
], ...extra});
const payload = (extra = {}) => ({
  mode: {mode: "maintain", source: "dashboard", set_at: NOW - 600, revision: 4, stood_down: false},
  runtime: runtime(), opening: coreOpening(), profile: profile(),
  operation: {action: "plan", state: "applied", revision: 2, reason: "", at: NOW - 900, episode_kind: "opening"},
  decision: {theme: "roadblock_north", episode_kind: "opening", source: "rules",
    terms: [{name: "mean", value: 0.55}, {name: "bonus", value: 0.04}],
    slots: [{row: "r01", site_id: "cand_1650_5723", utility: 812, terms: [{name: "contact", value: 300}]}]},
  sites,
  zones: [{kind: "keep_clear", pos: "5200,7100", r: "150"}, {kind: "no_vehicle", x: 3000, z: 4000, r: 60}],
  starter: {state: "off", site: "", age_s: 0, ops_used: 0},
  learning: learning(),
  director_leased: null,
  log: [{at: NOW - 900, source: "rules", label: "Plan sent for the north draw", reason: "", state: "applied"},
    {at: NOW - 60, source: "operator", label: "Mode set to Maintain", reason: "", state: ""}],
  atlas: "ok", exchange: "paired", report_age_s: 5,
  ...extra,
});
const everon = {min_x: 0, min_z: 0, max_x: 12800, max_z: 12800};
const view = (data = payload(), settings = {}) => openingView(readOpening(data), {age: 5, now: NOW, ...settings});
const PRIVATE = /player_id|player_name|playerName|Alice|steam|identity_id|\bposition\b/;

test("fragment, script and styles can be embedded as-is", () => {
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  assert.equal(new Set(ids).size, ids.length, "fragment ids are unique");
  const looked = [...script.matchAll(/(?:byId|set|show|on)\("([a-z][a-z0-9-]+)"/g)].map(match => match[1]);
  for (const id of new Set(looked)) {
    if (!HOST_IDS.has(id) && !["opening-status", "opening-learning-status"].includes(id)) {
      assert.ok(ids.includes(id), "missing #" + id);
    }
  }
  for (const id of ["opening-status", "opening-learning-status"]) assert.ok(ids.includes(id));
  for (const id of HOST_IDS) assert.ok(!ids.includes(id), "#" + id + " belongs to dashboard.html");
  const forbidden = /<script src=|<link|innerHTML|outerHTML|insertAdjacentHTML|EventSource|localStorage|sessionStorage|fetch\(|XMLHttpRequest|setAttribute\("style"/;
  for (const part of [html, script, css]) {
    assert.doesNotMatch(part, forbidden);
    assert.doesNotMatch(part, /GODMODE_|<script|<style|<\/script|<\/style/i);   // the served page has one of each
  }
  assert.doesNotMatch(html, /<script|<style|\sstyle=|\son\w+=|id="view-opening"|class="side-pane"/i);
  assert.match(script, /const READ_FIELD = "opening";/);
  assert.match(script, /const WRITE_FIELD = "opening_action";/);
  assert.match(script, /globalThis\.AIWarDashboardOpening = api;/);
  assert.match(script, /if \(typeof module !== "undefined" && module\.exports\) module\.exports = api;/);
  // Every rule is scoped to the pane's own class prefix or the map layer.
  for (const rule of css.replace(/\/\*[\s\S]*?\*\//g, "").replace(/@media[^{]+\{/g, "").split("}")) {
    const selectors = rule.split("{")[0].trim();
    if (!selectors) continue;
    for (const selector of selectors.split(",")) assert.match(selector.trim(), /^(\.opening-|#opening-layer)/, selector);
  }
  assert.ok(html.includes("Planned does not mean spawned. A post is counted only after the game reports it."));
});

test("reads only whitelisted fields, caps every list and refuses an unrecognisable payload", () => {
  for (const bad of [null, [], "maintain", {}, {mode: "constructor"}, {mode: ["maintain"]}, {mode: {mode: "toString"}}]) {
    assert.equal(readOpening(bad), null);
  }
  const noisy = payload({
    runtime: runtime({player_id: 7, players: [{name: "Alice", position: [1, 2, 3]}]}),
    opening: coreOpening({posts: [post("r01", {player_id: 7, player_name: "Alice"}),
      ...Array.from({length: 40}, (_, index) => post("r" + String(index + 10), {site_id: "cand_" + index + "_1"}))]}),
    log: Array.from({length: 200}, (_, index) => ({at: index, source: "rules", label: "Row " + index, steam: "x"})),
    learning: learning({episodes: [{age_s: 60, arm: "a", reward: 0.5, player_name: "Alice"}]}),
  });
  const read = readOpening(noisy);
  assert.equal(read.opening.posts.length, 24);
  assert.equal(read.log.length, 64);
  assert.equal(read.log[0].label, "Row 199", "newest first");
  assert.doesNotMatch(JSON.stringify(read), PRIVATE);
  // A forged or mismatched envelope is dropped, never merged.
  assert.equal(readOpening(payload({opening: coreOpening({session_id: "core_other-session"})})).opening, null);
  assert.equal(readOpening(payload({runtime: runtime({session_id: "x"})})).runtime, null);
  assert.equal(readOpening(payload({runtime: runtime({terrain_id: "altis"})})).runtime, null);
  // Out-of-range numbers become "not reported", never a guessed value.
  const odd = readOpening(payload({opening: coreOpening({posts: [post("r01", {hp_min: 150, blood_min: "100", staffed: -1})]})}));
  assert.deepEqual([odd.opening.posts[0].hp_min, odd.opening.posts[0].blood_min, odd.opening.posts[0].staffed], [null, null, null]);
  // Unknown codes degrade to the contract's conservative reading.
  const unknown = readOpening(payload({opening: coreOpening({posts: [post("r01", {state: "exploded", attrition: "mystery"})],
    episode: {state: "weird"}, plan: {source: "elsewhere"}})}));
  assert.equal(unknown.opening.posts[0].state, "unknown");
  assert.equal(unknown.opening.posts[0].attrition, "unknown");
  assert.equal(unknown.opening.episode.state, "open");
  assert.equal(unknown.opening.plan.source, "none");
  // Aliases of the flat mode form and the envelope names read the same.
  const flat = readOpening({mode: "observe", mode_source: "env", mode_set_at: NOW, mode_revision: 9,
    core_runtime: runtime(), core_opening: coreOpening()});
  assert.deepEqual(flat.mode, {mode: "observe", source: "env", set_at: NOW, revision: 9, stood_down: false});
  assert.equal(flat.opening.session_id, SESSION);
});

test("the pill reads the game's echo, never the middleware setting alone", () => {
  const echoed = view(payload({mode: {mode: "full", source: "env", revision: 1}}));
  assert.equal(echoed.state, "live");
  assert.deepEqual(echoed.pill, {text: "Maintain · live", state: "live"});
  const none = view(payload({opening: coreOpening({policy: {keeper: "none"}})}));
  assert.deepEqual(none.pill, {text: "Set to Maintain · policy not echoed yet", state: "stale"});
  const halted = view(payload({opening: coreOpening({policy: {keeper: "halt"}})}));
  assert.deepEqual(halted.pill, {text: "Halted · live", state: "stale"});
});

test("every display state of DESIGN 7.2 and the old-peer states render", () => {
  const hello = runtime({stage: "hello", armed: false});
  const cases = [
    [payload({runtime: hello, opening: null}), {}, "hello", "Set to Maintain · not negotiated", "stale"],
    [payload(), {age: 75}, "stale", "Set to Maintain · not negotiated", "stale"],
    [payload(), {age: null, }, "live", "Maintain · live", "live"],   // falls back to the view's own report age
    [payload({report_age_s: null}), {age: null}, "waiting", "Set to Maintain · not negotiated", "stale"],
    [payload(), {offline: true}, "offline", "Set to Maintain · not negotiated", "offline"],
    [payload({runtime: null, opening: null, profile: profile({checks: [
      {id: "runtime", state: "unsupported", reason: "core_runtime_missing", grade: "inferred"}]})}), {},
    "unsupported", "Not supported by this Core", "unsupported"],
    [payload({runtime: null, opening: null, last_runtime: {build: "1.0.15", session_id: SESSION}}), {},
      "no-runtime", "No Core runtime reported (Core 1.0.14 or the game-side kill switch)", "no-runtime"],
    [payload({runtime: null, opening: null, profile: profile({checks: [
      {id: "runtime", state: "unsupported", reason: "no_core_runtime_reported", grade: "inferred"}]})}), {},
    "no-runtime", "No Core runtime reported (Core 1.0.14 or the game-side kill switch)", "no-runtime"],
    [payload({mode: {mode: "off", source: "dashboard", set_at: NOW, revision: 5, stood_down: true}}), {}, "off", "Off", "off"],
    [payload(), {fetchedAge: 75}, "opening-stale", "Readiness data is stale", "stale"],
  ];
  for (const [data, settings, state, text, pillState] of cases) {
    const current = view(data, settings);
    assert.equal(current.state, state, text);
    assert.deepEqual(current.pill, {text, state: pillState}, state);
  }
  assert.deepEqual(openingView(null, {failure: "old-peer"}).pill, {text: "Not supported by this game's middleware", state: "old-peer"});
  assert.equal(openingView(null, {failure: "blocked"}).state, "blocked");
  assert.equal(openingView(null, {failure: "error"}).state, "unavailable");
  const stale = view(payload(), {fetchedAge: 75});
  assert.deepEqual([stale.mode, stale.runtime, stale.opening, stale.profile, stale.learning], [null, null, null, null, null]);
  assert.deepEqual([stale.posts, stale.sites, stale.zones, stale.log], [[], [], [], []]);
  // The last known build and session are kept for the "No Core runtime reported" note.
  assert.deepEqual(view(cases[6][0]).last_runtime, {build: "1.0.15", session_id: SESSION});
});

test("staffed means fit members equal planned: a 4-of-4 row with a bleeding member is degraded", () => {
  const rows = [
    post("r01"),
    bleedingPost,
    post("r03", {alive: 4, staffed: 4, planned: 4, blood_min: 33}),
    post("r04", {alive: 4, staffed: 4, planned: 4, incap: 1}),
    post("r05", {hp_min: 40}),
    post("r06", {alive: 2, staffed: 1, planned: 2}),
    post("r07", {state: "degraded", staffed: 1}),
    post("r08", {state: "cleared", latch: "K", alive: 0, staffed: 0}),
    post("r09", {state: "lost", alive: 0, staffed: 0, unseen_losses: 2}),
    post("r10", {state: "exploded"}),
    post("r11", {state: "legacy"}),
    post("r12", {state: "legacy", bleeding: 1}),
    post("r13", {state: "settling"}),
    post("r14", {state: "withdrawn"}),
  ];
  const current = view(payload({opening: coreOpening({posts: rows, posts_total: rows.length})}));
  const status = Object.fromEntries(current.posts.map(row => [row.row, [row.status, row.reason]]));
  assert.deepEqual(status, {
    r01: ["ready", ""], r02: ["degraded", "bleeding"], r03: ["degraded", "low_blood"], r04: ["degraded", "incapacitated"],
    r05: ["degraded", "low_health"], r06: ["degraded", "understaffed"], r07: ["degraded", "understaffed"],
    r08: ["played", "played"], r09: ["fault", "lost"], r10: ["pending", "blocked"], r11: ["observed", "legacy"],
    r12: ["degraded", "bleeding"], r13: ["pending", "settling"], r14: ["withdrawn", "withdrawn"],
  });
  const marks = Object.fromEntries(openingMapItems(current, everon).posts.map(row => [row.label + row.strength, row.status]));
  assert.equal(marks["Checkpoint west4/4"], "degraded", "the map ring of the bleeding 4-of-4 row is degraded too");
  assert.equal(current.posts_hidden, 0);
  assert.equal(view(payload({opening: coreOpening({posts_total: 9})})).posts_hidden, 7);
});

test("the dossier carries blood and bleeding before each loss for lost, bleeding and hazard rows only", () => {
  const current = view();
  const [quiet, hurt] = current.posts;
  assert.equal(quiet.dossier, false);
  assert.equal(hurt.dossier, true);
  assert.deepEqual(hurt.timeline.map(point => point.t_s), [5, 600, 1290, 1650]);
  assert.equal(hurt.losses.length, 1);
  assert.deepEqual([hurt.losses[0].blood_before, hurt.losses[0].bleed_s, hurt.losses[0].incap_before, hurt.losses[0].cause,
    hurt.losses[0].player], [14, 1090, true, "self", "none"]);
  assert.deepEqual([hurt.prop_m, hurt.wp, hurt.heals, hurt.treated], [6, "no_turret", 1, 0]);
  for (const extra of [{attrition: "steady"}, {attrition: "mystery"}, {treated: 1}, {state: "lost"}, {reason: "hazard_prop"}]) {
    assert.equal(view(payload({opening: coreOpening({posts: [post("r01", extra)], losses: [], timeline: []})})).posts[0].dossier,
      true, JSON.stringify(extra));
  }
  // Why the plan chose each slot is attached to its row.
  assert.deepEqual(quiet.slot, {row: "r01", site_id: "cand_1650_5723", utility: 812, terms: [{name: "contact", value: 300}]});
});

test("constructs exactly the allowed payloads and nothing else", () => {
  const current = view();
  const fields = {session_id: SESSION, site_id: "cand_1970_5527", mode: "observe", theme: "ambush_east",
    confirm: "everon", extra: "not sent", revision: 99};
  assert.deepEqual(openingAction(current, "set_mode", fields), {action: "set_mode", mode: "observe", revision: 4});
  assert.deepEqual(openingAction(current, "replan", fields), {action: "replan", session_id: SESSION, revision: 4});
  assert.deepEqual(openingAction(current, "stand_down", fields), {action: "stand_down", session_id: SESSION, revision: 4});
  assert.deepEqual(openingAction(current, "ban", fields), {action: "ban", site_id: "cand_1970_5527"});
  assert.equal(openingAction(current, "unban", fields), null, "not banned");
  assert.deepEqual(openingAction(current, "unpin", {site_id: "cand_1650_5723"}), {action: "unpin", site_id: "cand_1650_5723"});
  assert.equal(openingAction(current, "pin", {site_id: "cand_1650_5723"}), null, "already pinned");
  assert.deepEqual(openingAction(current, "pin", fields), {action: "pin", site_id: "cand_1970_5527"});
  assert.deepEqual(openingAction(current, "force_theme", fields), {action: "force_theme", theme: "ambush_east"});
  assert.equal(openingAction(current, "force_theme", {theme: "not_an_arm"}), null);
  assert.deepEqual(openingAction(current, "freeze"), {action: "freeze"});
  assert.equal(openingAction(current, "unfreeze"), null);
  assert.deepEqual(openingAction(view(payload({learning: learning({mode: "frozen"})})), "unfreeze"), {action: "unfreeze"});
  assert.deepEqual(openingAction(current, "export", fields), {action: "export", terrain_id: "everon", scenario_id: "ai_war_everon"});
  assert.deepEqual(openingAction(current, "reset", fields),
    {action: "reset", terrain_id: "everon", scenario_id: "ai_war_everon", confirm: "everon"});
  assert.equal(openingAction(current, "reset", {confirm: "arland"}), null);
  assert.equal(openingAction(current, "reset", {confirm: ["everon"]}), null);
  for (const mode of ["maintain", "toString", "constructor", ["off"], {mode: "off"}, "", undefined]) {
    assert.equal(openingAction(current, "set_mode", {mode}), null, String(mode));
  }
  for (const site_id of ["unknown_site", "CAND", "toString", ["cand_1970_5527"], ""]) {
    assert.equal(openingAction(current, "ban", {site_id}), null, String(site_id));
  }
  for (const action of ["restore", "clear", "delete", "toString", "__proto__", "", null]) {
    assert.equal(openingAction(current, action, fields), null, String(action));
  }
  assert.equal(openingAction(current, "set_mode", null), null);
  assert.equal(openingAction(null, "set_mode", fields), null);
  // The mode needs the revision for compare-and-set; without one nothing can be sent.
  assert.equal(openingAction(view(payload({mode: {mode: "maintain", source: "env"}})), "set_mode", fields), null);
  // Mode changes work without a live game; re-plan and stand down need a live, negotiated, current session.
  const noRuntime = view(payload({runtime: null, opening: null}));
  assert.deepEqual(openingAction(noRuntime, "set_mode", fields), {action: "set_mode", mode: "observe", revision: 4});
  for (const other of [noRuntime, view(payload(), {age: 75}), view(payload(), {fetchedAge: 75}),
    view(payload({runtime: runtime({stage: "hello"}), opening: null}))]) {
    assert.equal(openingAction(other, "replan", fields), null, other.state);
    assert.equal(openingAction(other, "stand_down", fields), null, other.state);
  }
  assert.equal(openingAction(view(payload(), {fetchedAge: 75}), "set_mode", fields), null);
  assert.equal(openingAction(current, "replan", {...fields, session_id: "core_previous-world"}), null);
  const off = view(payload({mode: {mode: "off", source: "dashboard", revision: 5}}));
  assert.equal(openingAction(off, "replan", fields), null);
  assert.deepEqual(openingAction(off, "set_mode", {mode: "maintain"}), {action: "set_mode", mode: "maintain", revision: 5});
});

test("re-plan is refused while anyone is connected and without the plan capability", () => {
  const fields = {session_id: SESSION};
  for (const [presence, expected] of [[{connected: 0, deployed: 0}, true], [{connected: 1, deployed: 0}, false],
    [{connected: 3, deployed: 2}, false]]) {
    const current = view(payload({runtime: runtime({presence: {...runtime().presence, ...presence}})}));
    assert.equal(Boolean(openingAction(current, "replan", fields)), expected);
    assert.ok(openingAction(current, "stand_down", fields), "stand down stays available");
  }
  const noPlan = view(payload({runtime: runtime({capabilities: ["facts", "ledger"]})}));
  assert.equal(openingAction(noPlan, "replan", fields), null);
});

test("there is no restore action for a cleared row, or for any row", () => {
  const states = ["cleared", "lost_seen", "engaged", "lost", "restoring", "retired", "ready"];
  const current = view(payload({opening: coreOpening({posts: states.map((state, index) => post("r0" + index, {state}))})}));
  for (const row of current.posts) {
    for (const action of ["restore", "restore_row", "respawn", "seed"]) {
      assert.equal(openingAction(current, action, {row: row.row, site_id: row.site_id, session_id: SESSION}), null);
    }
  }
  assert.doesNotMatch(script, /"restore"\s*:|action: "restore"|"Restore"/);
});

test("map items carry game-reported positions only and nothing player-derived", () => {
  const current = view(payload({starter: {state: "active", site: "base_longhill", age_s: 900, ops_used: 2},
    opening: coreOpening({posts: [post("r01"), bleedingPost, post("r03", {site_id: "cand_unplaced"}),
      post("r04", {site_id: "cand_1650_5723", state: "withdrawn"})]})}));
  const items = openingMapItems(current, everon);
  assert.equal(items.stale, false);
  assert.deepEqual(items.posts.map(row => row.label), ["Road west", "Checkpoint west"], "unplaced and withdrawn rows are not drawn");
  assert.deepEqual(items.posts[0], {x: 1650, y: 12800 - 5723, label: "Road west", status: "ready", state: "ready",
    strength: "2/2", r: 20});
  assert.deepEqual(items.tombstones, [{x: 2400.5, y: 6700, r: 300}]);
  assert.deepEqual(items.zones, [{x: 5200, y: 5700, r: 150, kind: "keep_clear"}, {x: 3000, y: 8800, r: 60, kind: "no_vehicle"}]);
  assert.deepEqual(items.starts, [{x: 4800, y: 1800, r: 400, label: "North main base"}], "only the players' enabled spawn base");
  assert.deepEqual(items.starter, {x: 5600, y: 5400, r: 80, label: "Starter hold · Active"});
  const allowed = new Set(["x", "y", "r", "label", "status", "state", "strength", "kind"]);
  for (const list of [items.posts, items.tombstones, items.zones, items.starts, [items.starter]]) {
    for (const row of list) for (const key of Object.keys(row)) assert.ok(allowed.has(key), key);
  }
  // Start rings follow the frontier: every base the players' faction owns with an enabled spawn point, no other.
  const frontier = view(payload({runtime: runtime({bases: [
    {site_id: "base_hqnorth", owner: "us", spawn: true},
    {site_id: "base_hqsouth", owner: "ussr", spawn: true},
    {site_id: "base_longhill", owner: "us", spawn: true},
    {site_id: "cand_1650_5723", owner: "us", spawn: false},
  ]})}));
  assert.deepEqual(openingMapItems(frontier, everon).starts.map(row => row.label), ["North main base", "Long hill"]);
  // Out-of-extent points are dropped, not clamped.
  const arland = {min_x: 0, min_z: 0, max_x: 4096, max_z: 4096};
  assert.deepEqual(openingMapItems(current, arland).starts, []);
  // A stale view still shows the last accepted plan, dimmed; no runtime or no data shows nothing.
  assert.equal(openingMapItems(view(payload(), {age: 80}), everon).stale, true);
  assert.equal(openingMapItems(view(payload(), {age: 80}), everon).posts.length, 2);
  for (const other of [view(payload({runtime: null, opening: null})), openingView(null), view(payload(), {fetchedAge: 75}), null]) {
    const empty = openingMapItems(other, everon);
    assert.deepEqual([empty.posts, empty.tombstones, empty.zones, empty.starts, empty.starter], [[], [], [], [], null]);
  }
});

test("the learned panel shows the minimum detectable difference and keeps old solo episodes aggregated", () => {
  const current = view();
  const [draw] = current.learning.draws;
  assert.equal(draw.arms[0].mdd, 0.5 / Math.sqrt(16));
  assert.equal(draw.arms[1].mdd, null, "no plays: nothing can be resolved");
  assert.equal(draw.factors[0].mdd, 0.5 / Math.sqrt(9));
  assert.equal(draw.factors[1].mdd, 0.2, "a value computed by the middleware wins");
  assert.deepEqual(draw.governor, [{band: 0, factor: 1}, {band: 1, factor: 0.75}]);
  const week = 7 * 86400;
  const solo = (age_s, reward = 0.5) => ({age_s, arm: "roadblock_north", band_peak: 0, peak_deployed: 1, reward, source: "rules"});
  const recent = solo(3600), group = {...solo(week * 2), band_peak: 1, peak_deployed: 3};
  const four = view(payload({learning: learning({episodes: [recent, group, ...[1, 2, 3, 4].map(n => solo(week + n))]})})).learning;
  assert.deepEqual(four.episodes, [readOpening(payload({learning: learning({episodes: [recent]})})).learning.episodes[0],
    readOpening(payload({learning: learning({episodes: [group]})})).learning.episodes[0]]);
  assert.equal(four.solo_aggregate, null);
  assert.equal(four.solo_withheld, true);
  const five = view(payload({learning: learning({episodes: [1, 2, 3, 4, 5].map(n => solo(week + n, n / 10))})})).learning;
  assert.deepEqual(five.episodes, []);
  assert.equal(five.solo_aggregate.episodes, 5);
  assert.ok(Math.abs(five.solo_aggregate.mean_reward - 0.3) < 1e-9);
  // An episode with an absolute time and no age is aged against the clock the view was given.
  const dated = view(payload({learning: learning({episodes: [{...solo(undefined), at: NOW - week - 10}]})})).learning;
  assert.equal(dated.solo_withheld, true);
});

test("the underserved notice counts the rows that were not seeded", () => {
  const capped = view(payload({opening: coreOpening({episode: {state: "open", band_peak: 3}, policy: {keeper: "maintain", max_tier: 1},
    plan: {source: "wire", rows: 9, posts_live: 5, tier_live: 1}})}));
  assert.deepEqual(capped.underserved, {rows_not_seeded: 4});
  assert.equal(view(payload({opening: coreOpening({episode: {state: "open", band_peak: 2},
    policy: {keeper: "maintain", max_tier: 1}})})).underserved, null);
});

// ── Review cases (WP-M12 review): each failed against the implementer's module ──

test("the row mirror follows opening_profiles final: short of living members, unreadable fitness, blood_ok", () => {
  const status = data => Object.fromEntries(view(data).posts.map(row => [row.row, [row.status, row.reason]]));
  const rows = [
    post("r01", {alive: 1, staffed: 2, planned: 2}),                       // staffed equals planned, one member dead
    post("r02", {bleeding: 17}),                                            // out of range: unreadable, never fit
    post("r03", {incap: undefined}),                                        // missing
    post("r04", {blood_min: 75}),
    post("r05", {blood_min: -1, hp_min: -1}),                               // -1 is "unknown", not low (contract 0.2)
  ];
  assert.deepEqual(status(payload({opening: coreOpening({posts: rows, posts_total: rows.length})})), {
    r01: ["degraded", "understaffed"], r02: ["degraded", "fitness_not_reported"],
    r03: ["degraded", "fitness_not_reported"], r04: ["ready", ""], r05: ["ready", ""],
  });
  // The fitness floor the middleware sent wins over the default 70 (the policy echo omits it).
  assert.deepEqual(status(payload({blood_ok: 80, opening: coreOpening({posts: rows, posts_total: rows.length})})).r04,
    ["degraded", "low_blood"]);
  assert.deepEqual(status(payload({blood_ok: 200, opening: coreOpening({posts: rows, posts_total: rows.length})})).r04,
    ["ready", ""], "an out-of-range floor falls back to 70");
});

test("an unknown stage reads as hello, an unknown keeper is named, another version is ignored", () => {
  const odd = view(payload({runtime: runtime({stage: "fuller"}), opening: null}));
  assert.equal(odd.state, "hello");
  assert.deepEqual(odd.pill, {text: "Set to Maintain · not negotiated", state: "stale"});
  assert.equal(odd.runtime.stage, "hello");
  assert.deepEqual(view(payload({opening: coreOpening({policy: {...coreOpening().policy, keeper: "ultra"}})})).pill,
    {text: "Unknown keeper mode · live", state: "stale"});
  assert.deepEqual(view(payload({opening: coreOpening({policy: {zones: 1}})})).pill,
    {text: "Set to Maintain · policy not echoed yet", state: "stale"}, "no keeper field: not echoed");
  assert.equal(readOpening(payload({runtime: runtime({version: 2})})).runtime, null);
  assert.equal(readOpening(payload({opening: coreOpening({version: 2})})).opening, null);
  for (const stage of ["", 7, null, "FULL!"]) {
    assert.equal(readOpening(payload({runtime: runtime({stage})})).runtime, null, String(stage));
  }
});

test("a withdrawn record that kept its row id beside the new plan's row is kept, and evidence joins the right one", () => {
  // Core keeps a withdrawn record's old row id (GM_PostKeeper.WithdrawRecord) while players are connected, so
  // posts[] can carry r01 of the new plan and r01 of the old one; posts_total counts both and legacy records too.
  const fresh = post("r01", {site_id: "cand_1650_5723"});
  const old = post("r01", {site_id: "cand_1970_5527", state: "withdrawn", alive: 1, staffed: 1, unseen_losses: 1});
  const current = view(payload({opening: coreOpening({posts: [fresh, old, post("a1", {state: "legacy"})], posts_total: 30,
    losses: [{...coreOpening().losses[0], row: "r01", site_id: "cand_1970_5527"}],
    timeline: [{row: "r01", t_s: 5, alive: 2, staffed: 2, hp_min: 100, blood_min: 100}]})}));
  assert.deepEqual(current.posts.map(row => [row.row, row.site_id, row.status]),
    [["a1", "cand_1650_5723", "observed"], ["r01", "cand_1650_5723", "ready"], ["r01", "cand_1970_5527", "withdrawn"]]);
  assert.equal(current.posts_hidden, 27, "a total above 24 is kept, so the paging note stays");
  const [, plan, withdrawn] = current.posts;
  assert.equal(plan.losses.length, 0);
  assert.equal(withdrawn.losses.length, 1, "the loss names its site");
  assert.deepEqual([plan.timeline, withdrawn.timeline], [[], []], "a shared row id never gets another record's samples");
  assert.equal(withdrawn.timeline_shared, true);
  assert.equal(withdrawn.slot, null);
  assert.notEqual(plan.key, withdrawn.key);
});

test("a row moved to an alternate keeps the losses it had at its primary site", () => {
  // A loss names the site it happened at; the row reports the site in use (contract 3.2). Guard on the review's own
  // (row, site) join, which is used only when two records share a row id.
  const moved = post("r02", {site_id: "cand_1970_5527", alt: 1, state: "degraded", staffed: 1, unseen_losses: 1});
  const current = view(payload({opening: coreOpening({posts: [moved],
    losses: [{...coreOpening().losses[0], row: "r02", site_id: "cand_1650_5723"}]})}));
  assert.equal(current.posts[0].losses.length, 1);
  assert.equal(current.posts[0].timeline.length, 4);
});

test("a tombstone radius is metres, so a fractional radius is drawn", () => {
  const items = openingMapItems(view(payload({opening: coreOpening({tombstones: [
    {site_id: "cand_2400_6100", x: 2400, z: 6100, r: 212.5, episode: 1, closes_since: 1, empty_since_close_s: 0}]})})), everon);
  assert.deepEqual(items.tombstones, [{x: 2400, y: 6700, r: 212.5}]);
});

test("re-plan is refused in an unknown phase (contract 2.2 reads it as live)", () => {
  const current = view(payload({runtime: runtime({presence: {...runtime().presence, phase: "dusk"}})}));
  assert.equal(openingAction(current, "replan", {session_id: SESSION}), null);
  assert.ok(openingAction(current, "stand_down", {session_id: SESSION}));
});

test("every reward term is read per episode (DESIGN 6.4), as a list or an object", () => {
  const [listed, keyed, bad] = readOpening(payload({learning: learning({episodes: [
    {age_s: 60, arm: "a", reward: 0.5, terms: [{name: "e", value: 0.4}, {name: "p", value: 0.8}, {name: "q", value: 2}]},
    {age_s: 60, arm: "a", reward: 0.5, terms: {e: 0.25, c: 0.5, player_name: "Alice"}},
    {age_s: 60, arm: "a", reward: 0.5, terms: "E 1"},
  ]})})).learning.episodes;
  assert.deepEqual(listed.terms, [{name: "e", value: 0.4}, {name: "p", value: 0.8}], "out of 0 to 1 is dropped");
  assert.deepEqual(keyed.terms, [{name: "e", value: 0.25}, {name: "c", value: 0.5}], "a non-number never survives");
  assert.deepEqual(bad.terms, []);
});

// ── Controller, with a hand-rolled DOM built from the real fragment ──

class Element {
  constructor(tag, id = "") {
    this.tag = tag;
    this.id = id;
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.hidden = false;
    this.open = false;
    this.className = "";
    this.dataset = {};
    this.attributes = {};
    this.children = [];
    this.listeners = {};
    this.textContent = "";
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(type, listener) { this.listeners[type] = listener; }
  focus() {}
  emit(type, target = this) { return this.listeners[type]?.({target, preventDefault() {}}); }
}

// The pane re-renders itself when its data turns stale (75 s). Those long timers must not keep the test process alive.
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = (callback, delay, ...rest) => {
  const timer = realSetTimeout(callback, delay, ...rest);
  if (delay > 1000) timer.unref?.();
  return timer;
};

const text = element => [element.textContent, ...element.children.map(text)].join(" ");
const all = element => [element, ...element.children.flatMap(all)];
const settle = () => new Promise(resolve => setImmediate(resolve));

function harness(overrides = {}) {
  const ids = new Map([...html.matchAll(/\bid="([^"]+)"/g)].map(match => [match[1], new Element("div", match[1])]));
  for (const id of HOST_IDS) ids.set(id, new Element(id === "opening-layer" ? "g" : "input", id));
  globalThis.document = {activeElement: null, getElementById: id => ids.get(id) || null};
  const questions = [];
  globalThis.confirm = message => { questions.push(message); return true; };
  const state = {gameId: "alpha", gameName: "Everon PvE", configured: true, visible: true, age: 5, offline: false,
    ready: true, span: 12800, metersPerPixel: 4, terrainId: "everon", calibrated: true, ...overrides};
  const calls = [], statuses = {}, centered = [];
  let draws = 0;
  const node = (tag, value = "", className = "") => {
    const element = new Element(tag);
    element.textContent = value;
    element.className = className;
    return element;
  };
  const svgNode = (tag, attributes = {}) => {
    const element = new Element(tag);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, String(value));
    return element;
  };
  const pane = mount({
    getState: () => ({...state}),
    request: (field, method = "GET", body) => new Promise((resolve, reject) => {
      calls.push({field, method, body, resolve, reject});
    }),
    scheduleDraw: () => { draws++; },
    showStatus: (message, error, id) => { statuses[id] = {message, error}; },
    node, svgNode,
    centerOn: point => centered.push(point),
  });
  const el = id => ids.get(id);
  return {
    pane, state, calls, statuses, questions, centered, el,
    draws: () => draws,
    last: () => calls.at(-1),
    async load(data = payload()) {
      void this.pane.refresh();
      this.last().resolve(data);
      await settle();
    },
    cards: () => el("opening-posts").children,
    done() { this.pane.reset(); },
  };
}

test("renders the live pane from the echo, with the bleeding 4-of-4 card degraded and its evidence", async () => {
  const h = harness();
  await h.load();
  assert.deepEqual(h.calls.map(call => [call.field, call.method]), [["opening", "GET"]]);
  assert.equal(h.el("opening-pill").textContent, "Maintain · live");
  assert.equal(h.el("opening-pill").dataset.state, "live");
  assert.equal(h.el("opening-target").textContent, "Controls apply to Everon PvE");
  assert.match(h.el("opening-mode-source").textContent, /set by the dashboard at .+ · revision 4/);
  assert.match(h.el("opening-policy").textContent, /Policy in force \(game echo\): Maintain/);
  const [ready, hurt] = h.cards();
  assert.equal(ready.dataset.status, "ready");
  assert.equal(hurt.dataset.status, "degraded");
  assert.match(text(hurt), /Degraded · A member is bleeding/);
  assert.match(text(hurt), /4 of 4 staffed \(fit\) · 4 alive · lowest blood 100% · lowest health 100%/);
  assert.match(text(hurt), /1 bleeding \(longest 12s\) · 0 unconscious · 0 treatments · 1 settle heals · No turret or smart actions/);
  assert.match(text(hurt), /Evidence for Checkpoint west/);
  assert.match(text(hurt), /before the loss: health 94%, blood 14%, bleeding 18m 10s, unconscious/);
  assert.match(text(hurt), /damaging prop 6 m away/);
  assert.match(text(ready), /Why here: utility 812 \(contact 300\)/);
  assert.ok(!all(h.el("opening-posts")).some(node => node.tag === "button" && /restore|respawn/i.test(node.textContent)),
    "no restore button");
  assert.deepEqual(all(h.el("opening-posts")).filter(node => node.tag === "button").map(node => node.textContent),
    ["Center", "Ban site", "Center", "Ban site"]);
  assert.equal(h.el("opening-profile-state").textContent, "Degraded");
  assert.match(text(h.el("opening-checks")), /Degraded · Every live post staffed .*A member is bleeding · Reported by the game/);
  assert.match(text(h.el("opening-budget")), /Total in use 8 \/ 64/);
  assert.doesNotMatch(text(h.el("opening-budget")), /leased by the Director/, "no Director on Everon");
  assert.match(text(h.el("opening-learning-draws")), /roadblock north · 16 plays · mean 0\.55 ±0\.13 · next episode 40\.0%/);
  assert.equal(h.el("opening-log").children[0].children.some(child => child.textContent === "Mode set to Maintain"), true);
  // Center moves the camera to the census position; Ban is offered for a known site.
  const center = all(hurt).find(node => node.dataset.openingFocus === "center:r02|cand_1970_5527");
  center.emit("click");
  assert.deepEqual(h.centered, [{x: 1970, y: 12800 - 5527}]);
  // The map layer paints only when its toggle is on, and then the degraded ring for the bleeding row.
  h.pane.draw();
  assert.equal(h.el("opening-layer").children.length, 0);
  h.el("show-opening").checked = true;
  h.pane.draw();
  const markers = h.el("opening-layer").children;
  const postMarkers = markers.filter(marker => marker.attributes["data-opening-marker"] === "post");
  assert.equal(postMarkers.length, 2);
  assert.ok(postMarkers.some(marker => marker.children.some(child => /opening-map-post degraded/.test(child.attributes.class || ""))));
  assert.ok(markers.some(marker => marker.attributes["data-opening-marker"] === "tombstone"));
  assert.ok(markers.some(marker => marker.attributes["data-opening-marker"] === "start"));
  h.done();
});

test("a Director-leased sub-line is shown under command squads when the view reports it", async () => {
  const h = harness();
  await h.load(payload({director_leased: 6, runtime: runtime({scenario_id: "conflict", terrain_id: "arland",
    ledger: {...runtime().ledger, command: 8, total: 16, native: 0, post: 8}})}));
  const budget = h.el("opening-budget").children;
  const at = budget.findIndex(node => node.textContent === "of which leased by the Director");
  assert.ok(at > 0);
  assert.equal(budget[at - 2].textContent, "Command squads");
  assert.equal(budget[at + 1].textContent, "6");
  assert.equal(budget[at].className, "opening-sub-row");
  h.done();
});

test("a late reply for a previous game never renders", async () => {
  const h = harness();
  void h.pane.refresh();
  const alpha = h.last();
  h.state.gameId = "bravo";
  h.state.gameName = "Arland PvE";
  h.pane.sync();
  alpha.resolve(payload());
  await settle();
  assert.notEqual(h.el("opening-pill").textContent, "Maintain · live");
  assert.equal(h.cards().length, 0);
  void h.pane.refresh();
  h.last().resolve(payload({mode: {mode: "observe", source: "env", revision: 1},
    opening: coreOpening({policy: {keeper: "observe"}})}));
  await settle();
  assert.equal(h.el("opening-pill").textContent, "Observe · live");
  h.done();
});

test("an old peer or an old hub degrades to a note and the rest of the dashboard keeps working", async () => {
  for (const [message, pill] of [
    ["Field view failed upstream (HTTP 404)", "Not supported by this game's middleware"],
    ["Unknown field view", "Not supported by this game's middleware"],
    ["Request not permitted", "Readiness requests are not permitted"],
    ["Target middleware timed out", "Readiness unavailable"],
  ]) {
    const h = harness();
    void h.pane.refresh();
    h.last().reject(new Error(message));
    await settle();
    assert.equal(h.el("opening-pill").textContent, pill, message);
    assert.equal(h.el("opening-plan-panel").hidden, true);
    assert.equal(h.el("opening-set-mode").disabled, true);
    h.done();
  }
});

test("the No Core runtime reported state names the last build and session", async () => {
  const h = harness();
  await h.load(payload({runtime: null, opening: null, last_runtime: {build: "1.0.15", session_id: SESSION},
    profile: profile({state: "unsupported", checks: [
      {id: "runtime", state: "unsupported", reason: "no_core_runtime_reported", grade: "inferred"}]})}));
  assert.equal(h.el("opening-pill").textContent, "No Core runtime reported (Core 1.0.14 or the game-side kill switch)");
  assert.match(h.el("opening-context").textContent, new RegExp("Last seen: Core 1\\.0\\.15 · session " + SESSION));
  assert.match(h.el("opening-checks-note").textContent, /Inferred from legacy fields/);
  assert.equal(h.el("opening-budget-panel").hidden, true);
  assert.equal(h.el("opening-set-mode").disabled, true, "nothing chosen yet");
  h.done();
});

test("a mode change sends the revision, a stale revision shows the refusal, and the pane refreshes", async () => {
  const h = harness();
  await h.load();
  h.el("opening-mode").value = "observe";
  h.el("opening-mode").emit("change");
  assert.equal(h.el("opening-set-mode").disabled, false);
  h.el("opening-mode-form").emit("submit");
  await settle();
  assert.deepEqual([h.last().field, h.last().method, h.last().body],
    ["opening_action", "POST", {action: "set_mode", mode: "observe", revision: 4}]);
  assert.equal(h.el("opening-set-mode").disabled, true, "one write at a time");
  h.last().reject(new Error("The opening mode changed since this page loaded. Reload and try again."));
  await settle();
  assert.deepEqual(h.statuses["opening-status"],
    {message: "The opening mode changed since this page loaded. Reload and try again.", error: true});
  assert.deepEqual([h.last().field, h.last().method], ["opening", "GET"], "a refresh follows every write");
  h.last().resolve(payload({mode: {mode: "maintain", source: "env", set_at: NOW, revision: 5}}));
  await settle();
  assert.match(h.el("opening-mode-source").textContent, /set by the server environment .*revision 5/);
  h.done();
});

test("switching to Off asks first and names the game", async () => {
  const h = harness();
  await h.load();
  h.el("opening-mode").value = "off";
  h.el("opening-mode").emit("change");
  h.el("opening-mode-form").emit("submit");
  await settle();
  assert.match(h.questions[0], /Switch the opening mode of Everon PvE to Off\?/);
  assert.deepEqual(h.last().body, {action: "set_mode", mode: "off", revision: 4});
  h.last().resolve({mode: "off"});
  await settle();
  assert.equal(h.statuses["opening-status"].error, false);
  h.done();
});

test("Re-plan is disabled while anyone is connected and confirmed before it is sent", async () => {
  const h = harness();
  await h.load(payload({runtime: runtime({presence: {...runtime().presence, phase: "staging", connected: 2}})}));
  assert.equal(h.el("opening-replan").disabled, true);
  assert.match(h.el("opening-replan-note").textContent, /refused while anyone is connected \(2 now\)/);
  assert.equal(h.el("opening-stand-down").disabled, false);
  void h.pane.refresh(true);
  h.last().resolve(payload());
  await settle();
  assert.equal(h.el("opening-replan").disabled, false);
  h.el("opening-replan").emit("click");
  await settle();
  assert.match(h.questions.at(-1), /Re-plan the opening of Everon PvE\?/);
  assert.deepEqual(h.last().body, {action: "replan", session_id: SESSION, revision: 4});
  h.done();
});

test("learning controls send their exact bodies and reset needs the typed terrain id", async () => {
  const h = harness();
  await h.load();
  const banButtons = all(h.el("opening-learning-sites")).filter(node => node.textContent === "Ban" && !node.disabled);
  assert.ok(banButtons.length >= 1);
  assert.equal(h.el("opening-reset").disabled, true);
  h.el("opening-reset-confirm").value = "everon";
  h.el("opening-reset-confirm").emit("input");
  assert.equal(h.el("opening-reset").disabled, false);
  h.el("opening-reset-form").emit("submit");
  await settle();
  assert.match(h.questions.at(-1), /Reset what was learned for AI War Everon on Everon on Everon PvE\?/);
  assert.deepEqual(h.last().body, {action: "reset", terrain_id: "everon", scenario_id: "ai_war_everon", confirm: "everon"});
  h.last().resolve({ok: true});
  await settle();
  assert.equal(h.statuses["opening-learning-status"].error, false);
  h.last().resolve(payload());
  await settle();
  assert.equal(h.el("opening-reset-confirm").value, "");
  assert.match(text(h.el("opening-learning-reliability")), /Quarantined · Checkpoint west · Site keeps hurting its guards · 20 episodes left/);
  h.done();
});

test("nothing is requested while the pane is hidden and its layer is off", async () => {
  const h = harness({visible: false});
  await h.pane.refresh();
  assert.equal(h.calls.length, 0);
  h.el("show-opening").checked = true;
  h.el("show-opening").emit("change");
  await settle();
  assert.equal(h.calls.length, 1);
  h.done();
});

test("every display state renders without a guessed number and hides what it cannot show", async () => {
  const variants = [
    [{}, payload()],
    [{age: 80}, payload()],
    [{offline: true}, payload()],
    [{}, payload({runtime: runtime({stage: "hello", armed: false}), opening: null})],
    [{}, payload({mode: {mode: "off", source: "env", set_at: NOW, revision: 2, stood_down: true}})],
    [{}, payload({runtime: null, opening: null, learning: null, decision: null, profile: null})],
    [{}, payload({runtime: runtime({ledger: undefined, capabilities: ["facts", "plan"]})})],
    [{}, payload({runtime: runtime({presence: undefined, facts: undefined, bases: undefined})})],
    [{}, {mode: "maintain"}],
  ];
  for (const [settings, data] of variants) {
    const h = harness(settings);
    await h.load(data);
    const pill = h.el("opening-pill").textContent;
    assert.ok(pill && !/undefined|null|NaN/.test(pill), pill);
    for (const id of ["opening-context", "opening-plan-facts", "opening-budget", "opening-checks", "opening-learning-facts"]) {
      assert.doesNotMatch(text(h.el(id)), /undefined|NaN|\[object/, id + " in " + pill);
    }
    h.el("show-opening").checked = true;
    h.pane.draw();
    h.done();
  }
  const noLedger = harness();
  await noLedger.load(payload({runtime: runtime({ledger: undefined})}));
  assert.equal(noLedger.el("opening-budget-note").textContent, "Not reported: this game sends no AI ledger.");
  assert.equal(noLedger.el("opening-budget").children.length, 0);
  noLedger.done();
  const off = harness();
  await off.load(payload({mode: {mode: "off", source: "dashboard", set_at: NOW, revision: 2, stood_down: true}}));
  assert.equal(off.el("opening-pill").textContent, "Off");
  assert.match(off.el("opening-context").textContent, /the game was told to stand down/);
  assert.match(off.el("opening-mode-source").textContent, /Mode Off, set by the dashboard .*stood down/);
  off.done();
});

test("the review's display rules: terms per episode, exact pi, new check codes, unreadable counts shown as unknown", async () => {
  const h = harness();
  await h.load(payload({
    profile: profile({checks: [
      {id: "policy", state: "pending", reason: "policy_not_applied", grade: "reported"},
      {id: "plan", state: "pending", reason: "operation_in_flight", grade: "reported"},
      {id: "keep_clear", state: "failed", reason: "topup_while_connected", grade: "reported"},
      {id: "posts", state: "pending", reason: "rows_not_reported", grade: "reported"},
    ]}),
    opening: coreOpening({posts: [post("r01", {bleeding: 17, treated: 300})], posts_total: 1, losses: [], timeline: []}),
    learning: learning({draws: [{draw: "base_hqnorth", arms: [{arm: "roadblock_north", plays: 16, mean: 0.55, pi: 0.375}],
      factors: [], governor: []}], store: "",
    episodes: [{age_s: 60, draw: "base_hqnorth", arm: "roadblock_north", band_peak: 1, peak_deployed: 3, reward: 0.62,
      source: "rules", terms: {e: 0.4, p: 0.8, c: 0.5, r: 1, o: 0, q: 0}}]}),
  }));
  const checks = text(h.el("opening-checks"));
  for (const label of ["The policy sent is not in force yet", "An operation is waiting for the game",
    "A post was topped up while players were connected", "Live rows beyond the report page that the game does not count ready"]) {
    assert.ok(checks.includes(label), label);
  }
  assert.doesNotMatch(checks, /policy not applied|operation in flight|topup while connected/);
  assert.match(text(h.el("opening-learning-episodes")), /reward 0\.62 \(E 0\.40, P 0\.80, C 0\.50, R 1\.00, O 0\.00, Q 0\.00\)/);
  assert.match(text(h.el("opening-learning-draws")), /next episode 37\.5%/);
  assert.match(text(h.el("opening-learning-facts")), /Store state not reported/);
  const [card] = h.cards();
  assert.equal(card.dataset.status, "degraded");
  assert.match(text(card), /\? bleeding · 0 unconscious · \? treatments/);
  assert.match(text(card), /Member fitness not reported/);
  h.done();
});

test("a mode choice made against an older revision is dropped when the revision moves on", async () => {
  const h = harness();
  await h.load();
  h.el("opening-mode").value = "observe";
  h.el("opening-mode").emit("change");
  assert.equal(h.el("opening-set-mode").disabled, false);
  // Another operator saved twice in between (maintain, then back to maintain): same mode, newer revision.
  void h.pane.refresh(true);
  h.last().resolve(payload({mode: {mode: "maintain", source: "dashboard", set_at: NOW, revision: 6}}));
  await settle();
  assert.equal(h.el("opening-mode").value, "maintain");
  assert.equal(h.el("opening-set-mode").disabled, true, "nothing is sent with a revision the operator did not see");
  h.done();
});

test("a withdrawn record beside the new plan's row renders as its own card with its own controls", async () => {
  const h = harness();
  await h.load(payload({opening: coreOpening({posts: [post("r01"),
    post("r01", {site_id: "cand_1970_5527", state: "withdrawn"})], posts_total: 2, losses: [],
  timeline: [{row: "r01", t_s: 5, alive: 2, staffed: 2, hp_min: 100, blood_min: 100}]})}));
  assert.deepEqual(h.cards().map(card => card.dataset.status), ["ready", "withdrawn"]);
  const focus = all(h.el("opening-posts")).map(node => node.dataset.openingFocus).filter(Boolean);
  assert.equal(new Set(focus).size, focus.length, "focus keys stay unique");
  assert.match(h.el("opening-plan-facts").children.map(node => node.textContent).join(" "),
    /game counts 2 of 2 live posts ready · 1 of 1 shown here fit/);
  h.done();
});

test("no section prints undefined, null, NaN or an object when every optional number is missing", async () => {
  const sparse = {
    mode: {mode: "maintain", revision: 1},
    runtime: {session_id: SESSION, terrain_id: "everon", scenario_id: "ai_war_everon", stage: "full",
      capabilities: ["ledger", "plan"], presence: {}, facts: {ready: true, hq_us: "base_hqnorth"}, bases: [{site_id: "base_hqnorth"}],
      ledger: {}},
    opening: {session_id: SESSION, posts: [{row: "r01", site_id: "cand_1650_5723", state: "lost"}],
      losses: [{row: "r01"}], timeline: [{row: "r01"}], tombstones: [{x: 1, z: 1, r: 300}], policy: {keeper: "maintain"},
      episode: {band_peak: 3}, plan: {}},
    profile: {checks: [{id: "posts"}]},
    operation: {state: "queued"},
    decision: {slots: [{row: "r01", site_id: "cand_1650_5723"}], terms: [{name: "mean"}]},
    sites, zones: [{pos: "1,1"}],
    starter: {state: "active"},
    learning: {draws: [{draw: "base_hqnorth", arms: [{arm: "a"}], factors: [{factor: "flavour", value: "x"}], governor: [{}]}],
      best_sites: [{site_id: "cand_1650_5723"}], worst_sites: [{site_id: "cand_1970_5527"}], bins: [{axis: "a", bin: 1}],
      reliability: [{site_id: "cand_1970_5527"}], quarantined: [{site_id: "cand_1650_5723"}], population: [{bucket: 0}],
      episodes: [{}], bans: ["cand_1650_5723"], pins: []},
    log: [{source: "rules", label: "x"}],
  };
  const h = harness();
  await h.load(sparse);
  assert.equal(h.el("opening-pill").textContent, "Maintain · live");
  const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]);
  for (const id of ids) {
    assert.doesNotMatch(text(h.el(id)), /undefined|NaN|\bnull\b|\[object/, "#" + id);
  }
  assert.doesNotMatch(text(h.el("opening-posts")), /\b0 bleeding|\b0 unconscious|\b0 treatments|\b0 settle heals/,
    "a missing count is never printed as zero");
  h.el("show-opening").checked = true;
  h.pane.draw();
  for (const marker of all(h.el("opening-layer"))) {
    for (const value of Object.values(marker.attributes)) assert.doesNotMatch(String(value), /undefined|NaN|null/);
  }
  h.done();
});
