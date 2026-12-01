"""Terrain atlas (schema 2): loading, identity, the corridor and razor-wire tables, rules the atlas can
pre-screen, private run-time data and the frozen guidance anchors. Model disabled, no network."""

import hashlib
import json
import math
import re
import subprocess
import sys
from pathlib import Path

import pytest

import terrain_atlas as atlas_mod
import terrain_maps
from opening_wire import Zone, fold, long_id

HERE = Path(__file__).resolve().parent
TERRAINS = ("everon", "arland")
SITE_ID = re.compile(r"^[a-z0-9_]{3,40}$")


@pytest.fixture(autouse=True)
def fresh_cache():
    atlas_mod.clear_cache()
    yield
    atlas_mod.clear_cache()


def load(terrain):
    atlas = atlas_mod.load_atlas(terrain)
    assert atlas is not None, terrain
    return atlas


def lf_bytes(name):
    return (HERE / name).read_bytes().replace(b"\r\n", b"\n")


def dist(ax, az, bx, bz):
    return math.hypot(ax - bx, az - bz)


# ── Schema, digest, size, determinism ──

@pytest.mark.parametrize("terrain", TERRAINS)
def test_schema_two_loads_with_corridor_and_wire_tables(terrain):
    atlas = load(terrain)
    assert atlas.terrain_id == terrain
    assert atlas.schema_version == 2
    assert atlas.summary()["corridors"] > 100
    assert atlas.summary()["wire"] > 20
    document = json.loads(lf_bytes(f"{terrain}-atlas.json"))
    assert document["kind"] == "aiwar.terrain_atlas"
    assert document["wire_fields"] == ["x", "z", "prefab_index"]
    assert len(document["wire_prefabs"]) == 7
    assert {"id", "draw", "axis", "chainage_m", "x", "y", "z", "road_m", "road_off_m", "wire_m", "native_m", "base_m",
            "relief_300_m", "cover"} <= set(document["corridor_fields"])
    assert atlas_mod.canonical_digest(document) == document["digest"] == atlas.digest
    assert atlas_mod.atlas_state(terrain) == "ok"


@pytest.mark.parametrize("terrain", TERRAINS)
def test_atlas_size_under_budget_and_notice_carries_hashes(terrain):
    data = lf_bytes(f"{terrain}-atlas.json")
    assert len(data) < 450_000
    notice = lf_bytes(f"{terrain}-atlas.NOTICE.md").decode("ascii")
    assert hashlib.sha256(data).hexdigest() in notice
    assert json.loads(data)["digest"] in notice
    for word in ("Bohemia Interactive", "APL-SA", "Bounds", "Method"):
        assert word in notice
    assert atlas_mod.ATLAS_FILES == ("everon-atlas.json", "arland-atlas.json")
    assert all((HERE / name).is_file() for name in atlas_mod.ATLAS_FILES)


@pytest.mark.parametrize("terrain", TERRAINS)
def test_load_is_cached_and_deterministic(terrain):
    first = load(terrain)
    assert atlas_mod.load_atlas(terrain) is first
    summary = first.summary()
    ids = [s.id for d in first.draws() for s in first.candidates(d.id) + first.corridors(d.id)]
    atlas_mod.clear_cache()
    second = load(terrain)
    assert second is not first
    assert second.summary() == summary
    assert [s.id for d in second.draws() for s in second.candidates(d.id) + second.corridors(d.id)] == ids


def test_load_is_identical_under_two_hash_seeds():
    script = ("import json, terrain_atlas as t\n"
              "out = {}\n"
              "for n in ('everon', 'arland'):\n"
              "    a = t.load_atlas(n)\n"
              "    out[n] = [a.digest, [s.id for d in a.draws() for s in a.candidates(d.id) + a.corridors(d.id)],\n"
              "              [a.open_exits(d.id, 1500) for d in a.draws()]]\n"
              "print(json.dumps(out, sort_keys=True))\n")
    outputs = []
    for seed in ("1", "987"):
        env = {**__import__("os").environ, "PYTHONHASHSEED": seed}
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=HERE, env=env, capture_output=True, text=True,
                                check=True)
        outputs.append(result.stdout)
    assert outputs[0] == outputs[1]


def test_unknown_terrain_and_damaged_file_are_reported_missing(tmp_path, monkeypatch):
    assert atlas_mod.load_atlas("cain") is None
    assert atlas_mod.atlas_state("cain") == "missing"
    assert atlas_mod.atlas_state(None) == "missing"
    good = json.loads(lf_bytes("arland-atlas.json"))
    good["sites"][0]["x"] += 1.0                         # content no longer matches the digest
    (tmp_path / "arland-atlas.json").write_text(json.dumps(good), encoding="ascii")
    (tmp_path / "everon-atlas.json").write_text("{not json", encoding="ascii")
    monkeypatch.setattr(atlas_mod, "ATLAS_DIR", tmp_path)
    atlas_mod.clear_cache()
    assert atlas_mod.load_atlas("arland") is None
    assert atlas_mod.load_atlas("everon") is None
    assert atlas_mod.atlas_state("arland") == "missing"


def test_a_digest_valid_file_with_a_malformed_record_is_reported_missing(tmp_path, monkeypatch):
    document = json.loads(lf_bytes("arland-atlas.json"))
    del document["sites"][0]["native_m"]                 # a member the loader needs, digest recomputed
    document["digest"] = atlas_mod.canonical_digest(document)
    (tmp_path / "arland-atlas.json").write_text(json.dumps(document), encoding="ascii")
    monkeypatch.setattr(atlas_mod, "ATLAS_DIR", tmp_path)
    atlas_mod.clear_cache()
    assert atlas_mod.load_atlas("arland") is None
    assert atlas_mod.atlas_state("arland") == "missing"


def test_a_wire_id_shared_by_two_sites_is_reported_missing(tmp_path, monkeypatch):
    # a loop waypoint whose id differs from a seed site only in case gives the same wire id: one wire id must
    # name exactly one site, so the file is refused (digest recomputed, so only the collision is wrong)
    document = json.loads(lf_bytes("arland-atlas.json"))
    loop = document["loops"][0]
    loop["waypoints"][0]["site"] = "AMB.2229_797"
    document["digest"] = atlas_mod.canonical_digest(document)
    (tmp_path / "arland-atlas.json").write_text(json.dumps(document), encoding="ascii")
    monkeypatch.setattr(atlas_mod, "ATLAS_DIR", tmp_path)
    atlas_mod.clear_cache()
    assert atlas_mod.load_atlas("arland") is None


def test_unknown_terrain_names_are_not_cached():
    for k in range(200):
        assert atlas_mod.load_atlas(f"terrain_{k}") is None
    assert atlas_mod._CACHE == {}
    assert len(atlas_mod._WARNED) <= atlas_mod._MAX_WARNED
    assert atlas_mod.load_atlas("Everon ") is atlas_mod.load_atlas("everon")
    assert set(atlas_mod._CACHE) == {"everon"}


def test_concurrent_first_loads_share_one_atlas():
    import threading
    results = []
    threads = [threading.Thread(target=lambda: results.append(atlas_mod.load_atlas("arland"))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 8 and results[0] is not None and all(r is results[0] for r in results)


# ── Identity ──

def test_wire_ids_follow_the_contract_and_are_injective():
    assert atlas_mod.wire_id("cand.1650_5723") == "cand_1650_5723"
    assert atlas_mod.wire_id("obj.E.1716_1271") == "obj_e_1716_1271"
    raw = "cor.us_north.averyveryverylongaxisname.0550.extra"
    flat = raw.lower().replace(".", "_")
    assert atlas_mod.wire_id(raw) == f"{flat[:34]}_{fold(flat) % 0x100000:05x}" == long_id(raw)
    for terrain in TERRAINS:
        atlas = load(terrain)
        seen = {}
        sites = atlas.all_sites()
        assert len(sites) > 300
        for site in sites:
            assert SITE_ID.fullmatch(site.wire_id), site.id
            assert site.wire_id == atlas_mod.wire_id(site.id)
            assert seen.setdefault(site.wire_id, site.id) == site.id
            assert atlas.by_wire_id(site.wire_id) is site
        for base in atlas.bases():
            assert SITE_ID.fullmatch(base.game_id)
            assert atlas.base(base.game_id) is base
        assert len({b.game_id for b in atlas.bases()}) == len(atlas.bases())
        for point in atlas.native_points():
            # the id rounds the game's raw origin (half away from zero); the row carries it to 0.1 m
            match = re.fullmatch(r"nsp_(-?\d+)_(-?\d+)", point.game_id)
            assert match and abs(int(match.group(1)) - point.x) <= 0.55 and abs(int(match.group(2)) - point.z) <= 0.55
        assert len({n.game_id for n in atlas.native_points()}) == len(atlas.native_points())


# Census ids Core 1.0.15 enumerated on a dedicated Everon server (AI War - Everon layer). Nine of the thirteen
# bases have no entity name, so their id is base_<x>_<z> in whole metres; four stock patrol points sit within
# 0.05 m of a half metre, so their ids come from the raw origin, not from the 0.1 m value.
MEASURED_EVERON_BASES = {
    "base.we.Briars": "base_briars", "base.we.HQNorth": "base_hqnorth", "base.we.HQSouth": "base_hqsouth",
    "base.we.LongHill": "base_longhill", "base.we.LocationLeMoule": "base_2595_5385",
    "base.we.LocationKervel": "base_2625_4892", "base.we.LocationVilleneuf": "base_2930_5939",
    "base.we.LoactionSheperdsPond": "base_3300_4463", "base.we.LocationMilitaryBase_AA": "base_3504_5819",
    "base.we.LocationRichemont": "base_3802_5006", "base.we.LocationWolfHill": "base_4129_4048",
    "base.we.LocationPinewoodLake": "base_4203_5533", "base.we.LocationValley": "base_4627_4750",
}
MEASURED_EVERON_NATIVES = (
    "nsp_1302_6017 nsp_1303_6015 nsp_1790_5905 nsp_1922_5160 nsp_1924_5161 nsp_2094_5435 nsp_2158_5924 "
    "nsp_2158_5926 nsp_2601_5375 nsp_2603_5373 nsp_2637_4891 nsp_2639_4891 nsp_2932_5950 nsp_2933_5952 "
    "nsp_2946_5188 nsp_3054_5191 nsp_3068_5246 nsp_3071_5338 nsp_3096_5217 nsp_3277_5131 nsp_3287_4460 "
    "nsp_3288_4460 nsp_3492_5826 nsp_3494_5825 nsp_3813_5002 nsp_3815_5001 nsp_4035_4763 nsp_4132_4034 "
    "nsp_4132_4036 nsp_4201_5544 nsp_4201_5546 nsp_4353_4317 nsp_4635_4741 nsp_4636_4739 nsp_4783_4393 "
    "nsp_5119_4006 nsp_5119_4007").split()
ARLAND_BASES = {
    "base.AirportNorth": "base_airportnorth", "base.ArlevilleBase": "base_arlevillebase",
    "base.BeauregardBase": "base_beauregardbase", "base.Farm": "base_farm", "base.HQEast": "base_hqeast",
    "base.HQWest": "base_hqwest", "base.MilitarySouth": "base_militarysouth", "base.MossHill": "base_mosshill",
    "relay.Tower": "base_tower",
}


def test_game_ids_equal_the_census_ids_core_enumerates():
    everon, arland = load("everon"), load("arland")
    assert {b.id: b.game_id for b in everon.bases()} == MEASURED_EVERON_BASES
    assert sorted(n.game_id for n in everon.native_points()) == sorted(MEASURED_EVERON_NATIVES)
    assert {b.id: b.game_id for b in arland.bases()} == ARLAND_BASES
    lemoule = everon.base("base_2595_5385")
    assert lemoule is everon.base("base.we.LocationLeMoule") and lemoule.name == "Le Moule" and lemoule.control_point
    assert everon.base("base_locationlemoule") is None and everon.base("base_we_locationlemoule") is None
    for atlas in (everon, arland):
        for base in atlas.bases():
            assert base.wire_id == base.game_id                  # a base travels by the id Core enumerates
        captures = [o for d in atlas.draws() for o in atlas.objectives(d.id) if o.kind == "native_base_capture"]
        assert captures
        for objective in captures:
            assert objective.wire_id == atlas.base(objective.site).game_id
    assert lemoule.wire_id == "base_2595_5385"
    for raw, expected in (("base_hqnorth", "base_hqnorth"), ("obj.E.1716_1271", "obj_e_1716_1271"),
                          ("a" * 41, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa_50f8a"),
                          ("post_Longhill-Road.Checkpoint.North_East_Approach_2", "post_longhill_road_checkpoint_nort_014df")):
        assert atlas_mod.wire_id(raw) == expected          # the vectors WP-M1 pins for Core, the atlas and WP-Q1


def test_draw_mapping_from_census_ids():
    everon, arland = load("everon"), load("arland")
    assert everon.draw_for_hq("base_hqnorth") == "us_north"
    assert everon.draw_for_hq("base_hqsouth") == "us_south"
    assert everon.draw_for_hq("base.we.HQNorth") == "us_north"
    assert arland.draw_for_hq("base_hqeast") == "E"
    assert arland.draw_for_hq("base_hqwest") == "W"
    assert arland.draw_for_hq("base_hqnorth") is None
    assert everon.draw_for_hq("base_longhill") is None
    longhill = everon.by_wire_id("post_longhill_road")
    assert longhill is not None and longhill.id == "cand.2094_5435"
    assert everon.by_wire_id("post_richemont_road").id == "cand.4035_4763"


# The ids DESIGN.md section 1 quotes, by terrain. Rows the public atlas withholds are checked by the private
# atlas checker, not here.
DESIGN_IDS = {
    "everon": ["base.we.HQNorth", "base.we.HQSouth", "cand.1650_5723", "cand.1679_5948", "cand.1721_5672",
               "cand.1938_5901", "cand.1970_5527", "cand.2001_5862", "cand.2216_5560", "cand.2273_6034", "cand.2362_6156",
               "cand.2438_6250", "cand.2439_5438", "cand.2487_5390", "cand.2516_5810", "cand.2542_5349", "cand.2565_5976",
               "cand.2750_5300", "cand.2858_6274", "cand.2922_6418", "cand.3275_5133", "cand.3819_5436", "cand.3896_5200",
               "cand.3955_4799", "cand.4219_4526", "cand.4485_4650", "cand.4579_4974", "cand.4687_3986", "cand.4713_4950",
               "cand.4898_4567", "cand.5336_4600", "cand.5697_3973", "cand.5744_4357", "cand.5864_4364", "cand.6016_3392",
               "cand.6111_4387", "cand.4215_4266", "cand.2462_5338", "parking.HQNorth.1422_5994", "parking.HQSouth.5016_4123"],
    "arland": ["base.HQEast", "base.HQWest", "amb.1392_3036", "amb.2229_797", "amb.2457_2871", "amb.2537_807",
               "amb.2692_906", "amb.2818_1167", "gp2.1530_2270", "gp2.1715_2433", "gp2.908_2223", "obj.E.1463_1163",
               "obj.E.1716_1271", "obj.E.1954_1461", "obj.E.2526_1106", "obj.W.1366_2940", "obj.W.1496_2917",
               "obj.W.860_3527", "op.774_2676", "rb.1853_3050", "rb.1954_1461", "rb.2105_2426", "rb.1452_3191"],
}


@pytest.mark.parametrize("terrain", TERRAINS)
def test_every_site_quoted_in_the_design_resolves(terrain):
    atlas = load(terrain)
    for sid in DESIGN_IDS[terrain]:
        assert atlas.site(sid) is not None or atlas.base(sid) is not None, sid


def test_design_examples_keep_their_positions():
    everon, arland = load("everon"), load("arland")
    r01 = everon.site("cand.1650_5723")
    assert (r01.x, r01.y, r01.z) == (1650.1, 72.1, 5722.7)
    assert r01.info("us_north").road_m == 568 and r01.info("us_north").axis == "LeMoule"
    bald = arland.site("obj.E.1716_1271")
    assert (bald.x, bald.z) == (1715.8, 1271.3)
    assert "starter_objective" in bald.roles


# ── Rules the atlas pre-screens ──

def test_refusal_vectors_built_from_base_coordinates():
    arland = load("arland")
    hq = arland.base("base.HQEast")
    # a hold 11.6 m from the HQEast flag: inside the hold circle rule in draw E, inside the enemy HQ ring in draw W
    hold = (hq.x + 11.6 * math.sin(math.radians(250.0)), hq.z + 11.6 * math.cos(math.radians(250.0)))
    assert "hold_ring" in arland.prescreen("E", *hold, use="hold", r=30)
    assert "enemy_hq" in arland.prescreen("W", *hold, use="hold", r=30)
    # a team 189 m from the HQEast flag: inside the start ring
    team = (hq.x + 189.0, hq.z)
    assert "start_ring" in arland.prescreen("E", *team)
    # the same team 600 m out on open ground passes the start ring
    assert "start_ring" not in arland.prescreen("E", hq.x + 600.0, hq.z + 300.0)


def test_lighthouse_fails_the_hold_circle_and_bald_ridge_passes():
    arland = load("arland")
    lighthouse = arland.site("obj.E.1463_1163")
    assert "hold_ring" in arland.prescreen("E", lighthouse.x, lighthouse.z, use="hold", r=30)
    bald = arland.site("obj.E.1716_1271")
    assert "hold_ring" not in arland.prescreen("E", bald.x, bald.z, use="hold", r=30)
    objective = next(o for o in arland.objectives("E") if o.site == "obj.E.1463_1163")
    assert objective.kind == "hold_zone" and objective.r == 30 and objective.ring_overlap_m == 25.2


def test_heath_point_fails_the_road_detour_rule():
    arland = load("arland")
    heath = arland.site("obj.W.860_3527").info("W")
    assert heath.road_detour is True
    assert arland.site("obj.E.1716_1271").info("E").road_detour is False
    assert arland.site("obj.W.1496_2917").info("W").road_detour is False


# DESIGN.md 1 rows that the static rules must let through, per (terrain, draw, site, tier, use), and the rows
# DESIGN.md 1 and 3.4 say the rules refuse, with the refusing code.
DESIGN_PASS = [
    ("everon", "us_north", "cand.1650_5723", 0, "post"), ("everon", "us_north", "cand.2362_6156", 0, "post"),
    ("everon", "us_north", "cand.1970_5527", 0, "post"), ("everon", "us_north", "cand.1721_5672", 0, "post"),
    ("everon", "us_north", "cand.2516_5810", 1, "post"), ("everon", "us_north", "cand.2858_6274", 1, "post"),
    ("everon", "us_north", "cand.2487_5390", 2, "post"), ("everon", "us_north", "cand.2439_5438", 2, "post"),
    ("everon", "us_north", "cand.2438_6250", 2, "post"), ("everon", "us_north", "cand.2750_5300", 3, "post"),
    ("everon", "us_north", "cand.2216_5560", 3, "post"), ("everon", "us_north", "cand.2565_5976", 3, "post"),
    ("everon", "us_north", "cand.2922_6418", 3, "post"), ("everon", "us_north", "cand.2542_5349", 3, "post"),
    ("everon", "us_south", "cand.4687_3986", 0, "post"), ("everon", "us_south", "cand.4898_4567", 0, "post"),
    ("everon", "us_south", "cand.5336_4600", 0, "post"), ("everon", "us_south", "cand.5744_4357", 0, "post"),
    ("everon", "us_south", "cand.5697_3973", 0, "post"), ("everon", "us_south", "cand.6111_4387", 0, "post"),
    ("everon", "us_south", "cand.4219_4526", 1, "post"), ("everon", "us_south", "cand.6016_3392", 1, "post"),
    ("everon", "us_south", "cand.4713_4950", 2, "post"), ("everon", "us_south", "cand.3819_5436", 2, "post"),
    ("everon", "us_south", "cand.3955_4799", 2, "post"), ("everon", "us_south", "cand.3896_5200", 2, "post"),
    ("everon", "us_south", "cand.5864_4364", 2, "post"),
    ("arland", "E", "obj.E.1716_1271", 0, "hold"), ("arland", "E", "amb.2229_797", 0, "post"),
    ("arland", "E", "rb.1954_1461", 0, "post"), ("arland", "E", "amb.2537_807", 1, "post"),
    ("arland", "E", "amb.2818_1167", 1, "post"), ("arland", "E", "amb.2692_906", 2, "post"),
    ("arland", "W", "obj.W.1496_2917", 0, "hold"), ("arland", "W", "obj.W.1496_2917", 0, "post"),
    ("arland", "W", "rb.1853_3050", 0, "post"), ("arland", "W", "gp2.1715_2433", 1, "post"),
    ("arland", "W", "gp2.908_2223", 1, "post"), ("arland", "W", "gp2.1530_2270", 1, "post"),
    ("arland", "W", "rb.2105_2426", 2, "post"), ("arland", "W", "amb.2457_2871", 2, "post"),
]
DESIGN_REFUSE = [
    ("everon", "us_north", "cand.1938_5901", 0, "post", "base_ring"), ("everon", "us_north", "cand.2273_6034", 0, "post", "base_ring"),
    ("everon", "us_north", "cand.2001_5862", 0, "post", "base_ring"), ("everon", "us_north", "cand.2462_5338", 0, "post", "base_ring"),
    ("everon", "us_south", "cand.4485_4650", 0, "post", "base_ring"), ("everon", "us_south", "cand.4215_4266", 0, "post", "base_ring"),
    ("everon", "us_south", "cand.4579_4974", 1, "post", "base_ring"), ("arland", "W", "op.774_2676", 0, "post", "base_ring"),
    ("everon", "us_north", "cand.1679_5948", 0, "post", "start_ring"), ("arland", "W", "amb.1392_3036", 0, "post", "start_ring"),
    ("arland", "W", "rb.1452_3191", 0, "post", "start_ring"), ("arland", "W", "obj.W.1366_2940", 0, "hold", "native_spawn"),
    ("arland", "E", "obj.E.1463_1163", 0, "hold", "hold_ring"),
]


def test_design_examples_pass_the_prescreen_and_its_refusals_hold():
    for terrain, draw, sid, tier, use in DESIGN_PASS:
        atlas = load(terrain)
        site = atlas.site(sid)
        codes = atlas.prescreen(draw, site.x, site.z, use=use, r=30 if use == "hold" else 0, tier=tier)
        assert codes == (), (terrain, draw, sid, codes)
    for terrain, draw, sid, tier, use, code in DESIGN_REFUSE:
        atlas = load(terrain)
        site = atlas.site(sid)
        codes = atlas.prescreen(draw, site.x, site.z, use=use, r=30 if use == "hold" else 0, tier=tier)
        assert code in codes, (terrain, draw, sid, codes)
    # H1b binds tiers 0 and 1 only: the Le Moule garrison of DESIGN.md 1.3 (107 m from that base) is a tier 2 row
    everon = load("everon")
    lemoule = everon.site("cand.2487_5390")
    assert "base_ring" in everon.prescreen("us_north", lemoule.x, lemoule.z, tier=1)
    assert "base_ring" not in everon.prescreen("us_north", lemoule.x, lemoule.z, tier=2)


def test_a_point_that_is_not_a_number_never_passes_the_prescreen():
    atlas = load("everon")
    for x, z in ((math.nan, 5000.0), (2000.0, math.inf), (-math.inf, math.nan)):
        assert atlas.prescreen("us_north", x, z) == ("bad_number",)
        assert atlas.wire_m(x, z) == 0.0 and atlas.native_m(x, z) == 0.0
    assert atlas.prescreen("nope", 2000.0, 5000.0) == ("unknown_draw",)


@pytest.mark.parametrize("terrain", TERRAINS)
def test_distance_queries_are_exact_and_bounded_in_time(terrain):
    import time
    atlas = load(terrain)
    document = json.loads(lf_bytes(f"{terrain}-atlas.json"))
    wire = [(w[0], w[1]) for w in document["wire"]]
    natives = [(n["x"], n["z"]) for n in document["native_spawn_points"]]

    def brute(points, x, z):
        return min(9999.0, min(math.hypot(x - px, z - pz) for px, pz in points))

    sites = [s for s in atlas.all_sites() if s.kind in ("seed", "corridor", "parking")]
    for site in sites:
        # the stored value was measured at the published position: the query reproduces it
        assert abs(atlas.wire_m(site.x, site.z) - site.wire_m) <= 0.11, site.id
        assert abs(atlas.native_m(site.x, site.z) - site.native_m) <= 0.11, site.id
    x0, z0, x1, z1 = atlas.bounds
    probes = [(x0 + (x1 - x0) * i / 9, z0 + (z1 - z0) * j / 9) for i in range(10) for j in range(10)]
    probes += [(-50_000.0, -50_000.0), (x1 * 3, z1 * 3), (x0, z1), (x1, z0), (1e7, -1e7)]
    for x, z in probes:
        assert atlas.wire_m(x, z) == brute(wire, x, z)
        assert atlas.native_m(x, z) == brute(natives, x, z)
    # a query is one pass over a few hundred points, wherever the point lies (a grid ring search took 85 s for
    # a point 50 km off the map and seconds at the map's corners); the bound is loose so a loaded host passes
    started = time.perf_counter()
    for _ in range(4):
        for x, z in probes:
            atlas.wire_m(x, z)
            atlas.native_m(x, z)
        for draw in atlas.draws():
            for site in atlas.candidates(draw.id) + atlas.corridors(draw.id):
                atlas.prescreen(draw.id, site.x, site.z)
    assert time.perf_counter() - started < 10.0


@pytest.mark.parametrize("terrain", TERRAINS)
def test_package_slots_stand_outside_their_draws_start_ring_and_off_wire(terrain):
    atlas = load(terrain)
    count = 0
    for draw in atlas.draws():
        for scenario in atlas.scenarios:
            for package in atlas.packages(scenario, draw.id):
                for slot in package.slots:
                    site = atlas.site(slot.site)
                    assert site is not None, (package.id, slot.site)
                    assert dist(site.x, site.z, draw.us_xyz[0], draw.us_xyz[2]) >= 300.0, (package.id, slot.site)
                    assert site.wire_m >= 25.0, (package.id, slot.site)
                    assert slot.force is None or slot.force in atlas.forces()
                    count += 1
    assert count > 50


@pytest.mark.parametrize("terrain", TERRAINS)
def test_stock_seed_and_other_world_sites_are_never_fortified(terrain):
    atlas = load(terrain)
    fortified = 0
    for draw in atlas.draws():
        for site in atlas.candidates(draw.id) + atlas.corridors(draw.id):
            if site.prov in ("stock_seed", "other_world"):
                assert site.fortified is False, site.id
            if site.fortified:
                assert site.prov in ("production", "authored_cover"), site.id
                fortified += 1
    assert fortified > 0


def test_spawn_capable_bases_are_every_non_hq_base():
    everon, arland = load("everon"), load("arland")
    assert len(everon.spawn_capable_bases()) == 11
    assert len(arland.spawn_capable_bases()) == 6
    for atlas in (everon, arland):
        for base in atlas.bases():
            assert base.spawn_when_owned == (base.kind == "base" and not base.hq_capable)
    relay = arland.base("base_tower")
    assert relay is arland.base("relay.Tower") and relay.kind == "relay" and not relay.spawn_when_owned


# ── Corridors and exits ──

@pytest.mark.parametrize("terrain", TERRAINS)
def test_corridor_rows_every_50_m_along_known_axes(terrain):
    atlas = load(terrain)
    for draw in atlas.draws():
        axes = {a.id for a in draw.axes}
        assert draw.main_axis in axes
        last = {}
        for site in atlas.corridors(draw.id):
            assert site.kind == "corridor" and site.draw == draw.id and site.axis in axes
            assert site.chainage_m % 50 == 0 and 50 <= site.chainage_m <= 2500
            assert site.chainage_m > last.get(site.axis, 0)
            last[site.axis] = site.chainage_m
            assert site.feat["road_off_m"] >= 10.0
            assert site.info(draw.id).road_src == "corridor"
            assert site.chainage_bin(draw.id) == site.chainage_m // 100
        for axis in axes:
            chain = [s.chainage_m for s in atlas.corridors(draw.id, axis)]
            gaps = [b - a for a, b in zip(chain, chain[1:])]
            assert sum(1 for g in gaps if g > 50) <= 1 and all(g <= 100 for g in gaps), (draw.id, axis)


def test_parking_and_loops_per_draw():
    everon, arland = load("everon"), load("arland")
    north = [s.id for s in everon.parking("us_north")]
    south = [s.id for s in everon.parking("us_south")]
    assert "parking.HQNorth.1422_5994" in north and "parking.HQSouth.5016_4123" in south
    assert not set(north) & set(south)
    for sid, draw in [(s, "us_north") for s in north] + [(s, "us_south") for s in south]:
        site = everon.site(sid)
        d = everon.draw(draw)
        assert "utility_vehicle" in site.roles and dist(site.x, site.z, d.us_xyz[0], d.us_xyz[2]) <= 300.0
    # the Arland study rated no parking: the utility row (mode full only, default off on Arland) has no site there
    assert arland.parking("E") == [] and arland.parking("W") == []
    for atlas in (everon, arland):
        for draw in atlas.draws():
            loops = atlas.loops(draw.id)
            assert len(loops) >= 10
            for loop in loops:
                assert len(loop.waypoints) >= 2 and draw.id in loop.per_draw
                for waypoint in loop.waypoints:
                    assert atlas.by_wire_id(atlas_mod.wire_id(waypoint.site)) is atlas.site(waypoint.site)
    assert everon.parking("nope") == [] and everon.loops("nope") == []


def tier0_ok(atlas, draw, site, side_sites=()):
    info = site.info(draw.id)
    if info is None or info.road_m is None or not 350 <= info.road_m <= 1500:
        return False
    if atlas.prescreen(draw.id, site.x, site.z, tier=0):
        return False
    if info.los_to_spawn or info.road_detour or site.in_base_radius or "on_structure" in site.flags:
        return False
    return all(dist(site.x, site.z, x, z) >= r + 60 for x, z, r in side_sites)


EXPECTED_EXITS = {("everon", "us_north"): ["LeMoule", "LongHill"], ("everon", "us_south"): ["Richemont", "Valley"],
                  ("arland", "E"): ["MilitaryTrainingArea", "ArlevilleHeights"],
                  ("arland", "W"): ["MilitaryTrainingArea", "Beauregard", "Farm"]}


@pytest.mark.parametrize("terrain", TERRAINS)
def test_each_open_exit_has_four_tier0_corridor_candidates(terrain):
    atlas = load(terrain)
    for draw in atlas.draws():
        exits = atlas.open_exits(draw.id, 1500)
        assert exits == EXPECTED_EXITS[(terrain, draw.id)]
        assert len(exits) >= 2
        for axis in exits:
            good = [s for s in atlas.corridors(draw.id, axis) if tier0_ok(atlas, draw, s)]
            assert len(good) >= 4, (terrain, draw.id, axis, len(good))
        assert atlas.open_exits(draw.id, 300) == []
        assert set(atlas.open_exits(draw.id, 4600)) >= set(exits)
    assert atlas.open_exits("nope", 1500) == []


# The wire entities the diagnostic probe measured on a dedicated server at the Longhill and Richemont posts
# (x, z); the table must reproduce each within 5 m.
PROBE_WIRE = [(2092.18, 5432.48), (2101.67, 5436.02), (2099.48, 5438.59), (2101.21, 5437.70),
              (4043.57, 4757.87), (4021.93, 4774.58), (4021.94, 4772.81), (4023.41, 4771.46)]


def test_wire_table_reproduces_the_probe_measurements():
    everon = load("everon")
    for x, z in PROBE_WIRE:
        assert everon.wire_m(x, z) <= 5.0, (x, z)
    longhill = everon.site("cand.2094_5435")
    assert longhill.wire_m < 25.0                  # the authored checkpoint carries razor wire
    assert everon.wire_m(5000.0, 9000.0) > 100.0


# ── Map knowledge ──

@pytest.mark.parametrize("terrain", TERRAINS)
def test_guidance_anchors_equal_terrain_maps_to_the_last_digit(terrain):
    assert load(terrain).guidance_anchors() == list(terrain_maps.TERRAINS[terrain].places)


@pytest.mark.parametrize("terrain", TERRAINS)
def test_named_locations_lie_on_their_own_terrain(terrain):
    atlas = load(terrain)
    names = atlas.named_locations()
    assert len(names) >= 15
    assert len({n.id for n in names}) == len(names)
    x0, z0, x1, z1 = atlas.bounds
    for n in names:
        assert x0 <= n.x <= x1 and z0 <= n.z <= z1 and n.name
    if terrain == "arland":
        assert all(n.name_key for n in names)


def test_policy_zones_per_scenario():
    everon, arland = load("everon"), load("arland")
    zones = arland.zones("conflict", "E")
    assert zones and all(isinstance(z, Zone) and z.kind == "no_vehicle" for z in zones)
    assert len(zones) <= 64
    minefields = [z for z in arland.atlas_zones() if z.kind == "minefield"]
    assert len(zones) == len(minefields) and arland.zones("conflict", "W") == zones
    for zone, mine in zip(zones, minefields):
        assert (zone.x, zone.z) == (mine.x, mine.z) and zone.r == math.ceil(mine.r) and 1 <= zone.r <= 5000
    # Everon's stock minefields lie in the stock worlds only, not in production: advisory, never a policy zone
    assert any(z.kind == "stock_minefield" for z in everon.atlas_zones())
    assert everon.zones("ai_war_everon", "us_north") == []
    assert everon.zones("relay_rush", "us_north") == []          # nothing until the operator installs the file


def test_sectors_use_usable_sites_and_guidance_landmarks():
    for terrain in TERRAINS:
        atlas = load(terrain)
        anchors = {(x, z) for _name, x, z in atlas.guidance_anchors()}
        for draw in atlas.draws():
            usable = {s.wire_id for s in atlas.candidates(draw.id) + atlas.corridors(draw.id)}
            sectors = atlas.sectors(draw.id, usable)
            assert sectors is not None and len(sectors) == 2
            first, second = sectors
            assert first.landmark in anchors and second.landmark in anchors
            ux, uz = draw.us_xyz[0], draw.us_xyz[2]
            assert 400.0 <= dist(first.anchor[0], first.anchor[1], ux, uz) <= 900.0
            assert dist(second.anchor[0], second.anchor[1], ux, uz) > 400.0
            assert atlas.sectors(draw.id, set()) is None


def director_sector_pattern():
    import dynamic_world
    field = dynamic_world.DirectorNode.model_fields["sector_id"]
    return next(m.pattern for m in field.metadata if getattr(m, "pattern", None))


@pytest.mark.parametrize("terrain", TERRAINS)
def test_sector_anchors_come_from_the_usable_set_and_ids_fit_the_director(terrain):
    # the Director's node model pins sector ids (Arland's draws are "E" and "W"); an anchor is always a usable site,
    # the second on the main axis beyond the first by road
    atlas = load(terrain)
    pattern = director_sector_pattern()
    for draw in atlas.draws():
        pool = [s for s in atlas.corridors(draw.id) + atlas.candidates(draw.id)]
        usable = {s.wire_id for k, s in enumerate(pool) if k % 3 != 1}
        sectors = atlas.sectors(draw.id, usable)
        assert sectors is not None, (terrain, draw.id)
        ids = [s.id for s in sectors]
        assert ids == [f"{draw.id.lower()}_near", f"{draw.id.lower()}_far"]
        assert all(re.fullmatch(pattern, sid) for sid in ids), ids
        chosen = []
        for sector in sectors:
            site = next(s for s in pool if (s.x, s.z) == sector.anchor and s.wire_id in usable)
            chosen.append(site)
        first, second = (s.info(draw.id) for s in chosen)
        assert second.axis == draw.main_axis and second.road_m >= first.road_m + 300
        assert dist(chosen[0].x, chosen[0].z, chosen[1].x, chosen[1].z) >= 300.0


# ── Privacy ──

@pytest.mark.parametrize("terrain", TERRAINS)
def test_no_private_row_in_the_public_files(terrain):
    text = lf_bytes(f"{terrain}-atlas.json").decode("ascii")
    document = json.loads(text)
    for key in ("relay_rush", "authored", "rejected", "rejected_seeds", "hand_placed_2026_11_29"):
        assert key not in document
    for word in ("relay_rush_relay", "relay_rush_uplink", "wave_origin", "side_operation", "sop_", "lamentin_harbour",
                 "sawmill_resupply", "hand_placed", "rr_keep_clear", "rr_wave_band", "supply_route_to", "\"prod.", "\"what\""):
        assert word not in text, word
    assert all(p["relay_or_uplink_m"] is None for p in document["parking"])
    assert {z["kind"] for z in document["zones"]} <= {"hq_ring", "enemy_hq_ring", "base_radius", "minefield",
                                                      "stock_minefield", "lake", "offshore", "stock_spawn_blacklist"}
    for package in document["packages"]:
        assert set(package) == {"id", "scenario", "draw", "band", "flavour", "axis", "objective", "eligible", "flags", "slots"}
        if package["scenario"] == "relay_rush":
            assert re.fullmatch(r"pkg\.rr\.[a-z_]+\.[a-z_]+\.[a-z]+\.\d+", package["id"]), package["id"]


# ── Private run-time data ──

def write_private(folder: Path, keep_clear=True, side=True):
    folder.mkdir(parents=True, exist_ok=True)
    if keep_clear:
        (folder / "keep_clear-relay_rush.json").write_text(json.dumps({
            "kind": "aiwar.keep_clear", "version": 1, "terrain": "everon", "scenario": "relay_rush",
            "circles": [{"x": 6000, "z": 7000, "r": 150}, {"x": 6400, "z": 7000, "r": 150}, {"x": 6100, "z": 7300, "r": 15}],
        }), encoding="utf-8")
    if side:
        (folder / "side_sites-everon.json").write_text(json.dumps({
            "kind": "aiwar.side_sites", "version": 1, "terrain": "everon", "scenario": "ai_war_everon",
            "sites": {"sop_test_pickup": {"x": 6000.5, "z": 7000.5, "r": 12}, "sop_test_delivery": {"x": 6200.0, "z": 7100.0, "r": 22}},
        }), encoding="utf-8")


def test_load_private_reads_both_files_when_installed(tmp_path):
    write_private(tmp_path / "opening_state" / "private")
    data = atlas_mod.load_private(tmp_path, "everon", "relay_rush")
    assert data.keep_clear == (Zone("keep_clear", 6000.0, 7000.0, 150), Zone("keep_clear", 6400.0, 7000.0, 150),
                               Zone("keep_clear", 6100.0, 7300.0, 15))
    assert data.side_sites == {}
    everon = load("everon")
    assert everon.zones("relay_rush", "us_north") == list(data.keep_clear)
    assert everon.zones("ai_war_everon", "us_north") == []
    # Relay Rush flags come from the private circles only
    assert everon.private("relay_rush").flags_at(6000.0, 7100.0) == {"rr_keep_clear_fail", "rr_wave_band"}
    assert everon.private("relay_rush").flags_at(6000.0, 7200.0) == {"rr_wave_band"}
    assert everon.private("relay_rush").flags_at(6000.0, 7900.0) == frozenset()
    site = everon.site("cand.1650_5723")
    assert everon.site_flags(site, "ai_war_everon") == site.flags
    side = atlas_mod.load_private(tmp_path, "everon", "ai_war_everon")
    assert side.side_sites == {"sop_test_delivery": (6200.0, 7100.0, 22.0), "sop_test_pickup": (6000.5, 7000.5, 12.0)}
    assert side.keep_clear == ()
    # a state directory that already is the opening state directory works too
    again = atlas_mod.load_private(tmp_path / "opening_state", "everon", "relay_rush")
    assert again.keep_clear == data.keep_clear


def test_load_private_is_empty_when_absent_or_malformed(tmp_path):
    assert atlas_mod.load_private(tmp_path, "everon", "relay_rush") == atlas_mod.PrivateData()
    assert atlas_mod.load_private(tmp_path, "everon", "ai_war_everon").empty
    write_private(tmp_path / "opening_state" / "private")
    assert atlas_mod.load_private(tmp_path, "arland", "conflict").empty
    folder = tmp_path / "opening_state" / "private"
    (folder / "keep_clear-relay_rush.json").write_text(json.dumps({
        "kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": "6000", "z": 7000, "r": 150}]}), encoding="utf-8")
    (folder / "side_sites-everon.json").write_text("{broken", encoding="utf-8")
    assert atlas_mod.load_private(tmp_path, "everon", "relay_rush").empty
    assert atlas_mod.load_private(tmp_path, "everon", "ai_war_everon").empty
    assert load("everon").zones("relay_rush", "us_south") == []
    (folder / "side_sites-everon.json").write_text(json.dumps({
        "kind": "aiwar.side_sites", "version": 1, "sites": {"not_a_sop_id": {"x": 1.0, "z": 2.0, "r": 3}}}), encoding="utf-8")
    assert atlas_mod.load_private(tmp_path, "everon", "ai_war_everon").empty


def test_private_circles_follow_the_installed_file(tmp_path):
    folder = tmp_path / "opening_state" / "private"
    write_private(folder)
    everon = load("everon")
    assert everon.zones("relay_rush", "us_north") == []                   # nothing before load_private ran
    data = atlas_mod.load_private(tmp_path, "everon", "relay_rush")
    assert everon.zones("relay_rush", "us_north") == list(data.keep_clear)
    assert everon.zones("relay_rush", "us_south") == list(data.keep_clear)
    site = everon.site("cand.1650_5723")
    assert everon.site_flags(site, "relay_rush") == site.flags            # far from the test circles
    # the operator removes the file: the next read detaches the circles (the readiness check then reports
    # keep_clear_data_missing and nothing is planned on Relay Rush)
    (folder / "keep_clear-relay_rush.json").unlink()
    assert atlas_mod.load_private(tmp_path, "everon", "relay_rush").empty
    assert everon.zones("relay_rush", "us_north") == []
    assert everon.private("relay_rush") is None
    # other terrains and scenarios never carry the Relay Rush circles
    assert atlas_mod.load_private(tmp_path, "cain", "relay_rush").empty
    assert atlas_mod.load_private(None, "everon", "relay_rush").empty


@pytest.mark.parametrize("body", [
    {"kind": "aiwar.keep_clear", "version": 2, "circles": [{"x": 6000, "z": 7000, "r": 150}]},
    {"kind": "aiwar.side_sites", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 150}]},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": True}]},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 0}]},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 5001}]},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 150.5}]},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 150}] * 65},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 150}, "bad"]},
    {"kind": "aiwar.keep_clear", "version": 1, "circles": {"x": 6000, "z": 7000, "r": 150}},
    ["not", "an", "object"],
])
def test_a_malformed_keep_clear_file_gives_no_circles(tmp_path, body):
    folder = tmp_path / "opening_state" / "private"
    folder.mkdir(parents=True)
    (folder / "keep_clear-relay_rush.json").write_text(json.dumps(body), encoding="utf-8")
    assert atlas_mod.load_private(tmp_path, "everon", "relay_rush").keep_clear == ()
    assert load("everon").zones("relay_rush", "us_north") == []


def test_private_files_above_the_size_cap_or_not_finite_are_ignored(tmp_path):
    folder = tmp_path / "opening_state" / "private"
    folder.mkdir(parents=True)
    pad = " " * atlas_mod.MAX_PRIVATE_BYTES
    (folder / "keep_clear-relay_rush.json").write_text(json.dumps({
        "kind": "aiwar.keep_clear", "version": 1, "circles": [{"x": 6000, "z": 7000, "r": 150}]}) + pad, encoding="utf-8")
    assert atlas_mod.load_private(tmp_path, "everon", "relay_rush").empty
    (folder / "side_sites-everon.json").write_text(
        '{"kind": "aiwar.side_sites", "version": 1, "sites": {"sop_a": {"x": NaN, "z": 1.0, "r": 3}}}', encoding="utf-8")
    assert atlas_mod.load_private(tmp_path, "everon", "ai_war_everon").empty


# ── Read-only module ──

def test_module_imports_no_model_client_and_writes_nothing():
    source = (HERE / "terrain_atlas.py").read_text(encoding="utf-8")
    for forbidden in ("import random", "time.time", "datetime", "write_text", "open(", "requests", "httpx", "agents"):
        assert forbidden not in source, forbidden
