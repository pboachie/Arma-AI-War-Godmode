// Dynamic World authoring for the single dashboard. It never talks to the network
// itself: the host's request() scopes every call to the selected game.
(() => {
  "use strict";
  const SUPPORTED = Object.freeze({arland: "Arland", everon: "Everon"});
  const SECRET = "hidden_discovery";
  const FIELDS = {
    kind: "draft-kind", faction: "draft-faction", title: "draft-title", briefing: "draft-briefing",
    x: "draft-x", z: "draft-z", radius_m: "draft-radius", duration_s: "draft-duration", timeout_s: "draft-timeout",
  };
  const NUMERIC = new Set(["x", "z", "radius_m", "duration_s", "timeout_s"]);
  const DEFAULTS = Object.freeze({kind: "hold_zone", faction: "US", radius_m: 25, duration_s: 30, timeout_s: 900});

  const array = value => Array.isArray(value) ? value : [];
  const clean = (value, length = 180) => typeof value === "string" ? value.trim().slice(0, length) : "";
  const label = value => clean(value).replace(/_/g, " ");
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
  const round = value => Math.round(value * 10) / 10;

  // Canonical SVG space is 0..span with north up: x = east, y = span - north.
  function toSvg(east, north, span) {
    if (![east, north, span].every(Number.isFinite) || span <= 0
        || east < 0 || east > span || north < 0 || north > span) return null;
    return {x: east, y: span - north};
  }

  function toWorld(point, span) {
    return toSvg(point?.x, span - point?.y, span) ? {east: point.x, north: span - point.y} : null;
  }

  function contentLabel(draft, live) {
    const status = draft.delivery?.state;
    if (status === "queued" || status === "sent") return "Queued · awaiting game";
    if (draft.stage) return "Staged for next match";
    if (status === "rejected") return "Game rejected";
    if (draft.runtime && live?.terrain_id === draft.terrain_id) {
      if (draft.runtime.state === "hidden") return "Armed · hidden";
      if (draft.runtime.state === "active") return "Active · " + draft.runtime.progress_pct + "%";
      if (draft.runtime.state === "completed" && draft.node.kind === SECRET) return "Discovered";
      return draft.runtime.state[0].toUpperCase() + draft.runtime.state.slice(1);
    }
    if (status === "stale") return "Stale · not confirmed";
    if (status === "applied") return draft.delivery.session_id === live?.session_id ? "Applied" : "Applied · previous report";
    return "Draft";
  }

  function mount({svg, getState, request, scheduleDraw, centerOn}) {
    const doc = svg.ownerDocument;
    const byId = id => {
      const element = doc.getElementById(id);
      if (!element) throw new Error("Author markup is missing #" + id);
      return element;
    };
    const layer = byId("author-layer");
    const fieldset = byId("author-fields");
    const secrets = byId("show-secrets");
    const secretKind = byId("secret-kind");
    const kindInput = byId("draft-kind");
    const list = byId("draft-list");
    const actions = byId("author-actions");

    const node = (tag, value = "", className = "") => {
      const result = doc.createElement(tag);
      result.textContent = value;
      if (className) result.className = className;
      return result;
    };
    const svgNode = (tag, attributes = {}) => {
      const result = doc.createElementNS("http://www.w3.org/2000/svg", tag);
      for (const [name, value] of Object.entries(attributes)) result.setAttribute(name, String(value));
      return result;
    };

    // scope: what the DOM currently belongs to. epoch invalidates writes on a game or
    // terrain change; formSerial when the form moves on; contentSerial for reads.
    let scope = {gameId: "", terrainId: "", active: false};
    let epoch = 0, formSerial = 0, contentSerial = 0, busy;
    let content, authorId = "", authorRevision = 0, authorDirty = false, formPrivate = false;

    const state = () => getState() || {};
    const scopeKey = s => (s.gameId || "") + "|" + (s.terrainId || "");
    const inScope = s => scopeKey(s) === scope.gameId + "|" + scope.terrainId;
    const supported = s => Object.hasOwn(SUPPORTED, s.terrainId || "");
    const inAuthor = (s = state()) => Boolean(s.active && s.ready && s.gameId && inScope(s) && supported(s) && s.span > 0);
    const isBusy = s => Boolean(busy && busy.key === scopeKey(s));
    const privateLayer = () => Boolean(state().active && secrets.checked);

    const localDrafts = () => {
      const s = state();
      if (!inScope(s)) return [];
      return array(content?.drafts).filter(draft => draft?.node && draft.terrain_id === s.terrainId
        && (draft.node.kind !== SECRET || privateLayer()));
    };
    const selectedDraft = () => localDrafts().find(draft => draft.node_id === authorId);
    const liveMatch = s => Boolean(content?.live?.calibrated && content.live.terrain_id === s.terrainId);
    // Live writes need the host's fresh snapshot and the content view to agree on one session.
    const compatible = (s = state()) => Boolean(inAuthor(s) && s.canActivate && liveMatch(s)
      && s.sessionId && content.live.session_id === s.sessionId);
    const pendingDraft = draft => ["queued", "sent"].includes(draft?.delivery?.state);
    const runningDraft = draft => ["active", "hidden"].includes(draft?.runtime?.state);
    const lockedDraft = draft => Boolean(draft?.stage || pendingDraft(draft) || runningDraft(draft)
      || (!draft?.runtime && draft?.delivery?.state === "applied" && draft.delivery.action === "activate"
        && draft.delivery.session_id === content?.live?.session_id));

    function showStatus(message, error = false) {
      const status = byId("author-status");
      status.textContent = message;
      status.dataset.error = String(error);
    }

    function authorValues() {
      return Object.fromEntries(Object.entries(FIELDS).map(([field, id]) => {
        const input = byId(id);
        return [field, NUMERIC.has(field) ? input.valueAsNumber : input.value.trim().replace(/\s+/g, " ")];
      }));
    }

    function fillAuthor(values) {
      for (const [field, id] of Object.entries(FIELDS)) byId(id).value = String(values[field] ?? "");
      formPrivate = values.kind === SECRET;
    }

    function resetAuthor() {
      authorId = "";
      authorRevision = 0;
      authorDirty = false;
      formSerial++;
      fillAuthor(DEFAULTS);
      showStatus("");
    }

    function clearLists() {
      layer.replaceChildren();
      list.replaceChildren();
      actions.replaceChildren();
    }

    function hidePrivate() {
      const secretForm = formPrivate || kindInput.value === SECRET;
      if (secrets.checked || secretForm) formSerial++;
      secrets.checked = false;
      secretKind.disabled = true;
      contentSerial++; // Discard any in-flight private response.
      if (content) content = {...content, drafts: array(content.drafts).filter(draft => draft?.node?.kind !== SECRET)};
      if (secretForm) resetAuthor();
      clearLists();
    }

    function wipe() {
      epoch++;
      contentSerial++;
      busy = undefined;
      content = undefined;
      secrets.checked = false;
      secretKind.disabled = true;
      resetAuthor();
      clearLists();
      svg.dataset.authorPlace = "false";
    }

    function reset() {
      wipe();
      scope = {gameId: "", terrainId: "", active: false};
      fieldset.disabled = true;
      byId("new-draft").disabled = true;
      byId("suggest-draft").disabled = true;
      byId("draft-empty").hidden = false;
      byId("author-write-game").textContent = "No write target.";
      byId("author-context").textContent = "Select a game and terrain to start a draft.";
    }

    // Returns true when what is on screen needs a new content read.
    function reconcile() {
      const s = state();
      const gameId = s.gameId || "", terrainId = s.terrainId || "", active = Boolean(s.active);
      let stale = active && !scope.active;
      if (gameId !== scope.gameId) {
        wipe();
        stale = true;
      } else if (terrainId !== scope.terrainId) {
        epoch++;
        busy = undefined;
        hidePrivate();
        resetAuthor();
        stale = true;
      }
      if (!active && scope.active) hidePrivate();
      scope = {gameId, terrainId, active};
      return stale;
    }

    function contextText(s, conflict) {
      if (!s.gameId) return "Select a game to author drafts.";
      if (!s.terrainId) return "Select a terrain to start a draft.";
      if (!supported(s)) return "Authoring supports Everon and Arland only.";
      const name = clean(s.terrainName, 80) || SUPPORTED[s.terrainId];
      if (!s.ready || !(s.span > 0)) return "Waiting for the calibrated " + name + " map before drafts can be placed.";
      if (conflict) return "This draft changed. Select it again to load the latest revision.";
      if (authorDirty) return "Unsaved placement. Save the draft before staging or activating it.";
      if (compatible(s)) return name + " · live match ready for authored content.";
      const live = content?.live;
      if (live && live.terrain_id !== s.terrainId) {
        return "Live match on " + (SUPPORTED[live.terrain_id] || clean(live.terrain_id, 64))
          + ". This map can stage drafts but cannot push live.";
      }
      if (live && !live.calibrated) return "The game reports different terrain bounds. Live placement is disabled.";
      return name + " · plan the next match. Live activation needs a fresh, matching Dynamic World session.";
    }

    function renderControls() {
      const s = state();
      const here = inAuthor(s);
      const draft = selectedDraft();
      const waiting = isBusy(s);
      const conflict = Boolean(here && authorId && (!draft || draft.draft_revision !== authorRevision));
      const canEdit = here && !waiting && !conflict && !lockedDraft(draft);
      fieldset.disabled = !canEdit;
      byId("new-draft").disabled = !here || waiting;
      secretKind.disabled = !privateLayer();
      byId("suggest-draft").disabled = !canEdit || !Number.isFinite(byId("draft-x").valueAsNumber)
        || !Number.isFinite(byId("draft-z").valueAsNumber);
      svg.dataset.authorPlace = String(canEdit);
      const target = s.gameId
        ? "Writes go to " + (clean(s.gameName, 120) || s.gameId) + " · " + s.gameId
          + (s.terrainId ? " · " + (clean(s.terrainName, 80) || s.terrainId) : "")
        : "No write target.";
      const targetLine = byId("author-write-game");
      // A live region: rewriting it unchanged would re-announce it on every poll.
      if (targetLine.textContent !== target) targetLine.textContent = target;
      byId("author-context").textContent = contextText(s, conflict);

      const focused = doc.activeElement?.dataset?.authorAction;
      actions.replaceChildren();
      if (!here || !draft || conflict || pendingDraft(draft)) return;
      const button = (caption, action, disabled) => {
        const control = node("button", caption);
        control.type = "button";
        control.disabled = Boolean(disabled || waiting);
        control.dataset.authorAction = action;
        control.addEventListener("click", () => performDraftAction(draft, action));
        actions.append(control);
        if (!control.disabled && focused === action) control.focus({preventScroll: true});
      };
      if (draft.stage) button("Unstage", "unstage");
      else if (lockedDraft(draft)) button("Cancel live", "cancel", !compatible(s) || !runningDraft(draft));
      else {
        const used = draft.runtime || (draft.delivery?.session_id === content?.live?.session_id
          && draft.delivery && draft.delivery.state !== "rejected");
        button("Stage for next match", "stage", authorDirty);
        button("Activate live", "activate", authorDirty || !compatible(s) || used);
        button("Delete draft", "delete");
      }
    }

    function renderAuthor() {
      renderControls();
      const drafts = inAuthor() ? localDrafts() : [];
      const focused = doc.activeElement?.dataset?.draft;
      let refocus;
      list.replaceChildren(...drafts.map(draft => {
        const row = node("li");
        const open = node("button", draft.node.title);
        open.type = "button";
        open.dataset.draft = draft.node_id;
        open.setAttribute("aria-pressed", String(draft.node_id === authorId));
        open.addEventListener("click", () => selectDraft(draft.node_id));
        if (focused === draft.node_id) refocus = open;
        const reason = ["rejected", "stale"].includes(draft.delivery?.state) ? label(draft.delivery.reason) : "";
        row.append(open, node("p", [contentLabel(draft, content?.live), reason].filter(Boolean).join(" · "), "meta"));
        return row;
      }));
      refocus?.focus({preventScroll: true});
      byId("draft-empty").hidden = Boolean(drafts.length);
      scheduleDraw();
    }

    function selectDraft(id) {
      const draft = inAuthor() && localDrafts().find(item => item.node_id === id);
      if (!draft) return;
      authorId = draft.node_id;
      authorRevision = draft.draft_revision;
      authorDirty = false;
      formSerial++;
      fillAuthor(draft.node);
      showStatus("");
      const point = toSvg(draft.node.x, draft.node.z, state().span);
      if (point) centerOn(point);
      renderAuthor();
    }

    function place(point) {
      if (!inAuthor()) return false;
      renderControls(); // The map may have become ready since the last sync.
      if (fieldset.disabled) return false;
      const world = toWorld(point, state().span);
      if (!world) return false;
      byId("draft-x").value = String(round(world.east));
      byId("draft-z").value = String(round(world.north));
      authorDirty = true;
      renderControls();
      scheduleDraw();
      return true;
    }

    // Paint only: the host calls this inside its animation frame.
    function draw() {
      layer.replaceChildren();
      const s = state();
      if (!inAuthor(s)) return;
      const pinRadius = 4.5 * (s.metersPerPixel > 0 ? s.metersPerPixel : 1);
      const append = (definition, tag, editing) => {
        if (definition.kind === SECRET && !privateLayer()) return;
        const point = toSvg(definition.x, definition.z, s.span);
        if (!point || !Number.isFinite(definition.radius_m)) return;
        const types = (definition.kind === SECRET ? " secret" : "") + (editing ? " editing" : "");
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

    async function loadContent() {
      if (!inAuthor()) return;
      const attempt = ++contentSerial, run = epoch, includeSecrets = privateLayer();
      const current = () => attempt === contentSerial && run === epoch && inScope(state()) && state().active
        && includeSecrets === privateLayer();
      try {
        const value = await request(includeSecrets ? "secrets" : "content", "GET");
        if (!current() || !value) return;
        content = value;
      } catch (error) {
        if (!current()) return;
        if (content) content = {...content, live: null};
        showStatus(error.message, true);
      }
      renderAuthor();
    }

    async function write(action, payload, done) {
      const s = state();
      if (!inAuthor(s) || isBusy(s)) return;
      const token = {key: scopeKey(s)};
      const run = formSerial, scopeRun = epoch;
      const sameScope = () => scopeRun === epoch && inScope(state());
      const current = () => sameScope() && state().active && run === formSerial;
      busy = token;
      renderControls();
      try {
        const result = await request(action, "POST", payload);
        if (current() && result) done(result);
        if (sameScope() && action !== "suggest") await loadContent();
      } catch (error) {
        if (current()) showStatus(error.message, true);
      } finally {
        if (busy === token) busy = undefined;
        if (sameScope() && state().active) renderAuthor();
      }
    }

    function performDraftAction(draft, action) {
      const s = state();
      if (!inAuthor(s) || draft.terrain_id !== s.terrainId) return;
      const live = action === "activate" || action === "cancel";
      if (live && !compatible(s)) {
        renderControls();
        showStatus("Live changes need a fresh, matching game session.", true);
        return;
      }
      return write("action", {terrain_id: draft.terrain_id, node_id: draft.node_id,
        draft_revision: draft.draft_revision, action, session_id: live ? content.live.session_id : null}, result => {
        if (result.status === "deleted") resetAuthor();
        const messages = {queued: "Queued. Waiting for the game to confirm.", staged: "Staged for the next matching session.",
          draft: "Removed from next-match staging.", deleted: "Draft deleted."};
        showStatus(messages[result.status] || "");
      });
    }

    secrets.addEventListener("change", () => {
      if (!secrets.checked) hidePrivate();
      renderAuthor();
      return loadContent();
    });
    byId("new-draft").addEventListener("click", () => {
      if (!inAuthor()) return;
      resetAuthor();
      renderAuthor();
    });
    byId("author-form").addEventListener("input", event => {
      if (!authorId && event.target.id === "draft-kind") {
        const secret = event.target.value === SECRET;
        byId("draft-radius").value = String(secret ? 10 : 25);
        byId("draft-duration").value = String(secret ? 6 : 30);
        byId("draft-timeout").value = String(secret ? 1800 : 900);
      }
      if (kindInput.value === SECRET) formPrivate = true;
      authorDirty = true;
      renderControls();
      scheduleDraw();
    });
    byId("author-form").addEventListener("submit", event => {
      event.preventDefault();
      if (!inAuthor() || fieldset.disabled) return;
      const fields = authorValues();
      if (fields.kind === SECRET && !privateLayer()) return;
      return write("drafts", {terrain_id: state().terrainId, node_id: authorId || null,
        draft_revision: authorRevision, node: fields}, result => {
        authorId = result.node_id;
        authorRevision = result.draft_revision;
        authorDirty = false;
        fillAuthor(result.node);
        showStatus("Draft saved. You can stage it or activate it in a matching live match.");
      });
    });
    byId("suggest-draft").addEventListener("click", () => {
      if (!inAuthor() || fieldset.disabled) return;
      const {kind, faction, x, z} = authorValues();
      if (!Number.isFinite(x) || !Number.isFinite(z) || (kind === SECRET && !privateLayer())) return;
      return write("suggest", {terrain_id: state().terrainId, kind, faction, x, z}, result => {
        fillAuthor(result.node);
        authorDirty = true;
        showStatus("Suggested draft. Review the pin and wording before saving.");
        scheduleDraw();
      });
    });

    reset();

    return Object.freeze({
      place,
      draw,
      reset,
      sync() {
        const stale = reconcile();
        renderAuthor();
        return stale || !content ? loadContent() : Promise.resolve();
      },
      refresh() {
        reconcile();
        renderAuthor();
        return loadContent();
      },
    });
  }

  const api = Object.freeze({mount, contentLabel, toSvg, toWorld});
  globalThis.AIWarDashboardAuthor = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
