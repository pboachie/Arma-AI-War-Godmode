"""Terrain atlas: static map knowledge for the opening planner, generated offline from game data.

The two atlas files (``everon-atlas.json``, ``arland-atlas.json``, schema 2) are produced by a private,
deterministic generator from game files the terrain studies decoded (heightmaps, road splines, the
production worlds and their composition prefabs, and the two planner seeds). Each file has a co-located
``*.NOTICE.md`` with source, method, bounds, SHA-256 and licence.

The atlas is the lowest of three authorities: it proposes candidate sites and supplies priors and test
fixtures. Nothing in it is used in play until the running game has validated it (the census and probe
verdicts of ``opening_census``). It is loaded once per terrain, validated (schema, content digest, wire
ids), and never written. A missing or invalid atlas is not silent: ``load_atlas`` returns ``None``,
``atlas_state`` answers ``missing`` and a warning is logged once.

Private run-time data (Relay Rush keep-clear circles, Everon side-operation sites) never ships in the
repository. The operator installs it under ``GODMODE_STATE_DIR/opening_state/private/``;
``load_private`` reads it when present and attaches it to the cached atlas of that terrain.

Nothing here reads the clock, draws a random number, calls a model or writes a file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from opening_wire import Zone, long_id

__all__ = [
    "ATLAS_FILES", "ATLAS_DIR", "SCHEMA_VERSION", "OPEN_EXIT_MIN_POINTS",
    "Atlas", "AtlasError", "Site", "DrawInfo", "Base", "Axis", "Draw", "Band", "Loop", "LoopDraw", "Waypoint",
    "Objective", "ObjectiveDraw", "Package", "PackageSlot", "NativePoint", "NamedLocation", "Sector", "AtlasZone",
    "PrivateData", "wire_id", "load_atlas", "atlas_state", "load_private", "clear_cache", "canonical_digest",
]

LOG = logging.getLogger("godmode.terrain_atlas")

ATLAS_DIR = Path(__file__).resolve().parent
ATLAS_FILES: tuple[str, ...] = ("everon-atlas.json", "arland-atlas.json")
_TERRAIN_FILES = {"everon": "everon-atlas.json", "arland": "arland-atlas.json"}
SCHEMA_VERSION = 2
KIND = "aiwar.terrain_atlas"
MAX_ATLAS_BYTES = 600_000          # hard limit (DESIGN.md 2.2); the build target is 450 kB
OPEN_EXIT_MIN_POINTS = 4           # an exit is open with at least four ring-free road points (one per 50 m)
CORRIDOR_STEP_M = 50
CHAINAGE_BIN_M = 100

PRIVATE_DIRNAME = "private"
KEEP_CLEAR_FILE = "keep_clear-relay_rush.json"
SIDE_SITES_FILE = "side_sites-everon.json"
MAX_PRIVATE_BYTES = 65_536
_SOP_ID = re.compile(r"^sop_[a-z0-9_]{1,36}$")
WAVE_BAND = (66.0, 360.0)          # metres from a relay or uplink where the native code picks wave origins

FORCE_ROLES = ("roadblock", "guard_post", "observation_post", "ambush", "reserve", "patrol")


class AtlasError(ValueError):
    """The atlas file is missing, malformed, or fails a content check."""


def wire_id(atlas_id: str) -> str:
    """The wire site id of an atlas id (WIRE_CONTRACT.md 5.2): lower case, every character outside
    ``a-z0-9`` replaced by ``_``, an id above 40 characters cut with the fold suffix of contract 8."""
    return long_id(atlas_id)


def canonical_digest(document: Mapping) -> str:
    """SHA-256 of the canonical JSON of an atlas document without its ``digest`` member."""
    body = {k: v for k, v in document.items() if k != "digest"}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _freeze(mapping) -> Mapping:
    return MappingProxyType(dict(mapping or {}))


def _d2(ax: float, az: float, bx: float, bz: float) -> float:
    return math.hypot(ax - bx, az - bz)


# ── Records ──

@dataclass(frozen=True, slots=True)
class DrawInfo:
    """A site seen from one draw's start (the US main base of that draw)."""

    ring: str                       # us_hq, first, second, depth, enemy_hq
    straight_m: float | None
    road_m: int | None              # road metres from the start (null where no road is near)
    road_src: str | None            # None = the study's own value; route, est, loop, atlas, corridor
    water_m: float | None           # metres of the straight line from the start that run over water
    axis: str | None
    paths: int | None               # base paths of the draw through the site's junction (traffic share)
    los_to_spawn: bool | None       # terrain line of sight to the start (Arland only; None on Everon)
    bands: tuple[str, ...]

    @property
    def road_detour(self) -> bool:
        """H7: road at least twice the straight distance with 100 m or more of water between."""
        return (self.road_m is not None and self.straight_m is not None and self.water_m is not None
                and self.road_m >= 2 * self.straight_m and self.water_m >= 100.0)


@dataclass(frozen=True, slots=True, eq=False)
class Site:
    """A candidate position (seed site, corridor candidate, loop waypoint or parking spot)."""

    id: str
    wire_id: str
    x: float
    y: float
    z: float
    roles: tuple[str, ...]
    force_hint: Mapping[str, str]
    prov: str                       # production, aiwar, stock_seed, junction, terrain, label, authored_cover,
                                    # authored, other_world, derived, corridor, waypoint
    validate: str                   # spawn_check | full
    native_m: float
    native_exp250: float
    base_id: str | None             # nearest spawn-capable base
    base_m: float | None
    in_base_radius: tuple[str, ...]
    wire_m: float                   # metres to the nearest razor-wire point (atlas prior; the game decides)
    fortified: bool
    flags: frozenset[str]
    per_draw: Mapping[str, DrawInfo]
    feat: Mapping[str, object]
    combines: tuple[str, ...]
    game_id: str | None = None      # census id of an enumerated site the atlas knows (authored posts)
    kind: str = "seed"              # seed | corridor | waypoint | parking
    draw: str | None = None         # corridor: its draw
    axis: str | None = None         # corridor: its axis
    chainage_m: int | None = None   # corridor: road metres along the axis from the start

    def info(self, draw: str) -> DrawInfo | None:
        return self.per_draw.get(draw)

    @property
    def corridor(self) -> bool:
        return self.kind == "corridor"

    def chainage_bin(self, draw: str) -> int | None:
        """The 100 m chainage bin of the site on its draw (corridor chainage, else road distance)."""
        if self.chainage_m is not None and draw == self.draw:
            return self.chainage_m // CHAINAGE_BIN_M
        info = self.per_draw.get(draw)
        if info is None or info.road_m is None:
            return None
        return int(info.road_m) // CHAINAGE_BIN_M


@dataclass(frozen=True, slots=True)
class BaseDraw:
    road_m: int | None
    ring: str
    straight_m: float


@dataclass(frozen=True, slots=True, eq=False)
class Base:
    id: str
    game_id: str                    # census id (CONTRACT_ERRATA E1): base_<entity name>, or base_<x>_<z> when unnamed
    wire_id: str                    # the id on the wire: always equal to game_id (Core enumerates bases)
    name: str
    kind: str                       # base | relay
    x: float
    y: float
    z: float
    radius_m: int
    hq_capable: bool
    control_point: bool
    spawn_when_owned: bool          # H1b: every non-HQ Conflict base until Q1 measures T16
    per_draw: Mapping[str, BaseDraw]


@dataclass(frozen=True, slots=True)
class Axis:
    id: str
    label: str
    exit_bearing_deg: int
    own_from_m: int                 # chainage from which the axis owns its road (shared stretches: earlier axis)
    length_m: int
    routes: int
    ring_free_m: tuple[int, ...]    # chainages of owned road points outside the H1, H1b and H2 rings


@dataclass(frozen=True, slots=True)
class Draw:
    id: str
    us_hq: str
    enemy_hq: str
    us_xyz: tuple[float, float, float]
    enemy_xyz: tuple[float, float, float]
    main_axis: str
    native_first_exp: float         # expected stock FIA heads 300 to 900 m from the start (native reserve prior)
    axes: tuple[Axis, ...]


@dataclass(frozen=True, slots=True)
class Band:
    id: str                         # solo, small, medium, large
    players: tuple[int, int]
    reach_road_m: int
    added_heads_max: Mapping[str, int]
    hostile_limit: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class Waypoint:
    site: str
    x: float
    y: float
    z: float


@dataclass(frozen=True, slots=True)
class LoopDraw:
    ring: str
    trim: tuple[str, ...]           # waypoints inside the start ring of the draw, skipped (out and back)
    large_only: bool                # a waypoint lies in the enemy HQ ring: 16-plus only


@dataclass(frozen=True, slots=True, eq=False)
class Loop:
    id: str
    waypoints: tuple[Waypoint, ...]
    road_m: int | None
    force_hint: str
    per_draw: Mapping[str, LoopDraw]


@dataclass(frozen=True, slots=True)
class ObjectiveDraw:
    road_m: int | None
    ring: str
    axis: str | None
    straight_m: float | None


@dataclass(frozen=True, slots=True, eq=False)
class Objective:
    site: str                       # atlas id: a site (hold zone) or a base (native base capture)
    wire_id: str                    # the site's wire id, or the base's census id for a base capture
    kind: str                       # hold_zone | native_base_capture
    r: int
    hold_s: int | None
    ring_overlap_m: float | None
    x: float
    z: float
    per_draw: Mapping[str, ObjectiveDraw]


@dataclass(frozen=True, slots=True)
class PackageSlot:
    site: str
    role: str
    force: str | None


@dataclass(frozen=True, slots=True, eq=False)
class Package:
    id: str
    scenario: str
    draw: str
    band: str
    flavour: str
    axis: str | None
    objective: str | None
    eligible: bool
    flags: tuple[str, ...]
    slots: tuple[PackageSlot, ...]


@dataclass(frozen=True, slots=True)
class NativePoint:
    id: str
    game_id: str                    # census id nsp_<x>_<z> (whole metres, half away from zero)
    x: float
    z: float
    group: str
    heads_exp: float
    faction: str
    hq_removed: bool


@dataclass(frozen=True, slots=True)
class NamedLocation:
    id: str
    name: str
    name_key: str | None
    kind: str
    x: float
    z: float


@dataclass(frozen=True, slots=True)
class Sector:
    """Same fields as ``match_director.Sector``: a dashboard centre, a usable census site as the anchor,
    and a guidance landmark from the frozen anchors (the game snaps guidance to those within 3 m)."""

    id: str
    label: str
    center: tuple[float, float]
    anchor: tuple[float, float]
    landmark: tuple[float, float]


@dataclass(frozen=True, slots=True)
class AtlasZone:
    id: str
    kind: str                       # hq_ring, enemy_hq_ring, base_radius, minefield, stock_minefield, lake, ...
    x: float
    z: float
    r: float
    draw: str | None
    scenario: str | None


@dataclass(frozen=True)
class PrivateData:
    """Operator-installed run-time data that never ships in the repository (DESIGN.md 2.2)."""

    keep_clear: tuple[Zone, ...] = ()
    side_sites: dict[str, tuple[float, float, float]] = field(default_factory=dict)   # sop_ id -> (x, z, r)

    @property
    def empty(self) -> bool:
        return not self.keep_clear and not self.side_sites

    def flags_at(self, x: float, z: float) -> frozenset[str]:
        """Relay Rush flags computed from the private circles: ``rr_keep_clear_fail`` inside any keep-clear
        circle, ``rr_wave_band`` 66 to 360 m from a relay or uplink (the 150 m circles)."""
        out = set()
        for zone in self.keep_clear:
            d = _d2(x, z, zone.x, zone.z)
            if d <= zone.r:
                out.add("rr_keep_clear_fail")
            if zone.r >= 150 and WAVE_BAND[0] <= d <= WAVE_BAND[1]:
                out.add("rr_wave_band")
        return frozenset(out)


class _Points:
    """A fixed point table with an exact nearest-distance query. The tables are small (at most a few hundred
    wire or patrol points per terrain), so one pass over every point is exact and costs microseconds for any
    query point, on the map or far off it. A grid ring search costs seconds far from the points."""

    def __init__(self, points):
        self.points = tuple(points)

    def nearest(self, x: float, z: float) -> float | None:
        if not self.points:
            return None
        return min(math.hypot(x - p[0], z - p[1]) for p in self.points)


def _finite(*values: float) -> bool:
    return all(not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) for v in values)


# ── The atlas ──

class Atlas:
    """A loaded, validated, read-only terrain atlas."""

    def __init__(self, document: Mapping, *, source: str = "") -> None:
        _validate(document)
        self._doc = document
        self.source = source
        self.terrain_id: str = document["terrain"]["id"]
        self.digest: str = document["digest"]
        self.schema_version: int = document["schema_version"]
        self.bounds: tuple[float, ...] = tuple(document["terrain"]["bounds"])
        rect = document["terrain"].get("play_rectangle")
        self.play_rectangle: tuple[float, ...] | None = tuple(rect) if rect else None
        self.scenarios: tuple[str, ...] = tuple(document["terrain"].get("scenarios") or ())
        self._private: dict[str, PrivateData] = {}
        self._lock = threading.Lock()

        self._bases = tuple(self._make_base(b) for b in document["bases"])
        self._base_by_id = {b.id: b for b in self._bases}
        self._base_alias = {}
        for b in self._bases:
            for key in (b.id, b.game_id):          # wire_id equals game_id
                self._base_alias[key] = b
        self._draws = tuple(self._make_draw(d) for d in document["draws"])
        self._draw_by_id = {d.id: d for d in self._draws}
        self._natives = tuple(NativePoint(n["id"], n["game_id"], n["x"], n["z"], n["group"], n["heads_exp"],
                                          n["faction"], bool(n.get("hq_removed"))) for n in document["native_spawn_points"])
        self._native_grid = _Points([(n.x, n.z, n.heads_exp) for n in self._natives])
        self._wire = tuple((w[0], w[1], w[2]) for w in document["wire"])
        self._wire_grid = _Points(self._wire)
        self._bands = tuple(Band(b["id"], tuple(b["players"]), b["reach_road_m"], _freeze(b["added_heads_max"]),
                                 _freeze(b["hostile_limit"])) for b in document["bands"])
        self._zones = tuple(AtlasZone(z["id"], z["kind"], z["x"], z["z"], z["r"], z.get("draw"), z.get("scenario"))
                            for z in document["zones"])

        sites: dict[str, Site] = {}
        for s in document["sites"]:
            sites[s["id"]] = self._make_site(s)
        self._seed_ids = tuple(sorted(sites))
        fields_ = document["corridor_fields"]
        self._corridors: list[Site] = []
        for row in document["corridors"]:
            site = self._make_corridor(dict(zip(fields_, row)))
            sites[site.id] = site
            self._corridors.append(site)
        self._corridors.sort(key=lambda s: (s.draw, s.axis, s.chainage_m))
        self._loops = []
        for lp in document["loops"]:
            loop = self._make_loop(lp)
            self._loops.append(loop)
            for w in loop.waypoints:
                if w.site not in sites:
                    sites[w.site] = self._waypoint_site(w)
        self._sites = sites
        self._by_wire: dict[str, Site] = {}
        for site in sites.values():
            other = self._by_wire.get(site.wire_id)
            if other is not None:
                # loop waypoints and parking spots too: one wire id must name exactly one site (DESIGN.md 2.3)
                raise AtlasError(f"wire id collision between {other.id} and {site.id}")
            self._by_wire[site.wire_id] = site
        for site in sites.values():
            if site.game_id and site.game_id not in self._by_wire:
                self._by_wire[site.game_id] = site
        self._objectives = tuple(self._make_objective(o) for o in document["objectives"])
        self._packages = tuple(Package(p["id"], p["scenario"], p["draw"], p["band"], p["flavour"], p.get("axis"),
                                       p.get("objective"), bool(p.get("eligible", True)), tuple(p.get("flags") or ()),
                                       tuple(PackageSlot(s["site"], s["role"], s.get("force")) for s in p["slots"]))
                               for p in document["packages"])
        self._parking = tuple(document["parking"])
        self._named = tuple(NamedLocation(n["id"], n["name"], n.get("name_key"), n["kind"], n["x"], n["z"])
                            for n in document["named_locations"])
        self._anchors = tuple((a["name"], a["x"], a["z"]) for a in document["guidance_anchors"])

    # ---------------------------------------------------------------- construction helpers
    def _make_base(self, b) -> Base:
        per = {d: BaseDraw(v.get("road_m"), v["ring"], v["straight_m"]) for d, v in b["per_draw"].items()}
        return Base(b["id"], b["game_id"], b["game_id"], b["name"], b["kind"], b["x"], b["y"], b["z"], b["radius_m"],
                    bool(b["hq_capable"]), bool(b["control_point"]), bool(b["spawn_when_owned"]), _freeze(per))

    @staticmethod
    def _make_draw(d) -> Draw:
        axes = tuple(Axis(a["id"], a["label"], a["exit_bearing_deg"], a["own_from_m"], a["length_m"], a["routes"],
                          tuple(a["ring_free_m"])) for a in d["axes"])
        return Draw(d["id"], d["us_hq"], d["enemy_hq"], tuple(d["us_xyz"]), tuple(d["enemy_xyz"]), d["main_axis"],
                    d["native_first_exp"], axes)

    @staticmethod
    def _make_info(v) -> DrawInfo:
        los = v.get("los_to_spawn")
        return DrawInfo(v["ring"], v.get("straight_m"), v.get("road_m"), v.get("road_src"), v.get("water_m"),
                        v.get("axis"), v.get("paths"), None if los is None else bool(los), tuple(v.get("bands") or ()))

    def _make_site(self, s) -> Site:
        kind = "parking" if "utility_vehicle" in s["roles"] else "seed"
        return Site(s["id"], s["wire_id"], s["x"], s["y"], s["z"], tuple(s["roles"]), _freeze(s["force_hint"]), s["prov"],
                    s["validate"], s["native_m"], s["native_exp250"], s.get("base_id"), s.get("base_m"),
                    tuple(s.get("in_base_radius") or ()), s["wire_m"], bool(s["fortified"]), frozenset(s.get("flags") or ()),
                    _freeze({d: self._make_info(v) for d, v in s["per_draw"].items()}), _freeze(s.get("feat")),
                    tuple(s.get("combines") or ()), s.get("game_id"), kind)

    def _make_corridor(self, r) -> Site:
        roles = ["roadblock", "ambush"]
        if r["relief_300_m"] is not None and r["relief_300_m"] >= 10.0:
            roles.append("observation_post")
        roles.sort()
        straight, road_m, ring = r["straight_m"], r["road_m"], r["ring"]
        los = r.get("los")
        info = DrawInfo(ring, straight, road_m, "corridor", r.get("water_m"), r["axis"], None,
                        None if los is None else bool(los), _bands_for(self._doc["bands"], road_m, ring))
        exp = sum(p[2] for p in self._native_grid.points if _d2(r["x"], r["z"], p[0], p[1]) <= 250.0)
        in_radius = tuple(sorted(b.id for b in self._bases
                                 if b.kind == "base" and _d2(r["x"], r["z"], b.x, b.z) <= b.radius_m))
        return Site(r["id"], wire_id(r["id"]), r["x"], r["y"], r["z"], tuple(roles), _freeze({k: "sentry_team" for k in roles}),
                    "corridor", "full", r["native_m"], round(exp, 1), r.get("base_id"), r.get("base_m"), in_radius,
                    r["wire_m"], False, frozenset(), _freeze({r["draw"]: info}),
                    _freeze({"slope_deg": r.get("slope_deg"), "relief_300_m": r["relief_300_m"], "cover": bool(r["cover"]),
                             "road_off_m": r["road_off_m"]}),
                    (), None, "corridor", r["draw"], r["axis"], int(r["chainage_m"]))

    def _waypoint_site(self, w: Waypoint) -> Site:
        wire = self.wire_m(w.x, w.z)
        nat = self._native_grid.nearest(w.x, w.z)
        return Site(w.site, wire_id(w.site), w.x, w.y, w.z, ("patrol_waypoint",), _freeze({}), "waypoint", "full",
                    round(nat, 1) if nat is not None else 9999.0, 0.0, None, None, (), round(wire, 1), False, frozenset(),
                    _freeze({}), _freeze({}), (), None, "waypoint")

    @staticmethod
    def _make_loop(lp) -> Loop:
        wps = tuple(Waypoint(w["site"], w["x"], w["y"], w["z"]) for w in lp["waypoints"])
        per = {d: LoopDraw(v["ring"], tuple(v.get("trim") or ()), bool(v.get("large_only"))) for d, v in lp["per_draw"].items()}
        return Loop(lp["id"], wps, lp.get("road_m"), lp["force_hint"], _freeze(per))

    def _make_objective(self, o) -> Objective:
        per = {d: ObjectiveDraw(v.get("road_m"), v["ring"], v.get("axis"), v.get("straight_m")) for d, v in o["per_draw"].items()}
        base = self._base_by_id.get(o["site"])
        wid = base.game_id if base is not None else wire_id(o["site"])     # a base is named by its census id
        return Objective(o["site"], wid, o["kind"], o["r"], o.get("hold_s"), o.get("ring_overlap_m"),
                         o["x"], o["z"], _freeze(per))

    # ---------------------------------------------------------------- lookups
    def site(self, atlas_id: str) -> Site | None:
        return self._sites.get(atlas_id)

    def all_sites(self) -> list[Site]:
        """Every site the atlas knows (seed sites, parking spots, corridor candidates, loop waypoints), by id."""
        return [self._sites[k] for k in sorted(self._sites)]

    def by_wire_id(self, wire: str) -> Site | None:
        """A site by its wire id, or by the census id of an enumerated site the atlas knows."""
        return self._by_wire.get(wire)

    def base(self, base_id: str) -> Base | None:
        """A base by atlas id (``base.we.LocationLeMoule``) or census id (``base_2595_5385``, also its wire id)."""
        return self._base_alias.get(base_id)

    def bases(self) -> list[Base]:
        return list(self._bases)

    def draws(self) -> list[Draw]:
        return list(self._draws)

    def draw(self, draw_id: str) -> Draw | None:
        return self._draw_by_id.get(draw_id)

    def draw_for_hq(self, hq_site_id: str) -> str | None:
        """The draw whose US main base is ``hq_site_id`` (census id such as ``base_hqnorth``, atlas id or wire id)."""
        base = self.base(hq_site_id)
        if base is None:
            return None
        for d in self._draws:
            if d.us_hq == base.id:
                return d.id
        return None

    def axes(self, draw: str) -> list[Axis]:
        d = self._draw_by_id.get(draw)
        return list(d.axes) if d else []

    def bands(self) -> list[Band]:
        return list(self._bands)

    def band(self, band_id: str) -> Band | None:
        return next((b for b in self._bands if b.id == band_id), None)

    def forces(self) -> dict[str, dict[str, int | None]]:
        return {k: dict(v["heads"]) for k, v in self._doc["forces"].items()}

    def candidates(self, draw: str, role: str | None = None) -> list[Site]:
        """Seed sites (and parking spots) that apply to the draw, optionally with a role. Corridor candidates
        are listed by ``corridors``."""
        out = []
        for sid in self._seed_ids:
            site = self._sites[sid]
            if draw in site.per_draw and (role is None or role in site.roles):
                out.append(site)
        return out

    def corridors(self, draw: str, axis: str | None = None) -> list[Site]:
        """Corridor candidates of the draw, one every 50 m of road, ordered by axis and chainage."""
        return [s for s in self._corridors if s.draw == draw and (axis is None or s.axis == axis)]

    def loops(self, draw: str) -> list[Loop]:
        return [lp for lp in self._loops if draw in lp.per_draw]

    def objectives(self, draw: str) -> list[Objective]:
        return [o for o in self._objectives if draw in o.per_draw]

    def packages(self, scenario: str, draw: str) -> list[Package]:
        return [p for p in self._packages if p.scenario == scenario and p.draw == draw]

    def parking(self, draw: str) -> list[Site]:
        d = self._draw_by_id.get(draw)
        if d is None:
            return []
        return [self._sites[p["site"]] for p in self._parking if p["hq"] == d.us_hq and p["site"] in self._sites]

    def native_points(self) -> list[NativePoint]:
        return list(self._natives)

    def named_locations(self) -> list[NamedLocation]:
        return list(self._named)

    def guidance_anchors(self) -> list[tuple[str, float, float]]:
        return list(self._anchors)

    def atlas_zones(self) -> list[AtlasZone]:
        return list(self._zones)

    def spawn_capable_bases(self) -> list[Base]:
        """H1b: bases that give their owner a player spawn point once captured (every non-HQ Conflict base until
        Q1 measures T16). ``Base`` records: ``id``, ``game_id``, ``wire_id``, ``x``, ``y``, ``z`` and ``radius_m``
        are the members a distance rule needs, named as on ``Site``."""
        return [b for b in self._bases if b.spawn_when_owned]

    def native_reserve(self, draw: str) -> float:
        d = self._draw_by_id.get(draw)
        return d.native_first_exp if d else 0.0

    # ---------------------------------------------------------------- geometry
    def wire_m(self, x: float, z: float) -> float:
        """Metres to the nearest razor-wire point of the production worlds (a pre-screen with a few metres of
        error; the game-side clearance query decides). A point that is not a finite number answers 0.0, the
        careful value: it never passes the H21 pre-screen."""
        if not _finite(x, z):
            return 0.0
        d = self._wire_grid.nearest(x, z)
        return 9999.0 if d is None else min(d, 9999.0)

    def native_m(self, x: float, z: float) -> float:
        """Metres to the nearest stock patrol spawn point (0.0 for a point that is not a finite number)."""
        if not _finite(x, z):
            return 0.0
        d = self._native_grid.nearest(x, z)
        return 9999.0 if d is None else min(d, 9999.0)

    def open_exits(self, draw: str, reach_road_m: int) -> list[str]:
        """H9: axes of the draw with road within ``reach_road_m`` outside the H1, H1b and H2 rings (at least
        four ring-free road points 50 m apart on the stretch the axis owns). Geometric only: verdicts,
        tombstones, quarantines and learning never change it."""
        d = self._draw_by_id.get(draw)
        if d is None:
            return []
        return [a.id for a in d.axes if sum(1 for c in a.ring_free_m if c <= reach_road_m) >= OPEN_EXIT_MIN_POINTS]

    def prescreen(self, draw: str, x: float, z: float, *, use: str = "post", r: int = 0, tier: int = 0,
                  start_m: float = 400.0, native_m: float = 40.0, hazard_m: float = 25.0,
                  capture_m: float = 300.0) -> tuple[str, ...]:
        """Static atlas pre-screen of a point against the start of a draw (codes as the validator's where they
        exist): ``start_ring`` (H1, a post within ``start_m`` of the start), ``hold_ring`` (a hold circle not
        300 + r + 5 m clear of the start), ``enemy_hq`` (H2), ``base_ring`` (H1b, tiers 0 and 1),
        ``native_spawn`` (H3), ``hazard_prop`` (H21). A point that is not a finite number answers only
        ``bad_number`` (the validator's code for check 1). The game's own checks remain the authority."""
        d = self._draw_by_id.get(draw)
        if d is None:
            return ("unknown_draw",)
        if not _finite(x, z):
            return ("bad_number",)
        out = []
        ux, uz = d.us_xyz[0], d.us_xyz[2]
        start = _d2(x, z, ux, uz)
        if use == "hold":
            if start < 300.0 + r + 5.0:
                out.append("hold_ring")
        elif start < start_m:
            out.append("start_ring")
        if _d2(x, z, d.enemy_xyz[0], d.enemy_xyz[2]) < 900.0:
            out.append("enemy_hq")
        if tier <= 1 and use != "hold" and any(_d2(x, z, b.x, b.z) < capture_m for b in self.spawn_capable_bases()):
            out.append("base_ring")
        if use != "vehicle" and self.native_m(x, z) < native_m:
            out.append("native_spawn")
        if use != "vehicle" and self.wire_m(x, z) < hazard_m:
            out.append("hazard_prop")
        return tuple(out)

    # ---------------------------------------------------------------- policy zones and private data
    def zones(self, scenario: str, draw: str) -> list[Zone]:
        """Policy circles for the scenario and draw (WIRE_CONTRACT.md 4.3): the Arland production minefields as
        ``no_vehicle``; on ``relay_rush`` the operator-installed keep-clear circles once ``load_private`` has read
        them for that scenario in this process, and nothing otherwise (the readiness check then reports
        ``keep_clear_data_missing``). The result already holds those private circles: a caller must not add
        ``PrivateData.keep_clear`` again. Everon's ``stock_minefield`` zones are advisory only (the production
        worlds carry no mines) and are not sent."""
        out: list[Zone] = []
        for z in self._zones:
            if z.kind == "minefield" and z.scenario in (None, scenario) and (z.draw in (None, draw)):
                out.append(Zone("no_vehicle", z.x, z.z, max(1, int(math.ceil(z.r)))))
        with self._lock:
            private = self._private.get(scenario)
        if private is not None:
            out.extend(private.keep_clear)
        return out

    def attach_private(self, scenario: str, data: PrivateData | None) -> None:
        with self._lock:
            if data is None or data.empty:
                self._private.pop(scenario, None)
            else:
                self._private[scenario] = data

    def private(self, scenario: str) -> PrivateData | None:
        with self._lock:
            return self._private.get(scenario)

    def site_flags(self, site: Site | str, scenario: str) -> frozenset[str]:
        """The site's flags plus the private Relay Rush flags (``rr_keep_clear_fail``, ``rr_wave_band``) when the
        keep-clear data of ``scenario`` is attached. The public atlas never carries those two flags."""
        s = self._sites.get(site) if isinstance(site, str) else site
        if s is None:
            return frozenset()
        private = self.private(scenario)
        if private is None:
            return s.flags
        return s.flags | private.flags_at(s.x, s.z)

    # ---------------------------------------------------------------- Director sectors (decision 10)
    def sectors(self, draw: str, usable: set[str]) -> list[Sector] | None:
        """Two draw-aware Director sectors whose anchors are usable census sites: the first within 900 m of the
        US main base (and at least 400 m from it), the second on the main axis beyond it. ``usable`` holds wire
        ids (or census ids). Sector ids are ``<draw>_near`` and ``<draw>_far`` in lower case. None when either
        cannot be chosen."""
        d = self._draw_by_id.get(draw)
        if d is None or not self._anchors:
            return None
        pool = []
        for sid in sorted(self._sites):
            site = self._sites[sid]
            if site.wire_id not in usable and (site.game_id or "") not in usable:
                continue
            info = site.per_draw.get(draw)
            if info is None or info.ring in ("us_hq", "enemy_hq") or not any(r in FORCE_ROLES for r in site.roles):
                continue
            if info.straight_m is None or info.road_m is None:
                continue
            pool.append((site, info))
        near = [(s, i) for s, i in pool if 400.0 <= i.straight_m <= 900.0]
        if not near:
            return None
        first, finfo = min(near, key=lambda si: (si[1].axis != d.main_axis, -(si[1].paths or 0), si[1].road_m, si[0].id))
        far = [(s, i) for s, i in pool if i.axis == d.main_axis and finfo.road_m + 300 <= i.road_m <= finfo.road_m + 1500
               and _d2(s.x, s.z, first.x, first.z) >= 300.0]
        if not far:
            return None
        second, _ = min(far, key=lambda si: (abs(si[1].road_m - (finfo.road_m + 600)), si[0].id))
        # lower case: the Director's node model pins sector ids to ^[a-z0-9_-]{1,24}$ (dynamic_world.DirectorNode),
        # and Arland's draws are "E" and "W"
        stem = re.sub(r"[^a-z0-9_-]", "_", draw.lower())[:18]
        return [self._sector(f"{stem}_near", first), self._sector(f"{stem}_far", second)]

    def _sector(self, sid: str, site: Site) -> Sector:
        name, lx, lz = min(self._anchors, key=lambda a: (_d2(site.x, site.z, a[1], a[2]), a[0]))
        label_loc = min(self._named, key=lambda n: (_d2(site.x, site.z, n.x, n.z), n.id)) if self._named else None
        label = f"{label_loc.name} approaches" if label_loc else f"{name} approaches"
        anchor = (site.x, site.z)
        return Sector(sid, label, anchor, anchor, (lx, lz))

    # ---------------------------------------------------------------- summary
    def summary(self) -> dict:
        return {"terrain": self.terrain_id, "digest": self.digest, "sites": len(self._seed_ids),
                "corridors": len(self._corridors), "wire": len(self._wire), "native_points": len(self._natives),
                "loops": len(self._loops), "objectives": len(self._objectives), "packages": len(self._packages)}


def _bands_for(bands: list, road_m, ring) -> tuple[str, ...]:
    if road_m is None:
        return ()
    if ring == "enemy_hq":
        large = bands[-1]
        return (large["id"],) if road_m <= large["reach_road_m"] else ()
    return tuple(b["id"] for b in bands if road_m <= b["reach_road_m"])


# ── Validation ──

_REQUIRED = ("kind", "schema_version", "terrain", "source", "digest", "draws", "bases", "wire_fields", "wire",
             "corridor_fields", "corridors", "native_spawn_points", "forces", "bands", "zones", "sites", "loops",
             "objectives", "packages", "parking", "named_locations", "guidance_anchors")
_CORRIDOR_FIELDS = ("id", "draw", "axis", "chainage_m", "x", "y", "z", "road_m", "road_off_m", "wire_m", "native_m",
                    "base_m", "relief_300_m", "cover")


def _validate(doc: Mapping) -> None:
    if not isinstance(doc, Mapping):
        raise AtlasError("atlas document is not an object")
    missing = [k for k in _REQUIRED if k not in doc]
    if missing:
        raise AtlasError(f"atlas document lacks {', '.join(missing)}")
    if doc["kind"] != KIND or doc["schema_version"] != SCHEMA_VERSION:
        raise AtlasError("atlas kind or schema version is not supported")
    if canonical_digest(doc) != doc["digest"]:
        raise AtlasError("atlas content digest does not match")
    if any(f not in doc["corridor_fields"] for f in _CORRIDOR_FIELDS):
        raise AtlasError("atlas corridor fields are incomplete")
    if list(doc["wire_fields"]) != ["x", "z", "prefab_index"]:
        raise AtlasError("atlas wire fields are not supported")
    seen: dict[str, str] = {}
    ids = [s["id"] for s in doc["sites"]]
    ids += [row[doc["corridor_fields"].index("id")] for row in doc["corridors"]]
    for site in doc["sites"]:
        if site.get("wire_id") != wire_id(site["id"]):
            raise AtlasError(f"site {site['id']} carries a wrong wire id")
    for name in ids:
        wid = wire_id(name)
        if wid in seen and seen[wid] != name:
            raise AtlasError(f"wire id collision between {seen[wid]} and {name}")
        seen[wid] = name
    draws = {d["id"] for d in doc["draws"]}
    for d in doc["draws"]:
        if d["main_axis"] not in {a["id"] for a in d["axes"]}:
            raise AtlasError(f"draw {d['id']} names an unknown main axis")
    for site in doc["sites"]:
        if any(k not in draws for k in site["per_draw"]):
            raise AtlasError(f"site {site['id']} names an unknown draw")


# ── Loading ──

_CACHE: dict[str, Atlas | None] = {}            # known terrains only (at most one entry per atlas file)
_STATE: dict[str, str] = {}
_WARNED: set[str] = set()
_MAX_WARNED = 16
_CACHE_LOCK = threading.Lock()


def _read_atlas(path: Path) -> Atlas:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise AtlasError(f"atlas file {path.name} is missing") from exc
    if size > MAX_ATLAS_BYTES:
        raise AtlasError(f"atlas file {path.name} is above {MAX_ATLAS_BYTES} bytes")
    try:
        document = json.loads(path.read_text(encoding="ascii"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AtlasError(f"atlas file {path.name} cannot be parsed") from exc
    try:
        return Atlas(document, source=path.name)
    except AtlasError:
        raise
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        # a record lacks a member or carries the wrong type: the file is unusable, not a crash of the caller
        raise AtlasError(f"atlas file {path.name} has a malformed record") from exc


def load_atlas(terrain_id: str) -> Atlas | None:
    """The atlas of a terrain, loaded and validated once and cached. ``None`` for an unknown terrain or a
    missing or invalid file; ``atlas_state`` then answers ``missing`` and a warning is logged once."""
    key = str(terrain_id or "").strip().lower()
    with _CACHE_LOCK:
        if key in _CACHE:
            return _CACHE[key]
        name = _TERRAIN_FILES.get(key)
        if name is None:
            # an unknown terrain is never cached, so a stream of different names a game reports cannot grow the
            # cache; the warning is logged once per name for the first few names only
            if key not in _WARNED and len(_WARNED) < _MAX_WARNED:
                _WARNED.add(key)
                LOG.warning("No terrain atlas for terrain %r", key[:40])
            return None
        atlas: Atlas | None
        try:
            atlas = _read_atlas(ATLAS_DIR / name)
            if atlas.terrain_id != key:
                raise AtlasError(f"atlas file {name} describes terrain {atlas.terrain_id}")
            _STATE[key] = "ok"
        except AtlasError as exc:
            atlas = None
            _STATE[key] = "missing"
            if key not in _WARNED:
                _WARNED.add(key)
                LOG.warning("Terrain atlas for %s unavailable: %s", key, exc)
        _CACHE[key] = atlas
        return atlas


def atlas_state(terrain_id: str | None) -> str:
    """``ok`` when the terrain's atlas loaded and validated, ``missing`` otherwise (``/api/health``)."""
    if not terrain_id:
        return "missing"
    return "ok" if load_atlas(terrain_id) is not None else "missing"


def clear_cache() -> None:
    """Forget loaded atlases (tests only; the files never change while the process runs)."""
    with _CACHE_LOCK:
        _CACHE.clear()
        _STATE.clear()
        _WARNED.clear()


# ── Private run-time data ──

def _private_dir(state_dir: Path) -> Path | None:
    base = Path(state_dir)
    for candidate in (base / "opening_state" / PRIVATE_DIRNAME, base / PRIVATE_DIRNAME):
        if candidate.is_dir():
            return candidate
    return None


def _read_private(path: Path) -> dict | None:
    try:
        if not path.is_file() or path.stat().st_size > MAX_PRIVATE_BYTES:
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        LOG.warning("Private opening file %s cannot be read; ignored", path.name)
        return None
    return value if isinstance(value, dict) else None


def _number(value, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    if not math.isfinite(value) or not low <= value <= high:
        return None
    return value


def _keep_clear(doc: dict | None) -> tuple[Zone, ...]:
    if not doc or doc.get("kind") != "aiwar.keep_clear" or doc.get("version") != 1:
        return ()
    circles = doc.get("circles")
    if not isinstance(circles, list) or len(circles) > 64:
        return ()
    out = []
    for c in circles:
        if not isinstance(c, dict):
            return ()
        x, z = _number(c.get("x"), -100_000, 100_000), _number(c.get("z"), -100_000, 100_000)
        r = c.get("r")
        if x is None or z is None or isinstance(r, bool) or not isinstance(r, int) or not 1 <= r <= 5000:
            return ()
        out.append(Zone("keep_clear", x, z, r))
    return tuple(out)


def _side_sites(doc: dict | None) -> dict[str, tuple[float, float, float]]:
    if not doc or doc.get("kind") != "aiwar.side_sites" or doc.get("version") != 1:
        return {}
    sites = doc.get("sites")
    if not isinstance(sites, dict) or len(sites) > 64:
        return {}
    out = {}
    for key, v in sites.items():
        if not isinstance(key, str) or not _SOP_ID.fullmatch(key) or not isinstance(v, dict):
            return {}
        x, z, r = _number(v.get("x"), -100_000, 100_000), _number(v.get("z"), -100_000, 100_000), _number(v.get("r"), 0, 5000)
        if x is None or z is None or r is None:
            return {}
        out[key] = (x, z, r)
    return dict(sorted(out.items()))


def load_private(state_dir: Path, terrain_id: str, scenario_id: str) -> PrivateData:
    """Operator-installed private data for a game: the Relay Rush keep-clear circles (``relay_rush`` on
    Everon) and the Everon side-operation sites (``ai_war_everon``), read from
    ``<state_dir>/opening_state/private/`` (or ``<state_dir>/private/`` when ``state_dir`` already is the
    opening state directory). Empty when the operator has not installed them or a file is malformed. The
    result is also attached to the cached atlas of the terrain, so ``Atlas.zones`` includes it."""
    terrain = str(terrain_id or "").lower()
    scenario = str(scenario_id or "").lower()
    keep_clear: tuple[Zone, ...] = ()
    side: dict[str, tuple[float, float, float]] = {}
    folder = _private_dir(state_dir) if state_dir is not None else None
    if folder is not None and terrain == "everon":
        if scenario == "relay_rush":
            keep_clear = _keep_clear(_read_private(folder / KEEP_CLEAR_FILE))
        elif scenario == "ai_war_everon":
            side = _side_sites(_read_private(folder / SIDE_SITES_FILE))
    data = PrivateData(keep_clear, side)
    atlas = load_atlas(terrain) if terrain in _TERRAIN_FILES else None
    if atlas is not None:
        atlas.attach_private(scenario, data)
    return data
