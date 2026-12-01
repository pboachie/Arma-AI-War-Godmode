// Match Director panel and public overlay for the universal dashboard.
"use strict";
(() => {
  const STALE_AFTER = 75;
  const array = value => Array.isArray(value) ? value : [];
  const clean = (value, length = 180) => typeof value === "string" ? value.trim().slice(0, length) : "";
  const label = value => clean(value).replace(/_/g, " ");
  const freshness = age => !Number.isFinite(age) ? "waiting" : age >= STALE_AFTER ? "stale" : "live";
  const mapName = id => id === "arland" ? "Arland" : id === "everon" ? "Everon" : "";
  function projectMeters(east, north, extent) {
    if (!extent || ![east, north].every(Number.isFinite) || east < extent.min_x || east > extent.max_x
        || north < extent.min_z || north > extent.max_z) return null;
    return {x: east - extent.min_x, y: extent.max_z - north};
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

  // directorView reaches terrain-mismatch only after the Director read, the game report, the
  // runtime's session and terrain and the calibrated scope all checked out: the runtime is live for
  // this match and only the selected map differs, so its `live` is hidden. Not "uncalibrated": the
  // Director refuses an uncalibrated report (MatchDirector.can_observe), so a runtime shown there is
  // left over from an earlier read.
  const directorRuntimeStates = new Set(["live", "terrain-mismatch"]);

  // The pill says what the Director is doing, not only what it is set to. The saved mode acts only
  // while a negotiated Director runtime is live (a stock Conflict match with Dynamic World). Takes a
  // directorView result, or the fleet's director scalars, where `live` is a boolean.
  function directorStatus(view) {
    const mode = view?.mode;
    if (!directorEnum(directorModes, mode)) return {text: "Mode unavailable", state: "waiting"};
    if (mode === "off") return {text: "Off", state: "off"};
    const name = directorModes[mode].name;
    const runtime = view.live;
    const live = runtime === true || directorRuntimeStates.has(view.state)
      || (typeof runtime === "object" && runtime !== null && !Array.isArray(runtime));
    return live ? {text: name + " · live", state: "live"} : {text: "Set to " + name + " · no live Director", state: "stale"};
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


  function mount({getState, request, scheduleDraw, showStatus, node, svgNode}) {
    const byId = id => document.getElementById(id);
    let director, content, directorReceipt, directorExpiry, directorLoading, directorError, busy;
    let directorModeChoice = "", directorGroupScope = "", gameId = "", serial = 0;
    const wantsDirector = () => getState().visible || byId("show-director").checked;
    const bounds = () => ({min_x: 0, min_z: 0, max_x: getState().span, max_z: getState().span});
    // A custom Core scenario (AI War - Everon, Relay Rush) reports a native map scope and never a
    // Dynamic World one. The host passes the game snapshot's native_map_scope as `nativeScope`.
    const nativeScenario = () => {
      const context = getState();
      return !context.scope && typeof context.nativeScope === "object" && context.nativeScope !== null;
    };
    const currentDirector = () => {
      const context = getState();
      return directorView(director, {scope: context.scope, terrain: context.terrainId, age: context.age,
        offline: context.offline, fetchedAge: Number.isFinite(directorReceipt) ? (performance.now() - directorReceipt) / 1000 : 0});
    };

    function reset() {
      serial++;
      director = content = directorReceipt = directorLoading = directorError = busy = undefined;
      directorModeChoice = directorGroupScope = gameId = "";
      clearTimeout(directorExpiry);
      byId("director-layer").replaceChildren();
      showStatus("", false, "director-status");
      renderDirector();
    }

    function sync() {
      const context = getState();
      if (gameId !== context.gameId) {
        reset();
        gameId = context.gameId;
      }
      if (wantsDirector()) renderDirector();
    }

    async function refresh(force = false) {
      sync();
      if (!gameId || !getState().configured || !wantsDirector() || (directorLoading && !force)) return;
      const attempt = ++serial;
      directorLoading = true;
      if (!director) renderDirector();
      const read = path => request(path).catch(() => null);
      const [data, publicContent] = await Promise.all([read("director"), read("content")]);
      if (attempt !== serial || gameId !== getState().gameId) return;
      const next = readDirector(data);
      if (next?.mode !== director?.mode) directorModeChoice = "";
      directorLoading = false;
      directorError = !next;
      director = next;
      content = publicContent;
      directorReceipt = next ? performance.now() : undefined;
      renderDirector();
    }

    async function performDirectorAction(action, fields) {
      const target = getState();
      if (!target.visible || !target.configured || busy) return;
      const payload = directorAction(currentDirector(), action, fields);
      if (!payload) return;
      const run = busy = {};
      renderDirector();
      showStatus("Sending Director request to " + target.gameName + "…", false, "director-status");
      const current = () => busy === run && gameId === target.gameId && gameId === getState().gameId;
      try {
        await request("director-action", "POST", payload);
        if (!current()) return;
        if (action === "set_mode") directorModeChoice = "";
        showStatus(action === "set_mode" ? "Mode request accepted by middleware."
          : "Request accepted. Check the outcomes for a game receipt.", false, "director-status");
      } catch (error) {
        if (current()) showStatus(error.message, true, "director-status");
      } finally {
        if (current()) {
          busy = undefined;
          await refresh(true);
        }
      }
    }
    const directorGroupFields = live => ({
      session_id: live?.session_id, group_id: byId("director-group").value, ttl_s: byId("director-ttl").valueAsNumber,
    });

    function renderDirectorControls(current) {
      const mode = byId("director-mode");
      const choice = directorModeChoice || current.mode || "off";
      const writing = Boolean(busy);
      mode.value = choice;
      mode.disabled = !current.mode || writing;
      const status = directorStatus(current);
      const pill = byId("director-current-mode");
      pill.textContent = status.text;
      pill.dataset.state = status.state;
      byId("director-mode-help").textContent = directorModes[choice].help
        + (status.state === "live" || choice === "off" ? "" : " It has an effect only while a compatible match is connected.");
      byId("director-set-mode").disabled = writing || !directorAction(current, "set_mode", {mode: choice});
      byId("director-pause").disabled = writing || !directorAction(current, "set_mode", {mode: "off"});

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
      group.disabled = !current.groups.length || writing;
      const selected = current.groups.find(row => row.group_id === group.value);
      const groupDetails = selected ? [selected.role || "No reported role", selected.state,
        selected.role && selected.seconds_remaining !== null ? Math.ceil(selected.seconds_remaining) + "s remaining" : ""].filter(Boolean).join(" · ") : "";
      const groupNote = !groupSupported ? "This game does not report manual reserve support."
        : !directorWriteMode(current.mode) ? "Director reserve and release require Assist or Auto." : "";
      byId("director-group-detail").textContent = [groupDetails, groupNote].filter(Boolean).join(" · ");
      const fields = directorGroupFields(current.live);
      byId("director-ttl").disabled = !selected || Boolean(groupNote) || writing;
      byId("director-reserve").disabled = writing || !directorAction(current, "reserve", fields);
      byId("director-release").disabled = writing || !directorAction(current, "release", fields);
    }

    function renderDirector() {
      const current = currentDirector();
      const context = byId("director-context"), age = getState().age;
      const last = Number.isFinite(age) ? " · SITREP " + Math.floor(age) + "s ago" : "";
      const notes = {
        unavailable: directorLoading ? "Loading Director settings…" : directorError ? "Director data unavailable." : "Waiting for Director settings.",
        "director-stale": "Director data is stale. Refresh to check the current match.",
        offline: "Game telemetry is unavailable.",
        waiting: "Waiting for a game report.",
        stale: "Game telemetry is stale" + last + ".",
        unnegotiated: nativeScenario()
          ? "The Match Director does not run in this scenario. Opening readiness is handled by the Core runtime; see Readiness."
          : "No live match has negotiated the Director.",
        "session-mismatch": "The Director and latest game report do not match.",
        uncalibrated: "Live reports are hidden because the game terrain bounds do not match.",
        "terrain-mismatch": "Select " + (mapName(director?.live?.terrain_id) || director?.live?.terrain_id || "the live terrain") + " to see the live report.",
        live: current.live ? (mapName(current.live.terrain_id) || current.live.terrain_id) + " · Conflict" + last : "",
      };
      context.textContent = notes[current.state];
      byId("director-target").textContent = getState().gameName ? "Controls apply to " + getState().gameName : "";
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
          approve.disabled = Boolean(busy);
          approve.dataset.approveProposal = proposal.id;
          approve.setAttribute("aria-label", "Approve " + (proposal.label || "Director suggestion"));
          const fields = {session_id: current.live.session_id, proposal_id: proposal.id};
          approve.addEventListener("click", () => performDirectorAction("approve", fields));
          card.append(approve);
        }
        return card;
      }));
      if (approvalFocus && getState().visible) {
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
      if (!byId("show-director").checked || !getState().ready) return;
      const {sectors, progress} = directorMapItems(currentDirector(), content, bounds());
      const mpp = getState().metersPerPixel;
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

    byId("director-mode").addEventListener("change", event => {
      directorModeChoice = directorEnum(directorModes, event.target.value) ? event.target.value : "";
      renderDirectorControls(currentDirector());
    });
    byId("director-mode-form").addEventListener("submit", event => {
      event.preventDefault();
      void performDirectorAction("set_mode", {mode: byId("director-mode").value});
    });
    byId("director-pause").addEventListener("click", () => { void performDirectorAction("set_mode", {mode: "off"}); });
    for (const id of ["director-group", "director-ttl"]) {
      byId(id).addEventListener("input", () => renderDirectorControls(currentDirector()));
    }
    byId("director-group-form").addEventListener("submit", event => {
      event.preventDefault();
      void performDirectorAction("reserve", directorGroupFields(currentDirector().live));
    });
    byId("director-release").addEventListener("click", () => {
      void performDirectorAction("release", directorGroupFields(currentDirector().live));
    });
    byId("show-director").addEventListener("change", () => { void refresh(); });
    return {reset, sync, refresh, draw: drawDirectorMap};
  }

  const api = {mount, readDirector, directorView, directorStatus, directorAction, directorMapItems};
  globalThis.AIWarDashboardDirector = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
