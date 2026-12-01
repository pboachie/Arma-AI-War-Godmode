(() => {
  "use strict";
  const PAGE = 48;
  const DRAG_TYPE = "application/x-aiwar-placeable";
  const KINDS = Object.freeze({vehicle: "Vehicle", unit: "Unit", squad: "Squad", prop: "Object", component: "Component"});
  const STATUSES = Object.freeze({
    queued: "Queued", delivered: "Sent to game", placed: "Placed", rejected: "Rejected",
    expired: "Expired", unconfirmed: "Not confirmed",
  });
  const STALE_AFTER = 75;
  // The Readiness read model (GET /api/dashboard/opening). Its runtime is the game's last core_runtime report,
  // which carries the AI budget ledger. Read at most every 10 s, only while an AI asset is selected.
  const BUDGET_FIELD = "opening";
  const BUDGET_EVERY_MS = 10000;
  // Soldiers a placement adds at the least. The catalog carries no head count, so a squad counts as one: the
  // check can tell that the line is already reached, never promise room for a whole squad. Vehicles are placed
  // empty and objects are not AI, so the AI budget never pauses them.
  const AI_HEADS = Object.freeze({unit: 1, squad: 1});
  const plain = value => value !== null && typeof value === "object" && !Array.isArray(value);
  const soldiers = value => Number.isSafeInteger(value) && value >= 0 && value <= 4096 ? value : null;

  // The Place in game pre-check (DESIGN 5.3 and 5.6): a placement is inside the game's placement line while
  // max(active, total) + reserved + heads <= line_other. It fails open: without a fresh, full report that
  // advertises the ledger (an older Core or middleware, a stale or unreachable game, a malformed number) the
  // button behaves as it did before this check. Either way the game still decides.
  function placementBudget(runtime, kind, {age = null, offline = false, fetchedAge = 0, reportAge = null} = {}) {
    const open = {blocked: false, text: ""};
    const heads = Object.hasOwn(AI_HEADS, kind) ? AI_HEADS[kind] : 0;
    if (!heads || offline || !Number.isFinite(age) || age < 0 || age >= STALE_AFTER
        || !Number.isFinite(fetchedAge) || fetchedAge < 0 || fetchedAge >= STALE_AFTER) return open;
    if (!plain(runtime) || (Object.hasOwn(runtime, "version") && runtime.version !== 1)
        || runtime.stage !== "full" || !Array.isArray(runtime.capabilities)
        || !runtime.capabilities.includes("ledger") || !plain(runtime.ledger)) return open;
    const ledger = runtime.ledger;
    const censusAge = Object.hasOwn(ledger, "census_age_s") ? soldiers(ledger.census_age_s) : 0;
    if (censusAge === null || (reportAge !== null && (!Number.isFinite(reportAge) || reportAge < 0))
        || censusAge + Math.max(age, (reportAge ?? 0) + fetchedAge) >= STALE_AFTER) return open;
    const active = soldiers(ledger.active), total = soldiers(ledger.total);
    const reserved = soldiers(ledger.reserved), line = soldiers(ledger.line_other);
    if (active === null || total === null || reserved === null || line === null) return open;
    const used = Math.max(active, total) + reserved;
    if (used + heads > line) {
      return {blocked: true, text: "Paused: the game reports " + used + " AI soldiers against its placement line of "
        + line + ", so more AI would cross it. The game still decides; refresh once the budget has room."};
    }
    return {blocked: false, text: "AI budget: " + used + " of " + line
      + " soldiers before the placement line. The game still decides."};
  }

  function within(bounds, x, z) {
    return Array.isArray(bounds) && bounds.length === 4 && Number.isFinite(x) && Number.isFinite(z)
      && x >= bounds[0] && x < bounds[2] && z >= bounds[1] && z < bounds[3];
  }
  function sameTerrain(context, snapshot) {
    const b = snapshot?.bounds;
    return Boolean(context.ready && context.calibrated && context.terrainId && snapshot?.map_id === context.terrainId
      && b?.length === 4 && Math.abs(b[0]) < .5 && Math.abs(b[1]) < .5
      && Math.abs(b[2] - context.span) < .5 && Math.abs(b[3] - context.span) < .5);
  }

  function mount({svg, pointAt, getState, request, scheduleDraw}) {
    const byId = id => document.getElementById(id);
    const ui = {
      summary: byId("asset-library-summary"), guidance: byId("asset-library-guidance"),
      query: byId("asset-search"), kind: byId("asset-kind"), list: byId("asset-results"),
      prev: byId("asset-prev"), page: byId("asset-page"), next: byId("asset-next"),
      form: byId("asset-placement"), heading: byId("asset-selected"), mapHelp: byId("asset-placement-map-help"),
      east: byId("asset-east"), north: byId("asset-north"), yaw: byId("asset-yaw"),
      submit: byId("asset-submit"), cancel: byId("asset-cancel"), refresh: byId("asset-library-refresh"),
      status: byId("asset-status"), history: byId("asset-history"), marker: byId("asset-placement-marker"),
    };
    let snapshot = null, selected = null, drag = null;
    let visible = false, configured = false, game = "", offset = 0, token = 0, timer, searchTimer, placing, listKey = "";
    let budget = null, budgetToken = 0, budgetAt = -Infinity, budgetLoading = false, budgetUnsupported = false;
    const note = (text, error = false) => {
      ui.status.textContent = text;
      ui.status.dataset.error = String(error);
    };
    function budgetCheck() {
      if (!selected || !budget || !eligible()) return {blocked: false, text: ""};
      const state = getState();
      return placementBudget(budget.runtime, selected.kind, {age: state.age, offline: state.offline,
        reportAge: budget.reportAge, fetchedAge: (performance.now() - budget.receipt) / 1000});
    }
    async function refreshBudget() {
      const state = getState();
      if (!eligible() || !selected
          || !Object.hasOwn(AI_HEADS, selected.kind) || budgetUnsupported || budgetLoading
          || performance.now() - budgetAt < BUDGET_EVERY_MS) return;
      const attempt = ++budgetToken, current = game, {instance, map_id} = snapshot;
      budgetLoading = true;
      budgetAt = performance.now();
      let runtime = null, reportAge = null, unsupported = false;
      try {
        const view = await request(BUDGET_FIELD);
        if (plain(view)) {
          // An explicit null means the latest report has no runtime. Only use the alias if the key is absent.
          runtime = Object.hasOwn(view, "runtime") ? view.runtime : view.core_runtime;
          reportAge = view.report_age_s ?? null;
        }
      } catch (error) {
        // An older middleware or hub has no Readiness view: stop asking until the pane or the game changes.
        unsupported = /\bHTTP 404\b|Unknown field view|Request not permitted/.test(String(error?.message || ""));
      }
      if (attempt !== budgetToken || current !== game || current !== getState().gameId
          || instance !== snapshot?.instance || map_id !== snapshot?.map_id) return;
      budgetLoading = false;
      if (!eligible()) return;
      budgetUnsupported = unsupported;
      // Capture the age from this read, not a later snapshot that cannot make an old ledger newer.
      // Older views may omit report_age_s. In that case use the host age from when the read began.
      const receipt = performance.now();
      budget = plain(runtime) && (!map_id || runtime.terrain_id === map_id)
        ? {runtime, receipt, reportAge: reportAge ?? (Number.isFinite(state.age) ? state.age + (receipt - budgetAt) / 1000 : Infinity)}
        : null;
      updateForm();
    }
    function clearBudget() {
      budgetToken++;
      budget = null;
      budgetAt = -Infinity;
      budgetLoading = budgetUnsupported = false;
    }
    function eligible() {
      const state = getState();
      return state.visible && state.configured && state.gameId === game && snapshot?.state === "ready"
        && snapshot.bounds?.length === 4;
    }
    function canMap() { return eligible() && sameTerrain(getState(), snapshot); }
    function point() {
      return {x: ui.east.value === "" ? NaN : Number(ui.east.value), z: ui.north.value === "" ? NaN : Number(ui.north.value)};
    }
    function draw() {
      const p = point();
      const state = getState();
      const show = Boolean(selected && canMap() && within(snapshot.bounds, p.x, p.z));
      ui.marker.setAttribute("visibility", show ? "visible" : "hidden");
      if (show) {
        ui.marker.setAttribute("cx", p.x);
        ui.marker.setAttribute("cy", state.span - p.z);
        ui.marker.setAttribute("r", 8 * state.metersPerPixel);
      }
    }
    function updateForm() {
      ui.form.hidden = !selected;
      ui.heading.textContent = selected ? selected.name : "Placement preview";
      const check = budgetCheck();
      ui.mapHelp.textContent = [canMap() ? "Pick a point on the map or enter coordinates below."
        : "No calibrated map for this game and view. Enter coordinates from the game.", check.text].filter(Boolean).join(" ");
      const p = point();
      // The pre-check only greys the button out when the game's own ledger says the placement line is reached.
      ui.submit.disabled = !selected || placing || !eligible() || !within(snapshot?.bounds, p.x, p.z) || check.blocked;
      ui.submit.title = check.blocked ? check.text : "";
      svg.classList.toggle("asset-armed", Boolean(selected && canMap()));
      for (const row of ui.list.querySelectorAll("[data-asset-id]")) {
        row.setAttribute("aria-pressed", String(String(selected?.asset_id) === row.dataset.assetId));
      }
      draw();
      scheduleDraw();
    }
    function clearPlacement() {
      selected = null;
      drag = null;
      ui.east.value = "";
      ui.north.value = "";
      ui.yaw.value = "0";
      svg.classList.remove("asset-drop-target");
      updateForm();
    }
    function reset() {
      token++;
      clearTimeout(timer);
      clearTimeout(searchTimer);
      game = "";
      visible = configured = false;
      snapshot = null;
      clearBudget();
      listKey = "";
      offset = 0;
      placing = undefined;
      ui.list.replaceChildren();
      ui.history.replaceChildren();
      ui.summary.textContent = "Waiting for the selected game.";
      ui.page.textContent = "";
      ui.prev.disabled = ui.next.disabled = true;
      note("");
      clearPlacement();
    }
    function choose(item) {
      if (!item.placeable) {
        note(item.name + " is attached to this scenario’s GameMode. It isn’t a map prefab.");
        return false;
      }
      if (!eligible()) {
        note("Wait for the selected game’s catalog and terrain before placing.", true);
        return false;
      }
      clearPlacement();
      selected = item;
      note("");
      updateForm();
      void refreshBudget();
      return true;
    }
    function setMapPoint(p) {
      if (!selected || !canMap()) return false;
      const coord = {x: Math.round(p.x * 10) / 10, z: Math.round((getState().span - p.y) * 10) / 10};
      if (!within(snapshot.bounds, coord.x, coord.z)) {
        note("Pick a point inside the terrain.", true);
        return true;
      }
      ui.east.value = String(coord.x);
      ui.north.value = String(coord.z);
      note("Review the preview, then select Place in game.");
      updateForm();
      return true;
    }
    function render() {
      const connected = snapshot.state === "ready";
      ui.summary.textContent = connected
        ? snapshot.indexed.toLocaleString() + " assets from the running game" + (snapshot.limited ? " · library limit reached" : "")
        : snapshot.state === "indexing" ? "Indexing the game’s assets (" + snapshot.indexed + "/" + snapshot.total + ")…"
        : snapshot.state === "offline" ? "Catalog offline. Placement is paused."
        : "Waiting for the selected game to report its catalog.";
      ui.guidance.textContent = ui.kind.value === "component" ?
        "Components are attached to the current GameMode and can’t be dropped onto the map." :
        canMap() ? "Drag a result onto the map, or select it and tap a position. Review before placing." :
        "Select a result to place by coordinates. A matching calibrated map enables drag and drop.";
      const total = snapshot.matched || 0;
      ui.page.textContent = total ? (offset + 1) + "–" + (offset + snapshot.items.length) + " of " + total : "No matches";
      ui.prev.disabled = offset === 0;
      ui.next.disabled = offset + PAGE >= total;
      const key = JSON.stringify([snapshot.instance, connected, snapshot.items]);
      if (key !== listKey) {
        listKey = key;
        const rows = snapshot.items.map(item => {
          const li = document.createElement("li");
          const button = document.createElement("button");
          button.type = "button";
          button.className = "asset-row";
          button.dataset.assetId = String(item.asset_id);
          button.title = item.resource || item.source;
          button.draggable = connected && item.placeable;
          const name = document.createElement("strong");
          name.textContent = item.name;
          const meta = document.createElement("span");
          meta.className = "meta";
          meta.textContent = (KINDS[item.kind] || "Asset") + " · " + item.source + (item.placeable ? "" : " · Attached");
          button.append(name, meta);
          button.addEventListener("click", () => choose(item));
          button.addEventListener("dragstart", event => {
            if (!canMap() || !choose(item) || !event.dataTransfer) {
              event.preventDefault();
              return;
            }
            drag = {game, instance: snapshot.instance, asset_id: item.asset_id};
            event.dataTransfer.setData(DRAG_TYPE, String(item.asset_id));
            event.dataTransfer.effectAllowed = "copy";
            svg.classList.add("asset-drop-target");
          });
          button.addEventListener("dragend", () => {
            drag = null;
            svg.classList.remove("asset-drop-target");
          });
          li.append(button);
          return li;
        });
        ui.list.replaceChildren(...rows);
      }
      ui.history.replaceChildren(...snapshot.placements.map(row => {
        const li = document.createElement("li");
        li.textContent = (STATUSES[row.status] || row.status) + " · " + row.name + " · E " + row.x + " N " + row.z;
        if (row.detail && row.status !== "placed") li.textContent += " · " + row.detail;
        return li;
      }));
      updateForm();
    }
    async function refresh() {
      if (!getState().visible || !getState().configured || !game || getState().gameId !== game) return;
      clearTimeout(timer);
      const attempt = ++token;
      const current = game;
      try {
        const result = await request("placeables-search", "POST", {query: ui.query.value, kind: ui.kind.value, offset});
        if (attempt !== token || current !== getState().gameId || !getState().visible || !getState().configured) return;
        if (!result || !Array.isArray(result.items) || !Array.isArray(result.placements)) throw new Error("Catalog response was incomplete.");
        if (snapshot && (snapshot.instance !== result.instance || snapshot.map_id !== result.map_id)) {
          clearBudget();
          placing = undefined;
          clearPlacement();
          offset = 0;
          note("The game changed. Choose an asset from the new catalog.");
          if (ui.page.textContent && result.matched > 0 && result.items.length === 0) {
            snapshot = result;
            void refresh();
            return;
          }
        }
        snapshot = result;
        render();
        void refreshBudget();
        timer = setTimeout(refresh, result.state !== "ready" || result.placements.some(job =>
          job.status === "queued" || job.status === "delivered") ? 1700 : 5000);
      } catch (error) {
        if (attempt !== token || current !== getState().gameId || !getState().visible || !getState().configured) return;
        snapshot = null;
        clearBudget();
        placing = undefined;
        clearPlacement();
        ui.summary.textContent = "Asset library unavailable for this game.";
        ui.list.replaceChildren();
        ui.history.replaceChildren();
        listKey = "";
        ui.page.textContent = "";
        ui.prev.disabled = ui.next.disabled = true;
        note(error.message, true);
        timer = setTimeout(refresh, 6000);
      }
    }
    function sync() {
      const state = getState();
      if (state.gameId !== game || state.visible !== visible || Boolean(state.configured) !== configured) {
        reset();
        game = state.gameId;
        visible = state.visible;
        configured = Boolean(state.configured);
        if (visible && configured) void refresh();
      } else if (visible) {
        updateForm();
      }
    }
    ui.query.addEventListener("input", () => {
      clearTimeout(searchTimer);
      offset = 0;
      searchTimer = setTimeout(refresh, 200);
    });
    ui.kind.addEventListener("change", () => {
      offset = 0;
      clearPlacement();
      void refresh();
    });
    ui.prev.addEventListener("click", () => { offset = Math.max(0, offset - PAGE); void refresh(); });
    ui.next.addEventListener("click", () => { offset += PAGE; void refresh(); });
    ui.refresh.addEventListener("click", () => { void refresh(); });
    ui.cancel.addEventListener("click", () => { clearPlacement(); note(""); });
    for (const field of [ui.east, ui.north]) field.addEventListener("input", updateForm);
    svg.addEventListener("dragover", event => {
      if (drag?.game === game && canMap()) {
        event.preventDefault();
        event.dataTransfer.dropEffect = "copy";
      }
    });
    svg.addEventListener("drop", event => {
      if (!drag || drag.game !== game || drag.instance !== snapshot?.instance || !canMap()
          || event.dataTransfer?.getData(DRAG_TYPE) !== String(drag.asset_id) || selected?.asset_id !== drag.asset_id) return;
      event.preventDefault();
      drag = null;
      svg.classList.remove("asset-drop-target");
      setMapPoint(pointAt(event.clientX, event.clientY));
    });
    ui.form.addEventListener("submit", async event => {
      event.preventDefault();
      const p = point(), yaw = Number(ui.yaw.value);
      if (!selected || placing || !eligible() || !within(snapshot.bounds, p.x, p.z)
          || !Number.isFinite(yaw) || yaw < 0 || yaw >= 360 || budgetCheck().blocked) return;
      const target = game, instance = snapshot.instance, item = selected;
      const run = placing = {};
      const current = () => {
        const state = getState();
        return placing === run && game === target && state.gameId === target && state.visible
          && state.configured && snapshot?.instance === instance;
      };
      updateForm();
      try {
        const result = await request("placeables-place", "POST", {instance, asset_id: item.asset_id, ...p, yaw});
        if (!current()) return;
        if (result?.status !== "queued") throw new Error("The game didn’t queue the placement.");
        clearPlacement();
        note(item.name + " queued. Waiting for the game’s confirmation.");
        void refresh();
      } catch (error) {
        if (current()) note(error.message, true);
      } finally {
        if (current()) {
          placing = undefined;
          updateForm();
        }
      }
    });
    document.addEventListener("keydown", event => {
      if (event.key === "Escape" && selected && getState().visible) {
        clearPlacement();
        note("");
      }
    });
    return {sync, reset, draw, pick: setMapPoint, refresh};
  }

  const api = Object.freeze({mount, within, sameTerrain, placementBudget});
  if (typeof module === "object" && module.exports) module.exports = api;
  else globalThis.AIWarPlacementLibrary = api;
})();
