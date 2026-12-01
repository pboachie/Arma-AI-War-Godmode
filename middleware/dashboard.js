"use strict";
(() => {
  const WORLD = 12800;
  const STALE_AFTER = 75;
  const KINDS = {player: "Player", friendly: "Friendly AI", enemy: "Enemy AI", vehicle: "Vehicle", site: "Site"};
  const VALID_GAME_ID = /^[a-z0-9][a-z0-9_-]{0,39}$/;
  const VALID_GROUP_ID = /^[a-zA-Z0-9_.:-]{1,64}$/;
  const MAP_PROFILES_PATH = "/api/dashboard/maps";
  const FIELD_READS = new Set(["content", "secrets", "intel", "director", "opening"]);
  const FIELD_WRITES = new Set(["drafts", "action", "suggest", "orders", "director-action", "placeables-search",
    "placeables-place", "opening_action"]);
  // Field aliases are lower-case letters, hyphens and underscores ("opening_action"); the sets above are the allowlist.
  const FIELD_PATH = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/field\/([a-z][a-z_-]{0,39})$/;
  const DIAGNOSTIC_VIEWS = new Set([
    "game", "commands", "tactical", "plan", "campaign", "health", "stats", "metrics",
    "server", "serverMetrics", "rcon", "behavior", "logs", "agents", "replays", "reports",
  ]);
  const BUILTIN_TERRAINS = Object.freeze({
    everon: {id: "everon", name: "Everon", size_m: WORLD, basemap: "everon", grid_step_m: 1000},
    arland: {id: "arland", name: "Arland", size_m: 4096, basemap: "arland", grid_step_m: 500},
  });
  const isBuiltinTerrain = id => typeof id === "string" && Object.hasOwn(BUILTIN_TERRAINS, id);
  const array = value => Array.isArray(value) ? value : [];
  const clean = (value, length = 180) => typeof value === "string" ? value.trim().slice(0, length) : "";
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  const label = value => clean(value).replace(/_/g, " ");
  const normalizeHeading = degrees => Number.isFinite(degrees) ? (degrees % 360 + 360) % 360 : null;
  const showHeading = degrees => (Math.round(degrees) % 360) + "°";
  const formatTime = hours => {
    if (!Number.isFinite(hours) || hours < 0 || hours > 24) return "";
    const minutes = Math.round(hours * 60) % 1440;
    return String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0");
  };
  const formatDuration = seconds => {
    if (!Number.isFinite(seconds) || seconds < 0) return "";
    const total = Math.floor(seconds);
    const hrs = Math.floor(total / 3600);
    const mins = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hrs > 0) return hrs + "h " + mins + "m";
    if (mins > 0) return mins + "m " + secs + "s";
    return secs + "s";
  };

  function projectPosition(position, worldSize = WORLD) {
    // Enfusion is [X east, Y altitude, Z north]. Both satellite and grid are north-up.
    const span = Number.isFinite(worldSize) && worldSize > 0 ? worldSize : WORLD;
    if (!Array.isArray(position) || position.length !== 3) return null;
    const [east, altitude, north] = position;
    if (![east, altitude, north].every(Number.isFinite) || (east === 0 && altitude === 0 && north === 0)) return null;
    if (east < 0 || east > span || north < 0 || north > span) return null;
    return {east, north, altitude, x: east, y: span - north};
  }

  function scopedNativeAI(intel, scope, terrain, age, offline = false) {
    const live = intel?.native_live ?? intel?.live;
    return scope?.calibrated === true && live?.session_id && live.session_id === scope.session_id
      && live.terrain_id === scope.terrain_id && scope.terrain_id === terrain && freshness(age, offline) === "live"
      ? array(intel.native_ai_tracks) : [];
  }

  function buildTracks(state, worldSize = WORLD, nativeAI = []) {
    // Older Conflict reports put VehicleManager rows in enemy_units. The explicit
    // vehicle layer wins when both sources report the same object.
    const friendly = array(state?.friendly_units);
    const enemy = array(state?.enemy_units);
    const legacyVehicles = [...enemy, ...friendly].filter(row => row?.unit_type === "vehicle");
    const sources = [
      ["site", array(state?.spawn_anchors), "anchor_id"],
      ["enemy", enemy.filter(row => row?.unit_type !== "vehicle"), "unit_id"],
      ["friendly", friendly.filter(row => row?.unit_type !== "vehicle"), "unit_id"],
      ["vehicle", [...legacyVehicles, ...array(state?.vehicle_states)], "vehicle_id"],
      ["player", array(state?.players), "player_id"],
    ];
    const tracks = new Map();
    for (const [kind, rows, keyField] of sources) {
      for (const [index, row] of rows.entries()) {
        if (!row || typeof row !== "object") continue;
        const point = projectPosition(row.position, worldSize);
        if (!point) continue;
        const reportedId = row[keyField] ?? row.id ?? row.unit_id;
        const identity = Number.isInteger(reportedId) ? String(reportedId) : clean(reportedId, 64);
        const key = kind + ":" + (identity ? "id:" + identity : "row:" + index);
        const name = clean(row.name) || (kind === "player" && identity ? "Player #" + identity : identity)
          || KINDS[kind] + " " + (index + 1);
        const healthPct = Number.isFinite(row.health_pct) && row.health_pct >= 0 && row.health_pct <= 1 ? row.health_pct : null;
        const health = healthPct !== null ? Math.round(healthPct * 100) + "% health" : "";
        const unitType = label(row.unit_type || row.vehicle_type || row.anchor_type);
        const order = label(row.current_order || row.control_state);
        const mounted = kind === "player" && typeof row.is_in_vehicle === "boolean" ? row.is_in_vehicle : null;
        const vehicle = [row.vehicle_label, row.vehicle_type, row.vehicle].map(label)
          .find(value => value && value.toLowerCase() !== "unknown") || "";
        const vehicleSeat = mounted === true ? label(row.vehicle_seat) : "";
        const mobility = mounted === true ? "Mounted" + (vehicle ? " · " + vehicle : "")
          + (vehicleSeat === "operator" ? " · At controls" : vehicleSeat ? " · " + vehicleSeat : "")
          : mounted === false ? "On foot" : kind === "player" ? "Mount status unreported" : "";
        const [vx, , vz] = array(row.velocity);
        const speed = kind === "player" && Number.isFinite(vx) && Number.isFinite(vz) ? Math.round(Math.hypot(vx, vz) * 3.6) : null;
        const trail = kind === "player" ? array(row.position_trail).slice(0, 8)
          .map(position => projectPosition(position, worldSize)).filter(Boolean) : [];
        const group = (kind === "friendly" || kind === "enemy") && row.unit_type === "infantry_squad"
          && VALID_GROUP_ID.test(identity) && !identity.includes("veh_") && Number.isInteger(row.strength)
          && row.strength > 0 && healthPct > 0
          ? identity : "";
        const details = [
          KINDS[kind], clean(row.faction), mobility || unitType, health, order, label(row.order_status),
          kind !== "vehicle" && Number.isInteger(row.strength) && row.strength > 0 ? row.strength + " in group" : "",
          speed > 0 ? speed + " km/h" : "",
        ].filter(Boolean).join(" · ");
        tracks.set(key, {
          key, kind, id: identity, name, details, ...point,
          faction: clean(row.faction, 40),
          unitType,
          healthPct,
          strength: Number.isInteger(row.strength) && row.strength > 0 ? row.strength : null,
          order,
          orderStatus: label(row.order_status),
          stance: label(row.stance),
          formation: label(row.formation),
          combatMode: label(row.combat_mode),
          casualties: Number.isInteger(row.casualties) && row.casualties > 0 ? row.casualties : 0,
          engaging: row.is_engaging === true,
          suppressed: row.is_suppressed === true,
          mounted, mobility, vehicle, vehicleSeat, speed, trail, group,
          weapon: clean(row.weapon, 64),
          heading: kind === "player" ? normalizeHeading(row.heading) : null,
          notes: clean(row.notes, 180),
        });
      }
    }
    for (const row of array(nativeAI)) {
      if (!row || typeof row.track_id !== "string" || !/^native_ai_[1-9][0-9]{0,9}$/.test(row.track_id)
          || !["friendly", "enemy"].includes(row.side) || !["US", "USSR", "FIA"].includes(row.faction)) continue;
      const position = projectPosition(row.position, worldSize);
      if (!position || (position.east === 0 && position.north === 0)) continue;
      const key = "native:" + row.track_id;
      if (!tracks.has(key)) tracks.set(key, {
        key, id: row.track_id, kind: row.side, name: row.faction + " native AI",
        faction: row.faction, details: KINDS[row.side] + " · Observation only",
        unitType: "Native AI", group: "", native: true, heading: null, healthPct: null, trail: [], ...position,
      });
    }
    return [...tracks.values()];
  }

  function filterTracks(tracks, enabledLayers, query = "", mobility = "all") {
    const q = clean(query, 80).toLowerCase();
    return array(tracks).filter(track => {
      if (enabledLayers && !enabledLayers.has(track.kind)) return false;
      if (mobility === "mounted" && track.mounted !== true) return false;
      if (mobility === "foot" && track.mounted !== false) return false;
      if (!q) return true;
      const haystack = [track.name, track.id, track.details, track.faction, track.order, track.unitType, KINDS[track.kind]]
        .filter(Boolean).join(" ").toLowerCase();
      return haystack.includes(q);
    });
  }

  function clusterTracks(tracks, metersPerPixel, selected = () => false) {
    const bin = Math.max(1, 31 * metersPerPixel), cells = new Map();
    for (const track of tracks) {
      const id = selected(track.key) ? track.key : track.kind + ":" + Math.floor(track.x / bin) + ":" + Math.floor(track.y / bin);
      if (!cells.has(id)) cells.set(id, []);
      cells.get(id).push(track);
    }
    return [...cells.values()].map(members => ({
      kind: members[0].kind, members,
      x: members.reduce((sum, track) => sum + track.x, 0) / members.length,
      y: members.reduce((sum, track) => sum + track.y, 0) / members.length,
    }));
  }

  function objectivesFrom(state) {
    const value = clean(state?.objective, 3000);
    return value.split(/\s+\|\s+/).map(item => item.replace(/^obj_\d+:\s*/i, "").trim())
      .filter(item => item && item.toLowerCase() !== "none").slice(0, 12);
  }

  // Middleware /api/health side_operations.state values that explain an idle Core side operation.
  const SIDE_OPERATION_IDLE = Object.freeze({
    awaiting_core: "start sent, waiting for the game",
    start_queued: "start queued for the next report",
    deciding: "choosing the next operation",
    not_permitted: "not permitted: no connected player, Director in control, or no decision source",
    waiting_for_players: "waiting for a deployed player on a route faction",
    routes_not_allowed: "no eligible route is in GODMODE_SIDE_OPERATION_ROUTES",
    cooling_down: "routes cooling down after a failed or unanswered start",
    resting: "resting before the next run",
    ready: "ready",
  });

  function sideOperationText(state, health) {
    const active = state?.side_operations?.active;
    if (active && typeof active === "object") {
      const route = array(state.side_operations.routes).find(r => r?.route_id === active.route_id);
      const journey = active.kind === "defense"
        ? clean(route?.delivery_name)
        : [clean(route?.pickup_name), clean(route?.delivery_name)].filter(Boolean).join(" → ");
      return [label(active.kind), label(active.status), journey].filter(Boolean).join(" · ");
    }
    const status = health?.side_operations;
    const key = clean(status?.state, 32);
    // Absent for older middleware; "unavailable" for scenarios without authored routes.
    if (!Object.hasOwn(SIDE_OPERATION_IDLE, key)) return "";
    const wait = status.next_decision_in_s;
    const reason = key === "resting" && Number.isInteger(wait) && wait > 0
      ? "next decision in " + formatDuration(wait) : SIDE_OPERATION_IDLE[key];
    const decider = status.rules === true
      ? (status.model === "available" ? "model decides, rules fall back" : "rules decide")
      : (status.model === "available" ? "model only" : "no decision source");
    return ["Side operations idle", reason, decider].join(" · ");
  }

  // Fleet card lines from a peer's /api/health status objects (director, opening, starter), as the hub's
  // probe_game_summary sanitized them. A missing object means an older peer and gives no line. The Director
  // line says what is set and whether a Director runtime is live; the Readiness line leads with the game's echo.
  const FLEET_DIRECTOR_MODES = Object.freeze({off: "Off", observe: "Observe", assist: "Assist", auto: "Auto"});
  const FLEET_OPENING_MODES = Object.freeze({off: "Off", observe: "Observe", maintain: "Maintain", full: "Full"});
  const FLEET_KEEPERS = Object.freeze({observe: "Observe", maintain: "Maintain", full: "Full", halt: "Halted"});
  const FLEET_OPENING_STATES = Object.freeze({
    ready: ["Ready", "live"], preparing: ["Preparing", "stale"], degraded: ["Degraded", "offline"],
    unsupported: ["Not supported by this Core", "waiting"], stale: ["Stale", "stale"], off: ["Off", "off"],
  });
  const FLEET_STARTER_STATES = Object.freeze({
    off: ["Off", "off"], unsupported: ["Needs Core 1.0.15", "waiting"], issued: ["Issued, not active yet", "stale"],
    active: ["Active", "live"], refreshing: ["Refreshing", "live"], done: ["Done", "waiting"],
    exhausted: ["Attempts used up", "offline"],
  });
  const fleetCount = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  const fleetObject = value => value !== null && typeof value === "object" && !Array.isArray(value);
  const fleetCode = value => typeof value === "string" && /^[a-z0-9_]{1,40}$/.test(value) ? value : "";

  function fleetStatusLines(summary) {
    const lines = [];
    const director = summary?.director_status;
    if (fleetObject(director)) {
      const name = Object.hasOwn(FLEET_DIRECTOR_MODES, director.mode) ? FLEET_DIRECTOR_MODES[director.mode] : "";
      lines.push({key: "director", ...(!name ? {text: "Director: Mode unavailable", state: "waiting"}
        : director.mode === "off" ? {text: "Director: Off", state: "off"}
        : director.live === true ? {text: "Director: " + name + ", live", state: "live"}
        : {text: "Director: Set to " + name + ", not live", state: "stale"})});
    }
    const opening = summary?.opening_status;
    if (fleetObject(opening)) {
      const known = Object.hasOwn(FLEET_OPENING_STATES, opening.state) ? FLEET_OPENING_STATES[opening.state] : null;
      const [stateText, state] = known || [opening.state === "unknown" ? "Unknown state" : "State not reported", "waiting"];
      const keeper = Object.hasOwn(FLEET_KEEPERS, opening.keeper) ? FLEET_KEEPERS[opening.keeper] : "";
      const mode = Object.hasOwn(FLEET_OPENING_MODES, opening.mode) ? FLEET_OPENING_MODES[opening.mode] : "";
      const ready = fleetCount(opening.posts_ready), planned = fleetCount(opening.posts_planned);
      const bleeding = fleetCount(opening.posts_bleeding);
      const total = fleetCount(opening.ledger_total), limit = fleetCount(opening.ledger_limit);
      const build = typeof opening.core_build === "string" && /^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$/.test(opening.core_build)
        ? opening.core_build : "";
      // The profile can be stale or off while /health still carries the last game echo.
      const currentEcho = ["ready", "preparing", "degraded"].includes(opening.state);
      const parts = [
        "Readiness: " + stateText,
        keeper ? (currentEcho ? keeper + " in force" : "Last echo: " + keeper)
          : mode && opening.mode !== "off" ? "Set to " + mode + ", not echoed" : "",
        planned !== null && planned > 0 && ready !== null ? ready + "/" + planned + " posts ready" : "",
        bleeding ? bleeding + " bleeding" : "",
        total !== null && limit !== null && limit > 0 ? "AI " + total + "/" + limit : "",
        opening.atlas === "missing" ? "atlas missing" : "",
        build ? "Core " + build : "",
      ];
      lines.push({key: "opening", text: parts.filter(Boolean).join(" · "), state});
    }
    const starter = summary?.starter_status;
    if (fleetObject(starter)) {
      const known = Object.hasOwn(FLEET_STARTER_STATES, starter.state) ? FLEET_STARTER_STATES[starter.state] : null;
      const [stateText, state] = known || [starter.state === "unknown" ? "Unknown state" : "State not reported", "waiting"];
      const age = Number.isSafeInteger(starter.age_s) && starter.age_s >= 0 ? formatDuration(starter.age_s) : "";
      const ops = fleetCount(starter.ops_used);
      const parts = ["Starter: " + stateText, fleetCode(starter.site), age ? "age " + age : "",
        ops ? ops + " operation" + (ops === 1 ? "" : "s") : ""];
      lines.push({key: "starter", text: parts.filter(Boolean).join(" · "), state});
    }
    return lines;
  }

  function activityFrom(result) {
    return array(result?.commands).slice(-12).reverse().flatMap(entry => {
      if (!entry || typeof entry !== "object") return [];
      const batch = entry.commands;
      const commands = array(Array.isArray(batch) ? batch : batch?.commands);
      const headline = entry.source === "manual" ? "Admin queued"
        : entry.source === "operator_chat" ? "Game Master chat queued" : "Game Master";
      const items = commands.slice(0, 8).flatMap(row => {
        const action = label(row?.command_type);
        if (!action) return [];
        return [{action, detail: clean(row.narrative) || clean(row.reasoning) || clean(row.unit_id)}];
      });
      const broadcast = clean(batch?.narrative_broadcast, 250);
      if (broadcast) items.unshift({action: "Broadcast", detail: broadcast});
      const time = formatTime(batch?.time_override);
      if (time) items.unshift({action: "Time change", detail: time});
      const weather = label(batch?.weather_command);
      if (weather) items.unshift({action: "Weather change", detail: weather});
      if (batch?.llm_unavailable === true) {
        items.unshift({action: "AI model unavailable", detail: label(batch.llm_error_reason)});
      }
      if (commands.length > 8) items.push({action: "+" + (commands.length - 8) + " more in this batch", detail: ""});
      return items.length ? [{headline, timestamp: entry.timestamp, items}] : [];
    }).slice(0, 8);
  }

  function executionSummaryFrom(state, statsData) {
    const executed = Number.isInteger(state?.commands_executed) ? state.commands_executed : null;
    const recentResults = array(state?._command_results_summary).slice(-8).reverse().map(row => ({
      commandType: label(row?.command_type),
      unitId: clean(row?.unit_id, 64),
      status: clean(row?.status, 32),
      detail: clean(row?.detail, 140),
    })).filter(row => row.commandType || row.status);
    const tacticMap = {};
    const perfBySession = statsData?.tactic_performance;
    if (perfBySession && typeof perfBySession === "object") {
      for (const sessionPerf of Object.values(perfBySession)) {
        const outcomes = sessionPerf?.tactic_outcomes;
        if (!outcomes || typeof outcomes !== "object") continue;
        for (const [cmd, counts] of Object.entries(outcomes)) {
          if (!tacticMap[cmd]) tacticMap[cmd] = {issued: 0, successful: 0, failed: 0};
          tacticMap[cmd].issued += Number(counts?.issued) || 0;
          tacticMap[cmd].successful += Number(counts?.successful) || 0;
          tacticMap[cmd].failed += Number(counts?.failed) || 0;
        }
      }
    }
    const tactics = Object.entries(tacticMap).map(([command, counts]) => ({
      command: label(command), ...counts,
    })).sort((a, b) => (b.successful + b.failed) - (a.successful + a.failed)).slice(0, 8);
    return {executed, recentResults, tactics};
  }

  function terrainConfigFor(game, overrideMode = "auto", fallbackHint = "", liveTerrain = "") {
    if (isBuiltinTerrain(overrideMode)) return {...BUILTIN_TERRAINS[overrideMode]};
    const t = game?.terrain;
    if (overrideMode === "grid-12800") {
      const everon = (liveTerrain || t?.id || fallbackHint) === "everon";
      return {id: everon ? "everon" : "grid", name: everon ? "Everon" : "Enfusion Grid", size_m: WORLD, basemap: "grid", grid_step_m: 1000};
    }
    if (overrideMode === "grid-4096") {
      return {id: "arland", name: "Arland / 4.1 km Grid", size_m: 4096, basemap: "grid", grid_step_m: 500};
    }
    if (isBuiltinTerrain(liveTerrain)) {
      const profile = BUILTIN_TERRAINS[liveTerrain];
      return {...profile, basemap: t?.id === liveTerrain && t.basemap === "grid" ? "grid" : profile.basemap};
    }
    if (t?.id === "arland" && t.basemap === "arland") {
      return {...BUILTIN_TERRAINS.arland};
    }
    if (t && typeof t === "object" && (t.basemap === "everon" || t.basemap === "grid")) {
      const size = Number.isFinite(t.size_m) && t.size_m >= 500 ? t.size_m : WORLD;
      const step = Number.isFinite(t.grid_step_m) && t.grid_step_m >= 100 ? t.grid_step_m : (size <= 6000 ? 500 : 1000);
      return {
        id: clean(t.id, 40),
        name: clean(t.name, 64) || (t.basemap === "everon" ? "Everon" : "Enfusion Grid"),
        size_m: t.basemap === "everon" ? WORLD : size,
        basemap: t.basemap,
        grid_step_m: t.basemap === "everon" ? 1000 : step,
      };
    }
    if (isBuiltinTerrain(fallbackHint)) return {...BUILTIN_TERRAINS[fallbackHint]};
    return {id: "", name: "", size_m: WORLD, basemap: "none", grid_step_m: 1000};
  }

  function isAllowedDashboardPath(method, path) {
    if (typeof path !== "string" || !path.startsWith("/")) return false;
    if (method === "GET") {
      if (path === "/api/dashboard/games" || path === "/api/dashboard/fleet" || path === MAP_PROFILES_PATH
          || path === MAP_PROFILES_PATH + "/everon" || path === MAP_PROFILES_PATH + "/arland") {
        return true;
      }
      const snap = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/snapshot$/.exec(path);
      if (snap && VALID_GAME_ID.test(snap[1])) return true;
      const diag = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/data\/([A-Za-z]+)$/.exec(path);
      if (diag && VALID_GAME_ID.test(diag[1]) && DIAGNOSTIC_VIEWS.has(diag[2])) return true;
      const field = FIELD_PATH.exec(path);
      if (field && VALID_GAME_ID.test(field[1]) && FIELD_READS.has(field[2])) return true;
      return false;
    }
    if (method === "POST") {
      const write = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/(manual-command|chat|reset)$/.exec(path);
      const field = FIELD_PATH.exec(path);
      return Boolean((write && VALID_GAME_ID.test(write[1]))
        || (field && VALID_GAME_ID.test(field[1]) && FIELD_WRITES.has(field[2])));
    }
    return false;
  }

  function freshness(age, unavailable = false) {
    if (unavailable) return "offline";
    if (!Number.isFinite(age)) return "waiting";
    return age >= STALE_AFTER ? "stale" : "live";
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      WORLD, projectPosition, buildTracks, scopedNativeAI, filterTracks, clusterTracks, objectivesFrom,
      sideOperationText, fleetStatusLines, activityFrom, executionSummaryFrom, terrainConfigFor, isAllowedDashboardPath,
      freshness, formatTime, formatDuration, normalizeHeading,
    };
  }
  if (typeof document === "undefined") return;

  const byId = id => document.getElementById(id);
  const terrainPaths = Object.freeze({
    everon: "/api/dashboard/maps/everon", arland: "/api/dashboard/maps/arland",
  });
  const mapImage = path => Object.values(terrainPaths).includes(path);
  const base = new URL(".", location.href);
  const svg = byId("battle-map");
  const terrainSelect = byId("terrain");
  const mapAppearance = byId("map-appearance");
  const defaultTerrainHint = document.querySelector("main").dataset.terrain;
  const layerInputs = [...document.querySelectorAll("[data-layer]")];
  const sideButtons = [...document.querySelectorAll("[data-side-view]")];
  const mobileButtons = [...document.querySelectorAll("[data-mobile-view]")];
  const narrowMedia = window.matchMedia("(max-width: 860px)");
  const isNarrowViewport = () => narrowMedia.matches || window.innerWidth <= 860;

  const svgNode = (tag, attributes = {}) => {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attributes)) el.setAttribute(k, String(v));
    return el;
  };
  const node = (tag, value = "", className = "") => {
    const result = document.createElement(tag);
    result.textContent = value;
    if (className) result.className = className;
    return result;
  };

  let session, timer, fleetTimer;
  let switchSerial = 0, debugSerial = 0, terrainSerial = 0, fleetSerial = 0, intelSerial = 0;
  let gameAbort;
  let games = [], selectedGameId = "", fleetById = new Map();
  let currentSnap = null, receipt = 0, tracks = [], selection = "", fieldIntel;
  let activeTerrain = terrainConfigFor(null, "auto", defaultTerrainHint);
  const mapBlobUrls = new Map();
  const mapProfiles = new Map();
  let mapReady = false, tactics, author, director, assetLibrary, opening;
  let activeSideView = "situation", activeMobileView = "map";
  let transcriptsByGame = new Map();
  let camera = {x: WORLD / 2, y: WORLD / 2, span: WORLD};
  let view = {x: 0, y: 0, width: WORLD, height: WORLD, metersPerPixel: 20};
  let drawFrame;

  const currentGame = () => games.find(g => g.id === selectedGameId) || null;
  const currentTranscript = (id = selectedGameId) => transcriptsByGame.get(id) || [];
  const gameSnapshot = () => currentSnap?.sections?.game?.ok ? currentSnap.sections.game.data : null;
  const mapScope = () => gameSnapshot()?.map_scope;
  const nativeMapScope = () => gameSnapshot()?.native_map_scope;
  const reportedTerrainId = () => mapScope()?.calibrated === true && isBuiltinTerrain(mapScope().terrain_id)
    ? mapScope().terrain_id : "";
  // Native scope can calibrate drawing, but never activates authoring or orders.
  const displayTerrainId = () => reportedTerrainId() || (nativeMapScope()?.calibrated === true
    && isBuiltinTerrain(nativeMapScope().terrain_id) ? nativeMapScope().terrain_id : "");
  const desiredTerrain = () => {
    const game = currentGame();
    const hint = !game || game.kind === "local" ? defaultTerrainHint : "";
    return terrainConfigFor(game, terrainSelect.value, hint, displayTerrainId());
  };
  const sameTerrain = (a, b) => a.id === b.id && a.basemap === b.basemap && a.size_m === b.size_m
    && a.grid_step_m === b.grid_step_m;
  const authorVisible = () => Boolean(session?.unlocked && !byId("view-author").hidden);
  const directorVisible = () => Boolean(session?.unlocked && !byId("view-director").hidden);
  const assetsVisible = () => Boolean(session?.unlocked && byId("view-assets")?.hidden === false);
  const openingVisible = () => Boolean(session?.unlocked && byId("view-opening") && !byId("view-opening").hidden);
  const gameOffline = () => Boolean(currentSnap && (!currentSnap.sections?.game?.ok || currentSnap.reachability !== "online"));
  const panelTargetAvailable = () => Boolean(session?.unlocked && currentGame()?.configured
    && currentSnap?.reachability !== "auth_error");

  function syncOpening() {
    if (panelTargetAvailable()) opening?.sync();
    else opening?.reset();
  }

  function mapMismatch() {
    const expected = displayTerrainId() || currentGame()?.terrain?.id;
    return isBuiltinTerrain(expected) && Boolean(activeTerrain.id) && activeTerrain.id !== expected ? expected : "";
  }

  function mapContext() {
    const scope = mapScope(), terrainId = activeTerrain.id, sessionId = scope?.session_id || "";
    const calibrated = isBuiltinTerrain(terrainId) && activeTerrain.size_m === BUILTIN_TERRAINS[terrainId].size_m;
    const canActivate = Boolean(mapReady && calibrated && reportedTerrainId() === terrainId && sessionId
      && session?.unlocked && currentGame()?.configured && currentSnap?.reachability === "online"
      && freshness(reportAge()) === "live");
    return {
      ready: mapReady, span: activeTerrain.size_m, metersPerPixel: view.metersPerPixel,
      gameId: selectedGameId, gameName: currentGame()?.name || selectedGameId,
      terrainId, terrainName: activeTerrain.name, sessionId, calibrated, canActivate,
    };
  }

  function liveChatMatch() {
    const missionId = gameSnapshot()?.state?.mission_id;
    return currentSnap?.reachability === "online" && freshness(reportAge()) === "live" && missionId
      ? {mission_id: missionId, dynamic_session_id: mapScope()?.session_id ?? null}
      : null;
  }

  function tacticalState() {
    const context = mapContext();
    const live = fieldIntel?.live;
    const sameMatch = Boolean(live && live.session_id === context.sessionId && live.terrain_id === context.terrainId);
    const intel = fieldIntel && {
      live: sameMatch ? live : null,
      orders: array(fieldIntel.orders).filter(row => row.session_id === context.sessionId && row.terrain_id === context.terrainId),
    };
    return {...context, authorActive: authorVisible(), tracks: visibleTracks(), intel, canOrder: context.canActivate && sameMatch};
  }

  function showStatus(message, error = false, id = "status") {
    const el = byId(id);
    if (!el) return;
    el.textContent = message;
    el.dataset.error = String(error);
  }

  async function request(active, path, method = "GET", body, extraSignal = null) {
    if (active !== session || !isAllowedDashboardPath(method, path)) throw new Error("Request not permitted");
    const url = new URL(path.slice(1), base);
    if (url.origin !== base.origin || url.username || url.password) throw new Error("Invalid API destination");
    const isMap = mapImage(path);
    const isChat = path.endsWith("/chat");
    const headers = {"X-API-Key": active.key, Accept: isMap ? (path === terrainPaths.arland ? "image/png" : "image/jpeg") : "application/json"};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const signals = [active.abort.signal, AbortSignal.timeout(isChat ? 60000 : isMap ? 18000 : 10000)];
    if (extraSignal) signals.push(extraSignal);
    const response = await fetch(url, {
      method, headers, body, mode: "same-origin", redirect: "error", cache: "no-store",
      credentials: "omit", referrerPolicy: "no-referrer",
      signal: AbortSignal.any(signals),
    });
    if (response.status === 401 && active === session) {
      lock("The admin key was rejected. Enter a valid admin key to continue.", true);
      throw new Error("Admin key rejected");
    }
    if (!response.ok) {
      const problem = await response.json().catch(() => null);
      const detail = clean(problem?.detail, 220);
      if (detail) throw new Error(detail);
      throw new Error("Request returned HTTP " + response.status + ".");
    }
    return isMap ? response.blob() : response.json();
  }

  function requestField(action, method = "GET", payload) {
    const id = selectedGameId, active = session;
    if (!VALID_GAME_ID.test(id) || !panelTargetAvailable()) {
      return Promise.reject(new Error("Select a configured game first."));
    }
    const path = "/api/dashboard/games/" + encodeURIComponent(id) + "/field/" + action;
    const body = payload === undefined ? undefined : JSON.stringify(payload);
    return request(active, path, method, body, method === "GET" ? gameAbort?.signal : null);
  }

  async function refreshIntel() {
    if (!session?.unlocked || !currentGame()?.configured) return;
    const attempt = ++intelSerial;
    const hadNativeTracks = Array.isArray(fieldIntel?.native_ai_tracks);
    try {
      const value = await requestField("intel");
      if (attempt !== intelSerial) return;
      fieldIntel = value;
    } catch (error) {
      if (attempt !== intelSerial || error.name === "AbortError") return;
      fieldIntel = undefined;
    }
    if (hadNativeTracks || Array.isArray(fieldIntel?.native_ai_tracks)) syncTracksAndMap(false);
    else tactics?.refresh();
  }

  function queueMapOrders(payload) {
    const context = tacticalState();
    if (!context.canOrder || payload.session_id !== context.sessionId || payload.terrain_id !== context.terrainId) {
      return Promise.reject(new Error("The live match changed. Select the groups and destination again."));
    }
    return requestField("orders", "POST", payload);
  }

  async function loadMapProfiles(active) {
    try {
      const result = await request(active, MAP_PROFILES_PATH);
      if (active !== session) return;
      for (const entry of array(result?.terrains)) {
        if (isBuiltinTerrain(entry?.id)) mapProfiles.set(entry.id, entry);
      }
      scheduleDraw();
    } catch {
      // Terrain imagery and grid remain usable without optional landmark labels.
    }
  }

  function clearMapLayers() {
    byId("basemap").removeAttribute("href");
    byId("grid-canvas").hidden = true;
    for (const id of ["grid-layer", "place-layer", "density-layer", "trail-layer", "heading-layer", "opening-layer",
      "author-layer", "director-layer", "tactical-overlay", "marker-layer"]) {
      byId(id).replaceChildren();
    }
    byId("map-scale").hidden = true;
    mapReady = false;
    setMapPosition(null);
  }

  function revokeMapBlobs() {
    for (const url of mapBlobUrls.values()) URL.revokeObjectURL(url);
    mapBlobUrls.clear();
  }

  function lock(message = "", error = false) {
    if (session) {
      session.abort.abort();
      session.key = "";
    }
    if (gameAbort) gameAbort.abort();
    gameAbort = undefined;
    session = undefined;
    clearInterval(timer);
    clearInterval(fleetTimer);
    switchSerial++;
    debugSerial++;
    terrainSerial++;
    fleetSerial++;
    intelSerial++;
    games = [];
    selectedGameId = "";
    fleetById = new Map();
    currentSnap = null;
    fieldIntel = undefined;
    tracks = [];
    selection = "";
    transcriptsByGame = new Map();
    tactics?.reset();
    author?.reset();
    director?.reset();
    opening?.reset();
    clearMapLayers();
    revokeMapBlobs();
    mapProfiles.clear();
    byId("fleet-cards").replaceChildren();
    byId("console").hidden = true;
    byId("mast-controls").hidden = true;
    byId("mobile-nav").hidden = true;
    byId("unlock-panel").hidden = false;
    byId("diagnostics").open = false;
    byId("registry-banner").hidden = true;
    byId("game-error-banner").hidden = true;
    for (const id of ["admin-key", "batch", "broadcast", "game-clock", "chat-input", "track-filter"]) byId(id).value = "";
    byId("game-weather").value = "";
    for (const id of ["unlock", "queue", "reset", "send-broadcast", "send-weather", "send-clock", "refresh"]) byId(id).disabled = false;
    byId("chat-input").disabled = false;
    for (const id of ["quick-status", "operator-status", "chat-status"]) showStatus("", false, id);
    byId("detail").textContent = "No data yet.";
    byId("header-title").textContent = "Tactical dashboard";
    byId("header-subtitle").textContent = "Arma Reforger · Multi-server operations";
    terrainSelect.value = "auto";
    mapAppearance.value = "color";
    byId("track-mobility").value = "all";
    for (const input of layerInputs) input.checked = input.defaultChecked;
    for (const id of ["show-labels", "show-heading", "show-density", "show-director", "show-opening"]) {
      byId(id).checked = byId(id).defaultChecked;
    }
    activeSideView = "situation";
    activeMobileView = "map";
    applyViewVisibility();
    showStatus(message, error);
  }

  function setMapOverlay(message) {
    byId("map-overlay").hidden = !message;
    byId("map-message").textContent = message;
  }

  let lastNarrow = isNarrowViewport();

  function applyResponsiveFiltersDefault() {
    const filtersEl = byId("map-filters");
    const toggleBtn = byId("toggle-filters");
    const open = !isNarrowViewport();
    filtersEl.hidden = !open;
    toggleBtn.setAttribute("aria-expanded", String(open));
  }

  function applyViewVisibility() {
    const isNarrow = isNarrowViewport();
    if (isNarrow !== lastNarrow) {
      lastNarrow = isNarrow;
      applyResponsiveFiltersDefault();
    }
    const mapCol = byId("map-column");
    const sideCol = byId("side-column");
    const hadDirector = directorVisible();
    const hadOpening = openingVisible();
    // Every pane is a direct child of the side column; a missing fragment pane is skipped, never nested.
    const panes = Object.fromEntries(Object.entries({
      situation: byId("view-situation"),
      operations: byId("view-operations"),
      author: byId("view-author"),
      assets: byId("view-assets"),
      director: byId("view-director"),
      opening: byId("view-opening"),
      controls: byId("view-controls"),
      chat: byId("view-chat"),
      fleet: byId("view-fleet"),
    }).filter(([, el]) => el));
    mapCol.parentElement.dataset.mobileView = isNarrow ? activeMobileView : "";
    if (isNarrow) {
      mapCol.classList.toggle("mobile-hidden", !["map", "author", "assets"].includes(activeMobileView));
      sideCol.classList.toggle("mobile-hidden", activeMobileView === "map");
      for (const [name, el] of Object.entries(panes)) {
        if (activeMobileView === "controls") {
          el.hidden = !(name === "controls" || name === "chat");
        } else {
          el.hidden = name !== activeMobileView;
        }
      }
      for (const btn of mobileButtons) {
        btn.setAttribute("aria-pressed", String(btn.dataset.mobileView === activeMobileView));
      }
    } else {
      mapCol.classList.remove("mobile-hidden");
      sideCol.classList.remove("mobile-hidden");
      for (const [name, el] of Object.entries(panes)) {
        el.hidden = name !== activeSideView;
      }
      for (const btn of sideButtons) {
        btn.setAttribute("aria-pressed", String(btn.dataset.sideView === activeSideView));
      }
    }
    author?.sync();
    if (!hadDirector && directorVisible()) void director?.refresh();
    if (!hadOpening && openingVisible() && panelTargetAvailable()) void opening?.refresh();
    assetLibrary?.sync();
    tactics?.refresh();
    if (!mapCol.classList.contains("mobile-hidden")) scheduleDraw();
  }

  function showSideView(name) {
    activeSideView = name;
    if (narrowMedia.matches) {
      activeMobileView = name === "chat" ? "controls" : name;
    }
    applyViewVisibility();
  }

  function showMobileView(name) {
    const changed = activeMobileView !== name;
    activeMobileView = name;
    if (name !== "map") activeSideView = name;
    applyViewVisibility();
    if (changed && isNarrowViewport()) window.scrollTo({top: 0, behavior: "instant"});
  }

  function drawGrid(worldSize, step, showLabels) {
    const grid = document.createDocumentFragment();
    const majorStep = step * 2;
    for (let i = 0; i <= worldSize; i += step) {
      const major = i === 0 || i === worldSize || (i % majorStep === 0);
      const cls = major ? "terrain-grid-major" : "terrain-grid";
      grid.append(svgNode("path", {class: cls, d: "M" + i + " 0v" + worldSize + " M0 " + (worldSize - i) + "h" + worldSize}));
      if (showLabels && major && i > 0 && i < worldSize) {
        const kmLabel = (i / 1000).toFixed(i % 1000 === 0 ? 0 : 1) + " km";
        const fontSize = Math.max(worldSize * 0.016, 60);
        const topLabel = svgNode("text", {x: i + fontSize * 0.25, y: fontSize * 1.1, class: "grid-label", "font-size": fontSize});
        topLabel.textContent = "E " + kmLabel;
        const sideLabel = svgNode("text", {x: fontSize * 0.25, y: worldSize - i - fontSize * 0.25, class: "grid-label", "font-size": fontSize});
        sideLabel.textContent = "N " + kmLabel;
        grid.append(topLabel, sideLabel);
      }
    }
    byId("grid-layer").replaceChildren(grid);
  }

  function renderMapContext() {
    const {basemap, name, size_m: span} = activeTerrain;
    const fullColor = mapAppearance.value === "color";
    byId("terrain-badge").textContent = basemap === "everon" ? "Everon · satellite"
      : basemap === "arland" ? "Arland · " + (fullColor ? "color relief" : "relief")
      : basemap === "grid" ? (name || "Enfusion") + " · " + (span / 1000).toFixed(1) + " km grid"
      : "No terrain set";
    mapAppearance.disabled = !isBuiltinTerrain(basemap);
    const filter = basemap === "arland" && fullColor ? "arland-color"
      : basemap === "everon" && !fullColor ? "everon-muted" : "";
    if (filter) byId("basemap").setAttribute("filter", "url(#" + filter + ")");
    else byId("basemap").removeAttribute("filter");

    const expected = mapMismatch();
    const warning = byId("map-match-warning");
    warning.hidden = !expected;
    warning.textContent = expected
      ? "This server is on " + BUILTIN_TERRAINS[expected].name
        + ". Choose Match / server default to plot its tracks and use live map orders."
      : "";
  }

  function syncTracksAndMap(panels = true) {
    const scope = fieldIntel?.native_live ? nativeMapScope() : mapScope();
    const native = scopedNativeAI(fieldIntel, scope, activeTerrain.id, reportAge(), currentSnap?.reachability !== "online");
    tracks = mapMismatch() ? [] : buildTracks(gameSnapshot()?.state, activeTerrain.size_m, native);
    tactics?.refresh();
    renderTrackViews();
    if (panels) {
      author?.sync();
      director?.sync();
      syncOpening();
      assetLibrary?.sync();
    }
    scheduleDraw();
  }

  async function configureTerrain(forceReload = false) {
    const active = session;
    const nextTerrain = desiredTerrain();
    const keepMap = !forceReload && mapReady && sameTerrain(activeTerrain, nextTerrain);
    activeTerrain = nextTerrain;
    const span = activeTerrain.size_m;

    renderMapContext();
    byId("everon-credit").hidden = activeTerrain.basemap !== "everon";
    byId("arland-credit").hidden = activeTerrain.basemap !== "arland";
    byId("grid-credit").hidden = ["everon", "arland"].includes(activeTerrain.basemap);
    if (activeTerrain.basemap === "grid") {
      byId("grid-credit").textContent = "Enfusion metric grid · " + span + " m × " + span + " m ("
        + activeTerrain.grid_step_m + " m lines) · No calibrated satellite basemap";
    } else if (activeTerrain.basemap === "none") {
      byId("grid-credit").textContent = "Select a basemap under Filters";
    }

    if (keepMap) {
      syncTracksAndMap();
      return;
    }
    const attempt = ++terrainSerial;
    clearMapLayers();
    byId("basemap").setAttribute("width", String(span));
    byId("basemap").setAttribute("height", String(span));
    byId("grid-canvas").setAttribute("width", String(span));
    byId("grid-canvas").setAttribute("height", String(span));
    fit();
    syncTracksAndMap();

    if (!active?.unlocked) return;
    if (activeTerrain.basemap === "none") {
      setMapOverlay("No terrain reported or configured. Open Filters to choose a basemap or metric grid.");
      return;
    }
    if (activeTerrain.basemap === "grid") {
      byId("grid-canvas").hidden = false;
      mapReady = true;
      setMapOverlay("");
      drawGrid(span, activeTerrain.grid_step_m, true);
      syncTracksAndMap();
      return;
    }

    // Calibrated imagery is cached only for this unlocked dashboard session.
    const imageId = activeTerrain.basemap;
    const step = activeTerrain.grid_step_m;
    const applyImage = url => {
      byId("basemap").setAttribute("href", url);
      mapReady = true;
      setMapOverlay("");
      drawGrid(span, step, false);
      syncTracksAndMap();
    };
    if (mapBlobUrls.has(imageId)) {
      applyImage(mapBlobUrls.get(imageId));
      return;
    }
    setMapOverlay(imageId === "everon" ? "Loading Everon satellite basemap…" : "Loading Arland relief…");
    let candidate;
    try {
      const blob = await request(active, terrainPaths[imageId]);
      if (active !== session || attempt !== terrainSerial) return;
      if (blob.type !== (imageId === "everon" ? "image/jpeg" : "image/png")) {
        throw new Error("Invalid map image format");
      }
      candidate = URL.createObjectURL(blob);
      const img = new Image();
      img.src = candidate;
      await img.decode();
      if (active !== session || attempt !== terrainSerial) return;
      mapBlobUrls.set(imageId, candidate);
      applyImage(candidate);
      candidate = undefined;
    } catch {
      if (active === session && attempt === terrainSerial) {
        setMapOverlay("Map imagery could not load. Use Refresh to retry.");
      }
    } finally {
      if (candidate) URL.revokeObjectURL(candidate);
    }
  }

  function setMapPosition(point) {
    const span = activeTerrain.size_m || WORLD;
    byId("map-position").textContent = point
      ? "E " + Math.round(point.x) + " m · N " + Math.round(span - point.y) + " m"
      : "East and north in meters";
  }

  function pointAt(clientX, clientY) {
    const rect = svg.getBoundingClientRect();
    return {x: view.x + (clientX - rect.left) * view.metersPerPixel, y: view.y + (clientY - rect.top) * view.metersPerPixel};
  }

  function renderCamera() {
    const span = activeTerrain.size_m || WORLD;
    const pixelsWide = svg.clientWidth, pixelsHigh = svg.clientHeight;
    if (!pixelsWide || !pixelsHigh) return;
    const ratio = pixelsWide / pixelsHigh;
    const width = camera.span * Math.max(1, ratio);
    const height = camera.span * Math.max(1, 1 / ratio);
    camera.x = width < span ? clamp(camera.x, width / 2, span - width / 2) : span / 2;
    camera.y = height < span ? clamp(camera.y, height / 2, span - height / 2) : span / 2;
    view = {x: camera.x - width / 2, y: camera.y - height / 2, width, height, metersPerPixel: width / pixelsWide};
    svg.setAttribute("viewBox", [view.x, view.y, width, height].join(" "));
    const distance = [10, 20, 25, 50, 100, 200, 250, 500, 1000, 2000, 5000, 10000]
      .find(meters => meters / view.metersPerPixel >= 40 && meters / view.metersPerPixel <= 112);
    const showScale = mapReady && Boolean(distance);
    byId("map-scale").hidden = !showScale;
    if (showScale) {
      const pixels = Math.round(distance / view.metersPerPixel);
      byId("map-scale-svg").setAttribute("width", pixels + 2);
      byId("map-scale-line").setAttribute("d", "M1 1v5h" + pixels + "v-5");
      byId("map-scale-label").textContent = distance >= 1000 ? (distance / 1000) + " km" : distance + " m";
    }
  }

  function zoom(factor, clientX, clientY) {
    if (!mapReady) return;
    const span = activeTerrain.size_m || WORLD;
    const minSpan = Math.min(400, span * 0.1);
    const next = clamp(camera.span * factor, minSpan, span);
    if (next === camera.span) return;
    if (Number.isFinite(clientX)) {
      const point = pointAt(clientX, clientY);
      const ratio = next / camera.span;
      camera.x = point.x + (camera.x - point.x) * ratio;
      camera.y = point.y + (camera.y - point.y) * ratio;
    }
    camera.span = next;
    scheduleDraw();
  }

  function fit() {
    const span = activeTerrain.size_m || WORLD;
    camera = {x: span / 2, y: span / 2, span};
    scheduleDraw();
  }

  function enabledLayers() {
    return new Set(layerInputs.filter(input => input.checked).map(input => input.dataset.layer));
  }

  function visibleTracks() {
    if (!mapReady) return [];
    return filteredTracks();
  }

  function filteredTracks() {
    return filterTracks(tracks, enabledLayers(), byId("track-filter").value, byId("track-mobility").value);
  }

  function drawMarkers() {
    const pins = document.createDocumentFragment();
    const labels = document.createDocumentFragment();
    const density = document.createDocumentFragment();
    const headings = document.createDocumentFragment();
    const shown = visibleTracks();
    const trail = shown.find(track => track.key === selection)?.trail || [];
    if (mapReady) {
      const mpp = view.metersPerPixel, r = 6.5 * mpp;
      const selected = key => Boolean(tactics?.isSelected(key));
      const names = [];
      // Heading is east of north in the report. The wedge starts at -Y and
      // positive SVG rotation sends it clockwise, toward +X (east).
      const coneRadius = 29 * mpp, coneHalfAngle = Math.PI / 7;
      const coneX = Math.sin(coneHalfAngle) * coneRadius, coneY = -Math.cos(coneHalfAngle) * coneRadius;
      const conePath = "M0 0 L" + -coneX + " " + coneY + " A" + coneRadius + " " + coneRadius
        + " 0 0 1 " + coneX + " " + coneY + " Z";
      const headingEnabled = byId("show-heading").checked;
      if (byId("show-density").checked) {
        for (const cluster of clusterTracks(shown, mpp, selected)) {
          if (cluster.kind === "site") continue;
          const count = cluster.members.length;
          density.append(svgNode("circle", {cx: cluster.x, cy: cluster.y, r: (16 + Math.min(32, count * 4)) * mpp,
            fill: "var(--" + cluster.kind + ")", opacity: Math.min(.28, .07 + count * .02)}));
        }
      }
      // Keep selected markers above their neighbors for inspection and dragging.
      const ordered = [...shown].sort((a, b) => Number(selected(a.key)) - Number(selected(b.key))
        || Number(a.key === selection) - Number(b.key === selection));
      for (const track of ordered) {
        if (headingEnabled && track.heading !== null) {
          headings.append(svgNode("path", {
            d: conePath, class: "player-heading", "data-heading-track": track.key,
            "data-selected": String(selected(track.key)),
            transform: "translate(" + track.x + " " + track.y + ") rotate(" + track.heading + ")",
          }));
        }
        const pin = svgNode("g", {
          transform: "translate(" + track.x + " " + track.y + ")",
          class: "map-pin " + track.kind + (track.native ? " native" : ""),
          role: "button",
          tabindex: "0",
          "aria-label": KINDS[track.kind] + ": " + track.name + (track.heading !== null ? " · heading " + showHeading(track.heading) : ""),
        });
        pin.dataset.track = track.key;
        pin.dataset.selected = String(selected(track.key));
        pin.dataset.primary = String(track.key === selection);
        pin.setAttribute("aria-pressed", pin.dataset.selected);
        const title = svgNode("title");
        title.textContent = KINDS[track.kind] + " · " + track.name;
        const halo = svgNode("circle", {r: r * 1.6, class: "halo"});
        let symbol;
        if (track.kind === "enemy" || track.kind === "friendly") {
          const points = track.kind === "enemy" ? [[0, -r], [r, r], [-r, r]] : [[0, -r], [r, 0], [0, r], [-r, 0]];
          symbol = svgNode("polygon", {points: points.map(p => p.join(",")).join(" "), class: "symbol"});
        } else if (track.kind === "vehicle" || track.mounted === true) {
          symbol = svgNode("rect", {x: -r, y: -r, width: 2 * r, height: 2 * r, rx: r * .22, class: "symbol"});
        } else {
          symbol = svgNode("circle", {r, class: "symbol"});
        }
        pin.append(title, halo, symbol);
        if (byId("show-labels").checked && (selected(track.key) || camera.span <= 6000 || track.kind === "site")) {
          const caption = track.name.slice(0, 30);
          const width = (caption.length * 5.8 + 10) * mpp, top = track.y + r;
          const box = {left: track.x - width / 2, right: track.x + width / 2, top, bottom: top + 16 * mpp};
          if (track.key === selection || !names.some(b => b.left < box.right && b.right > box.left
              && b.top < box.bottom && b.bottom > box.top)) {
            const text = svgNode("text", {y: r + 12 * mpp, "font-size": 11 * mpp, class: "track-label"});
            text.textContent = caption;
            pin.append(text);
            names.push(box);
          }
        }
        pins.append(pin);
      }
      if (camera.span >= 650 && byId("show-labels").checked) {
        const fontSize = (camera.span > 10000 ? 10 : 12) * view.metersPerPixel;
        const boxes = [];
        for (const [name, east, north] of array(mapProfiles.get(activeTerrain.id)?.places)) {
          const y = activeTerrain.size_m - north - 13 * view.metersPerPixel;
          const halfWidth = (name.length * .34 + .5) * fontSize;
          const box = {left: east - halfWidth, right: east + halfWidth, top: y - fontSize, bottom: y + .35 * fontSize};
          if (boxes.some(other => other.left < box.right && box.left < other.right
              && other.top < box.bottom && box.top < other.bottom)) continue;
          boxes.push(box);
          const text = svgNode("text", {x: east, y, class: "place-name", "font-size": fontSize});
          text.textContent = name;
          labels.append(text);
        }
      }
    }
    const layer = byId("marker-layer");
    const oldFocus = layer.contains(document.activeElement) ? document.activeElement.dataset.track : "";
    byId("place-layer").replaceChildren(labels);
    byId("density-layer").replaceChildren(density);
    byId("heading-layer").replaceChildren(headings);
    byId("trail-layer").replaceChildren(...(trail.length > 1 ? [svgNode("polyline", {
      class: "track-trail", points: trail.map(({x, y}) => x + "," + y).join(" "),
    })] : []));
    layer.replaceChildren(pins);
    if (oldFocus) {
      const next = [...layer.children].find(child => child.dataset.track === oldFocus);
      (next || svg).focus({preventScroll: true});
    }
  }

  function scheduleDraw() {
    if (drawFrame !== undefined) return;
    drawFrame = requestAnimationFrame(() => {
      drawFrame = undefined;
      renderCamera();
      drawMarkers();
      tactics?.drawOverlay();
      author?.draw();
      assetLibrary?.draw();
      director?.draw();
      opening?.draw();
    });
  }

  function renderInspector() {
    const track = tracks.find(item => item.key === selection) || null;
    const panel = byId("inspector-panel");
    const detailFallback = byId("track-detail");
    if (!track) {
      panel.hidden = true;
      detailFallback.textContent = "Select a track to inspect details.";
      return;
    }
    panel.hidden = false;
    byId("inspector-heading").textContent = track.name;
    byId("inspector-subtitle").textContent = [KINDS[track.kind], track.faction, track.unitType].filter(Boolean).join(" · ");

    const body = byId("inspector-body");
    const dl = document.createElement("dl");
    dl.className = "inspector-grid";
    const addField = (term, val, mono = false) => {
      if (val === "" || val === null || val === undefined) return;
      const dt = node("dt", term);
      const dd = node("dd", String(val), mono ? "tabular" : "");
      const wrap = document.createElement("div");
      wrap.append(dt, dd);
      dl.append(wrap);
    };
    addField("Coordinates", "E " + Math.round(track.east) + " m · N " + Math.round(track.north) + " m", true);
    addField("Elevation", Math.round(track.altitude) + " m", true);
    if (track.healthPct !== null) {
      const wrap = document.createElement("div");
      wrap.append(node("dt", "Health"), node("dd", Math.round(track.healthPct * 100) + "%", "tabular"));
      const meter = document.createElement("progress");
      meter.className = "health-meter";
      meter.max = 100;
      meter.value = Math.round(track.healthPct * 100);
      wrap.append(meter);
      dl.append(wrap);
    }
    if (track.strength) addField("Strength", track.strength + " units", true);
    if (track.casualties) addField("Casualties", String(track.casualties), true);
    if (track.order) addField("Order / State", track.order + (track.orderStatus ? " (" + track.orderStatus + ")" : ""));
    if (track.combatMode || track.stance) addField("Posture", [track.combatMode, track.stance, track.formation].filter(Boolean).join(" · "));
    if (track.weapon) addField("Weapon", track.weapon);
    if (track.kind === "player") {
      addField("Mobility", track.mounted === true ? "Mounted" : track.mounted === false ? "On foot" : "Not reported");
      if (track.mounted === true) {
        addField("Vehicle", track.vehicle);
        addField("Seat", track.vehicleSeat === "operator" ? "At controls" : track.vehicleSeat);
      }
      if (track.speed !== null) addField("Speed", track.speed + " km/h", true);
    } else if (track.vehicle) {
      addField("Vehicle", track.vehicle);
    }
    if (track.heading !== null) addField("Heading", showHeading(track.heading), true);
    if (track.engaging || track.suppressed) {
      addField("Combat flags", [track.engaging ? "Engaging" : "", track.suppressed ? "Suppressed" : ""].filter(Boolean).join(" · "));
    }
    if (track.notes) addField("Notes", track.notes);
    body.replaceChildren(dl);

    detailFallback.replaceChildren(
      node("strong", track.name),
      node("p", track.details),
      node("p", "E " + Math.round(track.east) + " m · N " + Math.round(track.north) + " m · Elev " + Math.round(track.altitude) + " m", "tabular")
    );
  }

  function renderTrackViews() {
    const counts = {player: 0, friendly: 0, enemy: 0, vehicle: 0, site: 0};
    for (const t of tracks) {
      if (Object.hasOwn(counts, t.kind)) counts[t.kind]++;
    }
    for (const el of document.querySelectorAll("[data-layer-count]")) {
      const kind = el.dataset.layerCount;
      el.textContent = "(" + (counts[kind] || 0) + ")";
    }
    const list = filteredTracks();
    const connected = gameSnapshot()?.state?.player_count;
    const missing = Number.isInteger(connected) ? Math.max(0, connected - counts.player) : 0;
    const native = list.filter(track => track.native).length;
    byId("track-count").textContent = (mapReady ? list.length + " plotted" : tracks.length + " reported")
      + (missing && !mapMismatch() ? " · " + missing + " player" + (missing === 1 ? "" : "s") + " unlocated" : "")
      + (native ? " · " + native + " native" : "");
    byId("roster-count").textContent = list.length + " / " + tracks.length;
    const picker = byId("track-picker");
    picker.replaceChildren(new Option("Choose a track", ""), ...list.map(t => new Option(KINDS[t.kind] + " · " + t.name, t.key)));
    if (selection && !tracks.some(t => t.key === selection)) selection = "";
    picker.value = list.some(t => t.key === selection) ? selection : "";
    picker.disabled = !list.length;
    byId("focus").disabled = !mapReady || !counts.player;

    const roster = byId("track-roster");
    const focusedTrack = roster.contains(document.activeElement) ? document.activeElement.dataset.track : "";
    let focusedRow;
    const rows = list.slice(0, 60).map(track => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "track-row-btn";
      btn.dataset.selected = String(Boolean(tactics?.isSelected(track.key)));
      btn.dataset.track = track.key;
      btn.setAttribute("aria-pressed", btn.dataset.selected);
      if (track.key === focusedTrack) focusedRow = btn;
      const left = document.createElement("span");
      left.className = "track-row-main";
      const sw = node("span", "", "swatch " + track.kind);
      left.append(sw, node("span", track.name, "track-row-name"));
      const coords = node("span", "E" + Math.round(track.east / 100) + " N" + Math.round(track.north / 100), "meta tabular");
      btn.append(left, coords);
      li.append(btn);
      return li;
    });
    roster.replaceChildren(...rows);
    if (focusedTrack) (focusedRow || picker).focus({preventScroll: true});
    renderInspector();
  }

  function chooseTrack(key, center = false, jumpToMap = false) {
    const track = tracks.find(item => item.key === key) || null;
    selection = track?.key || "";
    if (center && track && mapReady) {
      const span = activeTerrain.size_m || WORLD;
      camera = {x: track.x, y: track.y, span: Math.min(camera.span, Math.max(span * 0.22, 900))};
    }
    if (jumpToMap && track && narrowMedia.matches) showMobileView("map");
    renderTrackViews();
    scheduleDraw();
  }

  function focusPlayers() {
    const players = tracks.filter(track => track.kind === "player");
    if (!players.length || !mapReady) return;
    if (visibleTracks().filter(track => track.kind === "player").length !== players.length) {
      layerInputs.find(input => input.dataset.layer === "player").checked = true;
      byId("track-filter").value = "";
      byId("track-mobility").value = "all";
      syncTracksAndMap();
    }
    const span = activeTerrain.size_m || WORLD;
    const xs = players.map(t => t.x), ys = players.map(t => t.y);
    const [left, right, top, bottom] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
    camera = {
      x: (left + right) / 2,
      y: (top + bottom) / 2,
      span: clamp(Math.max(right - left, bottom - top) * 1.25 + 600, Math.min(1800, span * 0.4), span),
    };
    scheduleDraw();
  }

  function reportAge() {
    const gameData = currentSnap?.sections?.game?.data;
    if (!Number.isFinite(gameData?.age_seconds)) return null;
    return Math.max(0, gameData.age_seconds + (performance.now() - receipt) / 1000);
  }

  function renderFreshness() {
    const game = currentGame();
    const reach = currentSnap?.reachability || "online";
    const gameSec = currentSnap?.sections?.game;
    const badge = byId("freshness");
    const textEl = byId("freshness-text");
    const ageEl = byId("freshness-age");
    const age = reportAge();
    let state = "waiting";
    let labelText = "Waiting";
    let ageText = "No SITREP yet";

    if (game && !game.configured) {
      state = "misconfigured";
      labelText = "Config error";
      ageText = game.config_error || "Invalid server config";
    } else if (!currentSnap) {
      state = "waiting";
      labelText = "Loading…";
      ageText = "";
    } else if (reach === "auth_error" || reach === "unreachable" || !gameSec?.ok) {
      state = "offline";
      labelText = reach === "auth_error" ? "Auth error" : "Offline";
      ageText = currentSnap.status_reason || "Middleware unreachable";
    } else {
      state = freshness(age, false);
      labelText = {live: "Live", waiting: "Waiting", stale: "Stale", offline: "Offline"}[state];
      const lat = Number.isFinite(currentSnap.probe_latency_ms) ? " · " + Math.round(currentSnap.probe_latency_ms) + " ms" : "";
      ageText = Number.isFinite(age) ? Math.floor(age) + "s ago" + lat : "Awaiting SITREP" + lat;
    }

    badge.dataset.state = state;
    textEl.textContent = labelText;
    ageEl.textContent = ageText;
    const stale = String(state === "stale" || state === "offline" || state === "misconfigured");
    byId("marker-layer").dataset.stale = stale;
    byId("heading-layer").dataset.stale = stale;
  }

  function renderWriteTargetState() {
    const game = currentGame();
    const banner = byId("write-target-banner");
    const labelEl = byId("write-target-label");
    const stateEl = byId("write-target-state");
    const chatBadge = byId("chat-target-badge");

    if (!game) {
      labelEl.textContent = "Write target: none selected";
      stateEl.textContent = "Unavailable";
      banner.dataset.blocked = "true";
      chatBadge.textContent = "No game selected";
      return;
    }

    const reach = currentSnap?.reachability;
    const blocked = !game.configured || reach === "unreachable" || reach === "auth_error";
    labelEl.textContent = "Write target: " + game.name + " (" + game.id + ")";
    chatBadge.textContent = game.name;
    banner.dataset.blocked = String(blocked);
    stateEl.className = "badge " + (blocked ? "err" : "ok");
    stateEl.textContent = !game.configured ? "Misconfigured"
      : reach === "auth_error" ? "Auth error"
        : reach === "unreachable" ? "Offline"
          : "Bound";

    const state = currentSnap?.sections?.game?.data?.state;
    const weatherAvailable = state?.weather_controls_available !== false;
    byId("weather-note").textContent = weatherAvailable ? "" : "(disabled by current scenario)";
    for (const id of ["send-broadcast", "send-clock", "queue", "reset"]) {
      if (!session?.writing) byId(id).disabled = blocked;
    }
    if (!session?.writing) {
      byId("send-weather").disabled = blocked || !weatherAvailable;
      byId("game-weather").disabled = blocked || !weatherAvailable;
    }
  }

  function renderSwitcherAndFleet() {
    const tabsEl = byId("game-tabs");
    const selectEl = byId("game-select");
    const fleetCards = byId("fleet-cards");
    const prevSelect = selectedGameId;

    const tabNodes = [];
    const options = [];
    const cards = [];
    let onlineCount = 0;
    let totalPlayers = 0;
    let hasPlayerCount = false;

    for (const g of games) {
      const f = fleetById.get(g.id);
      const state = !g.configured ? "misconfigured" : (f?.overall_state || "waiting");
      if (f?.reachability === "online") onlineCount++;
      if (Number.isInteger(f?.players)) {
        totalPlayers += f.players;
        hasPlayerCount = true;
      }
      const slots = Number.isInteger(f?.max_players) ? f.max_players : (Number.isInteger(g.max_players) ? g.max_players : null);
      const playersLabel = Number.isInteger(f?.players)
        ? (slots ? f.players + "/" + slots : String(f.players))
        : (slots ? "—/" + slots : "—");

      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "game-tab";
      btn.dataset.gameId = g.id;
      btn.setAttribute("aria-pressed", String(g.id === selectedGameId));
      const dot = node("span", "", "dot");
      dot.dataset.state = state;
      btn.append(dot, node("span", g.name), node("span", playersLabel, "tab-meta"));
      tabNodes.push(btn);

      const stateTag = state.toUpperCase();
      options.push(new Option("[" + stateTag + "] " + g.name + " (" + playersLabel + ")", g.id));

      // Fleet overview card
      const card = document.createElement("article");
      card.className = "fleet-card";
      card.dataset.selected = String(g.id === selectedGameId);
      const head = document.createElement("div");
      head.className = "bar";
      const titleBox = document.createElement("div");
      titleBox.append(
        node("h3", g.name),
        node("p", [g.scenario || f?.mission_name || "No scenario label", g.terrain?.name || "Unconfigured terrain", g.kind].filter(Boolean).join(" · "), "meta")
      );
      const pill = node("span", "", "pill");
      pill.dataset.state = state;
      pill.append(node("span", "", "dot"), node("span", state.toUpperCase()));
      head.append(titleBox, pill);
      card.append(head);

      const reasonText = f?.status_reason || g.config_error || "Not polled yet";
      card.append(node("p", reasonText + (Number.isFinite(f?.probe_latency_ms) ? " · probe " + Math.round(f.probe_latency_ms) + " ms" : ""), "meta tabular"));

      const dl = document.createElement("dl");
      dl.className = "fleet-stats tabular";
      const addStat = (k, v) => {
        const box = document.createElement("div");
        box.append(node("dt", k), node("dd", v));
        dl.append(box);
      };
      addStat("Players", playersLabel);
      addStat("AI (F/E)", (f?.friendly_ai ?? "—") + " / " + (f?.enemy_ai ?? "—"));
      addStat("Weather", [clean(f?.weather), formatTime(f?.time_of_day)].filter(Boolean).join(" ") || "—");
      addStat("Model", clean(f?.model) || clean(f?.llm_provider) || "—");
      addStat("Cmds Exec", f?.commands_executed !== null && f?.commands_executed !== undefined ? String(f.commands_executed) : "—");
      addStat("Reported FPS", state === "live" && Number.isFinite(f?.server_fps) ? String(Math.round(f.server_fps)) : "—");
      card.append(dl);

      const statusLines = fleetStatusLines(f);
      if (statusLines.length) {
        const box = node("div", "", "fleet-status");
        for (const line of statusLines) {
          const row = node("p", line.text, "meta");
          row.dataset.state = line.state;
          row.dataset.fleetStatus = line.key;
          box.append(row);
        }
        card.append(box);
      }

      const foot = document.createElement("div");
      foot.className = "bar";
      foot.append(node("span", "ID: " + g.id, "dim mono"));
      const selBtn = node("button", g.id === selectedGameId ? "Selected" : "Inspect server", "compact" + (g.id === selectedGameId ? "" : " primary"));
      selBtn.type = "button";
      selBtn.disabled = g.id === selectedGameId;
      selBtn.dataset.selectFleetGame = g.id;
      foot.append(selBtn);
      card.append(foot);
      cards.push(card);
    }

    tabsEl.replaceChildren(...tabNodes);
    selectEl.replaceChildren(...options);
    if (!prevSelect) {
      const placeholder = new Option("Choose a game", "");
      placeholder.disabled = true;
      selectEl.prepend(placeholder);
    }
    selectEl.value = prevSelect;
    fleetCards.replaceChildren(...cards);
    byId("fleet-summary-badge").textContent = games.length + " server" + (games.length === 1 ? "" : "s")
      + " · " + onlineCount + " online" + (hasPlayerCount ? " · " + totalPlayers + " players" : "");
  }

  function renderSelectedGame() {
    const game = currentGame();
    const health = currentSnap?.sections?.health?.ok ? currentSnap.sections.health.data : null;
    const gameSec = gameSnapshot();
    const state = gameSec?.state || null;
    const activityData = currentSnap?.sections?.activity?.ok ? currentSnap.sections.activity.data : null;
    const plan = currentSnap?.sections?.plan?.ok ? currentSnap.sections.plan.data : null;
    const statsData = currentSnap?.sections?.stats?.ok ? currentSnap.sections.stats.data : null;
    const metricsData = currentSnap?.sections?.metrics?.ok ? currentSnap.sections.metrics.data : null;
    const serverData = currentSnap?.sections?.server?.ok ? currentSnap.sections.server.data : null;

    // Header title & subtitle
    byId("header-title").textContent = game ? game.name : "Tactical dashboard";
    const subParts = [
      game?.scenario || clean(state?.mission_name, 80) || clean(state?.mission_id, 60),
      activeTerrain.name ? activeTerrain.name + " (" + (activeTerrain.size_m / 1000).toFixed(1) + " km)" : "",
      game ? game.kind : "",
    ].filter(Boolean);
    byId("header-subtitle").textContent = subParts.join(" · ") || "Arma Reforger · Tactical Operations";

    // Error banner for selected game outage / misconfiguration
    const errBanner = byId("game-error-banner");
    if (game && !game.configured) {
      errBanner.textContent = "Server configuration error for " + game.name + ": " + (game.config_error || "Invalid entry.");
      errBanner.hidden = false;
    } else if (currentSnap && (currentSnap.reachability === "unreachable" || currentSnap.reachability === "auth_error")) {
      errBanner.textContent = game.name + " is currently unreachable (" + (currentSnap.status_reason || currentSnap.reachability)
        + "). Other servers in the fleet remain isolated.";
      errBanner.hidden = false;
    } else {
      errBanner.hidden = true;
    }

    // KPI strip
    const a2s = serverData?.a2s?.online ? serverData.a2s : null;
    const maxSlots = (Number.isInteger(a2s?.max_players) && a2s.max_players > 0) ? a2s.max_players : game?.max_players;
    const pCount = state ? state.player_count : (a2s && Number.isInteger(a2s.player_count) ? a2s.player_count : null);
    byId("kpi-players").textContent = pCount !== null && pCount !== undefined
      ? (maxSlots ? pCount + " / " + maxSlots : String(pCount))
      : (maxSlots ? "— / " + maxSlots : "—");
    const pSub = [];
    if (Number.isFinite(state?.mission_time_seconds) && state.mission_time_seconds > 0) pSub.push("T+" + formatDuration(state.mission_time_seconds));
    if (currentSnap?.reachability === "online" && freshness(reportAge()) === "live" && Number.isFinite(state?.server_fps)) {
      pSub.push(Math.round(state.server_fps) + " FPS reported");
    }
    byId("kpi-players-sub").textContent = pSub.join(" · ") || (state ? "Active report" : "Awaiting SITREP");

    const fCount = state ? array(state.friendly_units).length : null;
    const eCount = state ? array(state.enemy_units).length : null;
    const vCount = state ? array(state.vehicle_states).length : null;
    byId("kpi-forces").textContent = state ? ("F " + fCount + " · E " + eCount + " · V " + vCount) : "—";
    byId("kpi-forces-sub").textContent = state && Number.isInteger(state.total_spawned_groups)
      ? ("Squads " + state.total_spawned_groups + (Number.isInteger(state.max_squads) ? "/" + state.max_squads : "")
        + (state.squads_at_limit ? " (CAP)" : ""))
      : "Friendly · Enemy · Vehicles";

    const cond = [clean(state?.current_weather), formatTime(state?.time_of_day)].filter(Boolean).join(" · ");
    byId("kpi-env").textContent = cond || "—";
    const envSub = [];
    if (activeTerrain.name) envSub.push(activeTerrain.name);
    if (Number.isFinite(state?.wind_speed) && state.wind_speed > 0) envSub.push("Wind " + state.wind_speed.toFixed(1) + " m/s");
    byId("kpi-env-sub").textContent = envSub.join(" · ") || "Terrain & conditions";

    const modelText = clean(health?.model) || clean(health?.llm_provider) || "—";
    byId("kpi-ai").textContent = modelText;
    const latAvg = metricsData?.latency?.count > 0 ? Math.round(metricsData.latency.avg_ms) + " ms avg" : "";
    const execCount = Number.isInteger(state?.commands_executed) ? state.commands_executed + " exec" : "";
    const aiStateShort = !health ? "Offline"
      : health.llm_provider === "disabled" ? "Disabled"
        : health.circuit_breaker_open ? "Circuit open"
          : (health.game_master_processing || health.inflight_calls > 0) ? "Planning…"
            : "Ready";
    byId("kpi-ai-sub").textContent = [aiStateShort, latAvg, execCount].filter(Boolean).join(" · ");

    // Tracks & map
    renderMapContext();
    syncTracksAndMap();
    renderFreshness();
    renderWriteTargetState();

    // Scenario & objectives
    const scenarioText = game?.scenario || clean(state?.mission_name, 80) || clean(state?.mission_id, 60);
    const scenPill = byId("scenario-pill");
    scenPill.textContent = scenarioText;
    scenPill.hidden = !scenarioText;
    const objectives = objectivesFrom(state);
    byId("objectives").replaceChildren(...objectives.map(item => node("li", item)));
    byId("objective-empty").hidden = Boolean(objectives.length);
    const opEl = byId("side-operation");
    opEl.textContent = sideOperationText(state, health);
    opEl.hidden = !opEl.textContent;

    // Events
    const events = array(state?.recent_events).slice(-12).reverse().map(event => {
      if (typeof event === "string") return clean(event);
      return [label(event?.type), clean(event?.name), clean(event?.location), clean(event?.faction)].filter(Boolean).join(" · ");
    }).filter(Boolean);
    byId("events").replaceChildren(...events.map(ev => node("li", ev)));
    byId("events-empty").hidden = Boolean(events.length);

    // Planner status & battle plan
    const planner = byId("planner-state");
    if (!health) planner.textContent = "Middleware status unavailable";
    else if (health.llm_provider === "disabled") planner.textContent = "Model disabled (manual/bridge mode)";
    else if (health.circuit_breaker_open) planner.textContent = "Provider circuit breaker open";
    else if (health.game_master_processing || health.inflight_calls > 0) planner.textContent = "Processing a game decision";
    else if (health.operator_chat_busy) planner.textContent = "Answering an advisory chat question";
    else planner.textContent = state?.player_count === 0 ? "Waiting for players" : "Idle · awaiting next report";

    byId("planner-model").textContent = [clean(health?.llm_provider), clean(health?.model)].filter(Boolean).join(" / ") || "—";
    byId("planner-inflight").textContent = health?.inflight_calls ?? "—";
    const lat = metricsData?.latency;
    byId("planner-latency").textContent = lat?.count > 0 ? Math.round(lat.avg_ms) + " ms / " + Math.round(lat.p95_ms) + " ms" : "—";
    byId("planner-errors").textContent = health?.total_errors ?? "—";
    byId("planner-commands").textContent = health?.total_commands_issued ?? "—";
    byId("planner-executed").textContent = Number.isInteger(state?.commands_executed) ? String(state.commands_executed) : "—";

    const operation = plan?.operation;
    const opName = operation?.started ? clean(operation.operation_name) : "";
    byId("plan-operation").textContent = opName;
    byId("plan-operation").hidden = !opName;
    byId("plan-phase").textContent = label(opName ? operation.current_phase : plan?.phase) || "—";
    byId("plan-turn").textContent = plan?.turn ?? "—";
    byId("plan-directive").textContent = !currentSnap?.sections?.plan?.ok ? "Battle plan unavailable."
      : clean(opName ? operation.phase_directive : plan?.briefing, 600) || "No battle plan yet.";
    const orders = array(plan?.active_operations).slice(-6).reverse().map(item =>
      [label(item?.type), clean(item?.unit), clean(item?.target)].filter(Boolean).join(" · ")
    ).filter(Boolean);
    byId("plan-orders").replaceChildren(...orders.map(o => node("li", o)));

    // Execution evidence
    const evidence = executionSummaryFrom(state, statsData);
    const evRows = [];
    for (const r of evidence.recentResults) {
      const li = document.createElement("li");
      li.className = "outcome-row";
      const cls = r.status === "succeeded" ? "ok" : (r.status === "partial" ? "warn" : "err");
      li.append(
        node("span", [r.commandType, r.unitId, r.detail].filter(Boolean).join(" · ")),
        node("span", r.status.toUpperCase(), "badge " + cls)
      );
      evRows.push(li);
    }
    for (const t of evidence.tactics) {
      const li = document.createElement("li");
      li.className = "outcome-row";
      li.append(
        node("span", t.command),
        node("span", t.successful + " ok · " + t.failed + " fail / " + t.issued + " issued", "meta tabular")
      );
      evRows.push(li);
    }
    byId("evidence-list").replaceChildren(...evRows);
    byId("evidence-empty").hidden = Boolean(evRows.length || evidence.executed !== null);
    if (!evRows.length && evidence.executed !== null) {
      byId("evidence-empty").hidden = false;
      byId("evidence-empty").textContent = "Game reports " + evidence.executed + " command(s) executed; no per-command breakdown yet.";
    } else if (!evRows.length) {
      byId("evidence-empty").textContent = "No command execution outcomes reported yet.";
    }

    // Activity feed
    const entries = activityFrom(activityData);
    const items = entries.map(entry => {
      const row = node("li");
      const dt = new Date(entry.timestamp * 1000);
      const when = Number.isFinite(dt.getTime()) ? dt.toLocaleTimeString() : "";
      row.append(node("div", [entry.headline, when].filter(Boolean).join(" · "), "meta tag"));
      for (const item of entry.items) {
        row.append(node("p", [item.action, item.detail].filter(Boolean).join(" · ")));
      }
      return row;
    });
    byId("activity").replaceChildren(...items);
    byId("activity-empty").hidden = Boolean(items.length);
    byId("activity-empty").textContent = !currentSnap?.sections?.activity?.ok ? "Activity feed unavailable." : "No activity reported yet.";

    renderChat();
    scheduleDraw();
  }

  function renderChat() {
    const history = byId("chat-history");
    const list = currentTranscript();
    history.replaceChildren(...list.map(msg => {
      const row = node("li");
      row.dataset.role = msg.role;
      row.append(
        node("p", msg.role === "user" ? (msg.command ? "You · Run in game" : "You")
          : msg.queued ? "Game Master · Queued" : "Game Master", "tag meta"),
        node("p", msg.text, "wrap-text")
      );
      if (msg.role === "assistant") {
        row.append(node("p", Number.isFinite(msg.age)
          ? "Report was " + Math.round(msg.age) + "s old when asked."
          : "No match report was available when asked.", "dim"));
      }
      return row;
    }));
    history.scrollTop = history.scrollHeight;
    const game = currentGame();
    const reach = currentSnap?.reachability;
    const blocked = !game?.configured || reach === "unreachable" || reach === "auth_error";
    byId("chat-send").disabled = Boolean(session?.chatting) || blocked;
    byId("chat-run").disabled = Boolean(session?.chatting) || blocked || !liveChatMatch();
    byId("chat-run").title = liveChatMatch() ? "Queue an action for " + (game?.name || "this game")
      : "Waiting for a fresh game report";
    byId("chat-clear").disabled = Boolean(session?.chatting) || list.length === 0;
  }

  async function refreshDebug() {
    const active = session;
    const targetId = selectedGameId;
    if (!active?.unlocked || !targetId || !byId("diagnostics").open) return;
    const id = ++debugSerial;
    const serial = switchSerial;
    const viewName = byId("view").value;
    if (!DIAGNOSTIC_VIEWS.has(viewName)) return;
    const path = "/api/dashboard/games/" + encodeURIComponent(targetId) + "/data/" + viewName;
    try {
      const data = await request(active, path, "GET", undefined, gameAbort?.signal);
      if (active === session && id === debugSerial && serial === switchSerial && targetId === selectedGameId && byId("diagnostics").open) {
        byId("detail").textContent = JSON.stringify(data, null, 2);
      }
    } catch (error) {
      if (error.name === "AbortError") return;
      if (active === session && id === debugSerial && serial === switchSerial && targetId === selectedGameId) {
        byId("detail").textContent = error.message;
      }
    }
  }

  async function refreshFleet() {
    const active = session;
    if (!active?.unlocked) return;
    const id = ++fleetSerial;
    try {
      const data = await request(active, "/api/dashboard/fleet");
      if (active !== session || id !== fleetSerial) return;
      const banner = byId("registry-banner");
      if (clean(data?.registry_error, 200)) {
        banner.textContent = "Registry warning: " + clean(data.registry_error, 200);
        banner.hidden = false;
      } else {
        banner.hidden = true;
      }
      fleetById = new Map();
      for (const item of array(data?.games)) {
        if (item?.id) fleetById.set(item.id, item);
      }
      if (array(data?.games).length) {
        games = data.games.map(item => ({
          id: item.id, name: item.name, kind: item.kind, is_default: item.is_default,
          scenario: item.scenario, terrain: item.terrain, max_players: item.max_players,
          configured: item.configured, config_error: item.config_error,
        }));
      }
      renderSwitcherAndFleet();
      // Registry changes can revoke a target while its pane or layer is already open.
      syncOpening();
      assetLibrary?.sync();
    } catch {
      if (active === session && id === fleetSerial) {
        fleetById.clear();
        renderSwitcherAndFleet();
      }
    }
  }

  async function refreshSelected() {
    const active = session;
    const targetId = selectedGameId;
    if (!active?.unlocked || !targetId) return;
    const serial = switchSerial;
    if (active.refreshingForSerial === serial) return;
    const myRefresh = (active.refreshSeq || 0) + 1;
    active.refreshSeq = myRefresh;
    active.refreshingForSerial = serial;
    byId("refresh").disabled = true;
    try {
      const path = "/api/dashboard/games/" + encodeURIComponent(targetId) + "/snapshot";
      const snap = await request(active, path, "GET", undefined, gameAbort?.signal);
      if (active !== session || serial !== switchSerial || targetId !== selectedGameId) return;
      currentSnap = snap;
      receipt = performance.now();
      if (!sameTerrain(activeTerrain, desiredTerrain())) void configureTerrain(false);
      renderSelectedGame();
      void refreshDebug();
      void refreshIntel();
      if (authorVisible()) void author?.refresh();
      void director?.refresh();
      if (panelTargetAvailable()) void opening?.refresh();
      if (snap.reachability === "online") {
        showStatus("Synced " + (currentGame()?.name || targetId) + " at " + new Date().toLocaleTimeString());
      } else {
        showStatus((currentGame()?.name || targetId) + ": " + (snap.status_reason || snap.reachability), true);
      }
    } catch (error) {
      if (error.name === "AbortError") return;
      if (active === session && serial === switchSerial && targetId === selectedGameId) {
        currentSnap = {
          game: currentGame(),
          reachability: "unreachable",
          status_reason: error.message,
          sections: {health: {ok: false}, game: {ok: false}, activity: {ok: false}, plan: {ok: false}, stats: {ok: false}, metrics: {ok: false}, server: {ok: false}},
        };
        fieldIntel = undefined;
        intelSerial++;
        renderSelectedGame();
        showStatus("Unable to refresh " + (currentGame()?.name || targetId) + ": " + error.message, true);
      }
    } finally {
      if (active === session && active.refreshSeq === myRefresh) {
        active.refreshingForSerial = 0;
        byId("refresh").disabled = false;
      }
    }
  }

  async function selectGame(gameId, {jumpToMap = false} = {}) {
    if (!games.some(g => g.id === gameId)) return;
    if (gameId === selectedGameId && currentSnap) {
      if (jumpToMap && narrowMedia.matches) showMobileView("map");
      return;
    }
    if (gameAbort) gameAbort.abort();
    gameAbort = new AbortController();
    switchSerial++;
    debugSerial++;
    intelSerial++;
    selectedGameId = gameId;
    const query = new URLSearchParams({game: gameId});
    history.replaceState(null, "", location.pathname + "?" + query + location.hash);
    currentSnap = null;
    fieldIntel = undefined;
    tracks = [];
    selection = "";
    tactics?.reset();
    author?.reset();
    director?.reset();
    opening?.reset();
    terrainSelect.value = "auto";
    byId("track-filter").value = "";
    byId("track-mobility").value = "all";
    byId("chat-input").value = "";
    byId("detail").textContent = "Loading raw data…";
    for (const id of ["quick-status", "operator-status", "chat-status"]) showStatus("", false, id);
    renderSwitcherAndFleet();
    if (jumpToMap && narrowMedia.matches) showMobileView("map");
    const terrainReady = configureTerrain(false);
    renderSelectedGame();
    await Promise.all([terrainReady, refreshSelected()]);
  }

  async function queueManual(batch, button, targetStatusId, successMsg, onSuccess) {
    const active = session;
    const targetId = selectedGameId;
    const targetName = currentGame()?.name || targetId;
    if (!active?.unlocked || !targetId || button.disabled) return;
    active.writing = true;
    button.disabled = true;
    const path = "/api/dashboard/games/" + encodeURIComponent(targetId) + "/manual-command";
    try {
      const result = await request(active, path, "POST", JSON.stringify(batch));
      if (active !== session) return;
      onSuccess?.();
      if (targetId === selectedGameId) {
        showStatus((successMsg || "Queued commands: " + result.command_count) + " (" + targetName + ")", false, targetStatusId);
        await refreshSelected();
      } else {
        showStatus("Completed previous write for " + targetName + ".", false, "status");
      }
    } catch (error) {
      if (active === session && targetId === selectedGameId) {
        showStatus(error.message, true, targetStatusId);
      }
    } finally {
      active.writing = false;
      if (active === session) {
        button.disabled = false;
        renderWriteTargetState();
      }
    }
  }

  // Unlock flow
  byId("unlock-form").addEventListener("submit", async event => {
    event.preventDefault();
    if (session) return;
    const input = byId("admin-key");
    const key = input.value;
    input.value = "";
    if (!/^[A-Za-z0-9_-]{32,128}$/.test(key)) return showStatus("Enter the 32–128 character admin API key.", true);
    const active = {key, abort: new AbortController()};
    session = active;
    byId("unlock").disabled = true;
    showStatus("Checking admin key and loading server registry…");
    try {
      const discovery = await request(active, "/api/dashboard/games");
      if (active !== session) return;
      active.unlocked = true;
      games = array(discovery?.games);
      const requested = new URL(location.href).searchParams.get("game");
      const defaultId = requested === null ? (discovery?.default_game_id || games[0]?.id || "")
        : (games.find(g => g.id === requested)?.id || "");
      if (clean(discovery?.registry_error, 200)) {
        byId("registry-banner").textContent = "Registry warning: " + clean(discovery.registry_error, 200);
        byId("registry-banner").hidden = false;
      }
      byId("unlock-panel").hidden = true;
      byId("console").hidden = false;
      byId("mast-controls").hidden = false;
      byId("mobile-nav").hidden = false;
      applyResponsiveFiltersDefault();
      lastNarrow = isNarrowViewport();
      applyViewVisibility();
      byId("refresh").focus();
      timer = setInterval(() => { void refreshSelected(); }, 10000);
      fleetTimer = setInterval(() => { void refreshFleet(); }, 15000);
      void loadMapProfiles(active);
      if (defaultId) await selectGame(defaultId);
      else {
        renderSwitcherAndFleet();
        renderSelectedGame();
        setMapOverlay("Select a game to open its tactical map.");
        showStatus(requested ? "That bookmarked game is not in the fleet. Select a server." : "No game selected.");
      }
      void refreshFleet();
    } catch {
      if (active === session) lock("Could not unlock the dashboard. Check the middleware connection.", true);
    }
  });

  // Switcher & fleet events
  byId("game-tabs").addEventListener("click", event => {
    const btn = event.target.closest("[data-game-id]");
    if (btn) void selectGame(btn.dataset.gameId);
  });
  byId("game-select").addEventListener("change", event => {
    void selectGame(event.target.value);
  });
  byId("fleet-cards").addEventListener("click", event => {
    const btn = event.target.closest("[data-select-fleet-game]");
    if (btn) void selectGame(btn.dataset.selectFleetGame, {jumpToMap: true});
  });
  byId("fleet-refresh").addEventListener("click", () => { void refreshFleet(); });

  // View navigation
  for (const button of sideButtons) {
    button.addEventListener("click", () => showSideView(button.dataset.sideView));
  }
  for (const button of mobileButtons) {
    button.addEventListener("click", () => showMobileView(button.dataset.mobileView));
  }
  const syncResponsiveMode = () => applyViewVisibility();
  narrowMedia.addEventListener("change", syncResponsiveMode);
  window.addEventListener("resize", syncResponsiveMode);
  new ResizeObserver(syncResponsiveMode).observe(document.documentElement);

  // Filter drawer toggle
  byId("toggle-filters").addEventListener("click", () => {
    const el = byId("map-filters");
    el.hidden = !el.hidden;
    byId("toggle-filters").setAttribute("aria-expanded", String(!el.hidden));
  });

  // Per-game operator controls
  byId("broadcast-form").addEventListener("submit", event => {
    event.preventDefault();
    const field = byId("broadcast");
    const value = clean(field.value, 250);
    if (!value) return showStatus("Enter a message to broadcast.", true, "quick-status");
    return queueManual({commands: [], narrative_broadcast: value}, byId("send-broadcast"), "quick-status",
      "Broadcast queued", () => { field.value = ""; });
  });
  byId("weather-form").addEventListener("submit", event => {
    event.preventDefault();
    const value = clean(byId("game-weather").value, 32);
    if (!value) return showStatus("Choose a weather state.", true, "quick-status");
    return queueManual({commands: [], weather_command: value}, byId("send-weather"), "quick-status",
      "Weather change (" + value + ") queued");
  });
  byId("clock-form").addEventListener("submit", event => {
    event.preventDefault();
    const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(byId("game-clock").value);
    if (!match) return showStatus("Enter a valid in-game time.", true, "quick-status");
    return queueManual({commands: [], time_override: Number(match[1]) + Number(match[2]) / 60},
      byId("send-clock"), "quick-status", "Time change (" + match[1] + ":" + match[2] + ") queued");
  });
  byId("command-form").addEventListener("submit", event => {
    event.preventDefault();
    try {
      const batch = JSON.parse(byId("batch").value);
      if (!batch || !Array.isArray(batch.commands)) throw new Error();
      return queueManual(batch, byId("queue"), "operator-status");
    } catch {
      showStatus('Enter a JSON object with a "commands" array.', true, "operator-status");
    }
  });
  byId("reset").addEventListener("click", async () => {
    const active = session;
    const targetId = selectedGameId;
    const targetName = currentGame()?.name || targetId;
    if (!active?.unlocked || !targetId) return;
    if (!window.confirm('Reset session data and command log ONLY for "' + targetName + '" (' + targetId + ')?')) return;
    byId("reset").disabled = true;
    const path = "/api/dashboard/games/" + encodeURIComponent(targetId) + "/reset";
    try {
      await request(active, path, "POST");
      if (active !== session) return;
      if (targetId === selectedGameId) {
        fieldIntel = undefined;
        intelSerial++;
        currentSnap = null;
        tactics?.reset();
        author?.reset();
        director?.reset();
        opening?.reset();
        assetLibrary?.reset();
        renderSelectedGame();
        showStatus("Session data reset for " + targetName + ".", false, "operator-status");
        await refreshSelected();
      }
      void refreshFleet();
    } catch (error) {
      if (active === session && targetId === selectedGameId) showStatus(error.message, true, "operator-status");
    } finally {
      if (active === session) {
        byId("reset").disabled = false;
        renderWriteTargetState();
      }
    }
  });

  // Questions and explicit commands use the selected game's one chat transcript.
  byId("chat-form").addEventListener("submit", async event => {
    event.preventDefault();
    const active = session;
    const targetId = selectedGameId;
    if (!active?.unlocked || !targetId || active.chatting) return;
    const field = byId("chat-input");
    const question = clean(field.value, 1000);
    if (!question) return showStatus("Enter a message.", true, "chat-status");
    const command = event.submitter?.value === "command";
    const match = command ? liveChatMatch() : null;
    if (command && !match) return showStatus("Refresh for a live match report first.", true, "chat-status");
    active.chatting = true;
    field.disabled = true;
    renderChat();
    showStatus((command ? "Preparing an action for " : "Waiting for the Game Master on ")
      + (currentGame()?.name || targetId) + "…", false, "chat-status");
    const path = "/api/dashboard/games/" + encodeURIComponent(targetId) + "/chat";
    try {
      const prior = currentTranscript(targetId);
      const messages = prior.slice(-4).map(item => ({role: item.role, text: item.text.slice(0, 1600)}));
      messages.push({role: "user", text: question});
      const answer = await request(active, path, "POST", JSON.stringify(command ? {messages, mode: "command", match} : {messages}));
      if (active !== session) return;
      const updated = [...prior.slice(-22), {...messages.at(-1), command},
        {role: "assistant", text: clean(answer.reply, 3000), age: answer.report_age_seconds, queued: answer.queued === true}];
      transcriptsByGame.set(targetId, updated);
      if (targetId === selectedGameId) {
        field.value = "";
        showStatus("", false, "chat-status");
        if (answer.queued) void refreshSelected();
      }
    } catch (error) {
      if (active === session && targetId === selectedGameId) showStatus(error.message, true, "chat-status");
    } finally {
      active.chatting = false;
      if (active === session) {
        field.disabled = false;
        renderChat();
      }
    }
  });
  byId("chat-clear").addEventListener("click", () => {
    if (session?.chatting || !selectedGameId) return;
    transcriptsByGame.set(selectedGameId, []);
    showStatus("", false, "chat-status");
    renderChat();
  });

  // The interaction module owns selection, pointer gestures, and order previews.
  // The dashboard owns the view box and the active game's authenticated transport.
  author = globalThis.AIWarDashboardAuthor.mount({
    svg,
    getState: () => {
      const context = mapContext();
      return {...context, active: authorVisible(), ready: context.ready && context.calibrated && Boolean(currentGame()?.configured)};
    },
    request: requestField,
    scheduleDraw,
    centerOn: point => {
      camera = {...point, span: Math.min(camera.span, 2600)};
      scheduleDraw();
    },
  });
  assetLibrary = globalThis.AIWarPlacementLibrary.mount({
    svg, pointAt, scheduleDraw, request: requestField,
    // age and offline let the Place in game pre-check ignore an AI budget from a stale or unreachable game.
    getState: () => ({...mapContext(), visible: assetsVisible(), configured: panelTargetAvailable(),
      age: reportAge(), offline: gameOffline()}),
  });
  tactics = globalThis.AIWarTacticalMap.mount({
    svg, getState: tacticalState, pointAt, setPosition: setMapPosition, scheduleDraw,
    panBy: (dx, dy) => {
      camera.x -= dx * view.metersPerPixel;
      camera.y -= dy * view.metersPerPixel;
      scheduleDraw();
    },
    onSelection: key => chooseTrack(key),
    onAuthorPoint: point => author.place(point),
    onAssetPoint: point => assetLibrary.pick(point),
    queueOrders: queueMapOrders,
    refreshOrders: refreshIntel,
  });
  director = globalThis.AIWarDashboardDirector.mount({
    getState: () => ({
      ...mapContext(), visible: directorVisible(), configured: Boolean(currentGame()?.configured),
      scope: mapScope(), nativeScope: nativeMapScope(), age: reportAge(), offline: gameOffline(),
    }),
    request: requestField, scheduleDraw, showStatus, node, svgNode,
  });
  // The Readiness pane. An older middleware serves no dashboard-opening.js; the rest of the page works without it.
  opening = globalThis.AIWarDashboardOpening?.mount({
    getState: () => ({
      ...mapContext(), visible: openingVisible(), configured: panelTargetAvailable(),
      scope: mapScope(), nativeScope: nativeMapScope(), age: reportAge(), offline: gameOffline(),
    }),
    request: requestField, scheduleDraw, showStatus, node, svgNode,
    centerOn: point => {
      if (!openingVisible() || !panelTargetAvailable() || !mapReady
          || !Number.isFinite(point?.x) || !Number.isFinite(point?.y)) return;
      // Show the post on the map: tick the Readiness layer and, on a phone, switch to the map view.
      byId("show-opening").checked = true;
      camera = {x: point.x, y: point.y, span: Math.min(camera.span, 2600)};
      if (isNarrowViewport()) showMobileView("map");
      scheduleDraw();
    },
  });
  if (!opening) {
    // This middleware served no Readiness module: hide its tabs and map toggle instead of showing an empty pane.
    for (const button of [...sideButtons, ...mobileButtons]) {
      if (button.dataset.sideView === "opening" || button.dataset.mobileView === "opening") button.hidden = true;
    }
    byId("show-opening").closest("label").hidden = true;
  }

  svg.addEventListener("wheel", event => {
    if (!mapReady) return;
    event.preventDefault();
    zoom(event.deltaY < 0 ? .82 : 1.22, event.clientX, event.clientY);
  }, {passive: false});
  svg.addEventListener("keydown", event => {
    if (!mapReady || event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.key === "Enter" && event.target === svg && assetLibrary?.pick({x: camera.x, y: camera.y})) {
      event.preventDefault();
      return;
    }
    if (event.key === "Enter" && event.target === svg && authorVisible()) {
      if (author.place({x: camera.x, y: camera.y})) event.preventDefault();
      return;
    }
    const pan = camera.span / 10;
    const shift = {ArrowLeft: [-pan, 0], ArrowRight: [pan, 0], ArrowUp: [0, -pan], ArrowDown: [0, pan]};
    if (Object.hasOwn(shift, event.key)) {
      const [dx, dy] = shift[event.key];
      camera.x += dx;
      camera.y += dy;
      scheduleDraw();
    } else if (event.key === "+" || event.key === "=") zoom(.78);
    else if (event.key === "-") zoom(1.28);
    else if (event.key === "Home") fit();
    else return;
    event.preventDefault();
  });

  terrainSelect.addEventListener("change", () => { void configureTerrain(false); });
  mapAppearance.addEventListener("change", renderMapContext);
  byId("track-filter").addEventListener("input", syncTracksAndMap);
  byId("track-mobility").addEventListener("change", syncTracksAndMap);
  byId("open-tracks").addEventListener("click", () => {
    showSideView("situation");
    byId("tracks-panel").scrollIntoView({block: "nearest"});
    byId("track-picker").focus({preventScroll: true});
  });
  byId("track-picker").addEventListener("change", event => {
    const key = event.target.value;
    tactics.select(key);
    if (selection === key) chooseTrack(key, true, true);
  });
  byId("track-roster").addEventListener("click", event => {
    const btn = event.target.closest("[data-track]");
    if (!btn) return;
    const key = btn.dataset.track, toggle = event.ctrlKey || event.metaKey, add = event.shiftKey;
    tactics.select(key, {toggle, add});
    if (!toggle && !add && selection === key) chooseTrack(key, true, true);
  });
  byId("inspector-center").addEventListener("click", () => {
    if (selection) chooseTrack(selection, true, true);
  });
  byId("inspector-close").addEventListener("click", () => tactics.select(""));
  byId("focus").addEventListener("click", focusPlayers);
  byId("zoom-in").addEventListener("click", () => zoom(.78));
  byId("zoom-out").addEventListener("click", () => zoom(1.28));
  byId("fit").addEventListener("click", fit);
  for (const input of layerInputs) input.addEventListener("change", syncTracksAndMap);
  for (const id of ["show-labels", "show-heading", "show-density"]) byId(id).addEventListener("change", scheduleDraw);
  new ResizeObserver(scheduleDraw).observe(svg);
  byId("view").addEventListener("change", () => { void refreshDebug(); });
  byId("diagnostics").addEventListener("toggle", () => { void refreshDebug(); });
  byId("refresh").addEventListener("click", () => {
    if (!mapReady && Boolean(terrainPaths[activeTerrain.basemap])) void configureTerrain(true);
    void refreshFleet();
    return refreshSelected();
  });
  byId("lock").addEventListener("click", () => {
    lock("Dashboard locked.");
    byId("admin-key").focus();
  });
  window.addEventListener("pagehide", () => lock());
  byId("unlock").disabled = false;
})();
