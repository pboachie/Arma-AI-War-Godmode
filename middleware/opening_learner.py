"""Opening learner: episode rewards, the theme-arm policy, site records, safeguards and the operator view.

The learner turns what Core 1.0.15 reports about each opening into statistics the planner reads
through ``LearnerView``. It never plans, spawns or talks to the game, and it never calls a model.

* **Reward** (``reward_terms``): one value per episode from Core's own window statistics, with
  engagement over planned soldiers, pacing from when a player set out, challenge from clears
  that need a K or H latch and from player deaths a keeper group caused, retention as a share of
  the window, the objective term, and the frame-rate and budget penalties. Bounces (under 300 s
  of populated time) score 0 at half weight. Contaminated, incomplete and empty episodes are no
  observation at all.
* **Level A** (theme arms): an arm is (flavour, axis, objective). Its mean is the static prior
  plus three shrunk factor effects (prior strength 4, pooled over bands below 8 plays, halved at
  64), marginalised over a count-only population prior per six-hour UTC bucket. The policy is a
  softmax with an evidence-scaled temperature and a bonus from an integer square-root table, an
  exploration floor of 0.15 / K, anti-collapse and no-repeat. ``pi`` is exact, in 1/1024.
* **Level B** (sites): per (draw, wire site, role) and per (draw, axis, 100 m chainage bin, role)
  saturating counters, and a reliability record per atlas site pooled across draws and
  scenarios, with injury seeds. Static game rejections quarantine a site while the census digest
  is unchanged; ``site_hazard`` or two consecutive injury seeds quarantine it for 20 episodes,
  then allow one probation use, and a second hazard holds until the atlas digest changes.
* **Safeguards**: a difficulty governor that only lowers tier budgets, operator bans, pins, a
  forced theme for the next episode, freeze and reset.
* **Persistence**: ``opening_state/learning-<terrain>-<scenario>.json`` and
  ``opening_state/frames-<terrain>-<scenario>.json`` through the server's atomic state writer.
  A missing file starts from priors; a corrupt or unknown-version file is never overwritten.
  Nothing persisted is a player identifier, a name or a position, and per-episode history carries
  no time of day.

Every number that reaches a decision is an integer in 1/1024 (``ONE``); floats appear only in
display values. Nothing here reads the clock, draws a random number or performs network I/O.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Mapping, Protocol, runtime_checkable

from opening_wire import POST_REASONS, PROBE_USES, STATIC_REASONS, WireRow, long_id

__all__ = [
    "LearnerView", "EpisodeSummary", "RewardTerms", "OpeningLearner", "LearnerError",
    "reward_terms", "exp2_fixed", "isqrt_fixed", "u64", "allocate", "arm_id", "arm_factors",
    "FLAVOURS", "REWARD_VERSION", "SCHEMA_VERSION", "ONE",
]

LOG = logging.getLogger("godmode.opening_learner")

# ── Fixed numbers (DESIGN.md 6.4 to 6.7) ──

ONE = 1024                       # fixed point: every decision value is an integer in 1/1024
SCHEMA_VERSION = 1
FRAMES_SCHEMA = 1
EXPORT_SCHEMA = 1
REWARD_VERSION = 1               # r = 0.30 E + 0.20 P + 0.20 C + 0.15 R + 0.15 O - Q (owner decision O5 defaults)
KIND_LEARNING = "aiwar.opening_learning"
KIND_FRAMES = "aiwar.opening_frames"
KIND_EXPORT = "aiwar.opening_export"
STATE_DIRNAME = "opening_state"
MODES = ("on", "frozen", "off")
SOURCES = ("rules", "model", "operator", "fallback")

REWARD_WEIGHTS = (30, 20, 20, 15, 15)      # E, P, C, R, O in hundredths
WINDOW_S = 900                   # the opening window after the first deploy
PACING_S = (45, 120, 480, 1200)  # 0 up to 45 s, rising to 1 at 120 s, 1 until 480 s, 0 at 1200 s
FLOW_GROUP = (1 * ONE, 5 * ONE // 2)       # flow 1 up to 1.0 downs per player, 0 at 2.5
FLOW_SOLO = (3 * ONE // 2, 3 * ONE)        # solo: 1 up to 1.5, 0 at 3.0
FPS_FLOOR = 22
Q_FPS = 20                       # hundredths
Q_PER_REFUSAL = 5
Q_REFUSAL_CAP = 20
BOUNCE_POPULATED_S = 300
OBJECTIVE_TERMS = {"completed": ONE, "progressed": ONE // 2}

PRIOR_N = 4                      # prior strength in plays
N_UNIT = 16                      # factor and arm plays are stored in 1/16
POOL_MIN_PLAYS = 8               # a band cell is used once it holds 8 plays
HALVE_AT_PLAYS = 64
BOUNCE_N = N_UNIT // 2           # a bounce is an observation at weight 0.5
FLOOR_HUNDREDTHS = 15            # exploration floor 0.15 / K
TAU = 128                        # 0.125
BONUS = 154                      # 0.15
COLLAPSE_WINDOW = 20
COLLAPSE_ON = 12                 # 60 % of the last 20 episodes
COLLAPSE_OFF = 10                # until the share falls below 50 %
MAX_ARMS = 16
M0_RANGE = (307, 717)            # static arm prior in [0.30, 0.70]
M0_STEP = 51                     # plus or minus 0.05 per feature

GOVERNOR_WINDOW = 10
GOVERNOR_MIN = 3
GOVERNOR_RECOVER = 10
GOVERNOR_FACTORS = (ONE, 768, 512)

HAZARD_EPISODES = 20
INJURY_RUN = 2
INJURY_BLOOD_PCT = 94            # outcomes carry no bleed time: blood at or below 94 % means a bleed of about a
                                 # minute or more (blood falls about 5.5 % a minute, EV/GUARD_LOSS_CAUSE.md 3.2)
CONTACT_BUCKETS = (120, 300, 600, 1200)    # then "later" and "never" (the Everon study's buckets)
PLATEAU_BUCKETS = (1, 2)         # 120 to 600 s: the buckets on the pacing plateau
UTC_BUCKET_S = 21600
NEVER = 65535
SAT = 65535                      # saturating 16-bit counters

HISTORY_MAX = 64
FRAMES_MAX = 256
SESSIONS_MAX = 64
FRAME_ARMS_MAX = 16
FRAME_ROWS_MAX = 24
FRAME_SLOTS_MAX = 2 * FRAME_ROWS_MAX     # a row can have a chainage-bin draw and a site draw
FRAME_CANDIDATES_MAX = 16
FRAME_ENTRIES_MAX = FRAME_SLOTS_MAX * FRAME_CANDIDATES_MAX
STORE_TARGET_BYTES = 400_000
STORE_LIMIT_BYTES = 900_000
FRAMES_LIMIT_BYTES = 900_000
JSON_SAFE = 1 << 53

FLAVOURS = ("screening_line", "defended_objective", "roaming_patrols", "ambush_country",
            "road_sentries", "watchers", "far_site_outskirts")
FACTOR_KINDS = ("flavour", "axis", "objective")
ROLES_GUARD = ("guard_post", "garrison", "reserve")
SEEDED_STATES = frozenset({"settling", "ready", "degraded", "engaged", "cleared", "lost_seen", "parked", "lost",
                           "restoring", "legacy"})
SEED_RESULTS = frozenset({"cleared", "lost_seen", "lost_unseen", "held"})
ROUTE_RESULTS = ("started", "completed", "failed", "expired")
_PACKAGE_SCENARIO = {"ai_war_everon": "everon"}

_CODE = re.compile(r"^[a-z0-9_]{1,40}$")
_SITE = re.compile(r"^[a-z0-9_]{3,40}$")
_ROW = re.compile(r"^[a-z][a-z0-9]{1,7}$")
_SESSION = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_REPLAY_SESSION = re.compile(r"core_(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|sim[0-9]{4,8}_[0-9]{4,8})")
_OPERATION = re.compile(r"^[0-9a-f]{32}$")
_DRAW = re.compile(r"^[A-Za-z0-9_]{1,24}$")
_FOLD_CUT = re.compile(r"_[0-9a-f]{5}$")
_PRIVATE_TEXT = re.compile(r"player|steam|uid|guid|identity|platform|name|position|coord|[0-9]{15}", re.I)
_SIGNATURE = re.compile(r"[a-zA-Z0-9_:-]{1,128}")
_EPISODE_KEY = re.compile(r"s[0-9a-f]{12}:[0-9]{1,10}:[a-z][a-z0-9]{1,7}")
_CLOSED_KEY = re.compile(r"s[0-9a-f]{12}:[0-9]{1,10}")
_HASHED_SESSION = re.compile(r"s[0-9a-f]{12}")
_ATLAS_KEY = re.compile(r"[A-Za-z0-9_.:-]{1,96}")
_BIN = re.compile(r"[A-Za-z0-9]{1,40}:[0-9]{1,5}")
def _safe_reason(value):
    # Known protocol codes are not personal data, even if their fixed spelling contains "player".
    return isinstance(value, str) and bool(value) and value in POST_REASONS


def _safe_text(value, pattern, *, empty=False):
    return isinstance(value, str) and ((empty and value == "") or
                                        (pattern.fullmatch(value) and not _PRIVATE_TEXT.search(value)))

# 2^(k/64) in 1/65536, k = 0..63 (exact to the nearest integer; a literal so every platform agrees).
EXP2_TABLE = (
    65536, 66250, 66971, 67700, 68438, 69183, 69936, 70698, 71468, 72246, 73032, 73828, 74632, 75444, 76266, 77096,
    77936, 78785, 79642, 80510, 81386, 82273, 83169, 84074, 84990, 85915, 86851, 87796, 88752, 89719, 90696, 91684,
    92682, 93691, 94711, 95743, 96785, 97839, 98905, 99982, 101070, 102171, 103283, 104408, 105545, 106694, 107856,
    109031, 110218, 111418, 112631, 113858, 115098, 116351, 117618, 118899, 120194, 121502, 122825, 124163, 125515,
    126882, 128263, 129660,
)
# sqrt(n) in 1/1024 for n = 0..1024 (integer square roots only; C3-m2).
ISQRT_TABLE = tuple(math.isqrt(n << 20) for n in range(1025))


class LearnerError(Exception):
    """An operator action the learner refuses. ``status`` is the HTTP status the server answers."""

    def __init__(self, status: int, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.status = status
        self.reason = reason


# ── Integer primitives ──

def exp2_fixed(x: int) -> int:
    """2^(x / 1024) in 1/65536 (65536 is 1.0): an integer shift plus a 64-entry table."""
    x = int(x)
    whole, frac = x >> 10, x & 1023
    value = EXP2_TABLE[frac >> 4]
    return value << whole if whole >= 0 else value >> -whole


def isqrt_fixed(n: int) -> int:
    """sqrt(n) in 1/1024 from the integer table (exact integer square root beyond it)."""
    n = max(0, int(n))
    return ISQRT_TABLE[n] if n < len(ISQRT_TABLE) else math.isqrt(n << 20)


def u64(*parts) -> int:
    """The house hashed uniform (DESIGN.md 3.8). The planner owns the sampling stream; this copy of the
    pinned formula serves the simulator and the evaluator when the planner is not importable."""
    return int.from_bytes(hashlib.blake2s(repr(parts).encode(), digest_size=8).digest(), "big")


def allocate(weights: Mapping[str, int], total: int = ONE) -> dict[str, int]:
    """Integers proportional to ``weights`` that sum to exactly ``total`` (largest remainder, ties by key)."""
    keys = sorted(weights)
    whole = sum(max(0, int(weights[k])) for k in keys)
    if not keys:
        return {}
    if whole <= 0:
        base = {k: total // len(keys) for k in keys}
        for k in keys[: total - sum(base.values())]:
            base[k] += 1
        return base
    out, rest = {}, []
    for k in keys:
        num = max(0, int(weights[k])) * total
        out[k] = num // whole
        rest.append((-(num % whole), k))
    for _, k in sorted(rest)[: total - sum(out.values())]:
        out[k] += 1
    return out


def _clamp(value: int, low: int, high: int) -> int:
    return low if value < low else high if value > high else value


def _sat(value: int) -> int:
    return _clamp(int(value), 0, SAT)


def _session_key(session_id: str) -> str:
    """Session ids are kept only as a short hash in the learning file (the schema guard forbids raw ids)."""
    return "s" + hashlib.blake2s(str(session_id).encode(), digest_size=6).hexdigest()


def _get(item, name: str, default=None):
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return default


# ── Arms ──

def arm_id(flavour: str, axis: str, objective: str = "") -> str:
    """The learner's arm id (WIRE_CONTRACT.md 4.4 ``theme``): ``<flavour>_<axis>`` plus ``_<objective>`` when one
    is given, as a site-id code of at most 40 characters (the contract examples are ``screening_line_lemoule``
    and ``screening_line_longhill``). Base and hold-zone prefixes are dropped from the objective; a longer id is
    cut with the shared fold suffix. A cut id cannot be split back, so the factors of every arm id travel
    separately (``arm_weights(..., factors=...)`` or the decision frame) and are kept with the arm record."""
    axis_code = re.sub(r"[^a-z0-9]", "", str(axis).lower())
    parts = [str(flavour).lower(), axis_code]
    obj = _objective_code(objective)
    if obj:
        parts.append(obj)
    return long_id("_".join(p for p in parts if p))


def _objective_code(objective: str) -> str:
    text = long_id(str(objective or "")) if objective else ""
    for prefix in ("base_", "obj_"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.strip("_")


def arm_factors(arm: str) -> tuple[str, str, str] | None:
    """Best-effort factors of an arm id made by ``arm_id``: the longest known flavour prefix, then the axis code
    (axis ids carry no underscore), then the objective code. ``None`` for a fold-cut or unrecognised id: such an
    arm keeps only its static prior unless its factors were registered."""
    if not isinstance(arm, str) or not _CODE.match(arm):
        return None
    if len(arm) == 40 and _FOLD_CUT.search(arm):
        return None
    for flavour in sorted(FLAVOURS, key=len, reverse=True):
        if arm.startswith(flavour + "_"):
            rest = arm[len(flavour) + 1:]
            axis, _, objective = rest.partition("_")
            if axis:
                return flavour, axis, objective
    return None


def _norm_factors(value) -> tuple[str, str, str] | None:
    if not isinstance(value, (tuple, list)) or not 1 <= len(value) <= 3:
        return None
    parts = [re.sub(r"[^a-z0-9_]", "", str(v).lower())[:40] for v in value] + ["", ""]
    flavour, axis, objective = parts[0], parts[1].replace("_", ""), parts[2]
    if not flavour or not all(_safe_text(p, _CODE, empty=True) for p in (flavour, axis, objective)):
        return None
    return flavour, axis, objective


# ── Episode summary and reward ──

@dataclass(frozen=True)
class EpisodeSummary:
    """One closed episode, built by the exchange from Core's window statistics (``core_opening.episode``), the
    final post rows of the live tiers, the decision that produced the plan and the middleware's own Director
    contamination check. ``posts`` holds ``opening_wire.PostRow`` values or mappings with the same keys (``beat``
    optional). ``propensity`` is the chosen arm's ``pi`` in 1/1024 (or -1). ``objective_state`` is
    ``completed``, ``progressed``, ``none`` or ``omitted`` (Relay Rush). ``utc_bucket`` (additive, 0 to 3, -1
    unknown) is the six-hour UTC bucket of the decision; when it is -1 the logged decision frame supplies it."""

    session_id: str
    seq: int
    terrain: str
    scenario: str
    draw: str
    theme: str
    propensity: object
    source: str
    first_deploy_s: int
    left_start_s: int
    band_peak: int
    peak_deployed: int
    window_s: int
    deployed_s: int
    populated_s: int
    player_downs: int
    downs_near: int
    posts: tuple = ()
    objective_state: str = "none"
    fps_min: int = -1
    budget_refusals: int = 0
    contaminated: bool = False
    incomplete: bool = False
    bounce: bool = False
    utc_bucket: int = -1
    closed: str = ""              # optional Core close reason, including withdrawn


@dataclass(frozen=True)
class RewardTerms:
    """Reward terms in 1/1024. ``objective`` is ``None`` when omitted (weights renormalised)."""

    observation: str                 # "episode" or "bounce"
    engagement: int
    pacing: int
    challenge: int
    retention: int
    objective: int | None
    penalty: int
    reward: int
    contacted_soldiers: int
    planned_soldiers: int
    first_contact_s: int

    def as_dict(self) -> dict:
        def f(v):
            return None if v is None else round(v / ONE, 4)
        return {"observation": self.observation, "reward": f(self.reward), "reward_1024": self.reward,
                "terms": {"E": f(self.engagement), "P": f(self.pacing), "C": f(self.challenge), "R": f(self.retention),
                          "O": f(self.objective), "Q": f(self.penalty)},
                "contacted_soldiers": self.contacted_soldiers, "planned_soldiers": self.planned_soldiers,
                "first_contact_s": self.first_contact_s, "reward_version": REWARD_VERSION}


def _deployed(summary: EpisodeSummary) -> bool:
    return _int(summary.first_deploy_s, -1) >= 0 and _int(summary.peak_deployed) > 0


def _post_seeded(post) -> bool:
    return _int(_get(post, "seed_s"), -1) >= 0 or _int(_get(post, "alive")) > 0 or _get(post, "state") in SEEDED_STATES


def _post_contact(post) -> int:
    return _int(_get(post, "contact_s"), -1)


def _post_cleared(post, cleared_rows: frozenset, window: int | None = None) -> bool:
    if _post_contact(post) < 0:
        return False
    latch = str(_get(post, "latch") or "")
    if "K" not in latch and "H" not in latch:
        return False                 # a clear needs a player kill or a player hurt (6.3)
    since_contact = _int(_get(post, "clear_s"), -1)
    if window is not None:
        # Core clear_s is measured from contact, not first deployment. An undated
        # terminal result alone cannot prove a clear happened inside this window.
        return 0 <= since_contact <= window - _post_contact(post) or _get(post, "row") in cleared_rows
    return (_get(post, "state") == "cleared" or since_contact >= 0
            or _get(post, "row") in cleared_rows)


def _pacing(t: int) -> int:
    a, b, c, d = PACING_S
    if t <= a or t >= d:
        return 0
    if t < b:
        return (t - a) * ONE // (b - a)
    if t <= c:
        return ONE
    return (d - t) * ONE // (d - c)


def _flow(downs_1024: int, solo: bool) -> int:
    full, zero = FLOW_SOLO if solo else FLOW_GROUP
    if downs_1024 <= full:
        return ONE
    if downs_1024 >= zero:
        return 0
    return (zero - downs_1024) * ONE // (zero - full)


def reward_terms(summary: EpisodeSummary, cleared_rows: frozenset = frozenset()) -> RewardTerms | None:
    """The reward of DESIGN.md 6.4 in 1/1024, or ``None`` when the episode is no observation (nobody deployed,
    contaminated, or incomplete). A bounce returns terms of 0 with ``observation`` ``bounce``. ``cleared_rows``
    are rows an outcome of this episode reported ``cleared``."""
    if not _deployed(summary) or summary.contaminated or summary.incomplete or summary.closed == "withdrawn":
        return None
    posts = tuple(summary.posts or ())
    populated = _int(summary.populated_s, -1)
    window = _clamp(_int(summary.window_s), 0, WINDOW_S)
    if populated < 0 or not window or _int(summary.deployed_s, -1) < 0 or _int(summary.player_downs, -1) < 0:
        return None
    if summary.bounce or 0 <= populated < BOUNCE_POPULATED_S:
        return RewardTerms("bounce", 0, 0, 0, 0, 0, 0, 0, 0, 0, -1)
    seeded = [p for p in posts if _post_seeded(p)]
    tier_live = max((_int(_get(p, "tier")) for p in seeded), default=0)
    live = [p for p in posts if _int(_get(p, "tier")) <= tier_live and _int(_get(p, "planned")) > 0]
    planned = sum(_int(_get(p, "planned")) for p in live)
    in_window = [p for p in live if _post_seeded(p) and 0 <= _post_contact(p) <= window]
    contacted_soldiers = sum(_int(_get(p, "planned")) for p in in_window)
    engagement = _clamp(contacted_soldiers * ONE // planned, 0, ONE) if planned > 0 else 0
    contacts = [_post_contact(p) for p in in_window]
    first = min(contacts) if contacts else -1
    if first >= 0:
        set_out = max(0, _int(summary.left_start_s, -1))
        pacing = _pacing(first - set_out)
    else:
        pacing = 0
    contacted = in_window
    if contacted:
        cleared = sum(1 for p in contacted if _post_cleared(p, cleared_rows, window))
        peak = max(1, _int(summary.peak_deployed))
        downs = max(0, _int(summary.player_downs)) * ONE // peak
        solo = _int(summary.band_peak, -1) <= 0 or peak <= 1
        challenge = cleared * ONE // len(contacted) * _flow(downs, solo) // ONE
    else:
        challenge = 0
    retention = _clamp(_int(summary.deployed_s) * ONE // window, 0, ONE)
    state = str(summary.objective_state or "none")
    objective = None if (state == "omitted" or summary.scenario == "relay_rush") else OBJECTIVE_TERMS.get(state, 0)
    fps = _int(summary.fps_min, -1)
    q100 = (Q_FPS if 0 <= fps < FPS_FLOOR else 0) + min(Q_REFUSAL_CAP, Q_PER_REFUSAL * max(0, _int(summary.budget_refusals)))
    penalty = q100 * ONE // 100
    we, wp, wc, wr, wo = REWARD_WEIGHTS
    if objective is None:
        num = we * engagement + wp * pacing + wc * challenge + wr * retention
        base = num // (we + wp + wc + wr)
    else:
        num = we * engagement + wp * pacing + wc * challenge + wr * retention + wo * objective
        base = num // (we + wp + wc + wr + wo)
    reward = _clamp(base - penalty, 0, ONE)
    return RewardTerms("episode", engagement, pacing, challenge, retention, objective, penalty, reward,
                       contacted_soldiers, planned, first)


# ── The read-only view (the planner's protocol) ──

@runtime_checkable
class LearnerView(Protocol):
    """What the planner reads. Every number is an integer in 1/1024; no float reaches a decision."""

    def arm_weights(self, arms: list[str], utc_bucket: int) -> dict[str, int]: ...
    def site_value(self, wire_id: str, role: str) -> int: ...
    def bin_value(self, axis: str, chainage_bin: int, role: str) -> int: ...
    def reliability(self, atlas_site: str) -> int: ...
    def quarantined(self, wire_id: str) -> bool: ...
    def last_used(self, wire_id: str) -> int: ...
    def last_tripwires(self) -> tuple[str, ...]: ...
    def last_contact_only(self) -> tuple[str, ...]: ...
    def budget_factor(self, band: int) -> int: ...


# ── State records ──
# Site and bin role records are lists: seeded (quarter seeds), contacted, cleared, kills_player, lost_unseen,
# restored, never_contacted, downs_near, then the six contact-time buckets (<120, <300, <600, <1200, later, never).
R_SEEDED, R_CONTACTED, R_CLEARED, R_KILLS, R_LOST, R_RESTORED, R_NEVER, R_DOWNS = range(8)
R_HIST = 8
ROLE_LEN = 14
# Reliability record: seeded_any, lost_unseen, site_hazard, injury_seeds, injury run, hazard level, quarantine
# until (episode clock), probation used, atlas digest prefix of a level 2 hazard.
L_SEEDED, L_LOST, L_HAZARD, L_INJURY, L_RUN, L_LEVEL, L_UNTIL, L_PROBATION, L_DIGEST = range(9)


def _empty_role() -> list:
    return [0] * ROLE_LEN


def _empty_draw() -> dict:
    return {"factors": {k: {} for k in FACTOR_KINDS}, "arms": {}, "recent": [], "collapse": "", "last_arm": "",
            "tripwires": [], "contact_only": [], "sites": {}, "bins": {}, "governor": {}}


def _empty_state(terrain: str, scenario: str) -> dict:
    return {"schema_version": SCHEMA_VERSION, "kind": KIND_LEARNING, "terrain": terrain, "scenario": scenario,
            "atlas_digest": "", "census_digest": 0, "reward_version": REWARD_VERSION, "generation": 0, "episodes": 0,
            "frozen": False, "forced_theme": "", "bans": [], "pins": [], "hw": {}, "closed": [], "hazard_keys": [],
            "operator_episodes": [], "draws": {}, "population": {}, "reliability": {}, "static_q": {}, "routes": {},
            "history": [], "store_pressure": False}


class _Context:
    """One (terrain, scenario) learning file and its frames file, loaded once."""

    def __init__(self, terrain: str, scenario: str) -> None:
        self.terrain = terrain
        self.scenario = scenario
        self.state = _empty_state(terrain, scenario)
        self.frames: list[dict] = []
        self.store = "ok"            # ok | corrupt | unavailable | off
        self.frames_store = "ok"
        self.dirty = False
        self.frames_dirty = False
        self.bytes = 0
        self.frames_bytes = 0
        self.factors_seen: dict[tuple[str, str], tuple[str, str, str]] = {}
        self.m0_seen: dict[tuple[str, str], int] = {}
        self.outcomes_by_episode: dict[tuple[str, int], dict[str, set]] = {}
        self.durable_hw: dict[str, int] = {}  # session key -> outcome mark of the last successful write

    def draw(self, draw: str) -> dict:
        draws = self.state["draws"]
        if draw not in draws:
            draws[draw] = _empty_draw()
        return draws[draw]


class _View:
    """``LearnerView`` for one (terrain, scenario, draw). Reads live state under the learner's lock."""

    def __init__(self, learner: "OpeningLearner", terrain: str, scenario: str, draw: str) -> None:
        self._learner = learner
        self.terrain = terrain
        self.scenario = scenario
        self.draw = draw

    # Level A ----------------------------------------------------------------
    def arm_weights(self, arms: list[str], utc_bucket: int, *, factors: Mapping[str, object] | None = None,
                    priors: Mapping[str, int] | None = None) -> dict[str, int]:
        """``pi(a)`` in 1/1024 for every eligible arm, summing to exactly 1024: floor included, the previous
        arm removed when another is eligible, a forced theme taking all of it. ``factors`` (arm id to
        (flavour, axis, objective)) and ``priors`` (arm id to ``m0`` in 1/1024) are optional planner inputs."""
        table = self._learner._arm_table(self.terrain, self.scenario, self.draw, arms, utc_bucket,
                                         factors=factors, priors=priors)
        return {row["arm"]: row["pi"] for row in table}

    def arm_table(self, arms: list[str], utc_bucket: int, *, factors: Mapping[str, object] | None = None,
                  priors: Mapping[str, int] | None = None) -> list[dict]:
        """Additive: ``[{arm, score, pi, m0, plays}]`` sorted by arm id, the integer record a decision frame logs."""
        return self._learner._arm_table(self.terrain, self.scenario, self.draw, arms, utc_bucket,
                                        factors=factors, priors=priors)

    # Level B ----------------------------------------------------------------
    def site_value(self, wire_id: str, role: str) -> int:
        return self._learner._site_value(self.terrain, self.scenario, self.draw, wire_id, role)

    def bin_value(self, axis: str, chainage_bin: int, role: str) -> int:
        return self._learner._bin_value(self.terrain, self.scenario, self.draw, axis, chainage_bin, role)

    def reliability(self, atlas_site: str) -> int:
        return self._learner._reliability(self.terrain, atlas_site)

    def quarantined(self, wire_id: str) -> bool:
        return bool(self._learner._quarantine(self.terrain, self.scenario, wire_id, "post"))

    def quarantined_for(self, wire_id: str, use: str) -> str:
        """Additive: the quarantine reason for one probe use (``post``, ``hold``, ``vehicle``, ``waypoint``), or ''."""
        return self._learner._quarantine(self.terrain, self.scenario, wire_id, use)

    def last_used(self, wire_id: str) -> int:
        """Closed episodes of this context since the site was last used (1 for the previous episode); 65535 never."""
        return self._learner._since(self.terrain, self.scenario, self.draw, "sites", wire_id)

    def bin_last_used(self, axis: str, chainage_bin: int) -> int:
        """Additive: as ``last_used`` for an (axis, 100 m chainage bin) record."""
        return self._learner._since(self.terrain, self.scenario, self.draw, "bins", _bin_key(axis, chainage_bin))

    def last_tripwires(self) -> tuple[str, ...]:
        """Tripwire sites of the last (up to) two closed episodes with a deploy, most recent first."""
        return self._learner._draw_list(self.terrain, self.scenario, self.draw, "tripwires")

    def last_contact_only(self) -> tuple[str, ...]:
        """Sites whose posts carried only a C latch in the previous closed episode (freshness 0 for them)."""
        return self._learner._draw_list(self.terrain, self.scenario, self.draw, "contact_only")

    def budget_factor(self, band: int) -> int:
        return self._learner._budget_factor(self.terrain, self.scenario, self.draw, band)

    # Operator controls ----------------------------------------------------------
    def bans(self) -> tuple[str, ...]:
        return self._learner._operator_list(self.terrain, self.scenario, "bans")

    def pins(self) -> tuple[str, ...]:
        return self._learner._operator_list(self.terrain, self.scenario, "pins")

    def forced_theme(self) -> str:
        return self._learner._forced(self.terrain, self.scenario)


def _bin_key(axis: str, chainage_bin: int) -> str:
    return f"{re.sub(r'[^A-Za-z0-9]', '', str(axis))}:{int(chainage_bin)}"


# ── The learner ──

class OpeningLearner:
    """All learning state of one middleware process (each game has its own process and volume).

    ``read_json`` and ``write_json`` have the shape of the server's ``_read_state_json`` and
    ``_write_state_json``: read raises ``FileNotFoundError`` for a missing file and ``ValueError`` or
    ``OSError`` for a broken one; write returns False (or raises ``OSError``) when it cannot store.
    ``state_dir`` is ``GODMODE_STATE_DIR`` (files go to its ``opening_state`` subdirectory; a directory already
    named ``opening_state`` is used as it is). ``mode``: ``on`` learns; ``frozen`` keeps every reward, arm and site
    statistic fixed while the safety records (static and hazard quarantines, pooled reliability, the governor)
    keep updating, because those only ever remove risk; ``off`` plans from priors only, reads and writes nothing.
    Methods are called under the server's state lock; an internal lock makes them safe on their own too.
    """

    def __init__(self, state_dir: Path, read_json: Callable, write_json: Callable, *,
                 mode: Literal["on", "frozen", "off"], atlas_loader: Callable | None = None) -> None:
        if mode not in MODES:
            raise ValueError("Learning mode must be on, frozen or off")
        state_dir = Path(state_dir)
        self._dir = state_dir if state_dir.name == STATE_DIRNAME else state_dir / STATE_DIRNAME
        self._read = read_json
        self._write = write_json
        self.mode = mode
        if atlas_loader is None:
            from terrain_atlas import load_atlas as atlas_loader
        self._atlas_loader = atlas_loader
        self._contexts: dict[tuple[str, str], _Context] = {}
        self._sessions: dict[str, tuple[str, str, str]] = {}      # session key -> (terrain, scenario, draw)
        self._current: tuple[str, str] | None = None
        self._probed: set[tuple[str, str]] = set()
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ files
    def _path(self, prefix: str, terrain: str, scenario: str) -> Path:
        return self._dir / f"{prefix}-{terrain}-{scenario}.json"

    def _atlas(self, terrain: str):
        try:
            return self._atlas_loader(terrain)
        except Exception:                                    # a broken atlas is reported by its owner
            return None

    def _context(self, terrain: str, scenario: str) -> _Context:
        if not (_safe_text(terrain, _CODE) and _safe_text(scenario, _CODE)):
            raise LearnerError(400, "bad_context", "Terrain and scenario must be codes")
        key = (terrain, scenario)
        ctx = self._contexts.get(key)
        if ctx is None:
            ctx = _Context(terrain, scenario)
            if self.mode == "off":
                ctx.store = ctx.frames_store = "off"
            else:
                self._load(ctx)
                if not ctx.state["atlas_digest"]:
                    atlas = self._atlas(terrain)
                    ctx.state["atlas_digest"] = str(atlas.digest) if atlas is not None else ""
            self._contexts[key] = ctx
            self._probed.add(key)
        self._current = key
        return ctx

    def _load(self, ctx: _Context) -> None:
        path = self._path("learning", ctx.terrain, ctx.scenario)
        try:
            data = self._read(path)
            state = self._validate_state(data, ctx.terrain, ctx.scenario)
        except FileNotFoundError:
            state = None
        except (ValueError, OSError, RecursionError, TypeError, KeyError, AttributeError, IndexError) as exc:
            LOG.warning("Opening learning file is unreadable; running from priors and leaving it untouched (%s)",
                        type(exc).__name__)
            ctx.store = "corrupt"
            state = None
        if state is not None:
            ctx.state = state
            ctx.bytes = _size(state)
            ctx.durable_hw = dict(state["hw"])
            self._prune_unknown_sites(ctx)
        fpath = self._path("frames", ctx.terrain, ctx.scenario)
        try:
            ctx.frames = _decode_frames(self._read(fpath), ctx.terrain, ctx.scenario)
            ctx.frames_bytes = _size(_encode_frames(ctx.frames, ctx.terrain, ctx.scenario))
        except FileNotFoundError:
            ctx.frames = []
        except (ValueError, OSError, RecursionError, TypeError, KeyError, AttributeError, IndexError):
            LOG.warning("Opening decision frames file is unreadable; leaving it untouched")
            ctx.frames_store = "corrupt"
            ctx.frames = []

    @staticmethod
    def _validate_state(data, terrain: str, scenario: str) -> dict:
        if not isinstance(data, dict) or data.get("kind") != KIND_LEARNING:
            raise ValueError("Not a learning file")
        if type(data.get("schema_version")) is not int or data["schema_version"] != SCHEMA_VERSION:
            raise ValueError("Unknown learning schema")
        if data.get("terrain") != terrain or data.get("scenario") != scenario:
            raise ValueError("Learning file of another context")
        state = _empty_state(terrain, scenario)
        _need(data.keys() <= state.keys(), "top-level fields")
        for key, value in data.items():
            _need(type(value) is type(state[key]), key)
            state[key] = value
        for draw, rec in list(state["draws"].items()):
            if not isinstance(rec, dict) or not isinstance(draw, str) or not _DRAW.fullmatch(draw):
                raise ValueError("Bad draw record")
            full = _empty_draw()
            _need(rec.keys() <= full.keys(), "draw fields")
            for key, value in rec.items():
                _need(type(value) is type(full[key]), key)
                full[key] = value
            for kind in FACTOR_KINDS:
                full["factors"].setdefault(kind, {})
            state["draws"][draw] = full
        _check_state(state)
        if state["reward_version"] != REWARD_VERSION:
            # A new reward generation: keep site, bin, reliability and route records (they are not rewards),
            # start the arm statistics again.
            state["generation"] = int(state["generation"]) + 1
            state["reward_version"] = REWARD_VERSION
            for rec in state["draws"].values():
                rec["factors"] = {k: {} for k in FACTOR_KINDS}
                rec["arms"] = {}
                rec["recent"] = []
                rec["collapse"] = ""
        return state

    def _prune_unknown_sites(self, ctx: _Context) -> None:
        """Records whose site is not in the current atlas are dropped at load; a changed atlas lifts the
        hazard quarantines that were held until the atlas digest changes."""
        atlas = self._atlas(ctx.terrain)
        if atlas is None:
            return
        state = ctx.state
        for rec in state["draws"].values():
            for wire in [w for w in rec["sites"] if atlas.by_wire_id(w) is None]:
                del rec["sites"][wire]
        for atlas_id in [a for a in state["reliability"] if atlas.site(a) is None and atlas.by_wire_id(a) is None]:
            del state["reliability"][atlas_id]
        digest = str(atlas.digest)
        if state.get("atlas_digest") and state["atlas_digest"] != digest:
            for rec in state["reliability"].values():
                if rec[L_LEVEL] >= 2:
                    rec[L_LEVEL], rec[L_UNTIL], rec[L_PROBATION], rec[L_DIGEST] = 0, 0, 0, ""
        state["atlas_digest"] = digest

    def _save(self, ctx: _Context) -> bool:
        """Write the learning file. True when it is durable; never overwrites a file that could not be parsed."""
        if ctx.store in ("off", "corrupt"):
            return False
        state = ctx.state
        size = _size(state)
        if size >= STORE_LIMIT_BYTES:
            self._relieve(ctx)
            size = _size(state)
        try:
            ok = size < STORE_LIMIT_BYTES and bool(self._write(self._path("learning", ctx.terrain, ctx.scenario), state))
        except (OSError, ValueError, TypeError):
            ok = False
        ctx.store = "ok" if ok else "unavailable"
        ctx.bytes = size
        ctx.dirty = not ok
        if ok:
            ctx.durable_hw = dict(state["hw"])      # the file now holds every row these marks cover
        if not ok:
            LOG.warning("Opening learning store unavailable; the change stays in memory")
        return ok

    def _save_frames(self, ctx: _Context) -> bool:
        if ctx.frames_store in ("off", "corrupt"):
            return False
        doc = _encode_frames(ctx.frames, ctx.terrain, ctx.scenario)
        size = _size(doc)
        while size >= FRAMES_LIMIT_BYTES and ctx.frames:
            # Shed the oldest frames first: the ring is bounded by bytes before it is bounded by count.
            drop = max(1, len(ctx.frames) * (size - FRAMES_LIMIT_BYTES) // size + 1)
            del ctx.frames[:drop]
            doc = _encode_frames(ctx.frames, ctx.terrain, ctx.scenario)
            size = _size(doc)
        try:
            ok = bool(self._write(self._path("frames", ctx.terrain, ctx.scenario), doc))
        except (OSError, ValueError, TypeError):
            ok = False
        ctx.frames_store = "ok" if ok else "unavailable"
        ctx.frames_bytes = size
        ctx.frames_dirty = not ok
        return ok

    def _relieve(self, ctx: _Context) -> None:
        """Above 900 kB drop the least recently used site and bin records until the file is under the target."""
        state = ctx.state
        state["store_pressure"] = True
        entries = []
        for draw, rec in state["draws"].items():
            for table in ("sites", "bins"):
                for key, value in rec[table].items():
                    entries.append((int(value.get("u", -1)), draw, table, key))
        entries.sort()
        size = _size(state)
        for _, draw, table, key in entries:
            if size <= STORE_TARGET_BYTES:
                break
            value = state["draws"][draw][table].pop(key, None)
            if value is not None:
                size -= len(json.dumps({key: value}, default=str)) + 2

    def flush(self) -> None:
        """Write every context whose last write failed or was deferred."""
        with self._lock:
            for ctx in self._contexts.values():
                if ctx.dirty:
                    self._save(ctx)
                if ctx.frames_dirty:
                    self._save_frames(ctx)

    def _learning(self, ctx: _Context) -> bool:
        """Statistics move only in mode ``on`` and while the context is not frozen."""
        return self.mode == "on" and not ctx.state["frozen"]

    # ------------------------------------------------------------------ binding
    def bind_session(self, session_id: str, terrain: str, scenario: str, draw: str = "") -> None:
        """Additive: tie a Core session to its context so ``record_outcomes`` can file its rows. The exchange calls
        it on every paired full report (``log_decision`` binds too)."""
        if not _safe_text(session_id, _SESSION) or (draw and not _safe_text(draw, _DRAW)):
            return
        with self._lock:
            self._context(terrain, scenario)
            skey = _session_key(session_id)
            self._sessions.pop(skey, None)
            self._sessions[skey] = (terrain, scenario, str(draw or ""))
            while len(self._sessions) > SESSIONS_MAX:
                self._sessions.pop(next(iter(self._sessions)))

    def view(self, terrain: str, scenario: str, draw: str) -> _View:
        with self._lock:
            self._context(terrain, scenario)
            return _View(self, terrain, scenario, str(draw))

    # ------------------------------------------------------------------ level A
    def _factors_of(self, ctx: _Context, draw: str, arm: str, given) -> tuple[str, str, str] | None:
        explicit = _norm_factors(given) if given is not None else None
        if explicit is not None:
            ctx.factors_seen[(draw, arm)] = explicit
            return explicit
        seen = ctx.factors_seen.get((draw, arm))
        if seen is not None:
            return seen
        rec = ctx.state["draws"].get(draw, {}).get("arms", {}).get(arm)
        if isinstance(rec, list) and len(rec) >= 6 and rec[3]:
            return rec[3], rec[4], rec[5]
        return arm_factors(arm)

    def _m0(self, ctx: _Context, draw: str, arm: str, factors, given) -> int:
        if given is not None and isinstance(given, int) and not isinstance(given, bool):
            value = _clamp(given, *M0_RANGE)
            ctx.m0_seen[(draw, arm)] = value
            return value
        seen = ctx.m0_seen.get((draw, arm))
        if seen is not None:
            return seen
        value = arm_prior(self._atlas(ctx.terrain), ctx.scenario, draw, factors)
        ctx.m0_seen[(draw, arm)] = value
        return value

    def population_prior(self, terrain: str, scenario: str, utc_bucket: int) -> tuple[int, int, int, int]:
        """Additive: ``p(band | utc_bucket)`` in 1/1024 (sums to 1024; uniform with no history), the count-only
        population prior the arm scores marginalise over, for the exchange's Relay Rush standby tier."""
        with self._lock:
            ctx = self._context(terrain, scenario)
            counts = self._population(ctx, utc_bucket if isinstance(utc_bucket, int) else -1)
            shares = allocate({str(b): counts[b] for b in range(4)}, ONE)
            return tuple(shares[str(b)] for b in range(4))

    def _population(self, ctx: _Context, bucket: int) -> list[int]:
        counts = ctx.state["population"].get(str(bucket)) if 0 <= bucket <= 3 else None
        if not counts or sum(counts) <= 0 or self.mode == "off":
            return [1, 1, 1, 1]
        return [max(0, int(c)) for c in counts]

    def _effect(self, rec: dict, kind: str, value: str, band: int, off: bool) -> int:
        if off or not value:
            return 0
        cell = rec["factors"].get(kind, {}).get(value)
        if not cell:
            return 0
        n, s = cell[0], cell[1]
        nb, sb = cell[2][band], cell[3][band]
        if 0 <= band <= 3 and nb >= POOL_MIN_PLAYS * N_UNIT:
            n, s = nb, sb
        return (s * N_UNIT) // (PRIOR_N * N_UNIT + n)

    def _arm_mean(self, rec: dict, factors, m0: int, band: int, off: bool) -> int:
        if factors is None:
            return m0
        total = m0
        for kind, value in zip(FACTOR_KINDS, factors):
            total += self._effect(rec, kind, value, band, off)
        return _clamp(total, 0, ONE)

    def _arm_table(self, terrain: str, scenario: str, draw: str, arms, utc_bucket: int, *, factors=None,
                   priors=None) -> list[dict]:
        with self._lock:
            ctx = self._context(terrain, scenario)
            rec = ctx.state["draws"].get(draw) or _empty_draw()
            off = self.mode == "off"
            names = sorted({a for a in (arms or ()) if isinstance(a, str) and _CODE.match(a)})
            if not names:
                return []
            forced = ctx.state["forced_theme"] if not off else ""
            forced = forced if forced in names else ""
            last = rec.get("last_arm") or ""
            if last in names and len(names) > 1 and not forced:
                names.remove(last)
            if len(names) > MAX_ARMS:
                names = names[:MAX_ARMS] if forced in names[:MAX_ARMS] or not forced else names[:MAX_ARMS - 1] + [forced]
            population = self._population(ctx, int(utc_bucket) if isinstance(utc_bucket, int) else -1)
            weight_total = sum(population)
            collapse = bool(rec.get("collapse")) and not off
            rows, weights = [], {}
            for arm in names:
                f = self._factors_of(ctx, draw, arm, (factors or {}).get(arm))
                m0 = self._m0(ctx, draw, arm, f, (priors or {}).get(arm))
                score = sum(population[b] * self._arm_mean(rec, f, m0, b, off) for b in range(4)) // weight_total
                arm_rec = rec["arms"].get(arm)
                plays = 0 if off or not isinstance(arm_rec, list) else int(arm_rec[0])
                bonus = BONUS * ONE // isqrt_fixed(1 + plays)
                tau = TAU * (9 + plays) // (1 + plays)
                if collapse:
                    tau *= 2
                weights[arm] = exp2_fixed((score + bonus) * ONE // tau)
                rows.append({"arm": arm, "score": score, "m0": m0, "plays": plays})
            k = len(names)
            whole = sum(weights.values())
            mixed = {a: (100 - FLOOR_HUNDREDTHS) * k * weights[a] + FLOOR_HUNDREDTHS * whole for a in names}
            # An operator's forced theme takes the whole next episode (its episode counts as ``operator``).
            pi = {a: ONE if a == forced else 0 for a in names} if forced else allocate(mixed, ONE)
            for row in rows:
                row["pi"] = pi[row["arm"]]
            return rows

    # ------------------------------------------------------------------ level B
    def _p0(self, atlas, draw: str, site, role: str) -> int:
        """Static contact-rate prior of a site in a role (1/1024): roadblocks by path share
        (0.2 + 0.6 * paths / 12), observation posts by view, ambushes by cover, guard posts 0.35."""
        if site is None:
            return 307
        info = site.per_draw.get(draw) if getattr(site, "per_draw", None) else None
        if role == "roadblock":
            paths = info.paths if info is not None and info.paths is not None else None
            if paths is None and atlas is not None:
                axis_id = getattr(site, "axis", None) or (info.axis if info is not None else None)
                d = atlas.draw(draw)
                paths = next((a.routes for a in (d.axes if d else ()) if a.id == axis_id), 0)
            return 205 + 614 * min(int(paths or 0), 12) // 12
        if role == "observation_post":
            view = site.feat.get("view") if getattr(site, "feat", None) else None
            view_1024 = int(view * ONE) if isinstance(view, (int, float)) and math.isfinite(view) else 0
            return 205 + _clamp(view_1024, 0, ONE) * 410 // ONE
        if role == "ambush":
            cover = bool(site.feat.get("cover")) if getattr(site, "feat", None) else False
            return 256 + (154 if cover else 0)
        if role in ROLES_GUARD:
            return 358
        if role == "patrol":
            return 410
        return 307

    @staticmethod
    def _value_from(role_rec, p0: int) -> int:
        seeded4 = role_rec[R_SEEDED] if role_rec else 0
        contacted = role_rec[R_CONTACTED] if role_rec else 0
        cleared = role_rec[R_CLEARED] if role_rec else 0
        plateau = sum(role_rec[R_HIST + b] for b in PLATEAU_BUCKETS) if role_rec else 0
        contact_rate = (PRIOR_N * p0 + contacted * ONE) * 4 // (PRIOR_N * 4 + seeded4)
        clear_quality = (PRIOR_N * 614 + cleared * ONE) // (PRIOR_N + contacted)
        pace = (PRIOR_N * (ONE // 2) + plateau * ONE) // (PRIOR_N + contacted)
        return _clamp((2 * contact_rate + clear_quality + pace) // 4, 0, ONE)

    def _site_value(self, terrain: str, scenario: str, draw: str, wire_id: str, role: str) -> int:
        with self._lock:
            ctx = self._context(terrain, scenario)
            atlas = self._atlas(terrain)
            site = atlas.by_wire_id(wire_id) if atlas is not None else None
            p0 = self._p0(atlas, draw, site, role)
            if self.mode == "off":
                return self._value_from(None, p0)
            rec = ctx.state["draws"].get(draw, {}).get("sites", {}).get(wire_id)
            role_rec = rec["roles"].get(role) if isinstance(rec, dict) else None
            value = self._value_from(role_rec, p0)
            atlas_id = site.id if site is not None else wire_id
            return value * self._reliability(terrain, atlas_id) // ONE

    def _bin_value(self, terrain: str, scenario: str, draw: str, axis: str, chainage_bin: int, role: str) -> int:
        with self._lock:
            ctx = self._context(terrain, scenario)
            atlas = self._atlas(terrain)
            p0 = 307
            if role == "roadblock" and atlas is not None:
                d = atlas.draw(draw)
                routes = next((a.routes for a in (d.axes if d else ()) if a.id == axis), 0)
                p0 = 205 + 614 * min(int(routes), 12) // 12
            elif role == "ambush":
                p0 = 256
            elif role == "observation_post":
                p0 = 307
            if self.mode == "off":
                return self._value_from(None, p0)
            rec = ctx.state["draws"].get(draw, {}).get("bins", {}).get(_bin_key(axis, chainage_bin))
            return self._value_from(rec["roles"].get(role) if isinstance(rec, dict) else None, p0)

    def _terrain_contexts(self, terrain: str) -> list[_Context]:
        out = []
        for scenario in ("ai_war_everon", "relay_rush", "conflict"):
            key = (terrain, scenario)
            if key in self._contexts:
                out.append(self._contexts[key])
            elif self.mode != "off" and key not in self._probed:
                self._probed.add(key)
                if self._path("learning", terrain, scenario).exists():
                    current = self._current
                    out.append(self._context(terrain, scenario))
                    self._current = current
        for key, ctx in self._contexts.items():
            if key[0] == terrain and ctx not in out:
                out.append(ctx)
        return out

    def _reliability(self, terrain: str, atlas_site: str) -> int:
        with self._lock:
            if self.mode == "off":
                return ONE
            seeded = lost = hazard = injury = 0
            for ctx in self._terrain_contexts(terrain):
                rec = ctx.state["reliability"].get(atlas_site)
                if rec:
                    seeded += rec[L_SEEDED]
                    lost += rec[L_LOST]
                    hazard += rec[L_HAZARD]
                    injury += rec[L_INJURY]
            num = ONE * (PRIOR_N + seeded) - ONE * lost - 2 * ONE * hazard - (ONE // 2) * injury
            return _clamp(num // (PRIOR_N + seeded), 0, ONE)

    def _atlas_key(self, terrain: str, wire_id: str) -> str:
        atlas = self._atlas(terrain)
        site = atlas.by_wire_id(wire_id) if atlas is not None else None
        return site.id if site is not None else wire_id

    def _quarantine(self, terrain: str, scenario: str, wire_id: str, use: str) -> str:
        with self._lock:
            if self.mode == "off":
                return ""
            ctx = self._context(terrain, scenario)
            static = ctx.state["static_q"].get(wire_id)
            if isinstance(static, dict):
                reason = static.get(use) or ("" if use != "post" else static.get(""))
                if reason:
                    return reason
            key = self._atlas_key(terrain, wire_id)
            for other in self._terrain_contexts(terrain):
                rec = other.state["reliability"].get(key)
                if not rec:
                    continue
                if rec[L_LEVEL] >= 2:
                    return "site_hazard"
                if rec[L_LEVEL] == 1 and int(other.state["episodes"]) < rec[L_UNTIL]:
                    return "site_hazard"
                if rec[L_LEVEL] == 1 and rec[L_PROBATION] == 1:
                    return "site_hazard"        # the one probation use is in progress
            return ""

    def _since(self, terrain: str, scenario: str, draw: str, table: str, key: str) -> int:
        with self._lock:
            if self.mode == "off":
                return NEVER
            ctx = self._context(terrain, scenario)
            rec = ctx.state["draws"].get(draw, {}).get(table, {}).get(key)
            if not isinstance(rec, dict) or int(rec.get("u", -1)) < 0:
                return NEVER
            return _clamp(int(ctx.state["episodes"]) - int(rec["u"]), 0, NEVER)

    def _draw_list(self, terrain: str, scenario: str, draw: str, name: str) -> tuple[str, ...]:
        with self._lock:
            ctx = self._context(terrain, scenario)
            rec = ctx.state["draws"].get(draw)
            if not rec:
                return ()
            value = rec.get(name) or []
            if name == "tripwires":
                return tuple(str(v) for v in value[:2])
            return tuple(str(v) for v in value)

    def _budget_factor(self, terrain: str, scenario: str, draw: str, band: int) -> int:
        with self._lock:
            if self.mode == "off":
                return ONE
            ctx = self._context(terrain, scenario)
            gov = ctx.state["draws"].get(draw, {}).get("governor", {}).get(str(_clamp(_int(band), 0, 3)))
            level = _clamp(int(gov[0]), 0, 2) if gov else 0
            return GOVERNOR_FACTORS[level]

    def _operator_list(self, terrain: str, scenario: str, name: str) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._context(terrain, scenario).state[name])

    def _forced(self, terrain: str, scenario: str) -> str:
        with self._lock:
            return str(self._context(terrain, scenario).state["forced_theme"])

    # ------------------------------------------------------------------ outcomes (maintenance facts)
    def record_outcomes(self, session_id: str, outcomes: list, *, terrain: str | None = None,
                        scenario: str | None = None, draw: str | None = None) -> int:
        """File terminal post results (WIRE_CONTRACT.md 3.3) and return the durable high-water ``seq`` for the
        session, the value the exchange may send as ``outcome_ack``. De-duplicated on (session, seq). Rows of an
        unknown result are consumed without effect. They update the maintenance facts only: pooled reliability
        (seeds, unattended losses, injury seeds), the hazard quarantine, and a site's ``lost_unseen`` and
        ``restored`` counters. A session with no known context (no keywords, no ``bind_session``) is neither
        filed nor acknowledged: the previous mark is returned. A failed write returns the previous mark."""
        with self._lock:
            if not _safe_text(session_id, _SESSION):
                return 0
            skey = _session_key(session_id)
            if self.mode == "off":
                return max((s for item in outcomes or ()
                            if (s := _json_int(_get(item, "seq"), 1, (1 << 31) - 1)) is not None), default=0)
            if terrain and scenario:
                self.bind_session(session_id, terrain, scenario, draw or self._sessions.get(skey, ("", "", ""))[2])
            bound = self._sessions.get(skey)
            if bound is None:
                return 0
            terrain, scenario, bound_draw = bound
            draw = draw if _safe_text(draw, _DRAW) else bound_draw
            ctx = self._context(terrain, scenario)
            # ``hw`` in the state is the mark of the rows counted in memory; the file holds it together with the
            # statistics it covers, so a restart never counts a row twice. ``durable_hw`` is that mark as of the
            # last successful write: the only value the exchange may acknowledge.
            applied = int(ctx.state["hw"].get(skey, 0))
            rows = sorted(((s, item) for item in outcomes or ()
                           if (s := _json_int(_get(item, "seq"), 1, (1 << 31) - 1)) is not None and s > applied),
                          key=lambda pair: pair[0])
            if rows:
                for seq, item in rows:
                    if seq > applied:
                        self._apply_outcome(ctx, skey, draw, item)
                        applied = seq
                ctx.state["hw"].pop(skey, None)
                ctx.state["hw"][skey] = applied               # most recent session last
                while len(ctx.state["hw"]) > SESSIONS_MAX:
                    ctx.state["hw"].pop(next(iter(ctx.state["hw"])))
                ctx.dirty = True
            if ctx.store == "corrupt":
                return 0                                     # no durable state to acknowledge
            if ctx.dirty:
                self._save(ctx)
            return int(ctx.durable_hw.get(skey, 0))

    def _apply_outcome(self, ctx: _Context, skey: str, draw: str, item) -> None:
        result = str(_get(item, "result") or "")
        episode = _int(_get(item, "episode"), -1)
        row = str(_get(item, "row") or "")
        wire = str(_get(item, "site_id") or "")
        if not (_safe_text(row, _ROW) and _safe_text(wire, _SITE) and 0 <= episode < 1 << 31):
            return
        latch = str(_get(item, "latch") or "")
        contact, clear = _int(_get(item, "contact_s"), -1), _int(_get(item, "clear_s"), -1)
        if result == "cleared" and ("K" in latch or "H" in latch) and contact >= 0 and clear >= 0:
            ctx.outcomes_by_episode.setdefault((skey, episode), {})[(row, wire)] = contact + clear
            while len(ctx.outcomes_by_episode) > 16:
                ctx.outcomes_by_episode.pop(next(iter(ctx.outcomes_by_episode)))
        if result not in SEED_RESULTS or _int(_get(item, "alive_s"), -1) < 0:
            return
        atlas_key = self._atlas_key(ctx.terrain, wire)
        rel = ctx.state["reliability"].setdefault(atlas_key, [0, 0, 0, 0, 0, 0, 0, 0, ""])
        rel[L_SEEDED] = _sat(rel[L_SEEDED] + 1)
        if result == "lost_unseen":
            rel[L_LOST] = _sat(rel[L_LOST] + 1)
        blood = _int(_get(item, "blood_min"), -1)
        injured = _int(_get(item, "heals")) > 0 or _int(_get(item, "treated")) > 0 or 0 <= blood <= INJURY_BLOOD_PCT
        if injured:
            rel[L_INJURY] = _sat(rel[L_INJURY] + 1)
            rel[L_RUN] += 1
            if rel[L_RUN] >= INJURY_RUN:
                rel[L_RUN] = 0
                self._hazard(ctx, atlas_key, f"{skey}:{episode}:{row}")    # one hazard per row and episode
        else:
            rel[L_RUN] = 0
        if rel[L_LEVEL] == 1 and int(ctx.state["episodes"]) >= rel[L_UNTIL] and rel[L_PROBATION] == 0:
            rel[L_PROBATION], rel[L_UNTIL] = 1, int(ctx.state["episodes"])   # the one probation use (a stored plan)
        if self._learning(ctx) and draw:
            rec = ctx.draw(draw)
            role = self._role_of(ctx, draw, wire, skey, episode, row) or "post"
            targets = [rec["sites"].setdefault(wire, {"u": -1, "p": 0, "r": {}, "roles": {}})]
            atlas = self._atlas(ctx.terrain)
            site = atlas.by_wire_id(wire) if atlas is not None else None
            if site is not None and getattr(site, "corridor", False) and site.axis:
                cbin = site.chainage_bin(draw)
                if cbin is not None:
                    targets.append(rec["bins"].setdefault(_bin_key(site.axis, cbin), {"u": -1, "roles": {}}))
            for target in targets:
                role_rec = target["roles"].setdefault(role, _empty_role())
                if result == "lost_unseen":
                    role_rec[R_LOST] = _sat(role_rec[R_LOST] + 1)
                role_rec[R_RESTORED] = _sat(role_rec[R_RESTORED] + max(0, _int(_get(item, "restores"))))

    def _role_of(self, ctx: _Context, draw: str, wire: str, skey: str, episode: int, row_id: str) -> str:
        """Outcomes carry no role: use the corresponding decision row, not a later decision."""
        for frame in reversed(ctx.frames):
            if (frame.get("draw"), frame.get("s"), frame.get("seq")) != (draw, skey, episode):
                continue
            for row in frame.get("rows", ()):
                if row[0] == row_id:
                    return row[3]
        known = ctx.state["draws"].get(draw, {}).get("sites", {}).get(wire, {}).get("roles", {})
        return next(iter(known)) if len(known) == 1 else ""

    def _hazard(self, ctx: _Context, atlas_key: str, event_key: str) -> None:
        keys = ctx.state["hazard_keys"]
        if event_key in keys:
            return
        keys.append(event_key)
        del keys[:-SESSIONS_MAX]
        rel = ctx.state["reliability"].setdefault(atlas_key, [0, 0, 0, 0, 0, 0, 0, 0, ""])
        rel[L_HAZARD] = _sat(rel[L_HAZARD] + 1)
        if rel[L_LEVEL] == 0:
            # Quarantined for the 20 episodes after the one in progress (the clock moves when it closes).
            rel[L_LEVEL], rel[L_UNTIL], rel[L_PROBATION] = 1, int(ctx.state["episodes"]) + HAZARD_EPISODES + 1, 0
        else:
            rel[L_LEVEL], rel[L_PROBATION] = 2, 0
            rel[L_DIGEST] = str(ctx.state.get("atlas_digest") or "")[:16]

    # ------------------------------------------------------------------ verdicts
    def record_verdicts(self, terrain: str, scenario: str, draw: str, verdicts: list, census_digest: int) -> None:
        """Probe verdicts of the census (``opening_census.Verdict`` rows, read by attribute). A static rejection
        quarantines the site for that use while the census digest is unchanged; a situational one is only
        counted. A new digest lifts every static quarantine of the old one."""
        with self._lock:
            if self.mode == "off":
                return
            ctx = self._context(terrain, scenario)
            digest = _json_int(census_digest, 0, (1 << 31) - 1)
            changed = digest is not None and digest != ctx.state["census_digest"]
            if changed:
                ctx.state["static_q"] = {}
                ctx.state["census_digest"] = digest
            for verdict in verdicts or ():
                wire = str(_get(verdict, "site_id") or "")
                if not _safe_text(wire, _SITE) or str(_get(verdict, "kind") or "probe") != "probe":
                    continue
                reason = str(_get(verdict, "reason") or "")
                use = str(_get(verdict, "use") or "post")
                if use not in PROBE_USES:
                    continue
                if reason in STATIC_REASONS:
                    ctx.state["static_q"].setdefault(wire, {})[use] = reason
                    changed = True
                if self._learning(ctx) and _safe_text(draw, _DRAW):
                    site = ctx.draw(draw)["sites"].setdefault(wire, {"u": -1, "p": 0, "r": {}, "roles": {}})
                    if reason:
                        if _safe_reason(reason):
                            site["r"][reason] = _sat(site["r"].get(reason, 0) + 1)
                    else:
                        site["p"] = _sat(site["p"] + 1)
                    changed = True
            if changed:
                ctx.dirty = True               # verdicts are not acknowledged on durability: write lazily

    # ------------------------------------------------------------------ episodes
    def close_episode(self, summary: EpisodeSummary) -> dict | None:
        """Learn from one closed episode. Returns the reward terms (``RewardTerms.as_dict`` plus what was
        updated), or ``None`` when the episode is no observation. Always: the episode clock, quarantine
        probation, ``site_hazard`` from the final post reasons, and (when someone deployed) the population
        prior, the governor, the tripwire and C-only memories and the history ring. Observations from any
        source update site and bin records (bounces do not); only ``rules`` episodes update arm statistics.
        A (session, seq) is learned once."""
        with self._lock:
            if (not _safe_text(summary.session_id, _SESSION)
                    or _json_int(summary.seq, 0, (1 << 31) - 1) is None
                    or not _safe_text(summary.draw, _DRAW, empty=True)):
                return None
            ctx = self._context(summary.terrain, summary.scenario)
            if self.mode == "off":
                terms = reward_terms(summary)
                return None if terms is None else {**terms.as_dict(), "arm_updated": False, "sites_updated": False}
            skey = _session_key(summary.session_id)
            key = f"{skey}:{_int(summary.seq)}"
            if key in ctx.state["closed"]:
                return None
            ctx.state["closed"].append(key)
            del ctx.state["closed"][:-SESSIONS_MAX]
            draw = str(summary.draw or "")
            rec = ctx.draw(draw) if draw else None
            frame = self._frame_for(ctx, skey, _int(summary.seq))
            source = summary.source if summary.source in SOURCES else "fallback"
            if key in ctx.state["operator_episodes"]:
                source = "operator"
            outcomes = ctx.outcomes_by_episode.get((skey, _int(summary.seq)), {})
            window = _clamp(_int(summary.window_s), 0, WINDOW_S)
            cleared_rows = frozenset(row for post in summary.posts or ()
                                     if (row := _get(post, "row")) and
                                     outcomes.get((row, _get(post, "site_id")), WINDOW_S + 1) <= window)
            terms = reward_terms(summary, cleared_rows)
            frozen = self.mode == "frozen" or bool(ctx.state["frozen"])
            episode_index = int(ctx.state["episodes"])
            posts = tuple(summary.posts or ())

            # Hazards Core reported on the final rows (maintenance facts, any episode).
            for post in posts:
                if (_get(post, "reason") == "site_hazard" and _safe_text(_get(post, "site_id"), _SITE)
                        and _safe_text(_get(post, "row"), _ROW)):
                    wire = str(_get(post, "site_id"))
                    self._hazard(ctx, self._atlas_key(ctx.terrain, wire), f"{skey}:{_int(summary.seq)}:{_get(post, 'row')}")

            arm_updated = sites_updated = False
            if rec is not None and terms is not None and not frozen:
                if terms.observation == "episode":
                    self._update_sites(ctx, draw, posts, frame, summary, cleared_rows, episode_index)
                    sites_updated = True
                if source == "rules" and _safe_text(summary.theme, _CODE):
                    self._update_arm(ctx, draw, summary.theme, frame, terms, summary, episode_index)
                    arm_updated = True
            if rec is not None and _deployed(summary):
                self._remember(ctx, draw, posts, frame, summary, terms, source, frozen)
                if terms is not None:
                    self._govern(ctx, draw, summary)
            # The episode clock and probation.
            ctx.state["episodes"] = episode_index + 1
            for rel in ctx.state["reliability"].values():
                if rel[L_LEVEL] == 1 and rel[L_PROBATION] == 1 and episode_index >= rel[L_UNTIL]:
                    # The probation episode closed without a new hazard: the site is usable again. Its first
                    # hazard is remembered, so another one holds it until the atlas digest changes.
                    rel[L_PROBATION] = 2
            if frame is not None:
                frame["out"] = {"obs": terms.observation if terms else "none",
                                "reward": terms.reward if terms else -1, "source": source}
                ctx.frames_dirty = True
            self._save(ctx)                    # the frame's outcome line is written with the next decision or flush
            if terms is None:
                return None
            return {**terms.as_dict(), "source": source, "arm_updated": arm_updated, "sites_updated": sites_updated}

    def _frame_for(self, ctx: _Context, skey: str, seq: int) -> dict | None:
        for frame in reversed(ctx.frames):
            if frame.get("s") == skey and frame.get("seq") == seq:
                return frame
        return None

    def _update_sites(self, ctx: _Context, draw: str, posts, frame, summary: EpisodeSummary, cleared_rows,
                      episode_index: int) -> None:
        atlas = self._atlas(ctx.terrain)
        rec = ctx.draw(draw)
        roles_by_row = {r[0]: r[3] for r in (frame or {}).get("rows", ())}

        def axis_of(wire):
            site = atlas.by_wire_id(wire) if atlas is not None else None
            if site is None:
                return None, None
            info = site.per_draw.get(draw)
            axis = getattr(site, "axis", None) or (info.axis if info is not None else None)
            return site, axis

        reached = set()
        for post in posts:
            if _post_contact(post) >= 0:
                _, axis = axis_of(str(_get(post, "site_id") or ""))
                if axis:
                    reached.add(axis)
        for post in posts:
            wire = str(_get(post, "site_id") or "")
            if not _safe_text(wire, _SITE) or not _post_seeded(post):
                continue
            contact = _post_contact(post)
            state = _get(post, "state")
            if contact < 0 and state == "lost":
                continue                       # lost unseen: a maintenance fact, counted from its outcome
            role = str(_get(post, "role") or "") or roles_by_row.get(_get(post, "row"), "") or "post"
            if not _safe_text(role, _CODE):
                continue
            site, axis = axis_of(wire)
            weight = 4 if contact >= 0 or axis is None or axis in reached else 1
            targets = [rec["sites"].setdefault(wire, {"u": -1, "p": 0, "r": {}, "roles": {}})]
            if site is not None and getattr(site, "corridor", False):
                cbin = site.chainage_bin(draw)
                if cbin is not None and site.axis:
                    targets.append(rec["bins"].setdefault(_bin_key(site.axis, cbin), {"u": -1, "roles": {}}))
            for target in targets:
                target["u"] = episode_index
                role_rec = target["roles"].setdefault(role, _empty_role())
                role_rec[R_SEEDED] = _sat(role_rec[R_SEEDED] + weight)
                role_rec[R_KILLS] = _sat(role_rec[R_KILLS] + max(0, _int(_get(post, "kills_player"))))
                role_rec[R_DOWNS] = _sat(role_rec[R_DOWNS] + max(0, _int(_get(post, "downs_near"))))
                if contact >= 0:
                    role_rec[R_CONTACTED] = _sat(role_rec[R_CONTACTED] + 1)
                    bucket = next((i for i, edge in enumerate(CONTACT_BUCKETS) if contact < edge), len(CONTACT_BUCKETS))
                    role_rec[R_HIST + bucket] = _sat(role_rec[R_HIST + bucket] + 1)
                    if _post_cleared(post, cleared_rows):
                        role_rec[R_CLEARED] = _sat(role_rec[R_CLEARED] + 1)
                else:
                    role_rec[R_NEVER] = _sat(role_rec[R_NEVER] + 1)
                    role_rec[R_HIST + 5] = _sat(role_rec[R_HIST + 5] + 1)

    def _update_arm(self, ctx: _Context, draw: str, arm: str, frame, terms: RewardTerms, summary: EpisodeSummary,
                    episode_index: int) -> None:
        rec = ctx.draw(draw)
        given = None
        if frame is not None and frame.get("arm", {}).get("chosen") == arm:
            given = frame["arm"].get("factors")
        factors = self._factors_of(ctx, draw, arm, given)
        m0 = self._m0(ctx, draw, arm, factors, (frame or {}).get("arm", {}).get("m0"))
        band = _clamp(_int(summary.band_peak), 0, 3)
        reward = terms.reward
        weight = BOUNCE_N if terms.observation == "bounce" else N_UNIT
        if factors is not None:
            for kind, value in zip(FACTOR_KINDS, factors):
                if not value:
                    continue
                # Backfitted in a fixed order (flavour, axis, objective): each factor takes the residual the other
                # two leave, read after the earlier factors of this episode moved, so the three effects add up to
                # the arm's residual instead of each claiming all of it.
                others = sum(self._effect(rec, k, v, band, False) for k, v in zip(FACTOR_KINDS, factors) if k != kind)
                residual = reward - m0 - others
                cells = rec["factors"].setdefault(kind, {})
                cell = cells.setdefault(value, [0, 0, [0, 0, 0, 0], [0, 0, 0, 0], 0])
                cell[0] += weight
                cell[1] += residual * weight // N_UNIT
                cell[2][band] += weight
                cell[3][band] += residual * weight // N_UNIT
                if terms.observation == "bounce":
                    cell[4] = _sat(cell[4] + 1)
                if cell[0] >= HALVE_AT_PLAYS * N_UNIT:
                    cell[0], cell[1] = cell[0] // 2, _half(cell[1])
                if cell[2][band] >= HALVE_AT_PLAYS * N_UNIT:
                    cell[2][band], cell[3][band] = cell[2][band] // 2, _half(cell[3][band])
        arm_rec = rec["arms"].get(arm)
        if not isinstance(arm_rec, list) or len(arm_rec) < 7:
            arm_rec = [0, -1, 0, "", "", "", m0]
        arm_rec[0] = _sat(arm_rec[0] + 1)
        arm_rec[1] = episode_index
        if terms.observation == "bounce":
            arm_rec[2] = _sat(arm_rec[2] + 1)
        if factors is not None:
            arm_rec[3], arm_rec[4], arm_rec[5] = factors
        arm_rec[6] = m0
        rec["arms"][arm] = arm_rec
        while len(rec["arms"]) > 4 * MAX_ARMS:
            oldest = min(rec["arms"], key=lambda a: (rec["arms"][a][1], a))
            del rec["arms"][oldest]
        recent = rec["recent"]
        recent.append(arm)
        del recent[:-COLLAPSE_WINDOW]
        # Anti-collapse: an arm that took 60 % or more of the last 20 episodes doubles the temperature of the
        # context until that arm's own share falls below 50 %.
        if rec["collapse"] and recent.count(rec["collapse"]) < COLLAPSE_OFF:
            rec["collapse"] = ""
        if not rec["collapse"]:
            rec["collapse"] = next((a for a in sorted(set(recent)) if recent.count(a) >= COLLAPSE_ON), "")

    def _remember(self, ctx: _Context, draw: str, posts, frame, summary: EpisodeSummary, terms, source: str,
                  frozen: bool) -> None:
        rec = ctx.draw(draw)
        beats = {r[0]: r[2] for r in (frame or {}).get("rows", ())}
        tripwire = ""
        for post in posts:
            beat = _get(post, "beat") or beats.get(_get(post, "row"), "")
            if beat == "tripwire" and _safe_text(_get(post, "site_id"), _SITE):
                tripwire = str(_get(post, "site_id"))
                break
        if not tripwire and frame is not None:
            tripwire = next((r[4] for r in frame.get("rows", ()) if r[2] == "tripwire"), "")
        if tripwire:
            rec["tripwires"] = [tripwire] + list(rec["tripwires"])[:1]
        rec["contact_only"] = sorted({str(_get(p, "site_id")) for p in posts
                                      if _get(p, "latch") == "C" and _safe_text(_get(p, "site_id"), _SITE)})
        if _safe_text(summary.theme, _CODE):
            rec["last_arm"] = summary.theme
        bucket = _int(summary.utc_bucket, -1)
        if bucket < 0 and frame is not None:
            bucket = _int(frame.get("ub"), -1)
        band = _clamp(_int(summary.band_peak, -1), -1, 3)
        if 0 <= bucket <= 3 and 0 <= band <= 3 and not frozen and terms is not None:
            counts = ctx.state["population"].setdefault(str(bucket), [0, 0, 0, 0])
            counts[band] = _sat(counts[band] + 1)
        pi = summary.propensity
        if isinstance(pi, Mapping):
            pi = pi.get("pi", pi.get(summary.theme, -1))
        entry = {"g": int(ctx.state["generation"]), "draw": draw, "arm": summary.theme if _safe_text(summary.theme, _CODE) else "",
                 "band": band, "peak": _clamp(_int(summary.peak_deployed), 0, 256), "source": source,
                 "pi": _clamp(_int(pi, -1), -1, ONE), "obs": terms.observation if terms else "none"}
        if terms is not None:
            entry.update({"E": terms.engagement, "P": terms.pacing, "C": terms.challenge, "R": terms.retention,
                          "O": -1 if terms.objective is None else terms.objective, "Q": terms.penalty, "r": terms.reward})
        history = ctx.state["history"]
        history.append(entry)
        del history[:-HISTORY_MAX]

    def _govern(self, ctx: _Context, draw: str, summary: EpisodeSummary) -> None:
        band = _json_int(summary.band_peak, 0, 3)
        peak = _int(summary.peak_deployed)
        if peak <= 0 or band is None:
            return
        gov = ctx.draw(draw)["governor"].setdefault(str(band), [0, [], 0])
        downs = max(0, _int(summary.player_downs)) * ONE // peak
        threshold = FLOW_SOLO[0] if band == 0 else FLOW_GROUP[0]
        ring = gov[1]
        ring.append(downs)
        del ring[:-GOVERNOR_WINDOW]
        if downs <= threshold:
            gov[2] = min(GOVERNOR_RECOVER, gov[2] + 1)
        else:
            gov[2] = 0
        if len(ring) >= GOVERNOR_MIN and sum(ring) > threshold * len(ring) and gov[0] < 2:
            gov[0] += 1                        # step down one level on multi-episode evidence
            gov[1], gov[2] = [], 0
        elif gov[0] > 0 and gov[2] >= GOVERNOR_RECOVER:
            gov[0] -= 1                        # back up one level after 10 consecutive episodes under it
            gov[1], gov[2] = [], 0

    # ------------------------------------------------------------------ decisions
    def log_decision(self, frame: dict) -> None:
        """Keep one decision frame (DESIGN.md 6.7): the integer score and ``pi`` of every eligible arm, the chosen
        arm and its factors, the match seed, and per slot the top candidates with integer utilities and the
        weights actually drawn from, the remaining mass and the chosen id, so a replay recomputes every draw.
        Unknown keys are dropped (privacy); a frame that is not usable at all is ignored. Accepted shape::

            {"session_id", "seq", "terrain", "scenario", "draw", "plan_id", "episode_kind", "source",
             "utc_bucket", "match_seed": [session_id, seq], "attempt", "signature",
             "arm": {"chosen", "factors": [flavour, axis, objective], "m0",
                     "eligible": [[arm, score, pi], ...] or [{"arm", "score", "pi"}], "parts": [...]},
             "slots": [{"row", "beat", "tier", "role", "parts": [...], "candidates": [[id, utility, weight(, lo)]],
                        "rest": int, "chosen": id}],
             "rows": [{"row", "tier", "beat", "role", "site_id", "force"}]}
        """
        with self._lock:
            if self.mode == "off" or not isinstance(frame, Mapping):
                return
            terrain, scenario = frame.get("terrain"), frame.get("scenario")
            try:
                ctx = self._context(str(terrain), str(scenario))
            except LearnerError:
                return
            norm = _normalise_frame(frame)
            if norm is None:
                return
            session = frame.get("session_id")
            if _safe_text(session, _SESSION):
                self.bind_session(session, ctx.terrain, ctx.scenario, norm["draw"])
            chosen = norm["arm"].get("chosen", "")
            draw_rec = ctx.draw(norm["draw"])
            factors = _norm_factors(norm["arm"].get("factors"))
            if chosen and factors is not None:
                ctx.factors_seen[(norm["draw"], chosen)] = factors
            if chosen and isinstance(norm["arm"].get("m0"), int):
                ctx.m0_seen[(norm["draw"], chosen)] = _clamp(norm["arm"]["m0"], *M0_RANGE)
            forced = ctx.state["forced_theme"]
            if forced and chosen == forced:
                norm["source"] = "operator"
                ctx.state["forced_theme"] = ""
                ops = ctx.state["operator_episodes"]
                ops.append(f"{norm['s']}:{norm['seq']}")
                del ops[:-SESSIONS_MAX]
                ctx.dirty = True
            if chosen:
                draw_rec["last_arm"] = chosen
            for row in norm["rows"]:
                # A site whose hazard quarantine has run out gets one probation use: this plan is it, and the
                # site stays out of later plans until an episode closes after it.
                rel = ctx.state["reliability"].get(self._atlas_key(ctx.terrain, row[4]))
                if rel and rel[L_LEVEL] == 1 and int(ctx.state["episodes"]) >= rel[L_UNTIL] and rel[L_PROBATION] == 0:
                    rel[L_PROBATION], rel[L_UNTIL] = 1, int(ctx.state["episodes"])   # from now on: the clock it began
                    ctx.dirty = True
            ctx.frames.append(norm)
            del ctx.frames[:-FRAMES_MAX]
            self._save_frames(ctx)
            if ctx.dirty:
                self._save(ctx)

    # ------------------------------------------------------------------ supply routes (DESIGN.md 7.3)
    def record_route(self, terrain: str, scenario: str, route_id: str, result: str) -> None:
        """Route records: starts, completed, failed, expired and the episode clock of the last start."""
        with self._lock:
            if self.mode == "off" or not _safe_text(route_id, _CODE):
                return
            if result not in ROUTE_RESULTS:
                return
            ctx = self._context(terrain, scenario)
            if self.mode == "frozen" or ctx.state["frozen"]:
                return
            routes = ctx.state["routes"]
            rec = routes.setdefault(route_id, [0, 0, 0, 0, -1])
            index = ROUTE_RESULTS.index(result)
            rec[index] = _sat(rec[index] + 1)
            if result == "started":
                rec[4] = int(ctx.state["episodes"])
            while len(routes) > 64:
                routes.pop(min(routes, key=lambda r: (routes[r][4], r)))
            self._save(ctx)

    def route_weight(self, terrain: str, scenario: str, route_id: str) -> float:
        """The learned weight of the rules order (0 to 1, 0.5 with no evidence): completions shrunk toward one
        half against runs nobody finished in time. A run players failed does not count against the route."""
        with self._lock:
            if self.mode == "off":
                return 0.5
            try:
                ctx = self._context(terrain, scenario)
            except LearnerError:
                return 0.5
            rec = ctx.state["routes"].get(route_id)
            if not rec:
                return 0.5
            completed, expired = rec[1], rec[3]
            return round((2 + completed) / (4 + completed + expired), 3)

    # ------------------------------------------------------------------ operator actions (DESIGN.md 6.8)
    def action(self, payload: dict) -> dict:
        """``ban``, ``unban``, ``pin``, ``unpin`` (``site_id``), ``force_theme`` (``theme``), ``freeze``,
        ``unfreeze``, ``export`` and ``reset`` (``confirm`` equal to the terrain id). ``terrain_id`` and
        ``scenario_id`` name the context; without them the context last used in this process is meant (one
        game per process). Raises ``LearnerError`` with the HTTP status for a refused action."""
        with self._lock:
            if not isinstance(payload, Mapping):
                raise LearnerError(400, "bad_action")
            if self.mode == "off":
                raise LearnerError(409, "learning_off", "GODMODE_OPENING_LEARNING is off")
            action = payload.get("action")
            if action not in ("ban", "unban", "pin", "unpin", "force_theme", "freeze", "unfreeze", "export", "reset"):
                raise LearnerError(400, "bad_action")
            terrain, scenario = payload.get("terrain_id"), payload.get("scenario_id")
            if not terrain or not scenario:
                if self._current is None:
                    raise LearnerError(409, "no_context", "No learning context is active yet")
                terrain, scenario = self._current
            ctx = self._context(str(terrain), str(scenario))
            state = ctx.state
            if action in ("ban", "unban", "pin", "unpin"):
                site = payload.get("site_id")
                if not _safe_text(site, _SITE):
                    raise LearnerError(400, "bad_site")
                name = "bans" if action.endswith("ban") else "pins"
                values = [v for v in state[name] if v != site]
                if action in ("ban", "pin"):
                    values.append(site)
                    other = "pins" if name == "bans" else "bans"
                    state[other] = [v for v in state[other] if v != site]
                state[name] = sorted(values)[:64]
            elif action == "force_theme":
                theme = payload.get("theme")
                if not _safe_text(theme, _CODE, empty=True):
                    raise LearnerError(400, "bad_theme")
                state["forced_theme"] = theme
            elif action == "freeze":
                state["frozen"] = True
            elif action == "unfreeze":
                if self.mode == "frozen":
                    raise LearnerError(409, "frozen_by_setting", "GODMODE_OPENING_LEARNING is frozen")
                state["frozen"] = False
            elif action == "export":
                return {"ok": True, "action": action, "export": self._export(ctx)}
            elif action == "reset":
                if payload.get("confirm") != ctx.terrain:
                    raise LearnerError(409, "confirm_mismatch", "Type the terrain id to confirm")
                keep = {k: state[k] for k in ("bans", "pins", "hw", "closed", "frozen")}
                ctx.state = _empty_state(ctx.terrain, ctx.scenario)
                ctx.state.update(keep)
                atlas = self._atlas(ctx.terrain)
                ctx.state["atlas_digest"] = str(atlas.digest) if atlas is not None else ""
                ctx.frames = []
                ctx.factors_seen.clear()
                ctx.m0_seen.clear()
                ctx.outcomes_by_episode.clear()
                if ctx.store == "corrupt":
                    ctx.store = "ok"            # an explicit reset replaces what could not be parsed
                if ctx.frames_store == "corrupt":
                    ctx.frames_store = "ok"
                self._save_frames(ctx)
            stored = self._save(ctx)
            return {"ok": True, "action": action, "stored": stored, "store": ctx.store}

    def _export(self, ctx: _Context) -> dict:
        """Aggregates only: factor, arm, site, bin, reliability, population, governor and route records and the
        decision frames; never the per-episode history."""
        state = ctx.state
        draws = {}
        for draw, rec in state["draws"].items():
            draws[draw] = {k: rec[k] for k in ("factors", "arms", "sites", "bins", "governor")}
        return {"schema_version": EXPORT_SCHEMA, "kind": KIND_EXPORT, "terrain": ctx.terrain, "scenario": ctx.scenario,
                "reward_version": REWARD_VERSION, "generation": state["generation"], "atlas_digest": state["atlas_digest"],
                "census_digest": state["census_digest"], "draws": draws, "reliability": state["reliability"],
                "population": state["population"], "routes": state["routes"],
                "frames": _encode_frames(ctx.frames, ctx.terrain, ctx.scenario)}

    # ------------------------------------------------------------------ operator view
    def summary(self, terrain: str, scenario: str, *, utc_bucket: int | None = None) -> dict:
        """The Readiness pane's **What has been learned** read model (aggregates; floats are display values).
        ``draws[].draw`` is the census id of the draw's US main base (what the pane compares with
        ``facts.hq_us``) and ``draw_id`` the atlas draw. ``episodes[]`` carries no time: per-episode rows never
        store one, so the pane shows solo episodes only in aggregates."""
        with self._lock:
            ctx = self._context(terrain, scenario)
            state = ctx.state
            atlas = self._atlas(terrain)
            frozen = self.mode == "frozen" or bool(state["frozen"])
            mode = "off" if self.mode == "off" else "frozen" if frozen else "on"

            def hq(draw):
                d = atlas.draw(draw) if atlas is not None else None
                base = atlas.base(d.us_hq) if d is not None else None
                return base.game_id if base is not None else draw

            def wire_of(atlas_id):
                site = atlas.site(atlas_id) if atlas is not None else None
                return site.wire_id if site is not None else atlas_id

            draws = []
            for draw in sorted(state["draws"]):
                rec = state["draws"][draw]
                arms = sorted(rec["arms"])
                last_frame = next((f for f in reversed(ctx.frames) if f.get("draw") == draw), None)
                eligible = [row[0] for row in (last_frame or {}).get("arm", {}).get("eligible", ())] or arms
                bucket = utc_bucket if isinstance(utc_bucket, int) else _int((last_frame or {}).get("ub"), -1)
                pis = {r["arm"]: r for r in self._arm_table(terrain, scenario, draw, eligible, bucket)} if eligible else {}
                arm_rows = []
                for arm in sorted(set(arms) | set(pis)):
                    a = rec["arms"].get(arm) or [0, -1, 0, "", "", "", 512]
                    plays = int(a[0])
                    row = pis.get(arm)
                    arm_rows.append({"arm": arm, "plays": plays, "bounces": int(a[2]),
                                     "mean": round((row["score"] if row else int(a[6])) / ONE, 4),
                                     "pi": round(row["pi"] / ONE, 4) if row else 0.0,
                                     "last_played": max(0, int(a[1])), "mdd": _mdd(plays)})
                factors = []
                for kind in FACTOR_KINDS:
                    for value, cell in sorted(rec["factors"].get(kind, {}).items()):
                        plays = cell[0] // N_UNIT
                        factors.append({"factor": kind, "value": value, "plays": plays, "bounces": int(cell[4]),
                                        "effect": round(_clamp((cell[1] * N_UNIT) // (PRIOR_N * N_UNIT + cell[0]),
                                                               -ONE, ONE) / ONE, 4), "mdd": _mdd(plays)})
                governor = [{"band": int(b), "factor": round(GOVERNOR_FACTORS[_clamp(int(g[0]), 0, 2)] / ONE, 4)}
                            for b, g in sorted(rec["governor"].items())]
                draws.append({"draw": hq(draw), "draw_id": draw, "arms": arm_rows[:32], "factors": factors[:48],
                              "governor": governor, "last_arm": rec.get("last_arm", ""),
                              "collapse": rec.get("collapse", "")})
            site_rows, bin_rows = [], []
            for draw, rec in state["draws"].items():
                for wire, site in rec["sites"].items():
                    for role, role_rec in site["roles"].items():
                        value = self._site_value(terrain, scenario, draw, wire, role)
                        site_rows.append({"site_id": wire, "role": role, "draw": hq(draw), "value": round(value / ONE, 4),
                                          "seeded": role_rec[R_SEEDED] // 4, "contacted": role_rec[R_CONTACTED],
                                          "cleared": role_rec[R_CLEARED], "lost_unseen": role_rec[R_LOST]})
                for key, bin_rec in rec["bins"].items():
                    axis, _, number = key.partition(":")
                    for role in sorted(bin_rec["roles"]):
                        value = self._bin_value(terrain, scenario, draw, axis, int(number), role)
                        bin_rows.append({"axis": axis, "bin": int(number), "role": role, "draw": hq(draw),
                                         "value": round(value / ONE, 4), "seeded": bin_rec["roles"][role][R_SEEDED] // 4})
            measured = [r for r in site_rows if r["seeded"] > 0]
            best = sorted(measured, key=lambda r: (-r["value"], r["site_id"], r["role"]))[:16]
            worst = sorted(measured, key=lambda r: (r["value"], r["site_id"], r["role"]))[:16]
            bins = sorted(bin_rows, key=lambda r: (-r["seeded"], r["axis"], r["bin"], r["role"]))[:16]
            reliability, quarantined = [], []
            for atlas_id, rel in sorted(state["reliability"].items()):
                wire = wire_of(atlas_id)
                reliability.append({"site_id": wire, "atlas_id": atlas_id,
                                    "reliability": round(self._reliability(terrain, atlas_id) / ONE, 4),
                                    "seeded_any": rel[L_SEEDED], "lost_unseen": rel[L_LOST],
                                    "site_hazard": rel[L_HAZARD], "injury_seeds": rel[L_INJURY]})
                if rel[L_LEVEL] >= 2 or (rel[L_LEVEL] == 1 and (int(state["episodes"]) < rel[L_UNTIL] or rel[L_PROBATION] == 1)):
                    quarantined.append({"site_id": wire, "reason": "site_hazard",
                                        "scope": "atlas" if rel[L_LEVEL] >= 2 else "episodes",
                                        "episodes_left": max(0, rel[L_UNTIL] - int(state["episodes"])) if rel[L_LEVEL] == 1 else 0})
            for wire, uses in sorted(state["static_q"].items()):
                for use, reason in sorted(uses.items()):
                    quarantined.append({"site_id": wire, "reason": reason, "scope": "census", "use": use or "post",
                                        "episodes_left": 0})
            reliability.sort(key=lambda r: (r["reliability"], r["site_id"]))
            population = [{"bucket": int(b), "solo": c[0], "small": c[1], "medium": c[2], "large": c[3]}
                          for b, c in sorted(state["population"].items())]
            episodes = [{"draw": hq(e.get("draw", "")), "draw_id": e.get("draw", ""), "arm": e.get("arm", ""),
                         "band_peak": e.get("band", -1), "peak_deployed": e.get("peak", 0), "source": e.get("source", ""),
                         "observation": e.get("obs", "none"),
                         "reward": round(e["r"] / ONE, 4) if isinstance(e.get("r"), int) else None}
                        for e in reversed(state["history"])]
            routes = [{"route_id": r, "started": v[0], "completed": v[1], "failed": v[2], "expired": v[3],
                       "weight": self.route_weight(terrain, scenario, r)} for r, v in sorted(state["routes"].items())]
            underserved = sum(1 for e in state["history"][-10:] if e.get("band", -1) >= 2)
            return {"mode": mode, "store": ctx.store, "frames_store": ctx.frames_store,
                    "store_bytes": ctx.bytes, "store_limit_bytes": STORE_LIMIT_BYTES, "store_target_bytes": STORE_TARGET_BYTES,
                    "frames_bytes": ctx.frames_bytes, "frames_limit_bytes": FRAMES_LIMIT_BYTES,
                    "store_pressure": bool(state.get("store_pressure")), "reward_version": REWARD_VERSION,
                    "atlas_digest": state["atlas_digest"], "census_digest": state["census_digest"],
                    "generation": state["generation"], "episodes_closed": state["episodes"],
                    "forced_theme": state["forced_theme"], "draws": draws, "best_sites": best, "worst_sites": worst,
                    "bins": bins, "reliability": reliability[:32], "quarantined": quarantined[:32],
                    "bans": list(state["bans"]), "pins": list(state["pins"]), "population": population,
                    "episodes": episodes, "routes": routes, "recent_large_bands": underserved,
                    "frames": len(ctx.frames), "evidence_scope": "logged_outcomes"}


def _ints(value, length: int | None = None) -> bool:
    return (isinstance(value, list) and (length is None or len(value) == length)
            and all(type(v) is int for v in value))


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError(f"Malformed learning record: {what}")


def _check_state(state: dict) -> None:
    """Every nested record has the shape the learner reads, so a damaged file is refused at load (and left
    untouched) instead of failing a planner call later."""
    def bounded(value, lo, hi):
        return type(value) is int and lo <= value <= hi

    def texts(name, values, pattern, cap):
        _need(isinstance(values, list) and len(values) <= cap and all(_safe_text(v, pattern) for v in values), name)

    for name, pattern in (("bans", _SITE), ("pins", _SITE), ("closed", _CLOSED_KEY),
                          ("hazard_keys", _EPISODE_KEY), ("operator_episodes", _CLOSED_KEY)):
        texts(name, state[name], pattern, SESSIONS_MAX)
    _need(_safe_text(state["forced_theme"], _CODE, empty=True), "forced theme")
    _need(re.fullmatch(r"(?:[0-9a-f]{64})?", state["atlas_digest"]) is not None, "atlas digest")
    _need(all(bounded(state[name], 0, (1 << 31) - 1) for name in
              ("generation", "episodes", "census_digest", "reward_version")), "state counters")
    _need(len(state["hw"]) <= SESSIONS_MAX and all(_safe_text(k, _HASHED_SESSION) and bounded(v, 1, (1 << 31) - 1)
                                                  for k, v in state["hw"].items()), "hw")
    for draw, rec in state["draws"].items():
        _need(rec["factors"].keys() == set(FACTOR_KINDS), "factor kinds")
        for kind in FACTOR_KINDS:
            _need(isinstance(rec["factors"][kind], dict), "factor table")
            for value, cell in rec["factors"].get(kind, {}).items():
                _need(_safe_text(value, _CODE, empty=True) and isinstance(cell, list) and len(cell) == 5 and
                      bounded(cell[0], 0, 1023) and bounded(cell[1], -(1 << 20), 1 << 20) and
                      _ints(cell[2], 4) and all(0 <= v <= 1023 for v in cell[2]) and _ints(cell[3], 4) and
                      all(-(1 << 20) <= v <= 1 << 20 for v in cell[3]) and bounded(cell[4], 0, SAT), "factor cell")
        for arm, arm_rec in rec["arms"].items():
            _need(_safe_text(arm, _CODE) and isinstance(arm_rec, list) and len(arm_rec) == 7
                  and bounded(arm_rec[0], 0, SAT) and bounded(arm_rec[1], -1, (1 << 31) - 1)
                  and bounded(arm_rec[2], 0, SAT) and all(_safe_text(a, _CODE, empty=True) for a in arm_rec[3:6])
                  and bounded(arm_rec[6], 0, ONE), "arm record")
        texts("recent", rec["recent"], _CODE, COLLAPSE_WINDOW)
        texts("tripwires", rec["tripwires"], _SITE, 2)
        texts("contact_only", rec["contact_only"], _SITE, FRAME_ROWS_MAX)
        _need(all(_safe_text(rec[k], _CODE, empty=True) for k in ("last_arm", "collapse")), "draw codes")
        for table in ("sites", "bins"):
            for key, value in rec[table].items():
                fields = {"u", "roles", "p", "r"} if table == "sites" else {"u", "roles"}
                _need(_safe_text(key, _SITE if table == "sites" else _BIN) and isinstance(value, dict)
                      and value.keys() <= fields and bounded(value.get("u"), -1, (1 << 31) - 1)
                      and isinstance(value.get("roles"), dict), table)
                _need(all(_safe_text(k, _CODE) and _ints(r, ROLE_LEN) and all(0 <= n <= SAT for n in r)
                          for k, r in value["roles"].items()), table + " roles")
                if table == "sites":
                    _need(bounded(value.get("p", 0), 0, SAT) and isinstance(value.get("r", {}), dict)
                          and all(_safe_reason(k) and bounded(v, 0, SAT) for k, v in value.get("r", {}).items()),
                          "site verdicts")
                    value.setdefault("p", 0)
                    value.setdefault("r", {})
        for band, gov in rec["governor"].items():
            _need(band in ("0", "1", "2", "3") and isinstance(gov, list) and len(gov) == 3
                  and bounded(gov[0], 0, 2) and _ints(gov[1]) and len(gov[1]) <= GOVERNOR_WINDOW
                  and all(0 <= v < JSON_SAFE for v in gov[1]) and bounded(gov[2], 0, GOVERNOR_WINDOW), "governor")
    for bucket, counts in state["population"].items():
        _need(bucket in ("0", "1", "2", "3") and _ints(counts, 4) and all(0 <= n <= SAT for n in counts), "population")
    for key, rel in state["reliability"].items():
        _need(_safe_text(key, _ATLAS_KEY) and isinstance(rel, list) and len(rel) == 9 and _ints(rel[:8])
              and all(0 <= n <= SAT for n in rel[:4]) and bounded(rel[L_RUN], 0, INJURY_RUN - 1)
              and bounded(rel[L_LEVEL], 0, 2) and bounded(rel[L_PROBATION], 0, 2)
              and bounded(rel[L_UNTIL], 0, (1 << 31) - 1) and isinstance(rel[8], str)
              and re.fullmatch(r"(?:[0-9a-f]{16})?", rel[8]) is not None, "reliability")
    for wire, uses in state["static_q"].items():
        _need(_safe_text(wire, _SITE) and isinstance(uses, dict)
              and all(k in PROBE_USES and isinstance(v, str) and v in STATIC_REASONS for k, v in uses.items()),
              "static quarantine")
    for route, rec in state["routes"].items():
        _need(_safe_text(route, _CODE) and _ints(rec, 5) and all(0 <= n <= SAT for n in rec[:4])
              and bounded(rec[4], -1, (1 << 31) - 1), "route")
    history_keys = {"g", "draw", "arm", "band", "peak", "source", "pi", "obs"}
    term_keys = {"E", "P", "C", "R", "O", "Q", "r"}
    _need(len(state["history"]) <= HISTORY_MAX, "history length")
    for e in state["history"]:
        _need(isinstance(e, dict) and e.keys() in (history_keys, history_keys | term_keys)
              and _safe_text(e["draw"], _DRAW) and _safe_text(e["arm"], _CODE, empty=True)
              and e["source"] in SOURCES and e["obs"] in ("episode", "bounce", "none")
              and bounded(e["g"], 0, (1 << 31) - 1) and bounded(e["band"], -1, 3)
              and bounded(e["peak"], 0, 256) and bounded(e["pi"], -1, ONE)
              and all(bounded(e[k], -1 if k == "O" else 0, ONE) for k in term_keys & e.keys()), "history")


def _half(value: int) -> int:
    return -((-value) // 2) if value < 0 else value // 2


def _mdd(plays: int) -> float | None:
    """The minimum detectable difference 2 * 0.25 / sqrt(n) (display only)."""
    return round(0.5 / math.sqrt(plays), 4) if plays > 0 else None


def _size(document) -> int:
    """Bytes the server's writer would store (``json.dumps(data, default=str)``)."""
    return len(json.dumps(document, default=str).encode("utf-8"))


# ── Static arm prior (m0) ──

def arm_prior(atlas, scenario: str, draw: str, factors) -> int:
    """``m0(a)`` in 1/1024 (DESIGN.md 6.5): 0.50 plus or minus 0.05 for each of exits covered (a busy open exit
    plus, an exit that is not open minus), a seed package of the studies for that flavour and axis (plus), a
    first contact the pacing plateau can reach (road outside the rings between 420 and 1,680 m: plus, else
    minus), and native pressure on the approach (minus), clamped to [0.30, 0.70]. Without an atlas or factors
    the prior is 0.50."""
    value = ONE // 2
    if atlas is None or factors is None:
        return value
    flavour, axis_code, _objective = factors
    d = atlas.draw(draw)
    if d is None:
        return value
    axis = next((a for a in d.axes if re.sub(r"[^a-z0-9]", "", a.id.lower()) == axis_code), None)
    if axis is None:
        return value
    total_routes = sum(max(0, a.routes) for a in d.axes) or 1
    open_exits = atlas.open_exits(draw, 1500)
    if axis.id not in open_exits:
        value -= M0_STEP
    elif axis.routes * 3 >= total_routes:
        value += M0_STEP
    scenarios = (scenario, _PACKAGE_SCENARIO.get(scenario, scenario))
    packages = [p for s in dict.fromkeys(scenarios) for p in atlas.packages(s, draw)]
    if any(p.flavour == flavour and p.axis == axis.id and p.eligible for p in packages):
        value += M0_STEP
    if any(420 <= c <= 1680 for c in axis.ring_free_m):
        value += M0_STEP
    else:
        value -= M0_STEP
    if scenario == "conflict":
        near = [s.native_exp250 for s in atlas.corridors(draw, axis.id) if (s.chainage_m or 0) <= 1100]
        if near and sum(near) / len(near) >= 1.0:
            value -= M0_STEP
    return _clamp(value, *M0_RANGE)


# ── Decision frames: normalisation and the per-file id table ──

def _json_int(value, low: int = -JSON_SAFE + 1, high: int = JSON_SAFE - 1) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def _parts(value, depth=0) -> list | None:
    """Hash parts as JSON: nested lists of strings and integers only (tuples become lists; the replay turns
    every list back into a tuple, so the planner's u64 parts must be tuples, never lists)."""
    if depth > 4:
        return None
    if isinstance(value, (list, tuple)):
        if len(value) > 8:
            return None
        out = []
        for item in value:
            p = _parts(item, depth + 1)
            if p is None:
                return None
            out.append(p)
        return out
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if _json_int(value) is not None else None
    if _safe_text(value, _ATLAS_KEY, empty=True) and len(value) <= 64:
        return value
    return None


def replay_parts(parts, seed, context, purpose, attempt):
    """Accept only the five typed sampler fields, with no arbitrary string or numeric payload."""
    return (isinstance(parts, list) and len(parts) == 5 and bool(seed)
            and parts[:3] == [seed, context, purpose] and type(parts[3]) is int
            and (parts[3] == 0 if purpose == "arm" else 0 <= parts[3] < 256) and parts[4] == attempt)


def frame_plan_digest(frame: Mapping) -> str:
    """Integrity check of the logged plan projection, not a substitute for resampling the native plan."""
    payload = [frame["plan_id"], frame["sig"], frame["arm"]["chosen"], frame["rows"]]
    return hashlib.blake2s(json.dumps(payload, separators=(",", ":")).encode(), digest_size=16).hexdigest()


def _wire_row_fields(raw):
    if len(raw) != 10 or not _safe_text(raw[0], _ROW) or _json_int(raw[1], 0, 3) is None:
        raise ValueError("Bad signed plan row")
    if (not all(_safe_text(raw[i], _CODE) for i in (2, 3, 5, 6)) or not _safe_text(raw[4], _SITE)
            or not all(_safe_text(raw[i], _SITE, empty=True) for i in (7, 8))
            or not isinstance(raw[9], (list, tuple)) or len(raw[9]) > 6
            or not all(_safe_text(leg, _SITE) for leg in raw[9])):
        raise ValueError("Bad signed plan row")
    return WireRow(*raw)


def wire_plan_signature(frame: Mapping) -> str:
    """Recompute the WP-M4 signature from a typed, coordinate-free capture of the native plan."""
    theme = frame["arm"]["chosen"]
    objective = frame["objective_site"]
    wire = [_wire_row_fields(row).wire() for row in frame["wire_rows"]]
    payload = json.dumps([theme, objective, wire], separators=(",", ":"), sort_keys=True)
    return hashlib.blake2s(payload.encode("ascii"), digest_size=16).hexdigest()


def _sequence_field(value):
    return value if isinstance(value, (list, tuple)) else ()


def _normalise_frame(frame: Mapping) -> dict | None:
    draw = frame.get("draw")
    if not _safe_text(draw, _DRAW):
        return None
    session = frame.get("session_id")
    seq = _json_int(frame.get("seq"), 0, (1 << 31) - 1)
    session = session if _safe_text(session, _SESSION) else ""
    out = {"v": FRAMES_SCHEMA, "s": _session_key(session) if session else "",
           "seq": seq if seq is not None else -1, "draw": draw}
    plan_id = frame.get("plan_id")
    out["plan_id"] = plan_id if isinstance(plan_id, str) and _OPERATION.fullmatch(plan_id) else ""
    kind = frame.get("episode_kind")
    out["kind"] = kind if _safe_text(kind, _CODE) else ""
    source = frame.get("source")
    out["source"] = source if source in SOURCES else "rules"
    bucket = _json_int(frame.get("utc_bucket"), 0, 3)
    out["ub"] = bucket if bucket is not None else -1
    daypart = frame.get("daypart")
    out["daypart"] = daypart if daypart in ("day", "night", "twilight") else ""     # logged, not a cell (6.5)
    seed = _parts(frame.get("match_seed"))
    out["seed"] = seed if _safe_text(session, _REPLAY_SESSION) and seq is not None and seed == [session, seq] else []
    attempt = _json_int(frame.get("attempt"), 0, 64)
    out["attempt"] = attempt if attempt is not None else 0
    signature = frame.get("signature")
    out["sig"] = signature if _safe_text(signature, _SIGNATURE) else ""
    arm = frame.get("arm") if isinstance(frame.get("arm"), Mapping) else {}
    chosen = arm.get("chosen")
    arm_out: dict = {"chosen": chosen if _safe_text(chosen, _CODE) else ""}
    factors = _norm_factors(arm.get("factors"))
    if factors is not None:
        arm_out["factors"] = list(factors)
    m0 = _json_int(arm.get("m0"), 0, ONE)
    if m0 is not None:
        arm_out["m0"] = m0
    eligible = []
    eligible_input = _sequence_field(arm.get("eligible"))
    for item in eligible_input[:FRAME_ARMS_MAX]:
        if isinstance(item, Mapping):
            item = (item.get("arm"), item.get("score"), item.get("pi"))
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        name, score, pi = item[0], _json_int(item[1], -1 << 20, 1 << 20), _json_int(item[2], 0, ONE)
        if _safe_text(name, _CODE) and score is not None and pi is not None:
            eligible.append([name, score, pi])
    arm_out["eligible"] = eligible
    parts = _parts(arm.get("parts"))
    context = [frame.get("terrain"), frame.get("scenario"), draw]
    if replay_parts(parts, out["seed"], context, "arm", out["attempt"]):
        arm_out["parts"] = parts
    out["arm"] = arm_out
    slot_input = _sequence_field(frame.get("slots"))
    row_input = _sequence_field(frame.get("rows"))
    slots, entries = [], 0
    truncated = int(len(eligible) != len(eligible_input)) + max(0, len(slot_input) - FRAME_SLOTS_MAX)
    for slot in slot_input[:FRAME_SLOTS_MAX]:
        if not isinstance(slot, Mapping):
            truncated += 1
            continue
        cands = []
        candidate_input = _sequence_field(slot.get("candidates"))
        for item in candidate_input[:FRAME_CANDIDATES_MAX]:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            cid = item[0]
            util, weight = _json_int(item[1], -1 << 24, 1 << 24), _json_int(item[2], 0)
            lo = _json_int(item[3], 0) if len(item) > 3 else None
            if _safe_text(cid, _SITE) and util is not None and weight is not None:
                cands.append([cid, util, weight] + ([lo] if lo is not None else []))
        if entries + len(cands) > FRAME_ENTRIES_MAX:
            truncated += 1
            continue
        entries += len(cands)
        row, beat, role, chosen_id = slot.get("row"), slot.get("beat"), slot.get("role"), slot.get("chosen")
        rest = _json_int(slot.get("rest"), 0)
        tier = _json_int(slot.get("tier"), 0, 3)
        parts = _parts(slot.get("parts"))
        if len(cands) != len(candidate_input):
            truncated += 1
        slots.append({"row": row if _safe_text(row, _ROW) else "",
                      "beat": beat if _safe_text(beat, _CODE) else "",
                      "tier": tier if tier is not None else 0,
                      "role": role if _safe_text(role, _CODE) else "",
                      "parts": parts if any(replay_parts(parts, out["seed"], context, p, out["attempt"])
                                            for p in ("slot", "slot_bin", "loop")) else [],
                      "c": cands, "rest": rest if rest is not None else 0,
                      "chosen": chosen_id if _safe_text(chosen_id, _SITE) else ""})
    out["slots"] = slots
    rows = []
    for row in row_input[:FRAME_ROWS_MAX]:
        if isinstance(row, Mapping):
            row = (row.get("row"), row.get("tier"), row.get("beat"), row.get("role"), row.get("site_id"), row.get("force"))
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        rid, tier, beat, role, site = row[0], _json_int(row[1], 0, 3), row[2], row[3], row[4]
        force = row[5] if len(row) > 5 else ""
        if (_safe_text(rid, _ROW) and tier is not None and _safe_text(site, _SITE)
                and _safe_text(beat, _CODE) and _safe_text(role, _CODE)):
            rows.append([rid, tier, beat, role, site, force if _safe_text(force, _CODE) else ""])
    out["rows"] = rows
    objective = frame.get("objective_site")
    wire_rows = []
    if _safe_text(objective, _SITE, empty=True) and len(row_input) == len(rows):
        try:
            for row in row_input:
                if isinstance(row, Mapping):
                    row = [row.get(k) for k in ("row", "tier", "beat", "role", "site_id", "force", "order",
                                                "alt1", "alt2", "wps")]
                validated = _wire_row_fields(row)
                wire_rows.append([validated.row, validated.tier, validated.beat, validated.role, validated.site_id,
                                  validated.force, validated.order, validated.alt1, validated.alt2, list(validated.wps)])
        except (TypeError, ValueError):
            wire_rows = []
    if rows and len(wire_rows) == len(rows):
        out["objective_site"], out["wire_rows"] = objective, wire_rows
    out["truncated"] = min(64, truncated + abs(len(row_input) - len(rows)))
    if out["sig"]:
        out["plan_digest"] = frame_plan_digest(out)
    return out


def _encode_frames(frames: list[dict], terrain: str, scenario: str) -> dict:
    """The frames file: site ids replaced by indexes into one per-file id table (ids recur across frames)."""
    ids: dict[str, int] = {}

    def ref(site: str) -> int:
        if site not in ids:
            ids[site] = len(ids)
        return ids[site]

    encoded = []
    for frame in frames:
        item = dict(frame)
        item["slots"] = [{**slot, "c": [[ref(c[0])] + list(c[1:]) for c in slot["c"]],
                          "chosen": ref(slot["chosen"]) if slot.get("chosen") else -1} for slot in frame.get("slots", ())]
        item["rows"] = [r[:4] + [ref(r[4])] + r[5:] for r in frame.get("rows", ())]
        encoded.append(item)
    return {"schema_version": FRAMES_SCHEMA, "kind": KIND_FRAMES, "terrain": terrain, "scenario": scenario,
            "ids": list(ids), "frames": encoded}


def _decode_frames(doc, terrain: str, scenario: str) -> list[dict]:
    if (not isinstance(doc, dict) or set(doc) != {"schema_version", "kind", "terrain", "scenario", "ids", "frames"}
            or doc.get("kind") != KIND_FRAMES or type(doc.get("schema_version")) is not int
            or doc["schema_version"] != FRAMES_SCHEMA):
        raise ValueError("Not a frames file")
    if doc.get("terrain") != terrain or doc.get("scenario") != scenario:
        raise ValueError("Frames of another context")
    ids = doc.get("ids")
    if (not isinstance(ids, list) or not all(_safe_text(i, _SITE) for i in ids) or len(set(ids)) != len(ids)):
        raise ValueError("Bad id table")
    out = []
    _need(isinstance(doc["frames"], list) and len(doc["frames"]) <= FRAMES_MAX, "frames")

    def site_ref(index, empty=False):
        if empty and type(index) is int and index == -1:
            return ""
        _need(type(index) is int and 0 <= index < len(ids), "frame site reference")
        return ids[index]

    for item in doc["frames"]:
        _need(isinstance(item, dict), "frame")
        frame = dict(item)
        _need(isinstance(item["slots"], list) and isinstance(item["rows"], list), "frame rows and slots")
        frame["slots"] = [{**slot, "c": [[site_ref(c[0])] + c[1:] for c in slot["c"]],
                           "chosen": site_ref(slot["chosen"], empty=True)} for slot in item["slots"]]
        frame["rows"] = [r[:4] + [site_ref(r[4])] + r[5:] for r in item["rows"]]
        seed = frame["seed"]
        _need(isinstance(seed, list) and len(seed) in (0, 2) and
              (not seed or (_safe_text(seed[0], _REPLAY_SESSION) and seed[1] == frame["seq"] and
                            _session_key(seed[0]) == frame["s"])), "frame seed")
        _need(_safe_text(frame["s"], _HASHED_SESSION, empty=True), "frame session")
        _need(_json_int(frame["truncated"], 0, 64) is not None, "frame truncation")
        # Use the same typed projection as the writer, preserving only documented optional fields.
        raw = {"terrain": terrain, "scenario": scenario, "draw": frame["draw"], "seq": frame["seq"],
               "session_id": seed[0] if seed else "", "match_seed": seed, "signature": frame["sig"],
               "attempt": frame["attempt"], "utc_bucket": frame["ub"], "daypart": frame.get("daypart", ""),
               "plan_id": frame["plan_id"], "episode_kind": frame["kind"], "source": frame["source"],
               "arm": frame["arm"], "rows": frame.get("wire_rows", frame["rows"]),
               "objective_site": frame.get("objective_site"),
               "slots": [{**slot, "candidates": slot["c"]} for slot in frame["slots"]]}
        normalized = _normalise_frame(raw)
        _need(normalized is not None, "frame shape")
        normalized["s"], normalized["truncated"] = frame["s"], frame["truncated"]
        if "daypart" not in frame:
            normalized.pop("daypart")
        if "plan_digest" not in frame:
            normalized.pop("plan_digest", None)  # legacy frame: not a verified replay
        elif not isinstance(frame["plan_digest"], str) or re.fullmatch(r"[0-9a-f]{32}", frame["plan_digest"]) is None:
            raise ValueError("Bad frame plan digest")
        else:
            # Do not hide a changed signature/row from the evaluator by rewriting its original digest.
            normalized["plan_digest"] = frame["plan_digest"]
        if "out" in frame:
            outcome = frame["out"]
            _need(isinstance(outcome, dict) and outcome.keys() == {"obs", "reward", "source"}
                  and outcome["obs"] in ("none", "episode", "bounce") and outcome["source"] in SOURCES
                  and _json_int(outcome["reward"], -1, ONE) is not None, "frame outcome")
            normalized["out"] = outcome
        _need(normalized == frame, "frame shape")
        out.append(frame)
    return out


def decode_frames(doc, terrain: str, scenario: str) -> list[dict]:
    """Public decoder of a frames file (the evaluator's replay input)."""
    return _decode_frames(doc, terrain, scenario)
