"""Pure, deterministic opening plans for the game atlas and Core census.

The atlas supplies priors, not placement authority. Every emitted site, alternate
and waypoint needs its own answered Core verdict. Runtime seeding checks remain
Core's responsibility.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from math import isqrt
from typing import TYPE_CHECKING

from opening_census import Verdict, flags_usable
from opening_wire import FLAG_HQ_CAPABLE, FORCES, MAX_PLAN_ROWS, MAX_SOLDIERS, Probe, WireRow, Zone
from terrain_atlas import WAVE_BAND, Atlas, Objective, Site, wire_id

if TYPE_CHECKING:
    from opening_learner import LearnerView


_CONTEXTS = {"ai_war_everon": "everon", "relay_rush": "everon", "conflict": "arland"}
_TABLES = {"ai_war_everon": (8, 12, 24, 40), "conflict": (6, 14, 28, 44), "relay_rush": (4, 4, 8, 12)}
_HOSTILE = (14, 32, 70, 120)
_REACH = (1500, 2300, 3300, 4600)
_FLAVOURS = ("screening_line", "defended_objective", "roaming_patrols", "ambush_country")
_RELAY = ("road_sentries", "watchers", "far_site_outskirts")
_ONE = 1024
_SENTRY = "sentry_team"
_DEEP_SPACING2 = (60 * 1000) ** 2
_RELAY_WAVE_OUTER2 = round(WAVE_BAND[1] * 1000) ** 2
# 2**(k/64), nearest integer in Q16. Keep in sync with WP-M5's evaluator.
_EXP2 = (
    65536, 66250, 66971, 67700, 68438, 69183, 69936, 70698, 71468, 72246, 73032, 73828, 74632, 75444, 76266, 77096,
    77936, 78785, 79642, 80510, 81386, 82273, 83169, 84074, 84990, 85915, 86851, 87796, 88752, 89719, 90696, 91684,
    92682, 93691, 94711, 95743, 96785, 97839, 98905, 99982, 101070, 102171, 103283, 104408, 105545, 106694, 107856,
    109031, 110218, 111418, 112631, 113858, 115098, 116351, 117618, 118899, 120194, 121502, 122825, 124163, 125515,
    126882, 128263, 129660,
)


@dataclass(frozen=True, slots=True)
class Facts:
    terrain: str
    scenario: str
    draw: str
    us_hq: str
    enemy_hq: str
    player_spawns: tuple[tuple[float, float], ...]
    base_owners: Mapping[str, str]
    native_on: bool
    forces: Mapping[str, int]
    # Additive inputs for the exchange. Defaults preserve the frozen constructor.
    active_starter_site: str = ""
    side_op_sites: Mapping[str, tuple[float, float, float]] = field(default_factory=dict)
    base_sites: tuple[Verdict, ...] = ()
    player_faction: str = "us"
    post_faction: str = ""
    near_hostile: int = 0
    relay_objective: str = ""
    restored: bool = False


@dataclass(frozen=True, slots=True)
class PlannerPolicy:
    mode: str
    max_tier: int
    tier_budgets: tuple[int, ...]
    hostile_limits: tuple[int, ...]
    ledger_line: int
    tombstones: tuple[tuple[float, float, int], ...]
    bans: tuple[str, ...]
    pins: tuple[str, ...]
    ledger_free: int | None = None
    max_rows: int = MAX_PLAN_ROWS
    max_soldiers: int = MAX_SOLDIERS
    start_m: int = 400
    step_start_m: int = 900
    native_m: int = 40
    hazard_m: int = 25
    capture_m: int = 300
    utc_bucket: int = 0
    zones: tuple[Zone, ...] = ()
    utility_vehicle: str = "off"


@dataclass(frozen=True, slots=True)
class OpeningPlan:
    theme: str
    objective_site: str
    rows: tuple[WireRow, ...]
    soldiers: int
    propensity: dict
    signature: str


@dataclass(frozen=True, slots=True)
class PlanRefusal:
    reason: str
    constraint: str | None = None


# E6. The original flat input stays supported for any single-use map. A mixed
# map should use (site_id, use) keys (or be grouped by use) to keep both verdicts.
Usable = Mapping[str | tuple[str, str], Verdict | Mapping[str, Verdict]]
Point = tuple[int, int]


def u64(*parts) -> int:
    return int.from_bytes(hashlib.blake2s(repr(parts).encode(), digest_size=8).digest(), "big")


def exp2_fixed(score: int) -> int:
    whole, frac = divmod(score, 1024)
    value = _EXP2[frac >> 4]
    return value << whole if whole >= 0 else value >> -whole


def slot_weight(utility: int) -> int:
    return exp2_fixed(utility * 8)  # 128 utility points double the odds.


def _arm_id(flavour: str, axis: str, objective: str) -> str:
    """WP-M5's arm id contract without a runtime dependency on the learner."""
    axis_code = "".join(c for c in axis.lower() if c in "abcdefghijklmnopqrstuvwxyz0123456789")
    obj = wire_id(objective).removeprefix("base_").removeprefix("obj_").strip("_") if objective else ""
    return wire_id("_".join(filter(None, (flavour, axis_code, obj))))


def _mm(value: int | float) -> int:
    # Quantise only at the atlas/wire boundary. Geometry and choices use integers.
    return round(value * 1000)


def _point(x: float, z: float) -> Point:
    return _mm(x), _mm(z)


def _d2(a: Point, b: Point) -> int:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2


def _sq(metres: int) -> int:
    return (metres * 1000) ** 2


def _detour(info) -> bool:
    return (info.road_m is not None and info.straight_m is not None and info.water_m is not None
            and _mm(info.road_m) >= 2 * _mm(info.straight_m) and _mm(info.water_m) >= 100_000)


def _lookup(usable: Usable, sid: str, use: str) -> Verdict | None:
    by_use = usable.get(use)
    verdict = usable.get((sid, use)) or (by_use.get(sid) if isinstance(by_use, Mapping) else None) or usable.get(sid)
    if (verdict is not None and not isinstance(verdict, Mapping) and verdict.site_id == sid and verdict.use == use
            and verdict.kind == "probe" and verdict.src == "probe" and not verdict.reason
            and flags_usable(verdict.flags, use)):
        return verdict
    return None


def _context_error(atlas: Atlas, facts: Facts, policy: PlannerPolicy) -> PlanRefusal | None:
    if facts.terrain != atlas.terrain_id or _CONTEXTS.get(facts.scenario) != facts.terrain:
        return PlanRefusal("draw_unknown", "context")
    draw = atlas.draw(facts.draw)
    if not draw or not facts.us_hq or not facts.enemy_hq:
        return PlanRefusal("draw_unknown")
    if (atlas.draw_for_hq(facts.us_hq) != facts.draw
            or atlas.base(facts.enemy_hq) is not atlas.base(draw.enemy_hq)):
        return PlanRefusal("draw_mismatch")
    if facts.restored:
        return PlanRefusal("restored_world")
    if policy.mode not in ("maintain", "full"):
        return PlanRefusal("mode_disabled")
    if facts.scenario == "relay_rush":
        private = atlas.private(facts.scenario)
        if not private or not private.keep_clear:
            return PlanRefusal("keep_clear_data_missing", "H11")
    if facts.post_faction and facts.post_faction.lower() != ("fia" if facts.terrain == "arland" else "ussr"):
        return PlanRefusal("no_valid_opening", "H14")
    return None


@dataclass(frozen=True, slots=True)
class _Candidate:
    site: Site
    p: Point
    axis: str
    road: int                           # road metres in millimetres
    chain: int
    paths: int
    start2: int
    native: int                         # static expected heads in Q10
    native_m: int                       # millimetres
    force_mg: bool
    low: str                            # tier 0/1 check (in addition to common checks)
    step: str

    @property
    def id(self) -> str:
        return self.site.wire_id


class _World:
    def __init__(self, atlas: Atlas, usable: Usable, facts: Facts, policy: PlannerPolicy, learner=None):
        self.atlas, self.usable, self.facts, self.policy, self.learner = atlas, usable, facts, policy, learner
        self.draw = atlas.draw(facts.draw)
        self.context = (facts.terrain, facts.scenario, facts.draw)
        self.arland = facts.terrain == "arland"
        self.relay = facts.scenario == "relay_rush"
        self.native_trip = self.arland and facts.draw == "E" and facts.native_on
        self.spacing = 240 if self.arland else 300
        self.tier = max(0, min(policy.max_tier, 3 if policy.mode == "full" or self.relay else 1 if self.arland else 2))
        self.max_rows = max(0, min(MAX_PLAN_ROWS, policy.max_rows))
        self.max_heads = max(0, min(MAX_SOLDIERS, policy.max_soldiers))
        live_bases = {b.site_id: b for b in facts.base_sites if b.kind == "base"}
        self.bases = [(b, _point(live_bases[b.game_id].x, live_bases[b.game_id].z), live_bases[b.game_id].r)
                      if b.game_id in live_bases else (b, _point(b.x, b.z), b.radius_m) for b in atlas.bases()]
        hq = atlas.base(facts.us_hq)
        enemy = atlas.base(facts.enemy_hq)
        self.hq = next(p for b, p, _ in self.bases if b is hq)
        self.enemy = next(p for b, p, _ in self.bases if b is enemy)
        self.owners = {b.id: facts.base_owners.get(b.game_id, facts.base_owners.get(b.id, "")).lower()
                       for b, _, _ in self.bases}
        self.players = {facts.player_faction.lower()} - {""}
        # Census bases absent from the static atlas still affect the frontier.
        # As with the atlas, treat unknown non-HQ bases as spawn-capable pending T16.
        base_geometry = [(p, r, b.spawn_when_owned, b.hq_capable, self.owners[b.id]) for b, p, r in self.bases]
        for sid, b in live_bases.items():
            if atlas.base(sid) is None:
                is_hq = bool(b.flags & FLAG_HQ_CAPABLE)
                base_geometry.append((_point(b.x, b.z), b.r, not is_hq, is_hq,
                                      facts.base_owners.get(sid, "").lower()))
        self.starts = tuple(dict.fromkeys((self.hq, *(_point(x, z) for x, z in facts.player_spawns),
                                           *(p for p, _, spawn, hq, owner in base_geometry
                                             if (spawn or hq) and owner in self.players))))
        self.captures = tuple(p for p, _, spawn, _, _ in base_geometry if spawn)
        self.owned = tuple((p, _sq(r)) for p, r, _, _, owner in base_geometry if owner in self.players)
        self.hqs = tuple(p for p, _, _, hq, _ in base_geometry if hq)
        self.base_radii = tuple((p, r) for p, r, _, _, _ in base_geometry)
        private = atlas.private(facts.scenario)
        side_ops = {**(private.side_sites if private else {}), **facts.side_op_sites}
        self.side = tuple((_point(x, z), (_mm(r) + 60_000) ** 2) for x, z, r in side_ops.values())
        self.tombs = tuple((_point(x, z), _sq(r)) for x, z, r in policy.tombstones)
        self.zones = tuple((z.kind, _point(z.x, z.z), _sq(z.r)) for z in
                           (*atlas.zones(facts.scenario, facts.draw), *policy.zones))
        self.mine = tuple((_point(z.x, z.z), _mm(z.r)) for z in atlas.atlas_zones()
                          if z.kind == "minefield" and z.draw in (None, facts.draw)
                          and z.scenario in (None, facts.scenario))
        self.wave = tuple(_point(z.x, z.z) for z in (private.keep_clear if private else ()) if z.r >= 150)
        self.relay_keep = tuple((_point(z.x, z.z), _sq(z.r)) for z in (private.keep_clear if private else ()))
        self.open = frozenset(atlas.open_exits(facts.draw, _REACH[0]))
        self.min_axes = min(2, len(self.open))
        self.banned = frozenset(policy.bans)
        self.pins = frozenset(policy.pins)
        self.contact = frozenset(learner.last_contact_only()) if learner else frozenset()
        self.trips = learner.last_tripwires() if learner else ()
        self.cache = {}
        self.utility = {}
        self.pools = {}
        self.bins = {}
        self.feasible = {}
        self.axes = {a.id: a.routes for a in self.draw.axes}
        self.path_max = max(1, *self.axes.values())
        self.forces = {name: count for name, count in facts.forces.items() if name in FORCES
                       and type(count) is int and (count > 0 if name != "utility_light" else count == 0)}
        limits = policy.hostile_limits + (0,) * 4
        budgets = policy.tier_budgets + (0,) * 4
        free = policy.ledger_line if policy.ledger_free is None else policy.ledger_free
        self.hostile = tuple(max(0, min(limits[i], _HOSTILE[i])) for i in range(4))
        self.budget = tuple(max(0, min(self.max_heads, free, policy.ledger_line, budgets[i], _TABLES[facts.scenario][i])
                                * (max(0, min(_ONE, learner.budget_factor(i))) if learner else _ONE) // _ONE)
                            for i in range(4))
        # A nested plan must fit every cumulative ceiling, even if a later band was lowered.
        self.budget = tuple(min(self.budget[i:self.tier + 1]) if i <= self.tier else 0 for i in range(4))

    def candidate(self, sid: str, use: str = "post", *, probe: bool = False) -> tuple[_Candidate | None, str]:
        key = sid, use, probe
        if key not in self.cache:
            self.cache[key] = self._candidate(sid, use, probe)
        return self.cache[key]

    def _candidate(self, sid: str, use: str, probe: bool) -> tuple[_Candidate | None, str]:
        site = self.atlas.by_wire_id(sid)
        if site is None or (site.info(self.facts.draw) is None and use != "waypoint"):
            return None, "H20"
        if site.id in self.banned or sid in self.banned:
            return None, "H20"
        verdict = None if probe else _lookup(self.usable, sid, use)
        if not probe and verdict is None:
            return None, "H20"
        if self.learner:
            by_use = getattr(self.learner, "quarantined_for", None)
            if (by_use(sid, use) if by_use is not None else self.learner.quarantined(sid)):
                return None, "H20"
            if use in ("post", "waypoint", "vehicle") and (sid in self.contact or site.id in self.contact):
                return None, "H20"
        p0 = _point(site.x, site.z)
        p = p0 if verdict is None else _point(verdict.x, verdict.z)
        if "on_structure" in site.flags:
            return None, "H12"
        start2 = min(_d2(p, start) for start in self.starts)
        if use == "hold":
            radius = verdict.r if verdict is not None else 0  # checked with the atlas objective below
            if start2 < _sq(305 + radius):
                return None, "H1"
        elif use != "vehicle" and start2 < _sq(self.policy.start_m):
            return None, "H1"
        if _d2(p, self.enemy) < _sq(900):
            return None, "H2"
        native_m = min(_mm(site.native_m), _mm(self.atlas.native_m(verdict.x, verdict.z))
                       if p != p0 else _mm(site.native_m))
        if use != "vehicle" and native_m < _mm(self.policy.native_m):
            return None, "H3"
        if any(_d2(p, q) < r2 for q, r2 in self.side):
            return None, "H10"
        # The private flags are computed, not stored in the public atlas. A live
        # relocation must not move a public seed into a private exclusion, or
        # resurrect a seed the atlas has already excluded from Relay Rush.
        if (self.relay and (site.flags.intersection(("rr_wave_band", "rr_keep_clear_fail"))
                           or any(_d2(p, q) <= _RELAY_WAVE_OUTER2 or _d2(p0, q) <= _RELAY_WAVE_OUTER2 for q in self.wave)
                           or any(_d2(p, q) <= r2 or _d2(p0, q) <= r2 for q, r2 in self.relay_keep))
                or any((kind == "keep_clear" or use == "vehicle") and _d2(p, q) < r2
                       for kind, q, r2 in self.zones)):
            return None, "H11"
        if use != "hold" and any(_d2(p, q) < r2 for q, r2 in self.owned):
            return None, "H13"
        if any(_d2(p, q) < r2 for q, r2 in self.tombs):
            return None, "H18"
        wire = _mm(site.wire_m)
        if p != p0:
            wire = min(wire, _mm(self.atlas.wire_m(verdict.x, verdict.z)))
        if wire < _mm(self.policy.hazard_m) and site.prov != "authored":
            return None, "H21"
        info = site.info(self.facts.draw)
        low = ""
        if use == "post" and any(_d2(p, q) < _sq(self.policy.capture_m) for q in self.captures):
            low = "H1b"
        elif use != "vehicle" and info and info.los_to_spawn:
            low = "H6"
        elif use != "vehicle" and info and _detour(info):
            low = "H7"
        step = "H19" if start2 < _sq(self.policy.step_start_m) else ""
        chain = site.chainage_bin(self.facts.draw)
        return _Candidate(site, p, info.axis or "" if info else "",
                          _mm(info.road_m) if info and info.road_m is not None else -1,
                          chain if chain is not None else -1, (info.paths or 0) if info else 0,
                          start2, round(site.native_exp250 * _ONE) if self.facts.native_on else 0,
                          native_m, site.fortified and wire >= _mm(self.policy.hazard_m), low, step), ""

    def hold(self, objective: Objective, *, probe: bool = False) -> tuple[_Candidate | None, str]:
        site, reason = self.candidate(objective.wire_id, "hold", probe=probe)
        if site is None:
            return None, reason
        if not probe and _lookup(self.usable, objective.wire_id, "hold").r != objective.r:
            return None, "H20"
        if any(_d2(site.p, q) < _sq(305 + objective.r) for q in (*self.hqs, *self.starts)):
            return None, "H1"
        if site.low:
            return None, site.low
        if any(_d2(site.p, p) < _sq(r + 35 + objective.r) for p, r in self.base_radii):
            return None, "H13"
        if any(_d2(site.p, p) < (r + _mm(40 + objective.r)) ** 2 for p, r in self.mine):
            return None, "H20"
        return site, ""


def _force_ok(w: _World, c: _Candidate, tier: int, force: str) -> bool:
    if force not in w.forces:
        return False
    if force == "utility_light":
        return not w.relay and w.policy.mode == "full" and w.policy.utility_vehicle == "if_missing" and tier == 0
    if tier == 0 or w.relay:
        return force == _SENTRY
    if force == "mg_team":
        return c.start2 >= _sq(1000) and c.force_mg
    if force in ("at_team", "sniper_team", "rifle_squad"):
        return tier >= 2 and c.start2 >= _sq(1000)
    return force in (_SENTRY, "light_fire_team", "fire_team")


@dataclass(frozen=True, slots=True)
class _Slot:
    beat: str
    role: str
    tier: int
    axes: tuple[str, ...] = ()
    lo: int = 0
    hi: int = 1500
    near: Point | None = None
    near_lo: int = 0
    near_hi: int = 0
    upgrade: str = ""
    first_contact: bool = False         # first keeper beat on Arland E's main road


@dataclass(frozen=True, slots=True)
class _Pick:
    c: _Candidate
    slot: _Slot
    force: str
    order: str = "defend"
    wps: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Arm:
    id: str
    flavour: str
    axis: str
    objective: str
    prior: int
    required: tuple[_Slot, ...]
    extra: tuple[_Slot, ...]
    target: Point | None
    road: int


def _layout_load(w: _World, picks: list[_Pick]) -> tuple[int, list[int], list[int]]:
    counts, natives = [0] * 4, [0] * 4
    close = 0
    for p in picks:
        t, heads = p.slot.tier, w.forces[p.force]
        counts[t] += heads
        natives[t] = max(natives[t], p.c.native)
        if t == 0 and p.c.road <= 700_000:
            close += heads
    return close, counts, natives


def _layout_fail(w: _World, picks: list[_Pick], pick: _Pick,
                 load: tuple[int, list[int], list[int]] | None = None) -> str:
    c, tier = pick.c, pick.slot.tier
    if tier <= 1 and c.low:
        return c.low
    if tier and c.step:
        return c.step
    if not _force_ok(w, c, tier, pick.force):
        return "H11" if w.relay else "H8"
    if len(picks) >= w.max_rows:
        return "H17"
    if pick.order == "park":
        if any(p.order == "park" for p in picks):
            return "H17"
    elif w.native_trip and tier == 0 and c.axis == w.draw.main_axis:
        # Optional guards/ambushes cannot undercut the main-road contact slot.
        if any(p.order != "park" and p.slot.tier == 0 and p.c.axis == c.axis
               and ((p.slot.first_contact and c.road < p.c.road)
                    or (pick.slot.first_contact and p.c.road < c.road)) for p in picks):
            return "H4"
    spacing2 = _sq(w.spacing)
    for p in picks:
        t = p.slot.tier
        if c.id == p.c.id or _d2(c.p, p.c.p) < (spacing2 if tier <= 1 and t <= 1 else _DEEP_SPACING2):
            return "H5"
    heads = w.forces[pick.force]
    close, counts, natives = _layout_load(w, picks) if load is None else load
    if tier == 0 and pick.order != "park" and c.road <= 700_000 and close + heads > 4:
        return "H8"
    # Local native concentrations are not additive across widely separated
    # positions. The real near-player count, when supplied, is a floor.
    total, native = heads, max(w.facts.near_hostile * _ONE, c.native)
    for band in range(w.tier + 1):
        total += counts[band]
        native = max(native, natives[band])
        if band < tier:
            continue
        if total > w.max_heads:
            return "H17"
        if total > w.budget[band] or total * _ONE + native > w.hostile[band] * _ONE:
            return "H15"
    return ""


def _coverage(w: _World, picks: list[_Pick]) -> frozenset[str]:
    return frozenset(p.c.axis for p in picks if p.slot.tier == 0 and p.order != "park" and p.c.axis in w.open)


def _base_targets(w: _World, maximum: int) -> list[Objective]:
    found = []
    for o in w.atlas.objectives(w.facts.draw):
        view = o.per_draw[w.facts.draw]
        if o.kind != "native_base_capture" or view.road_m is None or _mm(view.road_m) > _mm(maximum):
            continue
        b = w.atlas.base(o.site)
        if b is None or b.hq_capable or w.owners[b.id] in w.players or _d2(_point(o.x, o.z), w.enemy) < _sq(900):
            continue
        found.append(o)
    return sorted(found, key=lambda o: (_mm(o.per_draw[w.facts.draw].road_m), o.wire_id))


def _holds(w: _World, *, probe: bool = False) -> list[Objective]:
    if not probe:
        return [o for o in _holds(w, probe=True) if w.hold(o)[0] is not None]
    objectives = [o for o in w.atlas.objectives(w.facts.draw) if o.kind == "hold_zone"
                  and o.per_draw[w.facts.draw].road_m is not None]
    return sorted((o for o in objectives if o.wire_id == w.facts.active_starter_site
                   or _mm(o.per_draw[w.facts.draw].road_m) <= _mm(_REACH[0])),
                  key=lambda o: (o.wire_id != w.facts.active_starter_site, _mm(o.per_draw[w.facts.draw].road_m),
                                 o.wire_id))


def _inventory(w: _World, *, probe: bool = False) -> list[_Candidate]:
    out = []
    reach = _REACH[w.tier] if w.tier or not w.relay else 1600
    for site in (*w.atlas.candidates(w.facts.draw), *w.atlas.corridors(w.facts.draw)):
        info = site.info(w.facts.draw)
        if (not info or not info.axis or info.road_m is None or _mm(info.road_m) > _mm(reach)
                or not any(r in ("roadblock", "observation_post", "guard_post", "ambush",
                                 "reserve", "starter_objective", "patrol") for r in site.roles)):
            continue
        c, _ = w.candidate(site.wire_id, probe=probe)
        if c and c.axis and c.road >= 0:
            out.append(c)
    return out


def _role_ok(c: _Candidate, role: str) -> bool:
    roles = c.site.roles
    if role == "roadblock":
        return "roadblock" in roles
    if role in ("guard_post", "garrison"):
        return any(r in roles for r in ("guard_post", "starter_objective", "roadblock"))
    if role == "reserve":
        return any(r in roles for r in ("reserve", "ambush", "guard_post"))
    if role == "patrol":
        return "patrol" in roles or "patrol_waypoint" in roles or c.site.kind == "waypoint"
    if role == "ambush":
        return role in roles and _mm(c.site.feat.get("road_off_m") or 0) >= 15_000
    return role in roles


def _pool(w: _World, inventory: list[_Candidate], slot: _Slot) -> list[_Candidate]:
    if slot not in w.pools:
        lo, hi = _mm(slot.lo), _mm(slot.hi)
        r0, r1 = _sq(slot.near_lo), _sq(slot.near_hi)
        w.pools[slot] = [c for c in inventory if lo <= c.road <= hi
                         and (not slot.axes or c.axis in slot.axes)
                         and (slot.tier > 1 or not c.low) and (slot.tier == 0 or not c.step)
                         and _role_ok(c, slot.role)
                         and (slot.near is None or r0 <= _d2(c.p, slot.near) <= r1)]
    return w.pools[slot]


def _static_prior(w: _World, c: _Candidate, role: str) -> int:
    feat = c.site.feat
    traffic = min(_ONE, (c.paths or w.axes.get(c.axis, 0)) * _ONE // w.path_max)
    view = min(_ONE, max(0, _mm(feat.get("view") or 0) * _ONE // 1000))
    cover = _ONE if feat.get("cover") else 0
    provenance = {"production": 900, "authored_cover": 900, "junction": 760, "corridor": 600,
                  "stock_seed": 440, "other_world": 320}.get(c.site.prov, 512)
    feature = (traffic if role == "roadblock" else view if role == "observation_post"
               else cover if role in ("ambush", "reserve") else (traffic + cover + view) // 3)
    return (3 * feature + provenance) // 4


def _skeleton(w: _World, flavour: str, axis: str, target_axis: str, target: Point | None):
    second = tuple(sorted(w.open - {axis}))
    required, extra = [], []
    other = _Slot("other_way", "roadblock", 0, second, 400, 1600 if w.relay else 1500)
    main = (axis,)
    trip = _Slot("tripwire", "roadblock", 0, main, 400, 1100)
    guard = (_Slot("objective", "guard_post", 0, (target_axis,), 350, 1500, target, 0,
                   300 if w.arland else 620) if target is not None and (not w.arland or
                   all(_d2(target, start) >= _sq(w.policy.start_m) for start in w.starts)) else None)
    native_trip = w.native_trip
    if w.relay:
        primary = {"road_sentries": "roadblock", "watchers": "observation_post",
                   "far_site_outskirts": "roadblock"}[flavour]
        required.append(_Slot("tripwire", primary, 0, main, 650 if flavour != "far_site_outskirts" else 1000, 1600))
        required.append(_Slot("other_way", "roadblock", 0, second, 650, 1600))
        return tuple(required), ()
    if flavour == "defended_objective" and guard and not native_trip:
        required.append(guard)
    if flavour == "roaming_patrols":
        required.append(replace(trip, role="observation_post", hi=1500 if native_trip else 1100,
                                beat="other_way" if native_trip else "tripwire"))
    elif flavour == "ambush_country":
        first = replace(trip, role="ambush", beat="other_way" if native_trip else "tripwire",
                        hi=1500 if native_trip else 1100)
        required.append(first)
        extra.append(replace(first, beat="other_way", lo=700, hi=1500))
    else:
        required.append(replace(trip, beat="other_way", hi=1500) if native_trip else trip)
    if second:
        required.append(other)
    elif w.min_axes == 0:
        extra.append(other)
    if guard is not None:
        if native_trip or flavour == "ambush_country":
            extra.insert(0, guard)
        elif flavour == "screening_line":
            required.append(guard)
    if flavour == "screening_line" and not w.arland:
        busiest = max(w.open or {axis}, key=lambda key: (w.axes.get(key, 0), key))
        extra.append(_Slot("other_way", "roadblock", 0, (busiest,), 750, 1500))
    if native_trip:
        # A flank theme still has a main-road contact. Fill that actual slot
        # first rather than treating the first generated flank row as contact.
        main_axis = w.draw.main_axis
        for i, s in enumerate(required):
            if main_axis in s.axes and s.beat == "other_way":
                required.insert(0, replace(required.pop(i), axes=(main_axis,), first_contact=True))
                break
    return tuple(required), tuple(extra)


def _initial(w: _World, c: _Candidate, slot: _Slot) -> _Pick:
    return _Pick(c, slot, _SENTRY, "observe" if slot.role == "observation_post" else "defend")


def _arm_candidates(w: _World, inventory: list[_Candidate]) -> list[_Arm]:
    if not w.forces.get(_SENTRY) or w.budget[0] < w.forces[_SENTRY]:
        return []
    holds = _holds(w) if w.arland else []
    if w.arland and w.facts.active_starter_site:
        holds = [o for o in holds if o.wire_id == w.facts.active_starter_site]
    if w.arland and not holds:
        return []
    bases = _base_targets(w, _REACH[0]) if not (w.arland or w.relay) else []
    if not (w.arland or w.relay or bases):
        return []
    packages = w.atlas.packages(w.facts.scenario, w.facts.draw)
    offers = []
    for axis in sorted(w.open or w.axes):
        if w.arland:
            native = [o for o in holds if o.per_draw[w.facts.draw].axis == axis]
            objectives = holds if w.facts.active_starter_site else native or holds[:1]
        else:
            same_axis = [o for o in bases if o.per_draw[w.facts.draw].axis == axis]
            objectives = (same_axis or bases)[:1] if bases else [None]
        for o in objectives:
            oid = o.wire_id if o else w.facts.relay_objective
            target = (_point(o.x, o.z) if not w.arland else w.hold(o)[0].p) if o else None
            view = o.per_draw[w.facts.draw] if o else None
            target_axis = view.axis if view and view.axis else axis
            road = _mm(view.road_m) // 1000 if view and view.road_m is not None else 1100
            for flavour in _RELAY if w.relay else _FLAVOURS:
                required, extra = _skeleton(w, flavour, axis, target_axis, target)
                votes = max((4 + 3 * (p.band == "solo") + 2 * (p.axis == axis) + 4 * (o is not None and p.objective == o.site)
                             for p in packages if p.flavour == flavour and p.eligible), default=0)
                prior = min(717, 345 + votes * 17 + w.axes.get(axis, 0) * 96 // w.path_max
                            + max(0, 1500 - road) // 15)
                name = _arm_id(flavour, axis, oid)
                offers.append(_Arm(name, flavour, axis, oid, prior, required, extra, target, road))
    return sorted(offers, key=lambda a: (-a.prior, a.id))


def _feasible(w: _World, inventory: list[_Candidate], slots: tuple[_Slot, ...]) -> bool:
    if slots in w.feasible:
        return w.feasible[slots]
    # Required slots are all tier-0 sentries. Compare the final head count and
    # native ceiling once; checking a partial multi-band plan for each branch
    # repeatedly explored doomed arms under Arland's tight solo hostile limit.
    sentry = w.forces[_SENTRY]
    heads = len(slots) * sentry
    native_ceiling = (min(w.hostile[:w.tier + 1]) - heads) * _ONE
    if len(slots) > w.max_rows or heads > w.budget[0] or w.facts.near_hostile * _ONE > native_ceiling:
        w.feasible[slots] = False
        return False
    pools = [[c for c in _pool(w, inventory, slot) if c.native <= native_ceiling] for slot in slots]
    if any(not group for group in pools):
        w.feasible[slots] = False
        return False
    # Search smallest slots first. Feasibility is tested for the whole tier-0
    # skeleton, not just whether each slot has a candidate in isolation.
    order = sorted(range(len(slots)), key=lambda i: len(pools[i]))
    spacing2 = _sq(w.spacing)
    stack: list[tuple[_Candidate, bool]] = []

    def visit(index: int, close: int) -> bool:
        if index == len(order):
            return len({c.axis for c, _ in stack if c.axis in w.open}) >= w.min_axes
        i = order[index]
        first = slots[i].first_contact
        for c in pools[i]:
            near_heads = close + (sentry if c.road <= 700_000 else 0)
            if near_heads > 4 or any(
                c.id == p.id or _d2(c.p, p.p) < spacing2 or
                (c.axis == p.axis and ((first and p.road < c.road) or (contact and c.road < p.road)))
                for p, contact in stack
            ):
                continue
            stack.append((c, first))
            if visit(index + 1, near_heads):
                return True
            stack.pop()
        return False

    w.feasible[slots] = visit(0, 0)
    return w.feasible[slots]


def _arms(w: _World, inventory: list[_Candidate]) -> list[_Arm]:
    out = []
    for arm in _arm_candidates(w, inventory):
        if _feasible(w, inventory, arm.required):
            out.append(arm)
            if len(out) == 16:
                break
    return out


def _utility(w: _World, c: _Candidate, role: str, picks: list[_Pick]) -> int:
    key = c.id, role
    if key not in w.utility:
        prior = _static_prior(w, c, role)
        value, age, reliability = prior, 4, _ONE
        if (learner := w.learner) is not None:
            if c.site.corridor:
                value = learner.bin_value(c.axis, c.chain, role)
                last_bin = getattr(learner, "bin_last_used", None)
                age = last_bin(c.axis, c.chain) if last_bin else learner.last_used(c.id)
            else:
                value, age = learner.site_value(c.id, role), learner.last_used(c.id)
            reliability = learner.reliability(c.site.id)
        native = min(_ONE, c.native // max(1, w.hostile[0]))
        near = min(_ONE, max(0, (100_000 - c.native_m) * _ONE // 60_000))
        w.utility[key] = (300 * prior + 400 * min(_ONE, max(0, value))
                          + 25 * (min(4, max(0, age)) * _ONE)
                          - 250 * native - 150 * near
                          - 200 * (_ONE - min(_ONE, max(0, reliability)))) // _ONE
    gain = 0 if any(p.c.axis == c.axis and p.c.chain == c.chain for p in picks) else 200
    return w.utility[key] + gain


def _categorical(items: list[tuple[str, int, int]], parts: tuple) -> tuple[str, dict]:
    """Return the pick and replay intervals. Keep the winner even outside the top utilities."""
    intervals = []
    mass = 0
    for sid, utility, weight in sorted(items):
        intervals.append((sid, utility, weight, mass))
        mass += weight
    r = u64(*parts) % mass
    chosen = next(x for x in intervals if x[3] <= r < x[3] + x[2])
    trace = [chosen, *sorted((x for x in intervals if x != chosen), key=lambda x: (-x[1], x[0]))[:15]]
    return chosen[0], {"parts": parts, "chosen": chosen[0], "candidates": trace,
                       "rest": mass - sum(x[2] for x in trace), "probability": (chosen[2], mass)}


def _choose_site(w: _World, candidates: list[_Candidate], slot: _Slot, picks: list[_Pick],
                 seed: tuple[str, int], index: int, attempt: int) -> tuple[_Candidate, list[dict]]:
    bins = defaultdict(list)
    for c in candidates:
        key = c.axis, c.chain
        if key not in w.bins:
            w.bins[key] = wire_id(f"bin.{c.axis}.{max(0, c.chain):04d}")
        bins[w.bins[key]].append((c, _utility(w, c, slot.role, picks)))
    # Give each chainage a vote, not one vote per site. A dense cluster of seed
    # points must not overwhelm a stretch represented by just one corridor point.
    utilities = [(key, max(u for _, u in members)) for key, members in bins.items()]
    bucket, bin_trace = _categorical([(key, u, slot_weight(u)) for key, u in utilities],
                                     (seed, w.context, "slot_bin", index, attempt))
    got, site_trace = _categorical([(c.id, u, slot_weight(u)) for c, u in bins[bucket]],
                                   (seed, w.context, "slot", index, attempt))
    return next(c for c, _ in bins[bucket] if c.id == got), [bin_trace, site_trace]


def _draw_arm(w: _World, arms: list[_Arm], seed: tuple[str, int], attempt: int) -> tuple[_Arm, dict]:
    names = sorted(a.id for a in arms)
    factors = {a.id: (a.flavour, a.axis, a.objective) for a in arms}
    priors = {a.id: a.prior for a in arms}
    arm_table = getattr(w.learner, "arm_table", None)
    if arm_table:
        table = arm_table(names, w.policy.utc_bucket, factors=factors, priors=priors)
        scores = {item["arm"]: item["score"] for item in table}
        weights = {item["arm"]: item["pi"] for item in table}
    elif w.learner:
        scores, weights = priors, w.learner.arm_weights(names, w.policy.utc_bucket)
    else:
        scores, weights = priors, {}
    if not any(weights.get(name, 0) > 0 for name in names):
        # This also makes the public API safe to use without a learner view.
        weights = {name: priors[name] for name in names}
    parts = (seed, w.context, "arm", 0, attempt)
    eligible = [(name, scores.get(name, 0), max(0, weights.get(name, 0))) for name in names]
    name, trace = _categorical(eligible, parts)
    return next(a for a in arms if a.id == name), {
        "chosen": name, "factors": factors[name], "m0": priors[name], "eligible": eligible, "parts": parts,
        "probability": trace["probability"],
    }


def _fill(w: _World, inventory: list[_Candidate], slot: _Slot, picks: list[_Pick], seed: tuple[str, int],
          index: int, attempt: int) -> tuple[_Pick | None, list[dict]]:
    load = _layout_load(w, picks)
    pool = [c for c in _pool(w, inventory, slot) if not _layout_fail(w, picks, _initial(w, c, slot), load)]
    avoids = set(w.trips[:1])
    if slot.beat == "tripwire" or slot.first_contact or (w.relay and slot.tier == 0):
        fresh = [c for c in pool if c.id not in avoids and c.site.id not in avoids]
        if fresh:
            pool = fresh
        elif len(w.trips) >= 2 and w.trips[0] == w.trips[1]:
            return None, []
    if not pool:
        return None, []
    pin = [c for c in pool if c.id in w.pins or c.site.id in w.pins]
    if pin:
        pool = pin
    c, trace = _choose_site(w, pool, slot, picks, seed, index, attempt)
    return _initial(w, c, slot), trace


def _patrol_geometry(w: _World, c: _Candidate, wps: tuple[str, ...]) -> bool:
    if not 2 <= len(wps) <= 6 or len(set(wps)) != len(wps):
        return False
    waypoints = [w.candidate(sid, "waypoint")[0] for sid in wps]
    if any(p is None for p in waypoints):
        return False
    points = [c.p, *(p.p for p in waypoints), c.p]
    return sum(isqrt(_d2(a, b)) for a, b in zip(points, points[1:])) <= _mm(2500)


def _loop_refs(w: _World, *, probe: bool = False):
    for loop in w.atlas.loops(w.facts.draw):
        info = loop.per_draw[w.facts.draw]
        if info.large_only or (loop.road_m is not None and _mm(loop.road_m) > _mm(2500)):
            continue
        waypoints = tuple(dict.fromkeys(wire_id(p.site) for p in loop.waypoints if p.site not in info.trim))
        if not 2 <= len(waypoints) <= 6:
            continue
        if any(w.candidate(sid, "waypoint", probe=probe)[0] is None for sid in waypoints):
            continue
        for sid in waypoints:
            c, _ = w.candidate(sid, probe=probe)
            if c and c.axis and c.road >= 0 and not c.step:
                if probe or _patrol_geometry(w, c, waypoints):
                    yield loop.id, c, waypoints, loop.force_hint
                break


def _add_patrol(w: _World, arm: _Arm, tier: int, loops, picks: list[_Pick], traces: list[dict],
                seed: tuple[str, int], index: int, attempt: int) -> bool:
    slot = _Slot("depth", "patrol", tier)
    options = {}
    for lid, c, wps, hint in loops:
        if c.road > _mm(_REACH[tier]) or (tier == 1 and c.axis != arm.axis):
            continue
        if any(p.order == "patrol" and (p.wps == wps or _d2(c.p, p.c.p) < _sq(500)) for p in picks):
            continue
        pick = _Pick(c, replace(slot, upgrade=hint), _SENTRY, "patrol", wps)
        if not _layout_fail(w, picks, pick):
            options[wire_id(lid)] = pick
    if not options:
        return False
    items = [(lid, _utility(w, p.c, "patrol", picks), p) for lid, p in options.items()]
    choice, trace = _categorical([(lid, u, slot_weight(u)) for lid, u, _ in items],
                                 (seed, w.context, "loop", index, attempt))
    picks.append(options[choice])
    traces.append({**trace, "beat": "depth", "tier": tier, "role": "patrol"})
    return True


def _depth(w: _World, arm: _Arm, tier: int) -> tuple[_Slot, ...]:
    axis = (arm.axis,)
    other = tuple(sorted(w.open - {arm.axis}))
    high = _REACH[tier]
    after = max(900, arm.road)
    post = _Slot("depth", "roadblock", tier, axis, after, high, upgrade="light_fire_team")
    if w.relay:
        return (replace(post, axes=(), lo=900, upgrade=""),) * (2 if tier == 2 else 4 if tier == 3 else 0)
    depth_bases = _base_targets(w, high)
    target = arm.target
    if tier >= 2 and depth_bases:
        deeper = next((o for o in depth_bases if o.wire_id != arm.objective
                       and o.per_draw[w.facts.draw].axis == arm.axis), None)
        deeper = deeper or next((o for o in depth_bases if o.wire_id != arm.objective), None)
        if deeper:
            target = _point(deeper.x, deeper.z)
    guard = replace(post, role="garrison", axes=(), near=target, near_hi=420, upgrade="fire_team")
    reserve = replace(post, role="reserve", axes=(), near=target, near_lo=350, near_hi=1300,
                      upgrade="rifle_squad" if tier >= 2 else "light_fire_team")
    overwatch = replace(post, role="observation_post", axes=(), upgrade="mg_team")
    if tier == 1:
        if arm.flavour == "defended_objective":
            return guard, reserve
        if arm.flavour == "ambush_country":
            return (post,)
        if arm.flavour == "roaming_patrols":
            return () if w.policy.mode == "full" else (replace(overwatch, upgrade=""),)
        return post, replace(post, axes=other, upgrade="")
    if tier == 2:
        if arm.flavour == "defended_objective":
            return guard, overwatch, reserve
        if arm.flavour == "ambush_country":
            return replace(post, role="ambush", upgrade="fire_team"), replace(post, upgrade="at_team"), overwatch
        if arm.flavour == "roaming_patrols":
            return () if w.policy.mode == "full" else (overwatch, post)
        return guard, reserve, replace(post, upgrade="at_team")
    fill = (post,) * MAX_PLAN_ROWS
    return (replace(reserve, axes=other), *fill) if arm.flavour == "defended_objective" else fill


def _upgrade(w: _World, picks: list[_Pick]) -> None:
    order = sorted(range(len(picks)), key=lambda i: (
        0 if picks[i].slot.role == "garrison" else 1 if picks[i].slot.role == "roadblock" else 2,
        -picks[i].c.paths, i))
    for index in order:
        pick = picks[index]
        if not pick.slot.upgrade or pick.slot.tier == 0 or w.relay:
            continue
        fallback = "light_fire_team" if pick.slot.upgrade not in ("light_fire_team", "fire_team") else _SENTRY
        for force in (pick.slot.upgrade, fallback):
            if w.forces.get(force, 0) < w.forces[pick.force]:
                continue
            upgrade = replace(pick, force=force)
            if not _layout_fail(w, picks[:index] + picks[index + 1:], upgrade):
                picks[index] = upgrade
                break


def _vehicle(w: _World, picks: list[_Pick]) -> None:
    if w.policy.utility_vehicle != "if_missing" or w.policy.mode != "full" or w.relay or not picks:
        return
    for site in w.atlas.parking(w.facts.draw):
        c, _ = w.candidate(site.wire_id, "vehicle")
        if c:
            row = _Pick(c, _Slot("vehicle", "utility_vehicle", 0), "utility_light", "park")
            if not _layout_fail(w, picks, row):
                picks.append(row)
                break


def _standby_beats(picks: list[_Pick]) -> None:
    """Label the nearer Relay Rush picket, not the first one sampled."""
    solo = [i for i, p in enumerate(picks) if p.slot.tier == 0]
    nearest = min(solo, key=lambda i: (picks[i].c.road, picks[i].c.id))
    for i in solo:
        p = picks[i]
        picks[i] = replace(p, slot=replace(p.slot, beat="tripwire" if i == nearest else "other_way"))


def _geometry_witness(w: _World, picks: list[_Pick], candidate: _Candidate, ix: int) -> bool:
    first = picks[ix]
    replacement = replace(first, c=candidate)
    others = picks[:ix] + picks[ix + 1:]
    return not _layout_fail(w, others, replacement) and len(_coverage(w, [*others, replacement])) >= w.min_axes


def _rows(w: _World, picks: list[_Pick], inventory: list[_Candidate]) -> tuple[WireRow, ...]:
    out = []
    choices = [[pick.c] for pick in picks]
    for i, pick in enumerate(picks):
        slot = pick.slot
        # Alternate positions take the same loadout, order, and slot. Check
        # simultaneous swaps too, because Core can use more than one alternate.
        if pick.order not in ("patrol", "park"):
            options = (c for c in _pool(w, inventory, slot) if c.id != pick.c.id and c.axis == pick.c.axis
                       and c.native <= pick.c.native
                       and (slot.tier != 0 or c.road > 700_000 or pick.c.road <= 700_000)
                       and (not (slot.beat == "tripwire" or slot.first_contact) or c.id not in w.trips[:1]))
            ranked = sorted(options, key=lambda c: (-_utility(w, c, slot.role, picks), c.id))
            occupied = [(a, _sq(w.spacing) if max(slot.tier, picks[j].slot.tier) <= 1 else _DEEP_SPACING2)
                        for j, alts in enumerate(choices) if j != i for a in alts]
            for c in ranked:
                if any(c.id == a.id or _d2(c.p, a.p) < gap2 for a, gap2 in occupied):
                    continue
                if not _geometry_witness(w, picks, c, i):
                    continue
                choices[i].append(c)
                if len(choices[i]) == 3:
                    break
        alts = [c.id for c in choices[i][1:]] + ["", ""]
        out.append(WireRow(f"r{i + 1:02}", slot.tier, slot.beat, slot.role, pick.c.id, pick.force,
                           pick.order, alts[0], alts[1], pick.wps))
    return tuple(out)


def _signature(theme: str, objective: str, rows: tuple[WireRow, ...]) -> str:
    payload = json.dumps([theme, objective, [row.wire() for row in rows]], separators=(",", ":"), sort_keys=True)
    return hashlib.blake2s(payload.encode("ascii"), digest_size=16).hexdigest()


def _plan(w: _World, theme: str, objective: str, rows: tuple[WireRow, ...], propensity: dict) -> OpeningPlan:
    return OpeningPlan(theme, objective, rows, sum(w.forces[r.force] for r in rows), propensity,
                       _signature(theme, objective, rows))


def _row_pick(w: _World, row: WireRow, site_id: str) -> tuple[_Pick | None, str]:
    c, reason = w.candidate(site_id, "vehicle" if row.order == "park" else "post")
    if c is None:
        return None, reason
    if row.tier > w.tier:
        return None, "H15"
    if row.order == "park":
        if (row.beat != "vehicle" or row.role != "utility_vehicle"
                or c.site not in w.atlas.parking(w.facts.draw)):
            return None, "H17"
    else:
        if c.road < 0:
            return None, "H4" if row.beat == "tripwire" else "H20"
        if c.road < _mm(350):
            return None, "H4"
        # Relay standby pickets can stand past the standard tripwire window.
        if row.tier == 0 and c.road > _mm(1600 if w.relay else _REACH[0]):
            return None, "H11" if w.relay else "H15"
    if row.order == "patrol" and (w.policy.mode != "full" or w.relay or row.tier == 0
                                   or not _patrol_geometry(w, c, row.wps)):
        return None, "H16"
    return _Pick(c, _Slot(row.beat, row.role, row.tier), row.force, row.order, row.wps), ""


def _check(plan: OpeningPlan, w: _World) -> list[str]:
    errors = set()
    if len(plan.rows) > w.max_rows or not 0 <= plan.soldiers <= w.max_heads:
        errors.add("H17")
    if len({row.row for row in plan.rows}) != len(plan.rows):
        errors.add("H17")
    if w.arland:
        if plan.rows and w.facts.active_starter_site and plan.objective_site != w.facts.active_starter_site:
            errors.add("H20")
        if plan.objective_site:
            objective = next((o for o in _holds(w, probe=True) if o.wire_id == plan.objective_site), None)
            why = w.hold(objective)[1] if objective else "H20"
            if why:
                errors.add(why)
        elif plan.rows and plan.theme != "minimal":
            errors.add("H20")
    elif w.relay:
        if plan.objective_site != w.facts.relay_objective:
            errors.add("H11")
    elif plan.objective_site and plan.objective_site not in {o.wire_id for o in _base_targets(w, _REACH[0])}:
        errors.add("H20")
    picks: list[_Pick] = []
    valid_row_picks = []
    for row in sorted(plan.rows, key=lambda r: (r.tier, r.row)):
        pick, reason = _row_pick(w, row, row.site_id)
        if reason:
            errors.add(reason)
            continue
        errors.update(filter(None, (_layout_fail(w, picks, pick),)))
        if pick.force in w.forces:
            picks.append(pick)
            valid_row_picks.append((row, pick))
    if plan.soldiers != sum(w.forces.get(row.force, 0) for row in plan.rows):
        errors.add("H17")
    no_capacity = min(w.budget[0], w.hostile[0]) < w.forces.get(_SENTRY, 1) or not w.max_rows
    if (plan.rows or not no_capacity) and len(_coverage(w, picks)) < w.min_axes:
        errors.add("H9")
    if sum(p.order == "patrol" for p in picks) > 5 or any(
        _d2(p.c.p, q.c.p) < _sq(500) for i, p in enumerate(picks) if p.order == "patrol"
        for q in picks[:i] if q.order == "patrol"
    ):
        errors.add("H16")
    choices = [[pick.c] for _, pick in valid_row_picks]
    for i, (row, current) in enumerate(valid_row_picks):
        for site_id in (row.alt1, row.alt2):
            if not site_id:
                continue
            alt, reason = _row_pick(w, row, site_id)
            if reason:
                errors.add(reason)
                continue
            if not _role_ok(alt.c, row.role):
                errors.add("H20")
            if (alt.c.axis != current.c.axis or alt.c.native > current.c.native
                    or (row.tier == 0 and alt.c.road <= 700_000 < current.c.road)):
                errors.add("H8" if row.tier == 0 and alt.c.road <= 700_000 < current.c.road else
                           "H9" if alt.c.axis != current.c.axis else "H15")
            if not _geometry_witness(w, picks, alt.c, i):
                other = picks[:i] + picks[i + 1:]
                errors.add(_layout_fail(w, other, alt) or "H9")
            if any(_d2(alt.c.p, a.p) < _sq(w.spacing if max(row.tier, picks[j].slot.tier) <= 1 else 60)
                   or alt.c.id == a.id for j, options in enumerate(choices) if j != i for a in options):
                errors.add("H5")
            choices[i].append(alt.c)
    return sorted(errors)


def check_plan(plan: OpeningPlan, atlas: Atlas, usable: Usable, facts: Facts, policy: PlannerPolicy) -> list[str]:
    """Recheck an assembled plan, including each alternate. Codes refer to DESIGN.md §3.4.

    Pass learner bans/quarantines and the effective ledger headroom in the policy
    on an external recheck. Learner-only restrictions are also checked while sampling.
    """
    if error := _context_error(atlas, facts, policy):
        return [error.constraint or error.reason]
    return _check(plan, _World(atlas, usable, facts, policy))


def _fallback(w: _World, inventory: list[_Candidate], reason: str) -> OpeningPlan | PlanRefusal:
    if w.arland and w.facts.active_starter_site and not any(
        o.wire_id == w.facts.active_starter_site for o in _holds(w)
    ):
        return PlanRefusal("no_valid_opening", "H20")
    if w.max_rows < 2 or w.budget[0] < 2 * w.forces[_SENTRY]:
        return PlanRefusal("no_valid_opening", reason)
    slot = _Slot("tripwire", "roadblock", 0, (), 350, 1600 if w.relay else 1500)
    ranked = sorted(_pool(w, inventory, slot), key=lambda c: (-(c.paths or w.axes.get(c.axis, 0)), c.id))
    for first in ranked:
        if len(w.trips) >= 2 and w.trips[0] == w.trips[1] and first.id == w.trips[0]:
            continue
        a = _initial(w, first, replace(slot, beat="other_way") if w.arland and w.facts.draw == "E"
                     and w.facts.native_on else slot)
        if _layout_fail(w, [], a):
            continue
        for second in ranked:
            if first.axis == second.axis:
                continue
            b = _initial(w, second, replace(slot, beat="other_way"))
            if _layout_fail(w, [a], b) or len(_coverage(w, [a, b])) < w.min_axes:
                continue
            objectives = _holds(w) if w.arland else _base_targets(w, _REACH[0])
            oid = (w.facts.relay_objective if w.relay else w.facts.active_starter_site
                   or (objectives[0].wire_id if objectives else ""))
            pair = [a, b]
            if w.relay:
                _standby_beats(pair)
                contact = next(p.c.id for p in pair if p.slot.beat == "tripwire")
                if len(w.trips) >= 2 and w.trips[0] == w.trips[1] == contact:
                    continue
            rows = _rows(w, pair, inventory)
            plan = _plan(w, "minimal", oid, rows, {"source": "fallback", "arm": {}, "slots": []})
            if not _check(plan, w):
                return plan
    return PlanRefusal("no_valid_opening", reason)


def _sample(w: _World, arm: _Arm, inventory: list[_Candidate], loops, seed: tuple[str, int], attempt: int,
            arm_trace: dict) -> tuple[OpeningPlan | None, str]:
    picks, traces, bin_traces = [], [], []

    def add(slot: _Slot) -> bool:
        pick, trace = _fill(w, inventory, slot, picks, seed, len(picks), attempt)
        if not pick:
            return False
        picks.append(pick)
        base = {"beat": slot.beat, "tier": slot.tier, "role": slot.role}
        bin_traces.append({**trace[0], **base})
        traces.append({**trace[1], **base, "row": f"r{len(picks):02}"})
        return True

    for slot in arm.required:
        if not add(slot):
            return None, "H5"
    if len(_coverage(w, picks)) < w.min_axes:
        return None, "H9"
    for slot in arm.extra:
        add(slot)
    for tier in range(1, w.tier + 1):
        if arm.flavour == "roaming_patrols" and w.policy.mode == "full" and not w.relay:
            target = (0, 1, 3, 5)[tier]
            while sum(p.order == "patrol" for p in picks) < target:
                if not _add_patrol(w, arm, tier, loops, picks, traces, seed, len(picks), attempt):
                    break
        for slot in _depth(w, arm, tier):
            if tier == 3 and not w.relay and (sum(w.forces[p.force] for p in picks) * 100 >= w.budget[3] * 85):
                break
            if not add(slot) and tier == 3:
                break
    _upgrade(w, picks)
    _vehicle(w, picks)
    if w.relay:
        _standby_beats(picks)
        # Tier-0 Relay rows both consume a bin and site draw. Keep the beat
        # metadata consistent without rewriting any hashed draw parts.
        for i, p in enumerate(picks):
            if p.slot.tier == 0:
                traces[i]["beat"] = bin_traces[i]["beat"] = p.slot.beat
    rows = _rows(w, picks, inventory)
    prop = {"source": "rules", "arm": arm_trace, "slots": [*traces, *bin_traces], "attempt": attempt,
            "utc_bucket": w.policy.utc_bucket, "match_seed": seed}
    forced = getattr(w.learner, "forced_theme", None)
    if (forced is not None and forced() == arm.id) or any(p.c.id in w.pins or p.c.site.id in w.pins for p in picks):
        prop["source"] = "operator"
    plan = _plan(w, arm.id, arm.objective, rows, prop)
    violations = _check(plan, w)
    return (None, violations[0]) if violations else (plan, "")


def sample_opening(atlas: Atlas, usable: Usable, facts: Facts, policy: PlannerPolicy,
                   learner: LearnerView | None, match_seed: tuple[str, int], attempt: int = 0) -> OpeningPlan | PlanRefusal:
    if refusal := _context_error(atlas, facts, policy):
        return refusal
    w = _World(atlas, usable, facts, policy, learner)
    if not w.forces.get(_SENTRY):
        return PlanRefusal("no_valid_opening", "H8")
    if w.budget[0] < w.forces[_SENTRY] or w.hostile[0] < w.forces[_SENTRY] or not w.max_rows:
        # A successful no-placement decision, never a wire plan (WirePlan needs
        # at least one row). The exchange leaves Core's fallback untouched.
        objective = facts.active_starter_site if facts.active_starter_site and any(
            o.wire_id == facts.active_starter_site for o in _holds(w)) else facts.relay_objective if w.relay else ""
        return _plan(w, "empty", objective, (), {"source": "rules", "reason": "budget"})
    inventory = _inventory(w)
    arms = _arms(w, inventory)
    reason = ("H20" if w.arland and not _holds(w) else
              "H9" if len({c.axis for c in inventory if not c.low and c.road <= _mm(_REACH[0])} & w.open) < w.min_axes
              else "H5")
    if arms:
        loops = list(_loop_refs(w)) if policy.mode == "full" and not w.relay else []
        for index in range(max(0, attempt), max(0, attempt) + 8):
            arm, arm_trace = _draw_arm(w, arms, match_seed, index)
            plan, reason = _sample(w, arm, inventory, loops, match_seed, index, arm_trace)
            if plan is not None:
                return plan
    return _fallback(w, inventory, reason)


def enumerate_arms(atlas: Atlas, usable: Usable, facts: Facts, policy: PlannerPolicy) -> list[str]:
    if _context_error(atlas, facts, policy):
        return []
    w = _World(atlas, usable, facts, policy)
    return sorted(arm.id for arm in _arms(w, _inventory(w)))


def candidate_probes(atlas: Atlas, facts: Facts, policy: PlannerPolicy, learner: LearnerView | None,
                     known: set[str | tuple[str, str]], limit: int) -> list[Probe]:
    """Prioritize the starter and spread the opening probes over axes and bins.

    Use keys from each census use, including answers and outstanding requests.
    A legacy bare site id means the post use only. The census splits this list
    into 24-row batches and enforces the session-wide budget.
    """
    if limit <= 0 or _context_error(atlas, facts, policy):
        return []
    cap = min(512, limit)
    w = _World(atlas, {}, facts, policy, learner)
    seen = {key if isinstance(key, tuple) else (key, "post") for key in known}
    result = []

    def ask(c: _Candidate, use: str, radius: int = 0):
        key = c.id, use
        if len(result) < cap and key not in seen:
            result.append(Probe(c.id, c.site.x, c.site.z, use, radius))
            seen.add(key)

    if w.arland:
        for objective in _holds(w, probe=True):
            c, _ = w.hold(objective, probe=True)
            if c:
                ask(c, "hold", objective.r)
    inventory = _inventory(w, probe=True)
    groups = defaultdict(list)
    for c in inventory:
        if not c.low and c.axis in w.open and _mm(350) <= c.road <= _mm(1600 if w.relay else _REACH[0]):
            groups[c.axis, c.chain].append(c)
    for members in groups.values():
        members.sort(key=lambda c: (-_utility(w, c, "roadblock", []), c.id))
    ordered = [groups[key] for key in sorted(groups, key=lambda key: (abs(key[1] - 8), key[1], key[0]))]
    for offset in range(max(map(len, ordered), default=0)):
        for group in ordered:
            if offset < len(group):
                ask(group[offset], "post")
        if len(result) == cap:
            return result
    if policy.mode == "full" and not w.relay:
        if w.tier >= 1:
            for _, c, wps, _ in _loop_refs(w, probe=True):
                ask(c, "post")
                for sid in wps:
                    ask(w.candidate(sid, "waypoint", probe=True)[0], "waypoint")
        if policy.utility_vehicle == "if_missing":
            for site in atlas.parking(facts.draw):
                c, _ = w.candidate(site.wire_id, "vehicle", probe=True)
                if c:
                    ask(c, "vehicle")
    for c in sorted(inventory, key=lambda c: (not (c.id in w.pins or c.site.id in w.pins),
                                              c.road, -_utility(w, c, "roadblock", []), c.id)):
        if ((not c.low and c.road <= _mm(_REACH[0]))
                or (w.tier and not c.step and (w.tier >= 2 or not c.low) and c.road <= _mm(_REACH[w.tier]))):
            ask(c, "post")
        if len(result) == cap:
            break
    return result
