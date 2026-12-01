"""Fleet status objects: the `director`, `opening` and `starter` health scalars and their sanitizers.

A peer's `/api/health` carries three flat objects of scalars (opening wire contract, section 12).
`probe_game_summary` copies each field by field with its own sanitizer into `director_status`,
`opening_status` and `starter_status`, beside the existing `side_operation_status`. An older peer
sends none of them and its fleet card shows a dash. Model disabled, no network.
"""

from __future__ import annotations

import asyncio
import copy
import json
import typing

import httpx
import pytest
from fastapi.testclient import TestClient

import game_registry
import match_director
import opening_profiles as profiles
import opening_wire
from game_registry import _director_status, _opening_status, _starter_status
from test_runtime_security import ADMIN_HEADER, runtime  # noqa: F401 (fixture)

SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"
PEER_ADMIN = "fleet_status_fixture_key_" + "f" * 32
TERRAIN = game_registry.TerrainConfig("everon", "Everon", 12800, "everon", 1000)

EVERON = ("everon", "ai_war_everon")
RELAY_RUSH = ("everon", "relay_rush")
ARLAND = ("arland", "conflict")

DIRECTOR_FIELDS = ("mode", "live", "connection")
OPENING_FIELDS = ("mode", "mode_source", "keeper", "state", "phase", "posts_ready", "posts_planned", "posts_bleeding",
                  "plan_revision", "draw", "ledger_total", "ledger_limit", "core_build", "atlas")
STARTER_FIELDS = ("state", "site", "age_s", "ops_used")
SANITIZERS = {"director": _director_status, "opening": _opening_status, "starter": _starter_status}
SUMMARY_KEYS = {"director": "director_status", "opening": "opening_status", "starter": "starter_status"}

# What the fleet shows for each production server (DESIGN.md 7.2): the Director is set to Auto
# everywhere, and only Arland has a live Director runtime.
DIRECTOR_NOT_LIVE = {"mode": "auto", "live": False, "connection": "none"}
DIRECTOR_LIVE = {"mode": "auto", "live": True, "connection": "live"}
STARTER_OFF = {"state": "off", "site": "", "age_s": None, "ops_used": 0}
STARTER_ACTIVE = {"state": "active", "site": "cand_1500_1400", "age_s": 600, "ops_used": 4}


# ── Canned Core 1.0.15 reports (contract 2.2 and 3, one per production scenario) ──

def core_runtime(scenario=EVERON, *, phase="empty", build="1.0.15") -> dict:
    terrain, scenario_id = scenario
    arland = scenario == ARLAND
    return {
        "version": 1, "session_id": SESSION, "build": build, "terrain_id": terrain, "scenario_id": scenario_id,
        "host": "hook" if arland else "relay" if scenario == RELAY_RUSH else "component",
        "stage": "full", "armed": True,
        "capabilities": ["facts", "ledger", "census", "plan", "restore", "outcomes", "store", "hazard_query", "heal"],
        "shed": 0,
        "presence": {"phase": phase, "connected": 0, "deployed": 0, "us": 0, "ussr": 0, "fia": 0,
                     "phase_s": 5400, "empty_s": 5400, "idle_s": 0, "near_hostile": 0},
        "facts": {"ready": True, "draw_unknown": False, "restored": False, "history_incomplete": False,
                  "player_faction": "us", "post_faction": "fia" if arland else "ussr",
                  "hq_us": "base_hqeast" if arland else "base_hqnorth",
                  "hq_ussr": "base_hqwest" if arland else "base_hqsouth",
                  "native": "on" if arland else "off", "native_points": 37, "tod_h": 9.5, "night": False,
                  "weather": "clear"},
        "bases": [],
        "ledger": {"mode": "guard", "limit": 64, "limit_source": "engine", "active": 8, "evictions": 0,
                   "dormancy": True, "fps": 30, "census_age_s": 4,
                   "total": 8, "native": 0, "scenario": 0, "post": 8, "command": 0, "crew": 0, "placement": 0,
                   "side_op": 0, "dormant": 0, "reserved": 0, "vehicles": 0,
                   "line_post": 44, "line_other": 57, "reserve_native": 0, "reserve_scenario": 0,
                   "denied_post": 0, "would_deny_command": 0, "would_deny_crew": 0, "would_deny_placement": 0},
    }


def post(row: str, site: str, **changes) -> dict:
    data = {"row": row, "site_id": site, "alt": 0, "tier": 0, "role": "roadblock", "force": "sentry_team",
            "state": "ready", "reason": "", "alive": 2, "staffed": 2, "planned": 2,
            "hp_min": 100, "hp_avg": 100, "hp_30s": 100, "blood_min": 100, "bleeding": 0, "incap": 0, "bleed_s": 0,
            "seed_s": 96, "unseen_losses": 0, "attrition": "none", "restores": 0, "budget_left": 3,
            "next_restore_s": -1, "topups": 0, "latch": "", "contact_s": -1, "clear_s": -1, "kills_player": 0,
            "losses_other": 0, "downs_near": 0, "spawn_off_m": 0, "heals": 0, "treated": 0, "prop_m": -1,
            "wp": "full"}
    data.update(changes)
    return data


def core_opening(scenario=EVERON, posts=None, *, keeper="maintain") -> dict:
    if posts is None:
        posts = [post("r01", "cand_1650_5723"), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    return {
        "version": 1, "session_id": SESSION, "revision": 2,
        "ack": {"operation_id": "9d2179b148a8442da72688defad1f0c9", "revision": 2, "status": "applied", "reason": ""},
        "policy": {"policy_id": "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", "keeper": keeper, "ledger": "guard",
                   "max_tier": {EVERON: 2, RELAY_RUSH: 0, ARLAND: 1}[scenario], "empty_s": 150, "redress_s": 900,
                   "tombstone_s": 3600, "tombstone_m": 300, "muster_s": 0, "scale_s": 0, "treat": 1,
                   "hazard_query": 1, "clear_wire": 0, "zones": 15 if scenario == RELAY_RUSH else 4},
        "census": {"digest": 1830291776, "enumerated": 96, "verdicts": 61, "usable": 52, "pending": 0,
                   "complete": True},
        "plan": {"plan_id": "7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d", "source": "wire",
                 "us_hq": "base_hqeast" if scenario == ARLAND else "base_hqnorth",
                 "objective_site": "" if scenario == RELAY_RUSH else "base_longhill",
                 "rows": len(posts), "tier_live": 0, "posts_live": len(posts),
                 "posts_ready": sum(1 for item in posts if item["state"] == "ready")},
        "episode": {"seq": 1, "state": "idle", "first_deploy_s": -1, "left_start_s": -1, "band_muster": -1,
                    "band_peak": 0, "peak_deployed": 0, "window_s": 0, "deployed_s": 0, "populated_s": 0,
                    "fps_min": -1, "player_downs": 0, "downs_near": 0, "foreign_near": 0, "closed": ""},
        "store": "ok", "posts_total": len(posts), "posts_offset": 0, "posts": posts,
        "outcome_seq": 0, "outcomes_dropped": 0, "outcomes": [], "losses": [], "timeline": [], "tombstones": [],
    }


@pytest.fixture
def produced(monkeypatch):
    """The real producer of the `opening` object (`opening_profiles.health_scalars`), with a fixed
    clock, fresh process memory and an atlas for both production terrains unless a case removes it."""
    profiles.reset_memory()
    monkeypatch.setattr(profiles, "_clock", lambda: 10_000.0)
    atlas = {"everon": object(), "arland": object()}
    monkeypatch.setattr(profiles, "_load_atlas", lambda terrain: atlas.get(terrain))

    def health(scenario=EVERON, *, rt="default", op="default", mode="maintain", mode_source="env", director=None,
               starter=None, atlas_present=True, age=5.0):
        if not atlas_present:
            atlas.clear()
        rt = core_runtime(scenario) if rt == "default" else rt
        op = core_opening(scenario) if op == "default" else op
        terrain, scenario_id = scenario
        result = profiles.evaluate(
            terrain=terrain, scenario=scenario_id, runtime=rt, opening=op,
            starter=starter if starter is not None else (STARTER_ACTIVE if scenario == ARLAND else None),
            side_ops={"state": "waiting_for_players", "rules": True, "routes": 4, "eligible_routes": 0,
                      "allowed_routes": 4, "revision": 3, "next_decision_in_s": 0, "last_start": None,
                      "model": "disabled"} if scenario == EVERON else None,
            director_live=director if director is not None else (True if scenario == ARLAND else None),
            keep_clear_zones=15 if scenario == RELAY_RUSH else 0, report_age_s=age, mode=mode, now=10_000.0)
        return profiles.health_scalars(result, op, rt, mode, mode_source=mode_source)

    yield health
    profiles.reset_memory()


# ── probe_game_summary harness (a local entry, health served by a fake local_get) ──

def summarize(health: dict | None, *, health_status: int = 200, game: dict | None = None,
              game_status: int = 200) -> dict:
    entry = game_registry.GameEntry("everon", "Everon", "local", True, "AI War - Everon", TERRAIN, 64)
    game_state = game if game is not None else {"state": {"player_count": 0}, "age_seconds": 5.0}

    async def local_get(path: str):
        if path == "/api/health":
            return health_status, health
        if path == "/api/game-state":
            return game_status, game_state
        return 404, None

    return asyncio.run(game_registry.probe_game_summary(entry, game_registry.RegistryManager(), local_get))


def peer_health(**objects) -> dict:
    """A peer's /api/health with the existing fields a fleet probe reads, plus the given objects."""
    return {"status": "ok", "llm_provider": "disabled", "model": None, "uptime_seconds": 12.0,
            "side_operations": {"state": "unavailable", "rules": True, "routes": 0, "eligible_routes": 0,
                                "model": "disabled"}, **objects}


# ── Older peers ──

def test_an_older_peer_without_the_objects_shows_a_dash():
    summary = summarize(peer_health())
    assert summary["reachability"] == "online"
    for key in SUMMARY_KEYS.values():
        assert key in summary and summary[key] is None
    # The side-operation object stays exactly as before.
    assert summary["side_operation_status"] == {"state": "unavailable", "rules": True, "model": "disabled",
                                                "routes": 0, "eligible_routes": 0}


@pytest.mark.parametrize("entry_kind", ["misconfigured", "unreachable", "auth_error"])
def test_every_summary_carries_the_three_keys_even_when_the_peer_cannot_be_read(entry_kind):
    if entry_kind == "misconfigured":
        entry = game_registry.GameEntry("broken", "Broken", "remote", False, "", TERRAIN, None,
                                        config_error="Missing target URL")
        summary = asyncio.run(game_registry.probe_game_summary(entry, game_registry.RegistryManager(), None))
    else:
        summary = summarize(peer_health(director=DIRECTOR_LIVE),
                            health_status=401 if entry_kind == "auth_error" else 503)
    for key in SUMMARY_KEYS.values():
        assert summary[key] is None


@pytest.mark.parametrize("game_status, game, telemetry", [
    (503, None, "unavailable"),                                             # game state unreadable
    (200, {"state": None}, "waiting"),                                      # restarted, no report yet
    (200, {"state": {"player_count": 0}, "age_seconds": 400.0}, "stale"),  # the game went quiet
])
def test_the_objects_come_from_health_whatever_the_game_report_says(game_status, game, telemetry):
    """The three objects describe the peer middleware, not the last game report: a restarted peer, a
    stale report or an unreadable game state still shows them (the readiness state says the rest)."""
    health = peer_health(director=DIRECTOR_NOT_LIVE, opening={"state": "stale", "mode": "maintain"},
                         starter=STARTER_OFF)
    summary = summarize(health, game=game if game is not None else {}, game_status=game_status)
    assert summary["reachability"] == "online"
    assert summary["telemetry_state"] == telemetry
    assert summary["director_status"] == DIRECTOR_NOT_LIVE
    assert summary["opening_status"]["state"] == "stale"
    assert summary["opening_status"]["mode"] == "maintain"
    assert summary["starter_status"] == STARTER_OFF


@pytest.mark.parametrize("value", [None, [], "auto", 1, True, ["mode", "auto"]])
def test_a_malformed_object_is_treated_as_absent(value):
    for name, sanitize in SANITIZERS.items():
        assert sanitize(value) is None
        assert summarize(peer_health(**{name: value}))[SUMMARY_KEYS[name]] is None


# ── The production snapshots (acceptance of item 5 on the fleet) ──

@pytest.mark.parametrize("scenario", [EVERON, RELAY_RUSH])
def test_everon_and_relay_rush_report_auto_with_no_live_director(produced, scenario):
    health = peer_health(director=DIRECTOR_NOT_LIVE, opening=produced(scenario), starter=STARTER_OFF)
    summary = summarize(health)
    assert summary["director_status"] == {"mode": "auto", "live": False, "connection": "none"}
    assert summary["opening_status"] == health["opening"]
    assert summary["opening_status"]["state"] == "ready"
    assert summary["starter_status"] == STARTER_OFF


def test_arland_reports_auto_with_a_live_director_and_its_starter(produced):
    health = peer_health(director=DIRECTOR_LIVE, opening=produced(ARLAND), starter=STARTER_ACTIVE)
    summary = summarize(health)
    assert summary["director_status"] == {"mode": "auto", "live": True, "connection": "live"}
    assert summary["opening_status"]["draw"] == "base_hqeast"
    assert summary["opening_status"]["state"] == "ready"
    assert summary["starter_status"] == STARTER_ACTIVE


def test_a_director_seen_earlier_and_now_quiet_reads_stale():
    status = _director_status({"mode": "assist", "live": False, "connection": "stale"})
    assert status == {"mode": "assist", "live": False, "connection": "stale"}


# ── The opening object passes through unchanged from its real producer ──

def test_opening_round_trips_the_ready_report_field_for_field(produced):
    health = produced()
    assert tuple(health) == profiles.OPENING_HEALTH_FIELDS == OPENING_FIELDS
    sanitized = _opening_status(health)
    assert tuple(sanitized) == OPENING_FIELDS
    assert sanitized == health == {
        "mode": "maintain", "mode_source": "env", "keeper": "maintain", "state": "ready", "phase": "empty",
        "posts_ready": 3, "posts_planned": 3, "posts_bleeding": 0, "plan_revision": 2, "draw": "base_hqnorth",
        "ledger_total": 8, "ledger_limit": 64, "core_build": "1.0.15", "atlas": "ok",
    }


def test_opening_round_trips_a_bleeding_degraded_report_with_a_dashboard_mode(produced):
    rows = [post("r01", "cand_1650_5723", planned=4, alive=4, staffed=3, blood_min=33, bleeding=1, bleed_s=40),
            post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527", state="degraded", staffed=1, incap=1)]
    health = produced(op=core_opening(posts=rows), mode="observe", mode_source="dashboard")
    sanitized = _opening_status(health)
    assert sanitized == health
    assert (sanitized["state"], sanitized["mode_source"], sanitized["posts_bleeding"]) == ("degraded", "dashboard", 2)
    assert sanitized["posts_ready"] < sanitized["posts_planned"]


def test_opening_round_trips_a_game_without_a_runtime_and_a_missing_atlas(produced):
    health = produced(rt=None, op=None, atlas_present=False)
    sanitized = _opening_status(health)
    assert sanitized == health
    assert sanitized["state"] in ("unsupported", "degraded")    # the profile's verdict, carried as it is
    assert {key: value for key, value in sanitized.items() if key != "state"} == {
        "mode": "maintain", "mode_source": "env", "keeper": None, "phase": None,
        "posts_ready": None, "posts_planned": None, "posts_bleeding": None, "plan_revision": None, "draw": "",
        "ledger_total": None, "ledger_limit": None, "core_build": None, "atlas": "missing",
    }


def test_opening_round_trips_unknown_codes_as_unknown(produced):
    rt = core_runtime(phase="dancing")
    op = core_opening(keeper="turbo")
    health = produced(rt=rt, op=op, mode="sometimes")
    assert (health["phase"], health["keeper"], health["mode"]) == ("unknown", "unknown", "unknown")
    assert _opening_status(health) == health


@pytest.mark.parametrize("mode", ["off", "observe", "maintain", "full"])
def test_opening_round_trips_every_mode_and_a_stale_report(produced, mode):
    health = produced(mode=mode, age=120.0)
    assert _opening_status(health) == health


# ── Field-by-field bounds ──

def test_director_fields_are_checked_one_by_one():
    assert _director_status({}) == {"mode": None, "live": None, "connection": None}
    assert _director_status({"mode": "AUTO", "live": 1, "connection": "lost"}) == {
        "mode": None, "live": None, "connection": "unknown"}
    assert _director_status({"mode": "turbo", "live": "true", "connection": "live\n"}) == {
        "mode": "unknown", "live": None, "connection": None}
    for mode in ("off", "observe", "assist", "auto"):
        assert _director_status({"mode": mode, "live": False, "connection": "none"})["mode"] == mode


def test_opening_fields_are_checked_one_by_one():
    hostile = {
        "mode": "Maintain", "mode_source": "operator", "keeper": "x" * 41, "state": "green", "phase": "",
        "posts_ready": True, "posts_planned": -1, "posts_bleeding": 4097, "plan_revision": 2_147_483_648,
        "draw": "ab", "ledger_total": "8", "ledger_limit": 64.0, "core_build": "1.0.15-beta", "atlas": None,
    }
    assert _opening_status(hostile) == {
        "mode": None, "mode_source": "unknown", "keeper": None, "state": "unknown", "phase": None,
        "posts_ready": None, "posts_planned": None, "posts_bleeding": None, "plan_revision": None,
        "draw": None, "ledger_total": None, "ledger_limit": None, "core_build": None, "atlas": None,
    }
    edge = {"mode": "full", "mode_source": "dashboard", "keeper": "halt", "state": "off", "phase": "unattended",
            "posts_ready": 0, "posts_planned": 4096, "posts_bleeding": 0, "plan_revision": 2_147_483_647,
            "draw": "", "ledger_total": 4096, "ledger_limit": 0, "core_build": "999.0.1", "atlas": "missing"}
    assert _opening_status(edge) == edge
    for state in ("ready", "preparing", "degraded", "unsupported", "stale", "off"):
        assert _opening_status({"state": state})["state"] == state
    for phase in ("starting", "empty", "cooldown", "staging", "unattended", "live", "ended"):
        assert _opening_status({"phase": phase})["phase"] == phase
    for keeper in ("none", "observe", "maintain", "full", "halt"):
        assert _opening_status({"keeper": keeper})["keeper"] == keeper


def test_starter_fields_are_checked_one_by_one():
    for state in ("off", "unsupported", "issued", "active", "refreshing", "done", "exhausted"):
        assert _starter_status({**STARTER_ACTIVE, "state": state})["state"] == state
    # A yield is reported as state "done" (DESIGN.md 7.1); "yielded" is not a contract state.
    assert _starter_status({"state": "yielded", "site": "Moss Hill", "age_s": -2, "ops_used": 4097}) == {
        "state": "unknown", "site": None, "age_s": None, "ops_used": None}
    assert _starter_status({"state": None, "site": "", "age_s": 1799.9, "ops_used": 3584}) == {
        "state": None, "site": "", "age_s": 1799, "ops_used": 3584}
    # -1 is the contract's "not yet" for seconds and is kept; 0 and the int32 ceiling are valid ages.
    assert _starter_status({"state": "off", "site": "", "age_s": -1, "ops_used": 0}) == {
        "state": "off", "site": "", "age_s": -1, "ops_used": 0}
    for age in (0, 2_147_483_647):
        assert _starter_status({"age_s": age})["age_s"] == age
    for age in (float("nan"), float("inf"), float("-inf"), True, "600", -1.5, 2_147_483_648, None):
        assert _starter_status({"age_s": age})["age_s"] is None


def test_a_huge_number_is_dropped_and_never_fails_the_probe():
    """A JSON integer far beyond the bounds (a broken or hostile peer) is None. It must not raise:
    one failing probe fails /api/dashboard/fleet for every game."""
    huge = json.loads("1" + "0" * 400)
    for value in (huge, -huge):
        assert _starter_status({"age_s": value, "ops_used": value}) == {
            "state": None, "site": None, "age_s": None, "ops_used": None}
        opening = _opening_status({field: value for field in OPENING_FIELDS})
        assert set(opening.values()) == {None}
        health = peer_health(director={"mode": "auto", "live": value}, opening={"plan_revision": value},
                             starter={"state": "active", "age_s": value})
        summary = summarize(health)
        assert summary["starter_status"]["age_s"] is None
        assert summary["opening_status"]["plan_revision"] is None
        assert summary["director_status"]["live"] is None
    assert _starter_status({"age_s": -1.0})["age_s"] == -1
    assert _starter_status({"age_s": 2_147_483_647.0})["age_s"] == 2_147_483_647
    assert _starter_status({"age_s": 1e300})["age_s"] is None


def test_the_known_code_sets_are_the_producers_sets():
    """The hub keeps its own copy of each code set (a remote peer may run another version), so a
    code added on one side and not the other must fail here, not show as "unknown" in production."""
    assert game_registry._OPENING_PHASES == opening_wire.PHASES
    assert game_registry._OPENING_KEEPERS == opening_wire.KEEPER_MODES
    assert game_registry._OPENING_STATES == frozenset(profiles.STATES)
    assert game_registry._OPENING_MODES == frozenset(profiles.MODES)
    assert game_registry._DIRECTOR_MODES == frozenset(typing.get_args(match_director.Mode))


def test_each_object_keeps_exactly_the_contract_fields_in_order():
    noisy = {"extra": 1, "players": [{"name": "someone"}], "session_id": SESSION, "x": 1200.5}
    assert tuple(_director_status({**DIRECTOR_LIVE, **noisy})) == DIRECTOR_FIELDS
    assert tuple(_opening_status(noisy)) == OPENING_FIELDS
    assert tuple(_starter_status({**STARTER_ACTIVE, **noisy})) == STARTER_FIELDS


# ── Privacy ──

def test_no_player_data_or_identifier_reaches_the_fleet_view(produced):
    marker = "PlayerName_7731"
    leak = {"player_names": [marker], "player_id": 7731, "positions": [[1200.5, 3400.25]], "session_id": SESSION,
            "operation_id": "9d2179b148a8442da72688defad1f0c9", "note": marker}
    health = peer_health(director={**DIRECTOR_LIVE, **leak}, opening={**produced(ARLAND), **leak},
                         starter={**STARTER_ACTIVE, **leak, "site": marker})
    summary = summarize(health)
    text = json.dumps({key: summary[key] for key in SUMMARY_KEYS.values()})
    for private in (marker, "7731", "1200.5", SESSION, "9d2179b148a8442da72688defad1f0c9", "player", "position"):
        assert private not in text
    assert summary["starter_status"]["site"] is None


# ── The summary is the sanitizer applied to the peer's object, for local and remote peers ──

@pytest.mark.parametrize("name", ["director", "opening", "starter"])
def test_the_summary_is_the_sanitized_health_object(produced, name):
    samples = {
        "director": [DIRECTOR_LIVE, DIRECTOR_NOT_LIVE, {"mode": "observe"}, {"live": "yes"}],
        "opening": [produced(), produced(ARLAND), {"state": "ready"}, {"posts_ready": "3"}],
        "starter": [STARTER_ACTIVE, STARTER_OFF, {"state": "done"}, {"ops_used": 1.5}],
    }[name]
    for sample in samples:
        summary = summarize(peer_health(**{name: copy.deepcopy(sample)}))
        assert summary[SUMMARY_KEYS[name]] == SANITIZERS[name](sample)


def test_a_remote_peer_is_sanitized_the_same_way(produced):
    health = peer_health(director={**DIRECTOR_NOT_LIVE, "extra": "dropped"}, opening=produced(RELAY_RUSH),
                         starter={**STARTER_OFF, "ops_used": "0"})
    expected = {"director_status": DIRECTOR_NOT_LIVE, "opening_status": health["opening"],
                "starter_status": {**STARTER_OFF, "ops_used": None}}

    async def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-API-Key"] == PEER_ADMIN
        if request.url.path == "/api/health":
            return httpx.Response(200, json=health)
        if request.url.path == "/api/game-state":
            return httpx.Response(200, json={"state": {"player_count": 0}, "age_seconds": 3.0})
        return httpx.Response(404, json={"detail": "Not found"})

    manager = game_registry.RegistryManager(lambda _: httpx.MockTransport(handle))
    entry = game_registry.GameEntry("relay-rush", "Relay Rush", "remote", False, "AI War - Relay Rush", TERRAIN,
                                    None, "http://127.0.0.1:18011", PEER_ADMIN)
    summary = asyncio.run(game_registry.probe_game_summary(entry, manager, None))
    assert summary["reachability"] == "online"
    assert {key: summary[key] for key in expected} == expected


def test_this_middlewares_own_health_passes_its_sanitizers_unchanged(runtime):  # noqa: F811 (fixture)
    """Whatever this middleware's /api/health emits for the three objects survives the fleet probe
    field for field (before the server registers them, the fleet shows the older-peer dash). Every
    contract field is present, and each value comes through as it was sent: a code this hub does not
    know, or a count out of bounds, would fail here. Only a fractional age is cut to whole seconds."""
    module = runtime()
    with TestClient(module.app) as client:
        health = client.get("/api/health", headers=ADMIN_HEADER).json()
        fleet = client.get("/api/dashboard/fleet", headers=ADMIN_HEADER).json()
    summary = fleet["games"][0]
    fields = {"director": DIRECTOR_FIELDS, "opening": OPENING_FIELDS, "starter": STARTER_FIELDS}
    for name, sanitize in SANITIZERS.items():
        raw = health.get(name)
        assert summary[SUMMARY_KEYS[name]] == sanitize(raw)
        if not isinstance(raw, dict):
            continue
        sanitized = sanitize(raw)
        for field in fields[name]:
            assert field in raw, (name, field)
            value = raw[field]
            expected = int(value) if field == "age_s" and isinstance(value, float) else value
            assert sanitized[field] == expected, (name, field, value)


def test_the_fleet_route_serves_the_sanitized_objects(runtime, produced, monkeypatch):  # noqa: F811 (fixture)
    """Through the real /api/dashboard/fleet route and its local probe: whatever this middleware's
    health carries for the three objects reaches the fleet sanitized. (Before the server registers
    the objects, the case above can only see the older-peer dash.)"""
    module = runtime()
    leak = {"players": [{"name": "PlayerName_7731", "x": 1200.5}], "session_id": SESSION}
    opening = produced(ARLAND)
    objects = {"director": {**DIRECTOR_LIVE, **leak}, "opening": {**opening, **leak},
               "starter": {**STARTER_ACTIVE, "age_s": 600.7, **leak}}
    original = module.health

    async def health():
        return {**(await original()), **copy.deepcopy(objects)}

    monkeypatch.setattr(module, "health", health)
    with TestClient(module.app) as client:
        response = client.get("/api/dashboard/fleet", headers=ADMIN_HEADER)
    assert response.status_code == 200
    summary = response.json()["games"][0]
    assert summary["director_status"] == DIRECTOR_LIVE
    assert summary["opening_status"] == opening
    assert summary["starter_status"] == STARTER_ACTIVE      # 600.7 s shown as 600
    text = json.dumps({key: summary[key] for key in SUMMARY_KEYS.values()})
    for private in ("PlayerName_7731", SESSION, "1200.5", "players"):
        assert private not in text
