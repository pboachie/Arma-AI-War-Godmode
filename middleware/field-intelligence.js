"use strict";
(() => {
  const WORLD = 12800;
  const STALE_AFTER = 75;
  const DEFAULT_BOUNDS = {min_x: 0, min_z: 0, max_x: WORLD, max_z: WORLD};
  const KINDS = {player: "Player", friendly: "Friendly AI", enemy: "Enemy AI", vehicle: "Vehicle", site: "Site"};
  const array = value => Array.isArray(value) ? value : [];
  const clean = (value, length = 180) => typeof value === "string" ? value.trim().slice(0, length) : "";
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  const label = value => clean(value).replace(/_/g, " ");
  const formatTime = hours => {
    if (!Number.isFinite(hours) || hours < 0 || hours > 24) return "";
    const minutes = Math.round(hours * 60) % 1440;
    return String(Math.floor(minutes / 60)).padStart(2, "0") + ":" + String(minutes % 60).padStart(2, "0");
  };

  function projectMeters(east, north, bounds = DEFAULT_BOUNDS) {
    if (![east, north].every(Number.isFinite) || east < bounds.min_x || east > bounds.max_x
        || north < bounds.min_z || north > bounds.max_z) return null;
    return {x: east - bounds.min_x, y: bounds.max_z - north};
  }

  function unprojectMeters(point, bounds = DEFAULT_BOUNDS) {
    const east = point.x + bounds.min_x, north = bounds.max_z - point.y;
    return projectMeters(east, north, bounds) ? {east, north} : null;
  }

  function projectPosition(position, bounds = DEFAULT_BOUNDS) {
    // Enfusion is [X east, Y altitude, Z north]. The basemap is north-up.
    if (!Array.isArray(position) || position.length !== 3) return null;
    const [east, altitude, north] = position;
    if (![east, altitude, north].every(Number.isFinite) || (east === 0 && altitude === 0 && north === 0)) return null;
    const point = projectMeters(east, north, bounds);
    return point ? {east, north, altitude, ...point} : null;
  }

  function buildTracks(state, bounds = DEFAULT_BOUNDS) {
    // Stock Conflict historically puts VehicleManager rows in enemy_units.
    // Only the reported type relates them to the Vehicle layer, never proximity.
    const enemies = array(state?.enemy_units);
    const legacyVehicles = enemies.filter(unit => unit?.unit_type === "vehicle");
    const sources = [
      ["site", array(state?.spawn_anchors), "anchor_id"],
      ["enemy", enemies.filter(unit => unit?.unit_type !== "vehicle"), "unit_id"],
      ["friendly", array(state?.friendly_units), "unit_id"],
      ["vehicle", [...legacyVehicles, ...array(state?.vehicle_states)], "vehicle_id"],
      ["player", array(state?.players), "player_id"],
    ];
    const tracks = new Map();
    for (const [kind, rows, keyField] of sources) {
      for (const [index, row] of rows.entries()) {
        if (!row || typeof row !== "object") continue;
        const point = projectPosition(row.position, bounds);
        if (!point) continue;
        const reportedId = row[keyField] || row.unit_id || row.id;
        const identity = Number.isInteger(reportedId) && reportedId > 0 ? String(reportedId) : clean(reportedId, 64);
        const key = kind + ":" + (identity ? "id:" + identity : "row:" + index);
        const name = clean(row.name, 96) || (kind === "player" && identity ? "Player #" + identity : identity)
          || KINDS[kind] + " " + (index + 1);
        const mounted = kind === "player" && typeof row.is_in_vehicle === "boolean" ? row.is_in_vehicle : null;
        const vehicle = [row.vehicle_label, row.vehicle_type, row.vehicle].map(value => label(value))
          .find(value => value && value.toLowerCase() !== "unknown") || "";
        const mobility = mounted === true ? "Mounted" + (vehicle ? " · " + vehicle : "")
          + (row.vehicle_seat === "operator" ? " · At controls" : "")
          : mounted === false ? "On foot" : kind === "player" ? "Mount status unreported" : "";
        const vx = row.velocity?.[0], vz = row.velocity?.[2];
        const kmh = kind === "player" && Number.isFinite(vx) && Number.isFinite(vz) ? Math.round(Math.hypot(vx, vz) * 3.6) : 0;
        const trail = kind === "player" ? array(row.position_trail).slice(0, 8).map(pos => projectPosition(pos, bounds)).filter(Boolean) : [];
        const health = Number.isFinite(row.health_pct) && row.health_pct >= 0 && row.health_pct <= 1
          ? Math.round(row.health_pct * 100) + "% health" : "";
        const group = (kind === "friendly" || kind === "enemy") && row.unit_type === "infantry_squad" && identity ? identity : "";
        const details = [
          KINDS[kind], clean(row.faction), mobility || label(row.unit_type || row.vehicle_type || row.anchor_type),
          health, label(row.current_order || row.control_state), label(row.order_status),
          Number.isInteger(row.strength) && row.strength > 0 && kind !== "vehicle" ? row.strength + " in group" : "",
          kmh > 0 ? kmh + " km/h" : "",
        ].filter(Boolean).join(" · ");
        tracks.set(key, {key, kind, name, details, mounted, mobility, group, trail, ...point});
      }
    }
    return [...tracks.values()];
  }

  function filterTracks(tracks, query, mode) {
    const q = query.trim().toLowerCase();
    return tracks.filter(track => (!q || (track.name + " " + track.details + " " + track.key).toLowerCase().includes(q))
      && (mode !== "mounted" || track.mounted === true) && (mode !== "foot" || track.mounted === false));
  }

  function clusterTracks(tracks, metersPerPixel, selected = "") {
    const bin = Math.max(1, 31 * metersPerPixel), cells = new Map();
    for (const track of tracks) {
      const id = track.key === selected ? track.key
        : track.kind + ":" + Math.floor(track.x / bin) + ":" + Math.floor(track.y / bin);
      if (!cells.has(id)) cells.set(id, []);
      cells.get(id).push(track);
    }
    return [...cells.entries()].map(([id, members]) => ({
      id, kind: members[0].kind, members,
      x: members.reduce((total, track) => total + track.x, 0) / members.length,
      y: members.reduce((total, track) => total + track.y, 0) / members.length,
    }));
  }

  function objectivesFrom(state) {
    const value = clean(state?.objective, 3000);
    return value.split(/\s+\|\s+/).map(item => item.replace(/^obj_\d+:\s*/i, "").trim())
      .filter(item => item && item.toLowerCase() !== "none").slice(0, 12);
  }

  function activityFrom(result) {
    return array(result?.commands).slice(-12).reverse().flatMap(entry => {
      if (!entry || typeof entry !== "object") return [];
      const batch = entry.commands;
      const commands = array(Array.isArray(batch) ? batch : batch?.commands);
      const headline = entry.source === "manual" ? "Admin queued" : "Game Master";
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
    }).slice(0, 6);
  }

  function freshness(age, unavailable = false) {
    if (unavailable) return "offline";
    if (!Number.isFinite(age)) return "waiting";
    return age >= STALE_AFTER ? "stale" : "live";
  }

  function contentLabel(draft, live) {
    const status = draft.delivery?.state;
    if (status === "queued" || status === "sent") return "Queued · awaiting game";
    if (draft.stage) return "Staged for next match";
    if (status === "rejected") return "Game rejected";
    if (draft.runtime && live?.terrain_id === draft.terrain_id) {
      if (draft.runtime.state === "hidden") return "Armed · hidden";
      if (draft.runtime.state === "active") return "Active · " + draft.runtime.progress_pct + "%";
      if (draft.runtime.state === "completed" && draft.node.kind === "hidden_discovery") return "Discovered";
      return draft.runtime.state[0].toUpperCase() + draft.runtime.state.slice(1);
    }
    if (status === "stale") return "Stale · not confirmed";
    if (status === "applied") return draft.delivery.session_id === live?.session_id ? "Applied" : "Applied · previous report";
    return "Draft";
  }

  const directorModes = Object.freeze({
    off: {name: "Off", help: "The Director makes no new decisions."},
    observe: {name: "Observe", help: "Runs the planner and shows suggestions without applying them."},
    assist: {name: "Assist", help: "Queues a current suggestion only after an operator approves it."},
    auto: {name: "Auto", help: "Queues eligible decisions within the game budget and pacing rules."},
  });
  const directorOutcomes = Object.freeze({
    available: "Suggested", queued: "Queued · awaiting game", applied: "Applied · game confirmed",
    rejected: "Rejected", stale: "Stale · not confirmed",
  });
  const directorLogOutcomes = Object.freeze({
    ...directorOutcomes, started: "Started", completed: "Completed", failed: "Failed", expired: "Expired",
    released: "Released", cancelled: "Cancelled",
  });
  const directorSources = Object.freeze({rules: "Rules", model: "Model"});
  const directorCapabilities = ["guard", "investigate", "escort", "return_to_reserve", "reserve_group", "player_guidance", "recovery"];
  const privateDirectorKinds = new Set(["guide", "guidance", "player_guidance", "rally", "solo_clue", "squad_contract", "hidden_discovery"]);
  const directorEnum = (table, value) => typeof value === "string" && Object.hasOwn(table, value);
  const directorToken = (value, pattern = /^[a-zA-Z0-9_.:-]{1,128}$/) => typeof value === "string" && pattern.test(value) ? value : "";
  const nonnegativeCount = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
  const nonnegativeNumber = value => Number.isFinite(value) && value >= 0 ? value : null;
  const directorWriteMode = mode => mode === "assist" || mode === "auto";
  const directorPublicRow = row => row && typeof row === "object" && row.private !== true && row.hidden !== true
    && row.visibility !== "private" && !privateDirectorKinds.has(row.kind) && !row.guide_kind && !row.player_id && !row.recipient_id;

  function readDirector(data) {
    if (!directorEnum(directorModes, data?.mode)) return null;
    const header = data.live;
    const session_id = directorToken(header?.session_id, /^[a-zA-Z0-9_.-]{1,128}$/);
    const live = session_id && ["everon", "arland"].includes(header.terrain_id) && header.scenario_id === "conflict"
      ? {
        session_id, terrain_id: header.terrain_id, scenario_id: "conflict",
        capabilities: directorCapabilities.filter(value => array(header.capabilities).includes(value)),
        budget: Object.fromEntries(["group_limit", "groups_in_use", "assignment_limit", "assignments_in_use", "server_fps"]
          .map(key => [key, (key === "server_fps" ? nonnegativeNumber : nonnegativeCount)(header.budget?.[key])])),
      } : null;
    const rows = (values, fn, key, limit) => {
      const result = new Map();
      for (const row of array(values)) {
        if (!directorPublicRow(row)) continue;
        const item = fn(row);
        if (!item) continue;
        const id = key ? item[key] : result.size;
        if (!result.has(id)) result.set(id, item);
        if (result.size >= limit) break;
      }
      return [...result.values()];
    };
    const outcome = (row, states) => directorEnum(states, row.state) && directorEnum(directorSources, row.source)
      ? {state: row.state, source: row.source, label: clean(row.label), reason: clean(row.reason, 300),
        sector_id: directorToken(row.sector_id)} : null;
    if (!live) return {mode: data.mode, live, sectors: [], proposals: [], groups: [], log: [], objectives: []};
    return {
      mode: data.mode,
      live,
      sectors: rows(data.sectors, row => {
        const id = directorToken(row.id);
        return id ? {id, label: clean(row.label) || id, x: Number.isFinite(row.x) ? row.x : null,
          z: Number.isFinite(row.z) ? row.z : null, phase: label(row.phase),
          players: nonnegativeCount(row.players), cooldown_s: nonnegativeCount(row.cooldown_s)} : null;
      }, "id", 32),
      objectives: rows(data.objectives, row => {
        const id = directorToken(row.id, /^[a-f0-9]{32}$/), sector_id = directorToken(row.sector_id);
        const percent = row.progress_pct;
        if (!id || !sector_id || !["hold_zone", "recovery"].includes(row.kind) ||
            !["active", "completed", "failed", "expired", "cancelled"].includes(row.state) ||
            !Number.isInteger(percent) || percent < 0 || percent > 100) return null;
        return {id, sector_id, kind: row.kind, state: row.state, percent};
      }, "id", 12),
      proposals: rows(data.proposals, row => {
        const id = directorToken(row.id), item = outcome(row, directorOutcomes);
        return id && item ? {id, ...item} : null;
      }, "id", 64),
      groups: rows(data.groups, row => {
        const group_id = directorToken(row.group_id, /^[a-zA-Z0-9_.:-]{1,64}$/);
        return group_id ? {group_id, label: clean(row.label) || group_id,
          role: label(row.role), state: label(row.state), seconds_remaining: nonnegativeNumber(row.seconds_remaining)} : null;
      }, "group_id", 256),
      log: rows(data.log, row => {
        const item = outcome(row, directorLogOutcomes);
        return item ? {...item, at: Number.isFinite(row.at) ? row.at : null} : null;
      }, null, 64).sort((a, b) => (b.at ?? 0) - (a.at ?? 0)),
    };
  }

  function directorView(director, {scope, terrain, age, offline, fetchedAge = 0}) {
    const live = director?.live;
    const state = !director ? "unavailable"
      : fetchedAge >= STALE_AFTER ? "director-stale"
      : offline ? "offline"
      : freshness(age) !== "live" ? freshness(age)
      : !live ? "unnegotiated"
      : live.session_id !== scope?.session_id || live.terrain_id !== scope?.terrain_id ? "session-mismatch"
      : scope.calibrated !== true ? "uncalibrated"
      : terrain !== live.terrain_id ? "terrain-mismatch"
      : "live";
    return state === "live" ? {...director, state} :
      {state, mode: state === "director-stale" ? null : director?.mode ?? null, live: null,
        sectors: [], proposals: [], groups: [], log: [], objectives: []};
  }

  function directorAction(view, action, fields = {}) {
    if (action === "set_mode") {
      return view.mode && directorEnum(directorModes, fields.mode) && view.mode !== fields.mode
        ? {action, mode: fields.mode} : null;
    }
    const live = view.live;
    if (view.state !== "live" || !live || fields.session_id !== live.session_id) return null;
    if (action === "approve") {
      return view.mode === "assist" && view.proposals.some(row => row.id === fields.proposal_id && row.state === "available")
        ? {action, session_id: live.session_id, proposal_id: fields.proposal_id} : null;
    }
    if (!directorWriteMode(view.mode) || !live.capabilities.includes("reserve_group")
        || !view.groups.some(row => row.group_id === fields.group_id)) return null;
    if (action === "release") return {action, session_id: live.session_id, group_id: fields.group_id};
    const ttl = fields.ttl_s;
    return action === "reserve" && Number.isInteger(ttl) && ttl >= 15 && ttl <= 600
      ? {action, session_id: live.session_id, group_id: fields.group_id, ttl_s: ttl} : null;
  }

  function directorMapItems(view, content, extent) {
    if (!view.live) return {sectors: [], progress: []};
    const active = new Map(array(view.objectives).filter(row => row.state === "active").map(row => [row.sector_id, row.percent]));
    const sectors = view.sectors.flatMap(row => {
      const point = projectMeters(row.x, row.z, extent);
      const mapLabel = active.has(row.id) ? row.label + " · " + active.get(row.id) + "%" : row.label;
      return point ? [{...point, label: mapLabel, phase: row.phase}] : [];
    });
    // Only real runtime progress on public objectives. No author drafts, queued changes or hidden nodes.
    const live = content?.live;
    const sameReport = live?.session_id === view.live.session_id && live.terrain_id === view.live.terrain_id
      && live.scenario_id === "conflict" && live.calibrated === true;
    const progress = !sameReport ? [] : array(content?.drafts).flatMap(draft => {
      if (!directorPublicRow(draft) || draft.terrain_id !== live.terrain_id || draft.delivery?.session_id !== live.session_id
          || !["hold_zone", "recovery"].includes(draft.node?.kind)
          || !["active", "completed"].includes(draft.runtime?.state)) return [];
      const percent = draft.runtime.progress_pct;
      if (!Number.isInteger(percent) || percent < 0 || percent > 100) return [];
      const point = projectMeters(draft.node.x, draft.node.z, extent);
      return point ? [{...point, label: clean(draft.node.title) || "Public objective", percent, state: draft.runtime.state}] : [];
    });
    return {sectors, progress};
  }

  if (typeof module !== "undefined" && module.exports) {
    module.exports = {WORLD, projectMeters, unprojectMeters, projectPosition, buildTracks, filterTracks,
      clusterTracks, objectivesFrom, activityFrom, freshness, formatTime, contentLabel,
      readDirector, directorView, directorAction, directorMapItems};
  }
  if (typeof document === "undefined") return;

  const byId = id => document.getElementById(id);
  const routes = Object.freeze({
    game: "/api/game-state", commands: "/api/command-log", tactical: "/api/tactical-intel",
    plan: "/api/battle-plan", campaign: "/api/campaign", health: "/api/health",
    stats: "/stats", metrics: "/api/metrics", server: "/api/server/status", serverMetrics: "/api/server/metrics",
    rcon: "/api/rcon/status", behavior: "/api/behavior-config", logs: "/api/server/log?lines=100",
    agents: "/api/agents", replays: "/api/replays", reports: "/api/battle-summaries",
  });
  const activityPath = "/api/command-log?limit=12";
  const mapsPath = "/api/dashboard/maps";
  const gamesPath = "/api/dashboard/games";
  const contentPath = "/api/dashboard/content";
  const secretsPath = contentPath + "/secrets";
  const draftPath = contentPath + "/drafts";
  const actionPath = contentPath + "/action";
  const suggestPath = contentPath + "/suggest";
  const intelPath = "/api/dashboard/intel";
  const mapOrderPath = intelPath + "/order";
  const directorPath = "/api/dashboard/director";
  const directorActionPath = directorPath + "/action";
  const chatPath = "/api/dashboard/chat";
  const readPaths = new Set([...Object.values(routes), activityPath, mapsPath, gamesPath, contentPath, secretsPath, intelPath, directorPath]);
  const manualPath = "/api/manual-command";
  const writePaths = new Set([manualPath, "/api/reset", chatPath, draftPath, actionPath, suggestPath, mapOrderPath, directorActionPath]);
  const base = new URL("../", location.href);
  const requestedGame = new URL(location.href).searchParams.get("game");
  const scopeByPath = new Map(Object.entries(routes).map(([view, path]) => [path, "/data/" + view]));
  scopeByPath.set(activityPath, "/data/commands");
  for (const [path, view] of [[contentPath, "content"], [secretsPath, "secrets"], [intelPath, "intel"],
                              [draftPath, "drafts"], [actionPath, "action"], [suggestPath, "suggest"],
                              [mapOrderPath, "order"], [directorPath, "director"],
                              [directorActionPath, "director-action"]]) scopeByPath.set(path, "/field/" + view);
  scopeByPath.set(manualPath, "/manual-command");
  scopeByPath.set(chatPath, "/chat");
  scopeByPath.set("/api/reset", "/reset");
  const svg = byId("battle-map");
  const terrain = byId("terrain");
  const localTerrainHint = document.querySelector("main").dataset.terrain;
  const layerInputs = [...document.querySelectorAll("[data-layer]")];
  const sideButtons = [...document.querySelectorAll("[data-side-view]")];
  const svgNode = (tag, attributes = {}) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [k, v] of Object.entries(attributes)) node.setAttribute(k, String(v));
    return node;
  };
  const node = (tag, value = "", className = "") => {
    const result = document.createElement(tag);
    result.textContent = value;
    if (className) result.className = className;
    return result;
  };

  let session, timer, debugSerial = 0, terrainSerial = 0, contentSerial = 0;
  let snapshot, receipt, gameUnavailable, tracks = [], selection = "", imageUrl, drag;
  const maps = new Map();
  let profile, content, authorId = "", authorRevision = 0, sideView = "situation", suppressMapClick = false;
  let authorDirty = false, authorSerial = 0;
  let intel, intelSerial = 0, trackFilter = "all", feedFilter = "all", clusterSubset, placingOrder = false;
  let director, directorSerial = 0, directorReceipt, directorExpiry, directorModeChoice = "", directorGroupScope = "";
  let directorLoading = false, directorError = false;
  const drawnClusters = new Map();
  const bounds = () => profile?.bounds || DEFAULT_BOUNDS;
  const mapWidth = () => bounds().max_x - bounds().min_x;
  const mapHeight = () => bounds().max_z - bounds().min_z;
  const mapSpan = () => Math.max(mapWidth(), mapHeight());
  const imagePath = id => mapsPath + "/" + id;
  let transcript = [];
  let camera = {x: WORLD / 2, y: WORLD / 2, span: WORLD};
  let view = {x: 0, y: 0, width: WORLD, height: WORLD, metersPerPixel: 20};
  let drawFrame;

  function showStatus(message, error = false, id = "status") {
    const el = byId(id);
    el.textContent = message;
    el.dataset.error = String(error);
  }

  async function request(active, path, method = "GET", body) {
    const allowed = method === "GET" ? readPaths : method === "POST" ? writePaths : null;
    const image = method === "GET" && [...maps.values()].find(item => item.image_bounds && imagePath(item.id) === path);
    if (active !== session || (!allowed?.has(path) && !image)) throw new Error("Request not permitted");
    let destination = path;
    if (scopeByPath.has(path)) {
      if (!active.gameId) throw new Error("Select a configured game");
      destination = gamesPath + "/" + encodeURIComponent(active.gameId) + scopeByPath.get(path);
    }
    const url = new URL(destination.slice(1), base);
    if (url.origin !== base.origin || url.username || url.password) throw new Error("Invalid API destination");
    const headers = {"X-API-Key": active.key, Accept: image ? image.image_type : "application/json"};
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const response = await fetch(url, {
      method, headers, body, mode: "same-origin", redirect: "error", cache: "no-store",
      credentials: "omit", referrerPolicy: "no-referrer",
      signal: AbortSignal.any([active.abort.signal, AbortSignal.timeout(path === chatPath ? 60000 : image ? 18000 : 8000)]),
    });
    if (response.status === 401 && active === session) {
      lock("The admin key was rejected. Enter a valid admin key to continue.", true);
      throw new Error("Admin key rejected");
    }
    if (!response.ok) {
      if (path === directorActionPath && response.status === 409)
        throw new Error("The Director state changed. Check the refreshed match, proposal or group before retrying.");
      if (path === chatPath || path === mapOrderPath || path === contentPath || path.startsWith(contentPath + "/")) {
        const problem = await response.json().catch(() => null);
        if (clean(problem?.detail)) throw new Error(clean(problem.detail));
      }
      throw new Error("Request returned HTTP " + response.status + ".");
    }
    if (path === directorActionPath) return; // HTTP acceptance is not a game receipt.
    return image ? response.blob() : response.json();
  }

  function reportAge() {
    if (!Number.isFinite(snapshot?.age_seconds)) return null;
    return Math.max(0, snapshot.age_seconds + (performance.now() - receipt) / 1000);
  }

  function renderFreshness() {
    const age = reportAge();
    const state = freshness(age, gameUnavailable);
    const badge = byId("freshness");
    badge.dataset.state = state;
    badge.textContent = {live: "Receiving game reports", waiting: "Waiting for game report", stale: "Telemetry stale", offline: "Telemetry unavailable"}[state];
    byId("freshness-age").textContent = Number.isFinite(age)
      ? "Last SITREP " + Math.floor(age) + "s ago · refreshes every 10s"
      : "Markers update on each SITREP";
    byId("marker-layer").dataset.stale = String(state === "stale" || state === "offline");
  }

  function clearImage() {
    byId("basemap").removeAttribute("href");
    if (imageUrl) URL.revokeObjectURL(imageUrl);
    imageUrl = undefined;
    byId("grid-layer").replaceChildren();
    byId("place-layer").replaceChildren();
    byId("author-layer").replaceChildren();
    byId("marker-layer").replaceChildren();
    for (const id of ["density-layer", "trail-layer", "order-layer", "director-layer"]) byId(id).replaceChildren();
    setMapPosition(null);
  }

  function lock(message = "", error = false) {
    if (session) {
      session.abort.abort();
      session.key = "";
    }
    session = undefined;
    clearInterval(timer);
    debugSerial++;
    terrainSerial++;
    contentSerial++;
    intelSerial++;
    directorSerial++;
    clearTimeout(directorExpiry);
    snapshot = undefined;
    gameUnavailable = false;
    tracks = [];
    transcript = [];
    content = undefined;
    intel = undefined;
    director = undefined;
    directorLoading = false;
    directorError = false;
    directorReceipt = undefined;
    directorModeChoice = "";
    directorGroupScope = "";
    byId("show-director").checked = false;
    byId("director-group-form").reset();
    showStatus("", false, "director-status");
    clusterSubset = undefined;
    trackFilter = "all";
    feedFilter = "all";
    byId("track-search").value = "";
    byId("show-labels").checked = true;
    byId("show-density").checked = false;
    markFilters();
    resetMapOrder();
    profile = undefined;
    maps.clear();
    terrain.replaceChildren(new Option("Select terrain", ""));
    resetAuthor();
    selection = "";
    drag = undefined;
    svg.dataset.drag = "false";
    clearImage();
    byId("console").hidden = true;
    byId("unlock-panel").hidden = false;
    for (const id of ["quick-panel", "diagnostics"]) byId(id).open = false;
    for (const id of ["admin-key", "batch", "broadcast", "game-clock", "chat-input"]) byId(id).value = "";
    for (const id of ["unlock", "queue", "reset", "send-broadcast", "send-clock", "refresh"]) byId(id).disabled = false;
    byId("chat-input").disabled = false;
    for (const id of ["quick-status", "operator-status"]) showStatus("", false, id);
    byId("detail").textContent = "No data yet.";
    byId("model").textContent = "—";
    byId("activity").replaceChildren();
    byId("activity-empty").hidden = false;
    showStatus("", false, "chat-status");
    renderChat();
    renderPlanner();
    showSideView("situation");
    renderMapContext();
    for (const input of layerInputs) input.checked = input.defaultChecked;
    fit();
    renderState();
    showStatus(message, error);
    byId("field-target").textContent = "";
    byId("fleet-back").setAttribute("href", "../dashboard");
  }

  function setMapOverlay(message) {
    byId("map-overlay").hidden = !message;
    byId("map-message").textContent = message;
  }

  async function loadMaps(active) {
    const {terrains} = await request(active, mapsPath);
    if (active !== session) return;
    maps.clear();
    for (const item of array(terrains)) {
      if (typeof item.id === "string" && /^[a-z0-9_-]+$/.test(item.id) && item.bounds && item.grid_m > 0) maps.set(item.id, item);
    }
    terrain.replaceChildren(new Option("Select terrain", ""), ...[...maps.values()].map(item =>
      new Option(item.name + " · " + (item.image_style || "tactical grid"), item.id)));
    const hint = active.terrainId || (active.gameKind === "local" ? localTerrainHint : "");
    terrain.value = maps.has(hint) ? hint : "";
    if (!terrain.value && maps.has(content?.live?.terrain_id)) terrain.value = content.live.terrain_id;
    void loadTerrain();
  }

  function renderMapContext() {
    const live = content?.live;
    const warning = byId("map-match-warning");
    warning.textContent = !profile || !live ? "" : live.terrain_id !== profile.id
      ? "Live match on " + (maps.get(live.terrain_id)?.name || live.terrain_id) + ". This map can stage drafts but cannot push live."
      : !live.calibrated ? "The game reports different terrain bounds. Live placement is disabled." : "";
    warning.hidden = !warning.textContent;
    byId("map-grid-label").textContent = profile
      ? "North up · " + profile.grid_m + " m grid" + (!profile.image_bounds ? " · landmark map" : "")
      : "North up · Enfusion world coordinates";
    byId("everon-credit").hidden = profile?.id !== "everon";
    byId("arland-credit").hidden = profile?.id !== "arland";
    byId("terrain-frame").toggleAttribute("hidden", !profile);
  }

  async function loadTerrain() {
    const active = session;
    const attempt = ++terrainSerial;
    const nextProfile = maps.get(terrain.value);
    if (profile?.id !== nextProfile?.id) {
      resetAuthor();
      resetMapOrder();
      clusterSubset = undefined;
    }
    profile = nextProfile;
    selection = "";
    clearImage();
    fit();
    renderMapContext();
    renderState();
    renderAuthor();
    if (!active?.unlocked || !profile) {
      setMapOverlay("Select a terrain.");
      return;
    }
    const frame = byId("terrain-frame");
    frame.setAttribute("width", String(mapWidth()));
    frame.setAttribute("height", String(mapHeight()));
    drawGrid();
    setMapOverlay("");
    const artwork = profile.image_bounds;
    if (!artwork) return;
    let candidate;
    try {
      const blob = await request(active, imagePath(profile.id));
      if (active !== session || attempt !== terrainSerial) return;
      if (blob.type !== profile.image_type) throw new Error("Invalid map image format");
      candidate = URL.createObjectURL(blob);
      const image = new Image();
      image.src = candidate;
      await image.decode();
      if (active !== session || attempt !== terrainSerial) return;
      imageUrl = candidate;
      const imageNode = byId("basemap");
      imageNode.dataset.style = profile.image_style;
      imageNode.setAttribute("x", artwork.min_x - bounds().min_x);
      imageNode.setAttribute("y", bounds().max_z - artwork.max_z);
      imageNode.setAttribute("width", artwork.max_x - artwork.min_x);
      imageNode.setAttribute("height", artwork.max_z - artwork.min_z);
      imageNode.setAttribute("href", imageUrl);
      candidate = undefined;
      setMapOverlay("");
      scheduleDraw();
    } catch {
      if (active === session && attempt === terrainSerial) setMapOverlay("Satellite image unavailable. The grid remains usable.");
    } finally {
      if (candidate) URL.revokeObjectURL(candidate);
    }
  }

  function drawGrid() {
    const grid = document.createDocumentFragment();
    for (let x = profile.grid_m; x < mapWidth(); x += profile.grid_m)
      grid.append(svgNode("path", {class: "terrain-grid", d: "M" + x + " 0v" + mapHeight()}));
    for (let z = profile.grid_m; z < mapHeight(); z += profile.grid_m)
      grid.append(svgNode("path", {class: "terrain-grid", d: "M0 " + (mapHeight() - z) + "h" + mapWidth()}));
    byId("grid-layer").replaceChildren(grid);
  }

  function setMapPosition(point) {
    byId("map-position").textContent = point
      ? "E " + Math.round(point.east) + " m · N " + Math.round(point.north) + " m"
      : "East and north in meters";
  }

  function pointAt(clientX, clientY) {
    const matrix = svg.getScreenCTM();
    if (!matrix || !Number.isFinite(clientX) || !Number.isFinite(clientY)) return {x: NaN, y: NaN};
    return new DOMPoint(clientX, clientY).matrixTransform(matrix.inverse());
  }

  function renderCamera() {
    const ratio = (svg.clientWidth || 1) / (svg.clientHeight || 1);
    const width = camera.span * Math.max(1, ratio);
    const height = camera.span * Math.max(1, 1 / ratio);
    camera.x = width < mapWidth() ? clamp(camera.x, width / 2, mapWidth() - width / 2) : mapWidth() / 2;
    camera.y = height < mapHeight() ? clamp(camera.y, height / 2, mapHeight() - height / 2) : mapHeight() / 2;
    view = {x: camera.x - width / 2, y: camera.y - height / 2, width, height, metersPerPixel: width / (svg.clientWidth || 1)};
    svg.setAttribute("viewBox", [view.x, view.y, width, height].join(" "));
    const scale = byId("map-scale");
    const tick = [25, 50, 100, 200, 500, 1000, 2000, 5000].filter(value => value <= view.metersPerPixel * 100).at(-1) || 25;
    scale.hidden = !profile;
    if (profile) {
      const px = tick / view.metersPerPixel;
      const ruler = svgNode("svg", {width: px + 2, height: 7, "aria-hidden": "true"});
      ruler.append(svgNode("path", {d: "M1 1v5h" + px + "v-5", fill: "none", stroke: "currentColor"}));
      scale.replaceChildren(ruler, document.createTextNode(" " + (tick >= 1000 ? tick / 1000 + " km" : tick + " m")));
    }
  }

  function zoom(factor, clientX, clientY) {
    if (!profile) return;
    const next = clamp(camera.span * factor, Math.min(520, mapSpan()), mapSpan());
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
    camera = {x: mapWidth() / 2, y: mapHeight() / 2, span: mapSpan()};
    renderCamera();
    scheduleDraw();
  }

  const visible = () => {
    if (!profile) return [];
    const shown = new Set(layerInputs.filter(input => input.checked).map(input => input.dataset.layer));
    return filterTracks(tracks.filter(track => shown.has(track.kind)), byId("track-search").value, trackFilter);
  };

  function drawMarkers() {
    const pins = document.createDocumentFragment();
    const labels = document.createDocumentFragment();
    const density = document.createDocumentFragment();
    drawnClusters.clear();
    if (profile) {
      const mpp = view.metersPerPixel;
      const clusters = clusterTracks(visible(), mpp, selection).sort((a, b) =>
        Number(a.members[0].key === selection) - Number(b.members[0].key === selection));
      const names = [];
      for (const cluster of clusters) {
        const track = cluster.members[0], count = cluster.members.length, group = count > 1;
        const key = group ? "cluster:" + cluster.id : track.key;
        const caption = group ? count + " " + KINDS[track.kind] + " tracks" : track.name + (track.mobility ? " · " + track.mobility : "");
        if (group) drawnClusters.set(key, cluster);
        const r = (group ? Math.min(15, 8 + Math.log2(count) * 1.4) : 6) * mpp;
        const mounted = !group && track.mounted === true;
        const pin = svgNode("g", {transform: "translate(" + cluster.x + " " + cluster.y + ")", class: "map-pin " + track.kind
          + (mounted ? " mounted" : ""), role: "button", tabindex: "0", "aria-label": caption});
        pin.dataset.track = key;
        pin.dataset.selected = String(key === selection);
        const title = svgNode("title");
        title.textContent = caption;
        const halo = svgNode("circle", {r: r * 1.45, class: "halo"});
        let symbol;
        if (group) {
          symbol = svgNode("circle", {r, class: "symbol"});
        } else if (track.kind === "enemy" || track.kind === "friendly") {
          const points = track.kind === "enemy" ? [[0, -r], [r, r], [-r, r]] : [[0, -r], [r, 0], [0, r], [-r, 0]];
          symbol = svgNode("polygon", {points: points.map(p => p.join(",")).join(" "), class: "symbol"});
        } else if (track.kind === "vehicle" || mounted) {
          symbol = svgNode("rect", {x: -r, y: -r * .65, width: 2 * r, height: 1.3 * r, rx: r * .3, class: "symbol"});
        } else {
          symbol = svgNode("circle", {r, class: "symbol"});
        }
        pin.append(title, halo, symbol);
        if (group) {
          const number = svgNode("text", {y: 4 * mpp, "font-size": 12 * mpp, class: "cluster-count"});
          number.textContent = count;
          pin.append(number);
        } else if (byId("show-labels").checked && (track.key === selection || camera.span <= 9000 || track.kind === "site")) {
          const titleText = track.name.slice(0, 30);
          const width = (titleText.length * 5.8 + 10) * mpp, top = cluster.y + r;
          const box = {left: cluster.x - width / 2, right: cluster.x + width / 2, top, bottom: top + 18 * mpp};
          const overlaps = names.some(item => item.left < box.right && item.right > box.left && item.top < box.bottom && item.bottom > box.top);
          if (!overlaps || track.key === selection) {
            const text = svgNode("text", {y: r + 13 * mpp, "font-size": 11.5 * mpp, class: "track-label"});
            text.textContent = titleText;
            pin.append(text);
            names.push(box);
          }
        }
        if (byId("show-density").checked && track.kind !== "site") {
          density.append(svgNode("circle", {cx: cluster.x, cy: cluster.y, r: (16 + Math.min(32, count * 4)) * mpp,
            fill: "#cf8a62", opacity: Math.min(.26, .065 + count * .016)}));
        }
        pins.append(pin);
      }
      if (camera.span >= 850) {
        const fontSize = (camera.span > 10000 ? 10 : 12) * view.metersPerPixel;
        const boxes = [];
        for (const [name, east, north] of array(profile.places)) {
          const point = projectMeters(east, north, bounds());
          if (!point) continue;
          const x = point.x, y = point.y - 13 * view.metersPerPixel;
          const halfWidth = (name.length * .34 + .5) * fontSize;
          const box = {left: x - halfWidth, right: x + halfWidth, top: y - fontSize, bottom: y + .35 * fontSize};
          if (boxes.some(other => other.left < box.right && box.left < other.right
              && other.top < box.bottom && box.top < other.bottom)) continue;
          boxes.push(box);
          const text = svgNode("text", {x, y, class: "place-name", "font-size": fontSize});
          text.textContent = name;
          labels.append(text);
        }
      }
    }
    const oldFocus = document.activeElement?.dataset.track;
    byId("place-layer").replaceChildren(labels);
    byId("marker-layer").replaceChildren(pins);
    byId("density-layer").replaceChildren(density);
    const selected = visible().find(track => track.key === selection);
    byId("trail-layer").replaceChildren(...(selected?.trail.length > 1 ? [svgNode("polyline", {
      class: "track-trail", points: selected.trail.map(point => point.x + "," + point.y).join(" "),
    })] : []));
    if (oldFocus) {
      const next = [...byId("marker-layer").children].find(child => child.dataset.track === oldFocus);
      (next || svg).focus({preventScroll: true});
    }
  }

  function scheduleDraw() {
    if (drawFrame !== undefined) return;
    drawFrame = requestAnimationFrame(() => {
      drawFrame = undefined;
      renderCamera();
      drawMarkers();
      drawAuthored();
      drawMapOrder();
      drawDirectorMap();
    });
  }

  function showSelection() {
    const track = visible().find(item => item.key === selection);
    const details = byId("track-detail");
    if (!track) {
      details.textContent = "Select a marker to see its details.";
      renderMapOrderControls();
      return;
    }
    details.replaceChildren(
      node("strong", track.name),
      node("p", track.details),
      node("p", "E " + Math.round(track.east) + " m · N " + Math.round(track.north) + " m · Elevation " + Math.round(track.altitude) + " m", "tabular")
    );
    renderMapOrderControls();
  }

  function renderTrackPicker() {
    const shown = visible();
    const list = clusterSubset ? shown.filter(track => clusterSubset.has(track.key)) : shown;
    const picker = byId("track-list");
    const focused = document.activeElement?.dataset.pickTrack;
    byId("track-count").textContent = profile ? list.length + (clusterSubset ? " in cluster" : " shown") : "";
    byId("clear-cluster").hidden = !clusterSubset;
    picker.replaceChildren(...list.map(track => {
      const row = node("li");
      const card = node("button", "", "track-card " + track.kind);
      card.type = "button";
      card.dataset.pickTrack = track.key;
      card.setAttribute("aria-pressed", String(track.key === selection));
      const dot = node("span", "", "track-dot");
      dot.setAttribute("aria-hidden", "true");
      const copy = node("span", "", "track-text");
      copy.append(node("strong", track.name), node("small", track.mobility || KINDS[track.kind], "meta"));
      card.append(dot, copy);
      card.addEventListener("click", () => chooseTrack(track.key, true));
      row.append(card);
      return row;
    }));
    if (focused) [...picker.querySelectorAll("button")].find(card => card.dataset.pickTrack === focused)?.focus({preventScroll: true});
    if (!shown.some(track => track.key === selection) && selection) {
      selection = "";
      resetMapOrder();
    }
    byId("focus").disabled = !shown.some(track => track.kind === "player");
    showSelection();
  }

  function chooseTrack(key, center = false) {
    const cluster = drawnClusters.get(key);
    if (cluster) {
      selection = "";
      resetMapOrder();
      clusterSubset = new Set(cluster.members.map(track => track.key));
      camera = {x: cluster.x, y: cluster.y, span: Math.max(520, camera.span * .62)};
      showSideView("intel");
      renderTrackPicker();
      scheduleDraw();
      return;
    }
    const track = visible().find(item => item.key === key);
    if (selection !== track?.key) resetMapOrder();
    selection = track?.key || "";
    if (center && track) camera = {x: track.x, y: track.y, span: Math.min(camera.span, 2600)};
    if (track) showSideView("intel");
    renderTrackPicker();
    scheduleDraw();
  }

  function focusPlayers() {
    const players = visible().filter(track => track.kind === "player");
    if (!players.length) return;
    const xs = players.map(track => track.x), ys = players.map(track => track.y);
    const [left, right, top, bottom] = [Math.min(...xs), Math.max(...xs), Math.min(...ys), Math.max(...ys)];
    camera = {x: (left + right) / 2, y: (top + bottom) / 2,
      span: clamp(Math.max(right - left, bottom - top) * 1.25 + 700, Math.min(2200, mapSpan()), mapSpan())};
    scheduleDraw();
  }

  function renderState() {
    const state = snapshot?.state;
    byId("players").textContent = state?.player_count ?? "—";
    byId("mounted").textContent = state && array(state.players).some(player => typeof player.is_in_vehicle === "boolean")
      ? array(state.players).filter(player => player.is_in_vehicle === true).length : "—";
    byId("friendly-ai").textContent = state ? array(state.friendly_units).length : "—";
    byId("enemy-ai").textContent = state ? array(state.enemy_units).filter(unit => unit?.unit_type !== "vehicle").length : "—";
    byId("conditions").textContent = [clean(state?.current_weather), formatTime(state?.time_of_day)].filter(Boolean).join(" · ") || "—";
    const live = content?.live;
    const scoped = snapshot?.map_scope;
    const knownTerrain = scoped?.terrain_id || live?.terrain_id || session?.terrainId || (session?.gameKind === "local" ? localTerrainHint : "");
    const aligned = !live || !scoped || live.session_id === scoped.session_id;
    tracks = profile && aligned && (!knownTerrain || profile.id === knownTerrain) && scoped?.calibrated !== false && live?.calibrated !== false
      ? buildTracks(state, bounds()) : [];
    const objectives = objectivesFrom(state);
    byId("objectives").replaceChildren(...objectives.map(item => node("li", item)));
    byId("objective-empty").hidden = Boolean(objectives.length);
    const active = state?.side_operations?.active;
    const route = array(state?.side_operations?.routes).find(value => value?.route_id === active?.route_id);
    const operation = byId("side-operation");
    const journey = active?.kind === "defense"
      ? clean(route?.delivery_name)
      : [clean(route?.pickup_name), clean(route?.delivery_name)].filter(Boolean).join(" → ");
    operation.textContent = [label(active?.kind), label(active?.status), journey].filter(Boolean).join(" · ");
    operation.hidden = !operation.textContent;
    renderIntelFeed();
    renderFreshness();
    renderTrackPicker();
    if (wantsDirector() || !session) renderDirector();
    scheduleDraw();
  }

  const waypointName = {move: "Move", defend: "Hold", patrol: "Patrol"};
  const waypointState = {queued: "Queued", dispatched: "Sent to game", stale: "Expired", unavailable: "Group unavailable"};

  function renderIntelFeed() {
    const events = array(snapshot?.state?.recent_events).slice(-14).reverse().flatMap(event => {
      const message = typeof event === "string" ? clean(event) : [
        label(event?.type), clean(event?.name), clean(event?.location), clean(event?.outcome),
      ].filter(Boolean).join(" · ") || clean(event?.event || event?.description);
      if (!message) return [];
      const topic = /objective|capture|side.op|hold.zone/i.test(message) ? "objectives" : "match";
      return [{topic, label: topic === "objectives" ? "Objective · game report" : "Match · game report", message}];
    });
    const orders = array(intel?.orders).filter(order => order.terrain_id === profile?.id).slice(0, 6).map(order => ({
      topic: "orders", label: "AI order · " + (waypointState[order.state] || "Unknown"),
      message: (waypointName[order.order] || "Waypoint") + " · " + order.group_id,
    }));
    const entries = [...orders, ...events].filter(row => feedFilter === "all" || row.topic === feedFilter).slice(0, 14);
    byId("events").replaceChildren(...entries.map(row => {
      const card = node("li");
      card.append(node("p", row.label, "meta tag"), node("strong", row.message));
      return card;
    }));
    byId("events-empty").hidden = Boolean(entries.length);
  }

  function markFilters() {
    for (const control of document.querySelectorAll("[data-track-filter]"))
      control.setAttribute("aria-pressed", String(control.dataset.trackFilter === trackFilter));
    for (const control of document.querySelectorAll("[data-feed]"))
      control.setAttribute("aria-pressed", String(control.dataset.feed === feedFilter));
  }

  function resetMapOrder() {
    placingOrder = false;
    byId("map-orders-form").reset();
    showStatus("", false, "map-orders-status");
  }

  function currentGroup() {
    return visible().find(track => track.key === selection && track.group);
  }

  function liveOrdersAvailable(track) {
    const live = intel?.live;
    return Boolean(track && profile && freshness(reportAge(), gameUnavailable) === "live"
      && live?.terrain_id === profile.id && live.session_id === snapshot?.map_scope?.session_id
      && array(live.groups).includes(track.group));
  }

  function orderCoordinates() {
    return {x: byId("map-order-x").valueAsNumber, z: byId("map-order-z").valueAsNumber};
  }

  function renderMapOrderControls() {
    const group = currentGroup(), ready = liveOrdersAvailable(group);
    const busy = Boolean(session?.sendingOrder);
    const coords = orderCoordinates();
    byId("map-orders-panel").hidden = !group;
    if (!ready) placingOrder = false;
    for (const id of ["map-order-kind", "map-order-x", "map-order-z", "pick-order-point"]) byId(id).disabled = !ready || busy;
    byId("send-map-order").disabled = !ready || busy || !projectMeters(coords.x, coords.z, bounds());
    const pick = byId("pick-order-point");
    pick.setAttribute("aria-pressed", String(placingOrder));
    pick.textContent = placingOrder ? "Click the map or press Enter at its center" : "Pick destination on map";
    if (sideView === "intel") svg.dataset.place = String(placingOrder);
    byId("map-orders-note").textContent = ready
      ? "Queue a waypoint for this Core-managed group. Sent is not an arrival receipt."
      : "Orders require a live matching Dynamic World session and a reported Core-managed infantry group.";
    const receipts = array(intel?.orders).filter(row => row.group_id === group?.group && row.terrain_id === profile?.id).slice(0, 4);
    byId("map-order-receipts").replaceChildren(...receipts.map(row => node("li",
      (waypointState[row.state] || "Unknown") + " · " + (waypointName[row.order] || "Waypoint")
      + " · E " + Math.round(row.x) + " N " + Math.round(row.z), "meta tabular")));
  }

  function setOrderPoint(point) {
    if (sideView !== "intel" || !placingOrder || !liveOrdersAvailable(currentGroup())) return false;
    const world = unprojectMeters(point, bounds());
    if (!world) return false;
    byId("map-order-x").value = Math.round(world.east * 10) / 10;
    byId("map-order-z").value = Math.round(world.north * 10) / 10;
    placingOrder = false;
    renderMapOrderControls();
    scheduleDraw();
    return true;
  }

  function drawMapOrder() {
    const layer = byId("order-layer");
    layer.replaceChildren();
    if (sideView !== "intel") return;
    const group = currentGroup(), coords = orderCoordinates();
    const point = projectMeters(coords.x, coords.z, bounds());
    if (!group || !point) return;
    layer.append(svgNode("line", {x1: group.x, y1: group.y, x2: point.x, y2: point.y, class: "order-line"}),
      svgNode("circle", {cx: point.x, cy: point.y, r: byId("map-order-kind").value === "patrol" ? 150 : 8 * view.metersPerPixel,
        class: "order-target"}));
  }

  async function refreshIntel() {
    const active = session;
    if (!active?.unlocked) return;
    const attempt = ++intelSerial;
    try {
      const current = await request(active, intelPath);
      if (active !== session || attempt !== intelSerial) return;
      intel = current;
    } catch {
      if (active !== session || attempt !== intelSerial) return;
      intel = undefined;
    }
    renderMapOrderControls();
    renderIntelFeed();
  }

  const wantsDirector = () => sideView === "director" || byId("show-director").checked;
  const currentDirector = () => directorView(director, {
    scope: snapshot?.map_scope, terrain: profile?.id, age: reportAge(), offline: gameUnavailable,
    fetchedAge: Number.isFinite(directorReceipt) ? (performance.now() - directorReceipt) / 1000 : 0,
  });
  const directorGroupFields = live => ({
    session_id: live?.session_id, group_id: byId("director-group").value, ttl_s: byId("director-ttl").valueAsNumber,
  });

  function renderDirectorControls(current) {
    const mode = byId("director-mode");
    const choice = directorModeChoice || current.mode || "off";
    const busy = Boolean(session?.directorBusy);
    mode.value = choice;
    mode.disabled = !current.mode || busy;
    byId("director-current-mode").textContent = current.mode ? "Current · " + directorModes[current.mode].name : "Mode unavailable";
    byId("director-mode-help").textContent = directorModes[choice].help;
    byId("director-set-mode").disabled = busy || !directorAction(current, "set_mode", {mode: choice});
    byId("director-pause").disabled = busy || !directorAction(current, "set_mode", {mode: "off"});

    const group = byId("director-group");
    const scope = current.live ? current.live.terrain_id + ":" + current.live.session_id : "";
    const previous = scope === directorGroupScope ? group.value : "";
    directorGroupScope = scope;
    const groupSupported = current.live?.capabilities.includes("reserve_group");
    const placeholder = !current.groups.length ? "No groups reported" : "Select a group";
    if (group.options.length !== current.groups.length + 1 || group.options[0]?.text !== placeholder
        || current.groups.some((row, index) => group.options[index + 1]?.value !== row.group_id
          || group.options[index + 1]?.text !== row.label)) {
      group.replaceChildren(new Option(placeholder, ""), ...current.groups.map(row => new Option(row.label, row.group_id)));
    }
    group.value = current.groups.some(row => row.group_id === previous) ? previous : "";
    group.disabled = !current.groups.length || busy;
    const selected = current.groups.find(row => row.group_id === group.value);
    const groupDetails = selected ? [selected.role || "No reported role", selected.state,
      selected.role && selected.seconds_remaining !== null ? Math.ceil(selected.seconds_remaining) + "s remaining" : ""].filter(Boolean).join(" · ") : "";
    const groupNote = !groupSupported ? "This game does not report manual reserve support."
      : !directorWriteMode(current.mode) ? "Director reserve and release require Assist or Auto." : "";
    byId("director-group-detail").textContent = [groupDetails, groupNote].filter(Boolean).join(" · ");
    const fields = directorGroupFields(current.live);
    byId("director-ttl").disabled = !selected || Boolean(groupNote) || busy;
    byId("director-reserve").disabled = busy || !directorAction(current, "reserve", fields);
    byId("director-release").disabled = busy || !directorAction(current, "release", fields);
  }

  function renderDirector() {
    const current = currentDirector();
    const context = byId("director-context"), age = reportAge();
    const last = Number.isFinite(age) ? " · SITREP " + Math.floor(age) + "s ago" : "";
    const notes = {
      unavailable: directorLoading ? "Loading Director settings…" : directorError ? "Director data unavailable." : "Waiting for Director settings.",
      "director-stale": "Director data is stale. Refresh to check the current match.",
      offline: "Game telemetry is unavailable.",
      waiting: "Waiting for a game report.",
      stale: "Game telemetry is stale" + last + ".",
      unnegotiated: "No live match has negotiated the Director.",
      "session-mismatch": "The Director and latest game report do not match.",
      uncalibrated: "Live reports are hidden because the game terrain bounds do not match.",
      "terrain-mismatch": "Select " + (maps.get(director?.live?.terrain_id)?.name || director?.live?.terrain_id || "the live terrain") + " to see the live report.",
      live: current.live ? (maps.get(current.live.terrain_id)?.name || current.live.terrain_id) + " · Conflict" + last : "",
    };
    context.textContent = notes[current.state];
    byId("director-live").hidden = !current.live;
    renderDirectorControls(current);
    const formatUse = (used, max) => used === null || max === null ? "Not reported"
      : used + " / " + max;
    const budget = current.live?.budget;
    byId("director-budget-groups").textContent = budget ? formatUse(budget.groups_in_use, budget.group_limit) : "—";
    byId("director-budget-assignments").textContent = budget ? formatUse(budget.assignments_in_use, budget.assignment_limit) : "—";
    byId("director-budget-fps").textContent = budget ? budget.server_fps ?? "Not reported" : "—";
    const sectorNames = new Map(current.sectors.map(row => [row.id, row.label]));
    byId("director-sectors").replaceChildren(...current.sectors.map(row => {
      const card = node("li", "", "director-card");
      card.append(node("strong", row.label), node("p", [
        row.phase || "Phase not reported",
        row.players === null ? "Player count not reported" : row.players + (row.players === 1 ? " player" : " players"),
        row.cooldown_s === null ? "Cooldown not reported" : row.cooldown_s ? row.cooldown_s + "s cooldown" : "No cooldown",
      ].join(" · "), "meta tabular"));
      return card;
    }));
    byId("director-sectors-empty").hidden = Boolean(current.sectors.length);
    const {progress} = directorMapItems(current, content, bounds());
    progress.push(...current.objectives.filter(row => sectorNames.has(row.sector_id)).map(row => ({
      ...row, label: (row.kind === "hold_zone" ? "Director hold" : "Director recovery") + " · " + sectorNames.get(row.sector_id),
    })));
    byId("director-progress-heading").hidden = byId("director-progress").hidden = !progress.length;
    byId("director-progress").replaceChildren(...progress.map(row => {
      const card = node("li", "", "director-card");
      const bar = node("progress");
      bar.max = 100;
      bar.value = row.percent;
      bar.setAttribute("aria-label", row.label + " progress");
      card.append(node("strong", row.label), node("p", row.state[0].toUpperCase() + row.state.slice(1) + " · " + row.percent + "%", "meta tabular"), bar);
      return card;
    }));

    const decisionCard = row => {
      const card = node("li", "", "director-card");
      const outcome = node("p", [directorLogOutcomes[row.state], directorSources[row.source],
        sectorNames.get(row.sector_id)].filter(Boolean).join(" · "), "meta director-outcome");
      outcome.dataset.state = row.state;
      card.append(outcome, node("strong", row.label || "Director decision"));
      if (row.reason) card.append(node("p", row.reason, "meta"));
      return card;
    };
    const proposals = byId("director-proposals");
    const approvalFocus = document.activeElement?.dataset.approveProposal;
    proposals.replaceChildren(...current.proposals.map(proposal => {
      const card = decisionCard(proposal);
      if (current.mode === "assist" && proposal.state === "available") {
        const approve = node("button", "Approve");
        approve.type = "button";
        approve.disabled = Boolean(session?.directorBusy);
        approve.dataset.approveProposal = proposal.id;
        approve.setAttribute("aria-label", "Approve " + (proposal.label || "Director suggestion"));
        const fields = {session_id: current.live.session_id, proposal_id: proposal.id};
        approve.addEventListener("click", () => performDirectorAction("approve", fields));
        card.append(approve);
      }
      return card;
    }));
    if (approvalFocus && sideView === "director") {
      const next = [...proposals.querySelectorAll("button:enabled")].find(button => button.dataset.approveProposal === approvalFocus);
      (next || byId(current.live ? "director-proposals-heading" : "tab-director")).focus({preventScroll: true});
    }
    byId("director-proposals-empty").hidden = Boolean(current.proposals.length);
    byId("director-log").replaceChildren(...current.log.map(row => {
      const card = decisionCard(row);
      const stamp = new Date((row.at ?? NaN) * 1000);
      if (Number.isFinite(stamp.getTime())) {
        const when = node("time", stamp.toLocaleString(), "meta tabular");
        when.dateTime = stamp.toISOString();
        card.prepend(when);
      }
      return card;
    }));
    byId("director-log-empty").hidden = Boolean(current.log.length);
    clearTimeout(directorExpiry);
    if (wantsDirector() && director) {
      const remaining = [age, (performance.now() - directorReceipt) / 1000]
        .filter(value => Number.isFinite(value) && value < STALE_AFTER)
        .map(value => (STALE_AFTER - value) * 1000);
      if (remaining.length) directorExpiry = setTimeout(renderDirector, Math.ceil(Math.min(...remaining)) + 1);
    }
    scheduleDraw();
  }

  function drawDirectorMap() {
    const layer = byId("director-layer");
    layer.replaceChildren();
    if (!byId("show-director").checked || !profile) return;
    const {sectors, progress} = directorMapItems(currentDirector(), content, bounds());
    const mpp = view.metersPerPixel;
    for (const [rows, kind] of [[sectors, "sector"], [progress, "progress"]]) {
      for (const row of rows) {
        const group = svgNode("g", {transform: "translate(" + row.x + " " + row.y + ")", "data-director-marker": kind});
        const title = svgNode("title");
        const caption = kind === "sector" ? row.phase : row.percent + "%";
        title.textContent = [row.label, caption].filter(Boolean).join(" · ");
        group.append(title, svgNode("circle", {r: (kind === "sector" ? 11 : 7) * mpp, class: "director-map-ring " + kind}));
        if (kind === "progress" || byId("show-labels").checked) {
          const text = svgNode("text", {y: (kind === "sector" ? 23 : -12) * mpp,
            class: "director-map-label", "font-size": 11 * mpp});
          text.textContent = kind === "progress" ? caption : [row.label.slice(0, 24), row.phase.slice(0, 16)].filter(Boolean).join(" · ");
          group.append(text);
        }
        layer.append(group);
      }
    }
  }

  async function refreshDirector(force = false) {
    const active = session;
    if (!active?.unlocked || (!force && directorLoading)) return;
    const attempt = ++directorSerial;
    directorLoading = true;
    if (!director) renderDirector();
    let next;
    try {
      next = readDirector(await request(active, directorPath));
    } catch {
      next = null;
    }
    if (active !== session || attempt !== directorSerial) return;
    if (next?.mode !== director?.mode) directorModeChoice = "";
    directorLoading = false;
    directorError = !next;
    director = next;
    directorReceipt = next ? performance.now() : undefined;
    renderDirector();
  }

  async function performDirectorAction(action, fields) {
    const active = session;
    if (sideView !== "director" || !active?.unlocked || active.directorBusy) return;
    const payload = directorAction(currentDirector(), action, fields);
    if (!payload) return;
    active.directorBusy = true;
    renderDirector();
    showStatus("Sending Director request…", false, "director-status");
    try {
      await request(active, directorActionPath, "POST", JSON.stringify(payload));
      if (active !== session) return;
      if (action === "set_mode") directorModeChoice = "";
      showStatus(action === "set_mode" ? "Mode request accepted by middleware."
        : "Request accepted. Check the outcomes for a game receipt.", false, "director-status");
    } catch (error) {
      if (active === session) showStatus(error.message, true, "director-status");
    } finally {
      if (active === session) {
        await refreshDirector(true);
        active.directorBusy = false;
        if (active === session) renderDirector();
      }
    }
  }

  function renderActivity(data, unavailable = false) {
    const entries = activityFrom(data);
    const items = entries.map(entry => {
      const row = node("li");
      const time = new Date(entry.timestamp * 1000);
      const when = Number.isFinite(time.getTime()) ? time.toLocaleTimeString() : "";
      row.append(node("div", [entry.headline, when].filter(Boolean).join(" · "), "meta tag"));
      for (const item of entry.items) {
        row.append(node("p", [item.action, item.detail].filter(Boolean).join(" · ")));
      }
      return row;
    });
    byId("activity").replaceChildren(...items);
    byId("activity-empty").hidden = Boolean(items.length);
    byId("activity-empty").textContent = unavailable ? "Activity feed unavailable." : "No activity reported yet.";
  }

  function showSideView(name) {
    const previous = sideView;
    sideView = name;
    for (const button of sideButtons) {
      const selected = button.dataset.sideView === name;
      button.setAttribute("aria-selected", String(selected));
      button.tabIndex = selected ? 0 : -1;
      byId("view-" + button.dataset.sideView).hidden = !selected;
    }
    if (previous === "author" && name !== "author") hideSecretDrafts();
    if (name !== "intel") placingOrder = false;
    renderAuthor();
    renderMapOrderControls();
    if (name === "author" && session?.unlocked) void refreshContent();
    if (name === "director" && previous !== name && session?.unlocked) {
      renderDirector();
      void refreshDirector();
    }
  }

  const authorFields = {
    kind: "draft-kind", faction: "draft-faction", title: "draft-title", briefing: "draft-briefing",
    x: "draft-x", z: "draft-z", radius_m: "draft-radius", duration_s: "draft-duration", timeout_s: "draft-timeout",
  };
  const inAuthor = () => sideView === "author" && Boolean(profile);
  const privateLayer = () => sideView === "author" && byId("show-secrets").checked;
  const compatible = () => Boolean(profile && content?.live?.calibrated && content.live.terrain_id === profile.id);
  const localDrafts = () => array(content?.drafts).filter(draft => draft.terrain_id === profile?.id
    && (draft.node.kind !== "hidden_discovery" || privateLayer()));
  const selectedDraft = () => localDrafts().find(draft => draft.node_id === authorId);
  const pendingDraft = draft => ["queued", "sent"].includes(draft?.delivery?.state);
  const runningDraft = draft => ["active", "hidden"].includes(draft?.runtime?.state);
  const lockedDraft = draft => Boolean(draft?.stage || pendingDraft(draft) || runningDraft(draft)
    || (!draft?.runtime && draft?.delivery?.state === "applied" && draft.delivery.action === "activate"
      && draft.delivery.session_id === content?.live?.session_id));

  function authorValues() {
    return Object.fromEntries(Object.entries(authorFields).map(([field, id]) => {
      const input = byId(id);
      return [field, input.type === "number" ? input.valueAsNumber : input.value.trim().replace(/\s+/g, " ")];
    }));
  }

  function fillAuthor(values) {
    for (const [field, id] of Object.entries(authorFields)) byId(id).value = values[field] ?? "";
  }

  function resetAuthor() {
    authorId = "";
    authorRevision = 0;
    authorDirty = false;
    authorSerial++;
    fillAuthor({kind: "hold_zone", faction: "US", radius_m: 25, duration_s: 30, timeout_s: 900});
    showStatus("", false, "author-status");
  }

  function hideSecretDrafts() {
    if (byId("show-secrets").checked || byId("draft-kind").value === "hidden_discovery") authorSerial++;
    byId("show-secrets").checked = false;
    byId("secret-kind").disabled = true;
    contentSerial++;  // Discard any in-flight private response.
    if (content) content = {...content, drafts: array(content.drafts).filter(draft => draft.node.kind !== "hidden_discovery")};
    if (byId("draft-kind").value === "hidden_discovery") resetAuthor();
    byId("author-layer").replaceChildren();
    byId("draft-list").replaceChildren();
  }

  function selectDraft(draft) {
    authorId = draft.node_id;
    authorRevision = draft.draft_revision;
    authorDirty = false;
    authorSerial++;
    fillAuthor(draft.node);
    showStatus("", false, "author-status");
    const point = projectMeters(draft.node.x, draft.node.z, bounds());
    if (point) camera = {...point, span: Math.min(camera.span, 2600)};
    renderAuthor();
  }

  function setAuthorPin(point) {
    if (!inAuthor() || byId("author-fields").disabled) return false;
    const world = unprojectMeters(point, bounds());
    if (!world) return false;
    byId("draft-x").value = String(Math.round(world.east * 10) / 10);
    byId("draft-z").value = String(Math.round(world.north * 10) / 10);
    authorDirty = true;
    renderAuthorControls();
    scheduleDraw();
    return true;
  }

  function drawAuthored() {
    const layer = byId("author-layer");
    layer.replaceChildren();
    if (!inAuthor()) return;
    const pinRadius = 4.5 * view.metersPerPixel;
    const append = (definition, tag, editing) => {
      if (definition.kind === "hidden_discovery" && !privateLayer()) return;
      const point = projectMeters(definition.x, definition.z, bounds());
      if (!point || !Number.isFinite(definition.radius_m)) return;
      const types = (definition.kind === "hidden_discovery" ? " secret" : "") + (editing ? " editing" : "");
      const group = svgNode("g", {transform: "translate(" + point.x + " " + point.y + ")"});
      const title = svgNode("title");
      title.textContent = tag;
      group.append(title,
        svgNode("circle", {r: clamp(definition.radius_m, 5, 100), class: "author-zone" + types}),
        svgNode("circle", {r: pinRadius, class: "author-pin" + types}));
      layer.append(group);
    };
    for (const draft of localDrafts()) {
      if (draft.node_id === authorId && authorDirty) continue;
      append(draft.node, draft.node.title + " · " + contentLabel(draft, content?.live), draft.node_id === authorId);
    }
    if (authorDirty || !authorId) append(authorValues(), "Unsaved placement", true);
  }

  function renderAuthorControls() {
    const draft = selectedDraft();
    const busy = Boolean(session?.authorBusy);
    const conflict = Boolean(authorId && (!draft || draft.draft_revision !== authorRevision));
    const canEdit = inAuthor() && !busy && !conflict && !lockedDraft(draft);
    byId("author-fields").disabled = !canEdit;
    byId("new-draft").disabled = !inAuthor() || busy;
    byId("secret-kind").disabled = !privateLayer();
    byId("suggest-draft").disabled = !canEdit || !Number.isFinite(byId("draft-x").valueAsNumber)
      || !Number.isFinite(byId("draft-z").valueAsNumber);
    svg.dataset.place = String(canEdit || (sideView === "intel" && placingOrder));
    const note = byId("author-context");
    note.textContent = !profile ? "Select a terrain to start a draft."
      : conflict ? "This draft changed. Select it again to load the latest revision."
      : authorDirty ? "Unsaved placement. Save the draft before staging or activating it."
      : compatible() ? profile.name + " · live match ready for authored content."
      : profile.name + " · plan the next match. Live activation needs a matching Dynamic World session.";
    const actions = byId("author-actions");
    const actionFocus = document.activeElement?.dataset.authorAction;
    actions.replaceChildren();
    if (!inAuthor() || !draft || conflict || pendingDraft(draft)) return;
    const button = (caption, action, disabled) => {
      const control = node("button", caption);
      control.type = "button";
      control.disabled = Boolean(disabled || busy);
      control.dataset.authorAction = action;
      control.addEventListener("click", () => performDraftAction(draft, action));
      actions.append(control);
      if (!control.disabled && actionFocus === action) control.focus({preventScroll: true});
    };
    if (draft.stage) button("Unstage", "unstage");
    else if (lockedDraft(draft)) button("Cancel live", "cancel", !compatible() || !runningDraft(draft));
    else {
      const used = draft.runtime || (draft.delivery?.session_id === content?.live?.session_id
        && draft.delivery && draft.delivery.state !== "rejected");
      button("Stage for next match", "stage", authorDirty);
      button("Activate live", "activate", authorDirty || !compatible() || used);
      button("Delete draft", "delete");
    }
  }

  function renderAuthor() {
    renderAuthorControls();
    const list = byId("draft-list");
    const drafts = inAuthor() ? localDrafts() : [];
    const focused = document.activeElement?.dataset.draft;
    list.replaceChildren(...drafts.map(draft => {
      const row = node("li");
      const open = node("button", draft.node.title);
      open.type = "button";
      open.dataset.draft = draft.node_id;
      open.setAttribute("aria-pressed", String(draft.node_id === authorId));
      open.addEventListener("click", () => selectDraft(draft));
      const reason = ["rejected", "stale"].includes(draft.delivery?.state) ? label(draft.delivery.reason) : "";
      row.append(open, node("p", [contentLabel(draft, content?.live), reason].filter(Boolean).join(" · "), "meta"));
      return row;
    }));
    if (focused) list.querySelectorAll("button").forEach(button => {
      if (button.dataset.draft === focused) button.focus({preventScroll: true});
    });
    byId("draft-empty").hidden = Boolean(drafts.length);
    scheduleDraw();
  }

  async function refreshContent() {
    const active = session;
    if (!active?.unlocked) return;
    const attempt = ++contentSerial;
    const includeSecrets = privateLayer();
    try {
      const value = await request(active, includeSecrets ? secretsPath : contentPath);
      if (active !== session || attempt !== contentSerial || includeSecrets !== privateLayer()) return;
      content = value;
      if (!terrain.value && maps.has(content.live?.terrain_id)) {
        terrain.value = content.live.terrain_id;
        void loadTerrain();
      }
    } catch (error) {
      if (active !== session || attempt !== contentSerial) return;
      if (content) content = {...content, live: null};
      if (sideView === "author") showStatus(error.message, true, "author-status");
    }
    renderMapContext();
    renderState();
    renderAuthor();
  }

  async function authorRequest(path, payload, done) {
    const active = session;
    if (!active?.unlocked || active.authorBusy || !inAuthor()) return;
    const run = authorSerial, terrainId = profile.id;
    active.authorBusy = true;
    renderAuthorControls();
    const current = () => active === session && inAuthor() && profile.id === terrainId && run === authorSerial;
    try {
      const result = await request(active, path, "POST", JSON.stringify(payload));
      if (current()) done(result);
      if (active === session && path !== suggestPath) await refreshContent();
    } catch (error) {
      if (current()) showStatus(error.message, true, "author-status");
    } finally {
      active.authorBusy = false;
      if (active === session) renderAuthor();
    }
  }

  function performDraftAction(draft, action) {
    const sessionId = ["activate", "cancel"].includes(action) ? content?.live?.session_id : null;
    return authorRequest(actionPath, {terrain_id: draft.terrain_id, node_id: draft.node_id,
      draft_revision: draft.draft_revision, action, session_id: sessionId}, result => {
      if (result.status === "deleted") resetAuthor();
      const status = {queued: "Queued. Waiting for the game to confirm.", staged: "Staged for the next matching session.",
        draft: "Removed from next-match staging.", deleted: "Draft deleted."};
      showStatus(status[result.status], false, "author-status");
    });
  }

  function renderPlanner(health, plan, planUnavailable = false) {
    const planner = byId("planner-state");
    if (!health) planner.textContent = "Middleware status unavailable";
    else if (health.llm_provider === "disabled") planner.textContent = "Model disabled";
    else if (health.circuit_breaker_open) planner.textContent = "Provider temporarily unavailable";
    else if (health.game_master_processing || health.inflight_calls > 0) planner.textContent = "Processing a game decision";
    else if (health.operator_chat_busy) planner.textContent = "Answering an admin question";
    else planner.textContent = snapshot?.state?.player_count === 0 ? "Waiting for players" : "Waiting for the next relevant report";
    byId("planner-inflight").textContent = health?.inflight_calls ?? "—";
    byId("planner-errors").textContent = health?.total_errors ?? "—";
    byId("planner-commands").textContent = health?.total_commands_issued ?? "—";
    const operation = plan?.operation;
    const name = operation?.started ? clean(operation.operation_name) : "";
    byId("plan-operation").textContent = name;
    byId("plan-operation").hidden = !name;
    byId("plan-phase").textContent = label(name ? operation.current_phase : plan?.phase) || "—";
    byId("plan-turn").textContent = plan?.turn ?? "—";
    byId("plan-directive").textContent = planUnavailable ? "Battle plan unavailable."
      : clean(name ? operation.phase_directive : plan?.briefing, 600) || "No battle plan yet.";
    const orders = array(plan?.active_operations).slice(-6).reverse().map(item =>
      [label(item?.type), clean(item?.unit), clean(item?.target)].filter(Boolean).join(" · ")
    ).filter(Boolean);
    byId("plan-orders").replaceChildren(...orders.map(order => node("li", order)));
  }

  function renderChat() {
    const history = byId("chat-history");
    history.replaceChildren(...transcript.map(message => {
      const row = node("li");
      row.dataset.role = message.role;
      row.append(node("p", message.role === "user" ? "You" : "Game Master", "tag meta"),
        node("p", message.text, "wrap-text"));
      if (message.role === "assistant") {
        row.append(node("p", Number.isFinite(message.age)
          ? "Match report was " + Math.round(message.age) + "s old when asked."
          : "No match report was available when asked.", "meta"));
      }
      return row;
    }));
    history.scrollTop = history.scrollHeight;
    byId("chat-send").disabled = Boolean(session?.chatting);
    byId("chat-clear").disabled = Boolean(session?.chatting) || transcript.length === 0;
  }

  async function refreshDebug() {
    const active = session;
    if (!active?.unlocked || !byId("diagnostics").open) return;
    const id = ++debugSerial;
    const viewName = byId("view").value;
    const path = Object.hasOwn(routes, viewName) ? routes[viewName] : routes.game;
    try {
      const data = await request(active, path);
      if (active === session && id === debugSerial && byId("diagnostics").open) byId("detail").textContent = JSON.stringify(data, null, 2);
    } catch (error) {
      if (active === session && id === debugSerial) byId("detail").textContent = error.message;
    }
  }

  async function refresh() {
    const active = session;
    if (!active?.unlocked || active.refreshing) return;
    active.refreshing = true;
    byId("refresh").disabled = true;
    try {
      const [health, game, activity, plan] = await Promise.allSettled([
        request(active, routes.health), request(active, routes.game), request(active, activityPath), request(active, routes.plan),
      ]);
      if (active !== session) return;
      gameUnavailable = game.status !== "fulfilled";
      if (!gameUnavailable) {
        snapshot = game.value;
        receipt = performance.now();
      }
      byId("model").textContent = clean(health.value?.model) || clean(health.value?.llm_provider) || "—";
      renderState();
      renderActivity(activity.value, activity.status !== "fulfilled");
      renderPlanner(health.value, plan.value, plan.status !== "fulfilled");
      void refreshDebug();
      void refreshContent();
      void refreshIntel();
      if (wantsDirector()) void refreshDirector();
      if (health.status !== "fulfilled") showStatus("Unable to refresh middleware health.", true);
      else showStatus("Last poll " + new Date().toLocaleTimeString());
    } finally {
      if (active === session) byId("refresh").disabled = false;
      active.refreshing = false;
    }
  }

  async function queue(batch, button, target, message, onSuccess) {
    const active = session;
    if (!active?.unlocked || button.disabled) return;
    button.disabled = true;
    try {
      const result = await request(active, manualPath, "POST", JSON.stringify(batch));
      if (active !== session) return;
      showStatus(message || "Queued commands: " + result.command_count, false, target);
      onSuccess?.();
      await refresh();
    } catch (error) {
      if (active === session) showStatus(error.message, true, target);
    } finally {
      if (active === session) button.disabled = false;
    }
  }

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
    showStatus("Checking admin key…");
    try {
      const registry = await request(active, gamesPath);
      if (active !== session) return;
      const selected = array(registry.games).find(g => g.id === (requestedGame ?? registry.default_game_id));
      if (!selected?.configured) throw new Error("The requested game is not configured in the fleet.");
      active.gameId = selected.id;
      active.terrainId = selected.terrain?.id;
      active.gameKind = selected.kind;
      const label = clean(selected.name, 120) || selected.id;
      byId("field-target").textContent = label + " · " + selected.id;
      byId("fleet-back").setAttribute("href", "../dashboard?game=" + encodeURIComponent(selected.id));
      await request(active, routes.health);
      if (active !== session) return;
      active.unlocked = true;
      byId("unlock-panel").hidden = true;
      byId("console").hidden = false;
      byId("refresh").focus();
      timer = setInterval(refresh, 10000);
      void loadMaps(active).catch(() => {
        if (active === session) setMapOverlay("Map registry unavailable. Use Refresh to retry.");
      });
      await refresh();
    } catch (error) {
      if (active === session) lock(error.message || "Could not unlock the dashboard. Check the middleware connection.", true);
    }
  });

  byId("broadcast-form").addEventListener("submit", event => {
    event.preventDefault();
    const field = byId("broadcast");
    const value = clean(field.value, 250);
    if (!value) return showStatus("Enter a message to send.", true, "quick-status");
    return queue({commands: [], narrative_broadcast: value}, byId("send-broadcast"), "quick-status",
      "Broadcast queued for the game.", () => { field.value = ""; });
  });
  byId("clock-form").addEventListener("submit", event => {
    event.preventDefault();
    const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(byId("game-clock").value);
    if (!match) return showStatus("Enter a valid in-game time.", true, "quick-status");
    return queue({commands: [], time_override: Number(match[1]) + Number(match[2]) / 60},
      byId("send-clock"), "quick-status", "Time change queued for the game.");
  });
  for (const [i, button] of sideButtons.entries()) {
    button.addEventListener("click", () => showSideView(button.dataset.sideView));
    button.addEventListener("keydown", event => {
      const count = sideButtons.length;
      const next = event.key === "ArrowLeft" ? (i - 1 + count) % count
        : event.key === "ArrowRight" ? (i + 1) % count
        : event.key === "Home" ? 0 : event.key === "End" ? count - 1 : -1;
      if (next < 0) return;
      event.preventDefault();
      const tab = sideButtons[next];
      showSideView(tab.dataset.sideView);
      tab.focus({preventScroll: true});
    });
  }
  byId("show-director").addEventListener("change", event => {
    renderDirector();
    if (event.target.checked) void refreshDirector();
  });
  byId("director-mode").addEventListener("change", event => {
    directorModeChoice = Object.hasOwn(directorModes, event.target.value) ? event.target.value : "";
    renderDirectorControls(currentDirector());
  });
  byId("director-mode-form").addEventListener("submit", event => {
    event.preventDefault();
    void performDirectorAction("set_mode", {mode: byId("director-mode").value});
  });
  byId("director-pause").addEventListener("click", () => performDirectorAction("set_mode", {mode: "off"}));
  byId("director-group").addEventListener("change", () => renderDirectorControls(currentDirector()));
  byId("director-ttl").addEventListener("input", () => renderDirectorControls(currentDirector()));
  byId("director-group-form").addEventListener("submit", event => {
    event.preventDefault();
    void performDirectorAction("reserve", directorGroupFields(currentDirector().live));
  });
  byId("director-release").addEventListener("click", () => performDirectorAction("release", directorGroupFields(currentDirector().live)));
  const rerenderTracks = () => { renderTrackPicker(); scheduleDraw(); };
  byId("track-search").addEventListener("input", () => {
    clusterSubset = undefined;
    rerenderTracks();
  });
  byId("clear-cluster").addEventListener("click", () => { clusterSubset = undefined; rerenderTracks(); });
  for (const button of document.querySelectorAll("[data-track-filter]")) button.addEventListener("click", () => {
    trackFilter = button.dataset.trackFilter;
    clusterSubset = undefined;
    markFilters();
    rerenderTracks();
  });
  for (const button of document.querySelectorAll("[data-feed]")) button.addEventListener("click", () => {
    feedFilter = button.dataset.feed;
    markFilters();
    renderIntelFeed();
  });
  for (const id of ["show-labels", "show-density"]) byId(id).addEventListener("change", scheduleDraw);
  for (const id of ["map-order-kind", "map-order-x", "map-order-z"]) byId(id).addEventListener("input", () => {
    renderMapOrderControls();
    scheduleDraw();
  });
  byId("pick-order-point").addEventListener("click", () => {
    placingOrder = !placingOrder;
    renderMapOrderControls();
    if (placingOrder) svg.focus({preventScroll: true});
  });
  byId("map-orders-form").addEventListener("submit", async event => {
    event.preventDefault();
    const active = session, group = currentGroup(), live = intel?.live;
    if (!active?.unlocked || active.sendingOrder || !liveOrdersAvailable(group)) return;
    const {x, z} = orderCoordinates();
    if (!projectMeters(x, z, bounds())) return;
    const order = byId("map-order-kind").value;
    active.sendingOrder = true;
    renderMapOrderControls();
    try {
      await request(active, mapOrderPath, "POST", JSON.stringify({
        group_id: group.group, session_id: live.session_id, terrain_id: live.terrain_id, order, x, z,
      }));
      if (active !== session) return;
      showStatus("Waypoint queued for the next game report.", false, "map-orders-status");
      await refreshIntel();
    } catch (error) {
      if (active === session) showStatus(error.message, true, "map-orders-status");
    } finally {
      active.sendingOrder = false;
      if (active === session) renderMapOrderControls();
    }
  });
  byId("show-secrets").addEventListener("change", event => {
    if (!event.target.checked) hideSecretDrafts();
    renderAuthor();
    void refreshContent();
  });
  byId("new-draft").addEventListener("click", () => {
    resetAuthor();
    renderAuthor();
  });
  byId("author-form").addEventListener("input", event => {
    if (!authorId && event.target.id === "draft-kind") {
      const secret = event.target.value === "hidden_discovery";
      byId("draft-radius").value = secret ? 10 : 25;
      byId("draft-duration").value = secret ? 6 : 30;
      byId("draft-timeout").value = secret ? 1800 : 900;
    }
    authorDirty = true;
    renderAuthorControls();
    scheduleDraw();
  });
  byId("author-form").addEventListener("submit", event => {
    event.preventDefault();
    if (byId("author-fields").disabled) return;
    const fields = authorValues();
    if (fields.kind === "hidden_discovery" && !privateLayer()) return;
    void authorRequest(draftPath, {terrain_id: profile.id, node_id: authorId || null,
      draft_revision: authorRevision, node: fields}, result => {
      authorId = result.node_id;
      authorRevision = result.draft_revision;
      authorDirty = false;
      fillAuthor(result.node);
      showStatus("Draft saved. You can stage it or activate it in a matching live match.", false, "author-status");
    });
  });
  byId("suggest-draft").addEventListener("click", () => {
    const {kind, faction, x, z} = authorValues();
    if (!Number.isFinite(x) || !Number.isFinite(z) || (kind === "hidden_discovery" && !privateLayer())) return;
    void authorRequest(suggestPath, {terrain_id: profile.id, kind, faction, x, z}, result => {
      fillAuthor(result.node);
      authorDirty = true;
      showStatus("Suggested draft. Review the pin and wording before saving.", false, "author-status");
    });
  });
  byId("chat-form").addEventListener("submit", async event => {
    event.preventDefault();
    const active = session;
    if (!active?.unlocked || active.chatting) return;
    const field = byId("chat-input");
    const question = clean(field.value, 1000);
    if (!question) return showStatus("Enter a question.", true, "chat-status");
    active.chatting = true;
    field.disabled = true;
    renderChat();
    showStatus("Waiting for the Game Master…", false, "chat-status");
    try {
      const messages = transcript.slice(-4).map(item => ({role: item.role, text: item.text.slice(0, 1600)}));
      messages.push({role: "user", text: question});
      const answer = await request(active, chatPath, "POST", JSON.stringify({messages}));
      if (active !== session) return;
      transcript = [...transcript.slice(-22), messages.at(-1),
        {role: "assistant", text: clean(answer.reply, 3000), age: answer.report_age_seconds}];
      field.value = "";
      showStatus("", false, "chat-status");
    } catch (error) {
      if (active === session) showStatus(error.message, true, "chat-status");
    } finally {
      active.chatting = false;
      if (active === session) {
        field.disabled = false;
        renderChat();
      }
    }
  });
  byId("chat-clear").addEventListener("click", () => {
    if (session?.chatting) return;
    transcript = [];
    showStatus("", false, "chat-status");
    renderChat();
  });
  byId("command-form").addEventListener("submit", event => {
    event.preventDefault();
    try {
      const batch = JSON.parse(byId("batch").value);
      if (!batch || !Array.isArray(batch.commands)) throw new Error();
      return queue(batch, byId("queue"), "operator-status");
    } catch {
      showStatus('Enter a JSON object with a "commands" array.', true, "operator-status");
    }
  });
  byId("reset").addEventListener("click", async () => {
    const active = session;
    if (!active?.unlocked || !window.confirm("Reset current session data and the command log?")) return;
    byId("reset").disabled = true;
    try {
      await request(active, "/api/reset", "POST");
      if (active !== session) return;
      showStatus("Session data reset.", false, "operator-status");
      await refresh();
    } catch (error) {
      if (active === session) showStatus(error.message, true, "operator-status");
    } finally {
      if (active === session) byId("reset").disabled = false;
    }
  });

  svg.addEventListener("pointerdown", event => {
    suppressMapClick = false;
    if (!profile || event.button !== 0 || drag || event.target.closest("[data-track]")) return;
    drag = {id: event.pointerId, x: event.clientX, y: event.clientY, moved: false};
    svg.dataset.drag = "true";
    svg.setPointerCapture(event.pointerId);
  });
  svg.addEventListener("pointermove", event => {
    if (!profile) return;
    if (drag?.id === event.pointerId) {
      const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
      if (drag.moved || Math.hypot(dx, dy) > 4) {
        drag.moved = true;
        camera.x -= dx * view.metersPerPixel;
        camera.y -= dy * view.metersPerPixel;
        drag.x = event.clientX;
        drag.y = event.clientY;
        scheduleDraw();
      }
    }
    setMapPosition(unprojectMeters(pointAt(event.clientX, event.clientY), bounds()));
  });
  svg.addEventListener("pointerup", event => {
    if (drag?.id === event.pointerId) suppressMapClick = drag.moved;
  });
  svg.addEventListener("lostpointercapture", event => {
    if (drag?.id === event.pointerId) drag = undefined;
    svg.dataset.drag = "false";
  });
  svg.addEventListener("pointerleave", () => setMapPosition(null));
  svg.addEventListener("wheel", event => {
    if (!profile) return;
    event.preventDefault();
    zoom(event.deltaY < 0 ? .82 : 1.22, event.clientX, event.clientY);
  }, {passive: false});
  svg.addEventListener("click", event => {
    if (suppressMapClick) {
      suppressMapClick = false;
      return;
    }
    const point = pointAt(event.clientX, event.clientY);
    if (setOrderPoint(point) || setAuthorPin(point)) return;
    const marker = event.target.closest("[data-track]");
    if (marker) chooseTrack(marker.dataset.track);
  });
  svg.addEventListener("keydown", event => {
    if (!profile) return;
    const marker = event.target.closest("[data-track]");
    if (marker && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      return chooseTrack(marker.dataset.track);
    }
    const center = {x: camera.x, y: camera.y};
    if (event.key === "Enter" && (setOrderPoint(center) || setAuthorPin(center))) {
      event.preventDefault();
      return;
    }
    if (event.key === "Escape" && placingOrder) {
      placingOrder = false;
      renderMapOrderControls();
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
  byId("terrain").addEventListener("change", loadTerrain);
  byId("focus").addEventListener("click", focusPlayers);
  byId("zoom-in").addEventListener("click", () => zoom(.78));
  byId("zoom-out").addEventListener("click", () => zoom(1.28));
  byId("fit").addEventListener("click", fit);
  for (const input of layerInputs) input.addEventListener("change", () => { renderTrackPicker(); scheduleDraw(); });
  new ResizeObserver(scheduleDraw).observe(svg);
  byId("view").addEventListener("change", refreshDebug);
  byId("diagnostics").addEventListener("toggle", refreshDebug);
  byId("refresh").addEventListener("click", () => {
    if (!maps.size && session?.unlocked) void loadMaps(session).catch(() => {});
    else if (terrain.value && profile?.image_bounds && !imageUrl) void loadTerrain();
    return refresh();
  });
  byId("lock").addEventListener("click", () => {
    lock("Dashboard locked.");
    byId("admin-key").focus();
  });
  window.addEventListener("pagehide", () => lock());
})();
