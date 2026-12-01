"""Map knowledge fixes (DESIGN.md 2.7, decision 10): place names from the terrain atlas, draw-aware
Director sectors behind GODMODE_DIRECTOR_DRAW_SECTORS, census pads for the Director's safety check,
the Director's hold deferral for the starter keeper, and keeper-post exclusion for native tracks.

Model disabled, no network, no server import. The ground height under every atlas place name is
checked against the decoded game heightmaps by a private evidence script (the heightmaps are not
in the repository); these tests use the shipped atlas only.
"""

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

import tactical_objectives
import terrain_atlas
from dynamic_world import LIVE_SECONDS, DraftAction, DraftSave, DynamicWorld, DynamicWorldReport, NodeFields
from intel_orders import EXCLUDE_RADIUS_M, CoreMapIntel, IntelOrders, NativeAITrack
from match_director import (DRAW_SECTORS_ENV, SECTORS, DirectorAction, DirectorRuntime, MatchDirector, Sector,
                            census_pads, draw_sectors_setting)
from opening_wire import Zone
from terrain_maps import TERRAINS


DRAWS = [("everon", "us_north"), ("everon", "us_south"), ("arland", "E"), ("arland", "W")]
SCENARIO = {"everon": "ai_war_everon", "arland": "conflict"}

# The table this package deleted (tactical_objectives.py:46-53 at 49e7913), and the coded points
# that lie in the sea on the decoded heightmaps (study terrain-everon.md 4.4, terrain-arland.md 5.4).
OLD_TABLE = [(3200, 3800, "Morton"), (5500, 6600, "Montignac"), (1900, 8200, "Levie"), (7200, 4500, "Chotain"),
             (4800, 2100, "Gravette"), (6400, 8100, "Durras"), (2500, 5500, "Regina"), (8100, 6200, "Laruns"),
             (3800, 7400, "Lamentin"), (6800, 2800, "Tyrone"), (1200, 3200, "Le Port"), (9200, 5000, "Arland")]
SEA_POINTS = {"everon": [(1900, 8200), (4800, 2100), (8100, 6200), (1200, 3200)], "arland": [(3200, 3800)]}

# match_director.SECTORS at 49e7913; the pinned Director tests depend on these exact values.
PINNED_SECTORS = {
    "everon": [("east", "East approaches", (4800.0, 4780.0), (4505.33, 4658.63), (5256.366, 5341.263)),
               ("west", "West approaches", (3550.0, 4210.0), (3852.58, 4447.33), (5137.254, 4009.941))],
    "arland": [("south", "Arleville approaches", (2776.831, 1623.51), (2861.96, 1699.02), (2776.831, 1623.51)),
               ("north", "Signal Hill approaches", (2506.83, 2267.231), (2489.31, 2527.37), (2506.83, 2267.231))],
}


def atlas(terrain):
    loaded = terrain_atlas.load_atlas(terrain)
    assert loaded is not None
    return loaded


def dist(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


# ── Place names (tactical_objectives) ──

def names_of(terrain):
    return {tactical_objectives._display_name(loc.name) for loc in atlas(terrain).named_locations()}


def test_the_hand_kept_table_is_gone():
    assert not hasattr(tactical_objectives, "_NAMED_LOCATIONS")
    assert tactical_objectives._display_name("BONFIRE HILL") == "Bonfire Hill"
    assert tactical_objectives._display_name("POACHER'S HILL") == "Poacher's Hill"
    assert tactical_objectives._display_name("farm (Le Moule)") == "farm (Le Moule)"


@pytest.mark.parametrize("terrain", ["everon", "arland"])
def test_each_atlas_place_names_its_own_position(terrain):
    for loc in atlas(terrain).named_locations():
        assert tactical_objectives._nearest_location_name(loc.x, loc.z, terrain) == \
            tactical_objectives._display_name(loc.name)


@pytest.mark.parametrize("terrain", ["everon", "arland"])
def test_names_come_only_from_the_reporting_terrains_atlas_within_600_m(terrain):
    places = {tactical_objectives._display_name(loc.name): [] for loc in atlas(terrain).named_locations()}
    for loc in atlas(terrain).named_locations():
        places[tactical_objectives._display_name(loc.name)].append((loc.x, loc.z))
    other = names_of("arland" if terrain == "everon" else "everon") - set(places)
    min_x, min_z, max_x, max_z = TERRAINS[terrain].extent
    step = (max_x - min_x) / 48
    produced = set()
    for i in range(49):
        for j in range(49):
            x, z = min_x + i * step, min_z + j * step
            name = tactical_objectives._nearest_location_name(x, z, terrain)
            if name.startswith("grid "):
                assert name == f"grid {x:.0f},{z:.0f}"
                continue
            assert name in places, name
            assert any(dist((x, z), p) < 600.0 for p in places[name])
            produced.add(name)
    assert len(produced) >= 10
    assert not produced & other                    # never a name that exists only on the other terrain
    assert not produced & {"Regina", "Laruns", "Le Port", "Arland", "Levie", "Durras", "Tyrone", "Chotain"}


@pytest.mark.parametrize("terrain_id", [None, "", "malden", 42, "everon-2"])
def test_no_place_name_without_a_known_terrain(terrain_id):
    loc = atlas("everon").named_locations()[0]
    assert tactical_objectives._nearest_location_name(loc.x, loc.z, terrain_id) == f"grid {loc.x:.0f},{loc.z:.0f}"


def test_missing_atlas_falls_back_to_grid_without_borrowing_another_map(monkeypatch):
    figari = next(loc for loc in atlas("everon").named_locations() if loc.name == "Figari")
    load = terrain_atlas.load_atlas
    monkeypatch.setattr(terrain_atlas, "load_atlas", lambda terrain: None if terrain == "everon" else load(terrain))
    assert tactical_objectives._nearest_location_name(figari.x, figari.z, "everon") == f"grid {figari.x:.0f},{figari.z:.0f}"


def test_terrain_ids_are_normalised_and_points_off_the_terrain_get_no_name():
    figari = next(loc for loc in atlas("everon").named_locations() if loc.name == "Figari")
    assert tactical_objectives._nearest_location_name(figari.x, figari.z, " Everon ") == "Figari"
    # An Everon coordinate on Arland is outside Arland's square: no name, not the nearest Arland label.
    assert tactical_objectives._nearest_location_name(figari.x, figari.z, "arland").startswith("grid ")
    assert tactical_objectives._nearest_location_name(float("nan"), 10.0, "everon").startswith("grid ")
    # Just past Arland's north edge, 573 m from the Heath Point label: off the terrain, so no name.
    heath = next(loc for loc in atlas("arland").named_locations() if loc.name == "Heath Point")
    assert tactical_objectives._nearest_location_name(heath.x, 4090.0, "arland") == "Heath Point"
    assert tactical_objectives._nearest_location_name(heath.x, 4100.0, "arland") == f"grid {heath.x:.0f},4100"


@pytest.mark.parametrize("terrain", ["everon", "arland"])
def test_no_place_sits_at_the_old_tables_sea_points_and_every_place_is_inside_the_play_area(terrain):
    loaded = atlas(terrain)
    for x, z in SEA_POINTS[terrain]:
        # The old labels sat in the sea here; every atlas label is a map location on land well away.
        assert all(dist((x, z), (loc.x, loc.z)) >= 400.0 for loc in loaded.named_locations())
    if terrain == "everon":
        # Open sea off Everon: nothing within the naming radius, so no place name at all.
        for x, z in SEA_POINTS[terrain]:
            assert tactical_objectives._nearest_location_name(x, z, terrain).startswith("grid ")
    x0, z0, x1, z1 = loaded.play_rectangle
    lakes = [zone for zone in loaded.atlas_zones() if zone.kind == "lake"]
    for loc in loaded.named_locations():
        assert x0 <= loc.x <= x1 and z0 <= loc.z <= z1, loc
        assert all(dist((loc.x, loc.z), (lake.x, lake.z)) >= lake.r for lake in lakes), loc


@pytest.fixture
def fresh_objectives(monkeypatch):
    monkeypatch.setattr(tactical_objectives, "_active_objectives", [])
    monkeypatch.setattr(tactical_objectives, "_last_objective_time", {})
    monkeypatch.setattr(tactical_objectives, "_last_intel_time", 0.0)
    monkeypatch.setattr(tactical_objectives, "random", SimpleNamespace(
        uniform=lambda low, high: low, choice=lambda rows: rows[0], random=lambda: 0.99, randint=lambda low, high: low))
    return tactical_objectives


def cluster_state(center, player_offset=500.0, **extra):
    cx, cz = center
    enemies = [{"unit_id": f"squad_{n}", "position": [cx + dx, 40.0, cz + dz], "health_pct": 1.0}
               for n, (dx, dz) in enumerate(((0, 0), (20, 10), (-15, 15)))]
    return {"players": [{"player_id": 1, "position": [cx, 40.0, cz + player_offset], "heading": 0}],
            "enemy_units": enemies, "ai_groups": [], **extra}


def created(batch):
    return [c for c in batch["commands"] if c["command_type"] == "objective_create"]


def test_objective_names_use_the_terrain_passed_or_reported(fresh_objectives):
    figari = next(loc for loc in atlas("everon").named_locations() if loc.name == "Figari")
    state = cluster_state((figari.x, figari.z))

    def objective(game_state, **terrain):
        fresh_objectives._active_objectives.clear()
        fresh_objectives._last_objective_time.clear()
        rows = created(fresh_objectives.generate_tactical_objectives({"commands": []}, game_state, **terrain))
        assert len(rows) == 1
        return rows[0]

    named = objective(state, terrain_id="everon")
    assert named["narrative"] == "Secure Figari" and "Figari" in named["reasoning"]
    blind = objective(state)
    assert blind["narrative"].startswith("Secure grid ") and "Figari" not in str(blind)
    assert objective(cluster_state((figari.x, figari.z), terrain_id="everon"))["narrative"] == "Secure Figari"
    assert objective(state, terrain_id="arland")["narrative"].startswith("Secure grid ")


@pytest.mark.parametrize("other_terrain", ["arland", None])
def test_objective_updates_do_not_reuse_another_terrains_location(fresh_objectives, monkeypatch, other_terrain):
    figari = next(loc for loc in atlas("everon").named_locations() if loc.name == "Figari")
    arleville = next(loc for loc in atlas("arland").named_locations() if loc.name == "Arleville")
    now = 1000.0
    monkeypatch.setattr(fresh_objectives, "time", SimpleNamespace(time=lambda: now))
    start = fresh_objectives.generate_tactical_objectives({}, cluster_state((figari.x, figari.z)), terrain_id="everon")
    assert created(start)[0]["narrative"] == "Secure Figari"
    now += 130.0
    other = fresh_objectives.generate_tactical_objectives({}, cluster_state((arleville.x, arleville.z)),
                                                          terrain_id=other_terrain)
    assert "Figari" not in str(other)
    expected = "Secure Arleville" if other_terrain else "Secure grid "
    assert created(other)[0]["narrative"].startswith(expected)
    everon_clear = cluster_state((figari.x, figari.z)) | {"enemy_units": []}
    updates = fresh_objectives.generate_tactical_objectives({}, everon_clear, terrain_id="everon")["commands"]
    assert [(c["command_type"], c["narrative"]) for c in updates if c["command_type"] != "objective_create"] == [
        ("objective_complete", "Secure Figari")]


def test_radio_intel_names_places_only_with_the_terrain(fresh_objectives):
    lamentin = next(loc for loc in atlas("everon").named_locations() if loc.name == "Lamentin")
    spawn = {"command_type": "spawn_infantry", "unit_id": "", "target_position": f"{lamentin.x},0,{lamentin.z}"}
    state = {"players": [{"player_id": 1, "position": [lamentin.x, 30.0, lamentin.z + 500.0], "heading": 0}],
             "enemy_units": [], "ai_groups": []}

    def radio(**terrain):
        fresh_objectives._last_intel_time = 0.0
        batch = fresh_objectives.inject_tactical_intel({"commands": [dict(spawn)]}, state, **terrain)
        return [c["narrative"] for c in batch["commands"] if c["command_type"] == "radio_message"]

    assert radio(terrain_id="everon") == ["New enemy contacts reported near Lamentin. Stay sharp."]
    blind = radio()
    assert len(blind) == 1 and "near grid " in blind[0] and "Lamentin" not in blind[0]


# ── Director harness (the real DynamicWorld outbox, an in-memory store) ──

class _Store:
    def __init__(self):
        self.data = None

    def read(self, _path):
        if self.data is None:
            raise FileNotFoundError(_path)
        return self.data

    def write(self, _path, data):
        self.data = data
        return True


def world(terrain, session="match-a", revision=0, nodes=(), ack=None):
    return DynamicWorldReport.model_validate({
        "version": 1, "terrain_id": terrain, "scenario_id": "conflict", "session_id": session,
        "bounds": TERRAINS[terrain].describe()["bounds"], "revision": revision, "nodes": list(nodes),
        **({"ack": ack} if ack else {})})


def runtime_for(report, caps=("player_guidance", "recovery"), groups_in_use=0):
    return DirectorRuntime.model_validate({
        "version": 1, "session_id": report.session_id, "terrain_id": report.terrain_id, "scenario_id": "conflict",
        "revision": 0, "capabilities": list(caps), "assignments": [],
        "budget": {"group_limit": 8, "groups_in_use": groups_in_use, "assignment_limit": 4, "assignments_in_use": 0}})


def state_for(points, squads=()):
    players = [{"player_id": n, "position": [x, 30.0, z], "faction": "US", "health_pct": 1.0}
               for n, (x, z) in enumerate(points, 1)]
    units = [{"unit_id": f"squad_{n}", "unit_type": "infantry_squad", "faction": "US", "strength": 4,
              "health_pct": 1.0, "is_engaging": False, "position": [x, 30.0, z]} for n, (x, z) in enumerate(squads, 1)]
    return {"mission_id": "stock-conflict", "player_count": len(players), "players": players,
            "friendly_units": units, "enemy_units": []}


def receipt(sync, status="applied"):
    return {"operation_id": sync["operation_id"], "revision": sync["revision"], "status": status, "reason": ""}


def near(point, dx=40.0, dz=25.0):
    return point[0] + dx, point[1] + dz


class Rig:
    def __init__(self, terrain, *, draw_sectors=True, mode="auto", provider=None, store=None, now=100.0):
        self.now = now
        self.store = store or _Store()
        clock = lambda: self.now  # noqa: E731
        self.outbox = DynamicWorld(Path("dynamic-world-test.json"), self.store.read, self.store.write, clock=clock)
        self.director = MatchDirector(clock=clock, draw_sectors=draw_sectors)
        self.director.mode = mode
        self.director.set_sector_provider(provider)
        self.terrain = terrain
        self.report = world(terrain)

    def step(self, points, *, report=None, draw=None, pads=None, advance=10.0, squads=(),
             caps=("player_guidance", "recovery")):
        self.now += advance
        report = report or self.report
        self.report = report
        state = state_for(points, squads)
        runtime = runtime_for(report, caps, len(squads))
        assert self.outbox.observe(report, director_confirmed=True)
        assert self.director.observe(report, runtime, state, None)
        permitted = self.director.plan(report, runtime, state, self.outbox, None, intel={}, draw=draw, pads=pads)
        sync = self.outbox.relay(report, director_nodes=permitted)
        directive = self.director.directive(report, runtime, state, self.outbox, set())
        return sync, directive

    def sector_of(self, sync):
        return self.outbox.director_nodes(self.report)[sync["node_id"]].sector_id

    def view_ids(self):
        return [row["id"] for row in self.director.view()["sectors"]]


def atlas_provider(calls=None):
    def provider(terrain, draw):
        if calls is not None:
            calls.append((terrain, draw))
        loaded = terrain_atlas.load_atlas(terrain)
        usable = {s.wire_id for s in loaded.candidates(draw) + loaded.corridors(draw)}
        return loaded.sectors(draw, usable)
    return provider


def fixed_provider(*sectors):
    return lambda terrain, draw: list(sectors)


# ── Draw-aware Director sectors ──

def test_default_sectors_and_landmarks_are_unchanged(monkeypatch):
    for terrain, rows in PINNED_SECTORS.items():
        assert [(s.id, s.label, s.center, s.anchor, s.landmark) for s in SECTORS[terrain]] == rows
        places = {(x, z) for _name, x, z in TERRAINS[terrain].places}
        assert all(s.landmark in places for s in SECTORS[terrain])
    monkeypatch.delenv(DRAW_SECTORS_ENV, raising=False)
    assert MatchDirector().draw_sectors is False
    assert MatchDirector().hold_deferred_since() is None


def test_the_flag_reads_off_or_on_and_refuses_anything_else(monkeypatch):
    assert draw_sectors_setting(None) is False and draw_sectors_setting(" OFF ") is False
    assert draw_sectors_setting("on") is True and draw_sectors_setting(" On") is True
    for bad in ("1", "true", "yes", "enabled"):
        with pytest.raises(ValueError):
            draw_sectors_setting(bad)
    monkeypatch.setenv(DRAW_SECTORS_ENV, "on")
    assert MatchDirector().draw_sectors is True
    assert MatchDirector(draw_sectors=False).draw_sectors is False
    monkeypatch.setenv(DRAW_SECTORS_ENV, "maybe")
    with pytest.raises(ValueError):
        MatchDirector()
    with pytest.raises(TypeError):
        MatchDirector(draw_sectors=False).set_sector_provider("not callable")


@pytest.mark.parametrize(("terrain", "draw"), DRAWS)
def test_flag_off_keeps_the_default_sectors_with_a_provider_and_a_draw(terrain, draw):
    calls = []
    rig = Rig(terrain, draw_sectors=False, provider=atlas_provider(calls))
    sync, _ = rig.step([near(SECTORS[terrain][0].anchor)], draw=draw)
    assert (sync["node"]["x"], sync["node"]["z"]) == SECTORS[terrain][0].anchor
    assert rig.sector_of(sync) == SECTORS[terrain][0].id
    assert rig.view_ids() == [s.id for s in SECTORS[terrain]]
    assert calls == []                                              # never consulted with the flag off


@pytest.mark.parametrize(("terrain", "draw"), DRAWS)
def test_draw_sectors_come_from_validated_atlas_sites_through_the_real_outbox(terrain, draw):
    rig = Rig(terrain, provider=atlas_provider())
    expected = atlas_provider()(terrain, draw)
    near_id, far_id = f"{draw.lower()}_near", f"{draw.lower()}_far"
    first = near(expected[0].anchor)
    sync, _ = rig.step([first], draw=draw)
    assert sync["node"]["kind"] == "hold_zone"
    assert (sync["node"]["x"], sync["node"]["z"]) == expected[0].anchor
    assert rig.sector_of(sync) == near_id                           # lower case: DirectorNode.sector_id pattern
    assert rig.view_ids() == [near_id, far_id]
    places = {(x, z) for _name, x, z in TERRAINS[terrain].places}
    hq = next(d for d in atlas(terrain).draws() if d.id == draw).us_xyz
    assert 400.0 <= dist(expected[0].anchor, (hq[0], hq[2])) <= 900.0
    # The hold is acknowledged; a newcomer gets guidance to the sector's frozen landmark.
    active = world(terrain, revision=sync["revision"], ack=receipt(sync),
                   nodes=[{"node_id": sync["node_id"], "state": "active", "progress_pct": 10}])
    _, guide = rig.step([first, near(expected[0].anchor, 60.0, -30.0)], report=active, draw=draw, advance=30.0)
    assert guide is not None and guide["action"] == "guide" and guide["player_id"] == 2
    assert (guide["x"], guide["z"]) == expected[0].landmark and expected[0].landmark in places


def sector(ident, anchor, landmark=None, label="Test approaches", terrain="arland"):
    landmark = landmark or (TERRAINS[terrain].places[0][1], TERRAINS[terrain].places[0][2])
    return Sector(ident, label, anchor, anchor, landmark)


GOOD = (sector("t_near", (1900.0, 1300.0)), sector("t_far", (2250.0, 1550.0)))


@pytest.mark.parametrize("offered", [
    None, [], [GOOD[0]], [*GOOD, sector("t_more", (2600.0, 1800.0))],
    [GOOD[0], sector("t_near", (2250.0, 1550.0))],                                  # duplicate id
    [GOOD[0], sector("bad id", (2250.0, 1550.0))],
    [GOOD[0], sector("x" * 25, (2250.0, 1550.0))],
    [GOOD[0], sector("south", (2250.0, 1550.0))],                                   # a default id
    [GOOD[0], sector("t_far", (2250.0, 1550.0), landmark=(2250.0, 1550.0))],        # not a guidance place
    [GOOD[0], sector("t_far", (4090.0, 1550.0))],                                   # outside the extent margin
    [GOOD[0], sector("t_far", (1950.0, 1340.0))],                                   # anchors 64 m apart
    [GOOD[0], sector("t_far", (float("nan"), 1550.0))],
    [GOOD[0], sector("t_far", (2250.0, 1550.0), label="")],
    [GOOD[0], SimpleNamespace(id="t_far", label="x", center=(1.0,), anchor=(2250.0, 1550.0), landmark=GOOD[0].landmark)],
    "two sectors",
])
def test_a_provider_result_that_fails_a_rule_leaves_the_default_sectors(offered):
    rig = Rig("arland", provider=lambda terrain, draw: offered)
    sync, _ = rig.step([near(SECTORS["arland"][0].anchor)], draw="E")
    assert rig.sector_of(sync) == SECTORS["arland"][0].id
    assert rig.view_ids() == ["south", "north"]


def test_a_failing_provider_leaves_the_default_sectors():
    def broken(terrain, draw):
        raise RuntimeError("census unavailable")
    rig = Rig("arland", provider=broken)
    sync, _ = rig.step([near(SECTORS["arland"][0].anchor)], draw="E")
    assert rig.sector_of(sync) == "south"


def test_an_unreadable_provider_result_leaves_the_default_sectors():
    class BrokenSector:
        @property
        def id(self):
            raise RuntimeError("sector could not be decoded")

    rig = Rig("arland", provider=fixed_provider(GOOD[0], BrokenSector()))
    sync, _ = rig.step([near(SECTORS["arland"][0].anchor)], draw="E")
    assert rig.sector_of(sync) == "south"


def test_a_valid_provider_result_is_used_with_upper_case_ids_lowered():
    rig = Rig("arland", provider=fixed_provider(sector("T_Near", GOOD[0].anchor), GOOD[1]))
    sync, _ = rig.step([near(GOOD[0].anchor)], draw="E")
    assert rig.sector_of(sync) == "t_near" and rig.view_ids() == ["t_near", "t_far"]


def test_no_draw_means_default_sectors_and_a_bad_draw_is_ignored():
    calls = []
    rig = Rig("arland", provider=atlas_provider(calls))
    for draw in (None, "", "E W", 7, "x" * 17):
        rig.step([], draw=draw)
    assert calls == [] and rig.view_ids() == ["south", "north"]


def test_one_sector_set_per_match():
    store = _Store()
    swap = {"sectors": GOOD}
    provider = lambda terrain, draw: list(swap["sectors"])  # noqa: E731
    rig = Rig("arland", provider=provider, store=store)
    # A default-sector hold is queued before Core reports the draw: the match keeps the defaults.
    sync, _ = rig.step([near(SECTORS["arland"][0].anchor)])
    assert rig.sector_of(sync) == "south"
    queued = world("arland", revision=sync["revision"], ack=receipt(sync),
                   nodes=[{"node_id": sync["node_id"], "state": "active", "progress_pct": 0}])
    rig.step([near(SECTORS["arland"][0].anchor)], report=queued, draw="E")
    assert rig.view_ids() == ["south", "north"]
    # The next match adopts the draw sectors and keeps them although the provider changes.
    second = world("arland", session="match-b")
    sync, _ = rig.step([near(GOOD[0].anchor)], report=second, draw="E")
    assert rig.sector_of(sync) == "t_near" and rig.view_ids() == ["t_near", "t_far"]
    swap["sectors"] = (sector("t_near", (2000.0, 2000.0)), sector("t_far", (2400.0, 2400.0)))
    applied = world("arland", session="match-b", revision=sync["revision"], ack=receipt(sync),
                    nodes=[{"node_id": sync["node_id"], "state": "active", "progress_pct": 0}])
    rig.step([near(GOOD[0].anchor)], report=applied, draw="E")
    assert [row["x"] for row in rig.director.view()["sectors"]] == [GOOD[0].center[0], GOOD[1].center[0]]

    # A middleware restart in the same match picks the set the persisted nodes belong to.
    swap["sectors"] = GOOD
    restarted = Rig("arland", provider=provider, store=store, now=rig.now)
    restarted.step([near(GOOD[0].anchor)], report=applied, draw="E")
    assert restarted.view_ids() == ["t_near", "t_far"]
    # Without the provider's set, the persisted draw-sector node is skipped, never looked up blindly.
    blind = Rig("arland", provider=None, store=store, now=rig.now)
    blind.director.mode = "auto"
    _, directive = blind.step([near(GOOD[0].anchor), near(GOOD[0].anchor, 70.0, 0.0)], report=applied, draw="E")
    assert blind.view_ids() == ["south", "north"] and directive is None
    # Nor in the squad-assignment path, with a friendly squad beside that node.
    _, directive = blind.step([near(GOOD[0].anchor)], report=applied, draw="E", squads=[near(GOOD[0].anchor, 90.0, 0.0)],
                              caps=("guard", "investigate", "escort"))
    assert directive is None


# ── Census pads in the Director's safety check ──

def census_bases(terrain):
    return [SimpleNamespace(x=b.x, z=b.z, r=b.radius_m, flags=4096 if b.hq_capable else 0, kind="base")
            for b in atlas(terrain).bases()]


def test_census_pads_turn_bases_hq_rings_and_minefields_into_circles():
    bases = [SimpleNamespace(x=100.0, z=200.0, r=150, flags=4096), SimpleNamespace(x=900.0, z=900.0, r=150, flags=8192)]
    zones = [Zone("no_vehicle", 50.0, 60.0, 40), Zone("keep_clear", 70.0, 80.0, 150),
             SimpleNamespace(kind="lake", x=1.0, z=1.0, r=9), SimpleNamespace(kind="minefield", x=5.0, z=6.0, r=7.5)]
    assert census_pads(bases, zones) == ((100.0, 200.0, 150.0), (100.0, 200.0, 300.0), (900.0, 900.0, 150.0),
                                         (50.0, 60.0, 40.0), (70.0, 80.0, 150.0), (5.0, 6.0, 7.5))
    junk = [SimpleNamespace(x=float("nan"), z=0.0, r=10, flags=0), SimpleNamespace(x=1.0, z=1.0, r=-1, flags=0),
            SimpleNamespace(x=True, z=1.0, r=10, flags=0), SimpleNamespace(z=1.0, r=10)]
    assert census_pads(junk) == ()
    assert census_pads() == ()


def test_census_pads_refuse_a_default_sector_inside_a_base_and_apply_only_when_supplied():
    terrain = "arland"
    south, north = SECTORS[terrain]
    pads = census_pads(census_bases(terrain), atlas(terrain).zones("conflict", "E"))
    arleville = next(b for b in atlas(terrain).bases() if b.game_id == "base_arlevillebase")
    assert dist(south.anchor, (arleville.x, arleville.z)) < arleville.radius_m   # 136 m inside a 150 m base
    # With the pads the south hold is refused; the north one is still offered.
    rig = Rig(terrain, mode="observe")
    rig.step([near(south.anchor)], pads=pads)
    assert [p for p in rig.director.view()["proposals"] if p["state"] == "available"] == []
    rig.step([near(north.anchor)], pads=pads)
    offered = [p["sector_id"] for p in rig.director.view()["proposals"] if p["state"] == "available"]
    assert offered == ["north"]
    # Pads are per pass: the next pass without them offers the south hold again.
    rig.step([near(south.anchor)])
    offered = [p["sector_id"] for p in rig.director.view()["proposals"] if p["state"] == "available"]
    assert offered == ["south"]


@pytest.mark.parametrize(("terrain", "draw"), DRAWS)
def test_draw_sectors_are_clear_of_the_census_pads(terrain, draw):
    pads = census_pads(census_bases(terrain), atlas(terrain).zones(SCENARIO[terrain], draw))
    rig = Rig(terrain, provider=atlas_provider())
    expected = atlas_provider()(terrain, draw)
    sync, _ = rig.step([near(expected[0].anchor)], draw=draw, pads=pads)
    assert sync is not None and (sync["node"]["x"], sync["node"]["z"]) == expected[0].anchor


# ── Hold deferral read by the starter keeper ──

def starter_hold(rig, x, z):
    node = NodeFields(kind="hold_zone", faction="US", x=x, z=z, title="Starter: test", briefing="Hold it.",
                      radius_m=30, duration_s=35, timeout_s=3600)
    draft = rig.outbox.save(DraftSave(terrain_id=rig.terrain, node=node))
    rig.outbox.act(DraftAction(terrain_id=rig.terrain, node_id=draft["node_id"], draft_revision=draft["draft_revision"],
                               action="activate", session_id=rig.report.session_id))
    return draft["node_id"]


def test_hold_deferred_since_reports_a_continuous_deferral_while_the_director_can_write():
    rig = Rig("arland", draw_sectors=False)
    south = SECTORS["arland"][0].anchor
    player = [near(south)]
    rig.step(player)                                    # an ordinary hold offer: nothing deferred
    assert rig.director.hold_deferred_since() is None
    rig2 = Rig("arland", draw_sectors=False)
    rig2.step([], advance=0.0)                          # observe the match so the starter can be activated
    starter = starter_hold(rig2, 1716.0, 1271.0)
    sync, _ = rig2.step(player)                         # the starter's activation is sent; the slot is taken
    assert sync["node_id"] == starter
    since = rig2.now
    assert rig2.director.hold_deferred_since() == since
    rig2.step(player, advance=60.0)
    rig2.step(player, advance=70.0)
    assert rig2.director.hold_deferred_since() == since  # continuous: 130 s and counting
    assert "hold_deferred" not in str(rig2.director.view())

    # Observe mode cannot take the slot: no deferral is reported, and none carries over.
    assert rig2.director.action(DirectorAction.model_validate({"action": "set_mode", "mode": "observe"}))
    assert rig2.director.hold_deferred_since() is None
    rig2.step(player)
    assert rig2.director.hold_deferred_since() is None
    rig2.director.action(DirectorAction.model_validate({"action": "set_mode", "mode": "auto"}))
    rig2.step(player)
    assert rig2.director.hold_deferred_since() == rig2.now

    # No verified player near a sector: the pass does not defer, so the deferral ends.
    rig2.step([])
    assert rig2.director.hold_deferred_since() is None
    rig2.step(player)
    restart = rig2.now
    assert rig2.director.hold_deferred_since() == restart
    # A stale runtime reports nothing; so does a reset.
    rig2.now += LIVE_SECONDS + 1
    assert rig2.director.hold_deferred_since() is None
    rig2.now -= LIVE_SECONDS + 1
    assert rig2.director.hold_deferred_since() == restart
    rig2.director.reset()
    assert rig2.director.hold_deferred_since() is None

    # The starter completes: the slot is free, the Director offers its hold, the deferral ends.
    rig3 = Rig("arland", draw_sectors=False)
    rig3.step([], advance=0.0)
    starter = starter_hold(rig3, 1716.0, 1271.0)
    sync, _ = rig3.step(player)
    assert rig3.director.hold_deferred_since() is not None
    done = world("arland", revision=sync["revision"], ack=receipt(sync),
                 nodes=[{"node_id": starter, "state": "completed", "progress_pct": 100}])
    hold, _ = rig3.step(player, report=done)
    assert rig3.director.hold_deferred_since() is None
    assert hold is not None and hold["node"]["kind"] == "hold_zone"


def test_hold_deferral_is_not_reported_with_the_director_off():
    rig = Rig("arland", draw_sectors=False, mode="off")
    rig.step([], advance=0.0)
    starter_hold(rig, 1716.0, 1271.0)
    rig.step([near(SECTORS["arland"][0].anchor)])
    assert rig.director.hold_deferred_since() is None


@pytest.mark.parametrize("break_kind", ["stale gap", "rejected observation", "no planning"])
def test_hold_deferral_cannot_survive_a_break_before_the_next_plan(break_kind):
    rig = Rig("arland", draw_sectors=False)
    player = [near(SECTORS["arland"][0].anchor)]
    rig.step([], advance=0)
    starter_hold(rig, 1716.0, 1271.0)
    rig.step(player)
    assert rig.director.hold_deferred_since() == rig.now
    state, runtime = state_for(player), runtime_for(rig.report)
    if break_kind == "rejected observation":
        assert not rig.director.observe(rig.report, None, state, None)
        rig.now += 1
    elif break_kind == "no planning":
        for _ in range(2):
            rig.now += LIVE_SECONDS / 2 + 1
            assert rig.director.observe(rig.report, runtime, state, None)
    else:
        rig.now += LIVE_SECONDS + 1
    assert rig.director.observe(rig.report, runtime, state, None)
    # Starter reads this before Director.plan on the recovered report.
    assert rig.director.hold_deferred_since() is None
    rig.step(player, advance=0)
    assert rig.director.hold_deferred_since() == rig.now


def test_a_padded_out_hold_does_not_trigger_a_starter_yield():
    rig = Rig("arland", draw_sectors=False)
    anchor = SECTORS["arland"][0].anchor
    player = [near(anchor)]
    rig.step([], advance=0)
    starter_hold(rig, 1716.0, 1271.0)
    rig.step(player, pads=[(*s.anchor, 150) for s in SECTORS["arland"]])
    assert rig.director.hold_deferred_since() is None
    rig.step(player)
    assert rig.director.hold_deferred_since() == rig.now


# ── Native tracks near living keeper posts ──

KEEPER = (2840.0, 1650.0)


def track(ident, x, z, faction="FIA"):
    return NativeAITrack.model_validate({"track_id": ident, "side": "enemy", "faction": faction,
                                        "position": [x, 60.0, z]})


def test_exclude_points_drop_native_tracks_within_60_m_of_a_keeper_post():
    assert EXCLUDE_RADIUS_M == 60.0
    report = world("arland")
    tracks = [track("native_ai_1", KEEPER[0] + 59.0, KEEPER[1]), track("native_ai_2", KEEPER[0], KEEPER[1] - 61.0),
              track("native_ai_3", KEEPER[0] + 42.0, KEEPER[1] + 42.0), track("native_ai_4", 1200.0, 3000.0),
              track("native_ai_5", KEEPER[0], KEEPER[1] + 60.0)]
    orders = IntelOrders(clock=lambda: 100.0)
    orders.observe(report, {}, tracks)
    assert [t["track_id"] for t in orders.view()["native_ai_tracks"]] == [
        "native_ai_1", "native_ai_2", "native_ai_3", "native_ai_4", "native_ai_5"]
    orders.observe(report, {}, tracks, exclude_points=[KEEPER])
    assert [t["track_id"] for t in orders.view()["native_ai_tracks"]] == ["native_ai_2", "native_ai_4"]
    # Each report carries its own list; nothing is remembered.
    orders.observe(report, {}, tracks, exclude_points=())
    assert len(orders.view()["native_ai_tracks"]) == 5


def test_malformed_exclude_points_are_ignored_and_a_tuple_of_posts_works():
    report = world("arland")
    tracks = [track("native_ai_1", KEEPER[0] + 10.0, KEEPER[1]), track("native_ai_2", 1200.0, 3000.0)]
    orders = IntelOrders(clock=lambda: 100.0)
    junk = [None, (1.0,), ("a", 2.0), (float("nan"), 1.0), (True, 1.0), {"x": 1.0}, 5]
    orders.observe(report, {}, tracks, exclude_points=junk)
    assert len(orders.view()["native_ai_tracks"]) == 2
    orders.observe(report, {}, tracks, exclude_points=(*junk, (1200.0, 3030.0), [KEEPER[0], KEEPER[1]]))
    assert orders.view()["native_ai_tracks"] == []


def test_exclude_points_also_filter_core_map_intel_tracks():
    intel = CoreMapIntel.model_validate({
        "version": 1, "terrain_id": "everon", "scenario_id": "ai_war_everon", "bounds": [0, 0, 12800, 12800],
        "session_id": "core_00000000-0000-4000-8000-000000000001",
        "tracks": [{"track_id": "native_ai_1", "side": "enemy", "faction": "FIA", "position": [2105.6, 90.0, 5438.5]},
                   {"track_id": "native_ai_2", "side": "enemy", "faction": "FIA", "position": [4510.0, 60.0, 4650.0]}]})
    orders = IntelOrders(clock=lambda: 100.0)
    orders.observe(None, {}, core_map_intel=intel, exclude_points=[(2094.0, 5435.0)])
    assert [t["track_id"] for t in orders.view()["native_ai_tracks"]] == ["native_ai_2"]


def test_outlying_coordinates_cannot_break_native_track_filtering():
    orders = IntelOrders(clock=lambda: 100.0)
    tracks = [track("native_ai_1", *KEEPER), track("native_ai_2", 1200.0, 3000.0),
              track("native_ai_3", 1e308, -1e308)]
    orders.observe(world("arland"), {}, tracks,
                   exclude_points=[(10 ** 1000, 0), (-1e308, 1e308), (KEEPER[0], KEEPER[1], 3000), KEEPER])
    assert [t["track_id"] for t in orders.view()["native_ai_tracks"]] == ["native_ai_2"]
