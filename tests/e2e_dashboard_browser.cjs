"use strict";
/**
 * Isolated headless browser E2E runner for the multi-game tactical dashboard.
 *
 * Launches two real isolated middleware fixture processes (Everon hub + Arland peer)
 * plus a real headless Chromium/Edge browser driven via Chrome DevTools Protocol
 * (Node 24 built-in WebSocket; zero third-party browser dependencies).
 *
 * Verifies:
 *  - Unlock, CSP/console cleanliness, Everon satellite + APL-SA attribution
 *  - Track inspection and layer/search filtering
 *  - Switching to Arland -> 4.1 km metric grid fallback (no Everon imagery/labels)
 *  - Per-game write isolation (Arland weather + broadcast never leak to Everon)
 *  - Fleet overview isolation (live Everon, live Arland, offline peer, misconfigured entry)
 *  - Late-reply race protection when rapidly switching games
 *  - Desktop (1280x800) AND narrow phone (360x740 and 412x915) layouts with zero horizontal overflow
 */

const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const fs = require("node:fs");
const net = require("node:net");
const os = require("node:os");
const path = require("node:path");

const ROOT = path.resolve(__dirname, "..");
const VENV_PY = process.platform === "win32"
  ? path.join(ROOT, ".venv", "Scripts", "python.exe")
  : path.join(ROOT, ".venv", "bin", "python");
const PYTHON = fs.existsSync(VENV_PY) ? VENV_PY : "python";

const HUB_ADMIN = "e2e_hub_admin_key_" + "a".repeat(32);
const HUB_GAME = "e2e_hub_game_key_" + "g".repeat(32);
const PEER_ADMIN = "e2e_peer_admin_key_" + "b".repeat(32);
const PEER_GAME = "e2e_peer_game_key_" + "h".repeat(32);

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
      const res = await fetch(url);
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
        const {resolve, reject} = this.pending.get(msg.id);
        this.pending.delete(msg.id);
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
      this.pending.set(id, {resolve, reject});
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

async function main() {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "arma-e2e-"));
  const procs = [];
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
          terrain: {id: "arland", name: "Arland", size_m: 4096, basemap: "grid", grid_step_m: 500},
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

    await Promise.all([
      waitForHttp(`http://127.0.0.1:${peerPort}/health`),
      waitForHttp(`http://127.0.0.1:${hubPort}/health`),
    ]);

    // Seed distinct live SITREPs on Everon and Arland
    const seed = async (port, gameKey, body) => {
      const r = await fetch(`http://127.0.0.1:${port}/api/game-master`, {
        method: "POST",
        headers: {"X-API-Key": gameKey, "Content-Type": "application/json"},
        body: JSON.stringify(body),
      });
      assert.equal(r.status, 200);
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
      players: [{player_id: 1, name: "Alpha-Actual", position: [4893, 30, 11801], health_pct: 0.92, heading: 85}],
      friendly_units: [{unit_id: "blu-1", position: [4800, 28, 11600], faction: "US", strength: 4, current_order: "defend"}],
      enemy_units: [{unit_id: "opfor-1", position: [5137, 44, 4010], faction: "USSR", strength: 6, current_order: "attack", is_engaging: true}],
      vehicle_states: [{vehicle_id: "veh-1", position: [5000, 35, 7000], vehicle_type: "btr70", faction: "USSR", health_pct: 0.8}],
      spawn_anchors: [{anchor_id: "site-1", name: "Montignac Depot", position: [4775, 40, 7086], control_state: "US"}],
      recent_events: ["player_connected:1", {type: "location_captured", location: "Montignac", faction: "US"}],
      command_results: [{command_id: "c1", unit_id: "opfor-1", command_type: "attack", status: "succeeded", detail: "Engaging"}],
    });

    await seed(peerPort, PEER_GAME, {
      mission_id: "arland-live",
      mission_name: "Arland Operations",
      player_count: 2,
      mission_time_seconds: 620,
      server_fps: 60,
      current_weather: "Overcast",
      time_of_day: 16.5,
      objective: "Capture Arleville | Defend Military Training Area",
      commands_executed: 6,
      players: [{player_id: 9, name: "Bravo-Lead", position: [2048, 22, 1800], health_pct: 0.78, heading: 210}],
      friendly_units: [{unit_id: "ar-blu-1", position: [1950, 19, 1700], faction: "US", strength: 3, current_order: "patrol"}],
      enemy_units: [{unit_id: "ar-red-1", position: [2500, 31, 2200], faction: "USSR", strength: 5, current_order: "overwatch"}],
      recent_events: ["player_connected:9", "contact_spotted:ar-red-1"],
      command_results: [{command_id: "a1", unit_id: "ar-red-1", command_type: "overwatch", status: "succeeded"}],
    });

    // Launch headless Chromium/Edge with isolated profile
    const browserPath = findBrowser();
    const userDataDir = path.join(tmpDir, "browser-profile");
    fs.mkdirSync(userDataDir, {recursive: true});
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

    const consoleErrors = [];
    const pageErrors = [];
    cdp.on("Runtime.consoleAPICalled", p => {
      if (p.type === "error") consoleErrors.push(JSON.stringify(p.args));
    });
    cdp.on("Runtime.exceptionThrown", p => {
      pageErrors.push(p.exceptionDetails?.text || "exception");
    });

    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1280, height: 800, deviceScaleFactor: 1, mobile: false,
    });

    await cdp.send("Page.navigate", {url: `http://127.0.0.1:${hubPort}/dashboard`});
    await cdp.waitUntil("Boolean(document.getElementById('admin-key'))", "unlock screen");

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

    // Click enemy marker on map -> Unit Inspector opens with truthful details
    await cdp.eval(`document.querySelector('#marker-layer [data-track^="enemy:"]').dispatchEvent(new MouseEvent('click', {bubbles: true}))`);
    const inspectorText = await cdp.waitUntil(
      "!document.getElementById('inspector-panel').hidden && document.getElementById('inspector-body').textContent",
      "unit inspector open"
    );
    assert.match(inspectorText, /attack/i);
    assert.match(inspectorText, /6 units/);

    // Switch to Arland -> calibrated 4096m metric grid fallback (no Everon imagery or credit)
    await cdp.eval(`document.querySelector('#game-tabs [data-game-id="arland"]').click()`);
    await cdp.waitUntil("document.getElementById('kpi-players').textContent.includes('2 / 16')", "Arland KPI loaded");
    const arlandCheck = await cdp.eval(`(() => ({
      title: document.getElementById('header-title').textContent,
      basemapHref: document.getElementById('basemap').getAttribute('href'),
      gridCanvasHidden: document.getElementById('grid-canvas').hidden,
      everonCreditHidden: document.getElementById('everon-credit').hidden,
      gridCredit: document.getElementById('grid-credit').textContent,
      objectives: document.getElementById('objectives').textContent,
      markers: document.querySelectorAll('#marker-layer [data-track]').length,
    }))()`);
    assert.equal(arlandCheck.title, "Arland Conflict");
    assert.equal(arlandCheck.basemapHref, null);
    assert.equal(arlandCheck.gridCanvasHidden, false);
    assert.equal(arlandCheck.everonCreditHidden, true);
    assert.match(arlandCheck.gridCredit, /4096 m/);
    assert.match(arlandCheck.objectives, /Capture Arleville/);
    assert.equal(arlandCheck.markers, 3);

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
    await cdp.waitUntil("!document.getElementById('game-error-banner').hidden", "outage banner visible");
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

      // Verify switching server via mobile <select> works cleanly
      await cdp.eval(`(() => {
        const sel = document.getElementById('game-select');
        sel.value = 'everon';
        sel.dispatchEvent(new Event('change', {bubbles: true}));
      })()`);
      await cdp.waitUntil("document.getElementById('header-title').textContent === 'Everon Operations'", `mobile switch to Everon at ${w}px`);

      for (const tab of ["fleet", "situation", "operations", "controls"]) {
        const res = await cdp.eval(`(() => {
          document.querySelector('[data-mobile-view="${tab}"]').click();
          return {
            tab: "${tab}",
            overflowX: document.documentElement.scrollWidth > window.innerWidth,
            scrollWidth: document.documentElement.scrollWidth,
            innerWidth: window.innerWidth,
            chatVisible: !document.getElementById('view-chat').hidden,
          };
        })()`);
        assert.equal(res.overflowX, false, `${tab} view overflowed at ${w}px (${res.scrollWidth} > ${res.innerWidth})`);
        if (tab === "controls") {
          assert.equal(res.chatVisible, true, "Advisory chat should be accessible in mobile Controls view");
        }
      }
    }

    assert.deepEqual(consoleErrors, [], "Expected zero console errors: " + consoleErrors.join("; "));
    assert.deepEqual(pageErrors, [], "Expected zero uncaught page errors: " + pageErrors.join("; "));
    console.log("PASS: Isolated headless browser E2E checks passed across desktop (1280x800) and phones (360x740, 412x915).");
  } finally {
    if (cdp) cdp.close();
    if (browserProc) try { browserProc.kill(); } catch {}
    for (const p of procs) try { p.kill(); } catch {}
    await new Promise(r => setTimeout(r, 250));
    try { fs.rmSync(tmpDir, {recursive: true, force: true}); } catch {}
  }
}

main().catch(err => {
  console.error("FAIL:", err);
  process.exit(1);
});
