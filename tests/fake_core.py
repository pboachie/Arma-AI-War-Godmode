"""Reference Core model: an executable specification of the Core 1.0.15 opening runtime.

``FakeCore`` is a deterministic, in-process model of what Core 1.0.15 does on the opening
wire (docs/OPENING_PROTOCOL.md; section numbers in comments are the contract's: 1
negotiation, 2 ``core_runtime``, 3 ``core_opening``, 4 the sync operations, 5 the sites
route, 6 the state machines, 7 shedding, 8 the profile files and the fold, 9 the code
lists) and in its readiness keeper: negotiation and the hello, the legacy gate, the
stored-plan suspension, report stages and shedding, presence phases with ``unattended``,
the episode and its window statistics, keeper post states, staffing from blood and
bleeding, settle heals and maintenance treatment with their cap, the touch latch K, H, W,
C with the sticky ``player_hurt`` flag, loss classification, the restore budget and
back-off, site hazards and alternates, the connect-time top-up per transition with its
24 hour cap, step-up, tombstones with their own lifetimes, the outcome ring with
acknowledgement, the sites route and the fold.

It is used three ways:

* to drive the real middleware in-process: ``report()`` and ``sites_frame()`` return what
  Core would send, ``apply_reply()`` and ``apply_sites_reply()`` consume the replies;
* as the source of the named event scripts in ``SCRIPTS``. The qualification fixture
  replays the same scripts against the real Core (``FIXTURE_COMMANDS`` maps each event to
  a fixture command), so the model and the game code are held to one script set;
* as the subject of ``check_invariants()``, which reads only the action journal the model
  keeps, over the random scripts of ``random_script()``.

The module uses the standard library only (it does not import the middleware) and is
deterministic: no wall clock, no ``uuid``, no unseeded random numbers, no network, no
model. Positions of authored posts, side-operation sites, anchors and razor wire are
synthetic; base and stock patrol positions are stock game data.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from typing import Callable, Iterable

__all__ = [
    "FakeCore", "LoopbackMiddleware", "SCRIPTS", "SCRIPT_GROUPS", "FIXTURE_COMMANDS", "DEFAULT_PLANS",
    "play", "run_script", "check_invariants", "random_script", "transitions",
    "fold", "census_digest", "long_id", "band_of", "ScriptMismatch",
]

# ── Names (contract 0, 1) ──

CORE_BUILD = "1.0.15"
HELLO_KEY = "core_runtime_v1"
QUERY_FLAG = "core_runtime_v1"
SYNC_KEY = "core_opening_sync"
ROWS_KEY = "core_opening_rows"
ZONES_KEY = "core_opening_zones"

INT32_MAX = 2_147_483_647

# ── Fixed numbers (the pinned table; never policy) ──

SAMPLE_S = 10                      # member fitness sample per member
FACTS_TIMEOUT_S = 120              # draw unknown after GAME (C2-M8)
MARKER_TTL_S = 7 * 86400           # marker lapse
MARKER_REFRESH_S = 3600            # marker refreshed at most once an hour while hellos arrive
KILL_RECHECK_S = 60                # kill file re-read
HELLOLESS_REPLIES = 3              # hello-less stand-down: 3 successful replies ...
HELLOLESS_SPAN_S = 90              # ... spread over at least 90 s
BACKOFF_S = (120, 600, 1800)       # restore back-off
SITE_HAZARD_EVENTS = 2             # unattended attrition events at one site within restore_window_s
DEGRADED_REBUILD_S = 300           # at most half staffed for 300 s
TOPUP_WINDOW_S = 86400             # topup_cap is per rolling 24 h
TREAT_WINDOW_S = 3600              # treat_cap is per rolling hour
BLOCKED_RETRY_S = 30               # blocked rows are retried every 30 s
SPAWN_FAILED_S = 60                # no member after 60 s: lost (spawn_failed)
MEMBERS_PER_S = 2                  # engine queue: one member every 0.5 s
BLEED_PER_S = 5.5 / 60.0           # blood percent lost per second while bleeding (0.055 per minute, measured)
UNCONSCIOUS_BLOOD = 33.0           # unconscious at blood 0.333 (measured)
FIT_HEALTH = 50                    # health below 50 % is not fit (fixed)
WINDOW_MAX_S = 900                 # opening window after the first deploy
OUTCOME_RING = 32
OUTCOMES_PER_REPORT = 8
LOSSES_PER_REPORT = 8
TIMELINE_PER_REPORT = 24
TIMELINE_PER_ROW = 12
LOSSES_PER_ROW = 8
TOMBSTONES_MAX = 16
CONSUMED_OPS = 64
REPLY_PARSE_MAX = 131_072
ADVERT_MAX = 400
REFILL_BLOCKED_S = 600
HQ_RING_M = 300.0
HOLD_RING_M = 300.0
HOSTILE_AI_M = 150.0
HOSTILE_AI_AFTER_AI_M = 300.0
SIDE_OP_MARGIN_M = 60.0
SIDE_OP_RECENT_S = 120
NEAR_HOSTILE_M = 900.0
FOREIGN_NEAR_M = 300.0
DOWNS_NEAR_M = 200.0
LEGACY_KEEPOUT_M = 300.0           # a plan keeps out of 300 m of every legacy squad that was not intact
CONTACT_SUSTAIN_S = 10             # contact_s needs 10 s on foot within contact_m
SITES_PER_FRAME = 48
PROBES_PER_SESSION = 512
VERDICT_PROBES_PER_TICK = 4        # probe verdicts per tick (validator budget of 8 operations)
CENSUS_CAP = 1024
DEFEND_LEASH_M = 10.0              # ready needs the leader within defend_m + 10

TIER_BUDGET = {"ai_war_everon": (8, 12, 24, 40), "conflict": (6, 14, 28, 44), "relay_rush": (4, 4, 8, 12)}
HOSTILE_LIMIT = (14, 32, 70, 120)

# Stock head counts per post faction (the design's force table; Core reports what the prefabs hold).
FORCE_ORDER = ("sentry_team", "mg_team", "sniper_team", "light_fire_team", "fire_team", "at_team", "rifle_squad",
               "utility_light")
HEADS = {
    "ussr": {"sentry_team": 2, "mg_team": 2, "light_fire_team": 4, "fire_team": 4, "at_team": 4, "rifle_squad": 6,
             "utility_light": 0},
    "fia": {"sentry_team": 2, "mg_team": 2, "sniper_team": 2, "light_fire_team": 4, "fire_team": 5, "at_team": 4,
            "rifle_squad": 7},
}
AUTHORED_FORCE = {"ussr_sentry_team": "sentry_team", "ussr_fire_team": "light_fire_team"}

CAPABILITY_ORDER = ("facts", "ledger", "census", "plan", "restore", "topup", "scale", "patrol", "vehicle", "outcomes",
                    "store", "store_volatile", "carryover", "heal", "hazard_query", "clear_wire", "sight")
LOSS_CAUSE_ORDER = ("player", "editor", "ai", "self", "deleted", "evicted", "other", "unknown")
ATTRITION_ORDER = ("bleed_out", "self", "spawn_injury", "combat_ai", "steady", "evicted", "deleted")
STATIC_REASON_ORDER = ("bad_number", "out_of_bounds", "not_dry", "too_steep", "hq_ring", "hold_ring", "native_spawn",
                       "on_structure", "hazard_prop", "blocked", "unreachable")
PLAN_ROLES = frozenset({"roadblock", "guard_post", "observation_post", "ambush", "reserve", "patrol", "garrison",
                        "utility_vehicle"})
PLAN_BEATS = frozenset({"tripwire", "objective", "other_way", "depth", "vehicle"})
PLAN_ORDERS = frozenset({"defend", "patrol", "observe", "park"})
EPISODE_KINDS = frozenset({"opening", "redress", "refill", "operator"})
KEEPER_MODES = ("observe", "maintain", "full", "halt")
LEDGER_MODES = ("observe", "guard", "enforce")
BUCKETS = ("none", "lt150", "lt400", "lt800", "gt800")

# Flag bits of a site row (contract 5.3).
F_IN_BOUNDS, F_DRY, F_SLOPE_OK, F_NAV_OK, F_NAV_UNRESOLVED, F_CLEAR = 1, 2, 4, 8, 16, 32
F_IN_BASE_RADIUS, F_IN_HQ_RING, F_NATIVE_NEAR, F_ON_STRUCTURE, F_HAZARD_PROP = 64, 128, 256, 512, 1024
F_RELOCATED, F_HQ_CAPABLE, F_CONTROL_POINT = 2048, 4096, 8192

# Policy fields of contract 4.3 in wire order: (name, default, low, high, zero allowed).
# A default of None is per scenario. Core clamps every value into its range; the middleware
# can make Core more careful, never less. The ceilings of unattended_s, witness_s,
# restore_window_s and scenario_reserve are the ones of contract errata E12.
POLICY_FIELDS = (
    ("max_tier", None, 0, 3, False), ("grace_s", 90, 30, 180, False), ("empty_s", 150, 90, 1800, False),
    ("unattended_s", 300, 90, 86400, False), ("redress_s", 900, 600, 86400, True),
    ("tombstone_s", 3600, 900, 86400, True), ("tombstone_m", 300, 150, 1000, False),
    ("tombstone_episodes", 2, 1, 8, False), ("witness_m", 800, 400, 100000, False),
    ("witness_s", 1200, 1200, 604800, False), ("contact_m", 150, 100, 300, False),
    ("start_m", 400, 350, 100000, False), ("popin_m", 600, 500, 100000, False),
    ("step_start_m", 900, 700, 100000, False), ("defend_m", 20, 10, 50, False), ("hazard_m", 25, 15, 60, False),
    ("relocate_m", 40, 0, 40, False), ("native_m", 40, 30, 100000, False), ("hazard_query", 1, 0, 1, False),
    ("clear_wire", 0, 0, 1, False), ("clear_wire_m", 12, 5, 30, False), ("settle_s", 60, 0, 120, False),
    ("settle_heal", 1, 0, 1, False), ("treat", 1, 0, 1, False), ("treat_cap", 6, 1, 12, False),
    ("blood_ok", 70, 50, 95, False), ("bleed_s", 30, 10, 120, False), ("restore_budget", 3, 1, 5, False),
    ("restore_window_s", 21600, 3600, 604800, False), ("topup_cap", 6, 1, 12, False),
    ("muster_s", 0, 30, 300, True), ("scale_s", 0, 300, 900, True), ("native_reserve", 0, 0, 256, False),
    ("scenario_reserve", 0, 0, 1024, False), ("assumed_limit", 64, 16, 1024, False),
    ("fps_floor", 22, 15, 1000, False), ("post_rows", 12, 4, 16, False), ("max_body", 30000, 20000, 60000, False),
)
POLICY_ECHO = ("keeper", "ledger", "max_tier", "empty_s", "redress_s", "tombstone_s", "tombstone_m", "muster_s",
               "scale_s", "treat", "hazard_query", "clear_wire", "zones")


def default_policy(scenario: str, keeper: str = "maintain") -> dict:
    """Contract 4.3 defaults for one scenario, before any clamp."""
    policy = {"policy_id": "", "keeper": keeper, "ledger": "guard"}
    for name, default, _low, _high, _zero in POLICY_FIELDS:
        policy[name] = default
    if scenario == "relay_rush":
        policy["max_tier"] = 0
        policy["scenario_reserve"] = 24
    elif keeper == "full":
        policy["max_tier"] = 3
    else:
        policy["max_tier"] = {"ai_war_everon": 2, "conflict": 1}.get(scenario, 0)
    return policy


def clamp_policy(values: dict, scenario: str, limit: int) -> dict:
    """Core's clamp of contract 4.3: every value into its range, the cross-field floors, the
    Relay Rush floors and the native reserve cap of 0.25 L. Unknown keeper or ledger codes
    fall to ``observe``."""
    policy = dict(values)
    policy["keeper"] = policy.get("keeper") if policy.get("keeper") in KEEPER_MODES else "observe"
    policy["ledger"] = policy.get("ledger") if policy.get("ledger") in LEDGER_MODES else "observe"
    for name, _default, low, high, zero in POLICY_FIELDS:
        value = int(policy[name])
        if zero and value == 0:
            policy[name] = 0
            continue
        policy[name] = max(low, min(high, value))
    if scenario == "relay_rush":
        policy["empty_s"] = max(150, policy["empty_s"])
        policy["scale_s"] = 0
        policy["scenario_reserve"] = max(24, policy["scenario_reserve"])
        policy["max_tier"] = min(2, policy["max_tier"]) if policy["keeper"] != "full" else policy["max_tier"]
    policy["unattended_s"] = max(policy["empty_s"], policy["unattended_s"])
    policy["hazard_m"] = max(policy["defend_m"] + 5, min(60, policy["hazard_m"]))
    policy["native_reserve"] = min(policy["native_reserve"], limit // 4)
    return policy


# ── The fold (contract 8) and site identity (contract 5.2) ──

def fold(text: str) -> int:
    """Two Adler lanes modulo 65,521 over the ASCII codes; never negative, below 2^31 - 1."""
    a, c = 1, 0
    for code in text.encode("ascii"):
        a = (a + code) % 65521
        c = (c + a) % 65521
    return (c % 32768) * 65536 + a


def census_digest(rows: Iterable[tuple[str, str]]) -> int:
    """Fold of ``site_id:kind\\n`` over the enumerated rows in ascending site_id order."""
    return fold("".join(f"{site_id}:{kind}\n" for site_id, kind in sorted(rows)))


_SITE_BYTES = frozenset(b"abcdefghijklmnopqrstuvwxyz0123456789_")


def long_id(raw: str) -> str:
    """Contract 5.2: lower-case A-Z, every other byte outside ``a-z0-9_`` to ``_``, and an id
    longer than 40 characters cut to 34 + ``_`` + five hex digits of the fold of the whole id."""
    data = raw.encode("utf-8", "surrogatepass").lower()
    text = "".join(chr(code) if code in _SITE_BYTES else "_" for code in data)
    if len(text) <= 40:
        return text
    return f"{text[:34]}_{fold(text) % 0x100000:05x}"


def band_of(count: int) -> int:
    """Bands of contract 3.1: 0 solo (1), 1 small (2 to 5), 2 medium (6 to 15), 3 large (16+); -1 for nobody."""
    if count <= 0:
        return -1
    if count == 1:
        return 0
    if count <= 5:
        return 1
    if count <= 15:
        return 2
    return 3


def _u64(*parts) -> int:
    return int.from_bytes(hashlib.blake2s(repr(parts).encode(), digest_size=8).digest(), "big")


def _uuid(*parts) -> str:
    text = hashlib.blake2s(repr(parts).encode(), digest_size=16).hexdigest()
    return f"{text[:8]}-{text[8:12]}-4{text[13:16]}-a{text[17:20]}-{text[20:32]}"


def _hex32(*parts) -> str:
    return hashlib.blake2s(repr(parts).encode(), digest_size=16).hexdigest()


def _dist(ax: float, az: float, bx: float, bz: float) -> float:
    return math.hypot(ax - bx, az - bz)


def _whole(value: float) -> int:
    return int(math.floor(value + 0.5))


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, int(value)))


def _pct(value: float) -> int:
    return _clamp(int(math.floor(value + 0.5)), 0, 100)


def _round1(value: float) -> float:
    return float(f"{value:.1f}")


def _dumps(value) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True)


def _file_pos(pos: tuple[float, float, float]) -> str:
    return ",".join(f"{component:.1f}" for component in pos)


def _read_file_pos(text: str) -> tuple[float, float, float]:
    x, y, z = (float(part) for part in text.split(","))
    if not all(abs(component) <= 100000 for component in (x, y, z)):
        raise ValueError("stored coordinate outside wire range")
    return x, y, z


# ── World data ──
# Bases: stock Conflict military bases (entity name, or "" for an unnamed base entity, x, y, z,
# radius, HQ-capable, control point). Native points: stock FIA ambient patrol spawn points
# (registered whether or not the game flag spawns them). Bases and native points are stock game
# data; on Everon they are the rows the WP-C3 census measured on a dedicated server. Everything
# else is synthetic: authored opening posts and razor wire stand a few metres from stock
# checkpoint points, side-operation sites and anchors are invented positions.

TERRAIN_BOX = {"everon": (0.0, 0.0, 12800.0, 12800.0), "arland": (0.0, 0.0, 4096.0, 4096.0)}

_BASES = {
    "everon": (
        ("HQNorth", 1293.5, 37.8, 6025.0, 250, True, False), ("HQSouth", 5120.1, 14.9, 3993.6, 250, True, False),
        ("LongHill", 2158.3, 107.5, 5912.3, 150, False, False), ("Briars", 1934.0, 81.1, 5166.9, 150, False, False),
        ("", 2594.7, 91.9, 5384.8, 150, False, True),       # Le Moule
        ("", 2930.3, 117.4, 5938.6, 150, False, False),     # Villeneuf
        ("", 3504.5, 181.9, 5818.9, 150, False, True),      # the AA military base
        ("", 4203.0, 93.4, 5532.6, 150, False, False),      # Pinewood Lake
        ("", 3801.7, 113.5, 5006.4, 150, False, True),      # Richemont
        ("", 4627.0, 76.8, 4749.8, 150, False, False),      # the valley
        ("", 4128.6, 107.0, 4047.8, 150, False, False),     # Wolf Hill
        ("", 3300.1, 120.5, 4463.0, 150, False, False),     # Shepherd's Pond
        ("", 2624.6, 82.0, 4891.9, 150, False, False),      # Kervel
    ),
    "arland": (
        ("HQEast", 1621.8, 4.0, 902.7, 150, True, False), ("HQWest", 1157.7, 1.2, 3282.5, 150, True, False),
        ("AirportNorth", 946.6, 38.2, 2895.5, 150, False, False), ("ArlevilleBase", 2727.1, 77.5, 1680.7, 150, False, False),
        ("BeauregardBase", 3297.5, 2.0, 2860.2, 150, False, True), ("Farm", 2208.9, 53.8, 2909.5, 150, False, False),
        ("MilitarySouth", 1413.4, 11.0, 1857.5, 150, False, True), ("MossHill", 2292.8, 89.2, 1223.6, 150, False, False),
        ("Tower", 2508.0, 148.6, 2268.6, 10, False, False),  # the Signal Hill relay
    ),
}

# Stock patrol spawn points on Everon: two per base plus one per prepared checkpoint site.
_EVERON_NATIVE = ((1302.0, 6016.5), (1303.4, 6015.1), (1789.9, 5905.2), (1922.1, 5159.6), (1923.8, 5160.7),
                  (2094.3, 5434.7), (2158.3, 5924.3), (2158.3, 5926.3), (2601.4, 5374.8), (2602.5, 5373.1),
                  (2636.5, 4890.7), (2638.5, 4890.5), (2932.4, 5950.4), (2932.7, 5952.4), (2945.6, 5188.3),
                  (3054.2, 5190.5), (3067.7, 5246.1), (3071.3, 5338.2), (3096.0, 5217.2), (3277.5, 5130.9),
                  (3286.5, 4459.8), (3288.5, 4460.2), (3492.2, 5825.7), (3494.0, 5824.8), (3812.9, 5002.1),
                  (3814.8, 5001.3), (4035.4, 4763.3), (4132.0, 4034.3), (4131.5, 4036.2), (4201.4, 5544.5),
                  (4201.2, 5546.4), (4352.9, 4316.9), (4634.8, 4740.7), (4636.2, 4739.2), (4783.0, 4393.1),
                  (5119.0, 4005.5), (5118.8, 4007.5))

# The stock checkpoint patrol points among them (each stands at a prepared checkpoint with razor wire).
_EVERON_CHECKPOINTS = ((1789.9, 5905.2), (2094.3, 5434.7), (2945.6, 5188.3), (3054.2, 5190.5), (3067.7, 5246.1),
                       (3071.3, 5338.2), (3096.0, 5217.2), (3277.5, 5130.9), (4035.4, 4763.3), (4352.9, 4316.9),
                       (4783.0, 4393.1))

_ARLAND_NATIVE = ((964.5, 2859.5), (947.9, 2919.0), (2743.6, 1727.0), (2738.3, 1685.9), (3272.2, 2888.1),
                  (3326.1, 2839.8), (2229.7, 2888.7), (2190.5, 2898.1), (1642.3, 892.9), (1595.9, 914.7),
                  (1157.7, 3310.7), (1174.3, 3273.1), (1413.4, 1824.6), (1395.3, 1875.6), (2279.9, 1229.2),
                  (2267.1, 1206.8), (1020.3, 2963.6), (1103.7, 2872.5), (1107.6, 2563.8), (1193.3, 2544.4),
                  (1278.2, 2101.1), (1310.0, 1871.4), (1363.8, 2964.1), (1372.8, 1823.5), (1388.3, 2369.1),
                  (1417.2, 2386.8), (1460.7, 1163.2), (1593.0, 2002.1), (1659.4, 3167.6), (1660.4, 3289.3),
                  (1674.4, 3013.4), (1792.1, 3285.2), (1798.9, 1977.2), (1885.3, 1047.6), (1919.1, 2488.9),
                  (1936.1, 3308.6), (1945.8, 3302.8), (1991.4, 1834.7), (2015.9, 3471.1), (2020.8, 1143.4),
                  (2029.3, 1204.7), (2030.4, 2681.8), (2035.7, 2690.0), (2053.2, 1983.5), (2054.9, 1613.5),
                  (2057.4, 2133.8), (2091.1, 2534.6), (2095.1, 1367.1), (2219.0, 2000.6), (2248.4, 1215.2),
                  (2303.3, 3126.5), (2308.4, 2321.9), (2347.5, 1698.2), (2365.4, 1282.3), (2440.6, 2138.8),
                  (2445.1, 1480.5), (2474.3, 1915.4), (2478.5, 889.8), (2498.0, 2783.2), (2502.4, 2269.6),
                  (2503.2, 2274.6), (2516.2, 2663.3), (2528.2, 2284.2), (2580.4, 2364.9), (2585.2, 1467.7),
                  (2593.2, 1380.4), (2598.2, 2469.1), (2613.1, 1954.3), (2671.0, 1867.9), (2678.2, 1504.8),
                  (2690.2, 1667.0), (2742.0, 1916.3), (2748.1, 3169.9), (2838.3, 3026.8), (2846.3, 3090.0),
                  (2908.6, 3064.4), (2996.4, 2955.4), (3028.9, 2452.1), (3064.6, 2431.9), (3075.3, 2028.9),
                  (3087.2, 2652.8), (3135.8, 2762.9), (3179.7, 2831.4), (3185.7, 2819.6), (3237.1, 2701.3),
                  (3247.1, 2342.6), (3322.3, 2590.5))

# Synthetic authored opening posts on AI War Everon (post id, legacy group type, x, z): a few
# metres from a stock checkpoint point and its razor wire, as the real ones are.
_AUTHORED = (("longhill_road", "ussr_sentry_team", 2099.0, 5441.0),
             ("sawmill_approach", "ussr_fire_team", 2939.0, 5193.0),
             ("richemont_road", "ussr_sentry_team", 4039.0, 4767.0))

# Synthetic razor wire (special-collision props) at every Everon stock checkpoint and two on Arland.
_WIRE_OFFSETS = ((4.0, -3.0), (-5.0, 2.0), (6.5, 6.0))
_PROPS = {
    "everon": tuple((_round1(x + dx), _round1(z + dz)) for x, z in _EVERON_CHECKPOINTS for dx, dz in _WIRE_OFFSETS),
    "arland": ((1889.0, 1044.0), (2098.0, 1371.0)),
}

# Synthetic side-operation sites (site id, x, z, radius) and spawn anchors of the AI War scenarios.
_SIDE_OPS = {"ai_war_everon": (("test_route_pickup", 1120.0, 6080.0, 25), ("test_route_delivery", 1260.0, 5900.0, 25))}
_ANCHORS = {"ai_war_everon": ((1500.0, 6300.0), (3300.0, 5000.0), (4600.0, 4200.0)),
            "relay_rush": ((1350.0, 5850.0), (5000.0, 4150.0))}

# Draws: (US main base key, USSR main base key).
DRAWS = {
    "everon": {"us_north": ("HQNorth", "HQSouth"), "us_south": ("HQSouth", "HQNorth")},
    "arland": {"E": ("HQEast", "HQWest"), "W": ("HQWest", "HQEast")},
}
SCENARIO_TERRAIN = {"ai_war_everon": "everon", "relay_rush": "everon", "conflict": "arland"}


def _height(terrain: str, x: float, z: float) -> float:
    """A smooth synthetic terrain height (the model needs a ``y``, not a real one)."""
    base = 30.0 if terrain == "everon" else 12.0
    return _round1(base + 20.0 * math.sin(x / 700.0) + 15.0 * math.cos(z / 500.0) + 25.0)


def _base_id(key: str) -> str:
    """Site id of a named base: ``base_`` + the entity name (contract 5.2)."""
    return long_id("base_" + key)


def _base_site_ids(bases: Iterable[tuple]) -> list[str]:
    """Site ids of a terrain's bases in the order given (contract errata E1): ``base_`` + the
    entity name, or ``base_<x>_<z>`` in whole metres (half away from zero) for an unnamed base;
    the id is cut to 40 characters first, then colliding ids get ``_2``, ``_3`` after sorting by
    (x, z), cutting the head so the id stays within 40."""
    raw = []
    for name, x, _y, z, *_rest in bases:
        raw.append(long_id("base_" + name) if name else f"base_{_whole(x)}_{_whole(z)}"[:40])
    order = sorted(range(len(raw)), key=lambda i: (bases[i][1], bases[i][3]))
    seen: dict[str, int] = {}
    ids = list(raw)
    for i in order:
        seen[raw[i]] = seen.get(raw[i], 0) + 1
        if seen[raw[i]] > 1:
            suffix = f"_{seen[raw[i]]}"
            ids[i] = raw[i][:40 - len(suffix)] + suffix
    return ids


# ── Records ──

class _Member:
    __slots__ = ("index", "life", "health", "blood", "bleed_since", "player_hurt")

    def __init__(self, index: int):
        self.index = index
        self.life = "ALIVE"          # ALIVE, INCAPACITATED, DEAD
        self.health = 100.0
        self.blood = 100.0
        self.bleed_since = -1        # mission second the current bleed started, -1 when not bleeding
        self.player_hurt = False     # sticky for the member's life

    @property
    def alive(self) -> bool:
        return self.life != "DEAD"

    def bleed_for(self, now: int) -> int:
        return now - self.bleed_since if self.bleed_since >= 0 else 0

    def fit(self, now: int, blood_ok: int, bleed_s: int) -> bool:
        return (self.life == "ALIVE" and self.health >= FIT_HEALTH and self.blood >= blood_ok
                and self.bleed_for(now) <= bleed_s)

    def heal(self) -> None:
        """``FullHeal(false)``: health and blood restored, every bleeding removed, conscious again."""
        self.health = 100.0
        self.blood = 100.0
        self.bleed_since = -1
        if self.life == "INCAPACITATED":
            self.life = "ALIVE"


class _Row:
    """One keeper record (a plan row, an authored fallback row, a withdrawn record or a legacy squad)."""

    __slots__ = (
        "row", "tier", "beat", "role", "force", "order", "sites", "alt", "wps", "source", "authored",
        "x", "y", "z", "off", "prop_m", "wp", "state", "reason", "retry_at", "members", "planned", "group",
        "populated_at", "seed_s", "hp_30s", "next_sample", "next_timeline", "timeline_step", "latch",
        "restores", "restore_times", "next_restore_s", "hold_players", "topup_times", "topup_transition",
        "heals", "treated", "treat_times", "unseen_losses", "attr", "kills_player", "losses_other", "downs_near",
        "contact_s", "clear_s", "foot_since", "last_near_s", "dormant_alive", "dormant_back", "losses_group",
        "blocked_since", "reported_episode", "low_since", "ticket", "timeline", "loss_ring", "foreign_m",
        "last_cause", "seeded_episode", "squad", "transitions", "hazard_pending", "blood_min_seed",
        "settle_until", "vehicle", "removed_editor", "engaged_pin", "alt_pos", "suppressed", "terminal_episode",
    )

    def __init__(self, row: str, tier: int, beat: str, role: str, force: str, order: str, sites: list[str],
                 wps: tuple[tuple[str, tuple[float, float, float]], ...], source: str, planned: int):
        self.row, self.tier, self.beat, self.role, self.force, self.order = row, tier, beat, role, force, order
        self.sites = sites           # [primary, alt1, alt2] (non-empty entries only)
        self.alt = 0
        self.wps = wps
        self.source = source
        self.authored = source == "authored" or source == "legacy"
        self.x = self.y = self.z = 0.0
        self.off = 0
        self.prop_m = -1
        self.wp = "full"
        self.state = "planned"
        self.reason = ""
        self.retry_at = 0
        self.members: list[_Member] = []
        self.planned = planned
        self.group = False           # a group (or vehicle) of this row stands in the world
        self.vehicle = force == "utility_light"
        self.populated_at = -1
        self.seed_s = -1
        self.hp_30s = -1
        self.next_sample = 0
        self.next_timeline = -1
        self.timeline_step = 0
        self.latch = ""
        self.terminal_episode = -1
        self.restores = 0
        self.restore_times: list[int] = []
        self.next_restore_s = -1
        self.hold_players = False    # lost while players were present: waits for empty and a close
        self.topup_times: list[int] = []
        self.topup_transition = -1
        self.heals = 0
        self.treated = 0
        self.treat_times: list[int] = []
        self.unseen_losses = 0
        self.attr: dict[str, int] = {}
        self.kills_player = 0
        self.losses_other = 0
        self.downs_near = 0
        self.contact_s = -1
        self.clear_s = -1
        self.foot_since = -1
        self.last_near_s = -10 ** 9
        self.dormant_alive = -1
        self.dormant_back = None
        self.losses_group: list[tuple[str, str]] = []   # (cause, phase) of every loss of the current group
        self.blocked_since = -1
        self.reported_episode = -1
        self.low_since = -1
        self.ticket = 0
        self.timeline: list[dict] = []
        self.loss_ring: list[dict] = []
        self.foreign_m = -1
        self.last_cause = ""
        self.seeded_episode = False
        self.squad = ""
        self.transitions: list[str] = ["planned"]
        self.hazard_pending = False
        self.blood_min_seed = 100.0
        self.settle_until = -1
        self.removed_editor = False
        self.engaged_pin = False     # re-materialised with more members than parked: engaged for good
        self.suppressed = False      # a utility vehicle row not needed: stock vehicles stand at the main base
        self.alt_pos: list[tuple[float, float, float, int, int, str]] = []   # per site: x, y, z, off, prop_m, order

    @property
    def site(self) -> str:
        return self.sites[self.alt] if self.alt < len(self.sites) else self.sites[-1]

    def alive_members(self) -> list[_Member]:
        return [member for member in self.members if member.alive]

    def staffed(self, now: int, blood_ok: int, bleed_s: int) -> int:
        if self.vehicle:
            return 0
        return sum(1 for member in self.members if member.fit(now, blood_ok, bleed_s))

    def add_latch(self, letter: str) -> bool:
        if letter in self.latch:
            return False
        self.latch = "".join(ch for ch in "KHWC" if ch in self.latch or ch == letter)
        return True


class _Tombstone:
    __slots__ = ("site_id", "x", "z", "episode", "empty_since_close", "row")

    def __init__(self, site_id: str, x: float, z: float, episode: int, row: str):
        self.site_id, self.x, self.z, self.episode, self.row = site_id, x, z, episode, row
        self.empty_since_close = 0


class _Player:
    __slots__ = ("pid", "deployed", "x", "z", "observer", "vehicle", "faction")

    def __init__(self, pid: int):
        self.pid = pid
        self.deployed = False
        self.x = self.z = 0.0
        self.observer = None         # (x, z) of an MP observer camera while undeployed (preload or editor)
        self.vehicle = False
        self.faction = "us"


class _Verdict:
    __slots__ = ("site_id", "use", "x", "y", "z", "r", "flags", "reason", "off", "prop_m", "usable", "seq")

    def __init__(self, site_id, use, x, y, z, r, flags, reason, off, prop_m, usable, seq):
        self.site_id, self.use, self.x, self.y, self.z, self.r = site_id, use, x, y, z, r
        self.flags, self.reason, self.off, self.prop_m, self.usable, self.seq = flags, reason, off, prop_m, usable, seq

    def wire(self) -> dict:
        return {"site_id": self.site_id, "kind": "probe", "src": "probe", "x": _round1(self.x), "y": _round1(self.y),
                "z": _round1(self.z), "r": 0, "flags": self.flags, "reason": self.reason, "use": self.use,
                "off": self.off}


class ScriptMismatch(AssertionError):
    """A script expectation did not hold."""


# ── FakeCore ──

class FakeCore:
    """A deterministic model of one game world running Core (1.0.15 by default).

    ``build`` below ``1.0.15`` models Core 1.0.14: no runtime, no query flag, no envelope,
    the legacy opening only. ``marker`` writes a valid opt-in marker into the profile store
    before the world loads (an armed start). The keyword-only options after ``marker`` are
    additions to the frozen signature, all with defaults: ``seed`` and ``world`` make the
    session id, ``profile`` is the ``$profile:`` store (share one dict across worlds with
    ``next_world``), ``unix`` the Unix time at world load, ``store_ok`` the profile
    self-test (False: ``store_volatile``, everything in memory), ``store_error`` a profile
    whose self-test passed but whose later writes fail (``store`` reads ``error`` and an
    applied operation is acked with reason ``store_failed``), ``heal`` capability ``heal``
    (qualification W6), ``carryover`` capability
    ``carryover``, ``restored`` a world loaded from a stock save, ``facts_ready_s`` when the
    bases report ready (``None``: never, the draw-timeout case), ``engine_limit`` the engine
    AI limit, ``natives`` stock AI alive, ``host_bytes`` pads the host report to that size,
    ``squads`` adds that many command squads to the host report, ``kill_file`` creates the
    kill switch file before load, ``props`` replaces the razor-wire props and ``hq_vehicle``
    says whether stock vehicles stand at the US main base."""

    def __init__(self, *, terrain: str, scenario: str, draw: str, host: str, build: str = CORE_BUILD,
                 marker: bool = False, seed: int = 0, world: int = 0, profile: dict | None = None,
                 unix: int = 1796083200, store_ok: bool = True, heal: bool = True, carryover: bool = False,
                 restored: bool = False, facts_ready_s: int | None = 1, engine_limit: int = 128,
                 natives: int = 0, host_bytes: int = 0, squads: int = 0, kill_file: bool = False,
                 props: Iterable[tuple[float, float]] | None = None, hq_vehicle: bool = True,
                 store_error: bool = False) -> None:
        if terrain not in TERRAIN_BOX:
            raise ValueError("terrain must be everon or arland")
        if draw not in DRAWS[terrain]:
            raise ValueError(f"draw must be one of {sorted(DRAWS[terrain])} on {terrain}")
        if host not in ("component", "hook", "relay"):
            raise ValueError("host must be component, hook or relay")
        self.terrain, self.scenario, self.draw, self.creator, self.build = terrain, scenario, draw, host, build
        version = tuple(int(part) for part in build.split("."))
        self.runtime = version >= (1, 0, 15) and SCENARIO_TERRAIN.get(scenario) == terrain
        self.relay = scenario == "relay_rush"
        self.profile = profile if profile is not None else {}
        self.seed, self.world = seed, world
        self.options = {"store_ok": store_ok, "heal": heal, "carryover": carryover, "restored": restored,
                        "facts_ready_s": facts_ready_s, "engine_limit": engine_limit, "natives": natives,
                        "host_bytes": host_bytes, "squads": squads, "hq_vehicle": hq_vehicle, "unix": unix,
                        "store_error": store_error}
        self.now = 0
        self.unix0 = unix
        self.session_id = "core_" + _uuid(seed, world, terrain, scenario, draw, "session")
        self.instance = _uuid(seed, world, terrain, scenario, draw, "instance")
        self.post_faction = "fia" if scenario == "conflict" else "ussr"
        self.heads = HEADS[self.post_faction]
        # world
        self.bases = []
        for (key, x, y, z, radius, hq, cp), site_id in zip(_BASES[terrain], _base_site_ids(_BASES[terrain])):
            self.bases.append({"key": key, "site_id": site_id, "x": x, "y": y, "z": z, "r": radius, "hq": hq,
                               "cp": cp})
        self.native_points = self._native_points()
        self.props = [tuple(p) for p in (props if props is not None else _PROPS[terrain])]
        self.authored = _AUTHORED if scenario == "ai_war_everon" else ()
        self.side_ops = [{"site_id": "sop_" + sid, "x": x, "z": z, "r": r} for sid, x, z, r in _SIDE_OPS.get(scenario, ())]
        self.side_op_active: dict[str, int] = {}
        self.anchors = list(_ANCHORS.get(scenario, ()))
        self.enumerated = self._enumerate()
        self.digest = census_digest((row["site_id"], row["kind"]) for row in self.enumerated)
        self.native_on = scenario == "conflict"
        self.natives = natives
        self.waves = 0
        self.commands = 0
        self.placements = 0
        self.fps = 30
        self.engine_limit = engine_limit
        self.evictions = 0
        self.denied_post = 0
        self.near_hostile_extra = 0
        # game and facts
        self.game = False
        self.game_at = -1
        self.facts_ready = False
        self.facts_at = -1
        self.draw_unknown = False
        self.restored = False
        self.ended = False
        self.hq_us = self.hq_ussr = ""
        self.base_owner: dict[str, str] = {}
        self.base_spawn: dict[str, bool] = {}
        self.hq_vehicle = hq_vehicle
        # presence
        self.players: list[_Player] = []
        self.next_pid = 1
        self.connected_ever = False
        self.legacy_count = 0
        self.phase = "starting"
        self.phase_since = 0
        self.phase_history: list[tuple[int, str]] = [(0, "starting")]
        self.empty_since = 0
        self.idle_since = -1
        self.new_connect = False
        self.transition_id = 0
        # negotiation (contract 1)
        self.neg = "inert" if not self.runtime else "dormant"
        self.stage = "none"
        self.helloless = 0
        self.helloless_first = -1
        self.helloless_pending = False
        self.success_seen = False
        self.stage_after_report = ""
        self.last_report_flagged = False
        self.history_incomplete = False
        self.last_hello_unix = -1
        self.marker_written_unix = -1
        self.boots = 0
        self.store_state = "ok" if store_ok else "volatile"
        self.writes_fail = False          # set at world load when store_error is given
        self.legacy_released = False      # a connect while the stored-plan branch was suspended
        self.legacy_wait_empty = False    # legacy squads kept while connected: the plan waits for empty
        self.memory_store: dict[str, dict] = {}
        # policy
        self.policy = clamp_policy(default_policy(scenario), scenario, self._limit()[0])
        self.keeper = "none"
        self.policy_id = ""
        self.zones: list[tuple[str, float, float, int]] = []
        self.deferred: dict[str, int] = {}
        self.upgrade_wait = False
        # operations
        self.revision = 0
        self.ack = {"operation_id": "", "revision": 0, "status": "", "reason": ""}
        self.consumed: list[str] = []
        self.outcome_ack = 0
        self.want_facts = False
        # plan and rows
        self.plan: dict | None = None
        self.rows: dict[str, _Row] = {}
        self.withdrawn: list[_Row] = []
        self.legacy: dict[str, _Row] = {}
        self.legacy_attempted = False
        self.world_seeded = False
        self.takeover = "none"
        self.tier_live = -1
        self.start_done = False
        self.grace_until = -1
        self.topup_queue: list[str] = []
        self.muster_queue: list[str] = []
        self.muster_done = False
        self.hazard_events: dict[str, list[int]] = {}
        # episode (6.4)
        self.ep_seq = 1
        self.ep_state = "idle"
        self.ep_closed = ""
        self.ep_fresh = False
        self.quiet_since = -1
        self.closed_log: list[tuple[int, bool]] = []
        self._reset_window()
        # tombstones and outcomes
        self.tombstones: list[_Tombstone] = []
        self.outcome_seq = 0
        self.ring: list[dict] = []
        self.dropped = 0
        self.carry: list[dict] = []
        self.next_outcomes_save = 0
        self.loss_seq = 0
        # census and sites (contract 5)
        self.census_complete = False
        self.verdicts: dict[tuple[str, str], _Verdict] = {}
        self.new_probes = 0
        self.probes_refused = 0
        self.batches: dict[int, list[dict]] = {}
        self.last_batch = 0
        self.probe_queue: list[tuple[int, dict]] = []
        self.sites_open = False
        self.sites_stop = False
        self.sites_inflight = False
        self.sites_started = False
        self.server_next: int | None = None
        self.verdict_offset = len(self.enumerated)   # one upload cursor over enumerated and verdict rows (E5)
        self.reopen_header = False
        self.frame_queue: list[tuple[int, list[dict]]] = []
        # reports
        self.reports = 0
        self.full_reports = 0
        self.bases_last: list | None = None
        self.bases_age = 0
        self.posts_offset = 0
        # journal and log
        self.journal: list[dict] = []
        self.log: list[tuple[int, str]] = []
        self.notes: list[str] = []
        if kill_file:
            self.profile["godmode_keeper_off.txt"] = {}
        if marker and self.runtime:
            policy = default_policy(scenario)
            self._write_marker(policy, keeper="maintain", unix=unix - 3600)
        self.writes_fail = bool(store_error) and self.store_state == "ok"
        self._load_world()

    # ── world data ──

    def _native_points(self) -> list[tuple[str, float, float]]:
        points = list(_EVERON_NATIVE if self.terrain == "everon" else _ARLAND_NATIVE)
        points.sort()
        result, seen = [], {}
        for x, z in points:
            base = f"nsp_{_whole(x)}_{_whole(z)}"
            seen[base] = seen.get(base, 0) + 1
            result.append((base if seen[base] == 1 else f"{base}_{seen[base]}", x, z))
        return result

    def _enumerate(self) -> list[dict]:
        rows = []

        def add(site_id, kind, x, z, r=0, flags=0):
            rows.append({"site_id": long_id(site_id), "kind": kind, "src": "game", "x": _round1(x),
                         "y": _height(self.terrain, x, z), "z": _round1(z), "r": r, "flags": flags, "reason": "",
                         "use": "", "off": 0})

        for base in self.bases:
            add(base["site_id"], "base", base["x"], base["z"], base["r"],
                (F_HQ_CAPABLE if base["hq"] else 0) | (F_CONTROL_POINT if base["cp"] else 0))
        for site_id, x, z in self.native_points:
            add(site_id, "native_spawn", x, z, 0, F_IN_BASE_RADIUS if self._in_base(x, z) else 0)
        for post_id, _group, x, z in self.authored:
            add("post_" + post_id, "post_authored", x, z, 0, F_IN_BASE_RADIUS if self._in_base(x, z) else 0)
        for site in self.side_ops:
            add(site["site_id"], "side_op", site["x"], site["z"], site["r"],
                F_IN_BASE_RADIUS if self._in_base(site["x"], site["z"]) else 0)
        for x, z in self.anchors:
            add(f"anchor_{_whole(x)}_{_whole(z)}", "anchor", x, z, 0, F_IN_BASE_RADIUS if self._in_base(x, z) else 0)
        rows.sort(key=lambda row: row["site_id"])
        return rows[:CENSUS_CAP]

    def _in_base(self, x: float, z: float) -> bool:
        return any(_dist(x, z, b["x"], b["z"]) <= b["r"] for b in self.bases)

    def _base(self, site_id: str) -> dict:
        return next(b for b in self.bases if b["site_id"] == site_id)

    # ── clock, store and world load ──

    @property
    def unix(self) -> int:
        return self.unix0 + self.now

    def _limit(self) -> tuple[int, str]:
        limit = getattr(self, "engine_limit", 128)
        if 16 <= limit <= 1024:
            return limit, "engine"
        policy = getattr(self, "policy", None)
        return (policy["assumed_limit"] if policy else 64), "assumed"

    def _store_get(self, name: str) -> dict | None:
        store = self.memory_store if self.store_state == "volatile" else self.profile
        record = store.get(name)
        if not isinstance(record, dict) or type(record.get("seq")) is not int or record["seq"] < 1 or \
                record.get("version") != 1 or type(record.get("check")) is not int:
            return None
        packed = _dumps({**record, "check": 0})
        return record if len(_dumps(record)) <= 32768 and fold(packed) == record["check"] else None

    def _store_put(self, name: str, value: dict) -> None:
        """Two-generation write (contract 8), modelled as one record per logical file. With a
        volatile store the record lives in memory; when writes fail nothing is written and the
        store reads ``error`` (Core keeps the applied operation in memory, ack ``store_failed``)."""
        if self.writes_fail:
            self.store_state = "error"
            return
        store = self.memory_store if self.store_state == "volatile" else self.profile
        previous = self._store_get(name)
        value = dict(value)
        value["seq"] = (previous.get("seq", 0) + 1) if previous else 1
        value["check"] = 0
        value["check"] = fold(_dumps(value))
        store[name] = value

    def _store_del(self, name: str) -> None:
        self.profile.pop(name, None)
        self.memory_store.pop(name, None)

    def _kill_file(self) -> bool:
        return "godmode_keeper_off.txt" in self.profile

    def _write_marker(self, policy: dict, *, keeper: str, unix: int | None = None) -> None:
        marker = {"version": 1, "armed": 1 if keeper in ("maintain", "full", "halt") else 0, "keeper": keeper,
                  "policy_id": policy.get("policy_id", ""),
                  "last_hello_unix": unix if unix is not None else self.unix, "boots": self.boots}
        for name, *_rest in POLICY_FIELDS:
            marker[name] = policy[name]
        marker["ledger"] = policy.get("ledger", "guard")
        marker["zones"] = [{"kind": k, "pos": f"{x:.1f},{z:.1f}", "r": str(r)} for k, x, z, r in self.zones]
        self._store_put("aiwar_keeper", marker)
        self.marker_written_unix = self.unix

    def _marker(self) -> dict | None:
        return self._store_get("aiwar_keeper")

    def _load_world(self) -> None:
        if not self.runtime:
            self._log("[GodMode:Runtime] none (Core 1.0.14 or an unverified scenario)")
            return
        if self._kill_file():
            self._store_del("aiwar_keeper")
            self.neg = "inert"
            self.stage = "none"
            self._log("[GodMode:Runtime] stage=none armed=0 session={} build={} host={}".format(
                self.session_id, self.build, self.host_label))
            return
        marker = self._marker()
        if marker:
            last_hello = marker.get("last_hello_unix", 0)
            if marker.get("armed") != 1 or marker.get("keeper") not in ("maintain", "full"):
                self._store_del("aiwar_keeper")
            elif type(last_hello) is not int or last_hello <= 0 or self.unix - last_hello > MARKER_TTL_S:
                self._store_del("aiwar_keeper")
                self._log("[GodMode:Runtime] standdown reason=expired deleted=0")
            else:
                self.boots = max(0, int(marker.get("boots", 0))) + 1
                self.neg = "armed_start"
                policy = {name: marker[name] for name, *_rest in POLICY_FIELDS if name in marker}
                policy.update(policy_id=marker.get("policy_id", ""), keeper=marker["keeper"],
                              ledger=marker.get("ledger", "guard"))
                self.policy = clamp_policy({**default_policy(self.scenario), **policy}, self.scenario, self._limit()[0])
                self.keeper = marker["keeper"]
                self.policy_id = marker.get("policy_id", "")
                self.zones = [(z["kind"], float(z["pos"].split(",")[0]), float(z["pos"].split(",")[1]), int(z["r"]))
                              for z in marker.get("zones", [])]
                self._write_marker(self.policy, keeper=self.keeper, unix=last_hello)
        if self.options["carryover"] and self.store_state != "volatile":
            previous = self._store_get("aiwar_outcomes")
            if previous and type(previous.get("session_id")) is str and previous["session_id"] != self.session_id \
                    and isinstance(previous.get("rows"), list):
                self.carry = [{**row, "session": previous["session_id"]} for row in previous["rows"]
                              if isinstance(row, dict)][-16:]
                self._store_del("aiwar_outcomes")
        self.stage = "hello"
        self._log("[GodMode:Runtime] stage=hello armed={} session={} build={} host={}".format(
            int(self.armed), self.session_id, self.build, self.host_label))

    def next_world(self, *, draw: str | None = None, gap_s: int = 60, **overrides) -> "FakeCore":
        """A new world on the same server: same profile store, a new session, the next boot."""
        self._end_world("world_end")
        options = dict(self.options)
        options.update(unix=self.unix + gap_s, props=self.props)
        options.update(overrides)
        return FakeCore(terrain=self.terrain, scenario=self.scenario, draw=draw or self.draw, host=self.creator,
                        build=self.build, seed=self.seed, world=self.world + 1, profile=self.profile, **options)

    # ── small helpers ──

    @property
    def host_label(self) -> str:
        return "relay" if self.relay else self.creator

    @property
    def armed(self) -> bool:
        return self.neg in ("armed_start", "armed")

    def _log(self, line: str) -> None:
        self.log.append((self.now, line))

    def _note(self, entry: dict) -> None:
        entry["t"] = self.now
        self.journal.append(entry)

    def _connected(self) -> int:
        return len(self.players)

    def _deployed(self) -> list[_Player]:
        return [p for p in self.players if p.deployed]

    def _spawn_points(self) -> list[tuple[float, float]]:
        return [(b["x"], b["z"]) for b in self.bases if self.base_spawn.get(b["site_id"])]

    def _start(self) -> tuple[float, float]:
        if self.hq_us:
            base = self._base(self.hq_us)
            return base["x"], base["z"]
        key = DRAWS[self.terrain][self.draw][0]
        base = self._base(_base_id(key))
        return base["x"], base["z"]

    def _watchers(self) -> list[tuple[float, float, bool]]:
        """Deployed players and observer cameras: (x, z, on an enabled spawn point)."""
        result = []
        spawns = None
        for p in self.players:
            if p.deployed:
                result.append((p.x, p.z, False))
            elif p.observer is not None:
                if spawns is None:
                    spawns = self._spawn_points()
                ox, oz = p.observer
                result.append((ox, oz, any(_dist(ox, oz, sx, sz) <= 50.0 for sx, sz in spawns)))
        return result

    def _eff_phase(self) -> str:
        if self.phase == "staging" and self.ep_state == "open":
            return "live"
        return self.phase

    def _row(self, name: str) -> _Row | None:
        if name in self.rows:
            return self.rows[name]
        if name in self.legacy:
            return self.legacy[name]
        for row in self.withdrawn:
            if row.row == name:
                return row
        return None

    def _all_rows(self) -> list[_Row]:
        return list(self.rows.values()) + self.withdrawn + list(self.legacy.values())

    def _set_state(self, row: _Row, state: str, reason: str = "") -> None:
        if state == row.state and reason == row.reason:
            return
        changed = state != row.state
        row.state, row.reason = state, reason
        if state in ("engaged", "cleared", "lost_seen"):
            row.terminal_episode = self.ep_seq
        if state == "blocked" and row.blocked_since < 0:
            row.blocked_since = self.now
        elif state != "blocked":
            row.blocked_since = -1
        if changed:
            row.transitions.append(state)
        if self._bookkeeping():
            p = self.policy
            alive = len(row.alive_members())
            self._log("[GodMode:Keeper] post={} site={} state={} staffed={}/{} alive={} blood_min={} reason={}".format(
                row.row, row.site, state, row.staffed(self.now, p["blood_ok"], p["bleed_s"]), row.planned, alive,
                self._blood_min(row), reason))

    def _hold(self, row: _Row, reason: str, state: str | None = None) -> None:
        before = (row.state, row.reason)
        self._set_state(row, state or row.state, reason)
        if before != (row.state, row.reason) and self._bookkeeping():
            self._log(f"[GodMode:Keeper] hold post={row.row} reason={reason}")

    def _bookkeeping(self) -> bool:
        return self.neg in ("negotiated", "armed_start", "armed")

    @staticmethod
    def _blood_min(row: _Row) -> int:
        alive = row.alive_members()
        return _pct(min(m.blood for m in alive)) if alive else -1

    # ── events ──

    def event(self, kind: str, **args) -> None:
        """Apply one scripted event: ``connect``, ``disconnect``, ``deploy``, ``undeploy``, ``move``,
        ``hurt(row, by_player)``, ``bleed(row, member, seconds)``, ``incap(row, member)``,
        ``member_lost(row, cause, player_bucket)``, ``wipe(row, cause, player_bucket)``, ``dormant(row)``,
        ``kill_switch(on)``, ``stand_down``, ``match_end``, ``tick(n)`` and the world events
        ``natives``, ``foreign``, ``side_op``, ``capture``, ``fps``, ``waves``, ``commands``,
        ``prop``, ``player_down``. Events naming a row that does not exist do nothing."""
        handler = getattr(self, "_ev_" + kind, None)
        if handler is None:
            raise ValueError(f"Unknown FakeCore event {kind!r}")
        handler(**args)

    def tick(self, n: int = 1) -> None:
        for _ in range(int(n)):
            self._tick()

    def _ev_tick(self, n: int = 1) -> None:
        self.tick(n)

    def _ev_connect(self, observer=None) -> None:
        player = _Player(self.next_pid)
        self.next_pid += 1
        if observer == "spawn":
            player.observer = self._start()
        elif observer is not None:
            player.observer = (float(observer[0]), float(observer[1]))
        self.players.append(player)
        self.connected_ever = True
        self.legacy_count += 1
        self.new_connect = True
        self.idle_since = self.now
        self.empty_since = -1
        self._presence_changed()

    def _ev_disconnect(self, player: int | None = None) -> None:
        if not self.players:
            return
        target = self.players[-1] if player is None else next((p for p in self.players if p.pid == player), None)
        if target is None:
            return
        self.players.remove(target)
        if not self.players:
            self.empty_since = self.now
        self._presence_changed()

    def _ev_deploy(self, pos=None, player: int | None = None, vehicle: bool = False) -> None:
        candidates = [p for p in self.players if not p.deployed and (player is None or p.pid == player)]
        if not candidates:
            if player is not None:
                return
            self._ev_connect()
            candidates = [self.players[-1]]
        target = candidates[0]
        sx, sz = self._start()
        target.deployed = True
        target.x, target.z = (float(pos[0]), float(pos[1])) if pos is not None else (sx, sz)
        target.observer = None
        target.vehicle = bool(vehicle)
        self._presence_changed()

    def _ev_undeploy(self, player: int | None = None) -> None:
        deployed = [p for p in self.players if p.deployed and (player is None or p.pid == player)]
        if not deployed:
            return
        deployed[0].deployed = False
        if not self._deployed():
            self.idle_since = self.now
        self._presence_changed()

    def _ev_move(self, pos, player: int | None = None, vehicle: bool = False) -> None:
        deployed = [p for p in self.players if p.deployed and (player is None or p.pid == player)]
        if deployed:
            deployed[0].x, deployed[0].z = float(pos[0]), float(pos[1])
            deployed[0].vehicle = bool(vehicle)
            self._proximity_tick()

    def _ev_observer(self, pos=None, player: int | None = None) -> None:
        """Place (or with ``pos`` None remove) the observer camera of a connected, undeployed player."""
        idle = [p for p in self.players if not p.deployed and (player is None or p.pid == player)]
        if idle:
            idle[0].observer = None if pos is None else (self._start() if pos == "spawn" else (float(pos[0]), float(pos[1])))

    def _member(self, row: _Row, member: int | None, *, last: bool = False) -> _Member | None:
        alive = row.alive_members()
        if not alive:
            return None
        if member is None:
            return alive[-1] if last else alive[0]
        return next((m for m in alive if m.index == member), None)

    def _ev_hurt(self, row: str, by_player: bool = False, member: int | None = None, hp: float | None = None) -> None:
        record = self._row(row)
        if record is None or record.state == "parked":
            return
        target = self._member(record, member)
        if target is None:
            return
        target.health = max(0.0, float(hp) if hp is not None else target.health - (20.0 if by_player else 10.0))
        if by_player and self.neg != "inert":
            target.player_hurt = True
            if record.add_latch("H"):
                self._latched(record, "H")
        if target.health <= 0.0:
            self._lose(record, target, "player" if by_player else "self")
        else:
            self._reevaluate(record)

    def _ev_bleed(self, row: str, member: int | None = None, seconds: int = 0) -> None:
        record = self._row(row)
        if record is None or record.state == "parked":
            return
        target = self._member(record, member)
        if target is not None and target.bleed_since < 0:
            target.bleed_since = self.now - int(seconds)

    def _ev_incap(self, row: str, member: int | None = None) -> None:
        record = self._row(row)
        if record is None or record.state == "parked":
            return
        target = self._member(record, member)
        if target is not None:
            target.blood = min(target.blood, UNCONSCIOUS_BLOOD)
            target.life = "INCAPACITATED"
            self._reevaluate(record)

    def _ev_member_lost(self, row: str, cause: str = "self", player_bucket: str | None = None,
                        member: int | None = None, faction: str = "") -> None:
        record = self._row(row)
        if record is None or record.state == "parked":
            return
        target = self._member(record, member, last=True)
        if target is not None:
            self._lose(record, target, cause, bucket=player_bucket, faction=faction)

    def _ev_wipe(self, row: str, cause: str = "self", player_bucket: str | None = None, faction: str = "") -> None:
        record = self._row(row)
        if record is None or record.state == "parked":
            return
        for target in list(reversed(record.alive_members())):
            if record.state in ("parked",):
                break
            self._lose(record, target, cause, bucket=player_bucket, faction=faction)

    def _ev_dormant(self, row: str, back: int | None = None) -> None:
        record = self._row(row)
        if record is None or not record.group or record.state in ("parked", "seeding") or not record.alive_members():
            return
        record.dormant_alive = len(record.alive_members())
        record.dormant_back = back
        self._set_state(record, "parked", "")
        self._note({"kind": "parked", "row": record.row, "alive": record.dormant_alive, "latch": record.latch})

    def _ev_kill_switch(self, on: bool = True) -> None:
        if on:
            self.profile["godmode_keeper_off.txt"] = {}
        else:
            self.profile.pop("godmode_keeper_off.txt", None)

    def _ev_stand_down(self) -> None:
        """The procedure of an applied ``stand_down`` operation (contract 4.5), without the wire."""
        if self.runtime and self.neg != "inert":
            self._stand_down("explicit")
            self.neg = "negotiated" if self.stage == "full" else "dormant"

    def _ev_match_end(self) -> None:
        self._end_world("match_end")

    def _ev_natives(self, alive: int = 0, near: int = 0) -> None:
        self.natives = max(0, int(alive))
        self.near_hostile_extra = max(0, int(near))

    def _ev_foreign(self, row: str, metres: float = -1) -> None:
        record = self._row(row)
        if record is not None:
            record.foreign_m = int(metres)

    def _ev_side_op(self, site_id: str, active: bool = True) -> None:
        if active:
            self.side_op_active[site_id] = -1
        elif site_id in self.side_op_active:
            self.side_op_active[site_id] = self.now

    def _ev_capture(self, base: str, owner: str) -> None:
        if base in self.base_owner:
            self.base_owner[base] = owner
            self.base_spawn[base] = owner == "us"

    def _ev_fps(self, value: int = 30) -> None:
        self.fps = int(value)

    def _ev_waves(self, soldiers: int = 0) -> None:
        self.waves = max(0, int(soldiers))

    def _ev_commands(self, soldiers: int = 0) -> None:
        self.commands = max(0, int(soldiers))

    def _ev_prop(self, pos, add: bool = True) -> None:
        point = (float(pos[0]), float(pos[1]))
        if add:
            self.props.append(point)
        else:
            self.props = [p for p in self.props if _dist(p[0], p[1], point[0], point[1]) > 0.5]

    def _ev_player_down(self, row: str | None = None) -> None:
        """A player death; ``row`` names the keeper row whose group killed the player, if any."""
        if self.ep_state in ("open", "suspended"):
            if row is not None and row in self.rows:
                self.ep["player_downs"] += 1
            if any(r.group and r.alive_members() for r in self.rows.values()):
                self.ep["downs_near"] += 1

    def _ev_vehicle(self, present: bool = True) -> None:
        self.hq_vehicle = bool(present)

    def _ev_forget(self, what: str = "plans") -> None:
        """An operator removes profile files: ``plans`` (every stored plan) or ``marker``."""
        if what == "marker":
            self._store_del("aiwar_keeper")
            return
        for name in sorted(set(self.profile) | set(self.memory_store)):
            if name.startswith("aiwar_plan_"):
                self._store_del(name)

    # ── the tick ──

    def _tick(self) -> None:
        self.now += 1
        if self.ended:
            return
        self._physiology()
        if not self.runtime:
            self._game_tick()
            self._legacy_tick()
            return
        if self.now % KILL_RECHECK_S == 0:
            self._check_kill_file()
        if self.neg == "inert":
            self._game_tick()
            self._legacy_tick()
            return
        self._game_tick()
        self._presence_changed(tick=True)
        self._legacy_tick()
        if self.armed:
            self._keeper_tick()
        elif self.rows or self.withdrawn:
            self._sample_rows(act=False)
        self._tombstone_tick()
        self._deferred_tick()
        if self.options["carryover"] and self.armed and not self._deployed() and self.ring and \
                self.now >= self.next_outcomes_save:
            self._save_outcomes()
            self.next_outcomes_save = self.now + 600

    def _physiology(self) -> None:
        """The world: bleeding drains blood (health stays flat); unconscious at 33, dead at 0."""
        for row in self._all_rows():
            if row.state == "parked":
                continue
            for member in row.members:
                if member.alive and member.bleed_since >= 0:
                    member.blood -= BLEED_PER_S
                    if member.blood <= UNCONSCIOUS_BLOOD and member.life == "ALIVE":
                        member.life = "INCAPACITATED"
                        self._reevaluate(row)
                    if member.blood <= 0.0:
                        member.blood = 0.0
                        self._lose(row, member, "player" if member.player_hurt else "self")

    def _game_tick(self) -> None:
        if not self.game and self.now >= 1:
            self.game = True
            self.game_at = self.now
            restored = self.options["restored"]
            self.restored = bool(restored) and self.runtime
        if not self.game or self.facts_ready or self.draw_unknown:
            return
        ready_s = self.options["facts_ready_s"]
        if ready_s is not None and self.now >= ready_s:
            self.facts_ready = True
            self.facts_at = self.now
            us_key, ussr_key = DRAWS[self.terrain][self.draw]
            self.hq_us, self.hq_ussr = _base_id(us_key), _base_id(ussr_key)
            for base in self.bases:
                owner = "us" if base["site_id"] == self.hq_us else "ussr" if base["site_id"] == self.hq_ussr else "fia"
                self.base_owner[base["site_id"]] = owner
                self.base_spawn[base["site_id"]] = owner == "us"
            if self.armed and self.grace_until < 0:
                self.grace_until = self.now + self.policy["grace_s"]
        elif self.now - self.game_at >= FACTS_TIMEOUT_S and self.runtime:
            self.draw_unknown = True
            self._log("[GodMode:Runtime] facts_timeout draw_unknown=1")

    def _check_kill_file(self) -> None:
        present = self._kill_file()
        if present and self.neg != "inert":
            if self.armed or self.rows:
                self._stand_down("killswitch")   # keeper rows become observed withdrawn records
            else:
                self._log("[GodMode:Runtime] standdown reason=killswitch deleted=0")
                self._store_del("aiwar_keeper")
            self.neg = "inert"
            self.stage = "none"
            self.sites_open = self.sites_inflight = False
        elif not present and self.neg == "inert":
            self.neg = "dormant"
            self.stage = "hello"
            self.history_incomplete = True
            self.phase = "starting"
            self.phase_since = self.now
            self.phase_history.append((self.now, "starting"))
            self._log("[GodMode:Runtime] stage=hello armed=0 session={} build={} host={}".format(
                self.session_id, self.build, self.host_label))

    # ── presence and phase (contract 6.1) ──

    def _presence_changed(self, tick: bool = False) -> None:
        if not self.runtime or self.neg == "inert":
            return
        for _ in range(4):
            if not self._phase_step():
                break
        self.new_connect = False
        if tick:
            self._episode_tick()
        self._proximity_tick()

    def _phase_step(self) -> bool:
        p = self.phase
        if p == "ended":
            return False
        connected = self._connected()
        deployed = len(self._deployed())
        new = p
        if self.ended:
            new = "ended"
        elif p == "starting":
            if self.game and self.facts_ready:
                if connected > 0:
                    new = "staging"
                elif not self.connected_ever and not self.history_incomplete:
                    new = "empty"
                else:
                    new = "cooldown"
                    if self.empty_since < 0:
                        self.empty_since = self.now
        elif connected == 0:
            if p in ("staging", "unattended", "live"):
                new = "cooldown"
            elif p == "cooldown" and self.now - self.empty_since >= self.policy["empty_s"]:
                new = "empty"
        else:
            if p in ("empty", "cooldown"):
                new = "staging"
            elif p == "staging":
                if deployed > 0:
                    new = "live"
                elif not self.relay and self.idle_since >= 0 and self.now - self.idle_since >= self.policy["unattended_s"]:
                    new = "unattended"
            elif p == "unattended":
                if deployed > 0:
                    new = "live"
                elif self.new_connect:
                    new = "staging"
            elif p == "live":
                if deployed == 0:
                    new = "staging"
        if new == p:
            if deployed > 0 and self.plan and self.ep_state in ("idle", "suspended") and p in ("live", "staging"):
                self._episode_open()
            return False
        self._enter_phase(p, new)
        return True

    def _enter_phase(self, old: str, new: str) -> None:
        self.phase = new
        self.phase_since = self.now
        self.phase_history.append((self.now, new))
        if new == "live" or (len(self._deployed()) > 0 and new == "staging"):
            if self.plan and self.ep_state in ("idle", "suspended"):
                self._episode_open()
        if new in ("empty", "unattended"):
            if self.ep_state == "open":
                self.ep_state = "suspended"
            if self.quiet_since < 0:
                self.quiet_since = self.now
        else:
            self.quiet_since = -1
        if new == "empty":
            self.upgrade_wait = False
            self._prune_tombstones()
        if new == "staging" and old in ("empty", "cooldown", "unattended"):
            self.transition_id += 1
            self._topup_pass()
        if new == "live":
            self.topup_queue = []
        if self._bookkeeping():
            self._log("[GodMode:Keeper] phase={} connected={} deployed={} episode={}".format(
                new, self._connected(), len(self._deployed()), self.ep_state))

    def _proximity_tick(self) -> None:
        """Per-row witness time, contact latch C and the sustained contact on foot."""
        if self.neg == "inert":
            return
        watchers = self._watchers()
        if not watchers:
            for row in self._all_rows():
                row.foot_since = -1
            return
        p = self.policy
        deployed = self._deployed()
        for row in self._all_rows():
            if not row.group or not row.alive_members() or row.state == "parked":
                continue
            if any(_dist(x, z, row.x, row.z) <= p["witness_m"] for x, z, _spawn in watchers):
                row.last_near_s = self.now
            near = [pl for pl in deployed if _dist(pl.x, pl.z, row.x, row.z) <= p["contact_m"]]
            if near:
                if row.add_latch("C"):
                    self._latched(row, "C")
                on_foot = [pl for pl in near if not pl.vehicle]
                if on_foot:
                    if row.foot_since < 0:
                        row.foot_since = self.now
                    elif (self.now - row.foot_since >= CONTACT_SUSTAIN_S and row.contact_s < 0
                          and self.ep["first_deploy_s"] >= 0):
                        row.contact_s = max(0, self.now - self.ep["first_deploy_s"])
                else:
                    row.foot_since = -1
            else:
                row.foot_since = -1

    # ── episode (contract 6.4) ──

    def _reset_window(self) -> None:
        self.ep = {"first_deploy_s": -1, "left_start_s": -1, "band_muster": -1, "band_peak": 0, "peak_deployed": 0,
                   "window_s": 0, "deployed_s": 0, "populated_s": 0, "fps_min": -1, "player_downs": 0,
                   "downs_near": 0, "foreign_near": 0}

    def _episode_open(self) -> None:
        if self.ep_state == "idle":
            self.ep_state = "open"
            self.ep["first_deploy_s"] = self.now
            deployed = len(self._deployed())
            self.ep["peak_deployed"] = deployed
            self.ep["band_peak"] = max(0, band_of(deployed))
            if self.policy["muster_s"] == 0:
                self.ep["band_muster"] = band_of(deployed)
            self.ep["fps_min"] = self.fps
            self.topup_queue = []
        elif self.ep_state == "suspended":
            self.ep_state = "open"
        self.quiet_since = -1

    def _episode_tick(self) -> None:
        if self.ep_state in ("open", "suspended") and self.ep["first_deploy_s"] >= 0:
            elapsed = self.now - self.ep["first_deploy_s"]
            deployed = self._deployed()
            if elapsed <= WINDOW_MAX_S:
                self.ep["window_s"] = elapsed
                if deployed:
                    self.ep["deployed_s"] += 1
                self.ep["peak_deployed"] = max(self.ep["peak_deployed"], len(deployed))
                self.ep["band_peak"] = max(self.ep["band_peak"], band_of(len(deployed)))
                self.ep["fps_min"] = self.fps if self.ep["fps_min"] < 0 else min(self.ep["fps_min"], self.fps)
            if self._connected() > 0:
                self.ep["populated_s"] += 1
            if self.ep["left_start_s"] < 0 and deployed:
                spawns = self._spawn_points()
                if any(all(_dist(pl.x, pl.z, sx, sz) > self.policy["start_m"] for sx, sz in spawns) for pl in deployed):
                    self.ep["left_start_s"] = elapsed
            muster = self.policy["muster_s"]
            if muster > 0 and not self.muster_done and elapsed >= muster:
                self.muster_done = True
                self.ep["band_muster"] = band_of(self.ep["peak_deployed"])
                level = min(self.ep["band_muster"], self.policy["max_tier"])
                self.muster_queue = [r.row for r in self._step_candidates(level)]
            if self.ep_state == "suspended" and self.quiet_since >= 0 and self.policy["redress_s"] > 0 and \
                    self.now - self.quiet_since >= self.policy["redress_s"]:
                self._close_episode("redress")

    def _close_episode(self, reason: str) -> None:
        # Every close except `withdrawn` (a plan replaced before anyone deployed) counts as a
        # later closed episode for the tombstones of earlier episodes (contract 3.5).
        ages = reason != "withdrawn"
        for row in list(self.rows.values()):
            self._final_outcome(row, reason)
        self.closed_log.append((self.ep_seq, ages))
        self._log("[GodMode:Runtime] episode closed seq={} reason={}".format(self.ep_seq, reason))
        self.ep_seq += 1
        self.ep_state = "idle"
        self.ep_closed = reason
        self.ep_fresh = False
        self.quiet_since = -1 if self.phase not in ("empty", "unattended") else self.now
        self.muster_done = False
        self.muster_queue = []
        self._reset_window()
        for row in self.rows.values():
            row.hold_players = False
            row.seeded_episode = row.group
        for name in [n for n, value in self.deferred.items()]:
            if name.startswith("tombstone"):
                self.policy[name] = self.deferred.pop(name)
        self.tier_live = max((r.tier for r in self.rows.values() if r.group), default=-1)

    def _final_outcome(self, row: _Row, reason: str) -> None:
        if row.reported_episode == self.ep_seq:
            return
        if reason in ("stand_down", "withdrawn"):
            result = "withdrawn"
        elif row.state in ("removed",):
            result = "removed"
        elif row.state == "retired":
            result = "retired"
        elif row.group and row.alive_members():
            result = "held"
        elif row.state in ("planned", "blocked", "rejected", "validating") and not row.seeded_episode:
            result = "never_seeded"
        else:
            return
        self._outcome(row, result)

    # ── tombstones (contract 3.5) ──

    def _closes_since(self, stone: _Tombstone) -> int:
        return sum(1 for seq, ages in self.closed_log if seq > stone.episode and ages)

    def _radius(self, stone: _Tombstone) -> int:
        m = self.policy["tombstone_m"]
        return m if self._closes_since(stone) == 0 else max(150, m // 2)

    def _tombstone(self, row: _Row) -> None:
        if any(t.row == row.row and t.site_id == row.site and t.episode == self.ep_seq for t in self.tombstones):
            return
        stone = _Tombstone(row.site, row.x, row.z, self.ep_seq, row.row)
        self.tombstones.append(stone)
        self._log("[GodMode:Keeper] tombstone site={} r={} episode={} lifted=0".format(stone.site_id,
                                                                                     self._radius(stone), stone.episode))
        self._note({"kind": "tombstone", "row": row.row, "x": row.x, "z": row.z, "r": self._radius(stone)})
        if len(self.tombstones) > TOMBSTONES_MAX:
            self._prune_tombstones()

    def _prune_tombstones(self) -> None:
        if self.phase != "empty":
            return
        while len(self.tombstones) > TOMBSTONES_MAX:
            closed = [t for t in self.tombstones if t.episode < self.ep_seq]
            if not closed:
                return
            self._lift(closed[0])

    def _lift(self, stone: _Tombstone) -> None:
        self.tombstones.remove(stone)
        self._log("[GodMode:Keeper] tombstone site={} r={} episode={} lifted=1".format(stone.site_id,
                                                                                     self._radius(stone), stone.episode))

    def _tombstone_tick(self) -> None:
        if not self.tombstones:
            return
        quiet = self.phase in ("empty", "unattended")
        for stone in list(self.tombstones):
            if stone.episode >= self.ep_seq:
                continue
            if quiet:
                stone.empty_since_close += 1
            limit_s = self.policy["tombstone_s"]
            if (limit_s > 0 and stone.empty_since_close >= limit_s) or \
                    self._closes_since(stone) >= self.policy["tombstone_episodes"]:
                self._lift(stone)

    def _tombstoned(self, x: float, z: float) -> bool:
        for stone in self.tombstones:
            if _dist(x, z, stone.x, stone.z) < self._radius(stone):
                return True
        if self.takeover == "observed":
            for row in self.legacy.values():
                if (row.latch or len(row.alive_members()) < row.planned) and _dist(x, z, row.x, row.z) < LEGACY_KEEPOUT_M:
                    return True
        return False

    # ── the legacy path and its gate (contract 1.4) ──

    def allow_legacy_seed(self) -> bool:
        """``AllowLegacySeed()``: not armed (or the draw never became known, or a connect came while
        the stored-plan branch was suspended), nothing seeded by either path in this world, nobody
        deployed. A world without a runtime allows it."""
        if not self.runtime:
            return True
        released = not self.armed or self.draw_unknown or self.legacy_released
        return released and not self.world_seeded and not self._deployed()

    def _legacy_tick(self) -> None:
        if self.legacy_attempted or not self.authored or not self.game:
            return
        allow = self.allow_legacy_seed()
        if self.runtime and self.neg != "inert":
            gate = (int(allow), int(self.world_seeded), int(self.armed), len(self._deployed()))
            if getattr(self, "_gate_logged", None) != gate:
                self._gate_logged = gate
                self._log("[GodMode:Runtime] legacy_gate allow={} seeded={} armed={} deployed={}".format(*gate))
        if not allow:
            return
        before = self.world_seeded
        self.legacy_attempted = True
        for index, (post_id, group, x, z) in enumerate(self.authored, 1):
            force = AUTHORED_FORCE[group]
            row = _Row(f"a{index}", 0, "tripwire", "guard_post", force, "defend", ["post_" + post_id], (), "legacy",
                       self.heads[force])
            row.x, row.y, row.z = x, _height(self.terrain, x, z), z
            row.squad = f"squad_{index}"
            row.members = [_Member(i) for i in range(row.planned)]
            row.group = True
            row.seed_s = self.now
            row.state = "legacy"
            row.transitions = ["legacy"]
            self.legacy[row.row] = row
            self._log(f"[GodMode:Opening] seeded post={post_id} squad={row.squad}")
            self._note({"kind": "spawn", "how": "legacy", "row": row.row, "x": x, "z": z,
                        "world_seeded_before": before, **self._context(row)})
        self.world_seeded = True
        if self.armed and self.takeover == "none" and not self.draw_unknown:
            # Seeded while armed (the gate was released by a connect while suspended): decide once.
            # In a draw_unknown world the keeper does nothing, so the squads stay plain 1.0.14 posts.
            self.takeover = "pending"

    # ── keeper tick ──

    def _keeper_tick(self) -> None:
        if self.phase == "starting" or self.ended:
            return
        if self.restored or self.draw_unknown:
            hold = "restored_world" if self.restored else "draw_unknown"
            for row in self.rows.values():
                if row.reason != hold and row.state in ("planned", "blocked"):
                    self._hold(row, hold)
            self._sample_rows(act=False)
            return
        active = self.keeper in ("maintain", "full")
        if self.takeover == "pending" and active:
            self._takeover_step()
        if active and not self.start_done and self.takeover != "pending":
            self._start_sequence()
        self._sample_rows(act=active)
        if self.legacy_wait_empty and self.phase == "empty":
            self.legacy_wait_empty = False
        if active and not self.upgrade_wait and self.takeover != "pending" and not self.legacy_wait_empty:
            self._row_tick()

    def _start_sequence(self) -> None:
        """Armed start (and first arming): wait for the draw, a grace window cut short by a wire
        plan or the first connect, then wire, stored (only while no successful reply arrived in
        this world), authored, or nothing (contract 1.5, 4.4 of the design)."""
        if not self.facts_ready:
            return
        if self.plan is not None:
            self.start_done = True
            return
        if self.grace_until < 0:
            self.grace_until = self.now + self.policy["grace_s"]
        if self.now < self.grace_until and self._connected() == 0:
            return
        if self.helloless_pending:
            # Suspended by a successful reply without the hello: a hello (then the wire plan) or
            # the hello-less stand-down decides. A connect while waiting ends the grace and hands
            # the decision to the legacy gate, exactly as on 1.0.14 (contract 1.5).
            if self._connected() > 0 and not self.legacy_attempted:
                self.start_done = True
                self.legacy_released = True
                self._log("[GodMode:Runtime] start suspended by a hello-less reply; legacy gate decides")
            return
        if not self.success_seen:
            stored = self._stored_plan()
            if stored is not None:
                self.start_done = True
                self._apply_plan(stored[0], stored[1], "stored")
                return
        if self.authored and (not self.legacy_attempted or self.takeover == "done"):
            self.start_done = True
            self._apply_plan({"plan_id": "", "us_hq": self.hq_us, "objective_site": "", "theme": "authored",
                              "episode_kind": "opening", "census_digest": self.digest}, self._authored_rows(), "authored")
            return
        self.start_done = True
        self._log("[GodMode:Keeper] plan id=none rev={} source=none rows=0 tier=0".format(self.revision))

    def _authored_rows(self) -> list[_Row]:
        rows = []
        for index, (post_id, group, x, z) in enumerate(self.authored, 1):
            force = AUTHORED_FORCE[group]
            row = _Row(f"p{index}", 0, "tripwire", "guard_post", force, "defend", ["post_" + post_id], (), "authored",
                       self.heads[force])
            row.alt_pos = [(x, _height(self.terrain, x, z), z, 0, -1, "defend")]
            row.x, row.y, row.z = x, _height(self.terrain, x, z), z
            rows.append(row)
        return rows

    # ── member samples, settle heals and treatment (design 4.3) ──

    def _quiet_for_care(self) -> bool:
        if self.relay:
            return self._connected() == 0
        return self._eff_phase() in ("empty", "cooldown", "unattended", "staging")

    def _sample_rows(self, act: bool) -> None:
        for row in list(self.rows.values()) + self.withdrawn:
            if not row.group or row.state == "parked":
                continue
            if row.state == "seeding" and self.now >= row.populated_at:
                self._set_state(row, "engaged" if row.latch else "ready" if row.vehicle else "settling")
            if row.state == "settling" and self.now >= row.settle_until:
                self._reevaluate(row)
            if self.now >= row.next_sample:
                row.next_sample = self.now + SAMPLE_S
                self._sample(row, act and row.state != "withdrawn")
            if row.next_timeline >= 0 and self.now >= row.next_timeline and row.seed_s >= 0:
                self._timeline_point(row)
                row.timeline_step += 1
                steps = (5, 30, 60, 120)
                row.next_timeline = row.seed_s + steps[row.timeline_step] if row.timeline_step < 4 else self.now + 60

    def _sample(self, row: _Row, act: bool) -> None:
        p = self.policy
        alive = row.alive_members()
        if not alive or row.state == "seeding":
            return
        if row.hp_30s < 0 and row.seed_s >= 0 and self.now >= row.seed_s + 30:
            row.hp_30s = _pct(min(m.health for m in alive))
        row.blood_min_seed = min(row.blood_min_seed, min(m.blood for m in alive))
        staffed = row.staffed(self.now, p["blood_ok"], p["bleed_s"])
        if row.state == "ready" and staffed < row.planned and not row.latch:
            self._set_state(row, "degraded")
        if act and self._has("heal"):
            in_settle = self.now < row.settle_until
            for member in alive:
                if in_settle and p["settle_heal"] and self._may_settle_heal(row) and \
                        (member.health < 100.0 or member.blood < p["blood_ok"] or member.bleed_since >= 0):
                    self._heal(row, member, "settle")
                elif not member.fit(self.now, p["blood_ok"], p["bleed_s"]) and p["treat"] and \
                        self._may_treat(row, member):
                    self._heal(row, member, "treat")
        self._reevaluate(row)

    def _may_settle_heal(self, row: _Row) -> bool:
        if row.latch or not self._quiet_for_care() or self._eff_phase() == "cooldown":
            return False
        return not any(_dist(x, z, row.x, row.z) <= self.policy["witness_m"] for x, z, _s in self._watchers())

    def _may_treat(self, row: _Row, member: _Member) -> bool:
        p = self.policy
        if row.latch or member.player_hurt or not self._quiet_for_care():
            return False
        if self.now - row.last_near_s <= p["witness_s"]:
            return False
        recent = [t for t in row.treat_times if t > self.now - TREAT_WINDOW_S]
        row.treat_times = recent
        if len(recent) >= p["treat_cap"]:
            if row.reason != "treat_cap":
                self._hold(row, "treat_cap")
            return False
        return True

    def _heal(self, row: _Row, member: _Member, kind: str) -> None:
        hp, blood, bleed = _pct(member.health), _pct(member.blood), member.bleed_for(self.now)
        context = self._context(row)
        member.heal()
        if kind == "settle":
            row.heals += 1
            row.attr["spawn_injury"] = row.attr.get("spawn_injury", 0) + 1
        else:
            row.treated += 1
            row.attr["bleed_out"] = row.attr.get("bleed_out", 0) + 1
            if kind == "treat":
                row.treat_times.append(self.now)
        self._log("[GodMode:Keeper] heal post={} member={} kind={} hp={} blood={} bleed_s={}".format(
            row.row, member.index, kind, hp, blood, bleed))
        self._note({"kind": "treat", "how": kind, "row": row.row, "member_player_hurt": member.player_hurt,
                    **context})
        self._timeline_point(row)
        if kind == "treat" and len(row.treat_times) == self.policy["treat_cap"]:
            self._hold(row, "treat_cap")
            self._attrition_event(row, "treat_cap")

    def _timeline_point(self, row: _Row) -> None:
        if row.seed_s < 0:
            return
        p = self.policy
        alive = row.alive_members()
        point = {"row": row.row, "t_s": max(0, self.now - row.seed_s), "alive": len(alive),
                 "staffed": row.staffed(self.now, p["blood_ok"], p["bleed_s"]),
                 "hp_min": _pct(min(m.health for m in alive)) if alive else -1,
                 "blood_min": _pct(min(m.blood for m in alive)) if alive else -1}
        row.timeline.append(point)
        del row.timeline[:-TIMELINE_PER_ROW]

    def _reevaluate(self, row: _Row) -> None:
        """Post state from the facts (contract 6.2): engaged, ready or degraded."""
        if row.state in ("legacy", "withdrawn", "parked", "seeding") or not row.group:
            return
        alive = row.alive_members()
        if not alive:
            return
        if row.latch or row.engaged_pin:
            if row.state != "engaged":
                self._set_state(row, "engaged")
            return
        if row.state in ("engaged", "cleared", "lost_seen", "removed"):
            return
        if row.state == "settling" and self.now < row.settle_until:
            return
        p = self.policy
        staffed = row.staffed(self.now, p["blood_ok"], p["bleed_s"])
        if row.vehicle or staffed == row.planned:
            row.low_since = -1
            if row.state != "ready":
                self._set_state(row, "ready")
            return
        if staffed * 2 <= row.planned:
            if row.low_since < 0:
                row.low_since = self.now
        else:
            row.low_since = -1
        if row.state != "degraded":
            self._set_state(row, "degraded")

    # ── losses and classification (design 4.6) ──

    def _bucket(self, row: _Row) -> str:
        deployed = self._deployed()
        if not deployed:
            return "none"
        near = min(_dist(pl.x, pl.z, row.x, row.z) for pl in deployed)
        return "lt150" if near < 150 else "lt400" if near < 400 else "lt800" if near < 800 else "gt800"

    def _lose(self, row: _Row, member: _Member, cause: str, bucket: str | None = None, faction: str = "") -> None:
        if not member.alive:
            return
        if self.neg == "inert":
            # The runtime is inert (kill switch): it records nothing. The member is simply gone,
            # and a group that empties is no longer standing (a withdrawn record that is not
            # intact is removed, never adopted, when the keeper is re-armed).
            member.life = "DEAD"
            member.bleed_since = -1
            if not row.alive_members():
                row.group = False
            return
        p = self.policy
        hp_before, blood_before = _pct(member.health), _pct(member.blood)
        bleed_for, incap_before, hurt = member.bleed_for(self.now), member.life == "INCAPACITATED", member.player_hurt
        context = self._context(row)
        member.life = "DEAD"
        member.bleed_since = -1
        if cause not in LOSS_CAUSE_ORDER:
            cause = "unknown"
        if hurt:
            cause = "player"
        measured = self._bucket(row)
        bucket = bucket if bucket in BUCKETS else measured
        watchers = self._watchers()
        observer = any(_dist(x, z, row.x, row.z) <= p["witness_m"] for x, z, _s in watchers
                       if not any(pl.deployed and pl.x == x and pl.z == z for pl in self.players))
        witnessed = (bucket in ("lt150", "lt400", "lt800") or measured in ("lt150", "lt400", "lt800") or observer
                     or self.now - row.last_near_s <= p["witness_s"])
        latch_before = row.latch
        if cause == "player" and row.add_latch("K"):
            self._latched(row, "K")
        if witnessed and row.add_latch("W"):
            self._latched(row, "W")
        unseen = cause != "player" and not witnessed and not latch_before and not hurt
        in_settle = self.now < row.settle_until
        if unseen and cause != "editor":
            row.unseen_losses += 1
        if cause == "player":
            row.kills_player += 1
        else:
            row.losses_other += 1
        for name, hit in (("self", cause == "self"), ("combat_ai", cause == "ai"), ("deleted", cause == "deleted"),
                          ("evicted", cause == "evicted"),
                          ("bleed_out", (bleed_for > p["bleed_s"] or incap_before) and not in_settle),
                          ("steady", unseen and not in_settle)):
            if hit:
                row.attr[name] = row.attr.get(name, 0) + 1
        row.last_cause = cause
        row.losses_group.append((cause, self.phase))
        self.loss_seq += 1
        totals = self._ledger_counts()
        record = {"seq": self.loss_seq, "row": row.row, "site_id": row.site,
                  "t_s": max(0, self.now - row.seed_s) if row.seed_s >= 0 else 0, "cause": cause,
                  "faction": faction if cause == "ai" and faction in ("us", "ussr", "fia") else "",
                  "player": bucket, "observer": observer, "phase": self.phase, "dormant": False,
                  "evictions": self.evictions, "active": totals["active"], "limit": self._limit()[0],
                  "foreign_m": _clamp(row.foreign_m, -1, 999) if row.foreign_m >= 0 else -1, "drift_m": 3,
                  "hp_before": hp_before, "blood_before": blood_before, "bleed_s": bleed_for,
                  "incap_before": incap_before, "player_hurt": hurt}
        row.loss_ring.append(record)
        del row.loss_ring[:-LOSSES_PER_ROW]
        row.blocked_since = row.blocked_since
        self._timeline_point(row)
        if self._bookkeeping():
            self._log("[GodMode:Keeper] loss post={} cause={} phase={} dormant=0 evictions={} active={}".format(
                row.row, cause, self.phase, self.evictions, totals["active"]))
            self._log("[GodMode:Keeper] loss_more post={} limit={} player={} latch={} blood={} bleed_s={} hurt={}".format(
                row.row, self._limit()[0], bucket, row.latch, blood_before, bleed_for, int(hurt)))
        self._note({"kind": "loss", "row": row.row, "cause": cause, "member_player_hurt": hurt, **context})
        if cause == "editor":
            row.removed_editor = True
        if not row.alive_members():
            self._group_empty(row)
        else:
            self._reevaluate(row)

    def _latched(self, row: _Row, letter: str) -> None:
        row.terminal_episode = self.ep_seq
        if row in self.withdrawn and letter in "KHW":
            self._tombstone(row)
        if row.row in self.rows and self.rows[row.row] is row:
            if letter in "KHW":
                self._tombstone(row)
            if row.group and row.alive_members():
                self._reevaluate(row)

    def _group_empty(self, row: _Row) -> None:
        row.group = False
        if row.state == "legacy" or row.row not in self.rows or self.rows[row.row] is not row:
            return   # keep only the observed record; no restore or second outcome
        causes = row.losses_group
        if causes and all(cause == "evicted" for cause, _phase in causes):
            row.group = True
            row.dormant_alive = len(causes)
            for member in row.members:
                if member.life == "DEAD":
                    member.life = "ALIVE"
            self._set_state(row, "parked")
            return
        if row.contact_s >= 0 and row.clear_s < 0 and self.ep["first_deploy_s"] >= 0:
            row.clear_s = max(0, self.now - self.ep["first_deploy_s"] - row.contact_s)
        if any(cause == "editor" for cause, _phase in causes):
            self._set_state(row, "removed")
            self._outcome(row, "removed")
        elif "K" in row.latch or "H" in row.latch:
            self._tombstone(row)
            self._set_state(row, "cleared")
            self._outcome(row, "cleared")
        elif any(cause == "unknown" and phase != "empty" for cause, phase in causes):
            self._tombstone(row)
            self._set_state(row, "cleared")
            self._outcome(row, "cleared")
        elif "W" in row.latch or "C" in row.latch:
            if "W" in row.latch:
                self._tombstone(row)
            self._set_state(row, "lost_seen")
            self._outcome(row, "lost_seen")
        else:
            in_window = [t for t in row.restore_times if t > self.now - self.policy["restore_window_s"]]
            row.next_restore_s = self.now + BACKOFF_S[min(len(in_window), 2)]
            if any(phase in ("staging", "live") for _cause, phase in causes):
                row.hold_players = True
                self._set_state(row, "lost", "players_present")
                self._outcome(row, "lost_unseen")
            else:
                self._set_state(row, "lost")
                self._outcome(row, "lost_unseen")
                self._attrition_event(row, "lost_unseen")
        self._note({"kind": "empty", "row": row.row, "state": row.state, "latch": row.latch})

    def _attrition_event(self, row: _Row, what: str) -> None:
        """An unattended attrition event: two at one site inside restore_window_s make a site hazard."""
        site = row.site
        window = self.policy["restore_window_s"]
        events = [t for t in self.hazard_events.get(site, []) if t > self.now - window]
        events.append(self.now)
        self.hazard_events[site] = events
        if len(events) >= SITE_HAZARD_EVENTS and not row.hazard_pending:
            nxt = self._next_alternate(row)
            row.hazard_pending = True
            self._log("[GodMode:Keeper] hazard site={} events={} next={}".format(site, len(events), nxt or "none"))
            self._note({"kind": "hazard", "row": row.row, "site": site, "events": len(events), "what": what})

    def _next_alternate(self, row: _Row) -> str:
        for index in range(row.alt + 1, len(row.sites)):
            if index < len(row.alt_pos) and row.alt_pos[index] is not None:
                return row.sites[index]
        return ""

    # ── one group per tick (contract 6.2, 6.3; design 3.6, 4.7) ──

    def _row_tick(self) -> None:
        phase = self.phase
        if self.withdrawn:
            if phase == "empty" and self.plan is not None:
                self._readopt()
            if self.withdrawn:
                return   # nothing is seeded while withdrawn groups still stand
        eff = self._eff_phase()
        if eff == "live":
            self._muster_tick()
            return
        quiet = phase == "empty" or (phase == "unattended" and not self.relay)
        if quiet:
            for row in list(self.rows.values()):
                if row.hazard_pending:
                    self._hazard_move(row)
        for row in self.rows.values():
            self._restore_status(row)
        if self.topup_queue and phase == "staging" and not self._deployed():
            name = self.topup_queue.pop(0)
            row = self.rows.get(name)
            if row is not None and self._attempt(row, "topup"):
                return
        order = sorted(self.rows.values(), key=lambda r: (r.tier, r.row))
        for row in order:
            if row.state in ("planned", "blocked") and self._seed_allowed(row):
                if row.state == "blocked" and self.now < row.retry_at:
                    continue
                if self._attempt(row, "seed"):
                    return
        if not quiet:
            if phase == "staging" and not self.relay and self.ep_state == "idle" and self._has("scale"):
                self._stepup_tick()
            return
        for row in order:
            if row.state == "parked" and self._rematerialise(row):
                return
        for row in order:
            if row.state in ("lost", "restoring") and not row.latch and not row.hazard_pending:
                if row.hold_players and self.ep_state == "idle":
                    row.hold_players = False     # no episode in progress: the players' session is over
                if row.hold_players:
                    if row.reason != "players_present":
                        self._hold(row, "players_present")
                    continue
                if self.now < row.next_restore_s:
                    if row.state != "restoring" or row.reason != "backoff":
                        self._set_state(row, "restoring", "backoff")
                    continue
                if self._attempt(row, "restore"):
                    return
        for row in order:
            if row.state == "degraded" and not row.hazard_pending and self._rebuild_due(row):
                if self._dynamic_reason(row, "rebuild"):
                    continue
                self._attrition_event(row, "rebuild")
                if row.hazard_pending:
                    self._hazard_move(row, degraded=True)   # the second attrition event: move, do not rebuild here
                    return
                if self._attempt(row, "rebuild"):
                    return

    def _seed_allowed(self, row: _Row) -> bool:
        if row.seeded_episode and row.state != "planned" and row.state != "blocked":
            return False
        phase = self.phase
        if self.relay:
            return phase == "empty" and row.tier <= self.policy["max_tier"]
        if phase in ("empty", "unattended"):
            return row.tier == 0 or row.tier <= self.tier_live
        if phase == "staging" and self.ep_state != "open":
            return row.tier == 0
        return False

    def _restore_status(self, row: _Row) -> None:
        if row.state not in ("lost", "restoring", "retired") or (row.state == "retired" and row.reason == "site_hazard"):
            return
        if row.suppressed:
            return
        window = self.policy["restore_window_s"]
        row.restore_times = [t for t in row.restore_times if t > self.now - window]
        if len(row.restore_times) >= self.policy["restore_budget"]:
            if row.state != "retired":
                self._hold(row, "budget_exhausted", "retired")
        elif row.state == "retired":
            self._set_state(row, "restoring", "backoff")

    def _rebuild_due(self, row: _Row) -> bool:
        p = self.policy
        if row.latch or row.low_since < 0 or self.now - row.low_since < DEGRADED_REBUILD_S:
            return False
        if len([t for t in row.restore_times if t > self.now - p["restore_window_s"]]) >= p["restore_budget"]:
            return False
        treatable = [m for m in row.alive_members() if not m.fit(self.now, p["blood_ok"], p["bleed_s"])
                     and self._has("heal") and p["treat"] and not m.player_hurt
                     and len([t for t in row.treat_times if t > self.now - TREAT_WINDOW_S]) < p["treat_cap"]]
        return not treatable

    def _stepup_tick(self) -> None:
        level = min(band_of(self._connected()), self.policy["max_tier"])
        if level < 1:
            return
        for row in self._step_candidates(level):
            if row.state == "blocked" and self.now < row.retry_at:
                continue
            if self._attempt(row, "stepup"):
                return

    def _step_candidates(self, level: int) -> list[_Row]:
        spawns = self._spawn_points() or [self._start()]
        rows = [r for r in self.rows.values() if r.state in ("planned", "blocked") and 1 <= r.tier <= level
                and not r.seeded_episode]
        rows.sort(key=lambda r: (-min(_dist(r.x, r.z, sx, sz) for sx, sz in spawns), r.row))
        return rows

    def _muster_tick(self) -> None:
        if not self.muster_queue:
            return
        name = self.muster_queue.pop(0)
        row = self.rows.get(name)
        if row is not None and row.state in ("planned", "blocked"):
            self._attempt(row, "muster")

    def _rematerialise(self, row: _Row) -> bool:
        """``SpawnMembers()`` on a parked row (contract 6.2), only after the same dynamic checks as
        any keeper spawn: nothing is brought back inside a tombstone, near a deployed player or an
        observer, or past the ledger. A latched row whose own tombstone covers it becomes
        ``engaged`` without SpawnMembers (its dormant members stay dormant, never restored); an
        unlatched row that fails a check stays ``parked`` with the hold reason."""
        reason = self._dynamic_reason(row, "rematerialise")
        if reason:
            if row.latch and reason == "tombstoned":
                row.engaged_pin = True
                row.dormant_alive, row.dormant_back = -1, None
                self._set_state(row, "engaged")
                return False
            if row.reason != reason:
                self._hold(row, reason)
            return False
        context = self._context(row)
        dormant_count = row.dormant_alive
        back = row.dormant_back if row.dormant_back is not None else dormant_count
        alive = row.alive_members()
        if row.latch or back > row.dormant_alive:
            row.members = alive[:row.dormant_alive]
            row.engaged_pin = True
            self._set_state(row, "engaged")
        elif back < row.dormant_alive:
            for member in alive[back:]:
                member.life = "DEAD"
            self._set_state(row, "degraded")
        else:
            row.settle_until = self.now + self.policy["settle_s"]
            self._set_state(row, "settling")
        row.dormant_alive, row.dormant_back = -1, None
        self._log("[GodMode:Keeper] seed post={} site={} off={} prop={} wp={} force={} heads={}".format(
            row.row, row.site, row.off, row.prop_m, row.wp, row.force, dormant_count))
        self._note({"kind": "spawn", "how": "rematerialise", "row": row.row, "x": row.x, "z": row.z,
                    "world_seeded_before": self.world_seeded, "groups_after": self._groups(), **context})
        if not row.alive_members():
            self._group_empty(row)
        return True

    def _hazard_move(self, row: _Row, degraded: bool = False) -> None:
        """A site hazard moves the row to its next usable alternate. A living group is removed
        only while empty, or for a degraded row (the rebuild case) also while unattended."""
        if row.group and row.alive_members():
            if self.phase != "empty" and not (degraded and self.phase == "unattended"):
                return
            self._remove_group(row, "hazard")
        nxt = None
        for index in range(row.alt + 1, len(row.sites)):
            if index < len(row.alt_pos) and row.alt_pos[index] is not None:
                nxt = index
                break
        row.hazard_pending = False
        if nxt is None:
            self._hold(row, "site_hazard", "retired")
            return
        row.alt = nxt
        x, y, z, off, prop, order = row.alt_pos[nxt]
        row.x, row.y, row.z, row.off, row.prop_m = x, y, z, off, prop
        row.seeded_episode = False
        self._set_state(row, "planned", "site_hazard")

    def _attempt(self, row: _Row, kind: str) -> bool:
        """Dynamic checks, the clearance test and the ledger before one spawn (design 2.5 checks 11 to 20)."""
        if kind in ("seed", "stepup", "muster") and row.state in ("planned", "blocked"):
            self._set_state(row, "validating", "")
        if row.authored:
            self._resolve_authored(row)
        reason = self._dynamic_reason(row, kind)
        if reason:
            if kind in ("seed", "stepup", "muster"):
                row.retry_at = self.now + BLOCKED_RETRY_S
                self._set_state(row, "blocked", reason)
            elif row.reason != reason:
                self._hold(row, reason)
            return False
        if not row.authored and not row.vehicle and self._hazard_on():
            if any(_dist(px, pz, row.x, row.z) < self.policy["hazard_m"] for px, pz in self.props):
                nxt = self._next_alternate(row)
                if nxt:
                    row.alt = row.sites.index(nxt)
                    x, y, z, off, prop, _order = row.alt_pos[row.alt]
                    row.x, row.y, row.z, row.off, row.prop_m = x, y, z, off, prop
                    self._set_state(row, "planned", "hazard_prop")
                else:
                    self._set_state(row, "rejected", "hazard_prop")
                return False
        if row.vehicle and self.hq_vehicle:
            # The vehicle query found stock vehicles within 150 m of the US main base: the row is
            # not needed now; it is re-checked at every retry (design 3.7).
            row.suppressed = True
            row.retry_at = self.now + BLOCKED_RETRY_S
            self._set_state(row, "blocked", "no_vehicle")
            return False
        if kind in ("restore", "rebuild") and row.state != "restoring":
            self._set_state(row, "restoring", "")
        self._spawn(row, kind)
        return True

    def _resolve_authored(self, row: _Row) -> None:
        """Authored rows are exempt from native_spawn and the atlas wire rule and never rejected for
        hazard_prop: relocate, else take the point farthest from the nearest prop and observe."""
        p = self.policy
        x0, y0, z0, _off, _prop, _order = row.alt_pos[0]
        if p["clear_wire"] and self._has("clear_wire") and self.phase == "empty" and not row.group:
            doomed = [q for q in self.props if _dist(q[0], q[1], x0, z0) <= p["clear_wire_m"]]
            if doomed:
                self.props = [q for q in self.props if q not in doomed]
                self._log(f"[GodMode:Keeper] wire post={row.row} deleted={len(doomed)}")
        x, z, off, flags = self._relocate(x0, z0, "authored")
        if flags & F_HAZARD_PROP:
            row.order = "observe"
        else:
            row.order = "defend"
        row.x, row.z, row.off = x, z, off
        row.y = _height(self.terrain, x, z)
        row.prop_m = self._prop_m(x, z)

    def _hazard_on(self) -> bool:
        return self._has("hazard_query") and self.policy["hazard_query"] == 1

    def _prop_m(self, x: float, z: float) -> int:
        if not self._hazard_on():
            return -1
        reach = self.policy["hazard_m"] + self.policy["relocate_m"]
        near = [_dist(px, pz, x, z) for px, pz in self.props]
        best = min(near) if near else None
        return _clamp(int(best), -1, 999) if best is not None and best <= reach else -1

    def _dynamic_reason(self, row: _Row, kind: str) -> str:
        p = self.policy
        x, z = row.x, row.z
        spawns = self._spawn_points()
        ring = p["step_start_m"] if kind in ("stepup", "muster") else p["start_m"]
        if any(_dist(x, z, sx, sz) < ring for sx, sz in spawns):
            return "start_ring"
        for zone_kind, zx, zz, radius in self.zones:
            if _dist(x, z, zx, zz) < radius:
                if zone_kind == "no_vehicle":
                    if row.vehicle:
                        return "no_vehicle"
                else:
                    return "keep_clear"
        for site in self.side_ops:
            ended = self.side_op_active.get(site["site_id"])
            if ended is not None and (ended < 0 or self.now - ended <= SIDE_OP_RECENT_S) and \
                    _dist(x, z, site["x"], site["z"]) < site["r"] + SIDE_OP_MARGIN_M:
                return "side_operation"
        if row.role == "guard_post":
            for base in self.bases:
                if self.base_owner.get(base["site_id"]) == "us" and _dist(x, z, base["x"], base["z"]) <= base["r"]:
                    return "base_owned"
        if self._tombstoned(x, z):
            return "tombstoned"
        if self._connected() > 0:
            for wx, wz, on_spawn in self._watchers():
                if _dist(wx, wz, x, z) < p["popin_m"]:
                    exempt = on_spawn and self.phase == "staging" and kind in ("topup", "seed", "stepup") and \
                        min((_dist(x, z, sx, sz) for sx, sz in spawns), default=1e9) >= p["start_m"]
                    if not exempt:
                        return "players_near"
        if row.foreign_m >= 0:
            limit = HOSTILE_AI_AFTER_AI_M if row.last_cause == "ai" else HOSTILE_AI_M
            if row.foreign_m < limit:
                return "hostile_ai_near"
        if kind in ("stepup", "muster"):
            band = band_of(max(self._connected(), len(self._deployed())))
            if self._near_hostile(always=True) + row.planned > HOSTILE_LIMIT[max(0, band)]:
                return "hostile_cap"
        reason = self._ledger_reason(row, kind)
        if reason:
            return reason
        if self.fps < p["fps_floor"]:
            return "fps"
        return ""

    def _spawn(self, row: _Row, kind: str) -> None:
        p = self.policy
        context = self._context(row)
        before = self.world_seeded
        if row.group and row.alive_members():
            self._remove_group(row, kind)
        row.members = [_Member(i) for i in range(row.planned)]
        row.group = True
        row.seed_s = self.now
        row.populated_at = self.now + max(1, math.ceil(row.planned / MEMBERS_PER_S))
        row.settle_until = self.now + p["settle_s"]
        row.hp_30s = -1
        row.blood_min_seed = 100.0
        row.losses_group = []
        row.kills_player = row.losses_other = 0
        row.next_sample = self.now + 5
        row.next_timeline = self.now + 5
        row.timeline_step = 0
        row.low_since = -1
        row.dormant_alive, row.dormant_back = -1, None
        row.engaged_pin = False
        row.reported_episode = -1
        if row.order == "observe":
            row.wp = "observe"
        elif not self._hazard_on() or any(_dist(px, pz, row.x, row.z) <= p["defend_m"] + DEFEND_LEASH_M
                                          for px, pz in self.props):
            row.wp = "no_turret"
        else:
            row.wp = "full"
        row.prop_m = self._prop_m(row.x, row.z)
        self.world_seeded = True
        row.seeded_episode = True
        self.tier_live = max(self.tier_live, row.tier)
        if kind == "restore":
            row.restores += 1
            row.restore_times.append(self.now)
        elif kind == "rebuild":
            row.restores += 1
            row.restore_times.append(self.now)
        elif kind == "topup":
            row.topup_times.append(self.now)
        self._set_state(row, "seeding", "")
        self._log("[GodMode:Keeper] seed post={} site={} off={} prop={} wp={} force={} heads={}".format(
            row.row, row.site, row.off, row.prop_m, row.wp, row.force, row.planned))
        if kind == "restore":
            left = p["restore_budget"] - len(row.restore_times)
            self._log("[GodMode:Keeper] restore post={} site={} reason=lost_unseen attempt={} budget_left={}".format(
                row.row, row.site, len(row.restore_times), max(0, left)))
        elif kind == "topup":
            count = len([t for t in row.topup_times if t > self.now - TOPUP_WINDOW_S])
            self._log(f"[GodMode:Keeper] topup post={row.row} site={row.site} repair=rebuild count_24h={count}")
        self._note({"kind": "spawn", "how": kind, "row": row.row, "x": row.x, "z": row.z,
                    "world_seeded_before": before, "groups_after": self._groups(), **context})

    def _remove_group(self, row: _Row, why: str) -> None:
        for member in row.members:
            member.life = "DEAD"
        row.group = False
        self._note({"kind": "remove", "row": row.row, "why": why, "phase": self.phase})

    def _groups(self) -> int:
        return sum(1 for r in self._all_rows() if r.group and r.alive_members())

    def _context(self, row: _Row) -> dict:
        """Everything the invariant checker needs to judge an action, recorded when it happens."""
        p = self.policy
        return {
            "phase": self.phase, "eff_phase": self._eff_phase(), "scenario": self.scenario, "row_tier": row.tier,
            "restored": self.restored,
            "latch": row.latch, "hurt": any(m.player_hurt for m in row.alive_members()),
            "connected": self._connected(), "deployed": [(pl.x, pl.z) for pl in self._deployed()],
            "watchers": self._watchers(), "spawns": self._spawn_points(),
            "stones": [(t.x, t.z, self._radius(t)) for t in self.tombstones],
            "restores_in_window": len([t for t in row.restore_times if t > self.now - p["restore_window_s"]]),
            "topups_24h": len([t for t in row.topup_times if t > self.now - TOPUP_WINDOW_S]),
            "transition": self.transition_id, "withdrawn_standing": sum(1 for w in self.withdrawn if w.group),
            "legacy_standing": sum(1 for r in self.legacy.values() if r.group and r.alive_members()),
            "plan_rows": len(self.rows), "popin_m": p["popin_m"], "start_m": p["start_m"],
            "restore_budget": p["restore_budget"], "topup_cap": p["topup_cap"], "muster_s": p["muster_s"],
            "scale_s": p["scale_s"], "keeper_groups": sum(1 for r in self.rows.values() if r.group),
            "source": self.plan["source"] if self.plan else "none", "episode": self.ep_seq,
        }

    # ── connect-time top-up (contract 6.3) ──

    def _topup_pass(self) -> None:
        if self.relay or not self.armed or self.keeper not in ("maintain", "full") or self.plan is None:
            return
        if self.restored or self.draw_unknown or self.ep_state not in ("idle", "suspended") or not self._has("topup"):
            return
        if self.withdrawn:
            return
        p = self.policy
        queue = []
        for row in sorted(self.rows.values(), key=lambda r: r.row):
            if row.tier != 0 or row.suppressed or row.vehicle:
                continue   # a utility vehicle row is never topped up
            if row.state == "retired" and row.reason == "site_hazard":
                nxt = self._next_alternate(row)
                if not nxt:
                    continue
                row.alt = row.sites.index(nxt)
                x, y, z, off, prop, _order = row.alt_pos[row.alt]
                row.x, row.y, row.z, row.off, row.prop_m = x, y, z, off, prop
                self._set_state(row, "planned", "site_hazard")
            bleeding = any(m.bleed_since >= 0 for m in row.alive_members())
            eligible = row.state in ("lost", "restoring", "degraded", "planned", "blocked") or \
                (row.state == "retired" and row.reason == "budget_exhausted") or \
                (row.state in ("ready", "settling") and bleeding)
            if not eligible or row.latch or any(m.player_hurt for m in row.alive_members()):
                continue
            if self._tombstoned(row.x, row.z) or row.topup_transition == self.transition_id:
                continue
            recent = [t for t in row.topup_times if t > self.now - TOPUP_WINDOW_S]
            if len(recent) >= p["topup_cap"]:
                self._hold(row, "topup_cap")
                continue
            row.topup_transition = self.transition_id
            if row.group and row.alive_members() and self._has("heal"):
                context = self._context(row)
                for member in row.alive_members():
                    if not member.fit(self.now, p["blood_ok"], p["bleed_s"]) or member.bleed_since >= 0:
                        hp, blood, bleed = _pct(member.health), _pct(member.blood), member.bleed_for(self.now)
                        member.heal()
                        row.treated += 1
                        self._log("[GodMode:Keeper] heal post={} member={} kind=topup hp={} blood={} bleed_s={}".format(
                            row.row, member.index, hp, blood, bleed))
                        self._note({"kind": "treat", "how": "topup", "row": row.row,
                                    "member_player_hurt": member.player_hurt,
                                    **context})
                if row.staffed(self.now, p["blood_ok"], p["bleed_s"]) == row.planned:
                    row.topup_times.append(self.now)
                    self._log("[GodMode:Keeper] topup post={} site={} repair=treat count_24h={}".format(
                        row.row, row.site, len(recent) + 1))
                    self._note({"kind": "topup_treat", "row": row.row, **context})
                    self._reevaluate(row)
                    continue
            queue.append(row.row)
        self.topup_queue = queue

    # ── first arming in a running world, stand-down, re-adoption ──

    def _takeover_step(self) -> None:
        """The legacy take-over decision (design 4.4), once per world: while empty with complete
        history the legacy squads are taken over (touched or thinned ones tombstoned, intact ones
        despawned); in a connected phase or a history_incomplete world they stay ordinary squads
        for this world, observed as legacy rows, and the plan waits for the next empty phase and
        keeps out of 300 m of every one that is not intact. starting and cooldown wait."""
        connected_phase = self.phase in ("staging", "live", "unattended")
        if self.history_incomplete or connected_phase:
            self.takeover = "observed"
            self.legacy_wait_empty = connected_phase
            self.start_done = False
            self.grace_until = self.now + self.policy["grace_s"]
            self._log("[GodMode:Runtime] legacy kept for this world phase={} history_incomplete={}".format(
                self.phase, int(self.history_incomplete)))
            return
        if self.phase != "empty":
            return
        for row in self.legacy.values():
            alive = row.alive_members()
            if not row.group or len(alive) < row.planned or row.latch:
                self._tombstone(row)
            else:
                self._remove_group(row, "takeover")
            self._note({"kind": "takeover", "row": row.row, "intact": bool(alive) and len(alive) == row.planned
                        and not row.latch})
        self.legacy = {}
        self.takeover = "done"
        self._log("[GodMode:Runtime] legacy take-over done")
        self.start_done = False
        self.grace_until = self.now + self.policy["grace_s"]

    def _stand_down(self, reason: str) -> None:
        self._log(f"[GodMode:Runtime] standdown reason={reason} deleted=0")
        if self.plan is not None:
            self._close_episode("stand_down")
        for row in self.rows.values():
            if row.group and row.alive_members():
                row.state = "withdrawn"
                row.transitions.append("withdrawn")
                self.withdrawn.append(row)
        self.rows = {}
        self.plan = None
        self.topup_queue = []
        self.muster_queue = []
        self._store_del("aiwar_keeper")
        self.keeper = "none"
        self.policy_id = ""
        self.start_done = True
        self.upgrade_wait = False
        if self.takeover == "pending":
            self.takeover = "none"
        self.neg = "dormant"
        self._note({"kind": "standdown", "reason": reason, "groups": self._groups()})

    def _readopt(self) -> None:
        p = self.policy
        for old in list(self.withdrawn):
            intact = old.group and old.alive_members() and not old.latch and \
                old.staffed(self.now, p["blood_ok"], p["bleed_s"]) == old.planned
            target = next((r for r in self.rows.values() if not r.group and r.site == old.site and r.force == old.force
                           and r.state in ("planned", "blocked")), None)
            if intact and target is not None:
                target.members, target.group, target.seed_s = old.members, True, old.seed_s
                target.settle_until, target.hp_30s, target.next_sample = old.settle_until, old.hp_30s, self.now
                target.seeded_episode = True
                self.tier_live = max(self.tier_live, target.tier)
                self._set_state(target, "ready")
                self._note({"kind": "adopt", "row": target.row, "phase": self.phase})
            elif old.group:
                self._remove_group(old, "readopt")
        self.withdrawn = []

    # ── capabilities and the ledger (contract 2.3; design 5) ──

    def capabilities(self) -> list[str]:
        caps = {"facts", "ledger", "census", "plan", "restore", "outcomes", "hazard_query", "clear_wire"}
        if not self.relay:
            caps |= {"topup", "scale"}
        if self.keeper == "full":
            caps.add("patrol")
            if "utility_light" in self.heads:
                caps.add("vehicle")
        caps.add("store_volatile" if self.store_state == "volatile" else "store")
        if self.options["carryover"]:
            caps.add("carryover")
        if self.options["heal"]:
            caps.add("heal")
        return [cap for cap in CAPABILITY_ORDER if cap in caps]

    def _has(self, capability: str) -> bool:
        return capability in self.capabilities()

    def _native_state(self) -> str:
        if not self.native_points:
            return "absent"
        return "on" if self.native_on else "off"

    def _ledger_counts(self) -> dict:
        keeper = list(self.rows.values()) + self.withdrawn
        post = sum(len(r.alive_members()) for r in keeper if r.group and r.state not in ("parked", "seeding"))
        reserved = sum(r.planned for r in keeper if r.group and r.state == "seeding")
        dormant = sum(r.dormant_alive for r in keeper if r.state == "parked" and r.dormant_alive > 0)
        legacy = sum(len(r.alive_members()) for r in self.legacy.values() if r.group)
        command = (0 if self.relay else legacy) + self.commands + 4 * int(self.options["squads"])
        scenario = self.waves + (legacy if self.relay else 0)
        total = self.natives + scenario + post + command + self.placements
        return {"native": self.natives, "scenario": scenario, "post": post, "command": command, "crew": 0,
                "placement": self.placements, "side_op": 0, "total": total, "active": total, "reserved": reserved,
                "dormant": dormant, "vehicles": sum(1 for r in keeper if r.vehicle and r.group)}

    def _line_post(self, counts: dict) -> int:
        limit = self._limit()[0]
        share = 0.5 if self._native_state() == "on" or self.relay else 0.7
        awake_reserve = max(0, self.policy["native_reserve"] - counts["native"])
        return max(0, int(limit * share) - self.policy["scenario_reserve"] - awake_reserve)

    def _ledger_reason(self, row: _Row, kind: str) -> str:
        limit = self._limit()[0]
        counts = self._ledger_counts()
        if self.policy["ledger"] != "observe":
            used = max(counts["active"], counts["total"]) + counts["reserved"]
            line = self._line_post(counts)
            # After the first deploy keeper spawns leave 0.15 L free for the live systems: the line
            # is line_post - 0.15 L in phase live (errata E18), which is what a muster step-up meets.
            if kind == "muster" or self._eff_phase() == "live":
                line -= int(0.15 * limit)
            if used + row.planned > line:
                self.denied_post += 1
                return "budget"
            budget = TIER_BUDGET[self.scenario][row.tier]
            standing = sum(r.planned for r in self.rows.values()
                           if r.group and r is not row and r.tier <= row.tier and r.state != "parked")
            if standing + row.planned > budget:
                self.denied_post += 1
                return "budget"
        if counts["active"] >= limit:
            return "engine_budget"
        share = 0.7 if self.relay else 0.9
        if counts["active"] + row.planned > share * limit:
            return "engine_budget"
        return ""

    def _near_hostile(self, always: bool = False) -> int:
        if not self._deployed() and not always:
            return 0
        spawns = self._spawn_points() or [self._start()]
        count = self.near_hostile_extra
        for row in list(self.rows.values()) + self.withdrawn:
            if row.group and any(_dist(row.x, row.z, sx, sz) <= NEAR_HOSTILE_M for sx, sz in spawns):
                count += len(row.alive_members())
        return _clamp(count, 0, 4096)

    # ── the static validator (design 2.5 checks 1 to 10) ──

    def _static_ok(self, x: float, z: float, use: str) -> bool:
        minx, minz, maxx, maxz = TERRAIN_BOX[self.terrain]
        if not (minx + 16 <= x <= maxx - 16 and minz + 16 <= z <= maxz - 16):
            return False
        if use in ("post", "waypoint") and any(b["hq"] and _dist(x, z, b["x"], b["z"]) < HQ_RING_M for b in self.bases):
            return False
        if use in ("post", "waypoint") and any(_dist(x, z, nx, nz) < self.policy["native_m"]
                                               for _id, nx, nz in self.native_points):
            return False
        return True

    def _relocate(self, x0: float, z0: float, use: str) -> tuple[float, float, int, int]:
        """Clearance (check 8): one query of radius hazard_m + relocate_m, then 32 candidates
        (8 bearings at 10, 20, 30, 40 m) tested against the cached props; the passing point
        nearest the asked point wins, ties to the larger prop distance."""
        p = self.policy
        if not self._hazard_on() or use == "vehicle":
            return x0, z0, 0, 0
        hazard = p["hazard_m"]
        reach = hazard + p["relocate_m"]
        cached = [q for q in self.props if _dist(q[0], q[1], x0, z0) <= reach + hazard]

        def nearest(x: float, z: float) -> float:
            return min((_dist(px, pz, x, z) for px, pz in cached), default=1e9)

        if nearest(x0, z0) >= hazard:
            return x0, z0, 0, 0
        best = None
        fallback = (nearest(x0, z0), x0, z0, 0)
        for ring in range(10, p["relocate_m"] + 1, 10):
            for k in range(8):
                angle = math.radians(45 * k)
                x, z = _round1(x0 + ring * math.sin(angle)), _round1(z0 + ring * math.cos(angle))
                if use != "authored" and not self._static_ok(x, z, use):
                    continue
                distance = nearest(x, z)
                if distance >= hazard:
                    key = (ring, -distance, k)
                    if best is None or key < best[0]:
                        best = (key, x, z, ring)
                if distance > fallback[0]:
                    fallback = (distance, x, z, ring)
        if best is not None:
            return best[1], best[2], best[3], F_RELOCATED
        if use == "authored":
            return fallback[1], fallback[2], fallback[3], F_HAZARD_PROP | (F_RELOCATED if fallback[3] else 0)
        return x0, z0, 0, F_HAZARD_PROP

    def _verdict(self, site_id: str, x: float, z: float, use: str, radius: int, seq: int) -> _Verdict:
        flags = 0
        reason = ""
        if not (math.isfinite(x) and math.isfinite(z)) or abs(x) > 100000 or abs(z) > 100000:
            return _Verdict(site_id, use, 0.0, 0.0, 0.0, 0, 0, "bad_number", 0, -1, False, seq)
        minx, minz, maxx, maxz = TERRAIN_BOX[self.terrain]
        if minx + 16 <= x <= maxx - 16 and minz + 16 <= z <= maxz - 16:
            flags |= F_IN_BOUNDS
        flags |= F_DRY | F_SLOPE_OK | F_NAV_OK | F_CLEAR
        if self._in_base(x, z):
            flags |= F_IN_BASE_RADIUS
        hq_d = min((_dist(x, z, b["x"], b["z"]) for b in self.bases if b["hq"]), default=1e9)
        if hq_d < HQ_RING_M:
            flags |= F_IN_HQ_RING
        if any(_dist(x, z, nx, nz) < self.policy["native_m"] for _id, nx, nz in self.native_points):
            flags |= F_NATIVE_NEAR
        rx, rz, off = x, z, 0
        if not flags & F_IN_BOUNDS:
            reason = "out_of_bounds"
        elif use == "hold" and hq_d < HOLD_RING_M + radius + 5:
            reason = "hold_ring"
        elif use != "hold" and flags & F_IN_HQ_RING:
            reason = "hq_ring"
        elif use != "vehicle" and flags & F_NATIVE_NEAR:
            reason = "native_spawn"
        else:
            rx, rz, off, extra = self._relocate(x, z, use)
            flags |= extra
            if extra & F_HAZARD_PROP:
                reason = "hazard_prop"
        prop = self._prop_m(rx, rz)
        return _Verdict(site_id, use, rx, _height(self.terrain, rx, rz), rz, radius if use == "hold" else 0,
                        flags, reason, off, prop, reason == "", seq)

    def _verdict_for(self, site_id: str, use: str) -> _Verdict | None:
        """The stored verdict for exactly this (site, use) (errata E6): a ``post`` verdict never
        answers for a ``waypoint`` or the other way round."""
        return self.verdicts.get((site_id, use))

    # ── plans: acceptance, application, storage (contract 4.4, 8) ──

    def _rows_from_wire(self, wire_rows: list[dict]) -> list[_Row]:
        rows = []
        for item in wire_rows:
            force = item["force"]
            use = "vehicle" if force == "utility_light" else "post"
            sites = [s for s in (item["site_id"], item["alt1"], item["alt2"]) if s]
            legs = [self.verdicts[(item[f"wp{i}"], "waypoint")] for i in range(1, 7) if item[f"wp{i}"]]
            wps = tuple((v.site_id, (v.x, v.y, v.z)) for v in legs)
            row = _Row(item["row"], int(item["tier"]), item["beat"], item["role"], force, item["order"], sites, wps,
                       "wire", self.heads.get(force, 0))
            for site in sites:
                v = self._verdict_for(site, use)
                row.alt_pos.append((v.x, v.y, v.z, v.off, v.prop_m, item["order"]) if v and v.usable else None)
            row.x, row.y, row.z, row.off, row.prop_m, _order = row.alt_pos[0]
            rows.append(row)
        return rows

    def _plan_matches(self, rows: list[_Row]) -> dict[_Row, _Row]:
        """Match each old row to at most one new (site, force, order) tuple, including an active alternate."""
        matches = {}
        unclaimed = list(rows)
        for old in self.rows.values():
            match = next((row for row in unclaimed if row.force == old.force and row.order == old.order
                          and row.site in (old.sites[0], old.site)), None)
            if match is not None:
                matches[old] = match
                unclaimed.remove(match)
        return matches

    def _retain_row(self, row: _Row) -> bool:
        if row.state in ("removed", "lost", "restoring") or (row.state == "parked" and row.group):
            return True
        if row.state in ("engaged", "cleared", "lost_seen") and row.terminal_episode == self.ep_seq:
            return True
        return row.group and not row.latch and (row.state == "seeding" or (
            row.state in ("ready", "settling", "degraded") and len(row.alive_members()) == row.planned))

    def _apply_plan(self, meta: dict, rows: list[_Row], source: str) -> None:
        old = self.rows
        new: dict[str, _Row] = {}
        matches = {match: candidate for candidate, match in self._plan_matches(rows).items()}
        kept: set[_Row] = set()
        for row in rows:
            candidate = matches.get(row)
            if candidate is not None and self._retain_row(candidate):
                site, pos = candidate.site, (candidate.x, candidate.y, candidate.z, candidate.off,
                                             candidate.prop_m, candidate.order)
                alternates = [(sid, loc) for sid, loc in zip(row.sites, row.alt_pos) if sid != site][:2]
                candidate.sites = [site] + [sid for sid, _ in alternates]
                candidate.alt_pos = [pos] + [loc for _, loc in alternates]
                candidate.alt = 0
                candidate.row, candidate.tier, candidate.beat, candidate.role = row.row, row.tier, row.beat, row.role
                candidate.wps, candidate.source = row.wps, row.source
                kept.add(candidate)
                row = candidate
            elif candidate is not None:
                row.restores = candidate.restores
                row.restore_times = list(candidate.restore_times)
                row.treat_times = list(candidate.treat_times)
                row.topup_times = list(candidate.topup_times)
                row.topup_transition = candidate.topup_transition
            new[row.row] = row
        kind = meta.get("episode_kind", "opening")
        for candidate in old.values():
            if candidate in kept:
                continue
            if candidate.reported_episode != self.ep_seq:
                self._outcome(candidate, "withdrawn")
            if candidate.group and candidate.alive_members():
                if self.phase == "empty":
                    self._remove_group(candidate, "replaced")
                else:
                    candidate.state = "withdrawn"
                    candidate.transitions.append("withdrawn")
                    self.withdrawn.append(candidate)
        if old and self.ep_state == "idle" and self.ep_fresh and kind != "refill":
            self.closed_log.append((self.ep_seq, False))
            self._log("[GodMode:Runtime] episode closed seq={} reason=withdrawn".format(self.ep_seq))
            self.ep_seq += 1
            self.ep_closed = "withdrawn"
            self._reset_window()
        self.rows = new
        self.plan = {"plan_id": meta.get("plan_id", ""), "source": source, "us_hq": meta.get("us_hq", self.hq_us),
                     "objective_site": meta.get("objective_site", ""), "theme": meta.get("theme", ""),
                     "episode_kind": kind, "census_digest": meta.get("census_digest", self.digest)}
        if kind != "refill":
            self.ep_fresh = True
        self.start_done = True
        self.tier_live = max((r.tier for r in new.values() if r.group), default=-1)
        if source == "wire":
            self._store_plan()
        self._log("[GodMode:Keeper] plan id={} rev={} source={} rows={} tier={}".format(
            self.plan["plan_id"] or "none", self.revision, source, len(new), max((r.tier for r in new.values()), default=0)))
        self._note({"kind": "plan", "source": source, "rows": len(new), "phase": self.phase})

    def _plan_slot_name(self, slot: int) -> str:
        return f"aiwar_plan_{self.terrain}_{self.scenario}_{self.hq_us}_{slot}"

    def _store_plan(self) -> None:
        # Rewrite the same plan id in place, otherwise use a missing slot or the oldest timestamp.
        slots = [(self._store_get(self._plan_slot_name(s)), s) for s in range(3)]
        same = [s for value, s in slots if value and value.get("plan_id") == self.plan["plan_id"]]
        slot = same[0] if same else min(slots, key=lambda item: (item[0] or {}).get("written_unix", -1))[1]
        rows = []
        for row in self.rows.values():
            item = {"row": row.row, "tier": str(row.tier), "beat": row.beat, "role": row.role, "force": row.force,
                    "order": row.order}
            for index, label in enumerate(("site", "alt1", "alt2")):
                site = row.sites[index] if index < len(row.sites) else ""
                pos = row.alt_pos[index] if index < len(row.alt_pos) else None
                item[label] = site
                item[("pos" if label == "site" else label + "_pos")] = \
                    _file_pos(pos[:3]) if pos and site else ""
            for i, (site, position) in enumerate(row.wps, 1):
                item[f"wp{i}"] = f"{site}@{_file_pos(position)}"
            for i in range(len(row.wps) + 1, 7):
                item[f"wp{i}"] = ""
            rows.append(item)
        self._store_put(self._plan_slot_name(slot), {
            "version": 1, "terrain": self.terrain, "scenario": self.scenario, "hq": self.hq_us,
            "plan_id": self.plan["plan_id"], "theme": self.plan["theme"], "written_unix": self.unix,
            "census_digest": self.digest, "rows": rows})

    def _stored_plan(self) -> tuple[dict, list[_Row]] | None:
        valid = []
        for slot in range(3):
            value = self._store_get(self._plan_slot_name(slot))
            if value is None or (value.get("terrain"), value.get("scenario"), value.get("hq")) != \
                    (self.terrain, self.scenario, self.hq_us):
                continue
            try:
                if not re.fullmatch(r"[0-9a-f]{32}", value["plan_id"]):
                    continue
                rows = self._stored_rows(value["rows"])
            except (KeyError, TypeError, AttributeError, ValueError):
                continue
            valid.append((value, rows))
        if not valid:
            return None
        chosen, rows = valid[self.boots % len(valid)]
        meta = {"plan_id": chosen["plan_id"], "us_hq": self.hq_us, "objective_site": "",
                "theme": chosen.get("theme", ""), "episode_kind": "opening", "census_digest": self.digest}
        return meta, rows

    def _stored_rows(self, items: list[dict]) -> list[_Row]:
        if not isinstance(items, list) or not 1 <= len(items) <= 24:
            raise ValueError("bad stored row count")
        rows = []
        seen = set()
        for item in items:
            if not re.fullmatch(r"[a-z][a-z0-9]{1,7}", item["row"]) or item["row"] in seen or \
                    item["tier"] not in ("0", "1", "2", "3"):
                raise ValueError("bad stored row identity")
            seen.add(item["row"])
            sites, positions = [], []
            use = "vehicle" if item["force"] == "utility_light" else "post"
            reason = ""
            for label in ("site", "alt1", "alt2"):
                site = item.get(label, "")
                text = item.get("pos" if label == "site" else label + "_pos", "")
                if label != "site" and not site and not text:
                    continue
                if not re.fullmatch(r"[a-z0-9_]{3,40}", site):
                    raise ValueError("bad stored site id")
                x, _y, z = _read_file_pos(text)
                sites.append(site)
                v = self._verdict(site, x, z, use, 0, 0)
                reason = v.reason or reason
                positions.append((v.x, v.y, v.z, v.off, v.prop_m, item["order"]) if v.usable else None)
            legs = [item.get(f"wp{i}", "") for i in range(1, 7)]
            filled = [leg for leg in legs if leg]
            if legs[:len(filled)] != filled or (item["order"] == "patrol" and len(filled) < 2):
                raise ValueError("bad stored waypoint count")
            wps = []
            bad_waypoint = False
            for leg in filled:
                site, coords = leg.split("@", 1)
                if not re.fullmatch(r"[a-z0-9_]{3,40}", site):
                    raise ValueError("bad stored waypoint id")
                x, _y, z = _read_file_pos(coords)
                v = self._verdict(site, x, z, "waypoint", 0, 0)
                bad_waypoint |= not v.usable
                wps.append((site, (v.x, v.y, v.z)))
            row = _Row(item["row"], int(item["tier"]), item["beat"], item["role"], item["force"], item["order"],
                       sites, tuple(wps), "stored", self.heads[item["force"]])
            row.alt_pos = positions
            first = next((i for i, pos in enumerate(positions) if pos is not None), None)
            if first is None or bad_waypoint:
                row.state, row.reason = "rejected", "bad_waypoints" if bad_waypoint else reason
                row.transitions.append("rejected")
            else:
                row.alt = first
                row.x, row.y, row.z, row.off, row.prop_m, _order = positions[first]
            rows.append(row)
        return rows

    # ── outcomes (contract 3.3) ──

    def _outcome(self, row: _Row, result: str) -> None:
        self.outcome_seq += 1
        causes = [cause for cause, _phase in row.losses_group]
        cause = ""
        if causes:
            cause = max(LOSS_CAUSE_ORDER, key=lambda c: (causes.count(c), -LOSS_CAUSE_ORDER.index(c)))
        outcome = {"seq": self.outcome_seq, "episode": self.ep_seq, "row": row.row, "site_id": row.site,
                   "alt": _clamp(row.alt, 0, 2), "tier": _clamp(row.tier, 0, 3), "force": row.force, "result": result,
                   "cause": cause, "alive_s": max(0, self.now - row.seed_s) if row.seed_s >= 0 else -1,
                   "contact_s": row.contact_s, "clear_s": row.clear_s, "latch": row.latch,
                   "kills_player": row.kills_player, "losses_other": row.losses_other, "downs_near": row.downs_near,
                   "restores": row.restores, "hp_30s": row.hp_30s,
                   "blood_min": _pct(row.blood_min_seed) if row.seed_s >= 0 else -1, "heals": row.heals,
                   "treated": row.treated, "attrition": self._attrition(row)}
        self.ring.append(outcome)
        if len(self.ring) > OUTCOME_RING:
            self.ring.pop(0)
            self.dropped += 1
        row.reported_episode = self.ep_seq
        self._note({"kind": "outcome", "row": row.row, "result": result, "seq": self.outcome_seq})

    @staticmethod
    def _attrition(row: _Row) -> str:
        counts = {name: count for name, count in row.attr.items() if count > 0}
        if counts.get("steady", 0) < 2:
            counts.pop("steady", None)
        if not counts:
            return "none"
        return max(ATTRITION_ORDER, key=lambda name: (counts.get(name, 0), -ATTRITION_ORDER.index(name)))

    def _end_world(self, reason: str) -> None:
        if self.ended:
            return
        if self.runtime and self.neg != "inert" and self.plan is not None:
            self._close_episode(reason)
        self._save_outcomes()
        if reason == "match_end" and self.runtime and self.neg != "inert":
            self._enter_phase(self.phase, "ended")
        self.ended = True

    def _save_outcomes(self) -> None:
        if self.options["carryover"] and self.runtime and self.neg != "inert" and self.store_state != "volatile":
            rows = [dict(o) for o in self.ring if o["seq"] > self.outcome_ack]
            if rows:
                self._store_put("aiwar_outcomes", {"version": 1, "session_id": self.session_id, "rows": rows})
            else:
                self._store_del("aiwar_outcomes")

    # ── replies (contract 1.2, 4.2 to 4.6) ──

    def apply_reply(self, status: int, body: dict | None) -> None:
        """Consume the reply to the last ``report()``. A non-200 status or ``None`` body is a
        transport failure: it neither counts nor resets the hello-less run."""
        flagged = self.last_report_flagged
        if not self.runtime or self.neg == "inert" or self.ended:
            return
        if status != 200 or not isinstance(body, dict):
            return
        self.success_seen = True
        if not flagged:
            return
        hello = body.get(HELLO_KEY) is True
        if hello:
            self.helloless = 0
            self.helloless_first = -1
            if self.helloless_pending and self.armed and not self.start_done:
                self.grace_until = max(self.grace_until, self.now + self.policy["grace_s"])
            self.helloless_pending = False
            if self.neg == "dormant":
                self.neg = "negotiated"
            if self.stage != "full":
                self.stage = "full"
                self._log("[GodMode:Runtime] stage=full armed={} session={} build={} host={}".format(
                    int(self.armed), self.session_id, self.build, self.host_label))
            if self.armed and self.keeper in ("maintain", "full", "halt") and \
                    self.unix - self.marker_written_unix >= MARKER_REFRESH_S and self.store_state == "ok":
                self._write_marker(self.policy, keeper=self.keeper)
            self.last_hello_unix = self.unix
            self._read_sync(body)
            return
        self.helloless_pending = True
        self.stage_after_report = ""
        if self.stage == "full":
            self.stage = "hello"
        self.helloless += 1
        if self.helloless == 1:
            self.helloless_first = self.now
        if self.helloless >= HELLOLESS_REPLIES and self.now - self.helloless_first >= HELLOLESS_SPAN_S:
            if self.armed:
                self._stand_down("helloless")
            self.neg = "dormant"
            self.helloless = 0
            self.helloless_first = -1

    @staticmethod
    def _int(obj: dict, key: str) -> int:
        value = obj.get(key)
        return value if type(value) is int else -1

    @staticmethod
    def _str(obj: dict, key: str) -> str:
        value = obj.get(key)
        return value if isinstance(value, str) else ""

    def _read_sync(self, body: dict) -> None:
        try:
            if len(_dumps(body)) > REPLY_PARSE_MAX:
                return
        except (TypeError, ValueError):
            return
        sync = body.get(SYNC_KEY)
        if not isinstance(sync, dict):
            return
        if self._int(sync, "version") != 1 or self._str(sync, "session_id") != self.session_id:
            return
        ack = min(self._int(sync, "outcome_ack"), self.outcome_seq)
        if ack > self.outcome_ack:
            self.outcome_ack = ack
            self.ring = [o for o in self.ring if o["seq"] > ack]
        self.want_facts = self._int(sync, "want_facts") == 1
        sites = self._int(sync, "sites")
        if sites == 1:
            self.sites_stop = False
            if not self.sites_open:
                self.sites_open = True
                self.reopen_header = self.sites_started
        elif sites == 0 and self.sites_open:
            self.sites_stop = True
            if not self.sites_inflight:
                self.sites_open = False
        operation = self._str(sync, "operation_id")
        if not re.fullmatch(r"[0-9a-f]{32}", operation):
            return
        revision = self._int(sync, "revision")
        if not 1 <= revision <= 2147483647 or revision != self.revision + 1 or operation in self.consumed:
            return
        self.revision = revision
        self.consumed.append(operation)
        del self.consumed[:-CONSUMED_OPS]
        action = self._str(sync, "action")
        status, reason = self._operation(action, sync, body)
        self.ack = {"operation_id": operation, "revision": revision, "status": status, "reason": reason}
        self._log(f"[GodMode:Runtime] op action={action} rev={revision} status={status} reason={reason}")
        self._note({"kind": "ack", "action": action, "status": status, "reason": reason, "phase": self.phase})

    def _operation(self, action: str, sync: dict, body: dict) -> tuple[str, str]:
        if action == "policy":
            return self._op_policy(sync, body.get(ZONES_KEY))
        if action == "plan":
            return self._op_plan(sync, body.get(ROWS_KEY))
        if action == "clear":
            self._op_clear()
            return "applied", ""
        if action == "stand_down":
            self._stand_down("explicit")
            self.neg = "negotiated"
            self.stage_after_report = "hello"
            return "applied", ""
        return "rejected", "bad_action"

    def _op_policy(self, sync: dict, zone_rows) -> tuple[str, str]:
        policy_id = self._str(sync, "policy_id")
        keeper, ledger = self._str(sync, "keeper"), self._str(sync, "ledger")
        if not re.fullmatch(r"[0-9a-f]{32}", policy_id) or not re.fullmatch(r"[a-z0-9_]{1,40}", keeper) or \
                not re.fullmatch(r"[a-z0-9_]{1,40}", ledger):
            return "rejected", "malformed"
        values = {}
        for name, *_rest in POLICY_FIELDS:
            value = sync.get(name)
            if type(value) is not int:
                return "rejected", "malformed"
            values[name] = value
        count = sync.get("zones")
        if type(count) is not int:
            return "rejected", "malformed"
        zones = []
        if not isinstance(zone_rows, list) or len(zone_rows) != count or count > 64:
            if not (count == 0 and zone_rows is None):
                return "rejected", "bad_zones"
            zone_rows = []
        for item in zone_rows:
            if not isinstance(item, dict) or any(type(item.get(k)) is not str for k in ("kind", "pos", "r")):
                return "rejected", "bad_zones"
            if not re.fullmatch(r"-?[0-9]{1,6}(\.[0-9])?,-?[0-9]{1,6}(\.[0-9])?", item["pos"]) or \
                    not re.fullmatch(r"[0-9]{1,4}", item["r"]) or not 1 <= int(item["r"]) <= 5000 or \
                    not re.fullmatch(r"[a-z0-9_]{0,40}", item["kind"]):
                return "rejected", "bad_zones"
            zx, zz = (float(part) for part in item["pos"].split(","))
            zones.append(("no_vehicle" if item["kind"] == "no_vehicle" else "keep_clear", zx, zz, int(item["r"])))
        new = clamp_policy({**values, "policy_id": policy_id, "keeper": keeper, "ledger": ledger}, self.scenario,
                           self._limit()[0])
        old = self.policy
        # Phase limits of 4.3: some fields may only be raised now; a lower value waits.
        if self.ep_state in ("open", "suspended"):
            for name in ("tombstone_s", "tombstone_m", "tombstone_episodes"):
                lowered = (new[name] < old[name]) if not (name == "tombstone_s" and old[name] == 0) else new[name] != 0
                if lowered:
                    self.deferred[name] = new[name]
                    new[name] = old[name]
        if self._connected() > 0:
            for name in ("witness_m", "witness_s", "contact_m"):
                if new[name] < old[name]:
                    self.deferred[name] = new[name]
                    new[name] = old[name]
        was_active = self.keeper in ("maintain", "full") and self.armed
        self.policy = new
        self.keeper = new["keeper"]
        self.policy_id = policy_id
        self.zones = zones
        status, reason = "applied", ""
        if self.keeper in ("maintain", "full", "halt"):
            arming = not self.armed
            self.neg = "armed"
            self._write_marker(new, keeper=self.keeper)
            if self.store_state == "error":
                reason = "store_failed"
            if self.keeper in ("maintain", "full") and not was_active and self.phase != "empty" and \
                    (self.rows or self.withdrawn):
                self.upgrade_wait = True
            if arming:
                if self.legacy and self.takeover == "none":
                    self.takeover = "pending"
                if self.plan is None:
                    self.start_done = False
                    self.grace_until = (self.now + new["grace_s"]) if self.facts_ready else -1
        else:
            self._store_del("aiwar_keeper")
            if self.armed:
                self.neg = "negotiated"
        self._log("[GodMode:Runtime] policy id={} keeper={} ledger={} max_tier={} zones={}".format(
            policy_id, self.keeper, new["ledger"], new["max_tier"], len(zones)))
        return status, reason

    def _op_plan(self, sync: dict, wire_rows) -> tuple[str, str]:
        site = re.compile(r"[a-z0-9_]{3,40}")
        plan_id = self._str(sync, "plan_id")
        digest, count, soldiers = self._int(sync, "census_digest"), self._int(sync, "rows"), self._int(sync, "soldiers")
        us_hq, objective = self._str(sync, "us_hq"), self._str(sync, "objective_site")
        theme, kind = self._str(sync, "theme"), self._str(sync, "episode_kind")
        malformed = (not re.fullmatch(r"[0-9a-f]{32}", plan_id) or type(sync.get("census_digest")) is not int
                     or type(sync.get("us_hq")) is not str or type(sync.get("objective_site")) is not str
                     or type(sync.get("theme")) is not str or not re.fullmatch(r"[a-z0-9_]{0,40}", theme)
                     or kind not in EPISODE_KINDS or count < 1 or soldiers < 1 or not isinstance(wire_rows, list)
                     or len(wire_rows) != count)
        rows: list[dict] = []
        if not malformed:
            for item in wire_rows:
                keys = ("row", "tier", "beat", "role", "site_id", "force", "order", "alt1", "alt2") + \
                    tuple(f"wp{i}" for i in range(1, 7))
                if not isinstance(item, dict) or any(type(item.get(k)) is not str for k in keys):
                    malformed = True
                    break
                if not re.fullmatch(r"[a-z][a-z0-9]{1,7}", item["row"]) or not site.fullmatch(item["site_id"]) or \
                        any(not re.fullmatch(r"[a-z0-9_]{0,40}", item[k]) for k in ("beat", "role", "force", "order")) or \
                        any(item[k] and not site.fullmatch(item[k]) for k in keys[7:]):
                    malformed = True
                    break
                rows.append(item)
            if not malformed and len({item["row"] for item in rows}) != len(rows):
                malformed = True
        if malformed:
            return "rejected", "malformed"
        phase, eff = self.phase, self._eff_phase()
        if self.keeper == "none":
            return "rejected", "no_policy"
        if self.keeper == "halt":
            return "rejected", "halted"
        if self.keeper == "observe" or not self.armed:
            return "rejected", "observe_only"
        if phase == "starting" or not self.facts_ready or self.draw_unknown:
            return "rejected", "facts_not_ready"
        if self.restored:
            return "rejected", "restored_world"
        if us_hq != self.hq_us:
            return "rejected", "draw_mismatch"
        if digest != self.digest:
            return "rejected", "census_changed"
        if phase == "ended":
            return "rejected", "match_ended"
        if eff == "live":
            return "rejected", "match_live"
        in_force = self.plan is not None and self.plan["source"] != "none"
        if phase == "staging" and (self.relay or in_force):
            return "rejected", "players_connected"
        if phase == "cooldown":
            return "rejected", "cooldown"
        if phase in ("empty", "unattended") and self.ep_state == "suspended":
            return "rejected", "episode_open"
        if len(rows) > 24:
            return "rejected", "too_many_rows"
        order = ("unknown_site", "site_unusable", "unknown_force", "bad_tier", "bad_order", "bad_waypoints",
                 "bad_alternate")
        worst = len(order)
        enumerated = {row["site_id"] for row in self.enumerated}
        caps = self.capabilities()
        for item in rows:
            force = item["force"]
            use = "vehicle" if force == "utility_light" else "post"
            verdict = self._verdict_for(item["site_id"], use)
            problems = []
            if item["site_id"] in enumerated or verdict is None:
                problems.append("unknown_site")
            elif not verdict.usable:
                problems.append("site_unusable")
            if force not in self.heads:
                problems.append("unknown_force")
            if item["tier"] not in ("0", "1", "2", "3"):
                problems.append("bad_tier")
            if item["order"] not in PLAN_ORDERS or (item["order"] == "patrol" and "patrol" not in caps) or \
                    ((item["order"] == "park") != (force == "utility_light")) or \
                    (force == "utility_light" and "vehicle" not in caps):
                problems.append("bad_order")
            legs = [item[f"wp{i}"] for i in range(1, 7)]
            filled = [leg for leg in legs if leg]
            contiguous = legs[:len(filled)] == filled
            if item["order"] == "patrol":
                if not contiguous or not 2 <= len(filled) <= 6 or \
                        any(not (self._verdict_for(leg, "waypoint") and self._verdict_for(leg, "waypoint").usable)
                            for leg in filled):
                    problems.append("bad_waypoints")
            elif filled:
                problems.append("bad_waypoints")
            alt1, alt2 = item["alt1"], item["alt2"]
            for alt in (alt1, alt2):
                if alt:
                    verdict = self._verdict_for(alt, use)
                    if alt in enumerated or verdict is None or not verdict.usable:
                        problems.append("bad_alternate")
            if (alt2 and not alt1) or (alt1 and alt1 == item["site_id"]) or \
                    (alt2 and alt2 in (item["site_id"], alt1)):
                problems.append("bad_alternate")
            for problem in problems:
                worst = min(worst, order.index(problem))
        if worst < len(order):
            return "rejected", order[worst]
        if sum(self.heads.get(item["force"], 0) for item in rows) > 60:
            return "rejected", "too_many_soldiers"
        meta = {"plan_id": plan_id, "us_hq": us_hq, "objective_site": objective, "theme": theme,
                "episode_kind": kind, "census_digest": digest}
        fresh = self._rows_from_wire(rows)
        if phase == "unattended":
            matches = self._plan_matches(fresh)
            if any(old.group and old.alive_members() and (old not in matches or not self._retain_row(old))
                   for old in self.rows.values()) or any(w.group for w in self.withdrawn):
                return "rejected", "players_connected"
        self._apply_plan(meta, fresh, "wire")
        return "applied", ("store_failed" if self.store_state == "error" else "")

    def _op_clear(self) -> None:
        if self.ep_state == "idle" and self.plan is not None and self.ep_fresh:
            self.closed_log.append((self.ep_seq, False))
            self._log("[GodMode:Runtime] episode closed seq={} reason=withdrawn".format(self.ep_seq))
            self.ep_seq += 1
            self.ep_closed = "withdrawn"
        elif self.ep_state in ("open", "suspended"):
            self._close_episode("withdrawn")
        for row in self.rows.values():
            if row.reported_episode != self.ep_seq:
                self._outcome(row, "withdrawn")
            if row.group and row.alive_members():
                row.state = "withdrawn"
                row.transitions.append("withdrawn")
                self.withdrawn.append(row)
        self.rows = {}
        self.plan = None
        self.topup_queue = []
        for slot in range(3):
            self._store_del(self._plan_slot_name(slot))

    def _deferred_tick(self) -> None:
        if self.deferred and self._connected() == 0:
            for name in ("witness_m", "witness_s", "contact_m"):
                if name in self.deferred:
                    self.policy[name] = self.deferred.pop(name)

    # ── the sites route (contract 5) ──

    def sites_frame(self) -> bytes | None:
        """The next frame of ``POST /api/game-master/sites``, or ``None`` when the loop is closed,
        a frame is in flight, or nothing is ready to send."""
        if not self.runtime or self.neg == "inert" or not self.sites_open or self.sites_inflight:
            return None
        if self.reopen_header:
            offset, rows, probe_seq = -1, [], 0
        elif not self.sites_started:
            offset, rows, probe_seq = 0, self.enumerated[:SITES_PER_FRAME], 0
        elif self.server_next is not None and 0 <= self.server_next < len(self.enumerated):
            offset, rows, probe_seq = self.server_next, self.enumerated[self.server_next:self.server_next + SITES_PER_FRAME], 0
        elif self.frame_queue:
            probe_seq, rows = self.frame_queue[0]
            offset = self.verdict_offset
        else:
            return None
        frame = {"version": 1, "instance": self.instance, "session_id": self.session_id, "terrain_id": self.terrain,
                 "scenario_id": self.scenario, "digest": self.digest if self.census_complete else 0,
                 "enumerated": len(self.enumerated), "offset": offset, "probe_seq": probe_seq,
                 "sites": [dict(row) for row in rows]}
        self._frame_sent = (offset, probe_seq, len(rows))
        self.sites_inflight = True
        self.sites_started = True
        self.reopen_header = False
        return _dumps(frame).encode("ascii")

    def apply_sites_reply(self, status: int, body: dict | None) -> None:
        """Consume the reply to the last sites frame. Any non-200 answer or a malformed reply
        closes the loop until the next full reply with ``sites: 1``."""
        if not self.sites_inflight:
            return
        self.sites_inflight = False
        sent_offset, sent_seq, sent_rows = getattr(self, "_frame_sent", (0, 0, 0))
        next_offset = body.get("next_offset") if isinstance(body, dict) else None
        probe_seq = body.get("probe_seq") if isinstance(body, dict) else None
        probes = body.get("probes") if isinstance(body, dict) else None
        valid = (status == 200 and type(next_offset) is int and -1 <= next_offset <= len(self.enumerated)
                 and type(probe_seq) is int and 0 <= probe_seq <= 2147483647 and isinstance(probes, list)
                 and len(probes) <= 24 and all(isinstance(p, dict) and all(type(p.get(k)) is str
                                                                           for k in ("site_id", "pos", "use", "r"))
                                               for p in probes))
        if not valid:
            self.sites_open = False
            return
        if sent_seq > 0 and self.frame_queue and self.frame_queue[0][0] == sent_seq:
            self.frame_queue.pop(0)
            self.verdict_offset += sent_rows
        self.server_next = next_offset
        if probes and probe_seq > 0:
            if probe_seq == self.last_batch + 1:
                rows, answered = [], set()
                for probe in probes:
                    verdict = self._answer_probe(probe, probe_seq)
                    if verdict is not None and (verdict.site_id, verdict.use) not in answered:
                        answered.add((verdict.site_id, verdict.use))   # one row per (site, use) (E6)
                        rows.append(verdict.wire())
                self.last_batch = probe_seq
                self.batches[probe_seq] = rows
                if rows:
                    self.frame_queue.append((probe_seq, rows))
            elif probe_seq <= self.last_batch and probe_seq in self.batches and \
                    all(seq != probe_seq for seq, _rows in self.frame_queue) and self.batches[probe_seq]:
                self.frame_queue.append((probe_seq, self.batches[probe_seq]))
        if self.sites_stop:
            self.sites_open = False
            self.sites_stop = False
            return
        if next_offset == -1 and not probes and not self.frame_queue:
            self.sites_open = False

    def _answer_probe(self, probe: dict, seq: int) -> _Verdict | None:
        site_id, use = probe["site_id"], probe["use"]
        if not re.fullmatch(r"[a-z0-9_]{3,40}", site_id) or use not in ("post", "hold", "vehicle", "waypoint") or \
                not re.fullmatch(r"-?[0-9]{1,6}(\.[0-9])?,-?[0-9]{1,6}(\.[0-9])?", probe["pos"]) or \
                not re.fullmatch(r"[0-9]{1,4}", probe["r"]):
            return None
        cached = self.verdicts.get((site_id, use))
        if cached is not None:
            return cached
        if self.new_probes >= PROBES_PER_SESSION:
            self.probes_refused += 1
            return None
        self.new_probes += 1
        x, z = (float(part) for part in probe["pos"].split(","))
        verdict = self._verdict(site_id, x, z, use, int(probe["r"]), seq)
        self.verdicts[(site_id, use)] = verdict
        return verdict

    # ── reports (contract 2, 3, 7) ──

    def report(self) -> tuple[str, bytes]:
        """(query string, SITREP body) of the next full report: the host report plus the
        envelopes of the current stage, shed to ``max_body`` (contract 7.2)."""
        flagged = self.runtime and self.neg != "inert"
        query = f"pickup_id={self.instance}&placeables_v1=1" + ("&core_runtime_v1=1" if flagged else "")
        self.last_report_flagged = flagged
        host = self._host_report()
        body = dict(host)
        if flagged:
            if self.stage == "full":
                self.full_reports += 1
                self.census_complete = True
                runtime, opening = self._pack_full(len(_dumps(host)))
                body["core_runtime"] = runtime
                if opening is not None:
                    body["core_opening"] = opening
            else:
                body["core_runtime"] = self._advert()
        self.reports += 1
        if self.stage_after_report and "core_opening" in body:
            self.stage = self.stage_after_report
            self.stage_after_report = ""
        return query, _dumps(body).encode("ascii")

    def _player_count(self) -> int:
        if self.creator == "hook" or (self.armed and not self.relay and self.runtime):
            return self._connected()
        return self.legacy_count

    def _host_report(self) -> dict:
        tod = self._tod()
        units = []
        for row in self.legacy.values():
            alive = row.alive_members()
            if row.group and alive:
                units.append({"unit_id": row.squad, "unit_type": "ussr_sentry_team" if row.force == "sentry_team"
                              else "ussr_fire_team", "faction": "USSR",
                              "position": [_round1(row.x), _round1(row.y), _round1(row.z)], "strength": len(alive),
                              "health_pct": round(sum(m.health for m in alive) / (100.0 * len(alive)), 3),
                              "current_order": "defend"})
        cx, cz = self._start()
        for index in range(int(self.options["squads"])):
            angle = math.radians(37 * index)
            units.append({"unit_id": f"squad_{100 + index}", "unit_type": "ussr_rifle_squad", "faction": "USSR",
                          "position": [_round1(cx + 1500 * math.sin(angle)), 50.0, _round1(cz + 1500 * math.cos(angle))],
                          "strength": 4, "health_pct": 1.0, "current_order": "patrol"})
        host = {"mission_id": "default", "mission_time_seconds": float(self.now), "player_count": self._player_count(),
                "mission_name": {"ai_war_everon": "AI War Everon", "relay_rush": "Relay Rush"}.get(self.scenario,
                                                                                                  "Conflict"),
                "objective": "", "current_weather": "Clear", "time_of_day": tod, "total_spawned_groups": len(units),
                "max_squads": 30, "squads_at_limit": False, "server_fps": float(self.fps), "enemy_units": units,
                "players": [{"id": pl.pid, "position": [_round1(pl.x), _height(self.terrain, pl.x, pl.z), _round1(pl.z)],
                             "faction": "US"} for pl in self._deployed()]}
        target = int(self.options["host_bytes"])
        if target > 0:
            samples = []
            host["terrain_samples"] = samples
            size = len(_dumps(host))
            index = 0
            while size < target and index < 256:
                x, z = _round1(cx + 37.0 * (index % 16)), _round1(cz + 41.0 * (index // 16))
                sample = {"position": [x, _height(self.terrain, x, z), z], "elevation": _height(self.terrain, x, z),
                          "terrain_type": "forest", "cover_density": 0.5}
                samples.append(sample)
                size += len(_dumps(sample)) + 1
                index += 1
            contacts = []
            while size < target and len(contacts) < 500:
                contact = {"contact_id": f"c{len(contacts)}", "confidence": 0.5, "seconds_since_seen": 30.0,
                           "unit_type": "infantry", "last_known_position": [_round1(cx), 50.0, _round1(cz)]}
                contacts.append(contact)
                size += len(_dumps(contact)) + 1
            if contacts:
                host["contacts"] = contacts
        return host

    def _tod(self) -> float:
        return _round1((9.5 + self.now / 3600.0) % 24.0)

    def _advert(self) -> dict:
        return {"version": 1, "session_id": self.session_id, "build": self.build, "terrain_id": self.terrain,
                "scenario_id": self.scenario, "host": self.host_label, "stage": "hello", "armed": self.armed,
                "capabilities": self.capabilities()}

    def _bases_now(self) -> list[dict]:
        if not self.facts_ready:
            return []
        return [{"site_id": b["site_id"], "owner": self.base_owner.get(b["site_id"], ""),
                 "spawn": bool(self.base_spawn.get(b["site_id"]))} for b in self.bases][:32]

    def _runtime_full(self, shed: int, bases: bool, limits: bool) -> dict:
        p = self.policy
        connected, deployed = self._connected(), self._deployed()
        counts = self._ledger_counts()
        limit, source = self._limit()
        runtime = {"version": 1, "session_id": self.session_id, "build": self.build, "terrain_id": self.terrain,
                   "scenario_id": self.scenario, "host": self.host_label, "stage": "full", "armed": self.armed,
                   "capabilities": self.capabilities(), "shed": shed}
        runtime["presence"] = {
            "phase": self.phase, "connected": _clamp(connected, 0, 256), "deployed": _clamp(len(deployed), 0, 256),
            "us": _clamp(len(deployed), 0, 256), "ussr": 0, "fia": 0, "phase_s": max(0, self.now - self.phase_since),
            "empty_s": max(0, self.now - self.empty_since) if connected == 0 and self.empty_since >= 0 else 0,
            "idle_s": max(0, self.now - self.idle_since) if connected > 0 and not deployed and self.idle_since >= 0 else 0,
            "near_hostile": self._near_hostile()}
        tod = self._tod()
        runtime["facts"] = {
            "ready": self.facts_ready, "draw_unknown": self.draw_unknown, "restored": self.restored,
            "history_incomplete": self.history_incomplete, "player_faction": "us", "post_faction": self.post_faction,
            "hq_us": self.hq_us, "hq_ussr": self.hq_ussr, "native": self._native_state(),
            "native_points": _clamp(len(self.native_points), 0, 1024), "tod_h": tod, "night": tod < 5.0 or tod >= 20.0,
            "weather": "clear"}
        if bases:
            runtime["bases"] = self._bases_now()
        line_post = self._line_post(counts)
        runtime["ledger"] = {
            "mode": p["ledger"], "limit": _clamp(limit, 0, 4096), "limit_source": source,
            "active": _clamp(counts["active"], 0, 4096), "evictions": _clamp(self.evictions, 0, 4096), "dormancy": True,
            "fps": _clamp(self.fps, 0, 1000), "census_age_s": self.now % 5, "total": _clamp(counts["total"], 0, 4096),
            "native": _clamp(counts["native"], 0, 4096), "scenario": _clamp(counts["scenario"], 0, 4096),
            "post": _clamp(counts["post"], 0, 4096), "command": _clamp(counts["command"], 0, 4096), "crew": 0,
            "placement": _clamp(counts["placement"], 0, 4096), "side_op": 0,
            "dormant": _clamp(counts["dormant"], 0, 4096), "reserved": _clamp(counts["reserved"], 0, 4096),
            "vehicles": _clamp(counts["vehicles"], 0, 4096), "line_post": _clamp(line_post, 0, 4096),
            "line_other": _clamp(int(0.9 * limit) - p["scenario_reserve"], 0, 4096),
            "reserve_native": _clamp(max(0, p["native_reserve"] - counts["native"]), 0, 4096),
            "reserve_scenario": _clamp(p["scenario_reserve"], 0, 4096), "denied_post": _clamp(self.denied_post, 0, 4096),
            "would_deny_command": 0, "would_deny_crew": 0, "would_deny_placement": 0}
        if limits:
            runtime["limits"] = {"max_rows": 24, "max_soldiers": 60, "max_waypoints": 6, "max_alternates": 2,
                                 "max_probes": 512, "max_zones": 64}
            runtime["forces"] = [{"force": force, "heads": self.heads[force]} for force in FORCE_ORDER
                                 if force in self.heads]
        return runtime

    def _report_rows(self) -> list[_Row]:
        rows = list(self.rows.values())
        names = set(self.rows)
        if self.takeover in ("pending", "observed"):
            rows += [r for r in self.legacy.values() if r.row not in names]
        rows += [w for w in self.withdrawn if w.group and w.row not in names]
        return rows

    def _post_row(self, row: _Row) -> dict:
        p = self.policy
        alive = row.alive_members()
        window = [t for t in row.restore_times if t > self.now - p["restore_window_s"]]
        state = row.state
        return {
            "row": row.row, "site_id": row.site, "alt": _clamp(row.alt, 0, 2), "tier": _clamp(row.tier, 0, 3),
            "role": row.role, "force": row.force, "state": state, "reason": "" if state == "ready" else row.reason,
            "alive": _clamp(len(alive), 0, 16), "staffed": _clamp(row.staffed(self.now, p["blood_ok"], p["bleed_s"]), 0, 16),
            "planned": _clamp(row.planned, 0, 16),
            "hp_min": _pct(min(m.health for m in alive)) if alive else -1,
            "hp_avg": _pct(sum(m.health for m in alive) / len(alive)) if alive else -1,
            "hp_30s": row.hp_30s, "blood_min": _pct(min(m.blood for m in alive)) if alive else -1,
            "bleeding": _clamp(sum(1 for m in alive if m.bleed_since >= 0), 0, 16),
            "incap": _clamp(sum(1 for m in alive if m.life == "INCAPACITATED"), 0, 16),
            "bleed_s": max([m.bleed_for(self.now) for m in alive] or [0]), "seed_s": row.seed_s,
            "unseen_losses": _clamp(row.unseen_losses, 0, 255), "attrition": self._attrition(row),
            "restores": _clamp(row.restores, 0, 255), "budget_left": _clamp(p["restore_budget"] - len(window), 0, 5),
            "next_restore_s": row.next_restore_s if row.state in ("lost", "restoring") else -1,
            "topups": _clamp(len([t for t in row.topup_times if t > self.now - TOPUP_WINDOW_S]), 0, 255),
            "latch": row.latch, "contact_s": row.contact_s, "clear_s": row.clear_s,
            "kills_player": _clamp(row.kills_player, 0, 16), "losses_other": _clamp(row.losses_other, 0, 16),
            "downs_near": _clamp(row.downs_near, 0, 255), "spawn_off_m": _clamp(row.off, 0, 40),
            "heals": _clamp(row.heals, 0, 255), "treated": _clamp(row.treated, 0, 255),
            "prop_m": _clamp(row.prop_m, -1, 999), "wp": row.wp}

    def _attention(self, row: _Row) -> bool:
        alive = row.alive_members()
        return bool(row.losses_group or row.treated or any(m.bleed_since >= 0 or m.life == "INCAPACITATED"
                                                             for m in alive))

    def _post_pages(self) -> tuple[list[_Row], list[_Row], list[_Row]]:
        """(every reported row, rows of live tiers, the other rows) in report order."""
        rows = self._report_rows()
        live_tier = max(0, self.tier_live)
        live = [r for r in rows if r.row in self.rows and r.tier <= live_tier]
        other = [r for r in rows if r not in live]
        return rows, live, other

    def _advance_posts(self, page: int) -> None:
        """After a report: the page of rows outside the live tiers moves on by the page size (3.2)."""
        rows, live, other = self._post_pages()
        if len(live) < page and other and len(rows) > page:
            self.posts_offset = (self.posts_offset % len(other) + page) % len(other)

    def _opening(self, page: int, outcomes: int, timeline: str, losses: int) -> dict:
        p = self.policy
        rows, live, other = self._post_pages()
        live_tier = max(0, self.tier_live)
        if page < p["post_rows"]:
            live.sort(key=lambda r: (not self._attention(r), r.row))
        chosen = live[:page]
        offset = 0
        if len(chosen) < page and other:
            offset = self.posts_offset % len(other)
            rotated = other[offset:] + other[:offset]
            chosen += rotated[:page - len(chosen)]
        dossier = sorted((r for r in self.rows.values() if r.unseen_losses > 0 or self._attrition(r) != "none"),
                         key=lambda r: max([x["seq"] for x in r.loss_ring] + [0]), reverse=True)[:4]
        loss_rows = sorted((x for r in dossier for x in r.loss_ring), key=lambda x: x["seq"])[-losses:] if losses else []
        if timeline == "full":
            points = [x for r in dossier for x in r.timeline][-TIMELINE_PER_REPORT:]
        elif timeline == "two":
            recent = [r for r in dossier if r.loss_ring or r.treated][:2]
            points = [x for r in recent for x in r.timeline][-TIMELINE_PER_REPORT:]
        else:
            points = []
        standing = list(reversed(self.tombstones))[:TOMBSTONES_MAX]
        live_rows = [r for r in self.rows.values() if r.tier <= live_tier]
        echo = {"policy_id": self.policy_id, "keeper": self.keeper}
        for name in POLICY_ECHO[1:-1]:
            echo[name] = p[name]
        echo["zones"] = len(self.zones)
        opening = {
            "version": 1, "session_id": self.session_id, "revision": self.revision, "ack": dict(self.ack),
            "policy": echo,
            "census": {"digest": self.digest if self.census_complete else 0, "enumerated": len(self.enumerated),
                       "verdicts": _clamp(len(self.verdicts), 0, 4096),
                       "usable": _clamp(sum(1 for v in self.verdicts.values() if v.usable), 0, 4096),
                       "pending": _clamp(sum(len(rows_) for _s, rows_ in self.frame_queue), 0, 4096),
                       "complete": self.census_complete},
            "plan": {"plan_id": self.plan["plan_id"] if self.plan else "",
                     "source": self.plan["source"] if self.plan else "none",
                     "us_hq": self.plan["us_hq"] if self.plan else "",
                     "objective_site": self.plan["objective_site"] if self.plan else "",
                     "rows": _clamp(len(self.rows), 0, 24), "tier_live": _clamp(max(0, self.tier_live), 0, 3),
                     "posts_live": len(live_rows), "posts_ready": sum(1 for r in live_rows if r.state == "ready")},
            "episode": {"seq": self.ep_seq, "state": self.ep_state, **self.ep, "closed": self.ep_closed},
            "store": self.store_state, "posts_total": len(rows), "posts_offset": offset,
            "posts": [self._post_row(r) for r in chosen],
            "outcome_seq": self.outcome_seq, "outcomes_dropped": self.dropped,
            "outcomes": [dict(o) for o in self.ring if o["seq"] > self.outcome_ack][:outcomes],
            "losses": [dict(x) for x in loss_rows], "timeline": [dict(x) for x in points],
            "tombstones": [{"site_id": t.site_id, "x": _round1(t.x), "z": _round1(t.z), "r": self._radius(t),
                            "episode": t.episode, "closes_since": self._closes_since(t),
                            "empty_since_close_s": t.empty_since_close} for t in standing]}
        opening["episode"]["foreign_near"] = _clamp(opening["episode"]["foreign_near"], 0, 255)
        if self.options["carryover"] and self.full_reports <= 3 and self.carry:
            opening["carry"] = [dict(row) for row in self.carry[:16]]
        return opening

    def _pack_full(self, host_len: int) -> tuple[dict, dict | None]:
        p = self.policy
        current = self._bases_now()
        forced = self.bases_last is None or current != self.bases_last or self.bases_age >= 9
        limits = self.want_facts or self.full_reports <= 2
        step = 7 if host_len > p["max_body"] else 0
        overhead_rt, overhead_op = len(',"core_runtime":'), len(',"core_opening":')
        page = p["post_rows"]
        while True:
            bases = not (step >= 1 and not forced)
            runtime = self._runtime_full(step, bases, limits)
            opening = None
            if step < 7:
                page = min(p["post_rows"] if step < 2 else 6 if step < 6 else 3, p["post_rows"])
                opening = self._opening(page, 8 if step < 3 else 4,
                                        "full" if step < 4 else "two" if step < 5 else "none", 8 if step < 5 else 2)
            size = host_len + overhead_rt + len(_dumps(runtime))
            if opening is not None:
                size += overhead_op + len(_dumps(opening))
            if size <= p["max_body"] or step >= 7:
                break
            step += 1
        if opening is not None:
            self._advance_posts(page)
        if "bases" in runtime:
            self.bases_last = current
            self.bases_age = 0
        else:
            self.bases_age += 1
        return runtime, opening

    # ── the read model ──

    def state(self) -> dict:
        """Phases, rows, latch, tombstones, budget and outcomes, plus negotiation and the episode."""
        p = self.policy
        counts = self._ledger_counts()
        rows = {}
        for row in self._report_rows():
            rows[row.row] = {
                "state": row.state, "reason": row.reason, "site_id": row.site, "alt": row.alt, "tier": row.tier,
                "force": row.force, "order": row.order, "source": row.source, "alive": len(row.alive_members()),
                "staffed": row.staffed(self.now, p["blood_ok"], p["bleed_s"]), "planned": row.planned,
                "latch": row.latch, "restores": row.restores,
                "budget_left": max(0, p["restore_budget"] - len([t for t in row.restore_times
                                                                 if t > self.now - p["restore_window_s"]])),
                "topups": len([t for t in row.topup_times if t > self.now - TOPUP_WINDOW_S]), "heals": row.heals,
                "treated": row.treated, "unseen_losses": row.unseen_losses, "attrition": self._attrition(row),
                "seed_s": row.seed_s, "wp": row.wp, "prop_m": row.prop_m, "x": _round1(row.x), "z": _round1(row.z),
                "transitions": list(row.transitions)}
        return {
            "t": self.now, "session_id": self.session_id, "negotiation": self.neg, "stage": self.stage,
            "armed": self.armed, "keeper": self.keeper, "marker": self._marker() is not None,
            "phase": self.phase, "phases": [list(item) for item in self.phase_history],
            "connected": self._connected(), "deployed": len(self._deployed()),
            "facts": {"ready": self.facts_ready, "hq_us": self.hq_us, "draw_unknown": self.draw_unknown,
                      "restored": self.restored, "history_incomplete": self.history_incomplete},
            "episode": {"seq": self.ep_seq, "state": self.ep_state, "closed": self.ep_closed, **self.ep},
            "plan": {"plan_id": self.plan["plan_id"] if self.plan else "",
                     "source": self.plan["source"] if self.plan else "none", "rows": len(self.rows),
                     "tier_live": self.tier_live},
            "rows": rows, "latch": {name: row["latch"] for name, row in rows.items()},
            "withdrawn": len([w for w in self.withdrawn if w.group]), "legacy_seeded": self.legacy_attempted,
            "world_seeded": self.world_seeded, "groups": self._groups(),
            "tombstones": [{"site_id": t.site_id, "x": _round1(t.x), "z": _round1(t.z), "r": self._radius(t),
                            "episode": t.episode, "closes_since": self._closes_since(t),
                            "empty_since_close_s": t.empty_since_close} for t in reversed(self.tombstones)],
            "budget": {**counts, "limit": self._limit()[0], "line_post": self._line_post(counts),
                       "denied_post": self.denied_post},
            "outcomes": {"seq": self.outcome_seq, "ack": self.outcome_ack, "dropped": self.dropped,
                         "ring": [dict(o) for o in self.ring]},
            "revision": self.revision, "ack": dict(self.ack), "policy": dict(p), "zones": len(self.zones),
            "census": {"digest": self.digest, "enumerated": len(self.enumerated), "verdicts": len(self.verdicts),
                       "usable": sum(1 for v in self.verdicts.values() if v.usable), "complete": self.census_complete,
                       "new_probes": self.new_probes, "refused": self.probes_refused},
            "store": self.store_state,
        }

    def log_lines(self, prefix: str = "") -> list[str]:
        return [line for _t, line in self.log if line.startswith(prefix)]


def transitions(core: FakeCore) -> dict[str, list[str]]:
    """Ordered post-state transitions of every reported row: the state sequence the qualification
    compares with the real Core's ``[GodMode:Keeper] post=...`` lines."""
    return {row.row: list(row.transitions) for row in core._report_rows()}


# ── A deterministic stand-in for the middleware (scripts and random runs only) ──

# Plan rows: (row, tier, beat, role, force, order, (site, x, z), alternates as (site, x, z) ...).
# Sites are atlas-style candidates of the design's examples; positions pass this model's validator.
DEFAULT_PLANS: dict[tuple[str, str], tuple[tuple, ...]] = {
    ("ai_war_everon", "us_north"): (
        ("r01", 0, "tripwire", "roadblock", "sentry_team", "defend", ("cand_1650_5723", 1650.1, 5722.7),
         ("cand_1721_5672", 1721.1, 5672.5)),
        ("r02", 0, "objective", "roadblock", "sentry_team", "defend", ("cand_2362_6156", 2362.2, 6156.4),
         ("cand_2216_5560", 2216.0, 5560.0)),
        ("r03", 0, "other_way", "roadblock", "sentry_team", "defend", ("cand_1970_5527", 1969.9, 5527.0),
         ("cand_2001_5862", 2001.0, 5862.0)),
        ("r04", 0, "tripwire", "roadblock", "sentry_team", "defend", ("cand_1760_6000", 1760.0, 6000.0),
         ("cand_1810_6080", 1810.0, 6080.0)),
        ("r05", 1, "depth", "roadblock", "sentry_team", "defend", ("cand_2516_5810", 2515.9, 5810.3)),
        ("r06", 1, "depth", "roadblock", "sentry_team", "defend", ("cand_2858_6274", 2857.6, 6274.5)),
        ("r07", 2, "depth", "guard_post", "fire_team", "defend", ("cand_2487_5390", 2487.4, 5390.3)),
        ("r08", 2, "depth", "reserve", "sentry_team", "defend", ("cand_2439_5438", 2439.4, 5438.1)),
        ("r09", 2, "depth", "roadblock", "at_team", "defend", ("cand_2438_6250", 2437.9, 6250.5)),
    ),
    ("ai_war_everon", "us_south"): (
        ("r01", 0, "tripwire", "roadblock", "sentry_team", "defend", ("cand_4687_3986", 4687.3, 3985.9)),
        ("r02", 0, "objective", "roadblock", "sentry_team", "defend", ("cand_4898_4567", 4897.5, 4566.7)),
        ("r03", 0, "other_way", "roadblock", "sentry_team", "defend", ("cand_5336_4600", 5336.0, 4600.0)),
        ("r04", 0, "other_way", "roadblock", "sentry_team", "defend", ("cand_5744_4357", 5743.8, 4357.0)),
        ("r05", 1, "depth", "roadblock", "sentry_team", "defend", ("cand_4219_4526", 4219.2, 4526.1)),
        ("r06", 1, "depth", "roadblock", "sentry_team", "defend", ("cand_6016_3392", 6016.0, 3392.0)),
        ("r07", 2, "depth", "guard_post", "fire_team", "defend", ("cand_4713_4950", 4713.1, 4949.5)),
        ("r08", 2, "depth", "reserve", "sentry_team", "defend", ("cand_3819_5436", 3819.1, 5436.2)),
        ("r09", 2, "depth", "roadblock", "sentry_team", "defend", ("cand_3955_4799", 3954.8, 4799.1)),
    ),
    ("relay_rush", "us_north"): (
        ("r01", 0, "tripwire", "roadblock", "sentry_team", "defend", ("cand_2362_6156", 2362.2, 6156.4)),
        ("r02", 0, "depth", "observation_post", "sentry_team", "defend", ("cand_2216_5560", 2216.0, 5560.0)),
        ("r03", 2, "depth", "roadblock", "sentry_team", "defend", ("cand_1970_5527", 1969.9, 5527.0)),
        ("r04", 2, "depth", "roadblock", "sentry_team", "defend", ("cand_1650_5723", 1650.1, 5722.7)),
    ),
    ("relay_rush", "us_south"): (
        ("r01", 0, "tripwire", "roadblock", "sentry_team", "defend", ("cand_5697_3973", 5696.9, 3972.5)),
        ("r02", 0, "depth", "roadblock", "sentry_team", "defend", ("cand_6111_4387", 6111.4, 4386.8)),
        ("r03", 2, "depth", "roadblock", "sentry_team", "defend", ("cand_3896_5200", 3896.0, 5200.0)),
        ("r04", 2, "depth", "roadblock", "sentry_team", "defend", ("cand_5864_4364", 5864.4, 4363.9)),
    ),
    ("conflict", "E"): (
        ("r01", 0, "other_way", "ambush", "sentry_team", "defend", ("amb_2229_797", 2228.8, 797.1)),
        ("r02", 0, "depth", "roadblock", "sentry_team", "defend", ("rb_1954_1461", 1953.7, 1461.4)),
        ("r03", 1, "depth", "ambush", "sentry_team", "defend", ("amb_2537_807", 2537.0, 807.0)),
        ("r04", 1, "depth", "ambush", "sentry_team", "defend", ("amb_2818_1167", 2817.7, 1166.6)),
    ),
    ("conflict", "W"): (
        ("r01", 0, "objective", "garrison", "sentry_team", "defend", ("obj_w_1496_2917", 1496.2, 2916.9)),
        ("r02", 0, "other_way", "roadblock", "sentry_team", "defend", ("rb_1853_3050", 1852.6, 3049.6)),
        ("r03", 1, "depth", "guard_post", "sentry_team", "defend", ("gp2_1715_2433", 1714.5, 2433.2)),
        ("r04", 1, "depth", "guard_post", "sentry_team", "defend", ("gp2_908_2223", 908.1, 2223.5)),
        ("r05", 1, "depth", "guard_post", "sentry_team", "defend", ("gp2_1530_2270", 1530.4, 2270.2)),
    ),
}

_HQ_DRAW = {(terrain, _base_id(us)): draw for terrain, draws in DRAWS.items() for draw, (us, _ussr) in draws.items()}


class LoopbackMiddleware:
    """A minimal, deterministic stand-in for the middleware so scripts run without a server:
    the hello, one policy per session, the census and probes for the plan's sites, one plan
    (and a re-dress plan after a ``redress`` close when given), and ``outcome_ack`` of every
    outcome seen. Modes: ``new``; ``old`` (v3.0.13: HTTP 200, no hello, no sync); ``off`` (the
    new middleware with the opening mode off: no hello); ``down`` (transport failure). It is
    not the real exchange: WP-M14's integration test drives the real middleware instead."""

    def __init__(self, *, mode: str = "new", policy: dict | None = None, keeper: str = "maintain",
                 plan: Iterable[tuple] | None = None, redress: Iterable[tuple] | None = None,
                 zones: Iterable[tuple] = ()) -> None:
        self.mode = mode
        self.overrides = dict(policy or {})
        self.keeper = keeper
        self.plan = tuple(plan) if plan is not None else None
        self.redress = tuple(redress) if redress is not None else None
        self.zones = [tuple(zone) for zone in zones]
        self.session = ""
        self.resolved: list[tuple[str, str, str]] = []
        self._reset()

    def _reset(self) -> None:
        self.census_rows = 0
        self.enumerated = -1
        self.verdicts: dict[tuple[str, str], dict] = {}
        self.asked: set[tuple[str, str]] = set()
        self.probe_seq = 0
        self.outbox: dict | None = None
        self.policy_sent = False
        self.plan_sent = False
        self.redressed: set[int] = set()
        self.ack_high = 0
        self.facts_seen = False
        self.scenario = ""
        self.draw = ""
        self.counter = 0

    def rearm(self) -> None:
        """Send the policy and the plan again (a roll-forward after a stand-down)."""
        self.policy_sent = False
        self.plan_sent = False
        self.outbox = None

    def _rows(self, which: str) -> tuple[tuple, ...]:
        if which == "redress" and self.redress is not None:
            return self.redress
        if self.plan is not None:
            return self.plan
        return DEFAULT_PLANS.get((self.scenario, self.draw), ())

    def _sites_wanted(self) -> list[tuple[str, float, float, str]]:
        wanted = []
        for which in ("plan", "redress"):
            for entry in self._rows(which):
                use = "vehicle" if entry[4] == "utility_light" else "post"
                for site, x, z in entry[6:]:
                    if (site, use) not in self.asked and all((w[0], w[3]) != (site, use) for w in wanted):
                        wanted.append((site, x, z, use))
        return wanted

    def reply(self, query: str, body: bytes) -> tuple[int, dict | None]:
        if self.mode == "down":
            return 0, None
        report = json.loads(body)
        batch = {"commands": [], "narrative_broadcast": "", "weather_command": "", "time_override": -1}
        flagged = f"{QUERY_FLAG}=1" in query.split("&")
        if self.mode != "new" or not flagged:
            return 200, batch
        batch[HELLO_KEY] = True
        runtime = report.get("core_runtime")
        if not isinstance(runtime, dict) or runtime.get("stage") != "full":
            return 200, batch
        if runtime["session_id"] != self.session:
            self.session = runtime["session_id"]
            self._reset()
        self.scenario = runtime["scenario_id"]
        facts = runtime.get("facts") or {}
        if facts.get("hq_us"):
            self.draw = _HQ_DRAW.get((runtime["terrain_id"], facts["hq_us"]), "")
        if runtime.get("forces") is not None:
            self.facts_seen = True
        opening = report.get("core_opening")
        if isinstance(opening, dict):
            seqs = [o["seq"] for o in opening.get("outcomes", [])]
            if seqs:
                self.ack_high = max(self.ack_high, max(seqs))
        need_sites = facts.get("ready", False) and (self.census_rows < self.enumerated or self.enumerated < 0
                                                    or bool(self._sites_wanted()))
        sync = {"version": 1, "session_id": self.session, "outcome_ack": self.ack_high,
                "want_facts": 0 if self.facts_seen else 1, "sites": 1 if need_sites else 0,
                "revision": 0, "operation_id": "", "action": "none"}
        extra: dict = {}
        if isinstance(opening, dict):
            self._resolve(opening)
            if self.outbox is None:
                self.outbox = self._next_operation(runtime, opening)
            if self.outbox is not None and opening["revision"] == self.outbox["revision"] - 1:
                sync.update(self.outbox["fields"])
                extra = self.outbox["extra"]
        batch[SYNC_KEY] = sync
        batch.update(extra)
        return 200, batch

    def _resolve(self, opening: dict) -> None:
        if self.outbox is None:
            return
        ack = opening["ack"]
        if ack["operation_id"] == self.outbox["operation_id"]:
            self.resolved.append((self.outbox["action"], ack["status"], ack["reason"]))
            self.outbox = None
        elif opening["revision"] >= self.outbox["revision"]:
            self.resolved.append((self.outbox["action"], "stale", ""))
            self.outbox = None

    def _operation(self, opening: dict, action: str, fields: dict, extra: dict) -> dict:
        self.counter += 1
        revision = opening["revision"] + 1
        operation_id = _hex32(self.session, revision, self.counter, action)
        sync = {"revision": revision, "operation_id": operation_id, "action": action, **fields}
        if action == "policy":
            sync["policy_id"] = operation_id
        return {"revision": revision, "operation_id": operation_id, "action": action, "fields": sync, "extra": extra}

    def _next_operation(self, runtime: dict, opening: dict) -> dict | None:
        facts = runtime.get("facts") or {}
        if not self.policy_sent:
            self.policy_sent = True
            policy = default_policy(self.scenario, self.keeper)
            policy.update(self.overrides)
            fields = {"policy_id": "", "keeper": self.keeper, "ledger": policy["ledger"]}
            for name, *_rest in POLICY_FIELDS:
                fields[name] = int(policy[name])
            fields["zones"] = len(self.zones)
            zones = [{"kind": kind, "pos": f"{x:.1f},{z:.1f}", "r": str(int(r))} for kind, x, z, r in self.zones]
            return self._operation(opening, "policy", fields, {ZONES_KEY: zones})
        if not facts.get("ready") or opening["policy"]["keeper"] not in ("maintain", "full"):
            return None
        presence = runtime["presence"]
        episode, plan = opening["episode"], opening["plan"]
        which = None
        if not self.plan_sent:
            which = "plan"
        elif episode["closed"] == "redress" and episode["state"] == "idle" and episode["seq"] not in self.redressed \
                and self.redress is not None:
            which = "redress"
        if which is None:
            return None
        phase = presence["phase"]
        if episode["state"] == "suspended" or not (phase == "empty" or (phase == "staging" and plan["source"] == "none"
                                                                         and self.scenario != "relay_rush")):
            return None
        rows = []
        for entry in self._rows(which):
            row, tier, beat, role, force, order = entry[:6]
            use = "vehicle" if force == "utility_light" else "post"
            usable = [site for site, _x, _z in entry[6:] if self.verdicts.get((site, use), {}).get("reason", "x") == ""]
            if any((site, use) not in self.verdicts for site, _x, _z in entry[6:]):
                return None   # wait for the verdicts
            if not usable or usable[0] != entry[6][0]:
                continue
            alts = usable[1:3]
            rows.append({"row": row, "tier": str(tier), "beat": beat, "role": role, "site_id": usable[0], "force": force,
                         "order": order, "alt1": alts[0] if alts else "", "alt2": alts[1] if len(alts) > 1 else "",
                         **{f"wp{i}": "" for i in range(1, 7)}})
        if not rows:
            return None
        heads = HEADS["fia" if self.scenario == "conflict" else "ussr"]
        if which == "plan":
            self.plan_sent = True
        else:
            self.redressed.add(episode["seq"])
        fields = {"plan_id": _hex32(self.session, "plan", self.counter), "census_digest": opening["census"]["digest"],
                  "us_hq": facts["hq_us"], "objective_site": "", "theme": "loopback_" + which,
                  "episode_kind": "opening" if which == "plan" else "redress", "rows": len(rows),
                  "soldiers": max(1, sum(heads.get(r["force"], 0) for r in rows))}
        return self._operation(opening, "plan", fields, {ROWS_KEY: rows})

    def sites(self, body: bytes) -> tuple[int, dict | None]:
        if self.mode != "new":
            return 404, None
        frame = json.loads(body)
        if frame.get("session_id") != self.session:
            return 409, None
        self.enumerated = frame["enumerated"]
        offset, seq = frame["offset"], frame["probe_seq"]
        keys = [(row["site_id"], row["use"] if seq > 0 else "") for row in frame["sites"]]
        if len(keys) != len(set(keys)):
            return 422, None
        if seq == 0 and offset >= 0 and offset == self.census_rows:
            self.census_rows += len(frame["sites"])
        elif seq > 0:
            for row in frame["sites"]:
                self.verdicts[(row["site_id"], row["use"])] = row
        next_offset = self.census_rows if self.census_rows < self.enumerated else -1
        probes = []
        if next_offset == -1:
            for site, x, z, use in self._sites_wanted()[:24]:
                self.asked.add((site, use))
                probes.append({"site_id": site, "pos": f"{x:.1f},{z:.1f}", "use": use, "r": "0"})
        if probes:
            self.probe_seq += 1
        return 200, {"next_offset": next_offset, "probe_seq": self.probe_seq if probes else 0, "probes": probes}


def exchange(core: FakeCore, middleware) -> None:
    """One report and its reply, then the sites loop until it has nothing to send."""
    query, body = core.report()
    status, reply = middleware.reply(query, body)
    core.apply_reply(status, reply)
    for _ in range(64):
        frame = core.sites_frame()
        if frame is None:
            break
        status, answer = middleware.sites(frame)
        core.apply_sites_reply(status, answer)


# ── Replaying scripts ──

def _expectation_problems(core: FakeCore, snap: dict, expect: dict) -> list[str]:
    problems = []

    def check(label, actual, wanted):
        if isinstance(wanted, (list, tuple)) and not isinstance(actual, (list, tuple)):
            if actual not in wanted:
                problems.append(f"{label}: {actual!r} not in {list(wanted)!r}")
        elif actual != wanted:
            problems.append(f"{label}: {actual!r} != {wanted!r}")

    simple = {"phase": snap["phase"], "stage": snap["stage"], "armed": snap["armed"], "negotiation": snap["negotiation"],
              "marker": snap["marker"], "source": snap["plan"]["source"], "episode": snap["episode"]["state"],
              "episode_closed": snap["episode"]["closed"], "episode_seq": snap["episode"]["seq"],
              "legacy_seeded": snap["legacy_seeded"], "world_seeded": snap["world_seeded"],
              "withdrawn": snap["withdrawn"], "groups": snap["groups"], "keeper": snap["keeper"],
              "draw_unknown": snap["facts"]["draw_unknown"], "restored": snap["facts"]["restored"],
              "tombstones": len(snap["tombstones"]), "revision": snap["revision"], "zones": snap["zones"]}
    known = set(simple) | {"rows", "reason", "site", "counts", "latch", "transitions", "transitions_exact", "log",
                           "no_log", "outcomes", "tombstone_r", "tier0_ready"}
    for key in sorted(set(expect) - known):
        problems.append(f"unknown expectation key {key!r}")
    for key, actual in simple.items():
        if key in expect:
            check(key, actual, expect[key])
    rows = snap["rows"]
    for name, wanted in expect.get("rows", {}).items():
        check(f"rows.{name}", rows.get(name, {}).get("state", "absent"), wanted)
    for name, wanted in expect.get("reason", {}).items():
        check(f"reason.{name}", rows.get(name, {}).get("reason", "absent"), wanted)
    for name, wanted in expect.get("site", {}).items():
        check(f"site.{name}", rows.get(name, {}).get("site_id", "absent"), wanted)
    for name, counts in expect.get("counts", {}).items():
        for field, wanted in counts.items():
            check(f"counts.{name}.{field}", rows.get(name, {}).get(field, "absent"), wanted)
    for name, letters in expect.get("latch", {}).items():
        actual = rows.get(name, {}).get("latch", "")
        if letters == "":
            check(f"latch.{name}", actual, "")
        elif any(letter not in actual for letter in letters):
            problems.append(f"latch.{name}: {actual!r} lacks {letters!r}")
    for name, wanted in expect.get("transitions", {}).items():
        actual = rows.get(name, {}).get("transitions", [])
        position = 0
        for state in actual:
            if position < len(wanted) and state == wanted[position]:
                position += 1
        if position < len(wanted):
            problems.append(f"transitions.{name}: {actual!r} does not contain {wanted!r} in order")
    for name, wanted in expect.get("transitions_exact", {}).items():
        check(f"transitions_exact.{name}", rows.get(name, {}).get("transitions", []), list(wanted))
    lines = core.log_lines()
    for text in expect.get("log", ()):
        if not any(text in line for line in lines):
            problems.append(f"log: no line contains {text!r}")
    for text in expect.get("no_log", ()):
        if any(text in line for line in lines):
            problems.append(f"no_log: a line contains {text!r}")
    emitted = [entry["result"] for entry in core.journal if entry["kind"] == "outcome"]
    for result in expect.get("outcomes", ()):
        if result not in emitted:
            problems.append(f"outcomes: {result!r} never emitted")
    if "tombstone_r" in expect:
        check("tombstone_r", [t["r"] for t in snap["tombstones"]], list(expect["tombstone_r"]))
    if expect.get("tier0_ready"):
        tier0 = {name: row for name, row in rows.items() if row["tier"] == 0 and row["source"] != "legacy"}
        if not tier0:
            problems.append("tier0_ready: no keeper rows")
        for name, row in tier0.items():
            if row["state"] != "ready":
                problems.append(f"tier0_ready: {name} is {row['state']}")
    return problems


def play(steps: Iterable[tuple], *, check: bool = True, cadence_s: int = 30) -> dict:
    """Replay one script: ``setup`` builds a FakeCore and a LoopbackMiddleware, ``tick`` advances
    time with a report exchange every ``cadence_s`` seconds, ``middleware`` changes the
    stand-in's mode or re-arms it, ``next_world`` starts the next world on the same profile,
    ``expect`` compares the state (raising ``ScriptMismatch`` when ``check``), every other step
    is a FakeCore event. Returns the cores, snapshots, mismatches and invariant violations."""
    core: FakeCore | None = None
    middleware: LoopbackMiddleware | None = None
    worlds: list[FakeCore] = []
    snapshots: list[dict] = []
    mismatches: list[str] = []
    for index, step in enumerate(steps):
        kind = step[0]
        args = dict(step[1]) if len(step) > 1 and step[1] else {}
        if kind == "setup":
            core = FakeCore(**deepcopy(args["core"]))
            middleware = LoopbackMiddleware(**args.get("middleware", {}))
            worlds.append(core)
        elif kind == "next_world":
            core = core.next_world(**args)
            worlds.append(core)
        elif kind == "middleware":
            if args.pop("rearm", False):
                middleware.rearm()
            for key, value in args.items():
                setattr(middleware, key, value)
        elif kind == "tick":
            for _ in range(int(args.get("n", 1))):
                core.tick(1)
                if core.now % cadence_s == 0:
                    exchange(core, middleware)
        elif kind == "exchange":
            exchange(core, middleware)
        elif kind == "expect":
            snap = core.state()
            snapshots.append({"step": index, "t": core.now, "state": snap})
            problems = _expectation_problems(core, snap, args)
            for problem in problems:
                mismatches.append(f"step {index} t={core.now}: {problem}")
            if problems and check:
                raise ScriptMismatch("; ".join(mismatches[-len(problems):]))
        else:
            core.event(kind, **args)
    return {"core": core, "worlds": worlds, "snapshots": snapshots, "mismatches": mismatches,
            "violations": check_invariants(worlds)}


def run_script(name: str, **kwargs) -> dict:
    """Replay ``SCRIPTS[name]``."""
    return play(SCRIPTS[name], **kwargs)


# ── Invariants (the design's property-test list), judged from the journal alone ──

_KEEPER_SPAWNS = ("seed", "restore", "rebuild", "topup", "stepup", "muster", "rematerialise")


def check_invariants(cores) -> list[str]:
    """Every invariant of the design's reference-model list, judged only from the action journal
    (the context recorded when each action happened). Returns the violations found."""
    if isinstance(cores, FakeCore):
        cores = [cores]
    violations: list[str] = []
    for world, core in enumerate(cores):
        topups: dict[tuple[str, int], int] = {}
        for entry in core.journal:
            kind, how, t = entry["kind"], entry.get("how"), entry["t"]
            where = f"world {world} t={t} {kind}/{how} row={entry.get('row')}"
            if kind == "spawn" and how in _KEEPER_SPAWNS:
                x, z = entry["x"], entry["z"]
                for sx, sz, radius in entry["stones"]:
                    if _dist(x, z, sx, sz) < radius:
                        violations.append(f"{where}: spawned inside a tombstone ({radius} m)")
                if entry["connected"] > 0:
                    for wx, wz, on_spawn in entry["watchers"]:
                        if _dist(wx, wz, x, z) < entry["popin_m"]:
                            exempt = on_spawn and entry["phase"] == "staging" and how in ("topup", "seed", "stepup") \
                                and min((_dist(x, z, a, b) for a, b in entry["spawns"]), default=1e9) >= entry["start_m"]
                            if not exempt:
                                violations.append(f"{where}: spawned within popin_m of a player or observer")
                if entry["deployed"] and (how != "muster" or entry["muster_s"] == 0):
                    violations.append(f"{where}: keeper spawn while a player is deployed")
                if how in ("restore", "rebuild", "rematerialise") and entry["deployed"]:
                    violations.append(f"{where}: restored while a player is deployed")
                if how in ("restore", "rebuild", "topup") and (entry["latch"] or entry["hurt"]):
                    violations.append(f"{where}: latched post restored or topped up")
                if how in ("restore", "rebuild") and entry["restores_in_window"] >= entry["restore_budget"]:
                    violations.append(f"{where}: restore beyond the budget")
                if how == "topup":
                    key = (entry["row"], entry["transition"])
                    topups[key] = topups.get(key, 0) + 1
                    if topups[key] > 1:
                        violations.append(f"{where}: second top-up in one transition")
                    if entry["topups_24h"] >= entry["topup_cap"]:
                        violations.append(f"{where}: top-up beyond the 24 h cap")
                if entry["withdrawn_standing"] > 0:
                    violations.append(f"{where}: keeper spawn while withdrawn groups still stand")
                if entry["groups_after"] > entry["plan_rows"] + entry.get("legacy_standing", 0):
                    violations.append(f"{where}: group count grew beyond the plan")
                if entry["scenario"] == "relay_rush" and entry["connected"] > 0:
                    violations.append(f"{where}: Relay Rush spawn while a player is connected")
                if entry.get("restored"):
                    violations.append(f"{where}: keeper spawn in a restored world")
            elif kind == "spawn" and how == "legacy":
                if entry["world_seeded_before"]:
                    violations.append(f"{where}: legacy seed after something was seeded")
            elif kind == "topup_treat":
                key = (entry["row"], entry["transition"])
                topups[key] = topups.get(key, 0) + 1
                if topups[key] > 1:
                    violations.append(f"{where}: second top-up in one transition")
                if entry["topups_24h"] >= entry["topup_cap"]:
                    violations.append(f"{where}: top-up beyond the 24 h cap")
                if entry["latch"] or entry["hurt"]:
                    violations.append(f"{where}: latched post topped up")
            elif kind == "treat":
                if entry["latch"] or entry["member_player_hurt"]:
                    violations.append(f"{where}: latched post or player-hurt member treated")
                if entry["eff_phase"] == "live":
                    violations.append(f"{where}: treated while live")
                if entry["scenario"] == "relay_rush" and entry["connected"] > 0:
                    violations.append(f"{where}: Relay Rush treatment while a player is connected")
            elif kind == "loss":
                if entry["member_player_hurt"] and entry["cause"] != "player":
                    violations.append(f"{where}: loss of a player-hurt member not classed player")
    return violations


# ── Random scripts for the property test ──

def random_script(seed: int, *, scenario: str = "ai_war_everon", draw: str | None = None, steps: int = 80,
                  marker: bool = False) -> list[tuple]:
    """A deterministic random event script (a ``setup`` step, then ``steps`` events and ticks)."""
    terrain = SCENARIO_TERRAIN[scenario]
    draw = draw or sorted(DRAWS[terrain])[_u64(seed, "draw") % 2]
    host = "relay" if scenario == "relay_rush" else "hook" if scenario == "conflict" else "component"
    rows = [entry[0] for entry in DEFAULT_PLANS[(scenario, draw)]] + ["a1", "a2"]
    us_key = DRAWS[terrain][draw][0]
    start = next((x, z) for key, x, _y, z, *_rest in _BASES[terrain] if key == us_key)
    script: list[tuple] = [("setup", {"core": {"terrain": terrain, "scenario": scenario, "draw": draw, "host": host,
                                               "seed": seed, "marker": marker},
                                      "middleware": {"policy": {"empty_s": 90, "redress_s": 600, "tombstone_s": 900,
                                                                "grace_s": 30}}}),
                           ("tick", {"n": 200})]
    weights = (("tick", 26), ("connect", 6), ("disconnect", 7), ("deploy", 5), ("undeploy", 4), ("move", 4),
               ("hurt", 5), ("bleed", 7), ("incap", 3), ("member_lost", 7), ("wipe", 4), ("dormant", 2),
               ("kill_switch", 2), ("stand_down", 1), ("observer", 2), ("rearm", 2), ("middleware", 2))
    total = sum(w for _k, w in weights)
    for index in range(steps):
        roll = _u64(seed, index, "kind") % total
        for kind, weight in weights:
            if roll < weight:
                break
            roll -= weight
        pick = _u64(seed, index, "arg")
        row = rows[pick % len(rows)]
        if kind == "tick":
            script.append(("tick", {"n": (1, 5, 30, 90, 150, 320, 700, 1300)[pick % 8]}))
        elif kind in ("connect",):
            script.append(("connect", {"observer": "spawn"} if pick % 4 == 0 else {}))
        elif kind in ("disconnect", "undeploy", "stand_down"):
            script.append((kind, {}))
        elif kind == "deploy":
            angle = math.radians(pick % 360)
            reach = (0, 300, 700, 1500, 2500)[(pick >> 9) % 5]
            script.append(("deploy", {"pos": (_round1(start[0] + reach * math.sin(angle)),
                                              _round1(start[1] + reach * math.cos(angle)))}))
        elif kind == "move":
            angle = math.radians(pick % 360)
            reach = (100, 400, 900, 1600)[(pick >> 9) % 4]
            script.append(("move", {"pos": (_round1(start[0] + reach * math.sin(angle)),
                                            _round1(start[1] + reach * math.cos(angle))),
                                    "vehicle": bool(pick & 1024)}))
        elif kind == "hurt":
            script.append(("hurt", {"row": row, "by_player": bool(pick & 1)}))
        elif kind == "bleed":
            script.append(("bleed", {"row": row, "member": (pick >> 3) % 2, "seconds": (pick >> 5) % 40}))
        elif kind == "incap":
            script.append(("incap", {"row": row, "member": (pick >> 3) % 2}))
        elif kind in ("member_lost", "wipe"):
            cause = ("self", "self", "player", "ai", "deleted", "unknown", "editor", "other")[(pick >> 4) % 8]
            bucket = (None, None, "none", "lt150", "lt800", "gt800")[(pick >> 8) % 6]
            script.append((kind, {"row": row, "cause": cause, "player_bucket": bucket}))
        elif kind == "dormant":
            script.append(("dormant", {"row": row, "back": None if pick & 1 else (pick >> 2) % 5}))
        elif kind == "kill_switch":
            script.append(("kill_switch", {"on": bool(pick & 1)}))
        elif kind == "observer":
            script.append(("observer", {"pos": "spawn" if pick & 1 else None}))
        elif kind == "rearm":
            script.append(("middleware", {"rearm": True}))
        else:
            script.append(("middleware", {"mode": ("new", "new", "down", "old")[pick % 4]}))
    script.append(("tick", {"n": 600}))
    return script


# ── Named scripts (replayed by WP-Q2 through the fixture addon) ──
#
# Each script is a list of steps ``(kind, args)``. ``setup`` names the world and the policy
# (timers shortened through ordinary wire policy, as the qualification does: empty_s 90,
# redress_s 600, tombstone_s 900, grace_s 30); ``tick`` waits; ``expect`` states what must hold
# then (``transitions`` lists post states that must appear in this order; ``log`` lists
# substrings of the design's ``[GodMode:...]`` lines that must be present). Every other step
# is an event; FIXTURE_COMMANDS maps it to the fixture command that replays it on the real Core.

FIXTURE_COMMANDS = {
    "member_lost": {"self": "kill:<row>", "other": "kill:<row>", "player": "kill_as_player:<row>",
                    "ai": "kill_as_ai:<row>", "deleted": "delete:<row>"},
    "wipe": {"self": "kill:<row>", "other": "kill:<row>", "player": "kill_as_player:<row>",
             "ai": "kill_as_ai:<row>", "deleted": "delete:<row>"},
    "hurt": {"True": "hurt_as_player:<row>", "False": "hurt:<row>"},
    "bleed": "bleed:<row>", "incap": "incap:<row>",
    "dormant": "dormant:<row> (DespawnMembers); the model's optional back=<n> stands for how many members the "
               "engine's SpawnMembers brings back, which the fixture does not control",
    "connect": "synthetic connected player (observer at the spawn point when observer is 'spawn')",
    "deploy": "synthetic deployed US player at pos (the US start when absent)", "move": "move the synthetic player",
    "undeploy": "synthetic player back to the deploy menu", "disconnect": "remove a synthetic player",
    "kill_switch": "create or delete $profile:godmode_keeper_off.txt", "foreign": "fixture attacker at metres from the row",
    "forget": "delete $profile:aiwar_plan_* (plans) or aiwar_keeper (marker)", "stand_down": "middleware stand_down operation",
    "match_end": "game mode end", "tick": "wait n seconds", "natives": "stock AI alive near players",
    "waves": "none: Relay Rush launches its own round waves once the synthetic player deploys (no fixture command)",
}

_SHORT = {"empty_s": 90, "redress_s": 600, "tombstone_s": 900, "grace_s": 30}
_READY4 = {"r01": "ready", "r02": "ready", "r03": "ready", "r04": "ready"}
_CYCLE = ["planned", "validating", "seeding", "settling", "ready"]


def _setup(scenario: str = "ai_war_everon", draw: str = "us_north", *, policy: dict | None = None,
           keeper: str = "maintain", plan=None, redress=None, zones=(), mode: str = "new", **core) -> tuple:
    terrain = SCENARIO_TERRAIN[scenario]
    host = "relay" if scenario == "relay_rush" else "hook" if scenario == "conflict" else "component"
    middleware = {"mode": mode, "policy": {**_SHORT, **(policy or {})}, "keeper": keeper}
    if plan is not None:
        middleware["plan"] = plan
    if redress is not None:
        middleware["redress"] = redress
    if zones:
        middleware["zones"] = list(zones)
    return ("setup", {"core": {"terrain": terrain, "scenario": scenario, "draw": draw, "host": host, **core},
                      "middleware": middleware})


def _ready(scenario: str = "ai_war_everon", draw: str = "us_north", rows: dict | None = None, **setup) -> list[tuple]:
    """Setup, negotiation, census, policy and plan, then the base layer ready on an empty server."""
    rows = rows or {"ai_war_everon": _READY4, "relay_rush": {"r01": "ready", "r02": "ready"},
                    "conflict": {"r01": "ready", "r02": "ready"}}[scenario]
    return [_setup(scenario, draw, **setup), ("tick", {"n": 240 if scenario != "relay_rush" else 330}),
            ("expect", {"phase": "empty", "stage": "full", "armed": True, "source": "wire", "rows": rows})]


def _plan_without(name: str, scenario: str = "ai_war_everon", draw: str = "us_north", replace: tuple | None = None):
    rows = [entry for entry in DEFAULT_PLANS[(scenario, draw)] if entry[0] != name]
    if replace is not None:
        rows.insert(0, replace)
    return tuple(sorted(rows, key=lambda entry: entry[0]))


_HALF_PLAN = (("r01", 0, "tripwire", "roadblock", "light_fire_team", "defend", ("cand_1650_5723", 1650.1, 5722.7)),
              ("r02", 0, "objective", "roadblock", "sentry_team", "defend", ("cand_2362_6156", 2362.2, 6156.4)),
              ("r03", 0, "other_way", "roadblock", "sentry_team", "defend", ("cand_1970_5527", 1969.9, 5527.0)))


def _build_scripts() -> dict[str, list[tuple]]:
    s: dict[str, list[tuple]] = {}
    restored_cycle = ["ready", "lost", "restoring", "seeding", "settling", "ready"]

    # Q4: a bleeding post is treated, a wiped post is restored on an empty server.
    s["q4_restore_on_empty"] = _ready() + [
        ("bleed", {"row": "r01", "member": 0, "seconds": 0}), ("tick", {"n": 50}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"treated": 1}},
                    "log": ["heal post=r01 member=0 kind=treat"]}),
        ("incap", {"row": "r01", "member": 1}), ("tick", {"n": 20}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"treated": 2}},
                    "log": ["heal post=r01 member=1 kind=treat"]}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 5}),
        ("expect", {"rows": {"r01": "restoring"}, "reason": {"r01": "backoff"}, "latch": {"r01": ""},
                    "log": ["loss post=r01 cause=self phase=empty"], "outcomes": ["lost_unseen"]}),
        ("tick", {"n": 110}), ("expect", {"rows": {"r01": "restoring"}, "counts": {"r01": {"restores": 0}}}),
        ("tick", {"n": 90}),
        ("expect", {"rows": {"r01": ["settling", "ready"]}, "counts": {"r01": {"restores": 1, "alive": 2}},
                    "log": ["restore post=r01 site=cand_1650_5723 reason=lost_unseen attempt=1 budget_left=2"]}),
        ("tick", {"n": 120}),
        ("expect", {"rows": _READY4, "counts": {"r01": {"staffed": 2, "planned": 2}},
                    "transitions": {"r01": _CYCLE + ["degraded", "ready", "degraded", "ready"] + restored_cycle[1:]},
                    "transitions_exact": {"r02": _CYCLE, "r03": _CYCLE, "r04": _CYCLE}}),
    ]

    # Q4 variants.
    s["q4_variant_delete"] = _ready() + [
        ("wipe", {"row": "r01", "cause": "deleted"}), ("tick", {"n": 300}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"restores": 1}},
                    "log": ["loss post=r01 cause=deleted", "restore post=r01"], "transitions": {"r01": restored_cycle}}),
    ]
    s["q4_variant_kill_as_ai"] = _ready() + [
        ("foreign", {"row": "r01", "metres": 200}), ("wipe", {"row": "r01", "cause": "ai", "faction": "us"}),
        ("tick", {"n": 200}),
        ("expect", {"rows": {"r01": "restoring"}, "reason": {"r01": "hostile_ai_near"},
                    "counts": {"r01": {"restores": 0}}, "log": ["loss post=r01 cause=ai"]}),
        ("foreign", {"row": "r01", "metres": -1}), ("tick", {"n": 90}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"restores": 1}}}),
    ]
    s["q4_variant_dormant"] = _ready() + [
        ("dormant", {"row": "r01"}), ("tick", {"n": 80}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"restores": 0, "unseen_losses": 0}},
                    "transitions": {"r01": ["ready", "parked", "settling", "ready"]}, "no_log": ["loss post=r01"]}),
    ]
    s["q4_variant_dormant_more"] = _ready() + [
        ("dormant", {"row": "r01", "back": 3}), ("tick", {"n": 600}),
        ("expect", {"rows": {"r01": "engaged"}, "counts": {"r01": {"alive": 2, "restores": 0}},
                    "transitions": {"r01": ["ready", "parked", "engaged"]}}),
    ]
    s["q4_variant_half_strength"] = _ready(plan=_HALF_PLAN, rows={"r01": "ready", "r02": "ready", "r03": "ready"}) + [
        ("member_lost", {"row": "r01", "cause": "self"}), ("member_lost", {"row": "r01", "cause": "self"}),
        ("tick", {"n": 60}), ("expect", {"rows": {"r01": "degraded"}, "counts": {"r01": {"alive": 2, "staffed": 2}}}),
        ("tick", {"n": 320}),
        ("expect", {"rows": {"r01": ["settling", "ready"]}, "counts": {"r01": {"restores": 1}},
                    "transitions": {"r01": ["ready", "degraded", "restoring", "seeding"]}}),
        ("tick", {"n": 60}), ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"alive": 4, "staffed": 4}}}),
    ]
    s["q4_variant_second_attrition"] = _ready() + [
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 300}),
        ("expect", {"rows": {"r01": "ready"}, "site": {"r01": "cand_1650_5723"}, "counts": {"r01": {"restores": 1}}}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 120}),
        ("expect", {"rows": {"r01": "ready"}, "site": {"r01": "cand_1721_5672"},
                    "log": ["hazard site=cand_1650_5723 events=2 next=cand_1721_5672"],
                    "transitions": {"r01": ["ready", "lost", "planned", "validating", "seeding", "ready"]}}),
    ]
    treat_cycle = [("bleed", {"row": "r01", "member": 0, "seconds": 0}), ("tick", {"n": 50})]
    s["q4_variant_treat_cap"] = _ready() + treat_cycle * 6 + [
        ("expect", {"counts": {"r01": {"treated": 6}}, "log": ["hold post=r01 reason=treat_cap"]}),
        ("bleed", {"row": "r01", "member": 0, "seconds": 0}), ("tick", {"n": 60}),
        ("expect", {"rows": {"r01": "degraded"}, "counts": {"r01": {"treated": 6}}}),
        # Half strength for 300 s with treatment exhausted is a rebuild, the second attrition event
        # at the site (the cap was the first): the row moves to its alternate instead.
        ("tick", {"n": 400}),
        ("expect", {"site": {"r01": "cand_1721_5672"}, "rows": {"r01": "ready"}, "counts": {"r01": {"restores": 0}},
                    "log": ["hazard site=cand_1650_5723 events=2 next=cand_1721_5672"]}),
    ]
    s["q4_variant_budget"] = _ready(policy={"restore_budget": 1}) + [
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 300}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"restores": 1, "budget_left": 0}}}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 120}),
        ("expect", {"rows": {"r01": "ready"}, "site": {"r01": "cand_1721_5672"}}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 30}),
        ("expect", {"rows": {"r01": "retired"}, "reason": {"r01": "budget_exhausted"},
                    "log": ["hold post=r01 reason=budget_exhausted"]}),
        ("tick", {"n": 3600}),
        ("expect", {"rows": {"r01": "retired"}, "counts": {"r01": {"restores": 1}}}),
    ]
    s["q4_variant_idempotence"] = _ready() + [
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 300}),
        ("expect", {"rows": {"r01": "ready"}, "counts": {"r01": {"restores": 1}}}),
        ("tick", {"n": 5400}),
        ("expect", {"rows": _READY4, "counts": {"r01": {"restores": 1}, "r02": {"restores": 0}}}),
    ]
    s["q4_variant_unattended"] = _ready() + [
        ("connect", {}), ("tick", {"n": 310}),
        ("expect", {"phase": "unattended", "episode": "idle"}),
        ("bleed", {"row": "r01", "member": 0, "seconds": 0}), ("tick", {"n": 50}),
        ("expect", {"counts": {"r01": {"treated": 1}}, "rows": {"r01": "ready"}}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 300}),
        ("expect", {"phase": "unattended", "rows": {"r01": "ready"}, "counts": {"r01": {"restores": 1}}}),
    ]
    variant_names = [name for name in s if name.startswith("q4_variant_")]
    s["q4_variants"] = [step for name in variant_names for step in s[name]]

    # Q5: a player-cleared post stays cleared; its tombstone shrinks and lifts.
    redress = _plan_without("r02", replace=("r02", 0, "objective", "roadblock", "sentry_team", "defend",
                                            ("cand_2216_5560", 2216.0, 5560.0)))
    s["q5_player_cleared"] = _ready(redress=redress) + [
        ("deploy", {}), ("tick", {"n": 5}), ("expect", {"phase": "live", "episode": "open"}),
        ("wipe", {"row": "r02", "cause": "player", "player_bucket": "lt150"}),
        ("wipe", {"row": "r03", "cause": "self"}), ("tick", {"n": 10}),
        ("expect", {"rows": {"r02": "cleared", "r03": "lost"}, "reason": {"r03": "players_present"},
                    "latch": {"r02": "K", "r03": ""}, "tombstones": 1, "tombstone_r": [300],
                    "log": ["loss post=r02 cause=player", "tombstone site=cand_2362_6156 r=300 episode=1 lifted=0"],
                    "outcomes": ["cleared"]}),
        ("tick", {"n": 300}), ("expect", {"rows": {"r02": "cleared", "r03": "lost"}, "counts": {"r03": {"restores": 0}}}),
        ("undeploy", {}), ("disconnect", {}), ("tick", {"n": 100}),
        ("expect", {"phase": "empty", "episode": "suspended", "rows": {"r02": "cleared", "r03": "lost"}}),
        ("tick", {"n": 640}),
        ("expect", {"episode": "idle", "episode_closed": "redress", "episode_seq": 2, "tombstone_r": [300],
                    "site": {"r02": "cand_2216_5560"}, "rows": {"r01": "ready", "r04": "ready"}}),
        ("tick", {"n": 90}), ("expect", {"rows": {"r02": "ready", "r03": "ready"}}),
        ("connect", {}), ("deploy", {}), ("tick", {"n": 30}), ("undeploy", {}), ("disconnect", {}),
        ("tick", {"n": 720}),
        ("expect", {"episode_seq": 3, "tombstone_r": [150]}),
        ("tick", {"n": 400}),
        ("expect", {"tombstones": 0, "log": ["tombstone site=cand_2362_6156 r=150 episode=1 lifted=1"]}),
    ]
    s["q5_variant_hurt_bleed"] = _ready() + [
        ("deploy", {}), ("tick", {"n": 5}),
        ("hurt", {"row": "r03", "by_player": True, "member": 0}), ("bleed", {"row": "r03", "member": 0, "seconds": 0}),
        ("tick", {"n": 5}), ("expect", {"rows": {"r03": "engaged"}, "latch": {"r03": "H"}, "tombstones": 1}),
        ("undeploy", {}), ("disconnect", {}), ("tick", {"n": 600}),
        ("expect", {"rows": {"r03": "engaged"}, "counts": {"r03": {"treated": 0, "heals": 0}}}),
        ("wipe", {"row": "r03", "cause": "self"}), ("tick", {"n": 600}),
        ("expect", {"rows": {"r03": "cleared"}, "latch": {"r03": "HK"}, "counts": {"r03": {"treated": 0, "restores": 0}},
                    "log": ["loss post=r03 cause=player"], "outcomes": ["cleared"]}),
    ]
    s["q5_variant_witness"] = _ready() + [
        ("deploy", {"pos": (2350.1, 5722.7)}), ("tick", {"n": 5}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 5}),
        ("expect", {"rows": {"r01": "lost_seen"}, "latch": {"r01": "W"}, "tombstones": 1}),
        ("undeploy", {}), ("disconnect", {}), ("tick", {"n": 600}),
        ("expect", {"rows": {"r01": "lost_seen"}, "counts": {"r01": {"restores": 0}}}),
    ]
    s["q5_variant_preload_witness"] = _ready() + [
        ("connect", {"observer": "spawn"}), ("tick", {"n": 5}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 5}),
        ("expect", {"phase": "staging", "rows": {"r01": "lost_seen"}, "latch": {"r01": "W"}}),
    ]
    s["q5_variant_far"] = _ready() + [
        ("deploy", {"pos": (1300.0, 7720.0)}), ("tick", {"n": 5}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 300}),
        ("expect", {"rows": {"r01": "lost"}, "reason": {"r01": "players_present"}, "latch": {"r01": ""},
                    "counts": {"r01": {"restores": 0}}}),
        ("undeploy", {}), ("disconnect", {}), ("tick", {"n": 300}),
        ("expect", {"phase": "empty", "episode": "suspended", "rows": {"r01": "lost"}}),
        ("tick", {"n": 700}),
        ("expect", {"episode_closed": "redress", "rows": {"r01": "ready"}, "counts": {"r01": {"restores": 1}}}),
    ]

    # Q6: the middleware down, stored and authored fallbacks, the draw never known, a restored world.
    down = [("middleware", {"mode": "down"})]
    s["q6_middleware_down"] = _ready() + down + [
        ("tick", {"n": 60}), ("bleed", {"row": "r01", "member": 0, "seconds": 0}), ("tick", {"n": 50}),
        ("expect", {"counts": {"r01": {"treated": 1}}, "stage": "full", "armed": True}),
        ("wipe", {"row": "r02", "cause": "self"}), ("tick", {"n": 300}),
        ("expect", {"rows": {"r02": "ready"}, "counts": {"r02": {"restores": 1}}, "armed": True}),
        ("next_world", {}), ("tick", {"n": 40}),
        ("expect", {"negotiation": "armed_start", "source": "stored", "legacy_seeded": False,
                    "log": ["plan id=", "source=stored"]}),
        ("tick", {"n": 80}), ("expect", {"rows": _READY4, "source": "stored"}),
    ]
    s["q6_authored"] = _ready() + down + [
        ("forget", {"what": "plans"}), ("next_world", {}), ("tick", {"n": 40}),
        ("expect", {"source": "authored", "legacy_seeded": False,
                    "rows": {"p1": ["seeding", "settling"], "p2": ["seeding", "settling", "validating"]}}),
        ("tick", {"n": 120}),
        ("expect", {"rows": {"p1": "ready", "p2": "ready", "p3": "ready"}}),
    ]
    s["q6_no_marker"] = _ready() + down + [
        ("forget", {"what": "marker"}), ("next_world", {}), ("tick", {"n": 60}),
        ("expect", {"negotiation": "dormant", "armed": False, "legacy_seeded": True, "source": "none",
                    "no_log": ["[GodMode:Keeper]"]}),
    ]
    s["q6_connect_in_grace"] = _ready() + down + [
        ("next_world", {}), ("tick", {"n": 5}), ("connect", {}), ("tick", {"n": 8}),
        ("expect", {"phase": "staging", "source": "stored", "rows": {"r01": ["seeding", "settling"]}}),
    ]
    s["q6_draw_unknown"] = _ready() + down + [
        ("next_world", {"facts_ready_s": None}), ("tick", {"n": 60}),
        ("expect", {"phase": "starting", "legacy_seeded": False, "source": "none"}),
        ("tick", {"n": 70}),
        ("expect", {"draw_unknown": True, "legacy_seeded": True, "source": "none", "phase": "starting"}),
    ]
    s["q6_restored_world"] = _ready() + down + [
        ("next_world", {"restored": True}), ("tick", {"n": 200}),
        ("expect", {"restored": True, "legacy_seeded": False, "world_seeded": False, "source": "none"}),
    ]

    # Q7: population scaling before the first deploy, nothing after it.
    s["q7_scaling"] = _ready() + [
        ("connect", {}), ("connect", {}), ("connect", {}), ("tick", {"n": 10}),
        ("expect", {"phase": "staging", "rows": {"r05": ["seeding", "settling"], "r06": ["seeding", "settling"],
                                                 "r07": "planned"}}),
        ("connect", {}), ("connect", {}), ("connect", {}), ("connect", {}), ("tick", {"n": 10}),
        ("expect", {"rows": {"r07": ["seeding", "settling"], "r08": ["seeding", "settling"],
                             "r09": ["seeding", "settling"]}}),
        ("deploy", {"player": 1}), ("tick", {"n": 30}), ("deploy", {"player": 2}), ("deploy", {"player": 3}),
        ("tick", {"n": 120}),
        ("expect", {"phase": "live", "episode": "open"}),
    ]
    s["q7_muster"] = _ready(policy={"muster_s": 90}) + [
        ("connect", {}), ("deploy", {"player": 1}), ("tick", {"n": 20}), ("connect", {}), ("connect", {}),
        ("deploy", {"player": 2}), ("deploy", {"player": 3}), ("tick", {"n": 60}),
        ("expect", {"phase": "live", "rows": {"r05": "planned", "r06": "planned"}}),
        ("tick", {"n": 20}),
        ("expect", {"rows": {"r05": ["seeding", "settling"], "r06": ["seeding", "settling", "validating", "planned"],
                             "r07": "planned"}}),
    ]

    # Q8: the utility vehicle (mode full).
    vehicle = DEFAULT_PLANS[("ai_war_everon", "us_north")][:4] + (
        ("v1", 0, "vehicle", "utility_vehicle", "utility_light", "park", ("park_1700_6150", 1700.0, 6150.0)),)
    s["q8_vehicle"] = _ready(keeper="full", plan=vehicle) + [
        ("expect", {"rows": {"v1": "blocked"}, "reason": {"v1": "no_vehicle"}, "no_log": ["seed post=v1"]}),
    ]
    s["q8_vehicle_missing"] = _ready(keeper="full", plan=vehicle, hq_vehicle=False) + [
        ("expect", {"rows": {"v1": "ready"}, "log": ["seed post=v1 site=park_1700_6150"]}),
    ]

    # Q9: Relay Rush is left alone while anyone is connected.
    zones = (("keep_clear", 2000.0, 6050.0, 150), ("keep_clear", 1650.1, 5722.7, 150))
    s["q9_relay_rush"] = _ready("relay_rush", zones=zones) + [
        ("expect", {"rows": {"r03": "planned"}, "zones": 2, "log": ["op action=policy rev=1 status=applied"]}),
        ("waves", {"soldiers": 24}), ("connect", {}), ("tick", {"n": 5}),
        ("bleed", {"row": "r01", "member": 0, "seconds": 0}), ("tick", {"n": 60}),
        ("expect", {"phase": "staging", "rows": {"r01": "degraded"}, "counts": {"r01": {"treated": 0}}}),
        ("wipe", {"row": "r02", "cause": "self"}), ("tick", {"n": 200}),
        ("expect", {"phase": "staging", "rows": {"r02": "lost"}, "counts": {"r02": {"restores": 0}},
                    "no_log": ["topup post="]}),
        ("disconnect", {}), ("tick", {"n": 20}),
        ("expect", {"phase": "cooldown", "rows": {"r01": "ready"}, "counts": {"r01": {"treated": 1}}}),
        ("tick", {"n": 300}),
        ("expect", {"phase": "empty", "rows": {"r02": "ready"}, "counts": {"r02": {"restores": 1}}}),
    ]
    s["q9_relay_grace"] = _ready("relay_rush") + [
        ("middleware", {"mode": "down"}), ("next_world", {}), ("tick", {"n": 5}), ("connect", {}), ("tick", {"n": 60}),
        ("expect", {"phase": "staging", "source": "stored", "rows": {"r01": "planned", "r02": "planned"},
                    "world_seeded": False}),
        ("disconnect", {}), ("tick", {"n": 200}),
        ("expect", {"phase": "empty", "rows": {"r01": ["settling", "ready"], "r02": ["settling", "ready"]}}),
    ]

    # Q10: Arland under the hook, both draws, natives in the ledger, a restored world.
    s["q10_arland"] = _ready("conflict", "E") + [
        ("natives", {"alive": 12}), ("tick", {"n": 30}),
        ("expect", {"rows": {"r01": "ready", "r02": "ready", "r03": "planned"}}),
    ]
    s["q10_arland_w"] = _ready("conflict", "W") + [
        ("expect", {"rows": {"r01": "ready", "r02": "ready"}}),
    ]
    s["q10_arland_restored"] = [_setup("conflict", "E", restored=True), ("tick", {"n": 240}),
                                ("expect", {"restored": True, "source": "none", "world_seeded": False})]

    # Q11: the connect-time top-up, once per transition, treatment before rebuild, the 24 h cap.
    s["q11_topup"] = _ready(policy={"restore_budget": 1}) + [
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 300}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 120}),
        ("wipe", {"row": "r01", "cause": "self"}), ("tick", {"n": 30}),
        ("expect", {"rows": {"r01": "retired"}, "reason": {"r01": "budget_exhausted"}}),
        ("hurt", {"row": "r04", "by_player": True}), ("wipe", {"row": "r04", "cause": "self"}), ("tick", {"n": 5}),
        ("expect", {"rows": {"r04": "cleared"}, "tombstones": 1}),
        ("bleed", {"row": "r02", "member": 0, "seconds": 0}), ("connect", {}), ("tick", {"n": 6}),
        ("expect", {"phase": "staging", "rows": {"r01": ["seeding", "settling"], "r02": "ready", "r04": "cleared"},
                    "counts": {"r01": {"topups": 1}, "r02": {"topups": 1, "treated": 1}},
                    "log": ["topup post=r01 site=cand_1721_5672 repair=rebuild count_24h=1",
                            "topup post=r02 site=cand_2362_6156 repair=treat count_24h=1"]}),
        ("tick", {"n": 60}), ("expect", {"counts": {"r01": {"topups": 1}}, "rows": {"r01": "ready"}}),
    ]
    cycle = [("disconnect", {}), ("tick", {"n": 100}), ("bleed", {"row": "r02", "member": 0, "seconds": 0}),
             ("connect", {}), ("tick", {"n": 5})]
    s["q11_topup"] += cycle * 5 + [
        ("expect", {"counts": {"r02": {"topups": 6}}}),
    ] + cycle + [
        ("expect", {"counts": {"r02": {"topups": 6}}, "log": ["hold post=r02 reason=topup_cap"]}),
    ]

    # Q12 and the idle-player case: hours of natural attrition, every base-layer row ready at the end.
    attrition: list[tuple] = []
    for hour in range(4):
        for quarter in range(4):
            row = ("r01", "r02", "r03", "r04")[(hour + quarter) % 4]
            attrition += [("bleed", {"row": row, "member": quarter % 2, "seconds": 0}), ("tick", {"n": 900})]
        attrition[-1] = ("tick", {"n": 450})
        attrition += [("wipe", {"row": ("r04", "r03", "r02", "r01")[hour], "cause": "self"}), ("tick", {"n": 450})]
    s["q12_soak"] = _ready() + attrition + [("tick", {"n": 1200}), ("expect", {"tier0_ready": True, "rows": _READY4})]
    s["idle_6h"] = _ready() + [("connect", {}), ("tick", {"n": 400}), ("expect", {"phase": "unattended"})] + \
        attrition + attrition[:len(attrition) // 2] + [("tick", {"n": 1500}),
                                                       ("expect", {"phase": "unattended", "tier0_ready": True})]

    # Q3 (WP-Q1) mixed pairings, kept here so the integration test can use them too.
    s["q3a_unnegotiated"] = [_setup(mode="old"), ("tick", {"n": 300}),
                             ("expect", {"negotiation": "dormant", "stage": "hello", "legacy_seeded": True,
                                         "armed": False, "marker": False, "no_log": ["[GodMode:Keeper]"]})]
    s["q3c_helloless_standdown"] = _ready() + [
        ("middleware", {"mode": "old"}), ("next_world", {}), ("tick", {"n": 31}),
        ("expect", {"negotiation": "armed_start", "source": "none", "legacy_seeded": False}),
        ("tick", {"n": 90}),
        ("expect", {"negotiation": "dormant", "armed": False, "marker": False, "legacy_seeded": True,
                    "source": "none", "log": ["standdown reason=helloless deleted=0"]}),
    ]
    # An armed start (the marker from the first world), the keeper seeds, then the kill file
    # appears with a deployed player near the Longhill authored origin: no legacy seed, ever.
    # Armed start meeting an old middleware: a connect while the stored-plan branch is suspended
    # ends the grace and the legacy gate decides (nobody deployed: the authored posts as 1.0.14).
    s["q3c_connect_while_suspended"] = _ready() + [
        ("middleware", {"mode": "old"}), ("next_world", {}), ("tick", {"n": 31}),
        ("expect", {"negotiation": "armed_start", "source": "none", "legacy_seeded": False}),
        ("connect", {}), ("tick", {"n": 2}),
        ("expect", {"phase": "staging", "source": "none", "legacy_seeded": True,
                    "log": ["start suspended by a hello-less reply; legacy gate decides"]}),
        ("tick", {"n": 90}),
        ("expect", {"negotiation": "dormant", "armed": False, "source": "none",
                    "log": ["standdown reason=helloless deleted=0"]}),
    ]
    # The same, but the middleware comes back with the player still connected: the legacy squads
    # stay for this world as observed legacy rows, the wire plan waits for the next empty phase.
    s["q3c_suspended_then_hello"] = _ready() + [
        ("middleware", {"mode": "old"}), ("next_world", {}), ("tick", {"n": 31}),
        ("connect", {}), ("tick", {"n": 2}),
        ("middleware", {"mode": "new"}), ("tick", {"n": 150}),
        ("expect", {"phase": "staging", "armed": True, "source": "wire", "legacy_seeded": True, "groups": 3,
                    "rows": {"a1": "legacy", "a2": "legacy", "a3": "legacy", "r01": "planned"},
                    "log": ["legacy kept for this world phase=staging"], "no_log": ["seed post=r01"]}),
        ("disconnect", {}), ("tick", {"n": 200}),
        ("expect", {"phase": "empty", "groups": 7, "rows": {"a1": "legacy", **_READY4}}),
    ]
    s["q3c_kill_after_seed"] = _ready() + [
        ("next_world", {}), ("tick", {"n": 240}),
        ("expect", {"negotiation": "armed", "source": "wire", "legacy_seeded": False, "rows": _READY4}),
        ("deploy", {"pos": (2120.0, 5460.0)}), ("tick", {"n": 5}), ("kill_switch", {"on": True}), ("tick", {"n": 70}),
        ("expect", {"negotiation": "inert", "stage": "none", "groups": 4, "withdrawn": 4, "legacy_seeded": False,
                    "log": ["standdown reason=killswitch deleted=0"]}),
        ("tick", {"n": 120}), ("expect", {"groups": 4, "legacy_seeded": False}),
    ]
    s["q3c_rollback_rollforward"] = _ready() + [
        ("stand_down", {}), ("tick", {"n": 5}),
        ("expect", {"armed": False, "withdrawn": 4, "groups": 4, "marker": False}),
        ("middleware", {"rearm": True}), ("tick", {"n": 120}),
        ("expect", {"armed": True, "withdrawn": 0, "groups": 4, "rows": _READY4}),
        ("kill_switch", {"on": True}), ("tick", {"n": 60}), ("kill_switch", {"on": False}), ("tick", {"n": 60}),
        ("middleware", {"rearm": True}), ("tick", {"n": 120}),
        ("expect", {"groups": 4, "withdrawn": 0, "rows": _READY4}),
    ]
    s["q3d_first_arming"] = [
        _setup(mode="old"), ("tick", {"n": 60}),
        ("wipe", {"row": "a1", "cause": "player", "player_bucket": "none"}), ("tick", {"n": 30}),
        ("middleware", {"mode": "new"}), ("tick", {"n": 120}),
        ("expect", {"armed": True, "tombstones": 1, "rows": {"r03": "blocked"}, "reason": {"r03": "tombstoned"},
                    "log": ["tombstone site=post_longhill_road r=300"]}),
    ]
    return s


SCRIPTS: dict[str, list[tuple]] = _build_scripts()

# The WP-Q2 scenario files and the scripts each is generated from.
SCRIPT_GROUPS: dict[str, list[str]] = {
    "q4_restore_on_empty": ["q4_restore_on_empty"],
    "q4_variants": [name for name in SCRIPTS if name.startswith("q4_variant_")],
    "q5_player_cleared": ["q5_player_cleared"] + [name for name in SCRIPTS if name.startswith("q5_variant_")],
    "q6_middleware_down": ["q6_middleware_down", "q6_authored", "q6_no_marker", "q6_connect_in_grace",
                           "q6_draw_unknown", "q6_restored_world"],
    "q7_scaling": ["q7_scaling", "q7_muster"],
    "q8_vehicle": ["q8_vehicle", "q8_vehicle_missing"],
    "q9_relay_rush": ["q9_relay_rush", "q9_relay_grace"],
    "q10_arland": ["q10_arland", "q10_arland_w", "q10_arland_restored"],
    "q11_topup": ["q11_topup"],
    "q12_soak": ["q12_soak", "idle_6h"],
}
