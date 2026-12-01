"""The readiness report/operation exchange for one game process.

The HTTP owner authenticates and serializes reports, and passes the exact single
query flag and bridge pickup id. ``observe`` must not be called for a skipped or
superseded report. ``attach_reply`` is also usable on every bare 200 return path.
Neither method performs network I/O or creates a model client.
"""

from __future__ import annotations

import json
import math
import re
import time
from copy import deepcopy
from dataclasses import asdict, astuple, dataclass, field, fields, replace
from itertools import islice, product
from pathlib import Path
from threading import RLock
from uuid import uuid4

import opening_wire as wire
from opening_census import CensusError, OpeningCensus, Verdict, parse_frame, relay_anchor_points
from opening_learner import ONE, EpisodeSummary, OpeningLearner, wire_plan_signature
from opening_planner import Facts, OpeningPlan, PlannerPolicy, candidate_probes, check_plan, sample_opening
from opening_profiles import Check, evaluate, health_scalars, reset_memory
from terrain_atlas import PrivateData, load_atlas, load_private


MODES = ("off", "observe", "maintain", "full")
STAND_DOWN_S = 120
REFILL_S = 600
REFILL_INTERVAL_S = 3600
REPORT_GAP_S = 90
STALE_S = 75
WINDOW_S = 900
MAX_ATTEMPTS = 3
MAX_OUTCOME_GAPS = 64
RETRY_S = 60
REPLY_CHARS = 131_072
TIERS = {"ai_war_everon": (8, 12, 24, 40), "conflict": (6, 14, 28, 44), "relay_rush": (4, 4, 8, 12)}
CONTEXTS = frozenset({("everon", "ai_war_everon"), ("everon", "relay_rush"), ("arland", "conflict")})
HOSTILE = (14, 32, 70, 120)
FAILED_ROWS = frozenset({"rejected", "retired", "blocked"})
UNCOUNTED = frozenset({"withdrawn", "legacy"})
_CODE = re.compile(r"[a-z0-9_]{1,40}\Z")
_SESSION = re.compile(r"[A-Za-z0-9_-]{8,64}\Z")  # Core mints core_<UUID>; keep the wire's accepted syntax
_INSTANCE = re.compile(r"[A-Za-z0-9_-]{16,64}\Z")
_OP = re.compile(r"[0-9a-f]{32}\Z")
_HEADER = frozenset({"version", "session_id", "outcome_ack", "want_facts", "sites"})


class ExchangeError(Exception):
    def __init__(self, status: int, reason: str):
        self.status, self.reason = status, reason
        super().__init__(reason)


@dataclass(frozen=True)
class ExchangeResult:
    sync: dict | None = None
    rows: list[dict] | None = None
    zones: list[dict] | None = None
    facts: Facts | None = None
    runtime_live: bool = False
    starter_objective: Verdict | None = None
    starter_alternates: tuple[Verdict, ...] = ()
    route_hostile_sites: frozenset[str] = frozenset()
    side_op_sites: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    keeper_points: tuple[tuple[float, float], ...] = ()
    _reply_scope: object | None = field(default=None, repr=False, compare=False)


def _token(value, pattern):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _count(value):
    return type(value) is int and 0 <= value <= wire.INT32_MAX


def _timestamp(value):
    return type(value) in (int, float) and 0 <= value < 1e12


def _valid_gaps(gaps, ack):
    if not isinstance(gaps, list) or len(gaps) > MAX_OUTCOME_GAPS:
        return False
    cursor = ack
    for lo, hi in gaps:
        if not (_count(lo) and _count(hi) and cursor < lo <= hi):
            return False
        cursor = hi
    return True


def _row(raw):
    return wire.WireRow(**raw)


def _policy_from_op(operation):
    return wire.PolicySettings(**{f.name: operation["body"][f.name] for f in fields(wire.PolicySettings)})


def _restore_op(session, op):
    """Rebuild instead of trusting a saved dict as a game payload."""
    body = op["body"]
    action, revision, oid = body["action"], body["revision"], body["operation_id"]
    header = wire.sync_header(session, 0, want_facts=False, sites=False)
    if action == "policy":
        zones = []
        for item in op["zones"]:
            x, z = (float(v) if "." in v else int(v) for v in item["pos"].split(","))
            zones.append(wire.Zone(item["kind"], x, z, int(item["r"])))
        expected, actual = wire.policy_operation(header, revision, oid, _policy_from_op(op), zones)
        if actual != op["zones"]:
            raise ValueError("zones")
    elif action == "plan":
        plan = wire.WirePlan(*(body[k] for k in ("plan_id", "census_digest", "us_hq", "objective_site", "theme",
                                                "episode_kind")), tuple(map(_row, op["native_rows"])), body["soldiers"])
        expected, actual = wire.plan_operation(header, revision, oid, plan)
        if actual != op["rows"]:
            raise ValueError("rows")
        decision = op["decision"]
        if (not isinstance(decision, dict) or decision.get("theme") != body["theme"]
                or decision.get("source") not in ("rules", "operator", "fallback")
                or not _token(decision.get("signature"), _OP) or op.get("mode") not in ("maintain", "full")
                or type(decision.get("pi")) is not int or not -1 <= decision["pi"] <= ONE
                or type(decision.get("utc_bucket")) is not int or not 0 <= decision["utc_bucket"] <= 3
                or not _count(decision.get("denied"))):
            raise ValueError("decision")
        contact_keys = {"first_contact_row", "first_contact_site"} & decision.keys()
        if contact_keys and not any(r.tier == 0 and r.order != "park" and
                (r.row, r.site_id) == (decision.get("first_contact_row"), decision.get("first_contact_site"))
                for r in plan.rows):
            raise ValueError("decision")
    else:
        expected = wire.simple_operation(header, revision, oid, action)
    if body != {k: v for k, v in expected.items() if k not in _HEADER} or not _timestamp(op["at"]):
        raise ValueError("operation")


def _valid_mode(doc):
    return (doc.get("schema") == 1 and doc.get("mode") in MODES and doc.get("source") in ("env", "dashboard")
            and _count(doc.get("revision")) and _timestamp(doc.get("set_at"))
            and type(doc.get("stood_down")) is bool
            and (not doc["stood_down"] or doc["mode"] == "off")
            and (doc.get("intent") is None or (isinstance(doc["intent"], dict)
                 and doc["intent"].get("kind") in ("operator", "clear")
                 and _token(doc["intent"].get("session"), _SESSION))))


def _valid_outbox(doc):
    try:
        if doc.get("schema") != 1 or set(doc) != {"schema", "active", "retired"} or len(doc["retired"]) > 64:
            return False
        active = doc["active"]
        keys = ("session", "terrain", "scenario", "draw", "revision", "episode", "ack", "plan_id")
        for rec in (*doc["retired"], *((active,) if active is not None else ())):
            sid, terrain, scenario, draw, rev, ep, ack, pid = (rec[k] for k in keys)
            if not (_token(sid, _SESSION) and _token(terrain, _CODE) and _token(scenario, _CODE)
                    and (not draw or _token(draw.lower(), _CODE)) and all(map(_count, (rev, ep, ack)))
                    and (pid == "" or _token(pid, _OP))):
                return False
        if active is not None:
            if (not _token(active["instance"], _INSTANCE) or not isinstance(active["old_instances"], list)
                    or len(active["old_instances"]) > 32 or not all(_token(v, _INSTANCE) for v in active["old_instances"])):
                return False
            if not all(_count(active[k]) for k in ("drops", "outcome_seq")) or not all(
                    _count(active[k]) or active[k] == -1 for k in ("intent_rev", "redressed", "closed")):
                return False
            if not _valid_gaps(active.get("outcome_gaps", []), active["ack"]):
                return False
            for key in ("pending", "plan", "policy"):
                if active[key] is not None:
                    _restore_op(active["session"], active[key])
                    if key != "pending" and active[key]["body"]["action"] != key:
                        return False
            receipt = active["receipt"]
            if receipt is not None and (receipt["action"] not in ("policy", "plan", "clear", "stand_down")
                    or receipt["state"] not in ("applied", "rejected", "stale") or not _timestamp(receipt["at"])):
                return False
            if active["last_refill"] is not None and not _timestamp(active["last_refill"]):
                return False
            if not isinstance(active["attempts"], dict) or len(active["attempts"]) > 8 or any(
                not _count(item["n"]) or item["n"] > MAX_ATTEMPTS or not _timestamp(item["at"])
                or not isinstance(item["token"], list)
                for item in active["attempts"].values()
            ):
                return False
        return True
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


class OpeningExchange:
    def __init__(self, state_dir: Path, read_json, write_json, *, mode: str, ledger_mode: str, late_scale: bool,
                 clear_wire: bool, census: OpeningCensus, learner: OpeningLearner, atlas_loader=load_atlas,
                 private_loader=load_private, clock=time.time) -> None:
        if mode not in MODES or ledger_mode not in ("observe", "guard", "enforce"):
            raise ValueError("invalid opening or ledger mode")
        root = Path(state_dir)
        self._dir = root if root.name == "opening_state" else root / "opening_state"
        self._read, self._write, self._clock = read_json, write_json, clock
        self._ledger_mode, self._late_scale, self._clear_wire = ledger_mode, late_scale, clear_wire
        self.census, self.learner = census, learner
        self._atlas_loader, self._private_loader = atlas_loader, private_loader
        self._lock = RLock()
        self._faults: dict[str, str] = {}
        self._mode = self._load("mode", {"schema": 1, "mode": mode, "source": "env", "set_at": clock(),
                                         "revision": 0, "stood_down": mode == "off"}, _valid_mode)
        self._box = self._load("outbox", {"schema": 1, "active": None, "retired": []}, _valid_outbox)
        self._last_runtime = None
        self._reset_live()

    @property
    def _active(self):
        return self._box["active"]

    def _load(self, name, default, validate):
        try:
            doc = self._read(self._dir / f"{name}.json")
            if not validate(doc):
                raise ValueError(name)
            return doc
        except FileNotFoundError:
            return default
        except (OSError, TypeError, ValueError, AttributeError):
            self._faults[name] = "corrupt"
            if name == "mode":  # a corrupt durable operator decision cannot re-arm the game
                default = dict(default, mode="off", stood_down=True)
            return default

    def _save(self, name, doc):
        if self._faults.get(name) == "corrupt":
            return False
        try:
            saved = self._write(self._dir / f"{name}.json", deepcopy(doc)) is True
        except (OSError, ValueError):
            saved = False
        if not saved:
            self._faults[name] = "write_failed"
            return False
        self._faults.pop(name, None)
        return True

    def _commit(self, doc):
        if doc == self._box:
            return True
        if not self._save("outbox", doc):
            return False
        self._box = doc
        return True

    def _set_mode(self, value):
        if not self._save("mode", value):
            raise ExchangeError(503, "mode_store_unavailable")
        self._mode = value

    def _reset_live(self):
        self._state = "unknown"
        self._runtime = self._opening = None
        self._has_opening = False
        self._session = self._instance = ""
        self._seen_at = self._report_at = self._order = None
        self._bases, self._forces, self._limits = [], None, None
        self._atlas, self._private = None, PrivateData()
        self._facts = None
        self._episode = self._episode_at = None
        self._closures: list[tuple[EpisodeSummary, int]] = []
        self._controller = {"starter": None, "side_ops": None, "director_live": None, "director_leased": None}
        self._dw_session = None
        self._zones = ()
        self._sites = {}
        self._failure_since = {}
        self._census_since = None
        self._last_drop = 0
        self._plan_reason = ""
        self._log = []
        self._sent = ""
        self._shadow_key = self._shadow_decision = None
        self._reply_scope = None

    def reset(self) -> None:
        """Clear live observations and route authority, not outbox, mirrors or learning."""
        with self._lock:
            self._reset_live()
            self._last_runtime = None
            reset_memory()

    def flush(self) -> None:
        with self._lock:
            self.learner.flush()

    def _finish_down(self):
        if not self._mode["stood_down"]:
            doc = dict(self._mode, stood_down=True)
            if self._save("mode", doc):
                self._mode = doc
        self._state = "off"

    def wants_hello(self, flagged: bool) -> bool:
        with self._lock:
            if self._mode["mode"] != "off":
                return flagged is True
            if self._clock() - self._mode["set_at"] >= STAND_DOWN_S:
                self._finish_down()
                return False
            down = self._active and self._active["receipt"]
            if down and down["action"] == "stand_down" and down["state"] == "applied" and down["at"] >= self._mode["set_at"]:
                self._finish_down()
                return False
            return flagged is True and not self._mode["stood_down"]

    def attach_reply(self, batch: dict, *, flagged: bool, result: ExchangeResult | None = None) -> dict:
        """E13. Measure the complete compact JSON before adding a sync. Deferral never dequeues it.

        Bare replies pass no result. The hello is independent of the body on all HTTP 200 paths.
        """
        with self._lock:
            if not self.wants_hello(flagged):
                return batch
            hello = {**batch, wire.HELLO_KEY: True}
            if (result is None or result.sync is None or result._reply_scope is not self._reply_scope
                    or result.sync["session_id"] != self._session or not self._instance or not self._fresh()):
                return hello
            oid = result.sync["operation_id"]
            if oid:
                pending = self._active["pending"]
                if not pending or pending["body"]["operation_id"] != oid or not self._mode_allows(pending):
                    return hello  # a report or operator decision raced response construction
            reply = {**hello, wire.SYNC_KEY: result.sync}
            if result.rows is not None:
                reply[wire.ROWS_KEY] = result.rows
            if result.zones is not None:
                reply[wire.ZONES_KEY] = result.zones
            encoded = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(encoded) > REPLY_CHARS:
                return hello
            if oid:
                self._sent = oid
            return reply

    def _cas(self, revision):
        if type(revision) is not int or revision != self._mode["revision"]:
            raise ExchangeError(409, "stale_revision")

    def set_mode(self, mode: str, *, revision: int, source: str) -> dict:
        with self._lock:
            self._cas(revision)
            if mode not in MODES or source not in ("env", "dashboard"):
                raise ExchangeError(422, "bad_mode")
            pending_down = mode == "off" and (self._mode["mode"] != "off" or not self._mode["stood_down"])
            if mode == self._mode["mode"] and source == self._mode["source"]:
                return self._mode_view()
            self._set_mode({"schema": 1, "mode": mode, "revision": revision + 1, "source": source,
                            "set_at": self._clock(), "stood_down": mode == "off" and not pending_down})
            self._state = "standing_down" if pending_down else "off" if mode == "off" else self._state
            return self._mode_view()

    def _mode_view(self):
        return {k: self._mode[k] for k in ("mode", "source", "revision", "set_at", "stood_down")}

    def action(self, payload: dict) -> dict:
        with self._lock:
            action = payload.get("action") if isinstance(payload, dict) else None
            if action == "set_mode":
                return self.set_mode(payload.get("mode"), revision=payload.get("revision"), source="dashboard")
            if action in ("stand_down", "replan", "clear"):
                revision = payload.get("revision")
                self._cas(revision)
                if not self._session or payload.get("session_id") != self._session:
                    raise ExchangeError(409, "session_changed")
                if action == "stand_down":
                    if not self._instance or not self._fresh():
                        raise ExchangeError(409, "session_changed")
                    return self.set_mode("off", revision=revision, source="dashboard")
                if (not self._fresh() or not self._runtime or not self._runtime.is_full or not self._opening
                        or self._runtime.presence.connected or self._mode["mode"] not in ("maintain", "full")):
                    raise ExchangeError(409, "replan_not_idle")
                if not self._active or self._active["pending"]:
                    raise ExchangeError(409, "operation_in_flight")
                kind = "operator" if action == "replan" else "clear"
                self._set_mode(dict(self._mode, revision=revision + 1,
                                    intent={"kind": kind, "session": self._session}))
                return {"ok": True, **self._mode_view()}
            if action in ("ban", "unban", "pin", "unpin", "force_theme", "freeze", "unfreeze", "export", "reset"):
                return self.learner.action(payload)
            raise ExchangeError(422, "bad_action")

    def _fresh(self):
        return self._seen_at is not None and self._clock() - self._seen_at <= STALE_S

    def sites(self, frame: wire.SitesFrame | dict | bytes | str) -> dict:
        with self._lock:
            frame = parse_frame(frame)
            if (not self._instance or frame.instance != self._instance or frame.session_id != self._session
                    or self._mode["mode"] == "off" or not self._fresh() or not self._runtime
                    or not self._runtime.is_full or not self._runtime.has("census")):
                raise CensusError(409, "Wait for an authenticated full report from the current game.")
            sid = frame.session_id
            keys = {(row.site_id, row.use) for row in frame.sites if row.kind == "probe"}
            before = {key for key in keys if self.census.verdict(sid, *key) is not None}
            reply = self.census.accept_frame(frame)
            if (frame.terrain_id, frame.scenario_id) in CONTEXTS and self.census.complete(sid):
                verdicts = [v for key in sorted(keys - before) if (v := self.census.verdict(sid, *key)) is not None]
                self.learner.record_verdicts(frame.terrain_id, frame.scenario_id,
                                             self._facts.draw if self._facts else "", verdicts, self.census.digest(sid))
            return reply

    def _move_session(self, rt, instance, full):
        sid = rt.session_id
        if any(rec["session"] == sid for rec in self._box["retired"]):
            return False
        previous = self._active
        if rt.session_id == self._session and self._runtime and (rt.terrain_id, rt.scenario_id) != (
                self._runtime.terrain_id, self._runtime.scenario_id):
            return False
        if previous and previous["session"] == sid and (previous["terrain"], previous["scenario"]) != (
                rt.terrain_id, rt.scenario_id):
            return False
        if previous and instance in previous["old_instances"]:
            return False
        if full and (not previous or previous["session"] != sid):
            if previous and instance == previous["instance"] and (previous["terrain"], previous["scenario"]) != (
                    rt.terrain_id, rt.scenario_id):
                return False
            doc = deepcopy(self._box)
            if previous:
                doc["retired"].append({k: previous[k] for k in
                                       ("session", "terrain", "scenario", "draw", "ack", "episode", "revision", "plan_id")})
                del doc["retired"][:-64]
            doc["active"] = dict(session=sid, terrain=rt.terrain_id, scenario=rt.scenario_id, draw="", revision=0,
                                 episode=0, ack=0, plan_id="", pending=None, policy=None, plan=None, receipt=None,
                                 attempts={}, last_refill=None, intent_rev=-1, redressed=-1, closed=-1, drops=0,
                                 outcome_seq=0, outcome_gaps=[], instance=instance, old_instances=[])
            if not self._commit(doc):
                return False
            if previous:
                if self._episode is not None and self._episode.session_id == previous["session"]:
                    self.learner.close_episode(replace(self._episode, closed="world_end", incomplete=True))
                for summary, _ in self._closures:
                    self.learner.close_episode(replace(summary, incomplete=True))
                # Transfer a reused pickup id before retiring its old owner (M3 makes retired ids sticky).
                if instance:
                    self.census.pair(instance, sid, rt.terrain_id, rt.scenario_id)
                self.census.retire(previous["session"])
        elif full and previous and instance != previous["instance"]:
            doc = deepcopy(self._box)
            doc["active"]["old_instances"] = [*previous["old_instances"], previous["instance"]][-32:]
            doc["active"]["instance"] = instance
            if not self._commit(doc):
                return False
        if full and (sid != self._session or self._state == "advertised"):
            order = self._order
            self._reset_live()
            self._order = order
            self._session = sid
            self._atlas = self._atlas_loader(rt.terrain_id)
            self._private = self._private_loader(self._dir, rt.terrain_id, rt.scenario_id)
            if self._atlas is not None:
                self._atlas.attach_private(rt.scenario_id, self._private)
        if full and instance:
            self.census.pair(instance, sid, rt.terrain_id, rt.scenario_id)
            self._instance = instance
        return True

    def _read_outcomes(self, op, facts):
        rec = self._active
        sid = rec["session"]
        gaps = [list(gap) for gap in rec.get("outcome_gaps", ())]
        if (rec["terrain"], rec["scenario"]) not in CONTEXTS:
            return rec["ack"], rec["drops"], gaps
        draw = facts.draw if facts else rec["draw"]
        self.learner.bind_session(sid, rec["terrain"], rec["scenario"], draw)
        if self.learner.mode == "off":
            # WP-M5 returns a transient discard cursor in off mode, not a durable acknowledgement.
            return rec["ack"], rec["drops"], gaps
        durable = max(rec["ack"], self.learner.record_outcomes(sid, []))
        rows = []
        cursor = durable
        if op is not None:
            missing = max(op.outcomes_dropped - rec["drops"] - sum(hi - lo + 1 for lo, hi in gaps), 0)
            admitted = gaps
            for item in sorted(op.outcomes, key=lambda item: item.seq):
                if item.seq <= cursor:
                    continue
                lo, hi = cursor + 1, item.seq - 1
                gap = hi - lo + 1 - sum(max(0, min(hi, end) - max(lo, start) + 1)
                                       for start, end in admitted)
                if gap > missing or item.seq > op.outcome_seq:
                    break
                if gap:
                    merged = []
                    for start, end in sorted([*admitted, [lo, hi]]):
                        if merged and start <= merged[-1][1] + 1:
                            merged[-1][1] = max(end, merged[-1][1])
                        else:
                            merged.append([start, end])
                    if len(merged) > MAX_OUTCOME_GAPS:
                        break
                    admitted = merged
                rows.append(item)
                cursor = item.seq
                missing -= gap
            if admitted != gaps:
                # A learner retry can persist beyond this report (even on a shed report).
                # Journal new skipped seqs before allowing that write to advance the cursor.
                journal = deepcopy(self._box)
                journal["active"]["outcome_gaps"] = admitted
                if self._commit(journal):
                    gaps = admitted
                else:
                    rows = []
            retired = {item["session"]: item for item in self._box["retired"]}
            for old in sorted({item.session for item in op.carry} & retired.keys()):
                context = retired[old]
                if context["scenario"] == rec["scenario"] and context["terrain"] == rec["terrain"]:
                    self.learner.record_outcomes(old, [item for item in op.carry if item.session == old],
                                                 terrain=context["terrain"], scenario=context["scenario"], draw=context["draw"])
        mark = max(durable, self.learner.record_outcomes(sid, rows)) if rows else durable
        return (mark, rec["drops"] + sum(max(0, min(hi, mark) - lo + 1) for lo, hi in gaps),
                [[max(lo, mark + 1), hi] for lo, hi in gaps if hi > mark])

    def _facts_from_report(self, rt, starter):
        f = rt.facts
        if not f or not f.ready or f.draw_unknown or self._atlas is None:
            return None
        atlas = self._atlas
        draw = atlas.draw_for_hq(f.hq_us)
        enemy = atlas.base(f.hq_ussr)
        if not draw or not enemy or atlas.draw(draw).enemy_hq != enemy.id:
            return None
        bases = self.census.bases(rt.session_id)
        positions = {b.site_id: (b.x, b.z) for b in bases}
        starts = []
        for b in self._bases:
            if b.spawn and b.owner == f.player_faction:
                base = atlas.base(b.site_id)
                point = positions.get(b.site_id) or ((base.x, base.z) if base is not None else None)
                if point is not None:
                    starts.append(point)
        return Facts(rt.terrain_id, rt.scenario_id, draw, f.hq_us, f.hq_ussr, tuple(starts),
                     {b.site_id: b.owner for b in self._bases}, f.native not in ("off", "absent"),
                     {r.force: r.heads for r in self._forces or ()},
                     active_starter_site=(starter or {}).get("site", "") if (starter or {}).get("state") in
                     ("issued", "active", "refreshing") else "",
                     side_op_sites=self._sites, base_sites=tuple(bases), player_faction=f.player_faction,
                     post_faction=f.post_faction, near_hostile=rt.presence.near_hostile, restored=f.restored)

    def _desired_policy(self, rt, facts, now):
        scenario = rt.scenario_id
        wanted = self._mode["mode"]
        tier = None
        reserve = 0
        if facts is not None and facts.native_on:
            limit = rt.ledger.limit if rt.ledger and 16 <= rt.ledger.limit <= 1024 else 64
            reserve = min(limit // 4, math.ceil(self._atlas.native_reserve(facts.draw)))
        if scenario == "relay_rush":
            tier = 0
            if facts:
                prior = self.learner.population_prior(rt.terrain_id, scenario, int(now // 21600) % 4)
                if sum(prior[2:]) > sum(prior[:2]):
                    tier = 2
        if (facts is None or facts.restored or not rt.has("plan") or self._plan_reason == "zone_limit"
                or (scenario == "relay_rush" and not self._private.keep_clear)):
            wanted = "observe"
        return wire.PolicySettings.for_scenario(scenario, wanted, native_reserve=reserve,
            ledger="observe" if wanted == "observe" else self._ledger_mode,
            scale_s=600 if self._late_scale and wanted in ("maintain", "full") and rt.has("scale") else 0,
            clear_wire=int(self._clear_wire and rt.has("clear_wire")),
            **({"max_tier": tier} if tier is not None else {}))

    def _planner_policy(self, rt, op, settings, lv, now):
        # line_post already subtracts scenario reserve and outstanding native reserve.
        # Existing keeper heads are part of the replacement plan, not new budget.
        ledger = rt.ledger
        free = 0 if ledger is None else max(0, ledger.line_post - max(ledger.active, ledger.total)
                                            - ledger.reserved + ledger.post)
        return PlannerPolicy(settings.keeper, settings.max_tier, TIERS[rt.scenario_id], HOSTILE,
            ledger.line_post if ledger else 0,
            tuple((t.x, t.z, t.r) for t in op.tombstones) if op is not None else (),
            lv.bans(), lv.pins(), ledger_free=free, max_rows=self._limits.max_rows if self._limits else 0,
            max_soldiers=self._limits.max_soldiers if self._limits else 0, start_m=settings.start_m,
            step_start_m=settings.step_start_m, native_m=settings.native_m, hazard_m=settings.hazard_m,
            utc_bucket=int(now // 21600) % 4, zones=tuple(self.census.keep_clear(rt.session_id)))

    def _age_failures(self, rt, op, now):
        phase = rt.presence.effective_phase
        if (phase not in ("empty", "unattended") or op.episode.state != "idle" or rt.presence.deployed
                or (phase == "empty" and rt.presence.connected)):
            self._failure_since.clear()
            return
        before = self._failure_since
        self._failure_since = {}
        started = now - rt.presence.phase_s
        for row in op.posts:
            if row.tier == 0 and row.state in FAILED_ROWS and not row.alive:
                key = (op.plan.plan_id, op.episode.seq, row.row, row.site_id)
                self._failure_since[key] = max(started, before.get(key, now))

    def _keeper_points(self, op):
        if op is None:
            return ()
        return tuple(dict.fromkeys(point for row in op.posts if row.alive > 0
                                   and row.state not in ("removed", "legacy")
                                   and (point := self._keeper_point(op.session_id, row)) is not None))

    def _keeper_point(self, session, row):
        use = "vehicle" if row.force == "utility_light" else "post"
        v = self.census.verdict(session, row.site_id, use) or self.census.verdict(session, row.site_id)
        return (v.x, v.z) if v and (v.enumerated or v.use == use) else None

    def _first_contact(self, facts, rows):
        tier_zero = [r for r in rows if r.tier == 0 and r.order != "park"]
        if facts.scenario != "relay_rush":
            tripwire = next((r for r in tier_zero if r.beat == "tripwire"), None)
            if tripwire is not None:
                return tripwire
        draw = self._atlas.draw(facts.draw)
        candidates = []
        for row in tier_zero:
            site = self._atlas.by_wire_id(row.site_id)
            info = site.info(facts.draw) if site else None
            if info and info.road_m is not None and (facts.scenario == "relay_rush" or info.axis == draw.main_axis):
                candidates.append((info.road_m, row.site_id, row.row, row))
        return min(candidates)[-1] if candidates else None

    def _starter_sites(self, rt, facts):
        if not facts or facts.restored or rt.scenario_id != "conflict":
            return ()
        usable = self.census.usable(rt.session_id, "hold")
        eligible = [o for o in self._atlas.objectives(facts.draw) if o.wire_id in usable and facts.draw in o.per_draw]
        eligible.sort(key=lambda o: (o.wire_id != facts.active_starter_site,
                                     o.per_draw[facts.draw].road_m or math.inf, o.wire_id))
        return tuple(usable[o.wire_id] for o in eligible)

    def _episode_report(self, rt, op, now, gap, director, outcome_ack, doc):
        if (rt.terrain_id, rt.scenario_id) not in CONTEXTS:
            return
        rec = doc["active"]
        if op is not None:
            ep = op.episode
            prev = self._episode
            if ep.closed and ep.seq > 0 and ep.seq - 1 > rec["closed"]:
                seq = ep.seq - 1
                if prev is not None and prev.seq == seq:
                    closed = replace(prev, closed=ep.closed,
                        incomplete=(prev.incomplete or ep.closed == "withdrawn" or prev.window_s < WINDOW_S
                                    or op.outcomes_dropped > self._last_drop))
                    self._episode = None
                else:
                    # Core clears the window counters before reporting seq+1. A restart or lost
                    # final snapshot cannot manufacture the previous window from the new counters.
                    closed = EpisodeSummary(rt.session_id, seq, rt.terrain_id, rt.scenario_id, rec["draw"],
                        "", -1, "fallback", -1, -1, -1, 0, 0, 0, 0, 0, 0, incomplete=True, closed=ep.closed)
                if not any(item.seq == seq for item, _ in self._closures):
                    self._closures.append((closed, op.outcome_seq))
                if len(self._closures) > 8:
                    self.learner.close_episode(replace(self._closures.pop(0)[0], incomplete=True))
            if ep.state != "idle" and ep.first_deploy_s >= 0:
                same = prev is not None and prev.seq == ep.seq
                known = rec["plan"]
                decision = known.get("decision", {}) if known and known["body"]["plan_id"] == op.plan.plan_id else {}
                # Live tiers are sent first in each Core report. Never fill missing final rows
                # with an older page and call the result a complete reward observation.
                live = tuple(p for p in op.posts if p.tier <= op.plan.tier_live and p.state not in UNCOUNTED)
                if len({p.row for p in live}) != len(live) or len(live) != op.plan.posts_live:
                    final_missing = True
                else:
                    final_missing = False
                if not same:
                    window_gap = gap is None or gap > REPORT_GAP_S or ep.window_s > max(0, (gap or 0) + 1)
                else:
                    window_gap = prev.incomplete or (prev.window_s < WINDOW_S and
                        (self._episode_at is None or now - self._episode_at > REPORT_GAP_S))
                if ep.window_s <= WINDOW_S and (not same or prev.window_s < WINDOW_S):
                    contaminated = ep.foreign_near > 0 or (same and prev.contaminated)
                    if director:
                        points = [self._keeper_point(rt.session_id, p) for p in live if p.alive]
                        # Unresolved living post coordinates make the contamination test incomplete.
                        window_gap |= None in points
                        contaminated |= any((x - a) ** 2 + (z - b) ** 2 <= 300 ** 2
                                            for a, b in (p for p in points if p is not None) for x, z in director)
                else:
                    contaminated = (same and prev.contaminated) or ep.foreign_near > 0
                objective_state = (self._controller["starter"] or {}).get("objective_state", "none")
                if objective_state not in ("completed", "progressed", "none"):
                    objective_state = "none"
                if rt.scenario_id == "relay_rush":
                    objective_state = "omitted"
                first = decision.get("first_contact_row")
                # M5 accepts an optional beat on the post snapshot for its count-only
                # contact history. Keep signed WireRows unchanged, and use the *reported*
                # site (including a live alternate), not the initially sampled primary.
                if first:
                    live = tuple({**p.model_dump(), "beat": "tripwire"} if p.row == first else p for p in live)
                self._episode = EpisodeSummary(rt.session_id, ep.seq, rt.terrain_id, rt.scenario_id,
                    rec["draw"], decision.get("theme", ""), decision.get("pi", -1),
                    decision.get("source", "fallback"), ep.first_deploy_s, ep.left_start_s,
                    ep.band_peak, ep.peak_deployed, ep.window_s, ep.deployed_s, ep.populated_s,
                    ep.player_downs, ep.downs_near, live, objective_state, ep.fps_min,
                    max(0, rt.ledger.denied_post - (decision.get("denied", 0))) if rt.ledger else 0,
                    contaminated, window_gap or final_missing or self._last_drop < op.outcomes_dropped
                    or bool(rt.facts and rt.facts.history_incomplete),
                    ep.populated_s < 300,
                    decision.get("utc_bucket", -1))
                self._episode_at = now
            self._last_drop = op.outcomes_dropped
        # Close after the terminal outcomes are durable. Off-mode intentionally has no learning writes.
        while self._closures:
            summary, watermark = self._closures[0]
            if outcome_ack < watermark and self.learner.mode != "off":
                break
            self.learner.close_episode(summary)
            if (self.learner.mode != "off"
                    and self.learner.summary(summary.terrain, summary.scenario)["store"] != "ok"):
                break  # the next outcome poll retries the dirty learner snapshot
            self._closures.pop(0)
            rec["closed"] = max(rec["closed"], summary.seq)

    def _shadow(self, rt, op, facts, settings, lv, stats, wall):
        if (not op or not facts or not lv or not self._limits or not self._forces or not rt.ledger or facts.restored
                or self._plan_reason == "zone_limit" or stats["mirror_state"] != "complete"
                or op.episode.state != "idle" or rt.presence.effective_phase != "empty"
                or rt.presence.connected or rt.presence.deployed):
            return
        key = (rt.session_id, self._mode["revision"], op.episode.seq, op.census.digest)
        if self._shadow_key == key:
            return
        self._shadow_key = key
        planner = self._planner_policy(rt, op, replace(settings, keeper="maintain"), lv, wall)
        usable = {use: self.census.usable(rt.session_id, use) for use in wire.PROBE_USES}
        plan = sample_opening(self._atlas, usable, facts, planner, lv, (rt.session_id, op.episode.seq))
        if isinstance(plan, OpeningPlan) and plan.rows and not check_plan(plan, self._atlas, usable, facts, planner):
            self._shadow_decision = {"theme": plan.theme, "source": "rules", "episode_kind": "opening", "shadow": True,
                                     "slots": [{"row": r.row, "site_id": r.site_id} for r in plan.rows]}
            self._log.append({"at": wall, "source": "rules", "label": "shadow_plan", "reason": plan.theme,
                              "state": "observed"})
            del self._log[:-24]

    def _census(self, rt, op, now):
        stats = self.census.summary(rt.session_id)
        supported = rt.has("census")
        match = bool(stats["complete"] and op is not None and op.census.complete and
                     stats["digest"] == op.census.digest and stats["enumerated"] == op.census.enumerated)
        active = bool(stats["queued"] or stats["in_flight"])
        if self._census_since is None:
            self._census_since = now
        if not supported or not self._instance or (stats["state"] == "waiting" and now - self._census_since > 120):
            status = "absent"
        elif stats["state"] == "mismatch" or (stats["stalled"] and stats["unanswered"] and
                                             (not active or not stats["verdicts"])):
            status = "stalled"
        elif match and not active and not (op and op.census.pending):
            status = "complete"
        else:
            status = "probing" if match else "paging"
        return {**stats, "mirror_state": status, "matched": match}

    def _observe_zones(self, rt, facts):
        atlas_zones = self._atlas.zones(rt.scenario_id, facts.draw if facts else "") if self._atlas else ()
        zones = tuple(dict.fromkeys((*atlas_zones, *self.census.keep_clear(rt.session_id))))
        cap = min(wire.MAX_ZONES, self._limits.max_zones) if self._limits else wire.MAX_ZONES
        if len(zones) > cap:
            self._plan_reason = "zone_limit"
        elif self._plan_reason == "zone_limit":
            self._plan_reason = ""
        self._zones = zones
        return zones if len(zones) <= cap else ()

    @staticmethod
    def _operation(sync, at, **metadata):
        return {"body": {k: v for k, v in sync.items() if k not in _HEADER}, "at": at, **metadata}

    def _mode_allows(self, op):
        mode = self._mode["mode"]
        body = op["body"]
        if body["action"] == "stand_down":
            return mode == "off"
        if mode == "off":
            return False
        if body["action"] == "plan":
            return mode in ("maintain", "full") and (mode == "full" or op.get("mode") != "full")
        if body["action"] == "policy":
            return body["keeper"] == "observe" or (mode != "observe" and
                                                   (mode == "full" or body["keeper"] != "full"))
        return mode in ("maintain", "full")

    def _reconcile(self, rec, op, wall):
        pending = rec["pending"]
        if not pending:
            return
        body = pending["body"]
        rev, oid = body["revision"], body["operation_id"]
        ack = op.ack
        matched = ack.operation_id == oid and ack.revision == rev and op.revision >= rev
        if not matched and op.revision < rev:
            return
        state = ack.effective_status if matched else "stale"
        if state not in ("applied", "rejected"):
            state = "stale"
        action = body["action"]
        rec["receipt"] = dict(action=action, revision=rev, operation_id=oid, state=state,
                              reason=(ack.reason if state != "stale" else "revision_advanced"), at=wall,
                              episode_kind=body.get("episode_kind", ""))
        rec["pending"] = None
        if state == "applied":
            if action in ("policy", "plan"):
                rec[action] = pending
            if action in ("clear", "stand_down"):
                rec["plan"] = None
            if action == "plan" and (body["episode_kind"] == "redress" or op.episode.closed == "redress"):
                rec["redressed"] = op.episode.seq

    @staticmethod
    def _attempt(rec, kind, token, now):
        row = rec["attempts"].get(kind)
        if row and list(row["token"]) == list(token):
            if row["n"] >= MAX_ATTEMPTS or now - row["at"] < RETRY_S:
                return None
            n = row["n"]
        else:
            n = 0
        rec["attempts"][kind] = {"token": list(token), "n": n + 1, "at": now}
        return n

    def _refill(self, op, rec, facts, policy, usable, now):
        previous = rec["plan"]
        if previous is None or previous["body"]["plan_id"] != op.plan.plan_id:
            return None  # adopted plans do not expose their order/axis; never guess it
        old = tuple(map(_row, previous["native_rows"]))
        post = {p.row: p for p in op.posts if p.state not in UNCOUNTED}
        if len({p.row for p in op.posts if p.state not in UNCOUNTED}) != sum(p.state not in UNCOUNTED for p in op.posts):
            return None
        failures = {row for (pid, ep, row, _), since in self._failure_since.items()
                    if pid == op.plan.plan_id and ep == op.episode.seq and row in post and post[row].alive == 0
                    and now - since >= REFILL_S}
        if not failures:
            return None
        if sum(p.tier <= op.plan.tier_live for p in post.values()) != op.plan.posts_live:
            return None  # the intact group list is incomplete
        existing = {r.site_id for r in old} | {p.site_id for p in post.values()}
        candidates = []
        for row in old:
            if row.row not in failures:
                observed = post.get(row.row)
                if observed and observed.alive:
                    if observed.force != row.force or observed.site_id not in (row.site_id, row.alt1, row.alt2):
                        return None
                    if observed.site_id != row.site_id:  # keep the live alternate, not its failed primary
                        row = replace(row, site_id=observed.site_id, alt1="", alt2="")
                candidates.append((row,))
                continue
            site = self._atlas.by_wire_id(row.site_id)
            info = site.info(facts.draw) if site else None
            if info is None or info.axis is None:
                return None
            choices = []
            for sid, v in usable["post"].items():
                if sid in existing:
                    continue
                option = self._atlas.by_wire_id(sid)
                di = option.info(facts.draw) if option else None
                if di is not None and di.axis == info.axis:
                    choices.append((sid not in (row.alt1, row.alt2), math.hypot(v.x - site.x, v.z - site.z), sid))
            candidates.append(tuple(replace(row, site_id=sid, alt1="", alt2="") for _, _, sid in sorted(choices)[:12]))
        theme, objective = previous["body"]["theme"], previous["body"]["objective_site"]
        for rows in islice(product(*candidates), 64):
            if len({row.site_id for row in rows}) != len(rows):
                continue
            native = [astuple(row) for row in rows]
            sign = wire_plan_signature({"arm": {"chosen": theme}, "objective_site": objective, "wire_rows": native})
            plan = OpeningPlan(theme, objective, rows, sum(facts.forces.get(row.force, 0) for row in rows),
                               {"source": "fallback", "reason": "refill", "arm": {"chosen": theme}}, sign)
            if not check_plan(plan, self._atlas, usable, facts, policy):
                return plan
        return None

    def _make_plan(self, header, rt, op, rec, facts, settings, lv, kind, now, wall):
        if not self._limits or not self._forces or rt.ledger is None or not rt.ledger.balanced:
            self._plan_reason = "limits_or_ledger_not_reported"
            return None, None
        if rt.ledger.fps < settings.fps_floor:
            self._plan_reason = "fps_below_floor"
            return None, None
        if rt.presence.effective_phase == "unattended" and kind != "refill":
            # No full replacement until Core reports that no living post will
            # be withdrawn. Waiting for that evidence is not a planning retry.
            if any(p.alive for p in op.posts) or len(op.posts) < op.posts_total:
                self._plan_reason = "waiting_for_unattended_posts"
                return None, None
        policy = self._planner_policy(rt, op, settings, lv, wall)
        if policy.ledger_free < facts.forces.get("sentry_team", 1):
            self._plan_reason = "budget"
            return None, None
        usable = {use: self.census.usable(rt.session_id, use) for use in wire.PROBE_USES}
        if not rt.has("patrol"):
            usable["waypoint"] = {}
        token = (op.episode.seq, self._mode["revision"], op.plan.plan_id if kind == "refill" else "")
        index = self._attempt(rec, kind, token, wall)
        if index is None:
            self._plan_reason = "plan_retry_bounded"
            return None, None
        seed = (rt.session_id, op.episode.seq)
        plan = (self._refill(op, rec, facts, policy, usable, now) if kind == "refill" else
                sample_opening(self._atlas, usable, facts, policy, lv, seed, attempt=index * 8))
        if not isinstance(plan, OpeningPlan) or not plan.rows or not plan.soldiers:
            self._plan_reason = (plan.propensity.get("reason", "no_wire_rows") if isinstance(plan, OpeningPlan) else
                                 getattr(plan, "reason", "refill_unavailable" if kind == "refill" else "no_wire_rows"))
            return None, None
        if kind != "refill" and check_plan(plan, self._atlas, usable, facts, policy):
            self._plan_reason = "plan_check_failed"
            return None, None
        if (any(r.force not in facts.forces or len(r.wps) > self._limits.max_waypoints or
                int(bool(r.alt1)) + int(bool(r.alt2)) > self._limits.max_alternates for r in plan.rows)
                or plan.soldiers != sum(facts.forces[r.force] for r in plan.rows)):
            self._plan_reason = "plan_limits_changed"
            return None, None
        oid = uuid4().hex
        native = [asdict(r) for r in plan.rows]
        try:
            body, rows = wire.plan_operation(header, op.revision + 1, oid, wire.WirePlan(
                oid, op.census.digest, facts.us_hq, plan.objective_site, plan.theme, kind, plan.rows, plan.soldiers))
        except ValueError:
            self._plan_reason = "invalid_wire_plan"
            return None, None
        frame = {**plan.propensity, "session_id": rt.session_id, "seq": op.episode.seq, "terrain": facts.terrain,
                 "scenario": facts.scenario, "draw": facts.draw, "plan_id": oid, "episode_kind": kind,
                 "match_seed": seed, "signature": plan.signature, "objective_site": plan.objective_site,
                 "rows": native, "utc_bucket": policy.utc_bucket, "daypart": "night" if rt.facts.night else "day"}
        frame["arm"] = {**frame.get("arm", {}), "chosen": plan.theme}
        frame.setdefault("source", "fallback")
        if kind == "operator":
            frame["source"] = "operator"
        # The plan applied before a deployment is a new decision, even if Core's next report
        # will advance the episode to mark a withdrawn plan. Keep its actual input seed unchanged.
        decision = dict(theme=plan.theme, source=frame["source"], pi=next((entry[2]
            for entry in frame["arm"].get("eligible", ()) if entry[0] == plan.theme), -1),
            utc_bucket=policy.utc_bucket, denied=rt.ledger.denied_post, signature=plan.signature)
        if first := self._first_contact(facts, plan.rows):
            decision.update(first_contact_row=first.row, first_contact_site=first.site_id)
        self._plan_reason = ""
        return self._operation(body, wall, rows=rows, native_rows=native, decision=decision, mode=settings.keeper), frame

    def _next(self, header, rt, op, doc, facts, settings, policy_zones, census, lv, now, wall):
        rec = doc["active"]
        pending = rec["pending"]
        mode = self._mode["mode"]
        if mode == "off":
            receipt = rec["receipt"]
            if (receipt and receipt["action"] == "stand_down" and receipt["state"] == "applied"
                    and receipt["at"] >= self._mode["set_at"]):
                return None
            if pending and pending["body"]["action"] != "stand_down":
                # Never re-send an arming operation after an explicit off decision. A late
                # old reply can win this revision; the next report reconciles it as stale.
                rec["pending"] = None
                pending = None
            if pending is None and op.revision < wire.INT32_MAX:
                if self._attempt(rec, "stand_down", (self._mode["revision"],), wall) is not None:
                    body = wire.simple_operation(header, op.revision + 1, uuid4().hex, "stand_down")
                    rec["pending"] = self._operation(body, wall)
            return None
        if pending and not self._mode_allows(pending):
            # A lowering or re-enable is an explicit operator supersession. Do not
            # replay the old payload. The next revision/ack resolves any reply race.
            rec["pending"] = pending = None
        if pending or op.revision >= wire.INT32_MAX:
            return None
        intent = self._mode.get("intent") or {}
        operator = intent.get("session") == rt.session_id and rec["intent_rev"] < self._mode["revision"]
        if operator:
            if rt.presence.connected or rt.presence.deployed:
                return None  # the CAS was accepted while idle, not permission to replace in staging
            if intent["kind"] == "clear":
                body = wire.simple_operation(header, op.revision + 1, uuid4().hex, "clear")
                rec["pending"] = self._operation(body, wall)
                rec["intent_rev"] = self._mode["revision"]
                return None
        if not rt.has("plan") or (rt.terrain_id, rt.scenario_id) not in CONTEXTS:
            return None
        if mode != "observe" and (rt.facts is None or not (rt.facts.ready or rt.facts.draw_unknown)):
            # Do not erase an armed start's marker just because bootstrap facts have
            # not arrived. A real draw timeout or an explicit observe still downgrades.
            return None
        if not census["matched"] and settings.keeper != "observe":
            return None
        echo = op.policy
        sent = rec["policy"]
        zone_wire = [z.wire() for z in policy_zones]
        changed = sent and sent["body"]["policy_id"] == echo.policy_id and (
            sent["zones"] != zone_wire or any(sent["body"][f.name] != getattr(settings, f.name)
                for f in fields(settings) if f.name != "policy_id"))
        mismatched = (not echo.policy_id or echo.zones != len(zone_wire) or changed or
                      any(getattr(echo, f) != getattr(settings, f) for f in (
                          "keeper", "ledger", "max_tier", "empty_s", "redress_s", "tombstone_s", "tombstone_m",
                          "muster_s", "scale_s", "treat", "hazard_query", "clear_wire")))
        if mismatched:
            token = (self._mode["revision"], settings.keeper, settings.max_tier, op.census.digest, len(zone_wire))
            if self._attempt(rec, "policy", token, wall) is not None:
                body, zones = wire.policy_operation(header, op.revision + 1, uuid4().hex, settings, policy_zones)
                rec["pending"] = self._operation(body, wall, zones=zones)
            return None
        if (not facts or not lv or settings.keeper not in ("maintain", "full") or not rt.armed
                or census["mirror_state"] != "complete" or op.episode.state != "idle"
                or rt.facts.history_incomplete or facts.restored or rt.presence.deployed):
            return None
        phase, source = rt.presence.effective_phase, op.plan.effective_source
        redress = op.episode.closed == "redress" and rec["redressed"] != op.episode.seq
        failed = any(now - start >= REFILL_S for start in self._failure_since.values())
        if redress and any(summary.seq < op.episode.seq for summary, _ in self._closures):
            return None  # wait for the old episode's durable results before choosing the next plan
        if phase == "empty" and rt.presence.connected == 0:
            pass
        elif rt.scenario_id == "relay_rush":
            return None
        elif phase == "staging" and source == "none":
            pass
        elif phase == "unattended" and (redress or failed) and not operator:
            pass
        else:
            return None
        if operator:
            kind = "operator"
        elif redress:
            kind = "redress"
        elif failed and phase in ("empty", "unattended") and source == "wire":
            if rec["last_refill"] is not None and wall - rec["last_refill"] < REFILL_INTERVAL_S:
                return None
            kind = "refill"
        elif source == "none" or (source == "authored" and not op.plan.plan_id and phase == "empty"):
            kind = "opening"
        else:
            return None
        operation, frame = self._make_plan(header, rt, op, rec, facts, settings, lv, kind, now, wall)
        if operation is not None:
            rec["pending"] = operation
            if operator:
                rec["intent_rev"] = self._mode["revision"]
            if kind == "refill":
                rec["last_refill"] = wall
        return frame

    def observe(self, runtime: wire.CoreRuntime | None, opening: wire.CoreOpening | None, *,
                player_positions: list[tuple[float, float]], dynamic_world_session: str | None,
                director_content: list[tuple[float, float]], now: float, flagged: bool = False,
                instance_id: str | None = None, report_order: int | None = None, spawn_anchors=(),
                starter: dict | None = None) -> ExchangeResult:
        """Accept the current authenticated report, never a background pickup.

        M14 passes ``flagged=opening_wire.is_flagged(query.getlist(...))``, the
        authenticated bridge ``pickup_id`` as ``instance_id``, and the arrival
        order assigned *before* awaiting parsing or work on the report. ``now``
        is a consistent report clock; persistent deadlines use the wall clock.
        Player locations are deliberately not read: enabled spawn locations
        come from verified base facts, not from a player's location.
        """
        with self._lock:
            if ((report_order is not None and self._order is not None and report_order <= self._order)
                    or (self._report_at is not None and now < self._report_at)):
                return ExchangeResult()
            wall = self._clock()
            if flagged is not True or runtime is None:
                self._order = report_order if report_order is not None else self._order
                self._runtime = None
                self._has_opening = False
                self._instance = ""
                self._reply_scope = None
                self._facts = None
                self._seen_at, self._report_at = wall, now
                self._state = "off" if self._mode["mode"] == "off" else "unknown"
                return ExchangeResult()
            rt, sid = runtime, runtime.session_id
            instance = instance_id if _token(instance_id, _INSTANCE) else ""
            if not rt.is_full:
                # An advert alone grants no sites or operation authority. Keep the last
                # episode snapshot until a new authenticated full report retires it.
                if self._instance and (sid != self._session or instance != self._instance):
                    return ExchangeResult()
                if self._move_session(rt, instance, False):
                    self._order = report_order if report_order is not None else self._order
                    self._runtime, self._has_opening, self._instance = rt, False, ""
                    self._reply_scope = None
                    self._seen_at, self._report_at = wall, now
                    self._atlas = self._atlas_loader(rt.terrain_id)
                    self._last_runtime = {"session_id": sid, "build": rt.build}
                    self._state = "advertised" if self.wants_hello(True) else "off"
                return ExchangeResult()
            if not instance:
                return ExchangeResult()  # missing or ambiguous pickup cannot take over a paired world
            op = (opening if opening is not None and opening.session_id == sid
                  and opening.outcome_seq >= 0 and opening.outcomes_dropped >= 0 else None)
            old = self._active if self._active and self._active["session"] == sid else None
            if old and op and (op.revision < old["revision"] or op.episode.seq < old["episode"]
                                or op.outcome_seq < old["outcome_seq"]):
                return ExchangeResult()
            if (op and self._opening and self._opening.session_id == sid and op.episode.seq == self._opening.episode.seq
                    and (op.episode.window_s < self._opening.episode.window_s
                         or op.episode.deployed_s < self._opening.episode.deployed_s
                         or op.episode.peak_deployed < self._opening.episode.peak_deployed)):
                return ExchangeResult()
            if not self._move_session(rt, instance, True):
                return ExchangeResult()
            self._reply_scope = object()
            self._order = report_order if report_order is not None else self._order
            gap = now - self._report_at if self._report_at is not None else None
            self._seen_at, self._report_at, self._runtime, self._has_opening = wall, now, rt, op is not None
            self._last_runtime = {"session_id": sid, "build": rt.build}
            if op is not None:
                self._opening = op
            if self._dw_session is not None and self._dw_session != dynamic_world_session:
                if self._episode is not None and self._episode.window_s < WINDOW_S:
                    self._episode = replace(self._episode, incomplete=True)
                self._controller["starter"] = None
            self._dw_session = dynamic_world_session
            if starter is not None:
                self._controller["starter"] = deepcopy(starter)
            if rt.bases is not None:
                self._bases = rt.bases
            if rt.limits is not None:
                self._limits = rt.limits
            if rt.forces is not None:
                self._forces = rt.forces
            if rt.scenario_id == "relay_rush" and rt.has("census"):
                self.census.observe_relay_anchors(sid, relay_anchor_points(spawn_anchors))
            self._sites = self.census.side_op_sites(sid)
            self._facts = facts = self._facts_from_report(rt, self._controller["starter"])
            policy_zones = self._observe_zones(rt, facts)
            want_hello = self.wants_hello(True)
            mode = self._mode["mode"]
            points = self._keeper_points(op)
            hostile = frozenset(site for site, (x, z, r) in self._sites.items() if
                                any((x - a) ** 2 + (z - b) ** 2 <= (r + 60) ** 2 for a, b in points))
            active = ExchangeResult(facts=facts, runtime_live=True, route_hostile_sites=hostile,
                                    side_op_sites=dict(self._sites), keeper_points=points, _reply_scope=self._reply_scope)
            outcome_ack, drops, gaps = self._read_outcomes(op, facts)
            doc = deepcopy(self._box)
            rec = doc["active"]
            if facts:
                rec["draw"] = facts.draw
            if op is not None:
                rec.update(revision=op.revision, episode=op.episode.seq, plan_id=op.plan.plan_id, outcome_seq=op.outcome_seq)
                self._age_failures(rt, op, now)
                self._reconcile(rec, op, wall)
            rec.update(ack=outcome_ack, drops=drops, outcome_gaps=gaps)
            self._episode_report(rt, op, now, gap, director_content, outcome_ack, doc)
            census = self._census(rt, op, now)
            lv, settings = None, None
            if facts and (rt.terrain_id, rt.scenario_id) in CONTEXTS:
                lv = self.learner.view(facts.terrain, facts.scenario, facts.draw)
            if mode != "off":
                settings = self._desired_policy(rt, facts, wall)
                if (lv and facts and not facts.restored and rt.has("census") and census["mirror_state"] != "stalled"
                        and self._plan_reason != "zone_limit" and (rt.scenario_id != "relay_rush" or self._private.keep_clear)):
                    budget = min(self.census.probe_budget(sid), self._limits.max_probes - census["new_probes"]
                                 if self._limits else 0)
                    if budget > 0:
                        known = {(site, use) for use in wire.PROBE_USES for site in self.census.known(sid, use)}
                        policy = self._planner_policy(rt, op, settings, lv, wall)
                        if settings.keeper == "observe":
                            policy = replace(policy, mode="maintain")  # harmless shadow probes use the same hard gates
                        self.census.queue_probes(sid, candidate_probes(self._atlas, facts, policy, lv, known, budget))
                        census = self._census(rt, op, now)
                if mode == "observe":
                    self._shadow(rt, op, facts, settings, lv, census, wall)
                if settings.keeper != "observe" and rt.scenario_id == "conflict" and census["matched"]:
                    starter_sites = self._starter_sites(rt, facts)
                    if starter_sites:
                        active = replace(active, starter_objective=starter_sites[0], starter_alternates=starter_sites[1:])
            sites_requested = (mode != "off" and rt.has("census") and census["mirror_state"] != "stalled"
                               and self.census.wants_pages(sid, op.census.digest if op is not None else None))
            header = wire.sync_header(sid, outcome_ack, want_facts=not self._limits or not self._forces,
                                      sites=sites_requested)
            frame = None
            if want_hello and op is not None:
                frame = self._next(header, rt, op, doc, facts, settings, policy_zones, census, lv, now, wall)
            if not self._commit(doc):
                # The read-only header may still carry the learner's durable ACK. Do
                # not expose an operation not proved durable for this exact report.
                return replace(active, sync=header if want_hello else None)
            if frame is not None:
                self.learner.log_decision(frame)
                self._log.append({"at": wall, "source": frame["source"], "label": frame["episode_kind"],
                                  "reason": frame["arm"]["chosen"], "state": "queued"})
                del self._log[:-24]
            if not self.wants_hello(True):
                return active
            pending = rec["pending"]
            send = pending if op and pending and op.revision == pending["body"]["revision"] - 1 else None
            if mode == "off":
                self._state = "standing_down"
            elif send:
                self._state = "awaiting_ack"
            elif self._state in ("unknown", "advertised"):
                self._state = "paired"
            elif facts and census["mirror_state"] in ("probing", "paging"):
                self._state = "probing"
            elif op and op.plan.effective_source != "none":
                self._state = "steady"
            elif facts and census["mirror_state"] == "complete":
                self._state = "planning"
            else:
                self._state = "paired"
            if send is None:
                return replace(active, sync=header)
            return replace(active, sync={**header, **send["body"]}, rows=deepcopy(send.get("rows")),
                           zones=deepcopy(send.get("zones")))

    def set_readiness_context(self, *, starter: dict | None = None, side_ops: dict | None = None,
                              director_live: bool | None = None, director_leased: int | None = None) -> None:
        """M14 supplies the current peer subsystems after that report's controllers step."""
        with self._lock:
            self._controller = dict(starter=deepcopy(starter), side_ops=deepcopy(side_ops), director_live=director_live,
                                    director_leased=director_leased)

    def _profile(self):
        rt = self._runtime
        op = self._opening if self._has_opening else None
        age = max(0.0, self._clock() - self._seen_at) if self._seen_at is not None else 0.0
        now = (self._report_at or 0.0) + age
        rec = self._active if rt and self._active and rt.session_id == self._active["session"] else None
        latest = rec["pending"] if rec else None
        policy_rec = latest if latest and latest["body"]["action"] == "policy" else rec["policy"] if rec else None
        policy = _policy_from_op(policy_rec) if policy_rec else None
        # M7's policy reader needs a real id to compare with the echo.
        profile = evaluate(terrain=rt.terrain_id if rt else None, scenario=rt.scenario_id if rt else None,
            runtime=rt, opening=op, starter=self._controller["starter"], side_ops=self._controller["side_ops"],
            director_live=self._controller["director_live"],
            keep_clear_zones=sum(z.kind == "keep_clear" for z in self._zones) if self._private.keep_clear else 0,
            report_age_s=age, mode=self._mode["mode"], now=now, policy=policy,
            expected_revision=latest["body"]["revision"] if latest else None)
        stats = self._census(rt, op, now) if rt and rt.is_full else {"mirror_state": "absent"}
        changes = {}
        if rt and rt.is_full and rt.has("census"):
            status = stats["mirror_state"]
            if status in ("absent", "stalled"):
                changes["census"] = Check("census", "failed", f"census_{status}", "reported")
            elif status != "complete":
                changes["census"] = Check("census", "pending", "census_mirror_incomplete", "reported")
        if rt and rt.is_full and self._atlas is None:
            changes["atlas"] = Check("atlas", "failed", "atlas_missing", "reported")
        if self._plan_reason and op and op.plan.effective_source == "none":
            changes["plan"] = Check("plan", "failed" if self._plan_reason in ("zone_limit", "plan_retry_bounded")
                                    else "pending", self._plan_reason, "reported")
        if self._faults and rt and rt.is_full:
            changes["exchange_store"] = Check("exchange_store", "failed", "exchange_store_unavailable", "reported")
        if changes and profile.state not in ("off", "stale") and rt and (rt.terrain_id, rt.scenario_id) in CONTEXTS:
            checks = tuple(changes.pop(c.id, c) for c in profile.checks) + tuple(changes.values())
            state = ("degraded" if any(c.state in ("failed", "degraded") for c in checks) else
                     "preparing" if any(c.state == "pending" for c in checks) else profile.state)
            profile = replace(profile, checks=checks, state=state)
        return profile, op, rt, rec, policy, stats, age

    def health(self) -> dict:
        with self._lock:
            profile, op, rt, _, policy, _, _ = self._profile()
            result = health_scalars(profile, op, rt, self._mode["mode"], mode_source=self._mode["source"], policy=policy)
            result["atlas"] = "ok" if self._atlas is not None else "missing"
            return result

    def view(self) -> dict:
        with self._lock:
            profile, op, rt, rec, policy, stats, age = self._profile()
            pending = rec["pending"] if rec else None
            operation = rec["receipt"] if rec else None
            plan = rec["plan"] if rec else None
            if pending:
                body = pending["body"]
                operation = {k: body.get(k, "") for k in ("action", "operation_id", "revision", "episode_kind")}
                operation.update(state="sent" if self._sent == body["operation_id"] else "queued",
                                 reason="", at=pending["at"])
                if body["action"] == "plan":
                    plan = pending
            sites = {}
            if rt and rt.is_full:
                ids = {p.site_id for p in self._opening.posts} if self._opening else set()
                if self._opening and self._opening.plan.objective_site:
                    ids.add(self._opening.plan.objective_site)
                if self._opening:
                    ids.update(z.site_id for z in self._opening.tombstones)
                ids.update(b.site_id for b in self.census.bases(rt.session_id))
                starter_site = (self._controller["starter"] or {}).get("site")
                if starter_site:
                    ids.add(starter_site)
                for sid in sorted(ids):
                    v = self.census.verdict(rt.session_id, sid, "hold") if sid == starter_site else None
                    v = v or self.census.verdict(rt.session_id, sid)
                    if v:
                        sites[sid] = dict(site_id=sid, x=v.x, z=v.z, r=v.r, kind=v.kind)
            decision = None if plan is None else {**plan["decision"], "episode_kind": plan["body"]["episode_kind"],
                                                   "slots": [{"row": row["row"], "site_id": row["site_id"]}
                                                             for row in plan["native_rows"]]}
            if self._mode["mode"] == "observe" and self._shadow_decision is not None:
                decision = deepcopy(self._shadow_decision)
            learning = (self.learner.summary(rt.terrain_id, rt.scenario_id)
                        if rt and (rt.terrain_id, rt.scenario_id) in CONTEXTS else None)
            draw = self._atlas.draw(self._facts.draw) if self._atlas and self._facts else None
            return dict(mode=self._mode_view(), runtime=rt.model_dump(exclude_none=True) if rt else None,
                        last_runtime=deepcopy(self._last_runtime), opening=op.model_dump(exclude_none=True) if op else None,
                        blood_ok=policy.blood_ok if policy else 70, profile=profile.as_dict(), operation=deepcopy(operation),
                        decision=decision, sites=list(sites.values()), zones=[z.wire() for z in self._zones],
                        starter=deepcopy(self._controller["starter"]), director_leased=self._controller["director_leased"],
                        learning=learning, log=deepcopy(list(reversed(self._log))), census=stats,
                        frontier=[{"x": x, "z": z, "r": policy.start_m if policy else 400}
                                  for x, z in self._facts.player_spawns] if draw else [],
                        exchange=self._state, atlas="ok" if self._atlas is not None else "missing",
                        report_age_s=age if self._seen_at is not None else None, store=dict(self._faults))
