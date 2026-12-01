"""Arland starter keeper (DESIGN.md 7.1) and the ghost-hold fix in ``DynamicWorld._running``.

Every case drives the real ``DynamicWorld`` outbox (in-memory store) against a small model of the Dynamic
World 1.1.1 game side: one operation per reply, acknowledgements, node states and progress. The Director
cases use the real ``MatchDirector``. No model, no network, no game.
"""

import json
import math
from pathlib import Path

import pytest

import opening_wire as wire
from dynamic_world import ContentError, DraftAction, DraftSave, DynamicWorld, DynamicWorldReport
from match_director import DirectorAction, DirectorRuntime, MatchDirector, SECTORS
from opening_census import OpeningCensus, Verdict
from opening_wire import Probe, parse_core_runtime
from starter_keeper import (EPISODE_CLOSE_S, HOLD_DURATION_S, HOLD_RADIUS_M, HOLD_TIMEOUT_S, MAX_ALTERNATES,
                            REFRESH_OPS_LIMIT, REFRESH_S, RETRY_S, STOP_OPS_LIMIT, YIELD_DEFERRED_S, YIELD_IDLE_S,
                            StarterKeeper, infer_legacy_draw, legacy_candidates)
from terrain_atlas import load_atlas
from terrain_maps import TERRAINS

ATLAS = load_atlas("arland")
DRAFTS = Path("state/dynamic_world_state/drafts.json")
STARTER = Path("state/opening_state/starter.json")
SESSION = "arland-match-1"
CORE_SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"
HQ_EAST = (1621.8, 902.7)
HQ_WEST = (1157.7, 3282.5)
FAR_FROM_BALD_RIDGE = (2700.0, 1700.0)       # 1,073 m from the Bald Ridge hold
NEAR_BALD_RIDGE = (1900.0, 1500.0)           # 293 m from it
USABLE = wire.FLAG_IN_BOUNDS | wire.FLAG_DRY | wire.FLAG_SLOPE_OK | wire.FLAG_NAV_OK


def hold(site_id, x, z, *, flags=USABLE, reason="", use="hold", r=30, kind="probe"):
    return Verdict(site_id=site_id, kind=kind, src="probe", x=x, y=10.0, z=z, r=r, flags=flags, reason=reason,
                   use=use, off=0)


BALD_RIDGE = hold("obj_e_1716_1271", 1715.8, 1271.3)        # DESIGN.md 1.5, draw E starter
CROSSROADS = hold("obj_e_1954_1461", 1953.7, 1461.4)
MOSS_FOREST = hold("obj_e_2526_1106", 2525.9, 1106.2)
SECOND_MOSS = hold("obj_e_2501_1238", 2501.0, 1237.7)
HAND_PLACED = hold("hand_moss_hill_wop", 1613.2, 894.9)     # last night's hold, 11.6 m from the HQEast flag
LIGHTHOUSE = hold("obj_e_1463_1163", 1462.6, 1162.6)        # 305 m from HQEast: its circle reaches into the ring


# ── In-memory state store with the server's read and write contract ──

class Store:
    def __init__(self):
        self.files: dict[str, str] = {}
        self.fail_writes = False

    def read(self, path):
        key = str(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        data = json.loads(self.files[key])
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def write(self, path, data):
        if self.fail_writes:
            raise OSError("disk full")
        self.files[str(path)] = json.dumps(data)
        return True

    def json(self, path):
        return json.loads(self.files[str(path)])


# ── Dynamic World 1.1.1 as the middleware sees it ──

class FakeGame:
    def __init__(self, session=SESSION, terrain="arland"):
        self.session, self.terrain = session, terrain
        self.revision = 0
        self.ack = None
        self.nodes: dict[str, list] = {}
        self.reject: list[str] = []
        self.applied: list[tuple[str, str, str]] = []

    def report(self) -> DynamicWorldReport:
        bounds = dict(zip(("min_x", "min_z", "max_x", "max_z"), map(float, TERRAINS[self.terrain].extent)))
        data = {"version": 1, "terrain_id": self.terrain, "scenario_id": "conflict", "session_id": self.session,
                "bounds": bounds, "revision": self.revision,
                "nodes": [{"node_id": key, "state": state, "progress_pct": pct} for key, (state, pct) in self.nodes.items()]}
        if self.ack:
            data["ack"] = self.ack
        return DynamicWorldReport.model_validate(data)

    def apply(self, sync):
        if sync["session_id"] != self.session or sync["revision"] != self.revision + 1:
            return
        self.revision = sync["revision"]
        node_id, status, reason = sync["node_id"], "applied", ""
        if sync["action"] == "activate":
            if self.reject:
                status, reason = "rejected", self.reject.pop(0)
            elif node_id in self.nodes:
                status, reason = "rejected", "duplicate_node_id"
            else:
                self.nodes[node_id] = ["active", 0]
        elif self.nodes.get(node_id, [None])[0] in ("active", "hidden"):
            self.nodes[node_id][0] = "cancelled"
        else:
            status, reason = "rejected", "node_not_active"
        self.ack = {"operation_id": sync["operation_id"], "revision": self.revision, "status": status, "reason": reason}
        self.applied.append((sync["action"], node_id, status))

    def finish(self, node_id, state, progress=None):
        self.nodes[node_id][0] = state
        if progress is not None:
            self.nodes[node_id][1] = progress

    def new_match(self, session):
        self.session, self.revision, self.ack, self.nodes = session, 0, None, {}


def core_runtime(phase="empty", *, phase_s=10, stage="full", ready=True, restored=False, draw_unknown=False,
                 terrain="arland", scenario="conflict", bases=None, facts=True, deployed_count=None):
    connected, deployed = {"empty": (0, 0), "cooldown": (0, 0), "staging": (1, 0), "unattended": (1, 0),
                           "live": (1, 1)}.get(phase, (0, 0))
    if deployed_count is not None:
        connected, deployed = max(connected, deployed_count), deployed_count
    data = {"version": 1, "session_id": CORE_SESSION, "build": "1.0.15", "terrain_id": terrain,
            "scenario_id": scenario, "host": "hook", "stage": stage, "armed": True,
            "capabilities": ["facts", "ledger", "census", "plan"], "shed": 0}
    if stage == "full":
        data["presence"] = {"phase": phase, "connected": connected, "deployed": deployed, "us": deployed, "ussr": 0,
                            "fia": 0, "phase_s": int(phase_s), "empty_s": int(phase_s) if not connected else 0,
                            "idle_s": 0, "near_hostile": 0}
        if facts:
            data["facts"] = {"ready": ready, "draw_unknown": draw_unknown, "restored": restored,
                             "history_incomplete": False, "player_faction": "us", "post_faction": "fia",
                             "hq_us": "base_hqeast" if ready else "", "hq_ussr": "", "native": "on",
                             "native_points": 30, "tod_h": 9.5, "night": False, "weather": "clear"}
        data["bases"] = bases if bases is not None else [{"site_id": "base_hqeast", "owner": "us", "spawn": True}]
    runtime = parse_core_runtime(data)
    assert runtime is not None
    return runtime


DEFAULT = object()


class World:
    """One game with Dynamic World, the middleware's outbox and the keeper, ticked once per report."""

    def __init__(self, *, enabled=True, legacy_arm=False, store=None, session=SESSION, terrain="arland",
                 game_expiry=False):
        self.store = store or Store()
        self.mono = [1000.0]
        self.dw = DynamicWorld(DRAFTS, self.store.read, self.store.write, clock=lambda: self.mono[0])
        self.game = FakeGame(session, terrain=terrain)
        self.keeper = StarterKeeper(STARTER, self.store.read, self.store.write, enabled=enabled, legacy_arm=legacy_arm)
        self.now = 1_800_000_000.0
        self.phase, self.phase_s = None, 0.0
        self.syncs: list[dict] = []
        self.deadlines = {} if game_expiry else None

    def restart_keeper(self, **kwargs):
        kwargs.setdefault("enabled", True)
        kwargs.setdefault("legacy_arm", False)
        self.keeper = StarterKeeper(STARTER, self.store.read, self.store.write, **kwargs)

    def tick(self, phase="empty", *, objective=DEFAULT, alternates=(), positions=(), deferred=None, runtime=DEFAULT,
             advance=30.0, legacy_us_positions=None, atlas=ATLAS, delivery="apply"):
        if phase != self.phase:
            self.phase, self.phase_s = phase, 0.0
        if self.deadlines is not None:
            for node_id, ends in self.deadlines.items():
                if (self.now >= ends and node_id in self.game.nodes
                        and self.game.nodes[node_id][0] == "active"):
                    self.game.finish(node_id, "expired")
        report = self.game.report()
        assert self.dw.observe(report)
        if runtime is DEFAULT:
            runtime = core_runtime(phase, phase_s=self.phase_s)
        self.keeper.step(self.dw, report, runtime, BALD_RIDGE if objective is DEFAULT else objective,
                         list(alternates), atlas, list(positions), deferred, self.now,
                         legacy_us_positions=legacy_us_positions)
        sync = None if delivery == "queued" else self.dw.relay(report)
        if sync is not None:
            assert self.dw.targets_current_match(sync)
            if delivery == "apply":
                self.game.apply(sync)
                if self.deadlines is not None and sync["action"] == "activate":
                    self.deadlines[sync["node_id"]] = self.now + sync["node"]["timeout_s"]
            self.syncs.append(sync)
        self.mono[0] += advance
        self.now += advance
        self.phase_s += advance
        return sync

    def restart_middleware(self, **kwargs):
        self.dw = DynamicWorld(DRAFTS, self.store.read, self.store.write, clock=lambda: self.mono[0])
        self.restart_keeper(**kwargs)

    def run(self, seconds, phase="empty", **kwargs):
        syncs = []
        for _ in range(int(seconds // 30)):
            sync = self.tick(phase, **kwargs)
            if sync is not None:
                syncs.append(sync)
        return syncs

    def status(self):
        return self.keeper.status()

    def drafts(self):
        return self.dw.view()["drafts"]

    def starter_id(self):
        return self.keeper._state.draft_id

    def active_id(self):
        live = [key for key, (state, _) in self.game.nodes.items() if state in ("active", "hidden")]
        assert len(live) <= 1
        return live[0] if live else None


# ── Issue ──

def test_issues_a_hold_on_an_empty_server_exactly_as_the_chat_hold():
    world = World()
    sync = world.tick()
    assert sync["action"] == "activate"
    node = sync["node"]
    assert node["kind"] == "hold_zone" and node["faction"] == "US"
    assert (node["x"], node["z"]) == (1715.8, 1271.3)
    assert (node["radius_m"], node["duration_s"], node["timeout_s"]) == (HOLD_RADIUS_M, HOLD_DURATION_S, HOLD_TIMEOUT_S)
    assert node["title"] == "Starter: Bald Ridge"
    draft, = world.drafts()
    assert draft["node_id"] == sync["node_id"] and draft["delivery"]["action"] == "activate"
    status = world.status()
    assert status["state"] == "issued" and status["site"] == "obj_e_1716_1271" and status["ops_used"] == 1
    world.tick()
    status = world.status()
    assert world.game.nodes[sync["node_id"]] == ["active", 0]
    assert status["state"] == "active" and status["age_s"] == 30 and status["last_error"] == ""
    assert tuple(status)[:4] == ("state", "site", "age_s", "ops_used")


def test_state_lives_in_starter_json_and_drafts_json_keeps_its_schema():
    world = World()
    world.tick()
    world.tick()
    saved = world.store.json(STARTER)
    assert saved["schema_version"] == 1 and saved["session_id"] == SESSION
    assert saved["draft_id"] == world.starter_id() and saved["site"] == "obj_e_1716_1271"
    assert set(world.store.json(DRAFTS)) == {"schema_version", "session_id", "terrain_id", "retired_sessions",
                                            "drafts", "director_nodes", "director_revision"}
    world.tick("live", positions=[NEAR_BALD_RIDGE, FAR_FROM_BALD_RIDGE])
    text = world.store.files[str(STARTER)]
    for private in ("1900", "2700", "player", "position"):
        assert private not in text


def test_early_issue_from_the_first_usable_hold_verdict_before_any_plan(tmp_path):
    # The census mirror of a stock Conflict world: both main bases enumerated, one hold probe answered.
    files = Store()
    census = OpeningCensus(tmp_path, files.read, files.write)
    instance = "2af4ea90-f0a5-4862-b761-19417c4a0bc4"
    census.pair(instance, CORE_SESSION, "arland", "conflict")
    rows = sorted([
        {"site_id": "base_hqeast", "kind": "base", "src": "game", "x": 1621.8, "y": 4.0, "z": 902.7, "r": 150,
         "flags": wire.FLAG_HQ_CAPABLE, "reason": "", "use": "", "off": 0},
        {"site_id": "base_hqwest", "kind": "base", "src": "game", "x": 1157.7, "y": 1.2, "z": 3282.5, "r": 150,
         "flags": wire.FLAG_HQ_CAPABLE, "reason": "", "use": "", "off": 0},
    ], key=lambda row: row["site_id"])
    digest = wire.census_digest([(row["site_id"], row["kind"]) for row in rows])
    census.queue_probes(CORE_SESSION, [Probe("obj_e_1716_1271", 1715.8, 1271.3, "hold", 30),
                                       Probe("hand_moss_hill_wop", 1613.2, 894.9, "hold", 30)])

    def frame(sites, offset, seq=0):
        return {"version": 1, "instance": instance, "session_id": CORE_SESSION, "terrain_id": "arland",
                "scenario_id": "conflict", "digest": digest, "enumerated": len(rows), "offset": offset,
                "probe_seq": seq, "sites": sites}

    reply = census.accept_frame(frame(rows, 0))
    assert [p["site_id"] for p in reply["probes"]] == ["obj_e_1716_1271", "hand_moss_hill_wop"]
    answers = []
    for probe in reply["probes"]:
        x, z = map(float, probe["pos"].split(","))
        answers.append({"site_id": probe["site_id"], "kind": "probe", "src": "probe", "x": x, "y": 5.0, "z": z,
                        "r": 0, "flags": USABLE, "reason": "", "use": "hold", "off": 0})
    census.accept_frame(frame(answers, len(rows), reply["probe_seq"]))
    usable = census.usable(CORE_SESSION, "hold")
    assert list(usable) == ["obj_e_1716_1271"]            # the hand-placed hold fails the circle around HQEast
    world = World()
    sync = world.tick("empty", objective=usable["obj_e_1716_1271"])     # no plan, no core_opening at all
    assert sync["action"] == "activate" and sync["node"]["x"] == 1715.8
    world.tick("unattended", objective=usable["obj_e_1716_1271"])
    assert world.status()["state"] == "active"


@pytest.mark.parametrize("objective, reason", [
    (HAND_PLACED, "objective_refused"),
    (LIGHTHOUSE, "objective_refused"),
    (hold("obj_e_1716_1271", 1715.8, 1271.3, use="post"), "objective_refused"),
    (hold("obj_e_1716_1271", 1715.8, 1271.3, reason="not_dry"), "objective_refused"),
    (hold("obj_e_1716_1271", 1715.8, 1271.3, flags=USABLE & ~wire.FLAG_NAV_OK), "objective_refused"),
    (hold("obj_e_1716_1271", 1715.8, 1271.3, flags=USABLE | wire.FLAG_NATIVE_NEAR), "objective_refused"),
    (None, "no_objective"),
])
def test_never_issues_an_objective_that_is_not_a_usable_hold_clear_of_every_spawn(objective, reason):
    world = World()
    assert world.tick(objective=objective) is None
    assert world.drafts() == []
    status = world.status()
    assert status["state"] == "issued" and status["age_s"] == -1 and status["reason"] == reason
    sync = world.tick(objective=objective, alternates=[CROSSROADS])
    assert sync["node"]["x"] == CROSSROADS.x


def test_a_base_with_a_player_spawn_point_also_bounds_the_hold_circle():
    near_moss_hill = hold("near_moss_hill", 2292.8 + 200.0, 1223.6)        # 200 m from the Moss Hill base
    runtime = core_runtime(bases=[{"site_id": "base_hqeast", "owner": "us", "spawn": True},
                                  {"site_id": "base_mosshill", "owner": "us", "spawn": True}])
    world = World()
    assert world.tick(objective=near_moss_hill, runtime=runtime) is None
    assert world.status()["reason"] == "objective_refused"
    runtime = core_runtime(bases=[{"site_id": "base_hqeast", "owner": "us", "spawn": True},
                                  {"site_id": "base_mosshill", "owner": "fia", "spawn": False}])
    assert world.tick(objective=near_moss_hill, runtime=runtime)["action"] == "activate"


# ── Refresh, re-issue, staging ──

def test_refresh_at_1800_seconds_on_an_empty_server():
    world = World()
    first = world.tick()["node_id"]
    assert world.run(REFRESH_S - 30) == []                              # up to 1,770 s of age: nothing sent
    assert world.status()["state"] == "active"
    sync = world.tick()                                                 # age 1,800 s
    assert sync["action"] == "cancel" and sync["node_id"] == first
    assert world.status()["state"] == "refreshing"
    fresh = world.tick()                                                # the cancel is acknowledged
    assert fresh["action"] == "activate" and fresh["node_id"] != first
    assert first not in [d["node_id"] for d in world.drafts()]          # the cancelled draft is deleted at once
    world.tick()
    status = world.status()
    assert status["state"] == "active" and status["ops_used"] == 3 and status["age_s"] == 30
    assert [op for op, _, _ in world.game.applied] == ["activate", "cancel", "activate"]


def test_reissue_after_expiry_without_progress():
    world = World()
    first = world.tick()["node_id"]
    world.tick()
    world.game.finish(first, "expired")
    sync = world.tick()
    assert sync["action"] == "activate" and sync["node_id"] != first
    assert [d["node_id"] for d in world.drafts()] == [sync["node_id"]]
    for state in ("cancelled", "failed"):
        world.tick()
        old = world.active_id()
        world.game.finish(old, state)
        assert world.tick("staging")["node_id"] != old


@pytest.mark.parametrize("phase", ["staging", "cooldown"])
def test_staging_and_cooldown_issue_when_no_starter_is_active(phase):
    world = World()
    sync = world.tick(phase)
    assert sync["action"] == "activate"
    world.tick(phase)
    assert world.status()["state"] == "active"


def test_staging_finishes_the_keepers_own_refresh():
    world = World()
    first = world.tick()["node_id"]
    world.run(REFRESH_S - 30)
    assert world.tick()["action"] == "cancel"                           # empty: the refresh starts
    sync = world.tick("staging")                                        # a player connected in the gap
    assert sync["action"] == "activate" and sync["node_id"] != first
    assert world.status()["state"] == "issued"


@pytest.mark.parametrize("phase", ["staging", "cooldown", "live"])
def test_never_cancels_while_anyone_is_connected(phase):
    world = World()
    world.tick()
    syncs = world.run(2 * REFRESH_S, phase, deferred=None, positions=[NEAR_BALD_RIDGE])
    assert syncs == []
    assert world.status()["state"] == "active" and world.status()["age_s"] > REFRESH_S
    assert [op for op, _, _ in world.game.applied] == ["activate"]


def test_live_never_issues_and_never_refreshes():
    world = World()
    assert world.run(3 * REFRESH_S, "live", positions=[NEAR_BALD_RIDGE]) == []
    assert world.drafts() == [] and world.status()["reason"] == "players_deployed"
    world.tick()
    old = world.active_id()
    world.game.finish(old, "expired")
    assert world.run(600, "live", positions=[NEAR_BALD_RIDGE]) == []
    assert world.tick("staging")["action"] == "activate"


# ── Yield ──

def test_yield_cancels_once_when_players_ignore_the_starter_and_the_director_waits():
    world = World()
    world.tick()
    starter = world.active_id() or world.starter_id()
    world.tick()
    kwargs = {"positions": [FAR_FROM_BALD_RIDGE], "deferred": float(YIELD_DEFERRED_S)}
    assert world.run(YIELD_IDLE_S, "live", **kwargs) == []              # 300 s are counted from the first live report
    sync = world.tick("live", **kwargs)
    assert sync["action"] == "cancel" and sync["node_id"] == starter
    status = world.status()
    assert status["state"] == "done" and status["yielded"] is True and status["reason"] == "yielded"
    assert world.run(1200, "live", **kwargs) == []                      # one cancel, done for the episode
    assert world.run(600, "staging") == []
    assert world.drafts() == []                                         # the cancelled draft was deleted
    assert [op for op, _, _ in world.game.applied] == ["activate", "cancel"]


@pytest.mark.parametrize("kwargs", [
    {"positions": [FAR_FROM_BALD_RIDGE, NEAR_BALD_RIDGE], "deferred": 600.0},      # someone within 600 m
    {"positions": [FAR_FROM_BALD_RIDGE], "deferred": YIELD_DEFERRED_S - 1.0},      # the Director waited too briefly
    {"positions": [FAR_FROM_BALD_RIDGE], "deferred": None},                         # the Director is not deferring
    {"positions": [], "deferred": 600.0},                                           # positions unknown
])
def test_no_yield_unless_every_condition_holds(kwargs):
    world = World()
    world.tick()
    assert world.run(1800, "live", **kwargs) == []
    assert world.status()["state"] == "active" and world.status()["yielded"] is False


def test_a_player_near_the_hold_restarts_the_yield_timer():
    world = World()
    world.tick()
    far = {"positions": [FAR_FROM_BALD_RIDGE], "deferred": 900.0}
    world.run(240, "live", **far)
    world.tick("live", positions=[NEAR_BALD_RIDGE], deferred=900.0)
    assert world.run(270, "live", **far) == []
    assert world.run(60, "live", **far)[0]["action"] == "cancel"


# ── Done ──

def test_done_after_progress_and_never_reissued_in_the_episode():
    world = World()
    first = world.tick()["node_id"]
    world.tick("live", positions=[NEAR_BALD_RIDGE])
    world.game.finish(first, "active", 40)
    world.tick("live", positions=[NEAR_BALD_RIDGE])
    assert world.status()["state"] == "done"
    world.game.finish(first, "expired")
    world.tick("live")
    assert world.drafts() == []
    assert world.run(EPISODE_CLOSE_S - 60, "empty") == []               # the episode has not closed yet
    assert world.status()["state"] == "done"
    sync = world.run(120, "empty")[0]                                   # 900 s of emptiness closed the episode
    assert sync["action"] == "activate" and sync["node_id"] != first


def test_never_reissued_after_completed_in_the_episode():
    world = World()
    first = world.tick()["node_id"]
    world.tick("live")
    world.game.finish(first, "completed", 100)
    world.tick("live")
    assert world.drafts() == [] and world.status()["state"] == "done"
    assert world.run(600, "staging") == [] and world.run(300, "cooldown") == []
    assert world.run(EPISODE_CLOSE_S - 30, "unattended") == []
    assert world.status()["progress"] == 100


@pytest.mark.parametrize("state", ["completed", "expired", "cancelled", "failed"])
def test_a_terminal_starter_draft_is_deleted_at_once(state):
    world = World()
    first = world.tick()["node_id"]
    world.tick("live")
    world.game.finish(first, state)
    world.tick("live")
    assert first not in [d["node_id"] for d in world.drafts()]
    assert world.dw.operator_hold_available(0)


# ── Rejections and alternates ──

def test_alternate_after_a_position_rejection_at_most_three_a_match():
    world = World()
    alternates = [CROSSROADS, MOSS_FOREST, SECOND_MOSS, hold("obj_e_9999_9999", 2600.0, 1150.0)]
    world.game.reject = ["not_dry_ground", "out_of_bounds", "not_dry_ground", "not_dry_ground"]
    sites = []
    for _ in range(6):
        sync = world.tick(alternates=alternates)
        if sync:
            sites.append((sync["node"]["x"], sync["node"]["z"]))
    assert sites == [(BALD_RIDGE.x, BALD_RIDGE.z), (CROSSROADS.x, CROSSROADS.z), (MOSS_FOREST.x, MOSS_FOREST.z),
                     (SECOND_MOSS.x, SECOND_MOSS.z)]
    status = world.status()
    assert status["reason"] == "positions_rejected" and world.drafts() == []
    assert world.run(3600, alternates=alternates) == []
    assert MAX_ALTERNATES == 3


def test_hold_cap_and_match_not_running_wait_then_retry_the_same_site():
    world = World()
    world.game.reject = ["hold_cap_reached", "match_not_running"]
    first = world.tick()
    assert world.tick() is None and world.status()["reason"] == "retry_wait"
    second = world.run(RETRY_S + 30)[0]
    assert second["node"]["x"] == first["node"]["x"] and second["node_id"] != first["node_id"]
    third = world.run(RETRY_S + 60)[0]
    assert third["node"]["x"] == BALD_RIDGE.x
    world.tick()
    assert world.status()["state"] == "active" and world.status()["ops_used"] == 3


def test_the_game_operation_limit_exhausts_the_keeper():
    world = World()
    world.game.reject = ["session_op_limit"]
    world.tick()
    world.tick()
    assert world.status()["state"] == "exhausted"
    assert world.run(3600) == []


# ── Operation budget ──

def preload(world, **fields):
    record = {"schema_version": 1, "session_id": SESSION, "terrain_id": "arland", **fields}
    world.store.files[str(STARTER)] = json.dumps(record)
    world.restart_keeper()


def test_below_2048_operations_the_keeper_refreshes():
    world = World()
    preload(world, ops_used=REFRESH_OPS_LIMIT - 2)
    world.tick()
    world.run(REFRESH_S - 30)
    assert world.tick()["action"] == "cancel"
    assert world.tick()["action"] == "activate"
    assert world.status()["ops_used"] == REFRESH_OPS_LIMIT + 1


def test_from_2048_operations_only_reissue_on_expiry():
    world = World()
    preload(world, ops_used=REFRESH_OPS_LIMIT)
    first = world.tick()["node_id"]
    assert world.run(2 * REFRESH_S) == []
    assert world.status()["reason"] == "reissue_on_expiry_only"
    world.game.finish(first, "expired")
    assert world.tick()["action"] == "activate"
    assert world.status()["ops_used"] == REFRESH_OPS_LIMIT + 2


def test_from_3584_operations_nothing_more_and_the_view_says_exhausted():
    world = World()
    preload(world, ops_used=STOP_OPS_LIMIT - 1)
    first = world.tick()["node_id"]
    assert world.status()["state"] == "exhausted" and world.status()["ops_used"] == STOP_OPS_LIMIT
    world.tick()
    world.game.finish(first, "expired")
    assert world.run(3600) == [] and world.drafts() == []
    assert world.status()["state"] == "exhausted"
    world = World()
    preload(world, ops_used=STOP_OPS_LIMIT)
    assert world.run(600) == [] and world.status()["state"] == "exhausted"


# ── Preconditions ──

@pytest.mark.parametrize("runtime, state, reason", [
    (None, "unsupported", "core_runtime_missing"),
    (core_runtime(stage="hello"), "unsupported", "runtime_not_negotiated"),
    (core_runtime(restored=True), "unsupported", "restored_world"),
    (core_runtime(ready=False, draw_unknown=True), "unsupported", "draw_unknown"),
    (core_runtime(ready=False), "issued", "facts_not_ready"),
    (core_runtime(facts=False), "unsupported", "facts_missing"),
    (core_runtime(terrain="everon"), "unsupported", "terrain_mismatch"),
    (core_runtime(phase="starting"), "issued", "phase_starting"),
    (core_runtime(phase="ended"), "issued", "phase_ended"),
])
def test_nothing_is_issued_without_a_verified_full_runtime(runtime, state, reason):
    world = World()
    assert world.run(600, runtime=runtime, positions=[(1650.0, 950.0)]) == []
    assert world.drafts() == []
    status = world.status()
    assert (status["state"], status["reason"]) == (state, reason)


def test_without_a_current_dynamic_world_report_nothing_happens():
    world = World()
    world.keeper.step(world.dw, None, core_runtime(), BALD_RIDGE, [], ATLAS, [], None, world.now)
    assert world.status()["state"] == "unsupported" and world.status()["reason"] == "dynamic_world_missing"
    report = world.game.report()
    world.keeper.step(world.dw, report, core_runtime(), BALD_RIDGE, [], ATLAS, [], None, world.now)  # never observed
    assert world.drafts() == []


def test_a_disabled_keeper_does_nothing():
    world = World(enabled=False)
    assert world.run(3600) == []
    assert world.status() == {**world.status(), "state": "off", "site": "", "age_s": -1, "ops_used": 0}


def test_an_operator_hold_keeps_the_slot_and_the_keeper_waits():
    world = World()
    report = world.game.report()
    assert world.dw.observe(report)
    draft = world.dw.save(DraftSave.model_validate({"terrain_id": "arland", "node": {
        "kind": "hold_zone", "title": "Operator hold", "x": 2000.0, "z": 2000.0, "radius_m": 30, "duration_s": 30,
        "timeout_s": 900, "faction": "US"}}))
    world.dw.act(DraftAction.model_validate({"terrain_id": "arland", "node_id": draft["node_id"], "draft_revision": 1,
                                             "action": "activate", "session_id": SESSION}))
    assert world.tick()["node_id"] == draft["node_id"]                 # the operator's activate goes out
    assert world.run(300) == [] and world.status()["reason"] == "hold_slot_taken"
    world.game.finish(draft["node_id"], "expired")
    assert world.tick()["action"] == "activate"


# ── Containment and order inside the report handler ──

def director_runtime(session=SESSION):
    return DirectorRuntime.model_validate({
        "version": 1, "session_id": session, "terrain_id": "arland", "scenario_id": "conflict", "revision": 0,
        "capabilities": [], "assignments": [],
        "budget": {"group_limit": 8, "groups_in_use": 0, "assignment_limit": 3, "assignments_in_use": 0}})


def sitrep_state(players):
    ax, az = SECTORS["arland"][0].anchor
    rows = [{"player_id": i + 1, "faction": "US", "position": [ax + 60.0 + i, 20.0, az + 15.0], "health_pct": 1.0}
            for i in range(players)]
    return {"mission_id": "m", "player_count": players, "players": rows, "friendly_units": [], "enemy_units": []}


def handler(world, director, keeper_phase, players, *, keeper=True):
    """The order of server.py's Dynamic World block (``_dynamic_world.observe``, the starter keeper, then
    ``_director.plan``, ``relay`` and ``directive``) inside the same ``try`` and ``except ContentError``."""
    report = world.game.report()
    runtime, state = director_runtime(), sitrep_state(players)
    current, content_sync, director_sync = False, None, None
    try:
        current = world.dw.observe(report, director_confirmed=director.can_observe(report, runtime, "m", None))
        director.observe(report, runtime, state, None)
        if current and keeper:
            world.keeper.step(world.dw, report, core_runtime(keeper_phase), BALD_RIDGE, [], ATLAS,
                              [], None, world.now)
        if current:
            permitted = director.plan(report, runtime, state, world.dw)
            content_sync = world.dw.relay(report, director_nodes=permitted)
            director_sync = director.directive(report, runtime, state, world.dw, set())
    except ContentError:
        world.dw.disconnect()
        director.observe(None, None, state, None)
        current, content_sync, director_sync = False, None, None
    log = director.view()["log"]
    world.mono[0] += 10
    world.now += 10
    return current, content_sync, director_sync, (log[0]["reason"] if log else None)


def auto_director(world):
    director = MatchDirector(clock=lambda: world.mono[0])
    director.action(DirectorAction.model_validate({"action": "set_mode", "mode": "auto"}))
    return director


def test_runs_before_the_director_plan_so_the_director_sees_the_slot_taken():
    world = World()
    director = auto_director(world)
    handler(world, director, "staging", 0)
    current, content_sync, _, reason = handler(world, director, "staging", 1)
    assert current and content_sync["node_id"] == world.starter_id()
    assert content_sync["node"]["title"] == "Starter: Bald Ridge"
    assert reason == "hold_capacity_in_use"
    control = World()
    director = auto_director(control)
    handler(control, director, "staging", 0, keeper=False)
    _, content_sync, _, reason = handler(control, director, "staging", 1, keeper=False)
    assert reason == "awaiting_game_receipt" and content_sync["node"]["kind"] == "hold_zone"


@pytest.mark.parametrize("failing", ["save", "act"])
def test_a_409_from_save_or_act_leaves_current_content_and_director_sync_intact(failing, monkeypatch):
    baseline, faulty = World(), World()
    results = []
    for world, inject in ((baseline, False), (faulty, True)):
        director = auto_director(world)
        if inject:
            real = getattr(world.dw, failing)

            def refuse(change, real=real):
                if failing == "save" or change.action == "activate":
                    raise ContentError(409, "This objective ID was already used in this match. Save a new copy.")
                return real(change)
            monkeypatch.setattr(world.dw, failing, refuse)
        handler(world, director, "staging", 0, keeper=inject)       # the baseline runs without a keeper
        results.append(handler(world, director, "staging", 1, keeper=inject))
    (b_current, b_content, b_director, b_reason), (f_current, f_content, f_director, f_reason) = results
    assert f_current is True and b_current is True
    assert f_reason == b_reason == "awaiting_game_receipt"            # the Director planned as if no keeper ran
    assert f_content["node"]["kind"] == b_content["node"]["kind"] == "hold_zone"
    assert f_director == b_director
    assert faulty.keeper.status()["last_error"] in ("save_409", "activate_409")
    assert faulty.dw.is_current_report(faulty.dw._report)              # Dynamic World stayed connected
    assert all(d["node"]["title"] != "Starter: Bald Ridge" for d in faulty.drafts())


def test_the_same_409_escaping_into_the_handler_would_have_disconnected_dynamic_world():
    # The negative control for the containment test: an error raised inside the block resets the report.
    world = World()
    director = auto_director(world)

    class Raising:
        def step(self, *args, **kwargs):
            raise ContentError(409, "routine")
    world.keeper = Raising()
    current, content_sync, director_sync, _ = handler(world, director, "staging", 1)
    assert (current, content_sync, director_sync) == (False, None, None)


def test_step_never_raises_even_on_an_internal_fault(monkeypatch):
    world = World()
    monkeypatch.setattr(world.keeper, "_observe", lambda *a, **k: 1 / 0)
    world.tick()
    assert world.status()["last_error"] == "internal_error"
    world.store.fail_writes = True
    monkeypatch.undo()
    world.keeper._state.ops_used = 7
    world.keeper.step(world.dw, world.game.report(), core_runtime(), BALD_RIDGE, [], ATLAS, [], None, world.now)
    assert world.status()["store"] == "error"


# ── Persistence, restart and match change ──

def test_a_restart_continues_the_match_without_a_second_issue():
    world = World()
    first = world.tick()["node_id"]
    world.tick()
    world.restart_keeper()
    assert world.run(600) == []
    assert world.status()["state"] == "active" and world.starter_id() == first and world.status()["ops_used"] == 1
    world.run(REFRESH_S - 660)
    assert world.tick()["action"] == "cancel"                           # the age survived the restart


def test_a_corrupt_record_is_replaced_and_the_keeper_works():
    store = Store()
    store.files[str(STARTER)] = "not json"
    world = World(store=store)
    assert world.tick()["action"] == "activate"
    store.files[str(STARTER)] = json.dumps({"schema_version": 9})
    world.restart_keeper()
    world.tick()
    assert world.store.json(STARTER)["schema_version"] == 1


def test_a_new_match_deletes_the_old_starter_and_resets_the_budget():
    world = World()
    first = world.tick()["node_id"]
    world.tick()
    preload_ops = world.status()["ops_used"]
    assert preload_ops == 1
    world.game.new_match("arland-match-2")
    sync = world.tick()
    assert sync["action"] == "activate" and sync["session_id"] == "arland-match-2"
    assert first not in [d["node_id"] for d in world.drafts()]
    assert world.status()["ops_used"] == 1 and world.store.json(STARTER)["session_id"] == "arland-match-2"


def test_reset_forgets_live_observation_only():
    world = World()
    world.tick()
    world.run(240, "live", positions=[FAR_FROM_BALD_RIDGE], deferred=900.0)
    world.keeper.reset()
    assert world.starter_id() is not None and world.status()["ops_used"] == 1
    assert world.run(270, "live", positions=[FAR_FROM_BALD_RIDGE], deferred=900.0) == []
    assert world.run(60, "live", positions=[FAR_FROM_BALD_RIDGE], deferred=900.0)[0]["action"] == "cancel"


# ── Core 1.0.14: arm on the first deploy, only with its flag ──

def test_legacy_arm_on_deploy_only_with_its_flag():
    world = World()
    assert world.run(600, "live", runtime=None, positions=[(1650.0, 950.0)]) == []
    assert world.status()["state"] == "unsupported" and world.status()["reason"] == "core_runtime_missing"
    world = World(legacy_arm=True)
    assert world.run(300, runtime=None) == []                           # nobody deployed: nothing
    assert world.status()["reason"] == "legacy_waiting_deploy"
    sync = world.tick(runtime=None, positions=[(1650.0, 950.0)], legacy_us_positions=[(1650.0, 950.0)])
    assert (sync["node"]["x"], sync["node"]["z"]) == (1715.8, 1271.3)
    world.tick(runtime=None, positions=[(1650.0, 950.0)])
    first = world.active_id()
    world.game.finish(first, "expired")
    assert world.run(3600, runtime=None, positions=[(1650.0, 950.0)]) == []    # one activation a match
    assert world.drafts() == []


def test_legacy_draw_inference():
    assert infer_legacy_draw(ATLAS, (1650.0, 950.0)) == "E"
    assert infer_legacy_draw(ATLAS, (1180.0, 3250.0)) == "W"
    assert infer_legacy_draw(ATLAS, FAR_FROM_BALD_RIDGE) is None
    assert legacy_candidates(ATLAS, "E")[0] == ("obj_e_1716_1271", 1715.8, 1271.3)      # DESIGN.md 1.5, draw E
    assert legacy_candidates(ATLAS, "W")[0] == ("obj_w_1496_2917", 1496.2, 2916.9)      # DESIGN.md 1.5, draw W
    for draw, start in (("E", HQ_EAST), ("W", HQ_WEST)):
        names = [site for site, _, _ in legacy_candidates(ATLAS, draw)]
        assert "obj_e_1463_1163" not in names and "obj_w_860_3527" not in names      # Lighthouse, Heath Point
        assert "obj_w_1366_2940" not in names                                          # the apron: native spawn
        for site, x, z in legacy_candidates(ATLAS, draw):
            assert math.hypot(x - start[0], z - start[1]) >= 335
    world = World(legacy_arm=True)
    assert world.tick(runtime=None, positions=[FAR_FROM_BALD_RIDGE], legacy_us_positions=[FAR_FROM_BALD_RIDGE]) is None
    assert world.status()["reason"] == "legacy_draw_unknown"
    sync = world.tick(runtime=None, positions=[(1180.0, 3250.0)], legacy_us_positions=[(1180.0, 3250.0)])
    assert (sync["node"]["x"], sync["node"]["z"]) == (1496.2, 2916.9)


def test_legacy_flag_is_not_used_when_core_1_0_15_reports():
    world = World(legacy_arm=True)
    assert world.run(600, "live", positions=[(1650.0, 950.0)]) == []


@pytest.mark.parametrize("delivery", ["queued", "drop"])
@pytest.mark.parametrize("boundary", ["deployed", "restored", "disabled", "core_disappeared"])
def test_unresolved_activation_is_not_relayed_across_a_safety_boundary(delivery, boundary):
    world = World(legacy_arm=True)
    world.tick("staging", delivery=delivery)
    original = world.starter_id()
    assert world.drafts()[0]["delivery"]["state"] == ("queued" if delivery == "queued" else "sent")
    world.restart_middleware(legacy_arm=True)
    args = {}
    if boundary == "deployed":
        # The positive deployed count wins even if the phase label lags.
        args["runtime"] = core_runtime("staging", deployed_count=1)
    elif boundary == "restored":
        args["runtime"] = core_runtime(restored=True)
    elif boundary == "disabled":
        world.keeper.enabled = False
    else:
        args.update(runtime=None, legacy_us_positions=[(1650.0, 950.0)])
    assert world.tick(**args) is None
    assert not world.game.applied and world.drafts() == []
    assert world.keeper._state.failures == 0
    world.keeper.enabled = True
    fresh = world.tick("staging")
    assert fresh["action"] == "activate" and fresh["node_id"] != original


def test_withdrawal_is_fail_closed_even_if_draft_storage_rejects_the_write(monkeypatch):
    world = World()
    world.tick(delivery="drop")
    commit = world.dw._commit

    def refuse(data):
        if any(draft.delivery and draft.delivery.reason == "starter_phase_changed" for draft in data.drafts.values()):
            raise ContentError(503, "disk unavailable")
        return commit(data)

    monkeypatch.setattr(world.dw, "_commit", refuse)
    assert world.tick("live", positions=[FAR_FROM_BALD_RIDGE]) is None
    assert world.status()["last_error"] == "withdraw_503"
    assert world.drafts()[0]["delivery"]["state"] == "sent"
    monkeypatch.undo()
    assert world.tick("live", positions=[FAR_FROM_BALD_RIDGE]) is None
    assert world.drafts() == [] and not world.game.applied


def test_pending_activation_is_withdrawn_when_the_verdict_is_no_longer_usable():
    world = World()
    world.tick(delivery="drop")
    starter = world.starter_id()
    invalid = hold(BALD_RIDGE.site_id, BALD_RIDGE.x, BALD_RIDGE.z, reason="hazard_prop")
    assert world.tick(objective=invalid) is None and world.drafts() == []
    assert world.tick(objective=CROSSROADS)["node_id"] != starter


@pytest.mark.parametrize("delivery", ["queued", "drop"])
def test_empty_refresh_cancel_never_leaves_on_a_staging_report(delivery):
    world = World()
    original = world.tick()["node_id"]
    world.run(REFRESH_S - 30)
    world.tick(delivery=delivery)
    assert world.drafts()[0]["delivery"]["action"] == "cancel"
    world.restart_middleware()
    assert world.tick("staging") is None
    assert world.active_id() == original and world.status()["state"] == "active"
    assert [op for op, _, _ in world.game.applied] == ["activate"]


def test_keep_the_active_hold_until_there_is_a_current_successor_verdict():
    world = World(game_expiry=True)
    original = world.tick()["node_id"]
    world.run(REFRESH_S - 30)
    assert world.tick(objective=None) is None
    assert world.active_id() == original and world.status()["reason"] == "no_objective"
    assert world.tick()["action"] == "cancel"
    assert world.tick("staging", objective=HAND_PLACED) is None
    assert world.drafts() == []
    assert world.tick("staging")["action"] == "activate"


def test_hour_long_keepalive_and_expiry_backoff_use_actual_deadlines():
    world = World(game_expiry=True)
    assert [s["action"] for s in world.run(8 * HOLD_TIMEOUT_S)] == ["activate", "cancel"] * 15 + ["activate"]
    assert len(world.drafts()) == 1 and world.status()["ops_used"] == 31
    assert len({s["node_id"] for s in world.syncs if s["action"] == "activate"}) == 16

    world = World(game_expiry=True)
    preload(world, ops_used=REFRESH_OPS_LIMIT)
    original = world.tick()["node_id"]
    assert world.run(HOLD_TIMEOUT_S - 30) == []
    assert world.active_id() == original
    fresh = world.tick()
    assert world.game.nodes[original][0] == "expired"
    assert fresh["action"] == "activate" and fresh["node_id"] != original
    assert [s["action"] for s in world.syncs] == ["activate", "activate"]


def test_a_staged_private_outbox_operation_cannot_delay_a_starter_activation():
    world = World()
    draft = world.dw.save(DraftSave.model_validate({"terrain_id": "arland", "node": {
        "kind": "hidden_discovery", "title": "Manual", "x": 1700.0, "z": 1300.0, "radius_m": 30.0,
        "duration_s": 35, "timeout_s": 3600, "faction": "US",
    }}))
    world.dw.act(DraftAction.model_validate({"terrain_id": "arland", "node_id": draft["node_id"],
                                            "draft_revision": draft["draft_revision"], "action": "stage"}))
    assert world.tick()["node_id"] == draft["node_id"]
    assert world.starter_id() is None and world.status()["reason"] == "awaiting_ack"
    assert world.tick("live", positions=[FAR_FROM_BALD_RIDGE]) is None


def test_draft_issue_pauses_if_keeper_cannot_persist_ownership(monkeypatch):
    world = World()
    write = world.store.write

    def fail_starter_only(path, data):
        if path == STARTER:
            return False
        return write(path, data)

    monkeypatch.setattr(world.keeper, "_write", fail_starter_only)
    assert world.tick() is None
    assert not world.drafts() and world.status()["store"] == "error"
    world.restart_middleware()
    assert world.tick("live", positions=[FAR_FROM_BALD_RIDGE]) is None


def test_scope_is_stock_arland_and_legacy_requires_an_explicit_verified_us_deploy():
    everon = World(legacy_arm=True, terrain="everon")
    assert everon.tick(runtime=core_runtime(terrain="everon"), atlas=load_atlas("everon")) is None
    assert everon.tick(runtime=None, legacy_us_positions=[(1650.0, 950.0)]) is None
    assert everon.status()["reason"] == "scenario_unsupported" and not everon.drafts()
    assert str(STARTER) not in everon.store.files
    world = World(legacy_arm=True)
    assert world.tick(runtime=core_runtime(scenario="ai_war_everon")) is None
    assert world.status()["reason"] == "scenario_mismatch"
    world = World(legacy_arm=True)
    assert world.tick(runtime=None, positions=[(1650.0, 950.0)]) is None
    assert world.tick(runtime=None, positions=[(1650.0, 950.0)], legacy_us_positions=[]) is None
    assert world.tick(runtime=None, positions=[(1650.0, 950.0)],
                      legacy_us_positions=[(1650.0, 950.0)])["action"] == "activate"


def test_legacy_does_not_arm_again_if_its_first_receipt_is_already_terminal():
    world = World(legacy_arm=True, game_expiry=True)
    at_hq = [(1650.0, 950.0)]
    first = world.tick(runtime=None, positions=at_hq, legacy_us_positions=at_hq, advance=HOLD_TIMEOUT_S)
    assert world.tick(runtime=None, positions=at_hq, legacy_us_positions=at_hq) is None
    assert world.game.nodes[first["node_id"]][0] == "expired" and world.drafts() == []


def test_game_restart_and_world_restore_are_distinct_and_keep_unrelated_drafts():
    world = World(legacy_arm=True)
    starter = world.tick()["node_id"]
    manual = world.dw.save(DraftSave.model_validate({"terrain_id": "arland", "node": {
        "kind": "hold_zone", "title": "Manual", "x": 2000.0, "z": 1500.0, "radius_m": 30.0,
        "duration_s": 35, "timeout_s": 3600, "faction": "US",
    }}))["node_id"]
    world.restart_middleware(legacy_arm=True)
    assert world.tick() is None and world.active_id() == starter and world.status()["ops_used"] == 1
    world.game.new_match("restored-world")
    assert world.tick(runtime=core_runtime(restored=True)) is None
    assert world.status()["reason"] == "restored_world" and world.status()["site"] == ""
    assert [d["node_id"] for d in world.drafts()] == [manual]
    assert world.status()["ops_used"] == 0
    world.game.new_match("fresh-world")
    assert world.tick()["node_id"] != starter and world.status()["ops_used"] == 1


def test_unverified_roster_and_restart_reset_yield_without_storing_player_positions():
    world = World()
    world.tick()
    far = (2700.012345, 1700.098765)
    kwargs = {"positions": [far], "deferred": 900.0}
    assert world.run(270, "live", **kwargs) == []
    assert world.run(180, "live", runtime=core_runtime("live", deployed_count=2), **kwargs) == []
    assert world.run(270, "live", **kwargs) == []
    world.restart_middleware()
    assert world.run(300, "live", **kwargs) == []
    assert world.tick("live", **kwargs)["action"] == "cancel"
    persisted = world.store.files[str(STARTER)]
    assert str(far[0]) not in persisted and str(far[1]) not in persisted and "idle_near_s" not in persisted
    assert str(far[0]) not in str(world.status()) and str(far[1]) not in str(world.status())


# ── The ghost-hold fix (DynamicWorld._running), as the appendix B probe of the Director study ──

def probe_tick(world, director, report, players):
    runtime, state = director_runtime("s1"), sitrep_state(players)
    assert world.dw.observe(report, director_confirmed=director.can_observe(report, runtime, "m", None))
    director.observe(report, runtime, state, None)
    sync = world.dw.relay(report, director_nodes=director.plan(report, runtime, state, world.dw))
    world.mono[0] += 10
    log = director.view()["log"]
    return sync, (log[0]["reason"] if log else None)


def probe_report(revision=0, nodes=(), ack=None):
    bounds = dict(zip(("min_x", "min_z", "max_x", "max_z"), map(float, TERRAINS["arland"].extent)))
    data = {"version": 1, "terrain_id": "arland", "scenario_id": "conflict", "session_id": "s1", "bounds": bounds,
            "revision": revision, "nodes": list(nodes)}
    if ack:
        data["ack"] = ack
    return DynamicWorldReport.model_validate(data)


def _running_before_the_fix(self, node_id, draft):
    """``DynamicWorld._running`` as released in middleware v3.0.13, for the control case below."""
    runtime = self._node_state(node_id, draft.terrain_id)
    if runtime:
        return runtime.state in ("active", "hidden")
    delivery = draft.delivery
    return bool(delivery and delivery.session_id == self._load().session_id
                and delivery.action == "activate" and delivery.state == "applied")


@pytest.mark.parametrize("fixed", [True, False])
def test_ghost_hold_probe_regression(fixed, monkeypatch):
    if not fixed:
        monkeypatch.setattr(DynamicWorld, "_running", _running_before_the_fix)
    world = World()
    director = auto_director(world)
    probe_tick(world, director, probe_report(), 0)
    draft = world.dw.save(DraftSave.model_validate({"terrain_id": "arland", "node": {
        "kind": "hold_zone", "title": "Starter", "briefing": "", "x": 1613.2, "z": 894.9, "radius_m": 30.0,
        "duration_s": 35, "timeout_s": 3600, "faction": "US"}}))
    world.dw.act(DraftAction.model_validate({"terrain_id": "arland", "node_id": draft["node_id"], "draft_revision": 1,
                                             "action": "activate", "session_id": "s1"}))
    sync, _ = probe_tick(world, director, probe_report(), 0)                                      # step 1
    ack = {"operation_id": sync["operation_id"], "revision": sync["revision"], "status": "applied", "reason": ""}
    row = {"node_id": draft["node_id"], "state": "active", "progress_pct": 0}
    assert probe_tick(world, director, probe_report(1, [row], ack), 1) == (None, "hold_capacity_in_use")   # step 2
    # Step 4: the finished starter left the game's 16-row terminal ring. Before the fix this was a ghost
    # hold: the Director deferred every hold with hold_capacity_in_use for the rest of the match.
    sync, reason = probe_tick(world, director, probe_report(1, [], ack), 1)
    if not fixed:
        # The control: the probe reproduces the defect against the released rule.
        assert (sync, reason) == (None, "hold_capacity_in_use")
        world.mono[0] += 600
        assert probe_tick(world, director, probe_report(1, [], ack), 1) == (None, "hold_capacity_in_use")
        return
    assert reason == "awaiting_game_receipt" and sync["node"]["kind"] == "hold_zone"
    assert sync["node_id"] != draft["node_id"]
    assert world.dw.operator_hold_available(0) is False                  # the Director's own hold is now queued
    world.dw.act(DraftAction.model_validate({"terrain_id": "arland", "node_id": draft["node_id"], "draft_revision": 1,
                                             "action": "delete"}))
    assert all(d["node_id"] != draft["node_id"] for d in world.drafts())


def test_ghost_hold_fix_keeps_the_telemetry_drop_rule():
    """Without a current report an applied draft still counts as running (the comment's intent); a current
    report that omits it proves it finished."""
    world = World()
    report = world.game.report()
    assert world.dw.observe(report)
    draft = world.dw.save(DraftSave.model_validate({"terrain_id": "arland", "node": {
        "kind": "hold_zone", "title": "Hold", "x": 2000.0, "z": 2000.0, "radius_m": 30, "duration_s": 30,
        "timeout_s": 900, "faction": "US"}}))
    world.dw.act(DraftAction.model_validate({"terrain_id": "arland", "node_id": draft["node_id"], "draft_revision": 1,
                                             "action": "activate", "session_id": SESSION}))
    world.game.apply(world.dw.relay(report))
    assert world.dw.observe(world.game.report())
    assert world.dw.operator_hold_available(0) is False                  # reported active
    world.game.nodes.clear()                                             # evicted from the terminal ring
    world.mono[0] += 120                                                 # no report for 120 s: telemetry dropped
    delete = DraftAction.model_validate({"terrain_id": "arland", "node_id": draft["node_id"], "draft_revision": 1,
                                         "action": "delete"})
    with pytest.raises(ContentError) as refused:
        world.dw.act(delete)
    assert refused.value.status == 409
    assert world.dw.observe(world.game.report())                         # a current report omits the node
    assert world.dw.operator_hold_available(0) is True
    assert world.dw.act(delete)["status"] == "deleted"


def test_the_appendix_a_keeper_probe_no_longer_leaves_a_ghost():
    world = World()
    first = world.tick()["node_id"]
    world.tick()
    world.game.nodes.clear()                                             # applied, then gone from the report
    world.tick("live")
    assert world.dw.operator_hold_available(0) is True
    assert first not in [d["node_id"] for d in world.drafts()]
    assert world.status()["state"] == "issued" and world.status()["age_s"] == -1
