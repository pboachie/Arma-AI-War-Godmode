"""Offline planner properties over the game-derived atlas, never live verdicts."""

import itertools
import json
import math
import os
import subprocess
import sys
import warnings
from dataclasses import asdict, replace
from pathlib import Path
from time import perf_counter, thread_time

import pytest

import opening_planner as planner
from opening_census import Verdict
from opening_learner import OpeningLearner, arm_id, exp2_fixed
from opening_wire import FLAG_HAZARD_PROP, WirePlan, WireRow, Zone
from terrain_atlas import Atlas, PrivateData, load_atlas


CONTEXTS = (
    ("everon", "ai_war_everon", "us_north"), ("everon", "ai_war_everon", "us_south"),
    ("everon", "relay_rush", "us_north"), ("everon", "relay_rush", "us_south"),
    ("arland", "conflict", "E"), ("arland", "conflict", "W"),
)


def verdict(site, use="post", radius=0):
    return Verdict(site.wire_id, "probe", "probe", site.x, site.y, site.z, radius, 47, "", use, 0)


def inputs(terrain="everon", scenario="ai_war_everon", draw="us_north", *, full=False):
    atlas = load_atlas(terrain)
    if scenario == "relay_rush":
        # Do not include the real game-layer private coordinates in source.
        atlas = Atlas(atlas._doc)
        zones = tuple(Zone("keep_clear", 11_000 + n * 50, 11_000, 150 if n < 10 else 15) for n in range(15))
        atlas.attach_private(scenario, PrivateData(zones))
    d = atlas.draw(draw)
    faction = "fia" if terrain == "arland" else "ussr"
    forces = {k: v[faction] for k, v in atlas.forces().items() if v[faction] is not None}
    facts = planner.Facts(terrain, scenario, draw, atlas.base(d.us_hq).game_id, atlas.base(d.enemy_hq).game_id,
                          (), {}, terrain == "arland", forces, post_faction=faction)
    tier = 3 if full else {"ai_war_everon": 2, "conflict": 1, "relay_rush": 0}[scenario]
    policy = planner.PlannerPolicy("full" if full else "maintain", tier, planner._TABLES[scenario],
                                   (14, 32, 70, 120), 44, (), (), ())
    usable = {(s.wire_id, "post"): verdict(s) for s in atlas.candidates(draw) + atlas.corridors(draw)}
    for o in atlas.objectives(draw):
        if o.kind == "hold_zone":
            s = atlas.by_wire_id(o.wire_id)
            usable[o.wire_id, "hold"] = verdict(s, "hold", o.r)
    if full:
        usable.update({(s.wire_id, "waypoint"): verdict(s, "waypoint") for s in atlas.all_sites()})
        usable.update({(s.wire_id, "vehicle"): verdict(s, "vehicle") for s in atlas.parking(draw)})
    return atlas, usable, facts, policy


class View:
    def __init__(self):
        self.previous = ""
        self.trips = ()
        self.contact = ()
        self.blocked = ()
        self.factor = 1024

    def arm_weights(self, arms, utc_bucket):
        weights = {name: 1 for name in arms if len(arms) == 1 or name != self.previous}
        return weights

    def site_value(self, wire_id, role):
        return 600

    def bin_value(self, axis, chainage_bin, role):
        return 600

    def reliability(self, atlas_site):
        return 1000

    def quarantined(self, wire_id):
        return wire_id in self.blocked

    def last_used(self, wire_id):
        return 4

    def last_tripwires(self):
        return self.trips

    def last_contact_only(self):
        return self.contact

    def budget_factor(self, band):
        return self.factor


def first_contact(atlas, facts, rows):
    rows = [r for r in rows if r.tier == 0 and r.order != "park"]
    road = lambda r: atlas.by_wire_id(r.site_id).info(facts.draw).road_m
    if facts.scenario == "relay_rush":
        return min(rows, key=lambda r: (road(r), r.site_id))
    trip = next((r for r in rows if r.beat == "tripwire"), None)
    main = [r for r in rows if atlas.by_wire_id(r.site_id).info(facts.draw).axis == atlas.draw(facts.draw).main_axis]
    return trip or min(main, key=lambda r: (road(r), r.site_id))


@pytest.mark.parametrize(("terrain", "scenario", "draw"), CONTEXTS)
def test_500_seeds_and_absolute_variety(terrain, scenario, draw):
    atlas, usable, facts, policy = inputs(terrain, scenario, draw)
    view = View()
    layouts, points = set(), []
    native_shapes = set()
    max_cpu = max_wall = 0
    for seed in range(500):
        wall, started = perf_counter(), thread_time()
        plan = planner.sample_opening(atlas, usable, facts, policy, view, ("core_properties", seed))
        max_cpu = max(max_cpu, thread_time() - started)
        max_wall = max(max_wall, perf_counter() - wall)
        assert isinstance(plan, planner.OpeningPlan) and plan.rows, (seed, plan)
        assert planner.check_plan(plan, atlas, usable, facts, policy) == [], (seed, plan)
        assert plan.soldiers == sum(facts.forces[r.force] for r in plan.rows)
        w = planner._World(atlas, usable, facts, policy)
        axes = {atlas.by_wire_id(r.site_id).info(draw).axis for r in plan.rows if r.tier == 0}
        assert len(axes & w.open) >= w.min_axes
        contact = first_contact(atlas, facts, plan.rows)
        if facts.scenario == "relay_rush":
            assert [r for r in plan.rows if r.beat == "tripwire"] == [contact]
        if seed < 50:
            layouts.add(tuple(sorted(r.site_id for r in plan.rows if r.tier == 0)))
            s = atlas.by_wire_id(contact.site_id)
            resolved = usable[contact.site_id, "post"]
            points.append((resolved.x, resolved.z))
            native_shapes.add(s.info(draw).axis)
    distance = sum(math.dist(a, b) for a, b in itertools.combinations(points, 2)) / math.comb(len(points), 2)
    target = 12 if scenario == "ai_war_everon" else 8
    status = "pass" if len(layouts) >= target and distance >= 150 else "warning"
    print(f"VARIETY {scenario}/{draw}: {status}; layouts={len(layouts)}/{target}; first_contact_m={distance:.2f}/150;"
          f" first_contact_axes={','.join(sorted(native_shapes))};"
          f" max_wall_ms={max_wall * 1000:.2f}; max_thread_cpu_ms={max_cpu * 1000:.2f}")
    if status == "warning":
        warnings.warn(f"D7 {scenario}/{draw}: {len(layouts)}/{target} layouts and {distance:.2f}/150 m. "
                      "Report the bounded first-contact windows and surviving axis candidates to the owner.")


def test_modes_draw_and_authoritative_budget_edges():
    a, u, f, p = inputs()
    sample = lambda facts=f, policy=p: planner.sample_opening(a, u, facts, policy, View(), ("core_edges", 0))
    assert sample(replace(f, draw="")).reason == "draw_unknown"
    assert sample(replace(f, draw="us_south")).reason == "draw_mismatch"
    assert sample(replace(f, restored=True)).reason == "restored_world"
    assert sample(replace(f, post_faction="fia")).constraint == "H14"
    assert sample(policy=replace(p, mode="observe")).reason == "mode_disabled"
    for policy in (replace(p, ledger_free=0), replace(p, max_rows=0), replace(p, hostile_limits=(0, 32, 70, 120))):
        plan = sample(policy=policy)
        assert isinstance(plan, planner.OpeningPlan) and not plan.rows
        assert not planner.check_plan(plan, a, u, f, policy)


def test_learner_budget_and_operator_input_never_bypass_constraints():
    a, u, f, p = inputs()
    view = View()
    plan = planner.sample_opening(a, u, f, p, view, ("core_learner", 5))
    beaten = tuple(r.site_id for r in plan.rows)
    view.blocked = beaten[:1]
    view.contact = beaten[1:2]
    view.factor = 512
    p = replace(p, bans=beaten[2:3], pins=beaten[:1])
    got = planner.sample_opening(a, u, f, p, view, ("core_learner", 6))
    assert isinstance(got, planner.OpeningPlan)
    forbidden = set(beaten[:3])
    assert all(not forbidden.intersection((r.site_id, r.alt1, r.alt2, *r.wps)) for r in got.rows)
    for band in range(p.max_tier + 1):
        assert sum(f.forces[r.force] for r in got.rows if r.tier <= band) <= p.tier_budgets[band] // 2


def test_repetition_uses_actual_learner_and_decision_replays(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from scripts.evaluate_opening_policy import replay_frame
    from opening_learner import _normalise_frame

    a, u, f, p = inputs()
    writes = []

    def missing(_):
        raise FileNotFoundError

    def write(path, doc):
        writes.append((path, doc["kind"]))
        return True

    learner = OpeningLearner(Path("."), missing, write, mode="on")
    view = learner.view(f.terrain, f.scenario, f.draw)
    previous = None
    for i in range(6):
        seed = ("core_55f81329-2115-46dc-b7cf-4b291ab11052", i)
        before = len(writes)
        plan = planner.sample_opening(a, u, f, p, view, seed)
        assert plan.theme not in ("minimal", "empty") and plan.theme != previous
        assert plan.theme == arm_id(*plan.propensity["arm"]["factors"])
        assert plan == planner.sample_opening(a, u, f, p, view, seed)
        assert len(writes) == before
        frame = {**plan.propensity, "session_id": seed[0], "seq": i, "terrain": f.terrain, "scenario": f.scenario,
                 "draw": f.draw, "signature": plan.signature, "objective_site": plan.objective_site,
                 "rows": [asdict(r) for r in plan.rows]}
        assert not replay_frame(_normalise_frame(frame))
        learner.log_decision(frame)
        previous = plan.theme
    assert all(planner.slot_weight(u) == exp2_fixed(u * 8) for u in range(-550, 1001))


def test_hash_seed_independence():
    command = (
        "import json; from dataclasses import asdict; from test_opening_planner import *; "
        "plans=[]\n"
        "for ctx in CONTEXTS:\n"
        " a,u,f,p=inputs(*ctx,full=True)\n"
        " for seed in range(8):\n"
        "  plans.append(asdict(planner.sample_opening(a,u,f,p,View(),('core_hash_test',seed))))\n"
        "print(json.dumps(plans,sort_keys=True))"
    )
    cwd = Path(__file__).resolve().parent
    outputs = [subprocess.check_output([sys.executable, "-B", "-c", command], cwd=cwd,
                                      env={**os.environ, "PYTHONHASHSEED": seed}) for seed in ("1", "987")]
    assert outputs[0] == outputs[1]
    assert all(p["rows"] for p in json.loads(outputs[0]))


def test_arland_holds_first_requires_own_verdict_and_active_starter_is_preserved():
    a, u, f, p = inputs("arland", "conflict", "E")
    probes = planner.candidate_probes(a, f, p, View(), set(), 24)
    assert probes[0].use == "hold" and probes[0].site_id == "obj_e_1716_1271"
    assert not any(q.site_id == "obj_e_1463_1163" for q in probes)
    f = replace(f, active_starter_site=probes[0].site_id)
    plan = planner.sample_opening(a, u, f, p, View(), ("core_active", 0))
    assert plan.objective_site == f.active_starter_site
    assert not any(r.beat == "tripwire" for r in plan.rows)
    u.pop((f.active_starter_site, "hold"))
    assert planner.sample_opening(a, u, f, p, View(), ("core_active", 0)).constraint == "H20"


def test_arland_native_contact_remains_on_main_axis_without_a_bald_ridge_garrison():
    a, u, f, p = inputs("arland", "conflict", "E")
    f = replace(f, active_starter_site="obj_e_1716_1271")
    v = View()
    for seed in range(40):
        plan = planner.sample_opening(a, u, f, p, v, ("core_contact", seed))
        contact = first_contact(a, f, plan.rows)
        assert contact == plan.rows[0] and contact.beat == "other_way"
        assert not any(r.beat in ("tripwire", "objective") and r.tier == 0 for r in plan.rows)
        assert not v.trips or contact.site_id != v.trips[0]
        v.trips = (contact.site_id, *v.trips[:1])


def test_probe_keys_and_patrol_waypoints_are_use_specific():
    a, u, f, p = inputs(full=True)
    p = replace(p, utility_vehicle="if_missing")
    probes = planner.candidate_probes(a, f, p, View(), set(), 512)
    keys = {(q.site_id, q.use) for q in probes}
    both = {sid for sid, use in keys if use == "post" and (sid, "waypoint") in keys}
    assert both and len(keys) == len(probes) <= 512
    sid = min(both)
    again = planner.candidate_probes(a, f, p, View(), {(sid, "post")}, 512)
    assert not any(q.site_id == sid and q.use == "post" for q in again)
    assert any(q.site_id == sid and q.use == "waypoint" for q in again)
    w = planner._World(a, u, f, p)
    _, c, wps, _ = next(iter(planner._loop_refs(w)))
    assert planner._patrol_geometry(w, c, wps)
    u.pop((wps[0], "waypoint"))
    assert not planner._patrol_geometry(planner._World(a, u, f, p), c, wps)


def test_full_solo_vehicle_uses_its_own_probe_without_requesting_patrols():
    a, u, f, p = inputs(full=True)
    p = replace(p, utility_vehicle="if_missing", max_tier=0)
    probes = planner.candidate_probes(a, f, p, View(), set(), 512)
    assert any(q.use == "vehicle" for q in probes)
    assert not any(q.use == "waypoint" for q in probes)
    plan = planner.sample_opening(a, u, f, p, View(), ("core_vehicle", 0))
    row, = [r for r in plan.rows if r.order == "park"]
    assert row.tier == 0
    del u[row.site_id, "vehicle"]
    assert "H20" in planner.check_plan(plan, a, u, f, p)


def test_live_verdict_coordinates_and_static_flags_control_the_gate():
    a, u, f, p = inputs()
    plan = planner.sample_opening(a, u, f, p, View(), ("core_relocated", 0))
    row = plan.rows[0]
    key = (row.site_id, "post")
    prior = u[key]
    hq = a.base(f.us_hq)
    u[key] = replace(prior, x=hq.x, z=hq.z, off=40)
    assert "H1" in planner.check_plan(plan, a, u, f, p)
    u[key] = replace(prior, flags=prior.flags | FLAG_HAZARD_PROP)
    assert "H20" in planner.check_plan(plan, a, u, f, p)
    u[key] = prior
    assert "H10" in planner.check_plan(plan, a, u, replace(f, side_op_sites={"sop_game": (prior.x, prior.z, 10)}), p)
    assert "H11" in planner.check_plan(plan, a, u, f, replace(p, zones=(Zone("keep_clear", prior.x, prior.z, 1),)))


def test_unmapped_live_base_has_capture_and_owned_frontier_rings():
    a, u, f, p = inputs()
    plan = planner.sample_opening(a, u, f, p, View(), ("core_frontier", 0))
    s = u[plan.rows[0].site_id, "post"]
    base = Verdict("base_review_frontier", "base", "game", s.x, s.y, s.z, 150, 8192, "", "", 0)
    f = replace(f, base_sites=(base,))
    assert "H1b" in planner.check_plan(plan, a, u, f, p)
    f = replace(f, base_owners={base.site_id: "US"})
    assert "H1" in planner.check_plan(plan, a, u, f, p)


def test_relay_rush_private_data_is_required_and_wave_band_is_refused():
    a, u, f, p = inputs("everon", "relay_rush", "us_north")
    plan = planner.sample_opening(a, u, f, p, View(), ("core_relay", 0))
    prior = u[plan.rows[0].site_id, "post"]
    a.attach_private(f.scenario, PrivateData((Zone("keep_clear", prior.x + 210, prior.z, 150),)))
    assert "H11" in planner.check_plan(plan, a, u, f, p)
    a.attach_private(f.scenario, None)
    assert planner.sample_opening(a, u, f, p, View(), ("core_relay", 0)).reason == "keep_clear_data_missing"
    assert planner.candidate_probes(a, f, p, View(), set(), 512) == []


def test_relay_private_wave_edge_checks_both_atlas_origin_and_relocated_verdict():
    a, u, f, p = inputs("everon", "relay_rush", "us_south")
    plan = planner.sample_opening(a, u, f, p, View(), ("core_relay_edge", 0))
    key = (plan.rows[0].site_id, "post")
    src = u[key]
    a.attach_private(f.scenario, PrivateData((Zone("keep_clear", src.x + 360, src.z, 151),)))
    u[key] = replace(src, x=src.x - 1, off=1)
    assert "H11" in planner.check_plan(plan, a, u, f, p)
    a.attach_private(f.scenario, PrivateData((Zone("keep_clear", src.x + 361, src.z, 150),)))
    u[key] = replace(src, x=src.x + 1, off=1)
    assert "H11" in planner.check_plan(plan, a, u, f, p)


@pytest.mark.parametrize("number_cleared", (3, 4))
def test_lamentin_tombstones_halve_and_leave_two_exits(number_cleared):
    a, u, f, p = inputs()
    sites = [a.site(sid) for sid in (
        "cand.1650_5723", "cand.2362_6156", "cand.1970_5527", "cor.us_north.LongHill.0500"
    )][:number_cleared]
    tombs = tuple((s.x, s.z, 150) for s in sites)
    p = replace(p, tombstones=tombs)
    sample = planner.sample_opening(a, u, f, p, View(), ("core_tombstone", 3))
    assert isinstance(sample, planner.OpeningPlan) and len([r for r in sample.rows if r.tier == 0]) >= 2
    assert not planner.check_plan(sample, a, u, f, p)
    blocked = replace(p, tombstones=tuple((s.x, s.z, 1500) for s in sites))
    assert planner.sample_opening(a, u, f, blocked, View(), ("core_tombstone", 3)).reason == "no_valid_opening"


def test_worked_north_wire_example_and_bounded_warm_wall_time():
    a, u, f, p = inputs()
    specs = (("cand_1650_5723", 0, "tripwire", "roadblock"), ("cand_2362_6156", 0, "objective", "roadblock"),
             ("cand_1970_5527", 0, "other_way", "roadblock"), ("cand_2858_6274", 1, "depth", "roadblock"),
             ("cand_2516_5810", 1, "depth", "ambush"))
    rows = tuple(WireRow(f"r{i:02}", tier, beat, role, sid, "sentry_team", "defend")
                 for i, (sid, tier, beat, role) in enumerate(specs, 1))
    example = planner.OpeningPlan("screening_line_longhill", "base_longhill", rows, 10, {}, "")
    assert not planner.check_plan(example, a, u, f, p)
    assert WirePlan("a" * 32, 0, f.us_hq, example.objective_site, example.theme, "opening", rows, 10)
    view = View()
    assert planner.sample_opening(a, u, f, p, view, ("core_warmup", 0)).rows
    samples = []
    for i in range(16):
        start = perf_counter()
        plan = planner.sample_opening(a, u, f, p, view, ("core_cost", i))
        samples.append(perf_counter() - start)
        assert isinstance(plan, planner.OpeningPlan) and plan.rows
    # Report all per-corpus maxima separately. Do not mistake one scheduler
    # stall for CPU cost or use coarse thread time as a wall-time assertion.
    assert sorted(samples)[14] < 0.050


@pytest.mark.parametrize(("terrain", "scenario", "draw", "objective", "solo", "small", "expected"), (
    ("everon", "ai_war_everon", "us_south", "base_4627_4750",
     ("cand.4687_3986", "cand.4898_4567", "cand.5336_4600", "cand.5744_4357"),
     ("cand.4219_4526", "cand.6016_3392"), []),
    ("arland", "conflict", "E", "obj_e_1716_1271", ("amb.2229_797", "rb.1954_1461"),
     ("amb.2537_807", "amb.2818_1167"), []),
    ("arland", "conflict", "W", "obj_w_1496_2917", ("obj.W.1496_2917", "rb.1853_3050"),
     ("gp2.1715_2433", "gp2.908_2223", "gp2.1530_2270"), []),
    ("everon", "relay_rush", "us_north", "", ("cand.2362_6156", "cand.2216_5560"), (), []),
    # The worked south standby pair is stale on the generated atlas. Both sites
    # have the same axis, while the atlas requires coverage of both open exits.
    ("everon", "relay_rush", "us_south", "", ("cand.5697_3973", "cand.6111_4387"), (), ["H9"]),
    ("everon", "relay_rush", "us_south", "", ("cand.5697_3973", "cand.4898_4567"), (), []),
))
def test_design_worked_layouts(terrain, scenario, draw, objective, solo, small, expected):
    a, u, f, p = inputs(terrain, scenario, draw)
    rows = tuple(WireRow(f"r{i + 1:02}", int(i >= len(solo)), "depth" if i >= len(solo) else "other_way",
                         "roadblock", a.site(s).wire_id, "sentry_team", "defend")
                 for i, s in enumerate((*solo, *small)))
    plan = planner.OpeningPlan("worked", objective, rows, 2 * len(rows), {}, "")
    assert planner.check_plan(plan, a, u, f, p) == expected
