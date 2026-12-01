// Readiness pane: the Core opening runtime of one game, its readiness check, the AI budget and what was learned.
// It never talks to the network itself: the host's request() scopes every call to the selected game.
//
// Read model assumed from GET /api/dashboard/opening (OpeningExchange.view(); field alias "opening"). Every
// section is optional and is checked here before use; a payload without a recognisable mode is unusable:
//   mode:       {mode: off|observe|maintain|full, source: env|dashboard, set_at: Unix s, revision: int, stood_down}
//               (a bare mode string with sibling mode_source, mode_set_at, mode_revision, stood_down also reads)
//   runtime:    the last valid core_runtime envelope (contract 2), or null; core_runtime is read as an alias.
//               An unknown stage reads as hello (never a full report), as opening_wire's fallback does
//   last_runtime: {build, session_id} of a game that negotiated earlier in this process and now sends none
//               (opening_profiles.last_runtime_seen())
//   opening:    the last core_opening envelope paired with that runtime (contract 3), or null; core_opening alias.
//               posts[] also carries withdrawn records of an earlier plan (they keep their old row id, so a row
//               id can repeat beside a new plan's row) and legacy records; posts_total counts all of them
//   blood_ok:   the fitness blood floor the middleware sent in its policy (50 to 95; the echo omits it), else 70
//   profile:    ProfileResult.as_dict() of opening_profiles: {terrain, scenario, state, checks: [{id, state, reason, grade}]}
//   operation:  {action, state: queued|sent|applied|rejected|stale, revision, reason, at, episode_kind} or null
//   decision:   {theme, episode_kind, source, terms: [{name, value}], slots: [{row, site_id, utility, terms}]} or null
//   sites:      [{site_id, x, z, r, kind, label}] census-mirror positions for the rows, bases and the starter
//               (wire posts carry no position: a row is drawn only where its site_id is in this list)
//   zones:      [{kind, x, z, r}] or wire zone rows [{kind, pos: "x,z", r: "150"}]: the keep-clear circles
//   starter:    the flat "starter" health object (contract 12), optionally with x, z, r
//   learning:   OpeningLearner.summary(terrain, scenario) (fields read in readLearning below). Every mean, pi,
//               value, reliability, governor factor and mdd is a fraction from 0 to 1 and every effect from -1 to
//               1: the summary converts the learner's 1/1024 fixed point before it reaches the view. Each episode
//               row may carry its reward terms (DESIGN 6.4) as [{name, value}] or {e, p, c, r, o, q}
//   director_leased: soldiers of command squads the Director leases (the sub-line under "command"), or absent
//   log:        [{at: Unix s, source: rules|model|operator|fallback, label, reason, state}]
//   atlas: ok|missing; exchange: session machine state (contract 6.6); report_age_s: age of the game's last report
// Actions posted to the write alias "opening_action" (exact bodies, nothing else):
//   {action: "set_mode", mode, revision}            compare-and-set on the mode.json revision (409 when stale)
//   {action: "replan", session_id, revision}        the same revision (contract 1.5); refused while anyone is connected
//   {action: "stand_down", session_id, revision}
//   {action: "ban" | "unban" | "pin" | "unpin", site_id}
//   {action: "force_theme", theme}; {action: "freeze"}; {action: "unfreeze"}
//   {action: "export", terrain_id, scenario_id}; {action: "reset", terrain_id, scenario_id, confirm: terrain_id}
// There is no restore action for any row, cleared or not: the builder returns null, the server and the game refuse.
"use strict";
(() => {
  const READ_FIELD = "opening";                // GET /api/dashboard/opening through the host's field route
  const WRITE_FIELD = "opening_action";        // POST /api/dashboard/opening/action
  const STALE_AFTER = 75;
  const START_M = 400;                       // start_m: the ring kept clear of keeper posts round a player start
  const DEFEND_M = 20;                       // defend_m: the keeper's defend radius, drawn as a faint world circle
  const BLOOD_OK = 70;                       // fitness floors of contract 3.2 (health 50 is fixed; blood_ok default,
                                             // replaced by the view's blood_ok when the middleware sends one)
  const HEALTH_OK = 50;
  const SOLO_PRIVATE_S = 7 * 86400;          // solo episodes older than 7 days are shown only in aggregates
  const SOLO_MIN_AGGREGATE = 5;
  const array = value => Array.isArray(value) ? value : [];
  const plain = value => value !== null && typeof value === "object" && !Array.isArray(value);
  const clean = (value, length = 180) => typeof value === "string" ? value.trim().slice(0, length) : "";
  const words = value => clean(value, 80).replace(/_/g, " ");
  const known = (table, value) => typeof value === "string" && Object.hasOwn(table, value);
  const pattern = regex => value => typeof value === "string" && regex.test(value) ? value : "";
  const code = pattern(/^[a-z0-9_]{0,40}$/);
  const siteId = pattern(/^[a-z0-9_]{3,40}$/);
  const sessionId = pattern(/^[A-Za-z0-9_-]{8,64}$/);
  const operationId = pattern(/^[0-9a-f]{32}$/);
  const buildId = pattern(/^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$/);
  const rowId = pattern(/^[a-z][a-z0-9]{1,7}$/);
  const latchOf = pattern(/^[KHWC]{0,4}$/);
  const int = (value, lo, hi) => Number.isSafeInteger(value) && value >= lo && value <= hi ? value : null;
  const num = (value, lo, hi) => Number.isFinite(value) && value >= lo && value <= hi ? value : null;
  const metres = value => num(value, -100000, 100000);
  const count = value => int(value, 0, 2147483647);
  const seconds = value => int(value, -1, 2147483647);
  const percent = value => int(value, -1, 100);
  const members = value => int(value, 0, 16);
  const small = value => int(value, 0, 255);
  const pick = (table, value, fallback) => known(table, value) ? value : fallback;
  const shownCount = value => value === null || value === undefined ? "?" : String(value);   // never a guessed zero
  const mapName = id => id === "arland" ? "Arland" : id === "everon" ? "Everon" : "";
  const freshness = age => !Number.isFinite(age) ? "waiting" : age >= STALE_AFTER ? "stale" : "live";
  const formatDuration = value => {
    if (!Number.isFinite(value) || value < 0) return "";
    const total = Math.floor(value), hrs = Math.floor(total / 3600), mins = Math.floor((total % 3600) / 60);
    return hrs > 0 ? hrs + "h " + mins + "m" : mins > 0 ? mins + "m " + (total % 60) + "s" : total + "s";
  };
  const formatPercent = value => value === null || value < 0 ? "not reported" : value + "%";
  const formatStamp = value => {
    const stamp = new Date((Number.isFinite(value) ? value : NaN) * 1000);
    return Number.isFinite(stamp.getTime()) ? stamp.toLocaleString() : "";
  };
  function projectMeters(east, north, extent) {
    if (!extent || ![east, north].every(Number.isFinite) || east < extent.min_x || east > extent.max_x
        || north < extent.min_z || north > extent.max_z) return null;
    return {x: east - extent.min_x, y: extent.max_z - north};
  }

  // ── Lookup tables (labels and closed display sets; unknown codes read as the contract's conservative case) ──

  const openingModes = Object.freeze({
    off: {name: "Off", help: "No hello. An armed game stands down and keeps what it has; nothing is deleted."},
    observe: {name: "Observe", help: "Census, probes and shadow plans. The game spawns nothing."},
    maintain: {name: "Maintain", help: "Keeps the base layer ready while the server is empty. Nothing is added after the first deploy."},
    full: {name: "Full", help: "All tiers, patrols and the utility vehicle. Needs the owner's sign-off before use."},
  });
  const keeperNames = Object.freeze({observe: "Observe", maintain: "Maintain", full: "Full", halt: "Halted", none: "No policy"});
  const modeSources = Object.freeze({env: "the server environment", dashboard: "the dashboard"});
  const hosts = Object.freeze({component: "attached component", hook: "Conflict hook", relay: "Relay Rush bridge"});
  const scenarios = Object.freeze({ai_war_everon: "AI War Everon", relay_rush: "Relay Rush", conflict: "Conflict"});
  const capabilityNames = ["facts", "ledger", "census", "plan", "restore", "topup", "scale", "patrol", "vehicle", "outcomes",
    "store", "store_volatile", "carryover", "heal", "hazard_query", "clear_wire", "sight"];
  const phases = Object.freeze({starting: "Starting", empty: "Empty", cooldown: "Cooling down", staging: "Players connecting",
    unattended: "Connected, nobody deployed", live: "Players deployed", ended: "Match ended"});
  const postStates = Object.freeze({planned: "Planned", validating: "Validating", seeding: "Seeding", settling: "Settling",
    ready: "Ready", degraded: "Degraded", engaged: "Engaged by players", cleared: "Cleared by players",
    lost_seen: "Lost in sight of players", parked: "Parked (engine dormancy)", lost: "Lost unseen", restoring: "Restoring",
    blocked: "Blocked", rejected: "Rejected", retired: "Retired", withdrawn: "Withdrawn", removed: "Removed by an editor",
    legacy: "Legacy post (observed)"});
  const played = new Set(["engaged", "cleared", "lost_seen"]);
  const inProgress = new Set(["planned", "validating", "seeding", "settling", "restoring", "parked"]);
  const rowStatuses = Object.freeze({ready: "Ready", degraded: "Degraded", pending: "In progress", played: "Played",
    withdrawn: "Withdrawn", observed: "Observed (legacy)", fault: "Not standing"});
  const checkStates = Object.freeze({ok: "OK", pending: "Pending", degraded: "Degraded", failed: "Failed", unsupported: "Unsupported"});
  const profileStates = Object.freeze({ready: "Ready", preparing: "Preparing", degraded: "Degraded", unsupported: "Unsupported",
    stale: "Stale", off: "Off"});
  const grades = Object.freeze({reported: "Reported by the game", inferred: "Inferred from legacy fields"});
  const checkLabels = Object.freeze({
    profile: "Scenario profile", runtime: "Core runtime negotiated and fresh", atlas: "Terrain atlas loaded",
    draw: "Draw known", world: "World not restored from a save", census: "Census complete with usable sites",
    policy: "Policy echoed by the game", plan: "Plan applied for this draw", posts: "Every live post staffed",
    bleeding: "Nobody bleeding or unconscious", attrition: "No unattended attrition in the last hour",
    refill: "No failed base-layer post waiting", band: "Peak band served", starter: "Starter objective",
    supply_route: "Supply route on offer", ledger: "AI budget inside its lines", keep_clear: "Keep-clear data held",
    director: "Director runtime live",
  });
  // Reason codes of the readiness check (opening_profiles), post and verdict reasons (contract 9.2) and ack reasons
  // (9.3). An unlisted code is shown as its words; nothing here decides anything.
  const reasonText = Object.freeze({
    // readiness check
    atlas_missing: "No atlas for this terrain", draw_unknown: "The draw never became known in this world",
    restored_world: "World restored from a save: the keeper seeds nothing", keep_clear_data_missing: "Keep-clear data missing",
    underserved_band: "More players than the planned tiers serve", no_core_runtime_reported: "No Core runtime reported",
    core_runtime_missing: "Not supported by this Core", not_negotiated: "Not negotiated yet", report_stale: "Game report is stale",
    no_profile: "No readiness profile for this terrain and scenario", facts_not_reported: "Match facts not reported",
    facts_not_ready: "Waiting for the draw", census_not_supported: "Census not supported by this Core",
    census_incomplete: "Census still enumerating", no_usable_sites: "No usable sites for this draw",
    probes_pending: "Site probes pending", policy_mismatch: "Policy in force differs from the setting",
    plan_not_supported: "Plans not supported by this Core", draw_mismatch: "Plan was made for another draw",
    no_posts: "Plan has no posts", no_live_posts: "No live posts yet",
    rows_not_reported: "Live rows beyond the report page that the game does not count ready",
    policy_not_applied: "The policy sent is not in force yet", operation_in_flight: "An operation is waiting for the game",
    topup_while_connected: "A post was topped up while players were connected", starter_done: "Starter objective done",
    fitness_not_reported: "Member fitness not reported",
    opening_not_reported: "No opening report", opening_shed: "Opening report shed for size",
    opening_session_mismatch: "Opening report from another session",
    refill_pending: "A refill is pending", treat_cap: "Treatment cap reached", low_blood: "A member is low on blood",
    low_health: "A member is badly hurt", understaffed: "Fewer fit members than planned", incapacitated: "A member is unconscious",
    bleeding: "A member is bleeding", spawn_injury: "Hurt while settling", bleed_out: "Bled out", steady: "Steady losses",
    no_objective: "No objective base named", objective_pending: "Objective not named yet",
    starter_off: "Starter keeper off", starter_unsupported: "Starter needs Core 1.0.15", starter_not_reported: "Starter not reported",
    starter_issued: "Starter issued, not active yet", starter_refreshing: "Starter refreshing",
    starter_refresh_due: "Starter refresh due", starter_short: "Starter runs short while someone is connected",
    starter_exhausted: "Starter attempts used up", starter_yielded: "Starter yielded to the Director",
    starter_unknown_state: "Starter state unknown", no_supply_routes: "No supply route available",
    routes_not_allowed: "No supply route allowed for this draw", no_decision_source: "Neither rules nor a model can start routes",
    not_permitted: "Supply routes not permitted now", side_operations_not_reported: "Supply operations not reported",
    ledger_not_reported: "AI budget not reported", ledger_unbalanced: "AI budget categories do not add up",
    over_engine_limit: "Over the engine AI limit", over_line_post: "Opening posts over their line",
    over_line_other: "Other Core AI over its line", low_fps: "Server frame rate below 22", fps_not_measured: "Frame rate not measured yet",
    connected_placement_advertised: "Core advertises placing while players are connected", zones_not_applied: "Keep-clear zones not applied yet",
    director_off: "Director off", director_not_live: "Director not live", director_not_reported: "Director not reported",
    // post and verdict reasons
    players_connected: "Players are connected", match_live: "The match is live",
    stored_plan: "Stored plan in force", authored_plan: "Authored fallback posts", observe_mode: "Observe mode",
    halted: "Keeper halted", no_policy: "No policy yet", no_plan: "No plan yet", played: "Played by players",
    withdrawn: "Withdrawn", hazard_prop: "Razor wire or another damaging prop nearby", site_hazard: "Site keeps hurting its guards",
    budget_exhausted: "Restore budget used up", tombstoned: "Inside a cleared area", players_near: "Players near",
    not_dry: "Not on dry land", too_steep: "Too steep", out_of_bounds: "Outside the map", hq_ring: "Too close to a main base",
    hold_ring: "Hold circle reaches a spawn ring", native_spawn: "On a stock patrol spawn point", unreachable: "Unreachable",
    on_structure: "On a structure", blocked: "Blocked", start_ring: "Too close to a player start", keep_clear: "Inside a keep-clear zone",
    no_vehicle: "Inside a no-vehicle zone", side_operation: "Near a supply route", base_owned: "Base owned by players",
    hostile_ai_near: "Other AI near", budget: "AI budget refused", engine_budget: "Engine AI budget refused",
    fps: "Server frame rate too low", hostile_cap: "Too many hostiles near players", backoff: "Waiting before a restore",
    player_cleared: "Cleared by players", players_present: "Players present", spawn_failed: "Spawn failed",
    nav_failed: "Navigation data not loaded", topup_cap: "Top-up cap reached",
    lost: "A post was lost unseen", rejected: "A post was rejected", retired: "A post was retired",
    removed: "Removed by an editor", legacy: "Legacy post (observed)",
    // ack reasons
    bad_action: "Unknown operation", malformed: "Malformed operation", observe_only: "Observe only",
    census_changed: "Census changed", match_ended: "Match ended", cooldown: "Server cooling down", episode_open: "Episode open",
    too_many_rows: "Too many rows", unknown_site: "Unknown site", site_unusable: "Site not usable", unknown_force: "Unknown force",
    bad_tier: "Bad tier", bad_order: "Bad order", bad_waypoints: "Bad waypoints", bad_alternate: "Bad alternate",
    too_many_soldiers: "Too many soldiers", bad_zones: "Bad zones", store_failed: "Applied; the game could not save it",
  });
  const attritionNames = Object.freeze({none: "None", spawn_injury: "Hurt while settling", bleed_out: "Bled out",
    self: "Self-inflicted (wire or fall)", steady: "Steady losses", combat_ai: "Combat with other AI",
    evicted: "Engine eviction", deleted: "Deleted", unknown: "Unknown (treated as steady losses)"});
  const waypointModes = Object.freeze({full: "Stock defend waypoint", no_turret: "No turret or smart actions",
    observe: "Observe, 10 m radius"});
  const planSources = Object.freeze({none: "No plan", wire: "Plan from the middleware",
    stored: "Stored plan (applied while the middleware was unreachable)", authored: "Authored posts (fallback)"});
  const episodeStates = Object.freeze({idle: "Idle (nobody deployed since the plan)", open: "Open (a player deployed)",
    suspended: "Suspended (empty again, not closed)"});
  const lossCauses = Object.freeze({player: "Player", editor: "Editor", ai: "Other AI", self: "Self (wire, fall or bleed-out)",
    deleted: "Deleted", evicted: "Evicted", other: "Other", unknown: "Unknown"});
  const playerBuckets = Object.freeze({none: "no player deployed", lt150: "a player under 150 m", lt400: "a player under 400 m",
    lt800: "a player under 800 m", gt800: "nearest player over 800 m"});
  const operationStates = Object.freeze({queued: "Queued · awaiting game", sent: "Sent · awaiting game",
    applied: "Applied · game confirmed", rejected: "Rejected", stale: "Stale · not confirmed"});
  const operationAliases = Object.freeze({pending: "queued", awaiting_ack: "sent", in_flight: "sent"});
  const operationActions = Object.freeze({policy: "Policy", plan: "Plan", clear: "Clear", stand_down: "Stand down"});
  const sources = Object.freeze({rules: "Rules", model: "Model", operator: "Operator", fallback: "Fallback"});
  const starterStates = Object.freeze({off: "Off", unsupported: "Unsupported", issued: "Issued", active: "Active",
    refreshing: "Refreshing", done: "Done", exhausted: "Exhausted"});
  const learningModes = Object.freeze({on: "Learning", frozen: "Frozen", off: "Off (priors only)"});
  const factorKinds = Object.freeze({flavour: "Flavour", axis: "Axis", objective: "Objective"});
  const zoneKinds = Object.freeze({keep_clear: "Keep clear", no_vehicle: "No vehicles"});
  const ledgerOwners = [["native", "Native enemies"], ["scenario", "Scenario waves"], ["post", "Opening posts"],
    ["command", "Command squads"], ["crew", "Vehicle crews"], ["placement", "Dashboard placements"],
    ["side_op", "Side operations"]];
  const ledgerExtras = [["dormant", "Dormant"], ["reserved", "Reserved"], ["vehicles", "Vehicles"], ["active", "Active AI (engine)"]];
  const ledgerLines = [["line_post", "Opening posts line"], ["line_other", "Other Core line"],
    ["reserve_native", "Native reserve"], ["reserve_scenario", "Scenario reserve"]];
  const ledgerCounters = [["denied_post", "Posts denied"], ["would_deny_command", "Commands that would be denied"],
    ["would_deny_crew", "Crews that would be denied"], ["would_deny_placement", "Placements that would be denied"]];
  const reasonLabel = value => value === "unknown" ? "Unknown reason" : reasonText[value] || words(value);

  // ── Read: untrusted JSON to a small validated object (whitelist every field, cap every list) ──

  function rows(values, fn, limit, key) {
    // key: a field name, or a function of the item, that de-duplicates (first one wins); none keeps every row.
    const result = new Map();
    for (const value of array(values)) {
      if (!plain(value)) continue;
      const item = fn(value);
      if (!item) continue;
      const id = typeof key === "function" ? key(item) : key ? item[key] : result.size;
      if (!result.has(id)) result.set(id, item);
      if (result.size >= limit) break;
    }
    return [...result.values()];
  }

  const siteIds = (values, limit) => [...new Set(array(values).map(siteId).filter(Boolean))].slice(0, limit);
  const readTerms = values => rows(values, row => {
    const name = code(row.name), value = num(row.value, -1e6, 1e6);
    return name && value !== null ? {name, value} : null;
  }, 16, "name");

  function readMode(data) {
    const source = plain(data.mode) ? data.mode : {mode: data.mode, source: data.mode_source,
      set_at: data.mode_set_at, revision: data.mode_revision, stood_down: data.stood_down};
    if (!known(openingModes, source.mode)) return null;
    return {
      mode: source.mode, source: pick(modeSources, source.source, "env"),
      set_at: num(source.set_at, 0, 1e11), revision: count(source.revision), stood_down: source.stood_down === true,
    };
  }

  function readRuntime(value) {
    if (!plain(value) || (value.version !== undefined && value.version !== 1)) return null;   // another version: ignored
    const session_id = sessionId(value.session_id);
    const terrain_id = value.terrain_id === "everon" || value.terrain_id === "arland" ? value.terrain_id : "";
    const scenario_id = code(value.scenario_id);
    // An unknown stage is never a full report, but the game did send a runtime: read it as hello (rule R7).
    const stage = value.stage === "full" ? "full" : code(value.stage) ? "hello" : "";
    if (!session_id || !terrain_id || !scenario_id || !stage) return null;
    const capabilities = capabilityNames.filter(name => array(value.capabilities).includes(name));
    const runtime = {session_id, terrain_id, scenario_id, stage, build: buildId(value.build), host: pick(hosts, value.host, ""),
      armed: value.armed === true, capabilities, shed: int(value.shed, 0, 7), presence: null, facts: null, bases: [], ledger: null};
    if (stage !== "full") return runtime;
    const p = value.presence;
    if (plain(p)) {
      runtime.presence = {phase: pick(phases, p.phase, "unknown"), connected: int(p.connected, 0, 256),
        deployed: int(p.deployed, 0, 256), phase_s: seconds(p.phase_s), empty_s: seconds(p.empty_s), idle_s: seconds(p.idle_s)};
    }
    const f = value.facts;
    if (plain(f)) {
      runtime.facts = {ready: f.ready === true, draw_unknown: f.draw_unknown === true, restored: f.restored === true,
        history_incomplete: f.history_incomplete === true, player_faction: code(f.player_faction),
        hq_us: siteId(f.hq_us), hq_ussr: siteId(f.hq_ussr), native: code(f.native)};
    }
    runtime.bases = rows(value.bases, row => {
      const id = siteId(row.site_id);
      return id ? {site_id: id, owner: code(row.owner), spawn: row.spawn === true} : null;
    }, 32, "site_id");
    const l = value.ledger;
    if (plain(l)) {
      const ledger = {mode: code(l.mode), limit_source: code(l.limit_source), dormancy: l.dormancy === true,
        fps: int(l.fps, 0, 1000), census_age_s: int(l.census_age_s, 0, 4096)};
      for (const [key] of [...ledgerOwners, ...ledgerExtras, ...ledgerLines, ...ledgerCounters, ["total"], ["limit"], ["evictions"]]) {
        ledger[key] = int(l[key], 0, 4096);
      }
      runtime.ledger = ledger;
    }
    return runtime;
  }

  function readPost(row) {
    const id = rowId(row.row), site = siteId(row.site_id);
    if (!id || !site) return null;
    return {
      row: id, site_id: site, alt: int(row.alt, 0, 2), tier: int(row.tier, 0, 3), role: code(row.role), force: code(row.force),
      state: pick(postStates, row.state, "unknown"), reason: code(row.reason),
      alive: members(row.alive), staffed: members(row.staffed), planned: members(row.planned),
      hp_min: percent(row.hp_min), hp_30s: percent(row.hp_30s), blood_min: percent(row.blood_min),
      bleeding: members(row.bleeding), incap: members(row.incap), bleed_s: seconds(row.bleed_s),
      unseen_losses: small(row.unseen_losses),
      attrition: row.attrition === undefined || row.attrition === "" ? "none" : pick(attritionNames, row.attrition, "unknown"),
      restores: small(row.restores), budget_left: int(row.budget_left, 0, 5), next_restore_s: seconds(row.next_restore_s),
      topups: small(row.topups), latch: latchOf(row.latch), kills_player: members(row.kills_player),
      losses_other: members(row.losses_other), spawn_off_m: int(row.spawn_off_m, 0, 40), heals: small(row.heals),
      treated: small(row.treated), prop_m: int(row.prop_m, -1, 999), wp: pick(waypointModes, row.wp, "unknown"),
      x: metres(row.x), z: metres(row.z),
    };
  }

  // Withdrawn records of an earlier plan keep their row id, so (row, site, withdrawn) identifies a posts[] record.
  const postKey = row => row.row + "|" + row.site_id + (row.state === "withdrawn" ? "|w" : "");

  function readOpeningEnvelope(value, runtime) {
    if (!plain(value) || (value.version !== undefined && value.version !== 1)) return null;
    const session = sessionId(value.session_id);
    if (!session || (runtime && runtime.session_id !== session)) return null;
    const ack = plain(value.ack) ? value.ack : {};
    const policy = plain(value.policy) ? value.policy : {};
    const census = plain(value.census) ? value.census : {};
    const plan = plain(value.plan) ? value.plan : {};
    const episode = plain(value.episode) ? value.episode : {};
    const status = ack.status === "applied" || ack.status === "" ? ack.status : typeof ack.status === "string" ? "rejected" : "";
    return {
      session_id: session, revision: count(value.revision),
      ack: {operation_id: operationId(ack.operation_id), revision: count(ack.revision), status, reason: code(ack.reason)},
      // keeper: "none" while no policy is echoed (also when the field is missing), "unknown" for a code this
      // pane does not know (shown as such, never as "not echoed").
      policy: {keeper: typeof policy.keeper === "string" && policy.keeper ? pick(keeperNames, policy.keeper, "unknown") : "none",
        ledger: code(policy.ledger), max_tier: int(policy.max_tier, 0, 3),
        empty_s: count(policy.empty_s), redress_s: count(policy.redress_s), tombstone_s: count(policy.tombstone_s),
        tombstone_m: count(policy.tombstone_m), muster_s: count(policy.muster_s), scale_s: count(policy.scale_s),
        treat: int(policy.treat, 0, 1), hazard_query: int(policy.hazard_query, 0, 1), clear_wire: int(policy.clear_wire, 0, 1),
        zones: int(policy.zones, 0, 64)},
      census: {enumerated: int(census.enumerated, 0, 4096), verdicts: int(census.verdicts, 0, 4096),
        usable: int(census.usable, 0, 4096), pending: int(census.pending, 0, 4096), complete: census.complete === true},
      plan: {source: pick(planSources, plan.source, "none"), us_hq: siteId(plan.us_hq), objective_site: siteId(plan.objective_site),
        rows: int(plan.rows, 0, 24), tier_live: int(plan.tier_live, 0, 3), posts_live: int(plan.posts_live, 0, 24),
        posts_ready: int(plan.posts_ready, 0, 24)},
      episode: {seq: count(episode.seq), state: pick(episodeStates, episode.state, "open"), band_peak: int(episode.band_peak, -1, 3),
        peak_deployed: int(episode.peak_deployed, 0, 256), player_downs: count(episode.player_downs), closed: code(episode.closed)},
      // posts_total counts plan rows, withdrawn records and legacy records together: it can exceed 24.
      store: code(value.store), posts_total: count(value.posts_total),
      posts: rows(value.posts, readPost, 24, postKey),
      losses: rows(value.losses, row => {
        const id = rowId(row.row);
        return id ? {seq: count(row.seq), row: id, site_id: siteId(row.site_id), t_s: seconds(row.t_s), cause: pick(lossCauses, row.cause, "unknown"),
          faction: code(row.faction), player: pick(playerBuckets, row.player, "none"), observer: row.observer === true,
          phase: pick(phases, row.phase, "unknown"), dormant: row.dormant === true, evictions: int(row.evictions, 0, 4096),
          active: int(row.active, 0, 4096), limit: int(row.limit, 0, 4096), foreign_m: int(row.foreign_m, -1, 999),
          drift_m: int(row.drift_m, 0, 100000), hp_before: percent(row.hp_before), blood_before: percent(row.blood_before),
          bleed_s: seconds(row.bleed_s), incap_before: row.incap_before === true, player_hurt: row.player_hurt === true} : null;
      }, 8),
      timeline: rows(value.timeline, row => {
        const id = rowId(row.row);
        return id ? {row: id, t_s: seconds(row.t_s), alive: members(row.alive), staffed: members(row.staffed),
          hp_min: percent(row.hp_min), blood_min: percent(row.blood_min)} : null;
      }, 24),
      tombstones: rows(value.tombstones, row => {
        const x = metres(row.x), z = metres(row.z), r = num(row.r, 1, 5000);   // metres: a number, not only an integer
        return x !== null && z !== null && r !== null ? {site_id: siteId(row.site_id), x, z, r} : null;
      }, 16),
    };
  }

  function readZone(row) {
    let x = metres(row.x), z = metres(row.z), r = num(row.r, 1, 5000);
    if (typeof row.pos === "string" && /^-?[0-9]{1,6}(\.[0-9])?,-?[0-9]{1,6}(\.[0-9])?$/.test(row.pos)) {
      [x, z] = row.pos.split(",").map(Number).map(metres);
      r = typeof row.r === "string" && /^[0-9]{1,4}$/.test(row.r) ? num(Number(row.r), 1, 5000) : r;
    }
    return x !== null && z !== null && r !== null ? {kind: pick(zoneKinds, row.kind, "keep_clear"), x, z, r} : null;
  }

  function readLearning(value) {
    if (!plain(value)) return null;
    const share = v => num(v, 0, 1), effect = v => num(v, -1, 1), plays = v => int(v, 0, 1048576);
    const sites = list => rows(list, row => {
      const id = siteId(row.site_id);
      return id ? {site_id: id, role: code(row.role), value: share(row.value), seeded: plays(row.seeded),
        contacted: plays(row.contacted), cleared: plays(row.cleared), lost_unseen: plays(row.lost_unseen)} : null;
    }, 32);
    return {
      mode: pick(learningModes, value.mode, ""), store: code(value.store), store_bytes: count(value.store_bytes),
      store_limit_bytes: count(value.store_limit_bytes), reward_version: count(value.reward_version),
      atlas_digest: count(value.atlas_digest), generation: count(value.generation), forced_theme: code(value.forced_theme),
      draws: rows(value.draws, draw => {
        const id = siteId(draw.draw);
        if (!id) return null;
        return {
          draw: id,
          arms: rows(draw.arms, arm => {
            const name = code(arm.arm);
            return name ? {arm: name, plays: plays(arm.plays), mean: share(arm.mean), pi: share(arm.pi),
              last_played: count(arm.last_played), mdd: share(arm.mdd)} : null;
          }, 32, "arm"),
          factors: rows(draw.factors, row => {
            const kind = pick(factorKinds, row.factor, ""), name = code(row.value);
            return kind && name ? {factor: kind, value: name, plays: plays(row.plays), effect: effect(row.effect),
              mdd: share(row.mdd)} : null;
          }, 48),
          governor: rows(draw.governor, row => {
            const band = int(row.band, 0, 3), factor = share(row.factor);
            return band !== null && factor !== null ? {band, factor} : null;
          }, 4, "band"),
        };
      }, 4, "draw"),
      best: sites(value.best_sites), worst: sites(value.worst_sites),
      bins: rows(value.bins, row => {
        const axis = code(row.axis), bin = int(row.bin, 0, 4096);
        return axis && bin !== null ? {axis, bin, role: code(row.role), value: share(row.value), seeded: plays(row.seeded)} : null;
      }, 16),
      reliability: rows(value.reliability, row => {
        const id = siteId(row.site_id);
        return id ? {site_id: id, reliability: share(row.reliability), seeded_any: plays(row.seeded_any),
          lost_unseen: plays(row.lost_unseen), site_hazard: plays(row.site_hazard), injury_seeds: plays(row.injury_seeds)} : null;
      }, 32, "site_id"),
      quarantined: rows(value.quarantined, row => {
        const id = siteId(row.site_id);
        return id ? {site_id: id, reason: code(row.reason), scope: code(row.scope), episodes_left: count(row.episodes_left)} : null;
      }, 32, "site_id"),
      bans: siteIds(value.bans, 64),
      pins: siteIds(value.pins, 64),
      population: rows(value.population, row => {
        const bucket = int(row.bucket, 0, 3);
        return bucket === null ? null : {bucket, bands: ["solo", "small", "medium", "large"].map(key => count(row[key]))};
      }, 4, "bucket"),
      episodes: rows(value.episodes, row => ({
        age_s: num(row.age_s, 0, 1e10), at: num(row.at, 0, 1e11),
        draw: siteId(row.draw), arm: code(row.arm), band_peak: int(row.band_peak, -1, 3),
        peak_deployed: int(row.peak_deployed, 0, 256), reward: share(row.reward), source: pick(sources, row.source, ""),
        // DESIGN 6.4: every reward term is shown per episode (E, P, C, R, O and the penalty Q, each 0 to 1).
        terms: rows(plain(row.terms) ? Object.entries(row.terms).map(([name, term]) => ({name, value: term})) : row.terms,
          term => {
            const name = code(term.name), termValue = share(term.value);
            return name && termValue !== null ? {name, value: termValue} : null;
          }, 8, "name"),
      }), 64),
    };
  }

  function readOpening(data) {
    if (!plain(data)) return null;
    const mode = readMode(data);
    if (!mode) return null;
    const runtime = readRuntime(data.runtime ?? data.core_runtime);
    const last = plain(data.last_runtime) ? data.last_runtime : {};
    const decision = plain(data.decision) ? data.decision : null;
    const operation = plain(data.operation) ? data.operation : null;
    const starter = plain(data.starter) ? data.starter : null;
    const profile = plain(data.profile) ? data.profile : null;
    return {
      mode, runtime,
      last_runtime: buildId(last.build) || sessionId(last.session_id)
        ? {build: buildId(last.build), session_id: sessionId(last.session_id)} : null,
      opening: runtime ? readOpeningEnvelope(data.opening ?? data.core_opening, runtime) : null,
      profile: profile ? {
        terrain: code(profile.terrain), scenario: code(profile.scenario), state: pick(profileStates, profile.state, "unsupported"),
        checks: rows(profile.checks, row => {
          const id = code(row.id);
          return id ? {id, state: pick(checkStates, row.state, "unsupported"), reason: code(row.reason) || (row.reason ? "unknown" : ""),
            grade: pick(grades, row.grade, "inferred")} : null;
        }, 32, "id"),
      } : null,
      operation: operation && known(operationStates, operationAliases[operation.state] || operation.state) ? {
        action: pick(operationActions, operation.action, ""), state: operationAliases[operation.state] || operation.state,
        revision: count(operation.revision),
        reason: code(operation.reason), at: num(operation.at, 0, 1e11), episode_kind: code(operation.episode_kind),
      } : null,
      decision: decision ? {
        theme: code(decision.theme), episode_kind: code(decision.episode_kind), source: pick(sources, decision.source, ""),
        terms: readTerms(decision.terms),
        slots: rows(decision.slots, row => {
          const id = rowId(row.row), site = siteId(row.site_id), utility = num(row.utility, -1e9, 1e9);
          return id && site ? {row: id, site_id: site, utility, terms: readTerms(row.terms)} : null;
        }, 24, "row"),
      } : null,
      sites: rows(data.sites, row => {
        const id = siteId(row.site_id), x = metres(row.x), z = metres(row.z);
        return id && x !== null && z !== null ? {site_id: id, x, z, r: num(row.r, 0, 5000), kind: code(row.kind),
          label: clean(row.label, 48)} : null;
      }, 512, "site_id"),
      zones: rows(data.zones, readZone, 64),
      starter: starter && known(starterStates, starter.state) ? {state: starter.state, site: siteId(starter.site),
        age_s: count(starter.age_s), ops_used: count(starter.ops_used), x: metres(starter.x), z: metres(starter.z),
        r: num(starter.r, 1, 5000)} : null,
      learning: readLearning(data.learning),
      director_leased: count(data.director_leased),
      log: rows(data.log, row => {
        const at = num(row.at, 0, 1e11), source = pick(sources, row.source, "");
        const label = clean(row.label), reason = code(row.reason);
        return source && (label || reason) ? {at, source, label, reason, state: code(row.state)} : null;
      }, 512).sort((a, b) => (b.at ?? 0) - (a.at ?? 0)).slice(0, 64),   // the newest 64, whatever order they came in
      atlas: data.atlas === "ok" || data.atlas === "missing" ? data.atlas : "",
      blood_ok: int(data.blood_ok, 50, 95) ?? BLOOD_OK,
      exchange: code(data.exchange),
      report_age_s: num(data.report_age_s, 0, 1e9),
    };
  }

  // ── View: the read plus host context into one state and the display rows ──

  function unfitReason(row, bloodOk = BLOOD_OK) {
    // Staffed means fit members equal planned (contract 3.2): never alive above zero, never alive equal to planned.
    // Mirrors opening_profiles._unfit_reason. A fitness number the pane could not read is never taken as fit.
    if (row.incap > 0) return "incapacitated";
    if (row.bleeding > 0) return "bleeding";
    if ([row.incap, row.bleeding, row.blood_min, row.hp_min].includes(null)) return "fitness_not_reported";
    if (row.blood_min >= 0 && row.blood_min < bloodOk) return "low_blood";
    if (row.hp_min >= 0 && row.hp_min < HEALTH_OK) return "low_health";
    // Fit members are a subset of the living: a row short of living members is short whatever staffed says.
    if ([row.staffed, row.planned, row.alive].includes(null) || row.staffed !== row.planned || row.alive < row.planned) {
      return "understaffed";
    }
    return "";
  }

  function rowStatus(row, bloodOk = BLOOD_OK) {
    // Mirrors opening_profiles._row_verdict for the card colour. A row is "ready" only when the game says ready AND
    // every member is fit; a bleeding or unconscious member, low blood or low health makes it degraded whatever the
    // game state says. Unknown states read as blocked (contract 9.1).
    if (played.has(row.state)) return {status: "played", reason: "played"};
    if (row.state === "withdrawn") return {status: "withdrawn", reason: "withdrawn"};
    if (row.state === "unknown" || row.state === "blocked") return {status: "pending", reason: row.reason || "blocked"};
    if (inProgress.has(row.state)) return {status: "pending", reason: row.state};
    const unfit = unfitReason(row, bloodOk);
    if (row.state === "legacy") {
      // An authored squad seeded before arming, observed only: a living post, not a fault, but never "ready".
      return unfit ? {status: "degraded", reason: unfit} : {status: "observed", reason: "legacy"};
    }
    if (row.state !== "ready" && row.state !== "degraded") return {status: "fault", reason: row.reason || row.state};
    if (row.state === "degraded") return {status: "degraded", reason: unfit || row.reason || "degraded"};
    return unfit ? {status: "degraded", reason: unfit} : {status: "ready", reason: ""};
  }

  function learningView(learning, now) {
    if (!learning) return null;
    const mdd = (value, n) => value ?? (n > 0 ? 0.5 / Math.sqrt(n) : null);   // 2 * 0.25 / sqrt(n), DESIGN 6.5
    const solo = row => row.band_peak === null || row.band_peak <= 0 || row.peak_deployed === 1;
    const age = row => row.age_s ?? (row.at !== null && Number.isFinite(now) ? Math.max(0, now - row.at) : null);
    const hidden = learning.episodes.filter(row => solo(row) && (age(row) === null || age(row) > SOLO_PRIVATE_S));
    const shown = learning.episodes.filter(row => !hidden.includes(row));
    const rewards = hidden.map(row => row.reward).filter(value => value !== null);
    return {
      ...learning,
      draws: learning.draws.map(draw => ({...draw,
        arms: draw.arms.map(arm => ({...arm, mdd: mdd(arm.mdd, arm.plays)})),
        factors: draw.factors.map(row => ({...row, mdd: mdd(row.mdd, row.plays)}))})),
      episodes: shown,
      solo_aggregate: hidden.length >= SOLO_MIN_AGGREGATE ? {episodes: hidden.length,
        mean_reward: rewards.length ? rewards.reduce((a, b) => a + b, 0) / rewards.length : null} : null,
      solo_withheld: hidden.length > 0 && hidden.length < SOLO_MIN_AGGREGATE,
    };
  }

  function pillFor(state, data, keeper) {
    // DESIGN 7.2: the pill comes from the game's echo, never from the middleware's setting alone.
    const setting = data ? openingModes[data.mode.mode].name : "";
    switch (state) {
      case "old-peer": return {text: "Not supported by this game's middleware", state: "old-peer"};
      case "blocked": return {text: "Readiness requests are not permitted", state: "old-peer"};
      case "unavailable": return {text: "Readiness unavailable", state: "waiting"};
      case "opening-stale": return {text: "Readiness data is stale", state: "stale"};
      case "off": return {text: "Off", state: "off"};
      case "unsupported": return {text: "Not supported by this Core", state: "unsupported"};
      case "no-runtime":
        return {text: "No Core runtime reported (Core 1.0.14 or the game-side kill switch)", state: "no-runtime"};
      case "live":
        if (keeper === "observe" || keeper === "maintain" || keeper === "full") return {text: keeperNames[keeper] + " · live", state: "live"};
        if (keeper === "halt") return {text: "Halted · live", state: "stale"};
        // The game echoed a keeper code this pane does not know: say so, never "not echoed".
        if (keeper === "unknown") return {text: "Unknown keeper mode · live", state: "stale"};
        return {text: "Set to " + setting + " · policy not echoed yet", state: "stale"};
      case "offline": return {text: "Set to " + setting + " · not negotiated", state: "offline"};
      default: return {text: "Set to " + setting + " · not negotiated", state: "stale"};   // hello, stale, waiting
    }
  }

  function openingView(data, {age = null, offline = false, fetchedAge = 0, failure = "", now = Date.now() / 1000} = {}) {
    const runtime = data?.runtime || null;
    const legacy = Boolean(data && !runtime && (data.last_runtime
      || data.profile?.checks.some(row => row.id === "runtime" && row.reason === "no_core_runtime_reported")));
    const reportAge = Number.isFinite(age) ? age
      : Number.isFinite(data?.report_age_s) ? data.report_age_s + Math.max(0, fetchedAge) : null;
    // Order: what the pane can know at all, then the setting, then the game's own report (7.2): no report within
    // 75 s reads "not negotiated" before anything is said about the runtime.
    const state = !data ? (failure === "old-peer" || failure === "blocked" ? failure : "unavailable")
      : fetchedAge >= STALE_AFTER ? "opening-stale"
      : data.mode.mode === "off" ? "off"
      : offline ? "offline"
      : freshness(reportAge) !== "live" ? freshness(reportAge)
      : !runtime ? (legacy ? "no-runtime" : "unsupported")
      : runtime.stage !== "full" ? "hello"
      : "live";
    const usable = Boolean(data) && state !== "opening-stale";
    const opening = usable && runtime?.stage === "full" ? data.opening : null;
    const keeper = opening?.policy.keeper || "";
    const sites = new Map(usable ? data.sites.map(row => [row.site_id, row]) : []);
    const siteLabel = id => sites.get(id)?.label || id;
    const decision = usable && opening ? data.decision : null;
    // A withdrawn record of an earlier plan keeps its old row id beside the new plan's row of the same id. Evidence
    // joins on the row id; only when two visible records share it do losses also need their site (a loss names the
    // site it happened at, which is not the site in use after a move to an alternate), and timeline points, which
    // carry no site, are then joined to neither record rather than to the wrong one.
    const rowUses = new Map();
    for (const row of opening?.posts || []) rowUses.set(row.row, (rowUses.get(row.row) || 0) + 1);
    const posts = !opening ? [] : opening.posts.map(row => {
      const verdict = rowStatus(row, data.blood_ok);
      const site = sites.get(row.site_id);
      const x = row.x ?? site?.x ?? null, z = row.z ?? site?.z ?? null;
      const shared = rowUses.get(row.row) > 1;
      const losses = opening.losses.filter(loss => loss.row === row.row && (!shared || loss.site_id === row.site_id));
      const timeline = shared ? [] : opening.timeline.filter(point => point.row === row.row)
        .sort((a, b) => (a.t_s ?? 0) - (b.t_s ?? 0));
      // Evidence dossier (decision 4): lost rows, bleeding or treated rows, and rows near a hazard or under attrition.
      // A count the pane could not read opens the dossier too: it is never taken as zero.
      const lost = ["lost", "lost_seen", "cleared", "restoring", "retired", "removed"].includes(row.state)
        || row.unseen_losses !== 0 || losses.length > 0;
      const bleeding = [row.bleeding, row.incap, row.treated, row.heals].some(value => value !== 0);
      const hazard = (row.prop_m ?? -1) >= 0 || ["hazard_prop", "site_hazard", "treat_cap"].includes(row.reason)
        || ["spawn_injury", "bleed_out", "self", "steady", "unknown"].includes(row.attrition);
      const slot = row.state === "withdrawn" ? null
        : decision?.slots.find(item => item.row === row.row && item.site_id === row.site_id) || null;
      return {...row, ...verdict, key: postKey(row), label: siteLabel(row.site_id), x, z, losses, timeline,
        timeline_shared: shared, slot, dossier: lost || bleeding || hazard,
        banned: Boolean(data.learning?.bans.includes(row.site_id))};
    }).sort((a, b) => (a.tier ?? 9) - (b.tier ?? 9) || a.row.localeCompare(b.row)
      || Number(a.state === "withdrawn") - Number(b.state === "withdrawn"));
    const ledger = usable && runtime?.ledger && runtime.capabilities.includes("ledger") ? runtime.ledger : null;
    const showChecks = usable && Boolean(data.profile);
    return {
      state, pill: pillFor(state, data, keeper), live: state === "live",
      mode: usable ? data.mode : null, runtime: usable ? runtime : null, last_runtime: usable ? data.last_runtime : null,
      opening, posts, ledger, director_leased: usable ? data.director_leased : null,
      posts_hidden: opening && opening.posts_total !== null ? Math.max(0, opening.posts_total - posts.length) : 0,
      profile: showChecks ? data.profile : null, operation: usable ? data.operation : null,
      decision, sites: usable ? data.sites : [], zones: usable ? data.zones : [],
      starter: usable ? data.starter : null, learning: usable ? learningView(data.learning, now) : null,
      log: usable ? data.log : [], atlas: usable ? data.atlas : "", exchange: usable ? data.exchange : "",
      report_age: reportAge, site_label: siteLabel,
      underserved: opening && opening.policy.max_tier !== null && opening.episode.band_peak !== null
        && opening.episode.band_peak >= opening.policy.max_tier + 2
        ? {rows_not_seeded: opening.plan.rows !== null && opening.plan.posts_live !== null
          ? Math.max(0, opening.plan.rows - opening.plan.posts_live) : null} : null,
    };
  }

  // ── Action: the exact POST body or null. Buttons are enabled by the same function. ──

  function learningIdentity(view) {
    const terrain_id = view.runtime?.terrain_id || view.profile?.terrain || "";
    const scenario_id = view.runtime?.scenario_id || view.profile?.scenario || "";
    return terrain_id && scenario_id ? {terrain_id, scenario_id} : null;
  }

  function knownSite(view, id) {
    return view.posts.some(row => row.site_id === id) || view.sites.some(row => row.site_id === id)
      || [view.learning?.best, view.learning?.worst, view.learning?.reliability, view.learning?.quarantined]
        .some(list => array(list).some(row => row.site_id === id));
  }

  function openingAction(view, action, fields = {}) {
    if (!view || !plain(fields) || typeof action !== "string") return null;
    const mode = view.mode;
    const revision = mode?.revision;
    if (action === "set_mode") {
      return mode && revision !== null && known(openingModes, fields.mode) && fields.mode !== mode.mode
        ? {action, mode: fields.mode, revision} : null;
    }
    if (action === "replan" || action === "stand_down") {
      const runtime = view.runtime;
      if (!view.live || !runtime || runtime.stage !== "full" || revision === null || mode.mode === "off"
          || fields.session_id !== runtime.session_id) return null;
      // An unknown phase is treated as live (contract 2.2): nothing is re-planned then.
      if (action === "replan" && (runtime.presence?.connected !== 0 || runtime.presence.phase === "unknown"
          || !runtime.capabilities.includes("plan"))) return null;
      return {action, session_id: runtime.session_id, revision};
    }
    const learning = view.learning;
    if (!learning) return null;
    if (["ban", "unban", "pin", "unpin"].includes(action)) {
      const id = siteId(fields.site_id);
      if (!id || !knownSite(view, id) && !learning.bans.includes(id) && !learning.pins.includes(id)) return null;
      const list = action.endsWith("ban") ? learning.bans : learning.pins;
      const on = action === "ban" || action === "pin";
      return list.includes(id) !== on ? {action, site_id: id} : null;
    }
    if (action === "force_theme") {
      const draw = view.runtime?.facts?.hq_us || "";
      const arms = learning.draws.find(row => row.draw === draw)?.arms || [];
      const theme = code(fields.theme);
      return theme && theme !== learning.forced_theme && arms.some(row => row.arm === theme) ? {action, theme} : null;
    }
    if (action === "freeze") return learning.mode === "on" ? {action} : null;
    if (action === "unfreeze") return learning.mode === "frozen" ? {action} : null;
    const identity = learningIdentity(view);
    if (!identity) return null;
    if (action === "export") return {action, ...identity};
    if (action === "reset") {
      return fields.confirm === identity.terrain_id ? {action, ...identity, confirm: identity.terrain_id} : null;
    }
    return null;                                  // restore, or anything else: never
  }

  // ── Map: plain rows for the #opening-layer. Never a player position or anything player-derived. ──

  function openingMapItems(view, extent) {
    const empty = {posts: [], tombstones: [], zones: [], starts: [], starter: null, stale: true};
    if (!view?.runtime || !["live", "stale", "off", "offline"].includes(view.state)) return empty;
    const sites = new Map(view.sites.map(row => [row.site_id, row]));
    const at = (x, z) => projectMeters(x, z, extent);
    const posts = view.posts.flatMap(row => {
      const point = row.status === "withdrawn" ? null : at(row.x, row.z);
      return point ? [{...point, label: row.label.slice(0, 24), status: row.status, state: row.state,
        strength: row.staffed !== null && row.planned !== null ? row.staffed + "/" + row.planned : "", r: DEFEND_M}] : [];
    });
    const tombstones = (view.opening?.tombstones || []).flatMap(row => {
      const point = at(row.x, row.z);
      return point ? [{...point, r: row.r}] : [];
    });
    const zones = view.zones.flatMap(row => {
      const point = at(row.x, row.z);
      return point ? [{...point, r: row.r, kind: row.kind}] : [];
    });
    const faction = view.runtime.facts?.player_faction;
    const starts = view.runtime.bases.flatMap(row => {
      const site = sites.get(row.site_id);
      const point = row.spawn && (!faction || row.owner === faction) && site ? at(site.x, site.z) : null;
      return point ? [{...point, r: START_M, label: (site.label || row.site_id).slice(0, 24)}] : [];
    });
    const starter = view.starter;
    const hold = starter && ["issued", "active", "refreshing"].includes(starter.state)
      ? (starter.x !== null && starter.z !== null ? starter : sites.get(starter.site)) : null;
    const holdPoint = hold ? at(hold.x, hold.z) : null;
    return {
      posts, tombstones, zones, starts, stale: view.state !== "live",
      starter: holdPoint ? {...holdPoint, r: starter.r ?? hold.r ?? 30, label: "Starter hold · " + starterStates[starter.state]} : null,
    };
  }

  // ── Controller ──

  function mount({getState, request, scheduleDraw, showStatus, node, svgNode, centerOn = null}) {
    const byId = id => document.getElementById(id);
    let data, failure = "", receipt, loading, busy, expiry, modeChoice = "", gameId = "", serial = 0;
    const openDossiers = new Set();
    const wants = () => Boolean(getState().visible || byId("show-opening")?.checked);
    const context = () => {
      const state = getState();
      return {age: state.age, offline: state.offline, failure,
        fetchedAge: Number.isFinite(receipt) ? (performance.now() - receipt) / 1000 : 0};
    };
    const current = () => openingView(data, context());
    const confirmed = message => typeof globalThis.confirm === "function" && globalThis.confirm(message) === true;
    const set = (id, text) => { const el = byId(id); if (el) el.textContent = text; };
    const show = (id, visible) => { const el = byId(id); if (el) el.hidden = !visible; };

    function reset() {
      serial++;
      data = receipt = loading = busy = undefined;
      failure = modeChoice = gameId = "";
      openDossiers.clear();
      clearTimeout(expiry);
      byId("opening-layer")?.replaceChildren();
      showStatus("", false, "opening-status");
      showStatus("", false, "opening-learning-status");
      render();
    }

    function sync() {
      const state = getState();
      if (gameId !== state.gameId) {
        reset();
        gameId = state.gameId;
      }
      if (wants()) render();
    }

    async function refresh(force = false) {
      sync();
      if (!gameId || !getState().configured || !wants() || (loading && !force)) return;
      const attempt = ++serial;
      loading = true;
      if (!data) render();
      let value = null, problem = "";
      try {
        value = await request(READ_FIELD);
      } catch (error) {
        const message = String(error?.message || "");
        problem = /\bHTTP 404\b|Unknown field view/.test(message) ? "old-peer"
          : /Request not permitted/.test(message) ? "blocked" : "error";
      }
      if (attempt !== serial || gameId !== getState().gameId) return;
      const next = readOpening(value);
      loading = false;
      failure = next ? "" : problem || "error";
      // A choice made against another revision is dropped, so a save never carries a revision its maker did not see.
      if (next?.mode.mode !== data?.mode.mode || next?.mode.revision !== data?.mode.revision) modeChoice = "";
      data = next || undefined;
      receipt = next ? performance.now() : undefined;
      render();
    }

    async function perform(action, fields, {question = "", learningStatus = false, done = ""} = {}) {
      const target = getState();
      const statusId = learningStatus ? "opening-learning-status" : "opening-status";
      if (!target.visible || !target.configured || busy) return;
      const payload = openingAction(current(), action, fields);
      if (!payload) return;
      if (question && !confirmed(question)) return;
      const run = busy = {};
      render();
      showStatus("Sending Readiness request to " + target.gameName + "…", false, statusId);
      const still = () => busy === run && gameId === target.gameId && gameId === getState().gameId;
      try {
        const reply = await request(WRITE_FIELD, "POST", payload);
        if (!still()) return;
        if (action === "set_mode") modeChoice = "";
        if (action === "export") saveExport(reply, payload);
        showStatus(done || "Request accepted by middleware.", false, statusId);
      } catch (error) {
        if (still()) showStatus(String(error?.message || "Request failed."), true, statusId);
      } finally {
        if (still()) {
          busy = undefined;
          await refresh(true);
        }
      }
    }

    function saveExport(reply, payload) {
      // Aggregates only; the middleware builds the export. The file never leaves the operator's browser.
      if (!plain(reply) || typeof Blob !== "function" || typeof URL?.createObjectURL !== "function") return;
      const href = URL.createObjectURL(new Blob([JSON.stringify(reply, null, 2)], {type: "application/json"}));
      const link = node("a");
      link.href = href;
      link.download = "aiwar-learning-" + payload.terrain_id + "-" + payload.scenario_id + ".json";
      link.click?.();
      setTimeout(() => URL.revokeObjectURL(href), 0);
    }

    function fact(list, label, value, className = "") {
      list.append(node("dt", label, className),
        node("dd", value === null || value === undefined || value === "" ? "Not reported" : String(value), className));
    }

    function renderHeader(view) {
      const pill = byId("opening-pill");
      if (pill) {
        pill.textContent = view.state === "unavailable" && loading ? "Loading…" : view.pill.text;
        pill.dataset.state = view.pill.state;
      }
      const state = getState(), runtime = view.runtime;
      set("opening-target", state.gameName ? "Controls apply to " + state.gameName : "");
      const last = Number.isFinite(view.report_age) ? " · SITREP " + Math.floor(view.report_age) + "s ago" : "";
      const terrain = mapName(runtime?.terrain_id) || runtime?.terrain_id || "";
      const scenario = scenarios[runtime?.scenario_id] || words(runtime?.scenario_id);
      const lastRuntime = view.last_runtime;
      const notes = {
        "old-peer": "This game's middleware does not offer the Readiness view. The rest of the dashboard keeps working.",
        blocked: "This dashboard page does not allow Readiness requests. Reload the page after updating the middleware.",
        unavailable: loading ? "Loading Readiness…" : failure ? "Readiness data unavailable." : "Waiting for the Readiness view.",
        "opening-stale": "Readiness data is stale. Refresh to check the current match.",
        off: "Opening mode is Off" + (data?.mode.stood_down ? "; the game was told to stand down." : ".")
          + " The game keeps whatever it already has.",
        unsupported: "This game has not reported a Core runtime. Readiness needs Core 1.0.15; checks below are inferred.",
        "no-runtime": "Last seen: Core " + (lastRuntime?.build || "build not reported") + " · session "
          + (lastRuntime?.session_id || "not reported") + ". Core 1.0.14 or the game-side kill switch sends no runtime.",
        offline: "Game telemetry is unavailable.",
        waiting: "Waiting for a game report.",
        stale: "Game telemetry is stale" + last + ". The game keeps the last accepted plan.",
        hello: "Core " + (runtime?.build || "") + " advertised the opening runtime" + last + ". It is not negotiated yet.",
        live: [terrain, scenario, runtime ? "Core " + (runtime.build || "?") + " · " + (hosts[runtime.host] || "host not reported") : ""]
          .filter(Boolean).join(" · ") + last,
      };
      set("opening-context", notes[view.state] || "");
      const runtimeLine = runtime ? ["Session " + runtime.session_id, "stage " + runtime.stage, runtime.armed ? "armed" : "not armed",
        runtime.capabilities.length ? "capabilities: " + runtime.capabilities.join(", ") : "no capabilities"].join(" · ") : "";
      set("opening-runtime", runtimeLine);
      show("opening-runtime", Boolean(runtimeLine));
      const policy = view.opening?.policy;
      const onOff = value => value === 1 ? "on" : value === 0 ? "off" : "?";
      const policyLine = policy && policy.keeper !== "none" ? "Policy in force (game echo): " + [
        keeperNames[policy.keeper] || "unknown keeper", "ledger " + (policy.ledger || "?"), "max tier " + (policy.max_tier ?? "?"),
        "empty " + (policy.empty_s ?? "?") + "s", "re-dress " + (policy.redress_s ?? "?") + "s",
        "tombstones " + (policy.tombstone_m ?? "?") + " m / " + (policy.tombstone_s ?? "?") + "s",
        "muster " + (policy.muster_s ?? "?") + "s", "late step-up " + (policy.scale_s ?? "?") + "s",
        "treatment " + onOff(policy.treat), "wire query " + onOff(policy.hazard_query),
        "wire removal " + onOff(policy.clear_wire), shownCount(policy.zones) + " zones"].join(" · ") : "";
      set("opening-policy", policyLine);
      show("opening-policy", Boolean(policyLine));
      const mode = view.mode;
      const choice = modeChoice || mode?.mode || "maintain";
      const select = byId("opening-mode");
      if (select) {
        select.value = choice;
        select.disabled = !mode || Boolean(busy);
      }
      set("opening-mode-help", openingModes[choice]?.help || "");
      set("opening-mode-source", !mode ? "" : "Mode " + openingModes[mode.mode].name + ", set by " + modeSources[mode.source]
        + (formatStamp(mode.set_at) ? " at " + formatStamp(mode.set_at) : "")
        + (mode.revision !== null ? " · revision " + mode.revision : "") + (mode.stood_down ? " · stood down" : ""));
      const writing = Boolean(busy);
      const fields = {session_id: runtime?.session_id};
      for (const [id, action, extra] of [["opening-set-mode", "set_mode", {mode: choice}],
        ["opening-replan", "replan", fields], ["opening-stand-down", "stand_down", fields]]) {
        const button = byId(id);
        if (button) button.disabled = writing || !openingAction(view, action, extra);
      }
      const connected = runtime?.presence?.connected;
      set("opening-replan-note", !view.live ? "Re-plan and Stand down need a live, negotiated game."
        : connected > 0 ? "Re-plan is refused while anyone is connected (" + connected + " now)."
        : "Re-plan replaces the plan only while the server is empty. Nothing standing is removed while anyone is connected.");
      const operation = view.operation;
      const opLine = operation ? [operationActions[operation.action] || "Operation", operationStates[operation.state],
        operation.reason ? reasonLabel(operation.reason) : "", operation.episode_kind ? words(operation.episode_kind) : "",
        operation.revision !== null ? "revision " + operation.revision : ""].filter(Boolean).join(" · ") : "";
      const opEl = byId("opening-operation");
      if (opEl) {
        opEl.textContent = opLine;
        opEl.hidden = !opLine;
        opEl.dataset.state = operation?.state || "";
      }
    }

    function renderChecks(view) {
      const profile = view.profile;
      show("opening-checks-panel", Boolean(profile));
      const badge = byId("opening-profile-state");
      if (badge) {
        badge.textContent = profile ? profileStates[profile.state] : "—";
        badge.dataset.state = profile?.state || "";
      }
      const inferred = profile?.checks.some(row => row.grade === "inferred");
      set("opening-checks-note", !profile ? "" : (inferred ? "Inferred from legacy fields: Core 1.0.14 can be at best unsupported. " : "")
        + (view.atlas === "missing" ? "No terrain atlas is loaded for this game. " : "")
        + "Each check names its evidence.");
      const list = byId("opening-checks");
      list?.replaceChildren(...(profile?.checks || []).map(row => {
        const card = node("li", "", "opening-check");
        card.dataset.state = row.state;
        const head = node("p", checkStates[row.state] + " · " + (checkLabels[row.id] || words(row.id)), "opening-check-state");
        head.dataset.state = row.state;
        card.append(head, node("p", [row.reason ? reasonLabel(row.reason) : "", grades[row.grade]].filter(Boolean).join(" · "), "meta"));
        return card;
      }));
      show("opening-checks-empty", Boolean(profile) && !profile.checks.length);
    }

    function dossier(row) {
      const box = node("details", "", "opening-dossier");
      const key = row.key;
      box.open = openDossiers.has(key);
      box.addEventListener("toggle", () => { if (box.open) openDossiers.add(key); else openDossiers.delete(key); });
      box.append(node("summary", "Evidence for " + row.label + (row.state === "withdrawn" ? " (withdrawn record)" : "")));
      const seed = node("p", ["Spawn moved " + shownCount(row.spawn_off_m) + " m from the verdict point",
        row.prop_m === null || row.prop_m < 0 ? "no damaging prop found" : "damaging prop " + row.prop_m + " m away",
        waypointModes[row.wp] || "waypoint mode not reported", "health 30 s after seed " + formatPercent(row.hp_30s),
        shownCount(row.heals) + " settle heals", shownCount(row.treated) + " treatments"].join(" · "), "meta tabular");
      box.append(seed);
      const points = row.timeline.map(point => node("li", "+" + formatDuration(point.t_s) + " · " + shownCount(point.staffed)
        + " fit of " + shownCount(point.alive) + " alive · lowest health " + formatPercent(point.hp_min)
        + " · lowest blood " + formatPercent(point.blood_min), "tabular"));
      const timeline = node("ul", "", "opening-dossier-list");
      timeline.append(...(points.length ? points : [node("li", row.timeline_shared
        ? "Timeline not shown: another record in this report uses the same row id."
        : "No timeline samples reported for this row.", "meta")]));
      const bledFor = value => value === null || value < 0 ? "not reported" : value === 0 ? "none" : formatDuration(value);
      const losses = node("ul", "", "opening-dossier-list");
      losses.append(...(row.losses.length ? row.losses.map(loss => node("li", ["+" + formatDuration(loss.t_s),
        "cause " + lossCauses[loss.cause] + (loss.cause === "ai" && loss.faction ? " (" + loss.faction + ")" : ""),
        "before the loss: health " + formatPercent(loss.hp_before) + ", blood " + formatPercent(loss.blood_before)
          + ", bleeding " + bledFor(loss.bleed_s) + (loss.incap_before ? ", unconscious" : ""),
        playerBuckets[loss.player] + (loss.observer ? ", observer near" : ""), loss.player_hurt ? "hurt by a player earlier" : "",
        "phase " + (phases[loss.phase] || "unknown"), loss.dormant ? "group dormant" : "",
        "engine " + shownCount(loss.active) + "/" + shownCount(loss.limit) + " AI, " + shownCount(loss.evictions) + " evictions",
        loss.foreign_m === null || loss.foreign_m < 0 ? "no other AI within 1 km" : "other AI " + loss.foreign_m + " m",
        "leader drift " + (loss.drift_m ?? "?") + " m"].filter(Boolean).join(" · "), "tabular"))
        : [node("li", "No losses reported for this row.", "meta")]));
      box.append(node("p", "Staffed and blood over time", "meta"), timeline, node("p", "Losses", "meta"), losses);
      return box;
    }

    function postCard(view, row, focusables) {
      const card = node("li", "", "opening-card");
      card.dataset.status = row.status;
      const head = node("p", [rowStatuses[row.status], row.reason ? reasonLabel(row.reason) : ""].filter(Boolean).join(" · "),
        "meta opening-row-state");
      head.dataset.status = row.status;
      card.append(head, node("strong", row.label + " · " + words(row.role || "post") + " · " + words(row.force || "force")));
      card.append(node("p", [
        shownCount(row.staffed) + " of " + shownCount(row.planned) + " staffed (fit)", shownCount(row.alive) + " alive",
        "lowest blood " + formatPercent(row.blood_min), "lowest health " + formatPercent(row.hp_min),
      ].join(" · "), "meta tabular"));
      card.append(node("p", [
        shownCount(row.bleeding) + " bleeding" + ((row.bleed_s ?? 0) > 0 ? " (longest " + formatDuration(row.bleed_s) + ")" : ""),
        shownCount(row.incap) + " unconscious", shownCount(row.treated) + " treatments", shownCount(row.heals) + " settle heals",
        waypointModes[row.wp] || "waypoint not reported",
      ].join(" · "), "meta tabular"));
      card.append(node("p", ["Game state " + (postStates[row.state] || "unknown"), "row " + row.row, "tier " + shownCount(row.tier),
        row.alt ? "alternate " + row.alt + " in use" : "primary site", "attrition " + (attritionNames[row.attrition] || "unknown"),
        row.latch ? "latch " + row.latch : "", shownCount(row.restores) + " restores, " + shownCount(row.budget_left) + " left",
        shownCount(row.unseen_losses) + " unseen losses"].filter(Boolean).join(" · "), "meta"));
      if (row.slot) {
        card.append(node("p", "Why here: utility " + (row.slot.utility === null ? "not reported" : String(row.slot.utility))
          + (row.slot.terms.length ? " (" + row.slot.terms.map(term => words(term.name) + " " + term.value).join(", ") + ")" : ""),
        "meta tabular"));
      }
      const actions = node("div", "", "actions");
      if (centerOn && row.x !== null && row.z !== null) {
        const center = node("button", "Center");
        center.type = "button";
        center.className = "compact";
        center.dataset.openingFocus = "center:" + row.key;
        center.setAttribute("aria-label", "Center the map on " + row.label);
        center.addEventListener("click", () => centerOn({x: row.x, y: getState().span - row.z}));
        actions.append(center);
        focusables.push(center);
      }
      const ban = node("button", "Ban site");
      ban.type = "button";
      ban.className = "compact";
      ban.dataset.openingFocus = "ban:" + row.key;
      ban.disabled = Boolean(busy) || !openingAction(view, "ban", {site_id: row.site_id});
      ban.setAttribute("aria-label", "Ban " + row.label + " from future plans");
      ban.addEventListener("click", () => {
        void perform("ban", {site_id: row.site_id}, {done: "Ban accepted by middleware. It applies to the next plan."});
      });
      actions.append(ban);
      focusables.push(ban);
      card.append(actions);
      if (row.dossier) card.append(dossier(row));
      return card;
    }

    function renderOpening(view) {
      const opening = view.opening;
      show("opening-plan-panel", Boolean(opening));
      const facts = byId("opening-plan-facts");
      if (facts) {
        facts.replaceChildren();
        if (opening) {
          const runtime = view.runtime, presence = runtime.presence, f = runtime.facts;
          fact(facts, "Draw", f?.ready ? "US at " + view.site_label(f.hq_us) + ", USSR at " + (f.hq_ussr ? view.site_label(f.hq_ussr) : "?")
            : f?.draw_unknown ? "Unknown (timed out)" : "Not known yet");
          const decision = view.decision;
          fact(facts, "Theme", decision?.theme ? words(decision.theme) + (decision.episode_kind ? " · " + words(decision.episode_kind) : "")
            + (decision.source ? " · " + sources[decision.source] : "") : "");
          fact(facts, "Plan", planSources[opening.plan.source] + (opening.plan.objective_site
            ? " · objective " + view.site_label(opening.plan.objective_site) : ""));
          fact(facts, "Live tier", opening.plan.tier_live === null ? "" : opening.plan.tier_live + " of max " + (opening.policy.max_tier ?? "?"));
          // Core counts every live row; this report may show only some of them (one page, live rows first), and
          // withdrawn and legacy records are outside the plan's live count.
          const shownLive = view.posts.filter(row => row.tier !== null && row.tier <= (opening.plan.tier_live ?? -1)
            && row.state !== "withdrawn" && row.state !== "legacy");
          fact(facts, "Posts ready", opening.plan.posts_live === null ? "" : "game counts " + shownCount(opening.plan.posts_ready)
            + " of " + opening.plan.posts_live + " live posts ready · " + shownLive.filter(row => row.status === "ready").length
            + " of " + shownLive.length + " shown here fit");
          fact(facts, "Phase", presence ? (phases[presence.phase] || "Unknown") + " · " + (presence.connected ?? "?") + " connected, "
            + (presence.deployed ?? "?") + " deployed" : "");
          fact(facts, "Episode", episodeStates[opening.episode.state] + " · peak band " + (opening.episode.band_peak ?? "?")
            + (opening.episode.closed ? " · last closed by " + words(opening.episode.closed) : ""));
          fact(facts, "Census", (opening.census.complete ? "complete" : "in progress") + " · " + (opening.census.usable ?? "?")
            + " usable of " + (opening.census.verdicts ?? "?") + " verdicts · " + shownCount(opening.census.pending) + " pending");
          fact(facts, "Profile store", opening.store || "");
          const starter = view.starter;
          if (starter) fact(facts, "Starter", starterStates[starter.state] + (starter.site ? " · " + view.site_label(starter.site) : "")
            + (starter.age_s !== null ? " · " + formatDuration(starter.age_s) + " old" : ""));
        }
      }
      const why = view.decision?.terms.length ? "Why: " + view.decision.terms.map(row => words(row.name) + " " + row.value).join(", ") : "";
      set("opening-why", why);
      show("opening-why", Boolean(why));
      const underserved = view.underserved;
      set("opening-underserved", underserved ? "More players came than the planned tiers serve (underserved band). "
        + (underserved.rows_not_seeded === null ? "" : underserved.rows_not_seeded + " planned rows were not seeded.") : "");
      show("opening-underserved", Boolean(underserved));
      const list = byId("opening-posts");
      const focus = document.activeElement?.dataset?.openingFocus;
      const focusables = [];
      list?.replaceChildren(...view.posts.map(row => postCard(view, row, focusables)));
      show("opening-posts-empty", Boolean(opening) && !view.posts.length);
      set("opening-posts-paged", view.posts_hidden > 0 ? view.posts_hidden + " more records (plan rows, withdrawn or legacy "
        + "posts) are not in this report. The game sends live rows first and rotates the rest." : "");
      show("opening-posts-paged", view.posts_hidden > 0);
      if (focus && getState().visible) focusables.find(button => button.dataset.openingFocus === focus && !button.disabled)
        ?.focus({preventScroll: true});
      const stones = opening?.tombstones.length || 0;
      set("opening-tombstones", !opening ? "" : stones ? stones + " cleared areas stand (no keeper spawn inside them)."
        : "No cleared areas stand.");
    }

    function renderBudget(view) {
      show("opening-budget-panel", Boolean(view.runtime && view.runtime.stage === "full"));
      const ledger = view.ledger;
      set("opening-budget-note", !view.runtime ? "" : !ledger ? "Not reported: this game sends no AI ledger."
        : "One count of living soldiers by owner against the engine's own limit (" + (ledger.limit_source || "source not reported")
          + ", mode " + (ledger.mode || "?") + ").");
      const list = byId("opening-budget");
      if (!list) return;
      list.replaceChildren();
      if (!ledger) return;
      fact(list, "Total in use", ledger.total === null || ledger.limit === null ? null : ledger.total + " / " + ledger.limit);
      for (const [key, name] of ledgerOwners) {
        fact(list, name, ledger[key]);
        if (key === "command" && (view.director_leased !== null || view.runtime.scenario_id === "conflict")) {
          fact(list, "of which leased by the Director", view.director_leased, "opening-sub-row");
        }
      }
      for (const [key, name] of [...ledgerExtras, ...ledgerLines, ...ledgerCounters]) fact(list, name, ledger[key]);
      fact(list, "Server FPS", ledger.fps === 0 ? "Not measured yet" : ledger.fps);
    }

    function learningButton(view, label, action, fields, focusables, done) {
      const button = node("button", label);
      button.type = "button";
      button.className = "compact";
      button.dataset.openingFocus = action + ":" + (fields.site_id || "");
      button.disabled = Boolean(busy) || !openingAction(view, action, fields);
      button.addEventListener("click", () => { void perform(action, fields, {learningStatus: true, done}); });
      focusables.push(button);
      return button;
    }

    function renderLearning(view) {
      const learning = view.learning;
      show("opening-learning-panel", Boolean(learning));
      const facts = byId("opening-learning-facts");
      const focus = document.activeElement?.dataset?.openingFocus;
      const focusables = [];
      if (facts) {
        facts.replaceChildren();
        if (learning) {
          fact(facts, "Learning", learningModes[learning.mode] || "");
          fact(facts, "Store", (learning.store || "state not reported") + (learning.store_bytes !== null && learning.store_limit_bytes !== null
            ? " · " + Math.ceil(learning.store_bytes / 1024) + " of " + Math.ceil(learning.store_limit_bytes / 1024) + " kB" : ""));
          fact(facts, "Reward version", learning.reward_version);
          fact(facts, "Atlas digest", learning.atlas_digest);
          fact(facts, "Forced theme for the next episode", learning.forced_theme ? words(learning.forced_theme) : "none");
          fact(facts, "Population prior", learning.population.length ? learning.population.map(row =>
            "bucket " + row.bucket + ": " + row.bands.map(value => value ?? "?").join("/")).join(" · ") : "");
        }
      }
      set("opening-learning-note", learning ? "Estimates show plays and the minimum detectable difference (0.5 / √n). "
        + "A gap smaller than that is noise." : "");
      const draws = byId("opening-learning-draws");
      const pct = value => value === null ? "?" : (value * 100).toFixed(1) + "%";   // the exact pi (DESIGN 6.8), to 0.1 %
      const signed = value => value === null ? "?" : (value >= 0 ? "+" : "") + value.toFixed(2);
      const mdd = value => value === null ? "not enough plays" : "±" + value.toFixed(2);
      draws?.replaceChildren(...(learning?.draws || []).map(draw => {
        const box = node("div", "", "stack opening-draw");
        box.append(node("h3", "Draw: US at " + view.site_label(draw.draw)));
        const arms = node("ul", "", "scroll-list opening-arms");
        arms.append(...draw.arms.map(arm => node("li", words(arm.arm) + " · " + shownCount(arm.plays) + " plays · mean "
          + (arm.mean === null ? "?" : arm.mean.toFixed(2)) + " " + mdd(arm.mdd) + " · next episode " + pct(arm.pi)
          + (arm.last_played ? " · last played episode " + arm.last_played : ""), "tabular")));
        const factors = node("ul", "", "scroll-list opening-factors");
        factors.append(...draw.factors.map(row => node("li", row.factor + " " + words(row.value) + " · effect " + signed(row.effect)
          + " " + mdd(row.mdd) + " · " + shownCount(row.plays) + " plays", "tabular")));
        box.append(node("p", "Arms", "meta"), arms, node("p", "Factor effects", "meta"), factors);
        if (draw.governor.length) {
          box.append(node("p", "Difficulty governor: " + draw.governor.map(row => "band " + row.band + " × " + row.factor.toFixed(2))
            .join(", "), "meta tabular"));
        }
        return box;
      }));
      const siteRow = (row, extra) => {
        const item = node("li", view.site_label(row.site_id) + " · " + extra, "tabular");
        const actions = node("div", "", "actions");
        actions.append(learningButton(view, "Ban", "ban", {site_id: row.site_id}, focusables, "Ban accepted by middleware."),
          learningButton(view, "Pin", "pin", {site_id: row.site_id}, focusables, "Pin accepted by middleware."));
        item.append(actions);
        return item;
      };
      const value = row => "value " + (row.value === null ? "?" : row.value.toFixed(2)) + " · seeded " + shownCount(row.seeded)
        + ", contacted " + shownCount(row.contacted) + ", cleared " + shownCount(row.cleared) + ", lost unseen " + shownCount(row.lost_unseen);
      byId("opening-learning-sites")?.replaceChildren(
        ...(learning?.best || []).map(row => siteRow(row, "best · " + value(row))),
        ...(learning?.worst || []).map(row => siteRow(row, "worst · " + value(row))),
        ...(learning?.bins || []).map(row => node("li", "axis " + words(row.axis) + ", bin " + row.bin + " · value "
          + (row.value === null ? "?" : row.value.toFixed(2)) + " · seeded " + shownCount(row.seeded), "tabular")));
      const reliability = byId("opening-learning-reliability");
      reliability?.replaceChildren(
        ...(learning?.reliability || []).map(row => node("li", view.site_label(row.site_id) + " · reliability "
          + (row.reliability === null ? "?" : row.reliability.toFixed(2)) + " · " + shownCount(row.injury_seeds) + " injury seeds, "
          + shownCount(row.lost_unseen) + " unseen losses, " + shownCount(row.site_hazard) + " hazard events in " + shownCount(row.seeded_any)
          + " seeds", "tabular")),
        ...(learning?.quarantined || []).map(row => {
          const item = node("li", "Quarantined · " + view.site_label(row.site_id) + " · " + (row.reason ? reasonLabel(row.reason) : "reason not reported")
            + (row.episodes_left !== null ? " · " + row.episodes_left + " episodes left" : ""), "tabular");
          const post = view.posts.find(post => post.site_id === row.site_id && post.dossier && post.state !== "withdrawn")
            || view.posts.find(post => post.site_id === row.site_id && post.dossier);
          if (post) {
            const link = node("button", "Show evidence");
            link.type = "button";
            link.className = "compact";
            link.addEventListener("click", () => {
              openDossiers.add(post.key);
              render();
            });
            item.append(link);
          }
          return item;
        }));
      const controls = byId("opening-learning-controls");
      controls?.replaceChildren(
        ...(learning?.bans || []).map(id => {
          const item = node("li", "Banned · " + view.site_label(id), "tabular");
          item.append(learningButton(view, "Unban", "unban", {site_id: id}, focusables, "Unban accepted by middleware."));
          return item;
        }),
        ...(learning?.pins || []).map(id => {
          const item = node("li", "Pinned · " + view.site_label(id), "tabular");
          item.append(learningButton(view, "Unpin", "unpin", {site_id: id}, focusables, "Unpin accepted by middleware."));
          return item;
        }));
      show("opening-learning-controls", Boolean(learning?.bans.length || learning?.pins.length));
      byId("opening-learning-episodes")?.replaceChildren(...(learning?.episodes || []).map(row => node("li", [
        row.draw ? "US at " + view.site_label(row.draw) : "", row.arm ? words(row.arm) : "", "band " + (row.band_peak ?? "?"),
        "reward " + (row.reward === null ? "?" : row.reward.toFixed(2)) + (row.terms.length ? " (" + row.terms.map(term =>
          (term.name.length === 1 ? term.name.toUpperCase() : words(term.name)) + " " + term.value.toFixed(2)).join(", ") + ")" : ""),
        row.source ? sources[row.source] : ""].filter(Boolean).join(" · "),
      "tabular")));
      const aggregate = learning?.solo_aggregate;
      set("opening-learning-solo", aggregate ? "Older solo episodes (aggregated): " + aggregate.episodes + " episodes, mean reward "
        + (aggregate.mean_reward === null ? "?" : aggregate.mean_reward.toFixed(2)) + "."
        : learning?.solo_withheld ? "Solo episodes older than 7 days are shown only in aggregates of at least 5 episodes." : "");
      const draw = view.runtime?.facts?.hq_us || "";
      const arms = learning?.draws.find(row => row.draw === draw)?.arms || [];
      const theme = byId("opening-theme");
      if (theme) {
        const previous = theme.value;
        const options = arms.map(arm => {
          const option = node("option", words(arm.arm));
          option.value = arm.arm;
          return option;
        });
        const placeholder = node("option", arms.length ? "Choose a theme" : "No themes for this draw");
        placeholder.value = "";
        theme.replaceChildren(placeholder, ...options);
        theme.value = arms.some(arm => arm.arm === previous) ? previous : "";
        theme.disabled = !arms.length || Boolean(busy);
      }
      const writing = Boolean(busy);
      const button = (id, action, fields = {}) => { const el = byId(id); if (el) el.disabled = writing || !openingAction(view, action, fields); };
      button("opening-force-theme", "force_theme", {theme: theme?.value});
      const freeze = byId("opening-freeze");
      if (freeze) {
        const frozen = learning?.mode === "frozen";
        freeze.textContent = frozen ? "Resume learning" : "Freeze learning";
        freeze.disabled = writing || !openingAction(view, frozen ? "unfreeze" : "freeze");
      }
      button("opening-export", "export");
      const identity = learningIdentity(view);
      set("opening-reset-label", identity ? "Type " + identity.terrain_id + " to reset learning for "
        + (scenarios[identity.scenario_id] || words(identity.scenario_id)) + " on " + (mapName(identity.terrain_id) || identity.terrain_id)
        : "Reset learning needs a known terrain and scenario.");
      button("opening-reset", "reset", {confirm: byId("opening-reset-confirm")?.value});
      if (focus && getState().visible) focusables.find(el => el.dataset.openingFocus === focus && !el.disabled)?.focus({preventScroll: true});
    }

    function renderLog(view) {
      show("opening-log-panel", Boolean(view.mode));
      byId("opening-log")?.replaceChildren(...view.log.map(row => {
        const card = node("li", "", "opening-log-row");
        const stamp = formatStamp(row.at);
        if (stamp) card.append(node("p", stamp, "meta tabular"));
        card.append(node("p", [sources[row.source], row.state ? words(row.state) : ""].filter(Boolean).join(" · "), "meta"),
          node("strong", row.label || reasonLabel(row.reason)));
        if (row.label && row.reason) card.append(node("p", reasonLabel(row.reason), "meta"));
        return card;
      }));
      show("opening-log-empty", Boolean(view.mode) && !view.log.length);
    }

    function render() {
      const view = current();
      renderHeader(view);
      renderChecks(view);
      renderOpening(view);
      renderBudget(view);
      renderLearning(view);
      renderLog(view);
      clearTimeout(expiry);
      if (wants() && data) {
        const age = getState().age;
        const remaining = [age, (performance.now() - receipt) / 1000]
          .filter(value => Number.isFinite(value) && value < STALE_AFTER).map(value => (STALE_AFTER - value) * 1000);
        if (remaining.length) expiry = setTimeout(render, Math.ceil(Math.min(...remaining)) + 1);
      }
      scheduleDraw();
    }

    function draw() {
      // Paint only: the host calls this inside its animation frame.
      const layer = byId("opening-layer");
      if (!layer) return;
      layer.replaceChildren();
      const state = getState(), toggle = byId("show-opening");
      if (!state.ready || (toggle ? !toggle.checked : !state.visible)) return;
      const view = current();
      if (!view.runtime || view.runtime.terrain_id !== state.terrainId || state.calibrated === false) return;
      const items = openingMapItems(view, {min_x: 0, min_z: 0, max_x: state.span, max_z: state.span});
      layer.dataset.stale = String(items.stale);
      const mpp = state.metersPerPixel;
      const labels = Boolean(byId("show-labels")?.checked);
      const group = (row, kind, title) => {
        const g = svgNode("g", {transform: "translate(" + row.x + " " + row.y + ")", "data-opening-marker": kind});
        const t = svgNode("title");
        t.textContent = title;
        g.append(t);
        return g;
      };
      for (const row of items.zones) {
        const g = group(row, "zone", zoneKinds[row.kind] + " · " + Math.round(row.r) + " m");
        g.append(svgNode("circle", {r: row.r, class: "opening-map-zone " + row.kind}));
        layer.append(g);
      }
      for (const row of items.tombstones) {
        const g = group(row, "tombstone", "Cleared area · no keeper spawn inside · " + row.r + " m");
        g.append(svgNode("circle", {r: row.r, class: "opening-map-tombstone"}));
        layer.append(g);
      }
      for (const row of items.starts) {
        const g = group(row, "start", "Player start · " + row.label + " · keeper posts stay " + row.r + " m away");
        g.append(svgNode("circle", {r: row.r, class: "opening-map-start"}));
        layer.append(g);
      }
      if (items.starter) {
        const g = group(items.starter, "starter", items.starter.label);
        g.append(svgNode("circle", {r: items.starter.r, class: "opening-map-starter"}));
        layer.append(g);
      }
      for (const row of items.posts) {
        const g = group(row, "post", [row.label, rowStatuses[row.status], row.strength].filter(Boolean).join(" · "));
        g.append(svgNode("circle", {r: row.r, class: "opening-map-guard " + row.status}),
          svgNode("circle", {r: 6 * mpp, class: "opening-map-post " + row.status}));
        if (labels) {
          const text = svgNode("text", {y: -11 * mpp, class: "opening-map-label", "font-size": 11 * mpp});
          text.textContent = [row.label, row.strength].filter(Boolean).join(" · ");
          g.append(text);
        }
        layer.append(g);
      }
    }

    const on = (id, type, listener) => byId(id)?.addEventListener(type, listener);
    on("opening-mode", "change", event => {
      modeChoice = known(openingModes, event.target.value) ? event.target.value : "";
      render();
    });
    on("opening-mode-form", "submit", event => {
      event.preventDefault();
      const mode = byId("opening-mode")?.value;
      const name = getState().gameName || "this game";
      void perform("set_mode", {mode}, {
        question: mode === "off" ? "Switch the opening mode of " + name + " to Off? The game is told to stand down." : "",
        done: "Mode request accepted by middleware. The pill changes when the game echoes the policy.",
      });
    });
    on("opening-replan", "click", () => {
      void perform("replan", {session_id: current().runtime?.session_id}, {
        question: "Re-plan the opening of " + (getState().gameName || "this game") + "? The game applies it only while empty.",
        done: "Re-plan queued. The game must acknowledge it before anything changes.",
      });
    });
    on("opening-stand-down", "click", () => {
      void perform("stand_down", {session_id: current().runtime?.session_id}, {
        question: "Tell " + (getState().gameName || "this game") + " to stand down? Nothing is deleted.",
        done: "Stand down queued. The game confirms it in its next report.",
      });
    });
    on("opening-theme", "change", () => render());
    on("opening-theme-form", "submit", event => {
      event.preventDefault();
      void perform("force_theme", {theme: byId("opening-theme")?.value}, {learningStatus: true,
        done: "Theme accepted by middleware for the next episode."});
    });
    on("opening-freeze", "click", () => {
      const frozen = current().learning?.mode === "frozen";
      void perform(frozen ? "unfreeze" : "freeze", {}, {learningStatus: true,
        done: frozen ? "Learning resumed." : "Learning frozen. Plans keep using what was learned."});
    });
    on("opening-export", "click", () => { void perform("export", {}, {learningStatus: true, done: "Export saved."}); });
    on("opening-reset-confirm", "input", () => render());
    on("opening-reset-form", "submit", event => {
      event.preventDefault();
      const input = byId("opening-reset-confirm");
      const identity = learningIdentity(current());
      void perform("reset", {confirm: input?.value}, {learningStatus: true,
        question: "Reset what was learned for " + (identity ? (scenarios[identity.scenario_id] || words(identity.scenario_id))
          + " on " + (mapName(identity.terrain_id) || identity.terrain_id) : "this game") + " on "
          + (getState().gameName || "this game") + "? This cannot be undone.",
        done: "Learning reset for this terrain and scenario. Session data was not touched."}).then(() => {
        if (input) input.value = "";
      });
    });
    on("show-opening", "change", () => { void refresh(); scheduleDraw(); });
    return {reset, sync, refresh, draw};
  }

  const api = {mount, readOpening, openingView, openingAction, openingMapItems};
  globalThis.AIWarDashboardOpening = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
