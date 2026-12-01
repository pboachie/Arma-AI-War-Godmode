// Map selection and order staging for the Arma Reforger game operator dashboard.
// The host owns the camera, markers and API access; see mount() for the contract.
// This file leads the inline dashboard bundle, so the directive must stay at the top.
"use strict";
(() => {

  const MAX_QUEUED = 12;
  const PATROL_PAD = 150;
  const ACCEPTED_MS = 75000;
  const MAX_MEMORY = 20;
  const ORDER_LABELS = Object.freeze({move: "Move", defend: "Hold", patrol: "Patrol"});
  const RECEIPT_GROUPS = Object.freeze([
    ["queued", "Queued · waiting for the next game report"],
    ["dispatched", "Sent to game · not an arrival receipt"],
    ["ended", "Not delivered"],
  ]);
  const ENDED_LABELS = Object.freeze({stale: "Expired", unavailable: "Group unavailable"});

  const list = value => Array.isArray(value) ? value : [];
  const tenth = value => Math.round(value * 10) / 10;
  const plural = (count, word) => count + " " + word + (count === 1 ? "" : "s");
  const coordinates = (x, z) => "E " + Math.round(x) + " m · N " + Math.round(z) + " m";

  function scopeKey(state) {
    return JSON.stringify([state?.gameId || "", state?.terrainId || "", state?.sessionId || ""]);
  }

  // Projected map points are {x: east, y: span - north}; the game API wants x east and z north.
  function toWorld(point, span) {
    if (!point || !(span > 0) || !Number.isFinite(point.x) || !Number.isFinite(point.y)) return null;
    if (point.x < 0 || point.x > span || point.y < 0 || point.y > span) return null;
    return {x: tenth(point.x), z: tenth(span - point.y)};
  }

  function toProjected(world, span) {
    return {x: world.x, y: span - world.z};
  }

  function destinationProblem(order, x, z, span) {
    if (!Number.isFinite(x) || !Number.isFinite(z)) return "Choose a destination.";
    // Same padding as the middleware: a patrol circuit is 150 m around its center.
    const pad = order === "patrol" ? PATROL_PAD : 1;
    if (!(span > 0) || x < pad || x > span - pad || z < pad || z > span - pad) {
      return order === "patrol"
        ? "A patrol center must be at least " + PATROL_PAD + " m inside the map edge."
        : "The destination must be at least 1 m inside the map edge.";
    }
    return "";
  }

  function liveFor(state) {
    const live = state?.intel?.live;
    if (!state?.ready || !state.canOrder || !live || !state.sessionId || !state.terrainId) return null;
    return live.session_id === state.sessionId && live.terrain_id === state.terrainId ? live : null;
  }

  // Server receipts win over locally acknowledged ones with the same id.
  function receiptsFor(state, accepted = []) {
    const rows = new Map();
    for (const row of [...list(accepted), ...list(state?.intel?.orders)]) {
      if (!row || row.session_id !== state?.sessionId || row.terrain_id !== state?.terrainId) continue;
      rows.set(row.id || row.group_id + ":" + row.order + ":" + row.state, row);
    }
    const result = {queued: [], dispatched: [], ended: []};
    for (const row of rows.values()) {
      result[row.state === "queued" || row.state === "dispatched" ? row.state : "ended"].push(row);
    }
    return result;
  }

  // Selection is anything on the map; commandable is the subset the game can take an order for now.
  function eligibility(state, keys, accepted = []) {
    const tracks = new Map(list(state?.tracks).map(track => [track.key, track]));
    const live = liveFor(state);
    const liveGroups = new Set(list(live?.groups));
    const receipts = receiptsFor(state, accepted);
    const waiting = new Set(receipts.queued.map(row => row.group_id));
    const groups = new Set(), busy = new Set(), commandKeys = [];
    let selected = 0, hidden = 0, ineligible = 0;
    for (const key of keys) {
      selected++;
      const track = tracks.get(key);
      if (!track) hidden++;
      else if (!track.group || !liveGroups.has(track.group)) ineligible++;
      else if (waiting.has(track.group)) busy.add(track.group);
      else {
        groups.add(track.group);
        commandKeys.push(key);
      }
    }
    return {selected, hidden, ineligible, groups: [...groups], busy: [...busy], commandKeys,
      queuedTotal: receipts.queued.length, live};
  }

  function planOrder(state, keys, order, x, z, accepted = []) {
    const found = eligibility(state, keys, accepted);
    const count = found.groups.length;
    const room = Math.max(0, MAX_QUEUED - found.queuedTotal);
    let problem = "";
    if (!found.selected) problem = "Select one or more AI infantry groups.";
    else if (!found.live) problem = "Orders need a live, matching Dynamic World session.";
    else if (!count) {
      problem = found.busy.length ? "Every eligible selected group already has a queued order."
        : "None of the selected tracks can take an order.";
    } else if (count > MAX_QUEUED) {
      problem = count + " groups are eligible, but at most " + MAX_QUEUED + " orders can be queued. Narrow the selection.";
    } else if (count > room) {
      problem = "The order queue has room for " + room + " more, but " + count + " groups are eligible. Narrow the selection.";
    } else if (!Object.hasOwn(ORDER_LABELS, order) || !list(found.live.orders).includes(order)) {
      problem = "This match does not accept that order type.";
    }
    const east = tenth(x), north = tenth(z);
    problem ||= destinationProblem(order, east, north, state?.span);
    return {
      ...found, problem,
      payload: problem ? null : {
        session_id: found.live.session_id, terrain_id: found.live.terrain_id,
        group_ids: found.groups, order, x: east, z: north,
      },
    };
  }

  function confirmationText(gameName, plan) {
    const {order, group_ids: ids, x, z} = plan.payload;
    const skipped = [];
    if (plan.busy.length) skipped.push(plural(plan.busy.length, "group") + " already queued");
    if (plan.ineligible) skipped.push(plural(plan.ineligible, "selected track") + " not commandable");
    if (plan.hidden) skipped.push(plural(plan.hidden, "selected track") + " not shown");
    return "Queue " + ORDER_LABELS[order] + " on " + gameName + " for " + plural(ids.length, "eligible group")
      + " (" + ids.join(", ") + ") at " + coordinates(x, z) + "."
      + (skipped.length ? " Not included: " + skipped.join("; ") + "." : "");
  }

  function applySelection(selection, key, {toggle = false, add = false} = {}) {
    if (!key) return {keys: [], primary: ""};
    let keys = [...selection.keys];
    if (toggle && keys.includes(key)) {
      keys = keys.filter(other => other !== key);
      const primary = selection.primary === key ? keys.at(-1) || "" : selection.primary;
      return {keys, primary};
    }
    if (!toggle && !add) keys = [];
    if (!keys.includes(key)) keys.push(key);
    return {keys, primary: key};
  }

  function tracksInBox(tracks, start, end) {
    const left = Math.min(start.x, end.x), right = Math.max(start.x, end.x);
    const top = Math.min(start.y, end.y), bottom = Math.max(start.y, end.y);
    return list(tracks).filter(track => track.x >= left && track.x <= right && track.y >= top && track.y <= bottom)
      .map(track => track.key);
  }

  /**
   * mount(host) -> {isSelected(key), select(key, {toggle, add}), reset(), refresh(), drawOverlay()}
   *
   * host.svg            the map <svg>, containing <g id="tactical-overlay">
   * host.getState()     {ready, span, metersPerPixel, tracks, gameId, gameName, terrainId, sessionId,
   *                      authorActive, canOrder, intel}
   * host.pointAt(cx,cy) client coordinates -> projected {x, y}
   * host.panBy(dx,dy)   CSS pixel pointer movement (new minus previous)
   * host.setPosition(point|null), host.scheduleDraw(), host.onSelection(primaryKey)
   * host.onAuthorPoint(point) -> boolean
   * host.queueOrders(payload) -> Promise<{orders}>, host.refreshOrders() -> Promise
   */
  function mount(host) {
    const {svg, getState, pointAt, panBy, setPosition, scheduleDraw, onSelection, onAuthorPoint, onAssetPoint,
      queueOrders, refreshOrders} = host;
    const doc = svg.ownerDocument;
    const view = doc.defaultView;
    const byId = id => {
      const found = doc.getElementById(id);
      if (!found) throw new Error("Missing tactical map element #" + id);
      return found;
    };
    const ui = Object.fromEntries(["tools", "summary", "area", "all", "clear", "destination", "hint", "order",
      "kind", "x", "z", "pick", "center", "copy", "author", "review", "problem", "confirm", "cancel", "status",
      "receipts", "menu"].map(name => [name, byId("tm-" + name)]));

    let selection = {keys: [], primary: ""};
    let scope = null, generation = 0, viewGeneration = 0;
    let gesture = null, menu = null, draft = null;
    let cancelledPointer, overlayFrame;
    let areaMode = false, picking = false;
    let notifying = false, needsNotify = false, handledPointerAt = -Infinity;
    let receiptSignature = "";
    const memory = new Map(), pending = new Map(), accepted = new Map(), notices = new Map();
    const epochs = new Map();

    const now = () => view.performance.now();
    const setText = (element, value) => { if (element.textContent !== value) element.textContent = value; };
    const make = (tag, text = "", className = "") => {
      const element = doc.createElement(tag);
      element.textContent = text;
      if (className) element.className = className;
      return element;
    };
    const shape = (tag, attributes) => {
      const element = doc.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, String(value));
      return element;
    };
    const say = (message, error = false) => {
      ui.status.textContent = message;
      ui.status.dataset.error = String(error);
    };
    const stateNow = () => getState() || {};
    const trackFor = (state, key) => list(state.tracks).find(track => track.key === key) || null;
    const acceptedFor = key => {
      const known = new Set(list(stateNow().intel?.orders).map(row => row.id));
      const kept = list(accepted.get(key)).filter(row => !known.has(row.id) && Date.now() - row.seen < ACCEPTED_MS);
      if (kept.length) accepted.set(key, kept);
      else accepted.delete(key);
      return kept;
    };

    function remember() {
      if (scope === null) return;
      memory.delete(scope);
      if (selection.keys.length) memory.set(scope, {keys: [...selection.keys], primary: selection.primary});
      while (memory.size > MAX_MEMORY) memory.delete(memory.keys().next().value);
    }

    function cancelGesture(completed = false) {
      if (!gesture) return false;
      const {id} = gesture;
      if (!completed) cancelledPointer = id;
      gesture = null;
      svg.dataset.drag = "false";
      if (svg.hasPointerCapture?.(id)) svg.releasePointerCapture(id);
      drawOverlay();
      return true;
    }

    function scheduleOverlay() {
      if (!view.requestAnimationFrame) return drawOverlay();
      if (overlayFrame !== undefined) return;
      overlayFrame = view.requestAnimationFrame(() => {
        overlayFrame = undefined;
        drawOverlay();
      });
    }

    function closeMenu(restoreFocus = false) {
      if (!menu) return false;
      const {originKey} = menu;
      menu = null;
      ui.menu.hidden = true;
      ui.menu.replaceChildren();
      if (restoreFocus) focusMap(originKey);
      return true;
    }

    function focusMap(key) {
      const marker = key && [...(svg.querySelectorAll?.("[data-track]") || [])]
        .find(element => element.dataset.track === key);
      (marker || svg).focus?.({preventScroll: true});
    }

    function closeDraft() {
      const open = Boolean(draft || picking);
      draft = null;
      picking = false;
      ui.order.hidden = true;
      ui.x.value = ui.z.value = "";
      return open;
    }

    function cancelTransient() {
      cancelGesture();
      closeMenu();
      closeDraft();
      areaMode = false;
      say("");
    }

    // Every entry point calls this first, so nothing begun in one game or match can finish in another.
    function sync() {
      const state = stateNow();
      const next = scopeKey(state);
      if (next !== scope) {
        viewGeneration++;
        const previous = scope === null ? null : JSON.parse(scope);
        const carried = selection;
        remember();
        cancelTransient();
        scope = next;
        const restored = memory.get(next);
        // A match id arriving for the game already on screen does not drop what was just selected.
        const sameView = previous && !previous[2] && previous[0] === (state.gameId || "")
          && previous[1] === (state.terrainId || "");
        const replacement = restored ? {keys: [...restored.keys], primary: restored.primary}
          : sameView ? carried : {keys: [], primary: ""};
        if (replacement.keys.length || carried.keys.length) needsNotify = true;
        selection = replacement;
        if (notices.has(next)) {
          say(notices.get(next).message, notices.get(next).error);
          notices.delete(next);
        }
      }
      if (!state.ready) {
        cancelGesture();
        closeMenu();
        closeDraft();
      }
      return state;
    }

    function notify() {
      if (notifying) return;
      needsNotify = false;
      notifying = true;
      try {
        onSelection(selection.primary);
      } finally {
        notifying = false;
      }
      scheduleDraw();
    }

    function changeSelection(next) {
      selection = next;
      needsNotify = false;
      notify();
      renderPanel();
      drawOverlay();
    }

    function select(key, options = {}) {
      sync();
      changeSelection(applySelection(selection, key, options));
    }

    function selectMany(keys, {toggle = false, add = false} = {}) {
      let next = add || toggle ? selection : {keys: [], primary: ""};
      for (const key of keys) next = applySelection(next, key, toggle ? {toggle} : {add: true});
      // Keep the inspector on its current track when it is still part of the group.
      if (next.keys.includes(selection.primary)) next = {keys: next.keys, primary: selection.primary};
      changeSelection(next);
      say(plural(next.keys.length, "track") + " selected.");
    }

    function currentPlan(state) {
      return planOrder(state, selection.keys, ui.kind.value, ui.x.valueAsNumber, ui.z.valueAsNumber, acceptedFor(scope));
    }

    const signature = (state, plan) => JSON.stringify([state.gameName, plan.payload]);

    function renderDraft(state, fromHost) {
      ui.order.hidden = !draft;
      if (!draft) return;
      const plan = currentPlan(state);
      const sending = pending.has(scope);
      const review = plan.payload ? confirmationText(state.gameName || state.gameId, plan) : "";
      const shown = plan.payload ? signature(state, plan) : "";
      // A report can rewrite the preview just as the operator clicks, so that click must not send it.
      if (fromHost && shown && shown !== draft.reviewed) {
        draft.changed = true;
        say("The order changed. Review it before confirming.", true);
      }
      draft.shown = shown;
      if (shown) draft.reviewed = shown;
      setText(ui.review, review);
      setText(ui.problem, sending ? "Waiting for the previous order request." : plan.problem);
      ui.confirm.disabled = sending || !plan.payload;
      setText(ui.confirm, plan.payload
        ? "Confirm " + ORDER_LABELS[plan.payload.order] + " · " + plural(plan.payload.group_ids.length, "group")
        : "Confirm order");
      ui.pick.setAttribute("aria-pressed", String(picking));
      ui.copy.disabled = !Number.isFinite(ui.x.valueAsNumber) || !Number.isFinite(ui.z.valueAsNumber);
      ui.author.hidden = !state.authorActive;
      ui.author.disabled = ui.copy.disabled;
    }

    function renderReceipts(state) {
      const receipts = receiptsFor(state, acceptedFor(scope));
      const sending = pending.get(scope);
      const next = JSON.stringify([sending || null, receipts]);
      if (next === receiptSignature) return;
      receiptSignature = next;
      const sections = [];
      const section = (title, rows, kind) => {
        if (!rows.length) return;
        const block = make("div", "", "tm-receipt-group");
        block.dataset.state = kind;
        const items = make("ul");
        items.append(...rows.map(row => make("li", row)));
        block.append(make("h4", title), items);
        sections.push(block);
      };
      if (sending) {
        section("Pending · not yet accepted", [ORDER_LABELS[sending.order] + " · " + sending.group_ids.join(", ")
          + " · " + coordinates(sending.x, sending.z)], "pending");
      }
      for (const [kind, title] of RECEIPT_GROUPS) {
        section(title, receipts[kind].slice(0, MAX_QUEUED).map(row =>
          (kind === "ended" ? (ENDED_LABELS[row.state] || "Unknown") + " · " : "")
          + (ORDER_LABELS[row.order] || "Waypoint") + " · " + row.group_id + " · " + coordinates(row.x, row.z)), kind);
      }
      ui.receipts.replaceChildren(...sections);
    }

    function renderPanel(fromHost = false) {
      const state = stateNow();
      const found = eligibility(state, selection.keys, acceptedFor(scope));
      const parts = [];
      if (!state.ready) parts.push("Map not ready");
      else if (!found.selected) parts.push("No tracks selected");
      else {
        parts.push(found.selected + " selected", found.groups.length + " commandable");
        if (found.busy.length) parts.push(found.busy.length + " already queued");
        if (found.hidden) parts.push(found.hidden + " not shown");
        if (!found.live) parts.push("orders unavailable");
      }
      setText(ui.summary, parts.join(" · "));
      ui.area.disabled = !state.ready;
      ui.all.disabled = !state.ready || !list(state.tracks).length;
      ui.clear.disabled = !selection.keys.length;
      ui.destination.disabled = !state.ready;
      ui.area.setAttribute("aria-pressed", String(areaMode));
      ui.destination.setAttribute("aria-pressed", String(picking));
      svg.dataset.tm = picking ? "pick" : areaMode ? "area" : "";
      setText(ui.hint, picking ? "Tap or click the map to set the destination, or type coordinates. Enter on the map uses its center."
        : areaMode ? "Drag a box to select. Tap a marker to add or remove it. Press Escape to finish."
          : "Shift-drag to box select. Ctrl/Cmd-click toggles. Drag a commandable group to stage a move.");
      renderDraft(state, fromHost);
      renderReceipts(state);
    }

    function drawOverlay() {
      const layer = svg.querySelector("#tactical-overlay");
      if (!layer) return;
      const state = stateNow();
      if (!state.ready || scopeKey(state) !== scope) return void layer.replaceChildren();
      const unit = state.metersPerPixel > 0 ? state.metersPerPixel : 1;
      const nodes = [];
      const circle = (point, radius, className) =>
        nodes.push(shape("circle", {cx: point.x, cy: point.y, r: radius, class: className}));
      const receipts = receiptsFor(state, list(accepted.get(scope)));
      for (const kind of ["dispatched", "queued"]) {
        for (const row of receipts[kind]) {
          const point = toProjected(row, state.span);
          circle(point, 6 * unit, "tm-receipt tm-" + kind);
          if (row.order === "patrol") circle(point, PATROL_PAD, "tm-receipt tm-" + kind);
        }
      }
      // The host's marker halo shows selection; this ring shows which of it can be commanded.
      const {commandKeys} = eligibility(state, selection.keys, list(accepted.get(scope)));
      for (const key of commandKeys) circle(trackFor(state, key), 13 * unit, "tm-ring");
      let target = null, kind = "move";
      if (gesture?.type === "move" && gesture.dragging) target = gesture.point;
      else if (draft && Number.isFinite(ui.x.valueAsNumber) && Number.isFinite(ui.z.valueAsNumber)) {
        target = toProjected({x: ui.x.valueAsNumber, z: ui.z.valueAsNumber}, state.span);
        kind = ui.kind.value;
      }
      if (target) {
        for (const key of commandKeys) {
          const track = trackFor(state, key);
          nodes.push(shape("line", {x1: track.x, y1: track.y, x2: target.x, y2: target.y, class: "tm-path"}));
        }
        const invalid = destinationProblem(kind, target.x, state.span - target.y, state.span) ? " tm-invalid" : "";
        circle(target, 9 * unit, "tm-target" + invalid);
        if (kind === "patrol") circle(target, PATROL_PAD, "tm-target" + invalid);
      }
      if (gesture?.type === "box" && gesture.dragging) {
        const {start, point} = gesture;
        nodes.push(shape("rect", {x: Math.min(start.x, point.x), y: Math.min(start.y, point.y),
          width: Math.abs(point.x - start.x), height: Math.abs(point.y - start.y), class: "tm-box"}));
      }
      layer.replaceChildren(...nodes);
    }

    function refresh() {
      const state = sync();
      if (needsNotify) notify();
      if (gesture?.type === "move" && !eligibility(state, [gesture.key], acceptedFor(scope)).groups.length) {
        cancelGesture();
        say("Move cancelled: that group can no longer take an order.", true);
      }
      // A refresh echoed from our own onSelection call is the operator's change, not a new report.
      renderPanel(!notifying);
      drawOverlay();
    }

    function forgetGame(gameId) {
      epochs.set(gameId, (epochs.get(gameId) || 0) + 1);
      for (const store of [memory, pending, accepted, notices]) {
        for (const key of [...store.keys()]) if (JSON.parse(key)[0] === gameId) store.delete(key);
      }
    }

    function reset() {
      viewGeneration++;
      const state = stateNow();
      // Reset with the same game still on screen means its match data was cleared.
      const sameGame = Boolean(state.gameId) && scope !== null && JSON.parse(scope)[0] === state.gameId;
      if (!sameGame) remember();
      cancelTransient();
      needsNotify = sameGame && selection.keys.length > 0;
      selection = {keys: [], primary: ""};
      scope = null;
      receiptSignature = "";
      if (sameGame) forgetGame(state.gameId);
      // No game means locked or signed out: forget everything and ignore late completions.
      if (!state.gameId) {
        generation++;
        for (const store of [memory, pending, accepted, notices, epochs]) store.clear();
        ui.receipts.replaceChildren();
      }
      renderPanel();
      drawOverlay();
    }

    // destination is game {x, z}; null keeps whatever is already in the fields.
    function openDraft({order, destination = null, pick = false, focus = true} = {}) {
      closeMenu();
      draft ||= {shown: "", reviewed: "", changed: false};
      if (order) ui.kind.value = order;
      if (destination) {
        ui.x.value = String(destination.x);
        ui.z.value = String(destination.z);
      }
      picking = pick;
      say("");
      renderPanel();
      drawOverlay();
      if (focus) {
        ui.kind.focus({preventScroll: true});
        ui.order.scrollIntoView?.({block: "nearest"});
      }
    }

    function copyCoordinates(destination) {
      const text = "E " + Math.round(destination.x) + " N " + Math.round(destination.z);
      const issued = scope;
      const report = message => { if (issued === scope) say(message); };
      const clipboard = view.navigator?.clipboard;
      if (!clipboard?.writeText) return report("Clipboard unavailable. Coordinates: " + text);
      clipboard.writeText(text).then(() => report("Copied " + text + "."),
        () => report("Clipboard unavailable. Coordinates: " + text));
    }

    function authorAt(point) {
      return Boolean(stateNow().authorActive && onAuthorPoint(point));
    }

    function openMenu(clientX, clientY, key, point, originKey = key) {
      const state = sync();
      closeMenu();
      if (!state.ready) return;
      const track = key ? trackFor(state, key) : null;
      const at = track || point;
      const destination = toWorld(at, state.span);
      if (!destination) return say("That point is outside the map.", true);
      const opened = scope;
      menu = {originKey};
      const found = eligibility(state, selection.keys, acceptedFor(scope));
      const own = !selection.keys.length && track;
      const items = [];
      const item = (text, action, restoreFocus = false) => {
        const button = make("button", text);
        button.type = "button";
        button.addEventListener("click", () => {
          const current = sync();
          if (!menu || opened !== scope || !current.ready) return closeMenu();
          closeMenu(restoreFocus);
          action(current);
        });
        items.push(button);
      };
      const count = own ? eligibility(state, [track.key], acceptedFor(scope)).groups.length : found.groups.length;
      for (const [order, name] of Object.entries(ORDER_LABELS)) {
        item("Preview " + name + " here · " + plural(count, "group"), () => {
          if (own) changeSelection(applySelection(selection, track.key));
          // A group ordered from its own marker still needs somewhere else to move to.
          if (own && order === "move") {
            ui.x.value = ui.z.value = "";
            openDraft({order, pick: true});
          } else openDraft({order, destination});
        });
      }
      if (track) {
        const chosen = selection.keys.includes(track.key);
        item("Select only " + track.name, () => select(track.key), true);
        item(chosen ? "Remove from selection" : "Add to selection", () => select(track.key, {toggle: true}), true);
      }
      item("Copy coordinates", () => copyCoordinates(destination), true);
      if (state.authorActive) item("Place author pin here", () => authorAt({x: at.x, y: at.y}), true);
      item("Close", () => {}, true);
      ui.menu.replaceChildren(make("p", (track ? track.name + " · " : "") + coordinates(destination.x, destination.z)), ...items);
      ui.menu.hidden = false;
      const width = ui.menu.offsetWidth || 240, height = ui.menu.offsetHeight || 320;
      ui.menu.style.left = Math.max(8, Math.min(clientX, view.innerWidth - width - 8)) + "px";
      // Leave room for the fixed mobile navigation (two rows of buttons on a phone); measured when shown.
      const nav = view.innerWidth <= 860 ? doc.getElementById("mobile-nav") : null;
      const navHeight = nav && !nav.hidden ? Number(nav.getBoundingClientRect?.().height) : 0;
      const bottom = view.innerWidth <= 860 ? (Number.isFinite(navHeight) && navHeight > 0 ? Math.ceil(navHeight) : 112) + 8 : 8;
      ui.menu.style.top = Math.max(8, Math.min(clientY, view.innerHeight - height - bottom)) + "px";
      items[0].focus({preventScroll: true});
    }

    function activate(state, key, point, mods) {
      if (!mods.toggle && !mods.add && onAssetPoint?.(point)) return;
      if (picking) {
        const track = key ? trackFor(state, key) : null;
        const destination = toWorld(track || point, state.span);
        if (!destination) return say("Choose a point inside the map.", true);
        return openDraft({destination, focus: false});
      }
      if (key) {
        return select(key, {toggle: mods.toggle || (areaMode && !mods.add), add: mods.add});
      }
      if (!areaMode && !mods.toggle && !mods.add && toWorld(point, state.span)) authorAt(point);
    }

    const modifiers = event => ({toggle: Boolean(event.ctrlKey || event.metaKey), add: Boolean(event.shiftKey)});
    const keyAt = event => event.target?.closest?.("[data-track]")?.dataset.track || "";
    const insideSvg = event => {
      const rect = svg.getBoundingClientRect();
      return event.clientX >= rect.left && event.clientX <= rect.right
        && event.clientY >= rect.top && event.clientY <= rect.bottom;
    };

    svg.addEventListener("pointerdown", event => {
      const state = sync();
      if (needsNotify) notify();
      closeMenu();
      // A second pointer means a pinch or an accident, never part of this gesture.
      if (gesture && gesture.id !== event.pointerId) return void cancelGesture();
      handledPointerAt = -Infinity;
      if (!state.ready || event.button !== 0) return;
      cancelledPointer = undefined;
      const start = pointAt(event.clientX, event.clientY);
      gesture = {id: event.pointerId, scope, key: keyAt(event), mods: modifiers(event), start, point: start,
        clientX: event.clientX, clientY: event.clientY, startX: event.clientX, startY: event.clientY,
        slop: event.pointerType === "touch" ? 10 : 4, type: "", dragging: false};
      svg.setPointerCapture?.(event.pointerId);
    });

    function startDrag(state) {
      gesture.dragging = true;
      svg.dataset.drag = "true";
      const {key, mods} = gesture;
      if (!picking && (areaMode || mods.add)) gesture.type = "box";
      else if (!picking && key && !mods.toggle && trackFor(state, key)?.group) {
        if (eligibility(state, [key], acceptedFor(scope)).groups.length) {
          gesture.type = "move";
          if (!selection.keys.includes(key)) changeSelection(applySelection(selection, key));
        } else {
          gesture.type = "pan";
          say("That group cannot take an order right now, so the map is panning.", true);
        }
      } else gesture.type = "pan";
    }

    svg.addEventListener("pointermove", event => {
      const state = sync();
      if (needsNotify) notify();
      if (!state.ready) return setPosition(null);
      const point = pointAt(event.clientX, event.clientY);
      setPosition(toWorld(point, state.span) ? point : null);
      if (!gesture || gesture.id !== event.pointerId) return;
      if (gesture.scope !== scope) return void cancelGesture();
      if (!gesture.dragging) {
        if (Math.hypot(event.clientX - gesture.startX, event.clientY - gesture.startY) <= gesture.slop) return;
        startDrag(state);
        // Changing the selection can re-enter the host, which may have cancelled the gesture.
        if (!gesture) return;
      }
      gesture.point = point;
      if (gesture.type === "pan") panBy(event.clientX - gesture.clientX, event.clientY - gesture.clientY);
      else scheduleOverlay();
      gesture.clientX = event.clientX;
      gesture.clientY = event.clientY;
    });

    svg.addEventListener("pointerup", event => {
      const state = sync();
      if (needsNotify) notify();
      if (cancelledPointer === event.pointerId) {
        cancelledPointer = undefined;
        handledPointerAt = now();
        return;
      }
      if (!gesture || gesture.id !== event.pointerId) return;
      const done = gesture;
      handledPointerAt = now();
      cancelGesture(true);
      if (!state.ready || done.scope !== scope) return;
      const point = pointAt(event.clientX, event.clientY);
      if (!done.dragging) return activate(state, done.key, point, done.mods);
      if (done.type === "box") {
        const add = done.mods.add, toggle = done.mods.toggle;
        selectMany(tracksInBox(state.tracks, done.start, point), {add, toggle});
      } else if (done.type === "move") {
        const destination = insideSvg(event) ? toWorld(point, state.span) : null;
        if (!destination) return say("Move cancelled: release inside the map.", true);
        openDraft({order: "move", destination});
      }
    });

    for (const type of ["pointercancel", "lostpointercapture"]) {
      svg.addEventListener(type, event => { if (gesture?.id === event.pointerId) cancelGesture(); });
    }
    // Releases that never reach the map must not leave a gesture armed.
    for (const type of ["pointerup", "pointercancel"]) {
      view.addEventListener(type, event => {
        if (gesture?.id === event.pointerId) cancelGesture();
        if (cancelledPointer === event.pointerId) {
          cancelledPointer = undefined;
          handledPointerAt = now();
        }
      });
    }
    view.addEventListener("blur", () => { cancelGesture(); closeMenu(); });
    view.addEventListener("resize", () => closeMenu());
    view.addEventListener("scroll", () => closeMenu(), {passive: true});
    svg.addEventListener("pointerleave", () => setPosition(null));

    // Pointer taps are handled on release because markers are redrawn between events.
    // This covers assistive technology and scripted clicks.
    svg.addEventListener("click", event => {
      if (event.detail !== 0 && now() - handledPointerAt < 700) return;
      const state = sync();
      const key = keyAt(event);
      if (state.ready && key) activate(state, key, trackFor(state, key), modifiers(event));
    });

    svg.addEventListener("contextmenu", event => {
      event.preventDefault();
      const state = sync();
      if (needsNotify) notify();
      const key = keyAt(event) || gesture?.key || "";
      // A touch long press raises this while the pointer is still down.
      if (gesture) handledPointerAt = now();
      cancelGesture();
      if (!state.ready || menu) return;
      openMenu(event.clientX, event.clientY, key, pointAt(event.clientX, event.clientY));
    });

    const mapCenter = () => {
      const rect = svg.getBoundingClientRect();
      const clientX = rect.left + rect.width / 2, clientY = rect.top + rect.height / 2;
      return {clientX, clientY, point: pointAt(clientX, clientY)};
    };

    svg.addEventListener("keydown", event => {
      const state = sync();
      if (!state.ready) return;
      const key = keyAt(event);
      if (event.key === "ContextMenu" || (event.key === "F10" && event.shiftKey)) {
        event.preventDefault();
        const {clientX, clientY, point} = mapCenter();
        openMenu(clientX, clientY, key, point);
      } else if ((event.key === "Enter" || event.key === " ") && (key || picking)) {
        event.preventDefault();
        activate(state, key, key ? trackFor(state, key) : mapCenter().point, modifiers(event));
      } else if (event.key.toLowerCase() === "a" && (event.ctrlKey || event.metaKey)) {
        event.preventDefault();
        selectMany(list(state.tracks).map(track => track.key));
      }
    });

    doc.addEventListener("keydown", event => {
      if (event.key !== "Escape") return;
      const target = event.target;
      const local = svg.contains(target) || ui.tools.contains(target);
      let handled = cancelGesture() || closeMenu(true);
      if (!handled && local) {
        if (draft || picking) {
          closeDraft();
          say("Order preview cancelled. Nothing was sent.");
          focusMap(selection.primary);
          handled = true;
        } else if (areaMode) {
          areaMode = false;
          handled = true;
        } else if (selection.keys.length) {
          changeSelection({keys: [], primary: ""});
          handled = true;
        }
        if (handled) {
          renderPanel();
          drawOverlay();
        }
      }
      if (handled) event.preventDefault();
    });

    doc.addEventListener("pointerdown", event => {
      if (menu && !ui.menu.contains(event.target)) closeMenu();
    }, true);
    ui.menu.addEventListener("focusout", event => {
      // Some browsers do not focus clicked buttons; outside pointers are handled above.
      if (event.relatedTarget && !ui.menu.contains(event.relatedTarget)) closeMenu();
    });
    ui.menu.addEventListener("keydown", event => {
      if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
      event.preventDefault();
      const buttons = [...ui.menu.querySelectorAll("button")];
      const step = event.key === "ArrowDown" ? 1 : -1;
      buttons[(buttons.indexOf(doc.activeElement) + step + buttons.length) % buttons.length]?.focus();
    });
    ui.menu.addEventListener("contextmenu", event => event.preventDefault());

    ui.area.addEventListener("click", () => {
      sync();
      areaMode = !areaMode;
      if (areaMode) closeDraft();
      renderPanel();
      drawOverlay();
    });
    ui.all.addEventListener("click", () => {
      const state = sync();
      if (state.ready) selectMany(list(state.tracks).map(track => track.key));
    });
    ui.clear.addEventListener("click", () => {
      sync();
      changeSelection({keys: [], primary: ""});
      say("Selection cleared.");
    });
    ui.destination.addEventListener("click", () => {
      if (!sync().ready) return;
      if (picking) {
        closeDraft();
        renderPanel();
        drawOverlay();
      } else {
        areaMode = false;
        openDraft({pick: true, focus: false});
      }
    });
    ui.pick.addEventListener("click", () => {
      sync();
      if (!draft) return;
      picking = !picking;
      areaMode = false;
      renderPanel();
      if (picking) {
        svg.focus?.({preventScroll: true});
        svg.scrollIntoView?.({block: "nearest"});
      }
    });
    ui.center.addEventListener("click", () => {
      const state = sync();
      const destination = state.ready && toWorld(mapCenter().point, state.span);
      if (draft && destination) openDraft({destination, focus: false});
      else if (draft) say("The map center is outside the terrain.", true);
    });
    const fieldPoint = () => ({x: ui.x.valueAsNumber, z: ui.z.valueAsNumber});
    ui.copy.addEventListener("click", () => { sync(); if (draft) copyCoordinates(fieldPoint()); });
    ui.author.addEventListener("click", () => {
      const state = sync();
      if (draft && authorAt(toProjected(fieldPoint(), state.span))) say("Author pin placed.");
    });
    for (const field of [ui.kind, ui.x, ui.z]) {
      field.addEventListener("input", () => {
        sync();
        say("");
        renderPanel();
        drawOverlay();
      });
    }
    // Only the confirm button sends; Enter in a field must not.
    ui.order.addEventListener("keydown", event => {
      if (event.key === "Enter" && event.target.tagName !== "BUTTON") event.preventDefault();
    });
    ui.cancel.addEventListener("click", () => {
      sync();
      closeDraft();
      say("Order preview cancelled. Nothing was sent.");
      renderPanel();
      drawOverlay();
      focusMap(selection.primary);
    });

    ui.order.addEventListener("submit", async event => {
      event.preventDefault();
      const state = sync();
      if (needsNotify) notify();
      if (!draft || !state.ready || pending.has(scope)) return;
      const plan = currentPlan(state);
      if (!plan.payload || draft.changed || signature(state, plan) !== draft.shown) {
        draft.changed = false;
        renderPanel();
        return say("The order changed since you reviewed it. Check it and confirm again.", true);
      }
      const gameId = state.gameId;
      const issued = {scope, generation, viewGeneration, selection: JSON.stringify(selection.keys),
        epoch: epochs.get(gameId) || 0, game: state.gameName || gameId};
      const forgotten = () => issued.generation !== generation || issued.epoch !== (epochs.get(gameId) || 0);
      const payload = plan.payload;
      const kept = {order: payload.order, destination: {x: payload.x, z: payload.z}};
      pending.set(issued.scope, payload);
      closeDraft();
      say("Sending " + ORDER_LABELS[payload.order] + " request to " + issued.game + "…");
      renderPanel();
      drawOverlay();
      let result, failure = "";
      try {
        result = await queueOrders({...payload, group_ids: [...payload.group_ids]});
      } catch (error) {
        failure = error?.message || "The order request failed.";
      }
      if (forgotten()) return;
      pending.delete(issued.scope);
      const rows = list(result?.orders);
      if (rows.length) {
        accepted.set(issued.scope, [...list(accepted.get(issued.scope)),
          ...rows.map(row => ({...row, seen: Date.now()}))]);
      }
      const message = failure ? "Order not confirmed by " + issued.game + ": " + failure + " Check receipts before retrying."
        : issued.game + " accepted " + plural(rows.length, "order") + ". Check receipts for delivery.";
      // Another game or match is on screen: report only when this one is shown again.
      if (scopeKey(stateNow()) !== issued.scope) {
        notices.set(issued.scope, {message, error: Boolean(failure)});
        return refresh();
      }
      sync();
      if (failure && !draft && issued.viewGeneration === viewGeneration && issued.selection === JSON.stringify(selection.keys)) {
        openDraft({...kept, focus: false});
      }
      say(message, Boolean(failure));
      renderPanel();
      drawOverlay();
      scheduleDraw();
      try {
        await refreshOrders();
      } catch {
        if (!forgotten() && scope === issued.scope) say(message + " Receipts could not be refreshed.", true);
      }
      if (!forgotten()) refresh();
    });

    refresh();
    return Object.freeze({
      isSelected: key => selection.keys.includes(key),
      select,
      reset,
      refresh,
      drawOverlay,
    });
  }

  const api = Object.freeze({mount});
  globalThis.AIWarTacticalMap = api;
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {
      MAX_QUEUED, PATROL_PAD, ORDER_LABELS, mount, scopeKey, toWorld, toProjected, destinationProblem, liveFor,
      receiptsFor, eligibility, planOrder, confirmationText, applySelection, tracksInBox,
    };
  }
})();
