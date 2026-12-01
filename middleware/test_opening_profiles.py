"""Scenario profiles and the readiness check (opening_profiles.py).

Canned reports of the three production scenarios are built from the opening wire contract's own
examples (docs/OPENING_PROTOCOL.md; section numbers are the contract's) and evaluated against each
scenario's profile. Model disabled, no network, no clock: every test passes ``now`` or replaces the
module clock.
"""

import ast
import copy
import inspect
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import opening_profiles as profiles
import opening_wire as wire

SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"
OTHER_SESSION = "core_11111111-2222-4333-8444-555555555555"
PLAN_ID = "7a6b5c4d3e2f4a1b9c8d7e6f5a4b3c2d"
NEXT_PLAN_ID = "0123456789abcdef0123456789abcdef"
CODE = re.compile(r"^[a-z0-9_]{0,40}$")
T0 = 10_000.0

EVERON = ("everon", "ai_war_everon")
RELAY_RUSH = ("everon", "relay_rush")
ARLAND = ("arland", "conflict")

EVERON_CHECKS = ("runtime", "atlas", "draw", "world", "census", "policy", "plan", "posts", "bleeding",
                 "attrition", "refill", "band", "starter", "supply_route", "ledger")
RELAY_RUSH_CHECKS = ("runtime", "atlas", "draw", "world", "census", "policy", "plan", "posts", "bleeding",
                     "attrition", "refill", "ledger", "keep_clear")
ARLAND_CHECKS = ("runtime", "atlas", "draw", "world", "census", "policy", "plan", "posts", "bleeding",
                 "attrition", "refill", "band", "starter", "ledger", "director")

RESULTS: list = []      # every result evaluated in this module, for the code-pattern sweep


# ── Canned reports (contract 2.2 and 3, adapted per scenario) ──

def runtime(scenario=EVERON, **changes) -> dict:
    terrain, scenario_id = scenario
    data = {
        "version": 1, "session_id": SESSION, "build": "1.0.15", "terrain_id": terrain,
        "scenario_id": scenario_id, "host": "component", "stage": "full", "armed": True,
        "capabilities": ["facts", "ledger", "census", "plan", "restore", "topup", "scale", "outcomes", "store",
                         "hazard_query", "heal"],
        "shed": 0,
        "presence": {"phase": "empty", "connected": 0, "deployed": 0, "us": 0, "ussr": 0, "fia": 0,
                     "phase_s": 5400, "empty_s": 5400, "idle_s": 0, "near_hostile": 0},
        "facts": {"ready": True, "draw_unknown": False, "restored": False, "history_incomplete": False,
                  "player_faction": "us", "post_faction": "ussr",
                  "hq_us": "base_hqnorth", "hq_ussr": "base_hqsouth",
                  "native": "off", "native_points": 37, "tod_h": 9.5, "night": False, "weather": "clear"},
        "bases": [{"site_id": "base_hqnorth", "owner": "us", "spawn": True},
                  {"site_id": "base_hqsouth", "owner": "ussr", "spawn": False},
                  {"site_id": "base_longhill", "owner": "fia", "spawn": False}],
        "ledger": {"mode": "guard", "limit": 64, "limit_source": "engine", "active": 8, "evictions": 0,
                   "dormancy": True, "fps": 30, "census_age_s": 4,
                   "total": 8, "native": 0, "scenario": 0, "post": 8, "command": 0, "crew": 0, "placement": 0,
                   "side_op": 0, "dormant": 0, "reserved": 0, "vehicles": 0,
                   "line_post": 44, "line_other": 57, "reserve_native": 0, "reserve_scenario": 0,
                   "denied_post": 0, "would_deny_command": 0, "would_deny_crew": 0, "would_deny_placement": 0},
    }
    if scenario == RELAY_RUSH:
        data["host"] = "relay"
        data["capabilities"] = [cap for cap in data["capabilities"] if cap not in ("topup", "scale")]
        data["ledger"].update(line_post=8, line_other=33, reserve_scenario=24)
    if scenario == ARLAND:
        data["host"] = "hook"
        data["facts"].update(post_faction="fia", hq_us="base_hqeast", hq_ussr="base_hqwest", native="on")
        data["ledger"].update(line_post=16, reserve_native=16)
    for path, value in changes.items():
        _set(data, path, value)
    return data


def post(row="r01", site="cand_1650_5723", tier=0, planned=2, **changes) -> dict:
    data = {"row": row, "site_id": site, "alt": 0, "tier": tier, "role": "roadblock", "force": "sentry_team",
            "state": "ready", "reason": "", "alive": planned, "staffed": planned, "planned": planned,
            "hp_min": 100, "hp_avg": 100, "hp_30s": 100, "blood_min": 100, "bleeding": 0, "incap": 0, "bleed_s": 0,
            "seed_s": 96, "unseen_losses": 0, "attrition": "none", "restores": 0, "budget_left": 3,
            "next_restore_s": -1, "topups": 0, "latch": "", "contact_s": -1, "clear_s": -1, "kills_player": 0,
            "losses_other": 0, "downs_near": 0, "spawn_off_m": 0, "heals": 0, "treated": 0, "prop_m": -1,
            "wp": "full"}
    data.update(changes)
    return data


def opening(scenario=EVERON, posts=None, **changes) -> dict:
    if posts is None:
        posts = {
            EVERON: [post("r01", "cand_1650_5723"), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")],
            RELAY_RUSH: [post("r01", "cand_2362_6156"), post("r02", "cand_2216_5560")],
            ARLAND: [post("r01", "cand_1500_1400"), post("r02", "cand_1700_1600"),
                     post("r03", "cand_1800_1200")],
        }[scenario]
    max_tier = {EVERON: 2, RELAY_RUSH: 0, ARLAND: 1}[scenario]
    us_hq = "base_hqeast" if scenario == ARLAND else "base_hqnorth"
    data = {
        "version": 1, "session_id": SESSION, "revision": 2,
        "ack": {"operation_id": "9d2179b148a8442da72688defad1f0c9", "revision": 2, "status": "applied", "reason": ""},
        "policy": {"policy_id": "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e", "keeper": "maintain", "ledger": "guard",
                   "max_tier": max_tier, "empty_s": 150, "redress_s": 900, "tombstone_s": 3600, "tombstone_m": 300,
                   "muster_s": 0, "scale_s": 0, "treat": 1, "hazard_query": 1, "clear_wire": 0,
                   "zones": 15 if scenario == RELAY_RUSH else 4},
        "census": {"digest": 1830291776, "enumerated": 96, "verdicts": 61, "usable": 52, "pending": 0,
                   "complete": True},
        "plan": {"plan_id": PLAN_ID, "source": "wire", "us_hq": us_hq,
                 "objective_site": "" if scenario == RELAY_RUSH else "base_longhill",
                 "rows": len(posts), "tier_live": 0, "posts_live": sum(1 for item in posts if item["tier"] == 0),
                 "posts_ready": sum(1 for item in posts if item["tier"] == 0 and item["state"] == "ready")},
        "episode": {"seq": 1, "state": "idle", "first_deploy_s": -1, "left_start_s": -1, "band_muster": -1,
                    "band_peak": 0, "peak_deployed": 0, "window_s": 0, "deployed_s": 0, "populated_s": 0,
                    "fps_min": -1, "player_downs": 0, "downs_near": 0, "foreign_near": 0, "closed": ""},
        "store": "ok", "posts_total": len(posts), "posts_offset": 0, "posts": posts,
        "outcome_seq": 0, "outcomes_dropped": 0, "outcomes": [], "losses": [], "timeline": [], "tombstones": [],
    }
    for path, value in changes.items():
        _set(data, path, value)
    return data


def side_ops(**changes) -> dict:
    data = {"state": "waiting_for_players", "rules": True, "routes": 4, "eligible_routes": 0, "allowed_routes": 4,
            "revision": 3, "next_decision_in_s": 0, "last_start": None, "model": "disabled"}
    data.update(changes)
    return data


def starter(**changes) -> dict:
    data = {"state": "active", "site": "cand_1500_1400", "age_s": 600, "ops_used": 4}
    data.update(changes)
    return data


def _set(data: dict, path: str, value) -> None:
    keys = path.split("__")
    target = data
    for key in keys[:-1]:
        target = target[key]
    target[keys[-1]] = value


def run(scenario=EVERON, *, rt="default", op="default", st="default", so="default", director="default",
        keep_clear="default", age=5.0, mode="maintain", now=T0, policy=None,
        expected_revision=None) -> profiles.ProfileResult:
    """Evaluate a canned report. "default" gives the ready report of the scenario. The optional
    inputs are passed only when given, so every other case runs the frozen call shape."""
    terrain, scenario_id = scenario
    extra = {name: value for name, value in (("policy", policy), ("expected_revision", expected_revision))
             if value is not None}
    result = profiles.evaluate(
        terrain=terrain, scenario=scenario_id,
        runtime=runtime(scenario) if rt == "default" else rt,
        opening=opening(scenario) if op == "default" else op,
        starter=(starter() if scenario == ARLAND else None) if st == "default" else st,
        side_ops=(side_ops() if scenario == EVERON else None) if so == "default" else so,
        director_live=(True if scenario == ARLAND else None) if director == "default" else director,
        keep_clear_zones=(15 if scenario == RELAY_RUSH else 0) if keep_clear == "default" else keep_clear,
        report_age_s=age, mode=mode, now=now, **extra)
    RESULTS.append(result)
    return result


def check(result, check_id):
    item = result.check(check_id)
    assert item is not None, f"{check_id} missing from {[c.id for c in result.checks]}"
    return item.state, item.reason


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """A fresh process memory, a fixed clock and an atlas for both production terrains."""
    profiles.reset_memory()
    monkeypatch.setattr(profiles, "_clock", lambda: T0)
    monkeypatch.setattr(profiles, "_load_atlas", lambda terrain: object() if terrain in ("everon", "arland") else None)
    yield
    profiles.reset_memory()


# ── Profiles ──

def test_profile_for_names_the_three_production_scenarios_only():
    assert profiles.profile_for("everon", "ai_war_everon") == "everon"
    assert profiles.profile_for("everon", "relay_rush") == "relay_rush"
    assert profiles.profile_for("arland", "conflict") == "arland"
    for terrain, scenario in (("arland", "ai_war_everon"), ("everon", "conflict"), ("arland", "relay_rush"),
                              (None, "conflict"), ("arland", None), (None, None), ("", ""), (1, "conflict"),
                              ("Everon", "ai_war_everon")):
        assert profiles.profile_for(terrain, scenario) is None


@pytest.mark.parametrize(("scenario", "expected"), [
    (EVERON, EVERON_CHECKS), (RELAY_RUSH, RELAY_RUSH_CHECKS), (ARLAND, ARLAND_CHECKS)])
def test_each_profile_lists_exactly_the_checks_of_its_column(scenario, expected):
    result = run(scenario)
    assert tuple(item.id for item in result.checks) == expected
    assert set(expected) <= set(profiles.CHECK_IDS)
    assert profiles.PROFILES[scenario].checks == expected


# ── Canned reports of all three scenarios ──

@pytest.mark.parametrize("scenario", [EVERON, RELAY_RUSH, ARLAND])
def test_a_complete_report_is_ready_with_reported_evidence(scenario):
    result = run(scenario)
    assert result.state == "ready", result.as_dict()
    assert all(item.state == "ok" for item in result.checks)
    assert {item.grade for item in result.checks} == {"reported"}
    assert (result.terrain, result.scenario) == scenario


@pytest.mark.parametrize("scenario", [EVERON, RELAY_RUSH, ARLAND])
def test_a_report_still_seeding_is_preparing(scenario):
    rows = [post("r01", state="seeding", alive=1, staffed=1), post("r02", "cand_2216_5560")]
    result = run(scenario, op=opening(scenario, posts=rows))
    assert result.state == "preparing"
    assert check(result, "posts") == ("pending", "seeding")


@pytest.mark.parametrize("scenario", [EVERON, RELAY_RUSH, ARLAND])
def test_a_report_with_a_lost_post_is_degraded(scenario):
    rows = [post("r01", state="lost", alive=0, staffed=0, unseen_losses=2, attrition="bleed_out"),
            post("r02", "cand_2216_5560")]
    result = run(scenario, op=opening(scenario, posts=rows))
    assert result.state == "degraded"
    assert check(result, "posts") == ("degraded", "lost")
    assert check(result, "attrition") == ("degraded", "bleed_out")


# ── Staffed means fit members equal planned ──

def test_a_post_at_one_of_four_is_degraded_never_ready():
    rows = [post("r01", planned=4, state="degraded", alive=1, staffed=1)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("degraded", "understaffed")
    assert result.state == "degraded"


def test_a_post_reported_ready_at_one_of_four_is_still_degraded():
    rows = [post("r01", planned=4, state="ready", alive=1, staffed=1)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("degraded", "understaffed")
    assert result.state == "degraded"


def test_four_of_four_alive_with_one_member_at_blood_33_is_degraded():
    rows = [post("r01", planned=4, state="degraded", alive=4, staffed=3, blood_min=33, hp_min=94)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("degraded", "low_blood")
    assert result.state == "degraded"


def test_four_of_four_staffed_with_blood_33_is_degraded_whatever_the_row_says():
    rows = [post("r01", planned=4, state="ready", alive=4, staffed=4, blood_min=33, hp_min=94)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("degraded", "low_blood")
    assert result.state == "degraded"
    assert profiles.health_scalars(result, opening(posts=rows), runtime(), "maintain")["posts_ready"] == 0


def test_alive_equals_planned_with_a_member_bleeding_is_degraded():
    rows = [post("r01", planned=4, state="ready", alive=4, staffed=4, bleeding=1, bleed_s=12, blood_min=96)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("degraded", "bleeding")
    assert check(result, "bleeding") == ("degraded", "bleeding")
    assert result.state == "degraded"


def test_alive_equals_planned_with_a_member_incapacitated_is_degraded():
    rows = [post("r01", planned=4, state="ready", alive=4, staffed=4, incap=1, blood_min=85, hp_min=29)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("degraded", "incapacitated")
    assert check(result, "bleeding") == ("degraded", "incapacitated")
    assert result.state == "degraded"


def test_a_member_below_half_health_is_not_fit():
    rows = [post("r01", planned=2, state="ready", alive=2, staffed=2, hp_min=37, blood_min=85)]
    assert check(run(op=opening(posts=rows)), "posts") == ("degraded", "low_health")


def test_a_row_short_of_living_members_is_short_whatever_staffed_says():
    rows = [post("r01", planned=4, state="ready", alive=3, staffed=4)]
    assert check(run(op=opening(posts=rows)), "posts") == ("degraded", "understaffed")
    assert profiles.health_scalars(run(op=opening(posts=rows)), opening(posts=rows), runtime(),
                                   "maintain")["posts_ready"] == 0


def test_rows_of_tiers_not_yet_live_are_not_required():
    rows = [post("r01"), post("r02", "cand_2362_6156"), post("r04", "cand_2858_6274", tier=1, state="planned",
                                                         alive=0, staffed=0)]
    result = run(op=opening(posts=rows))
    assert check(result, "posts") == ("ok", "")
    rows[2]["state"] = "planned"
    result = run(op=opening(posts=rows, plan__tier_live=1, plan__posts_live=3))
    assert check(result, "posts") == ("pending", "planned")


def overflow(live=14, page=12, core_ready=None, rows=None, **changes) -> dict:
    """A report whose live rows do not fit one page (post_rows; 6 and 3 at shed steps 2 and 6,
    contract 7.2). The Core keeper packs live rows first and rotates only the non-live rest, so
    live rows beyond the page are reported only through plan.posts_live and plan.posts_ready."""
    rows = rows if rows is not None else [post(f"r{i:02d}", f"cand_1000_{i:04d}") for i in range(1, page + 1)]
    return opening(posts=rows, posts_total=live, plan__rows=live, plan__posts_live=live,
                   plan__posts_ready=live if core_ready is None else core_ready, **changes)


def test_live_rows_off_the_page_are_judged_from_cores_ready_count():
    op = overflow()
    result = run(op=op)
    assert check(result, "posts") == ("ok", "")
    assert result.state == "ready"
    health = profiles.health_scalars(result, op, runtime(), "maintain")
    assert (health["posts_ready"], health["posts_planned"]) == (14, 14)


def test_live_rows_off_the_page_that_core_does_not_call_ready_keep_the_check_pending():
    op = overflow(core_ready=13)
    result = run(op=op)
    assert check(result, "posts") == ("pending", "rows_not_reported")
    assert result.state == "preparing"
    assert profiles.health_scalars(result, op, runtime(), "maintain")["posts_ready"] == 13


def test_a_shed_page_of_three_live_rows_is_still_ready_when_core_counts_the_rest_ready():
    op = overflow(live=7, page=3)
    result = run(rt=runtime(shed=6), op=op)
    assert check(result, "posts") == ("ok", "")
    assert result.state == "ready"


def test_visible_rows_core_calls_ready_are_taken_off_cores_count_first():
    rows = [post(f"r{i:02d}", f"cand_1000_{i:04d}") for i in range(1, 11)]
    rows += [post("r11", "cand_1000_0011", state="seeding", alive=1, staffed=1),
             post("r12", "cand_1000_0012", state="seeding", alive=0, staffed=0)]
    # 10 visible rows ready, 2 seeding; Core counts 12 ready, so both rows off the page are ready
    op = overflow(rows=rows, core_ready=12)
    result = run(op=op)
    assert check(result, "posts") == ("pending", "seeding")
    assert profiles.health_scalars(result, op, runtime(), "maintain")["posts_ready"] == 12
    # Core counts 11: one row off the page is not ready, and the check cannot say which
    op = overflow(rows=rows, core_ready=11)
    assert check(run(op=op), "posts") == ("pending", "rows_not_reported")
    assert profiles.health_scalars(run(op=op), op, runtime(), "maintain")["posts_ready"] == 11


def test_a_degraded_row_wins_over_a_paging_gap():
    rows = [post("r01", state="degraded", staffed=1)] + [post(f"r{i:02d}", f"cand_1000_{i:04d}") for i in range(2, 13)]
    result = run(op=opening(posts=rows, posts_total=14, plan__posts_live=14))
    assert check(result, "posts") == ("degraded", "understaffed")


@pytest.mark.parametrize("state", ["engaged", "cleared", "lost_seen"])
def test_rows_players_touched_are_not_faults(state):
    rows = [post("r01", state=state, alive=0, staffed=0, latch="KC", bleeding=1),
            post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    op = opening(posts=rows, episode__state="open", episode__first_deploy_s=600)
    rt = runtime(presence__phase="live", presence__connected=1, presence__deployed=1, presence__us=1)
    result = run(rt=rt, op=op)
    assert check(result, "posts") == ("ok", "")
    assert check(result, "bleeding") == ("ok", "")
    assert result.state == "ready"
    health = profiles.health_scalars(result, op, rt, "maintain")
    assert (health["posts_ready"], health["posts_planned"], health["posts_bleeding"]) == (2, 3, 0)


def test_withdrawn_rows_of_an_earlier_plan_are_ignored():
    rows = [post("r01"), post("r02", "cand_2362_6156"), post("r09", "cand_9999_9999", state="withdrawn",
                                                         alive=1, staffed=1, bleeding=1)]
    result = run(op=opening(posts=rows, plan__posts_live=2))
    assert check(result, "posts") == ("ok", "")
    assert check(result, "bleeding") == ("ok", "")


def test_legacy_rows_are_observed_authored_squads_not_plan_rows():
    """Core reports legacy squads (seeded once by the legacy path, observed only) beside the plan
    rows but leaves them out of plan.posts_live and posts_ready, and they rotate through the pages
    with the other non-live rows. Judging them would make the state flap with the page and stay
    degraded for the world, since legacy is terminal; they are left out of every check."""
    plan_rows = [post("r01"), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    legacy = post("a1", "post_sawmill", state="legacy", planned=4, alive=3, staffed=1, bleeding=1, incap=1,
                  blood_min=33, attrition="bleed_out", treated=2, reason="treat_cap")
    with_legacy = opening(posts=plan_rows + [legacy], posts_total=4, plan__posts_live=3, plan__posts_ready=3)
    without = opening(posts=plan_rows, posts_total=4, plan__posts_live=3, plan__posts_ready=3, posts_offset=1)
    for op in (with_legacy, without, with_legacy):
        result = run(op=op)
        for check_id in ("posts", "bleeding", "attrition", "refill"):
            assert check(result, check_id) == ("ok", ""), check_id
        assert result.state == "ready"
        health = profiles.health_scalars(result, op, runtime(), "maintain")
        assert (health["posts_ready"], health["posts_planned"], health["posts_bleeding"]) == (3, 3, 0)
    assert "a1" not in profiles._MEMORY.rows


@pytest.mark.parametrize(("state", "expected"), [
    ("planned", ("pending", "planned")), ("validating", ("pending", "validating")),
    ("settling", ("pending", "settling")), ("restoring", ("pending", "restoring")),
    ("parked", ("pending", "parked")), ("blocked", ("pending", "players_near")),
    ("rejected", ("degraded", "rejected")), ("retired", ("degraded", "retired")),
    ("removed", ("degraded", "removed")),
    ("some_future_state", ("pending", "players_near")),   # unknown state: treated as blocked (9.1)
])
def test_row_states_map_to_check_states(state, expected):
    rows = [post("r01", state=state, reason="players_near" if state in ("blocked", "some_future_state") else "")]
    assert check(run(op=opening(posts=rows)), "posts") == expected


def test_an_empty_plan_is_degraded_and_no_plan_is_pending():
    assert check(run(op=opening(posts=[], plan__rows=0, plan__posts_live=0)), "posts") == ("degraded", "no_posts")
    no_plan = opening(posts=[], plan__plan_id="", plan__source="none", plan__rows=0, plan__posts_live=0,
                      plan__us_hq="", plan__objective_site="")
    result = run(op=no_plan)
    assert check(result, "posts") == ("pending", "no_plan")
    assert check(result, "plan") == ("pending", "no_plan")
    assert check(result, "starter") == ("pending", "no_plan")
    assert result.state == "preparing"


# ── Named failures of the readiness table ──

def test_atlas_missing_fails_and_is_reported_in_health(monkeypatch):
    monkeypatch.setattr(profiles, "_load_atlas", lambda terrain: None)
    result = run()
    assert check(result, "atlas") == ("failed", "atlas_missing")
    assert result.state == "degraded"
    assert profiles.health_scalars(result, opening(), runtime(), "maintain")["atlas"] == "missing"


def test_the_default_atlas_loader_reports_a_missing_module_as_missing(monkeypatch):
    monkeypatch.undo()
    profiles.reset_memory()
    monkeypatch.setitem(sys.modules, "terrain_atlas", None)          # import raises ImportError
    assert profiles._load_atlas("everon") is None


def test_the_default_atlas_loader_never_raises(monkeypatch):
    class Broken:
        @staticmethod
        def load_atlas(terrain):
            raise ValueError("corrupt atlas")

    monkeypatch.undo()
    monkeypatch.setitem(sys.modules, "terrain_atlas", Broken)
    assert profiles._load_atlas("arland") is None

    class Loaded:
        @staticmethod
        def load_atlas(terrain):
            return {"terrain": terrain} if terrain == "arland" else None

    monkeypatch.setitem(sys.modules, "terrain_atlas", Loaded)
    assert profiles._load_atlas("arland") == {"terrain": "arland"}
    assert profiles._load_atlas("everon") is None


def test_draw_unknown_fails_after_the_facts_timeout():
    rt = runtime(facts__ready=False, facts__draw_unknown=True, facts__hq_us="", facts__hq_ussr="",
                 presence__phase="starting")
    result = run(rt=rt)
    assert check(result, "draw") == ("failed", "draw_unknown")
    assert result.state == "degraded"


def test_facts_not_ready_yet_is_pending():
    rt = runtime(facts__ready=False, facts__hq_us="", facts__hq_ussr="", presence__phase="starting")
    result = run(rt=rt, op=opening(posts=[], plan__plan_id="", plan__source="none", plan__rows=0,
                                   plan__posts_live=0, plan__us_hq="", plan__objective_site=""))
    assert check(result, "draw") == ("pending", "facts_not_ready")
    assert result.state == "preparing"


@pytest.mark.parametrize("scenario", [EVERON, ARLAND])
def test_a_world_restored_from_a_save_fails_restored_world(scenario):
    result = run(scenario, rt=runtime(scenario, facts__restored=True))
    assert check(result, "world") == ("failed", "restored_world")
    assert result.state == "degraded"


def test_relay_rush_without_keep_clear_data_fails():
    result = run(RELAY_RUSH, keep_clear=0)
    assert check(result, "keep_clear") == ("failed", "keep_clear_data_missing")
    assert result.state == "degraded"
    for bad in (None, "15", True, -3):
        assert check(run(RELAY_RUSH, keep_clear=bad), "keep_clear") == ("failed", "keep_clear_data_missing")


def test_relay_rush_keep_clear_data_missing_under_core_1_0_14_is_shown_without_degrading():
    result = run(RELAY_RUSH, rt=None, op=None, keep_clear=0)
    assert check(result, "keep_clear") == ("unsupported", "keep_clear_data_missing")
    assert result.state == "unsupported"
    assert check(run(RELAY_RUSH, rt=None, op=None), "keep_clear") == ("ok", "")


def test_relay_rush_keep_clear_circles_not_yet_held_by_the_game_are_pending():
    result = run(RELAY_RUSH, op=opening(RELAY_RUSH, policy__zones=3))
    assert check(result, "keep_clear") == ("pending", "zones_not_applied")
    # more circles than one policy can carry: the game holds at most 64
    assert check(run(RELAY_RUSH, keep_clear=80, op=opening(RELAY_RUSH, policy__zones=64)), "keep_clear") == ("ok", "")


def test_relay_rush_advertising_a_connected_placement_capability_fails():
    rt = runtime(RELAY_RUSH, capabilities=["facts", "ledger", "census", "plan", "outcomes", "topup"])
    assert check(run(RELAY_RUSH, rt=rt), "keep_clear") == ("failed", "connected_placement_advertised")


def test_relay_rush_a_connect_time_top_up_is_keeper_action_while_connected():
    """topups counts connect-time top-ups (a treatment or a rebuild), made only on a transition
    into staging, so with someone connected (6.3). Neither is allowed on Relay Rush."""
    rows = [post("r01", "cand_2362_6156", topups=1), post("r02", "cand_2216_5560")]
    result = run(RELAY_RUSH, op=opening(RELAY_RUSH, posts=rows))
    assert check(result, "keep_clear") == ("failed", "topup_while_connected")
    assert result.state == "degraded"
    # a withdrawn row of an earlier plan is not judged
    rows = [post("r01", "cand_2362_6156"), post("r02", "cand_2216_5560"),
            post("r03", "cand_2000_5000", state="withdrawn", topups=2)]
    assert check(run(RELAY_RUSH, op=opening(RELAY_RUSH, posts=rows, plan__posts_live=2)), "keep_clear") == ("ok", "")
    # Everon and Arland top up by design and have no keep-clear check
    rows = [post("r01", topups=1), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    result = run(op=opening(posts=rows))
    assert result.check("keep_clear") is None and result.state == "ready"


@pytest.mark.parametrize(("scenario", "max_tier", "band_peak", "expected"), [
    (ARLAND, 1, 3, ("degraded", "underserved_band")),
    (ARLAND, 1, 2, ("ok", "")),
    (EVERON, 2, 3, ("ok", "")),
    (EVERON, 0, 2, ("degraded", "underserved_band")),
    (EVERON, 2, -1, ("ok", "")),
])
def test_underserved_band(scenario, max_tier, band_peak, expected):
    op = opening(scenario, policy__max_tier=max_tier, episode__band_peak=band_peak)
    result = run(scenario, op=op)
    assert check(result, "band") == expected
    assert result.state == ("degraded" if expected[0] == "degraded" else "ready")


def test_relay_rush_has_no_band_check():
    assert run(RELAY_RUSH, op=opening(RELAY_RUSH, episode__band_peak=3)).check("band") is None


# ── Core 1.0.14, negotiation and freshness ──

@pytest.mark.parametrize("scenario", [EVERON, RELAY_RUSH, ARLAND])
def test_core_1_0_14_is_unsupported_with_inferred_partial_checks(scenario):
    st = starter(state="unsupported") if scenario == ARLAND else None
    result = run(scenario, rt=None, op=None, st=st)
    assert result.state == "unsupported"
    assert {item.grade for item in result.checks} == {"inferred"}
    assert check(result, "runtime") == ("unsupported", "core_runtime_missing")
    for check_id in ("draw", "world", "census", "policy", "plan", "posts", "ledger"):
        assert check(result, check_id) == ("unsupported", "core_runtime_missing")
    assert check(result, "atlas") == ("ok", "")


def test_core_1_0_14_is_never_ready_and_degraded_when_an_inferred_check_fails():
    result = run(EVERON, rt=None, op=None, so=side_ops(state="unavailable", routes=0))
    assert check(result, "supply_route") == ("failed", "no_supply_routes")
    assert result.state == "degraded"
    result = run(ARLAND, rt=None, op=None, st=starter(state="active", age_s=120))   # legacy arm-on-deploy
    assert check(result, "starter") == ("ok", "")
    assert result.state == "unsupported"


def test_a_game_that_negotiated_earlier_reads_no_core_runtime_reported():
    assert profiles.last_runtime_seen() is None
    run()
    result = run(rt=None, op=None)
    assert check(result, "runtime") == ("unsupported", "no_core_runtime_reported")
    assert check(result, "posts") == ("unsupported", "no_core_runtime_reported")
    assert result.state == "unsupported"
    # the pane shows the last known build and session (DESIGN.md 7.2)
    assert profiles.last_runtime_seen() == {"build": "1.0.15", "session_id": SESSION}
    profiles.reset_memory()
    assert profiles.last_runtime_seen() is None
    assert check(run(rt=None, op=None), "runtime") == ("unsupported", "core_runtime_missing")


def test_a_hello_stage_runtime_is_preparing_until_negotiated():
    hello = {key: value for key, value in runtime().items()
             if key in ("version", "session_id", "build", "terrain_id", "scenario_id", "host", "armed",
                        "capabilities")}
    hello.update(stage="hello", armed=False)
    result = run(rt=hello, op=None)
    assert check(result, "runtime") == ("pending", "not_negotiated")
    assert check(result, "posts") == ("pending", "not_negotiated")
    assert check(result, "atlas") == ("ok", "")
    assert result.state == "preparing"


def test_a_full_runtime_with_the_opening_shed_is_pending():
    result = run(rt=runtime(shed=7), op=None)
    assert check(result, "runtime") == ("ok", "")
    assert check(result, "posts") == ("pending", "opening_shed")
    assert check(result, "ledger") == ("ok", "")
    assert result.state == "preparing"
    assert check(run(op=None), "census") == ("pending", "opening_not_reported")


def test_an_opening_of_another_session_is_not_read():
    result = run(op=opening(session_id=OTHER_SESSION))
    assert check(result, "posts") == ("pending", "opening_session_mismatch")
    assert result.state == "preparing"


@pytest.mark.parametrize("age", [75.5, 900, float("inf"), float("nan"), None, "5", True])
def test_no_report_within_75_seconds_is_stale(age):
    result = run(age=age)
    assert result.state == "stale"
    assert check(result, "runtime") == ("failed", "report_stale")


def test_a_report_75_seconds_old_is_fresh():
    assert run(age=75).state == "ready"
    assert run(age=0).state == "ready"


def test_overall_state_precedence():
    # off beats everything, then no profile, then stale
    assert run(mode="off", age=900).state == "off"
    assert run(mode="off", rt=None, op=None).state == "off"
    result = profiles.evaluate(terrain="everon", scenario="conflict", runtime=None, opening=None, starter=None,
                               side_ops=None, director_live=None, keep_clear_zones=0, report_age_s=900,
                               mode="maintain", now=T0)
    assert result.state == "unsupported"
    assert [item.id for item in result.checks] == ["profile", "runtime", "atlas"]
    assert result.check("profile").reason == "no_profile"
    assert run(rt=None, op=None, age=900).state == "stale"
    # with a runtime: degraded beats preparing, which beats unsupported, which beats ready
    rows = [post("r01", state="degraded", staffed=1), post("r02", "cand_2362_6156", state="seeding")]
    assert run(op=opening(posts=rows), so=None).state == "degraded"
    rows = [post("r01", state="seeding"), post("r02", "cand_2362_6156")]
    assert run(op=opening(posts=rows), so=None).state == "preparing"
    assert run(so=None).state == "unsupported"
    assert run().state == "ready"


def test_the_overall_state_is_one_of_the_six():
    for result in _matrix() + RESULTS:
        assert result.state in profiles.STATES


# ── Policy, plan and ack ──

def test_the_echo_must_match_the_middleware_mode():
    assert check(run(mode="full"), "policy") == ("pending", "policy_mismatch")
    assert run(mode="full").state == "preparing"
    assert check(run(op=opening(policy__keeper="none", policy__policy_id="")), "policy") == ("pending", "no_policy")
    assert check(run(op=opening(policy__keeper="halt")), "policy") == ("failed", "halted")
    assert check(run(op=opening(policy__keeper="halt")), "posts") == ("unsupported", "halted")
    # an unknown keeper code is treated as observe (contract 4.3)
    assert check(run(op=opening(policy__keeper="turbo")), "policy") == ("pending", "policy_mismatch")


def test_observe_mode_checks_what_it_can_and_spawns_nothing():
    op = opening(policy__keeper="observe", posts=[], plan__plan_id="", plan__source="none", plan__rows=0,
                 plan__posts_live=0, plan__us_hq="", plan__objective_site="",
                 ack__status="rejected", ack__reason="observe_only")
    result = run(op=op, mode="observe")
    assert check(result, "policy") == ("ok", "")
    assert check(result, "census") == ("ok", "")
    for check_id in ("plan", "posts", "bleeding", "attrition", "refill", "band", "starter"):
        assert check(result, check_id) == ("unsupported", "observe_mode")
    assert result.state == "unsupported"


@pytest.mark.parametrize(("reason", "expected"), [
    ("players_connected", ("ok", "")),     # a refused re-plan: the plan in force stands
    ("match_live", ("ok", "")),
    ("episode_open", ("ok", "")),
    ("cooldown", ("ok", "")),
    ("site_unusable", ("failed", "site_unusable")),
    ("draw_mismatch", ("failed", "draw_mismatch")),
    ("bad_zones", ("failed", "bad_zones")),
    ("a_reason_from_the_future", ("failed", "unknown")),
])
def test_a_rejected_operation_while_a_plan_is_in_force(reason, expected):
    result = run(op=opening(ack__status="rejected", ack__reason=reason))
    assert check(result, "plan") == expected
    assert result.state == ("ready" if expected[0] == "ok" else "degraded")


@pytest.mark.parametrize(("reason", "expected"), [
    ("players_connected", ("pending", "players_connected")),
    ("facts_not_ready", ("pending", "facts_not_ready")),
    ("census_changed", ("pending", "census_changed")),
    ("site_unusable", ("failed", "site_unusable")),
])
def test_a_rejected_operation_with_no_plan_in_force(reason, expected):
    op = opening(posts=[], plan__plan_id="", plan__source="none", plan__rows=0, plan__posts_live=0,
                 plan__posts_ready=0, plan__us_hq="", plan__objective_site="",
                 ack__status="rejected", ack__reason=reason)
    assert check(run(op=op), "plan") == expected


def test_an_unknown_ack_status_counts_as_rejected():
    assert check(run(op=opening(ack__status="maybe", ack__reason="")), "plan") == ("failed", "rejected")


@pytest.mark.parametrize(("source", "expected"), [
    ("wire", ("ok", "")), ("stored", ("ok", "stored_plan")), ("authored", ("pending", "authored_plan")),
    ("none", ("pending", "no_plan")), ("future", ("pending", "no_plan"))])
def test_plan_sources(source, expected):
    assert check(run(op=opening(plan__source=source)), "plan") == expected


def test_a_plan_for_another_draw_fails():
    assert check(run(op=opening(plan__us_hq="base_hqsouth")), "plan") == ("failed", "draw_mismatch")


POLICY_ID = "41c0de7a9b3f4a6c8d2e0f1a2b3c4d5e"      # the echo of opening()


def sent_policy(scenario="ai_war_everon", **changes) -> wire.PolicySettings:
    return wire.PolicySettings.for_scenario(scenario, **{"policy_id": POLICY_ID, **changes})


def test_the_echo_must_carry_the_policy_the_middleware_sent():
    assert check(run(policy=sent_policy()), "policy") == ("ok", "")
    result = run(policy=sent_policy(policy_id=NEXT_PLAN_ID))      # a newer policy not yet applied
    assert check(result, "policy") == ("pending", "policy_not_applied")
    assert result.state == "preparing"
    # the expected keeper is the policy's, not the mode's
    assert check(run(policy=sent_policy(keeper="observe"), mode="maintain"), "policy") == \
        ("pending", "policy_mismatch")
    assert check(run(policy=sent_policy(keeper="full"), mode="maintain"), "policy") == ("pending", "policy_mismatch")
    # a policy built without an id compares the keeper only
    assert check(run(policy=sent_policy(policy_id="")), "policy") == ("ok", "")
    # echoed numbers are never compared: Core clamps and defers some of them (4.3)
    assert check(run(policy=sent_policy(tombstone_s=900, max_tier=1)), "policy") == ("ok", "")
    # anything that is not a PolicySettings is ignored (the frozen behaviour)
    for garbage in ({"policy_id": NEXT_PLAN_ID}, "x", 7):
        assert check(run(policy=garbage), "policy") == ("ok", "")


def test_the_fitness_and_frame_rate_floors_follow_the_policy_sent():
    rows = [post("r01", blood_min=65, hp_min=100), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    op = opening(posts=rows)
    assert check(run(op=op), "posts") == ("degraded", "low_blood")            # pinned default 70
    lenient = sent_policy(blood_ok=60)
    result = run(op=op, policy=lenient)
    assert check(result, "posts") == ("ok", "")
    assert profiles.health_scalars(result, op, runtime(), "maintain", policy=lenient)["posts_ready"] == 3
    assert profiles.health_scalars(result, op, runtime(), "maintain")["posts_ready"] == 2
    rows = [post("r01", blood_min=75), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    assert check(run(op=opening(posts=rows), policy=sent_policy(blood_ok=80)), "posts") == ("degraded", "low_blood")
    slow = runtime(ledger__fps=18)
    assert check(run(rt=slow), "ledger") == ("degraded", "low_fps")
    assert check(run(rt=slow, policy=sent_policy(fps_floor=15)), "ledger") == ("ok", "")


def test_an_operation_in_flight_holds_the_plan_check():
    # opening() reports revision 2; the middleware's newest operation carries revision 3
    result = run(expected_revision=3)
    assert check(result, "plan") == ("pending", "operation_in_flight")
    assert result.state == "preparing"
    assert check(run(expected_revision=2), "plan") == ("ok", "")
    assert check(run(expected_revision=1), "plan") == ("ok", "")
    for garbage in (True, -1, "3", 2.5, None):
        assert check(run(expected_revision=garbage), "plan") == ("ok", "")
    # the keeper gate still comes first
    assert check(run(op=opening(policy__keeper="observe"), mode="observe", expected_revision=9), "plan") == \
        ("unsupported", "observe_mode")


def test_a_runtime_without_the_plan_or_census_capability_is_unsupported_there():
    rt = runtime(capabilities=["facts", "ledger", "outcomes"])
    result = run(rt=rt)
    assert check(result, "plan") == ("unsupported", "plan_not_supported")
    assert check(result, "census") == ("unsupported", "census_not_supported")
    assert result.state == "unsupported"


def test_a_runtime_without_facts_or_ledger():
    rt = runtime()
    del rt["facts"], rt["ledger"]
    result = run(rt=rt)
    assert check(result, "draw") == ("unsupported", "facts_not_reported")
    assert check(result, "world") == ("unsupported", "facts_not_reported")
    assert check(result, "ledger") == ("unsupported", "ledger_not_reported")


def test_census_states():
    assert check(run(op=opening(census__complete=False)), "census") == ("pending", "census_incomplete")
    assert check(run(op=opening(census__usable=0, census__verdicts=0)), "census") == ("pending", "probes_pending")
    assert check(run(op=opening(census__usable=0, census__pending=5)), "census") == ("pending", "probes_pending")
    assert check(run(op=opening(census__usable=0, census__verdicts=40)), "census") == ("failed", "no_usable_sites")


# ── Starter objective ──

def test_everon_names_an_objective_base():
    assert check(run(), "starter") == ("ok", "")
    assert check(run(op=opening(plan__objective_site="")), "starter") == ("degraded", "no_objective")
    assert check(run(op=opening(plan__objective_site="", plan__source="authored")), "starter") == \
        ("pending", "objective_pending")


@pytest.mark.parametrize(("status", "phase", "expected"), [
    ({"state": "active", "age_s": 600}, "empty", ("ok", "")),
    ({"state": "active", "age_s": 1800}, "empty", ("ok", "")),
    ({"state": "active", "age_s": 1900}, "empty", ("pending", "starter_refresh_due")),
    ({"state": "active", "age_s": 1900}, "unattended", ("pending", "starter_refresh_due")),
    ({"state": "active", "age_s": 1900}, "staging", ("degraded", "starter_short")),
    ({"state": "active", "age_s": 1900}, "cooldown", ("pending", "starter_refresh_due")),   # empty within empty_s
    ({"state": "active", "age_s": 3000}, "live", ("ok", "")),
    ({"state": "active", "age_s": None}, "empty", ("ok", "")),
    ({"state": "done"}, "live", ("ok", "starter_done")),
    ({"state": "done", "yielded": True}, "live", ("ok", "starter_yielded")),
    ({"state": "issued"}, "empty", ("pending", "starter_issued")),
    ({"state": "refreshing"}, "empty", ("pending", "starter_refreshing")),
    ({"state": "exhausted"}, "empty", ("failed", "starter_exhausted")),
    ({"state": "off"}, "empty", ("unsupported", "starter_off")),
    ({"state": "unsupported"}, "empty", ("unsupported", "starter_unsupported")),
    ({"state": "dancing"}, "empty", ("degraded", "starter_unknown_state")),
    ({}, "empty", ("degraded", "starter_unknown_state")),
])
def test_arland_starter_hold(status, phase, expected):
    rt = runtime(ARLAND, presence__phase=phase)
    assert check(run(ARLAND, rt=rt, st=status), "starter") == expected


def test_arland_starter_not_reported_is_unsupported():
    assert check(run(ARLAND, st=None), "starter") == ("unsupported", "starter_not_reported")
    assert run(ARLAND, st=None).state == "unsupported"


# ── Supply route, ledger, Director ──

@pytest.mark.parametrize(("status", "expected"), [
    (side_ops(), ("ok", "")),                                                     # empty Everon: waiting
    (side_ops(state="ready", eligible_routes=2), ("ok", "")),
    (side_ops(state="active", eligible_routes=1), ("ok", "")),
    (side_ops(state="unavailable", routes=0, allowed_routes=0), ("failed", "no_supply_routes")),
    (side_ops(allowed_routes=0, state="routes_not_allowed"), ("failed", "routes_not_allowed")),
    (side_ops(rules=False, model="disabled"), ("failed", "no_decision_source")),
    (side_ops(rules=False, model="paused"), ("failed", "no_decision_source")),
    (side_ops(rules=False, model="available"), ("ok", "")),
    (side_ops(state="not_permitted", eligible_routes=1), ("degraded", "not_permitted")),
    (None, ("unsupported", "side_operations_not_reported")),
    ("garbage", ("unsupported", "side_operations_not_reported")),
    ({"state": None, "routes": "4"}, ("failed", "no_supply_routes")),
])
def test_everon_supply_route(status, expected):
    assert check(run(so=status), "supply_route") == expected


@pytest.mark.parametrize(("changes", "expected"), [
    ({}, ("ok", "")),
    ({"ledger__fps": 21}, ("degraded", "low_fps")),
    ({"ledger__fps": 22}, ("ok", "")),
    ({"ledger__fps": 0}, ("pending", "fps_not_measured")),
    ({"ledger__total": 9}, ("degraded", "ledger_unbalanced")),
    ({"ledger__post": 45, "ledger__total": 45, "ledger__active": 45}, ("degraded", "over_line_post")),
    ({"ledger__command": 50, "ledger__total": 58, "ledger__active": 58}, ("degraded", "over_line_other")),
    ({"ledger__native": 60, "ledger__total": 68, "ledger__active": 64}, ("degraded", "over_engine_limit")),
    ({"ledger__reserved": 60}, ("degraded", "over_engine_limit")),
])
def test_ledger_inside_its_lines_and_frame_rate(changes, expected):
    assert check(run(rt=runtime(**changes)), "ledger") == expected


def test_relay_rush_waves_never_count_against_the_keeper_lines():
    rt = runtime(RELAY_RUSH, ledger__scenario=24, ledger__total=32, ledger__active=32)
    assert check(run(RELAY_RUSH, rt=rt), "ledger") == ("ok", "")


@pytest.mark.parametrize(("live", "expected"), [
    (True, ("ok", "")), (False, ("failed", "director_not_live")), (None, ("ok", "director_off")),
    ("yes", ("unsupported", "director_not_reported")), (1, ("unsupported", "director_not_reported"))])
def test_arland_director(live, expected):
    assert check(run(ARLAND, director=live), "director") == expected


# ── The two time windows ──

def _attrition_report(**row_changes):
    rows = [post("r01", **row_changes), post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    return opening(posts=rows)


def test_attrition_seen_for_the_first_time_counts_as_now_and_ages_out_after_an_hour():
    op = _attrition_report(attrition="spawn_injury", heals=1)
    assert check(run(op=op, now=T0), "attrition") == ("degraded", "spawn_injury")
    assert check(run(op=op, now=T0 + 3599), "attrition") == ("degraded", "spawn_injury")
    assert check(run(op=op, now=T0 + 3600), "attrition") == ("ok", "")
    assert run(op=op, now=T0 + 3601).state == "ready"


def test_attrition_is_flagged_again_when_a_counter_grows():
    run(op=_attrition_report(attrition="bleed_out", treated=1), now=T0)
    assert check(run(op=_attrition_report(attrition="bleed_out", treated=1), now=T0 + 4000), "attrition") == ("ok", "")
    result = run(op=_attrition_report(attrition="bleed_out", treated=2), now=T0 + 4100)
    assert check(result, "attrition") == ("degraded", "bleed_out")
    assert check(run(op=_attrition_report(attrition="bleed_out", treated=2), now=T0 + 7699), "attrition") == \
        ("degraded", "bleed_out")
    assert check(run(op=_attrition_report(attrition="bleed_out", treated=2), now=T0 + 7700), "attrition") == ("ok", "")


def test_attrition_classes_outside_the_window_set_are_not_flagged():
    for attrition in ("none", "self", "combat_ai", "evicted", "deleted"):
        profiles.reset_memory()
        assert check(run(op=_attrition_report(attrition=attrition, unseen_losses=1)), "attrition") == ("ok", "")


def test_an_unknown_attrition_class_counts_as_steady():
    assert check(run(op=_attrition_report(attrition="mystery")), "attrition") == ("degraded", "steady")


def test_repeating_the_same_report_changes_nothing():
    op = _attrition_report(attrition="steady", unseen_losses=2)
    first = run(op=op, now=T0)
    assert run(op=op, now=T0) == first
    run(op=op, now=T0 + 3000)
    run(op=op, now=T0 + 3000)
    assert check(run(op=op, now=T0 + 3600), "attrition") == ("ok", "")


def test_an_older_report_arriving_late_does_not_rearm_the_window():
    run(op=_attrition_report(attrition="bleed_out", treated=2), now=T0)
    run(op=_attrition_report(attrition="bleed_out", treated=1), now=T0 + 3000)     # older, late
    run(op=_attrition_report(attrition="bleed_out", treated=2), now=T0 + 3100)     # the newer one again
    assert profiles._MEMORY.rows["r01"].counters == (0, 2, 0, 0)
    assert check(run(op=_attrition_report(attrition="bleed_out", treated=2), now=T0 + 3600), "attrition") == \
        ("ok", "")
    # a real increase still re-arms the window
    assert check(run(op=_attrition_report(attrition="bleed_out", treated=3), now=T0 + 3700), "attrition") == \
        ("degraded", "bleed_out")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_now_falls_back_to_the_module_clock(monkeypatch, bad):
    clock = [T0]
    monkeypatch.setattr(profiles, "_clock", lambda: clock[0])
    op = _attrition_report(attrition="spawn_injury")
    assert check(run(op=op, now=bad), "attrition") == ("degraded", "spawn_injury")
    assert profiles._MEMORY.rows["r01"].changed_at == T0
    clock[0] = T0 + 3600
    assert check(run(op=op, now=bad), "attrition") == ("ok", "")
    refill = opening(posts=[post("r01", state="retired", alive=0, staffed=0), post("r02", "cand_2362_6156")])
    profiles.reset_memory()
    run(op=refill, now=bad)
    clock[0] = T0 + 4200
    assert check(run(op=refill, now=bad), "refill") == ("pending", "refill_pending")


def test_re_evaluating_the_stored_report_at_read_time_shows_stale_and_ages_the_windows():
    op, rt = _attrition_report(attrition="spawn_injury", heals=1), runtime()
    assert run(rt=rt, op=op, now=T0, age=0.0).state == "degraded"
    before = copy.deepcopy(profiles._MEMORY.rows)
    later = run(rt=rt, op=op, now=T0 + 120, age=120.0)
    assert later.state == "stale" and check(later, "runtime") == ("failed", "report_stale")
    assert profiles._MEMORY.rows == before
    aged = run(rt=rt, op=op, now=T0 + 3600, age=10.0)
    assert check(aged, "attrition") == ("ok", "") and aged.state == "ready"
    assert profiles._MEMORY.rows == before


def test_a_new_plan_or_session_forgets_the_rows():
    op = _attrition_report(attrition="spawn_injury")
    run(op=op, now=T0)
    assert check(run(op=op, now=T0 + 3600), "attrition") == ("ok", "")
    replanned = _attrition_report(attrition="spawn_injury")
    replanned["plan"]["plan_id"] = NEXT_PLAN_ID
    assert check(run(op=replanned, now=T0 + 3700), "attrition") == ("degraded", "spawn_injury")
    other_rt = runtime(session_id=OTHER_SESSION)
    other_op = copy.deepcopy(replanned)
    other_op["session_id"] = OTHER_SESSION
    run(op=other_op, rt=other_rt, now=T0 + 7400)
    assert check(run(op=other_op, rt=other_rt, now=T0 + 11001), "attrition") == ("ok", "")
    back = copy.deepcopy(replanned)
    assert check(run(op=back, now=T0 + 11002), "attrition") == ("degraded", "spawn_injury")


def test_the_hourly_treatment_cap_is_read_from_the_row_reason():
    op = _attrition_report(state="degraded", staffed=1, reason="treat_cap", treated=6, attrition="bleed_out")
    result = run(op=op)
    assert check(result, "attrition") == ("degraded", "treat_cap")


def test_a_withdrawn_row_sharing_a_row_id_does_not_disturb_the_windows():
    def report(treated):
        rows = [post("r01", attrition="bleed_out", treated=treated), post("r02", "cand_2362_6156"),
                post("r01", "cand_9999_9999", state="withdrawn", attrition="steady", treated=9, unseen_losses=3,
                     reason="treat_cap")]
        return opening(posts=rows, plan__posts_live=2)

    assert check(run(op=report(1), now=T0), "attrition") == ("degraded", "bleed_out")
    assert profiles._MEMORY.rows["r01"].site_id == "cand_1650_5723"
    assert check(run(op=report(1), now=T0 + 3600), "attrition") == ("ok", "")
    assert check(run(op=report(2), now=T0 + 3700), "attrition") == ("degraded", "bleed_out")


def test_rows_on_another_page_keep_their_attrition_memory():
    rows = [post(f"r{i:02d}", f"cand_1000_{i:04d}") for i in range(1, 13)]
    rows[11]["attrition"] = "steady"
    rows[11]["tier"] = 1
    run(op=opening(posts=rows, posts_total=13), now=T0)
    page_two = [post("r13", "cand_1000_0013", tier=1)]
    result = run(op=opening(posts=page_two, posts_total=13, posts_offset=12), now=T0 + 10)
    assert check(result, "attrition") == ("degraded", "steady")


def test_a_refill_is_pending_after_600_seconds_of_a_failed_tier_0_row_while_empty():
    rows = [post("r01", state="retired", reason="site_hazard", alive=0, staffed=0),
            post("r02", "cand_2362_6156"), post("r03", "cand_1970_5527")]
    op = opening(posts=rows)
    assert check(run(op=op, now=T0), "refill") == ("ok", "")
    assert check(run(op=op, now=T0 + 599), "refill") == ("ok", "")
    result = run(op=op, now=T0 + 600)
    assert check(result, "refill") == ("pending", "refill_pending")
    assert check(result, "posts") == ("degraded", "retired")


def test_the_refill_clock_survives_a_blocked_row_retrying_through_validating():
    blocked = [post("r01", state="blocked", reason="budget"), post("r02", "cand_2362_6156")]
    retrying = [post("r01", state="validating"), post("r02", "cand_2362_6156")]
    run(op=opening(posts=blocked), now=T0)
    run(op=opening(posts=retrying), now=T0 + 300)
    assert check(run(op=opening(posts=blocked), now=T0 + 601), "refill") == ("pending", "refill_pending")


def test_the_refill_clock_restarts_when_players_connect_or_the_row_recovers():
    rows = [post("r01", state="rejected", reason="hazard_prop", alive=0, staffed=0), post("r02", "cand_2362_6156")]
    run(op=opening(posts=rows), now=T0)
    staging = runtime(presence__phase="staging", presence__connected=1)
    assert check(run(rt=staging, op=opening(posts=rows), now=T0 + 700), "refill") == ("ok", "")
    assert check(run(op=opening(posts=rows), now=T0 + 800), "refill") == ("ok", "")
    assert check(run(op=opening(posts=rows), now=T0 + 1400), "refill") == ("pending", "refill_pending")
    healthy = [post("r01"), post("r02", "cand_2362_6156")]
    run(op=opening(posts=healthy), now=T0 + 1500)
    assert check(run(op=opening(posts=rows), now=T0 + 1600), "refill") == ("ok", "")


def test_a_failed_tier_1_row_or_an_open_episode_does_not_ask_for_a_refill():
    rows = [post("r01"), post("r04", "cand_2858_6274", tier=1, state="retired", alive=0, staffed=0)]
    run(op=opening(posts=rows), now=T0)
    assert check(run(op=opening(posts=rows), now=T0 + 900), "refill") == ("ok", "")
    rows = [post("r01", state="retired", alive=0, staffed=0), post("r02", "cand_2362_6156")]
    suspended = opening(posts=rows, episode__state="suspended")
    run(op=suspended, now=T0)
    assert check(run(op=suspended, now=T0 + 900), "refill") == ("ok", "")


def test_the_windows_use_the_module_clock_when_now_is_omitted(monkeypatch):
    clock = [T0]
    monkeypatch.setattr(profiles, "_clock", lambda: clock[0])
    op = _attrition_report(attrition="spawn_injury")
    kwargs = dict(terrain="everon", scenario="ai_war_everon", runtime=runtime(), opening=op, starter=None,
                  side_ops=side_ops(), director_live=None, keep_clear_zones=0, report_age_s=5.0, mode="maintain")
    assert profiles.evaluate(**kwargs).check("attrition").state == "degraded"
    clock[0] = T0 + 3600
    assert profiles.evaluate(**kwargs).check("attrition").state == "ok"


# ── Frozen interface, robustness, codes ──

def test_the_frozen_call_shape_works_unchanged():
    parameters = inspect.signature(profiles.evaluate).parameters
    frozen = ["terrain", "scenario", "runtime", "opening", "starter", "side_ops", "director_live",
              "keep_clear_zones", "report_age_s", "mode"]
    assert list(parameters)[:len(frozen)] == frozen
    assert all(parameters[name].kind is inspect.Parameter.KEYWORD_ONLY for name in parameters)
    assert all(parameters[name].default is inspect.Parameter.empty for name in frozen)
    assert list(parameters)[len(frozen):] == ["now", "policy", "expected_revision"]
    assert all(parameters[name].default is None for name in ("now", "policy", "expected_revision"))
    health_parameters = inspect.signature(profiles.health_scalars).parameters
    assert all(health_parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
               and health_parameters[name].default is not inspect.Parameter.empty
               for name in list(health_parameters)[4:])
    rt = wire.parse_core_runtime(runtime())
    op = wire.parse_core_opening(opening())
    result = profiles.evaluate(terrain="everon", scenario="ai_war_everon", runtime=rt, opening=op, starter=None,
                               side_ops=side_ops(), director_live=None, keep_clear_zones=0, report_age_s=1.5,
                               mode="maintain")
    assert result.state == "ready"
    assert list(inspect.signature(profiles.health_scalars).parameters)[:4] == ["result", "opening", "runtime", "mode"]
    assert [field for field in profiles.Check.__dataclass_fields__] == ["id", "state", "reason", "grade"]
    assert [field for field in profiles.ProfileResult.__dataclass_fields__] == ["terrain", "scenario", "state",
                                                                                 "checks"]


def test_models_and_raw_envelopes_give_the_same_result():
    raw = run()
    profiles.reset_memory()
    models = profiles.evaluate(terrain="everon", scenario="ai_war_everon",
                               runtime=wire.parse_core_runtime(runtime()),
                               opening=wire.parse_core_opening(opening()), starter=None, side_ops=side_ops(),
                               director_live=None, keep_clear_zones=0, report_age_s=5.0, mode="maintain", now=T0)
    assert models == raw


def test_identity_falls_back_to_the_runtime():
    result = profiles.evaluate(terrain=None, scenario=None, runtime=runtime(ARLAND), opening=opening(ARLAND),
                               starter=starter(), side_ops=None, director_live=True, keep_clear_zones=0,
                               report_age_s=5.0, mode="maintain", now=T0)
    assert (result.terrain, result.scenario, result.state) == ("arland", "conflict", "ready")


@pytest.mark.parametrize("garbage", [
    {"runtime": {"bad": 1}}, {"runtime": "x"}, {"runtime": 7}, {"opening": 5}, {"opening": {"version": 2}},
    {"starter": "x"}, {"starter": [1]}, {"starter": {"state": 5, "age_s": "old"}},
    {"side_ops": [1]}, {"side_ops": {"routes": -1, "rules": "yes"}}, {"director_live": "yes"},
    {"keep_clear_zones": "a"}, {"keep_clear_zones": None}, {"report_age_s": None}, {"report_age_s": -5},
    {"mode": 7}, {"mode": "turbo"}, {"terrain": 3, "scenario": ["x"]}, {"now": "soon"}, {"now": True},
    {"now": float("nan")}, {"policy": "x"}, {"policy": {"blood_ok": "x"}}, {"expected_revision": "x"},
    {"expected_revision": -3},
])
def test_malformed_inputs_never_raise(garbage):
    kwargs = dict(terrain="arland", scenario="conflict", runtime=runtime(ARLAND), opening=opening(ARLAND),
                  starter=starter(), side_ops=side_ops(), director_live=True, keep_clear_zones=4,
                  report_age_s=5.0, mode="maintain", now=T0)
    kwargs.update(garbage)
    result = profiles.evaluate(**kwargs)
    RESULTS.append(result)
    assert result.state in profiles.STATES
    health = profiles.health_scalars(result, kwargs["opening"], kwargs["runtime"], kwargs["mode"])
    assert set(health) == set(profiles.OPENING_HEALTH_FIELDS)


def _matrix() -> list:
    """A broad set of results of its own, so the sweep does not depend on test order."""
    results = []
    row_states = sorted(wire.POST_STATES) + ["future_state"]
    for scenario in (EVERON, RELAY_RUSH, ARLAND):
        for state in row_states:
            rows = [post("r01", state=state, reason="budget", bleeding=1, attrition="future"),
                    post("r02", "cand_2362_6156", tier=1, state=state, reason="treat_cap")]
            results.append(run(scenario, op=opening(scenario, posts=rows, plan__tier_live=1, plan__posts_live=2)))
        for reason in sorted(wire.ACK_REASONS) + ["future_reason"]:
            results.append(run(scenario, op=opening(scenario, ack__status="rejected", ack__reason=reason)))
        for keeper in sorted(wire.KEEPER_MODES) + ["future"]:
            results.append(run(scenario, op=opening(scenario, policy__keeper=keeper)))
        for mode in profiles.MODES + ("future",):
            results.append(run(scenario, mode=mode))
        results.append(run(scenario, rt=None, op=None, st=None, so=None, director=None, keep_clear=0))
        results.append(run(scenario, rt=runtime(scenario, shed=7), op=None, age=900))
        for state in ("active", "done", "issued", "refreshing", "exhausted", "off", "unsupported", "future"):
            results.append(run(scenario, st=starter(state=state, age_s=2500),
                               rt=runtime(scenario, presence__phase="staging")))
        for status in ("unavailable", "routes_not_allowed", "not_permitted", "future"):
            results.append(run(scenario, so=side_ops(state=status, rules=False)))
    return results


def test_every_check_id_and_reason_is_a_code_and_every_grade_known():
    for result in _matrix() + RESULTS:
        assert CODE.fullmatch(result.terrain) and CODE.fullmatch(result.scenario)
        for item in result.checks:
            assert CODE.fullmatch(item.id), item
            assert CODE.fullmatch(item.reason), item
            assert item.state in profiles.CHECK_STATES, item
            assert item.grade in profiles.GRADES, item
            if item.state == "ok":
                assert item.reason in ("", "played", "stored_plan", "director_off", "starter_done",
                                       "starter_yielded"), item


def test_as_dict_is_json_and_carries_codes_only():
    result = run(ARLAND)
    data = result.as_dict()
    assert json.loads(json.dumps(data)) == data
    assert data["state"] == "ready"
    assert [item["id"] for item in data["checks"]] == list(ARLAND_CHECKS)
    assert set(data["checks"][0]) == {"id", "state", "reason", "grade"}


# ── Health scalars (contract 12) ──

def test_health_scalars_carry_exactly_the_contract_fields_as_json_scalars():
    rows = [post("r01", bleeding=1, bleed_s=4), post("r02", "cand_2362_6156", incap=1, state="degraded", staffed=1),
            post("r03", "cand_1970_5527")]
    op, rt = opening(posts=rows), runtime()
    result = run(op=op, rt=rt)
    health = profiles.health_scalars(result, op, rt, "maintain")
    assert tuple(health) == profiles.OPENING_HEALTH_FIELDS
    assert set(health) == {"mode", "mode_source", "keeper", "state", "phase", "posts_ready", "posts_planned",
                           "posts_bleeding", "plan_revision", "draw", "ledger_total", "ledger_limit", "core_build",
                           "atlas"}
    for value in health.values():
        assert value is None or isinstance(value, (str, int, bool)), value
    assert health == {
        "mode": "maintain", "mode_source": "env", "keeper": "maintain", "state": "degraded", "phase": "empty",
        "posts_ready": 1, "posts_planned": 3, "posts_bleeding": 2, "plan_revision": 2, "draw": "base_hqnorth",
        "ledger_total": 8, "ledger_limit": 64, "core_build": "1.0.15", "atlas": "ok",
    }
    assert json.loads(json.dumps(health)) == health


def test_health_scalars_for_a_ready_arland_and_a_dashboard_mode():
    result = run(ARLAND)
    health = profiles.health_scalars(result, opening(ARLAND), runtime(ARLAND), "observe", mode_source="dashboard")
    assert (health["mode"], health["mode_source"], health["state"], health["draw"]) == \
        ("observe", "dashboard", "ready", "base_hqeast")
    assert (health["posts_ready"], health["posts_planned"], health["posts_bleeding"]) == (3, 3, 0)
    assert profiles.health_scalars(result, None, None, "full", mode_source="other")["mode_source"] == "env"


def test_health_scalars_without_a_runtime_report_nothing_they_cannot_know():
    result = run(rt=None, op=None)
    health = profiles.health_scalars(result, None, None, "maintain")
    assert health == {
        "mode": "maintain", "mode_source": "env", "keeper": None, "state": "unsupported", "phase": None,
        "posts_ready": None, "posts_planned": None, "posts_bleeding": None, "plan_revision": None, "draw": "",
        "ledger_total": None, "ledger_limit": None, "core_build": None, "atlas": "ok",
    }


def test_health_scalars_show_unknown_codes_as_unknown_and_never_a_wrong_mode():
    rt = runtime(presence__phase="dancing")
    op = opening(policy__keeper="turbo")
    result = run(rt=rt, op=op)
    health = profiles.health_scalars(result, op, rt, "sometimes")
    assert (health["phase"], health["keeper"], health["mode"]) == ("unknown", "unknown", "unknown")
    assert profiles.health_scalars("not a result", op, rt, "full")["state"] == "unsupported"
    assert profiles.health_scalars("not a result", op, rt, "full")["atlas"] == "missing"


def test_health_scalars_carry_no_player_data():
    health = profiles.health_scalars(run(ARLAND), opening(ARLAND), runtime(ARLAND), "maintain")
    for key in health:
        assert "player" not in key and "name" not in key and key not in ("x", "z", "position")


# ── Isolation ──

def test_module_has_no_model_network_or_file_dependency():
    source = Path(profiles.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "math", "re", "time", "dataclasses", "typing", "opening_wire",
                        "terrain_atlas"}, imported
    assert "open(" not in source and "write_text" not in source
    code = ("import sys, opening_profiles; "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in "
            "{'langchain_core','langchain_openai','langchain_anthropic','langchain_ollama','agents','server','httpx',"
            "'terrain_atlas'}))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                            cwd=Path(profiles.__file__).parent)
    assert result.stdout.strip() == "[]", result.stdout


def test_the_memory_stays_bounded():
    for index in range(40):
        rows = [post(f"r{(index % 12) + 1:02d}", f"cand_2000_{index:04d}", attrition="steady")]
        op = opening(posts=rows, plan__posts_live=1)
        op["plan"]["plan_id"] = f"{index:032x}"
        run(op=op, now=T0 + index)
    assert profiles._MEMORY.key[1] == f"{39:032x}"
    assert len(profiles._MEMORY.rows) == 1
    rows = [post(f"r{i:02d}", f"cand_3000_{i:04d}") for i in range(1, 13)]
    for page in range(4):
        op = opening(posts=[dict(row, row=f"x{page}{i:02d}") for i, row in enumerate(rows)], posts_total=48)
        run(op=op, now=T0)
    assert len(profiles._MEMORY.rows) <= profiles._Memory.MAX_ROWS
