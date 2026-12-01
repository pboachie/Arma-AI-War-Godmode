"""Wire models and builders for the Core opening runtime (Core 1.0.15 and later).

This module is the middleware half of the frozen opening wire contract between Core 1.0.15
and the middleware (documented in docs/OPENING_PROTOCOL.md). Section numbers in comments are
the contract's: 0 shape rules and common types, 1 negotiation, 2 ``core_runtime``,
3 ``core_opening``, 4 the sync operations, 5 the sites route, 8 the fold, 9 code lists. It holds:

* the inbound models ``CoreRuntime`` (report key ``core_runtime``), ``CoreOpening``
  (report key ``core_opening``) and ``SitesFrame`` (body of ``POST /api/game-master/sites``);
* the outbound builders for ``core_opening_sync``, ``core_opening_rows``,
  ``core_opening_zones`` and the sites reply;
* the shared fold of contract section 8 (census digest, long-id suffix, file check).

Inbound models follow the repository convention for optional game envelopes:
``strict=True, extra="ignore", allow_inf_nan=False``, every list bounded, codes typed
as bounded pattern strings (never closed sets), each envelope validated on its own.
A malformed envelope becomes ``None`` without failing the report. Unknown codes are
kept as sent; ``shown()`` displays them as ``unknown`` and ``effective()`` maps them
to the conservative case the contract names.

Outbound builders emit only what Enforce Script is proven to read (contract rules
R1 to R6): a top-level object of ``int`` and ``string`` members, and top-level
arrays of objects whose members are all strings. ``assert_game_readable`` checks
that structure. Nothing here performs I/O, reads the clock, mints an id or calls a model.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, fields
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator

__all__ = [
    "HELLO_KEY", "QUERY_FLAG", "SYNC_KEY", "ROWS_KEY", "ZONES_KEY",
    "Code", "SessionId", "SiteId", "RowId", "OperationId",
    "CoreRuntime", "Presence", "RuntimeFacts", "BaseFact", "Ledger", "Limits", "ForceRow",
    "CoreOpening", "Ack", "PolicyEcho", "CensusSummary", "PlanSummary", "Episode",
    "PostRow", "Outcome", "Loss", "TimelinePoint", "Tombstone", "CarryRow",
    "SitesFrame", "SiteRow",
    "PolicySettings", "Zone", "WireRow", "WirePlan", "Probe",
    "parse_core_runtime", "parse_core_opening", "parse_sites_frame", "is_flagged",
    "sync_header", "policy_operation", "plan_operation", "simple_operation", "sites_reply",
    "assert_game_readable", "fold", "census_digest", "long_id",
    "CODE_SETS", "shown", "effective",
]

# ── Names ──

HELLO_KEY = "core_runtime_v1"          # top-level boolean on every HTTP 200 reply to a flagged report
QUERY_FLAG = "core_runtime_v1"         # query parameter Core appends with the value "1"
SYNC_KEY = "core_opening_sync"
ROWS_KEY = "core_opening_rows"
ZONES_KEY = "core_opening_zones"

# ── Bounds (contract 0.2, 2 to 5, 7) ──

INT32_MAX = 2_147_483_647
INT32_MIN = -2_147_483_648
METRES_MAX = 100_000
MAX_CAPABILITIES = 24
MAX_BASES = 32
MAX_FORCES = 16
MAX_POST_ROWS = 16              # policy post_rows clamp 4 to 16
MAX_OUTCOMES = 8
MAX_LOSSES = 8
MAX_TIMELINE = 24
MAX_TOMBSTONES = 16
MAX_CARRY = 16
MAX_PLAN_ROWS = 24
MAX_SOLDIERS = 60
MAX_WAYPOINTS = 6
MAX_ZONES = 64
MAX_ZONE_RADIUS = 5000
MAX_SITES_PER_FRAME = 48
MAX_ENUMERATED = 1024
MAX_SITES_CURSOR = 1_048_576  # E5: enumerated and verdict rows together
MAX_PROBES_PER_REPLY = 24
MAX_NEW_PROBES = 512
MAX_SYNC_MEMBERS = 64            # 4.7: Core parses at most 24 rows, 64 zones and 64 scalars per sync
MAX_REPLY_CHARS = 131_072        # Core does not parse the opening keys of a longer reply

# ── Field types ──

Code = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{0,40}$")]
_Identity = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{1,40}$")]   # terrain and scenario: never empty
SessionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{8,64}$")]
OperationId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
_OptionalOperationId = Annotated[str, StringConstraints(pattern=r"^(?:[0-9a-f]{32})?$")]
SiteId = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{3,40}$")]
_OptionalSiteId = Annotated[str, StringConstraints(pattern=r"^(?:[a-z0-9_]{3,40})?$")]
RowId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9]{1,7}$")]
_Build = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}$")]
_Latch = Annotated[str, StringConstraints(pattern=r"^[KHWC]{0,4}$")]
_Instance = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{16,64}$")]   # the bridge pickup_id

_Int = Annotated[int, Field(ge=INT32_MIN, le=INT32_MAX)]          # "integer": signed 32-bit
_Count = Annotated[int, Field(ge=0, le=INT32_MAX)]                # "integer >= 0"
_Seconds = Annotated[int, Field(ge=-1, le=INT32_MAX)]             # -1 means "not yet / never"
_Percent = Annotated[int, Field(ge=-1, le=100)]                   # -1 unknown
_Metres = Annotated[float, Field(ge=-METRES_MAX, le=METRES_MAX)]
_Radius = Annotated[int, Field(ge=0, le=METRES_MAX)]
_Members = Annotated[int, Field(ge=0, le=16)]
_Small = Annotated[int, Field(ge=0, le=255)]
_LedgerCount = Annotated[int, Field(ge=0, le=4096)]
_Players = Annotated[int, Field(ge=0, le=256)]
_Fps = Annotated[int, Field(ge=0, le=1000)]
_Tier = Annotated[int, Field(ge=0, le=3)]
_Alt = Annotated[int, Field(ge=0, le=2)]
_Band = Annotated[int, Field(ge=-1, le=3)]
_Digest = Annotated[int, Field(ge=0, le=INT32_MAX)]
_Version = Annotated[int, Field(ge=1, le=1)]

# ── Code lists (contract 9) ──
# Codes stay pattern strings on the models. These sets are for display and for the
# conservative fallback only; an unknown value never rejects an envelope (rule R7).

PHASES = frozenset({"starting", "empty", "cooldown", "staging", "unattended", "live", "ended"})
POST_STATES = frozenset({"planned", "validating", "seeding", "settling", "ready", "degraded", "engaged", "cleared",
                         "lost_seen", "parked", "lost", "restoring", "blocked", "rejected", "retired", "withdrawn",
                         "removed", "legacy"})
ATTRITION = frozenset({"none", "spawn_injury", "bleed_out", "self", "steady", "combat_ai", "evicted", "deleted"})
OUTCOME_RESULTS = frozenset({"cleared", "lost_seen", "lost_unseen", "held", "never_seeded", "removed", "withdrawn",
                             "retired"})
LOSS_CAUSES = frozenset({"player", "editor", "ai", "self", "deleted", "evicted", "other", "unknown"})
EPISODE_STATES = frozenset({"idle", "open", "suspended"})
EPISODE_CLOSED = frozenset({"", "redress", "withdrawn", "match_end", "stand_down", "world_end"})
EPISODE_KINDS = frozenset({"opening", "redress", "refill", "operator"})
ACK_STATUSES = frozenset({"", "applied", "rejected"})
PLAN_SOURCES = frozenset({"none", "wire", "stored", "authored"})
KEEPER_MODES = frozenset({"none", "observe", "maintain", "full", "halt"})
LEDGER_MODES = frozenset({"observe", "guard", "enforce"})
LIMIT_SOURCES = frozenset({"engine", "assumed"})
STORE_STATES = frozenset({"ok", "volatile", "error"})
HOSTS = frozenset({"component", "hook", "relay"})
STAGES = frozenset({"hello", "full"})
NATIVE_STATES = frozenset({"on", "off", "absent"})
BEATS = frozenset({"tripwire", "objective", "other_way", "depth", "vehicle"})
ROLES = frozenset({"roadblock", "guard_post", "observation_post", "ambush", "reserve", "patrol", "garrison",
                   "utility_vehicle"})
ORDERS = frozenset({"defend", "patrol", "observe", "park"})
FORCES = frozenset({"sentry_team", "mg_team", "sniper_team", "light_fire_team", "fire_team", "at_team",
                    "rifle_squad", "utility_light"})
PROBE_USES = frozenset({"post", "hold", "vehicle", "waypoint"})
ZONE_KINDS = frozenset({"keep_clear", "no_vehicle"})
PLAYER_BUCKETS = frozenset({"none", "lt150", "lt400", "lt800", "gt800"})
WAYPOINT_MODES = frozenset({"full", "no_turret", "observe"})
SITE_KINDS = frozenset({"base", "native_spawn", "post_authored", "side_op", "anchor", "probe"})
FACTIONS = frozenset({"", "us", "ussr", "fia"})
TERRAINS = frozenset({"everon", "arland"})
SCENARIOS = frozenset({"ai_war_everon", "relay_rush", "conflict"})
CAPABILITIES = frozenset({"facts", "ledger", "census", "plan", "restore", "topup", "scale", "patrol", "vehicle",
                          "outcomes", "store", "store_volatile", "carryover", "heal", "hazard_query", "clear_wire",
                          "sight"})
ACTIONS = frozenset({"none", "policy", "plan", "clear", "stand_down"})
ACK_REASONS = frozenset({"", "bad_action", "malformed", "no_policy", "halted", "observe_only", "facts_not_ready",
                         "restored_world", "draw_mismatch", "census_changed", "match_ended", "match_live",
                         "players_connected", "cooldown", "episode_open", "too_many_rows", "unknown_site",
                         "site_unusable", "unknown_force", "bad_tier", "bad_order", "bad_waypoints", "bad_alternate",
                         "too_many_soldiers", "bad_zones", "store_failed"})
POST_REASONS = frozenset({
    "",
    # static validator codes (also census verdict reasons)
    "bad_number", "out_of_bounds", "not_dry", "too_steep", "hq_ring", "hold_ring", "native_spawn", "blocked",
    "unreachable", "on_structure", "hazard_prop",
    # dynamic validator codes
    "players_near", "start_ring", "keep_clear", "no_vehicle", "side_operation", "base_owned", "tombstoned",
    "hostile_ai_near", "budget", "engine_budget", "fps", "hostile_cap",
    # keeper hold reasons
    "backoff", "budget_exhausted", "site_hazard", "player_cleared", "players_present", "match_live", "halted",
    "no_plan", "spawn_failed", "nav_failed", "draw_unknown", "restored_world", "topup_cap", "treat_cap",
})
STATIC_REASONS = frozenset({"bad_number", "out_of_bounds", "not_dry", "too_steep", "hq_ring", "hold_ring",
                            "native_spawn", "blocked", "unreachable", "on_structure", "hazard_prop"})

# Site verdict flag bits (contract 5.3).
FLAG_IN_BOUNDS = 1
FLAG_DRY = 2
FLAG_SLOPE_OK = 4
FLAG_NAV_OK = 8
FLAG_NAV_UNRESOLVED = 16
FLAG_CLEAR = 32
FLAG_IN_BASE_RADIUS = 64
FLAG_IN_HQ_RING = 128
FLAG_NATIVE_NEAR = 256
FLAG_ON_STRUCTURE = 512
FLAG_HAZARD_PROP = 1024
FLAG_RELOCATED = 2048
FLAG_HQ_CAPABLE = 4096
FLAG_CONTROL_POINT = 8192

# name -> (known values, conservative fallback). The fallback is the contract's named
# conservative case where it names one, otherwise "unknown".
CODE_SETS: dict[str, tuple[frozenset[str], str]] = {
    "phase": (PHASES, "live"),                     # 2.2: unknown phase -> treat as live (do nothing)
    "post_state": (POST_STATES, "blocked"),        # 9.1
    "attrition": (ATTRITION, "steady"),            # 3.2, 9.7
    "ack_status": (ACK_STATUSES, "rejected"),      # 3.1
    "plan_source": (PLAN_SOURCES, "none"),         # 3.1
    "keeper": (KEEPER_MODES, "observe"),           # 4.3: Core treats an unknown keeper as observe
    "ledger_mode": (LEDGER_MODES, "observe"),      # 4.3
    "zone_kind": (ZONE_KINDS, "keep_clear"),       # 4.3
    "outcome_result": (OUTCOME_RESULTS, "unknown"),  # 3.3: unknown -> ignored for learning
    "loss_cause": (LOSS_CAUSES, "unknown"),
    "episode_state": (EPISODE_STATES, "open"),     # not named in the contract; "open" plans nothing
    "episode_closed": (EPISODE_CLOSED, "unknown"),
    "episode_kind": (EPISODE_KINDS, "unknown"),
    "store": (STORE_STATES, "error"),
    "host": (HOSTS, "unknown"),
    "stage": (STAGES, "hello"),                    # an unknown stage is not a full report
    "native": (NATIVE_STATES, "unknown"),
    "limit_source": (LIMIT_SOURCES, "unknown"),
    "beat": (BEATS, "unknown"),
    "role": (ROLES, "unknown"),
    "order": (ORDERS, "unknown"),
    "force": (FORCES, "unknown"),
    "use": (PROBE_USES, "unknown"),
    "player_bucket": (PLAYER_BUCKETS, "unknown"),
    "wp": (WAYPOINT_MODES, "unknown"),
    "site_kind": (SITE_KINDS, "unknown"),
    "faction": (FACTIONS, "unknown"),
    "terrain": (TERRAINS, "unknown"),
    "scenario": (SCENARIOS, "unknown"),
    "capability": (CAPABILITIES, "unknown"),
    "action": (ACTIONS, "unknown"),
    "ack_reason": (ACK_REASONS, "unknown"),
    "post_reason": (POST_REASONS, "unknown"),
}


def shown(kind: str, value: str) -> str:
    """The code as the dashboard shows it: the value when known, otherwise ``unknown``."""
    known, _ = CODE_SETS[kind]
    return value if value in known else "unknown"


def effective(kind: str, value: str) -> str:
    """The code a decision must act on: the value when known, otherwise the conservative fallback."""
    known, fallback = CODE_SETS[kind]
    return value if value in known else fallback


# ── Inbound models ──

class _WireModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore", allow_inf_nan=False, frozen=True)


# core_runtime (contract 2)

class Presence(_WireModel):
    phase: Code
    connected: _Players
    deployed: _Players
    us: _Players
    ussr: _Players
    fia: _Players
    phase_s: _Seconds
    empty_s: _Seconds
    idle_s: _Seconds
    near_hostile: _LedgerCount

    @property
    def effective_phase(self) -> str:
        return effective("phase", self.phase)


class RuntimeFacts(_WireModel):
    ready: bool
    draw_unknown: bool
    restored: bool
    history_incomplete: bool
    player_faction: Code
    post_faction: Code
    hq_us: _OptionalSiteId
    hq_ussr: _OptionalSiteId
    native: Code
    native_points: Annotated[int, Field(ge=0, le=1024)]
    tod_h: Annotated[float, Field(ge=0, le=24)]
    night: bool
    weather: Code


class BaseFact(_WireModel):
    site_id: SiteId
    owner: Code
    spawn: bool


class Ledger(_WireModel):
    mode: Code
    limit: _LedgerCount
    limit_source: Code
    active: _LedgerCount
    evictions: _LedgerCount
    dormancy: bool
    fps: _Fps
    census_age_s: _LedgerCount
    total: _LedgerCount
    native: _LedgerCount
    scenario: _LedgerCount
    post: _LedgerCount
    command: _LedgerCount
    crew: _LedgerCount
    placement: _LedgerCount
    side_op: _LedgerCount
    dormant: _LedgerCount
    reserved: _LedgerCount
    vehicles: _LedgerCount
    line_post: _LedgerCount
    line_other: _LedgerCount
    reserve_native: _LedgerCount
    reserve_scenario: _LedgerCount
    denied_post: _LedgerCount
    would_deny_command: _LedgerCount
    would_deny_crew: _LedgerCount
    would_deny_placement: _LedgerCount

    @property
    def balanced(self) -> bool:
        """The contract's invariant: total equals the sum of the seven owner categories."""
        return self.total == (self.native + self.scenario + self.post + self.command + self.crew
                              + self.placement + self.side_op)


class Limits(_WireModel):
    max_rows: _Int
    max_soldiers: _Int
    max_waypoints: _Int
    max_alternates: _Int
    max_probes: _Int
    max_zones: _Int


class ForceRow(_WireModel):
    force: Code
    heads: _Int


class CoreRuntime(_WireModel):
    """``core_runtime`` in both stages. Stage ``hello`` is the advertisement of 2.1;
    stage ``full`` adds the objects of 2.2. ``bases`` (shed step 1), ``limits`` and
    ``forces`` (sent on request) are ``None`` when absent, so a caller can keep the
    last set it received. ``facts`` and ``ledger`` are ``None`` when Core omits them
    (capabilities ``facts`` and ``ledger``)."""

    version: _Version
    session_id: SessionId
    build: _Build
    terrain_id: _Identity
    scenario_id: _Identity
    host: Code
    stage: Code
    armed: bool
    capabilities: list[Code] = Field(max_length=MAX_CAPABILITIES)
    shed: Annotated[int, Field(ge=0, le=7)] = 0
    presence: Presence | None = None
    facts: RuntimeFacts | None = None
    bases: list[BaseFact] | None = Field(default=None, max_length=MAX_BASES)
    ledger: Ledger | None = None
    limits: Limits | None = None
    forces: list[ForceRow] | None = Field(default=None, max_length=MAX_FORCES)

    @model_validator(mode="after")
    def _full_stage_has_presence(self):
        if self.stage == "full" and self.presence is None:
            raise ValueError("A full-stage core_runtime must carry presence")
        return self

    @property
    def is_full(self) -> bool:
        return self.stage == "full"

    def has(self, capability: str) -> bool:
        return capability in self.capabilities


# core_opening (contract 3)

class Ack(_WireModel):
    operation_id: _OptionalOperationId
    revision: _Int
    status: Code
    reason: Code

    @property
    def effective_status(self) -> str:
        """``""`` before any operation; an unknown status counts as ``rejected``."""
        return effective("ack_status", self.status)


class PolicyEcho(_WireModel):
    """The policy in force after Core's clamping. ``policy_id`` is empty and ``keeper``
    is ``none`` before any policy in this world."""

    policy_id: _OptionalOperationId
    keeper: Code
    ledger: Code
    max_tier: _Int
    empty_s: _Int
    redress_s: _Int
    tombstone_s: _Int
    tombstone_m: _Int
    muster_s: _Int
    scale_s: _Int
    treat: _Int
    hazard_query: _Int
    clear_wire: _Int
    zones: _Int


class CensusSummary(_WireModel):
    digest: _Digest
    enumerated: _LedgerCount
    verdicts: _LedgerCount
    usable: _LedgerCount
    pending: _LedgerCount
    complete: bool


class PlanSummary(_WireModel):
    """``plan_id`` is empty and ``source`` is ``none`` while no plan is in force."""

    plan_id: _OptionalOperationId
    source: Code
    us_hq: _OptionalSiteId
    objective_site: _OptionalSiteId
    rows: Annotated[int, Field(ge=0, le=MAX_PLAN_ROWS)]
    tier_live: _Tier
    posts_live: _Int
    posts_ready: _Int

    @property
    def effective_source(self) -> str:
        return effective("plan_source", self.source)


class Episode(_WireModel):
    seq: _Count
    state: Code
    first_deploy_s: _Seconds
    left_start_s: _Seconds
    band_muster: _Band
    band_peak: _Band
    peak_deployed: _Players
    window_s: _Seconds
    deployed_s: _Seconds
    populated_s: _Seconds
    fps_min: Annotated[int, Field(ge=-1, le=1000)]
    player_downs: _Int
    downs_near: _Int
    foreign_near: _Small
    closed: Code


class PostRow(_WireModel):
    row: RowId
    site_id: SiteId
    alt: _Alt
    tier: _Tier
    role: Code
    force: Code
    state: Code
    reason: Code
    alive: _Members
    staffed: _Members
    planned: _Members
    hp_min: _Percent
    hp_avg: _Percent
    hp_30s: _Percent
    blood_min: _Percent
    bleeding: _Members
    incap: _Members
    bleed_s: _Seconds
    seed_s: _Seconds
    unseen_losses: _Small
    attrition: Code
    restores: _Small
    budget_left: Annotated[int, Field(ge=0, le=5)]
    next_restore_s: _Seconds
    topups: _Small
    latch: _Latch
    contact_s: _Seconds
    clear_s: _Seconds
    kills_player: _Members
    losses_other: _Members
    downs_near: _Small
    spawn_off_m: Annotated[int, Field(ge=0, le=40)]
    heals: _Small
    treated: _Small
    prop_m: Annotated[int, Field(ge=-1, le=999)]
    wp: Code

    @property
    def is_staffed(self) -> bool:
        """Staffed means fit members equal planned (``staffed == planned``), never
        ``alive > 0`` and never ``alive == planned``."""
        return self.staffed == self.planned

    @property
    def effective_state(self) -> str:
        return effective("post_state", self.state)

    @property
    def effective_attrition(self) -> str:
        return effective("attrition", self.attrition)


class Outcome(_WireModel):
    seq: _Int
    episode: _Int
    row: RowId
    site_id: SiteId
    alt: _Alt
    tier: _Tier
    force: Code
    result: Code
    cause: Code
    alive_s: _Seconds
    contact_s: _Seconds
    clear_s: _Seconds
    latch: _Latch
    # 3.3 gives these counts no range and the rows are re-sent until acknowledged, so they
    # take the plain "integer" type: one out-of-range count must not drop every report.
    kills_player: _Int
    losses_other: _Int
    downs_near: _Int
    restores: _Int
    hp_30s: _Percent
    blood_min: _Percent
    heals: _Int
    treated: _Int
    attrition: Code

    @property
    def learnable(self) -> bool:
        """An unknown result is ignored for learning (3.3)."""
        return self.result in OUTCOME_RESULTS


class CarryRow(Outcome):
    session: SessionId


class Loss(_WireModel):
    seq: _Int
    row: RowId
    site_id: SiteId
    t_s: _Seconds
    cause: Code
    faction: Code
    player: Code
    observer: bool
    phase: Code
    dormant: bool
    evictions: _Int
    active: _Int
    limit: _Int
    foreign_m: Annotated[int, Field(ge=-1, le=999)]
    drift_m: Annotated[int, Field(ge=-METRES_MAX, le=METRES_MAX)]
    hp_before: _Percent
    blood_before: _Percent
    bleed_s: _Seconds
    incap_before: bool
    player_hurt: bool


class TimelinePoint(_WireModel):
    row: RowId
    t_s: _Seconds
    alive: _Int          # 3.4 gives no range; see Outcome
    staffed: _Int
    hp_min: _Percent
    blood_min: _Percent


class Tombstone(_WireModel):
    site_id: SiteId
    x: _Metres
    z: _Metres
    r: _Radius
    episode: _Int
    closes_since: _Int
    empty_since_close_s: _Seconds


class CoreOpening(_WireModel):
    """``core_opening`` (stage ``full`` only). Header objects, ``posts`` and ``tombstones``
    are always written by Core and required here. ``outcomes``, ``losses``, ``timeline``
    and ``carry`` may be shed or absent and default to empty."""

    version: _Version
    session_id: SessionId
    revision: _Count
    ack: Ack
    policy: PolicyEcho
    census: CensusSummary
    plan: PlanSummary
    episode: Episode
    store: Code
    posts_total: _Int
    posts_offset: _Int
    posts: list[PostRow] = Field(max_length=MAX_POST_ROWS)
    outcome_seq: _Int
    outcomes_dropped: _Int
    outcomes: list[Outcome] = Field(default_factory=list, max_length=MAX_OUTCOMES)
    losses: list[Loss] = Field(default_factory=list, max_length=MAX_LOSSES)
    timeline: list[TimelinePoint] = Field(default_factory=list, max_length=MAX_TIMELINE)
    tombstones: list[Tombstone] = Field(max_length=MAX_TOMBSTONES)
    carry: list[CarryRow] = Field(default_factory=list, max_length=MAX_CARRY)


# Sites route frame (contract 5.3)

class SiteRow(_WireModel):
    site_id: SiteId
    kind: Code
    src: Code
    x: _Metres
    y: _Metres
    z: _Metres
    r: Annotated[int, Field(ge=0, le=MAX_ZONE_RADIUS)]
    flags: Annotated[int, Field(ge=0, le=INT32_MAX)]
    reason: Code
    use: Code
    off: Annotated[int, Field(ge=0, le=40)]

    def has_flag(self, bit: int) -> bool:
        return bool(self.flags & bit)


class SitesFrame(_WireModel):
    """One frame of ``POST /api/game-master/sites``. A model error is the route's 422:
    malformed values, more than 48 rows, a header-only frame (``offset`` -1) that carries
    rows, or a duplicate row. A row is keyed by (``site_id``, ``use``): enumerated rows
    have ``use`` "" and so may not repeat a ``site_id``; a verdict row may answer the same
    site for another use (a patrol row's site is also its first waypoint, contract 4.4)."""

    version: _Version
    instance: _Instance
    session_id: SessionId
    terrain_id: _Identity
    scenario_id: _Identity
    digest: _Digest
    enumerated: Annotated[int, Field(ge=0, le=MAX_ENUMERATED)]
    offset: Annotated[int, Field(ge=-1, le=MAX_SITES_CURSOR)]
    probe_seq: _Count
    sites: list[SiteRow] = Field(max_length=MAX_SITES_PER_FRAME)

    @model_validator(mode="after")
    def _page(self):
        if self.offset == -1 and self.sites:
            raise ValueError("A header-only sites frame carries no rows")
        keys = [(row.site_id, row.use) for row in self.sites]
        if len(set(keys)) != len(keys):
            raise ValueError("Duplicate site_id in one sites frame")
        return self


def _parse(model: type[BaseModel], value: object):
    if value is None:
        return None
    if isinstance(value, model):
        return value
    try:
        return model.model_validate(value)
    except ValidationError:
        return None


def parse_core_runtime(value: object) -> CoreRuntime | None:
    """Validate a ``core_runtime`` envelope in isolation; ``None`` when absent or malformed."""
    return _parse(CoreRuntime, value)


def parse_core_opening(value: object) -> CoreOpening | None:
    """Validate a ``core_opening`` envelope in isolation; ``None`` when absent or malformed."""
    return _parse(CoreOpening, value)


def parse_sites_frame(value: object) -> SitesFrame | None:
    """Validate a sites frame; ``None`` means the route answers 422."""
    return _parse(SitesFrame, value)


def is_flagged(values: list[str]) -> bool:
    """The query flag counts only as exactly one ``core_runtime_v1=1`` (the ``placeables_v1`` test)."""
    return list(values) == ["1"]


# ── Outbound values ──

_SITE_ID = re.compile(r"[a-z0-9_]{3,40}")
_ROW_ID = re.compile(r"[a-z][a-z0-9]{1,7}")
_CODE = re.compile(r"[a-z0-9_]{0,40}")
_OP_ID = re.compile(r"[0-9a-f]{32}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
_POS = re.compile(r"-?[0-9]{1,6}(?:\.[0-9])?,-?[0-9]{1,6}(?:\.[0-9])?")


def _need(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _need_int(name: str, value: object, low: int, high: int) -> int:
    _need(type(value) is int and low <= value <= high, f"{name} must be an integer from {low} to {high}")
    return value


def _need_pattern(name: str, value: object, pattern: re.Pattern, *, empty: bool = False) -> str:
    _need(isinstance(value, str) and ((empty and value == "") or pattern.fullmatch(value) is not None),
          f"{name} does not match the wire pattern")
    return value


def _decimal(value: float) -> str:
    """One decimal place, as rule R2 and the "x,z" pattern require."""
    _need(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
          and abs(value) <= METRES_MAX, "A wire coordinate must be a finite number of metres within 100000")
    text = f"{float(value):.1f}"
    return "0.0" if text == "-0.0" else text


def _pos(x: float, z: float) -> str:
    text = f"{_decimal(x)},{_decimal(z)}"
    _need(_POS.fullmatch(text) is not None, "Coordinate pair does not match the wire pattern")
    return text


@dataclass(frozen=True, slots=True)
class Zone:
    """A policy circle. A circle can only forbid: ``keep_clear`` (no keeper spawn of any
    kind inside) or ``no_vehicle`` (no vehicle row inside)."""

    kind: str
    x: float
    z: float
    r: int

    def __post_init__(self):
        _need(self.kind in ZONE_KINDS, "Zone kind must be keep_clear or no_vehicle")
        _pos(self.x, self.z)
        _need_int("Zone radius", self.r, 1, MAX_ZONE_RADIUS)

    def wire(self) -> dict:
        return {"kind": self.kind, "pos": _pos(self.x, self.z), "r": str(self.r)}


@dataclass(frozen=True, slots=True)
class Probe:
    """A question to Core's static validator. Nothing is spawned by a probe. ``r`` is the
    hold radius for ``use`` ``hold`` and 0 for every other use (contract 5.4)."""

    site_id: str
    x: float
    z: float
    use: str
    r: int

    def __post_init__(self):
        _need_pattern("Probe site_id", self.site_id, _SITE_ID)
        _pos(self.x, self.z)
        _need(self.use in PROBE_USES, "Probe use must be post, hold, vehicle or waypoint")
        _need_int("Probe radius", self.r, 0, MAX_ZONE_RADIUS)
        _need(self.use == "hold" or self.r == 0, "Only a hold probe carries a radius")

    def wire(self) -> dict:
        return {"site_id": self.site_id, "pos": _pos(self.x, self.z), "use": self.use, "r": str(self.r)}


@dataclass(frozen=True, slots=True)
class WireRow:
    """One plan row. ``tier`` is an integer here and a decimal string on the wire;
    ``wps`` holds the patrol legs in order (none empty).

    Besides the field patterns, the row must pass the static row checks Core runs before
    it accepts a plan (contract 4.4, 9.3), because one failing row rejects the whole plan:
    ``force`` from the list of 9.7 (an unknown force is ``unknown_force``); ``park`` exactly
    when the force is the ``utility_light`` vehicle (``bad_order``); 2 to 6 legs for
    ``patrol`` and none for any other order (``bad_waypoints``); ``alt2`` only after
    ``alt1``, and the site and its alternates all different (``bad_alternate``). ``beat``
    and ``role`` must come from the sets of 4.4: Core treats them as informational and only
    checks the code pattern, so this keeps the middleware inside the contract rather than
    avoiding a rejection. The checks that depend on the world (verdicts, the forces Core
    lists, ``patrol`` and ``park`` needing ``keeper: full``) stay with the caller."""

    row: str
    tier: int
    beat: str
    role: str
    site_id: str
    force: str
    order: str
    alt1: str = ""
    alt2: str = ""
    wps: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.wps, tuple):
            object.__setattr__(self, "wps", tuple(self.wps) if isinstance(self.wps, (list, tuple)) else self.wps)
        _need_pattern("Plan row id", self.row, _ROW_ID)
        _need_int("Plan row tier", self.tier, 0, 3)
        _need(self.beat in BEATS, "Plan row beat must be tripwire, objective, other_way, depth or vehicle")
        _need(self.role in ROLES, "Plan row role must be a role of contract 9.7")
        _need(self.force in FORCES, "Plan row force must be a force of contract 9.7")
        _need(self.order in ORDERS, "Plan row order must be defend, patrol, observe or park")
        _need((self.order == "park") == (self.force == "utility_light"),
              "Plan row order park goes with the utility_light vehicle and only with it")
        _need_pattern("Plan row site_id", self.site_id, _SITE_ID)
        _need_pattern("Plan row alt1", self.alt1, _SITE_ID, empty=True)
        _need_pattern("Plan row alt2", self.alt2, _SITE_ID, empty=True)
        _need(self.alt2 == "" or self.alt1 != "", "Plan row alt2 needs alt1")
        _need(self.alt1 == "" or self.alt1 != self.site_id, "Plan row alt1 must differ from its site")
        _need(self.alt2 == "" or self.alt2 not in (self.site_id, self.alt1),
              "Plan row alt2 must differ from its site and from alt1")
        _need(isinstance(self.wps, tuple) and len(self.wps) <= MAX_WAYPOINTS, "A plan row has at most six waypoints")
        for leg in self.wps:
            _need_pattern("Plan row waypoint", leg, _SITE_ID)
        if self.order == "patrol":
            _need(2 <= len(self.wps), "A patrol row has 2 to 6 waypoints")
        else:
            _need(not self.wps, "Only a patrol row carries waypoints")

    def wire(self) -> dict:
        legs = list(self.wps) + [""] * (MAX_WAYPOINTS - len(self.wps))
        return {
            "row": self.row, "tier": str(self.tier), "beat": self.beat, "role": self.role, "site_id": self.site_id,
            "force": self.force, "order": self.order, "alt1": self.alt1, "alt2": self.alt2,
            **{f"wp{index}": leg for index, leg in enumerate(legs, 1)},
        }


@dataclass(frozen=True, slots=True)
class WirePlan:
    """A plan as the sync carries it. ``soldiers`` is the middleware's sum of heads;
    Core recomputes it with its own head counts."""

    plan_id: str
    census_digest: int
    us_hq: str
    objective_site: str
    theme: str
    episode_kind: str
    rows: tuple[WireRow, ...]
    soldiers: int

    def __post_init__(self):
        if not isinstance(self.rows, tuple):
            object.__setattr__(self, "rows", tuple(self.rows) if isinstance(self.rows, (list, tuple)) else self.rows)
        _need_pattern("plan_id", self.plan_id, _OP_ID)
        _need_int("census_digest", self.census_digest, 0, INT32_MAX)
        _need_pattern("us_hq", self.us_hq, _SITE_ID)
        _need_pattern("objective_site", self.objective_site, _SITE_ID, empty=True)
        _need_pattern("theme", self.theme, _CODE)
        _need(self.episode_kind in EPISODE_KINDS, "episode_kind must be opening, redress, refill or operator")
        _need(isinstance(self.rows, tuple) and 1 <= len(self.rows) <= MAX_PLAN_ROWS, "A plan has 1 to 24 rows")
        _need(all(isinstance(row, WireRow) for row in self.rows), "Plan rows must be WireRow values")
        ids = [row.row for row in self.rows]
        _need(len(set(ids)) == len(ids), "Plan row ids must be unique")
        _need_int("soldiers", self.soldiers, 1, MAX_SOLDIERS)


# Order and defaults of contract 4.3. ``max_tier`` defaults to 1 here (the more
# careful value); ``for_scenario`` applies the per-scenario defaults.
@dataclass(frozen=True, slots=True)
class PolicySettings:
    policy_id: str = ""                 # empty: the operation id is used, as in the contract example
    keeper: str = "maintain"
    ledger: str = "guard"
    max_tier: int = 1
    grace_s: int = 90
    empty_s: int = 150
    unattended_s: int = 300
    redress_s: int = 900
    tombstone_s: int = 3600
    tombstone_m: int = 300
    tombstone_episodes: int = 2
    witness_m: int = 800
    witness_s: int = 1200
    contact_m: int = 150
    start_m: int = 400
    popin_m: int = 600
    step_start_m: int = 900
    defend_m: int = 20
    hazard_m: int = 25
    relocate_m: int = 40
    native_m: int = 40
    hazard_query: int = 1
    clear_wire: int = 0
    clear_wire_m: int = 12
    settle_s: int = 60
    settle_heal: int = 1
    treat: int = 1
    treat_cap: int = 6
    blood_ok: int = 70
    bleed_s: int = 30
    restore_budget: int = 3
    restore_window_s: int = 21600
    topup_cap: int = 6
    muster_s: int = 0
    scale_s: int = 0
    native_reserve: int = 0
    scenario_reserve: int = 0
    assumed_limit: int = 64
    fps_floor: int = 22
    post_rows: int = 12
    max_body: int = 30000

    def __post_init__(self):
        for item in fields(self):
            value = getattr(self, item.name)
            if item.name in ("policy_id", "keeper", "ledger"):
                continue
            if isinstance(value, bool):        # flags may be given as booleans; the wire carries 0 or 1
                object.__setattr__(self, item.name, int(value))
            elif type(value) is not int:
                raise ValueError(f"Policy {item.name} must be an integer")
        _need_pattern("policy_id", self.policy_id, _OP_ID, empty=True)
        _need(self.keeper in ("observe", "maintain", "full", "halt"), "Policy keeper must be observe, maintain, full or halt")
        _need(self.ledger in LEDGER_MODES, "Policy ledger must be observe, guard or enforce")
        # Core's clamps (4.3). The middleware may be more careful than Core, never less.
        for name, low, high in _POLICY_RANGES:
            _need_int(f"Policy {name}", getattr(self, name), low, high)
        for name, low, high in (("redress_s", 600, 86400), ("tombstone_s", 900, 86400),
                                ("muster_s", 30, 300), ("scale_s", 300, 900)):
            value = getattr(self, name)
            _need(value == 0 or low <= value <= high, f"Policy {name} must be 0 or {low} to {high}")
        _need(self.unattended_s >= self.empty_s, "Policy unattended_s must be at least empty_s")
        _need(self.defend_m + 5 <= self.hazard_m, "Policy hazard_m must be at least defend_m + 5")

    @classmethod
    def for_scenario(cls, scenario: str, keeper: str = "maintain", **overrides) -> "PolicySettings":
        """Contract defaults for one scenario: ``max_tier`` 2 on ``ai_war_everon`` and 1 on
        ``conflict`` in ``maintain``, 3 in ``full``; on ``relay_rush`` the standby tier 0
        (the population prior may raise it, never above 2: Relay Rush only seeds a pre-round
        standby), ``empty_s`` at least 150, ``scenario_reserve`` at least 24 and ``scale_s``
        forced to 0. Overrides are applied before the Relay Rush limits; a value that is not
        an integer is left for the field checks to refuse. Oversized integer settings
        subject to errata E12 are clamped before constructing the wire policy."""
        if scenario == "relay_rush":
            tier = 0
        elif keeper == "full":
            tier = 3
        else:
            tier = {"ai_war_everon": 2, "conflict": 1}.get(scenario, 0)
        values = {"keeper": keeper, "max_tier": tier, **overrides}

        def limit(name: str, default: int, bound) -> None:
            value = values.get(name, default)
            values[name] = bound(value) if type(value) is int else value

        if scenario == "relay_rush":
            limit("max_tier", 0, lambda value: min(2, value))
            limit("empty_s", 150, lambda value: max(150, value))
            empty_s = values["empty_s"] if type(values["empty_s"]) is int else 150
            limit("unattended_s", 300, lambda value: max(empty_s, value))
            limit("scenario_reserve", 24, lambda value: max(24, value))
            values["scale_s"] = 0
        for name, ceiling in _POLICY_CEILINGS.items():
            value = values.get(name)
            if type(value) is int:
                values[name] = min(value, ceiling)
        return cls(**values)


# E12: Core clamps these settings to the same ceilings.
_POLICY_CEILINGS = {
    "unattended_s": 86_400, "witness_s": 604_800,
    "restore_window_s": 604_800, "scenario_reserve": 1_024,
}


_POLICY_RANGES = (
    ("max_tier", 0, 3), ("grace_s", 30, 180), ("empty_s", 90, 1800), ("unattended_s", 90, _POLICY_CEILINGS["unattended_s"]),
    ("redress_s", 0, 86400), ("tombstone_s", 0, 86400), ("tombstone_m", 150, 1000), ("tombstone_episodes", 1, 8),
    ("witness_m", 400, METRES_MAX), ("witness_s", 1200, _POLICY_CEILINGS["witness_s"]), ("contact_m", 100, 300),
    ("start_m", 350, METRES_MAX), ("popin_m", 500, METRES_MAX), ("step_start_m", 700, METRES_MAX),
    ("defend_m", 10, 50), ("hazard_m", 15, 60), ("relocate_m", 0, 40), ("native_m", 30, METRES_MAX),
    ("hazard_query", 0, 1), ("clear_wire", 0, 1), ("clear_wire_m", 5, 30), ("settle_s", 0, 120),
    ("settle_heal", 0, 1), ("treat", 0, 1), ("treat_cap", 1, 12), ("blood_ok", 50, 95), ("bleed_s", 10, 120),
    ("restore_budget", 1, 5), ("restore_window_s", 3600, _POLICY_CEILINGS["restore_window_s"]), ("topup_cap", 1, 12),
    # native_reserve: at most 0.25 L (4.3). The ledger's L is the engine AI limit when it reads
    # 16 to 1024 and assumed_limit (16 to 1024) otherwise, so L never exceeds 1024.
    ("muster_s", 0, 300), ("scale_s", 0, 900), ("native_reserve", 0, 256), ("scenario_reserve", 0, _POLICY_CEILINGS["scenario_reserve"]),
    ("assumed_limit", 16, 1024), ("fps_floor", 15, 1000), ("post_rows", 4, 16), ("max_body", 20000, 60000),
)


# ── Builders (contract 4 and 5.4) ──

_HEADER_FIELDS = ("version", "session_id", "outcome_ack", "want_facts", "sites")


def sync_header(session_id: str, outcome_ack: int, *, want_facts: bool, sites: bool) -> dict:
    """The ``core_opening_sync`` object with no operation (4.2). ``outcome_ack`` is the
    highest outcome ``seq`` the middleware has durably recorded for this session."""
    _need_pattern("session_id", session_id, _SESSION_ID)
    _need_int("outcome_ack", outcome_ack, 0, INT32_MAX)
    sync = {
        "version": 1, "session_id": session_id, "outcome_ack": outcome_ack,
        "want_facts": 1 if want_facts else 0, "sites": 1 if sites else 0,
        "revision": 0, "operation_id": "", "action": "none",
    }
    assert_game_readable({SYNC_KEY: sync})
    return sync


def _operation(header: dict, revision: int, operation_id: str, action: str) -> dict:
    _need(isinstance(header, dict) and all(name in header for name in _HEADER_FIELDS),
          "An operation is built on a sync_header() result")
    _need_int("version", header["version"], 1, 1)
    _need_pattern("session_id", header["session_id"], _SESSION_ID)
    _need_int("outcome_ack", header["outcome_ack"], 0, INT32_MAX)
    _need_int("want_facts", header["want_facts"], 0, 1)
    _need_int("sites", header["sites"], 0, 1)
    _need_int("revision", revision, 1, INT32_MAX)
    _need_pattern("operation_id", operation_id, _OP_ID)
    sync = {name: header[name] for name in _HEADER_FIELDS}
    sync.update(revision=revision, operation_id=operation_id, action=action)
    return sync


def policy_operation(header: dict, revision: int, operation_id: str, policy: PolicySettings,
                     zones: list[Zone]) -> tuple[dict, list[dict]]:
    """A ``policy`` operation (4.3): the sync object and the ``core_opening_zones`` rows.
    Zones replace the previous set atomically; ``zones`` in the sync is their count."""
    _need(isinstance(policy, PolicySettings), "policy must be a PolicySettings value")
    zones = list(zones)
    _need(len(zones) <= MAX_ZONES and all(isinstance(zone, Zone) for zone in zones),
          "A policy carries at most 64 Zone values")
    sync = _operation(header, revision, operation_id, "policy")
    for item in fields(policy):
        sync[item.name] = getattr(policy, item.name)
    sync["policy_id"] = policy.policy_id or operation_id
    sync["zones"] = len(zones)
    rows = [zone.wire() for zone in zones]
    assert_game_readable({SYNC_KEY: sync, ZONES_KEY: rows})
    return sync, rows


def plan_operation(header: dict, revision: int, operation_id: str, plan: WirePlan) -> tuple[dict, list[dict]]:
    """A ``plan`` operation (4.4): the sync object and the ``core_opening_rows`` rows."""
    _need(isinstance(plan, WirePlan), "plan must be a WirePlan value")
    sync = _operation(header, revision, operation_id, "plan")
    sync.update(plan_id=plan.plan_id, census_digest=plan.census_digest, us_hq=plan.us_hq,
                objective_site=plan.objective_site, theme=plan.theme, episode_kind=plan.episode_kind,
                rows=len(plan.rows), soldiers=plan.soldiers)
    rows = [row.wire() for row in plan.rows]
    assert_game_readable({SYNC_KEY: sync, ROWS_KEY: rows})
    return sync, rows


def simple_operation(header: dict, revision: int, operation_id: str,
                     action: Literal["clear", "stand_down"]) -> dict:
    """A ``clear`` or ``stand_down`` operation (4.5): header fields only."""
    _need(action in ("clear", "stand_down"), "A simple operation is clear or stand_down")
    sync = _operation(header, revision, operation_id, action)
    assert_game_readable({SYNC_KEY: sync})
    return sync


def sites_reply(next_offset: int, probe_seq: int, probes: list[Probe]) -> dict:
    """The sites route reply (5.4). ``probe_seq`` is 0 without probes and otherwise one
    more than the last batch Core answered. One site may be asked for two uses (a patrol
    row's site is also a waypoint); the same (site, use) twice is refused."""
    probes = list(probes)
    _need_int("next_offset", next_offset, -1, MAX_ENUMERATED)
    _need_int("probe_seq", probe_seq, 0, INT32_MAX)
    _need(len(probes) <= MAX_PROBES_PER_REPLY and all(isinstance(probe, Probe) for probe in probes),
          "A sites reply carries at most 24 Probe values")
    _need((probe_seq == 0) == (not probes), "probe_seq is 0 exactly when no probes are attached")
    keys = [(probe.site_id, probe.use) for probe in probes]
    _need(len(set(keys)) == len(keys), "A probe batch asks about each site and use once")
    reply = {"next_offset": next_offset, "probe_seq": probe_seq, "probes": [probe.wire() for probe in probes]}
    assert_game_readable(reply)
    return reply


# ── Structural guard (rules R1 to R6) ──

def assert_game_readable(reply: dict) -> None:
    """Fail (``AssertionError``) unless the keys this module owns have a shape Core can read.

    Checked when present: ``core_runtime_v1`` is the boolean ``true``; ``core_opening_sync``
    is an object of ``int`` (not boolean, signed 32-bit) and ASCII ``string`` members only;
    ``core_opening_rows``, ``core_opening_zones`` and ``probes`` are arrays of objects whose
    members are all ASCII strings, so no array or number sits inside an array element;
    ``next_offset`` and ``probe_seq`` are integers; rows travel only with ``action: plan``,
    zones only with ``action: policy``, and each count in the sync equals its array length;
    the parse bounds of 4.7 and 5.4 hold (at most 64 sync scalars, 24 rows, 64 zones, 24 probes).
    Other reply keys (the legacy batch, Dynamic World and Director syncs, placeables) have
    their own readers and are not judged here.
    """
    def fail(message: str) -> None:
        raise AssertionError(message)

    if not isinstance(reply, dict):
        fail("A reply is a JSON object")
    for key in reply:
        if not isinstance(key, str) or not key.isascii():
            fail("Reply keys are ASCII strings")
    if HELLO_KEY in reply and reply[HELLO_KEY] is not True:
        fail("The hello is the boolean true")
    for key in ("next_offset", "probe_seq"):
        if key in reply and (type(reply[key]) is not int or not INT32_MIN <= reply[key] <= INT32_MAX):
            fail(f"{key} is an integer")
    sync = reply.get(SYNC_KEY)
    if SYNC_KEY in reply:
        if not isinstance(sync, dict):
            fail("core_opening_sync is an object")
        if len(sync) > MAX_SYNC_MEMBERS:
            fail(f"core_opening_sync carries at most {MAX_SYNC_MEMBERS} scalars")
        for member, value in sync.items():
            if not isinstance(member, str) or not member.isascii():
                fail("Sync member names are ASCII strings")
            if type(value) is int:
                if not INT32_MIN <= value <= INT32_MAX:
                    fail(f"Sync member {member} is outside signed 32-bit")
            elif type(value) is str:
                if not value.isascii():
                    fail(f"Sync member {member} is not ASCII")
            else:
                fail(f"Sync member {member} must be an int or a string (no float, bool, object or array)")
    for key, most in ((ROWS_KEY, MAX_PLAN_ROWS), (ZONES_KEY, MAX_ZONES), ("probes", MAX_PROBES_PER_REPLY)):
        if key not in reply:
            continue
        rows = reply[key]
        if not isinstance(rows, list):
            fail(f"{key} is an array")
        if len(rows) > most:
            fail(f"{key} carries at most {most} rows")
        for index, row in enumerate(rows):
            if isinstance(row, list):
                fail(f"{key}[{index}] is an array inside an array element")
            if not isinstance(row, dict):
                fail(f"{key}[{index}] is an object")
            for member, value in row.items():
                if isinstance(value, (list, tuple)):
                    fail(f"{key}[{index}].{member} is an array inside an array element")
                if type(value) is not str:
                    fail(f"{key}[{index}].{member} is a row member that is not a string")
                if not isinstance(member, str) or not member.isascii() or not value.isascii():
                    fail(f"{key}[{index}].{member} is not ASCII")
    action = sync.get("action") if isinstance(sync, dict) else None
    if ROWS_KEY in reply:
        if action != "plan":
            fail("core_opening_rows travels only with action plan")
        if sync.get("rows") != len(reply[ROWS_KEY]):
            fail("The sync rows count must equal the core_opening_rows length")
    if ZONES_KEY in reply:
        if action != "policy":
            fail("core_opening_zones travels only with action policy")
        if sync.get("zones") != len(reply[ZONES_KEY]):
            fail("The sync zones count must equal the core_opening_zones length")


# ── The fold (contract 8) ──

_FOLD_MOD = 65521


def fold(text: str) -> int:
    """Two Adler lanes modulo 65,521 over the ASCII codes of ``text``, integer arithmetic only.

    Every intermediate stays below 2^31 - 1, as in Enforce Script, so Core, the middleware
    and the atlas generator compute the same value. Non-ASCII text raises ``ValueError``.
    """
    a = 1
    c = 0
    for code in text.encode("ascii"):
        a = (a + code) % _FOLD_MOD
        c = (c + a) % _FOLD_MOD
    return (c % 32768) * 65536 + a


def census_digest(rows: list[tuple[str, str]]) -> int:
    """The census digest: the fold of ``site_id + ":" + kind + "\\n"`` for every enumerated
    row, in ascending ``site_id`` order (ASCII code point order; ``kind`` breaks a tie)."""
    return fold("".join(f"{site_id}:{kind}\n" for site_id, kind in sorted(rows)))


_SITE_BYTES = frozenset(b"abcdefghijklmnopqrstuvwxyz0123456789_")


def long_id(raw: str) -> str:
    """A site id in the wire alphabet (5.2): lower-cased, every character outside
    ``a-z0-9_`` replaced by ``_``, and an id longer than 40 characters cut to 34 characters
    plus ``_`` plus the last five lower-case hexadecimal digits (zero-padded) of the fold of
    the whole lower-cased, sanitised id. A result passes through unchanged, so raw and
    already-built ids give the same site id.

    The rule is applied the way Core applies it to an Enforce Script string: only ``A-Z``
    are lower-cased (``string.ToLower`` works with ASCII characters only) and every byte of
    the UTF-8 text outside ``a-z0-9_`` becomes one ``_``, so a non-ASCII character gives one
    ``_`` per byte and is never folded into an ASCII letter."""
    data = raw.encode("utf-8", "surrogatepass").lower()   # bytes.lower() changes A-Z only
    text = "".join(chr(code) if code in _SITE_BYTES else "_" for code in data)
    if len(text) <= 40:
        return text
    return f"{text[:34]}_{fold(text) % 0x100000:05x}"
