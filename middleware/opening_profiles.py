"""Scenario profiles and the readiness check for the Core opening runtime.

One expectation profile per (terrain, scenario) says what a game should have ready before
anyone joins it:

* ``everon``: terrain ``everon``, scenario ``ai_war_everon`` (custom Conflict, Core component);
* ``relay_rush``: terrain ``everon``, scenario ``relay_rush`` (native rounds left alone);
* ``arland``: terrain ``arland``, scenario ``conflict`` (stock Conflict, Core hook, Director).

``evaluate`` turns one report into checks, each ``ok``, ``pending``, ``degraded``, ``failed``
or ``unsupported`` with a reason code and an evidence grade, plus an overall state:
``ready``, ``preparing``, ``degraded``, ``unsupported``, ``stale`` or ``off``.
``health_scalars`` flattens a result into the ``opening`` object of ``/api/health``
(contract 12). Section numbers in comments are the opening wire contract's
(docs/OPENING_PROTOCOL.md).

Rules the check keeps everywhere:

* Staffed means fit members equal planned (contract 3.2). A row with a member bleeding or
  unconscious, below 70 % blood or below 50 % health is never ``ready``, whatever the row
  state or Core's ``posts_ready`` count says. Never "alive above zero", never "alive equals
  planned".
* Rows players have touched (``engaged``, ``cleared``, ``lost_seen``) are not faults: the
  keeper never respawns what players just cleared.
* Only rows of the plan in force are judged. ``withdrawn`` rows (an earlier plan's groups) and
  ``legacy`` rows (authored squads seeded once by the legacy path, observed only) are reported
  by Core but are not plan rows: Core leaves both out of ``plan.posts_live`` and
  ``plan.posts_ready``, and so does this check (posts, bleeding, attrition, refill).
* Core sends live rows first but at most one page of them (``post_rows``; 6 and 3 rows at shed
  steps 2 and 6, 7.2). The contract rotates the page (3.2) without saying that live rows which
  do not fit rotate too, and the Core keeper never sends them. Live rows that are not on the
  page are judged from Core's own ``plan.posts_ready`` count; when it does not cover them the
  posts check stays ``pending``.
* Evidence grade ``reported`` means the game sent a ``core_runtime`` envelope (Core 1.0.15);
  ``inferred`` means it sent none (Core 1.0.14 or the game-side kill switch). Without a runtime
  the overall state is at best ``unsupported``.
* Nothing raises on a malformed input. Every check id and reason is a code
  (``^[a-z0-9_]{0,40}$``).

Two checks need a time window the wire does not carry: unattended attrition "in the last
hour" (the wire's ``attrition``, ``heals`` and ``treated`` count since the plan was applied,
3.2) and a tier 0 row failed "for more than 600 s while empty". A small process memory keeps,
for the current session and plan only, when each row's attrition counters last changed and
since when a tier 0 row has been failed. It is updated only when a value changes, so
evaluating the same report twice changes nothing. After a middleware restart a row that
already carries an attrition class counts as new for one hour: the check may over-report,
never under-report. The counters are taken as monotonic, so an older report arriving late
changes nothing. The same memory remembers the last Core runtime seen in this process, so a
game that negotiated earlier and now sends none reads ``no_core_runtime_reported`` instead of
``core_runtime_missing`` (``last_runtime_seen`` gives its build and session for the pane). The
clock is ``time.monotonic`` unless a caller passes a finite ``now``.

Optional inputs beyond the frozen signature (keyword-only; leaving them out keeps the frozen
behaviour): ``evaluate(..., policy=PolicySettings, expected_revision=int)`` and
``health_scalars(..., policy=PolicySettings)``. ``policy`` is the policy the middleware last
built for this game, with the ``policy_id`` it sent; the policy check then requires the echo
to carry that ``policy_id`` and its keeper, and the fitness and frame-rate floors are its
``blood_ok`` and ``fps_floor`` (otherwise the pinned defaults 70 and 22). Echoed numbers are
never compared: Core clamps some and defers others (4.3), which would hold the check pending.
``expected_revision`` is the revision of the newest operation the middleware wrote for this
session; while Core reports a lower ``revision`` the plan check is ``pending``.

The only I/O is loading the terrain atlas through ``terrain_atlas.load_atlas`` (cached
there). Nothing here mints ids, writes files or calls a model.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Literal

from opening_wire import (
    MAX_ZONES,
    CoreOpening,
    CoreRuntime,
    PolicySettings,
    PostRow,
    effective,
    parse_core_opening,
    parse_core_runtime,
    shown,
)

__all__ = [
    "Check", "ProfileResult", "Profile", "PROFILES", "CHECK_IDS", "CHECK_STATES", "STATES", "GRADES",
    "MODES", "OPENING_HEALTH_FIELDS",
    "profile_for", "evaluate", "health_scalars", "reset_memory", "last_runtime_seen",
]

# ── Codes ──

OK = "ok"
PENDING = "pending"
DEGRADED = "degraded"
FAILED = "failed"
UNSUPPORTED = "unsupported"
CHECK_STATES = (OK, PENDING, DEGRADED, FAILED, UNSUPPORTED)
STATES = ("ready", "preparing", "degraded", "unsupported", "stale", "off")
GRADES = ("reported", "inferred")
MODES = ("off", "observe", "maintain", "full")            # GODMODE_OPENING_MODE
_EXPECTED_KEEPER = {"observe": "observe", "maintain": "maintain", "full": "full"}
_CODE = re.compile(r"[a-z0-9_]{0,40}")

# ── Numbers (the pinned table; the policy echo carries neither blood_ok nor fps_floor) ──

REPORT_FRESH_S = 75                       # a report within 75 s, the dashboard's staleness window
HEALTH_OK = 50                            # fixed fitness floor (contract 3.2)
BLOOD_OK = PolicySettings().blood_ok      # 70: the default the middleware sends (4.3)
FPS_FLOOR = PolicySettings().fps_floor    # 22
ATTRITION_WINDOW_S = 3600                 # "in the last hour"
REFILL_AFTER_S = 600                      # tier 0 row failed this long while empty: a refill is due
STARTER_REFRESH_S = 1800                  # the starter is refreshed at half its 3,600 s timeout, so an
                                          # active hold younger than this has 30 minutes or more left
_ATTRITION_CLASSES = frozenset({"spawn_injury", "bleed_out", "steady"})   # unknown counts as steady (3.2)
_PLAYED = frozenset({"engaged", "cleared", "lost_seen"})                    # latched by players (9.1)
_NOT_PLAN = frozenset({"withdrawn", "legacy"})     # reported, but outside plan.posts_live (Core keeper)
_IN_PROGRESS = frozenset({"planned", "validating", "seeding", "settling", "restoring", "parked"})
_REFILL_STATES = frozenset({"rejected", "retired", "blocked"})
_REFILL_NEUTRAL = frozenset({"planned", "validating"})     # a blocked row retries through validating
_REFILL_PHASES = frozenset({"empty", "unattended"})
# Ack reasons that only say "not now": the exchange retries when the situation changes (9.3).
_SITUATIONAL_ACKS = frozenset({"no_policy", "facts_not_ready", "census_changed", "match_ended", "match_live",
                               "players_connected", "cooldown", "episode_open"})

OPENING_HEALTH_FIELDS = ("mode", "mode_source", "keeper", "state", "phase", "posts_ready", "posts_planned",
                         "posts_bleeding", "plan_revision", "draw", "ledger_total", "ledger_limit",
                         "core_build", "atlas")


# ── Results ──

@dataclass(frozen=True, slots=True)
class Check:
    id: str
    state: str
    reason: str
    grade: Literal["reported", "inferred"]


@dataclass(frozen=True, slots=True)
class ProfileResult:
    terrain: str
    scenario: str
    state: str
    checks: tuple[Check, ...]

    def check(self, check_id: str) -> Check | None:
        return next((item for item in self.checks if item.id == check_id), None)

    def as_dict(self) -> dict:
        """JSON-ready form for the dashboard read model. Codes only; no positions or identifiers."""
        return {
            "terrain": self.terrain, "scenario": self.scenario, "state": self.state,
            "checks": [{"id": item.id, "state": item.state, "reason": item.reason, "grade": item.grade}
                       for item in self.checks],
        }


# ── Profiles (the readiness table; a "-" cell is a check the profile does not list) ──

CHECK_IDS = ("runtime", "atlas", "draw", "world", "census", "policy", "plan", "posts", "bleeding", "attrition",
             "refill", "band", "starter", "supply_route", "ledger", "keep_clear", "director")
_COMMON = ("runtime", "atlas", "draw", "world", "census", "policy", "plan", "posts", "bleeding", "attrition",
           "refill")


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    terrain: str
    scenario: str
    checks: tuple[str, ...]
    starter: str          # "objective" (an objective base named), "hold" (the Arland starter hold) or ""


PROFILES: dict[tuple[str, str], Profile] = {
    ("everon", "ai_war_everon"): Profile(
        "everon", "everon", "ai_war_everon",
        _COMMON + ("band", "starter", "supply_route", "ledger"), "objective"),
    ("everon", "relay_rush"): Profile(
        "relay_rush", "everon", "relay_rush",
        _COMMON + ("ledger", "keep_clear"), ""),
    ("arland", "conflict"): Profile(
        "arland", "arland", "conflict",
        _COMMON + ("band", "starter", "ledger", "director"), "hold"),
}


def profile_for(terrain: str | None, scenario: str | None) -> str | None:
    """The profile name for a (terrain, scenario) pair, or ``None`` when no profile exists."""
    if not isinstance(terrain, str) or not isinstance(scenario, str):
        return None
    profile = PROFILES.get((terrain, scenario))
    return profile.name if profile else None


# ── Process memory (the two time windows and the "negotiated earlier" latch) ──

@dataclass(slots=True)
class _Row:
    site_id: str
    tier: int
    attrition: str                         # effective class (unknown -> steady)
    counters: tuple[int, int, int, int]    # heals, treated, unseen_losses, restores: highest seen
    changed_at: float | None               # last change while the class is in the window set
    failed_since: float | None             # tier 0: rejected, retired or blocked while empty and idle


class _Memory:
    MAX_ROWS = 32                          # a plan holds at most 24 rows

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.runtime_seen: tuple[str, str] | None = None     # (build, session_id)
        self.key: tuple[str, str] | None = None              # (session_id, plan_id)
        self.rows: dict[str, _Row] = {}

    def see_runtime(self, runtime: CoreRuntime) -> None:
        self.runtime_seen = (runtime.build, runtime.session_id)

    def observe(self, runtime: CoreRuntime, opening: CoreOpening, now: float) -> None:
        key = (runtime.session_id, opening.plan.plan_id)
        if key != self.key:                # one session and one plan only; a new plan starts clean
            self.key, self.rows = key, {}
        phase = runtime.presence.effective_phase if runtime.presence else "live"
        idle_empty = phase in _REFILL_PHASES and effective("episode_state", opening.episode.state) == "idle"
        for row in opening.posts:
            # An earlier plan's withdrawn row may reuse a row id; legacy rows are not plan rows.
            if row.effective_state not in _NOT_PLAN:
                self._observe_row(row, idle_empty, now)
        while len(self.rows) > self.MAX_ROWS:
            self.rows.pop(next(iter(self.rows)))

    def _observe_row(self, row: PostRow, idle_empty: bool, now: float) -> None:
        attrition = row.effective_attrition
        counters = (row.heals, row.treated, row.unseen_losses, row.restores)
        previous = self.rows.get(row.row)
        if previous is None:               # first sight: a class already present counts as now
            changed_at = now if attrition in _ATTRITION_CLASSES else None
            failed_since = None
        else:
            # The counters only grow within one session and plan, so a lower value is an older
            # report arriving late: it neither re-arms the window nor lowers the high-water mark.
            grew = any(new > old for new, old in zip(counters, previous.counters))
            counters = tuple(max(new, old) for new, old in zip(counters, previous.counters))
            changed = attrition != previous.attrition or row.site_id != previous.site_id or grew
            changed_at = now if changed and attrition in _ATTRITION_CLASSES else previous.changed_at
            failed_since = previous.failed_since
        state = row.effective_state
        if row.tier == 0 and idle_empty and state in _REFILL_STATES:
            failed_since = now if failed_since is None else failed_since
        elif not (idle_empty and state in _REFILL_NEUTRAL):
            failed_since = None
        self.rows[row.row] = _Row(row.site_id, row.tier, attrition, counters, changed_at, failed_since)

    def recent_attrition(self, now: float) -> list[str]:
        return [item.attrition for _, item in sorted(self.rows.items())
                if item.attrition in _ATTRITION_CLASSES and item.changed_at is not None
                and now - item.changed_at < ATTRITION_WINDOW_S]

    def refill_due(self, now: float) -> bool:
        return any(item.tier == 0 and item.failed_since is not None and now - item.failed_since >= REFILL_AFTER_S
                   for item in self.rows.values())


_MEMORY = _Memory()
_clock = time.monotonic


def reset_memory() -> None:
    """Forget the time windows and the last runtime seen (tests; a process restart does the same)."""
    _MEMORY.reset()


def last_runtime_seen() -> dict | None:
    """``{"build", "session_id"}`` of the last Core runtime seen in this process, for the pane's
    "No Core runtime reported" state (``DESIGN.md`` 7.2); ``None`` before any. No player data."""
    if _MEMORY.runtime_seen is None:
        return None
    build, session_id = _MEMORY.runtime_seen
    return {"build": build, "session_id": session_id}


# ── Input helpers (never raise) ──

def _load_atlas(terrain: str) -> object | None:
    """``terrain_atlas.load_atlas``; ``None`` when the module or the terrain's atlas is missing."""
    try:
        from terrain_atlas import load_atlas
        return load_atlas(terrain)
    except Exception:          # a missing module, an unknown terrain or a corrupt file is "atlas_missing"
        return None


def _int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _code(value: object) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "unknown"


def _as_runtime(value: object) -> CoreRuntime | None:
    return value if isinstance(value, CoreRuntime) else parse_core_runtime(value)


def _as_opening(value: object) -> CoreOpening | None:
    return value if isinstance(value, CoreOpening) else parse_core_opening(value)


def _paired(runtime: CoreRuntime | None, opening: CoreOpening | None) -> CoreOpening | None:
    """The opening envelope only beside a full runtime of the same session (contract 3)."""
    if runtime is None or not runtime.is_full or opening is None or opening.session_id != runtime.session_id:
        return None
    return opening


def _is_stale(report_age_s: object) -> bool:
    if isinstance(report_age_s, bool) or not isinstance(report_age_s, (int, float)):
        return True
    if math.isnan(report_age_s) or math.isinf(report_age_s):
        return True
    return report_age_s > REPORT_FRESH_S


def _mode(value: object) -> str:
    return value if isinstance(value, str) and value in MODES else "unknown"


def _policy(value: object) -> PolicySettings | None:
    return value if isinstance(value, PolicySettings) else None


def _revision(value: object) -> int | None:
    number = _int(value)
    return number if number is not None and number >= 0 else None


def _now(value: object) -> float:
    """The caller's time when it is a finite number, else the module clock. A NaN or an infinity
    stored in the windows would silence them for good."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return float(_clock())
    return float(value)


def _draw(runtime: CoreRuntime | None) -> str:
    facts = runtime.facts if runtime is not None else None
    return facts.hq_us if facts is not None and facts.ready else ""


# ── Row verdicts ──

def _row_verdict(row: PostRow, blood_ok: int = BLOOD_OK) -> tuple[str, str]:
    """(state, reason) of one plan row against "staffed equals planned" (contract 3.2)."""
    state = row.effective_state          # unknown -> blocked (9.1)
    if state in _PLAYED:
        return OK, "played"
    if state == "withdrawn":
        return OK, "withdrawn"
    if state in _IN_PROGRESS:
        return PENDING, state
    if state == "blocked":
        reason = shown("post_reason", row.reason)
        return PENDING, reason or "blocked"
    if state != "ready" and state != "degraded":     # lost, rejected, retired, removed, legacy
        return DEGRADED, state
    unfit = _unfit_reason(row, blood_ok)
    if state == "degraded":
        return DEGRADED, unfit or state
    return (DEGRADED, unfit) if unfit else (OK, "")


def _unfit_reason(row: PostRow, blood_ok: int = BLOOD_OK) -> str:
    if row.incap > 0:
        return "incapacitated"
    if row.bleeding > 0:
        return "bleeding"
    if 0 <= row.blood_min < blood_ok:
        return "low_blood"
    if 0 <= row.hp_min < HEALTH_OK:
        return "low_health"
    # Fit members are a subset of the living ones; a row short of living members is short,
    # whatever the staffed count says.
    if row.staffed != row.planned or row.alive < row.planned:
        return "understaffed"
    return ""


def _counted(row: PostRow) -> bool:
    """Rows the bleeding counts look at: plan rows (not withdrawn, not legacy), not played."""
    state = row.effective_state
    return state not in _NOT_PLAN and state not in _PLAYED


def _live_rows(opening: CoreOpening) -> list[PostRow]:
    """Rows of live tiers in the plan in force, as Core counts ``plan.posts_live``: withdrawn
    rows belong to an earlier plan and legacy rows are observed authored squads."""
    tier_live = opening.plan.tier_live
    return [row for row in opening.posts if row.tier <= tier_live and row.effective_state not in _NOT_PLAN]


def _unseen_live(opening: CoreOpening, rows: list[PostRow]) -> tuple[int, int]:
    """(live rows not on this page, how many of them Core counts ``ready``). The Core keeper cuts
    the live rows at the page size (7.2) and never sends the rest, so its ``plan.posts_ready`` is
    the only report of them. Visible rows Core calls ``ready`` are taken off that count first."""
    unseen = opening.plan.posts_live - len(rows)
    if unseen <= 0:
        return 0, 0
    visible_ready = sum(1 for row in rows if row.effective_state == "ready")
    return unseen, max(0, min(unseen, opening.plan.posts_ready - visible_ready))


# ── The evaluation context ──

@dataclass(slots=True)
class _Context:
    profile: Profile
    terrain: str
    runtime: CoreRuntime | None
    opening: CoreOpening | None
    opening_reason: str
    starter: object
    side_ops: object
    director_live: object
    keep_clear_zones: int | None
    stale: bool
    mode: str
    seen_before: bool
    now: float
    policy: PolicySettings | None = None
    expected_revision: int | None = None

    @property
    def full(self) -> bool:
        return self.runtime is not None and self.runtime.is_full

    @property
    def keeper(self) -> str:
        return effective("keeper", self.opening.policy.keeper) if self.opening else "none"

    @property
    def blood_ok(self) -> int:
        return self.policy.blood_ok if self.policy is not None else BLOOD_OK

    @property
    def fps_floor(self) -> int:
        return self.policy.fps_floor if self.policy is not None else FPS_FLOOR

    @property
    def phase(self) -> str | None:
        if not self.full or self.runtime.presence is None:
            return None
        return self.runtime.presence.effective_phase

    @property
    def missing_reason(self) -> str:
        return "no_core_runtime_reported" if self.seen_before else "core_runtime_missing"


Verdict = tuple[str, str]


def _needs_runtime(ctx: _Context) -> Verdict | None:
    if ctx.runtime is None:
        return UNSUPPORTED, ctx.missing_reason
    if not ctx.full:
        return PENDING, "not_negotiated"
    return None


def _needs_opening(ctx: _Context) -> Verdict | None:
    gate = _needs_runtime(ctx)
    if gate is None and ctx.opening is None:
        return PENDING, ctx.opening_reason
    return gate


def _needs_keeper(ctx: _Context) -> Verdict | None:
    """Checks about keeper rows need a policy that lets the keeper act."""
    gate = _needs_opening(ctx)
    if gate is not None:
        return gate
    keeper = ctx.keeper
    if keeper == "none":
        return PENDING, "no_policy"
    if keeper == "observe":
        return UNSUPPORTED, "observe_mode"
    if keeper == "halt":
        return UNSUPPORTED, "halted"
    return None


# ── Checks ──

def _check_runtime(ctx: _Context) -> Verdict:
    """Core runtime negotiated and fresh (a report within 75 s)."""
    if ctx.stale:
        return FAILED, "report_stale"
    if ctx.runtime is None:
        return UNSUPPORTED, ctx.missing_reason
    if not ctx.full:
        return PENDING, "not_negotiated"
    return OK, ""


def _check_atlas(ctx: _Context) -> Verdict:
    """Atlas loaded for the terrain (also reported as ``opening.atlas`` in /api/health)."""
    if not ctx.terrain or _load_atlas(ctx.terrain) is None:
        return FAILED, "atlas_missing"
    return OK, ""


def _check_draw(ctx: _Context) -> Verdict:
    """The draw known (2.2 ``facts.ready``; ``draw_unknown`` once ``facts_timeout_s`` passed)."""
    gate = _needs_runtime(ctx)
    if gate is not None:
        return gate
    facts = ctx.runtime.facts
    if facts is None:
        return UNSUPPORTED, "facts_not_reported"
    if facts.draw_unknown:
        return FAILED, "draw_unknown"
    if not facts.ready or not facts.hq_us:
        return PENDING, "facts_not_ready"
    return OK, ""


def _check_world(ctx: _Context) -> Verdict:
    """The world was not restored from a stock save (2.2 ``facts.restored``: the keeper seeds nothing)."""
    gate = _needs_runtime(ctx)
    if gate is not None:
        return gate
    facts = ctx.runtime.facts
    if facts is None:
        return UNSUPPORTED, "facts_not_reported"
    if facts.restored:
        return FAILED, "restored_world"
    return OK, ""


def _check_census(ctx: _Context) -> Verdict:
    """Census complete, and usable sites for the draw (3.1 ``census``)."""
    gate = _needs_runtime(ctx)
    if gate is not None:
        return gate
    if not ctx.runtime.has("census"):
        return UNSUPPORTED, "census_not_supported"
    gate = _needs_opening(ctx)
    if gate is not None:
        return gate
    census = ctx.opening.census
    if not census.complete:
        return PENDING, "census_incomplete"
    if census.usable > 0:
        return OK, ""
    if census.pending > 0 or census.verdicts == 0:
        return PENDING, "probes_pending"
    return FAILED, "no_usable_sites"


def _check_policy(ctx: _Context) -> Verdict:
    """The policy echoed by the game is the middleware's (3.1 ``policy``): its keeper, and its
    ``policy_id`` when the caller passed the policy it sent."""
    gate = _needs_opening(ctx)
    if gate is not None:
        return gate
    keeper = ctx.keeper
    if keeper == "none":
        return PENDING, "no_policy"
    if keeper == "halt":
        return FAILED, "halted"
    if ctx.policy is not None:
        if ctx.policy.policy_id and ctx.opening.policy.policy_id != ctx.policy.policy_id:
            return PENDING, "policy_not_applied"
        expected = ctx.policy.keeper
    else:
        expected = _EXPECTED_KEEPER.get(ctx.mode)
    if expected is not None and keeper != expected:
        return PENDING, "policy_mismatch"
    return OK, ""


def _check_plan(ctx: _Context) -> Verdict:
    """The newest operation consumed and a plan for this draw in force (3.1 ``ack`` and ``plan``).
    A refusal that only says "not now" (9.3) leaves the plan in force standing, so it holds the
    check only while no plan is in force; any other refusal is a fault."""
    gate = _needs_runtime(ctx)
    if gate is not None:
        return gate
    if not ctx.runtime.has("plan"):
        return UNSUPPORTED, "plan_not_supported"
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    if ctx.expected_revision is not None and ctx.opening.revision < ctx.expected_revision:
        return PENDING, "operation_in_flight"
    ack, plan = ctx.opening.ack, ctx.opening.plan
    source = plan.effective_source
    rejected = ack.effective_status == "rejected"
    reason = shown("ack_reason", ack.reason) or "rejected"
    if rejected and ack.reason not in _SITUATIONAL_ACKS:
        return FAILED, reason
    if source == "none":
        return PENDING, reason if rejected else "no_plan"
    draw = _draw(ctx.runtime)
    if draw and plan.us_hq and plan.us_hq != draw:
        return FAILED, "draw_mismatch"
    if source == "authored":
        return PENDING, "authored_plan"
    if source == "stored":
        return OK, "stored_plan"
    return OK, ""


def _check_posts(ctx: _Context) -> Verdict:
    """Every live-tier row ready: staffed equals planned, nobody bleeding or unconscious (3.2)."""
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    plan = ctx.opening.plan
    if plan.effective_source == "none":
        return PENDING, "no_plan"
    if plan.rows == 0:
        return DEGRADED, "no_posts"
    rows = _live_rows(ctx.opening)
    verdicts = [_row_verdict(row, ctx.blood_ok) for row in rows]
    for state, reason in verdicts:
        if state == DEGRADED:
            return DEGRADED, reason
    unseen, unseen_ready = _unseen_live(ctx.opening, rows)
    if unseen_ready < unseen:            # live rows off the page that Core does not call ready
        return PENDING, "rows_not_reported"
    for state, reason in verdicts:
        if state == PENDING:
            return PENDING, reason
    if not rows and unseen == 0:
        return PENDING, "no_live_posts"
    return OK, ""


def _check_bleeding(ctx: _Context) -> Verdict:
    """No member bleeding or incapacitated right now (3.2 ``bleeding``, ``incap``)."""
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    rows = [row for row in ctx.opening.posts if _counted(row)]
    if any(row.incap > 0 for row in rows):
        return DEGRADED, "incapacitated"
    if any(row.bleeding > 0 for row in rows):
        return DEGRADED, "bleeding"
    return OK, ""


def _check_attrition(ctx: _Context) -> Verdict:
    """No row with unattended attrition spawn_injury, bleed_out or steady in the last hour, and
    no row at its hourly treatment cap (Core's own row reason ``treat_cap``, 9.2)."""
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    if any(row.reason == "treat_cap" and row.effective_state not in _NOT_PLAN for row in ctx.opening.posts):
        return DEGRADED, "treat_cap"
    recent = _MEMORY.recent_attrition(ctx.now)
    if recent:
        return DEGRADED, recent[0]
    return OK, ""


def _check_refill(ctx: _Context) -> Verdict:
    """No tier 0 row rejected, retired or blocked for more than 600 s while empty with the episode
    idle; otherwise a refill plan is pending (contract 6.6)."""
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    if ctx.phase not in _REFILL_PHASES or effective("episode_state", ctx.opening.episode.state) != "idle":
        return OK, ""
    if _MEMORY.refill_due(ctx.now):
        return PENDING, "refill_pending"
    return OK, ""


def _check_band(ctx: _Context) -> Verdict:
    """The peak band at most one above ``max_tier`` (``underserved_band`` otherwise)."""
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    if ctx.opening.episode.band_peak > ctx.opening.policy.max_tier + 1:
        return DEGRADED, "underserved_band"
    return OK, ""


def _check_starter(ctx: _Context) -> Verdict:
    if ctx.profile.starter == "objective":
        return _starter_objective(ctx)
    return _starter_hold(ctx)


def _starter_objective(ctx: _Context) -> Verdict:
    """Everon: the plan names an objective base."""
    gate = _needs_keeper(ctx)
    if gate is not None:
        return gate
    plan = ctx.opening.plan
    source = plan.effective_source
    if source == "none":
        return PENDING, "no_plan"
    if plan.objective_site:
        return OK, ""
    if source in ("wire", "stored"):
        return DEGRADED, "no_objective"
    return PENDING, "objective_pending"


def _starter_hold(ctx: _Context) -> Verdict:
    """Arland: the starter hold active with 30 minutes or more left, or done (yielded included).
    Read from the starter keeper's flat status (contract 12 ``starter``)."""
    starter = ctx.starter
    if not isinstance(starter, dict):
        return UNSUPPORTED, "starter_not_reported"
    state = starter.get("state")
    age_s = _int(starter.get("age_s"))
    if state == "active":
        phase = ctx.phase
        if age_s is None or age_s <= STARTER_REFRESH_S or phase in (None, "live"):
            return OK, ""
        # empty and unattended refresh at once; cooldown becomes empty within empty_s with nobody
        # connected, and the keeper refreshes then.
        if phase in _REFILL_PHASES or phase == "cooldown":
            return PENDING, "starter_refresh_due"
        return DEGRADED, "starter_short"     # connected, nobody deployed: never cancelled, so it runs short
    if state == "done":
        return OK, "starter_yielded" if starter.get("yielded") is True else "starter_done"
    if state == "issued":
        return PENDING, "starter_issued"
    if state == "refreshing":
        return PENDING, "starter_refreshing"
    if state == "exhausted":
        return FAILED, "starter_exhausted"
    if state == "off":
        return UNSUPPORTED, "starter_off"
    if state == "unsupported":
        return UNSUPPORTED, "starter_unsupported"
    return DEGRADED, "starter_unknown_state"


def _check_supply_route(ctx: _Context) -> Verdict:
    """Everon: a supply route on offer, with a decision source (rules, or a model that is
    available). The draw filter itself is the side-operation lane's; its status is read here."""
    status = ctx.side_ops
    if not isinstance(status, dict):
        return UNSUPPORTED, "side_operations_not_reported"
    state = status.get("state")
    routes = _int(status.get("routes")) or 0
    allowed = _int(status.get("allowed_routes"))
    if state == "unavailable" or routes <= 0:
        return FAILED, "no_supply_routes"
    if state == "routes_not_allowed" or (allowed is not None and allowed <= 0):
        return FAILED, "routes_not_allowed"
    if status.get("rules") is not True and status.get("model") != "available":
        return FAILED, "no_decision_source"
    if state == "not_permitted":
        return DEGRADED, "not_permitted"
    return OK, ""


def _check_ledger(ctx: _Context) -> Verdict:
    """The ledger inside its lines and the frame rate at or above 22 (2.2 ``ledger``)."""
    gate = _needs_runtime(ctx)
    if gate is not None:
        return gate
    ledger = ctx.runtime.ledger
    if ledger is None:
        return UNSUPPORTED, "ledger_not_reported"
    if not ledger.balanced:
        return DEGRADED, "ledger_unbalanced"
    if ledger.fps == 0:
        return PENDING, "fps_not_measured"
    if ledger.fps < ctx.fps_floor:
        return DEGRADED, "low_fps"
    if ledger.post > ledger.line_post:
        return DEGRADED, "over_line_post"
    core_owned = ledger.post + ledger.command + ledger.crew + ledger.placement + ledger.side_op
    if core_owned > ledger.line_other:
        return DEGRADED, "over_line_other"
    if ledger.limit > 0 and max(ledger.active, ledger.total) + ledger.reserved > ledger.limit:
        return DEGRADED, "over_engine_limit"
    return OK, ""


def _check_keep_clear(ctx: _Context) -> Verdict:
    """Relay Rush: keep-clear data present, the circles held by the game, and nothing placed while
    anyone is connected: ``topup`` and ``scale`` are never advertised (2.3), and no plan row
    reports a connect-time top-up (``topups``: a treatment or a rebuild, made only on a
    transition into ``staging``, so with someone connected, and never allowed on Relay Rush,
    6.3). Without a Core runtime no keeper runs, so missing data is shown but is not a fault
    yet. Post rows carry no position, so "no keeper row inside keep-clear" is held by Core's
    validator once the circles are applied (dynamic code ``keep_clear``, 9.2)."""
    zones = ctx.keep_clear_zones
    if zones is None or zones <= 0:
        return (FAILED if ctx.runtime is not None else UNSUPPORTED), "keep_clear_data_missing"
    if ctx.full and (ctx.runtime.has("topup") or ctx.runtime.has("scale")):
        return FAILED, "connected_placement_advertised"
    if ctx.opening is not None and any(row.topups > 0 and row.effective_state != "withdrawn"
                                       for row in ctx.opening.posts):
        return FAILED, "topup_while_connected"
    if ctx.opening is not None and ctx.keeper in ("maintain", "full") \
            and ctx.opening.policy.zones < min(zones, MAX_ZONES):
        return PENDING, "zones_not_applied"
    return OK, ""


def _check_director(ctx: _Context) -> Verdict:
    """Arland: the Director runtime live when the Director mode is not ``off``.
    ``director_live`` is ``None`` when the mode is ``off`` (nothing expected)."""
    live = ctx.director_live
    if live is None:
        return OK, "director_off"
    if live is True:
        return OK, ""
    if live is False:
        return FAILED, "director_not_live"
    return UNSUPPORTED, "director_not_reported"


_CHECKS = {
    "runtime": _check_runtime, "atlas": _check_atlas, "draw": _check_draw, "world": _check_world,
    "census": _check_census, "policy": _check_policy, "plan": _check_plan, "posts": _check_posts,
    "bleeding": _check_bleeding, "attrition": _check_attrition, "refill": _check_refill, "band": _check_band,
    "starter": _check_starter, "supply_route": _check_supply_route, "ledger": _check_ledger,
    "keep_clear": _check_keep_clear, "director": _check_director,
}


# ── Evaluation ──

def _overall(mode: str, has_profile: bool, stale: bool, has_runtime: bool, checks: tuple[Check, ...]) -> str:
    """Precedence: off, no profile, stale, then the checks. Without a Core runtime the state is at
    best ``unsupported``; with one, a failed or degraded check beats a pending one, which beats an
    unsupported one."""
    if mode == "off":
        return "off"
    if not has_profile:
        return "unsupported"
    if stale:
        return "stale"
    states = {item.state for item in checks}
    bad = bool(states & {FAILED, DEGRADED})
    if not has_runtime:
        return "degraded" if bad else "unsupported"
    if bad:
        return "degraded"
    if PENDING in states:
        return "preparing"
    if UNSUPPORTED in states:
        return "unsupported"
    return "ready"


def evaluate(*, terrain: str | None, scenario: str | None, runtime: CoreRuntime | None,
             opening: CoreOpening | None, starter: dict | None, side_ops: dict | None,
             director_live: bool | None, keep_clear_zones: int, report_age_s: float, mode: str,
             now: float | None = None, policy: PolicySettings | None = None,
             expected_revision: int | None = None) -> ProfileResult:
    """Evaluate one game's report against its scenario profile.

    ``terrain`` and ``scenario`` name the profile (the runtime's identity when they are ``None``).
    ``runtime`` and ``opening`` are the envelopes of the current report (models or raw dicts; a
    malformed one counts as absent). ``starter`` is the starter keeper's flat status, ``side_ops``
    the side-operation status of ``/api/health``. ``director_live`` is ``None`` when the Director
    mode is ``off``, otherwise whether its runtime is live. ``keep_clear_zones`` counts the
    keep-clear circles the middleware holds for the game, ``report_age_s`` is the age of the
    game's last report and ``mode`` the middleware's opening mode. ``now`` is the time in seconds
    for the two windows; ``time.monotonic()`` when omitted or not a finite number. It is
    optional: pass it on every call or on none, always from one clock, because the windows
    compare times across calls. ``policy`` (the middleware's last built policy, with the
    ``policy_id`` it sent) and ``expected_revision`` (its newest operation's revision for this
    session) are optional; see the module notes.

    Re-evaluating the stored envelopes of the last report with a later ``now`` and the current
    ``report_age_s`` is safe (the memory changes only on new values): that is how a read between
    reports shows ``stale`` and lets the windows age.
    """
    now = _now(now)
    runtime = _as_runtime(runtime)
    raw_opening = _as_opening(opening)
    paired = _paired(runtime, raw_opening)
    if isinstance(terrain, str) and terrain:
        terrain_id = terrain
    else:
        terrain_id = runtime.terrain_id if runtime is not None else ""
    if isinstance(scenario, str) and scenario:
        scenario_id = scenario
    else:
        scenario_id = runtime.scenario_id if runtime is not None else ""
    mode = _mode(mode)
    stale = _is_stale(report_age_s)

    seen_before = _MEMORY.runtime_seen is not None
    if runtime is not None:
        _MEMORY.see_runtime(runtime)
    if paired is not None:
        _MEMORY.observe(runtime, paired, now)

    if raw_opening is not None and paired is None and runtime is not None and runtime.is_full:
        opening_reason = "opening_session_mismatch"
    elif runtime is not None and runtime.shed >= 7:
        opening_reason = "opening_shed"
    else:
        opening_reason = "opening_not_reported"
    grade = "reported" if runtime is not None else "inferred"
    profile = PROFILES.get((terrain_id, scenario_id))
    ctx = _Context(
        profile=profile or Profile("", terrain_id, scenario_id, (), ""),
        terrain=terrain_id, runtime=runtime, opening=paired, opening_reason=opening_reason,
        starter=starter, side_ops=side_ops, director_live=director_live,
        keep_clear_zones=_int(keep_clear_zones), stale=stale, mode=mode, seen_before=seen_before, now=now,
        policy=_policy(policy), expected_revision=_revision(expected_revision))

    if profile is None:
        checks = (Check("profile", UNSUPPORTED, "no_profile", grade),
                  Check("runtime", *_check_runtime(ctx), grade),
                  Check("atlas", *_check_atlas(ctx), grade))
    else:
        checks = tuple(Check(check_id, *_CHECKS[check_id](ctx), grade) for check_id in profile.checks)
    state = _overall(mode, profile is not None, stale, runtime is not None, checks)
    return ProfileResult(_code(terrain_id) if terrain_id else "", _code(scenario_id) if scenario_id else "",
                         state, checks)


def health_scalars(result: ProfileResult, opening: CoreOpening | None, runtime: CoreRuntime | None, mode: str,
                   *, mode_source: str = "env", policy: PolicySettings | None = None) -> dict:
    """The flat ``opening`` object of ``/api/health`` (contract 12): JSON scalars only, ``None``
    where the game reported nothing. ``mode_source`` says who set the mode (``env`` or
    ``dashboard``); ``policy`` is the one passed to ``evaluate`` (its ``blood_ok``).
    ``posts_ready`` counts the live rows on the page that pass the strict fitness test, plus the
    live rows off the page that Core counts ``ready``."""
    runtime = _as_runtime(runtime)
    opening = _paired(runtime, _as_opening(opening))
    policy = _policy(policy)
    blood_ok = policy.blood_ok if policy is not None else BLOOD_OK
    atlas = result.check("atlas") if isinstance(result, ProfileResult) else None
    posts_ready = posts_planned = posts_bleeding = plan_revision = None
    if opening is not None:
        live = _live_rows(opening)
        _, unseen_ready = _unseen_live(opening, live)
        posts_ready = sum(1 for row in live if _row_verdict(row, blood_ok) == (OK, "")) + unseen_ready
        posts_planned = opening.plan.posts_live
        posts_bleeding = sum(1 for row in opening.posts if _counted(row) and (row.bleeding > 0 or row.incap > 0))
        plan_revision = opening.revision
    ledger = runtime.ledger if runtime is not None else None
    presence = runtime.presence if runtime is not None and runtime.is_full else None
    return {
        "mode": _mode(mode),
        "mode_source": "dashboard" if mode_source == "dashboard" else "env",
        "keeper": shown("keeper", opening.policy.keeper) if opening is not None else None,
        "state": result.state if isinstance(result, ProfileResult) and result.state in STATES else "unsupported",
        "phase": shown("phase", presence.phase) if presence is not None else None,
        "posts_ready": posts_ready,
        "posts_planned": posts_planned,
        "posts_bleeding": posts_bleeding,
        "plan_revision": plan_revision,
        "draw": _draw(runtime),
        "ledger_total": ledger.total if ledger is not None else None,
        "ledger_limit": ledger.limit if ledger is not None else None,
        "core_build": runtime.build if runtime is not None else None,
        "atlas": "ok" if atlas is not None and atlas.state == OK else "missing",
    }
