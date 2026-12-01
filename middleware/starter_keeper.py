"""Arland starter keeper: a Dynamic World hold objective that is ready before the first player deploys.

Stock Conflict on Arland runs AI War - Dynamic World 1.1.1. A hold node's clock is fixed when the game
activates it (at most 3,600 s), a node id is single use in a match, and the Match Director plans nothing
without a deployed player. So a hand-placed starter times out on an empty server. This keeper issues the
starter itself, through the same operator draft outbox the dashboard and the operator chat "Hold" use
(``DynamicWorld.save`` and ``act``), and keeps it alive while nobody plays (DESIGN.md 7.1):

* phase ``empty`` or ``unattended``: issue when none is active and the hold slot is free; refresh an active
  starter older than 1,800 s (cancel, then a fresh copy once the cancel is acknowledged); issue a fresh copy
  after an expiry, cancellation or failure that players never progressed;
* phase ``staging`` or ``cooldown`` (connected, nobody deployed): issue whenever none is active, including
  the gap left by the keeper's own refresh. Never cancel;
* phase ``live``: never issue and never refresh. Yield once per episode (cancel, a task removal and no
  spawn) when no deployed player has been within 600 m of the hold for 300 s and the Director has deferred
  a hold for ``hold_capacity_in_use`` for 120 s;
* any phase: progress above 0, or ``completed``, makes the starter done for the episode; a draft the game
  reports terminal is deleted at once (bookkeeping only, nothing goes to the game).

The hold site is never chosen blind. With Core 1.0.15 it is the game-validated hold verdict the opening
exchange passes in (the applied plan's objective, or before any plan the best usable hold verdict), and the
keeper re-checks the use, the verdict flags and the hold circle from every HQ-capable base and every base
with a player spawn point. A world loaded from a save (``facts.restored``) gets nothing. Core 1.0.14 sends
no ``core_runtime``: the keeper then reports ``unsupported`` unless the operator set
``GODMODE_STARTER_LEGACY_ARM=on``, which activates one hold when the first player is deployed, at the
atlas's best hold site for the draw inferred from that player's nearest HQ-capable base. That fallback has
no game probe (Dynamic World checks only bounds and dry ground) and is documented as weaker.

Bounds: the keeper counts its own Dynamic World operations per match (each activate and cancel uses one of
the game's 4,096). Below 2,048 it refreshes; from 2,048 it only re-issues after an expiry; from 3,584 it
queues nothing more and reports ``exhausted``. A position rejection (``not_dry_ground``, ``out_of_bounds``)
moves to the next usable hold alternate, at most 3 times a match. ``hold_cap_reached`` and
``match_not_running`` wait at least 60 s before the next try.

State per Dynamic World session lives in ``opening_state/starter.json`` (never in ``drafts.json``, whose
strict schema must not change). It holds no player name, id or position: deployed player positions are
read per report for the yield rule and never stored.

``step`` contains every ``ContentError`` (a routine 409 from ``save`` or ``act``) and records it in
``last_error``: an error escaping into the report handler's ``try`` would disconnect Dynamic World and reset
the Director and intel for that report. Calls run on the server's event loop and never await.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Annotated, Callable, Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from dynamic_world import ContentError, DraftAction, DraftSave, DynamicWorld, DynamicWorldReport
from opening_census import Verdict, is_usable
from opening_wire import CoreRuntime

__all__ = [
    "StarterKeeper", "STATE_DIRNAME", "STATE_FILE", "state_path", "legacy_candidates", "infer_legacy_draw",
    "HOLD_RADIUS_M", "HOLD_DURATION_S", "HOLD_TIMEOUT_S", "REFRESH_S", "REFRESH_OPS_LIMIT", "STOP_OPS_LIMIT",
    "YIELD_DISTANCE_M", "YIELD_IDLE_S", "YIELD_DEFERRED_S", "MAX_ALTERNATES", "EPISODE_CLOSE_S", "RETRY_S",
]

log = logging.getLogger("godmode.starter")

# ── Numbers (DESIGN.md 0.4 and 7.1) ──

STATE_DIRNAME = "opening_state"
STATE_FILE = "starter.json"            # under GODMODE_STATE_DIR/opening_state/
HOLD_RADIUS_M = 30                     # hold zone radius
HOLD_DURATION_S = 35                   # seconds on the zone that complete it
HOLD_TIMEOUT_S = 3600                  # the largest timeout either side accepts
REFRESH_S = 1800                       # refresh at half the timeout: a first player finds 30 to 60 minutes left
REFRESH_OPS_LIMIT = 2048               # below: refresh (four operations an hour); from here: re-issue on expiry only
STOP_OPS_LIMIT = 3584                  # from here: no further operation in this match ("exhausted")
YIELD_DISTANCE_M = 600                 # no deployed player this close to the hold ...
YIELD_IDLE_S = 300                     # ... for this long ...
YIELD_DEFERRED_S = 120                 # ... while the Director has deferred a hold this long: one cancel
MAX_ALTERNATES = 3                     # position-rejection alternates per match
EPISODE_CLOSE_S = 900                  # redress_s default: continuous empty or unattended time that closes an episode
RETRY_S = 60                           # wait after a "not now" rejection or a refused save before the next try
MAX_FAILURES = 3                       # consecutive issues that failed for another reason before the keeper stops
HQ_RING_M = 300                        # hold circle: centre at least 300 + r + 5 m from every player spawn point
HOLD_MARGIN_M = 5
BASE_RADIUS_MARGIN_M = 35              # legacy pre-screen: a hold stays this far outside a base radius
MINEFIELD_MARGIN_M = 40                # legacy pre-screen: and this far outside a minefield
LEGACY_HQ_M = 400                      # legacy: the first deployed position must be this close to an HQ-capable base
MAX_DELTA_S = 120                      # a longer gap between reports is not counted toward the yield timer
MAX_PENDING_DELETES = 16
MAX_BAD_SITES = 16
BRIEFING = "Secure the marked position and hold it until the timer completes."

QUIET_PHASES = frozenset({"empty", "unattended"})
CONNECTED_PHASES = frozenset({"staging", "cooldown"})
LIVE_STATES = frozenset({"active", "hidden"})
UNACKED = frozenset({"queued", "sent"})
POSITION_REASONS = frozenset({"not_dry_ground", "out_of_bounds", "non_finite_coords"})
WAIT_REASONS = frozenset({"hold_cap_reached", "match_not_running", "native_task_unavailable"})
LIMIT_REASONS = frozenset({"session_op_limit", "session_node_limit"})
FLAVOUR_ORDER = ("screening_line", "defended_objective", "roaming_patrols", "ambush_country")

_SITE_PATTERN = r"^[a-z0-9_]{0,40}$"
_NODE_PATTERN = r"^[0-9a-f]{32}$"
_CODE_PATTERN = r"^[a-z0-9_]{0,40}$"

_Coordinate = Annotated[float, Field(ge=-100000, le=100000, allow_inf_nan=False)]
_Clock = Annotated[float, Field(allow_inf_nan=False)]


# ── Persisted record (one Dynamic World session) ──

class _Saved(BaseModel):
    """``starter.json``. Unknown keys are ignored; an invalid file is replaced by a fresh record."""

    model_config = ConfigDict(extra="ignore")

    schema_version: Literal[1] = 1
    session_id: Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_.-]+$")] | None = None
    terrain_id: Literal["everon", "arland"] | None = None
    saw_core: bool = False
    draft_id: Annotated[str, Field(pattern=_NODE_PATTERN)] | None = None
    site: Annotated[str, Field(pattern=_SITE_PATTERN)] = ""
    x: _Coordinate | None = None
    z: _Coordinate | None = None
    issued_world_s: _Clock | None = None
    issues: Annotated[int, Field(ge=0, le=1_000_000)] = 0
    ops_used: Annotated[int, Field(ge=0, le=4096)] = 0
    last_state: Annotated[str, Field(pattern=_CODE_PATTERN)] = ""
    progress: Annotated[int, Field(ge=0, le=100)] = 0
    progress_seen: bool = False
    done: bool = False
    alternate_index: Annotated[int, Field(ge=0, le=MAX_ALTERNATES + 1)] = 0
    refreshing: bool = False
    yielded: bool = False
    episode_reset: bool = False
    failures: Annotated[int, Field(ge=0, le=MAX_FAILURES)] = 0
    retry_at: _Clock | None = None
    bad_sites: list[Annotated[str, Field(pattern=_SITE_PATTERN)]] = Field(default_factory=list, max_length=MAX_BAD_SITES)
    pending_delete: list[Annotated[str, Field(pattern=_NODE_PATTERN)]] = Field(default_factory=list,
                                                                               max_length=MAX_PENDING_DELETES)
    legacy_draw: Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{0,16}$")] = ""
    legacy_armed: bool = False


@dataclass
class _State:
    session_id: str | None = None
    terrain_id: str | None = None
    saw_core: bool = False                 # missing Core in this match is not a legacy peer
    draft_id: str | None = None           # the current starter draft (its node id)
    site: str = ""                        # wire site id of the current or last starter
    x: float | None = None
    z: float | None = None
    issued_world_s: float | None = None   # the step clock when the current starter's activate was queued
    issues: int = 0
    ops_used: int = 0                     # the keeper's own activate and cancel operations in this match
    last_state: str = ""
    progress: int = 0                     # highest progress of the current starter
    progress_seen: bool = False           # any progress in this episode
    done: bool = False                    # done for this episode: players progressed or completed it, or it yielded
    alternate_index: int = 0              # position rejections in this match
    refreshing: bool = False              # the keeper cancelled its own starter to issue a fresh copy
    yielded: bool = False
    episode_reset: bool = False           # the episode closed while done: clear done once the draft is gone
    failures: int = 0
    retry_at: float | None = None
    bad_sites: list[str] = field(default_factory=list)
    pending_delete: list[str] = field(default_factory=list)
    legacy_draw: str = ""
    legacy_armed: bool = False            # legacy arm-on-deploy: an activation was applied in this match

    def dump(self) -> dict:
        return {"schema_version": 1, **{f.name: _copy(getattr(self, f.name)) for f in fields(self)}}


def _copy(value):
    return list(value) if isinstance(value, list) else value


_EMPTY = _State().dump()


def state_path(state_dir: Path) -> Path:
    """``GODMODE_STATE_DIR/opening_state/starter.json``."""
    return Path(state_dir) / STATE_DIRNAME / STATE_FILE


@dataclass(frozen=True)
class _Target:
    site: str
    x: float
    z: float


# ── Pure helpers ──

def _finite(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _positions(points: Iterable) -> list[tuple[float, float]]:
    """Valid (x, z) pairs; anything else is dropped. The list is never stored."""
    out = []
    for point in points or ():
        try:
            x, z = point
        except (TypeError, ValueError):
            continue
        x, z = _finite(x), _finite(z)
        if x is not None and z is not None and abs(x) <= 100000 and abs(z) <= 100000:
            out.append((x, z))
    return out


def _place(atlas, x: float, z: float) -> str:
    """The nearest named location of the atlas, for the task title."""
    if atlas is None:
        return ""
    try:
        names = atlas.named_locations()
    except Exception:  # an atlas without names gives a plain title
        return ""
    best = min(names, key=lambda n: (math.hypot(n.x - x, n.z - z), n.name), default=None)
    if best is None or not best.name.isprintable():
        return ""
    return best.name.strip()[:80]


def _hold_circle_clear(x: float, z: float, r: int, points: Iterable[tuple[float, float]]) -> bool:
    limit = HQ_RING_M + max(int(r), HOLD_RADIUS_M) + HOLD_MARGIN_M
    return all(math.hypot(x - px, z - pz) >= limit for px, pz in points)


def _spawn_points(atlas, runtime: CoreRuntime | None) -> list[tuple[float, float]]:
    """Every HQ-capable base, and every base the game reports with a player spawn point."""
    if atlas is None:
        return []
    points = [(b.x, b.z) for b in atlas.bases() if b.hq_capable]
    for fact in (runtime.bases or ()) if runtime is not None else ():
        if fact.spawn:
            base = atlas.base(fact.site_id)
            if base is not None:
                points.append((base.x, base.z))
    return points


def infer_legacy_draw(atlas, position: tuple[float, float] | None) -> str | None:
    """Core 1.0.14: the draw of the HQ-capable atlas base within 400 m of a deployed player's position."""
    if atlas is None or position is None:
        return None
    x, z = position
    near = [(math.hypot(b.x - x, b.z - z), b.id, b) for b in atlas.bases() if b.hq_capable]
    near = [item for item in near if item[0] <= LEGACY_HQ_M]
    if not near:
        return None
    return atlas.draw_for_hq(min(near)[2].id)


def _legacy_hold_ok(atlas, draw: str, objective) -> bool:
    """Static atlas pre-screen of a hold for the legacy arm (no game probe exists there): the hold circle
    from both main bases, H3 native points, H21 wire, H7 road detour, base radius plus 35 m and minefield
    plus 40 m, and no site flagged on a structure or in a lake zone."""
    if objective.kind != "hold_zone":
        return False
    r = max(int(objective.r), HOLD_RADIUS_M)
    x, z = objective.x, objective.z
    site = atlas.site(objective.site)
    info = site.info(draw) if site is not None else None
    if info is None or info.road_detour:
        return False
    if site.flags & {"on_structure", "lake_zone"}:
        return False
    if atlas.prescreen(draw, x, z, use="hold", r=r):
        return False
    if not _hold_circle_clear(x, z, r, [(b.x, b.z) for b in atlas.bases() if b.hq_capable]):
        return False
    for zone in atlas.atlas_zones():
        if zone.draw not in (None, draw) or zone.scenario not in (None, "conflict"):
            continue
        margin = BASE_RADIUS_MARGIN_M if zone.kind == "base_radius" else (
            MINEFIELD_MARGIN_M if zone.kind == "minefield" else None)
        if margin is not None and math.hypot(x - zone.x, z - zone.z) < zone.r + margin:
            return False
    return True


def legacy_candidates(atlas, draw: str) -> list[tuple[str, float, float]]:
    """Hold sites for the legacy arm, best first: (wire site id, x, z). The objectives of the eligible
    solo packages of the draw lead (``screening_line`` first, the flavour of the examples in DESIGN.md 1.5),
    then every other passing hold objective, solo-band first and nearest first."""
    if atlas is None or draw is None:
        return []
    holds = {o.site: o for o in atlas.objectives(draw) if o.kind == "hold_zone"}
    order: list[str] = []
    packages = [p for p in atlas.packages("conflict", draw) if p.eligible and p.band == "solo" and p.objective]
    rank = {name: i for i, name in enumerate(FLAVOUR_ORDER)}
    for package in sorted(packages, key=lambda p: (rank.get(p.flavour, len(rank)), p.id)):
        if package.objective in holds and package.objective not in order:
            order.append(package.objective)

    def later(o) -> tuple:
        site = atlas.site(o.site)
        info = site.info(draw) if site is not None else None
        solo = bool(info and "solo" in info.bands)
        straight = info.straight_m if info and info.straight_m is not None else 1e9
        return (not solo, straight, o.site)

    order.extend(o.site for o in sorted(holds.values(), key=later) if o.site not in order)
    return [(holds[s].wire_id, holds[s].x, holds[s].z) for s in order if _legacy_hold_ok(atlas, draw, holds[s])]


# ── The keeper ──

class StarterKeeper:
    """One per middleware process (one game). ``step`` once per accepted report, after
    ``DynamicWorld.observe`` and before ``MatchDirector.plan``."""

    def __init__(self, path: Path, read_json: Callable, write_json: Callable, *, enabled: bool,
                 legacy_arm: bool) -> None:
        self.path = Path(path)
        self._read, self._write = read_json, write_json
        self.enabled = bool(enabled)          # the server may clear it when the opening mode is switched off
        self.legacy_arm = bool(legacy_arm)
        self._state, self._written = self._load()
        self._store = "ok"
        self._view = "off" if not self.enabled else "unsupported"
        self._reason = "disabled" if not self.enabled else "no_report"
        self._last_error = ""
        self._now: float | None = None        # the clock of the last step (status ages)
        self._last_live: float | None = None  # the clock of the last live step (yield timer)
        self._idle_near_s = 0.0               # only continuous verified positions in this process count

    # ── Persistence ──

    def _load(self) -> tuple[_State, dict | None]:
        try:
            saved = _Saved.model_validate(self._read(self.path))
        except FileNotFoundError:
            return _State(), None
        except (ValueError, OSError, RecursionError, TypeError):
            log.warning("[Starter] %s is unreadable; starting with an empty record", self.path.name)
            return _State(), None
        data = saved.model_dump()
        data.pop("schema_version", None)
        state = _State(**data)
        return state, state.dump()

    def _flush(self) -> bool:
        data = self._state.dump()
        if data == self._written or (self._written is None and data == _EMPTY):
            return True
        try:
            written = self._write(self.path, data)
        except Exception:  # an unwritable file never fails a report; the record lives in memory
            written = False
        if written is False:
            if self._store != "error":
                log.warning("[Starter] could not write %s; new operations paused", self.path.name)
            self._store = "error"
            return False
        self._store = "ok"
        self._written = data
        return True

    # ── Public surface ──

    def step(self, dw: DynamicWorld, report: DynamicWorldReport | None, runtime: CoreRuntime | None,
             objective: Verdict | None, alternates: list[Verdict], atlas, player_positions: list[tuple[float, float]],
             director_hold_deferred_s: float | None, now: float, *,
             legacy_us_positions: list[tuple[float, float]] | None = None) -> None:
        """Observe the starter and queue at most one Dynamic World operation (one issue, which is a save and
        its activate, or one cancel); terminal starter drafts are deleted besides. ``player_positions`` are
        the (x, z) of deployed players with a valid position in this report; ``director_hold_deferred_s`` is
        how long the Director has deferred a hold for ``hold_capacity_in_use`` (``None`` when it is not
        deferring); ``now`` is a wall clock in seconds, so ages survive a restart. The optional legacy
        input contains only verified, deployed US players on a truly non-negotiating peer. Never raises."""
        try:
            self._step(dw, report, runtime, objective, list(alternates or ()), atlas,
                       _positions(player_positions), _finite(director_hold_deferred_s), now,
                       _positions(legacy_us_positions))
        except ContentError as exc:
            self._error("storage", exc)
        except Exception as exc:  # exception details could include per-report player data
            log.error("[Starter] step failed (%s); Dynamic World and the Director continue", type(exc).__name__)
            self._last_error = "internal_error"
        finally:
            self._flush()

    def status(self) -> dict:
        """The flat ``starter`` health object (WIRE_CONTRACT.md 12): ``state``, ``site``, ``age_s``, ``ops_used``;
        then additive scalars: ``yielded``, ``reason``, ``last_error``, ``issues``, ``progress``, ``store``.

        ``state`` is one of the contract codes. The contract has no code for "on and supported, nothing
        issued yet" (waiting for the facts, a usable hold verdict, the hold slot or a quiet phase); that
        is reported as ``issued`` with ``age_s`` -1 and the cause in ``reason``."""
        st = self._state
        view = self._view
        visible = view not in ("off", "unsupported")
        current = visible and st.draft_id is not None
        age = -1
        if current and st.issued_world_s is not None and self._now is not None:
            age = int(min(max(self._now - st.issued_world_s, 0.0), 2_147_483_647))
        shown_site = st.site if (current or view in ("done", "refreshing")) else ""
        return {
            "state": "issued" if view == "pending" else view,
            "site": shown_site,
            "age_s": age,
            "ops_used": st.ops_used,
            "yielded": visible and st.yielded,
            "reason": self._reason,
            "last_error": self._last_error,
            "issues": st.issues,
            "progress": st.progress,
            "store": self._store,
        }

    def reset(self) -> None:
        """Forget live observation (the yield timer, the last reason and error). The match record, its
        draft ids and its operation count are kept: they describe the game, not this process."""
        self._reset_yield_timer()
        self._last_error = ""
        if self.enabled:
            self._set("unsupported", "no_report")
        else:
            self._set("off", "disabled")

    # ── One report ──

    def _step(self, dw, report, runtime, objective, alternates, atlas, positions, deferred_s, now,
              legacy_us_positions) -> None:
        now = _finite(now)
        if now is None:
            self._reason = "bad_clock"
            return
        self._now = now
        if report is None:
            self._reset_yield_timer()
            if self.enabled:
                self._set("unsupported", "dynamic_world_missing")
            else:
                self._set("off", "disabled")
            return
        if not dw.is_current_report(report):
            return  # an out-of-order or stale report: the last view stands
        if (report.terrain_id, report.scenario_id) != ("arland", "conflict"):
            self._reset_yield_timer()
            self._set("unsupported", "scenario_unsupported")
            return
        if not report.calibrated:
            self._reset_yield_timer()
            self._set("unsupported", "dynamic_world_uncalibrated")
            return                     # relay also refuses an uncalibrated report
        self._sync_session(report)
        st = self._state
        if runtime is not None:
            st.saw_core = True
        refusal, phase = None, ""
        if not self.enabled:
            refusal = ("off", "disabled")
        elif runtime is None:
            if not self.legacy_arm or st.saw_core:
                refusal = ("unsupported", "core_runtime_missing")
        else:
            refusal = self._runtime_refusal(runtime, report)
            if refusal is None:
                # A stale phase label must never override a positive deployed count.
                phase = "live" if runtime.presence.deployed else runtime.presence.effective_phase
                if phase in ("empty", "cooldown") and runtime.presence.connected:
                    phase = "staging"

        drafts = {d["node_id"]: d for d in dw.view()["drafts"]}
        draft = drafts.get(st.draft_id)
        if draft is not None and _unacked(draft):
            action = draft["delivery"]["action"]
            if action == "activate":
                allowed = atlas is not None and atlas.terrain_id == report.terrain_id
                if runtime is None:
                    allowed = allowed and bool(legacy_us_positions)
                elif allowed and phase in (QUIET_PHASES | CONNECTED_PHASES):
                    target, _ = self._target(objective, alternates, atlas, runtime)
                    allowed = target is not None and (target.site, target.x, target.z) == (st.site, st.x, st.z)
                else:
                    allowed = False
            else:
                allowed = (st.refreshing and phase in QUIET_PHASES) or (st.yielded and phase == "live")
                if runtime is None:
                    allowed = st.yielded and bool(positions)
            if refusal is not None or not allowed:
                if refusal is not None:
                    self._set(*refusal)
                try:
                    dw.withdraw_draft_delivery(report, draft["node_id"])
                except ContentError as exc:
                    self._error("withdraw", exc)
                    self._reset_yield_timer()
                    return
                drafts = {d["node_id"]: d for d in dw.view()["drafts"]}
        self._housekeeping(dw, drafts)
        current = self._observe(dw, drafts, now)
        if refusal is not None:
            self._reset_yield_timer()
            self._set(*refusal)
            return
        if runtime is None:
            self._legacy(dw, report, current, atlas, positions, deferred_s, now, legacy_us_positions)
            return
        self._episode(phase, runtime.presence.phase_s)
        if phase != "live":
            self._reset_yield_timer()
        if phase in QUIET_PHASES:
            self._quiet(dw, report, runtime, current, objective, alternates, atlas, now)
        elif phase in CONNECTED_PHASES:
            self._connected(dw, report, runtime, current, objective, alternates, atlas, now)
        elif phase == "live":
            verified = positions if 0 < runtime.presence.deployed == len(positions) else []
            self._live(dw, report, current, verified, deferred_s, now, "players_deployed")
        else:
            self._settle(current, f"phase_{phase}")

    @staticmethod
    def _runtime_refusal(runtime: CoreRuntime, report: DynamicWorldReport) -> tuple[str, str] | None:
        if not runtime.is_full or runtime.presence is None:
            return "unsupported", "runtime_not_negotiated"
        if runtime.terrain_id != report.terrain_id:
            return "unsupported", "terrain_mismatch"
        if runtime.scenario_id != report.scenario_id:
            return "unsupported", "scenario_mismatch"
        facts = runtime.facts
        if facts is None:
            return "unsupported", "facts_missing"
        if facts.restored:
            return "unsupported", "restored_world"
        if facts.draw_unknown:
            return "unsupported", "draw_unknown"
        if not facts.ready:
            return "pending", "facts_not_ready"
        if facts.player_faction != "us":
            return "unsupported", "player_faction_unsupported"
        return None

    def _set(self, view: str, reason: str) -> None:
        self._view, self._reason = view, reason

    def _settle(self, current: dict | None, reason: str) -> None:
        """The view after the phase logic: done, exhausted, refreshing, active, issued or pending."""
        st = self._state
        if st.done:
            view, reason = "done", "yielded" if st.yielded else "done"
        elif st.ops_used >= STOP_OPS_LIMIT:
            view, reason = "exhausted", "operation_budget"
        elif st.refreshing:
            view = "refreshing"
        elif current is not None and _is_live(current):
            view = "active"
        elif current is not None:
            view = "issued"
        else:
            view = "pending"
        self._set(view, reason)

    # ── Session, housekeeping and observation ──

    def _sync_session(self, report: DynamicWorldReport) -> None:
        st = self._state
        if st.session_id == report.session_id and st.terrain_id == report.terrain_id:
            return
        old = [node for node in (*st.pending_delete, st.draft_id) if node]
        self._state = _State(session_id=report.session_id, terrain_id=report.terrain_id,
                             pending_delete=old[-MAX_PENDING_DELETES:])
        self._reset_yield_timer()
        if st.session_id is not None:
            log.info("[Starter] new Dynamic World match; %d earlier starter draft(s) queued for deletion", len(old))

    def _housekeeping(self, dw: DynamicWorld, drafts: dict) -> None:
        keep = []
        for node_id in self._state.pending_delete:
            draft = drafts.get(node_id)
            if draft is not None and not self._delete(dw, draft):
                keep.append(node_id)
        self._state.pending_delete = keep[-MAX_PENDING_DELETES:]

    def _delete(self, dw: DynamicWorld, draft: dict) -> bool:
        if draft.get("stage") or _unacked(draft):
            return False
        try:
            dw.act(DraftAction.model_validate({
                "terrain_id": draft["terrain_id"], "node_id": draft["node_id"],
                "draft_revision": draft["draft_revision"], "action": "delete",
            }))
        except ContentError as exc:
            self._error("delete", exc)
            return False
        return True

    def _retire(self, dw: DynamicWorld, draft: dict) -> None:
        """Forget the current starter and delete its draft now or on a later report."""
        st = self._state
        st.draft_id = None
        if not self._delete(dw, draft):
            st.pending_delete = (st.pending_delete + [draft["node_id"]])[-MAX_PENDING_DELETES:]

    def _observe(self, dw: DynamicWorld, drafts: dict, now: float) -> dict | None:
        """Read the current starter from the outbox and the game report; returns its draft while it is
        live, un-acknowledged or waiting for a delete that cannot happen yet, otherwise ``None``."""
        st = self._state
        if st.draft_id is None:
            return None
        draft = drafts.get(st.draft_id)
        if draft is None:
            st.draft_id, st.last_state = None, "gone"   # deleted from the Author pane, or storage replaced
            return None
        runtime = draft.get("runtime")
        delivery = draft.get("delivery") or {}
        if st.yielded and delivery.get("action") != "cancel":
            # Process stopped after reserving the operation but before writing the cancel to the outbox.
            st.yielded, st.done = False, st.progress_seen
        if runtime:
            state, progress = runtime["state"], int(runtime["progress_pct"])
            st.last_state = state
            st.progress = max(st.progress, progress)
            st.legacy_armed = True       # even the first accepted report may show a terminal row
            if progress > 0 or state == "completed":
                if not st.done:
                    log.info("[Starter] players progressed the starter at %s; done for this episode", st.site)
                st.progress_seen = st.progress_seen or progress > 0
                st.done = True
            if state in LIVE_STATES:
                st.failures = 0
                if delivery.get("action") == "activate":
                    st.refreshing = False
                if delivery.get("action") == "cancel" and delivery.get("state") in ("rejected", "stale"):
                    if delivery.get("reason") in LIMIT_REASONS:
                        st.ops_used = max(st.ops_used, STOP_OPS_LIMIT)
                    if st.refreshing:
                        # A refresh cancel that did not land leaves the starter running.
                        st.refreshing = False
                        st.retry_at = now + RETRY_S
                    if st.yielded and delivery.get("reason") == "starter_phase_changed":
                        st.yielded, st.done = False, st.progress_seen
                return draft
            if _unacked(draft):
                return draft   # terminal, but an operation is still in flight: delete on a later report
            self._retire(dw, draft)
            return None
        if not delivery:
            st.last_state = "saved"
            self._retire(dw, draft)   # an issue whose activate never queued: the next issue saves a fresh copy
            return None
        action, state = delivery.get("action"), delivery.get("state")
        if state in UNACKED:
            st.last_state = "issued" if action == "activate" else "cancelling"
            return draft
        if action == "activate" and state == "rejected":
            self._rejected(delivery.get("reason") or "", now)
        elif action == "activate" and state == "stale":
            st.last_state = "stale"
            if delivery.get("reason") != "starter_phase_changed":
                st.failures = min(st.failures + 1, MAX_FAILURES)
        else:
            # Applied (or a cancel resolved) but absent from a current report: the node finished and its
            # terminal row left the game's ring before this report. It is not running.
            st.last_state = "finished"
            if action == "activate" and state == "applied":
                st.legacy_armed = True
        self._retire(dw, draft)
        return None

    def _rejected(self, reason: str, now: float) -> None:
        st = self._state
        st.last_state = "rejected"
        if reason in POSITION_REASONS:
            self._bad_site(st.site)
            log.info("[Starter] the game refused the hold at %s (%s)", st.site, reason)
        elif reason in WAIT_REASONS:
            st.retry_at = now + RETRY_S
        elif reason in LIMIT_REASONS:
            st.ops_used = max(st.ops_used, STOP_OPS_LIMIT)
        else:
            st.failures = min(st.failures + 1, MAX_FAILURES)

    def _bad_site(self, site: str) -> None:
        st = self._state
        if site and site not in st.bad_sites:
            st.bad_sites = (st.bad_sites + [site])[-MAX_BAD_SITES:]
        st.alternate_index = min(st.alternate_index + 1, MAX_ALTERNATES + 1)

    def _episode(self, phase: str, phase_s: int) -> None:
        """Core closes an episode after 900 s of continuous ``empty`` or ``unattended``. A starter that was
        done (progressed, completed or yielded) becomes issuable again for the next arrival once its draft
        is gone."""
        st = self._state
        if phase in QUIET_PHASES and phase_s >= EPISODE_CLOSE_S and st.done:
            st.episode_reset = True
        if st.episode_reset and st.draft_id is None:
            st.done = st.yielded = st.progress_seen = st.episode_reset = False
            st.progress = 0
            self._reset_yield_timer()

    # ── Phases ──

    def _quiet(self, dw, report, runtime, current, objective, alternates, atlas, now) -> None:
        st = self._state
        if current is not None and _is_live(current):
            if st.done:
                return self._settle(current, "done")
            if st.issued_world_s is None or st.issued_world_s > now:
                st.issued_world_s = now   # unknown age (a clock reset): count from here
            if st.ops_used >= STOP_OPS_LIMIT:
                return self._settle(current, "operation_budget")
            if st.ops_used >= REFRESH_OPS_LIMIT:
                return self._settle(current, "reissue_on_expiry_only")
            if now - st.issued_world_s < REFRESH_S:
                return self._settle(current, "")
            if st.retry_at is not None and now < st.retry_at:
                return self._settle(current, "retry_wait")
            if atlas is None or atlas.terrain_id != report.terrain_id:
                return self._settle(current, "atlas_missing" if atlas is None else "atlas_mismatch")
            target, refused = self._target(objective, alternates, atlas, runtime)
            if target is None:
                return self._settle(current, "objective_refused" if refused else "no_objective")
            if dw.operation_pending(report):
                return self._settle(current, "awaiting_ack")
            if self._cancel(dw, report, current, refresh=True):
                log.info("[Starter] refreshing the starter at %s after %d s", st.site, int(now - st.issued_world_s))
                return self._settle(current, "refresh")
            return self._settle(current, "refresh_refused")
        if current is not None:
            return self._settle(current, "awaiting_ack")
        self._issue_if_needed(dw, report, runtime, objective, alternates, atlas, now)

    def _connected(self, dw, report, runtime, current, objective, alternates, atlas, now) -> None:
        if current is not None:
            # Players are connected: a running starter is never cancelled, even when it is old.
            return self._settle(current, "" if _is_live(current) else "awaiting_ack")
        self._issue_if_needed(dw, report, runtime, objective, alternates, atlas, now)

    def _reset_yield_timer(self) -> None:
        self._idle_near_s = 0.0
        self._last_live = None

    def _live(self, dw, report, current, positions, deferred_s, now, idle_reason: str) -> None:
        """Never issue, never refresh. Yield the hold slot once per episode when players ignore the starter
        while the Director waits for it."""
        st = self._state
        if current is None or not _is_live(current) or st.done:
            self._reset_yield_timer()
            return self._settle(current, idle_reason if current is None else "")
        if (st.x is None or st.z is None or not positions
                or any(math.hypot(x - st.x, z - st.z) <= YIELD_DISTANCE_M for x, z in positions)):
            self._reset_yield_timer()
            return self._settle(current, "")
        dt = now - self._last_live if self._last_live is not None else 0.0
        self._last_live = now
        self._idle_near_s = min(self._idle_near_s + dt, YIELD_IDLE_S) if 0 <= dt <= MAX_DELTA_S else 0.0
        if (self._idle_near_s >= YIELD_IDLE_S and deferred_s is not None and deferred_s >= YIELD_DEFERRED_S
                and st.ops_used < STOP_OPS_LIMIT and not dw.operation_pending(report)):
            if self._cancel(dw, report, current, refresh=False):
                log.info("[Starter] yielded the hold slot at %s to the Director", st.site)
                return self._settle(current, "yielded")
        return self._settle(current, "")

    # ── Issue ──

    def _issue_if_needed(self, dw, report, runtime, objective, alternates, atlas, now) -> None:
        st = self._state
        if st.done:
            return self._settle(None, "done")
        if st.ops_used >= STOP_OPS_LIMIT:
            return self._settle(None, "operation_budget")
        if st.alternate_index > MAX_ALTERNATES:
            return self._settle(None, "positions_rejected")
        if st.failures >= MAX_FAILURES:
            return self._settle(None, "issue_failed")
        if st.retry_at is not None and now < st.retry_at:
            return self._settle(None, "retry_wait")
        if atlas is None or atlas.terrain_id != report.terrain_id:
            return self._settle(None, "atlas_missing" if atlas is None else "atlas_mismatch")
        target, refused = self._target(objective, alternates, atlas, runtime)
        if target is None:
            return self._settle(None, "objective_refused" if refused else "no_objective")
        if self._keeper_unacked(dw):
            return self._settle(None, "awaiting_ack")
        if not dw.operator_hold_available(0):
            return self._settle(None, "hold_slot_taken")
        if dw.operation_pending(report):
            return self._settle(None, "awaiting_ack")
        current = self._issue(dw, report, target, atlas, now)
        self._settle(current, "" if current is not None else "issue_refused")

    def _target(self, objective, alternates, atlas, runtime) -> tuple[_Target | None, bool]:
        st = self._state
        bad = set(st.bad_sites)
        refused = False
        points = _spawn_points(atlas, runtime)
        for verdict in ([objective] if objective is not None else []) + alternates:
            if verdict is None or verdict.site_id in bad:
                continue
            if not self._hold_ok(verdict, points):
                refused = True
                continue
            return _Target(verdict.site_id, float(verdict.x), float(verdict.z)), refused
        # Even a refresh needs a currently supplied usable verdict. A saved coordinate is not a
        # verdict and the next report can change which bases have player spawns.
        return None, refused

    @staticmethod
    def _hold_ok(verdict, points: list[tuple[float, float]]) -> bool:
        if not isinstance(verdict, Verdict) or verdict.use != "hold" or not is_usable(verdict):
            return False
        x, z = _finite(verdict.x), _finite(verdict.z)
        if x is None or z is None:
            return False
        return _hold_circle_clear(x, z, verdict.r, points)

    def _issue(self, dw, report, target: _Target, atlas, now: float) -> dict | None:
        """ISSUE: save a fresh hold draft and queue its activate, exactly as the operator chat "Hold" does."""
        st = self._state
        place = _place(atlas, target.x, target.z)
        try:
            change = DraftSave.model_validate({"terrain_id": report.terrain_id, "node": {
                "kind": "hold_zone", "title": f"Starter: {place}" if place else "Starter objective",
                "briefing": BRIEFING, "x": target.x, "z": target.z, "radius_m": float(HOLD_RADIUS_M),
                "duration_s": HOLD_DURATION_S, "timeout_s": HOLD_TIMEOUT_S, "faction": "US",
            }})
        except ValidationError:
            st.site = target.site
            self._bad_site(target.site)
            return None
        try:
            draft = dw.save(change)
        except ContentError as exc:
            self._error("save", exc)
            if exc.status == 422:   # the zone does not fit the terrain: a position fault of this site
                st.site = target.site
                self._bad_site(target.site)
            else:
                st.retry_at = now + RETRY_S
            return None
        st.draft_id, st.site, st.x, st.z = draft["node_id"], target.site, target.x, target.z
        st.last_state, st.progress = "saved", 0
        self._reset_yield_timer()
        st.issued_world_s = now
        st.ops_used += 1
        if not self._flush():
            # A restart must know which durable outbox entries are the keeper's. Never enqueue an
            # activation until the ownership and its budget charge have been recorded separately.
            st.ops_used -= 1
            self._retire(dw, draft)
            st.retry_at = now + RETRY_S
            return None
        try:
            dw.act(DraftAction.model_validate({
                "terrain_id": draft["terrain_id"], "node_id": draft["node_id"],
                "draft_revision": draft["draft_revision"], "action": "activate", "session_id": report.session_id,
            }))
        except ContentError as exc:
            self._error("activate", exc)
            st.ops_used -= 1
            st.retry_at = now + RETRY_S
            self._retire(dw, draft)
            return None
        st.issues += 1
        st.refreshing = False
        st.retry_at = None
        st.last_state = "issued"
        log.info("[Starter] issued the starter hold at %s (issue %d, %d operations)", st.site, st.issues, st.ops_used)
        return draft

    def _cancel(self, dw, report, current: dict, *, refresh: bool) -> bool:
        st = self._state
        if st.ops_used >= STOP_OPS_LIMIT:
            return False
        st.refreshing, st.yielded, st.done = refresh, not refresh, not refresh
        st.ops_used += 1
        if not self._flush():
            st.refreshing = st.yielded = st.done = False
            st.ops_used -= 1
            return False
        try:
            dw.act(DraftAction.model_validate({
                "terrain_id": current["terrain_id"], "node_id": current["node_id"],
                "draft_revision": current["draft_revision"], "action": "cancel", "session_id": report.session_id,
            }))
        except ContentError as exc:
            self._error("cancel", exc)
            st.refreshing = st.yielded = st.done = False
            st.ops_used -= 1
            return False
        st.last_state = "cancelling"
        return True

    def _keeper_unacked(self, dw: DynamicWorld) -> bool:
        """An operation of the keeper's own is still waiting for the game: send nothing else yet."""
        ids = {node for node in (self._state.draft_id, *self._state.pending_delete) if node}
        if not ids:
            return False
        return any(_unacked(draft) for draft in dw.view()["drafts"] if draft["node_id"] in ids)

    def _error(self, operation: str, exc: ContentError) -> None:
        self._last_error = f"{operation}_{exc.status}"
        log.info("[Starter] %s refused (%s); Dynamic World continues", operation, exc.status)

    # ── Core 1.0.14: arm on the first deploy (GODMODE_STARTER_LEGACY_ARM=on) ──

    def _legacy(self, dw, report, current, atlas, positions, deferred_s, now, legacy_us_positions) -> None:
        st = self._state
        if atlas is None:
            return self._set("unsupported", "atlas_missing")
        if atlas.terrain_id != report.terrain_id:
            return self._set("unsupported", "atlas_mismatch")
        if current is not None:
            if _is_live(current):
                return self._live(dw, report, current, positions, deferred_s, now, "")
            self._reset_yield_timer()
            return self._settle(current, "" if _is_live(current) else "awaiting_ack")
        self._reset_yield_timer()
        if st.legacy_armed or st.done:
            return self._settle(None, "legacy_issued")
        if not legacy_us_positions:
            return self._settle(None, "legacy_waiting_deploy")
        if not st.legacy_draw:
            draw = next((d for d in (infer_legacy_draw(atlas, p) for p in legacy_us_positions) if d), None)
            if draw is None:
                return self._settle(None, "legacy_draw_unknown")
            st.legacy_draw = draw
        if st.alternate_index > MAX_ALTERNATES:
            return self._settle(None, "positions_rejected")
        if st.failures >= MAX_FAILURES:
            return self._settle(None, "issue_failed")
        if st.ops_used >= STOP_OPS_LIMIT:
            return self._settle(None, "operation_budget")
        if st.retry_at is not None and now < st.retry_at:
            return self._settle(None, "retry_wait")
        bad = set(st.bad_sites)
        site = next(((s, x, z) for s, x, z in legacy_candidates(atlas, st.legacy_draw) if s not in bad), None)
        if site is None:
            return self._settle(None, "legacy_no_site")
        if self._keeper_unacked(dw):
            return self._settle(None, "awaiting_ack")
        if not dw.operator_hold_available(len(positions)):
            return self._settle(None, "hold_slot_taken")
        if dw.operation_pending(report):
            return self._settle(None, "awaiting_ack")
        current = self._issue(dw, report, _Target(*site), atlas, now)
        self._settle(current, "legacy" if current is not None else "issue_refused")


def _is_live(draft: dict) -> bool:
    runtime = draft.get("runtime")
    return bool(runtime and runtime.get("state") in LIVE_STATES)


def _unacked(draft: dict) -> bool:
    delivery = draft.get("delivery")
    return bool(delivery and delivery.get("state") in UNACKED)
