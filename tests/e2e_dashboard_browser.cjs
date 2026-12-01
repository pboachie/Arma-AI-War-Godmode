"use strict";
/**
 * Isolated headless browser E2E runner for the universal tactical dashboard.
 *
 * Launches two real isolated middleware fixture processes (Everon hub + Arland peer)
 * plus a real headless Chromium/Edge browser driven via Chrome DevTools Protocol
 * (Node 24 built-in WebSocket; zero third-party browser dependencies).
 *
 * Verifies:
 *  - Unlock, CSP/console cleanliness, Everon satellite + APL-SA attribution
 *  - Legacy bookmark redirect, track inspection and mounted-player trails
 *  - Switching to Arland relief, color/grid modes, and mismatched map gating
 *  - Box/multi-select, context previews, squad dragging, explicit batch confirmation
 *  - Dynamic World authoring and private draft opt-in on the same unlocked page
 *  - Match Director controls and explicit Game Master chat actions scoped to one game
 *  - A touch-only path for area selection and order previews
 *  - Per-game write isolation (Arland weather + broadcast never leak to Everon)
 *  - Fleet overview isolation (live Everon, live Arland, offline peer, misconfigured entry)
 *  - Late-reply race protection when rapidly switching games
 *  - Desktop (1280x800) AND narrow phone (360x740 and 412x915) layouts with zero horizontal overflow
 *  - The Assets and Readiness panes render on screen (client rects, not only the hidden property) and the
 *    nine-button phone navigation keeps its room
 *
 * Focused runs: --assets-only (Assets flow) and --readiness-only (Assets flow, Readiness pane, phone navigation).
 */

const assert = require("node:assert/strict");
const {spawn, spawnSync} = require("node:child_process");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");

const ROOT = path.resolve(__dirname, "..");
const VENV_PY = process.platform === "win32"
  ? path.join(ROOT, ".venv", "Scripts", "python.exe")
  : path.join(ROOT, ".venv", "bin", "python");
const PYTHON = fs.existsSync(VENV_PY) ? VENV_PY : "python";
const fetch = (url, options = {}) => globalThis.fetch(url, {
  ...options, signal: options.signal || AbortSignal.timeout(12000),
});

const HUB_ADMIN = "e2e_hub_admin_key_" + "a".repeat(32);
const HUB_GAME = "e2e_hub_game_key_" + "g".repeat(32);
const PEER_ADMIN = "e2e_peer_admin_key_" + "b".repeat(32);
const PEER_GAME = "e2e_peer_game_key_" + "h".repeat(32);
// The first read of a remote peer through the hub can take several 10 s refresh rounds on a busy machine.
const PEER_WAIT_MS = 45000;
const ARLAND_SCOPE = {
  version: 1, session_id: "arland-e2e", terrain_id: "arland", scenario_id: "conflict",
  bounds: {min_x: 0, min_z: 0, max_x: 4096, max_z: 4096}, revision: 0, nodes: [],
};

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const {port} = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

function findBrowser() {
  const override = process.env.AIWAR_E2E_BROWSER;
  if (override) {
    if (fs.existsSync(override)) return override;
    throw new Error("AIWAR_E2E_BROWSER points to a missing executable");
  }
  const candidates = process.platform === "win32"
    ? [
        "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
        "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
        "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
      ]
    : ["/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome", "/usr/bin/microsoft-edge"];
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error("No Chromium/Edge executable found for isolated browser E2E test");
}

async function waitForHttp(url, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url, {signal: AbortSignal.timeout(1200)});
      if (res.ok) return res;
    } catch {}
    await new Promise(r => setTimeout(r, 120));
  }
  throw new Error("Timed out waiting for " + url);
}

class CDPClient {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.nextId = 1;
    this.pending = new Map();
    this.listeners = new Map();
    this.ready = new Promise((resolve, reject) => {
      this.ws.addEventListener("open", resolve, {once: true});
      this.ws.addEventListener("error", reject, {once: true});
    });
    this.ws.addEventListener("message", event => {
      const msg = JSON.parse(String(event.data));
      if (msg.id && this.pending.has(msg.id)) {
        const {resolve, reject, timer} = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        clearTimeout(timer);
        if (msg.error) reject(new Error(msg.error.message || JSON.stringify(msg.error)));
        else resolve(msg.result);
      } else if (msg.method && this.listeners.has(msg.method)) {
        for (const fn of this.listeners.get(msg.method)) fn(msg.params);
      }
    });
  }
  on(method, fn) {
    if (!this.listeners.has(method)) this.listeners.set(method, []);
    this.listeners.get(method).push(fn);
  }
  send(method, params = {}) {
    const id = this.nextId++;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error("Browser protocol timed out: " + method));
      }, 10000);
      this.pending.set(id, {resolve, reject, timer});
      this.ws.send(JSON.stringify({id, method, params}));
    });
  }
  async eval(expression) {
    const res = await this.send("Runtime.evaluate", {
      expression,
      awaitPromise: true,
      returnByValue: true,
    });
    if (res.exceptionDetails) {
      throw new Error("Page eval exception: " + JSON.stringify(res.exceptionDetails));
    }
    return res.result?.value;
  }
  async waitUntil(expression, label, timeoutMs = 10000) {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      const val = await this.eval(expression);
      if (val) return val;
      await new Promise(r => setTimeout(r, 80));
    }
    throw new Error("Timed out waiting for: " + label);
  }
  close() {
    try { this.ws.close(); } catch {}
  }
}

// Rendered on screen, not only un-hidden: a pane inside a hidden ancestor has no client rects.
function paneRendered(id) {
  return "(() => { const el = document.getElementById(" + JSON.stringify(id) + ");"
    + " if (!el) return false; const box = el.getBoundingClientRect();"
    + " return el.getClientRects().length > 0 && box.width > 0 && box.height > 0; })()";
}

function worldToClient(cdp, x, z) {
  return cdp.eval("(() => {"
    + "const svg = document.getElementById('battle-map');"
    + "const point = new DOMPoint(" + x + ",4096-" + z + ").matrixTransform(svg.getScreenCTM());"
    + "return [point.x, point.y];"
    + "})()");
}

async function mouse(cdp, type, [x, y], {button = "left", modifiers = 0, buttons} = {}) {
  return cdp.send("Input.dispatchMouseEvent", {
    type, x, y, modifiers, button: type === "mouseMoved" ? "none" : button,
    buttons: buttons ?? (type === "mousePressed" ? button === "right" ? 2 : 1 : 0),
    clickCount: type === "mouseMoved" ? 0 : 1,
  });
}

async function dragMap(cdp, from, to, modifiers = 0) {
  await mouse(cdp, "mouseMoved", from, {modifiers});
  await mouse(cdp, "mousePressed", from, {modifiers});
  await mouse(cdp, "mouseMoved", to, {buttons: 1, modifiers});
  await mouse(cdp, "mouseReleased", to, {modifiers});
}

function touch(cdp, type, point) {
  return cdp.send("Input.dispatchTouchEvent", {
    type, touchPoints: point ? [{x: point[0], y: point[1], id: 1}] : [],
  });
}

// Killing the launched executable does not always end a Chromium or Edge process tree on Windows; ask the browser
// itself to close over its own DevTools endpoint first.
async function closeBrowser(port) {
  if (!port) return;
  try {
    const version = await (await fetch(`http://127.0.0.1:${port}/json/version`, {signal: AbortSignal.timeout(3000)})).json();
    const browser = new CDPClient(version.webSocketDebuggerUrl);
    await browser.ready;
    await browser.send("Browser.close").catch(() => {});
    browser.close();
    await new Promise(r => setTimeout(r, 500));
  } catch {}
}

// Windows fallback: stop any browser process still using this run's own profile directory (and nothing else).
function stopProfileProcesses(dir) {
  if (process.platform !== "win32") return;
  const script = "$d = $env:AIWAR_E2E_PROFILE; Get-CimInstance Win32_Process | Where-Object {"
    + " $_.CommandLine -and $_.CommandLine.Contains($d) -and $_.Name -match '^(msedge|chrome|chromium)\\.exe$' }"
    + " | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }";
  try {
    spawnSync("powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", script],
      {env: {...process.env, AIWAR_E2E_PROFILE: dir}, stdio: "ignore", timeout: 30000});
  } catch {}
}

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "arma-e2e-"));
  const procs = [];
  let browserPort = 0;
  const consoleErrors = [], pageErrors = [], refreshResponses = [];
  let fixtureIntelligence;
  const middlewareLogs = new Map();
  let cdp = null;
  let browserProc = null;

  try {
    const hubPort = await freePort();
    const peerPort = await freePort();
    const deadPort = await freePort();
    const cdpPort = await freePort();

    const peerKeyFile = path.join(tmpDir, "arland_admin.key");
    fs.writeFileSync(peerKeyFile, PEER_ADMIN + "\n");

    const gamesFile = path.join(tmpDir, "games.json");
    fs.writeFileSync(gamesFile, JSON.stringify({
      include_local: true,
      games: [
        {
          id: "everon",
          name: "Everon Operations",
          kind: "local",
          default: true,
          scenario: "AI War - Everon",
          terrain: "everon",
          max_players: 24,
        },
        {
          id: "arland",
          name: "Arland Conflict",
          kind: "remote",
          base_url: `http://127.0.0.1:${peerPort}`,
          admin_api_key_file: peerKeyFile,
          scenario: "AI War - Arland",
          terrain: "arland",
          max_players: 16,
        },
        {
          id: "offline-ops",
          name: "Kolguyev Reserve",
          kind: "remote",
          base_url: `http://127.0.0.1:${deadPort}`,
          admin_api_key: PEER_ADMIN,
          terrain: "kolguyev",
        },
        {
          id: "bad-target",
          name: "Blocked Metadata",
          kind: "remote",
          base_url: "http://169.254.169.254",
          admin_api_key: PEER_ADMIN,
        },
      ],
    }));

    const startMiddleware = (name, port, extraEnv) => {
      const stateDir = path.join(tmpDir, name + "-state");
      fs.mkdirSync(stateDir, {recursive: true});
      const child = spawn(PYTHON, ["server.py"], {
        cwd: path.join(ROOT, "middleware"),
        env: {
          ...process.env,
          PORT: String(port),
          GODMODE_STATE_DIR: stateDir,
          GODMODE_RECORD_REPLAYS: "false",
          LLM_PROVIDER: "disabled",
          AGENTS_ENABLED: "false",
          RCON_ENABLED: "false",
          SERVER_CONTROL_ENABLED: "false",
          ...extraEnv,
        },
        stdio: ["ignore", "pipe", "pipe"],
      });
      // Do not leave Windows pipe writers blocked on an undrained fixture log.
      const read = data => middlewareLogs.set(name, ((middlewareLogs.get(name) || "") + data).slice(-2000));
      child.stdout.on("data", read);
      child.stderr.on("data", read);
      procs.push(child);
      return child;
    };

    startMiddleware("peer", peerPort, {
      GODMODE_API_KEY: PEER_ADMIN,
      GODMODE_GAME_API_KEY: PEER_GAME,
    });
    startMiddleware("hub", hubPort, {
      GODMODE_API_KEY: HUB_ADMIN,
      GODMODE_GAME_API_KEY: HUB_GAME,
      GODMODE_GAMES_FILE: gamesFile,
    });

    // Importing the middleware can take half a minute on a busy machine.
    await Promise.all([
      waitForHttp(`http://127.0.0.1:${peerPort}/health`, 90000),
      waitForHttp(`http://127.0.0.1:${hubPort}/health`, 90000),
    ]);
    const hubOrigin = "http://127.0.0.1:" + hubPort;
    const peerOrigin = "http://127.0.0.1:" + peerPort;
    const legacyPath = "/dashboard/field-intelligence?game=arland&ignored=fixture";
    const legacy = await fetch(hubOrigin + legacyPath, {redirect: "manual"});
    assert.ok([301, 302, 307, 308].includes(legacy.status), "Legacy page should redirect");
    assert.equal(new URL(legacy.headers.get("location"), hubOrigin + legacyPath).href, hubOrigin + "/dashboard?game=arland");
    const intel = async (origin, adminKey) => {
      const r = await fetch(origin + "/api/dashboard/intel", {headers: {"X-API-Key": adminKey}});
      assert.equal(r.status, 200);
      return r.json();
    };
    fixtureIntelligence = async () => {
      const peer = await intel(peerOrigin, PEER_ADMIN);
      const path = "/api/dashboard/games/arland/field/intel";
      const scoped = await fetch(hubOrigin + path, {headers: {"X-API-Key": HUB_ADMIN}, signal: AbortSignal.timeout(5000)});
      const game = await fetch(peerOrigin + "/api/game-state", {headers: {"X-API-Key": PEER_ADMIN}});
      const headings = (await game.json()).state?.players.map(row => row.heading ?? null);
      return {peer, scopedStatus: scoped.status, scoped: await scoped.json(), headings};
    };

    // Seed distinct live SITREPs on Everon and Arland
    const seed = async (port, gameKey, body) => {
      const r = await fetch(`http://127.0.0.1:${port}/api/game-master`, {
        method: "POST",
        headers: {"X-API-Key": gameKey, "Content-Type": "application/json"},
        body: JSON.stringify(body),
      });
      assert.equal(r.status, 200, await r.clone().text());
      return r.json();
    };

    await seed(hubPort, HUB_GAME, {
      mission_id: "everon-live",
      mission_name: "Everon Campaign",
      player_count: 3,
      mission_time_seconds: 1240,
      server_fps: 57,
      current_weather: "Clear",
      time_of_day: 10.25,
      objective: "Hold Montignac | Secure Lamentin Harbour",
      commands_executed: 14,
      players: [
        {player_id: 1, name: "Alpha-Actual", position: [4893, 30, 11801], health_pct: 0.92, heading: 85},
        {player_id: 2, name: "No bearing reported", position: [4300, 21, 10800]},
      ],
      friendly_units: [{unit_id: "blu-1", position: [4800, 28, 11600], faction: "US", strength: 4, current_order: "defend"}],
      enemy_units: [{unit_id: "opfor-1", position: [5137, 44, 4010], faction: "USSR", strength: 6, current_order: "attack", is_engaging: true}],
      vehicle_states: [{vehicle_id: "veh-1", position: [5000, 35, 7000], vehicle_type: "btr70", faction: "USSR", health_pct: 0.8}],
      spawn_anchors: [{anchor_id: "site-1", name: "Montignac Depot", position: [4775, 40, 7086], control_state: "US"}],
      recent_events: ["player_connected:1", {type: "location_captured", location: "Montignac", faction: "US"}],
      command_results: [{command_id: "c1", unit_id: "opfor-1", command_type: "attack", status: "succeeded", detail: "Engaging"}],
    });

    const peerReport = {
      mission_id: "arland-live",
      mission_name: "Arland Operations",
      player_count: 2,
      mission_time_seconds: 620,
      server_fps: 60,
      current_weather: "Overcast",
      time_of_day: 16.5,
      objective: "Capture Arleville | Defend Military Training Area",
      commands_executed: 6,
      players: [{player_id: 9, name: "Bravo-Lead", position: [2048, 22, 1800], health_pct: 0.78, heading: 210,
        is_in_vehicle: true, vehicle_label: "M1025", vehicle_seat: "operator",
        position_trail: [[2048, 22, 1800], [2035, 21, 1820]]}],
      friendly_units: [{unit_id: "ar-blu-1", unit_type: "infantry_squad", position: [1950, 19, 1700],
        faction: "US", strength: 3, health_pct: 1, current_order: "patrol"}],
      enemy_units: [{unit_id: "ar-red-1", unit_type: "infantry_squad", position: [2500, 31, 2200],
        faction: "USSR", strength: 5, health_pct: 1, current_order: "overwatch"}],
      recent_events: ["player_connected:9", "contact_spotted:ar-red-1"],
      command_results: [{command_id: "a1", unit_id: "ar-red-1", command_type: "overwatch", status: "succeeded"}],
      dynamic_world: ARLAND_SCOPE,
    };
    await seed(peerPort, PEER_GAME, peerReport);
    assert.deepEqual((await intel(peerOrigin, PEER_ADMIN)).live?.groups, ["ar-blu-1", "ar-red-1"]);
    const privateTitle = "Private fixture cache";
    const secret = await fetch(peerOrigin + "/api/dashboard/content/drafts", {
      method: "POST", headers: {"X-API-Key": PEER_ADMIN, "Content-Type": "application/json"},
      body: JSON.stringify({terrain_id: "arland", node: {
        kind: "hidden_discovery", x: 2506.8, z: 2267.2, faction: "US", title: privateTitle,
        briefing: "Private fixture only", radius_m: 10, duration_s: 6, timeout_s: 900,
      }}),
    });
    assert.equal(secret.status, 200, await secret.text());

    // Launch headless Chromium/Edge with isolated profile
    const browserPath = findBrowser();
    const userDataDir = path.join(tmpDir, "browser-profile");
    fs.mkdirSync(userDataDir, {recursive: true});
    browserPort = cdpPort;
    browserProc = spawn(browserPath, [
      "--headless=new",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      `--remote-debugging-port=${cdpPort}`,
      `--user-data-dir=${userDataDir}`,
      "about:blank",
    ], {stdio: "ignore"});

    const targetsRes = await waitForHttp(`http://127.0.0.1:${cdpPort}/json/list`, 10000);
    const targets = await targetsRes.json();
    const pageTarget = targets.find(t => t.type === "page") || targets[0];
    assert.ok(pageTarget?.webSocketDebuggerUrl, "Expected CDP page target");

    cdp = new CDPClient(pageTarget.webSocketDebuggerUrl);
    await cdp.ready;

    cdp.on("Runtime.consoleAPICalled", p => {
      if (p.type === "error") consoleErrors.push(JSON.stringify(p.args));
    });
    cdp.on("Runtime.exceptionThrown", p => {
      pageErrors.push(p.exceptionDetails?.exception?.description || p.exceptionDetails?.text || "exception");
    });

    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Log.enable");
    await cdp.send("Network.enable");
    cdp.on("Network.responseReceived", ({response}) => {
      const route = new URL(response.url).pathname;
      if (/\/games\/arland\/(snapshot|field\/intel)$/.test(route)) {
        refreshResponses.push([route, response.status]);
      }
    });
    cdp.on("Log.entryAdded", ({entry}) => {
      if (entry.source === "security" && entry.level === "error") consoleErrors.push(entry.text);
    });
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1280, height: 800, deviceScaleFactor: 1, mobile: false,
    });

    await cdp.send("Page.navigate", {url: `http://127.0.0.1:${hubPort}/dashboard`});
    await cdp.waitUntil("document.readyState !== 'loading' && document.getElementById('unlock')?.disabled === false", "initialized unlock screen");

    // Unlock dashboard with hub admin key
    await cdp.eval(`(() => {
      const input = document.getElementById('admin-key');
      input.value = ${JSON.stringify(HUB_ADMIN)};
      document.getElementById('unlock-form').requestSubmit();
    })()`);

    await cdp.waitUntil("document.getElementById('console') && !document.getElementById('console').hidden", "console unlocked");
    await cdp.waitUntil("document.getElementById('kpi-players').textContent.includes('3 / 24')", "Everon KPI loaded");
    await cdp.waitUntil("document.getElementById('basemap').getAttribute('href')?.startsWith('blob:')", "Everon satellite loaded");

    // Check Everon satellite, attribution, markers, inspector, and desktop overflow
    const everonCheck = await cdp.eval(`(() => ({
      title: document.getElementById('header-title').textContent,
      everonCreditHidden: document.getElementById('everon-credit').hidden,
      gridCanvasHidden: document.getElementById('grid-canvas').hidden,
      markerCount: document.querySelectorAll('#marker-layer [data-track]').length,
      overflowX: document.documentElement.scrollWidth > window.innerWidth,
      tabs: [...document.querySelectorAll('#game-tabs [data-game-id]')].map(b => b.dataset.gameId),
    }))()`);
    assert.equal(everonCheck.title, "Everon Operations");
    assert.equal(everonCheck.everonCreditHidden, false);
    assert.equal(everonCheck.gridCanvasHidden, true);
    assert.ok(everonCheck.markerCount >= 4, "Expected Everon tracks plotted");
    assert.equal(everonCheck.overflowX, false, "Desktop should have no horizontal overflow");
    assert.deepEqual(everonCheck.tabs, ["everon", "arland", "offline-ops", "bad-target"]);
    await cdp.waitUntil("document.querySelector('#heading-layer .player-heading')?.getAttribute('transform').endsWith('rotate(85)')", "reported player bearing is displayed");
    assert.equal(await cdp.eval("document.querySelectorAll('#heading-layer .player-heading').length"), 1, "no cone for the player with no reported heading");

    // Click enemy marker on map -> Unit Inspector opens with truthful details
    await cdp.eval(`document.querySelector('#marker-layer [data-track^="enemy:"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))`);
    const inspectorText = await cdp.waitUntil(
      "!document.getElementById('inspector-panel').hidden && document.getElementById('inspector-body').textContent",
      "unit inspector open"
    );
    assert.match(inspectorText, /attack/i);
    assert.match(inspectorText, /6 units/);

    // The same unlocked document switches to Arland's calibrated relief.
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="arland"]').click()`);
    await cdp.waitUntil("document.getElementById('kpi-players').textContent.includes('2 / 16')", "Arland KPI loaded", PEER_WAIT_MS);
    await cdp.waitUntil("document.getElementById('basemap').getAttribute('href')?.startsWith('blob:') && document.querySelectorAll('#marker-layer [data-track]').length === 3", "Arland relief and tracks", PEER_WAIT_MS);
    const arlandCheck = await cdp.eval(`(() => ({
      title: document.getElementById('header-title').textContent,
      color: document.getElementById('basemap').getAttribute('filter'),
      arlandCreditHidden: document.getElementById('arland-credit').hidden,
      gridCanvasHidden: document.getElementById('grid-canvas').hidden,
      everonCreditHidden: document.getElementById('everon-credit').hidden,
      objectives: document.getElementById('objectives').textContent,
      selectedGame: new URL(location.href).searchParams.get('game'),
      unlockHidden: document.getElementById('unlock-panel').hidden,
    }))()`);
    assert.equal(arlandCheck.title, "Arland Conflict");
    assert.equal(arlandCheck.color, "url(#arland-color)");
    assert.equal(arlandCheck.arlandCreditHidden, false);
    assert.equal(arlandCheck.gridCanvasHidden, true);
    assert.equal(arlandCheck.everonCreditHidden, true);
    assert.equal(arlandCheck.selectedGame, "arland");
    assert.equal(arlandCheck.unlockHidden, true);
    assert.match(arlandCheck.objectives, /Capture Arleville/);

    // The selected peer supplies the catalog and is the only one to receive the placement.
    const assetInstance = "arland-browser-catalog-01";
    const assetGamePost = (route, body) => fetch(peerOrigin + route, {
      method: "POST", headers: {"X-API-Key": PEER_GAME, "Content-Type": "application/json"},
      body: JSON.stringify(body),
    });
    const assetReport = await assetGamePost("/api/game-master?pickup_id=" + assetInstance + "&placeables_v1=1", peerReport);
    assert.equal((await assetReport.json()).placeables_v1, true);
    const baseAssetFrame = {instance: assetInstance, map_id: "arland", world: "Worlds/MP/MP_Arland/MP_Arland.ent",
      bounds: [0, 0, 4096, 4096], total: 2};
    const syncAssets = async extra => {
      const response = await assetGamePost("/api/game-master/placeables", {...baseAssetFrame, ...extra});
      assert.equal(response.status, 200);
      return response.json();
    };
    assert.equal((await syncAssets({offset: 0, entries: [
      {name: "Addon Courier Van", kind: "vehicle", source: "Test faction", resource: "{0000000000000001}Prefabs/Test Van.et"},
      {name: "Editor GameMode Fixture", kind: "component", source: "Active GameMode", resource: ""},
    ]})).next_offset, -1);
    await cdp.eval("document.querySelector('[data-side-view=assets]').click()");
    await cdp.waitUntil("document.querySelector('#asset-results').textContent.includes('Addon Courier Van')", "peer catalog loaded in sidebar", PEER_WAIT_MS);
    // Rendered, not only un-hidden: the Assets pane is a sibling of the Author pane, not nested in it.
    assert.equal(await cdp.eval(paneRendered("view-assets")), true, "Assets pane must render on desktop");
    assert.equal(await cdp.eval(paneRendered("view-author")), false, "Author pane is hidden while Assets is open");
    const assetDrop = await cdp.eval("(" + (() => {
      const button = document.querySelector("#asset-results [data-asset-id='0']");
      const svg = document.getElementById("battle-map");
      const bounds = svg.getBoundingClientRect();
      const dataTransfer = new DataTransfer();
      button.dispatchEvent(new DragEvent("dragstart", {bubbles: true, cancelable: true, dataTransfer}));
      const point = {bubbles: true, cancelable: true, dataTransfer, clientX: bounds.left + bounds.width / 2,
        clientY: bounds.top + bounds.height / 2};
      svg.dispatchEvent(new DragEvent("dragover", point));
      svg.dispatchEvent(new DragEvent("drop", point));
      return {east: Number(document.getElementById("asset-east").value),
        north: Number(document.getElementById("asset-north").value),
        disabled: document.getElementById("asset-submit").disabled};
    }).toString() + ")()");
    assert.equal(assetDrop.disabled, false, JSON.stringify(assetDrop));
    assert.ok(assetDrop.east > 0 && assetDrop.east < 4096 && assetDrop.north > 0 && assetDrop.north < 4096);
    assert.deepEqual(await syncAssets({offset: -1}), {next_offset: -1}, "Drop previews, but does not write");
    await cdp.eval("document.getElementById('asset-placement').requestSubmit()");
    await cdp.waitUntil("document.getElementById('asset-status').textContent.includes('queued')", "game-scoped placement queued");
    const claimed = await syncAssets({offset: -1});
    assert.ok(claimed.request_id);
    assert.equal(claimed.asset_id, 0);
    assert.equal(claimed.x, assetDrop.east);
    assert.equal(claimed.z, assetDrop.north);
    await syncAssets({offset: -1, results: [{request_id: claimed.request_id, status: "placed"}]});
    await cdp.waitUntil("document.getElementById('asset-history').textContent.includes('Placed · Addon Courier Van')", "real browser displays engine receipt");
    const hubAssets = await fetch(hubOrigin + "/api/dashboard/placeables/search", {
      method: "POST", headers: {"X-API-Key": HUB_ADMIN, "Content-Type": "application/json"}, body: "{}",
    });
    assert.deepEqual((await hubAssets.json()).placements, [], "peer action never reached the hub's game");
    await cdp.eval("document.querySelector('#asset-results [data-asset-id=\"1\"]').click()");
    assert.equal(await cdp.eval("document.getElementById('asset-placement').hidden"), true);
    // Keep Assets selected through both switches. The old game's private catalog and write controls
    // must clear immediately, and the restored game must reload without reopening the tab.
    const gatedAssets = await cdp.eval(`(() => {
      document.querySelector('#game-tabs [data-game-id="bad-target"]').click();
      return {visible: ${paneRendered("view-assets")}, results: document.getElementById('asset-results').childElementCount,
        hidden: document.getElementById('asset-placement').hidden, disabled: document.getElementById('asset-submit').disabled};
    })()`);
    assert.deepEqual(gatedAssets, {visible: true, results: 0, hidden: true, disabled: true});
    await syncAssets({offset: -1});
    await cdp.eval("document.querySelector('#game-tabs [data-game-id=arland]').click()");
    await cdp.waitUntil("document.querySelector('#asset-results').textContent.includes('Addon Courier Van')",
      "peer catalog reloads without reopening Assets", PEER_WAIT_MS);
    await cdp.eval("document.querySelector('[data-side-view=situation]').click()");

    if (process.argv.includes("--assets-only")) {
      const oldBundle = await cdp.eval(`!globalThis.AIWarDashboardOpening && (() => ({
        desktop: document.querySelector('[data-side-view=opening]').hidden,
        phone: document.querySelector('[data-mobile-view=opening]').hidden,
        layer: document.getElementById('show-opening').closest('label').hidden,
      }))()`);
      if (oldBundle) assert.deepEqual(oldBundle, {desktop: true, phone: true, layer: true});
      await syncAssets({offset: -1});
      await cdp.send("Emulation.setDeviceMetricsOverride", {width: 360, height: 740, deviceScaleFactor: 1, mobile: true});
      await cdp.send("Emulation.setTouchEmulationEnabled", {enabled: true, maxTouchPoints: 1});
      await cdp.eval("document.querySelector('[data-mobile-view=assets]').click()");
      await cdp.waitUntil("!document.getElementById('view-assets').hidden && document.querySelector('#asset-results [data-asset-id=\"0\"]')", "mobile asset library");
      assert.equal(await cdp.eval(paneRendered("view-assets")), true, "Assets pane must render on a phone");
      assert.equal(await cdp.eval("!document.getElementById('map-column').classList.contains('mobile-hidden')"), true,
        "Assets keeps the map on a phone");
      await cdp.eval("document.querySelector('#asset-results [data-asset-id=\"0\"]').click(); document.getElementById('battle-map').scrollIntoView({block:'center'});");
      const tap = await cdp.eval("(() => {const b=document.getElementById('battle-map').getBoundingClientRect(); return [b.left+b.width/2,b.top+b.height/2]})()");
      await touch(cdp, "touchStart", tap);
      await touch(cdp, "touchEnd");
      assert.equal(await cdp.eval("document.getElementById('asset-submit').disabled"), false, "A touch should choose a position");
      assert.equal(await cdp.eval("document.documentElement.scrollWidth > innerWidth"), false, "No horizontal overflow on the asset page");
      assert.deepEqual(await syncAssets({offset: -1}), {next_offset: -1}, "Touch also previews without placing");
      await cdp.eval("document.getElementById('asset-cancel').click()");
      assert.equal(await cdp.eval("document.getElementById('asset-placement').hidden"), true);
      assert.deepEqual(pageErrors, [], "The asset flow must not cause browser exceptions");
      assert.deepEqual(consoleErrors, [], "The asset flow must not cause console errors");
      console.log("PASS: Fleet-scoped asset drag, preview, placement, and game receipt");
      return;
    }

    // Readiness: its own tab and pane, a pill from the game's echo (never from the setting alone), and a map toggle.
    // A peer without a Core runtime reads "Not supported by this Core" (or "not negotiated" once its report is
    // stale); a peer middleware without the Readiness view reads "Not supported by this game's middleware".
    assert.equal(await cdp.eval("typeof globalThis.AIWarDashboardOpening?.mount"), "function", "Readiness module served");
    await cdp.eval("document.querySelector('[data-side-view=opening]').click(); window.scrollTo(0,0);");
    const readinessPill = "document.getElementById('opening-pill')?.textContent || ''";
    await cdp.waitUntil("(" + readinessPill + ") && !/^(Waiting|Loading…|Readiness unavailable)$/.test(" + readinessPill + ")",
      "Readiness pill reports the selected game", 15000);
    const readiness = await cdp.eval(`(() => ({
      rendered: ${paneRendered("view-opening")},
      pill: document.getElementById('opening-pill').textContent,
      context: document.getElementById('opening-context').textContent,
      target: document.getElementById('opening-target').textContent,
      pressed: document.querySelector('[data-side-view=opening]').getAttribute('aria-pressed'),
      otherPanes: ['view-situation', 'view-assets', 'view-author', 'view-director'].filter(id => !document.getElementById(id).hidden),
      toggle: document.getElementById('show-opening').checked,
      overflowX: document.documentElement.scrollWidth > window.innerWidth,
    }))()`);
    assert.equal(readiness.rendered, true, "Readiness pane must render on desktop");
    assert.match(readiness.pill, /^(Not supported by this Core|Set to \w+ · not negotiated|Not supported by this game's middleware)$/,
      JSON.stringify(readiness));
    assert.ok(readiness.context.length > 0, "Readiness explains its state");
    assert.match(readiness.target, /Arland Conflict/);
    assert.equal(readiness.pressed, "true");
    assert.deepEqual(readiness.otherPanes, []);
    assert.equal(readiness.toggle, false, "the Readiness map layer starts off");
    assert.equal(readiness.overflowX, false, "Readiness must not overflow the desktop page");
    await cdp.eval("document.getElementById('show-opening').click()");
    assert.equal(await cdp.eval("document.getElementById('opening-layer').childElementCount"), 0,
      "no runtime, nothing drawn on the Readiness layer");
    await cdp.eval("document.getElementById('show-opening').click()");
    await cdp.eval("document.querySelector('[data-side-view=situation]').click()");
    assert.equal(await cdp.eval(paneRendered("view-opening")), false);

    if (process.argv.includes("--readiness-only")) {
      for (const [w, h] of [[360, 740], [412, 915]]) {
        await cdp.send("Emulation.setDeviceMetricsOverride", {width: w, height: h, screenWidth: w, screenHeight: h,
          deviceScaleFactor: 2, mobile: true});
        await cdp.waitUntil(`window.innerWidth <= ${w}`, `viewport resized to ${w}px`);
        for (const tab of ["opening", "assets", "director", "map"]) {
          const res = await cdp.eval(`(() => {
            document.querySelector('[data-mobile-view="${tab}"]').click();
            const nav = document.getElementById('mobile-nav').getBoundingClientRect();
            const main = parseFloat(getComputedStyle(document.querySelector('main.wrap')).paddingBottom);
            return {overflowX: document.documentElement.scrollWidth > window.innerWidth, navHeight: nav.height, main,
              buttons: [...document.querySelectorAll('#mobile-nav button')].filter(b => !b.hidden).map(b => b.getBoundingClientRect().height)};
          })()`);
          assert.equal(res.overflowX, false, `${tab} view overflowed at ${w}px`);
          assert.ok(res.main >= res.navHeight, `page keeps room for the ${res.navHeight}px phone navigation (${res.main}px)`);
          assert.ok(res.buttons.length === 9 && res.buttons.every(height => height >= 44), JSON.stringify(res.buttons));
          if (tab !== "map") assert.equal(await cdp.eval(paneRendered("view-" + tab)), true, `${tab} renders at ${w}px`);
        }
      }
      assert.deepEqual(pageErrors, [], "The Readiness flow must not cause browser exceptions");
      assert.deepEqual(consoleErrors, [], "The Readiness flow must not cause console errors");
      console.log("PASS: Readiness pane, Assets pane and nine-button phone navigation render without overflow");
      return;
    }

    await cdp.waitUntil("document.getElementById('place-layer').textContent.includes('Signal Hill')", "Arland registry landmarks");
    await cdp.eval("document.getElementById('map-appearance').value = 'muted'; document.getElementById('map-appearance').dispatchEvent(new Event('change'))");
    assert.equal(await cdp.eval("document.getElementById('basemap').hasAttribute('filter')"), false);

    const setTerrain = mode => cdp.eval("(() => { const el = document.getElementById('terrain');"
      + "el.value = " + JSON.stringify(mode) + "; el.dispatchEvent(new Event('change')); })()");
    await setTerrain("everon");
    await cdp.waitUntil("!document.getElementById('map-match-warning').hidden", "mismatched terrain warning");
    await cdp.eval("document.getElementById('tm-destination').click()");
    assert.equal(await cdp.eval("document.getElementById('tm-confirm').disabled"), true);
    await cdp.eval("document.getElementById('tm-cancel').click()");
    assert.equal(await cdp.eval("document.querySelectorAll('#marker-layer [data-track]').length"), 0);
    await setTerrain("grid-4096");
    await cdp.waitUntil("!document.getElementById('grid-canvas').hidden && document.querySelectorAll('#marker-layer [data-track]').length === 3", "correctly sized Arland grid");
    assert.match(await cdp.eval("document.getElementById('grid-credit').textContent"), /4096 m/);
    await setTerrain("auto");
    await cdp.waitUntil("document.getElementById('basemap').getAttribute('href')?.startsWith('blob:') && document.querySelectorAll('#marker-layer [data-track]').length === 3", "Arland relief restored");

    await cdp.eval(`document.querySelector('#marker-layer [data-track^="player:"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))`);
    const mounted = await cdp.eval("document.getElementById('inspector-body').textContent");
    assert.match(mounted, /Mounted.*M1025.*At controls/);
    await cdp.waitUntil("Boolean(document.querySelector('#trail-layer polyline'))", "reported player trail");
    assert.match(await cdp.eval("document.querySelector('.player-heading').getAttribute('transform')"), /rotate\(210\)$/);
    await cdp.eval("document.getElementById('show-heading').click()");
    await cdp.waitUntil("!document.querySelector('.player-heading')", "player heading layer can be hidden");
    await cdp.eval("document.getElementById('show-heading').click()");
    await cdp.waitUntil("Boolean(document.querySelector('.player-heading'))", "player heading layer can be restored");
    await cdp.eval(`document.querySelector('#marker-layer [data-track^="enemy:"]').dispatchEvent(new MouseEvent('click', {bubbles: true, ctrlKey: true}))`);
    await cdp.waitUntil("document.querySelectorAll('#marker-layer [data-selected=true]').length === 2", "Ctrl-click adds a track");
    await cdp.eval("document.getElementById('tm-clear').click(); window.scrollTo(0,0);");

    const selectArlandTracks = async () => {
      await dragMap(cdp, await worldToClient(cdp, 1820, 2360), await worldToClient(cdp, 2610, 1580), 8); // Shift
      await cdp.waitUntil("document.querySelectorAll('#marker-layer [data-selected=true]').length === 3", "box selects both groups and the player");
      await cdp.waitUntil("document.getElementById('tm-summary').textContent.includes('2 commandable')", "two eligible game groups");
    };
    await selectArlandTracks();
    const target = await worldToClient(cdp, 2690, 1600);
    await mouse(cdp, "mousePressed", target, {button: "right"});
    await mouse(cdp, "mouseReleased", target, {button: "right"});
    await cdp.waitUntil("!document.getElementById('tm-menu').hidden", "right-click menu");
    await cdp.eval("Array.from(document.querySelectorAll('#tm-menu button')).find(b => b.textContent.startsWith('Preview Patrol')).click()");
    assert.match(await cdp.eval("document.getElementById('tm-review').textContent"), /Patrol.*Arland Conflict.*2 eligible groups/i);
    assert.equal((await intel(peerOrigin, PEER_ADMIN)).orders.length, 0, "Preview must not make an order");
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="everon"]').click()`);
    await cdp.waitUntil("document.getElementById('kpi-players').textContent.includes('3 / 24')", "switched away with preview open");
    assert.equal(await cdp.eval("document.getElementById('tm-order').hidden"), true);
    assert.equal((await intel(peerOrigin, PEER_ADMIN)).orders.length, 0, "Switching games must discard an unconfirmed order");
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="arland"]').click(); window.scrollTo(0,0);`);
    await cdp.waitUntil("document.querySelectorAll('#marker-layer [data-track]').length === 3", "returned to Arland");
    await selectArlandTracks();

    await dragMap(cdp, await worldToClient(cdp, 1950, 1700), await worldToClient(cdp, 2680, 1510));
    await cdp.waitUntil("!document.getElementById('tm-order').hidden && !document.getElementById('tm-confirm').disabled", "drag creates a ready Move preview");
    assert.match(await cdp.eval("document.getElementById('tm-review').textContent"), /Move.*Arland Conflict.*2 eligible groups/i);
    assert.equal((await intel(peerOrigin, PEER_ADMIN)).orders.length, 0, "Dragging must not send orders");
    await cdp.eval("document.getElementById('tm-confirm').click()");
    await cdp.waitUntil("document.getElementById('tm-status').textContent.includes('accepted 2 orders')", "explicit batch confirmation received");
    const queued = (await intel(peerOrigin, PEER_ADMIN)).orders;
    assert.deepEqual(queued.map(o => o.group_id).sort(), ["ar-blu-1", "ar-red-1"]);
    assert.ok(queued.every(o => o.state === "queued" && o.order === "move"
      && Math.abs(o.x - 2680) < 5 && Math.abs(o.z - 1510) < 5));
    assert.deepEqual((await intel(hubOrigin, HUB_ADMIN)).orders, [], "Arland batch must not hit Everon");
    const dispatched = await seed(peerPort, PEER_GAME, {
      ...peerReport, players: [{...peerReport.players[0], heading: -90}],
    });
    assert.deepEqual(dispatched.commands.map(command => command.unit_id).sort(), ["ar-blu-1", "ar-red-1"]);
    assert.ok((await intel(peerOrigin, PEER_ADMIN)).orders.every(row => row.state === "dispatched"));
    await cdp.waitUntil("(() => {const b = document.getElementById('refresh'); if (b.disabled) return false; b.click(); return true;})()", "refresh submitted after the game report");
    try {
      await cdp.waitUntil("document.getElementById('tm-receipts').textContent.includes('Sent to game')", "game dispatch receipt (not arrival)", 15000);
    } catch (error) {
      const scoped = await fetch(hubOrigin + "/api/dashboard/games/arland/field/intel", {headers: {"X-API-Key": HUB_ADMIN}});
      const dashboard = await cdp.eval("Object.fromEntries(['status', 'freshness-text', 'tm-status', 'tm-summary', 'tm-receipts'].map(id => [id, document.getElementById(id).textContent]))");
      throw new Error(error.message + " " + JSON.stringify({
        dashboard, consoleErrors, pageErrors, refreshResponses, scopedStatus: scoped.status, intel: await scoped.json(),
      }), {cause: error});
    }
    await cdp.waitUntil("document.querySelector('.player-heading')?.getAttribute('transform').endsWith('rotate(270)')", "next game report rotates the cone toward west", 15000);

    // Authoring reuses the unlocked fleet session and the same calibrated map.
    await cdp.eval(`document.querySelector('[data-side-view="author"]').click(); window.scrollTo(0,0);`);
    await cdp.waitUntil("!document.getElementById('author-fields').disabled", "Author is ready on the current game");
    assert.match(await cdp.eval("document.getElementById('author-write-game').textContent"), /Arland Conflict/);
    assert.doesNotMatch(await cdp.eval("document.getElementById('draft-list').textContent"), /Private fixture cache/);
    const pin = await worldToClient(cdp, 2680, 2300);
    await mouse(cdp, "mousePressed", pin);
    await mouse(cdp, "mouseReleased", pin);
    const east = await cdp.eval("document.getElementById('draft-x').valueAsNumber");
    assert.ok(Math.abs(east - 2680) < 5, "Map click must place the author draft in world meters");
    await cdp.eval(`(() => {
      const title = document.getElementById('draft-title');
      title.value = 'Universal dashboard hold';
      title.dispatchEvent(new Event('input', {bubbles: true}));
      const form = document.getElementById('author-form');
      if (!form.checkValidity()) {
        throw new Error('Author fixture form is invalid: ' + Array.from(form.querySelectorAll(':invalid')).map(el => el.id).join(', '));
      }
      form.requestSubmit();
    })()`);
    await cdp.waitUntil("document.getElementById('draft-list').textContent.includes('Universal dashboard hold')", "Author saves on Arland");
    const contents = async (origin, key) => (await fetch(origin + "/api/dashboard/content", {headers: {"X-API-Key": key}})).json();
    assert.equal((await contents(peerOrigin, PEER_ADMIN)).drafts[0].node.title, "Universal dashboard hold");
    assert.equal((await contents(hubOrigin, HUB_ADMIN)).drafts.length, 0, "Author draft must not hit Everon");
    await cdp.eval("document.getElementById('show-secrets').click()");
    await cdp.waitUntil("document.getElementById('draft-list').textContent.includes('Private fixture cache')", "explicit private opt-in");
    await cdp.eval(`document.querySelector('[data-side-view="situation"]').click()`);
    assert.equal(await cdp.eval("document.getElementById('show-secrets').checked"), false);
    assert.doesNotMatch(await cdp.eval("document.getElementById('console').textContent"), /Private fixture cache/);
    assert.equal(await cdp.eval("document.getElementById('author-layer').childElementCount"), 0);

    // Issue weather + broadcast writes on Arland and verify isolation on backends
    await cdp.eval(`document.querySelector('[data-side-view="controls"]').click()`);
    const targetBanner = await cdp.eval(`document.getElementById('write-target-label').textContent`);
    assert.match(targetBanner, /Arland Conflict \(arland\)/);

    await cdp.eval(`(() => {
      document.getElementById('broadcast').value = 'Arland E2E Broadcast';
      document.getElementById('broadcast-form').requestSubmit();
    })()`);
    await cdp.waitUntil("document.getElementById('quick-status').textContent.includes('Arland Conflict')", "Arland broadcast confirmed");

    await cdp.eval(`(() => {
      document.getElementById('game-weather').value = 'Storm';
      document.getElementById('weather-form').requestSubmit();
    })()`);
    await cdp.waitUntil("document.getElementById('quick-status').textContent.includes('Storm')", "Arland weather confirmed");

    const hubPending = await (await fetch(`http://127.0.0.1:${hubPort}/api/pending-commands`, {headers: {"X-API-Key": HUB_GAME}})).json();
    const peerPending = await (await fetch(`http://127.0.0.1:${peerPort}/api/pending-commands`, {headers: {"X-API-Key": PEER_GAME}})).json();
    assert.equal(hubPending.narrative_broadcast, "");
    assert.equal(hubPending.weather_command, "");
    assert.equal(peerPending.narrative_broadcast, "Arland E2E Broadcast");
    assert.equal(peerPending.weather_command, "Storm");

    await cdp.eval(`document.querySelector('[data-side-view="director"]').click()`);
    await cdp.waitUntil("document.getElementById('director-current-mode').textContent.includes('Off')", "Director stays on the unified page");
    await cdp.eval(`(() => {
      const select = document.getElementById('director-mode');
      select.value = 'observe';
      select.dispatchEvent(new Event('change'));
      document.getElementById('director-mode-form').requestSubmit();
    })()`);
    await cdp.waitUntil("document.getElementById('director-current-mode').textContent.includes('Observe')", "selected Arland Director accepts its mode");
    const directorState = async (origin, key) => (await fetch(origin + "/api/dashboard/director", {
      headers: {"X-API-Key": key},
    })).json();
    assert.equal((await directorState(peerOrigin, PEER_ADMIN)).mode, "observe");
    assert.equal((await directorState(hubOrigin, HUB_ADMIN)).mode, "off");

    await cdp.eval(`document.querySelector('[data-side-view="chat"]').click()`);
    await cdp.waitUntil("!document.getElementById('chat-run').disabled", "chat can act on the current fresh match");
    await cdp.eval("document.getElementById('chat-input').value = 'Start the caos'; document.getElementById('chat-run').click()");
    await cdp.waitUntil("document.getElementById('chat-history').textContent.includes('Queued a live US hold')", "chat queues a real Dynamic World action");
    const chaosDraft = (await contents(peerOrigin, PEER_ADMIN)).drafts.find(row => row.node.title.startsWith("Chaos"));
    assert.equal(chaosDraft.delivery.state, "queued");
    assert.equal((await contents(hubOrigin, HUB_ADMIN)).drafts.length, 0);
    const chaosDispatch = await seed(peerPort, PEER_GAME, {...peerReport, native_ai_tracks: [
      {track_id: "native_ai_4", side: "enemy", faction: "USSR", position: [3150, 24, 2810]},
    ]});
    assert.equal(chaosDispatch.dynamic_world_sync.node_id, chaosDraft.node_id);
    await cdp.waitUntil("(() => {const b = document.getElementById('refresh'); if (b.disabled) return false; b.click(); return true;})()", "refresh after the native observation");
    await cdp.waitUntil("Boolean(document.querySelector('#marker-layer .map-pin.native'))", "native observation plots on the matching game", 15000);

    // Verify AI Ops shows execution evidence truthfully
    await cdp.eval(`document.querySelector('[data-side-view="operations"]').click()`);
    const opsCheck = await cdp.eval(`(() => ({
      executed: document.getElementById('planner-executed').textContent,
      evidence: document.getElementById('evidence-list').textContent,
    }))()`);
    assert.equal(opsCheck.executed, "6");
    assert.match(opsCheck.evidence, /overwatch/i);

    // Verify Fleet overview isolates all 4 statuses truthfully
    await cdp.eval(`document.querySelector('[data-side-view="fleet"]').click()`);
    await cdp.waitUntil("document.querySelectorAll('#fleet-cards .fleet-card').length === 4", "4 fleet cards rendered");
    const fleetText = await cdp.eval(`document.getElementById('fleet-cards').textContent`);
    assert.match(fleetText, /Everon Operations/);
    assert.match(fleetText, /Arland Conflict/);
    assert.match(fleetText, /Kolguyev Reserve/);
    assert.match(fleetText, /OFFLINE/);
    assert.match(fleetText, /MISCONFIGURED/);

    // Outage target disables write controls
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="offline-ops"]').click()`);
    await cdp.waitUntil("!document.getElementById('game-error-banner').hidden", "outage banner visible", 15000);
    const outageBlocked = await cdp.eval(`(() => ({
      blocked: document.getElementById('write-target-banner').dataset.blocked,
      broadcastDisabled: document.getElementById('send-broadcast').disabled,
    }))()`);
    assert.equal(outageBlocked.blocked, "true");
    assert.equal(outageBlocked.broadcastDisabled, true);

    // Late reply isolation test: delay Everon snapshot in browser fetch, switch to Arland mid-flight!
    await cdp.eval(`(() => {
      const origFetch = window.fetch.bind(window);
      window.__e2eOrigFetch = origFetch;
      window.__e2eReleaseEveron = null;
      window.fetch = (url, opts) => {
        if (String(url).includes('/games/everon/snapshot')) {
          return new Promise((resolve, reject) => {
            // Keep the response late without leaving an aborted browser task unhandled.
            const p = origFetch(url, {...opts, signal: undefined});
            p.catch(() => {});
            window.__e2eReleaseEveron = () => p.then(resolve, reject);
          });
        }
        return origFetch(url, opts);
      };
    })()`);
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="everon"]').click()`);
    await cdp.waitUntil("typeof window.__e2eReleaseEveron === 'function'", "Everon snapshot intercepted");
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="arland"]').click()`);
    await cdp.waitUntil("document.getElementById('kpi-players').textContent.includes('2 / 16')", "Switched back to Arland");
    // Now release the delayed Everon snapshot and ensure Arland UI stays untouched!
    await cdp.eval(`(() => {
      window.__e2eReleaseEveron();
      window.fetch = window.__e2eOrigFetch;
    })()`);
    await new Promise(r => setTimeout(r, 350));
    const afterLate = await cdp.eval(`(() => ({
      title: document.getElementById('header-title').textContent,
      players: document.getElementById('kpi-players').textContent,
      objectives: document.getElementById('objectives').textContent,
    }))()`);
    assert.equal(afterLate.title, "Arland Conflict");
    assert.match(afterLate.players, /2 \/ 16/);
    assert.match(afterLate.objectives, /Capture Arleville/);

    // Narrow phone layouts: 360x740 and 412x915 — zero horizontal overflow on EVERY mobile mode!
    for (const [w, h] of [[360, 740], [412, 915]]) {
      await cdp.send("Emulation.setDeviceMetricsOverride", {
        width: w, height: h, screenWidth: w, screenHeight: h, deviceScaleFactor: 2, mobile: true,
      });
      await cdp.waitUntil(`window.innerWidth <= ${w}`, `viewport resized to ${w}px`);
      await new Promise(r => setTimeout(r, 120));

      // Verify filters collapse on narrow screens so map owns first viewport
      const mapMode = await cdp.eval(`(() => {
        document.querySelector('[data-mobile-view="map"]').click();
        const filtersHidden = document.getElementById('map-filters').hidden;
        const mapRect = document.querySelector('.map-window').getBoundingClientRect();
        const navBtn = document.querySelector('[data-mobile-view="map"]').getBoundingClientRect();
        return {
          innerWidth: window.innerWidth,
          filtersHidden,
          mapTop: mapRect.top,
          mapHeight: mapRect.height,
          navBtnHeight: navBtn.height,
          overflowX: document.documentElement.scrollWidth > window.innerWidth,
        };
      })()`);
      assert.equal(mapMode.innerWidth, w, `Expected innerWidth ${w}, got ${mapMode.innerWidth}`);
      assert.equal(mapMode.filtersHidden, true, `Filters should collapse on ${w}px phone`);
      assert.ok(mapMode.mapTop < h * 0.55, `Map should start in upper viewport on ${w}x${h} (top=${mapMode.mapTop})`);
      assert.ok(mapMode.navBtnHeight >= 44, `Mobile nav targets must be touch-safe >=44px (got ${mapMode.navBtnHeight})`);
      assert.equal(mapMode.overflowX, false, `Map view overflowed horizontally at ${w}px`);

      if (w === 360) {
        await cdp.send("Emulation.setTouchEmulationEnabled", {enabled: true, maxTouchPoints: 1});
        await cdp.eval("document.getElementById('tm-clear').click(); document.getElementById('tm-area').click()");
        await touch(cdp, "touchStart", await worldToClient(cdp, 1820, 2360));
        await touch(cdp, "touchMove", await worldToClient(cdp, 2610, 1580));
        await touch(cdp, "touchEnd");
        await cdp.waitUntil("document.querySelectorAll('#marker-layer [data-selected=true]').length === 3", "phone selects an area by touch");
        await cdp.eval("document.getElementById('tm-destination').click()");
        await touch(cdp, "touchStart", await worldToClient(cdp, 2680, 1510));
        await touch(cdp, "touchEnd");
        await cdp.waitUntil("!document.getElementById('tm-confirm').disabled", "phone stages a destination by touch");
        await cdp.eval("document.getElementById('tm-cancel').click()");
        assert.equal((await intel(peerOrigin, PEER_ADMIN)).orders.length, 2, "Canceling the phone preview must not send new orders");
        await cdp.send("Emulation.setTouchEmulationEnabled", {enabled: false});
      }

      // Verify switching server via mobile <select> works cleanly
      await cdp.eval(`(() => {
        const sel = document.getElementById('game-select');
        sel.value = 'everon';
        sel.dispatchEvent(new Event('change', {bubbles: true}));
      })()`);
      await cdp.waitUntil("document.getElementById('header-title').textContent === 'Everon Operations'", `mobile switch to Everon at ${w}px`);

      for (const tab of ["fleet", "situation", "operations", "author", "assets", "director", "opening", "controls"]) {
        const res = await cdp.eval(`(() => {
          document.querySelector('[data-mobile-view="${tab}"]').click();
          return {
            tab: "${tab}",
            overflowX: document.documentElement.scrollWidth > window.innerWidth,
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
            chatVisible: !document.getElementById('view-chat').hidden,
            authorVisible: !document.getElementById('view-author').hidden,
            mapVisible: !document.getElementById('map-column').classList.contains('mobile-hidden'),
          };
        })()`);
        assert.equal(res.overflowX, false, `${tab} view overflowed at ${w}px (${res.scrollWidth} > ${res.innerWidth})`);
        assert.equal(await cdp.eval(paneRendered("view-" + tab)), true, `${tab} pane renders at ${w}px`);
        if (tab === "controls") {
          assert.equal(res.chatVisible, true, "Game Master chat should be accessible in mobile Controls view");
        }
        if (tab === "author") {
          assert.equal(res.authorVisible && res.mapVisible, true, "Author must retain the map on a phone");
        }
      }
    }

    assert.deepEqual(consoleErrors, [], "Expected zero console errors: " + consoleErrors.join("; "));
    assert.deepEqual(pageErrors, [], "Expected zero uncaught page errors: " + pageErrors.join("; "));
    console.log("PASS: Isolated headless browser E2E checks passed across desktop (1280x800) and phones (360x740, 412x915).");
  } catch (error) {
    if (cdp) {
      const status = await cdp.eval("Object.fromEntries(['status', 'freshness-text', 'author-status', 'author-context', 'director-status', 'chat-status', 'tm-status', 'tm-summary'].map(id => [id, document.getElementById(id)?.textContent]))").catch(() => null);
      const bearing = await cdp.eval("({enabled: document.getElementById('show-heading')?.checked, cones: Array.from(document.querySelectorAll('.player-heading'), p => p.getAttribute('transform'))})").catch(() => null);
      const intel = await fixtureIntelligence?.().catch(error => error.message);
      if (status) console.error("Fixture dashboard status:", JSON.stringify({status, bearing, pageErrors, consoleErrors, refreshResponses, intel}));
    }
    for (const [name, log] of middlewareLogs) console.error("Fixture middleware log from " + name + "\n" + log.trim());
    throw error;
  } finally {
    if (cdp) cdp.close();
    await closeBrowser(browserProc ? browserPort : 0);
    if (browserProc) try { browserProc.kill(); } catch {}
    if (browserProc) stopProfileProcesses(path.join(tmpDir, "browser-profile"));
    for (const p of procs) try { p.kill(); } catch {}
    await new Promise(r => setTimeout(r, 250));
    // A browser profile can stay locked while the process tree exits: retry for at most 30 s.
    for (let attempt = 0; attempt < 60; attempt++) {
      try {
        fs.rmSync(tmpDir, {recursive: true, force: true});
        break;
      } catch {
        await new Promise(r => setTimeout(r, 500));
      }
    }
  }
}

main().catch(err => {
  console.error("FAIL:", err);
  process.exit(1);
});
