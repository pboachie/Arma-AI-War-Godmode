"""Tests for the opening learner (DESIGN.md 6 and 10.1), with the planted cases of the simulated environment."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import opening_learner as L
from opening_learner import (ONE, EpisodeSummary, LearnerError, LearnerView, OpeningLearner, allocate, arm_factors,
                             arm_id, exp2_fixed, isqrt_fixed, reward_terms)
from opening_wire import Outcome, PostRow
from terrain_atlas import load_atlas

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))
import sim_opening_env as sim   # noqa: E402

SESSION = "core_2af4ea90-f0a5-4862-b761-19417c4a0bc4"
EVERON = ("everon", "ai_war_everon", "us_north")
A_LEMOULE = arm_id("screening_line", "LeMoule")
A_LONGHILL = arm_id("screening_line", "LongHill")
B_LEMOULE = arm_id("ambush_country", "LeMoule")
B_LONGHILL = arm_id("ambush_country", "LongHill")
ARMS = sorted([A_LEMOULE, A_LONGHILL, B_LEMOULE, B_LONGHILL])
SITE = "cand_1041_6194"            # an Everon seed site on the LeMoule axis of us_north
SITE_ATLAS = "cand.1041_6194"
CORRIDOR = "cor_us_north_lemoule_1200"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """The learner never talks to anything: a connection attempt fails the test."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("The opening learner opened a network connection")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class Store:
    """In-memory ``_read_state_json`` / ``_write_state_json`` with failure switches."""

    def __init__(self):
        self.files: dict[str, str] = {}
        self.fail_write = False
        self.writes = 0

    def read(self, path):
        key = str(path)
        if key not in self.files:
            raise FileNotFoundError(key)
        data = json.loads(self.files[key])
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def write(self, path, data):
        if self.fail_write:
            return False
        self.writes += 1
        self.files[str(path)] = json.dumps(data, default=str)
        return True

    def learning(self, terrain="everon", scenario="ai_war_everon"):
        return json.loads(self.files[str(Path("state") / "opening_state" / f"learning-{terrain}-{scenario}.json")])


def make(mode="on", store=None, **kw):
    store = store or Store()
    return OpeningLearner(Path("state"), store.read, store.write, mode=mode, **kw), store


def post(**kw):
    base = {"row": "r01", "site_id": SITE, "alt": 0, "tier": 0, "role": "roadblock", "force": "sentry_team",
            "state": "ready", "reason": "", "alive": 2, "staffed": 2, "planned": 2, "hp_min": 100, "hp_avg": 100,
            "hp_30s": 100, "blood_min": 100, "bleeding": 0, "incap": 0, "bleed_s": 0, "seed_s": 5,
            "unseen_losses": 0, "attrition": "none", "restores": 0, "budget_left": 3, "next_restore_s": -1,
            "topups": 0, "latch": "", "contact_s": -1, "clear_s": -1, "kills_player": 0, "losses_other": 0,
            "downs_near": 0, "spawn_off_m": 0, "heals": 0, "treated": 0, "prop_m": -1, "wp": "full"}
    base.update(kw)
    return PostRow.model_validate(base)


def outcome(seq, **kw):
    base = {"seq": seq, "episode": 0, "row": "r01", "site_id": SITE, "alt": 0, "tier": 0, "force": "sentry_team",
            "result": "held", "cause": "", "alive_s": 900, "contact_s": -1, "clear_s": -1, "latch": "",
            "kills_player": 0, "losses_other": 0, "downs_near": 0, "restores": 0, "hp_30s": 100, "blood_min": 100,
            "heals": 0, "treated": 0, "attrition": "none"}
    base.update(kw)
    return Outcome.model_validate(base)


def summary(**kw):
    base = dict(session_id=SESSION, seq=0, terrain="everon", scenario="ai_war_everon", draw="us_north", theme=A_LEMOULE,
                propensity=256, source="rules", first_deploy_s=120, left_start_s=60, band_peak=1, peak_deployed=2,
                window_s=900, deployed_s=900, populated_s=1500, player_downs=0, downs_near=0, posts=(),
                objective_state="none", fps_min=40, budget_refusals=0, contaminated=False, incomplete=False,
                bounce=False, utc_bucket=1)
    base.update(kw)
    return EpisodeSummary(**base)


def episode(learner, seq, *, theme=A_LEMOULE, posts=(), source="rules", **kw):
    return learner.close_episode(summary(seq=seq, theme=theme, posts=tuple(posts), source=source, **kw))


# ── Reward (DESIGN.md 6.4) ──

def test_no_contact_scores_only_retention_and_objective():
    terms = reward_terms(summary(posts=(post(),), objective_state="progressed", deployed_s=450))
    assert (terms.engagement, terms.pacing, terms.challenge) == (0, 0, 0)
    assert terms.retention == 512 and terms.objective == 512
    assert terms.reward == (15 * 512 + 15 * 512) // 100


@pytest.mark.parametrize("contact_s, expected", [
    (60 + 45, 0), (60 + 82, 505), (60 + 120, ONE), (60 + 300, ONE), (60 + 480, ONE), (60 + 840, 512),
    (60 + 1200, 0), (60 + 1500, 0)])
def test_pacing_plateau_edges_are_measured_from_left_start(contact_s, expected):
    terms = reward_terms(summary(left_start_s=60, posts=(post(contact_s=contact_s, latch="C"),)))
    assert terms.pacing == expected


def test_pacing_without_a_set_out_time_counts_from_the_first_deploy():
    terms = reward_terms(summary(left_start_s=-1, posts=(post(contact_s=300, latch="C"),)))
    assert terms.pacing == ONE


@pytest.mark.parametrize("peak, band, downs, flow", [
    (2, 1, 2, ONE), (2, 1, 3, 682), (2, 1, 5, 0), (4, 1, 7, 512),           # group: 1 up to 1.0, 0 at 2.5
    (1, 0, 1, ONE), (1, 0, 2, 682), (1, 0, 3, 0)])                          # solo: 1 up to 1.5, 0 at 3.0
def test_challenge_flow_thresholds_solo_and_group(peak, band, downs, flow):
    cleared = post(contact_s=200, latch="KH", state="cleared", clear_s=40, alive=0, staffed=0)
    terms = reward_terms(summary(peak_deployed=peak, band_peak=band, player_downs=downs, posts=(cleared,)))
    assert terms.challenge == flow


def test_a_clear_needs_a_player_kill_or_hurt_and_lethality_counts_only_keeper_downs():
    seen = post(contact_s=200, latch="WC", state="lost_seen", alive=0, staffed=0)
    hurt = post(row="r02", site_id="cand_2482_6091", contact_s=300, latch="H", state="engaged")
    terms = reward_terms(summary(posts=(seen, hurt), downs_near=40, player_downs=0))
    assert terms.challenge == 0                      # contacted twice, cleared never
    killed = post(row="r03", site_id="cand_1721_5672", contact_s=250, clear_s=90, latch="K", state="cleared", alive=0)
    terms = reward_terms(summary(posts=(seen, hurt, killed), downs_near=40, player_downs=0))
    assert terms.challenge == ONE // 3               # downs near the posts (any cause) never lower the flow


def test_engagement_is_over_planned_soldiers_of_the_live_tiers():
    contacted = post(contact_s=300, latch="C")
    unseeded = post(row="r02", site_id="cand_2482_6091", state="rejected", reason="hazard_prop", alive=0, staffed=0,
                    seed_s=-1)
    late = post(row="r03", site_id="cand_1721_5672", contact_s=950, latch="C")
    deep = post(row="r04", site_id="cand_2071_5511", tier=1, planned=4, state="planned", alive=0, staffed=0, seed_s=-1)
    terms = reward_terms(summary(posts=(contacted, unseeded, late, deep)))
    assert (terms.contacted_soldiers, terms.planned_soldiers) == (2, 6)    # tier 1 never seeded: not a live tier
    assert terms.engagement == 2 * ONE // 6


def test_retention_is_the_share_of_the_window_with_someone_deployed():
    assert reward_terms(summary(window_s=900, deployed_s=225)).retention == 256
    assert reward_terms(summary(window_s=0, deployed_s=0)) is None


def test_short_window_does_not_credit_late_contact_or_clear():
    early = post(contact_s=200, latch="KH", state="cleared", clear_s=250, alive=0)
    late = post(row="r02", contact_s=400, latch="H", clear_s=0)
    terms = reward_terms(summary(window_s=300, deployed_s=250, posts=(early, late)))
    assert (terms.engagement, terms.pacing, terms.challenge, terms.first_contact_s) == (512, ONE, 0, 200)
    assert reward_terms(summary(window_s=300, posts=(late,))).pacing == 0


def test_objective_terms_and_relay_rush_renormalised():
    full = reward_terms(summary(objective_state="completed", deployed_s=900))
    assert full.objective == ONE and full.reward == (15 * ONE + 15 * ONE) // 100
    relay = reward_terms(summary(scenario="relay_rush", objective_state="completed", deployed_s=900))
    assert relay.objective is None and relay.reward == 15 * ONE // 85


def test_penalty_for_frame_rate_and_budget_refusals_is_capped():
    terms = reward_terms(summary(fps_min=18, budget_refusals=9, objective_state="completed"))
    assert terms.penalty == 40 * ONE // 100
    assert reward_terms(summary(fps_min=-1, budget_refusals=2)).penalty == 10 * ONE // 100


def test_every_no_observation_condition():
    for case in (dict(first_deploy_s=-1), dict(peak_deployed=0), dict(contaminated=True), dict(incomplete=True),
                 dict(closed="withdrawn"), dict(populated_s=-1), dict(deployed_s=-1), dict(player_downs=-1)):
        assert reward_terms(summary(posts=(post(contact_s=200, latch="C"),), **case)) is None
    learner, _ = make()
    assert episode(learner, 0, posts=(post(contact_s=200, latch="C"),), contaminated=True) is None
    state = learner.summary("everon", "ai_war_everon")
    assert state["episodes_closed"] == 1                         # the clock moves; nothing was learned
    assert not state["best_sites"] and all(not d["factors"] for d in state["draws"])


def test_a_bounce_scores_zero_at_half_weight_and_leaves_sites_alone():
    learner, store = make()
    result = episode(learner, 0, posts=(post(contact_s=200, latch="C"),), populated_s=200)
    assert result["observation"] == "bounce" and result["reward"] == 0.0
    rec = store.learning()["draws"]["us_north"]
    assert rec["factors"]["flavour"]["screening_line"][0] == L.N_UNIT // 2
    assert rec["factors"]["flavour"]["screening_line"][4] == 1
    assert rec["arms"][A_LEMOULE][2] == 1
    assert rec["sites"] == {}


# ── Integer primitives ──

def test_integer_square_root_table_and_exp2():
    assert [isqrt_fixed(n) for n in (0, 1, 4, 2, 1024, 4096)] == [0, 1024, 2048, 1448, 32768, 65536]
    assert L.ISQRT_TABLE[2] == 1448 and len(L.ISQRT_TABLE) == 1025
    assert exp2_fixed(0) == 65536 and exp2_fixed(1024) == 131072 and exp2_fixed(-1024) == 32768
    assert exp2_fixed(512) == 92682 and exp2_fixed(10 * 1024) == 65536 << 10
    values = [exp2_fixed(x) for x in range(-4096, 4096, 7)]
    assert values == sorted(values)


def test_allocate_sums_exactly_and_breaks_ties_by_key():
    assert allocate({"b": 1, "a": 1, "c": 1}) == {"a": 342, "b": 341, "c": 341}
    assert sum(allocate({"x": 3, "y": 10**12, "z": 0}).values()) == ONE


def test_arm_ids_follow_the_contract_examples_and_split_back():
    assert arm_id("screening_line", "LeMoule") == "screening_line_lemoule"
    assert arm_id("screening_line", "LongHill", "base_longhill") == "screening_line_longhill_longhill"
    assert arm_factors("defended_objective_longhill_2595_5385") == ("defended_objective", "longhill", "2595_5385")
    cut = arm_id("defended_objective", "MilitaryTrainingArea", "obj_e_1463_1163")
    assert len(cut) == 40 and arm_factors(cut) is None             # a fold-cut id keeps only its prior
    assert arm_factors("not_an_arm") is None


# ── Level A: the theme-arm policy ──

def test_pi_sums_to_1024_with_the_exploration_floor():
    learner, _ = make()
    for seq in range(30):
        episode(learner, seq, theme=A_LEMOULE if seq % 2 == 0 else B_LONGHILL,
                posts=(post(contact_s=200, latch="KH", state="cleared", clear_s=50, alive=0),) if seq % 2 == 0 else ())
    view = learner.view(*EVERON)
    assert isinstance(view, LearnerView)
    pi = view.arm_weights(ARMS, 1)
    assert sum(pi.values()) == ONE
    floor = 15 * ONE // (100 * len(pi))
    assert min(pi.values()) >= floor
    assert B_LONGHILL not in pi                         # the previous episode's arm is out while others are eligible
    assert view.arm_weights([B_LONGHILL], 1) == {B_LONGHILL: ONE}


def test_evidence_scaled_temperature_keeps_one_episode_from_swinging_the_odds():
    learner, _ = make()
    view = learner.view(*EVERON)
    untouched = arm_id("roaming_patrols", "Briars")                  # shares no factor with the played arm
    arms = [B_LEMOULE, untouched, A_LONGHILL]
    before = view.arm_weights(arms, 1)
    great = (post(contact_s=200, latch="KH", state="cleared", clear_s=40, alive=0),)
    episode(learner, 0, theme=B_LEMOULE, posts=great, objective_state="completed")
    episode(learner, 1, theme=A_LONGHILL, posts=())                  # makes B_LEMOULE eligible again
    one = view.arm_weights(arms, 1)
    swing = (one[B_LEMOULE] / one[untouched]) / (before[B_LEMOULE] / before[untouched])
    assert 1.0 < swing < 2.0                                         # a fixed 0.125 swung the odds 2 to 3.5 times
    for seq in range(2, 40, 2):
        episode(learner, seq, theme=B_LEMOULE, posts=great, objective_state="completed")
        episode(learner, seq + 1, theme=A_LONGHILL, posts=())
    many = view.arm_weights(arms, 1)
    assert many[B_LEMOULE] > 2 * many[untouched]                     # the policy sharpens with evidence


def test_factor_effects_shrink_pool_below_eight_plays_and_halve_at_64():
    learner, store = make()
    win = (post(contact_s=200, latch="KH", state="cleared", clear_s=40, alive=0),)
    for seq in range(7):
        episode(learner, seq, theme=A_LEMOULE, posts=win, band_peak=1)
    cell = store.learning()["draws"]["us_north"]["factors"]["flavour"]["screening_line"]
    assert cell[0] == 7 * L.N_UNIT and cell[2] == [0, 7 * L.N_UNIT, 0, 0]
    rec = store.learning()["draws"]["us_north"]
    pooled = learner._effect(rec, "flavour", "screening_line", 1, False)
    assert pooled == (cell[1] * L.N_UNIT) // (4 * L.N_UNIT + cell[0])           # band cell below 8: pooled cell
    for seq in range(7, 9):
        episode(learner, seq, theme=A_LEMOULE, posts=win, band_peak=1)
    rec = store.learning()["draws"]["us_north"]
    cell = rec["factors"]["flavour"]["screening_line"]
    assert learner._effect(rec, "flavour", "screening_line", 1, False) == (cell[3][1] * 16) // (64 + cell[2][1])
    # A shared factor moves every arm that uses it: the other axis's screening line now beats the ambush there.
    pi = learner.view(*EVERON).arm_weights([A_LONGHILL, B_LONGHILL], 1)
    assert pi[A_LONGHILL] > pi[B_LONGHILL]
    for seq in range(9, 64):
        episode(learner, seq, theme=A_LEMOULE, posts=win, band_peak=1)
    cell = store.learning()["draws"]["us_north"]["factors"]["flavour"]["screening_line"]
    assert cell[0] == 32 * L.N_UNIT                                               # halved when it reached 64 plays


def test_anti_collapse_doubles_the_temperature_until_the_share_falls():
    learner, store = make()
    for seq in range(12):
        episode(learner, seq, theme=A_LEMOULE)
    rec = store.learning()["draws"]["us_north"]
    assert rec["collapse"] == A_LEMOULE and rec["recent"].count(A_LEMOULE) == 12
    others = [A_LONGHILL, B_LONGHILL, B_LEMOULE]
    flat = [r["pi"] for r in learner.view(*EVERON).arm_table(others, 1)]
    learner._context("everon", "ai_war_everon").draw("us_north")["collapse"] = ""
    sharp = [r["pi"] for r in learner.view(*EVERON).arm_table(others, 1)]
    learner._context("everon", "ai_war_everon").draw("us_north")["collapse"] = A_LEMOULE
    assert max(flat) - min(flat) < max(sharp) - min(sharp)                         # doubled temperature: flatter
    for seq in range(12, 15):
        episode(learner, seq, theme=B_LONGHILL)
    assert store.learning()["draws"]["us_north"]["collapse"] == A_LEMOULE         # 12 of 15 still at 60 % or more
    for seq in range(15, 23):
        episode(learner, seq, theme=B_LONGHILL)
    assert store.learning()["draws"]["us_north"]["collapse"] == ""               # A has 9 of the last 20, B 11


def test_scores_marginalise_over_the_population_prior_of_the_utc_bucket():
    learner, store = make()
    win = (post(contact_s=200, latch="KH", state="cleared", clear_s=40, alive=0),)
    for seq in range(10):                                  # A plays well only for large groups (band 3) in bucket 2
        episode(learner, seq, theme=A_LEMOULE, posts=win, band_peak=3, peak_deployed=20, utc_bucket=2,
                objective_state="completed")
        episode(learner, 100 + seq, theme=A_LEMOULE, posts=(), band_peak=0, peak_deployed=1, utc_bucket=0,
                deployed_s=0)
    episode(learner, 500, theme=B_LONGHILL, utc_bucket=1)                      # A is eligible again
    population = store.learning()["population"]
    assert population["2"] == [0, 0, 0, 10] and population["0"] == [10, 0, 0, 0]
    assert learner.population_prior("everon", "ai_war_everon", 2) == (0, 0, 0, ONE)
    assert learner.population_prior("everon", "ai_war_everon", 3) == (256, 256, 256, 256)
    view = learner.view(*EVERON)
    large = {r["arm"]: r["score"] for r in view.arm_table([A_LEMOULE, B_LONGHILL], 2)}
    solo = {r["arm"]: r["score"] for r in view.arm_table([A_LEMOULE, B_LONGHILL], 0)}
    assert large[A_LEMOULE] > solo[A_LEMOULE]


def test_a_forced_theme_takes_the_next_episode_and_counts_as_operator():
    learner, store = make()
    learner.view(*EVERON)
    assert learner.action({"action": "force_theme", "theme": B_LONGHILL})["ok"]
    pi = learner.view(*EVERON).arm_weights(ARMS, 0)
    assert pi[B_LONGHILL] == ONE and sum(pi.values()) == ONE
    learner.log_decision({"terrain": "everon", "scenario": "ai_war_everon", "draw": "us_north", "session_id": SESSION,
                          "seq": 0, "arm": {"chosen": B_LONGHILL, "factors": ["ambush_country", "longhill", ""]}})
    assert learner.view(*EVERON).forced_theme() == ""
    result = episode(learner, 0, theme=B_LONGHILL, posts=(post(contact_s=200, latch="C"),))
    assert result["source"] == "operator" and not result["arm_updated"] and result["sites_updated"]


@pytest.mark.parametrize("source", ["fallback", "model", "operator"])
def test_other_sources_update_sites_only(source):
    learner, store = make()
    result = episode(learner, 0, posts=(post(contact_s=200, latch="C"),), source=source)
    assert result["sites_updated"] and not result["arm_updated"]
    rec = store.learning()["draws"]["us_north"]
    assert rec["arms"] == {} and rec["factors"]["flavour"] == {}
    assert rec["sites"][SITE]["roles"]["roadblock"][L.R_CONTACTED] == 1


# ── Level B: sites, bins, reliability, quarantine ──

def test_contact_credit_blames_unreached_axes_a_quarter():
    learner, store = make()
    reached = post(contact_s=300, latch="C")                                          # LeMoule axis, contacted
    same_axis = post(row="r02", site_id="cand_1721_5672")                             # LeMoule, never contacted
    other_axis = post(row="r03", site_id="cand_2482_6091")                            # LongHill, nobody went there
    episode(learner, 0, posts=(reached, same_axis, other_axis))
    sites = store.learning()["draws"]["us_north"]["sites"]
    atlas = load_atlas("everon")
    assert atlas.by_wire_id("cand_1721_5672").info("us_north").axis == "LeMoule"
    assert atlas.by_wire_id("cand_2482_6091").info("us_north").axis == "LongHill"
    assert sites[SITE]["roles"]["roadblock"][L.R_SEEDED] == 4
    assert sites["cand_1721_5672"]["roles"]["roadblock"][L.R_SEEDED] == 4
    assert sites["cand_2482_6091"]["roles"]["roadblock"][L.R_SEEDED] == 1
    view = learner.view(*EVERON)
    prior = make()[0].view(*EVERON)
    drop_unreached = prior.site_value("cand_2482_6091", "roadblock") - view.site_value("cand_2482_6091", "roadblock")
    drop_reached = prior.site_value("cand_1721_5672", "roadblock") - view.site_value("cand_1721_5672", "roadblock")
    assert 0 <= drop_unreached < drop_reached


def test_contact_time_buckets_and_pace():
    learner, store = make()
    for seq, contact in enumerate((100, 200, 400, 700, 1300)):
        episode(learner, seq, posts=(post(contact_s=contact, latch="C"),))
    episode(learner, 5, posts=(post(),))
    role = store.learning()["draws"]["us_north"]["sites"][SITE]["roles"]["roadblock"]
    assert role[L.R_HIST:L.R_HIST + 6] == [1, 1, 1, 1, 1, 1]
    assert role[L.R_CONTACTED] == 5 and role[L.R_NEVER] == 1


def test_chainage_bin_records_for_corridor_candidates():
    learner, store = make()
    atlas = load_atlas("everon")
    site = atlas.by_wire_id(CORRIDOR)
    assert site.corridor and site.chainage_bin("us_north") == 12
    episode(learner, 0, posts=(post(site_id=CORRIDOR, contact_s=500, latch="H", state="engaged"),))
    bins = store.learning()["draws"]["us_north"]["bins"]
    assert bins["LeMoule:12"]["roles"]["roadblock"][L.R_CONTACTED] == 1
    view = learner.view(*EVERON)
    assert view.bin_value("LeMoule", 12, "roadblock") > view.bin_value("LeMoule", 13, "roadblock")
    assert view.bin_last_used("LeMoule", 12) == 1 and view.bin_last_used("LeMoule", 13) == L.NEVER
    learner.bind_session(SESSION, *EVERON)
    learner.record_outcomes(SESSION, [outcome(1, site_id=CORRIDOR, result="lost_unseen", restores=1)])
    role = store.learning()["draws"]["us_north"]["bins"]["LeMoule:12"]["roles"]["roadblock"]
    assert (role[L.R_LOST], role[L.R_RESTORED]) == (1, 1)                         # the same counters as a site


def test_pooled_reliability_counts_injury_seeds_across_draws_and_scenarios():
    store = Store()
    learner, _ = make(store=store)
    learner.bind_session(SESSION, "everon", "ai_war_everon", "us_north")
    learner.record_outcomes(SESSION, [outcome(1, heals=1), outcome(2, result="lost_unseen", alive_s=800, blood_min=0)])
    other = "core_relay_0000000001"
    learner.bind_session(other, "everon", "relay_rush", "us_south")
    learner.record_outcomes(other, [outcome(1, treated=1)])
    rel = learner.view("everon", "ai_war_everon", "us_south").reliability(SITE_ATLAS)
    # seeded 3, lost unseen 1, injury seeds 3 (heal, blood 0, treatment), and the first two were consecutive
    # injury seeds in one scenario, which is a site hazard: 1 - (1 + 2 * 1 + 0.5 * 3) / 7
    assert rel == (ONE * 7 - ONE - 2 * ONE - 3 * 512) // 7
    assert learner.view("everon", "relay_rush", "us_north").reliability(SITE_ATLAS) == rel


@pytest.mark.parametrize("reason", sorted(L.STATIC_REASONS))
def test_every_static_rejection_quarantines_while_the_census_digest_holds(reason):
    learner, _ = make()
    verdict = dict(site_id=SITE, kind="probe", reason=reason, use="post")
    learner.record_verdicts("everon", "ai_war_everon", "us_north", [verdict], 1234)
    view = learner.view(*EVERON)
    assert view.quarantined(SITE) and view.quarantined_for(SITE, "post") == reason
    learner.record_verdicts("everon", "ai_war_everon", "us_north", [], 5678)
    assert not view.quarantined(SITE)


@pytest.mark.parametrize("reason", ["players_near", "start_ring", "budget", "engine_budget", "base_owned",
                                    "side_operation", "keep_clear", "tombstoned", "hostile_ai_near", "hostile_cap", "fps"])
def test_situational_rejections_are_counted_without_penalty(reason):
    learner, store = make()
    learner.record_verdicts("everon", "ai_war_everon", "us_north",
                            [dict(site_id=SITE, kind="probe", reason=reason, use="post")], 1234)
    learner.flush()
    assert not learner.view(*EVERON).quarantined(SITE)
    assert store.learning()["draws"]["us_north"]["sites"][SITE]["r"] == {reason: 1}


def test_a_hold_rejection_does_not_quarantine_the_site_for_posts():
    learner, _ = make()
    learner.record_verdicts("everon", "ai_war_everon", "us_north",
                            [dict(site_id=SITE, kind="probe", reason="hold_ring", use="hold")], 99)
    view = learner.view(*EVERON)
    assert not view.quarantined(SITE) and view.quarantined_for(SITE, "hold") == "hold_ring"


def _hazard_episode(learner, seq, *, hazard: bool):
    reason = "site_hazard" if hazard else ""
    return episode(learner, seq, posts=(post(state="retired" if hazard else "ready", reason=reason),),
                   first_deploy_s=-1, peak_deployed=0)


def test_site_hazard_quarantine_probation_and_atlas_digest():
    atlas = load_atlas("everon")

    class Shifted:                       # the same atlas under a new digest (a new atlas build)
        def __init__(self, inner, digest):
            self._inner, self.digest = inner, digest

        def __getattr__(self, name):
            return getattr(self._inner, name)

    store = Store()
    learner, _ = make(store=store)
    view = learner.view(*EVERON)
    _hazard_episode(learner, 0, hazard=True)
    assert view.quarantined(SITE)
    for seq in range(1, 20):
        _hazard_episode(learner, seq, hazard=False)
    assert view.quarantined(SITE)                                       # 20 episodes from the hazard
    _hazard_episode(learner, 20, hazard=False)
    assert not view.quarantined(SITE)                                   # probation: one use allowed
    learner.bind_session(SESSION, *EVERON)
    learner.record_outcomes(SESSION, [outcome(1, episode=21)])
    assert view.quarantined(SITE)                                       # the probation use is in progress
    _hazard_episode(learner, 21, hazard=False)
    assert not view.quarantined(SITE)                                   # it passed
    _hazard_episode(learner, 22, hazard=True)                           # a second hazard: until the atlas changes
    for seq in range(23, 60):
        _hazard_episode(learner, seq, hazard=False)
    assert view.quarantined(SITE)
    same = OpeningLearner(Path("state"), store.read, store.write, mode="on", atlas_loader=lambda t: atlas)
    assert same.view(*EVERON).quarantined(SITE)
    changed = OpeningLearner(Path("state"), store.read, store.write, mode="on",
                             atlas_loader=lambda t: Shifted(atlas, "f" * 64))
    assert not changed.view(*EVERON).quarantined(SITE)


def test_two_consecutive_injury_seeds_quarantine_a_site_that_never_loses_a_group():
    learner, _ = make()
    learner.bind_session(SESSION, *EVERON)
    view = learner.view(*EVERON)
    learner.record_outcomes(SESSION, [outcome(1, heals=1), outcome(2), outcome(3, treated=1)])
    assert not view.quarantined(SITE)                     # injury, clean, injury: not consecutive
    learner.record_outcomes(SESSION, [outcome(4, blood_min=60)])
    assert view.quarantined(SITE)


def test_retired_outcome_is_not_evidence_of_a_site_hazard_without_the_post_reason():
    learner, store = make()
    learner.bind_session(SESSION, *EVERON)
    learner.record_outcomes(SESSION, [outcome(1, result="retired", alive_s=-1)])
    assert not learner.view(*EVERON).quarantined(SITE)
    assert SITE_ATLAS not in store.learning()["reliability"]
    episode(learner, 0, posts=(post(state="retired", reason="site_hazard"),), first_deploy_s=-1, peak_deployed=0)
    assert store.learning()["reliability"][SITE_ATLAS][L.L_HAZARD] == 1


def test_an_episode_fed_through_outcomes_and_close_counts_each_fact_once():
    learner, store = make()
    learner.bind_session(SESSION, *EVERON)
    learner.record_outcomes(SESSION, [outcome(1, result="cleared", latch="KH", contact_s=200, clear_s=30, alive_s=230,
                                              heals=1, kills_player=1)])
    learner.record_outcomes(SESSION, [outcome(1, result="cleared", latch="KH", contact_s=200, clear_s=30, alive_s=230,
                                              heals=1, kills_player=1)])                     # Core re-sends it
    episode(learner, 0, posts=(post(contact_s=200, latch="KH", state="cleared", clear_s=30, alive=0, kills_player=1),))
    state = store.learning()
    rel = state["reliability"][SITE_ATLAS]
    assert (rel[L.L_SEEDED], rel[L.L_INJURY]) == (1, 1)
    role = state["draws"]["us_north"]["sites"][SITE]["roles"]["roadblock"]
    assert (role[L.R_SEEDED], role[L.R_CONTACTED], role[L.R_CLEARED]) == (4, 1, 1)


def test_duplicate_outcome_inside_one_batch_does_not_create_a_second_injury():
    learner, store = make()
    learner.bind_session(SESSION, *EVERON)
    row = outcome(1, heals=1)
    assert learner.record_outcomes(SESSION, [row, row]) == 1
    rel = store.learning()["reliability"][SITE_ATLAS]
    assert (rel[L.L_SEEDED], rel[L.L_INJURY], rel[L.L_HAZARD]) == (1, 1, 0)
    assert not learner.view(*EVERON).quarantined(SITE)


def test_last_used_tripwires_and_contact_only_memories():
    learner, _ = make()
    frame = {"terrain": "everon", "scenario": "ai_war_everon", "draw": "us_north", "session_id": SESSION, "seq": 0,
             "arm": {"chosen": A_LEMOULE}, "rows": [{"row": "r01", "tier": 0, "beat": "tripwire", "role": "roadblock",
                                                    "site_id": SITE, "force": "sentry_team"}]}
    for seq in range(2):
        learner.log_decision({**frame, "seq": seq})
        episode(learner, seq, posts=(post(contact_s=300, latch="C"), post(row="r02", site_id="cand_2482_6091", latch="C")))
    view = learner.view(*EVERON)
    assert view.last_tripwires() == (SITE, SITE)
    assert view.last_contact_only() == (SITE, "cand_2482_6091")
    assert view.last_used(SITE) == 1 and view.last_used("cand_9999_9999") == L.NEVER


# ── Governor ──

def test_the_governor_steps_down_only_on_multi_episode_evidence_and_recovers():
    learner, _ = make()
    view = learner.view(*EVERON)
    lethal = dict(band_peak=1, peak_deployed=2, player_downs=6)
    calm = dict(band_peak=1, peak_deployed=2, player_downs=1)
    episode(learner, 0, **lethal)
    episode(learner, 1, **calm)
    assert view.budget_factor(1) == ONE                        # one bad episode among calm ones is not evidence
    episode(learner, 2, **lethal)
    assert view.budget_factor(1) == 768                        # 3 episodes with a mean above 1.0 per player
    for seq in range(3, 6):
        episode(learner, seq, **lethal)
    assert view.budget_factor(1) == 512 and view.budget_factor(0) == ONE
    for seq in range(6, 9):
        episode(learner, seq, **lethal)
    assert view.budget_factor(1) == 512                        # the floor
    for seq in range(9, 19):
        episode(learner, seq, **calm)
    assert view.budget_factor(1) == 768                        # back up one level after 10 calm episodes
    for seq in range(19, 29):
        episode(learner, seq, **calm)
    assert view.budget_factor(1) == ONE


# ── Outcome marks and persistence ──

def test_the_outcome_mark_is_durable_and_a_failed_write_keeps_the_old_one():
    learner, store = make()
    learner.bind_session(SESSION, *EVERON)
    assert learner.record_outcomes(SESSION, [outcome(1), outcome(2, result="lost_unseen")]) == 2
    store.fail_write = True
    assert learner.record_outcomes(SESSION, [outcome(3, result="lost_unseen")]) == 2
    assert learner.summary("everon", "ai_war_everon")["store"] == "unavailable"
    store.fail_write = False
    assert learner.record_outcomes(SESSION, [outcome(3, result="lost_unseen")]) == 3
    assert store.learning()["reliability"][SITE_ATLAS][L.L_LOST] == 2           # the re-send was not counted twice
    assert learner.record_outcomes(SESSION, [outcome(2), outcome(3)]) == 3


def test_unknown_results_advance_the_mark_and_unbound_sessions_are_not_acknowledged():
    learner, store = make()
    assert learner.record_outcomes(SESSION, [outcome(1)]) == 0                  # no context known: not filed
    learner.bind_session(SESSION, *EVERON)
    odd = outcome(1, result="something_new")
    assert learner.record_outcomes(SESSION, [odd]) == 1
    assert SITE_ATLAS not in store.learning()["reliability"]
    raw_key = [k for k in store.learning()["hw"]]
    assert raw_key and all(re.match(r"^s[0-9a-f]{12}$", k) for k in raw_key)     # only a hash of the session id


def test_frozen_and_off_modes_still_advance_the_mark():
    frozen, store = make("frozen")
    frozen.bind_session(SESSION, *EVERON)
    assert frozen.record_outcomes(SESSION, [outcome(1, result="lost_unseen")]) == 1
    assert store.learning()["reliability"][SITE_ATLAS][L.L_LOST] == 1           # safety facts still move
    assert store.learning()["draws"].get("us_north", {}).get("sites", {}) == {}
    off, off_store = make("off")
    off.bind_session(SESSION, *EVERON)
    assert off.record_outcomes(SESSION, [outcome(5)]) == 5
    assert off_store.files == {} and off_store.writes == 0


def test_frozen_learning_keeps_statistics_but_safety_records_move():
    learner, store = make()
    learner.view(*EVERON)
    learner.action({"action": "freeze"})
    before = store.learning()["draws"]
    episode(learner, 0, posts=(post(contact_s=200, latch="KH", state="cleared", alive=0),), player_downs=9)
    episode(learner, 1, player_downs=9)
    episode(learner, 2, player_downs=9)
    after = store.learning()
    assert after["draws"]["us_north"]["factors"] == {"flavour": {}, "axis": {}, "objective": {}}
    assert after["draws"]["us_north"]["sites"] == {}
    assert learner.view(*EVERON).budget_factor(1) == 768
    assert learner.summary("everon", "ai_war_everon")["mode"] == "frozen"
    learner.action({"action": "unfreeze"})
    assert learner.summary("everon", "ai_war_everon")["mode"] == "on"
    pinned, _ = make("frozen")
    pinned.view(*EVERON)
    with pytest.raises(LearnerError) as error:
        pinned.action({"action": "unfreeze"})
    assert error.value.status == 409


def test_off_mode_plans_from_priors_and_touches_nothing():
    learner, store = make("off")
    view = learner.view(*EVERON)
    pi = view.arm_weights(ARMS, 0)
    assert sum(pi.values()) == ONE
    assert view.reliability(SITE_ATLAS) == ONE and view.budget_factor(2) == ONE and not view.quarantined(SITE)
    assert episode(learner, 0, posts=(post(contact_s=200, latch="C"),))["arm_updated"] is False
    learner.record_verdicts("everon", "ai_war_everon", "us_north", [dict(site_id=SITE, kind="probe", reason="not_dry")], 1)
    learner.log_decision({"terrain": "everon", "scenario": "ai_war_everon", "draw": "us_north", "arm": {"chosen": A_LEMOULE}})
    learner.flush()
    assert store.files == {}
    with pytest.raises(LearnerError):
        learner.action({"action": "ban", "site_id": SITE})


def _sequence(learner):
    learner.bind_session(SESSION, *EVERON)
    learner.record_verdicts("everon", "ai_war_everon", "us_north",
                            [dict(site_id=SITE, kind="probe", reason=""), dict(site_id="cand_1721_5672", kind="probe",
                                                                            reason="not_dry")], 4242)
    for seq in range(6):
        learner.log_decision({"terrain": "everon", "scenario": "ai_war_everon", "draw": "us_north", "session_id": SESSION,
                              "seq": seq, "utc_bucket": seq % 4, "arm": {"chosen": ARMS[seq % 4]}})
        learner.record_outcomes(SESSION, [outcome(seq + 1, episode=seq, heals=seq % 2)])
        episode(learner, seq, theme=ARMS[seq % 4], posts=(post(contact_s=100 + 60 * seq, latch="C"),))
    learner.record_route("everon", "ai_war_everon", "sawmill_resupply", "started")
    learner.record_route("everon", "ai_war_everon", "sawmill_resupply", "completed")
    learner.flush()


def test_the_state_files_round_trip_byte_identical_for_an_identical_sequence(tmp_path):
    from server import _read_state_json, _write_state_json
    one = OpeningLearner(tmp_path / "a", _read_state_json, _write_state_json, mode="on")
    two = OpeningLearner(tmp_path / "b", _read_state_json, _write_state_json, mode="on")
    _sequence(one)
    _sequence(two)
    for name in ("learning-everon-ai_war_everon.json", "frames-everon-ai_war_everon.json"):
        assert (tmp_path / "a" / "opening_state" / name).read_bytes() == (tmp_path / "b" / "opening_state" / name).read_bytes()
    again = OpeningLearner(tmp_path / "a", _read_state_json, _write_state_json, mode="on")
    view, other = again.view(*EVERON), one.view(*EVERON)
    assert view.arm_weights(ARMS, 2) == other.arm_weights(ARMS, 2)
    assert view.site_value(SITE, "roadblock") == other.site_value(SITE, "roadblock")
    assert view.quarantined("cand_1721_5672")


@pytest.mark.parametrize("content", [b"{not json", b'{"kind": "aiwar.opening_learning", "schema_version": 99}',
                                     b'{"kind": "aiwar.opening_learning", "schema_version": 1, "terrain": "everon", '
                                     b'"scenario": "ai_war_everon", "draws": {"us_north": {"sites": {"x_y_z": 5}}}}'])
def test_a_corrupt_or_unknown_file_is_never_overwritten(tmp_path, content):
    from server import _read_state_json, _write_state_json
    path = tmp_path / "opening_state" / "learning-everon-ai_war_everon.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(content)
    learner = OpeningLearner(tmp_path, _read_state_json, _write_state_json, mode="on")
    view = learner.view(*EVERON)
    assert sum(view.arm_weights(ARMS, 0).values()) == ONE                    # runs from priors
    learner.bind_session(SESSION, *EVERON)
    assert learner.record_outcomes(SESSION, [outcome(1)]) == 0                # never ack an unwritten row
    episode(learner, 0, posts=(post(contact_s=100, latch="C"),))
    learner.flush()
    assert path.read_bytes() == content
    assert learner.summary("everon", "ai_war_everon")["store"] == "corrupt"


def test_reset_learning_needs_the_terrain_id_and_api_reset_has_nothing_to_clear():
    learner, store = make()
    _sequence(learner)
    assert not hasattr(learner, "reset")                    # POST /api/reset clears live observation only
    reloaded = OpeningLearner(Path("state"), store.read, store.write, mode="on")
    assert reloaded.summary("everon", "ai_war_everon")["episodes_closed"] == 6
    with pytest.raises(LearnerError) as error:
        learner.action({"action": "reset", "terrain_id": "everon", "scenario_id": "ai_war_everon", "confirm": "arland"})
    assert error.value.status == 409
    learner.action({"action": "ban", "site_id": SITE})
    assert learner.action({"action": "reset", "terrain_id": "everon", "scenario_id": "ai_war_everon",
                           "confirm": "everon"})["ok"]
    state = store.learning()
    assert state["episodes"] == 0 and state["draws"] == {} and state["bans"] == [SITE] and state["hw"]


def test_operator_actions_ban_pin_and_context():
    learner, _ = make()
    with pytest.raises(LearnerError) as error:
        learner.action({"action": "ban", "site_id": SITE})
    assert error.value.status == 409                         # no context yet
    view = learner.view(*EVERON)
    learner.action({"action": "ban", "site_id": SITE})
    learner.action({"action": "pin", "site_id": "cand_2482_6091"})
    assert view.bans() == (SITE,) and view.pins() == ("cand_2482_6091",)
    learner.action({"action": "pin", "site_id": SITE})
    assert view.bans() == () and view.pins() == (SITE, "cand_2482_6091")
    for bad in ({"action": "restore", "site_id": SITE}, {"action": "ban", "site_id": "Bad Id"}, "nope"):
        with pytest.raises(LearnerError):
            learner.action(bad)


# ── Bounds, privacy and the export ──

def test_worst_case_learning_store_stays_under_900_kb():
    atlas = load_atlas("everon")
    learner, store = make()
    ctx = learner._context("everon", "ai_war_everon")
    full = [65535] * L.ROLE_LEN
    for draw in ("us_north", "us_south"):
        rec = ctx.draw(draw)
        for site in atlas.all_sites():
            rec["sites"][site.wire_id] = {"u": 65535, "p": 65535, "r": {r: 65535 for r in sorted(L.STATIC_REASONS)},
                                          "roles": {role: list(full) for role in ("roadblock", "guard_post",
                                                                                  "observation_post", "ambush", "reserve",
                                                                                  "patrol", "garrison", "utility_vehicle")}}
        for axis in atlas.axes(draw):
            for number in range(26):
                rec["bins"][f"{axis.id}:{number}"] = {"u": 65535, "roles": {r: list(full) for r in ("roadblock", "ambush",
                                                                                                     "observation_post")}}
        for kind in L.FACTOR_KINDS:
            for i in range(32):
                rec["factors"][kind][f"value_{i:02d}"] = [1023, -(1 << 20), [1023] * 4, [-(1 << 20)] * 4, 65535]
        for i in range(4 * L.MAX_ARMS):
            rec["arms"][f"arm_{i:02d}_" + "x" * 30] = [65535, 65535, 65535, "f" * 20, "a" * 20, "o" * 20, 717]
    for site in atlas.all_sites():
        ctx.state["reliability"][site.id] = [65535] * 8 + ["f" * 16]
    ctx.state["history"] = [{"g": 65535, "draw": "us_north", "arm": "x" * 40, "band": 3, "peak": 256, "source": "fallback",
                             "pi": 1024, "obs": "episode", "E": 1024, "P": 1024, "C": 1024, "R": 1024, "O": 1024,
                             "Q": 1024, "r": 1024}] * L.HISTORY_MAX
    assert learner._save(ctx)
    size = len(store.files[str(Path("state") / "opening_state" / "learning-everon-ai_war_everon.json")].encode())
    assert size < L.STORE_LIMIT_BYTES
    assert learner.summary("everon", "ai_war_everon")["store_pressure"] is True


def test_worst_case_frames_file_stays_under_900_kb_and_keeps_the_newest():
    learner, store = make()
    learner.view(*EVERON)
    for n in range(L.FRAMES_MAX):
        def sid(i):
            return f"site_{n:03d}_{i:03d}_" + "z" * 26
        learner.log_decision({
            "terrain": "everon", "scenario": "ai_war_everon", "draw": "us_north", "session_id": SESSION, "seq": n,
            "plan_id": "f" * 32, "episode_kind": "opening", "utc_bucket": 3, "match_seed": [SESSION, n],
            "attempt": 8, "signature": "s" * 128,
            "arm": {"chosen": "a" * 40, "factors": ["f" * 18, "a" * 20, "o" * 40], "m0": 717,
                    "eligible": [[f"arm_{i:02d}_" + "x" * 33, -(1 << 20), 1024] for i in range(16)],
                    "parts": [[SESSION, n], ["everon", "ai_war_everon", "us_north"], "arm", 0, 8]},
            "slots": [{"row": f"r{s:02d}", "beat": "tripwire", "tier": 3, "role": "observation_post",
                       "parts": [[SESSION, n], ["everon", "ai_war_everon", "us_north"], "slot", s, 8],
                       "candidates": [[sid(s * 16 + i), -(1 << 24), (1 << 53) - 1, (1 << 53) - 1] for i in range(16)],
                       "rest": (1 << 53) - 1, "chosen": sid(s * 16)} for s in range(24)],
            "rows": [{"row": f"r{s:02d}", "tier": 3, "beat": "tripwire", "role": "observation_post", "site_id": sid(s * 16),
                      "force": "light_fire_team"} for s in range(24)]})
    raw = store.files[str(Path("state") / "opening_state" / "frames-everon-ai_war_everon.json")]
    assert len(raw.encode()) < L.FRAMES_LIMIT_BYTES
    doc = json.loads(raw)
    assert doc["frames"][-1]["seq"] == L.FRAMES_MAX - 1 and len(doc["frames"]) < L.FRAMES_MAX
    assert all(sum(len(s["c"]) for s in f["slots"]) <= L.FRAME_ENTRIES_MAX for f in doc["frames"])
    assert all(len(f["slots"]) == 24 and not f["truncated"] for f in doc["frames"])


def test_oversized_non_evictable_data_is_not_written_as_a_valid_snapshot():
    learner, store = make()
    ctx = learner._context(*EVERON[:2])
    for n in range(21_000):
        ctx.state["reliability"][f"record_{n:06d}"] = [65535] * 8 + ["a" * 16]
    assert not learner._save(ctx)
    assert not store.files
    assert ctx.store == "unavailable" and ctx.state["store_pressure"]


def test_corrupt_frames_and_governor_are_never_overwritten():
    learner, store = make()
    _sequence(learner)
    prefix = Path("state") / "opening_state"
    learning_file = str(prefix / "learning-everon-ai_war_everon.json")
    frames_file = str(prefix / "frames-everon-ai_war_everon.json")
    learning = store.learning()
    learning["draws"]["us_north"]["governor"]["1"] = [99, [], 0]
    frames = json.loads(store.files[frames_file])
    frames["frames"][0]["rows"].append(["r01", 0, "tripwire", "roadblock", -1, "sentry_team"])
    originals = {learning_file: json.dumps(learning), frames_file: json.dumps(frames)}
    store.files.update(originals)
    reopened, _ = make(store=store)
    assert reopened.view(*EVERON).budget_factor(1) == ONE
    episode(reopened, 10)
    reopened.log_decision({"terrain": EVERON[0], "scenario": EVERON[1], "draw": EVERON[2], "seq": 11})
    reopened.flush()
    assert store.files == originals


def test_log_decision_does_not_persist_untyped_seed_or_raw_hash_parts():
    learner, store = make()
    frame = {"terrain": EVERON[0], "scenario": EVERON[1], "draw": EVERON[2], "session_id": SESSION, "seq": 1,
             "match_seed": ["PersonInASeed", 1], "signature": "player_position", "arm": {"chosen": A_LEMOULE,
             "parts": [[SESSION, 1], list(EVERON), "arm", 0, 0, "PersonInHash"]}}
    learner.log_decision(frame)
    raw = next(iter(store.files.values()))
    persisted = json.loads(raw)["frames"][0]
    assert persisted["seed"] == [] and "parts" not in persisted["arm"] and not persisted["sig"]
    assert "PersonIn" not in raw and "player_position" not in raw


PLAYERISH = re.compile(r"player|steam|uid|guid|identity|platform|name|position|coord|^x$|^y$|^z$|^pos$", re.I)
TIMEISH = re.compile(r"^(ub|utc|utc_bucket|bucket|at|time|ts|day|hour|unix|written)$")


def _walk(value, path=()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield path + (key,), key
            yield from _walk(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _walk(item, path + (index,))
    else:
        yield path, value


def test_schema_guard_no_player_identifier_name_or_position_and_no_time_per_episode():
    store = Store()
    learner = OpeningLearner(Path("state"), store.read, store.write, mode="on")
    world = sim.World(seed=11, players=(1, 3), exit_bias=(("LongHill", 3),), session_every=5)
    sim.run(learner, world, 14)
    learner.flush()
    learning = store.learning()
    frames = json.loads(store.files[str(Path("state") / "opening_state" / "frames-everon-ai_war_everon.json")])
    for doc in (learning, frames):
        for path, item in _walk(doc):
            if isinstance(item, str):
                assert not PLAYERISH.search(item), path
                assert not re.search(r"76561\d{12}", item), path            # a Steam id shape
            assert not isinstance(item, float), path                         # no coordinates anywhere
    assert "core_sim" not in json.dumps(learning)                            # session ids only as hashes
    for entry in learning["history"]:
        assert not any(TIMEISH.match(key) for key in entry), entry


def test_the_export_carries_aggregates_only_and_the_evaluator_accepts_it():
    import evaluate_opening_policy as evaluator
    learner, _ = make()
    _sequence(learner)
    export = learner.action({"action": "export"})["export"]
    assert "history" not in export and "hw" not in export and "closed" not in export
    assert export["frames"]["frames"] and export["kind"] == L.KIND_EXPORT
    loaded = evaluator.load_export(json.loads(json.dumps(export)))
    assert loaded["terrain"] == "everon"


def test_loader_only_exempts_well_typed_plan_digests_from_long_number_filter():
    import evaluate_opening_policy as evaluator
    store = Store()
    learner = OpeningLearner(Path("state"), store.read, store.write, mode="on")
    sim.run(learner, sim.World(seed=5), 2)
    learner.flush()
    doc = json.loads(store.files[str(Path("state") / "opening_state" / "frames-everon-ai_war_everon.json")])
    frame = doc["frames"][0]
    digest = "abcdef123456789012345678abcdefff"
    frame["plan_digest"] = digest
    assert evaluator.load_frames(doc)[2][0]["plan_digest"] == digest
    for invalid in (digest[:-1], digest + "a", "z" + digest[1:]):
        frame["plan_digest"] = invalid
        with pytest.raises(ValueError, match="Unexpected text"):
            evaluator.load_frames(doc)
    frame["plan_digest"] = digest
    frame["draw"] = "12345678901234567"  # still forbidden in general text
    with pytest.raises(ValueError, match="Unexpected text"):
        evaluator.load_frames(doc)


def test_replay_recomputes_every_draw_from_the_stored_weights():
    import evaluate_opening_policy as evaluator
    store = Store()
    learner = OpeningLearner(Path("state"), store.read, store.write, mode="on")
    sim.run(learner, sim.World(seed=5, exit_bias=(("LongHill", 4),)), 12)
    learner.flush()
    doc = json.loads(store.files[str(Path("state") / "opening_state" / "frames-everon-ai_war_everon.json")])
    _, _, frames = evaluator.load_frames(doc)
    report = evaluator.replay(frames)
    assert report["frames"] == 12 and report["mismatches"] == 0
    tampered = json.loads(json.dumps(frames))
    slot = tampered[3]["slots"][0]
    others = [c[0] for c in slot["c"] if c[0] != slot["chosen"]]
    slot["chosen"] = others[0]
    assert evaluator.replay(tampered)["mismatches"] == 1


def test_summary_is_the_panes_read_model():
    learner, _ = make()
    _sequence(learner)
    view = learner.summary("everon", "ai_war_everon")
    draw = view["draws"][0]
    assert draw["draw"] == "base_hqnorth" and draw["draw_id"] == "us_north"
    assert all(0 <= arm["pi"] <= 1 for arm in draw["arms"]) and abs(sum(a["pi"] for a in draw["arms"]) - 1) < 0.01
    assert all(row["mdd"] == round(0.5 / (row["plays"] ** 0.5), 4) for row in draw["factors"] if row["plays"])
    assert view["quarantined"][0]["reason"] == "not_dry" and view["quarantined"][0]["scope"] == "census"
    assert view["routes"] == [{"route_id": "sawmill_resupply", "started": 1, "completed": 1, "failed": 0, "expired": 0,
                               "weight": 0.6}]
    assert all(not any(TIMEISH.match(key) for key in row) for row in view["episodes"])
    assert view["evidence_scope"] == "logged_outcomes"


def test_route_records_and_weight():
    learner, store = make()
    assert learner.route_weight("everon", "ai_war_everon", "sawmill_resupply") == 0.5
    for result in ("started", "completed", "started", "failed", "started", "expired", "started", "completed"):
        learner.record_route("everon", "ai_war_everon", "sawmill_resupply", result)
    learner.record_route("everon", "ai_war_everon", "sawmill_resupply", "nonsense")
    assert store.learning()["routes"]["sawmill_resupply"][:4] == [4, 2, 1, 1]
    assert learner.route_weight("everon", "ai_war_everon", "sawmill_resupply") == round(4 / 7, 3)


# ── The simulated environment (DESIGN.md 6.9) ──

def _run(world, episodes, *, static=False):
    store = Store()
    learner = OpeningLearner(Path("state"), store.read, store.write, mode="off" if static else "on")
    return learner, sim.run(learner, world, episodes, static=static)


def test_sim_learned_policy_reward_is_at_least_the_static_best_prior_over_300_episodes():
    world = sim.World(seed=3, players=(1, 2, 1, 3), exit_bias=(("LongHill", 6),))
    _, learned = _run(world, 300)
    _, static = _run(world, 300, static=True)
    mean = lambda rewards: sum(r for r in rewards if r is not None) / len(rewards)   # noqa: E731
    assert len(set(static.arms)) == 1
    assert mean(learned.rewards) >= mean(static.rewards)


def test_sim_planted_unstable_site_is_quarantined_within_three_episodes_and_not_chosen_while_held():
    planner = sim.StandInPlanner("everon", "ai_war_everon", "us_north")
    probe_store = Store()
    probe = OpeningLearner(Path("state"), probe_store.read, probe_store.write, mode="on")
    first = sim.run(probe, sim.World(seed=9), 1, planner=planner).plans[0][0][1]     # the first tripwire site
    world = sim.World(seed=9, unstable_site=first)
    learner, result = _run(world, 30)
    when = next(i for i, q in enumerate(result.quarantined) if q[first])
    assert when < 3
    uses = [i for i, plan in enumerate(result.plans) if any(row[1] == first for row in plan)]
    assert all(i <= when or i >= when + 1 + L.HAZARD_EPISODES for i in uses)


def test_sim_planted_unstable_site_gets_one_probation_use_then_never_again():
    planner = sim.StandInPlanner("everon", "ai_war_everon", "us_north")
    probe_store = Store()
    probe = OpeningLearner(Path("state"), probe_store.read, probe_store.write, mode="on")
    first = sim.run(probe, sim.World(seed=9), 1, planner=planner).plans[0][0][1]
    world = sim.World(seed=9, unstable_site=first)
    learner, result = _run(world, 80)
    uses = [i for i, plan in enumerate(result.plans) if any(row[1] == first for row in plan)]
    later = [i for i in uses if i > uses[0]]
    assert len(later) <= 1                                   # at most the one probation use
    assert result.quarantined[-1][first]                     # a second hazard holds it until the atlas changes


def test_sim_planted_wire_site_is_avoided_after_two_injury_seeds():
    store = Store()
    learner = OpeningLearner(Path("state"), store.read, store.write, mode="on")
    world = sim.World(seed=4, wire_site=SITE)
    learner.bind_session("core_sim0004_0000", *EVERON)
    for seq in (1, 2):                                       # the site's first two seeds both hurt their guards
        learner.record_outcomes("core_sim0004_0000", [outcome(1000 + seq, heals=1, blood_min=60)])
    result = sim.run(learner, world, 15)
    assert all(not any(row[1] == SITE for row in plan) for plan in result.plans)
    rel = store.learning()["reliability"][SITE_ATLAS]
    assert rel[L.L_LOST] == 0 and rel[L.L_INJURY] == 2 and rel[L.L_LEVEL] == 1


def test_sim_wire_site_chosen_in_play_is_avoided_after_its_second_injury_seed():
    planner = sim.StandInPlanner("everon", "ai_war_everon", "us_north")
    probe_store = Store()
    probe = OpeningLearner(Path("state"), probe_store.read, probe_store.write, mode="on")
    plans = sim.run(probe, sim.World(seed=21), 1, planner=planner).plans
    wire = plans[0][1][1]                                     # the first other-way site
    learner, result = _run(sim.World(seed=21, wire_site=wire), 60)
    uses = [i for i, plan in enumerate(result.plans) if any(row[1] == wire for row in plan)]
    assert len(uses) >= 2                                     # seed 21 plays the site twice (episodes 0 and 13)
    second = uses[1]
    assert all(i <= second or i > second + L.HAZARD_EPISODES for i in uses)
    assert result.quarantined[second][wire] and not result.quarantined[uses[0]][wire]


def test_sim_planted_lethal_theme_loses_probability_and_trips_the_governor():
    lethal = arm_id("screening_line", "LeMoule")
    world = sim.World(seed=6, players=(3,), lethal_arm=lethal, lethal_downs=3, exit_bias=(("LeMoule", 3),))
    learner, result = _run(world, 60)
    assert min(b[1] for b in result.budget) < ONE                       # the governor stepped down for band 1
    first = sum(p.get(lethal, 0) for p in result.pi[:10]) / 10
    last = sum(p.get(lethal, 0) for p in result.pi[-10:]) / 10
    assert last < first


def test_sim_bouncing_arm_loses_probability():
    bouncing = arm_id("roaming_patrols", "LeMoule")
    world = sim.World(seed=8, bounce_arm=bouncing)
    learner, result = _run(world, 60)
    first = sum(p.get(bouncing, 0) for p in result.pi[:10]) / 10
    last = sum(p.get(bouncing, 0) for p in result.pi[-10:]) / 10
    assert last < first
    state = learner.summary("everon", "ai_war_everon")
    arm = next(a for d in state["draws"] for a in d["arms"] if a["arm"] == bouncing)
    assert arm["bounces"] >= 1


def test_sim_never_places_a_row_against_the_rules_it_checks():
    world = sim.World(seed=12, unstable_site="cand_1721_5672")
    store = Store()
    learner = OpeningLearner(Path("state"), store.read, store.write, mode="on")
    learner.view(*EVERON)
    learner.action({"action": "ban", "site_id": "cand_2482_6091"})
    atlas = load_atlas("everon")
    result = sim.run(learner, world, 40, keep_episodes=True)
    bases = atlas.spawn_capable_bases()
    for index, plan in enumerate(result.plans):
        sites = [atlas.by_wire_id(site) for _, site, _ in plan]
        assert "cand_2482_6091" not in {s.wire_id for s in sites}
        for s in sites:
            info = s.info("us_north")
            assert info.straight_m >= 400 and s.wire_m >= 25 and s.native_m >= 40
            assert all((s.x - b.x) ** 2 + (s.z - b.z) ** 2 >= 300.0 ** 2 for b in bases)
        for a in sites:
            for b in sites:
                if a is not b:
                    assert (a.x - b.x) ** 2 + (a.z - b.z) ** 2 >= 300.0 ** 2
        if index and result.quarantined[index - 1].get("cand_1721_5672"):
            assert "cand_1721_5672" not in {s.wire_id for s in sites}


def test_learner_to_sampler_path_is_byte_identical_under_two_hash_seeds():
    code = "import sys; sys.path.insert(0, 'tests'); import sim_opening_env as s; print(s.digest_run(16, 7))"
    digests = []
    for seed in ("1", "987"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1"}
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                             timeout=300, check=True)
        digests.append(out.stdout.strip())
    assert digests[0] == digests[1] and len(digests[0]) == 64


def test_learner_to_planner_determinism_with_the_real_planner():
    planner = pytest.importorskip("opening_planner")
    import evaluate_opening_policy as evaluator
    code = (
        "import sys; sys.path.insert(0, 'middleware'); sys.path.insert(0, 'scripts');"
        "import json, opening_planner as p, evaluate_opening_policy as e, terrain_atlas as t;"
        "from pathlib import Path; from opening_learner import OpeningLearner;"
        "a = t.load_atlas('everon'); u, f, pol = e.seed_inputs(a, 'ai_war_everon', 'us_north', p);"
        "lr = OpeningLearner(Path('.'), e._no_read, e._no_write, mode='off');"
        "v = lr.view('everon', 'ai_war_everon', 'us_north');"
        "print(repr([p.sample_opening(a, u, f, pol, v, ('core_det_0001', i)) for i in range(8)]))")
    outputs = []
    for seed in ("1", "987"):
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1"}
        out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
                             timeout=300, check=True)
        outputs.append(out.stdout)
    assert outputs[0] == outputs[1]
    assert planner and evaluator
