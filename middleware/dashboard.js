"use strict";
(() => {
  const WORLD = 12800;
  const STALE_AFTER = 75;
  const KINDS = {player: "Player", friendly: "Friendly AI", enemy: "Enemy AI", vehicle: "Vehicle", site: "Site"};
  const VALID_GAME_ID = /^[a-z0-9][a-z0-9_-]{0,39}$/;
  const DIAGNOSTIC_VIEWS = new Set([
    "game", "commands", "tactical", "plan", "campaign", "health", "stats", "metrics",
    "server", "serverMetrics", "rcon", "behavior", "logs", "agents", "replays", "reports",
  ]);
  // The PLACES data is from Bewilderbeest's EnfusionMapMaker, under APL-SA.
  // See everon-map.NOTICE.md for source, license and calibration.
  const PLACES = [
    ["Everon Airport", 4893.46, 11800.709], ["Saint-Philippe", 4500.872, 10776.053],
    ["Meaux", 4517.52, 9467.668], ["Tyrone", 4948.837, 9075.68],
    ["Gravette", 4128.282, 7792.364], ["Montignac", 4775.641, 7086.945],
    ["Entre-Deux", 5760.571, 7061.821], ["Lamentin", 1281.055, 5946.839],
    ["Villeneuve", 2847.008, 6339.848], ["Provins", 5488.17, 6083.411],
    ["Chotain", 7087.74, 6011.904], ["Figari", 5256.366, 5341.263],
    ["Levie", 7456.592, 4737.094], ["Morton", 5137.254, 4009.941],
    ["Durras", 8826.12, 2746.123], ["Saint-Pierre", 9689.432, 1558.166],
  ];
  const array = value => Array.isArray(value) ? value : [];
  const clean = (value, length = 180) => typeof value === "string" ? value.trim().slice(0, length) : "";
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  const label = value => clean(value).replace(/_/g, " ");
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

  function buildTracks(state, worldSize = WORLD) {
    const sources = [
      ["site", "spawn_anchors", "anchor_id"], ["enemy", "enemy_units", "unit_id"],
      ["friendly", "friendly_units", "unit_id"], ["vehicle", "vehicle_states", "vehicle_id"],
      ["player", "players", "player_id"],
    ];
    const tracks = new Map();
    for (const [kind, field, keyField] of sources) {
      for (const [index, row] of array(state?.[field]).entries()) {
        if (!row || typeof row !== "object") continue;
        const point = projectPosition(row.position, worldSize);
        if (!point) continue;
        const reportedId = row[keyField] ?? row.id ?? row.unit_id;
        const identity = Number.isInteger(reportedId) ? String(reportedId) : clean(reportedId, 64);
        const key = kind + ":" + (identity ? "id:" + identity : "row:" + index);
        const name = clean(row.name) || (kind === "player" ? "" : identity) || KINDS[kind] + " " + (index + 1);
        const healthPct = Number.isFinite(row.health_pct) && row.health_pct >= 0 && row.health_pct <= 1 ? row.health_pct : null;
        const health = healthPct !== null ? Math.round(healthPct * 100) + "% health" : "";
        const unitType = label(row.unit_type || row.vehicle_type || row.anchor_type);
        const order = label(row.current_order || row.control_state);
        const details = [
          KINDS[kind], clean(row.faction), unitType, health, order,
          Number.isInteger(row.strength) && row.strength > 0 ? row.strength + " in group" : "",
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
          inVehicle: row.is_in_vehicle === true,
          vehicle: clean(row.vehicle || row.vehicle_type, 64),
          weapon: clean(row.weapon, 64),
          heading: Number.isFinite(row.heading) ? Math.round(row.heading) : null,
          notes: clean(row.notes, 180),
        });
      }
    }
    return [...tracks.values()];
  }

  function filterTracks(tracks, enabledLayers, query = "") {
    const q = clean(query, 80).toLowerCase();
    return array(tracks).filter(track => {
      if (enabledLayers && !enabledLayers.has(track.kind)) return false;
      if (!q) return true;
      const haystack = [track.name, track.id, track.details, track.faction, track.order, track.unitType, KINDS[track.kind]]
        .filter(Boolean).join(" ").toLowerCase();
      return haystack.includes(q);
    });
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

  function terrainConfigFor(game, overrideMode = "auto", fallbackHint = "") {
    if (overrideMode === "everon") {
      return {id: "everon", name: "Everon", size_m: 12800, basemap: "everon", grid_step_m: 1000};
    }
    if (overrideMode === "grid-12800") {
      return {id: "grid", name: "Enfusion Grid", size_m: 12800, basemap: "grid", grid_step_m: 1000};
    }
    if (overrideMode === "grid-4096") {
      return {id: "arland", name: "Arland / 4.1 km Grid", size_m: 4096, basemap: "grid", grid_step_m: 500};
    }
    const t = game?.terrain;
    if (t?.id === "arland" && t.basemap === "arland") {
      return {id: "arland", name: "Arland", size_m: 4096, basemap: "arland", grid_step_m: 500};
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
    if (fallbackHint === "everon") {
      return {id: "everon", name: "Everon", size_m: WORLD, basemap: "everon", grid_step_m: 1000};
    }
    return {id: "", name: "", size_m: WORLD, basemap: "none", grid_step_m: 1000};
  }

  function isAllowedDashboardPath(method, path) {
    if (typeof path !== "string" || !path.startsWith("/")) return false;
    if (method === "GET") {
      if (path === "/api/dashboard/games" || path === "/api/dashboard/fleet" || (path === "/api/dashboard/maps/everon" || path === "/api/dashboard/maps/arland")) {
        return true;
      }
      const snap = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/snapshot$/.exec(path);
      if (snap && VALID_GAME_ID.test(snap[1])) return true;
      const diag = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/data\/([A-Za-z]+)$/.exec(path);
      if (diag && VALID_GAME_ID.test(diag[1]) && DIAGNOSTIC_VIEWS.has(diag[2])) return true;
      return false;
    }
    if (method === "POST") {
      const write = /^\/api\/dashboard\/games\/([a-z0-9][a-z0-9_-]{0,39})\/(manual-command|chat|reset)$/.exec(path);
      return Boolean(write && VALID_GAME_ID.test(write[1]));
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
      WORLD, PLACES, projectPosition, buildTracks, filterTracks, objectivesFrom,
      activityFrom, executionSummaryFrom, terrainConfigFor, isAllowedDashboardPath,
      freshness, formatTime, formatDuration,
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
  const defaultTerrainHint = document.querySelector("main").dataset.terrain === "everon" ? "everon" : "";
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
  let switchSerial = 0, debugSerial = 0, terrainSerial = 0, fleetSerial = 0;
  let gameAbort;
  let games = [], selectedGameId = "", fleetById = new Map();
  let currentSnap = null, receipt = 0, tracks = [], selection = "";
  let activeTerrain = terrainConfigFor(null, "auto", defaultTerrainHint);
  const mapBlobUrls = new Map();
  let mapReady = false, drag;
  let activeSideView = "situation", activeMobileView = "map";
  let transcriptsByGame = new Map();
  let camera = {x: WORLD / 2, y: WORLD / 2, span: WORLD};
  let view = {x: 0, y: 0, width: WORLD, height: WORLD, metersPerPixel: 20};
  let drawFrame;

  const currentGame = () => games.find(g => g.id === selectedGameId) || null;
  const currentTranscript = (id = selectedGameId) => transcriptsByGame.get(id) || [];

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

  function clearMapLayers() {
    byId("basemap").removeAttribute("href");
    byId("grid-canvas").hidden = true;
    byId("grid-layer").replaceChildren();
    byId("place-layer").replaceChildren();
    byId("marker-layer").replaceChildren();
    mapReady = false;
    setMapPosition(null);
  }

  function revokeEveronBlob() {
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
    games = [];
    selectedGameId = "";
    fleetById = new Map();
    currentSnap = null;
    tracks = [];
    selection = "";
    transcriptsByGame = new Map();
    drag = undefined;
    svg.dataset.drag = "false";
    clearMapLayers();
    revokeEveronBlob();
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
    for (const input of layerInputs) input.checked = input.defaultChecked;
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
    const panes = {
      situation: byId("view-situation"),
      operations: byId("view-operations"),
      controls: byId("view-controls"),
      chat: byId("view-chat"),
      fleet: byId("view-fleet"),
    };
    if (isNarrow) {
      mapCol.classList.toggle("mobile-hidden", activeMobileView !== "map");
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
    activeMobileView = name;
    if (name !== "map") activeSideView = name;
    applyViewVisibility();
  }

  function drawGrid(worldSize, step, showLabels) {
    const grid = document.createDocumentFragment();
    const majorStep = step >= 1000 ? step * 2 : step * 2;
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

  async function configureTerrain(forceReload = false) {
    const active = session;
    const game = currentGame();
    const nextTerrain = terrainConfigFor(game, terrainSelect.value, defaultTerrainHint);
    const sameTerrain = !forceReload
      && mapReady
      && activeTerrain.basemap === nextTerrain.basemap
      && activeTerrain.size_m === nextTerrain.size_m
      && activeTerrain.grid_step_m === nextTerrain.grid_step_m
      && activeTerrain.id === nextTerrain.id;
    activeTerrain = nextTerrain;
    const span = activeTerrain.size_m;

    byId("terrain-badge").textContent = activeTerrain.basemap === "everon"
      ? "Everon · satellite"
      : activeTerrain.basemap === "arland" ? "Arland · relief"
      : activeTerrain.basemap === "grid"
        ? (activeTerrain.name || "Enfusion") + " · " + (span / 1000).toFixed(1) + " km grid"
        : "No terrain set";

    byId("everon-credit").hidden = activeTerrain.basemap !== "everon";
    byId("arland-credit").hidden = activeTerrain.basemap !== "arland";
    byId("grid-credit").hidden = ["everon", "arland"].includes(activeTerrain.basemap);
    if (activeTerrain.basemap === "grid") {
      byId("grid-credit").textContent = "Enfusion metric grid · " + span + " m × " + span + " m ("
        + activeTerrain.grid_step_m + " m lines) · No calibrated satellite basemap";
    } else if (activeTerrain.basemap === "none") {
      byId("grid-credit").textContent = "Select a basemap under Filters";
    }

    if (sameTerrain) return;
    const attempt = ++terrainSerial;
    clearMapLayers();
    byId("basemap").setAttribute("width", String(span));
    byId("basemap").setAttribute("height", String(span));
    byId("grid-canvas").setAttribute("width", String(span));
    byId("grid-canvas").setAttribute("height", String(span));
    fit();

    if (!active?.unlocked) return;
    if (activeTerrain.basemap === "none") {
      setMapOverlay("No terrain preset is configured for this server. Open Filters to pick Everon satellite or a metric grid.");
      renderTrackViews();
      return;
    }
    if (activeTerrain.basemap === "grid") {
      byId("grid-canvas").hidden = false;
      mapReady = true;
      setMapOverlay("");
      drawGrid(span, activeTerrain.grid_step_m, true);
      renderTrackViews();
      scheduleDraw();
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
      renderTrackViews();
      scheduleDraw();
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
    const ratio = (svg.clientWidth || 1) / (svg.clientHeight || 1);
    const width = camera.span * Math.max(1, ratio);
    const height = camera.span * Math.max(1, 1 / ratio);
    camera.x = width < span ? clamp(camera.x, width / 2, span - width / 2) : span / 2;
    camera.y = height < span ? clamp(camera.y, height / 2, span - height / 2) : span / 2;
    view = {x: camera.x - width / 2, y: camera.y - height / 2, width, height, metersPerPixel: width / (svg.clientWidth || 1)};
    svg.setAttribute("viewBox", [view.x, view.y, width, height].join(" "));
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
    return filterTracks(tracks, enabledLayers(), byId("track-filter").value);
  }

  function drawMarkers() {
    const pins = document.createDocumentFragment();
    const labels = document.createDocumentFragment();
    if (mapReady) {
      const r = 6.5 * view.metersPerPixel;
      for (const track of visibleTracks()) {
        const pin = svgNode("g", {
          transform: "translate(" + track.x + " " + track.y + ")",
          class: "map-pin " + track.kind,
          role: "button",
          tabindex: "0",
          "aria-label": KINDS[track.kind] + ": " + track.name,
        });
        pin.dataset.track = track.key;
        pin.dataset.selected = String(track.key === selection);
        const title = svgNode("title");
        title.textContent = KINDS[track.kind] + " · " + track.name;
        const halo = svgNode("circle", {r: r * 1.6, class: "halo"});
        let symbol;
        if (track.kind === "enemy" || track.kind === "friendly") {
          const points = track.kind === "enemy" ? [[0, -r], [r, r], [-r, r]] : [[0, -r], [r, 0], [0, r], [-r, 0]];
          symbol = svgNode("polygon", {points: points.map(p => p.join(",")).join(" "), class: "symbol"});
        } else if (track.kind === "vehicle") {
          symbol = svgNode("rect", {x: -r, y: -r, width: 2 * r, height: 2 * r, rx: r * .22, class: "symbol"});
        } else {
          symbol = svgNode("circle", {r, class: "symbol"});
        }
        pin.append(title, halo, symbol);
        pins.append(pin);
      }
      if (activeTerrain.basemap === "everon" && camera.span >= 850) {
        const fontSize = (camera.span > 10000 ? 10 : 12) * view.metersPerPixel;
        const boxes = [];
        for (const [name, east, north] of PLACES) {
          const y = WORLD - north - 13 * view.metersPerPixel;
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
    const oldFocus = document.activeElement?.dataset.track;
    byId("place-layer").replaceChildren(labels);
    byId("marker-layer").replaceChildren(pins);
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
    if (track.inVehicle || track.vehicle) addField("Vehicle", track.vehicle || "Mounted");
    if (track.heading !== null && track.kind === "player") addField("Heading", track.heading + "°", true);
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
    const list = mapReady ? visibleTracks() : filterTracks(tracks, enabledLayers(), byId("track-filter").value);
    byId("track-count").textContent = mapReady ? list.length + " plotted" : tracks.length + " reported";
    byId("roster-count").textContent = list.length + " / " + tracks.length;
    const picker = byId("track-picker");
    picker.replaceChildren(new Option("Choose a track", ""), ...list.map(t => new Option(KINDS[t.kind] + " · " + t.name, t.key)));
    if (selection && !tracks.some(t => t.key === selection)) selection = "";
    picker.value = list.some(t => t.key === selection) ? selection : "";
    picker.disabled = !list.length;
    byId("focus").disabled = !mapReady || !list.some(t => t.kind === "player");

    const roster = byId("track-roster");
    const rows = list.slice(0, 60).map(track => {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "track-row-btn";
      btn.dataset.selected = String(track.key === selection);
      btn.dataset.track = track.key;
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
    const players = visibleTracks().filter(track => track.kind === "player");
    if (!players.length || !mapReady) return;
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
    byId("marker-layer").dataset.stale = String(state === "stale" || state === "offline" || state === "misconfigured");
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
      chatBadge.textContent = "Advisory only";
      return;
    }

    const reach = currentSnap?.reachability;
    const blocked = !game.configured || reach === "unreachable" || reach === "auth_error";
    labelEl.textContent = "Write target: " + game.name + " (" + game.id + ")";
    chatBadge.textContent = "Advisory · " + game.name;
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
      addStat("Server FPS", Number.isFinite(f?.server_fps) ? String(Math.round(f.server_fps)) : "—");
      card.append(dl);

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
    if (prevSelect) selectEl.value = prevSelect;
    fleetCards.replaceChildren(...cards);
    byId("fleet-summary-badge").textContent = games.length + " server" + (games.length === 1 ? "" : "s")
      + " · " + onlineCount + " online" + (hasPlayerCount ? " · " + totalPlayers + " players" : "");
  }

  function renderSelectedGame() {
    const game = currentGame();
    const health = currentSnap?.sections?.health?.ok ? currentSnap.sections.health.data : null;
    const gameSec = currentSnap?.sections?.game?.ok ? currentSnap.sections.game.data : null;
    const state = gameSec?.state || null;
    const activityData = currentSnap?.sections?.activity?.ok ? currentSnap.sections.activity.data : null;
    const plan = currentSnap?.sections?.plan?.ok ? currentSnap.sections.plan.data : null;
    const statsData = currentSnap?.sections?.stats?.ok ? currentSnap.sections.stats.data : null;
    const metricsData = currentSnap?.sections?.metrics?.ok ? currentSnap.sections.metrics.data : null;
    const serverData = currentSnap?.sections?.server?.ok ? currentSnap.sections.server.data : null;

    // Header title & subtitle
    byId("header-title").textContent = game ? game.name : "Tactical dashboard";
    const fieldLink = byId("field-intelligence-link");
    fieldLink.hidden = !game?.configured;
    if (game?.configured) {
      fieldLink.href = "dashboard/field-intelligence?game=" + encodeURIComponent(game.id);
    }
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
    if (Number.isFinite(state?.server_fps)) pSub.push(Math.round(state.server_fps) + " FPS");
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
    tracks = buildTracks(state, activeTerrain.size_m || WORLD);
    renderTrackViews();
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
    const activeSide = state?.side_operations?.active;
    const route = array(state?.side_operations?.routes).find(r => r?.route_id === activeSide?.route_id);
    const opEl = byId("side-operation");
    const journey = activeSide?.kind === "defense"
      ? clean(route?.delivery_name)
      : [clean(route?.pickup_name), clean(route?.delivery_name)].filter(Boolean).join(" → ");
    opEl.textContent = [label(activeSide?.kind), label(activeSide?.status), journey].filter(Boolean).join(" · ");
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
        node("p", msg.role === "user" ? "You" : "Game Master (advisory)", "tag meta"),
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
    } catch {
      // Fleet poll failure is non-fatal; selected server poll reports its own status.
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
      renderSelectedGame();
      void refreshDebug();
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
    selectedGameId = gameId;
    currentSnap = null;
    tracks = [];
    selection = "";
    terrainSelect.value = "auto";
    byId("track-filter").value = "";
    byId("detail").textContent = "Loading raw data…";
    for (const id of ["quick-status", "operator-status", "chat-status"]) showStatus("", false, id);
    renderSwitcherAndFleet();
    renderSelectedGame();
    if (jumpToMap && narrowMedia.matches) showMobileView("map");
    await configureTerrain(false);
    await refreshSelected();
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
      const defaultId = games.find(g => g.id === requested)?.id || discovery?.default_game_id || games[0]?.id || "";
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
      await selectGame(defaultId);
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

  // Advisory Game Master chat (bound per selected game)
  byId("chat-form").addEventListener("submit", async event => {
    event.preventDefault();
    const active = session;
    const targetId = selectedGameId;
    if (!active?.unlocked || !targetId || active.chatting) return;
    const field = byId("chat-input");
    const question = clean(field.value, 1000);
    if (!question) return showStatus("Enter a question.", true, "chat-status");
    active.chatting = true;
    field.disabled = true;
    renderChat();
    showStatus("Waiting for the Game Master (" + (currentGame()?.name || targetId) + ")…", false, "chat-status");
    const path = "/api/dashboard/games/" + encodeURIComponent(targetId) + "/chat";
    try {
      const prior = currentTranscript(targetId);
      const messages = prior.slice(-4).map(item => ({role: item.role, text: item.text.slice(0, 1600)}));
      messages.push({role: "user", text: question});
      const answer = await request(active, path, "POST", JSON.stringify({messages}));
      if (active !== session) return;
      const updated = [...prior.slice(-22), messages.at(-1),
        {role: "assistant", text: clean(answer.reply, 3000), age: answer.report_age_seconds}];
      transcriptsByGame.set(targetId, updated);
      if (targetId === selectedGameId) {
        field.value = "";
        showStatus("", false, "chat-status");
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

  // Map pointer, wheel, keyboard, and track interactions
  svg.addEventListener("pointerdown", event => {
    if (!mapReady || event.button !== 0 || drag || event.target.closest("[data-track]")) return;
    drag = {id: event.pointerId, x: event.clientX, y: event.clientY};
    svg.dataset.drag = "true";
    svg.setPointerCapture(event.pointerId);
  });
  svg.addEventListener("pointermove", event => {
    if (!mapReady) return;
    if (drag?.id === event.pointerId) {
      camera.x -= (event.clientX - drag.x) * view.metersPerPixel;
      camera.y -= (event.clientY - drag.y) * view.metersPerPixel;
      drag.x = event.clientX;
      drag.y = event.clientY;
      scheduleDraw();
    }
    const span = activeTerrain.size_m || WORLD;
    const point = pointAt(event.clientX, event.clientY);
    setMapPosition(point.x >= 0 && point.x <= span && point.y >= 0 && point.y <= span ? point : null);
  });
  svg.addEventListener("lostpointercapture", event => {
    if (drag?.id === event.pointerId) drag = undefined;
    svg.dataset.drag = "false";
  });
  svg.addEventListener("pointerleave", () => setMapPosition(null));
  svg.addEventListener("wheel", event => {
    if (!mapReady) return;
    event.preventDefault();
    zoom(event.deltaY < 0 ? .82 : 1.22, event.clientX, event.clientY);
  }, {passive: false});
  svg.addEventListener("click", event => {
    const marker = event.target.closest("[data-track]");
    if (marker) chooseTrack(marker.dataset.track);
  });
  svg.addEventListener("keydown", event => {
    if (!mapReady) return;
    const marker = event.target.closest("[data-track]");
    if (marker && (event.key === "Enter" || event.key === " ")) {
      event.preventDefault();
      return chooseTrack(marker.dataset.track);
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

  byId("terrain").addEventListener("change", () => {
    void configureTerrain(false).then(() => {
      tracks = buildTracks(currentSnap?.sections?.game?.data?.state, activeTerrain.size_m || WORLD);
      renderTrackViews();
      scheduleDraw();
    });
  });
  byId("track-filter").addEventListener("input", () => { renderTrackViews(); scheduleDraw(); });
  byId("track-picker").addEventListener("change", event => chooseTrack(event.target.value, true, true));
  byId("track-roster").addEventListener("click", event => {
    const btn = event.target.closest("[data-track]");
    if (btn) chooseTrack(btn.dataset.track, true, true);
  });
  byId("inspector-center").addEventListener("click", () => {
    if (selection) chooseTrack(selection, true, true);
  });
  byId("inspector-close").addEventListener("click", () => chooseTrack(""));
  byId("focus").addEventListener("click", focusPlayers);
  byId("zoom-in").addEventListener("click", () => zoom(.78));
  byId("zoom-out").addEventListener("click", () => zoom(1.28));
  byId("fit").addEventListener("click", fit);
  for (const input of layerInputs) input.addEventListener("change", () => { renderTrackViews(); scheduleDraw(); });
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
})();
